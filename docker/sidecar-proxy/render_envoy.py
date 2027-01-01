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
    BROKER_LISTENER,
    DEFAULT_TOOLS_JSON_PATH,
    DELIVERY_HEADER,
    GENERATION_HEADER,
    LISTENER_HEADER,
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
# In a volume that only envoy-proxy and api mount (docker-compose.yaml). The broker of a
# job has the same path in syn_recipe.jobs.http_call.
BROKER_SOCKET_PATH = "/run/syn-tool-broker/broker.sock"
# api runs as another user, and connecting takes write permission. Who may connect is
# decided by who mounts the volume.
BROKER_SOCKET_MODE = 0o666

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


# On what Envoy answers itself on the broker's listener. Without it, "path not allowed" (404)
# would look like the service's own "no such thing", which a contract can call a verdict.
REFUSED_HEADER = "x-syn-tools-refused"
_REFUSAL_MARK: dict[str, JsonValue] = {
    "header": {"key": REFUSED_HEADER, "value": "1"},
    "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
}
# The same for what Envoy answers because of one of these: token-injector refused or cannot be
# asked (UAEX), the local rate limit (RL), no route (NR), no healthy upstream (UH), no connection
# to it (UF). In none of these cases did the service see the request. A timeout is not in the
# list: then it may have.
_REFUSAL_FLAGS: tuple[str, ...] = ("UAEX", "RL", "NR", "UH", "UF")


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


def _require_dict(value: JsonValue, label: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ToolsSchemaError(f"envoy.base.json missing {label} object")
    return value


def _require_list(value: JsonValue, label: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise ToolsSchemaError(f"envoy.base.json missing {label} list")
    return value


def _locate_http_proxy(config: dict[str, JsonValue]) -> dict[str, JsonValue]:
    static_resources = _require_dict(config.get("static_resources"), "static_resources")
    listeners = _require_list(static_resources.get("listeners"), "static_resources.listeners")
    http_proxy = next(
        (item for item in listeners if isinstance(item, dict) and item.get("name") == "http_proxy"),
        None,
    )
    if http_proxy is None:
        raise ToolsSchemaError("envoy.base.json missing http_proxy listener")
    return http_proxy


def _locate_http_proxy_hcm(config: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _hcm_of(_locate_http_proxy(config))


def _hcm_of(http_proxy: dict[str, JsonValue]) -> dict[str, JsonValue]:
    chains = _require_list(http_proxy.get("filter_chains"), "http_proxy.filter_chains")
    if not chains:
        raise ToolsSchemaError("envoy.base.json http_proxy has empty filter_chains")
    first_chain = _require_dict(chains[0], "http_proxy.filter_chains[0]")
    filters = _require_list(first_chain.get("filters"), "http_proxy.filters")
    if not filters:
        raise ToolsSchemaError("envoy.base.json http_proxy has empty filters")
    first_filter = _require_dict(filters[0], "http_proxy.filters[0]")
    return _require_dict(first_filter.get("typed_config"), "http_proxy.typed_config")


def _locate_filter_config(hcm: dict[str, JsonValue], name: str) -> dict[str, JsonValue]:
    http_filters = _require_list(hcm.get("http_filters"), "http_filters")
    found = next(
        (filt for filt in http_filters if isinstance(filt, dict) and filt.get("name") == name),
        None,
    )
    if found is None:
        raise ToolsSchemaError(f"envoy.base.json missing {name} filter")
    return _require_dict(found.get("typed_config"), f"{name}.typed_config")


def _locate_ext_authz_response_patterns(hcm: dict[str, JsonValue]) -> list[JsonValue]:
    typed_config = _locate_filter_config(hcm, "envoy.filters.http.ext_authz")
    http_service = _require_dict(typed_config.get("http_service"), "ext_authz.http_service")
    auth_resp = _require_dict(
        http_service.get("authorization_response"), "ext_authz.authorization_response"
    )
    allowed = _require_dict(
        auth_resp.get("allowed_upstream_headers"), "ext_authz.allowed_upstream_headers"
    )
    return _require_list(allowed.get("patterns"), "ext_authz.allowed_upstream_headers.patterns")


def _extend_ext_authz_allowed_headers(
    hcm: dict[str, JsonValue], custom_headers: tuple[str, ...]
) -> None:
    if not custom_headers:
        return
    patterns = _locate_ext_authz_response_patterns(hcm)
    existing = {
        p["exact"].lower()
        for p in patterns
        if isinstance(p, dict) and isinstance(p.get("exact"), str)
    }
    for header_name in custom_headers:
        if header_name not in existing:
            patterns.append({"exact": header_name})
            existing.add(header_name)


def _request_mutations(hcm: dict[str, JsonValue]) -> list[JsonValue]:
    """What a listener changes on every request, before token-injector is asked."""
    config = _locate_filter_config(hcm, "envoy.filters.http.header_mutation")
    mutations = _require_dict(config.get("mutations"), "header_mutation.mutations")
    return _require_list(mutations.get("request_mutations"), "request_mutations")


def _believe_the_broker(hcm: dict[str, JsonValue]) -> None:
    """The other listener removes ``DELIVERY_HEADER``. Here the injector gets it."""
    mutations = _request_mutations(hcm)
    mutations[:] = [item for item in mutations if item != {"remove": DELIVERY_HEADER}]


def _name_listener(hcm: dict[str, JsonValue], name: str) -> None:
    """Make this listener overwrite ``LISTENER_HEADER`` with ``name`` on every request."""
    for mutation in _request_mutations(hcm):
        append = mutation.get("append") if isinstance(mutation, dict) else None
        header = append.get("header") if isinstance(append, dict) else None
        if isinstance(header, dict) and header.get("key") == LISTENER_HEADER:
            header["value"] = name
            return
    raise ToolsSchemaError(f"envoy.base.json does not overwrite {LISTENER_HEADER}")


def _for_the_broker(virtual_host: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The same routes, for the listener of the broker."""
    for item in _require_list(virtual_host.get("routes"), "routes"):
        route = _require_dict(item, "route")
        per_filter = _require_dict(route.get("typed_per_filter_config"), "typed_per_filter_config")
        if "direct_response" in route:
            route["response_headers_to_add"] = [copy.deepcopy(_REFUSAL_MARK)]
        else:
            # Also a tool without a credential is checked by token-injector here, so that one
            # wrong route is not enough to reach it from a workspace.
            per_filter.pop("envoy.filters.http.ext_authz", None)
            # Only Envoy may say this. Not for the whole listener: that would come after the
            # mark of a direct response, and take it off again.
            route["response_headers_to_remove"] = [REFUSED_HEADER]
    return virtual_host


def _build_broker_listener(
    http_proxy: dict[str, JsonValue],
    tools: list[ToolConfig],
    blocked: JsonValue,
    generation_sha256: str,
) -> dict[str, JsonValue]:
    """A copy of the workspaces' listener, so that no hardening of it can be forgotten here.

    It listens on a Unix socket, has the broker's tools and nothing else, and names itself.
    """
    listener = copy.deepcopy(http_proxy)
    listener["name"] = "tools_broker"
    listener["address"] = {"pipe": {"path": BROKER_SOCKET_PATH, "mode": BROKER_SOCKET_MODE}}
    hcm = _hcm_of(listener)
    hcm["stat_prefix"] = "tools_broker"
    _name_listener(hcm, BROKER_LISTENER)
    _believe_the_broker(hcm)
    hcm["local_reply_config"] = {
        "mappers": [
            {
                "filter": {"response_flag_filter": {"flags": list(_REFUSAL_FLAGS)}},
                "headers_to_add": [copy.deepcopy(_REFUSAL_MARK)],
            }
        ]
    }
    route_config = _require_dict(hcm.get("route_config"), "route_config")
    route_config["name"] = "tools_broker"
    route_config.pop("response_headers_to_remove", None)
    hosts = [_build_tool_virtual_host(tool, generation_sha256) for tool in tools]
    hosts.append(_require_dict(copy.deepcopy(blocked), "blocked"))
    route_config["virtual_hosts"] = [_for_the_broker(host) for host in hosts]
    return listener


def _validate_manifest_dns(
    manifest: ToolsManifest,
    *,
    skip_dns_check: bool,
    dns_resolver: DnsResolver | None,
) -> None:
    if skip_dns_check:
        return
    for tool in manifest.tools:
        if tool.upstream.upstream_class == "public_https":
            validate_public_https_dns(tool, resolver=dns_resolver)


def render_envoy_config(
    base_config: dict[str, JsonValue],
    manifest: ToolsManifest,
    *,
    skip_dns_check: bool = False,
    dns_resolver: DnsResolver | None = None,
) -> dict[str, JsonValue]:
    """Merge ``base_config`` with ``manifest`` into a complete Envoy v3 JSON config."""
    _validate_manifest_dns(manifest, skip_dns_check=skip_dns_check, dns_resolver=dns_resolver)

    rendered = copy.deepcopy(base_config)
    hcm = _locate_http_proxy_hcm(rendered)
    route_config = _require_dict(hcm.get("route_config"), "route_config")
    virtual_hosts = _require_list(route_config.get("virtual_hosts"), "virtual_hosts")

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

    static_resources = _require_dict(rendered.get("static_resources"), "static_resources")
    clusters = _require_list(static_resources.get("clusters"), "clusters")

    # A tool is on one listener only. On the other its name is unknown, and so blocked.
    workspace_tools = [tool for tool in manifest.tools if tool.access != "broker"]
    broker_tools = [tool for tool in manifest.tools if tool.access == "broker"]
    blocked = virtual_hosts[blocked_idx]
    tool_vhosts: list[JsonValue] = [
        _build_tool_virtual_host(tool, manifest.generation_sha256) for tool in workspace_tools
    ]
    tool_clusters: list[JsonValue] = [_build_tool_cluster(tool) for tool in manifest.tools]

    virtual_hosts[blocked_idx:blocked_idx] = tool_vhosts
    clusters.extend(tool_clusters)
    _extend_ext_authz_allowed_headers(hcm, manifest.custom_auth_headers())
    if broker_tools:
        listeners = _require_list(static_resources.get("listeners"), "static_resources.listeners")
        http_proxy = _locate_http_proxy(rendered)
        listeners.append(
            _build_broker_listener(http_proxy, broker_tools, blocked, manifest.generation_sha256)
        )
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
