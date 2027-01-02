"""隔离客户端 UA 守门、一次性引导票据与引导兑换端点测试。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
from agent_bridge.agent_workspace.client_handoff import (
    CLIENT_HANDOFF_BOOTSTRAP_PATH,
    CLIENT_HANDOFF_LIVE_PATH,
    ClientHandoffTicketRegistry,
    build_client_handoff_next_path,
)
from agent_bridge.agent_workspace.web_mode import (
    ISOLATED_CLIENT_UA_TOKEN,
    WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
    WEB_WORKSPACE_DISABLED_REASON,
    is_isolated_client_user_agent,
    require_web_workspace_enabled,
)
from agent_bridge.api.workspace_proxy import (
    RESERVED_PATH_PREFIXES,
    AgentWorkspaceProxyMiddleware,
)
from agent_bridge.core.domain import AccessDenied, ValidationError

CLIENT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36 AgentBridgeClient/1.0"
)
NORMAL_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/156.0.0.0 Safari/537.36"


def test_isolated_client_user_agent_validation() -> None:
    assert is_isolated_client_user_agent(CLIENT_UA) is True
    assert is_isolated_client_user_agent("AgentBridgeClient/2.1") is True
    assert is_isolated_client_user_agent("AgentBridgeClient/1.0; foo") is True
    # 大小写敏感、前缀/后缀粘连或缺少版本号都不合法
    for bad in (
        None,
        "",
        "AgentBridgeClient/",
        "AgentBridgeClient/1.0-beta",
        "XAgentBridgeClient/1.0",
        "agentbridgeclient/1.0",
        "AgentBridgeClient/1.",
        "Mozilla/5.0 AgentBridgeClientX/1.0",
    ):
        assert is_isolated_client_user_agent(bad) is False, bad


def test_require_web_workspace_enabled_checks_switch_and_ua(monkeypatch) -> None:
    require_web_workspace_enabled("terminal", user_agent=NORMAL_UA)
    require_web_workspace_enabled("web", user_agent=CLIENT_UA)
    with pytest.raises(ValidationError) as ua_error:
        require_web_workspace_enabled("web", user_agent=NORMAL_UA)
    assert "专用隔离客户端" in str(ua_error.value)

    monkeypatch.setattr(
        "agent_bridge.agent_workspace.web_mode.WEB_WORKSPACE_ENABLED", False
    )
    with pytest.raises(ValidationError) as switch_error:
        require_web_workspace_enabled("web", user_agent=CLIENT_UA)
    assert str(switch_error.value) == WEB_WORKSPACE_DISABLED_REASON


def test_agent_client_is_reserved_path() -> None:
    assert "/agent-client" in RESERVED_PATH_PREFIXES
    from agent_bridge.api.workspace_proxy import is_reserved_path

    assert is_reserved_path("/agent-client/bootstrap") is True


def test_proxy_rejects_normal_browser_http_and_allows_client() -> None:
    calls: list[str] = []

    class FakeRuntime:
        def require_runtime_target(self, user_id: str, *, scope: str = "personal"):
            return None

        def ensure_running(self, user_id: str, **kwargs):
            calls.append(user_id)
            return {"status": "running"}

    class FakeService:
        browser = None

        def workspace_runtime(self, agent: str, *, mode: str = "web"):
            return FakeRuntime()

    middleware = AgentWorkspaceProxyMiddleware(
        app=None,
        service=FakeService(),
        identity_resolver=RequestIdentityResolver(IdentityConfig()),
    )

    def drive(user_agent: str | None) -> tuple[int, dict[str, str], bytes]:
        headers = [(b"x-agent-bridge-user", b"user1")]
        if user_agent is not None:
            headers.append((b"user-agent", user_agent.encode("latin-1")))
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/agent-workspace/",
            "query_string": b"",
            "headers": headers,
        }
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

    status, headers, body = drive(NORMAL_UA)
    assert status == 403
    assert headers["content-type"].startswith("text/html")
    assert headers["cache-control"] == "no-store"
    assert "专用隔离客户端" in body.decode("utf-8")
    assert calls == []

    # 合法隔离客户端 UA 才进入 runtime 目标解析（这里未运行 → 404）。
    status, _, _ = drive(CLIENT_UA)
    assert status == 404
    assert calls == ["user1"]


def test_proxy_rejects_normal_browser_websocket_with_1008() -> None:
    class RaisingService:
        def workspace_runtime(self, *args, **kwargs):  # pragma: no cover - 不应到达
            raise AssertionError("UA 守门应先于 runtime 解析")

    middleware = AgentWorkspaceProxyMiddleware(
        app=None,
        service=RaisingService(),
        identity_resolver=RequestIdentityResolver(IdentityConfig()),
    )
    scope = {
        "type": "websocket",
        "path": "/agent-workspace/ws",
        "query_string": b"",
        "headers": [
            (b"host", b"bridge.internal:8080"),
            (b"origin", b"http://bridge.internal:8080"),
            (b"x-agent-bridge-user", b"user1"),
            (b"user-agent", NORMAL_UA.encode("latin-1")),
        ],
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    asyncio.run(middleware(scope, receive, send))
    assert sent == [
        {
            "type": "websocket.close",
            "code": 1008,
            "reason": "Web 工作台仅支持专用隔离客户端",
        }
    ]


def test_client_handoff_next_path_whitelist() -> None:
    path = build_client_handoff_next_path(
        agent="dsh", scope="shared", profile_key="safe"
    )
    assert path == (
        f"{CLIENT_HANDOFF_LIVE_PATH}?agent=dsh&scope=shared&profile=safe&mode=web"
    )
    registry = ClientHandoffTicketRegistry()
    token = registry.issue(user_id="user1", user_name="用户一", next_path=path)
    entry = registry.consume(token)
    assert entry is not None and entry["next_path"] == path
    assert registry.consume(token) is None
    # 只存摘要，不存明文票据
    assert all(key != token for key in registry._tickets)

    for bad in (
        "https://evil.example/",
        "//evil.example/",
        "/agent-bridge/workspace/live?mode=terminal",
        "/agent-workspace/",
        "/agent-bridge/workspace",
    ):
        with pytest.raises(ValidationError):
            registry.issue(user_id="user1", user_name="用户一", next_path=bad)


def test_client_handoff_same_user_latest_ticket_and_expiry() -> None:
    registry = ClientHandoffTicketRegistry(ttl_seconds=60)
    path = build_client_handoff_next_path(agent="dsh", scope="personal")
    first = registry.issue(user_id="user1", user_name="用户一", next_path=path)
    second = registry.issue(user_id="user1", user_name="用户一", next_path=path)
    assert registry.consume(first) is None
    assert registry.consume(second) is not None

    expired = ClientHandoffTicketRegistry(ttl_seconds=0.01)
    token = expired.issue(user_id="user1", user_name="用户一", next_path=path)

    time.sleep(0.02)
    assert expired.consume(token) is None


def _write_server_config(paths, *, sso_secret: str = "test-sso-secret-0123456789abcdef-0123456789", cookie_secure: bool = False) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    identity = ""
    if sso_secret:
        identity = (
            "[identity]\n"
            f'sso_secret = "{sso_secret}"\n'
            'sso_algorithm = "HS256"\n'
            'cookie_name = "agent_bridge_sso"\n'
            f"cookie_secure = {'true' if cookie_secure else 'false'}\n"
            "allow_cli_header = true\n"
        )
    paths.server_config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n' + identity,
        encoding="utf-8",
    )


@pytest.fixture
def handoff_app(wm_paths):
    from agent_bridge.api.app import create_app
    from agent_bridge.app.service import AgentBridgeService

    _write_server_config(wm_paths)
    service = AgentBridgeService.create(wm_paths, {"root"})
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    service.access.create_user(actor="root", user_id="user1")
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    service.governance.upsert_profile("user1", "safe", "安全平面", "", "active")
    app = create_app(wm_paths, {"root"})
    return app, app.state.agent_bridge_service


def test_handoff_api_issues_ticket_and_bootstrap_requires_isolated_client(handoff_app) -> None:
    app, service = handoff_app
    headers = {"X-Agent-Bridge-User": "user1"}
    with TestClient(app, base_url="http://testserver") as client:
        assert client.post(
            "/api/v1/agent-workspace/client/handoff", json={"agent": "dsh"}
        ).status_code == 401
        cross = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers={**headers, "Origin": "https://evil.example"},
            json={"agent": "dsh"},
        )
        assert cross.status_code == 403

        # 普通浏览器（无隔离 UA）也可以签发；能力平面需真实可读。
        bad_profile = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": "nope"},
        )
        assert bad_profile.status_code == 404

        issued = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers=headers,
            json={"agent": "dsh", "scope": "shared", "profile_key": "safe"},
        )
        assert issued.status_code == 200, issued.text
        payload = issued.json()
        assert payload["expires_in_seconds"] == 300
        assert payload["handoff_path"].startswith(f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?ticket=")
        assert payload["handoff_url"] == f"http://testserver{payload['handoff_path']}"
        ticket = parse_qs(urlsplit(payload["handoff_path"]).query)["ticket"][0]

        # 普通浏览器误打开引导链接：403 且不消费票据。
        rejected = client.get(
            payload["handoff_path"],
            headers={"User-Agent": NORMAL_UA},
            follow_redirects=False,
        )
        assert rejected.status_code == 403
        assert "专用隔离客户端" in rejected.text
        assert rejected.headers["cache-control"] == "no-store"
        assert service.workspace_client_handoff.consume(ticket) is not None
        # 重新签发一张（上一步测试消费了旧票）验证隔离客户端兑换流程。
        issued = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers=headers,
            json={"agent": "dsh", "scope": "shared", "profile_key": "safe"},
        )
        ticket = parse_qs(urlsplit(issued.json()["handoff_path"]).query)["ticket"][0]

        exchanged = client.get(
            f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?ticket={ticket}",
            headers={"User-Agent": CLIENT_UA},
            follow_redirects=False,
        )
        assert exchanged.status_code == 303
        assert exchanged.headers["location"] == (
            f"{CLIENT_HANDOFF_LIVE_PATH}?agent=dsh&scope=shared&profile=safe&mode=web"
        )
        assert exchanged.headers["cache-control"] == "no-store"
        assert exchanged.headers["referrer-policy"] == "no-referrer"
        set_cookie = exchanged.headers["set-cookie"]
        assert "HttpOnly" in set_cookie
        assert "Path=/" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert "Secure" not in set_cookie
        claims = jwt.decode(
            exchanged.cookies["agent_bridge_sso"],
            "test-sso-secret-0123456789abcdef-0123456789",
            algorithms=["HS256"],
        )
        assert claims["user_id"] == "user1"
        assert "exp" in claims

        # 一次性票据不可复用。
        reused = client.get(
            f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?ticket={ticket}",
            headers={"User-Agent": CLIENT_UA},
            follow_redirects=False,
        )
        assert reused.status_code == 403


def test_handoff_api_rejects_invalid_scope_without_issuing_ticket(handoff_app) -> None:
    app, _service = handoff_app
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers={"X-Agent-Bridge-User": "user1"},
            json={"agent": "dsh", "scope": "team"},
        )
        assert response.status_code == 422


def test_handoff_requires_sso_secret_before_consuming_ticket(wm_paths) -> None:
    from agent_bridge.api.app import create_app

    _write_server_config(wm_paths, sso_secret="")
    app = create_app(wm_paths, {"root"})
    service = app.state.agent_bridge_service
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/agent-workspace/client/handoff",
            headers={"X-Agent-Bridge-User": "user1"},
            json={"agent": "dsh"},
        )
        assert response.status_code == 503
        ticket = service.workspace_client_handoff.issue(
            user_id="user1",
            user_name="user1",
            next_path=build_client_handoff_next_path(agent="dsh", scope="personal"),
        )
        boot = client.get(
            f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?ticket={ticket}",
            headers={"User-Agent": CLIENT_UA},
            follow_redirects=False,
        )
        assert boot.status_code == 503
        # 配置缺失时票据不得被消费。
        assert service.workspace_client_handoff.consume(ticket) is not None


def test_handoff_cookie_secure_follows_identity_config(wm_paths) -> None:
    from agent_bridge.api.app import create_app

    _write_server_config(wm_paths, cookie_secure=True)
    app = create_app(wm_paths, {"root"})
    service = app.state.agent_bridge_service
    with TestClient(app, base_url="https://testserver") as client:
        ticket = service.workspace_client_handoff.issue(
            user_id="user1",
            user_name="user1",
            next_path=build_client_handoff_next_path(agent="dsh", scope="personal"),
        )
        response = client.get(
            f"{CLIENT_HANDOFF_BOOTSTRAP_PATH}?ticket={ticket}",
            headers={"User-Agent": CLIENT_UA},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "Secure" in response.headers["set-cookie"]


def test_handoff_required_reason_text() -> None:
    assert ISOLATED_CLIENT_UA_TOKEN in CLIENT_UA
    assert "隔离客户端" in WEB_WORKSPACE_CLIENT_REQUIRED_REASON


def test_client_error_html_escapes_message() -> None:
    from agent_bridge.api.routes.workspace_client import _client_error_html

    resp = _client_error_html('<script>alert("x")</script> & ok', status_code=400)
    body = resp.body.decode("utf-8")
    assert "<script>" not in body
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; ok" in body
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


def test_retired_browser_routes_and_existing_data_survive_upgrade(wm_paths) -> None:
    from agent_bridge.api.app import create_app
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.core.logging import redact_ticket_query

    _write_server_config(wm_paths)
    old = AgentBridgeService.create(wm_paths, {"root"})
    with old.store.connect() as conn:
        conn.execute("ALTER TABLE dsh_runtime_config ADD browser_enabled INTEGER NOT NULL DEFAULT 1")
        conn.execute("ALTER TABLE dsh_runtime_config ADD browser_remote_ssh_target TEXT DEFAULT ''")
        conn.execute("""
            INSERT INTO dsh_runtime_config (id, browser_enabled, browser_remote_ssh_target)
            VALUES (1, 0, 'retired.example')
        """)
        conn.execute("CREATE TABLE browser_user_preferences (user_id TEXT, resolution TEXT)")
        conn.execute("INSERT INTO browser_user_preferences VALUES ('user1', '1280x720')")
    state = wm_paths.run_dir / "browser-runtimes"
    state.mkdir(parents=True, exist_ok=True)
    legacy_file = state / "user1.json"
    legacy_file.write_text('{"runtime_kind":"remote"}', encoding="utf-8")

    app = create_app(wm_paths, {"root"})
    headers = {"X-Agent-Bridge-User": "root"}
    with TestClient(app) as client:
        for path in ("/agent-browser", "/agent-browser/bootstrap?ticket=retired"):
            response = client.get(path, headers={**headers, "referer": "http://testserver/agent-workspace/"})
            assert response.status_code == 410
            assert "远程浏览器已下线" in response.text
            assert response.headers["referrer-policy"] == "no-referrer"
        assert client.post("/api/v1/agent-workspace/browser/session", headers=headers).status_code == 404
        config_path = "/api/v1/agent-workspace/runtime-config"
        config = client.get(config_path, headers=headers).json()
        assert not any(key.startswith("browser_") for key in config)
        response = client.put(config_path, headers=headers, json={
            "idle_timeout_minutes": 111, "expected_edit_token": config["edit_token"],
        })
        assert response.status_code == 200, response.text

    with old.store.connect() as conn:
        row = conn.execute("SELECT browser_enabled, browser_remote_ssh_target FROM dsh_runtime_config").fetchone()
        assert tuple(row) == (0, "retired.example")
        assert conn.execute("SELECT resolution FROM browser_user_preferences").fetchone()[0] == "1280x720"
    assert legacy_file.read_text(encoding="utf-8") == '{"runtime_kind":"remote"}'
    assert redact_ticket_query("/agent-client/bootstrap?ticket=private&next=1") == (
        "/agent-client/bootstrap?ticket=***&next=1"
    )


def test_kettu_handoff_keeps_web_sso_provenance_and_profile(handoff_app):
    from agent_bridge.core.timeutil import utc_now

    app, _ = handoff_app
    endpoint = "/api/v1/agent-workspace/client/handoff"
    identity = "/api/v1/agent-workspace/kettu/identity"
    headers = {"User-Agent": CLIENT_UA}
    cli = {"X-Agent-Bridge-User": "user1"}
    selection = {"agent": "kettu", "scope": "shared", "profile_key": "safe"}
    with TestClient(app) as client:
        assert client.post(endpoint, headers=cli, json=selection).status_code == 401
        for path in ("authorize", "workspace/authorize", "runtime/ensure"):
            response = client.post(
                f"/api/v1/agent-workspace/{path}?agent=kettu",
                headers={**cli, **headers}, json={"scope": "personal"},
            )
            assert response.status_code == 401
        legacy = client.post(endpoint, headers=cli, json={"agent": "dsh"})
        exchanged = client.get(legacy.json()["handoff_path"], headers=headers, follow_redirects=False)
        assert exchanged.status_code == 303
        assert client.get(identity, headers=headers).status_code == 401
        assert client.post(endpoint, json=selection).status_code == 401
        client.cookies.clear()
        token = jwt.encode(
            {"user_id": "user1", "exp": int(utc_now().timestamp()) + 300},
            "test-sso-secret-0123456789abcdef-0123456789", algorithm="HS256",
        )
        issued = client.post(endpoint, json=selection, headers={"Cookie": f"agent_bridge_sso={token}"})
        assert issued.status_code == 200
        exchanged = client.get(issued.json()["handoff_path"], headers=headers, follow_redirects=False)
        assert exchanged.status_code == 303
        assert parse_qs(urlsplit(exchanged.headers["location"]).query) == {
            "agent": ["kettu"], "scope": ["shared"], "profile": ["safe"], "mode": ["web"],
        }
        assert client.get(identity, headers=headers).json()["user_id"] == "user1"


def test_client_session_ttl_at_redemption_and_invalid_config_fallback(handoff_app):
    app, service = handoff_app
    client = TestClient(app)
    path = "/api/v1/agent-workspace/runtime-config"
    admin = {"X-Agent-Bridge-User": "root"}
    for value, expected in [(45, 45), ("invalid", 720), (43201, 720)]:
        client.cookies.clear()
        issued = client.post("/api/v1/agent-workspace/client/handoff",
                             headers={"X-Agent-Bridge-User": "user1"}, json={"agent": "pi"})
        if value == 45:
            config = client.get(path, headers=admin).json()
            saved = client.put(path, headers=admin, json={
                "expected_edit_token": config["edit_token"], "idle_timeout_minutes": 120,
                "client_session_ttl_minutes": value,
            })
            assert saved.status_code == 200
        else:
            with service.store.connect() as conn:
                conn.execute("UPDATE dsh_runtime_config SET client_session_ttl_minutes = ?", (value,))
        exchanged = client.get(issued.json()["handoff_path"], headers={"User-Agent": CLIENT_UA}, follow_redirects=False)
        assert exchanged.status_code == 303
        assert f"Max-Age={expected * 60}" in exchanged.headers["set-cookie"]
        claims = jwt.decode(exchanged.cookies["agent_bridge_sso"],
                            "test-sso-secret-0123456789abcdef-0123456789", algorithms=["HS256"])
        assert claims["exp"] - claims["iat"] == expected * 60


@pytest.fixture
def active_workspaces(handoff_app, monkeypatch, tmp_path):
    """保留真实的路由、身份解析、权限和授权逻辑，用模拟的进程状态代替启动外部 Agent。"""
    from agent_bridge.agent_workspace.files import WorkspaceFileService

    app, service = handoff_app
    service.dsh_configs.save_group_config("root", group_key="groupa", linux_user="linuxa")
    (tmp_path / ".config/dshbot/user1").mkdir(parents=True)  # 独立 Bots
    monkeypatch.setattr(WorkspaceFileService, "browse", lambda self, identity, directory: {
        "directory": {"path": directory, "device": 1, "inode": 2},
    })

    def fake_start(runtime):
        def ensure(user_id, *, workspace):
            runtime._write_state("personal", user_id, {
                "user_id": user_id, "linux_user": "linuxa", "group_key": "groupa",
                "pid": 123456, "port": 12345, "profile_key": workspace.profile_key,
                "capability_digest": hashlib.sha256(workspace.capability.token.encode()).hexdigest(),
                "last_access_at": 1000,
            })
            return {"status": "running"}
        return ensure

    client = TestClient(app, headers={"User-Agent": CLIENT_UA})
    expires = int(time.time()) + 300
    client.cookies.set("agent_bridge_sso", jwt.encode(
        {"user_id": "user1", "exp": expires}, "test-sso-secret-0123456789abcdef-0123456789", algorithm="HS256",
    ), domain="testserver.local")
    tokens = {}
    for slug, runtime in service.workspace_runtimes.items():
        monkeypatch.setattr(runtime, "_passwd_lookup", lambda user: SimpleNamespace(pw_uid=1, pw_gid=1, pw_dir=tmp_path))
        monkeypatch.setattr(runtime, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(runtime, "_probe_port", lambda port, state: True)
        monkeypatch.setattr(runtime, "ensure_running", fake_start(runtime))
        if slug.endswith("-terminal"):
            response = client.post(f"/api/v1/agent-workspace/terminal/{runtime.adapter.slug}/start",
                                   json={"profile_key": "safe", "directory": "/work"})
        else:
            response = client.post(f"/api/v1/agent-workspace/workspace/authorize?agent={slug}",
                                   json={"profile_key": "safe"})
        assert response.status_code == 200, response.text
        capability = runtime.capabilities.current_for_user("user1")
        assert capability.expires_at_monotonic == pytest.approx(time.monotonic() + expires - time.time(), abs=0.1)
        tokens[slug] = capability.token
    return client, service, tokens


def test_client_relogin_and_logout_sync_all_personal_workspaces(active_workspaces, monkeypatch):
    from agent_bridge.agent_workspace.capability import shared_runtime_capability_key

    client, service, tokens = active_workspaces
    # 只推进授权时钟。所有旧 token 已过期，兑换必须复用原进程中的 token。
    clock = SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + 301)
    monkeypatch.setattr("agent_bridge.agent_workspace.capability.time", clock)
    for token in tokens.values():
        with pytest.raises(AccessDenied):
            service.require_workspace_capability(token)
    shared = service.dsh.capabilities.issue(
        user_id="linuxa", profile_key="safe", owner_group_key="groupa",
        key=shared_runtime_capability_key("linuxa"), ttl_seconds=None,
    )
    other = service.pi.capabilities.issue(user_id="other", profile_key="safe", owner_group_key="groupa")
    issued = client.post("/api/v1/agent-workspace/client/handoff", json={"agent": "pi"})
    exchanged = client.get(issued.json()["handoff_path"], follow_redirects=False)
    assert exchanged.status_code == 303
    claims = jwt.decode(exchanged.cookies["agent_bridge_sso"],
                        "test-sso-secret-0123456789abcdef-0123456789", algorithms=["HS256"])
    deadline = clock.monotonic() + claims["exp"] - time.time()
    for slug, token in tokens.items():
        runtime = service.workspace_runtimes[slug]
        assert runtime.capabilities.require(token).expires_at_monotonic == pytest.approx(deadline, abs=0.1)
        assert runtime._read_state("personal", "user1")["last_access_at"] == 1000
    assert client.post("/api/v1/auth/logout", follow_redirects=False).status_code == 303
    for token in tokens.values():
        with pytest.raises(AccessDenied):
            service.require_workspace_capability(token)
    assert service.require_workspace_capability(shared.token).expires_at_monotonic is None
    assert service.require_workspace_capability(other.token) == other


def test_client_relogin_revokes_lost_access_and_mismatched_runtimes(active_workspaces, monkeypatch):
    client, service, tokens = active_workspaces
    service.governance.upsert_profile("user1", "hidden", "已移交", "", "active")
    denied = service.pi.capabilities.issue(user_id="user1", profile_key="hidden", owner_group_key="groupa")
    tokens["pi"] = denied.token
    with service.store.connect() as conn:
        conn.execute("UPDATE project_profiles SET owner_group_key = 'groupb' WHERE profile_key = 'hidden'")
    for slug, changes in {
        "pi": {"profile_key": "hidden", "capability_digest": hashlib.sha256(denied.token.encode()).hexdigest()},
        "dsh": {"linux_user": "previous"},
        "kettu": {"group_key": "previous"},
        "orca": {"capability_digest": "different"},
    }.items():
        runtime = service.workspace_runtimes[slug]
        state = runtime._read_state("personal", "user1")
        runtime._write_state("personal", "user1", {**state, **changes})
    monkeypatch.setattr(service.dshbot, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(service.workspace_terminals["pi"], "_probe_port", lambda port, state: False)
    issued = client.post("/api/v1/agent-workspace/client/handoff", json={"agent": "pi"})
    assert client.get(issued.json()["handoff_path"], follow_redirects=False).status_code == 303
    assert service.require_workspace_capability(tokens.pop("dsh-terminal"))
    for token in tokens.values():
        with pytest.raises(AccessDenied):
            service.require_workspace_capability(token)
