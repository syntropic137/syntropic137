"""Shared typed schema, validator, and secret loader for External Tool Connectors (ADR-080).

Packaged into BOTH ``docker/sidecar-proxy`` and ``docker/token-injector`` via the
shared ``docker/`` build context so Envoy route rendering and ``ext_authz``
credential injection enforce the exact same contract without drift.

Stdlib-only and Python 3.10+ compatible (``sidecar-proxy`` runs Ubuntu 22.04's
system Python 3.10 while ``token-injector`` runs Python 3.12).
"""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    JsonScalar = str | int | float | bool | None
    JsonValue = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
    DnsResolver = Callable[[str, int], Sequence[str]]

SCHEMA_VERSION = 1
MAX_TOOLS_JSON_BYTES = 65_536
MAX_TOOLS_COUNT = 32
MAX_ALLOWED_PATHS = 32
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 120
MAX_SECRET_FILE_BYTES = 4_096
MAX_HEADER_NAME_LENGTH = 64

TOOL_HOST_SUFFIX = ".tool.syn"
GENERATION_HEADER = "x-syn-tools-generation"
# Which of Envoy's listeners a request came in on. Envoy overwrites it on both, so
# what a client says never counts.
LISTENER_HEADER = "x-syn-tools-listener"
BROKER_LISTENER = "broker"
# What the contract of a broker's tool says about the credential. It counts on the listener of the
# broker only, and leaves Envoy on none.
DELIVERY_HEADER = "x-syn-tools-delivery"
ABSENT_GENERATION = "none"

DEFAULT_TOOLS_DIR = Path("/etc/syn-tools")
DEFAULT_TOOLS_JSON_PATH = DEFAULT_TOOLS_DIR / "tools.json"
DEFAULT_SECRETS_DIR = Path("/run/syn-tool-secrets")

BASELINE_ALLOWED_UPSTREAM_HEADERS: frozenset[str] = frozenset(
    {
        "x-api-key",
        "authorization",
        "x-syn-execution-id",
    }
)

ALLOWED_METHODS: frozenset[str] = frozenset(
    {
        "GET",
        "HEAD",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
    }
)

RESERVED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "envoy-proxy",
        "anthropic",
        "github",
        "syn-platform",
    }
)

TAILSCALE_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")

_NON_PUBLIC_IPV4_NETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)

_NON_PUBLIC_IPV6_NETS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("ff00::/8"),
    ipaddress.IPv6Network("2001:db8::/32"),
)

FORBIDDEN_PUBLIC_HOSTNAMES: frozenset[str] = frozenset({"localhost"})
FORBIDDEN_PUBLIC_HOST_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".internal",
    ".localhost",
    ".arpa",
    ".syn",
    ".tool.syn",
)

RESERVED_AUTH_HEADERS_EXACT: frozenset[str] = frozenset(
    {
        "host",
        "cookie",
        "connection",
        "content-length",
        "transfer-encoding",
        "x-real-ip",
        "te",
        "trailer",
        "upgrade",
        "proxy-authorization",
        "proxy-connection",
        "keep-alive",
    }
)
RESERVED_AUTH_HEADER_PREFIXES: tuple[str, ...] = (
    "x-forwarded-",
    "x-envoy-",
    "x-syn-",
)

_TOOL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SECRET_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CUSTOM_HEADER_NAME_RE = re.compile(r"^x-[a-z0-9-]+$")
_SCHEME_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class ToolsSchemaError(ValueError):
    """Raised when ``tools.json`` violates the ADR-080 schema or invariants."""


class SecretLoadError(ValueError):
    """Raised when a tool's secret file cannot be loaded safely.

    Never carries secret contents in ``message`` or ``reason``.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ToolUpstream:
    upstream_class: Literal["tailscale_http", "public_https"]
    url: str
    scheme: Literal["http", "https"]
    host: str
    port: int

    @property
    def host_header(self) -> str:
        """Canonical ``Host`` header value for Envoy ``host_rewrite_literal``."""
        if (self.scheme == "http" and self.port == 80) or (
            self.scheme == "https" and self.port == 443
        ):
            return self.host
        return f"{self.host}:{self.port}"


@dataclass(frozen=True, slots=True)
class ToolAuth:
    auth_type: Literal["bearer", "header", "none"]
    header_name: str | None
    secret_file: str | None
    scheme: str | None


@dataclass(frozen=True, slots=True)
class ToolConfig:
    name: str
    upstream: ToolUpstream
    allowed_paths: tuple[str, ...]
    allowed_methods: tuple[str, ...]
    timeout_seconds: int
    auth: ToolAuth
    access: Literal["workspace", "broker"] = "workspace"

    @property
    def synthetic_host(self) -> str:
        return f"{self.name}{TOOL_HOST_SUFFIX}"

    @property
    def virtual_host_domains(self) -> tuple[str, str]:
        return (self.synthetic_host, f"{self.synthetic_host}:80")

    @property
    def cluster_name(self) -> str:
        return f"tool_{self.name}"

    @property
    def virtual_host_name(self) -> str:
        return f"tool_{self.name}"


@dataclass(frozen=True, slots=True)
class ToolsManifest:
    version: int
    tools: tuple[ToolConfig, ...]
    generation_sha256: str

    def by_synthetic_host(self) -> dict[str, ToolConfig]:
        return {tool.synthetic_host: tool for tool in self.tools}

    def custom_auth_headers(self) -> tuple[str, ...]:
        headers = {
            tool.auth.header_name
            for tool in self.tools
            if tool.auth.header_name is not None
            and tool.auth.header_name not in BASELINE_ALLOWED_UPSTREAM_HEADERS
        }
        return tuple(sorted(headers))


@dataclass(frozen=True, slots=True)
class LoadedSecret:
    """Secret read from a validated regular file. Never prints its value."""

    value: str
    insecure_permissions: bool
    mode: int

    def __repr__(self) -> str:
        return (
            f"LoadedSecret(value=<redacted>, "
            f"insecure_permissions={self.insecure_permissions!r}, mode=0o{self.mode:03o})"
        )


def has_control_chars(value: str) -> bool:
    """Return True if ``value`` contains any ASCII control character (<0x20 or 0x7f)."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _reject_control_chars(value: str, field_path: str) -> None:
    if has_control_chars(value):
        raise ToolsSchemaError(f"{field_path} must not contain ASCII control characters")


def _reject_duplicate_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    obj: dict[str, JsonValue] = {}
    for key, val in pairs:
        if has_control_chars(key):
            raise ToolsSchemaError("JSON object key must not contain ASCII control characters")
        if key in obj:
            raise ToolsSchemaError(f"Duplicate JSON key: {key!r}")
        obj[key] = val
    return obj


def _reject_non_finite_constant(token: str) -> JsonValue:
    raise ToolsSchemaError(f"Non-finite JSON number is not allowed: {token}")


def _assert_no_control_chars_recursive(value: JsonValue, field_path: str) -> None:
    if isinstance(value, str):
        _reject_control_chars(value, field_path)
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_control_chars_recursive(item, f"{field_path}[{idx}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_control_chars(key, f"{field_path}.{key}")
            _assert_no_control_chars_recursive(item, f"{field_path}.{key}")


def _expect_object(
    value: JsonValue,
    field_path: str,
    *,
    required_keys: frozenset[str],
    optional_keys: frozenset[str] = frozenset(),
) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ToolsSchemaError(f"{field_path} must be a JSON object")
    keys = set(value.keys())
    allowed = required_keys | optional_keys
    unknown = sorted(keys - allowed)
    if unknown:
        raise ToolsSchemaError(f"{field_path} has unknown field(s): {', '.join(unknown)}")
    missing = sorted(required_keys - keys)
    if missing:
        raise ToolsSchemaError(f"{field_path} missing required field(s): {', '.join(missing)}")
    return value


def _expect_strict_int(value: JsonValue, field_path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolsSchemaError(f"{field_path} must be an integer")
    return value


def _expect_str(value: JsonValue, field_path: str) -> str:
    if not isinstance(value, str):
        raise ToolsSchemaError(f"{field_path} must be a string")
    _reject_control_chars(value, field_path)
    return value


def _validate_port(raw_port: str, field_path: str) -> int:
    if not _PORT_RE.fullmatch(raw_port):
        raise ToolsSchemaError(f"{field_path} has invalid port: {raw_port!r}")
    port = int(raw_port)
    if port < 1 or port > 65535:
        raise ToolsSchemaError(f"{field_path} port must be in 1..65535 (got {port})")
    return port


def _split_authority(netloc: str, field_path: str) -> tuple[str, int | None]:
    if not netloc or any(ch.isspace() for ch in netloc):
        raise ToolsSchemaError(f"{field_path} has empty or whitespace authority")
    if "@" in netloc:
        raise ToolsSchemaError(f"{field_path} must not contain userinfo")
    if "[" in netloc or "]" in netloc:
        raise ToolsSchemaError(f"{field_path} must not use bracketed/IPv6 authority")
    colon_count = netloc.count(":")
    if colon_count > 1:
        raise ToolsSchemaError(f"{field_path} has ambiguous authority with multiple colons")
    if colon_count == 1:
        raw_host, raw_port = netloc.split(":", 1)
        if not raw_host:
            raise ToolsSchemaError(f"{field_path} has empty host")
        return raw_host, _validate_port(raw_port, field_path)
    return netloc, None


def _validate_tailscale_host(raw_host: str, field_path: str) -> str:
    try:
        ip = ipaddress.IPv4Address(raw_host)
    except ValueError as exc:
        raise ToolsSchemaError(
            f"{field_path} host must be a canonical IPv4 address in 100.64.0.0/10"
        ) from exc
    if str(ip) != raw_host:
        raise ToolsSchemaError(
            f"{field_path} host must use canonical dotted-decimal IPv4 (got {raw_host!r})"
        )
    if ip not in TAILSCALE_CGNAT_NET:
        raise ToolsSchemaError(f"{field_path} IPv4 {raw_host} is outside 100.64.0.0/10")
    return raw_host


def _validate_dns_labels(host: str, field_path: str) -> None:
    labels = host.split(".")
    if len(labels) < 2:
        raise ToolsSchemaError(
            f"{field_path} hostname must be a multi-label public DNS name (got {host!r})"
        )
    for label in labels:
        if not _DNS_LABEL_RE.fullmatch(label):
            raise ToolsSchemaError(f"{field_path} contains invalid DNS label {label!r}")
    tld = labels[-1]
    if len(tld) < 2 or tld.isdigit():
        raise ToolsSchemaError(f"{field_path} has invalid public TLD {tld!r}")


def _validate_public_hostname(raw_host: str, field_path: str) -> str:
    if not raw_host.isascii():
        raise ToolsSchemaError(f"{field_path} hostname must be ASCII")
    host = raw_host.lower()
    if len(host) > 253 or host.startswith(".") or host.endswith("."):
        raise ToolsSchemaError(f"{field_path} has invalid DNS hostname: {raw_host!r}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ToolsSchemaError(f"{field_path} must be a public DNS hostname, not an IP literal")

    if host in FORBIDDEN_PUBLIC_HOSTNAMES or any(
        host.endswith(suffix) for suffix in FORBIDDEN_PUBLIC_HOST_SUFFIXES
    ):
        raise ToolsSchemaError(f"{field_path} hostname is forbidden for public_https: {host!r}")

    _validate_dns_labels(host, field_path)
    return host


def _parse_clean_url(url: str, field_path: str) -> tuple[str, str, int | None]:
    if not url or any(ch.isspace() for ch in url):
        raise ToolsSchemaError(f"{field_path} must be a non-empty URL without whitespace")
    if any(ch in url for ch in ("?", "#", "\\")):
        raise ToolsSchemaError(
            f"{field_path} must not contain query strings, fragments, or backslashes"
        )
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ToolsSchemaError(f"{field_path} must not contain userinfo")
    if parts.query or parts.fragment:
        raise ToolsSchemaError(f"{field_path} must not contain query or fragment")
    if parts.path not in ("", "/"):
        raise ToolsSchemaError(
            f"{field_path} must not contain a base path (configure allowed_paths instead)"
        )
    raw_host, port = _split_authority(parts.netloc, field_path)
    return parts.scheme, raw_host, port


def _build_tailscale_upstream(
    url: str, scheme: str, raw_host: str, port: int | None, field_path: str
) -> ToolUpstream:
    if scheme != "http" or not url.startswith("http://"):
        raise ToolsSchemaError(f"{field_path} must use lowercase http:// scheme")
    if port is None:
        raise ToolsSchemaError(f"{field_path} must specify an explicit port 1..65535")
    host = _validate_tailscale_host(raw_host, field_path)
    return ToolUpstream(
        upstream_class="tailscale_http", url=url, scheme="http", host=host, port=port
    )


def _build_public_https_upstream(
    url: str, scheme: str, raw_host: str, port: int | None, field_path: str
) -> ToolUpstream:
    if scheme != "https" or not url.startswith("https://"):
        raise ToolsSchemaError(f"{field_path} must use lowercase https:// scheme")
    host = _validate_public_hostname(raw_host, field_path)
    effective_port = 443 if port is None else port
    return ToolUpstream(
        upstream_class="public_https",
        url=url,
        scheme="https",
        host=host,
        port=effective_port,
    )


def _validate_upstream(raw: JsonValue, field_path: str) -> ToolUpstream:
    obj = _expect_object(raw, field_path, required_keys=frozenset({"class", "url"}))
    upstream_class = _expect_str(obj["class"], f"{field_path}.class")
    url = _expect_str(obj["url"], f"{field_path}.url")

    if upstream_class not in ("tailscale_http", "public_https"):
        raise ToolsSchemaError(
            f"{field_path}.class must be 'tailscale_http' or 'public_https' "
            f"(got {upstream_class!r})"
        )
    scheme, raw_host, port = _parse_clean_url(url, f"{field_path}.url")
    if upstream_class == "tailscale_http":
        return _build_tailscale_upstream(url, scheme, raw_host, port, f"{field_path}.url")
    return _build_public_https_upstream(url, scheme, raw_host, port, f"{field_path}.url")


def _validate_single_allowed_path(item: JsonValue, field_path: str) -> str:
    path = _expect_str(item, field_path)
    if not path.startswith("/"):
        raise ToolsSchemaError(f"{field_path} must start with '/'")
    if any(ch.isspace() for ch in path):
        raise ToolsSchemaError(f"{field_path} must not contain whitespace")
    if any(ch in path for ch in ("%", "?", "#", "\\")):
        raise ToolsSchemaError(
            f"{field_path} must not contain percent-encoding, query, fragment, or '\\'"
        )
    if "//" in path:
        raise ToolsSchemaError(f"{field_path} must not contain '//'")
    if path == "/":
        return path
    if path.endswith("/"):
        raise ToolsSchemaError(f"{field_path} must not have a trailing '/'")
    if any(seg in ("", ".", "..") for seg in path.split("/")[1:]):
        raise ToolsSchemaError(f"{field_path} must not contain '.' or '..' segments")
    return path


def _validate_allowed_paths(raw: JsonValue, field_path: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ToolsSchemaError(f"{field_path} must be a non-empty list of path prefixes")
    if len(raw) > MAX_ALLOWED_PATHS:
        raise ToolsSchemaError(f"{field_path} exceeds maximum of {MAX_ALLOWED_PATHS} paths")

    seen: set[str] = set()
    result: list[str] = []
    for idx, item in enumerate(raw):
        path = _validate_single_allowed_path(item, f"{field_path}[{idx}]")
        if path in seen:
            raise ToolsSchemaError(f"{field_path} contains duplicate path: {path!r}")
        seen.add(path)
        result.append(path)
    return tuple(result)


def _validate_allowed_methods(raw: JsonValue, field_path: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ToolsSchemaError(f"{field_path} must be a non-empty list of HTTP methods")

    seen: set[str] = set()
    result: list[str] = []
    for idx, item in enumerate(raw):
        method = _expect_str(item, f"{field_path}[{idx}]")
        if method not in ALLOWED_METHODS:
            raise ToolsSchemaError(
                f"{field_path}[{idx}] method {method!r} is not in allowed set "
                f"{sorted(ALLOWED_METHODS)}"
            )
        if method in seen:
            raise ToolsSchemaError(f"{field_path} contains duplicate method: {method!r}")
        seen.add(method)
        result.append(method)
    return tuple(result)


def validate_secret_file_name(secret_file: str, field_path: str = "secret_file") -> str:
    """Validate that ``secret_file`` is a safe single-segment basename."""
    if not secret_file or secret_file in (".", "..") or not _SECRET_FILE_RE.fullmatch(secret_file):
        raise ToolsSchemaError(
            f"{field_path} must be a valid basename matching ^[A-Za-z0-9._-]+$ (not '.' or '..')"
        )
    return secret_file


def _validate_auth_header_name(raw_name: str, field_path: str) -> str:
    header_name = raw_name.lower()
    if not header_name or len(header_name) > MAX_HEADER_NAME_LENGTH:
        raise ToolsSchemaError(f"{field_path} must be 1..{MAX_HEADER_NAME_LENGTH} characters")
    if header_name in RESERVED_AUTH_HEADERS_EXACT or any(
        header_name.startswith(prefix) for prefix in RESERVED_AUTH_HEADER_PREFIXES
    ):
        raise ToolsSchemaError(f"{field_path} {header_name!r} is a reserved/internal header")
    if header_name not in ("authorization", "x-api-key") and not _CUSTOM_HEADER_NAME_RE.fullmatch(
        header_name
    ):
        raise ToolsSchemaError(
            f"{field_path} must be 'authorization', 'x-api-key', or match ^x-[a-z0-9-]+$"
        )
    return header_name


def _validate_auth(raw: JsonValue, field_path: str) -> ToolAuth:
    if not isinstance(raw, dict):
        raise ToolsSchemaError(f"{field_path} must be a JSON object")
    if "type" not in raw:
        raise ToolsSchemaError(f"{field_path} missing required field: type")
    auth_type = _expect_str(raw["type"], f"{field_path}.type")

    if auth_type == "bearer":
        obj = _expect_object(raw, field_path, required_keys=frozenset({"type", "secret_file"}))
        secret_file = validate_secret_file_name(
            _expect_str(obj["secret_file"], f"{field_path}.secret_file"),
            f"{field_path}.secret_file",
        )
        return ToolAuth(
            auth_type="bearer",
            header_name="authorization",
            secret_file=secret_file,
            scheme="Bearer",
        )

    if auth_type == "header":
        obj = _expect_object(
            raw,
            field_path,
            required_keys=frozenset({"type", "header_name", "secret_file"}),
            optional_keys=frozenset({"scheme"}),
        )
        header_name = _validate_auth_header_name(
            _expect_str(obj["header_name"], f"{field_path}.header_name"),
            f"{field_path}.header_name",
        )
        secret_file = validate_secret_file_name(
            _expect_str(obj["secret_file"], f"{field_path}.secret_file"),
            f"{field_path}.secret_file",
        )
        scheme: str | None = None
        if "scheme" in obj:
            raw_scheme = _expect_str(obj["scheme"], f"{field_path}.scheme")
            if not raw_scheme or not _SCHEME_TOKEN_RE.fullmatch(raw_scheme):
                raise ToolsSchemaError(
                    f"{field_path}.scheme must be a non-empty ASCII HTTP token without whitespace"
                )
            scheme = raw_scheme
        return ToolAuth(
            auth_type="header",
            header_name=header_name,
            secret_file=secret_file,
            scheme=scheme,
        )

    if auth_type == "none":
        _expect_object(raw, field_path, required_keys=frozenset({"type"}))
        return ToolAuth(auth_type="none", header_name=None, secret_file=None, scheme=None)

    raise ToolsSchemaError(
        f"{field_path}.type must be 'bearer', 'header', or 'none' (got {auth_type!r})"
    )


def _validate_access(raw: JsonValue, field_path: str) -> Literal["workspace", "broker"]:
    access = _expect_str(raw, field_path)
    if access not in ("workspace", "broker"):
        raise ToolsSchemaError(f"{field_path} must be 'workspace' or 'broker' (got {access!r})")
    return access


def _validate_tool(raw: JsonValue, idx: int) -> ToolConfig:
    field_path = f"tools[{idx}]"
    obj = _expect_object(
        raw,
        field_path,
        required_keys=frozenset(
            {"name", "upstream", "allowed_paths", "allowed_methods", "timeout_seconds", "auth"}
        ),
        optional_keys=frozenset({"access"}),
    )
    name = _expect_str(obj["name"], f"{field_path}.name")
    if not _TOOL_NAME_RE.fullmatch(name):
        raise ToolsSchemaError(f"{field_path}.name must match ^[a-z0-9][a-z0-9-]{{0,31}}$")
    if name in RESERVED_TOOL_NAMES:
        raise ToolsSchemaError(f"{field_path}.name {name!r} is reserved")

    upstream = _validate_upstream(obj["upstream"], f"{field_path}.upstream")
    allowed_paths = _validate_allowed_paths(obj["allowed_paths"], f"{field_path}.allowed_paths")
    allowed_methods = _validate_allowed_methods(
        obj["allowed_methods"], f"{field_path}.allowed_methods"
    )
    timeout_seconds = _expect_strict_int(obj["timeout_seconds"], f"{field_path}.timeout_seconds")
    if timeout_seconds < MIN_TIMEOUT_SECONDS or timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise ToolsSchemaError(
            f"{field_path}.timeout_seconds must be in "
            f"{MIN_TIMEOUT_SECONDS}..{MAX_TIMEOUT_SECONDS} (got {timeout_seconds})"
        )
    auth = _validate_auth(obj["auth"], f"{field_path}.auth")
    access = _validate_access(obj.get("access", "workspace"), f"{field_path}.access")
    return ToolConfig(
        name=name,
        upstream=upstream,
        allowed_paths=allowed_paths,
        allowed_methods=allowed_methods,
        timeout_seconds=timeout_seconds,
        auth=auth,
        access=access,
    )


def parse_tools_json_bytes(raw_bytes: bytes) -> ToolsManifest:
    """Parse, validate, and hash raw UTF-8 bytes of ``tools.json``."""
    if len(raw_bytes) > MAX_TOOLS_JSON_BYTES:
        raise ToolsSchemaError(
            f"tools.json exceeds maximum size of {MAX_TOOLS_JSON_BYTES} bytes "
            f"(got {len(raw_bytes)})"
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolsSchemaError("tools.json must be valid UTF-8") from exc

    try:
        parsed: JsonValue = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except ToolsSchemaError:
        raise
    except json.JSONDecodeError as exc:
        raise ToolsSchemaError(f"tools.json is not valid JSON: {exc.msg}") from exc

    _assert_no_control_chars_recursive(parsed, "$")
    root = _expect_object(parsed, "$", required_keys=frozenset({"version", "tools"}))

    version = _expect_strict_int(root["version"], "version")
    if version != SCHEMA_VERSION:
        raise ToolsSchemaError(f"Unsupported tools.json version: {version} (expected 1)")

    raw_tools = root["tools"]
    if not isinstance(raw_tools, list):
        raise ToolsSchemaError("tools must be a JSON array")
    if len(raw_tools) > MAX_TOOLS_COUNT:
        raise ToolsSchemaError(f"tools count {len(raw_tools)} exceeds maximum of {MAX_TOOLS_COUNT}")

    seen_names: set[str] = set()
    tools: list[ToolConfig] = []
    for idx, item in enumerate(raw_tools):
        tool = _validate_tool(item, idx)
        if tool.name in seen_names:
            raise ToolsSchemaError(f"Duplicate tool name: {tool.name!r}")
        seen_names.add(tool.name)
        tools.append(tool)

    digest = hashlib.sha256(raw_bytes).hexdigest()
    return ToolsManifest(version=version, tools=tuple(tools), generation_sha256=digest)


def load_tools_manifest(path: Path = DEFAULT_TOOLS_JSON_PATH) -> ToolsManifest:
    """Load and validate ``tools.json`` from disk.

    When ``path`` does not exist, returns an empty manifest with
    ``generation_sha256 == "none"`` (clean zero-tool default per ADR-080 D2).
    """
    flags = os.O_RDONLY | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return ToolsManifest(version=SCHEMA_VERSION, tools=(), generation_sha256=ABSENT_GENERATION)
    except OSError as exc:
        raise ToolsSchemaError(f"Cannot open tools manifest {path}: {exc.strerror}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ToolsSchemaError(f"tools manifest {path} must be a regular file")
        if st.st_size > MAX_TOOLS_JSON_BYTES:
            raise ToolsSchemaError(
                f"tools.json exceeds maximum size of {MAX_TOOLS_JSON_BYTES} bytes"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_TOOLS_JSON_BYTES:
                raise ToolsSchemaError(
                    f"tools.json exceeds maximum size of {MAX_TOOLS_JSON_BYTES} bytes"
                )
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
    finally:
        os.close(fd)

    return parse_tools_json_bytes(raw_bytes)


def _open_secret_fd(path: Path, safe_name: str) -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        return os.open(path, flags)
    except FileNotFoundError as exc:
        raise SecretLoadError(
            "missing_secret_file", f"secret file {safe_name!r} not found"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SecretLoadError(
                "symlink_rejected", f"secret file {safe_name!r} must not be a symlink"
            ) from exc
        if exc.errno in (errno.ENXIO, errno.EAGAIN):
            raise SecretLoadError(
                "non_regular_file", f"secret file {safe_name!r} is not a regular file"
            ) from exc
        raise SecretLoadError(
            "open_failed", f"cannot open secret file {safe_name!r} (errno={exc.errno})"
        ) from exc


def _read_regular_secret_fd(fd: int, safe_name: str) -> tuple[bytes, int]:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise SecretLoadError(
            "non_regular_file", f"secret file {safe_name!r} must be a regular file"
        )
    if st.st_size > MAX_SECRET_FILE_BYTES:
        raise SecretLoadError(
            "secret_too_large",
            f"secret file {safe_name!r} exceeds {MAX_SECRET_FILE_BYTES} bytes",
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_SECRET_FILE_BYTES:
            raise SecretLoadError(
                "secret_too_large",
                f"secret file {safe_name!r} exceeds {MAX_SECRET_FILE_BYTES} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks), stat.S_IMODE(st.st_mode)


def _decode_secret_bytes(raw: bytes, safe_name: str) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretLoadError(
            "invalid_utf8", f"secret file {safe_name!r} is not valid UTF-8"
        ) from exc
    if text.endswith("\n"):
        text = text[:-1]
    if not text:
        raise SecretLoadError("empty_secret", f"secret file {safe_name!r} is empty")
    if not text.isascii():
        raise SecretLoadError(
            "non_ascii_secret",
            f"secret file {safe_name!r} contains non-ASCII characters not valid in HTTP headers",
        )
    if has_control_chars(text):
        raise SecretLoadError(
            "control_char_in_secret",
            f"secret file {safe_name!r} contains disallowed control characters",
        )
    return text


def load_tool_secret(secrets_dir: Path, secret_file: str) -> LoadedSecret:
    """Safely read a tool secret from ``secrets_dir / secret_file`` (ADR-080 D2).

    Opens with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK``, verifies ``S_ISREG`` and
    size <= 4 KiB via ``fstat``, strips at most one trailing ``\\n``, and rejects
    empty, non-ASCII, or control-character values. Never embeds secret bytes in
    exceptions.
    """
    try:
        safe_name = validate_secret_file_name(secret_file)
    except ToolsSchemaError as exc:
        raise SecretLoadError("invalid_secret_filename", str(exc)) from exc

    fd = _open_secret_fd(secrets_dir / safe_name, safe_name)
    try:
        raw, mode = _read_regular_secret_fd(fd, safe_name)
    finally:
        os.close(fd)

    text = _decode_secret_bytes(raw, safe_name)
    return LoadedSecret(value=text, insecure_permissions=bool(mode & 0o077), mode=mode)


def format_auth_header_value(auth: ToolAuth, secret: str) -> str:
    """Format the credential header value for ``auth`` and ``secret``.

    Re-checks control characters on both scheme and secret to prevent CRLF/header
    injection even when called directly.
    """
    if auth.auth_type == "none":
        raise SecretLoadError("no_auth", "Cannot format header value for auth type 'none'")
    if not secret or not secret.isascii() or has_control_chars(secret):
        raise SecretLoadError(
            "invalid_secret", "Secret value is empty, non-ASCII, or contains control chars"
        )
    if auth.scheme is not None:
        if not auth.scheme or not _SCHEME_TOKEN_RE.fullmatch(auth.scheme):
            raise SecretLoadError("invalid_scheme", "Auth scheme contains invalid characters")
        return f"{auth.scheme} {secret}"
    return secret


def _is_global_address(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    forbidden_nets: tuple[ipaddress.IPv4Network, ...] | tuple[ipaddress.IPv6Network, ...],
) -> bool:
    if any(ip in net for net in forbidden_nets):
        return False
    return bool(
        ip.is_global
        and not any(
            (
                ip.is_private,
                ip.is_loopback,
                ip.is_link_local,
                ip.is_multicast,
                ip.is_reserved,
                ip.is_unspecified,
            )
        )
    )


def is_public_routable_ip(raw_ip: str) -> bool:
    """Return True iff ``raw_ip`` is a globally routable public IP address."""
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if isinstance(ip, ipaddress.IPv4Address):
        return _is_global_address(ip, _NON_PUBLIC_IPV4_NETS)
    return _is_global_address(ip, _NON_PUBLIC_IPV6_NETS)


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def validate_public_https_dns(
    tool: ToolConfig,
    *,
    resolver: DnsResolver | None = None,
) -> tuple[str, ...]:
    """Fail-closed startup DNS check for ``public_https`` tools (ADR-080 D3).

    Rejects startup if resolution fails, returns no global IPv4 address (Envoy
    uses ``dns_lookup_family: V4_ONLY``), or returns ANY non-global IP address.
    """
    if tool.upstream.upstream_class != "public_https":
        return ()

    resolve = _default_dns_resolver if resolver is None else resolver
    try:
        resolved = list(resolve(tool.upstream.host, tool.upstream.port))
    except OSError as exc:
        raise ToolsSchemaError(
            f"Tool {tool.name!r}: DNS resolution failed for {tool.upstream.host!r}: {exc}"
        ) from exc

    if not resolved:
        raise ToolsSchemaError(
            f"Tool {tool.name!r}: DNS resolution returned no addresses for {tool.upstream.host!r}"
        )

    ipv4_count = 0
    for addr in resolved:
        if not is_public_routable_ip(addr):
            raise ToolsSchemaError(
                f"Tool {tool.name!r}: {tool.upstream.host!r} resolved to non-public address "
                f"{addr!r} (SSRF protection)"
            )
        parsed_ip = ipaddress.ip_address(addr)
        if isinstance(parsed_ip, ipaddress.IPv4Address):
            ipv4_count += 1

    if ipv4_count == 0:
        raise ToolsSchemaError(
            f"Tool {tool.name!r}: {tool.upstream.host!r} resolved to no public IPv4 address "
            "(Envoy LOGICAL_DNS uses V4_ONLY)"
        )

    return tuple(dict.fromkeys(resolved))


def _segment_is_unsafe(seg: str) -> bool:
    if seg in (".", ".."):
        return True
    decoded = urllib.parse.unquote(seg)
    return decoded in (".", "..") or "/" in decoded or "\\" in decoded or has_control_chars(decoded)


def _prefix_matches(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix or path.startswith(f"{prefix}/")


def path_matches_allowed_prefix(raw_request_path: str, allowed_paths: tuple[str, ...]) -> bool:
    """Defense-in-depth path-boundary matcher shared by ``token-injector`` (ADR-080 D5).

    Strips the query string, rejects unnormalized/escaped traversal patterns,
    and checks exact path-boundary prefix matches (``/v1`` matches ``/v1`` and
    ``/v1/...``, never ``/v1foo``).
    """
    if not raw_request_path or has_control_chars(raw_request_path):
        return False
    if "#" in raw_request_path or "\\" in raw_request_path:
        return False

    path = raw_request_path.split("?", 1)[0]
    lowered = path.lower()
    if not path.startswith("/") or "//" in path or "%2f" in lowered or "%5c" in lowered:
        return False

    if any(_segment_is_unsafe(seg) for seg in path.split("/")[1:]):
        return False

    return any(_prefix_matches(path, prefix) for prefix in allowed_paths)
