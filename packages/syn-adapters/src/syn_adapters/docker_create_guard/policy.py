"""What a container the API creates may ask the Docker daemon for (#1806).

The socket proxy filters on method and path only, so ``POST /containers/create``
reaches the daemon whatever its HostConfig says. This policy reads the body and
refuses the shapes that hand a container the host: privilege, added
capabilities, host namespaces or another container's, devices, unmasked
``/proc``, seccomp profiles that allow by default, host paths outside the
workspaces root, other containers' volumes, and images the platform does not
run. The deprecated top-level HostConfig fields some daemons still honour are
checked the same way.

It is an allowlist of what the platform's own create paths send today:

| Path | Image | HostConfig |
|---|---|---|
| workspace (agentic_isolation DockerProvider) | ``ghcr.io/agentparadise/agentic-workspace-*`` or ``SYN_WORKSPACE_DOCKER_IMAGE`` | cap-drop ALL, no-new-privileges, named seccomp/apparmor, optional ``runsc``, bind ``<workspaces root>/...:/workspace``, ``syn-capture-*`` volumes, tmpfs; for a phase with a recipe also ``<workspaces root>/.recipe-hooks/...:/opt/syn-recipe:ro`` |
| sidecar proxy (docker_sidecar_helpers) | ``syn-sidecar-proxy`` | network, memory, cpus |
| capture recovery (docker_recovery) | the workspace image, possibly as a local image ID | network none, cap-drop ALL, ``syn-capture-*`` volume, tmpfs |

Anything else passes untouched: the policy refuses named shapes, it does not
enumerate every field. To let a new shape through, extend the allowlist here
and pin it in ``tests/docker_create_guard/test_policy.py``. To let an operator
image through, set ``SYN_DOCKER_CREATE_GUARD_IMAGE_PREFIXES``. An entry ending
in ``/`` or ``-`` matches every repository it starts; any other entry matches
that repository exactly (``syn-sidecar-proxy`` allows neither
``syn-sidecar-proxy-evil`` nor the Docker Hub namespace ``syn-sidecar-proxy/x``).

The image check is a name check, so it holds only while the API cannot name an
image itself: the socket proxy refuses ``POST /images/load``,
``POST /images/{name}/tag`` and ``POST /images/create`` without ``fromImage``
(an import), so an image reaches the daemon only by pull or by the operator.

Bind sources must sit under ``SYN_WORKSPACE_HOST_DIR`` both as written and
after symlinks are resolved (the guard mounts that root read-only), and a bind
the guard cannot see is refused.

Field names are matched case-insensitively, as the daemon's Go JSON decoder
does, and an object naming one key twice, exactly or under different cases, is
refused at parse time rather than guessed at. Python keeps the last duplicate
while Go decodes every one into the same field, merging nested objects and
ignoring a later ``null``: ``"HostConfig":{"Privileged":true},"HostConfig":{}``
reads as harmless here and as privileged in the daemon.

The guard also serves ``POST /containers/{id}/exec`` (``check_exec``). The
socket proxy allows exec into any container, and the guard and the proxy both
hold the Docker socket, so one exec into either would bypass every check
above. Exec is allowed only into a container this policy could have created:
an allowlisted image, not privileged, no Docker socket mounted, and not a
Compose service (every control-plane container is one; no platform exec
target is).
"""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
"""A decoded JSON value. The create body is checked field by field, not modelled:
the daemon decodes it case-insensitively, which a model would not reproduce."""
type JsonObject = dict[str, JsonValue]

DEFAULT_IMAGE_PREFIXES: tuple[str, ...] = (
    "ghcr.io/agentparadise/agentic-workspace-",
    "ghcr.io/syntropic137/",
    "syn-sidecar-proxy",
)
DEFAULT_VOLUME_PREFIXES: tuple[str, ...] = ("syn-capture-",)

_HOST_NAMESPACE_FIELDS = (
    "NetworkMode",
    "PidMode",
    "IpcMode",
    "UTSMode",
    "UsernsMode",
    "CgroupnsMode",
)
# A container: value joins that container's namespace; joining the guard's or
# the socket proxy's PID namespace reaches the unfiltered socket via /proc.
_FOREIGN_NAMESPACE_PREFIXES = ("host", "container:")
_DEVICE_FIELDS = ("Devices", "DeviceRequests", "DeviceCgroupRules")
# Present, even empty, they replace the daemon's /proc masks; the docker CLI
# sends them empty for ``--security-opt systempaths=unconfined``.
_PROC_MASK_FIELDS = ("MaskedPaths", "ReadonlyPaths")
# Seccomp default actions that deny; any other default lets unlisted syscalls through.
_DENYING_SECCOMP_ACTIONS = frozenset(
    {
        "SCMP_ACT_ERRNO",
        "SCMP_ACT_KILL",
        "SCMP_ACT_KILL_THREAD",
        "SCMP_ACT_KILL_PROCESS",
        "SCMP_ACT_TRAP",
    }
)
_UNCONFINED_SECURITY_OPTS = frozenset(
    {
        "seccomp=unconfined",
        "seccomp:unconfined",
        "apparmor=unconfined",
        "apparmor:unconfined",
        "label=disable",
        "label:disable",
        "systempaths=unconfined",
    }
)


@dataclass(frozen=True)
class Refusal:
    """Why a create request was refused, phrased for the operator reading the CLI error."""

    reason: str


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class HostView(Protocol):
    """What the policy needs to know about the host beyond the request body."""

    def image_names(self, image_id: str) -> tuple[str, ...]:
        """A local image ID's repo tags and digests (empty when unknown)."""
        ...

    def real_path(self, path: str) -> str | None:
        """``path`` with symlinks resolved as the daemon would, or None when it does not exist."""
        ...


@dataclass(frozen=True)
class CreatePolicy:
    """The container-create allowlist. ``workspace_root`` is the HOST path workspaces live under."""

    workspace_root: str | None
    image_prefixes: tuple[str, ...] = DEFAULT_IMAGE_PREFIXES
    volume_prefixes: tuple[str, ...] = DEFAULT_VOLUME_PREFIXES

    def check(self, body: bytes, host: HostView) -> Refusal | None:
        """Return why ``body`` (a ``POST /containers/create`` payload) is refused, or None."""
        try:
            request = loads_strict(body)
            if not isinstance(request, dict):
                _refuse("the create body is not a JSON object")
            self._check_image(_field(request, "Image"), host)
            # Older daemons fall back to HostConfig fields given at the top level.
            self._check_host_config(request, host)
            host_config = _field(request, "HostConfig")
            if host_config is not None:
                if not isinstance(host_config, dict):
                    _refuse("HostConfig is not an object")
                self._check_host_config(host_config, host)
            self._check_endpoints(_field(request, "NetworkingConfig"))
        except _Refused as refused:
            return Refusal(refused.reason)
        except ValueError as exc:
            return Refusal(f"the create body is not valid JSON ({exc})")
        return None

    def check_exec(self, body: bytes, target: JsonObject | None, host: HostView) -> Refusal | None:
        """Why an exec-create ``body`` into ``target`` (the daemon's inspect of it) is refused.

        ``target`` is None when the daemon does not know the container; the
        daemon would 404 too, so that is refused rather than forwarded blind.
        """
        try:
            request = loads_strict(body)
            if not isinstance(request, dict):
                _refuse("the exec body is not a JSON object")
            _expect(_field(request, "Privileged") in (None, False), "privileged exec is refused")
            if target is None:
                _refuse("exec target is not a container the daemon knows")
            self._check_exec_target(target, host)
        except _Refused as refused:
            return Refusal(refused.reason)
        except ValueError as exc:
            return Refusal(f"the exec body is not valid JSON ({exc})")
        return None

    def _check_exec_target(self, target: JsonObject, host: HostView) -> None:
        config = target.get("Config")
        config = config if isinstance(config, dict) else {}
        labels = config.get("Labels")
        _expect(
            not (isinstance(labels, dict) and "com.docker.compose.service" in labels),
            "exec into a Compose service is refused: only containers the platform "
            "created may be exec'd into",
        )
        host_config = target.get("HostConfig")
        _expect(
            not (isinstance(host_config, dict) and host_config.get("Privileged") is True),
            "exec into a privileged container is refused",
        )
        mounts = target.get("Mounts")
        for mount in mounts if isinstance(mounts, list) else []:
            if not isinstance(mount, dict):
                continue
            for end in ("Source", "Destination"):
                path = mount.get(end)
                _expect(
                    not (isinstance(path, str) and path.rstrip("/").endswith("docker.sock")),
                    "exec into a container that mounts the Docker socket is refused",
                )
        self._check_image(config.get("Image"), host)

    def _check_image(self, image: object, host: HostView) -> None:
        if not isinstance(image, str) or image == "":
            _refuse("the create request names no image")
        candidates = host.image_names(image) if _is_image_id(image) else (image,)
        if not any(self._image_allowed(name) for name in candidates):
            _refuse(
                f"image {image!r} is not in the allowlist {list(self.image_prefixes)}; "
                "add its repository to SYN_DOCKER_CREATE_GUARD_IMAGE_PREFIXES"
            )

    def _image_allowed(self, image: str) -> bool:
        repository = image_repository(image)
        return any(_repository_matches(repository, prefix) for prefix in self.image_prefixes)

    def _check_host_config(self, host_config: Mapping[str, JsonValue], host: HostView) -> None:
        _expect(
            _field(host_config, "Privileged") in (None, False), "privileged containers are refused"
        )
        _expect(
            not _field(host_config, "CapAdd"),
            "CapAdd is refused: no platform container adds capabilities",
        )
        for name in _HOST_NAMESPACE_FIELDS:
            mode = _field(host_config, name)
            _expect(
                not (
                    isinstance(mode, str) and mode.lower().startswith(_FOREIGN_NAMESPACE_PREFIXES)
                ),
                f"{name}={mode} is refused: no platform container joins another namespace",
            )
        for name in _DEVICE_FIELDS:
            _expect(
                not _field(host_config, name),
                f"{name} is refused: no platform container maps devices",
            )
        for name in _PROC_MASK_FIELDS:
            _expect(
                _field(host_config, name) is None,
                f"{name} is refused: no platform container changes the procfs masks",
            )
        for opt in _list(host_config, "SecurityOpt"):
            if not isinstance(opt, str):
                _refuse("a SecurityOpt entry is not a string")
            _expect(opt.lower() not in _UNCONFINED_SECURITY_OPTS, f"SecurityOpt {opt!r} is refused")
            _check_seccomp(opt)
        self._check_storage(host_config, host)

    def _check_storage(self, host_config: Mapping[str, JsonValue], host: HostView) -> None:
        _expect(not _field(host_config, "VolumesFrom"), "VolumesFrom is refused")
        _expect(not _field(host_config, "VolumeDriver"), "VolumeDriver is refused")
        for bind in _list(host_config, "Binds"):
            if not isinstance(bind, str):
                _refuse("a Binds entry is not a string")
            source = bind.split(":", 1)[0]
            if source.startswith("/"):
                self._check_host_path(source, host)
            else:
                self._check_volume_name(source)
        for mount in _list(host_config, "Mounts"):
            if not isinstance(mount, dict):
                _refuse("a Mounts entry is not an object")
            self._check_mount(mount, host)

    def _check_mount(self, mount: Mapping[str, JsonValue], host: HostView) -> None:
        kind = _field(mount, "Type")
        source = _field(mount, "Source")
        if kind == "bind":
            if not isinstance(source, str):
                _refuse("a bind mount has no source")
            self._check_host_path(source, host)
        elif kind == "volume":
            options = _field(mount, "VolumeOptions")
            if options is not None:
                if not isinstance(options, dict):
                    _refuse("VolumeOptions is not an object")
                _expect(not _field(options, "DriverConfig"), "a volume DriverConfig is refused")
            if source not in (None, ""):
                if not isinstance(source, str):
                    _refuse("a volume mount source is not a string")
                self._check_volume_name(source)
        else:
            _expect(kind == "tmpfs", f"mount type {kind!r} is refused")

    def _check_host_path(self, source: str, host: HostView) -> None:
        root = self.workspace_root
        if root is None:
            _refuse(
                f"bind mount of {source!r} is refused: SYN_WORKSPACE_HOST_DIR is not set for the guard"
            )
        normal_root = posixpath.normpath(root)
        _expect(".." not in source.split("/"), f"bind mount source {source!r} contains '..'")
        normal = posixpath.normpath(source)
        _expect(
            normal_root != "/" and normal.startswith(normal_root + "/"),
            f"bind mount of {source!r} is refused: only paths under {normal_root}/ may be bound",
        )
        # The API can write a symlink into the workspaces root, and the daemon
        # follows it, so the lexical check alone would let ``root/x -> /`` through.
        # TODO(#1885): the source can still be swapped for a symlink between this
        # check at create and the daemon's mount at the (unguarded) start.
        real_root = host.real_path(normal_root)
        real = host.real_path(normal)
        if real_root is None or real is None:
            _refuse(
                f"bind mount of {source!r} is refused: the guard cannot see it; mount "
                f"{normal_root} into the guard read-only at the same path"
            )
        _expect(
            real.startswith(real_root.rstrip("/") + "/"),
            f"bind mount of {source!r} is refused: it resolves to {real!r}, outside {normal_root}/",
        )

    def _check_volume_name(self, name: str) -> None:
        _expect(
            any(name.startswith(prefix) for prefix in self.volume_prefixes),
            f"volume {name!r} is refused: only {list(self.volume_prefixes)} volumes may be mounted",
        )

    def _check_endpoints(self, networking: object) -> None:
        if not isinstance(networking, dict):
            return
        endpoints = _field(networking, "EndpointsConfig")
        if isinstance(endpoints, dict):
            _expect(
                "host" not in {str(name).lower() for name in endpoints},
                "the host network is refused",
            )


def _check_seccomp(opt: str) -> None:
    """Refuse an inline seccomp profile whose default action lets syscalls through."""
    key, sep, profile = opt.partition("=")
    if not sep:
        key, sep, profile = opt.partition(":")
    if key.lower() != "seccomp" or profile.lower() in ("", "builtin"):
        return
    try:
        parsed = loads_strict(profile)
    except ValueError as exc:
        _refuse(f"a seccomp profile is not JSON ({exc})")
    if not isinstance(parsed, dict):
        _refuse("a seccomp profile is not a JSON object")
    action = _field(parsed, "defaultAction")
    _expect(
        isinstance(action, str) and action.upper() in _DENYING_SECCOMP_ACTIONS,
        f"a seccomp profile with defaultAction {action!r} is refused: it does not deny by default",
    )


def _repository_matches(repository: str, entry: str) -> bool:
    if entry.endswith(("/", "-")):
        return repository.startswith(entry)
    return repository == entry


def _unique_keys(pairs: list[tuple[str, JsonValue]]) -> JsonObject:
    seen: dict[str, str] = {}
    for key, _ in pairs:
        folded = key.casefold()
        if folded in seen:
            raise ValueError(f"key {key!r} is given more than once (also as {seen[folded]!r})")
        seen[folded] = key
    return dict(pairs)


def loads_strict(document: bytes | str) -> JsonValue:
    """``json.loads`` that refuses any object naming a key twice, exactly or case-folded.

    Go's decoder applies every duplicate, so the last-wins dict Python builds
    would not be what the daemon acts on.
    """
    value: JsonValue = json.loads(document, object_pairs_hook=_unique_keys)
    return value


def _field(obj: Mapping[str, JsonValue], name: str) -> JsonValue:
    """Read ``name`` the way Go's encoding/json does: case-insensitively."""
    folded = name.casefold()
    matches = [key for key in obj if key.casefold() == folded]
    _expect(len(matches) <= 1, f"{name} is given more than once ({matches})")
    return obj[matches[0]] if matches else None


def _list(obj: Mapping[str, JsonValue], name: str) -> list[JsonValue]:
    value = _field(obj, name)
    if value is None:
        return []
    if not isinstance(value, list):
        _refuse(f"{name} is not a list")
    return list(value)


def image_repository(image: str) -> str:
    """The repository part of an image reference: no tag, no digest."""
    name = image.split("@", 1)[0]
    colon = name.rfind(":")
    return name[:colon] if colon > name.rfind("/") else name


def _is_image_id(image: str) -> bool:
    """A local image ID, as image verification returns for a permitted local image."""
    return re.fullmatch(r"(sha256:)?[a-f0-9]{64}", image) is not None


def _expect(condition: bool, reason: str) -> None:
    if not condition:
        raise _Refused(reason)


def _refuse(reason: str) -> NoReturn:
    raise _Refused(reason)
