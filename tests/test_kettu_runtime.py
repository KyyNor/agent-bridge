"""Kettu 工作台（官方原版 v0.2.4 daemon Web 模式）的适配、隔离、配对与代理测试。"""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import tempfile
import time
import types
from pathlib import Path

import pytest

from agent_bridge.agent_workspace import kettu_injection
from agent_bridge.agent_workspace.adapters.kettu import (
    KETTU_PERSONAL_PROXY_PREFIX,
    KETTU_PORT_BASE,
    KETTU_SHARED_PROXY_PREFIX,
    KettuWorkspaceAdapter,
    control_sock_bytes,
    resolve_kettu_config_dir,
)
from agent_bridge.agent_workspace.kettu_injection import (
    KETTU_CAPABILITY_ENV,
    KETTU_OFFLINE_SETTINGS,
    apply_kettu_capability_injection,
    apply_kettu_offline_settings,
    read_kettu_identity_public_key,
    restore_kettu_injections,
    restore_kettu_offline_settings,
)
from agent_bridge.agent_workspace.kettu_versions import (
    DEFAULT_KETTU_COMMAND,
    extract_kettu_pair_payload,
    normalize_kettu_command,
    redact_kettu_secrets,
)
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.process_tree import KETTU_RUNTIME_MARK_ENV
from agent_bridge.core.domain import ValidationError


# 实测 v1 direct 布局，版本字节 + 两段 32 字节。
PAIR_PAYLOAD = base64.urlsafe_b64encode(bytes([1]) + bytes(range(64))).decode().rstrip("=")
ALT_PAIR_PAYLOAD = base64.urlsafe_b64encode(bytes([1]) + b"x" * 64).decode().rstrip("=")


class FakeProcess:
    def __init__(self, pid: int, *, stdout=None) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = stdout
        self.terminated = False

    def poll(self) -> int | None:
        if self.terminated:
            return self.returncode if self.returncode is not None else -15
        return self.returncode

    def wait(self, timeout=None):
        return self.poll() if self.poll() is not None else 0


class FakeLauncher:
    def __init__(self, pid: int = 491001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.terminated: list[tuple[int, str | None]] = []
        self.pair_payload: str | None = PAIR_PAYLOAD
        self.pair_exit_code: int | None = None
        self.pair_output: str = ""

    def _is_pair(self, command) -> bool:
        return "pair" in command

    def _record(self, *, command, env, cwd, identity) -> FakeProcess:
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = int(env.get("KETTU_DIRECT_PORT") or 0)
        self.starts.append(
            {
                "pid": process.pid,
                "command": list(command),
                "env": dict(env),
                "cwd": str(cwd),
                "port": port,
                "is_pair": self._is_pair(command),
                "_process": process,
            }
        )
        return process

    def start(self, *, command, env, cwd, log_path, identity):
        process = self._record(command=command, env=env, cwd=cwd, identity=identity)
        if self._is_pair(command):
            if self.pair_exit_code is not None:
                process.returncode = self.pair_exit_code
        return process

    def start_capture(self, *, command, env, cwd, identity):
        process = self._record(command=command, env=env, cwd=cwd, identity=identity)
        if self._is_pair(command):
            if self.pair_exit_code is not None:
                process.returncode = self.pair_exit_code
            if self.pair_output:
                output = self.pair_output
            elif self.pair_payload:
                output = f"Kettu pairing link: https://kettu.sh/pair#{self.pair_payload}\n"
            else:
                output = ""
            process.stdout = io.BytesIO(output.encode("utf-8"))
        return process


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    svc = AgentBridgeService.create(wm_paths, {"root"})
    svc.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    for user_id in ("user1", "user2"):
        svc.access.create_user(actor="root", user_id=user_id)
        svc.access.set_user_group(actor="root", user_id=user_id, group_key="groupa")
    svc.governance.upsert_profile("user1", "safe", "安全平面", "", "active")
    return svc


@pytest.fixture
def home():
    import shutil

    # 使用短路径 /tmp 前缀，避免 macOS 的 pytest tmp_path 很长触发 control.sock 上限测试噪音。
    home = Path(tempfile.mkdtemp(prefix="kbh-", dir="/tmp")).resolve()
    yield home
    shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def passwd_lookup(home):
    def lookup(user: str):
        user_home = home / user
        user_home.mkdir(parents=True, exist_ok=True)
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(user_home))

    return lookup


def configure_runtime(service, *, kettu_enabled: bool = True, kettu_command: str | None = None) -> None:
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        kettu_enabled=kettu_enabled,
        **({"kettu_command": kettu_command} if kettu_command is not None else {}),
    )
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user="groupa",
        default_model="gpt-x",
        api_key="sk-secret",
    )


def install_fakes(service, passwd_lookup, monkeypatch) -> FakeLauncher:
    launcher = FakeLauncher()
    runtime = service.kettu
    runtime._launcher = launcher
    runtime._passwd_lookup = passwd_lookup
    monkeypatch.setattr(
        runtime,
        "_pid_alive",
        staticmethod(
            lambda pid: any(start["pid"] == pid and start["_process"].poll() is None for start in launcher.starts)
        ),
    )
    monkeypatch.setattr(
        runtime,
        "_probe_port",
        staticmethod(lambda port, state=None: any(int(start["port"]) == port for start in launcher.starts)),
    )
    monkeypatch.setattr(runtime, "_port_in_use", staticmethod(lambda port: False))

    def fake_terminate(pid, *, grace_seconds, mark=None):
        launcher.terminated.append((pid, mark))
        for start in launcher.starts:
            if start["pid"] == pid:
                start["_process"].terminated = True
        return True

    monkeypatch.setattr(runtime, "_terminate_pid", fake_terminate)
    return launcher


def _identity(home: Path, user: str = "groupa") -> LinuxIdentity:
    return LinuxIdentity(user=user, uid=os.getuid(), gid=os.getgid(), home=home / user)


# -- adapter 与注册表 --


def test_kettu_adapter_registered_with_isolated_identity() -> None:
    from agent_bridge.agent_workspace.adapters import ADAPTERS
    from agent_bridge.agent_workspace.scopes import WORKSPACE_AGENTS, WORKSPACE_AGENT_KETTU

    adapter = KettuWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    assert ADAPTERS[WORKSPACE_AGENT_KETTU] is KettuWorkspaceAdapter
    assert "kettu" in WORKSPACE_AGENTS
    assert adapter.slug == "kettu" and adapter.display_name == "Kettu"
    assert adapter.personal_proxy_prefix == KETTU_PERSONAL_PROXY_PREFIX
    assert adapter.shared_proxy_prefix == KETTU_SHARED_PROXY_PREFIX
    assert adapter.mark_env == KETTU_RUNTIME_MARK_ENV
    assert adapter.probe_path == "/"
    assert adapter.port_base == KETTU_PORT_BASE == 49050
    assert adapter.port_pool_size == 50
    assert adapter.supports_scope("personal") and adapter.supports_scope("shared")
    assert adapter.needs_proxy_auth() is False
    assert adapter.blocked_paths() == ()
    assert adapter.probe_auth({}) == {}
    assert adapter.filter_request_cookies("agent_bridge_admin=x; kettu=y", authority="127.0.0.1:1") is None


def test_service_registers_kettu_without_terminal_and_unique_marks(service) -> None:
    assert set(service.workspace_agents) == {"dsh", "pi", "dshbot", "orca", "kettu"}
    assert service.kettu.adapter.slug == "kettu"
    marks = [runtime.adapter.mark_env for runtime in service.workspace_runtimes.values()]
    assert len(marks) == len(set(marks))
    with pytest.raises(ValidationError, match="暂不支持网页终端"):
        service.workspace_runtime("kettu", mode="terminal")


# -- control.sock 路径上限 --


def test_config_dir_uses_stable_short_hash_when_control_sock_too_long() -> None:
    base = Path(tempfile.mkdtemp(prefix="kb-", dir="/tmp")).resolve()
    try:
        identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=base)
        short = resolve_kettu_config_dir(identity, "user1")
        assert short.name == "u-user1"
        assert control_sock_bytes(short) <= 103

        long_owner = "user-" + "x" * 80
        hashed = resolve_kettu_config_dir(identity, long_owner)
        assert resolve_kettu_config_dir(identity, hashed.name) != hashed
        assert hashed.name.startswith("h-") and len(hashed.name) == 14
        assert control_sock_bytes(hashed) <= 103
        # 稳定短哈希：相同 owner 重复解析到同一目录
        assert resolve_kettu_config_dir(identity, long_owner) == hashed
        assert stat.S_IMODE(hashed.stat().st_mode) == 0o700

        too_deep_home = base / ("d" * 45)
        too_deep = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=too_deep_home)
        with pytest.raises(ValidationError, match="103"):
            resolve_kettu_config_dir(too_deep, "user1")
    finally:
        import shutil

        shutil.rmtree(base, ignore_errors=True)


# -- 离线设置与托管注入 --


def test_offline_settings_merged_and_restore_preserves_user_changes(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"theme": "dark", "remote": {"direct": {"web": False}, "relay": True}}),
        encoding="utf-8",
    )
    identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=tmp_path)
    apply_kettu_offline_settings(config_dir=config_dir, identity=identity)
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["theme"] == "dark"
    assert settings["remote"]["direct"]["web"] is True
    assert settings["remote"]["relay"] is False
    assert settings["cloud"]["enabled"] is False
    assert settings["updates"]["automatic"] == "off"
    assert settings["initialSetup"]["done"] is True
    assert settings["onboarding"] == {"done": True, "step": "agents"}
    assert stat.S_IMODE((config_dir / "settings.json").stat().st_mode) == 0o600
    state_path = config_dir / ".agent-bridge" / "kettu-managed-state.json"
    assert state_path.exists()
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    # token/秘密不落状态
    assert "remote" in KETTU_OFFLINE_SETTINGS

    # 用户在运行期间显式修改托管键：恢复时保留该键，其余回滚
    settings["cloud"]["enabled"] = True
    (config_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    restore_kettu_injections(config_dir, uid=os.getuid(), gid=os.getgid())
    restored = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert restored["theme"] == "dark"
    assert restored["cloud"]["enabled"] is True, "用户显式修改必须保留"
    assert restored["remote"]["direct"]["web"] is False
    assert restored["remote"]["relay"] is True
    assert "initialSetup" not in restored


def test_capability_injection_and_restore_cleanup(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    config_dir.mkdir()
    identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=tmp_path)
    env = apply_kettu_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url="http://127.0.0.1:8321/mcp",
        capability_token="cap-secret-token",
    )
    assert env["PI_CODING_AGENT_DIR"].startswith(str(config_dir))
    assert env["OPENCODE_CONFIG"].startswith(str(config_dir))
    assert env["DSH_HOME"].startswith(str(config_dir))
    pi_mcp = Path(env["PI_CODING_AGENT_DIR"]) / "mcp.json"
    opencode = Path(env["OPENCODE_CONFIG"])
    assert f"${{{KETTU_CAPABILITY_ENV}}}" in pi_mcp.read_text(encoding="utf-8")
    assert f"{{env:{KETTU_CAPABILITY_ENV}}}" in opencode.read_text(encoding="utf-8")
    dsh_patch = Path(env["DSH_HOME"]) / "cordis.patch.yml"
    assert "cap-secret-token" in dsh_patch.read_text(encoding="utf-8")
    assert stat.S_IMODE(dsh_patch.stat().st_mode) == 0o600

    restore_kettu_injections(config_dir, uid=os.getuid(), gid=os.getgid())
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    assert "cap-secret-token" not in pi_mcp.read_text(encoding="utf-8")
    assert not opencode.exists()
    dsh_text = dsh_patch.read_text(encoding="utf-8") if dsh_patch.exists() else ""
    assert "cap-secret-token" not in dsh_text
    assert not (config_dir / ".agent-bridge" / "kettu-managed-state.json").exists()


def test_identity_public_key_derives_x25519_from_real_identity_format(tmp_path) -> None:
    import base64 as b64

    from agent_bridge.agent_workspace.kettu_injection import derive_kettu_public_key

    config_dir = tmp_path / "kettu"
    (config_dir / "remote").mkdir(parents=True)
    private_key = b64.b64encode(bytes(range(32))).decode("ascii")
    (config_dir / "remote" / "identity.json").write_text(
        json.dumps(
            {
                "version": 1,
                "privateKey": private_key,
                "encrypted": False,
                "plainText": True,
            }
        ),
        encoding="utf-8",
    )
    info = read_kettu_identity_public_key(config_dir)
    assert info is not None
    assert info["hostKey"] == derive_kettu_public_key(private_key)
    assert len(b64.b64decode(info["hostKey"])) == 32
    assert info["hostKey"] != private_key
    assert info["hostKeyFingerprint"]
    assert private_key not in json.dumps(info)
    assert "super-secret" not in json.dumps(info)
    assert read_kettu_identity_public_key(tmp_path / "missing") is None

    # 旧式/未知格式与加密身份不得猜测字段，视为需重新配对
    for invalid in (
        {"hostKey": "pub-key-1", "privateKey": private_key},
        {"version": 1, "privateKey": private_key, "encrypted": True, "plainText": False},
        {"version": 2, "privateKey": private_key, "encrypted": False, "plainText": True},
        {"version": 1, "privateKey": b64.b64encode(b"short").decode(), "encrypted": False, "plainText": True},
    ):
        (config_dir / "remote" / "identity.json").write_text(json.dumps(invalid), encoding="utf-8")
        assert read_kettu_identity_public_key(config_dir) is None


# -- 启动、隔离与配置 --


def test_kettu_authorize_starts_isolated_daemon_and_writes_offline_settings(
    service, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    result = service.kettu.authorize_workspace("user1", profile_key="safe")
    assert result["status"] == "running"
    assert result["agent"] == "kettu"
    assert result["workspace_url"] == "/agent-workspace-kettu/"
    start = launcher.starts[0]
    assert start["command"] == ["kettu", "run"]
    env = start["env"]
    config_dir = Path(result["config_dir"])
    assert env["KETTU_DAEMON_DATA"] == str(config_dir)
    assert env["KETTU_DIRECT_LISTEN"] == "127.0.0.1"
    assert env["KETTU_DIRECT_PORT"] == str(start["port"])
    assert env[KETTU_RUNTIME_MARK_ENV] == "personal:user1"
    assert env[KETTU_CAPABILITY_ENV] == service.kettu.capabilities.current_for_user("user1").token
    assert "sk-secret" not in " ".join(f"{k}={v}" for k, v in env.items())
    assert env["PI_CODING_AGENT_DIR"].startswith(str(config_dir))
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["remote"]["direct"]["web"] is True
    assert settings["cloud"]["enabled"] is False
    state_path = service.kettu.paths.run_dir / "kettu-runtimes" / "user1.json"
    assert state_path.exists()
    public = service.kettu.runtime_status("user1")
    assert "port" not in public and "pid" not in public


def test_kettu_shared_scope_uses_linux_user_profile(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    result = service.kettu.authorize_workspace("user1", profile_key="safe", scope="shared")
    assert result["scope"] == "shared"
    assert result["workspace_url"] == "/agent-workspace-kettu-shared/"
    assert launcher.starts[0]["env"][KETTU_RUNTIME_MARK_ENV] == "shared:groupa"
    state_path = service.kettu.paths.run_dir / "kettu-runtimes" / "shared" / "groupa.json"
    assert state_path.exists()


def test_kettu_disabled_fails_with_clear_message(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service, kettu_enabled=False)
    install_fakes(service, passwd_lookup, monkeypatch)
    with pytest.raises(ValidationError, match="尚未启用"):
        service.kettu.authorize_workspace("user1", profile_key="safe")


def test_kettu_command_template_configurable_and_persisted(service) -> None:
    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        kettu_command="/opt/kettu/bin/kettu run",
        kettu_enabled=False,
    )
    assert saved["kettu_command"] == "/opt/kettu/bin/kettu run"
    assert saved["kettu_enabled"] is False
    preserved = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
    )
    assert preserved["kettu_command"] == "/opt/kettu/bin/kettu run"
    assert preserved["kettu_enabled"] is False
    assert normalize_kettu_command("") == DEFAULT_KETTU_COMMAND
    with pytest.raises(ValidationError):
        normalize_kettu_command("kettu {unknown}")


def test_kettu_version_status_reports_installed_binary(service, tmp_path) -> None:
    binary = tmp_path / "kettu"
    binary.write_text("#!/bin/sh\necho 'kettu 0.2.4'\n", encoding="utf-8")
    binary.chmod(0o755)
    configure_runtime(service, kettu_command=f"{binary} run")
    status = service.kettu.version_status("root")
    assert status["installed"] is True
    assert status["enabled"] is True
    assert status["expected_version"] == "0.2.4"
    assert "0.2.4" in status["version"]
    missing = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        kettu_command="/nonexistent/kettu run",
    )
    assert missing["kettu_command"] == "/nonexistent/kettu run"
    assert service.kettu.version_status("root")["installed"] is False


def test_stop_restores_offline_settings_and_capability(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    install_fakes(service, passwd_lookup, monkeypatch)
    result = service.kettu.authorize_workspace("user1", profile_key="safe")
    config_dir = Path(result["config_dir"])
    service.kettu.stop_runtime("user1")
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert "remote" not in settings
    assert not (config_dir / ".agent-bridge" / "capability").exists()


# -- 一次性配对 --


def test_pair_payload_serialized_cached_and_cleanup(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    pair_starts_before = len(launcher.starts)
    payload = service.kettu.pair_payload("user1", scope="personal")
    assert payload == PAIR_PAYLOAD
    pairs = [item for item in launcher.starts if item["is_pair"]]
    assert len(pairs) == 1
    assert pairs[0]["command"][1:] == ["pair", "--link", "--yes"]
    assert pairs[0]["env"]["KETTU_DAEMON_DATA"] == str(Path(service.kettu.runtime_status("user1")["config_dir"]))
    # 管道捕获：不落配对日志文件
    assert not any(item.get("log_path") for item in pairs)
    assert len(launcher.starts) == pair_starts_before + 1
    # 驻留进程尚存活时重复调用复用同一 payload，不顶掉前一个
    assert service.kettu.pair_payload("user1", scope="personal") == PAIR_PAYLOAD
    assert len([item for item in launcher.starts if item["is_pair"]]) == 1
    # 停止 runtime 清理配对进程（不携带 runtime mark，避免误杀 daemon）
    service.kettu.stop_runtime("user1")
    assert any(pid == pairs[0]["pid"] and mark is None for pid, mark in launcher.terminated)


def test_pair_failure_redacts_payload_and_kills_process(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    launcher.pair_payload = None
    launcher.pair_output = "failed /pair#SECRET_PAYLOAD\n"
    launcher.pair_exit_code = 1
    with pytest.raises(ValidationError) as excinfo:
        service.kettu.pair_payload("user1", scope="personal")
    assert "SECRET_PAYLOAD" not in str(excinfo.value)
    pair_starts = [item for item in launcher.starts if item["is_pair"]]
    assert pair_starts
    assert "exit=1" in str(excinfo.value)
    assert service.kettu._pair_processes == {}


def test_pair_capture_timeout_cleanup(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    launcher.pair_payload = None
    launcher.pair_exit_code = None  # 进程驻留但不输出
    service.kettu._pair_capture_timeout_seconds = 0.2
    with pytest.raises(ValidationError, match="未输出配对链接"):
        service.kettu.pair_payload("user1", scope="personal")
    pair_starts = [item for item in launcher.starts if item["is_pair"]]
    assert any(pid == pair_starts[0]["pid"] for pid, _ in launcher.terminated)


def test_secret_redaction_and_payload_extraction() -> None:
    text = f"open https://kettu.sh/pair#{PAIR_PAYLOAD} then /pair#{ALT_PAIR_PAYLOAD}"
    assert extract_kettu_pair_payload(text) == PAIR_PAYLOAD
    # 长度不足 65 或非完整 base64url 的片段不接受
    assert extract_kettu_pair_payload("open https://kettu.sh/pair#abc_DEF-123\n") is None
    assert extract_kettu_pair_payload("https://kettu.sh/pair#" + "a" * 64 + "!\n") is None
    redacted = redact_kettu_secrets(text)
    assert PAIR_PAYLOAD not in redacted and ALT_PAIR_PAYLOAD not in redacted
    assert redacted.count("***") == 2


def test_p1_04_revalidate_after_pair_lock_detects_profile_change(service, passwd_lookup, monkeypatch) -> None:
    from agent_bridge.core.domain import AccessDenied

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    runtime = service.kettu
    real_lock_for = runtime._pair_lock_for

    class MutatingLock:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            self.inner.acquire()
            service.governance.upsert_profile("user1", "safe", "安全平面", "", "disabled")
            return self

        def __exit__(self, exc_type, exc, tb):
            self.inner.release()
            return False

    runtime._pair_lock_for = lambda key: MutatingLock(real_lock_for(key))
    with pytest.raises(AccessDenied, match="停用"):
        runtime.pair_payload("user1", scope="personal")
    assert not [item for item in launcher.starts if item["is_pair"]]


def test_p1_05_shared_pair_payload_not_shared_between_users(service, passwd_lookup, monkeypatch) -> None:
    from agent_bridge.core.domain import ConflictError

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe", scope="shared")
    payload = service.kettu.pair_payload("user1", scope="shared")
    assert payload == PAIR_PAYLOAD
    pair_starts = [item for item in launcher.starts if item["is_pair"]]
    assert len(pair_starts) == 1
    with pytest.raises(ConflictError) as excinfo:
        service.kettu.pair_payload("user2", scope="shared")
    assert excinfo.value.status_code == 409
    assert PAIR_PAYLOAD not in str(excinfo.value)
    assert len([item for item in launcher.starts if item["is_pair"]]) == 1
    service.kettu.stop_runtime("user2", scope="shared")
    assert any(pid == pair_starts[0]["pid"] and mark is None for pid, mark in launcher.terminated)
    assert service.kettu._pair_processes == {}


def test_p1_06_pair_process_ttl_generation_and_stop_all_cleanup(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    service.kettu._pair_ttl_seconds = 0.05
    payload = service.kettu.pair_payload("user1", scope="personal")
    assert payload == PAIR_PAYLOAD
    pair_starts = [item for item in launcher.starts if item["is_pair"]]
    # 错误代次不能删除当前条目
    key = ("personal", "user1")
    service.kettu._cleanup_pair_entry(key, generation="stale-generation")
    assert key in service.kettu._pair_processes
    deadline = time.time() + 2.0
    while time.time() < deadline and key in service.kettu._pair_processes:
        time.sleep(0.02)
    assert key not in service.kettu._pair_processes
    assert any(pid == pair_starts[0]["pid"] and mark is None for pid, mark in launcher.terminated)

    # stop_all 必须收尾仍在跟踪的配对进程
    service.kettu._pair_ttl_seconds = 90.0
    assert service.kettu.pair_payload("user1", scope="personal") == PAIR_PAYLOAD
    second_pair = [item for item in launcher.starts if item["is_pair"]][-1]
    service.kettu.stop_all()
    assert service.kettu._pair_processes == {}
    assert any(pid == second_pair["pid"] and mark is None for pid, mark in launcher.terminated)


def test_p1_07_pair_pipe_rejects_truncated_or_oversized_lines(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu.authorize_workspace("user1", profile_key="safe")
    launcher.pair_payload = None
    launcher.pair_exit_code = 1
    # 超长行中的合法 payload 必须整行丢弃
    launcher.pair_output = "x" * 9000 + f"https://kettu.sh/pair#{PAIR_PAYLOAD}\n"
    with pytest.raises(ValidationError, match="exit=1"):
        service.kettu.pair_payload("user1", scope="personal")
    # EOF 截断无换行的半行也不得匹配
    launcher.pair_output = f"https://kettu.sh/pair#{PAIR_PAYLOAD}"
    with pytest.raises(ValidationError, match="exit=1"):
        service.kettu.pair_payload("user1", scope="personal")


def test_p1_08_start_failure_keeps_injections_until_exit_confirmed(service, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    monkeypatch.setattr(
        "agent_bridge.agent_workspace.adapters.kettu.KETTU_STARTUP_TIMEOUT_SECONDS",
        0.05,
    )
    monkeypatch.setattr(runtime, "_probe_port", staticmethod(lambda port, state=None: False))
    monkeypatch.setattr(runtime, "_terminate_pid", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime, "_runtime_has_live_processes", lambda pid, mark: bool(pid))
    restore_calls = []
    original_restore = kettu_injection.restore_kettu_injections

    def tracked_restore(*args, **kwargs):
        restore_calls.append(1)
        return original_restore(*args, **kwargs)

    monkeypatch.setattr(kettu_injection, "restore_kettu_injections", tracked_restore)
    with pytest.raises(ValidationError, match="未就绪"):
        runtime.authorize_workspace("user1", profile_key="safe")
    assert restore_calls == []
    state = runtime._read_state("personal", "user1")
    assert state is not None
    config_dir = Path(state["config_dir"])
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["remote"]["direct"]["web"] is True
    assert (config_dir / ".agent-bridge" / "capability").exists()


def test_p1_09_corrupt_settings_and_marker_are_not_overwritten(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    config_dir.mkdir()
    corrupted = "{not-json"
    (config_dir / "settings.json").write_text(corrupted, encoding="utf-8")
    identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=tmp_path)
    with pytest.raises(ValidationError):
        apply_kettu_offline_settings(config_dir=config_dir, identity=identity)
    assert (config_dir / "settings.json").read_text(encoding="utf-8") == corrupted
    assert not (config_dir / ".agent-bridge" / "kettu-managed-state.json").exists()

    # 恢复写入失败时保留完整 marker 以便下次重试
    (config_dir / "settings.json").write_text("{}", encoding="utf-8")
    apply_kettu_offline_settings(config_dir=config_dir, identity=identity)
    state_path = config_dir / ".agent-bridge" / "kettu-managed-state.json"
    before_state = state_path.read_text(encoding="utf-8")
    import agent_bridge.agent_workspace.kettu_injection as injection

    original_write = injection._write_settings

    def failing_write(*args, **kwargs):
        raise OSError("disk full")

    injection._write_settings = failing_write
    try:
        with pytest.raises(OSError):
            restore_kettu_offline_settings(config_dir, uid=os.getuid(), gid=os.getgid())
    finally:
        injection._write_settings = original_write
    assert state_path.read_text(encoding="utf-8") == before_state
    # 损坏的 marker 也必须报错而不是被清空
    state_path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValidationError):
        restore_kettu_injections(config_dir, uid=os.getuid(), gid=os.getgid())
    assert state_path.read_text(encoding="utf-8") == "{broken"


def test_p1_10_offline_settings_block_own_relays_and_restore(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"remote": {"ownRelays": [{"url": "https://relay.example"}], "ownRelayEnabled": True}}),
        encoding="utf-8",
    )
    identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=tmp_path)
    apply_kettu_offline_settings(config_dir=config_dir, identity=identity)
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["remote"]["ownRelays"] == []
    assert settings["remote"]["ownRelayEnabled"] is False
    restore_kettu_injections(config_dir, uid=os.getuid(), gid=os.getgid())
    restored = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert restored["remote"]["ownRelays"] == [{"url": "https://relay.example"}]
    assert restored["remote"]["ownRelayEnabled"] is True


def test_p1_11_version_probe_distinguishes_flags_and_skips_when_disabled(service, tmp_path) -> None:
    marker = tmp_path / "executed-marker"
    binary = tmp_path / "kettu"
    binary.write_text(f"#!/bin/sh\necho run > {marker}\necho 'kettu 0.2.4'\n", encoding="utf-8")
    binary.chmod(0o755)
    configure_runtime(service, kettu_command=f"{binary} run")
    status = service.kettu.version_status("root")
    assert status["installed"] is True
    assert status["probe_ok"] is True
    assert status["version_matched"] is True
    assert status["available"] is True
    assert status["version"] == "kettu 0.2.4"

    marker.unlink()
    configure_runtime(service, kettu_enabled=False, kettu_command=f"{binary} run")
    disabled = service.kettu.version_status("root")
    assert disabled["probe_ok"] is False
    assert disabled["version_matched"] is False
    assert disabled["available"] is False
    assert not marker.exists(), "kettu_enabled=false 时不得执行外部命令"

    other = tmp_path / "kettu-other"
    other.write_text("#!/bin/sh\necho 'kettu 9.9.9'\n", encoding="utf-8")
    other.chmod(0o755)
    configure_runtime(service, kettu_command=f"{other} run")
    mismatch = service.kettu.version_status("root")
    assert mismatch["installed"] is True
    assert mismatch["probe_ok"] is True
    assert mismatch["version_matched"] is False
    assert mismatch["available"] is False


def test_p1_12_disabled_flags_block_proxy_pair_refresh_and_start(
    service, passwd_lookup, monkeypatch
) -> None:
    import agent_bridge.agent_workspace.web_mode as web_mode

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    service.kettu._launcher = launcher
    service.kettu.authorize_workspace("user1", profile_key="safe")
    start_count = len(launcher.starts)

    # kettu_enabled=false：代理访问与配对立即拒绝且不继续使用旧 runtime
    configure_runtime(service, kettu_enabled=False)
    with pytest.raises(ValidationError, match="尚未启用"):
        service.kettu.pair_payload("user1", scope="personal")
    with pytest.raises(ValidationError, match="尚未启用"):
        service.kettu.authorize_workspace("user1", profile_key="safe")
    with pytest.raises(ValidationError, match="尚未启用"):
        service.kettu.require_runtime_target("user1", scope="personal")
    assert len(launcher.starts) == start_count
    configure_runtime(service)
    monkeypatch.setattr(web_mode, "WEB_WORKSPACE_ENABLED", False)
    with pytest.raises(ValidationError, match="已临时禁用"):
        service.kettu.ensure_running("user1")


def test_p0_06_symlink_parent_rejected_and_personal_shared_dirs_separate() -> None:
    import shutil

    base = Path(tempfile.mkdtemp(prefix="kb6-", dir="/tmp")).resolve()
    try:
        outside = base / "outside"
        outside.mkdir()
        home = base / "home"
        home.mkdir()
        (home / ".config").symlink_to(outside, target_is_directory=True)
        identity = LinuxIdentity(user="alice", uid=os.getuid(), gid=os.getgid(), home=home)
        with pytest.raises(ValidationError):
            resolve_kettu_config_dir(identity, "alice", scope="personal")
        assert list(outside.iterdir()) == []

        clean_home = base / "clean-home"
        clean_home.mkdir()
        clean = LinuxIdentity(user="alice", uid=os.getuid(), gid=os.getgid(), home=clean_home)
        personal = resolve_kettu_config_dir(clean, "alice", scope="personal")
        shared = resolve_kettu_config_dir(clean, "alice", scope="shared")
        assert personal != shared
        assert personal.parts[-2:] == ("personal", "u-alice")
        assert shared.parts[-2:] == ("shared", "u-alice")

        # remote 子目录软链时身份读取不得跟随
        (personal / "remote").symlink_to(outside, target_is_directory=True)
        private_key = base64.b64encode(bytes(range(32))).decode("ascii")
        (outside / "identity.json").write_text(
            json.dumps({"version": 1, "privateKey": private_key, "encrypted": False, "plainText": True}),
            encoding="utf-8",
        )
        assert read_kettu_identity_public_key(personal) is None
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_p1_09_marker_write_and_ownrelays_restore_preserved(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    config_dir.mkdir()
    identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=tmp_path)
    apply_kettu_offline_settings(config_dir=config_dir, identity=identity)
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["remote"]["ownRelays"] == []
    restore_kettu_injections(config_dir, uid=os.getuid(), gid=os.getgid())
    assert not (config_dir / ".agent-bridge" / "kettu-managed-state.json").exists()


def test_pair_real_pipe_exit_timeout_and_stop(service, passwd_lookup, monkeypatch, home):
    from agent_bridge.agent_workspace.launcher import PopenDshLauncher
    from agent_bridge.agent_workspace.process_cleanup import RuntimeProcessController

    binary = home / "kettu"
    binary.write_text(
        "#!/bin/sh\n"
        'test "$1 $2 $3" = "pair --link --yes" || exit 30\n'
        'test "$AGENT_BRIDGE_KETTU_RUNTIME" = personal:user1 || exit 31\n'
        'test -d "$KETTU_DAEMON_DATA" || exit 32\n'
        "test ! -t 0 || exit 33\n"
        f"printf 'https://kettu.sh/pair#{PAIR_PAYLOAD[:42]}'\n"
        "sleep 0.05\n"
        f"printf '%s\\n' '{PAIR_PAYLOAD[42:]}'\n"
        'while [ ! -e "$KETTU_DAEMON_DATA/approved" ]; do sleep 0.02; done\n',
        encoding="utf-8",
    )
    binary.chmod(0o700)
    configure_runtime(service, kettu_command=f"{binary} run")
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    state = runtime.authorize_workspace("user1", profile_key=None)
    runtime._launcher = PopenDshLauncher()
    controller = RuntimeProcessController(mark_env=KETTU_RUNTIME_MARK_ENV, display_name="Kettu")
    simulated_stop = runtime._terminate_pid

    def terminate(pid, *, grace_seconds, mark=None):
        if pid == launcher.starts[0]["pid"]:
            return simulated_stop(pid, grace_seconds=grace_seconds, mark=mark)
        assert mark is None
        return controller._terminate_pid(pid, grace_seconds=grace_seconds, mark=None)

    monkeypatch.setattr(runtime, "_terminate_pid", terminate)
    key = ("personal", "user1")
    approved = Path(state["config_dir"]) / "approved"
    try:
        for action in ("exit", "timeout", "stop"):
            runtime._pair_ttl_seconds = 0.15 if action == "timeout" else 5.0
            assert runtime.pair_payload("user1") == PAIR_PAYLOAD
            process = runtime._pair_processes[key]["process"]
            assert process.poll() is None
            if action == "exit":
                approved.touch()
            elif action == "stop":
                runtime.stop_all()
            deadline = time.monotonic() + 5
            while (key in runtime._pair_processes or process.returncode is None) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert key not in runtime._pair_processes
            assert process.returncode is not None
            assert (process.returncode == 0) == (action == "exit")
            approved.unlink(missing_ok=True)
    finally:
        runtime.shutdown_pair_processes()


def test_v1_direct_pair_addresses():
    header = bytes([1]) + bytes(range(64))
    address = bytes([9]) + b"127.0.0.1" + (49051).to_bytes(2, "big")
    assert len(header + address) == 77

    def parse(tail, version=1):
        raw = bytes([version]) + header[1:] + tail
        payload = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return extract_kettu_pair_payload("https://kettu.sh/pair#" + payload)

    for count in range(17):
        assert parse(address * count)
    assert parse(address + bytes([3]) + b"::1" + bytes([1, 0]))
    assert not parse(address, version=2)
    assert not parse(address * 17)
    for tail in (address[:-1], address[:4], address + bytes([1]), bytes([0, 1, 2]),
                 bytes([1, 255, 1, 2]), address[:-2] + bytes(2)):
        assert not parse(tail)


def test_pair_payload_rejects_invalid_or_partial_binary():
    for version, size in ((0, 65), (2, 65), (1, 48), (1, 64), (1, 65), (1, 66), (1, 97)):
        payload = base64.urlsafe_b64encode(bytes([version]) + bytes(size - 1)).decode().rstrip("=")
        link = "https://kettu.sh/pair#" + payload
        assert extract_kettu_pair_payload(link) == (payload if version == 1 and size == 65 else None)
        assert extract_kettu_pair_payload(link + "!") is None
        assert extract_kettu_pair_payload(link + "=extra") is None
    assert extract_kettu_pair_payload("https://kettu.sh/pair#" + "a" * 89) is None


def test_untrusted_probe_and_failed_exit_are_unavailable(service, tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    binary = folder / "kettu"
    binary.write_text("#!/bin/sh\necho 'kettu 0.2.4'\nexit 1\n", encoding="utf-8")
    binary.chmod(0o755)
    link = tmp_path / "alias"
    link.symlink_to(binary)
    configure_runtime(service, kettu_command=f"{link} run")
    status = service.kettu.version_status("root")
    assert status["installed"] and not status["probe_ok"] and not status["available"]
    assert status["archive_verified"] is False
    folder.chmod(0o777)
    assert not service.kettu.version_status("root")["installed"]


def test_shared_pair_race_and_group_boundary(service, passwd_lookup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from agent_bridge.core.domain import AccessDenied, ConflictError

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    runtime.authorize_workspace("user1", scope="shared", profile_key=None)
    barrier = Barrier(2)

    def request(user):
        barrier.wait(timeout=3)
        try:
            return runtime.pair_payload(user, scope="shared")
        except ConflictError as exc:
            return exc.status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(request, ("user1", "user2")))
        assert results.count(PAIR_PAYLOAD) == results.count(409) == 1
        assert len([call for call in launcher.starts if call["is_pair"]]) == 1
        service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
        service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupa")
        service.access.set_user_group(actor="root", user_id="user2", group_key="groupb")
        with pytest.raises(AccessDenied):
            runtime.pair_payload("user2", scope="shared")
        with pytest.raises(AccessDenied):
            runtime.require_runtime_target("user2", scope="shared")
        for action in (runtime.runtime_status, runtime.stop_runtime, runtime.touch_runtime,
                       runtime.ensure_running):
            with pytest.raises(AccessDenied):
                action("user2", scope="shared")
        assert runtime.require_runtime_target("user1", scope="shared")
        assert not launcher.terminated
    finally:
        runtime.stop_all()


def test_restart_blocked_when_old_process_cannot_exit(service, passwd_lookup, monkeypatch):
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    status = runtime.authorize_workspace("user1", profile_key="safe")
    marker = Path(status["config_dir"]) / ".agent-bridge/kettu-managed-state.json"
    original = marker.read_bytes()
    monkeypatch.setattr(runtime, "_terminate_pid", lambda *args, **kwargs: False)
    monkeypatch.setattr(runtime, "_runtime_has_live_processes", lambda pid, mark: True)
    with pytest.raises(ValidationError, match="无法重启"):
        runtime.authorize_workspace("user1", profile_key=None)
    assert len(launcher.starts) == 1
    assert runtime._read_state("personal", "user1")
    assert marker.read_bytes() == original


def test_runtime_probe_fails_closed_without_unprivileged_identity(service, monkeypatch):
    from agent_bridge.agent_workspace import kettu_service

    monkeypatch.setattr(kettu_service.os, "geteuid", lambda: 0)
    monkeypatch.setattr(service.kettu, "_passwd_lookup", lambda name: (_ for _ in ()).throw(KeyError(name)))
    assert service.kettu._probe_version("/bin/echo") == (False, "")


def test_pair_registration_survives_failed_wait_and_orphan_exit(service, passwd_lookup, monkeypatch):
    import subprocess
    from agent_bridge.agent_workspace.process_tree import KETTU_PAIR_MARK_ENV
    from agent_bridge.core.domain import ConflictError

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    runtime.authorize_workspace("user1", profile_key=None)
    runtime.pair_payload("user1")
    key = ("personal", "user1")
    entry = runtime._pair_processes[key]
    token = launcher.starts[-1]["env"][KETTU_PAIR_MARK_ENV]
    assert token == entry["generation"]
    assert KETTU_PAIR_MARK_ENV not in launcher.starts[0]["env"]
    with monkeypatch.context() as mock:
        def fail(*args, **kwargs):
            raise subprocess.TimeoutExpired("pair", 0)
        mock.setattr(runtime, "_terminate_pid", lambda *a, **kw: False)
        mock.setattr(entry["process"], "wait", fail)
        mock.setattr(entry["process"], "kill", fail, raising=False)
        runtime.shutdown_pair_processes()
        assert runtime._pair_processes[key] is entry and entry["payload"] is None
        with pytest.raises(ConflictError):
            runtime.pair_payload("user1")
        assert len(launcher.starts) == 2
    with monkeypatch.context() as mock:
        entry["process"].returncode = 0
        controller = runtime._pair_controller
        calls = []
        mock.setattr(controller, "_terminate_pid", lambda pid, **kw: calls.append((pid, kw["mark"])))
        mock.setattr(controller, "_collect_runtime_pids", lambda pid, mark: {123})
        mock.setattr(controller, "_alive_targets", lambda targets: targets)
        runtime.shutdown_pair_processes()
        assert calls == [(0, token)] and runtime._pair_processes[key] is entry
    runtime.shutdown_pair_processes()
    assert not runtime._pair_processes
    assert runtime.require_runtime_target("user1")


def test_dead_daemon_requires_successful_restore_before_reuse(service, passwd_lookup, monkeypatch):
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    runtime.authorize_workspace("user1", profile_key="safe")
    old = runtime._read_state("personal", "user1")
    launcher.starts[0]["_process"].terminated = True
    with monkeypatch.context() as mock:
        mock.setattr(runtime, "_runtime_has_live_processes", lambda *a: True)
        with pytest.raises(ValidationError, match="无法重启"):
            runtime.ensure_running("user1")
        assert runtime._read_state("personal", "user1") == old
    with monkeypatch.context() as mock:
        mock.setattr(runtime.adapter, "on_stopped", lambda *a, **kw: False)
        with pytest.raises(ValidationError, match="无法重启"):
            runtime.ensure_running("user1")
        assert runtime._read_state("personal", "user1") == old
        assert len(launcher.starts) == 1
    runtime.ensure_running("user1")
    assert len(launcher.starts) == 2


def test_failed_launch_retains_recovery_state(service, passwd_lookup, monkeypatch):
    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    def fail(**kwargs):
        raise OSError("start failed")
    with monkeypatch.context() as mock:
        mock.setattr(launcher, "start", fail)
        mock.setattr(runtime.adapter, "on_stopped", lambda *a, **kw: False)
        with pytest.raises(OSError):
            runtime.authorize_workspace("user1", profile_key="safe")
        pending = runtime._read_state("personal", "user1")
        assert pending["cleanup_pending"] and not pending["pid"]
        assert (Path(pending["config_dir"]) / ".agent-bridge/kettu-managed-state.json").exists()
    runtime.stop_runtime("user1")
    assert not runtime._read_state("personal", "user1")


def test_shared_runtime_routes_isolate_groups_mapped_to_same_linux_user(service, passwd_lookup, monkeypatch):
    import jwt
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
    from agent_bridge.api.routes.agent_workspace import create_agent_workspace_routes
    from agent_bridge.core.domain import AgentBridgeError, AccessDenied

    configure_runtime(service)
    launcher = install_fakes(service, passwd_lookup, monkeypatch)
    runtime = service.kettu
    runtime.authorize_workspace("user1", scope="shared", profile_key="safe")
    before = runtime.websocket_snapshot("user1", scope="shared")
    state = runtime._read_state("shared", "groupa")
    state["started_at"] += 1
    runtime._write_state("shared", "groupa", state)
    after = runtime.websocket_snapshot("user1", scope="shared")
    assert before[0] == after[0] and before[1] != after[1]
    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupa")
    service.access.set_user_group(actor="root", user_id="user2", group_key="groupb")
    with pytest.raises(AccessDenied):
        runtime.websocket_snapshot("user2", scope="shared")
    secret = "kettu-identity-test-secret-at-least-32-bytes"
    resolver = RequestIdentityResolver(IdentityConfig(sso_secret=secret))
    app = FastAPI()

    @app.exception_handler(AgentBridgeError)
    async def error(request, exc):
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)

    app.include_router(create_agent_workspace_routes(service, lambda: "user1", identity_resolver=resolver))
    client = TestClient(app)
    client.cookies.set("agent_bridge_sso", jwt.encode({"user_id": "user2", "exp": int(time.time()) + 120}, secret))
    query = "?agent=kettu&scope=shared"
    assert client.get("/agent-workspace/runtime" + query).status_code == 403
    assert client.post("/agent-workspace/runtime/stop" + query).status_code == 403
    assert not launcher.terminated
    service.governance.upsert_profile("user1", "safe", "安全平面", "", "disabled")
    with pytest.raises(AccessDenied):
        runtime.websocket_snapshot("user1", scope="shared")
