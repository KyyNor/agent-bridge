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
from agent_bridge.core.domain import ValidationError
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

    def ensure_running(self, user, *, scope="personal", redact_startup_failure=False):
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


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("directory", "stage=copy_dshbot reason=directory_access_failed errno=EACCES"),
        ("file", "stage=copy_dshbot reason=profile_read_failed errno=EACCES"),
        ("config", "stage=profile_records reason=invalid_profile_structure"),
        ("legacy_session", "stage=session_inventory reason=invalid_session_header"),
        ("zstd", "stage=session_inventory reason=invalid_zstd_frame"),
        ("node_missing", "stage=session_inventory reason=node_launch_failed errno=ENOENT"),
        ("node_signal", "node_signal=15 timed_out=False"),
        ("node_noise", "stage=session_inventory reason=node_runtime_failed"),
        ("worker_timeout", "exit_code=124 signal=None node_exit_code=None node_signal=None timed_out=True"),
        ("worker_noise", "stage=worker reason=worker_diagnostic_unavailable"),
    ],
)
def test_confirm_logs_safe_failure_and_retries(candidate_setup, monkeypatch, caplog, fault, expected):
    build, old, account = candidate_setup
    service = build(VerifiedMerge)
    secret = "synthetic-private-marker"
    if fault == "directory":
        bad = old / secret
        bad.mkdir()
        os.chown(bad, account.pw_uid, account.pw_gid)
        bad.chmod(0)
    elif fault == "file":
        bad = old / "fixture"
        bad.chmod(0)
    elif fault == "config":
        bad = old / "storages/workspace.json"
        bad.parent.mkdir()
        os.chown(bad.parent, account.pw_uid, account.pw_gid)
        bad.write_text('{"' + secret)
        os.chown(bad, account.pw_uid, account.pw_gid)
    elif fault in {"legacy_session", "zstd", "node_missing", "node_signal", "node_noise"}:
        sid = secret
        folder = old / "sessions" / profile_merge.project_key(str(old)) / sid
        folder.mkdir(parents=True)
        bad = folder / ("session.v4.jsonl.zstd" if fault == "zstd" else "session.v4.jsonl")
        bad.write_text(secret if fault == "zstd" else json.dumps({
            "type": "session", "version": 3 if fault == "legacy_session" else 4,
            "id": sid, "cwd": str(old),
        }) + "\n")
        for path in (bad, folder, folder.parent, folder.parent.parent):
            os.chown(path, account.pw_uid, account.pw_gid)
    else:
        bad = None

    class FailingLauncher(PopenDshLauncher):
        def run_once(self, **kwargs):
            if "-ISB" in kwargs["command"]:
                if fault == "worker_timeout":
                    kwargs.update(command=["/bin/sleep", "5"], timeout_seconds=0.1)
                elif fault == "worker_noise":
                    kwargs["command"] = [
                        "/bin/sh", "-c", 'printf "%s" "$1"; printf "%s" "$1" >&2; exit 1', "sh", secret,
                    ]
            return super().run_once(**kwargs)

    with monkeypatch.context() as changes:
        if fault in {"node_missing", "node_signal", "node_noise"}:
            bin_dir = old.parents[2] / "bin"
            bin_dir.mkdir()
            if fault in {"node_signal", "node_noise"}:
                executable = bin_dir / "node"
                script = "kill -TERM $$" if fault == "node_signal" else f"echo {secret} >&2; exit 1"
                executable.write_text(f"#!/bin/sh\n{script}\n")
                executable.chmod(0o755)
            changes.setenv("PATH", str(bin_dir))
        changes.setattr(service.dsh, "_launcher", FailingLauncher())
        with caplog.at_level("INFO", logger="agent_bridge.dsh.workspace_merge"):
            with pytest.raises(ValidationError, match=r"invalid_profile") as failure:
                service.confirm("alice")
    assert failure.value.status_code == 400
    records = [record.getMessage() for record in caplog.records if record.name == "agent_bridge.dsh.workspace_merge"]
    started, failed = records
    assert started.split("migration_id=")[1] == failed.split("migration_id=")[1].split()[0]
    assert expected in failed
    if fault in {"legacy_session", "zstd"}:
        assert "node_exit_code=1" in failed and "node_version=None" not in failed
    assert all(secret not in output and str(old) not in output for output in (*records, str(failure.value)))
    assert not service._receipt(service._identity("alice"), "alice").exists()
    assert (old / "fixture").read_text() == "owned by the target UID"
    if bad is not None:
        if fault in {"directory", "file"}:
            bad.chmod(0o700 if fault == "directory" else 0o600)
        else:
            assert secret in bad.read_text()
            if fault in {"legacy_session", "zstd", "node_missing", "node_signal", "node_noise"}:
                shutil.rmtree(old / "sessions")
            else:
                bad.unlink()
    caplog.clear()
    with caplog.at_level("INFO", logger="agent_bridge.dsh.workspace_merge"):
        assert service.confirm("alice") == {"state": "merged"}
    assert "dsh_merge_completed" in caplog.text
    assert started.split("migration_id=")[1] not in caplog.text
    assert (old / "fixture").is_file()


@pytest.mark.parametrize(("command_end", "reason", "outcome"), [
    ("exit 23", "candidate_exited", "exit_code=23 signal=None"),
    ("exec /bin/sleep 10", "candidate_start_timeout", "timed_out=True"),
])
def test_candidate_start_failure_has_safe_http_response(
    candidate_setup, monkeypatch, caplog, command_end, reason, outcome,
):
    from fastapi.responses import JSONResponse

    from agent_bridge.agent_workspace.service import WorkspaceRuntimeService
    from agent_bridge.core.domain import AgentBridgeError

    build, old, _ = candidate_setup
    service = build(VerifiedMerge)
    secret = "synthetic-candidate-private-output"
    candidate = service.dsh
    script = service._identity("alice").home / "candidate.sh"
    script.write_text(f"echo {secret}; {command_end}\n")
    config = {"linux_user": "nobody"}
    runtime = WorkspaceRuntimeService(
        adapter=SimpleNamespace(
            mark_env="AGENT_BRIDGE_TEST_CANDIDATE",
            display_name="Synthetic workspace",
            slug="dsh",
            config_dir=lambda identity, owner: service.profile_override(identity, owner),
            build_launch_plan=lambda **_: SimpleNamespace(
                env={}, command=["/bin/sh", str(script)],
                auth_secret=None, startup_timeout_seconds=0.7,
            ),
            stop_grace_seconds=0.25,
        ),
        paths=SimpleNamespace(run_dir=service.root.parent / "run", logs_dir=service.root.parent / "logs"),
        configs=SimpleNamespace(model_binding_for=lambda _: None),
        access=service.access, admins=set(),
        launcher=candidate._launcher, passwd_lookup=candidate._passwd_lookup,
    )
    monkeypatch.setattr(runtime, "_available_port", lambda: 1)
    monkeypatch.setattr(runtime, "_probe_port", lambda *_: False)
    app = FastAPI()

    @app.exception_handler(AgentBridgeError)
    async def domain_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    app.include_router(create_agent_workspace_routes(
        SimpleNamespace(dsh_workspace_merge=service), lambda: "alice",
    ))
    with monkeypatch.context() as changes:
        def start(user, *, redact_startup_failure=False):
            runtime._start_runtime(user, "fixture", config, redact_startup_failure=redact_startup_failure)

        changes.setattr(candidate, "ensure_running", start)
        with TestClient(app) as client, caplog.at_level("INFO"):
            response = client.post("/agent-workspace/dsh-merge", json={"confirm": True})
    assert response.status_code == 400
    assert response.json() == {"detail": f"工作台启动失败（{reason}）"}
    assert secret not in response.text and secret not in caplog.text
    failed = next(record.message for record in caplog.records if record.message.startswith("dsh_merge_failed "))
    assert f"stage=candidate_start reason={reason}" in failed and outcome in failed
    assert not runtime._state_path("personal", "alice").exists()
    assert not service._receipt(service._identity("alice"), "alice").exists()
    assert (old / "fixture").is_file()
    assert service.confirm("alice") == {"state": "merged"}

    # Direct startup callers retain the original log-tail diagnostic.
    with pytest.raises(ValidationError, match=secret):
        runtime._start_runtime("alice", "fixture", config)


def test_merge_timeout_reaps_worker_group_and_releases_lock(candidate_setup, monkeypatch, caplog):
    import shlex
    import subprocess
    import time

    from agent_bridge.agent_workspace.process_tree import process_is_zombie

    build, old, account = candidate_setup
    service = build(VerifiedMerge)
    sid = "synthetic-timeout"
    folder = old / "sessions" / profile_merge.project_key(str(old)) / sid
    folder.mkdir(parents=True)
    log = folder / "session.v4.jsonl"
    original = json.dumps({"type": "session", "version": 4, "id": sid, "cwd": str(old)}) + "\n"
    log.write_text(original)
    for path in (log, folder, folder.parent, folder.parent.parent):
        os.chown(path, account.pw_uid, account.pw_gid)

    home = service._identity("alice").home
    scripts = home / "bin"
    scripts.mkdir()
    pid_file = home / "node-pid"
    node = scripts / "node"
    real_node = shlex.quote(shutil.which("node"))
    node.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$$" > "$HOME/node-pid"\n'
        f'exec {real_node} -e "setInterval(() => {{}}, 1000)"\n'
    )
    node.chmod(0o755)

    class ShortDeadlineLauncher(PopenDshLauncher):
        def run_once(self, **kwargs):
            if "-ISB" in kwargs["command"]:
                kwargs["timeout_seconds"] = 0.8
            return super().run_once(**kwargs)

    with subprocess.Popen(
        ["/bin/sleep", "20"], user=account.pw_uid, group=account.pw_gid, start_new_session=True,
    ) as unrelated:
        try:
            with monkeypatch.context() as changes:
                changes.setenv("PATH", str(scripts))
                changes.setattr(service.dsh, "_launcher", ShortDeadlineLauncher())
                start = time.monotonic()
                with pytest.raises(ValidationError, match="invalid_profile"):
                    service.confirm("alice")
                assert time.monotonic() - start < 4
                assert "reason=worker_timeout" in caplog.text
                child = int(pid_file.read_text())
                for _ in range(30):
                    if not Path(f"/proc/{child}").exists() or process_is_zombie(child):
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("migration-owned Node subprocess survived timeout")
                assert unrelated.poll() is None
        finally:
            unrelated.terminate()
    assert log.read_text() == original
    assert not service._receipt(service._identity("alice"), "alice").exists()
    assert service.confirm("alice") == {"state": "merged"}
    assert log.read_text() == original


def test_isolated_launcher_has_deadline_when_exited_worker_leaves_pipe_open(candidate_setup):
    import time

    build, _, _ = candidate_setup
    identity = build(VerifiedMerge)._identity("alice")
    started = time.monotonic()
    result = PopenDshLauncher().run_once(
        command=["/bin/sh", "-c", "/bin/sleep 30 & printf ready"],
        env={}, cwd=identity.home, identity=identity, timeout_seconds=0.3,
        isolated_process_group=True,
    )
    assert time.monotonic() - started < 3
    assert result.timed_out and result.returncode == 124
    assert result.stdout == "ready"


def test_real_candidate_plugin_failure_has_only_safe_diagnostics(candidate_setup, monkeypatch, caplog):
    from fastapi.responses import JSONResponse

    from agent_bridge.core.domain import AgentBridgeError
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.service import DshRuntimeService

    build, old, account = candidate_setup
    service = build(VerifiedMerge)
    legacy_runtime = service.dsh
    home = service._identity("alice").home
    secret = "synthetic-candidate-plugin-secret"
    probe = home / "install-uid"
    script = home / "dsh"
    script.write_text(
        "#!/bin/sh\n"
        'test "$1" = plugin || exit 92\n'
        '/usr/bin/id -u > "$HOME/install-uid"\n'
        'mkdir -p "$DSH_HOME/profiles/web"\n'
        'printf "{}" > "$DSH_HOME/profiles/web/package.json"\n'
        'if [ "$4" = add ]; then\n'
        f'  printf "%s\\n" "{secret}-stdout"\n'
        f'  printf "%s\\n" "{secret}-stderr" >&2\n'
        '  exit 27\n'
        'fi\n'
    )
    script.chmod(0o755)
    paths = SimpleNamespace(
        run_dir=service.root.parent / "run", logs_dir=service.root.parent / "logs",
        server_config_path=service.root.parent / "server.toml",
    )
    service.configs.runtime_config_for_runtime = lambda: {"web_command": f"{script} web --port {{port}}"}
    service.configs.model_binding_for = lambda _: {}
    dsh = DshRuntimeService(
        paths=paths, configs=service.configs, access=service.access, admins=set(),
        launcher=PopenDshLauncher(), passwd_lookup=legacy_runtime._passwd_lookup,
        mcp_url="http://127.0.0.1/mcp", workspace_merge=service,
    )
    service.attach(dsh, service.bots)
    monkeypatch.setattr(dsh.adapter, "plugin_specs", lambda: [])
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: ["synthetic-bot@1.0.0"])

    app = FastAPI()

    @app.exception_handler(AgentBridgeError)
    async def domain_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    app.include_router(create_agent_workspace_routes(
        SimpleNamespace(dsh_workspace_merge=service), lambda: "alice",
    ))
    with TestClient(app) as client, caplog.at_level("INFO"):
        response = client.post("/agent-workspace/dsh-merge", json={"confirm": True})

    assert response.status_code == 400
    assert response.json() == {"detail": "工作台启动失败（candidate_plugins_failed）"}
    assert int(probe.read_text()) == account.pw_uid
    assert secret not in caplog.text and secret not in response.text
    assert str(home) not in caplog.text and str(home) not in response.text
    started, command_failed, merge_failed = [
        record.getMessage() for record in caplog.records
        if record.name == "agent_bridge.dsh.workspace_merge"
    ]
    migration_id = started.rsplit("=", 1)[1]
    assert f"migration_id={migration_id} stage=candidate_plugins reason=plugin_install_failed" in command_failed
    assert "exit_code=27 signal=None timed_out=False" in command_failed
    assert f"migration_id={migration_id} stage=candidate_plugins reason=candidate_plugins_failed" in merge_failed
    assert not dsh._state_path("personal", "alice").exists()
    assert not service._receipt(service._identity("alice"), "alice").exists()
    assert (old / "fixture").read_text() == "owned by the target UID"
    assert plugins.candidate_install_trace() is None
