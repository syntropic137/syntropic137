# pyright: strict
"""Build-service coordinator HTTP client and ADR-080 connector settings.

Resolves ``BS_COORDINATOR`` / ``BS_HOST`` / ``BS_AUTH`` / ``BS_TOKEN_FILE``
(or ``~/.config/bs/*``) identically to ``bs`` and issues ``DELETE`` requests
to cancel a queued/running remote job by id or ``X-Syn-Run`` tag. Stdlib only.
"""

from __future__ import annotations

import http.client
import json
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from bs_contract import RefusedArgs  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping

_MAX_BODY_BYTES: Final = 4096
_TERMINAL_STATES: Final = frozenset({"done", "failed", "cancelled"})


class RemoteCancel(StrEnum):
    NOT_NEEDED = "not_needed"
    NO_JOB = "no_job"
    CANCELLED = "cancelled"
    REMOTE_STILL_RUNNING = "remote_still_running"
    NOT_FOUND = "not_found"
    FAILED = "failed"


#: The Syntropic137 external tool connector route to the build service (ADR-080):
#: no token in the workspace, the host-side proxy injects it.
CONNECTOR_DEFAULTS: Final = {
    "BS_COORDINATOR": "http://envoy-proxy:8081",
    "BS_HOST": "build-service.tool.syn",
    "BS_AUTH": "proxy",
}


def with_connector_defaults(env: Mapping[str, str], home: Path) -> dict[str, str]:
    """The ADR-080 route unless the deployment configured a coordinator itself."""
    configured = env.get("BS_COORDINATOR", "").strip() or _read(home / ".config/bs/coordinator")
    return dict(env) if configured else {**env, **CONNECTOR_DEFAULTS}


def _host_port(host: str, port: int) -> str:
    bracketed = f"[{host}]" if ":" in host else host
    return f"{bracketed}:{port}"


def _is_terminal_conflict(body: str) -> bool:
    try:
        loaded: object = json.loads(body)
    except ValueError:
        loaded = None
    if isinstance(loaded, dict):
        obj = cast("Mapping[str, object]", loaded)
        state = obj.get("state")
        if isinstance(state, str) and state.lower() in _TERMINAL_STATES:
            return True
        text = str(obj.get("detail") or obj.get("error") or body).lower()
    else:
        text = body.lower()
    return any(f"job is {state}" in text for state in _TERMINAL_STATES)


def _parse_cancelled_count(body: str) -> int | None:
    try:
        loaded: object = json.loads(body)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    obj = cast("Mapping[str, object]", loaded)
    count = obj.get("cancelled")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    return count


@dataclass(frozen=True)
class Coordinator:
    """Where `bs` talks, read the way `bs` reads it (build-service remote.rs `service_from`)."""

    host: str
    port: int
    host_header: str | None
    bearer: str | None
    scheme: str = "http"

    @property
    def base_uri(self) -> str:
        name = self.host_header or _host_port(self.host, self.port)
        return f"{self.scheme}://{name}"

    @classmethod
    def from_env(cls, env: Mapping[str, str], home: Path) -> Coordinator:
        cfg = _Settings(env, home / ".config" / "bs")
        scheme, host, port = _address(cfg.get("BS_COORDINATOR", "coordinator"))
        return cls(host, port, cfg.get("BS_HOST", "host") or None, cfg.bearer(), scheme=scheme)

    def _delete(self, path: str, extra: Mapping[str, str], timeout_s: float) -> tuple[int, str]:
        """(HTTP status, up to 4 KiB of body); status 0 when the request never completed."""
        headers = {"Host": self.host_header or _host_port(self.host, self.port), **extra}
        if self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        conn_cls = (
            http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        )
        conn: http.client.HTTPConnection | None = None
        try:
            conn = conn_cls(self.host, self.port, timeout=timeout_s)
            conn.request("DELETE", path, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(_MAX_BODY_BYTES).decode("utf-8", "replace").strip()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return 0, f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                conn.close()

    def cancel(self, job_id: str, timeout_s: float = 15.0) -> tuple[RemoteCancel, str]:
        status, body = self._delete(f"/v1/jobs/{job_id}", {}, timeout_s)
        if status in (200, 202, 204):
            return RemoteCancel.CANCELLED, body
        if status == 409:
            if _is_terminal_conflict(body):
                return RemoteCancel.NOT_NEEDED, body
            return RemoteCancel.REMOTE_STILL_RUNNING, body
        if status == 404:
            return RemoteCancel.NOT_FOUND, body
        return RemoteCancel.FAILED, f"HTTP {status}: {body}"

    def cancel_run(self, run_tag: str, timeout_s: float = 15.0) -> tuple[RemoteCancel, str]:
        """`DELETE /v1/jobs` + `X-Syn-Run`: every live job this caller submitted under the run tag."""
        status, body = self._delete("/v1/jobs", {"X-Syn-Run": run_tag}, timeout_s)
        if status == 200:
            count = _parse_cancelled_count(body)
            if count is None:
                return RemoteCancel.FAILED, f"malformed cancel_run body: {body}"
            return (RemoteCancel.CANCELLED if count > 0 else RemoteCancel.NO_JOB), body
        if status in (404, 405):
            return RemoteCancel.NO_JOB, f"coordinator has no cancel-by-run-tag (HTTP {status})"
        return RemoteCancel.FAILED, f"HTTP {status}: {body}"


@dataclass(frozen=True)
class _Settings:
    """`$BS_*`, else the file under ~/.config/bs, exactly as `bs` resolves them."""

    env: Mapping[str, str]
    cfg: Path

    def get(self, name: str, file: str) -> str:
        return self.env.get(name, "").strip() or _read(self.cfg / file)

    def bearer(self) -> str | None:
        mode = self.get("BS_AUTH", "auth") or "token"
        if mode == "proxy":
            return None
        if mode != "token":
            raise RefusedArgs(f"unsupported BS_AUTH mode: {mode!r} (expected 'token' or 'proxy')")
        token_path = Path(self.env.get("BS_TOKEN_FILE", "").strip() or self.cfg / "token")
        token = _read(token_path)
        if not token:
            raise RefusedArgs(f"no readable build-service token at {token_path}")
        return token


def _address(addr: str) -> tuple[str, str, int]:
    try:
        parts = urlsplit(addr if "://" in addr else f"http://{addr}")
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            raise RefusedArgs(f"unsupported coordinator scheme: {addr!r}")
        raw_port = parts.port
        port = (443 if scheme == "https" else 80) if raw_port is None else raw_port
    except ValueError as exc:
        raise RefusedArgs(f"invalid coordinator URL: {addr!r}: {exc}") from exc
    if not addr or parts.hostname is None or port == 0:
        raise RefusedArgs(f"no readable coordinator ($BS_COORDINATOR, ~/.config/bs): {addr!r}")
    return scheme, parts.hostname, port


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""
