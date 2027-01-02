"""DSH Bots 工作台（#55）的 adapter、隔离、插件集与代理测试。"""

from __future__ import annotations

import asyncio
import json
import os
import types
from pathlib import Path

import httpx
import pytest
import yaml

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
from agent_bridge.agent_workspace.adapters.dshbot import (
    DSHBOT_PERSONAL_PROXY_PREFIX,
    DSHBOT_SHARED_PROXY_PREFIX,
    DshBotWorkspaceAdapter,
)
from agent_bridge.agent_workspace.launcher import RunCommandResult
from agent_bridge.agent_workspace.process_tree import DSHBOT_RUNTIME_MARK_ENV
from agent_bridge.api.workspace_proxy import (
    AgentWorkspaceProxyMiddleware,
    PROXY_PREFIX_ROUTES,
    RESERVED_PATH_PREFIXES,
    is_reserved_path,
    match_workspace_route,
    workspace_route_for_referer,
)
from agent_bridge.dsh.injection import model_overlay_path
from agent_bridge.dsh.workspace import mcp_overlay_path


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode = None

    def poll(self) -> int | None:
        return self.returncode


class FakeLauncher:
    def __init__(self, pid: int = 460001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.once_calls: list[list[str]] = []
        self.order: list[tuple[str, object]] = []

    def start(self, *, command, env, cwd, log_path, identity):
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = 0
        if "--port" in command:
            try:
                port = int(command[command.index("--port") + 1])
            except (IndexError, ValueError):
                port = 0
        self.starts.append({
            "pid": process.pid,
            "command": list(command),
            "env": dict(env),
            "cwd": str(cwd),
            "port": port,
            "log_path": str(log_path),
        })
        self.order.append(("start", process.pid))
        return process

    @staticmethod
    def _materialize_added_package(command: list[str], env: dict[str, str]) -> None:
        if len(command) < 6 or command[1] != "plugin" or command[4] != "add":
            return
        dsh_home = env.get("DSH_HOME")
        if not dsh_home:
            return
        profile = command[3]
        spec = command[5]
        if "@" in spec[1:]:
            name, _, version = spec.rpartition("@")
        else:
            name, version = spec, "0.0.0"
        package_dir = (
            Path(dsh_home) / "profiles" / profile / "node_modules" / Path(*name.split("/"))
        )
        package_dir.mkdir(parents=True, exist_ok=True)
        (package_dir / "package.json").write_text(
            json.dumps({"name": name, "version": version}), encoding="utf-8"
        )

    def run_once(self, *, command, env, cwd, identity, timeout_seconds):
        self.once_calls.append(list(command))
        self.order.append(("install", command[-1]))
        self._materialize_added_package(list(command), dict(env))
        return RunCommandResult(returncode=0, stdout="installed", stderr="")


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


def configure_runtime(service) -> None:
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
    )
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user="groupa",
        default_model="gpt-x",
        api_key="sk-secret",
    )


def install_fakes(service, home, passwd_lookup, monkeypatch) -> FakeLauncher:
    launcher = FakeLauncher()
    runtime = service.dshbot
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
    monkeypatch.setattr(
        runtime,
        "_terminate_pid",
        lambda pid, *, grace_seconds, mark=None: True,
    )
    return launcher


def _patch_args(command: list[str]) -> list[str]:
    return [command[index + 1] for index, token in enumerate(command) if token == "--patch"]


# -- 插件清单与注册表 --


def test_dshbot_plugin_list_reuses_web_plugins_without_hindsight() -> None:
    from agent_bridge.dsh import plugins
    from agent_bridge.knowledge_management.memory.native import PACKAGE_NAME, PACKAGE_SPEC

    web_specs = plugins.read_plugin_list()
    bot_specs = plugins.read_bot_plugin_list()
    combined = plugins.read_bot_workspace_plugin_list()

    assert "@kadaliao/dsh-bots@0.26.1" in bot_specs
    assert "@kadaliao/dsh-bots@0.26.1" in combined
    # 普通 DSH 名单保持原样（Hindsight 不删、不升级）；dshbot 组合排除它。
    assert PACKAGE_SPEC in web_specs
    assert all(plugins.spec_package_name(spec) != PACKAGE_NAME for spec in combined)
    assert [spec for spec in web_specs if spec != PACKAGE_SPEC] + bot_specs == combined
    assert "@linxin666/dsh-client-ui-task-board@0.4.21" in combined
    assert "@linxin666/dsh-client-ui-skill-explorer@0.4.21" in combined
    assert "@linxin666/dsh-client-ui-git-graph@0.4.14" in combined
    assert "@anionex/dsh-turn-rewind@0.3.16" in combined
    assert "dsh-better-sidebar@0.33.0" in combined
    assert "dsh-context@0.96.0" in combined


def test_dshbot_adapter_is_registered_with_isolated_identity() -> None:
    from agent_bridge.agent_workspace.adapters import ADAPTERS
    from agent_bridge.app.service import AgentBridgeService  # noqa: F401 - import check
    from agent_bridge.agent_workspace.scopes import WORKSPACE_AGENTS, WORKSPACE_AGENT_DSHBOT

    adapter = DshBotWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    assert ADAPTERS[WORKSPACE_AGENT_DSHBOT] is DshBotWorkspaceAdapter
    assert "dshbot" in WORKSPACE_AGENTS
    assert adapter.slug == "dshbot"
    assert adapter.display_name == "DSH Bots"
    assert adapter.personal_proxy_prefix == DSHBOT_PERSONAL_PROXY_PREFIX
    assert adapter.shared_proxy_prefix == DSHBOT_SHARED_PROXY_PREFIX
    assert adapter.mark_env == DSHBOT_RUNTIME_MARK_ENV
    assert adapter.plugin_profile == "web"
    assert adapter.supports_scope("personal") and adapter.supports_scope("shared")
    assert adapter.blocked_paths() == ()
    assert adapter.needs_proxy_auth() is False


def test_service_registers_dshbot_without_terminal(wm_paths) -> None:
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.core.domain import ValidationError

    svc = AgentBridgeService.create(wm_paths, {"root"})
    assert set(svc.workspace_agents) == {"dsh", "pi", "dshbot", "orca", "kettu"}
    assert svc.dshbot.adapter.slug == "dshbot"
    assert set(svc.workspace_terminals) == {"dsh", "pi"}
    marks = [runtime.adapter.mark_env for runtime in svc.workspace_runtimes.values()]
    assert len(marks) == len(set(marks))
    with pytest.raises(ValidationError, match="暂不支持网页终端"):
        svc.workspace_runtime("dshbot", mode="terminal")
    # dshbot 不接管 Hindsight 原生记忆（#55 约定）
    assert svc.dshbot.adapter._memory is None


# -- 启动、隔离与注入 --


def test_dshbot_authorize_uses_isolated_home_profile_patches_and_plugins(
    service, home, passwd_lookup, monkeypatch
) -> None:
    from agent_bridge.agent_workspace.scopes import WORKSPACE_AGENT_DSHBOT
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.dshbot.authorize_workspace("user1", profile_key="safe")

    assert result["status"] == "running"
    assert result["agent"] == WORKSPACE_AGENT_DSHBOT
    assert result["workspace_url"] == "/agent-workspace-dshbot/"
    config_dir = home / "groupa" / ".config" / "dshbot" / "user1"
    assert result["config_dir"] == str(config_dir)
    other = home / "groupa" / ".config" / "dsh"
    assert not other.exists()
    state = json.loads(
        (service.dshbot.paths.run_dir / "dshbot-runtimes" / "user1.json").read_text(encoding="utf-8")
    )
    assert state["config_dir"] == str(config_dir)

    start = launcher.starts[0]
    env = start["env"]
    assert env["DSH_HOME"] == str(config_dir)
    assert env[DSHBOT_RUNTIME_MARK_ENV] == "personal:user1"
    assert start["command"][:2] == ["dsh", "web"]
    patch_names = [Path(item).name for item in _patch_args(start["command"])]
    assert patch_names == ["agent-bridge-model.patch.yml", "agent-bridge-mcp.patch.yml"]
    overlay = yaml.safe_load(mcp_overlay_path(config_dir).read_text(encoding="utf-8"))
    assert overlay[0]["insert"][0]["config"]["headers"]["X-Agent-Bridge-MetaMCP-Profile"] == "safe"
    assert model_overlay_path(config_dir).exists()

    # 插件安装发生在 web 启动之前，装进独立 DSH_HOME 的 web profile；
    # dshbot 名单包含 Bots 插件和通用 Web 插件，但不安装 Hindsight。
    first_start = next(index for index, entry in enumerate(launcher.order) if entry[0] == "start")
    assert all(entry[0] == "install" for entry in launcher.order[:first_start])
    added = [call[-1] for call in launcher.once_calls if call[-2] == "add"]
    assert "@kadaliao/dsh-bots@0.26.1" in added
    assert "dsh-context@0.96.0" in added
    assert not any("hindsight" in spec for spec in added)
    assert all(call[:4] == ["dsh", "plugin", "--profile", "web"] for call in launcher.once_calls)
    assert plugins.read_installed_specs(config_dir) == plugins.read_bot_workspace_plugin_list()


def test_dshbot_shared_scope_uses_linux_user_home(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.dshbot.authorize_workspace("user1", profile_key="safe", scope="shared")

    assert result["status"] == "running"
    assert result["scope"] == "shared"
    assert result["workspace_url"] == "/agent-workspace-dshbot-shared/"
    assert result["config_dir"] == str(home / "groupa" / ".config" / "dshbot" / "groupa")
    state = json.loads(
        (service.dshbot.paths.run_dir / "dshbot-runtimes" / "shared" / "groupa.json").read_text(
            encoding="utf-8"
        )
    )
    assert state["user_id"] == "groupa"
    assert state["profile_key"] == "safe"
    assert launcher.starts[0]["env"]["DSH_HOME"] == str(home / "groupa" / ".config" / "dshbot" / "groupa")


def test_dsh_and_dshbot_runtimes_are_fully_isolated(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    dsh_launcher = FakeLauncher(pid=460101)
    service.dsh._launcher = dsh_launcher
    service.dsh._passwd_lookup = passwd_lookup
    monkeypatch.setattr(
        service.dsh, "_pid_alive",
        staticmethod(lambda pid: any(start["pid"] == pid for start in dsh_launcher.starts)),
    )
    monkeypatch.setattr(
        service.dsh, "_probe_port",
        staticmethod(lambda port, state=None: any(int(start["port"]) == port for start in dsh_launcher.starts)),
    )
    dshbot_launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    dsh_result = service.dsh.authorize_workspace("user1", profile_key="safe")
    bot_result = service.dshbot.authorize_workspace("user1", profile_key="safe")

    assert dsh_result["workspace_url"] == "/agent-workspace/"
    assert bot_result["workspace_url"] == "/agent-workspace-dshbot/"
    assert len(dsh_launcher.starts) == 1
    assert len(dshbot_launcher.starts) == 1
    assert dsh_launcher.starts[0]["port"] != dshbot_launcher.starts[0]["port"]
    assert dsh_launcher.starts[0]["env"]["DSH_HOME"] != dshbot_launcher.starts[0]["env"]["DSH_HOME"]
    assert dsh_launcher.starts[0]["env"]["AGENT_BRIDGE_DSH_RUNTIME"] == "personal:user1"
    assert dshbot_launcher.starts[0]["env"][DSHBOT_RUNTIME_MARK_ENV] == "personal:user1"
    # capability 注册表彼此隔离：dshbot token 不能被 dsh 服务校验
    dsh_token = yaml.safe_load(
        mcp_overlay_path(home / "groupa" / ".config" / "dsh" / "user1").read_text(encoding="utf-8")
    )[0]["insert"][0]["config"]["headers"]["X-Agent-Bridge-DSH-Capability"]
    bot_token = yaml.safe_load(
        mcp_overlay_path(home / "groupa" / ".config" / "dshbot" / "user1").read_text(encoding="utf-8")
    )[0]["insert"][0]["config"]["headers"]["X-Agent-Bridge-DSH-Capability"]
    assert dsh_token != bot_token
    assert service.dsh.capabilities.require(dsh_token).profile_key == "safe"
    assert service.dshbot.capabilities.require(bot_token).profile_key == "safe"
    with pytest.raises(Exception):
        service.dsh.capabilities.require(bot_token)
    service.dshbot.stop_runtime("user1")
    assert service.dsh.capabilities.require(dsh_token).profile_key == "safe"


def test_dshbot_skips_hindsight_native_patch_even_when_backend_is_hindsight(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    service.memory.backend_config.save(
        actor="root", backend="hindsight", url="https://memory.example", api_token="secret"
    )
    launcher = install_fakes(service, home, passwd_lookup, monkeypatch)

    result = service.dshbot.authorize_workspace("user1", profile_key="safe")

    assert result["status"] == "running"
    config_dir = home / "groupa" / ".config" / "dshbot" / "user1"
    assert not (config_dir / "agent-bridge-hindsight.patch.json").exists()
    patch_names = [Path(item).name for item in _patch_args(launcher.starts[0]["command"])]
    assert "agent-bridge-hindsight.patch.json" not in patch_names


# -- 反向代理路由与鉴权 --


def test_dshbot_prefixes_route_and_stay_reserved() -> None:
    assert PROXY_PREFIX_ROUTES[DSHBOT_PERSONAL_PROXY_PREFIX] == ("dshbot", "personal")
    assert PROXY_PREFIX_ROUTES[DSHBOT_SHARED_PROXY_PREFIX] == ("dshbot", "shared")
    assert match_workspace_route("/agent-workspace-dshbot") == ("dshbot", "personal", "/")
    assert match_workspace_route("/agent-workspace-dshbot-shared") == ("dshbot", "shared", "/")
    assert match_workspace_route("/agent-workspace-dshbot-shared/api/x") == (
        "dshbot", "shared", "/api/x",
    )
    assert match_workspace_route("/agent-workspace-dshbot/api/x") == ("dshbot", "personal", "/api/x")
    # 既有前缀不受影响
    assert match_workspace_route("/agent-workspace-pi/x") == ("pi", "personal", "/x")
    assert match_workspace_route("/agent-workspace/x") == ("dsh", "personal", "/x")
    assert is_reserved_path("/agent-workspace-dshbot")
    assert is_reserved_path("/agent-workspace-dshbot-shared/assets/x")
    assert any(prefix.startswith("/agent-workspace-dshbot") for prefix in RESERVED_PATH_PREFIXES)
    assert workspace_route_for_referer("/agent-workspace-dshbot/chat") == ("dshbot", "personal")
    assert workspace_route_for_referer("/agent-workspace-dshbot-shared/x") == ("dshbot", "shared")


class _FakeRuntime:
    def __init__(self, adapter, target: str | None, *, auth: tuple[str, str] | None = None) -> None:
        self.adapter = adapter
        self._target = target
        self._auth = auth
        self.auth_calls: list[tuple[str, str]] = []
        self.ensure_calls: list[tuple[str, str]] = []

    def require_runtime_target(self, user_id: str, *, scope: str = "personal") -> str | None:
        return self._target

    def ensure_running(self, user_id: str, *, workspace=None, scope: str = "personal"):
        self.ensure_calls.append((user_id, scope))
        return {"status": "running"}

    def workspace_auth(self, user_id: str, *, scope: str = "personal"):
        self.auth_calls.append((user_id, scope))
        return self._auth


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


def test_dshbot_proxy_exchanges_token_and_forwards_cookies(respx_mock) -> None:
    from agent_bridge.agent_workspace.cookies import dsh_session_cookie_name

    target = "http://127.0.0.1:48800"
    authority = "127.0.0.1:48800"
    name = dsh_session_cookie_name(authority)
    other = dsh_session_cookie_name("127.0.0.1:48400")
    adapter = DshBotWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    dshbot = _FakeRuntime(adapter, target, auth=("/", "token=bot-token"))
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService({"dshbot": dshbot}),
        identity_resolver=_identity_resolver(),
    )
    exchange = respx_mock.get(f"{target}/?token=bot-token").mock(
        return_value=httpx.Response(
            303,
            headers={
                "location": "/",
                "set-cookie": f"{name}=fresh; Path=/; HttpOnly; SameSite=Strict",
            },
        )
    )
    follow = respx_mock.get(f"{target}/").mock(return_value=httpx.Response(200, text="<html>bots"))

    status, headers, body = _drive(
        middleware,
        _http_scope(
            "/agent-workspace-dshbot/",
            cookie=f"agent_bridge_admin=root; {name}=stale; {other}=other-port",
            origin="http://bridge.internal:8080",
        ),
    )

    assert status == 200 and body == b"<html>bots"
    assert exchange.called and follow.called
    assert dshbot.auth_calls == [("user1", "personal")]
    assert headers["set-cookie"] == f"{name}=fresh; Path=/; HttpOnly; SameSite=Strict"
    assert follow.calls[-1].request.headers["cookie"] == f"{name}=fresh"

    # 共享前缀按 scope=shared 查询 dshbot runtime，并重写 Location 到共享前缀
    shared_dshbot = _FakeRuntime(adapter, target)
    shared_middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService({"dshbot": shared_dshbot}),
        identity_resolver=_identity_resolver(),
    )
    redirect = respx_mock.get(f"{target}/chat").mock(
        return_value=httpx.Response(302, headers={"location": "/login"})
    )
    status, headers, _ = _drive(shared_middleware, _http_scope("/agent-workspace-dshbot-shared/chat"))
    assert status == 302 and redirect.called
    assert headers["location"] == "/agent-workspace-dshbot-shared/login"


def test_dshbot_proxy_uses_dshbot_runtime_auth_not_dsh(respx_mock) -> None:
    """根导航的 token 获取必须按 agent 分发，不能固定查 service.dsh。"""
    target = "http://127.0.0.1:48800"
    adapter = DshBotWorkspaceAdapter(configs=None, mcp_url="http://127.0.0.1:8321/mcp")
    dsh_auth_calls: list[str] = []

    class DshRuntime(_FakeRuntime):
        def workspace_auth(self, user_id: str, *, scope: str = "personal"):
            dsh_auth_calls.append(user_id)
            return ("/", "token=dsh-token")

    dshbot = _FakeRuntime(adapter, target, auth=None)
    dsh = DshRuntime(DshBotWorkspaceAdapter(configs=None, mcp_url=""), target)
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService({"dshbot": dshbot, "dsh": dsh}),
        identity_resolver=_identity_resolver(),
    )
    route = respx_mock.get(f"{target}/").mock(return_value=httpx.Response(200, text="ok"))

    status, _, _ = _drive(middleware, _http_scope("/agent-workspace-dshbot/"))

    assert status == 200 and route.called
    assert dshbot.auth_calls == [("user1", "personal")]
    assert dsh_auth_calls == []
