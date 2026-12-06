"""Fitness function: proxy method agreement (ISS-1080, ADR-080).

Envoy and its ext_authz check server must agree on which HTTP methods are
allowed through the proxy:

1. Static routes in ``docker/sidecar-proxy/envoy.base.json`` remain
   method-agnostic (no ``:method`` condition), and ``TokenInjectorHandler``
   dispatches every ``do_<METHOD>`` by rule rather than a hardcoded list so
   pre-flights like ``HEAD /api/hello`` never fail with 501 -> 403 (#1080).
2. Rendered external tool routes (``*.tool.syn``, ADR-080) and
   ``token_injector.py`` both derive their ``allowed_methods`` enforcement from
   the single shared ``docker/syn_tools_schema.py`` contract so the two halves
   cannot drift.

Standard: ADR-062 (docs/adrs/ADR-062-architectural-fitness-function-standard.md)
"""

from __future__ import annotations

import functools
import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

#: Envoy's ``:method`` pseudo-header, the only way a route can filter on method.
METHOD_HEADER = ":method"

#: Methods a route match could name. Not exhaustive by design: the assertion
#: for static routes is "no method condition at all", not "not these".
_SAMPLE_METHODS = ("GET", "POST", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE", "TRACE")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_module(name: str, path: Path) -> ModuleType:
    docker_dir = str(_repo_root() / "docker")
    if docker_dir not in sys.path:
        sys.path.insert(0, docker_dir)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _iter_route_matches(config: dict[str, object]) -> Iterator[tuple[str, dict[str, object]]]:
    """Yield ``(virtual host name, route match)`` for every route in an Envoy config."""
    static_resources = config.get("static_resources")
    assert isinstance(static_resources, dict)
    for listener in static_resources.get("listeners", []):
        for filter_chain in listener.get("filter_chains", []):
            for filt in filter_chain.get("filters", []):
                route_config = filt.get("typed_config", {}).get("route_config", {})
                for vhost in route_config.get("virtual_hosts", []):
                    name = vhost.get("name", "<unnamed>")
                    for route in vhost.get("routes", []):
                        yield name, route.get("match", {})


@functools.cache
def _injector_module() -> ModuleType:
    """Load ``token_injector.py`` with ``docker/`` on ``sys.path``."""
    return _load_module(
        "token_injector_fitness",
        _repo_root() / "docker" / "token-injector" / "token_injector.py",
    )


@functools.cache
def _renderer_module() -> ModuleType:
    """Load ``render_envoy.py`` with ``docker/`` on ``sys.path``."""
    return _load_module(
        "render_envoy_fitness",
        _repo_root() / "docker" / "sidecar-proxy" / "render_envoy.py",
    )


def _handler_instance() -> object:
    """A handler that has never touched a socket."""
    handler_cls: type = _injector_module().TokenInjectorHandler
    return handler_cls.__new__(handler_cls)


@pytest.mark.architecture
def test_envoy_static_routes_declare_no_method_condition() -> None:
    """No static route in envoy.base.json may filter on ``:method``."""
    envoy_base = _repo_root() / "docker" / "sidecar-proxy" / "envoy.base.json"
    config = json.loads(envoy_base.read_text(encoding="utf-8"))
    matches = list(_iter_route_matches(config))
    assert matches, "Could not parse any route matches from envoy.base.json"

    restricted = [
        (vhost, header)
        for vhost, match in matches
        for header in match.get("headers", [])
        if header.get("name", "").lower() == METHOD_HEADER
    ]

    assert not restricted, (
        f"envoy.base.json static routes now filter on {METHOD_HEADER}: {restricted}. "
        "Static routes are method-agnostic across Envoy and token_injector.py (#1080). "
        "Per-tool method restrictions belong exclusively in syn_tools_schema.py / tools.json."
    )


@pytest.mark.architecture
@pytest.mark.parametrize("method", _SAMPLE_METHODS)
def test_injector_can_answer_every_method(method: str) -> None:
    """``http.server`` resolves ``do_<METHOD>`` on the instance; so do we."""
    handler = _handler_instance()

    assert hasattr(handler, f"do_{method}"), (
        f"The token injector cannot answer {method}. http.server replies 501, "
        "and envoy turns a 5xx from the check server into a bodyless 403 for "
        "the agent (#1080)."
    )


@pytest.mark.architecture
def test_injector_answers_methods_by_rule_not_by_list() -> None:
    """A method nobody has enumerated must dispatch too."""
    handler = _handler_instance()

    assert hasattr(handler, "do_PROPFIND"), (
        "The injector resolves methods from a list rather than a rule. Static "
        "routes accept any method, so dispatch must remain rule-based."
    )
    assert not hasattr(handler, "not_a_request_method"), (
        "Attributes outside the do_ dispatch prefix must still raise "
        "AttributeError - a handler that answers to any name at all would "
        "pass the assertion above while hiding real typos."
    )


@pytest.mark.architecture
def test_external_tool_method_rules_share_single_schema_contract() -> None:
    """Rendered Envoy tool routes and token_injector.py both use syn_tools_schema.py."""
    renderer = _renderer_module()
    injector = _injector_module()

    # Both modules must import load_tools_manifest from the exact same shared schema.
    assert renderer.load_tools_manifest.__module__ == "syn_tools_schema"
    assert injector.load_tools_manifest.__module__ == "syn_tools_schema"

    base_config = json.loads(
        (_repo_root() / "docker" / "sidecar-proxy" / "envoy.base.json").read_text(encoding="utf-8")
    )
    schema = sys.modules["syn_tools_schema"]
    manifest = schema.parse_tools_json_bytes(
        json.dumps(
            {
                "version": 1,
                "tools": [
                    {
                        "name": "sample-tool",
                        "upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878"},
                        "allowed_paths": ["/v1/health"],
                        "allowed_methods": ["GET", "POST"],
                        "timeout_seconds": 15,
                        "auth": {"type": "none"},
                    }
                ],
            }
        ).encode("utf-8")
    )
    rendered = renderer.render_envoy_config(base_config, manifest, skip_dns_check=True)
    tool_matches = [
        match for vhost, match in _iter_route_matches(rendered) if vhost == "tool_sample-tool"
    ]
    method_headers = [
        header
        for match in tool_matches
        for header in match.get("headers", [])
        if header.get("name", "").lower() == METHOD_HEADER
    ]
    assert len(method_headers) == 1
    assert method_headers[0]["string_match"]["safe_regex"]["regex"] == "^(GET|POST)$"
