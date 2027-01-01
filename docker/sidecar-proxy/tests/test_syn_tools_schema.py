"""Exhaustive unit tests for docker/syn_tools_schema.py (ADR-080 D2, D3, D7)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

_DOCKER_DIR = Path(__file__).resolve().parents[2]
if str(_DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(_DOCKER_DIR))

import syn_tools_schema as schema  # noqa: E402

pytestmark = pytest.mark.unit


def _valid_tool(**overrides: object) -> dict[str, object]:
    tool: dict[str, object] = {
        "name": "build-service",
        "upstream": {
            "class": "tailscale_http",
            "url": "http://100.64.0.10:7878",
        },
        "allowed_paths": ["/v1/jobs", "/v1/health"],
        "allowed_methods": ["GET", "POST"],
        "timeout_seconds": 60,
        "auth": {
            "type": "bearer",
            "secret_file": "build-service",
        },
    }
    tool.update(overrides)
    return tool


def _manifest_bytes(*tools: dict[str, object], version: object = 1) -> bytes:
    return json.dumps({"version": version, "tools": list(tools)}).encode("utf-8")


# ---------------------------------------------------------------------------
# Valid parsing & canonical hash
# ---------------------------------------------------------------------------


def test_absent_tools_json_returns_clean_empty_manifest(tmp_path: Path) -> None:
    manifest = schema.load_tools_manifest(tmp_path / "does-not-exist.json")
    assert manifest.version == 1
    assert manifest.tools == ()
    assert manifest.generation_sha256 == "none"


def test_valid_empty_and_populated_manifests_compute_sha256(tmp_path: Path) -> None:
    raw = _manifest_bytes(
        _valid_tool(),
        _valid_tool(
            name="docs-search",
            upstream={"class": "public_https", "url": "https://api.example.com"},
            allowed_paths=["/v1/search"],
            allowed_methods=["POST"],
            timeout_seconds=15,
            auth={
                "type": "header",
                "header_name": "X-Custom-Key",
                "scheme": "Token",
                "secret_file": "docs-search.secret",
            },
        ),
        _valid_tool(
            name="status-check",
            upstream={"class": "public_https", "url": "https://status.example.com:8443/"},
            allowed_paths=["/"],
            allowed_methods=["GET", "HEAD"],
            timeout_seconds=1,
            auth={"type": "none"},
        ),
    )
    tools_path = tmp_path / "tools.json"
    tools_path.write_bytes(raw)

    manifest = schema.load_tools_manifest(tools_path)
    assert manifest.generation_sha256 == hashlib.sha256(raw).hexdigest()
    assert len(manifest.tools) == 3

    build, docs, status = manifest.tools
    assert build.synthetic_host == "build-service.tool.syn"
    assert build.virtual_host_domains == ("build-service.tool.syn", "build-service.tool.syn:80")
    assert build.upstream.host_header == "100.64.0.10:7878"
    assert build.auth.header_name == "authorization"
    assert build.auth.scheme == "Bearer"

    assert docs.upstream.port == 443
    assert docs.upstream.host_header == "api.example.com"
    assert docs.auth.header_name == "x-custom-key"
    assert docs.auth.scheme == "Token"
    assert manifest.custom_auth_headers() == ("x-custom-key",)

    assert status.upstream.port == 8443
    assert status.upstream.host_header == "status.example.com:8443"
    assert status.auth.auth_type == "none"


# ---------------------------------------------------------------------------
# Strict JSON parsing (duplicate keys, unknown fields, non-finite, control chars)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_text",
    [
        '{"version": 1, "version": 1, "tools": []}',
        (
            '{"version": 1, "tools": [{"name": "a", "name": "b", '
            '"upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878"}, '
            '"allowed_paths": ["/v1"], "allowed_methods": ["GET"], "timeout_seconds": 10, '
            '"auth": {"type": "none"}}]}'
        ),
        (
            '{"version": 1, "tools": [{"name": "a", '
            '"upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878", "url": "http://100.64.0.11:7878"}, '
            '"allowed_paths": ["/v1"], "allowed_methods": ["GET"], "timeout_seconds": 10, '
            '"auth": {"type": "none"}}]}'
        ),
    ],
)
def test_rejects_duplicate_json_keys(raw_text: str) -> None:
    with pytest.raises(schema.ToolsSchemaError, match="Duplicate JSON key"):
        schema.parse_tools_json_bytes(raw_text.encode("utf-8"))


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_rejects_non_finite_json_numbers(constant: str) -> None:
    raw = (
        '{"version": 1, "tools": [{"name": "a", '
        '"upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878"}, '
        f'"allowed_paths": ["/v1"], "allowed_methods": ["GET"], "timeout_seconds": {constant}, '
        '"auth": {"type": "none"}}]}'
    ).encode()
    with pytest.raises(schema.ToolsSchemaError, match="Non-finite"):
        schema.parse_tools_json_bytes(raw)


def test_rejects_unknown_fields_at_every_level() -> None:
    with pytest.raises(schema.ToolsSchemaError, match="unknown field"):
        schema.parse_tools_json_bytes(b'{"version": 1, "tools": [], "extra": 1}')

    with pytest.raises(schema.ToolsSchemaError, match="unknown field"):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(extra=True)))

    with pytest.raises(schema.ToolsSchemaError, match="unknown field"):
        schema.parse_tools_json_bytes(
            _manifest_bytes(
                _valid_tool(
                    upstream={
                        "class": "tailscale_http",
                        "url": "http://100.64.0.10:7878",
                        "extra": "nope",
                    }
                )
            )
        )

    with pytest.raises(schema.ToolsSchemaError, match="unknown field"):
        schema.parse_tools_json_bytes(
            _manifest_bytes(_valid_tool(auth={"type": "none", "secret_file": "x"}))
        )


def test_rejects_booleans_as_ints_and_oversized_file() -> None:
    with pytest.raises(schema.ToolsSchemaError, match="integer"):
        schema.parse_tools_json_bytes(_manifest_bytes(version=True))

    with pytest.raises(schema.ToolsSchemaError, match="integer"):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(timeout_seconds=True)))

    with pytest.raises(schema.ToolsSchemaError, match="maximum size"):
        schema.parse_tools_json_bytes(b" " * (schema.MAX_TOOLS_JSON_BYTES + 1))


@pytest.mark.parametrize("bad_char", ["\x00", "\r", "\n", "\x1f", "\x7f"])
def test_rejects_control_chars_in_strings(bad_char: str) -> None:
    with pytest.raises(schema.ToolsSchemaError, match="control"):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(name=f"a{bad_char}b")))


# ---------------------------------------------------------------------------
# Cardinality, naming, timeouts, methods, paths
# ---------------------------------------------------------------------------


def test_rejects_more_than_32_tools_and_duplicate_names() -> None:
    too_many = [_valid_tool(name=f"tool-{i}") for i in range(33)]
    with pytest.raises(schema.ToolsSchemaError, match="exceeds maximum of 32"):
        schema.parse_tools_json_bytes(_manifest_bytes(*too_many))

    with pytest.raises(schema.ToolsSchemaError, match="Duplicate tool name"):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(), _valid_tool()))


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "-leading",
        "UpperCase",
        "under_score",
        "has.dot",
        "a" * 33,
        "envoy-proxy",
        "anthropic",
        "github",
        "syn-platform",
    ],
)
def test_rejects_invalid_and_reserved_tool_names(bad_name: str) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(name=bad_name)))


@pytest.mark.parametrize("bad_timeout", [0, -1, 121, 30.5, "30", True, False])
def test_rejects_invalid_timeout_seconds(bad_timeout: object) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(timeout_seconds=bad_timeout)))


@pytest.mark.parametrize(
    "bad_methods",
    [
        [],
        ["get"],
        ["CONNECT"],
        ["TRACE"],
        ["GET", "GET"],
        ["PROPFIND"],
    ],
)
def test_rejects_invalid_allowed_methods(bad_methods: list[str]) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(allowed_methods=bad_methods)))


@pytest.mark.parametrize(
    "bad_paths",
    [
        [],
        ["v1/jobs"],
        ["/v1/jobs/"],
        ["/v1//jobs"],
        ["/v1/./jobs"],
        ["/v1/../admin"],
        ["/v1%2fjobs"],
        ["/v1/jobs?a=1"],
        ["/v1/jobs#frag"],
        ["/v1\\jobs"],
        ["/v1/jobs", "/v1/jobs"],
        [f"/p{i}" for i in range(33)],
    ],
)
def test_rejects_invalid_allowed_paths(bad_paths: list[str]) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(_manifest_bytes(_valid_tool(allowed_paths=bad_paths)))


# ---------------------------------------------------------------------------
# Destination classes & SSRF / URL hygiene
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://100.64.0.10:7878",
        "http://100.64.0.10",
        "http://100.64.0.10:0",
        "http://100.64.0.10:65536",
        "http://100.64.0.10:080",
        "http://0144.64.0.10:7878",
        "http://0x64.64.0.10:7878",
        "http://100.064.0.10:7878",
        "http://100.64.10:7878",
        "http://100.63.255.255:7878",
        "http://100.128.0.0:7878",
        "http://127.0.0.1:7878",
        "http://10.0.0.1:7878",
        "http://169.254.169.254:80",
        "http://user:pass@100.64.0.10:7878",
        "http://100.64.0.10:7878/v1",
        "http://100.64.0.10:7878?",
        "http://100.64.0.10:7878#frag",
        "http://100.64.0.10:7878:80",
        "http://[::1]:7878",
    ],
)
def test_tailscale_http_rejects_invalid_or_out_of_range_urls(bad_url: str) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(
            _manifest_bytes(_valid_tool(upstream={"class": "tailscale_http", "url": bad_url}))
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.example.com",
        "https://93.184.216.34",
        "https://100.64.0.10:443",
        "https://[::1]",
        "https://localhost",
        "https://api",
        "https://redis",
        "https://minio",
        "https://gateway",
        "https://service.local",
        "https://service.internal",
        "https://foo.localhost",
        "https://1.0.0.127.in-addr.arpa",
        "https://tool.syn",
        "https://build.tool.syn",
        "https://api.example.com.",
        "https://user:pass@api.example.com",
        "https://api.example.com/v1",
        "https://api.example.com?x=1",
        "https://api.example.com#frag",
        "https://api.example.com:0443",
    ],
)
def test_public_https_rejects_invalid_or_private_hostnames(bad_url: str) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(
            _manifest_bytes(_valid_tool(upstream={"class": "public_https", "url": bad_url}))
        )


def test_public_https_dns_check_accepts_public_and_rejects_non_public() -> None:
    manifest = schema.parse_tools_json_bytes(
        _manifest_bytes(
            _valid_tool(
                name="public-api",
                upstream={"class": "public_https", "url": "https://api.example.com"},
            )
        )
    )
    tool = manifest.tools[0]

    assert schema.validate_public_https_dns(
        tool, resolver=lambda _h, _p: ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    ) == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")

    for bad_addrs in (
        [],
        ["2606:2800:220:1:248:1893:25c8:1946"],  # no IPv4 for V4_ONLY
        ["10.0.0.5"],
        ["172.16.0.1"],
        ["192.168.1.1"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["100.64.0.10"],
        ["::1"],
        ["fc00::1"],
        ["fd12:3456::1"],
        ["fe80::1"],
        ["::ffff:10.0.0.1"],
        ["93.184.216.34", "169.254.169.254"],  # mixed public + IMDS must reject
    ):
        with pytest.raises(schema.ToolsSchemaError):
            schema.validate_public_https_dns(tool, resolver=lambda _h, _p, a=bad_addrs: a)

    def _boom(_h: str, _p: int) -> list[str]:
        raise OSError("NXDOMAIN")

    with pytest.raises(schema.ToolsSchemaError, match="DNS resolution failed"):
        schema.validate_public_https_dns(tool, resolver=_boom)


# ---------------------------------------------------------------------------
# Auth headers & secret_file handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_header",
    [
        "host",
        "cookie",
        "connection",
        "content-length",
        "transfer-encoding",
        "x-forwarded-host",
        "x-forwarded-for",
        "x-real-ip",
        "x-envoy-internal",
        "x-syn-tools-generation",
        "x-syn-workspace-ingress",
        "custom-token",  # missing x- prefix
        "x-" + "a" * 63,  # > 64 chars
    ],
)
def test_rejects_reserved_or_invalid_auth_header_names(bad_header: str) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(
            _manifest_bytes(
                _valid_tool(
                    auth={
                        "type": "header",
                        "header_name": bad_header,
                        "secret_file": "my-secret",
                    }
                )
            )
        )


@pytest.mark.parametrize("bad_secret_file", ["", ".", "..", "../escape", "a/b", "a b", "bad$name"])
def test_rejects_invalid_secret_file_basenames(bad_secret_file: str) -> None:
    with pytest.raises(schema.ToolsSchemaError):
        schema.parse_tools_json_bytes(
            _manifest_bytes(_valid_tool(auth={"type": "bearer", "secret_file": bad_secret_file}))
        )


def test_load_tool_secret_reads_regular_file_and_detects_broad_perms(tmp_path: Path) -> None:
    secret_path = tmp_path / "build-service"
    secret_path.write_text("s3cr3t-token-value\n", encoding="utf-8")
    secret_path.chmod(0o600)

    loaded = schema.load_tool_secret(tmp_path, "build-service")
    assert loaded.value == "s3cr3t-token-value"
    assert loaded.insecure_permissions is False
    assert "s3cr3t-token-value" not in repr(loaded)

    secret_path.chmod(0o644)
    loaded_wide = schema.load_tool_secret(tmp_path, "build-service")
    assert loaded_wide.insecure_permissions is True


def test_load_tool_secret_rejects_symlink_fifo_dir_oversized_and_control_chars(
    tmp_path: Path,
) -> None:
    # Missing
    with pytest.raises(schema.SecretLoadError) as exc_missing:
        schema.load_tool_secret(tmp_path, "missing")
    assert exc_missing.value.reason == "missing_secret_file"

    # Symlink (O_NOFOLLOW)
    target = tmp_path / "real-secret"
    target.write_text("top-secret", encoding="utf-8")
    link = tmp_path / "sym-secret"
    link.symlink_to(target)
    with pytest.raises(schema.SecretLoadError) as exc_sym:
        schema.load_tool_secret(tmp_path, "sym-secret")
    assert exc_sym.value.reason == "symlink_rejected"
    assert "top-secret" not in str(exc_sym.value)

    # FIFO (O_NONBLOCK must reject immediately without hanging!)
    fifo = tmp_path / "fifo-secret"
    os.mkfifo(fifo)
    with pytest.raises(schema.SecretLoadError) as exc_fifo:
        schema.load_tool_secret(tmp_path, "fifo-secret")
    assert exc_fifo.value.reason == "non_regular_file"

    # Directory
    (tmp_path / "dir-secret").mkdir()
    with pytest.raises(schema.SecretLoadError) as exc_dir:
        schema.load_tool_secret(tmp_path, "dir-secret")
    assert exc_dir.value.reason == "non_regular_file"

    # Oversized (> 4096 bytes)
    big = tmp_path / "big-secret"
    big.write_bytes(b"a" * 4097)
    with pytest.raises(schema.SecretLoadError) as exc_big:
        schema.load_tool_secret(tmp_path, "big-secret")
    assert exc_big.value.reason == "secret_too_large"

    # Empty / double newline / CRLF / NUL
    for name, content, expected_reason in (
        ("empty", b"", "empty_secret"),
        ("only-nl", b"\n", "empty_secret"),
        ("two-nl", b"abc\n\n", "control_char_in_secret"),
        ("crlf", b"abc\r\n", "control_char_in_secret"),
        ("nul", b"abc\x00def", "control_char_in_secret"),
        ("non-ascii", "tokën-秘密".encode(), "non_ascii_secret"),
        ("bad-utf8", b"\xff\xfe", "invalid_utf8"),
    ):
        (tmp_path / name).write_bytes(content)
        with pytest.raises(schema.SecretLoadError) as exc:
            schema.load_tool_secret(tmp_path, name)
        assert exc.value.reason == expected_reason
        assert "abc" not in str(exc.value)


# ---------------------------------------------------------------------------
# Path-boundary matcher
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_path", "allowed", "expected"),
    [
        ("/v1/jobs", ("/v1/jobs",), True),
        ("/v1/jobs/123", ("/v1/jobs",), True),
        ("/v1/jobs?limit=10", ("/v1/jobs",), True),
        ("/v1/jobs2", ("/v1/jobs",), False),
        ("/v1/jobs-admin", ("/v1/jobs",), False),
        ("/v1/jobs/../admin", ("/v1/jobs",), False),
        ("/v1/jobs/%2e%2e/admin", ("/v1/jobs",), False),
        ("/v1%2fjobs", ("/v1/jobs",), False),
        ("//v1/jobs", ("/v1/jobs",), False),
        ("/v1\\jobs", ("/v1/jobs",), False),
        ("/anything/here", ("/",), True),
        ("/admin", ("/v1/jobs",), False),
    ],
)
def test_path_matches_allowed_prefix(
    request_path: str, allowed: tuple[str, ...], expected: bool
) -> None:
    assert schema.path_matches_allowed_prefix(request_path, allowed) is expected


# ---------------------------------------------------------------------------
# Who may use a tool (D9)
# ---------------------------------------------------------------------------


def _with_access(**more: schema.JsonValue) -> bytes:
    tool: dict[str, schema.JsonValue] = {
        "name": "docs",
        "upstream": {"class": "public_https", "url": "https://docs.example.com"},
        "allowed_paths": ["/v1"],
        "allowed_methods": ["GET"],
        "timeout_seconds": 10,
        "auth": {"type": "none"},
    }
    return json.dumps({"version": 1, "tools": [tool | more]}).encode()


def test_access_is_the_workspaces_if_nothing_is_said() -> None:
    accesses = [
        schema.parse_tools_json_bytes(_with_access(**more)).tools[0].access
        for more in ({}, {"access": "workspace"}, {"access": "broker"})
    ]
    assert accesses == ["workspace", "workspace", "broker"]


@pytest.mark.parametrize("access", ["Broker", "brokers", "", None, True, ["broker"]])
def test_any_other_access_is_refused(access: schema.JsonValue) -> None:
    with pytest.raises(schema.ToolsSchemaError, match="access"):
        schema.parse_tools_json_bytes(_with_access(access=access))
