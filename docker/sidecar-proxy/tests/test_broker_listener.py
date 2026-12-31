"""Connectors that only the broker of a job reaches (ADR-080 D9).

What a real Envoy makes of this configuration is in ``test_envoy_wire_integration.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

_SIDECAR_DIR = Path(__file__).resolve().parents[1]
_DOCKER_DIR = Path(__file__).resolve().parents[2]
for _p in (_SIDECAR_DIR, _DOCKER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import render_envoy  # noqa: E402
import syn_tools_schema as schema  # noqa: E402

pytestmark = pytest.mark.unit

_REPO_ROOT = _DOCKER_DIR.parent
_EXT_AUTHZ = "envoy.filters.http.ext_authz"
_MARK = [
    {
        "header": {"key": "x-syn-tools-refused", "value": "1"},
        "append_action": "OVERWRITE_IF_EXISTS_OR_ADD",
    }
]


def _tool(name: str, **more: schema.JsonValue) -> dict[str, schema.JsonValue]:
    return {
        "name": name,
        "upstream": {"class": "public_https", "url": f"https://{name}.example.com"},
        "allowed_paths": ["/v1"],
        "allowed_methods": ["GET", "POST"],
        "timeout_seconds": 10,
        "auth": {"type": "bearer", "secret_file": name},
        **more,
    }


def _render(*tools: dict[str, schema.JsonValue]) -> dict[str, schema.JsonValue]:
    base = json.loads((_SIDECAR_DIR / "envoy.base.json").read_text(encoding="utf-8"))
    text = json.dumps({"version": 1, "tools": list(tools)})
    return render_envoy.render_envoy_config(
        base, schema.parse_tools_json_bytes(text.encode()), skip_dns_check=True
    )


def _listeners(config):  # type: ignore[no-untyped-def]
    return {listener["name"]: listener for listener in config["static_resources"]["listeners"]}


def _hcm(listener):  # type: ignore[no-untyped-def]
    return listener["filter_chains"][0]["filters"][0]["typed_config"]


def _hosts(listener):  # type: ignore[no-untyped-def]
    return {host["name"]: host for host in _hcm(listener)["route_config"]["virtual_hosts"]}


def _listener_header(listener):  # type: ignore[no-untyped-def]
    (config,) = (
        f["typed_config"]
        for f in _hcm(listener)["http_filters"]
        if f["name"] == "envoy.filters.http.header_mutation"
    )
    (append,) = (
        m["append"]
        for m in config["mutations"]["request_mutations"]
        if m.get("append", {}).get("header", {}).get("key") == schema.LISTENER_HEADER
    )
    # Anything else would let the value of a client stand.
    assert append["append_action"] == "OVERWRITE_IF_EXISTS_OR_ADD"
    return append["header"]["value"]


def test_a_tool_is_on_one_listener_only() -> None:
    listeners = _listeners(_render(_tool("open"), _tool("closed", access="broker")))
    workspace, broker = _hosts(listeners["http_proxy"]), _hosts(listeners["tools_broker"])
    assert "tool_open" in workspace
    assert "closed" not in json.dumps(workspace)
    # And nothing that a workspace has is on the broker's: no model API, no platform API.
    assert [*broker] == ["tool_closed", "blocked"]
    assert broker["blocked"]["domains"] == ["*"]
    assert broker["blocked"]["routes"][0]["direct_response"]["status"] == 403


def test_the_brokers_listener_has_no_port() -> None:
    listener = _listeners(_render(_tool("closed", access="broker")))["tools_broker"]
    assert listener["address"] == {
        "pipe": {"path": "/run/syn-tool-broker/broker.sock", "mode": 0o666}
    }


def test_every_listener_says_which_one_it_is() -> None:
    listeners = _listeners(_render(_tool("closed", access="broker")))
    assert _listener_header(listeners["http_proxy"]) == "workspace"
    assert _listener_header(listeners["tools_broker"]) == "broker"


def test_the_injector_is_told_and_nobody_else() -> None:
    for name, listener in _listeners(_render(_tool("closed", access="broker"))).items():
        if name not in ("http_proxy", "tools_broker"):
            continue
        hcm = _hcm(listener)
        removed = hcm["route_config"]["request_headers_to_remove"]
        assert {schema.LISTENER_HEADER, schema.DELIVERY_HEADER} <= {*removed}
        (ext_authz,) = (f for f in hcm["http_filters"] if f["name"] == _EXT_AUTHZ)
        config = ext_authz["typed_config"]
        told = config["http_service"]["authorization_request"]["allowed_headers"]["patterns"]
        assert {"exact": schema.LISTENER_HEADER} in told
        assert {"exact": schema.DELIVERY_HEADER} in told
        assert config["failure_mode_allow"] is False


def test_the_brokers_listener_is_as_hard_as_the_other() -> None:
    listeners = _listeners(_render(_tool("closed", access="broker")))
    ours, theirs = _hcm(listeners["tools_broker"]), _hcm(listeners["http_proxy"])
    differs = {key for key in ours | theirs if ours.get(key) != theirs.get(key)}
    assert differs == {"stat_prefix", "route_config", "http_filters", "local_reply_config"}
    assert [f["name"] for f in ours["http_filters"]] == [f["name"] for f in theirs["http_filters"]]
    for mine, other in zip(ours["http_filters"], theirs["http_filters"], strict=True):
        if mine["name"] != "envoy.filters.http.header_mutation":
            assert mine == other


@pytest.mark.parametrize("auth", [{"type": "none"}, {"type": "bearer", "secret_file": "closed"}])
def test_the_injector_is_asked_about_every_forwarded_request(
    auth: dict[str, schema.JsonValue],
) -> None:
    listener = _listeners(_render(_tool("closed", access="broker", auth=auth)))["tools_broker"]
    forwarded = [r for r in _hosts(listener)["tool_closed"]["routes"] if "route" in r]
    assert len(forwarded) == 1
    assert _EXT_AUTHZ not in forwarded[0]["typed_per_filter_config"]


def test_what_envoy_answers_itself_is_marked() -> None:
    listeners = _listeners(_render(_tool("open"), _tool("closed", access="broker")))
    routes = [r for h in _hosts(listeners["tools_broker"]).values() for r in h["routes"]]
    own = [r for r in routes if "direct_response" in r]
    assert sorted(r["direct_response"]["status"] for r in own) == [403, 404, 405]
    assert all(r["response_headers_to_add"] == _MARK for r in own)
    (mapper,) = _hcm(listeners["tools_broker"])["local_reply_config"]["mappers"]
    assert mapper["headers_to_add"] == _MARK
    flags = mapper["filter"]["response_flag_filter"]["flags"]
    assert flags == ["UAEX", "RL", "NR", "UH", "UF"]
    # A workspace gets no such mark.
    assert json.dumps(_MARK[0]) not in json.dumps(listeners["http_proxy"])


def test_no_service_can_say_that_envoy_refused() -> None:
    listeners = _listeners(_render(_tool("open"), _tool("closed", access="broker")))
    theirs = [render_envoy.REFUSED_HEADER]
    config = _hcm(listeners["http_proxy"])["route_config"]
    assert config["response_headers_to_remove"] == theirs
    # Here for each route that asks a service: for all of them it would also remove our own mark.
    assert "response_headers_to_remove" not in _hcm(listeners["tools_broker"])["route_config"]
    routes = [r for h in _hosts(listeners["tools_broker"]).values() for r in h["routes"]]
    assert {"route" in r for r in routes} == {True, False}
    for route in routes:
        assert route.get("response_headers_to_remove", []) == (theirs if "route" in route else [])


def test_only_the_broker_is_believed_about_the_credential() -> None:
    listeners = _listeners(_render(_tool("closed", access="broker")))
    remove = {"remove": schema.DELIVERY_HEADER}
    found = {}
    for name in ("http_proxy", "tools_broker"):
        (config,) = (
            f["typed_config"]
            for f in _hcm(listeners[name])["http_filters"]
            if f["name"] == "envoy.filters.http.header_mutation"
        )
        found[name] = config["mutations"]["request_mutations"]
    assert remove in found["http_proxy"]
    # Nothing else is let through for it.
    named = {"key": schema.LISTENER_HEADER, "value": "broker"}
    ours = [m for m in found["http_proxy"] if m != remove and "append" not in m]
    assert found["tools_broker"][:-1] == ours
    assert found["tools_broker"][-1]["append"]["header"] == named


def test_without_a_broker_tool_there_is_no_second_listener() -> None:
    assert "tools_broker" not in _listeners(_render(_tool("open")))
    said, unsaid = _tool("open", access="workspace"), _tool("open")
    assert "tools_broker" not in _listeners(_render(said))
    # The digest of tools.json is all that differs, in the whole configuration.
    plain = []
    for tool in (said, unsaid):
        raw = json.dumps({"version": 1, "tools": [tool]}).encode()
        digest = schema.parse_tools_json_bytes(raw).generation_sha256
        text = json.dumps(_render(tool))
        assert digest in text
        plain.append(json.loads(text.replace(digest, "digest")))
    assert plain[0] == plain[1]


@pytest.mark.parametrize(
    "file",
    ["docker-compose.yaml", "docker-compose.syntropic137.yaml", "docker-compose.selfhost.yaml"],
)
def test_only_envoy_and_the_api_have_the_socket(file: str) -> None:
    services = yaml.safe_load((_DOCKER_DIR / file).read_text(encoding="utf-8"))["services"]
    mounts = {
        name: volume
        for name, service in services.items()
        for volume in service.get("volumes", [])
        if "tool_broker_socket" in str(volume) or "syn-tool-broker" in str(volume)
    }
    place = Path(render_envoy.BROKER_SOCKET_PATH).parent
    assert mounts == (
        {}
        if "selfhost" in file
        else {
            "api": f"tool_broker_socket:{place}:ro",
            "envoy-proxy": f"tool_broker_socket:{place}",
        }
    )


def test_broker_and_connector_agree_on_the_place() -> None:
    source = _REPO_ROOT / "packages/syn-recipe/src/syn_recipe/jobs/http_call.py"
    text = source.read_text(encoding="utf-8")
    assert f'CONNECTORS = Path("{render_envoy.BROKER_SOCKET_PATH}")' in text
    assert f'_CONNECTOR_REFUSED = "{render_envoy.REFUSED_HEADER}"' in text
    assert f'_DELIVERY = "{schema.DELIVERY_HEADER.title()}"' in text
    entrypoint = (_SIDECAR_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    assert f"mkdir -p {Path(render_envoy.BROKER_SOCKET_PATH).parent}\n" in entrypoint
