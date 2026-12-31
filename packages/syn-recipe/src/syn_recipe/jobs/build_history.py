"""Ask a build service what it knows about one of its jobs. Only reads.

Speaks to the service behind the ``bs`` command line, which the example tool in
``examples/verified-builder`` calls, and finds its address and credential where ``bs`` does. The
credential goes into one request header and nowhere else: no message here repeats a setting, an
error of the HTTP library or an answer.
"""

from __future__ import annotations

import http.client
import queue
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from syn_recipe.loader import RecipeError
from syn_recipe.runtime.hook_dispatch import HookFailure, parse_object

if TYPE_CHECKING:
    from collections.abc import Mapping

JOB_ID = r"^[0-9a-f]{32}$"
COMMIT_ID = r"^[0-9a-f]{40}$"
# No time here is longer, also since 1970. A number without a limit could not be counted.
_LONGEST_S = 1e11
# Rounded to thousandths once, when it is read. Then two that are written alike are alike, and
# ``thousandths`` can add and compare them without the errors of fractions in base two. A limit has
# to stand before this, or rounding could bring a number inside that was outside.
ROUNDED = AfterValidator(lambda seconds: round(seconds, 3))
Seconds = Annotated[float, Field(ge=-_LONGEST_S, le=_LONGEST_S), ROUNDED]
NotNegative = Annotated[float, Field(ge=0, le=_LONGEST_S), ROUNDED]
# The service accepts results of up to 2 MiB, and adds little to them.
MOST_ANSWER_BYTES = 4 * 1024 * 1024
# Of the lines around the chunks of a body, and how many may follow the last chunk.
_LONGEST_LINE, _MOST_TRAILERS = 1024, 100
# For one request as a whole, from the name of the host to the last byte.
REQUEST_LIMIT_S = 20.0
# The one form of an answer, and of a result in it, whose fields mean what is written here.
KNOWN_ANSWER, KNOWN_RESULT = 1, 1
# A shorter one could be a part of an ordinary word, and then it cannot be removed from a text.
SHORTEST_CREDENTIAL = 16


def thousandths(seconds: float) -> int:
    return round(seconds * 1000)


class SettingsError(RecipeError):
    """Nobody can be asked, because the address or the credential is missing or unusable."""


class NoAnswerError(Exception):
    """The service gave no evidence about this job. The message is in our words alone."""


class Loose(BaseModel):
    """JSON of somebody else: fields we do not know are fine, a wrong type is not."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, allow_inf_nan=False)


class Named(Loose):
    """What a job is about. The service and its workers spell some of it in more than one way."""

    job_id: str | None = None
    repo: str | None = None
    sha: str | None = None
    commit: str | None = None
    op: str | None = None
    operation: str | None = None
    state: str | None = None
    # Which try it was, and who did it.
    attempt: int | None = None
    worker: str | None = None
    # Where the caller let it run. The service does not say so today.
    place: str | None = None

    def said(self, *names: str) -> tuple[str | None, ...]:
        """The values of those names that are there, also an empty one or a null."""
        return tuple(getattr(self, name) for name in names if name in self.model_fields_set)


class Source(Loose):
    commit: str | None = None
    tree: str | None = None
    # Whether anything was there that is not in the commit.
    dirty: bool | None = None


class BuildResult(Named):
    """What the worker reported. Which of it is there depends on the operation and how it ended."""

    schema_: int | None = None
    outcome: str | None = None
    packages: tuple[str, ...] | None = None
    cargo_args: tuple[str, ...] | None = None
    libtest_args: tuple[str, ...] | None = None
    source: Source = Source()
    counts: dict[str, Annotated[int, Field(ge=0)]] | None = None
    failed: tuple[str, ...] | None = None
    tests: dict[str, str] | None = None
    unfinished_tests: tuple[str, ...] | None = None
    build_secs: NotNegative | None = None
    test_secs: NotNegative | None = None
    # What is left of the whole time.
    overhead_secs: Seconds | None = None
    crates_compiled: Annotated[int, Field(ge=0)] | None = None
    # When the tests ended, in seconds since 1970, and how long that step took.
    finished_unix: NotNegative | None = None
    wall_secs: NotNegative | None = None

    model_config = ConfigDict(alias_generator=lambda name: name.removesuffix("_"))


class BuildJob(Named):
    """One job as the service shows it to the caller that started it."""

    v: int | None = None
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
        # Checked here, because the HTTP library repeats a header that it does not accept.
        if not _is_plain(header):
            msg = "the host of the build service (BS_HOST) cannot be sent in a header"
            raise SettingsError(msg)
        file = Path(env.get("BS_TOKEN_FILE", "") or folder / "token")
        token = _credential(setting("BS_AUTH", "auth") or "token", file)
        return cls(host, port, is_tls, header, token)

    def without_credential(self, text: str) -> str:
        return text.replace(self.credential, "[removed]") if self.credential else text

    def job(self, job_id: str, limit_s: float = REQUEST_LIMIT_S) -> BuildJob:
        if not re.fullmatch(JOB_ID, job_id):
            msg = "this is no id of a job"
            raise NoAnswerError(msg)
        body = self._within(min(limit_s, REQUEST_LIMIT_S), f"/v1/jobs/{job_id}")
        try:
            # First for two keys with one name, which the model would not notice.
            parse_object(body, "the answer")
            found = BuildJob.model_validate_json(body)
        except (HookFailure, ValidationError):
            msg = "the answer of the service cannot be read"
            raise NoAnswerError(msg) from None
        if found.v != KNOWN_ANSWER:
            msg = f"the answer of the service is not in the known form, version {KNOWN_ANSWER}"
            raise NoAnswerError(msg)
        if found.job_id != job_id:
            msg = "the service answered about another job"
            raise NoAnswerError(msg)
        return found

    def _within(self, limit_s: float, path: str) -> bytes:
        """The body, or an error after ``limit_s``.

        In a thread, because a timeout of a socket starts again with every byte, and looking up
        the name of a host has none.
        """
        answers: queue.SimpleQueue[bytes | NoAnswerError] = queue.SimpleQueue()

        def ask() -> None:
            try:
                answers.put(self._get(path, limit_s))
            except NoAnswerError as err:
                answers.put(err)

        threading.Thread(target=ask, daemon=True).start()
        try:
            answer = answers.get(timeout=limit_s)
        except queue.Empty:
            msg = "the service did not answer in time"
            raise NoAnswerError(msg) from None
        if isinstance(answer, NoAnswerError):
            raise answer
        return answer

    def _get(self, path: str, limit_s: float) -> bytes:
        kind = http.client.HTTPSConnection if self.is_tls else http.client.HTTPConnection
        connection = kind(self.host, self.port, timeout=limit_s)
        headers = {"Host": self.host_header}
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        try:
            # It follows no redirect, so the credential goes to nobody else.
            connection.request("GET", path, headers=headers)
            return _whole_body(connection.getresponse())
        except (OSError, http.client.HTTPException, ValueError):
            msg = "the service did not answer, or not to the end"
            raise NoAnswerError(msg) from None
        finally:
            connection.close()


def _whole_body(answer: http.client.HTTPResponse) -> bytes:
    if problem := _refusal(answer.status):
        raise NoAnswerError(problem)
    if not answer.chunked and answer.length is None:
        # It would end wherever the connection does.
        msg = "the service does not say how long its answer is"
        raise NoAnswerError(msg)
    body = _chunks(answer.fp) if answer.chunked else answer.read(MOST_ANSWER_BYTES + 1)
    if len(body) > MOST_ANSWER_BYTES:
        msg = "the answer of the service is too long"
        raise NoAnswerError(msg)
    if not answer.chunked and answer.length:
        msg = "the answer of the service is shorter than it says"
        raise NoAnswerError(msg)
    return body


def _chunks(file: IO[bytes]) -> bytes:
    """A body in chunks, to its very last line. The HTTP library is content without that one."""
    body = b""
    while True:
        size = re.fullmatch(
            rb"([0-9a-fA-F]{1,8})[ \t]*(;[^\r\n]*)?\r\n", file.readline(_LONGEST_LINE)
        )
        if not size:
            raise http.client.IncompleteRead(body)
        length = int(size[1], 16)
        if length == 0:
            break
        if len(body) + length > MOST_ANSWER_BYTES:
            msg = "the answer of the service is too long"
            raise NoAnswerError(msg)
        chunk = file.read(length + 2)
        if len(chunk) != length + 2 or chunk[-2:] != b"\r\n":
            raise http.client.IncompleteRead(body)
        body += chunk[:-2]
    for _ in range(_MOST_TRAILERS):
        line = file.readline(_LONGEST_LINE)
        if line == b"\r\n":
            return body
        if not line.endswith(b"\r\n"):
            break
    raise http.client.IncompleteRead(body)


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
    if not _is_plain(token) or len(token) < SHORTEST_CREDENTIAL:
        msg = (
            f"the credential of the build service has less than {SHORTEST_CREDENTIAL} characters, "
            "or some that cannot be sent in a header"
        )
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
