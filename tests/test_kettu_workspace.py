"""Kettu 工作台（官方原版 v0.2.4 daemon Web 模式）的适配、隔离、配对与代理测试。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import threading
import types
from pathlib import Path

import httpx
import pytest
from fastapi import Request

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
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
    build_kettu_bootstrap_html,
    read_kettu_identity_public_key,
    restore_kettu_injections,
)
from agent_bridge.agent_workspace.kettu_versions import (
    DEFAULT_KETTU_COMMAND,
    extract_kettu_pair_payload,
    normalize_kettu_command,
    redact_kettu_secrets,
)
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.agent_workspace.process_tree import KETTU_RUNTIME_MARK_ENV
from agent_bridge.api.workspace_proxy import (
    AgentWorkspaceProxyMiddleware,
    PROXY_PREFIX_ROUTES,
    RESERVED_PATH_PREFIXES,
    WORKSPACE_ROUTE_HEADER,
    is_reserved_path,
    match_workspace_route,
    workspace_route_for_referer,
)
from agent_bridge.core.domain import ValidationError


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout=None):
        return 0


class FakeLauncher:
    def __init__(self, pid: int = 491001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.terminated: list[tuple[int, str | None]] = []
        self.pair_payload: str | None = "PAYLOAD_BASE64URL_123"
        self.pair_exit_code: int | None = None
        self.pair_output: str = ""

    def _is_pair(self, command) -> bool:
        return "pair" in command

    def start(self, *, command, env, cwd, log_path, identity):
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = int(env.get("KETTU_DIRECT_PORT") or 0)
        self.starts.append({
            "pid": process.pid,
            "command": list(command),
            "env": dict(env),
            "cwd": str(cwd),
            "port": port,
            "log_path": str(log_path),
            "is_pair": self._is_pair(command),
        })
        if self._is_pair(command):
            if self.pair_exit_code is not None:
                process.returncode = self.pair_exit_code
            if self.pair_output:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(self.pair_output, encoding="utf-8")
            elif self.pair_payload:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    f"Kettu pairing link: https://kettu.sh/pair#{self.pair_payload}\n",
                    encoding="utf-8",
                )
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
    home = Path(tempfile.mkdtemp(prefix="kbh-", dir="/tmp"))
    yield home
    shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def passwd_lookup(home):
    def lookup(user: str):
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home / user))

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
        staticmethod(lambda pid: any(start["pid"] == pid for start in launcher.starts)),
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
                # 让 FakeProcess 标记退出，便于断言配对进程被回收。
                pass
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
    base = Path(tempfile.mkdtemp(prefix="kb-", dir="/tmp"))
    try:
        identity = LinuxIdentity(user="u", uid=os.getuid(), gid=os.getgid(), home=base)
        short = resolve_kettu_config_dir(identity, "user1")
        assert short.name == "user1"
        assert control_sock_bytes(short) <= 103

        long_owner = "user-" + "x" * 80
        hashed = resolve_kettu_config_dir(identity, long_owner)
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


def test_identity_public_key_reads_only_public_fields(tmp_path) -> None:
    config_dir = tmp_path / "kettu"
    (config_dir / "remote").mkdir(parents=True)
    (config_dir / "remote" / "identity.json").write_text(
        json.dumps({"hostKey": "pub-key-1", "privateKey": "super-secret"}),
        encoding="utf-8",
    )
    info = read_kettu_identity_public_key(config_dir)
    assert info is not None
    assert info["hostKey"] == "pub-key-1"
    assert info["hostKeyFingerprint"]
    assert "super-secret" not in json.dumps(info)
    assert read_kettu_identity_public_key(tmp_path / "missing") is None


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
    assert payload == "PAYLOAD_BASE64URL_123"
    pairs = [item for item in launcher.starts if item["is_pair"]]
    assert len(pairs) == 1
    assert pairs[0]["command"][1:] == ["pair", "--link", "--yes"]
    assert pairs[0]["env"]["KETTU_DAEMON_DATA"] == str(Path(service.kettu.runtime_status("user1")["config_dir"]))
    # 配对日志提取 payload 后立即删除，不留存凭据
    log_path = Path(pairs[0]["log_path"])
    assert not log_path.exists()
    assert len(launcher.starts) == pair_starts_before + 1
    # 驻留进程尚存活时重复调用复用同一 payload，不顶掉前一个
    assert service.kettu.pair_payload("user1", scope="personal") == "PAYLOAD_BASE64URL_123"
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
    assert any(pid == pair_starts[0]["pid"] for pid, _ in launcher.terminated)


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
    text = "open https://kettu.sh/pair#abc_DEF-123 then /pair#xyz_789"
    assert extract_kettu_pair_payload(text) == "abc_DEF-123"
    redacted = redact_kettu_secrets(text)
    assert "abc_DEF-123" not in redacted and "xyz_789" not in redacted
    assert redacted.count("***") == 2


# -- 代理路由、鉴权、CSP 与引导页 --


class _FakeKettuRuntime:
    def __init__(
        self,
        adapter: KettuWorkspaceAdapter,
        target: str | None = "http://127.0.0.1:49051",
        *,
        access_error: Exception | None = None,
        pair_payload: str = "PAIR_PAYLOAD",
        host_key: str = "pub-key-1",
    ) -> None:
        self.adapter = adapter
        self._target = target
        self._access_error = access_error
        self._pair_payload = pair_payload
        self._host_key = host_key
        self.ensure_calls: list[tuple[str, str]] = []
        self.pair_calls: list[tuple[str, str]] = []

    def require_runtime_target(self, user_id: str, *, scope: str = "personal", touch: bool = True) -> str | None:
        if self._access_error is not None:
            raise self._access_error
        return self._target

    def ensure_running(self, user_id: str, *, workspace=None, scope: str = "personal", **kwargs):
        self.ensure_calls.append((user_id, scope))
        return {"status": "running"}

    def instance_public_key(self, user_id: str, *, scope: str = "personal"):
        return {"hostKey": self._host_key, "hostKeyFingerprint": "fp"}

    def pair_payload(self, user_id: str, *, scope: str = "personal") -> str:
        self.pair_calls.append((user_id, scope))
        return self._pair_payload


class _FakeBridgeService:
    def __init__(self, runtime: _FakeKettuRuntime) -> None:
        self.runtime = runtime

    def workspace_runtime(self, agent: str, *, mode: str = "web"):
        assert agent == "kettu"
        return self.runtime


_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 AgentBridgeClient/1.0"
)
_NORMAL_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"


def _identity_resolver() -> RequestIdentityResolver:
    return RequestIdentityResolver(IdentityConfig())


def _scope(
    path: str,
    *,
    method: str = "GET",
    user: str | None = "user1",
    query: str = "",
    headers: dict[str, str] | None = None,
    scope_type: str = "http",
) -> dict:
    raw = [(b"host", b"bridge.internal:8080")]
    if user:
        raw.append((b"x-agent-bridge-user", user.encode("utf-8")))
    merged = {"user_agent": _UA}
    if headers:
        merged.update(headers)
    for name, value in merged.items():
        raw.append((name.replace("_", "-").encode("latin-1"), value.encode("utf-8")))
    return {
        "type": scope_type,
        "method": method,
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": raw,
    }


def _drive(middleware, scope, *, receive_messages=None) -> tuple[int, dict[str, str], bytes]:
    result: dict = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            result["status"] = message["status"]
            result["headers"] = {
                bytes(k).decode("latin-1").lower(): bytes(v).decode("latin-1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            result["body"] = result.get("body", b"") + message.get("body", b"")

    asyncio.run(middleware(scope, receive, send))
    return result.get("status", 0), result.get("headers", {}), result.get("body", b"")


async def _rejecting_app(scope, receive, send):  # pragma: no cover
    raise AssertionError("workspace middleware must consume matched path")


def _middleware(runtime: _FakeKettuRuntime) -> AgentWorkspaceProxyMiddleware:
    return AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService(runtime),
        identity_resolver=_identity_resolver(),
    )


def _adapter() -> KettuWorkspaceAdapter:
    return KettuWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")


def test_kettu_prefixes_route_and_stay_reserved() -> None:
    assert PROXY_PREFIX_ROUTES[KETTU_PERSONAL_PROXY_PREFIX] == ("kettu", "personal")
    assert PROXY_PREFIX_ROUTES[KETTU_SHARED_PROXY_PREFIX] == ("kettu", "shared")
    assert match_workspace_route("/agent-workspace-kettu") == ("kettu", "personal", "/")
    assert match_workspace_route("/agent-workspace-kettu-shared") == ("kettu", "shared", "/")
    assert match_workspace_route("/agent-workspace-kettu/assets/app.js") == (
        "kettu", "personal", "/assets/app.js",
    )
    assert is_reserved_path("/agent-workspace-kettu")
    assert is_reserved_path("/agent-workspace-kettu-shared/frame/x")
    assert any(prefix.startswith("/agent-workspace-kettu") for prefix in RESERVED_PATH_PREFIXES)
    assert workspace_route_for_referer("/agent-workspace-kettu/") == ("kettu", "personal")
    assert workspace_route_for_referer("/agent-workspace-kettu-shared/") == ("kettu", "shared")


def test_kettu_bootstrap_html_checks_idb_and_pairs() -> None:
    html = build_kettu_bootstrap_html(host_key="pub-key-1", prefix=KETTU_PERSONAL_PROXY_PREFIX)
    assert 'var prefix = "/agent-workspace-kettu";' in html
    assert 'var hostKey = "pub-key-1";' in html
    assert 'indexedDB.open("kettu")' in html
    assert 'objectStore("device").get("this")' in html
    assert 'location.replace("/")' in html
    assert '"/_ab/pair"' in html
    assert 'location.replace("/pair#" + payload)' in html
    assert "127.0.0.1" not in html


def test_kettu_proxy_requires_isolated_client_user_agent() -> None:
    runtime = _FakeKettuRuntime(_adapter())
    middleware = _middleware(runtime)
    status, headers, _ = _drive(
        middleware,
        _scope("/agent-workspace-kettu/", headers={"user_agent": _NORMAL_UA}),
    )
    assert status == 403
    assert headers["cache-control"] == "no-store"


def test_kettu_proxy_root_serves_bootstrap_without_leaking_internal_endpoint() -> None:
    runtime = _FakeKettuRuntime(_adapter(), host_key="pub-key-abc")
    middleware = _middleware(runtime)
    status, headers, body = _drive(
        middleware,
        _scope(
            "/agent-workspace-kettu-shared/",
            headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"},
        ),
    )
    assert status == 200
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "no-referrer"
    html = body.decode("utf-8")
    assert 'var prefix = "/agent-workspace-kettu-shared";' in html
    assert "pub-key-abc" in html
    assert "127.0.0.1" not in html and "49051" not in html


def test_kettu_route_header_only_routes_non_reserved_paths_with_valid_ua(respx_mock) -> None:
    runtime = _FakeKettuRuntime(_adapter())
    middleware = _middleware(runtime)
    target = "http://127.0.0.1:49051"
    route = respx_mock.get(f"{target}/assets/app.js").mock(return_value=httpx.Response(200, text="ok"))

    async def passthrough_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    # 保留路径即使带路由头也交给平台，不得被 Kettu 分流
    reserved = AgentWorkspaceProxyMiddleware(
        app=passthrough_app,
        service=_FakeBridgeService(runtime),
        identity_resolver=_identity_resolver(),
    )
    assert _drive(
        reserved,
        _scope("/api/v1/access/me", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
    )[0] == 204
    # 普通浏览器伪造路由头无效
    assert _drive(
        reserved,
        _scope(
            "/assets/app.js",
            headers={"user_agent": _NORMAL_UA, WORKSPACE_ROUTE_HEADER: "kettu:personal"},
        ),
    )[0] == 204
    assert not route.called

    status, _, body = _drive(
        middleware,
        _scope(
            "/assets/app.js",
            headers={
                WORKSPACE_ROUTE_HEADER: "kettu:shared",
                "cookie": "agent_bridge_admin=secret; posthog=1",
            },
        ),
    )
    assert status == 200 and body == b"ok"
    forwarded = route.calls[-1].request
    assert forwarded.headers.get("x-agentbridge-workspace-route") is None
    assert forwarded.headers.get("cookie") is None


def test_kettu_route_header_never_grants_permission(respx_mock) -> None:
    from agent_bridge.core.domain import AccessDenied

    runtime = _FakeKettuRuntime(_adapter(), access_error=AccessDenied("无权访问"))
    middleware = _middleware(runtime)
    status, _, _ = _drive(
        middleware,
        _scope("/channel", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
    )
    assert status == 403
    status, _, _ = _drive(
        middleware,
        _scope("/", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}, user=None),
    )
    assert status == 401


def test_kettu_frame_response_rewrites_csp_netloc_and_keeps_headers(respx_mock) -> None:
    runtime = _FakeKettuRuntime(_adapter())
    middleware = _middleware(runtime)
    target = "http://127.0.0.1:49051"
    respx_mock.get(f"{target}/frame/tok/index.html").mock(
        return_value=httpx.Response(
            200,
            headers={
                "content-security-policy": (
                    "default-src 'self'; frame-src http://127.0.0.1:49051/frame/; "
                    "script-src 'self'"
                ),
                "x-frame-options": "DENY",
                "content-type": "text/html",
            },
            text="<html></html>",
        )
    )
    status, headers, _ = _drive(
        middleware,
        _scope(
            "/frame/tok/index.html",
            headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"},
        ),
    )
    assert status == 200
    assert "bridge.internal:8080/frame/" in headers["content-security-policy"]
    assert "127.0.0.1:49051/frame/" not in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY"


def test_kettu_pair_endpoint_returns_payload_no_store_and_checks_origin() -> None:
    runtime = _FakeKettuRuntime(_adapter(), pair_payload="ONE_TIME_PAYLOAD")
    middleware = _middleware(runtime)
    scope = _scope(
        "/agent-workspace-kettu/_ab/pair",
        method="POST",
        headers={"origin": "http://bridge.internal:8080"},
    )
    status, headers, body = _drive(middleware, scope)
    assert status == 200
    assert headers["cache-control"] == "no-store"
    assert json.loads(body) == {"payload": "ONE_TIME_PAYLOAD"}
    assert runtime.pair_calls == [("user1", "personal")]

    # shared 前缀按 shared 范围调用
    status, _, body = _drive(
        middleware,
        _scope(
            "/agent-workspace-kettu-shared/_ab/pair",
            method="POST",
            headers={"origin": "http://bridge.internal:8080"},
        ),
    )
    assert status == 200 and json.loads(body)["payload"] == "ONE_TIME_PAYLOAD"
    assert runtime.pair_calls[-1] == ("user1", "shared")

    # 非 POST 拒绝；跨站 Origin 拒绝；普通浏览器 UA 被拒
    assert _drive(middleware, _scope("/agent-workspace-kettu/_ab/pair"))[0] == 405
    assert _drive(
        middleware,
        _scope(
            "/agent-workspace-kettu/_ab/pair",
            method="POST",
            headers={"origin": "http://evil.invalid"},
        ),
    )[0] == 403
    assert _drive(
        middleware,
        _scope(
            "/agent-workspace-kettu/_ab/pair",
            method="POST",
            headers={"user_agent": _NORMAL_UA},
        ),
    )[0] == 403


def test_kettu_websocket_origin_and_route_header() -> None:
    runtime = _FakeKettuRuntime(_adapter(), target=None)
    middleware = _middleware(runtime)

    async def drive_ws(scope):
        messages: list[dict] = []
        received = {"done": False}

        async def receive():
            if not received["done"]:
                received["done"] = True
                return {"type": "websocket.connect"}
            return {"type": "websocket.disconnect"}

        async def send(message):
            messages.append(message)

        await middleware(scope, receive, send)
        return messages

    # 跨源 WebSocket 拒绝
    messages = asyncio.run(
        drive_ws(
            _scope(
                "/channel",
                scope_type="websocket",
                headers={
                    "origin": "http://evil.invalid",
                    WORKSPACE_ROUTE_HEADER: "kettu:personal",
                },
            )
        )
    )
    assert messages and messages[-1]["type"] == "websocket.close"
    assert messages[-1]["code"] == 1008

    # 同源且带路由头：路由到 Kettu shared 范围（未运行 → 1011 且文案为 Kettu）
    messages = asyncio.run(
        drive_ws(
            _scope(
                "/channel",
                scope_type="websocket",
                headers={
                    "origin": "http://bridge.internal:8080",
                    WORKSPACE_ROUTE_HEADER: "kettu:shared",
                },
            )
        )
    )
    assert messages[-1]["type"] == "websocket.close"
    assert messages[-1]["code"] == 1011
    assert "Kettu" in messages[-1]["reason"]
    assert runtime.ensure_calls == [("user1", "shared")]
