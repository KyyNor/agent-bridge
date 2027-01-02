"""Kettu 托管目录的故障恢复及目录 fd 边界。"""
import json
import os
import stat

import pytest

from agent_bridge.agent_workspace import kettu_injection, kettu_paths
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.core.domain import ValidationError


def inject(root):
    identity = LinuxIdentity("u", uid=os.getuid(), gid=os.getgid(), home=root.parent)
    return kettu_injection.apply_kettu_capability_injection(
        config_dir=root, identity=identity, profile_key="safe", mcp_url="http://localhost/mcp",
        capability_token="fake-test-capability",
    )


@pytest.mark.parametrize("target", ["pi-agent/mcp.json", "dsh-home/cordis.patch.yml", "capability", "capability/opencode/state"])
def test_symlink_during_cleanup_keeps_marker_and_never_follows(tmp_path, target):
    root = tmp_path / "kettu"
    root.mkdir()
    inject(root)
    managed = root / ".agent-bridge"
    marker = managed / "kettu-managed-state.json"
    path = managed / target
    old = tmp_path / "saved"
    path.rename(old)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "sentinel"
    victim.write_text("private")
    path.symlink_to(outside)
    with pytest.raises(ValidationError):
        kettu_injection.restore_kettu_injections(root)
    assert "capability" in json.loads(marker.read_text())
    assert victim.read_text() == "private"
    path.unlink()
    old.rename(path)
    kettu_injection.restore_kettu_injections(root)
    assert not marker.exists()


@pytest.mark.parametrize("action", ["read_text_file", "write_text_file"])
def test_cleanup_failure_and_retry(tmp_path, monkeypatch, action):
    root = tmp_path / "kettu"
    root.mkdir()
    inject(root)
    marker = root / ".agent-bridge/kettu-managed-state.json"
    original = getattr(kettu_paths, action)
    def fail(base, rel, *args, **kwargs):
        if rel[-1] == "cordis.patch.yml":
            raise PermissionError("denied")
        return original(base, rel, *args, **kwargs)
    with monkeypatch.context() as mock:
        mock.setattr(kettu_paths, action, fail)
        with pytest.raises(PermissionError):
            kettu_injection.restore_kettu_injections(root)
        assert "capability" in json.loads(marker.read_text())
    kettu_injection.restore_kettu_injections(root)
    assert not marker.exists()


def test_directory_swap_during_ca_publish_and_existing_mode(tmp_path, monkeypatch):
    root = tmp_path / "kettu"
    root.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir()
    old = tmp_path / "old"
    replace = os.replace
    def swap(*args, **kwargs):
        root.rename(old)
        root.symlink_to(outside)
        replace(*args, **kwargs)
    owner = dict(uid=os.getuid(), gid=os.getgid())
    with monkeypatch.context() as mock:
        mock.setattr(os, "replace", swap)
        kettu_paths.write_ca_bundle(root / "bundle.pem", "cert", **owner)
    assert not list(outside.iterdir())
    assert stat.S_IMODE((old / "bundle.pem").stat().st_mode) == 0o600
    with pytest.raises(ValidationError):
        kettu_paths.write_ca_bundle(root / "bundle.pem", "cert", **owner)
    with pytest.raises(ValidationError):
        inject(root)
    managed = old / ".agent-bridge"
    managed.mkdir(mode=0o700)
    managed.chmod(0o750)
    inject(old)
    assert stat.S_IMODE(managed.stat().st_mode) == 0o750
    assert not list(outside.iterdir())
