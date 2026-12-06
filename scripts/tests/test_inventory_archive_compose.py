"""Published deployments must keep the host-owned inventory archive (#1398)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generate_published_compose import (
    _drop_repo_only_handoffs,
    _merge_volume_mounts,
    _rewrite_paths,
    generate,
)

pytestmark = pytest.mark.unit


def test_overlay_mounts_preserve_independent_base_volumes() -> None:
    merged = _merge_volume_mounts(
        ["archive:/app/archive", "old-work:/work"],
        ["new-work:/work:ro", "logs:/logs"],
    )
    assert merged == ["archive:/app/archive", "new-work:/work:ro", "logs:/logs"]


def test_long_form_volume_mounts_merge_by_target_and_rewrite_paths() -> None:
    base_mount = {
        "type": "bind",
        "source": "../workspaces",
        "target": "/workspaces",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    tools_mount = {
        "type": "bind",
        "source": "${SYN_TOOLS_DIR:-./tools-config}",
        "target": "/etc/syn-tools",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    overlay_override = {
        "type": "bind",
        "source": "${SYN_TOOLS_DIR:-./custom-tools}",
        "target": "/etc/syn-tools",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    merged = _merge_volume_mounts([base_mount, tools_mount], [overlay_override, "logs:/logs"])
    assert len(merged) == 3
    assert merged[1] == overlay_override

    services = {"svc": {"volumes": [base_mount, "db_identity:/syn-db-identity"]}}
    _drop_repo_only_handoffs(services, {})
    assert services["svc"]["volumes"] == [base_mount]

    _rewrite_paths(services)
    assert services["svc"]["volumes"][0]["source"] == "./workspaces"

    with pytest.raises(ValueError, match="unsupported long-form volume mount type"):
        _merge_volume_mounts([{"type": "npipe", "target": "/x"}], [])


def test_published_compose_mounts_tools_config_and_isolates_secrets_to_token_injector() -> None:
    published = generate()
    envoy_vols = published["services"]["envoy-proxy"]["volumes"]
    injector_vols = published["services"]["token-injector"]["volumes"]

    envoy_targets = {v["target"]: v for v in envoy_vols if isinstance(v, dict)}
    injector_targets = {v["target"]: v for v in injector_vols if isinstance(v, dict)}

    assert "/etc/syn-tools" in envoy_targets
    assert envoy_targets["/etc/syn-tools"]["read_only"] is True
    assert envoy_targets["/etc/syn-tools"]["bind"] == {"create_host_path": False}
    assert "/run/syn-tool-secrets" not in envoy_targets

    assert "/etc/syn-tools" in injector_targets
    assert "/run/syn-tool-secrets" in injector_targets
    assert injector_targets["/run/syn-tool-secrets"]["read_only"] is True
    assert injector_targets["/run/syn-tool-secrets"]["bind"] == {"create_host_path": False}


def test_published_api_archive_is_backed_by_a_declared_persistent_volume() -> None:
    published = generate()
    api = published["services"]["api"]
    target = api["environment"]["SYN_SESSION_INVENTORY_ARCHIVE_DIR"]
    assert f"session_inventory_data:{target}" in api["volumes"]
    assert "session_inventory_data" in published["volumes"]
    assert "./workspaces:/workspaces" in api["volumes"]
