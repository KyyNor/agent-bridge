"""Orca 工作台（AppImage serve / Web 模式）的启动、隔离与代理测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import jwt
import pytest
from fastapi import Request

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
from agent_bridge.agent_workspace.adapters.orca import (
    ORCA_PERSONAL_PROXY_PREFIX,
    ORCA_PORT_BASE,
    ORCA_SHARED_PROXY_PREFIX,
    OrcaPairingUnavailableError,
    OrcaWorkspaceAdapter,
    build_browser_bootstrap_html,
    capture_orca_readiness,
)
from agent_bridge.agent_workspace.launcher import LinuxIdentity, PopenDshLauncher
from agent_bridge.agent_workspace.orca_versions import (
    DEFAULT_ORCA_SERVE_COMMAND,
    normalize_orca_command,
    redact_orca_secrets,
)
from agent_bridge.agent_workspace.process_tree import ORCA_RUNTIME_MARK_ENV
from agent_bridge.api.workspace_proxy import (
    AgentWorkspaceProxyMiddleware,
    PROXY_PREFIX_ROUTES,
    RESERVED_PATH_PREFIXES,
    is_reserved_path,
    match_workspace_route,
    workspace_route_for_referer,
)


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout=None):
        return 0


def _pairing_url(port: int, *, device_token: str = "device-token-1") -> str:
    payload = {
        "v": 2,
        "endpoint": f"ws://127.0.0.1:{port}",
        "deviceToken": device_token,
        "publicKeyB64": "public-key-1",
        "pairedDeviceId": "device-1",
        "scope": "runtime",
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"orca://pair?code={encoded}"


def _command_port(command) -> int:
    if "--port" in command:
        try:
            return int(command[command.index("--port") + 1])
        except (IndexError, ValueError):
            return 0
    return 0


def _readiness_payload(port: int, *, device_token: str = "device-token-1") -> dict:
    pairing_url = _pairing_url(port, device_token=device_token)
    web_client_url = (
        f"http://127.0.0.1:{port}/web-index.html#pairing="
        + quote(pairing_url, safe="")
    )
    return {
        "type": "orca_server_ready",
        "schemaVersion": 1,
        "runtimeId": "runtime-1",
        "endpoint": f"ws://127.0.0.1:{port}",
        "boundEndpoint": f"ws://127.0.0.1:{port}",
        "pairing": {
            "available": True,
            "url": pairing_url,
            "endpoint": f"ws://127.0.0.1:{port}",
            "deviceId": "device-1",
            "webClientUrl": web_client_url,
            "scope": "runtime",
            "qr": None,
        },
    }


class FakeLauncher:
    def __init__(self, pid: int = 490001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.terminated: list[int] = []
        self.readiness_delay = 0.0
        self.readiness_override = None

    def append_readiness(self, log_path: Path, port: int) -> None:
        payload = (
            self.readiness_override(port)
            if callable(self.readiness_override)
            else _readiness_payload(port)
        )
        if payload is None:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # 与 PopenDshLauncher 一致使用追加模式，模拟真实日志累积。
        with log_path.open("ab") as handle:
            handle.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

    def start(self, *, command, env, cwd, log_path, identity):
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = _command_port(command)
        self.starts.append({
            "pid": process.pid,
            "command": list(command),
            "env": dict(env),
            "cwd": str(cwd),
            "port": port,
            "log_path": str(log_path),
        })
        if self.readiness_delay > 0:
            timer = threading.Timer(
                self.readiness_delay, self.append_readiness, args=(Path(log_path), port)
            )
            timer.daemon = True
            timer.start()
        else:
            self.append_readiness(Path(log_path), port)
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
def home(tmp_path):
    home = tmp_path / "linux-home"
    home.mkdir()
    return home


@pytest.fixture
def passwd_lookup(home):
    def lookup(user: str):
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home / user))

    return lookup


def configure_runtime(service, *, orca_command: str | None = None) -> None:
    payload = {
        "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        "idle_timeout_minutes": 120,
        "base_url": "http://model.internal/v1",
        "available_models": ["gpt-x"],
    }
    if orca_command is not None:
        payload["orca_command"] = orca_command
    service.dsh_configs.save_runtime_config("root", **payload)
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user="groupa",
        default_model="gpt-x",
        api_key="sk-secret",
    )


def install_fakes(service, home, passwd_lookup, monkeypatch) -> FakeLauncher:
    launcher = FakeLauncher()
    runtime = service.orca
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
    monkeypatch.setattr(
        runtime,
        "_terminate_pid",
        lambda pid, *, grace_seconds, mark=None: launcher.terminated.append(pid) or True,
    )
    return launcher



def _read_orca_settings(config_dir: Path) -> dict:
    db_path = config_dir / "profiles" / "local-default" / "profile-state.db"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT payload FROM profile_state_documents WHERE domain = 'settings'"
        ).fetchone()
    assert row is not None
    return json.loads(row[0])


# -- adapter 与注册表 --


def test_orca_adapter_is_registered_with_isolated_identity() -> None:
    from agent_bridge.agent_workspace.adapters import ADAPTERS
    from agent_bridge.agent_workspace.scopes import WORKSPACE_AGENTS, WORKSPACE_AGENT_ORCA

    adapter = OrcaWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    assert ADAPTERS[WORKSPACE_AGENT_ORCA] is OrcaWorkspaceAdapter
    assert "orca" in WORKSPACE_AGENTS
    assert adapter.slug == "orca"
    assert adapter.display_name == "Orca"
    assert adapter.personal_proxy_prefix == ORCA_PERSONAL_PROXY_PREFIX
    assert adapter.shared_proxy_prefix == ORCA_SHARED_PROXY_PREFIX
    assert adapter.mark_env == ORCA_RUNTIME_MARK_ENV
    assert adapter.probe_path == "/"
    assert adapter.supports_scope("personal") and adapter.supports_scope("shared")
    assert adapter.needs_proxy_auth() is False
    assert adapter.blocked_paths() == ()
    assert adapter.probe_auth({}) == {}
    assert adapter.filter_request_cookies("agent_bridge_admin=x; orca=y", authority="127.0.0.1:1") is None


def test_service_registers_orca_without_terminal(wm_paths) -> None:
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.core.domain import ValidationError

    svc = AgentBridgeService.create(wm_paths, {"root"})
    assert set(svc.workspace_agents) == {"dsh", "pi", "dshbot", "orca", "kettu"}
    assert svc.orca.adapter.slug == "orca"
    assert set(svc.workspace_terminals) == {"dsh", "pi"}
    marks = [runtime.adapter.mark_env for runtime in svc.workspace_runtimes.values()]
    assert len(marks) == len(set(marks))
    with pytest.raises(ValidationError, match="暂不支持网页终端"):
        svc.workspace_runtime("orca", mode="terminal")


# -- 启动、隔离与配对入口 --


def test_orca_authorize_starts_with_isolated_profile_and_captures_pairing(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.orca.authorize_workspace("user1", profile_key="safe")

    assert result["status"] == "running"
    assert result["agent"] == "orca"
    assert result["profile_key"] == "safe"
    assert result["workspace_url"] == "/agent-workspace-orca/"
    capability = service.orca.capabilities.current_for_user("user1")
    assert capability is not None and capability.profile_key == "safe"
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    assert result["config_dir"] == str(config_dir)
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "user1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["config_dir"] == str(config_dir)
    assert state["profile_key"] == "safe"
    assert state["pairing_url"] == _pairing_url(launcher.starts[0]["port"])
    assert state["auth_secret"] == state["pairing_url"]
    assert state["web_client_url"].endswith("#pairing=" + quote(state["pairing_url"], safe=""))
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

    start = launcher.starts[0]
    assert start["command"] == [
        "orca-ide", "serve", "--port", str(start["port"]), "--bind", "127.0.0.1", "--json",
    ]
    env = start["env"]
    assert env["ORCA_USER_DATA_PATH"] == str(config_dir)
    assert env["ORCA_USER_DATA"] == str(config_dir)
    assert env["HOME"] == str(home / "groupa")
    assert env[ORCA_RUNTIME_MARK_ENV] == "personal:user1"
    assert env["AGENT_BRIDGE_ORCA_CAPABILITY"] == capability.token
    # Orca 不注入模型 API Key；组级密钥不得出现在进程环境里
    assert "sk-secret" not in " ".join(f"{key}={value}" for key, value in env.items())
    # 能力平面注入到 Orca 的 pi/dsh/opencode 启动配置中，token 不写进设置库
    settings = _read_orca_settings(config_dir)
    assert settings["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"] == str(
        config_dir / ".agent-bridge" / "pi-agent"
    )
    assert settings["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] == str(
        config_dir / ".agent-bridge" / "capability" / "opencode" / "opencode.json"
    )
    assert settings["agentDefaultEnv"]["opencode"]["XDG_STATE_HOME"] == str(
        config_dir / ".agent-bridge" / "capability" / "opencode" / "state"
    )
    assert settings["agentDefaultEnv"]["dsh"]["DSH_HOME"] == str(
        config_dir / ".agent-bridge" / "dsh-home"
    )
    assert env["DSH_HOME"] == settings["agentDefaultEnv"]["dsh"]["DSH_HOME"]
    assert "agentCmdOverrides" not in settings
    assert capability.token not in json.dumps(settings)
    # 托管默认：Chat 交互面 + 仅启用 dsh/pi/opencode2（不依赖是否选择 Profile）
    from agent_bridge.agent_workspace import orca_injection

    assert settings["agentDefaultSurface"] == "chat"
    assert settings["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    # 公开状态不暴露配对秘密或进程内部细节
    public = service.orca.runtime_status("user1")
    assert "auth_secret" not in public and "pairing_url" not in public
    assert "pid" not in public and "port" not in public


def test_orca_shared_scope_ignores_profile_key_and_uses_linux_user_profile(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.orca.authorize_workspace("user1", profile_key="safe", scope="shared")

    assert result["status"] == "running"
    assert result["scope"] == "shared"
    assert result["profile_key"] == "safe"
    assert result["workspace_url"] == "/agent-workspace-orca-shared/"
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "groupa"
    assert result["config_dir"] == str(config_dir)
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "shared" / "groupa.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["user_id"] == "groupa"
    assert state["scope"] == "shared"
    assert state["profile_key"] == "safe"
    shared_token = launcher.starts[0]["env"]["AGENT_BRIDGE_ORCA_CAPABILITY"]
    shared_capability = service.orca.capabilities.require(shared_token)
    assert shared_capability.profile_key == "safe" and shared_capability.shared_runtime
    assert launcher.starts[0]["env"]["ORCA_USER_DATA_PATH"] == str(config_dir)
    assert launcher.starts[0]["env"][ORCA_RUNTIME_MARK_ENV] == "shared:groupa"

    # 运行中的共享实例锁定 active profile：成员带其它选择仍复用现实例、不重启
    reused = service.orca.authorize_workspace("user2", profile_key="missing-profile", scope="shared")
    assert reused["profile_key"] == "safe"
    assert len(launcher.starts) == 1


def test_orca_shared_same_linux_account_reuses_runtime_across_groups(
    service, home, passwd_lookup, monkeypatch
):
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    first = service.orca.authorize_workspace("user1", profile_key=None, scope="shared")
    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupa")
    service.access.set_user_group(actor="root", user_id="user2", group_key="groupb")
    second = service.orca.authorize_workspace("user2", profile_key=None, scope="shared")
    assert first["config_dir"] == second["config_dir"]
    assert service.orca.runtime_status("user2", scope="shared")["status"] == "running"
    assert len(launcher.starts) == 1


def test_orca_personal_runtimes_are_isolated_per_business_user(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    first = service.orca.authorize_workspace("user1", profile_key="safe")
    second = service.orca.authorize_workspace("user2", profile_key=None)

    assert first["config_dir"] == str(
        home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    )
    assert second["config_dir"] == str(
        home / "groupa" / ".config" / "agent-bridge" / "orca" / "user2"
    )
    assert len(launcher.starts) == 2
    assert launcher.starts[0]["port"] != launcher.starts[1]["port"]
    assert launcher.starts[0]["env"]["ORCA_USER_DATA"] != launcher.starts[1]["env"]["ORCA_USER_DATA"]
    assert launcher.starts[0]["env"][ORCA_RUNTIME_MARK_ENV] == "personal:user1"
    assert launcher.starts[1]["env"][ORCA_RUNTIME_MARK_ENV] == "personal:user2"
    state_dir = service.orca.paths.run_dir / "orca-runtimes"
    assert (state_dir / "user1.json").exists() and (state_dir / "user2.json").exists()


def test_orca_command_template_is_configurable_and_persisted(service) -> None:
    command = "/opt/orca/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json"
    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        orca_command=command,
    )
    assert saved["orca_command"] == command
    assert service.dsh_configs.runtime_config_for_runtime()["orca_command"] == command
    # 旧客户端不传 orca_command 时保留已保存值
    preserved = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
    )
    assert preserved["orca_command"] == command


def test_capture_orca_readiness_supports_human_output(tmp_path) -> None:
    log = tmp_path / "orca.log"
    log.write_text(
        "Orca server ready\n"
        "Bound endpoint: ws://127.0.0.1:49000\n"
        "Web client URL: http://127.0.0.1:49000/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc\n"
        "Pairing URL: orca://pair?code=abc\n",
        encoding="utf-8",
    )
    captured = capture_orca_readiness(log)
    assert captured == {
        "pairing_url": "orca://pair?code=abc",
        "web_client_url": "http://127.0.0.1:49000/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc",
        "endpoint": "",
    }


def test_orca_startup_fails_when_web_client_is_missing(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    original_start = launcher.start

    def start_without_web_client(**kwargs):
        process = original_start(**kwargs)
        port = _command_port(kwargs["command"])
        log_path = Path(kwargs["log_path"])
        log_path.unlink(missing_ok=True)
        readiness = {
            "type": "orca_server_ready",
            "endpoint": f"ws://127.0.0.1:{port}",
            "boundEndpoint": f"ws://127.0.0.1:{port}",
            "pairing": {
                "available": True,
                "url": _pairing_url(port),
                "endpoint": f"ws://127.0.0.1:{port}",
                "deviceId": "device-1",
                "webClientUrl": None,
                "scope": "runtime",
            },
        }
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as handle:
            handle.write((json.dumps(readiness) + "\n").encode("utf-8"))
        return process

    launcher.start = start_without_web_client
    from agent_bridge.core.domain import ValidationError

    with pytest.raises(ValidationError, match="Web 客户端"):
        service.orca.authorize_workspace("user1", profile_key="safe")
    assert launcher.terminated, "缺少 Web 客户端时必须回收已启动的进程"
    # 启动失败也要恢复能力平面设置并清理托管文件
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    settings = _read_orca_settings(config_dir)
    assert "agentDefaultEnv" not in settings
    assert "agentDefaultSurface" not in settings
    assert "disabledTuiAgents" not in settings
    assert not (
        config_dir / ".agent-bridge" / "orca-defaults-state.json"
    ).exists()


# -- 代理路由与引导页 --


def test_orca_prefixes_route_and_stay_reserved() -> None:
    assert PROXY_PREFIX_ROUTES[ORCA_PERSONAL_PROXY_PREFIX] == ("orca", "personal")
    assert PROXY_PREFIX_ROUTES[ORCA_SHARED_PROXY_PREFIX] == ("orca", "shared")
    assert match_workspace_route("/agent-workspace-orca") == ("orca", "personal", "/")
    assert match_workspace_route("/agent-workspace-orca-shared") == ("orca", "shared", "/")
    assert match_workspace_route("/agent-workspace-orca-shared/ws") == (
        "orca", "shared", "/ws",
    )
    assert match_workspace_route("/agent-workspace-orca/assets/app.js") == (
        "orca", "personal", "/assets/app.js",
    )
    assert is_reserved_path("/agent-workspace-orca")
    assert is_reserved_path("/agent-workspace-orca-shared/assets/x")
    assert any(prefix.startswith("/agent-workspace-orca") for prefix in RESERVED_PATH_PREFIXES)
    assert workspace_route_for_referer("/agent-workspace-orca/web-index.html") == ("orca", "personal")
    assert workspace_route_for_referer("/agent-workspace-orca-shared/ws") == ("orca", "shared")


def test_bootstrap_html_rewrites_endpoint_to_proxy_ws() -> None:
    html = build_browser_bootstrap_html(
        pairing_url=_pairing_url(49000), prefix=ORCA_PERSONAL_PROXY_PREFIX
    )
    assert 'var prefix = "/agent-workspace-orca";' in html
    assert "location.host +" in html and '"/ws"' in html
    assert "web-index.html#pairing=" in html
    # 内部回环 endpoint/端口与原始配对 URL 不得出现在 HTML 响应中
    assert "127.0.0.1" not in html
    assert "49000" not in html
    assert _pairing_url(49000) not in html
    match = re.search(r"var offer = (\{.*?\});", html, re.S)
    assert match is not None
    offer = json.loads(match.group(1))
    assert "endpoint" not in offer
    assert offer["deviceToken"] == "device-token-1"
    assert offer["v"] == 2


def test_bootstrap_html_seeds_orca_web_defaults_in_local_storage() -> None:
    from agent_bridge.agent_workspace import orca_injection

    html = build_browser_bootstrap_html(
        pairing_url=_pairing_url(49000), prefix=ORCA_PERSONAL_PROXY_PREFIX
    )
    assert "__MANAGED_DEFAULTS_JSON__" not in html
    assert "__SETTINGS_STORAGE_KEY_JSON__" not in html
    assert "__DEFAULTS_MARKER_KEY_JSON__" not in html
    assert f'var settingsStorageKey = "{orca_injection.ORCA_WEB_SETTINGS_STORAGE_KEY}";' in html
    assert f'var defaultsMarkerKey = "{orca_injection.ORCA_WEB_DEFAULTS_MARKER_KEY}";' in html
    assert "seedManagedDefaults();" in html
    match = re.search(r"var managedDefaults = (\{.*?\});", html, re.S)
    assert match is not None
    managed = json.loads(match.group(1))
    assert managed == orca_injection.managed_orca_defaults()
    assert managed["agentDefaultSurface"] == "chat"
    assert len(managed["disabledTuiAgents"]) == 44
    assert "claude" in managed["disabledTuiAgents"]
    for enabled in ("dsh", "pi", "opencode2"):
        assert enabled not in managed["disabledTuiAgents"]


class _FakeRuntime:
    def __init__(self, adapter, target: str, pairing_url: str | None) -> None:
        self.adapter = adapter
        self._target = target
        self._pairing_url = pairing_url
        self.ensure_calls: list[tuple[str, str]] = []

    def require_runtime_target(self, user_id: str, *, scope: str = "personal") -> str | None:
        return self._target

    def ensure_running(self, user_id: str, *, workspace=None, scope: str = "personal"):
        self.ensure_calls.append((user_id, scope))
        return {"status": "running"}

    def pairing_entry(self, user_id: str, *, scope: str = "personal") -> str | None:
        return self._pairing_url


class _FakeBridgeService:
    def __init__(self, runtimes: dict[str, _FakeRuntime]) -> None:
        self.runtimes = runtimes
        self.dsh = runtimes.get("dsh")

    def workspace_runtime(self, agent: str, *, mode: str = "web"):
        return self.runtimes[agent]


def _identity_resolver() -> RequestIdentityResolver:
    return RequestIdentityResolver(IdentityConfig())


_CLIENT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36 AgentBridgeClient/1.0"
)


def _http_scope(path: str, user: str = "user1", query: str = "", **extra: str) -> dict:
    headers = [(b"x-agent-bridge-user", user.encode("utf-8"))]
    extra = dict(extra)
    extra.setdefault("user_agent", _CLIENT_UA)
    for name, value in extra.items():
        headers.append((name.replace("_", "-").encode("latin-1"), value.encode("utf-8")))
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": headers,
    }


def _drive(middleware, scope) -> tuple[int, dict[str, str], bytes]:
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


async def _rejecting_app(scope, receive, send):  # pragma: no cover - 不应穿透
    raise AssertionError("workspace middleware must consume matched path")


@pytest.mark.parametrize(
    ("path", "prefix"),
    [
        ("/agent-workspace-orca/", ORCA_PERSONAL_PROXY_PREFIX),
        ("/agent-workspace-orca-shared/", ORCA_SHARED_PROXY_PREFIX),
    ],
)
def test_orca_proxy_root_returns_browser_bootstrap(path: str, prefix: str) -> None:
    adapter = OrcaWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    runtime = _FakeRuntime(adapter, "http://127.0.0.1:49000", _pairing_url(49000))
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService({"orca": runtime}),
        identity_resolver=_identity_resolver(),
    )

    status, headers, body = _drive(middleware, _http_scope(path))

    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    assert headers["x-frame-options"] == "SAMEORIGIN"
    assert headers["content-security-policy"] == "frame-ancestors 'self'"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-content-type-options"] == "nosniff"
    html = body.decode("utf-8")
    assert f'var prefix = "{prefix}";' in html
    assert "127.0.0.1" not in html
    assert "49000" not in html
    assert _pairing_url(49000) not in html
    assert b"web-index.html#pairing=" in body


# -- 修复回归：端口段、重启配对捕获、日志秘密、边界校验与生命周期 --


def test_workspace_port_pools_do_not_overlap() -> None:
    """各 Web 工作台和网页终端的端口段必须互斥。"""
    from agent_bridge.agent_workspace.adapters import ADAPTERS
    from agent_bridge.agent_workspace.terminal_adapter import TERMINAL_ADAPTERS

    pools: dict[str, tuple[int, int]] = {}
    adapters = {**ADAPTERS, **{f"{slug}-terminal": cls for slug, cls in TERMINAL_ADAPTERS.items()}}
    for slug, adapter_cls in adapters.items():
        start = int(adapter_cls.port_base)
        pools[slug] = (start, start + int(adapter_cls.port_pool_size) - 1)
    assert ORCA_PORT_BASE == 49000
    assert pools["orca"] == (49000, 49049)
    ordered = sorted(pools.items(), key=lambda item: item[1][0])
    for (name_a, (_, end_a)), (name_b, (start_b, _)) in zip(ordered, ordered[1:]):
        assert end_a < start_b, f"端口段重叠：{name_a} 与 {name_b}"


def test_capture_readiness_respects_min_offset_and_expected_port(tmp_path) -> None:
    log = tmp_path / "orca.log"
    old_line = json.dumps(_readiness_payload(49000)) + "\n"
    old_bytes = old_line.encode("utf-8")
    log.write_bytes(old_bytes)
    # 只有旧运行记录时，按新端口过滤不得误捕
    assert capture_orca_readiness(
        log, min_offset=0, expected_port=49001
    ) is None
    new_line = json.dumps(_readiness_payload(49001)) + "\n"
    with log.open("ab") as handle:
        handle.write(new_line.encode("utf-8"))
    captured = capture_orca_readiness(
        log, min_offset=len(old_bytes), expected_port=49001
    )
    assert captured is not None
    assert captured["pairing_url"] == _pairing_url(49001)
    assert captured["endpoint"] == "ws://127.0.0.1:49001"

    # 新输出明确 pairing.available=false 时立即抛出，不继续回溯旧记录
    unavailable = {
        "type": "orca_server_ready",
        "endpoint": "ws://127.0.0.1:49000",
        "boundEndpoint": "ws://127.0.0.1:49000",
        "pairing": {"available": False},
    }
    offset = log.stat().st_size
    with log.open("ab") as handle:
        handle.write((json.dumps(unavailable) + "\n").encode("utf-8"))
    with pytest.raises(OrcaPairingUnavailableError):
        capture_orca_readiness(log, min_offset=offset, expected_port=49000)


def test_orca_restart_captures_new_pairing_from_appended_log(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    first = service.orca.authorize_workspace("user1", profile_key=None)
    first_port = launcher.starts[0]["port"]
    assert first["status"] == "running"
    service.orca.stop_runtime("user1")

    # 第二次启动端口不同，且新进程稍后才追加就绪 JSON：旧日志仍有旧配对入口
    monkeypatch.setattr(
        service.orca, "_port_in_use", staticmethod(lambda port: port == first_port)
    )
    launcher.readiness_delay = 0.3
    second = service.orca.authorize_workspace("user1", profile_key=None)
    assert second["status"] == "running"
    second_port = launcher.starts[1]["port"]
    assert second_port != first_port
    state = json.loads(
        (service.orca.paths.run_dir / "orca-runtimes" / "user1.json").read_text(encoding="utf-8")
    )
    assert state["pairing_url"] == _pairing_url(second_port)
    assert state["pairing_url"] != _pairing_url(first_port)
    assert state["pairing_url"] == _pairing_url(second_port)


def test_orca_restart_ignores_old_unavailable_record_before_start(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    log_path = service.orca.paths.logs_dir / "orca-runtimes" / "user1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stale = {
        "type": "orca_server_ready",
        "endpoint": "ws://127.0.0.1:49000",
        "boundEndpoint": "ws://127.0.0.1:49000",
        "pairing": {"available": False},
    }
    log_path.write_text(json.dumps(stale) + "\n", encoding="utf-8")

    result = service.orca.authorize_workspace("user1", profile_key=None)
    assert result["status"] == "running"
    assert launcher.starts[0]["port"] == 49000


def test_orca_startup_fails_immediately_when_pairing_disabled(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    launcher.readiness_override = lambda port: {
        "type": "orca_server_ready",
        "endpoint": f"ws://127.0.0.1:{port}",
        "boundEndpoint": f"ws://127.0.0.1:{port}",
        "pairing": {"available": False},
    }
    from agent_bridge.core.domain import ValidationError

    started = time.monotonic()
    with pytest.raises(ValidationError, match="pairing.available=false"):
        service.orca.authorize_workspace("user1", profile_key=None)
    assert time.monotonic() - started < 3.0
    assert launcher.terminated, "禁用配对时必须回收已启动的进程"


def test_orca_tail_log_redacts_pairing_secrets(tmp_path) -> None:
    secret_token = "super-secret-device-token-xyz"
    pairing_url = _pairing_url(49000, device_token=secret_token)
    log = tmp_path / "orca.log"
    log.write_text(
        json.dumps(_readiness_payload(49000, device_token=secret_token))
        + '\n{"deviceToken":"' + secret_token + '"}\n'
        + f"Pairing URL: {pairing_url}\n",
        encoding="utf-8",
    )
    redacted = redact_orca_secrets(log.read_text(encoding="utf-8"))
    assert secret_token not in redacted
    assert pairing_url not in redacted
    assert "orca://pair?code=***" in redacted
    assert "deviceToken" in redacted and "***" in redacted
    # 服务层 _tail_log 同样脱敏
    from agent_bridge.agent_workspace.orca_service import OrcaRuntimeService

    tail = OrcaRuntimeService._tail_log(log)
    assert secret_token not in tail
    assert pairing_url not in tail
    assert "orca://pair?code=***" in tail


def test_orca_start_failure_error_tail_redacts_secret(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    secret_token = "secret-in-error-tail-123"
    def payload_with_plain_token(port):
        payload = _readiness_payload(port, device_token=secret_token)
        payload["deviceToken"] = secret_token
        return payload

    launcher.readiness_override = payload_with_plain_token

    # 让进程启动后立即退出，触发通用 runtime 的失败日志尾部回显
    original_start = launcher.start

    def start_then_exit(**kwargs):
        process = original_start(**kwargs)
        process.returncode = 1
        return process

    launcher.start = start_then_exit
    monkeypatch.setattr(service.orca, "_probe_port", staticmethod(lambda port, state=None: False))
    from agent_bridge.core.domain import ValidationError

    with pytest.raises(ValidationError) as excinfo:
        service.orca.authorize_workspace("user1", profile_key=None)
    message = str(excinfo.value)
    assert secret_token not in message
    assert "orca://pair?code=***" in message


def test_workspace_launcher_log_file_is_0600(tmp_path) -> None:
    import pwd

    entry = pwd.getpwuid(os.getuid())
    identity = LinuxIdentity(
        user=entry.pw_name, uid=os.getuid(), gid=os.getgid(), home=tmp_path
    )
    log_path = tmp_path / "logs" / "orca.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("old\n", encoding="utf-8")
    log_path.chmod(0o644)
    launcher = PopenDshLauncher()
    process = launcher.start(
        command=[sys.executable, "-c", "print('hello')"],
        env=os.environ.copy(),
        cwd=tmp_path,
        log_path=log_path,
        identity=identity,
    )
    process.wait(timeout=10)
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    content = log_path.read_text(encoding="utf-8")
    assert "old" in content and "hello" in content


def test_orca_normalize_command_rejects_invalid_templates() -> None:
    assert normalize_orca_command("") == DEFAULT_ORCA_SERVE_COMMAND
    valid = "/opt/orca/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json"
    assert normalize_orca_command(valid) == valid
    invalid = [
        "orca-ide serve --bind 127.0.0.1 --json",
        "orca-ide serve --port {http_port}",
        'orca-ide serve --port {port} --bind "127.0.0.1',
        "orca-ide serve --port {port}\n--json",
        "orca-ide serve --port {port",
        "orca-ide serve --port }",
        "orca-ide serve --port {port!r}",
        "orca-ide serve --port {port:04d}",
        "orca-ide serve --port {}",
        "orca-ide serve --port",
    ]
    from agent_bridge.core.domain import ValidationError

    for template in invalid:
        with pytest.raises(ValidationError):
            normalize_orca_command(template)


def test_orca_invalid_saved_command_does_not_block_runtime_config_read(
    service, home, passwd_lookup, monkeypatch
) -> None:
    from agent_bridge.core.domain import ValidationError

    configure_runtime(service)
    # 写路径严格拒绝非法模板
    with pytest.raises(ValidationError):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
            idle_timeout_minutes=120,
            orca_command='orca-ide serve --port {port} "unterminated',
        )
    # 模拟历史脏值直接落入仓库：读路径不得阻断全局配置读取
    repo = service.dsh_configs._repo
    repo.save_runtime_config(
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="",
        available_models=[],
        model_vision={},
        orca_command='orca-ide serve --port {port} "unterminated',
    )
    resolved = service.dsh_configs.runtime_config_for_runtime()
    assert resolved["orca_command"] == 'orca-ide serve --port {port} "unterminated'
    # 启动 Orca 时才给出明确的模板校验错误
    install_fakes(service, home, passwd_lookup, monkeypatch)
    with pytest.raises(ValidationError, match="引号"):
        service.orca.authorize_workspace("user1", profile_key=None)


def test_orca_profile_switch_restarts_and_reinjects(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    service.governance.upsert_profile("user1", "other", "其它平面", "", "active")
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    first = service.orca.authorize_workspace("user1", profile_key="safe")
    assert first["profile_key"] == "safe"
    first_token = service.orca.capabilities.current_for_user("user1").token
    assert launcher.starts[0]["env"]["AGENT_BRIDGE_ORCA_CAPABILITY"] == first_token
    # 相同平面复用实例，不重签也不重启
    reused = service.orca.authorize_workspace("user1", profile_key="safe")
    assert reused["profile_key"] == "safe"
    assert len(launcher.starts) == 1

    # 切换能力平面：旧实例回收，新 token/Profile 重新注入
    second = service.orca.authorize_workspace("user1", profile_key="other")
    assert second["profile_key"] == "other"
    assert len(launcher.starts) == 2
    assert launcher.starts[0]["pid"] in launcher.terminated
    second_token = service.orca.capabilities.current_for_user("user1").token
    assert second_token != first_token
    assert launcher.starts[1]["env"]["AGENT_BRIDGE_ORCA_CAPABILITY"] == second_token
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    pi_mcp = json.loads(
        (config_dir / ".agent-bridge" / "pi-agent" / "mcp.json").read_text(encoding="utf-8")
    )
    assert pi_mcp["mcpServers"]["agent-bridge"]["headers"][
        "X-Agent-Bridge-MetaMCP-Profile"
    ] == "other"
    dsh_patch = (
        config_dir / ".agent-bridge" / "dsh-home" / "cordis.patch.yml"
    ).read_text(encoding="utf-8")
    assert "X-Agent-Bridge-MetaMCP-Profile: other" in dsh_patch
    assert second_token in dsh_patch
    assert first_token not in dsh_patch
    # Profile 切换后 OpenCode 状态目录仍隔离在 capability 目录内
    opencode_settings = _read_orca_settings(config_dir)["agentDefaultEnv"]["opencode"]
    assert opencode_settings["XDG_STATE_HOME"] == str(
        config_dir / ".agent-bridge" / "capability" / "opencode" / "state"
    )

    # 无权 Profile 仍按既有权限规则拒绝，不影响现有实例
    with pytest.raises(Exception):
        service.orca.authorize_workspace("user1", profile_key="missing-profile")
    assert len(launcher.starts) == 2

    # 清空能力平面：回收实例并清理注入文件/恢复设置
    third = service.orca.authorize_workspace("user1", profile_key=None)
    assert third["profile_key"] is None
    assert len(launcher.starts) == 3
    assert "AGENT_BRIDGE_ORCA_CAPABILITY" not in launcher.starts[2]["env"]
    assert "DSH_HOME" not in launcher.starts[2]["env"]
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    assert service.orca.capabilities.current_for_user("user1") is None
    public = service.orca.runtime_status("user1")
    assert public["profile_key"] is None


class _StaticHttpServer:
    def __init__(self) -> None:
        self.port = 0
        self.requests: list[tuple[str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                bodies = {
                    "/web-index.html": (b"<html>orca-web-index</html>", "text/html"),
                    "/assets/app.js": (b"console.log('orca-asset')", "application/javascript"),
                }
                body, content_type = bodies.get(self.path, (b"not found", "text/plain"))
                self.send_response(200 if self.path in bodies else 404)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


class _EchoWebSocketServer:
    def __init__(self) -> None:
        self.port = 0
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        from websockets.asyncio.server import serve

        async def _run() -> None:
            async def handler(connection) -> None:
                async for message in connection:
                    await connection.send(message)

            async with serve(handler, "127.0.0.1", 0, max_size=None) as server:
                self.port = server.sockets[0].getsockname()[1]
                self._ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.05)

        self._thread = threading.Thread(target=asyncio.run, args=(_run(),), daemon=True)
        self._thread.start()
        assert self._ready.wait(5), "echo websocket server did not start"

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _register_runtime_state(app_service, *, port: int, fake_pid: int = 424242, scope="personal") -> None:
    state = {
        "user_id": "groupa" if scope == "shared" else "user1",
        "scope": scope,
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": fake_pid,
        "port": port,
        "config_dir": "",
        "log_path": "",
        "profile_key": None,
        "started_at": time.time(),
        "last_access_at": time.time(),
    }
    runtime_key = "groupa" if scope == "shared" else "user1"
    app_service.orca._write_state(scope, runtime_key, state)


def test_orca_proxy_serves_static_web_client_assets(service, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from agent_bridge.api.app import create_app

    configure_runtime(service)
    server = _StaticHttpServer()
    try:
        client = TestClient(create_app(service.paths, {"root"}))
        app_service = client.app.state.agent_bridge_service
        fake_pid = 424242
        monkeypatch.setattr(app_service.orca, "_pid_alive", staticmethod(lambda pid: pid == fake_pid))
        monkeypatch.setattr(
            app_service.orca,
            "_probe_port",
            staticmethod(lambda port, state=None: port == server.port),
        )
        _register_runtime_state(app_service, port=server.port, fake_pid=fake_pid)
        headers = {
            "X-Agent-Bridge-User": "user1",
            "Cookie": "agent_bridge_admin=platform-secret; orca=client-cookie",
            "User-Agent": _CLIENT_UA,
        }
        index = client.get("/agent-workspace-orca/web-index.html", headers=headers)
        assert index.status_code == 200
        assert index.content == b"<html>orca-web-index</html>"
        assert index.headers["content-type"].startswith("text/html")
        asset = client.get("/agent-workspace-orca/assets/app.js", headers=headers)
        assert asset.status_code == 200
        assert asset.content == b"console.log('orca-asset')"
        assert asset.headers["content-type"].startswith("application/javascript")
        requested_paths = [path for path, _ in server.requests]
        assert requested_paths == ["/web-index.html", "/assets/app.js"]
        # 平台 Cookie 不得透传给 Orca
        for _, forwarded in server.requests:
            assert "cookie" not in forwarded
    finally:
        server.stop()


def test_orca_proxy_websocket_relay_and_origin_guard(service, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from agent_bridge.api.app import create_app

    configure_runtime(service)
    server = _EchoWebSocketServer()
    server.start()
    try:
        client = TestClient(create_app(service.paths, {"root"}))
        app_service = client.app.state.agent_bridge_service
        fake_pid = 424242
        monkeypatch.setattr(app_service.orca, "_pid_alive", staticmethod(lambda pid: pid == fake_pid))
        monkeypatch.setattr(
            app_service.orca,
            "_probe_port",
            staticmethod(lambda port, state=None: port == server.port),
        )
        _register_runtime_state(app_service, port=server.port, fake_pid=fake_pid)
        _register_runtime_state(app_service, port=server.port, fake_pid=fake_pid, scope="shared")

        for path in ("/agent-workspace-orca/ws", "/agent-workspace-orca-shared/ws"):
            with client.websocket_connect(
                path,
                headers={"X-Agent-Bridge-User": "user1", "Origin": "http://testserver", "User-Agent": _CLIENT_UA},
            ) as websocket:
                websocket.send_text("hello-orca")
                assert websocket.receive_text() == "hello-orca"

            with pytest.raises(WebSocketDisconnect) as cross_error:
                with client.websocket_connect(
                    path,
                    headers={
                        "X-Agent-Bridge-User": "user1",
                        "Origin": "https://evil.example",
                        "User-Agent": _CLIENT_UA,
                    },
                ):
                    pass
            assert cross_error.value.code == 1008

            with pytest.raises(WebSocketDisconnect) as missing_error:
                with client.websocket_connect(
                    path, headers={"X-Agent-Bridge-User": "user1", "User-Agent": _CLIENT_UA}
                ):
                    pass
            assert missing_error.value.code == 1008
    finally:
        server.stop()


def test_orca_lifecycle_stop_and_idle_reap(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "user1.json"

    service.orca.authorize_workspace("user1", profile_key=None)
    first_pid = launcher.starts[0]["pid"]
    stopped = service.orca.stop_runtime("user1")
    assert stopped["stopped"] is True
    assert first_pid in launcher.terminated
    assert not state_path.exists()
    assert service.orca.runtime_status("user1")["status"] == "stopped"

    service.orca.authorize_workspace("user1", profile_key=None)
    second_pid = launcher.starts[1]["pid"]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["last_access_at"] = time.time() - 121 * 60
    service.orca._write_state("personal", "user1", state)
    reaped = service.orca.stop_idle_expired()
    assert reaped == ["user1"]
    assert second_pid in launcher.terminated
    assert not state_path.exists()


def test_orca_defaults_apply_without_profile_and_restore_on_stop(
    service, home, passwd_lookup, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import orca_injection

    configure_runtime(service)
    install_fakes(service, home, passwd_lookup, monkeypatch)

    started = service.orca.authorize_workspace("user1", profile_key=None)
    assert started["status"] == "running"
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    settings = _read_orca_settings(config_dir)
    assert settings["agentDefaultSurface"] == "chat"
    assert settings["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    assert "agentDefaultEnv" not in settings
    assert (config_dir / ".agent-bridge" / "orca-defaults-state.json").is_file()

    stopped = service.orca.stop_runtime("user1")
    assert stopped["stopped"] is True
    restored = _read_orca_settings(config_dir)
    assert "agentDefaultSurface" not in restored
    assert "disabledTuiAgents" not in restored
    assert not (
        config_dir / ".agent-bridge" / "orca-defaults-state.json"
    ).exists()

    # 重启后重新注入托管默认，停止时依旧按原值恢复
    service.orca.authorize_workspace("user1", profile_key=None)
    restarted = _read_orca_settings(config_dir)
    assert restarted["agentDefaultSurface"] == "chat"
    assert restarted["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    service.orca.stop_runtime("user1")
    assert "agentDefaultSurface" not in _read_orca_settings(config_dir)


def test_orca_shared_scope_applies_defaults_and_restores(
    service, home, passwd_lookup, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import orca_injection

    configure_runtime(service)
    install_fakes(service, home, passwd_lookup, monkeypatch)

    service.orca.authorize_workspace("user1", profile_key="safe", scope="shared")
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "groupa"
    settings = _read_orca_settings(config_dir)
    assert settings["agentDefaultSurface"] == "chat"
    assert settings["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    assert "agentDefaultEnv" in settings

    service.orca.stop_runtime("user1", scope="shared")
    restored = _read_orca_settings(config_dir)
    assert "agentDefaultSurface" not in restored
    assert "disabledTuiAgents" not in restored
    assert "agentDefaultEnv" not in restored


def test_orca_stop_runtime_restores_injected_settings(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    service.orca.authorize_workspace("user1", profile_key="safe")
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    assert (config_dir / ".agent-bridge" / "capability" / "state.json").is_file()
    assert "agentDefaultEnv" in _read_orca_settings(config_dir)

    stopped = service.orca.stop_runtime("user1")
    assert stopped["stopped"] is True
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    assert "agentDefaultEnv" not in _read_orca_settings(config_dir)
    assert service.orca.capabilities.current_for_user("user1") is None
    assert launcher.terminated


def test_orca_lifecycle_recover_keeps_alive_personal_and_stops_shared(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    state_dir = service.orca.paths.run_dir / "orca-runtimes"

    service.orca.authorize_workspace("user1", profile_key=None)
    dead_state = {
        "agent": "orca",
        "user_id": "user2",
        "scope": "personal",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": 999999,
        "port": 49049,
        "started_at": time.time(),
        "last_access_at": time.time(),
    }
    service.orca._write_state("personal", "user2", dead_state)
    service.orca.authorize_workspace("user1", profile_key=None, scope="shared")
    shared_pid = launcher.starts[-1]["pid"]

    result = service.orca.recover()
    assert result == {"kept": 1, "cleaned": 1, "stopped_shared": 1}
    assert (state_dir / "user1.json").exists()
    assert not (state_dir / "user2.json").exists()
    assert not (state_dir / "shared" / "groupa.json").exists()
    assert shared_pid in launcher.terminated


def test_orca_pairing_entry_self_heals_from_log_and_shared_is_stable(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    service.orca.authorize_workspace("user1", profile_key=None)
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "user1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    expected = state["pairing_url"]
    state.pop("pairing_url")
    state.pop("auth_secret", None)
    service.orca._write_state("personal", "user1", state)
    assert service.orca.pairing_entry("user1") == expected
    healed = json.loads(state_path.read_text(encoding="utf-8"))
    assert healed["pairing_url"] == expected
    assert healed["auth_secret"] == expected

    service.orca.authorize_workspace("user1", profile_key=None, scope="shared")
    shared_url = service.orca.pairing_entry("user1", scope="shared")
    assert shared_url == _pairing_url(launcher.starts[-1]["port"])
    assert service.orca.pairing_entry("user2", scope="shared") == shared_url
    adapter = service.orca.adapter
    first_html = adapter.browser_bootstrap_html(
        service.orca, user_id="user1", workspace_scope="shared", prefix=ORCA_SHARED_PROXY_PREFIX
    )
    second_html = adapter.browser_bootstrap_html(
        service.orca, user_id="user2", workspace_scope="shared", prefix=ORCA_SHARED_PROXY_PREFIX
    )
    assert first_html is not None and first_html == second_html


def test_bootstrap_html_invalid_pairing_shows_readable_error_without_loopback() -> None:
    html = build_browser_bootstrap_html(
        pairing_url="orca://pair?code=not-a-valid-offer!!!",
        prefix=ORCA_SHARED_PROXY_PREFIX,
    )
    assert "配对数据无效" in html
    assert "127.0.0.1" not in html
    assert "not-a-valid-offer" not in html
    assert 'var offer = null;' in html
    assert "var bootstrapError = " in html


def test_orca_stop_failure_keeps_state_and_skips_restore(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    service.orca.authorize_workspace("user1", profile_key="safe")
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    injection_state = config_dir / ".agent-bridge" / "capability" / "state.json"
    assert injection_state.is_file()
    called: list[str] = []
    original_on_stopped = service.orca.adapter.on_stopped
    monkeypatch.setattr(
        service.orca.adapter,
        "on_stopped",
        lambda *args, **kwargs: called.append("on_stopped") or True,
    )
    monkeypatch.setattr(
        service.orca,
        "_terminate_pid",
        lambda pid, *, grace_seconds, mark=None: False,
    )
    monkeypatch.setattr(
        service.orca,
        "_collect_runtime_pids",
        lambda pid, mark=None: {int(pid)} if pid else set(),
    )

    result = service.orca.stop_runtime("user1")

    assert result["stopped"] is False
    assert called == []
    assert injection_state.is_file()
    assert (service.orca.paths.run_dir / "orca-runtimes" / "user1.json").exists()
    assert "agentDefaultEnv" in _read_orca_settings(config_dir)
    monkeypatch.setattr(service.orca.adapter, "on_stopped", original_on_stopped)
    assert launcher.starts


def test_orca_on_stopped_skips_db_restore_while_pid_alive(
    tmp_path, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import orca_injection
    from agent_bridge.agent_workspace.launcher import LinuxIdentity

    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    identity = LinuxIdentity("groupa", os.getuid(), os.getgid(), home)
    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url="http://127.0.0.1:8321/mcp",
        capability_token="token-alive",
    )
    adapter = OrcaWorkspaceAdapter(
        configs=None, mcp_url="http://127.0.0.1:8321/mcp"
    )
    state = {"pid": os.getpid(), "config_dir": str(config_dir)}

    handled = adapter.on_stopped(state, scope="personal", runtime_key="user1")

    assert handled is False
    assert (config_dir / ".agent-bridge" / "capability" / "state.json").is_file()
    assert "agentDefaultEnv" in _read_orca_settings(config_dir)


def test_workspace_launcher_missing_executable_raises_validation_error(
    tmp_path,
) -> None:
    from agent_bridge.agent_workspace.launcher import LinuxIdentity
    from agent_bridge.core.domain import ValidationError

    identity = LinuxIdentity(
        "current", os.getuid(), os.getgid(), tmp_path
    )
    launcher = PopenDshLauncher()
    with pytest.raises(ValidationError, match="可执行文件不存在"):
        launcher.start(
            command=["/nonexistent/orca-ide", "serve", "--port", "49000"],
            env=os.environ.copy(),
            cwd=tmp_path,
            log_path=tmp_path / "orca.log",
            identity=identity,
        )


@pytest.mark.parametrize("scope", ["personal", "shared"])
def test_orca_refresh_and_proxy_reject_disabled_runtime_profile(
    service, home, passwd_lookup, monkeypatch, scope
):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from agent_bridge.api.routes.agent_workspace import create_agent_workspace_routes
    from agent_bridge.core.domain import AgentBridgeError

    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    resolver = RequestIdentityResolver(IdentityConfig(sso_secret="orca-test-sso-secret-at-least-32-bytes"))
    def sso_cookie(user: str) -> str:
        token = jwt.encode(
            {"user_id": user, "exp": int(time.time()) + 3600},
            "orca-test-sso-secret-at-least-32-bytes",
            algorithm="HS256",
        )
        return f"agent_bridge_sso={token}"

    app = FastAPI()
    app.add_middleware(AgentWorkspaceProxyMiddleware, service=service, identity_resolver=resolver)

    def actor(request: Request) -> str:
        return resolver.resolve(request).user_id

    @app.exception_handler(AgentBridgeError)
    async def agent_error(request: Request, exc: AgentBridgeError):
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)

    app.include_router(
        create_agent_workspace_routes(service, actor, identity_resolver=resolver),
        prefix="/api/v1",
    )
    client = TestClient(app)
    headers = {
        "User-Agent": _CLIENT_UA,
        "X-Agent-Bridge-User": "user1",
        "Origin": "http://testserver",
        "Cookie": sso_cookie("user1"),
    }
    preflight = f"/api/v1/agent-workspace/orca/refresh-access?scope={scope}"
    assert client.post(preflight, headers={k: v for k, v in headers.items() if k != "Cookie"}).status_code == 409
    assert client.post(preflight, headers=headers).status_code == 409
    assert launcher.starts == []

    service.orca.authorize_workspace("user1", scope=scope, profile_key="safe")
    state_path = next((service.paths.run_dir / "orca-runtimes").rglob("*.json"))
    before = state_path.read_bytes()
    now = int(time.time())
    token = jwt.encode({"user_id": "user1", "user_name": "user1", "iat": now, "exp": now + 43200},
                       resolver.config.sso_secret, algorithm="HS256")
    legacy = {**headers, "Cookie": f"agent_bridge_sso={token}"}
    assert client.post(preflight, headers=legacy).status_code == 204
    result = client.post(preflight, headers=headers)
    assert result.status_code == 204
    assert result.content == b""
    assert result.headers["Cache-Control"] == "no-store"
    assert state_path.read_bytes() == before

    if scope == "shared":
        service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
        service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupa")
        service.access.set_user_group(actor="root", user_id="user2", group_key="groupb")
        other_member = {
            **headers,
            "X-Agent-Bridge-User": "user2",
            "Cookie": sso_cookie("user2"),
        }
        assert client.post(preflight, headers=other_member).status_code == 403

    service.governance.upsert_profile("user1", "safe", "安全平面", "", "disabled")
    rejected = client.post(preflight, headers=headers)
    assert rejected.status_code == 403
    assert "能力平面已停用" in rejected.json()["detail"]

    prefix = service.orca.workspace_url(scope)
    response = client.get(prefix + "web-index.html", headers=headers)
    assert response.status_code == 403
    assert "能力平面已停用" in response.text
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(prefix + "ws", headers=headers):
            pytest.fail("已停用能力平面的 Orca WebSocket 不应接受连接")
    assert exc_info.value.code == 1008
    assert "能力平面已停用" in exc_info.value.reason
    assert len(launcher.starts) == 1
    assert state_path.read_bytes() == before


def test_orca_running_target_requires_current_group_and_linux_mapping(
    service, home, passwd_lookup, monkeypatch
):
    from agent_bridge.core.domain import AccessDenied

    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)
    service.orca.authorize_workspace("user1", scope="personal", profile_key=None)
    service.orca.authorize_workspace("user1", scope="shared", profile_key=None)
    personal = service.orca.require_runtime_target("user1", scope="personal", touch=False)
    shared = service.orca.require_runtime_target("user2", scope="shared", touch=False)
    assert personal and shared and personal != shared

    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupb")
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupb")
    assert service.orca.require_runtime_target("user1", scope="shared", touch=False) is None
    with pytest.raises(AccessDenied, match="归属或映射已变更"):
        service.orca.require_runtime_target("user1", scope="personal", touch=False)

    # 共享实例按当前小组映射的 Linux 用户解析，多个小组映射同一用户时仍可共享。
    service.dsh_configs.save_group_config("root", group_key="groupb", linux_user="groupa")
    assert service.orca.require_runtime_target("user1", scope="shared", touch=False) == shared
    service.access.set_user_group(actor="root", user_id="user1", group_key=None)
    for scope in ("personal", "shared"):
        with pytest.raises(AccessDenied, match="尚未分配小组"):
            service.orca.require_runtime_target("user1", scope=scope, touch=False)
    assert len(launcher.starts) == 2
