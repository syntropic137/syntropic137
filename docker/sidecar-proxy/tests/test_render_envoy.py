"""Unit tests for docker/sidecar-proxy/render_envoy.py and envoy.base.json (ADR-080 D3, D4)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SIDECAR_DIR = Path(__file__).resolve().parents[1]
_DOCKER_DIR = Path(__file__).resolve().parents[2]
for _p in (_SIDECAR_DIR, _DOCKER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import render_envoy  # noqa: E402
import syn_tools_schema as schema  # noqa: E402

pytestmark = pytest.mark.unit

_BASE_JSON = _SIDECAR_DIR / "envoy.base.json"


def _load_base() -> dict[str, schema.JsonValue]:
    return json.loads(_BASE_JSON.read_text(encoding="utf-8"))


def _http_proxy_hcm(config: dict[str, schema.JsonValue]) -> dict[str, schema.JsonValue]:
    return render_envoy._locate_http_proxy_hcm(config)


def test_base_envoy_hardening_and_filter_order() -> None:
    base = _load_base()
    hcm = _http_proxy_hcm(base)

    # HCM normalization, framing, and header deadlines (ADR-080 D4).
    assert hcm["normalize_path"] is True
    assert hcm["merge_slashes"] is True
    assert hcm["path_with_escaped_slashes_action"] == "REJECT_REQUEST"
    assert hcm["request_headers_timeout"] == "10s"
    assert hcm["http_protocol_options"] == {"allow_chunked_length": False}

    # Filter order: local_ratelimit -> header_mutation -> ext_authz -> router.
    http_filters = hcm["http_filters"]
    assert isinstance(http_filters, list)
    names = [f["name"] for f in http_filters]
    assert names == [
        "envoy.filters.http.local_ratelimit",
        "envoy.filters.http.header_mutation",
        "envoy.filters.http.ext_authz",
        "envoy.filters.http.router",
    ]

    # Listener-level header_mutation strips x-forwarded-host and x-syn-tools-generation.
    hm_cfg = http_filters[1]["typed_config"]
    assert hm_cfg["most_specific_header_mutations_wins"] is True
    removed = [m["remove"] for m in hm_cfg["mutations"]["request_mutations"] if "remove" in m]
    assert removed == ["x-forwarded-host", "x-syn-tools-generation"]

    # ext_authz must NOT forward x-forwarded-host (G1).
    ext_cfg = http_filters[2]["typed_config"]
    assert ext_cfg["failure_mode_allow"] is False
    req_patterns = [
        p["exact"]
        for p in ext_cfg["http_service"]["authorization_request"]["allowed_headers"]["patterns"]
    ]
    assert "x-forwarded-host" not in req_patterns
    assert "host" in req_patterns
    assert "x-syn-tools-generation" in req_patterns
    # The injector compares these with the plan login (ADR-024).
    assert {"authorization", "x-api-key"} <= set(req_patterns)

    # Catch-all blocked vhost disables ext_authz.
    vhosts = hcm["route_config"]["virtual_hosts"]
    blocked = next(vh for vh in vhosts if vh["name"] == "blocked")
    assert (
        blocked["routes"][0]["typed_per_filter_config"]["envoy.filters.http.ext_authz"]["disabled"]
        is True
    )

    # All four existing HTTPS clusters enforce exact DNS SAN verification (ADR-080 D3).
    clusters = {c["name"]: c for c in base["static_resources"]["clusters"]}
    for cluster_name, expected_host in (
        ("anthropic_api", "api.anthropic.com"),
        ("github_api", "api.github.com"),
        ("github_raw", "raw.githubusercontent.com"),
        ("github_https", "github.com"),
    ):
        val_ctx = clusters[cluster_name]["transport_socket"]["typed_config"]["common_tls_context"][
            "validation_context"
        ]
        assert val_ctx["match_typed_subject_alt_names"] == [
            {"san_type": "DNS", "matcher": {"exact": expected_host}}
        ]


def test_render_merges_tailscale_and_public_https_tools_correctly() -> None:
    manifest = schema.parse_tools_json_bytes(
        json.dumps(
            {
                "version": 1,
                "tools": [
                    {
                        "name": "build-service",
                        "upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878"},
                        "allowed_paths": ["/v1/jobs", "/v1/health"],
                        "allowed_methods": ["GET", "POST"],
                        "timeout_seconds": 60,
                        "auth": {"type": "bearer", "secret_file": "build-service"},
                    },
                    {
                        "name": "docs-search",
                        "upstream": {"class": "public_https", "url": "https://api.example.com"},
                        "allowed_paths": ["/v1/search"],
                        "allowed_methods": ["POST"],
                        "timeout_seconds": 15,
                        "auth": {
                            "type": "header",
                            "header_name": "x-docs-key",
                            "scheme": "Token",
                            "secret_file": "docs-search",
                        },
                    },
                    {
                        "name": "public-ping",
                        "upstream": {"class": "public_https", "url": "https://ping.example.com"},
                        "allowed_paths": ["/"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "none"},
                    },
                ],
            }
        ).encode("utf-8")
    )

    rendered = render_envoy.render_envoy_config(
        _load_base(),
        manifest,
        skip_dns_check=False,
        dns_resolver=lambda _h, _p: ["93.184.216.34"],
    )
    hcm = _http_proxy_hcm(rendered)
    vhosts = hcm["route_config"]["virtual_hosts"]
    vhost_names = [vh["name"] for vh in vhosts]

    # Tool vhosts inserted before catch-all blocked.
    assert vhost_names[-1] == "blocked"
    assert "tool_build-service" in vhost_names
    assert "tool_docs-search" in vhost_names
    assert "tool_public-ping" in vhost_names

    # Inspect tailscale tool vhost routes: 2 allowed + 2x 405 + 1x 404 = 5 routes.
    build_vh = next(vh for vh in vhosts if vh["name"] == "tool_build-service")
    assert build_vh["domains"] == ["build-service.tool.syn", "build-service.tool.syn:80"]
    routes = build_vh["routes"]
    assert len(routes) == 5

    # Allowed route 0
    r0 = routes[0]
    assert r0["match"]["path_separated_prefix"] == "/v1/jobs"
    assert r0["match"]["headers"][0]["string_match"]["safe_regex"]["regex"] == "^(GET|POST)$"
    assert r0["route"]["host_rewrite_literal"] == "100.64.0.10:7878"
    assert r0["route"]["timeout"] == "60s"
    assert r0["route"]["idle_timeout"] == "30s"
    assert r0["route"]["max_stream_duration"] == {"max_stream_duration": "60s"}
    assert r0["request_headers_to_remove"] == ["x-syn-tools-generation"]

    # HeaderMutationPerRoute strips client auth headers and stamps generation digest.
    hm_route = r0["typed_per_filter_config"]["envoy.filters.http.header_mutation"]["mutations"][
        "request_mutations"
    ]
    removed = [m["remove"] for m in hm_route if "remove" in m]
    assert removed == ["x-forwarded-host", "authorization", "x-api-key", "cookie"]
    appended = [m["append"] for m in hm_route if "append" in m]
    assert appended == [
        {
            "header": {"key": "x-syn-tools-generation", "value": manifest.generation_sha256},
            "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
        }
    ]

    # 405 and 404 fallbacks disable ext_authz.
    assert routes[2]["direct_response"]["status"] == 405
    assert routes[2]["typed_per_filter_config"]["envoy.filters.http.ext_authz"]["disabled"] is True
    assert routes[4]["direct_response"]["status"] == 404
    assert routes[4]["typed_per_filter_config"]["envoy.filters.http.ext_authz"]["disabled"] is True

    # auth.type == "none" disables ext_authz on allowed route too.
    ping_vh = next(vh for vh in vhosts if vh["name"] == "tool_public-ping")
    assert ping_vh["routes"][0]["match"]["prefix"] == "/"
    assert (
        ping_vh["routes"][0]["typed_per_filter_config"]["envoy.filters.http.ext_authz"]["disabled"]
        is True
    )

    # Custom header added to ext_authz allowed_upstream_headers and stripped in HeaderMutationPerRoute.
    ext_cfg = next(
        f["typed_config"]
        for f in hcm["http_filters"]
        if f["name"] == "envoy.filters.http.ext_authz"
    )
    allowed_up = {
        p["exact"]
        for p in ext_cfg["http_service"]["authorization_response"]["allowed_upstream_headers"][
            "patterns"
        ]
    }
    assert "x-docs-key" in allowed_up

    docs_vh = next(vh for vh in vhosts if vh["name"] == "tool_docs-search")
    docs_removed = [
        m["remove"]
        for m in docs_vh["routes"][0]["typed_per_filter_config"][
            "envoy.filters.http.header_mutation"
        ]["mutations"]["request_mutations"]
        if "remove" in m
    ]
    assert "x-docs-key" in docs_removed

    # Clusters: STATIC plaintext for tailscale_http; LOGICAL_DNS + TLS SAN for public_https.
    clusters = {c["name"]: c for c in rendered["static_resources"]["clusters"]}
    assert clusters["tool_build-service"]["type"] == "STATIC"
    assert "transport_socket" not in clusters["tool_build-service"]

    docs_cluster = clusters["tool_docs-search"]
    assert docs_cluster["type"] == "LOGICAL_DNS"
    assert docs_cluster["dns_lookup_family"] == "V4_ONLY"
    tls_cfg = docs_cluster["transport_socket"]["typed_config"]
    assert tls_cfg["sni"] == "api.example.com"
    assert tls_cfg["common_tls_context"]["validation_context"]["match_typed_subject_alt_names"] == [
        {"san_type": "DNS", "matcher": {"exact": "api.example.com"}}
    ]


def test_render_fails_closed_when_public_https_dns_returns_private_ip() -> None:
    manifest = schema.parse_tools_json_bytes(
        json.dumps(
            {
                "version": 1,
                "tools": [
                    {
                        "name": "rebind-test",
                        "upstream": {"class": "public_https", "url": "https://api.example.com"},
                        "allowed_paths": ["/v1/test"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "none"},
                    }
                ],
            }
        ).encode("utf-8")
    )
    with pytest.raises(schema.ToolsSchemaError, match="non-public address"):
        render_envoy.render_envoy_config(
            _load_base(),
            manifest,
            skip_dns_check=False,
            dns_resolver=lambda _h, _p: ["169.254.169.254"],
        )


def test_render_to_file_succeeds_when_tools_json_absent(tmp_path: Path) -> None:
    output = tmp_path / "envoy.json"
    manifest = render_envoy.render_to_file(
        base_path=_BASE_JSON,
        tools_path=tmp_path / "missing-tools.json",
        output_path=output,
    )
    assert manifest.generation_sha256 == "none"
    assert output.is_file()
    parsed = json.loads(output.read_text(encoding="utf-8"))
    assert parsed["admin"]["address"]["socket_address"]["address"] == "127.0.0.1"
