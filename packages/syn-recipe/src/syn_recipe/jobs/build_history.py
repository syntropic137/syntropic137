"""Ask a build service what it knows about one of its jobs. Only reads.

Speaks to the service behind the ``bs`` command line, which the example tool in
``examples/verified-builder`` calls, and finds its address and credential where ``bs`` does. The
credential goes into one request header and nowhere else: no message here repeats a setting, an
error of the HTTP library or an answer.
"""

from __future__ import annotations

import http.client
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError

from syn_recipe.loader import RecipeError
from syn_recipe.runtime.hook_dispatch import HookFailure, parse_object

if TYPE_CHECKING:
    from collections.abc import Mapping

JOB_ID = r"^[0-9a-f]{32}$"
# The service accepts results of up to 2 MiB, and adds little to them.
MOST_ANSWER_BYTES = 4 * 1024 * 1024
_TIMEOUT_S = 20.0


class SettingsError(RecipeError):
    """Nobody can be asked, because the address or the credential is missing or unusable."""


class NoAnswerError(Exception):
    """The service gave no evidence about this job. The message is in our words alone."""


class Loose(BaseModel):
    """JSON of somebody else: fields we do not know are fine, a wrong type is not."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, allow_inf_nan=False)


class Source(Loose):
    commit: str | None = None


class Counts(Loose):
    passed: int | None = None
    failed: int | None = None


class BuildResult(Loose):
    """What the worker reported. Which of it is there depends on the operation and how it ended."""

    op: str | None = None
    outcome: str | None = None
    packages: tuple[str, ...] | None = None
    cargo_args: tuple[str, ...] | None = None
    libtest_args: tuple[str, ...] | None = None
    source: Source = Source()
    counts: Counts | None = None
    # When the tests ended, in seconds since 1970, and how long that step took.
    finished_unix: float | None = None
    wall_secs: float | None = None


class BuildJob(Loose):
    """One job as the service shows it to the caller that started it."""

    job_id: str
    state: str | None = None
    # These three are what the service was asked for.
    repo: str | None = None
    sha: str | None = None
    op: str | None = None
    outcome: str | None = None
    result: BuildResult | None = None


@dataclass(frozen=True)
class History:
    """The service's own record of its jobs."""

    host: str
    port: int
    is_tls: bool
    host_header: str
    # Empty if a proxy on the way adds it.
    credential: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str], home: Path) -> History:
        """``BS_*``, else the files in ``~/.config/bs``, as ``bs`` itself reads them."""
        folder = home / ".config/bs"

        def setting(variable: str, file: str) -> str:
            return env.get(variable, "").strip() or _read(folder / file)

        is_tls, host, port = _address(setting("BS_COORDINATOR", "coordinator"))
        plain_host = f"[{host}]" if ":" in host else host
        header = setting("BS_HOST", "host") or f"{plain_host}:{port}"
        file = Path(env.get("BS_TOKEN_FILE", "") or folder / "token")
        token = _credential(setting("BS_AUTH", "auth") or "token", file)
        # Checked here, because the HTTP library repeats a header that it does not accept.
        if not (_is_plain(header) and _is_plain(token or "none")):
            msg = "the host or the credential of the build service cannot be sent in a header"
            raise SettingsError(msg)
        return cls(host, port, is_tls, header, token)

    def job(self, job_id: str) -> BuildJob:
        if not re.fullmatch(JOB_ID, job_id):
            msg = "this is no id of a job"
            raise NoAnswerError(msg)
        status, body = self._get(f"/v1/jobs/{job_id}")
        if problem := _refusal(status):
            raise NoAnswerError(problem)
        if len(body) > MOST_ANSWER_BYTES:
            msg = "the answer of the service is too long"
            raise NoAnswerError(msg)
        try:
            # First for two keys with one name, which the model would not notice.
            parse_object(body, "the answer")
            found = BuildJob.model_validate_json(body)
        except (HookFailure, ValidationError):
            msg = "the answer of the service cannot be read"
            raise NoAnswerError(msg) from None
        if found.job_id != job_id:
            msg = "the service answered about another job"
            raise NoAnswerError(msg)
        return found

    def _get(self, path: str) -> tuple[int, bytes]:
        kind = http.client.HTTPSConnection if self.is_tls else http.client.HTTPConnection
        connection = kind(self.host, self.port, timeout=_TIMEOUT_S)
        headers = {"Host": self.host_header}
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        try:
            # It follows no redirect, so the credential goes to nobody else.
            connection.request("GET", path, headers=headers)
            answer = connection.getresponse()
            return answer.status, answer.read(MOST_ANSWER_BYTES + 1)
        except (OSError, http.client.HTTPException, ValueError):
            msg = "the service did not answer"
            raise NoAnswerError(msg) from None
        finally:
            connection.close()


def _refusal(status: int) -> str:
    if status == 200:
        return ""
    if status in (404, 410):
        # It says the same for all three.
        return "the service has no such job: unknown, expired, or started by another caller"
    if status in (401, 403):
        return "the service does not accept the credential"
    return f"the service answered with HTTP status {status}"


def _is_plain(text: str) -> bool:
    return re.fullmatch(r"[!-~]+", text) is not None


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _credential(mode: str, path: Path) -> str:
    if mode == "proxy":
        return ""
    if mode != "token":
        msg = "BS_AUTH has to be token or proxy"
        raise SettingsError(msg)
    try:
        is_private = path.stat().st_mode & 0o077 == 0
    except OSError:
        is_private = True
    if not is_private:
        msg = "the file with the credential of the build service has to have mode 0600"
        raise SettingsError(msg)
    token = _read(path).partition("\n")[0].strip()
    if not token:
        msg = "no readable credential for the build service (BS_TOKEN_FILE or ~/.config/bs/token)"
        raise SettingsError(msg)
    return token


def _address(text: str) -> tuple[bool, str, int]:
    msg = "no usable address of the build service (BS_COORDINATOR or ~/.config/bs/coordinator)"
    try:
        parts = urlsplit(text if "://" in text else f"http://{text}")
        port = parts.port
    except ValueError:
        raise SettingsError(msg) from None
    usual = {"http": 80, "https": 443}.get(parts.scheme)
    # A user name or a path in it would be ignored silently.
    has_more = parts.path not in ("", "/") or re.search(r"[@?#]", text)
    if usual is None or not parts.hostname or has_more:
        raise SettingsError(msg)
    return parts.scheme == "https", parts.hostname, port or usual
