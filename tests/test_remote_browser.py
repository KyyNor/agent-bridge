"""远程浏览器容器生命周期、登录引导与 Selkies 代理测试。"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import types
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import respx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent_bridge.agent_workspace.browser_service import (
    BROWSER_BOOTSTRAP_PATH,
    BROWSER_BOOTSTRAP_TTL_SECONDS,
    BROWSER_PROXY_PREFIX,
    BrowserBootstrapTicketRegistry,
    sanitize_browser_text,
)
from agent_bridge.core.domain import BackendUnavailable, ValidationError


class FakeDocker:
    """内存 Docker CLI 替身：记录 run 参数并按容器 ID/名称模拟 inspect/remove。"""

    def __init__(self, *, available: bool = True, image_present: bool = True) -> None:
        self.available = available
        self.image_present = image_present
        self.runs: list[dict] = []
        self.removed: list[str] = []
        self.containers: dict[str, dict] = {}
        self.next_id = 1
        self.lock = threading.Lock()
        self.run_started = threading.Event()
        self.run_release = threading.Event()
        self.block_run = False

    def status(self) -> dict[str, object]:
        if not self.available:
            return {"available": False, "message": "Docker 不可用：daemon 未启动"}
        return {"available": True, "version": "29.8.2", "message": "本地 Docker 运行时已就绪"}

    def image_exists(self, image: str) -> bool:
        return self.image_present

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        if self.block_run:
            self.run_started.set()
            assert self.run_release.wait(5), "测试未释放 docker run"
        with self.lock:
            container_id = f"cid-{self.next_id}"
            self.next_id += 1
            self.runs.append({"container_id": container_id, "args": list(args)})
            self.containers[container_id] = {"args": list(args), "running": True}
            return container_id

    def inspect_running(self, ref: str) -> bool:
        with self.lock:
            for container_id, info in self.containers.items():
                name = _arg_after(info["args"], "--name")
                if ref in {container_id, name}:
                    return bool(info["running"])
        return False

    def remove(self, ref: str) -> bool:
        with self.lock:
            for container_id, info in self.containers.items():
                name = _arg_after(info["args"], "--name")
                if ref in {container_id, name}:
                    self.removed.append(ref)
                    info["running"] = False
                    return True
        return True

    def list_ids(self, labels: dict[str, str]) -> list[str]:
        wanted = [f"{key}={value}" for key, value in labels.items()]
        with self.lock:
            ids = []
            for container_id, info in self.containers.items():
                if not info["running"]:
                    continue
                present = set()
                args = info["args"]
                for index, token in enumerate(args):
                    if token == "--label" and index + 1 < len(args):
                        present.add(args[index + 1])
                if all(item in present for item in wanted):
                    ids.append(container_id)
            return ids

    def logs(self, ref: str, *, lines: int = 30) -> str:
        return "ready"


def _arg_after(args: list[str], flag: str) -> str | None:
    for index, token in enumerate(args):
        if token == flag and index + 1 < len(args):
            return args[index + 1]
    return None


def _env_value(args: list[str], name: str) -> str | None:
    prefix = name + "="
    for index, token in enumerate(args):
        if token == "--env" and index + 1 < len(args) and args[index + 1].startswith(prefix):
            return args[index + 1][len(prefix):]
    return None


def _make_passwd_lookup(home: Path):
    def lookup(user: str):
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home))

    return lookup


def _configure(service, *, home: Path, linux_user: str = "linuxgroup") -> None:
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    for user_id in ("user1", "user2"):
        service.access.create_user(actor="root", user_id=user_id)
        service.access.set_user_group(actor="root", user_id=user_id, group_key="groupa")
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="http://host.docker.internal:8765",
    )
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user=linux_user,
        default_model="gpt-x",
        api_key="sk-secret",
    )


def _install_fakes(service, *, home: Path, docker: FakeDocker | None = None) -> FakeDocker:
    fake_docker = docker or FakeDocker()
    service.browser._docker = fake_docker
    service.browser._passwd_lookup = _make_passwd_lookup(home)
    service.browser._probe_http = lambda port: True
    service.browser._status_cache = None
    return fake_docker


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    return AgentBridgeService.create(wm_paths, {"root"})


@pytest.fixture
def linux_home(tmp_path) -> Path:
    home = tmp_path / "linux-home"
    home.mkdir()
    return home


def test_bootstrap_ticket_is_one_time_scoped_and_expires() -> None:
    registry = BrowserBootstrapTicketRegistry(ttl_seconds=BROWSER_BOOTSTRAP_TTL_SECONDS)
    token = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace/")
    entry = registry.consume(token)
    assert entry == {
        "user_id": "user1",
        "user_name": "用户一",
        "next_path": "/agent-workspace/",
        "expires_at": entry["expires_at"],
    }
    assert registry.consume(token) is None
    # 同一用户重新签发会使旧票据失效
    first = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace-pi/")
    second = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace-pi-shared/")
    assert registry.consume(first) is None
    assert registry.consume(second)["next_path"] == "/agent-workspace-pi-shared/"
    for bad in ("https://evil.example/", "//evil.example/", "/agent-bridge/", "/agent-workspace"):
        with pytest.raises(ValidationError):
            registry.issue(user_id="user1", user_name="用户一", next_path=bad)
    short = BrowserBootstrapTicketRegistry(ttl_seconds=0.01)
    expired = short.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace/")
    time.sleep(0.02)
    assert short.consume(expired) is None


def test_ensure_session_launches_isolated_container_and_reuses(service, linux_home, wm_paths) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    first = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert first["browser_url"] == f"{BROWSER_PROXY_PREFIX}/"
    assert first["status"] == "running"
    assert first["linux_user"] == "linuxgroup"
    assert len(docker.runs) == 1
    args = docker.runs[0]["args"]
    # 资源限制与安全边界
    assert _arg_after(args, "--shm-size") == "1gb"
    assert _arg_after(args, "--memory") == "2048m"
    assert _arg_after(args, "--cpus") == "2.0"
    assert _arg_after(args, "--pids-limit") == "2048"
    assert _arg_after(args, "--security-opt") == "no-new-privileges"
    assert "--privileged" not in args
    assert not any("docker.sock" in token for token in args)
    assert _arg_after(args, "--name") and _arg_after(args, "--name").startswith("agent-bridge-browser-")
    port = int(_arg_after(args, "-p").split(":")[1])
    assert _arg_after(args, "-p") == f"127.0.0.1:{port}:3000"
    assert f"type=bind,src={linux_home},dst={linux_home}" in args
    profile_dir = wm_paths.data_dir / "browser-profiles" / "user1"
    assert profile_dir.is_dir()
    assert f"type=bind,src={profile_dir},dst=/config" in args
    assert "com.agent-bridge.managed=true" in args
    assert "com.agent-bridge.browser=true" in args
    env = {token.split("=", 1)[0]: token.split("=", 1)[1] for token in args if "=" in token and not token.startswith("--")}
    assert env["HARDEN_DESKTOP"] == "true"
    assert env["START_DOCKER"] == "false"
    assert env["SELKIES_MODE"] == "websockets"
    assert env["SELKIES_ENABLE_BASIC_AUTH"] == "false"
    assert env["SUBFOLDER"] == BROWSER_PROXY_PREFIX
    bootstrap_url = env["CHROME_CLI"]
    assert bootstrap_url.startswith("http://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH)
    ticket = parse_qs(urlsplit(bootstrap_url).query)["ticket"][0]
    consumed = service.browser.consume_bootstrap_ticket(ticket)
    assert consumed["user_id"] == "user1"
    assert consumed["next_path"] == "/agent-workspace/"
    state_path = wm_paths.run_dir / "browser-runtimes" / "user1.json"
    assert state_path.exists()
    assert state_path.stat().st_mode & 0o777 == 0o600
    state = json.loads(state_path.read_text())
    assert state["container_id"] == docker.runs[0]["container_id"]
    assert state["target_key"].startswith("dsh:personal:")

    # 相同目标复用存量容器，不重复 docker run
    reused = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert reused["status"] == "running"
    assert len(docker.runs) == 1

    # 切换目标会停止旧容器并重新启动
    restarted = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="shared",
        profile_key=None,
        target_path="/agent-workspace-shared/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert restarted["target_path"] == "/agent-workspace-shared/"
    assert len(docker.runs) == 2
    assert docker.removed


def test_concurrent_same_user_session_only_starts_one_container(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    docker.block_run = True
    results: list[dict] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            results.append(service.browser.ensure_session(
                "user1",
                user_name="用户一",
                agent="dsh",
                scope="personal",
                profile_key=None,
                target_path="/agent-workspace/",
            ))
        except BaseException as exc:  # noqa: BLE001 - 测试收集线程异常
            errors.append(exc)

    first = threading.Thread(target=call)
    first.start()
    assert docker.run_started.wait(5)
    second = threading.Thread(target=call)
    second.start()
    time.sleep(0.1)
    docker.run_release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not errors
    assert len(results) == 2
    assert all(item["status"] == "running" for item in results)
    assert len(docker.runs) == 1


def test_idle_reaper_stops_expired_container_and_touch_keeps_it(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    state = service.browser._read_state("user1")
    state["last_access_at"] = time.time() - 31 * 60
    service.browser._write_state("user1", state)
    # 通过代理访问刷新活跃时间，不回收
    target = service.browser.require_target("user1")
    assert target is not None
    assert service.browser.stop_idle_expired() == []
    assert len(docker.runs) == 1

    state = service.browser._read_state("user1")
    state["last_access_at"] = time.time() - 31 * 60
    service.browser._write_state("user1", state)
    ticket = parse_qs(urlsplit(_env_value(docker.runs[0]["args"], "CHROME_CLI")).query)["ticket"][0]
    assert service.browser.stop_idle_expired() == ["user1"]
    assert service.browser._read_state("user1") is None
    assert docker.containers[docker.runs[0]["container_id"]]["running"] is False
    # 空闲回收同时撤销未消费票据
    assert service.browser.consume_bootstrap_ticket(ticket) is None


def test_max_containers_limit_and_availability_degradation(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_max_containers=1,
    )
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    with pytest.raises(ValidationError, match="并发实例已达上限"):
        service.browser.ensure_session(
            "user2", user_name="用户二", agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )
    assert len(docker.runs) == 1

    service.browser._docker = FakeDocker(available=False)
    service.browser._status_cache = None
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "Docker 不可用" in availability["reason"]
    with pytest.raises(BackendUnavailable, match="Docker 不可用"):
        service.browser.require_available()

    service.browser._docker = FakeDocker(image_present=False)
    service.browser._status_cache = None
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "docker pull" in availability["reason"]
    with pytest.raises(BackendUnavailable, match="docker pull"):
        service.browser.require_available()

    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_enabled=False,
    )
    service.browser._docker = FakeDocker()
    service.browser._status_cache = None
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "关闭" in availability["reason"]
    with pytest.raises(ValidationError, match="关闭"):
        service.browser.require_available()


def test_recover_and_stop_all_clean_managed_containers(service, linux_home, wm_paths) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    service.browser.ensure_session(
        "user2", user_name="用户二", agent="pi", scope="personal",
        profile_key=None, target_path="/agent-workspace-pi/",
    )
    assert len(docker.runs) == 2
    # 服务重启 recover 清理全部遗留容器与状态（即使容器仍存活）
    result = service.browser.recover()
    assert result["cleaned"] == 2
    assert result["stopped"] >= 2
    assert service.browser._all_states() == []
    assert all(not info["running"] for info in docker.containers.values())

    # stop_all 在服务退出时回收仍运行的容器
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    stopped = service.browser.stop_all()
    assert stopped["stopped"] >= 1
    assert service.browser._all_states() == []


def _write_identity_config(paths, *, secret: str = "test-sso-secret-0123456789abcdef") -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(
        "host = \"127.0.0.1\"\nport = 8765\nadmins = [\"root\"]\n"
        "[identity]\nsso_secret = \"%s\"\nsso_algorithm = \"HS256\"\n"
        "cookie_name = \"agent_bridge_sso\"\ncookie_secure = false\nallow_cli_header = true\n" % secret,
        encoding="utf-8",
    )


def _install_workspace_authorizer(service) -> None:
    prefixes = {
        "dsh": ("/agent-workspace/", "/agent-workspace-shared/"),
        "pi": ("/agent-workspace-pi/", "/agent-workspace-pi-shared/"),
        "dshbot": ("/agent-workspace-dshbot/", "/agent-workspace-dshbot-shared/"),
    }

    class FakeWorkspaceRuntime:
        def __init__(self, agent: str) -> None:
            self.agent = agent
            self.workspace_url_value = prefixes[agent][0]

        def workspace_url(self, scope: str) -> str:
            return prefixes[self.agent][1 if scope == "shared" else 0]

        def authorize_workspace(self, user_id: str, *, profile_key, scope: str = "personal"):
            url = self.workspace_url(scope)
            return {
                "agent": self.agent,
                "user_id": user_id,
                "scope": scope,
                "group_key": "groupa",
                "linux_user": "linuxgroup",
                "config_dir": "",
                "status": "running",
                "profile_key": profile_key,
                "started_at": "2026-12-22T00:00:00+00:00",
                "last_access_at": "2026-12-22T00:00:00+00:00",
                "idle_minutes": 0,
                "workspace_url": url,
            }

    service.workspace_runtime = lambda agent, mode="web": FakeWorkspaceRuntime(agent)


@pytest.fixture
def browser_app(wm_paths, tmp_path):
    from agent_bridge.api.app import create_app

    _write_identity_config(wm_paths)
    app = create_app(wm_paths, {"root"})
    service = app.state.agent_bridge_service
    home = tmp_path / "linux-home"
    home.mkdir()
    _configure(service, home=home)
    docker = _install_fakes(service, home=home)
    _install_workspace_authorizer(service)
    return app, service, docker, home


def test_browser_api_session_bootstrap_cookie_and_proxy(browser_app) -> None:
    app, service, docker, _home = browser_app
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        # 未登录拒绝
        assert client.post("/api/v1/agent-workspace/browser/session", json={"agent": "dsh"}).status_code == 401
        # 跨站 POST 拒绝
        cross = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers={**headers, "Origin": "https://evil.example"},
            json={"agent": "dsh"},
        )
        assert cross.status_code == 403

        response = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": None},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["browser_url"] == f"{BROWSER_PROXY_PREFIX}/"
        assert payload["workspace_url"] == "/agent-workspace/"
        assert payload["profile_key"] is None
        assert len(docker.runs) == 1

        chrome_cli = _env_value(docker.runs[0]["args"], "CHROME_CLI")
        ticket = parse_qs(urlsplit(chrome_cli).query)["ticket"][0]
        bootstrap = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert bootstrap.status_code == 303
        assert bootstrap.headers["location"] == "/agent-workspace/"
        cookie_token = bootstrap.cookies.get("agent_bridge_sso")
        assert cookie_token
        claims = jwt.decode(cookie_token, "test-sso-secret-0123456789abcdef", algorithms=["HS256"])
        assert claims["user_id"] == "user1"
        assert claims["exp"] > time.time()
        # 一次性票据不能再次使用
        reused = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert reused.status_code == 403
        cookie_headers = {"Cookie": f"agent_bridge_sso={cookie_token}"}

        status = client.get("/api/v1/agent-workspace/browser/status", headers=cookie_headers)
        assert status.status_code == 200
        assert status.json()["status"] == "running"
        assert status.json()["available"] is True

        # HTTP 代理：保持 /agent-browser 前缀、剥离平台 Cookie、改写同源
        port = service.browser._read_state("user1")["port"]
        with respx.mock(assert_all_called=False) as mock:
            upstream = mock.get(f"http://127.0.0.1:{port}/agent-browser/assets/app.js").mock(
                return_value=httpx.Response(
                    200,
                    text="selkies-app",
                    headers={"content-type": "application/javascript"},
                )
            )
            proxied = client.get(
                "/agent-browser/assets/app.js",
                headers={**cookie_headers, "Origin": "http://testserver"},
            )
            assert proxied.status_code == 200
            assert proxied.text == "selkies-app"
            sent = upstream.calls.last.request
            assert sent.headers.get("host") == f"127.0.0.1:{port}"
            assert sent.headers.get("origin") == f"http://127.0.0.1:{port}"
            assert "cookie" not in sent.headers

            redirect_upstream = mock.get(
                f"http://127.0.0.1:{port}/agent-browser/redirect"
            ).mock(return_value=httpx.Response(302, headers={"location": "/"}))
            redirected = client.get(
                "/agent-browser/redirect", headers=cookie_headers, follow_redirects=False
            )
            assert redirected.status_code == 302
            assert redirected.headers["location"] == "/agent-browser/"
            assert redirect_upstream.called

        # 跨站 Origin 与缺少登录态均拒绝
        assert client.get(
            "/agent-browser/", headers={**cookie_headers, "Origin": "https://evil.example"}
        ).status_code == 403
        client.cookies.clear()
        assert client.get("/agent-browser/").status_code == 401

        # 停止后代理返回明确的“未运行”提示
        stopped = client.post("/api/v1/agent-workspace/browser/stop", headers=cookie_headers)
        assert stopped.status_code == 200
        assert stopped.json()["stopped"] is True
        gone = client.get("/agent-browser/", headers=cookie_headers)
        assert gone.status_code == 409
        assert "远程浏览器未运行" in gone.text

        # 服务退出 stop_all 清理（容器已在停止接口移除）
        assert all(not info["running"] for info in docker.containers.values())


def test_browser_api_degrades_when_docker_unavailable(browser_app) -> None:
    app, service, _docker, _home = browser_app
    service.browser._docker = FakeDocker(available=False)
    service.browser._status_cache = None
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        catalog = client.get("/api/v1/agent-workspace/agents", headers=headers)
        assert catalog.status_code == 200
        agents = catalog.json()["agents"]
        assert all(item["supports_browser"] is True for item in agents)
        assert all(item["browser_available"] is False for item in agents)
        assert "Docker 不可用" in agents[0]["browser_unavailable_reason"]
        session = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh"},
        )
        assert session.status_code == 503
        assert "Docker 不可用" in session.json()["detail"]


class _EchoWebSocketServer:
    def __init__(self) -> None:
        self.port = 0
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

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


def test_browser_websocket_proxy_relays_large_binary_frames_and_checks_origin(browser_app) -> None:
    app, service, docker, _home = browser_app
    server = _EchoWebSocketServer()
    server.start()
    try:
        with TestClient(app) as client:
            headers = {"X-Agent-Bridge-User": "user1"}
            created = client.post(
                "/api/v1/agent-workspace/browser/session",
                headers=headers,
                json={"agent": "pi", "scope": "personal"},
            )
            assert created.status_code == 200, created.text
            # 把已登记端口指向 echo 上游，验证真实 WS 泵
            state = service.browser._read_state("user1")
            state["port"] = server.port
            service.browser._write_state("user1", state)

            # 跨站 Origin 在连接上游前直接关闭
            with pytest.raises(WebSocketDisconnect) as cross_error:
                with client.websocket_connect(
                    "/agent-browser/api/websockets",
                    headers={**headers, "Origin": "https://evil.example"},
                ):
                    pass
            assert cross_error.value.code == 1008
            with pytest.raises(WebSocketDisconnect) as missing_error:
                with client.websocket_connect(
                    "/agent-browser/api/websockets",
                    headers={"Origin": "http://testserver"},
                ):
                    pass
            assert missing_error.value.code == 1008

            with client.websocket_connect(
                "/agent-browser/api/websockets",
                headers={**headers, "Origin": "http://testserver"},
            ) as socket:
                socket.send_text("selkies-hello")
                assert socket.receive_text() == "selkies-hello"
                socket.send_bytes(b"\x01\x02\x03")
                assert socket.receive_bytes() == b"\x01\x02\x03"
                large = b"x" * (2 * 1024 * 1024)
                socket.send_bytes(large)
                assert socket.receive_bytes() == large
            # 连接期间端口目标保持不变；断开不影响容器状态
            assert service.browser._read_state("user1") is not None
    finally:
        server.stop()


def test_browser_config_api_round_trip_and_validation(browser_app) -> None:
    app, _service, _docker, _home = browser_app
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        path = "/api/v1/agent-workspace/runtime-config"
        current = client.get(path, headers=headers).json()
        assert current["browser_enabled"] is True
        assert current["browser_idle_timeout_minutes"] == 30
        assert current["browser_max_containers"] == 10
        saved = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "browser_enabled": True,
                "browser_image": "lscr.io/linuxserver/chromium:version-4e17f678",
                "browser_idle_timeout_minutes": 20,
                "browser_max_containers": 4,
                "browser_memory_mb": 1024,
                "browser_cpus": 1.5,
                "browser_internal_base_url": "http://host.docker.internal:8765",
                "expected_edit_token": current["edit_token"],
            },
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["browser_image"] == "lscr.io/linuxserver/chromium:version-4e17f678"
        assert body["browser_idle_timeout_minutes"] == 20
        assert body["browser_max_containers"] == 4
        assert body["browser_memory_mb"] == 1024
        assert body["browser_cpus"] == 1.5
        assert body["browser_internal_base_url"] == "http://host.docker.internal:8765"
        # 旧客户端不携带 browser 字段时保留已保存值
        current = client.get(path, headers=headers).json()
        legacy = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "expected_edit_token": current["edit_token"],
            },
        )
        assert legacy.status_code == 200, legacy.text
        assert legacy.json()["browser_idle_timeout_minutes"] == 20

        for invalid in (
            {"browser_image": "-rm"},
            {"browser_idle_timeout_minutes": 0},
            {"browser_max_containers": 101},
            {"browser_memory_mb": 128},
            {"browser_cpus": 0},
            {"browser_internal_base_url": "ftp://example.com"},
        ):
            current = client.get(path, headers=headers).json()
            rejected = client.put(
                path,
                headers=headers,
                json={
                    "web_command": current["web_command"],
                    "idle_timeout_minutes": current["idle_timeout_minutes"],
                    "base_url": current["base_url"],
                    "available_models": current["available_models"],
                    "expected_edit_token": current["edit_token"],
                    **invalid,
                },
            )
            assert rejected.status_code in {400, 422}, (invalid, rejected.status_code, rejected.text)


def test_sanitize_browser_text_hides_ticket() -> None:
    raw = "open http://host/agent-browser/bootstrap?ticket=secret-token&x=1 failed"
    cleaned = sanitize_browser_text(raw)
    assert "secret-token" not in cleaned
    assert "ticket=***" in cleaned
