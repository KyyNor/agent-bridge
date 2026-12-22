"""Orca 工作台（AppImage serve / Web 模式）的启动、隔离与代理测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import types
from pathlib import Path
from urllib.parse import quote

import pytest

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
from agent_bridge.agent_workspace.adapters.orca import (
    ORCA_PERSONAL_PROXY_PREFIX,
    ORCA_SHARED_PROXY_PREFIX,
    OrcaWorkspaceAdapter,
    build_browser_bootstrap_html,
    capture_orca_readiness,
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


def _pairing_url(port: int) -> str:
    payload = {
        "v": 2,
        "endpoint": f"ws://127.0.0.1:{port}",
        "deviceToken": "device-token-1",
        "publicKeyB64": "public-key-1",
        "pairedDeviceId": "device-1",
        "scope": "runtime",
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"orca://pair?code={encoded}"


class FakeLauncher:
    def __init__(self, pid: int = 490001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.terminated: list[int] = []

    def start(self, *, command, env, cwd, log_path, identity):
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = 0
        if "--port" in command:
            try:
                port = int(command[command.index("--port") + 1])
            except (IndexError, ValueError):
                port = 0
        pairing_url = _pairing_url(port)
        web_client_url = (
            f"http://127.0.0.1:{port}/web-index.html#pairing="
            + quote(pairing_url, safe="")
        )
        readiness = {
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
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(json.dumps(readiness, ensure_ascii=False) + "\n", encoding="utf-8")
        self.starts.append({
            "pid": process.pid,
            "command": list(command),
            "env": dict(env),
            "cwd": str(cwd),
            "port": port,
            "log_path": str(log_path),
        })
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
    assert set(svc.workspace_agents) == {"dsh", "pi", "dshbot", "orca"}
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
    assert result["workspace_url"] == "/agent-workspace-orca/"
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "user1"
    assert result["config_dir"] == str(config_dir)
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "user1.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["config_dir"] == str(config_dir)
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
    # Orca 不注入模型 API Key；组级密钥不得出现在进程环境里
    assert "sk-secret" not in " ".join(f"{key}={value}" for key, value in env.items())
    # 公开状态不暴露配对秘密或进程内部细节
    public = service.orca.runtime_status("user1")
    assert "auth_secret" not in public and "pairing_url" not in public
    assert "pid" not in public and "port" not in public


def test_orca_shared_scope_uses_linux_user_profile(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.orca.authorize_workspace("user1", profile_key="safe", scope="shared")

    assert result["status"] == "running"
    assert result["scope"] == "shared"
    assert result["workspace_url"] == "/agent-workspace-orca-shared/"
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "orca" / "groupa"
    assert result["config_dir"] == str(config_dir)
    state_path = service.orca.paths.run_dir / "orca-runtimes" / "shared" / "groupa.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["user_id"] == "groupa"
    assert state["scope"] == "shared"
    assert state["profile_key"] == "safe"
    assert launcher.starts[0]["env"]["ORCA_USER_DATA_PATH"] == str(config_dir)
    assert launcher.starts[0]["env"][ORCA_RUNTIME_MARK_ENV] == "shared:groupa"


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
        "Bound endpoint: ws://127.0.0.1:48900\n"
        "Web client URL: http://127.0.0.1:48900/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc\n"
        "Pairing URL: orca://pair?code=abc\n",
        encoding="utf-8",
    )
    captured = capture_orca_readiness(log)
    assert captured == {
        "pairing_url": "orca://pair?code=abc",
        "web_client_url": "http://127.0.0.1:48900/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc",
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
        readiness = {
            "type": "orca_server_ready",
            "pairing": {
                "available": True,
                "url": _pairing_url(48900),
                "endpoint": "ws://127.0.0.1:48900",
                "deviceId": "device-1",
                "webClientUrl": None,
                "scope": "runtime",
            },
        }
        Path(kwargs["log_path"]).write_text(json.dumps(readiness) + "\n", encoding="utf-8")
        return process

    launcher.start = start_without_web_client
    from agent_bridge.core.domain import ValidationError

    with pytest.raises(ValidationError, match="Web 客户端"):
        service.orca.authorize_workspace("user1", profile_key="safe")
    assert launcher.terminated, "缺少 Web 客户端时必须回收已启动的进程"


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
        pairing_url=_pairing_url(48900), prefix=ORCA_PERSONAL_PROXY_PREFIX
    )
    assert 'var prefix = "/agent-workspace-orca";' in html
    assert 'location.host +\n            prefix +\n            "/ws"' in html
    assert _pairing_url(48900) in html
    assert 'var target = prefix + "/web-index.html";' in html
    assert '#pairing=' in html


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


def _http_scope(path: str, user: str = "user1", query: str = "", **extra: str) -> dict:
    headers = [(b"x-agent-bridge-user", user.encode("utf-8"))]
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
    runtime = _FakeRuntime(adapter, "http://127.0.0.1:48900", _pairing_url(48900))
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService({"orca": runtime}),
        identity_resolver=_identity_resolver(),
    )

    status, headers, body = _drive(middleware, _http_scope(path))

    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    html = body.decode("utf-8")
    assert f'var prefix = "{prefix}";' in html
    assert _pairing_url(48900) in html
    assert b'var target = prefix + "/web-index.html";' in body
    assert b"#pairing=" in body
