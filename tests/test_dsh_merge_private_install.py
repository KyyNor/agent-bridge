"""Real UID-boundary coverage. Run as root in an isolated Linux environment."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.agent_workspace.launcher import PopenDshLauncher
from agent_bridge.api.routes.agent_workspace import create_agent_workspace_routes
from agent_bridge.dsh import profile_merge
from agent_bridge.dsh.workspace_merge import DshWorkspaceMerge, PersonalDshRuntime

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or shutil.which("node") is None,
    reason="requires an isolated Linux root runner and Node",
)


class CandidateRuntime:
    _launcher = PopenDshLauncher()
    _require_user_id = staticmethod(str)

    def __init__(self, service, account, home, slug):
        self.service = service
        self.adapter = SimpleNamespace(slug=slug)
        self._passwd_lookup = lambda _: SimpleNamespace(
            pw_uid=account.pw_uid, pw_gid=account.pw_gid, pw_dir=str(home),
        )

    def _state_path(self, scope, user):
        return self.service.root.parent / f"{self.adapter.slug}.json"

    _log_path = _state_path

    def _read_state(self, scope, user):
        path = self._state_path(scope, user)
        return json.loads(path.read_text()) if path.exists() else None

    def ensure_running(self, user, *, scope="personal"):
        identity = self.service._identity(user)
        root = self.service.profile_override(identity, user) or self.service._profile(identity, "dsh", user)
        self._state_path(scope, user).write_text(json.dumps({
            "config_dir": str(root), "unified_dsh_web": True,
        }))
        return {"config_dir": str(root)}

    def stop_runtime(self, user, *, scope="personal"):
        self._state_path(scope, user).unlink(missing_ok=True)
        return {"stopped": True}


class VerifiedMerge(DshWorkspaceMerge):
    def _verify_bots(self, user):
        stage = self.profile_override(self._identity(user), user)
        assert (stage / "agent-bridge-relocated-attachments.mjs").is_file()


class InterruptedMerge(VerifiedMerge):
    def _verify_bots(self, user):
        super()._verify_bots(user)
        os._exit(73)


@pytest.fixture
def candidate_setup(tmp_path):
    account = pwd.getpwnam("nobody")
    # Test parent's private path must not be inherited by the synthetic user home.
    with tempfile.TemporaryDirectory(prefix="dsh-uid-regression-", dir="/tmp") as directory:
        home = Path(directory)
        old = home / ".config/dshbot/alice"
        old.mkdir(parents=True)
        data = old / "fixture"
        data.write_text("owned by the target UID")
        (old / "cordis.patch.yml").write_text("# yaml must load without the Bridge venv\n- id: bots\n  config:\n    workdir: " + str(old))
        for path in (home, *home.rglob("*")):
            os.chown(path, account.pw_uid, account.pw_gid)

        def build(cls):
            store = SimpleNamespace(data_dir=tmp_path)
            access = SimpleNamespace(actor_group_key=lambda *_args, **_kw: "fixture")
            config = SimpleNamespace(group_config_for_runtime=lambda _: {"linux_user": account.pw_name})
            service = cls(store, access, config)
            service.attach(
                CandidateRuntime(service, account, home, "dsh"),
                CandidateRuntime(service, account, home, "dshbot"),
            )
            return service

        yield build, old, account


def test_confirm_from_private_install(candidate_setup, monkeypatch):
    build, old, account = candidate_setup
    private = next((p for p in Path(profile_merge.__file__).parents
                    if stat.S_IMODE(p.stat().st_mode) == 0o700
                    and Path(sys.executable).is_relative_to(p)), None)
    if private is None:
        pytest.skip("place the project under a root-only parent and install its venv there")
    # Ensure this run exercises the system fallback even if the private venv
    # was created from a public system interpreter.
    monkeypatch.setattr(sys, "_base_executable", sys.executable)
    assert str(sys.executable).startswith(str(private))
    service = build(VerifiedMerge)
    app = FastAPI()
    app.include_router(create_agent_workspace_routes(
        SimpleNamespace(dsh_workspace_merge=service), lambda: "alice",
    ))
    with TestClient(app) as client:
        response = client.post("/agent-workspace/dsh-merge", json={"confirm": True})
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "merged"
    stage = service.profile_override(service._identity("alice"), "alice")
    assert (stage / "fixture").stat().st_uid == account.pw_uid
    assert str(stage) in (stage / "cordis.patch.yml").read_text()
    assert (old / "fixture").read_text() == "owned by the target UID"
    assert stat.S_IMODE(private.stat().st_mode) == 0o700


def test_retry_after_bridge_exit_before_cutover(candidate_setup):
    build, old, _ = candidate_setup
    child = os.fork()
    if child == 0:
        build(InterruptedMerge).confirm("alice")
        os._exit(74)
    _, exit_status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(exit_status) == 73
    recovered = build(VerifiedMerge)
    interrupted = recovered.dsh._read_state("personal", "alice")
    assert interrupted and recovered.status("alice")["state"] == "confirmation_required"
    assert recovered.resolve("dshbot", "alice", "personal") is recovered.bots
    assert (old / "fixture").is_file()
    assert recovered.confirm("alice")["state"] == "merged"
    assert recovered.dsh._read_state("personal", "alice") != interrupted
    assert PersonalDshRuntime(recovered, "dshbot", recovered.bots)._runtime("alice", "personal") is recovered.dsh
