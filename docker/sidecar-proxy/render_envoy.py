#!/usr/bin/env python3
"""Render structured Envoy v3 JSON bootstrap from ``envoy.base.json`` + ``tools.json`` (ADR-080).

Stdlib-only and Python 3.10+ compatible. Validates ``tools.json`` via the shared
``syn_tools_schema`` module, enforces fail-closed startup DNS checks for
``public_https`` upstreams, builds per-tool virtual hosts and clusters, and
atomically writes the resulting Envoy JSON config.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

# Support both in-container layout (/usr/local/lib/syn-proxy/syn_tools_schema.py)
# and repo layout (docker/syn_tools_schema.py imported from docker/sidecar-proxy/).
_HERE = Path(__file__).resolve().parent
for _candidate in (_HERE, _HERE.parent):
    if (_candidate / "syn_tools_schema.py").is_file() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
        break

from syn_tools_schema import (  # noqa: E402
    DEFAULT_TOOLS_JSON_PATH,
    GENERATION_HEADER,
    ToolConfig,
    ToolsManifest,
    ToolsSchemaError,
    load_tools_manifest,
    validate_public_https_dns,
)

if TYPE_CHECKING:
    from syn_tools_schema import DnsResolver, JsonValue

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("render_envoy")

DEFAULT_BASE_CONFIG_PATH = Path("/etc/envoy/envoy.base.json")
DEFAULT_OUTPUT_CONFIG_PATH = Path("/var/lib/syn-envoy-runtime/envoy.json")
CA_BUNDLE_PATH = "/etc/ssl/certs/ca-certificates.crt"

_EXT_AUTHZ_DISABLED: dict[str, JsonValue] = {
    "@type": "type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthzPerRoute",
    "disabled": True,
}

_STRIPPED_CLIENT_HEADERS: tuple[str, ...] = (
    "x-forwarded-host",
    "authorization",
    "x-api-key",
    "cookie",
)


def _path_match_fields(path: str) -> dict[str, JsonValue]:
    if path == "/":
        return {"prefix": "/"}
    return {"path_separated_prefix": path}


def _build_tool_header_mutation_per_route(
    tool: ToolConfig, generation_sha256: str
) -> dict[str, JsonValue]:
    headers_to_remove: list[str] = list(_STRIPPED_CLIENT_HEADERS)
    if tool.auth.header_name is not None and tool.auth.header_name not in headers_to_remove:
        headers_to_remove.append(tool.auth.header_name)

    request_mutations: list[JsonValue] = [{"remove": name} for name in headers_to_remove]
    request_mutations.append(
        {
            "append": {
                "header": {
                    "key": GENERATION_HEADER,
                    "value": generation_sha256,
                },
                "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
            }
        }
    )
    return {
        "@type": "type.googleapis.com/envoy.extensions.filters.http.header_mutation.v3.HeaderMutationPerRoute",
        "mutations": {
            "request_mutations": request_mutations,
        },
    }


def _build_tool_virtual_host(tool: ToolConfig, generation_sha256: str) -> dict[str, JsonValue]:
    methods_regex = f"^({'|'.join(tool.allowed_methods)})$"
    idle_timeout_s = min(tool.timeout_seconds, 30)
    header_mutation = _build_tool_header_mutation_per_route(tool, generation_sha256)

    routes: list[JsonValue] = []

    # 1. Allowed path + allowed method -> forward upstream with bounded lifetimes.
    for path in tool.allowed_paths:
        match = _path_match_fields(path)
        match["headers"] = [
            {
                "name": ":method",
                "string_match": {
                    "safe_regex": {
                        "regex": methods_regex,
                    }
                },
            }
        ]
        per_filter: dict[str, JsonValue] = {
            "envoy.filters.http.header_mutation": copy.deepcopy(header_mutation),
        }
        if tool.auth.auth_type == "none":
            per_filter["envoy.filters.http.ext_authz"] = copy.deepcopy(_EXT_AUTHZ_DISABLED)

        routes.append(
            {
                "match": match,
                "route": {
                    "cluster": tool.cluster_name,
                    "host_rewrite_literal": tool.upstream.host_header,
                    "timeout": f"{tool.timeout_seconds}s",
                    "idle_timeout": f"{idle_timeout_s}s",
                    "max_stream_duration": {
                        "max_stream_duration": f"{tool.timeout_seconds}s",
                    },
                },
                "request_headers_to_remove": [GENERATION_HEADER],
                "typed_per_filter_config": per_filter,
            }
        )

    # 2. Allowed path + disallowed method -> 405 Method Not Allowed (ext_authz disabled).
    for path in tool.allowed_paths:
        routes.append(
            {
                "match": _path_match_fields(path),
                "direct_response": {
                    "status": 405,
                    "body": {
                        "inline_string": json.dumps(
                            {
                                "error": "Method not allowed",
                                "message": f"Method not permitted for tool '{tool.name}'",
                            }
                        )
                    },
                },
                "typed_per_filter_config": {
                    "envoy.filters.http.ext_authz": copy.deepcopy(_EXT_AUTHZ_DISABLED),
                },
            }
        )

    # 3. Disallowed path -> 404 Not Found (ext_authz disabled).
    routes.append(
        {
            "match": {"prefix": "/"},
            "direct_response": {
                "status": 404,
                "body": {
                    "inline_string": json.dumps(
                        {
                            "error": "Path not allowed",
                            "message": f"Path not permitted for tool '{tool.name}'",
                        }
                    )
                },
            },
            "typed_per_filter_config": {
                "envoy.filters.http.ext_authz": copy.deepcopy(_EXT_AUTHZ_DISABLED),
            },
        }
    )

    return {
        "name": tool.virtual_host_name,
        "domains": list(tool.virtual_host_domains),
        "routes": routes,
    }


def _build_tool_cluster(tool: ToolConfig) -> dict[str, JsonValue]:
    load_assignment: dict[str, JsonValue] = {
        "cluster_name": tool.cluster_name,
        "endpoints": [
            {
                "lb_endpoints": [
                    {
                        "endpoint": {
                            "address": {
                                "socket_address": {
                                    "address": tool.upstream.host,
                                    "port_value": tool.upstream.port,
                                }
                            }
                        }
                    }
                ]
            }
        ],
    }

    if tool.upstream.upstream_class == "tailscale_http":
        return {
            "name": tool.cluster_name,
            "type": "STATIC",
            "connect_timeout": "5s",
            "load_assignment": load_assignment,
        }

    return {
        "name": tool.cluster_name,
        "type": "LOGICAL_DNS",
        "dns_lookup_family": "V4_ONLY",
        "connect_timeout": "5s",
        "load_assignment": load_assignment,
        "transport_socket": {
            "name": "envoy.transport_sockets.tls",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext",
                "sni": tool.upstream.host,
                "common_tls_context": {
                    "validation_context": {
                        "trusted_ca": {
                            "filename": CA_BUNDLE_PATH,
                        },
                        "match_typed_subject_alt_names": [
                            {
                                "san_type": "DNS",
                                "matcher": {
                                    "exact": tool.upstream.host,
                                },
                            }
                        ],
                    }
                },
            },
        },
    }


def _locate_http_proxy_hcm(config: dict[str, JsonValue]) -> dict[str, JsonValue]:
    static_resources = config.get("static_resources")
    if not isinstance(static_resources, dict):
        raise ToolsSchemaError("envoy.base.json missing static_resources object")
    listeners = static_resources.get("listeners")
    if not isinstance(listeners, list):
        raise ToolsSchemaError("envoy.base.json missing static_resources.listeners list")
    for listener in listeners:
        if not isinstance(listener, dict) or listener.get("name") != "http_proxy":
            continue
        chains = listener.get("filter_chains")
        if not isinstance(chains, list) or not chains:
            break
        first_chain = chains[0]
        if not isinstance(first_chain, dict):
            break
        filters = first_chain.get("filters")
        if not isinstance(filters, list) or not filters:
            break
        first_filter = filters[0]
        if not isinstance(first_filter, dict):
            break
        typed_config = first_filter.get("typed_config")
        if isinstance(typed_config, dict):
            return typed_config
    raise ToolsSchemaError("envoy.base.json missing http_proxy HttpConnectionManager")


def _extend_ext_authz_allowed_headers(
    hcm: dict[str, JsonValue], custom_headers: tuple[str, ...]
) -> None:
    if not custom_headers:
        return
    http_filters = hcm.get("http_filters")
    if not isinstance(http_filters, list):
        raise ToolsSchemaError("envoy.base.json missing http_filters list")
    for filt in http_filters:
        if not isinstance(filt, dict) or filt.get("name") != "envoy.filters.http.ext_authz":
            continue
        typed_config = filt.get("typed_config")
        if not isinstance(typed_config, dict):
            raise ToolsSchemaError("ext_authz filter missing typed_config")
        http_service = typed_config.get("http_service")
        if not isinstance(http_service, dict):
            raise ToolsSchemaError("ext_authz filter missing http_service")
        auth_resp = http_service.get("authorization_response")
        if not isinstance(auth_resp, dict):
            raise ToolsSchemaError("ext_authz filter missing authorization_response")
        allowed = auth_resp.get("allowed_upstream_headers")
        if not isinstance(allowed, dict):
            raise ToolsSchemaError("ext_authz filter missing allowed_upstream_headers")
        patterns = allowed.get("patterns")
        if not isinstance(patterns, list):
            raise ToolsSchemaError("ext_authz allowed_upstream_headers missing patterns")

        existing = {
            p["exact"].lower()
            for p in patterns
            if isinstance(p, dict) and isinstance(p.get("exact"), str)
        }
        for header_name in custom_headers:
            if header_name not in existing:
                patterns.append({"exact": header_name})
                existing.add(header_name)
        return
    raise ToolsSchemaError("envoy.base.json missing envoy.filters.http.ext_authz filter")


def render_envoy_config(
    base_config: dict[str, JsonValue],
    manifest: ToolsManifest,
    *,
    skip_dns_check: bool = False,
    dns_resolver: DnsResolver | None = None,
) -> dict[str, JsonValue]:
    """Merge ``base_config`` with ``manifest`` into a complete Envoy v3 JSON config."""
    if not skip_dns_check:
        for tool in manifest.tools:
            if tool.upstream.upstream_class == "public_https":
                validate_public_https_dns(tool, resolver=dns_resolver)

    rendered = copy.deepcopy(base_config)
    hcm = _locate_http_proxy_hcm(rendered)
    route_config = hcm.get("route_config")
    if not isinstance(route_config, dict):
        raise ToolsSchemaError("envoy.base.json missing route_config")
    virtual_hosts = route_config.get("virtual_hosts")
    if not isinstance(virtual_hosts, list):
        raise ToolsSchemaError("envoy.base.json missing virtual_hosts")

    blocked_idx = next(
        (
            i
            for i, vh in enumerate(virtual_hosts)
            if isinstance(vh, dict) and vh.get("name") == "blocked"
        ),
        None,
    )
    if blocked_idx is None:
        raise ToolsSchemaError("envoy.base.json missing catch-all 'blocked' virtual host")

    static_resources = rendered.get("static_resources")
    if not isinstance(static_resources, dict):
        raise ToolsSchemaError("envoy.base.json missing static_resources")
    clusters = static_resources.get("clusters")
    if not isinstance(clusters, list):
        raise ToolsSchemaError("envoy.base.json missing clusters")

    tool_vhosts: list[JsonValue] = []
    tool_clusters: list[JsonValue] = []
    for tool in manifest.tools:
        tool_vhosts.append(_build_tool_virtual_host(tool, manifest.generation_sha256))
        tool_clusters.append(_build_tool_cluster(tool))

    virtual_hosts[blocked_idx:blocked_idx] = tool_vhosts
    clusters.extend(tool_clusters)
    _extend_ext_authz_allowed_headers(hcm, manifest.custom_auth_headers())
    return rendered


def render_to_file(
    *,
    base_path: Path = DEFAULT_BASE_CONFIG_PATH,
    tools_path: Path = DEFAULT_TOOLS_JSON_PATH,
    output_path: Path = DEFAULT_OUTPUT_CONFIG_PATH,
    skip_dns_check: bool = False,
    dns_resolver: DnsResolver | None = None,
) -> ToolsManifest:
    """Load base config + tools manifest, render Envoy JSON, and atomically write ``output_path``."""
    base_raw = json.loads(base_path.read_text(encoding="utf-8"))
    if not isinstance(base_raw, dict):
        raise ToolsSchemaError(f"{base_path} must contain a JSON object")

    manifest = load_tools_manifest(tools_path)
    rendered = render_envoy_config(
        base_raw,
        manifest,
        skip_dns_check=skip_dns_check,
        dns_resolver=dns_resolver,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(f"{output_path.suffix}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(rendered, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(output_path)

    logger.info(
        "Rendered Envoy config: tools=%d tools_json_sha256=%s output=%s",
        len(manifest.tools),
        manifest.generation_sha256,
        output_path,
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render Envoy v3 JSON bootstrap with external tool connectors (ADR-080)."
    )
    parser.add_argument(
        "--base",
        type=Path,
        default=DEFAULT_BASE_CONFIG_PATH,
        help=f"Base Envoy JSON config (default: {DEFAULT_BASE_CONFIG_PATH})",
    )
    parser.add_argument(
        "--tools",
        type=Path,
        default=DEFAULT_TOOLS_JSON_PATH,
        help=f"External tools manifest JSON (default: {DEFAULT_TOOLS_JSON_PATH})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_CONFIG_PATH,
        help=f"Rendered Envoy JSON output path (default: {DEFAULT_OUTPUT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--skip-dns-check",
        action="store_true",
        help="Skip startup DNS checks for public_https tools (offline unit tests ONLY).",
    )
    args = parser.parse_args(argv)

    try:
        render_to_file(
            base_path=args.base,
            tools_path=args.tools,
            output_path=args.output,
            skip_dns_check=args.skip_dns_check,
        )
    except (ToolsSchemaError, OSError, ValueError) as exc:
        logger.error("Failed to render Envoy config: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
