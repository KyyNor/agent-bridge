"""Kettu 工作台（官方原版 v0.2.4 daemon Web 模式）的适配、隔离、配对与代理测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import types

import httpx
import jwt
import pytest
from fastapi import Request

from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver
from agent_bridge.agent_workspace.adapters.kettu import (
    KETTU_PERSONAL_PROXY_PREFIX,
    KETTU_SHARED_PROXY_PREFIX,
    KettuWorkspaceAdapter,
)
from agent_bridge.agent_workspace.kettu_injection import (
    build_kettu_bootstrap_html,
)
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


# 严格校验要求配对 payload 至少 65 字节有效 base64url。
PAIR_PAYLOAD = base64.urlsafe_b64encode(b"kettu-pair-test-payload-" * 4).decode("ascii").rstrip("=")
assert len(PAIR_PAYLOAD) >= 65
ALT_PAIR_PAYLOAD = base64.urlsafe_b64encode(b"another-kettu-pair-payload-" * 4).decode("ascii").rstrip("=")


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
        enabled: bool = True,
    ) -> None:
        self.adapter = adapter
        self._target = target
        self._access_error = access_error
        self._pair_payload = pair_payload
        self._host_key = host_key
        self.enabled = enabled
        self.ensure_calls: list[tuple[str, str]] = []
        self.pair_calls: list[tuple[str, str]] = []
        self.target_calls: list[tuple[str, str, bool]] = []

    def require_access_enabled(self) -> None:
        if not self.enabled:
            raise ValidationError("Kettu 工作台尚未启用")

    def require_runtime_target(self, user_id: str, *, scope: str = "personal", touch: bool = True) -> str | None:
        self.target_calls.append((user_id, scope, touch))
        if self._access_error is not None:
            raise self._access_error
        return self._target

    generation = 1

    def websocket_snapshot(self, user_id, *, scope, touch=False):
        return self.require_runtime_target(user_id, scope=scope, touch=touch), (self.generation,)

    def ensure_running(self, user_id: str, *, workspace=None, scope: str = "personal", **kwargs):
        self.ensure_calls.append((user_id, scope))
        return {"status": "running"}

    def instance_public_key(self, user_id: str, *, scope: str = "personal"):
        return {"hostKey": self._host_key, "hostKeyFingerprint": "fp"}

    def pair_payload(self, user_id: str, *, scope: str = "personal", check_session=None) -> str:
        assert check_session() == user_id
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


_TEST_SSO_SECRET = "kettu-test-sso-secret-at-least-32-bytes"


def _sso_token(user: str) -> str:
    return jwt.encode(
        {"user_id": user, "exp": int(time.time()) + 3600},
        _TEST_SSO_SECRET,
        algorithm="HS256",
    )


def _identity_resolver() -> RequestIdentityResolver:
    return RequestIdentityResolver(IdentityConfig(sso_secret=_TEST_SSO_SECRET))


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
        raw.append((b"cookie", f"agent_bridge_sso={_sso_token(user)}".encode("utf-8")))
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
                bytes(k).decode("latin-1").lower(): bytes(v).decode("latin-1") for k, v in message.get("headers", [])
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
        "kettu",
        "personal",
        "/assets/app.js",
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
            headers={WORKSPACE_ROUTE_HEADER: "kettu:shared"},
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
    assert (
        _drive(
            reserved,
            _scope("/api/v1/access/me", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
        )[0]
        == 204
    )
    # 普通浏览器伪造路由头无效
    assert (
        _drive(
            reserved,
            _scope(
                "/assets/app.js",
                headers={"user_agent": _NORMAL_UA, WORKSPACE_ROUTE_HEADER: "kettu:personal"},
            ),
        )[0]
        == 204
    )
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
                    "default-src 'self'; frame-src http://127.0.0.1:49051/frame/; script-src 'self'"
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
        headers={"origin": "http://bridge.internal:8080", WORKSPACE_ROUTE_HEADER: "kettu:personal"},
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
            headers={"origin": "http://bridge.internal:8080", WORKSPACE_ROUTE_HEADER: "kettu:shared"},
        ),
    )
    assert status == 200 and json.loads(body)["payload"] == "ONE_TIME_PAYLOAD"
    assert runtime.pair_calls[-1] == ("user1", "shared")

    # 非 POST 拒绝；跨站 Origin 拒绝；普通浏览器 UA 被拒
    assert _drive(middleware, _scope("/agent-workspace-kettu/_ab/pair"))[0] == 405
    assert (
        _drive(
            middleware,
            _scope(
                "/agent-workspace-kettu/_ab/pair",
                method="POST",
                headers={"origin": "http://evil.invalid"},
            ),
        )[0]
        == 403
    )
    assert (
        _drive(
            middleware,
            _scope(
                "/agent-workspace-kettu/_ab/pair",
                method="POST",
                headers={"user_agent": _NORMAL_UA},
            ),
        )[0]
        == 403
    )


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


# -- 评审修复合同测试（P0/P1/P2） --


class _FakeAdminAccess:
    cookie_name = "agent_bridge_admin"

    def decode_session(self, token: str):
        return "admin" if token == "admin-session" else None


def _strict_resolver():
    return RequestIdentityResolver(
        IdentityConfig(sso_secret=_TEST_SSO_SECRET),
        admin_access=_FakeAdminAccess(),
        admin_actor_provider=lambda: "root",
    )


def test_p0_01_kettu_proxy_rejects_cli_header_and_admin_cookie_only_web_sso(
    respx_mock,
) -> None:
    runtime = _FakeKettuRuntime(_adapter())
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=_FakeBridgeService(runtime),
        identity_resolver=_strict_resolver(),
    )
    target = "http://127.0.0.1:49051"
    route = respx_mock.get(f"{target}/assets/app.js").mock(return_value=httpx.Response(200, text="ok"))
    # 仅 CLI 身份头（无 SSO Cookie）拒绝
    cli_only = _scope(
        "/assets/app.js",
        user=None,
        headers={
            "x_agent_bridge_user": "user1",
            WORKSPACE_ROUTE_HEADER: "kettu:personal",
        },
    )
    assert _drive(middleware, cli_only)[0] == 401
    # 仅维护管理员 Cookie 拒绝
    admin_only = _scope(
        "/assets/app.js",
        user=None,
        headers={
            "cookie": "agent_bridge_admin=admin-session",
            WORKSPACE_ROUTE_HEADER: "kettu:personal",
        },
    )
    assert _drive(middleware, admin_only)[0] == 401
    # CLI + 管理员 Cookie 都拒绝
    both = _scope(
        "/assets/app.js",
        user=None,
        headers={
            "x_agent_bridge_user": "user1",
            "cookie": "agent_bridge_admin=admin-session",
            WORKSPACE_ROUTE_HEADER: "kettu:personal",
        },
    )
    assert _drive(middleware, both)[0] == 401
    assert not route.called

    # 有效 SSO + 管理员 Cookie 一起出现时按 Web SSO 身份放行
    sso = _scope(
        "/assets/app.js",
        user="user1",
        headers={
            "cookie": f"agent_bridge_sso={_sso_token('user1')}; agent_bridge_admin=admin-session",
            WORKSPACE_ROUTE_HEADER: "kettu:personal",
        },
    )
    status, _, body = _drive(middleware, sso)
    assert status == 200 and body == b"ok"


def test_p0_01_refresh_route_rejects_cli_and_admin_cookie() -> None:
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from agent_bridge.api.routes.agent_workspace import create_agent_workspace_routes
    from agent_bridge.core.domain import AgentBridgeError

    runtime = _FakeKettuRuntime(_adapter())
    service = types.SimpleNamespace(kettu=runtime, orca=runtime)
    resolver = _strict_resolver()

    app = FastAPI()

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
    url = "/api/v1/agent-workspace/kettu/refresh-access?scope=personal"
    origin = {"Origin": "http://testserver", "User-Agent": _UA}
    assert client.post(url, headers={**origin, "X-Agent-Bridge-User": "user1"}).status_code == 401
    assert client.post(url, headers={**origin, "Cookie": "agent_bridge_admin=admin-session"}).status_code == 401
    ok = client.post(url, headers={**origin, "Cookie": f"agent_bridge_sso={_sso_token('user1')}"})
    assert ok.status_code == 204


def test_p0_02_bootstrap_script_executes_with_real_uint8array_host_key() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    from agent_bridge.agent_workspace.kettu_injection import derive_kettu_public_key

    private_key = base64.b64encode(bytes(range(32))).decode("ascii")
    public_key = derive_kettu_public_key(private_key)
    assert public_key
    html = build_kettu_bootstrap_html(host_key=public_key, prefix=KETTU_PERSONAL_PROXY_PREFIX)
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    # 用 Node 执行引导脚本，验证真实 32 字节 Uint8Array 公钥比对与配对回退。
    harness = """
const script = process.argv[1];
const mode = process.argv[2];
const publicKey = process.argv[3];
const bytes = Uint8Array.from(Buffer.from(publicKey, 'base64'));
const calls = [];
let locationValue = null;
let fetchCalls = [];
const stored = mode === 'match'
  ? { host: { hostKey: bytes } }
  : mode === 'encrypted'
    ? { host: { hostKey: { ciphertext: 'opaque' } } }
    : { host: { hostKey: 'string-key' } };
global.window = globalThis;
global.document = { getElementById: () => ({ textContent: '' }) };
global.btoa = (value) => Buffer.from(value, 'binary').toString('base64');
global.location = { replace: (value) => { locationValue = value; } };
global.fetch = async (url, options) => {
  fetchCalls.push([url, options && options.method]);
  return { ok: true, json: async () => ({ payload: 'PAIR_DONE' }) };
};
global.indexedDB = {
  open: () => {
    const request = {};
    setTimeout(() => {
      request.result = {
        objectStoreNames: { contains: () => true },
        close: () => {},
        transaction: () => ({
          objectStore: () => ({ get: () => {
            const getRequest = {};
            setTimeout(() => {
              getRequest.result = stored;
              if (getRequest.onsuccess) getRequest.onsuccess();
            }, 0);
            return getRequest;
          } }),
        }),
      };
      if (request.onsuccess) request.onsuccess();
    }, 0);
    return request;
  },
};
eval(script);
setTimeout(() => {
  console.log(JSON.stringify({ locationValue, fetchCalls }));
}, 30);
"""
    for mode, expect_location, expect_fetch in (
        ("match", "/", []),
        ("encrypted", "/pair#PAIR_DONE", [[f"{KETTU_PERSONAL_PROXY_PREFIX}/_ab/pair", "POST"]]),
        ("string", "/pair#PAIR_DONE", [[f"{KETTU_PERSONAL_PROXY_PREFIX}/_ab/pair", "POST"]]),
    ):
        completed = subprocess.run(
            [node, "-e", harness, script, mode, public_key],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        assert result["locationValue"] == expect_location
        assert result["fetchCalls"] == expect_fetch


def test_p0_03_header_routed_root_passes_to_upstream_not_bootstrap(respx_mock) -> None:
    runtime = _FakeKettuRuntime(_adapter(), host_key="pub-key-1")
    middleware = _middleware(runtime)
    target = "http://127.0.0.1:49051"
    respx_mock.get(f"{target}/").mock(return_value=httpx.Response(200, text="<html>kettu-index</html>"))
    status, _, body = _drive(
        middleware,
        _scope("/", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
    )
    assert status == 200
    assert b"kettu-index" in body
    assert b"_ab/pair" not in body


def test_p0_03_explicit_prefix_entry_serves_bootstrap() -> None:
    runtime = _FakeKettuRuntime(_adapter(), host_key="pub-key-1")
    middleware = _middleware(runtime)
    status, _, body = _drive(
        middleware,
        _scope("/agent-workspace-kettu/", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
    )
    assert status == 200
    assert b"_ab/pair" in body


def test_p1_01_pair_validation_runs_before_resolve_target() -> None:
    runtime = _FakeKettuRuntime(_adapter())
    middleware = _middleware(runtime)
    base = "/agent-workspace-kettu/_ab/pair"
    # 方法不对
    assert (
        _drive(
            middleware,
            _scope(base, headers={"origin": "http://bridge.internal:8080"}),
        )[0]
        == 405
    )
    # 缺少 Origin
    assert _drive(middleware, _scope(base, method="POST"))[0] == 403
    # 跨站 Origin
    assert (
        _drive(
            middleware,
            _scope(base, method="POST", headers={"origin": "http://evil.invalid"}),
        )[0]
        == 403
    )
    # scheme 不一致（scope 默认 http）
    assert (
        _drive(
            middleware,
            _scope(base, method="POST", headers={"origin": "https://bridge.internal:8080"}),
        )[0]
        == 403
    )
    # 端口不一致
    assert (
        _drive(
            middleware,
            _scope(base, method="POST", headers={"origin": "http://bridge.internal:8081"}),
        )[0]
        == 403
    )
    # 分区路由头与路径 scope 不一致
    assert (
        _drive(
            middleware,
            _scope(
                base,
                method="POST",
                headers={
                    "origin": "http://bridge.internal:8080",
                    WORKSPACE_ROUTE_HEADER: "kettu:shared",
                },
            ),
        )[0]
        == 403
    )
    assert runtime.target_calls == []
    assert runtime.ensure_calls == []
    assert runtime.pair_calls == []
    # 合法请求才会进入目标解析与配对
    assert (
        _drive(
            middleware,
            _scope(
                base,
                method="POST",
                headers={
                    "origin": "http://bridge.internal:8080",
                    WORKSPACE_ROUTE_HEADER: "kettu:personal",
                },
            ),
        )[0]
        == 200
    )
    assert runtime.target_calls
    assert runtime.pair_calls == [("user1", "personal")]


def test_p1_02_channel_requires_valid_kettu_route_header() -> None:
    runtime = _FakeKettuRuntime(_adapter(), target=None)
    middleware = _middleware(runtime)
    # HTTP /channel 无害但缺少路由头：403 且不回落 DSH 逃逸路由
    status, _, _ = _drive(middleware, _scope("/channel", headers={"referer": "http://bridge.internal:8080/"}))
    assert status == 403
    assert runtime.target_calls == []

    async def drive_ws(scope):
        messages = []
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

    messages = asyncio.run(drive_ws(_scope("/channel", scope_type="websocket")))
    assert messages and messages[-1]["type"] == "websocket.close"
    assert messages[-1]["code"] == 1008
    assert runtime.target_calls == []


def test_p1_02_websocket_same_origin_requires_scheme_host_port() -> None:
    from agent_bridge.api.workspace_proxy import _is_same_origin_websocket

    def ws_scope(scheme: str, origin: str, host: str = "bridge.internal:8080") -> dict:
        return {
            "type": "websocket",
            "scheme": scheme,
            "headers": [
                (b"host", host.encode("latin-1")),
                (b"origin", origin.encode("latin-1")),
            ],
        }

    assert _is_same_origin_websocket(ws_scope("ws", "http://bridge.internal:8080"))
    assert _is_same_origin_websocket(ws_scope("wss", "https://bridge.internal:8080"))
    assert not _is_same_origin_websocket(ws_scope("wss", "http://bridge.internal:8080"))
    assert _is_same_origin_websocket(ws_scope("https", "https://bridge.internal:8080"))
    assert not _is_same_origin_websocket(ws_scope("ws", "http://bridge.internal:8081"))
    assert not _is_same_origin_websocket(ws_scope("ws", "http://other.internal:8080"))


def test_p1_03_frame_origin_null_preserved_and_csp_exact_rewrite(respx_mock) -> None:
    from agent_bridge.api.workspace_proxy import _workspace_response_headers

    runtime = _FakeKettuRuntime(_adapter())
    middleware = _middleware(runtime)
    target = "http://127.0.0.1:49051"
    route = respx_mock.get(f"{target}/frame/tok/index.html").mock(
        return_value=httpx.Response(
            200,
            headers={
                "content-security-policy": (
                    "default-src 'self'; frame-src http://127.0.0.1:49051/frame/ "
                    "http://127.0.0.1:49051/frame/evil http://127.0.0.1:49051/frame/*; "
                    "script-src 'self'"
                ),
                "x-frame-options": "DENY",
            },
            text="<html></html>",
        )
    )
    status, headers, _ = _drive(
        middleware,
        _scope(
            "/frame/tok/index.html",
            headers={
                WORKSPACE_ROUTE_HEADER: "kettu:personal",
                "origin": "null",
            },
        ),
    )
    assert status == 200
    assert route.calls[-1].request.headers.get("origin") == "null"
    csp = headers["content-security-policy"]
    assert "http://bridge.internal:8080/frame/ " in csp + " "
    assert "http://127.0.0.1:49051/frame/evil" in csp
    assert "http://127.0.0.1:49051/frame/ " not in csp + " "

    # 非 /frame/ 请求仍把 Origin 改写为上游 origin
    ok_route = respx_mock.get(f"{target}/assets/app.js").mock(return_value=httpx.Response(200, text="ok"))
    _drive(
        middleware,
        _scope(
            "/assets/app.js",
            headers={
                WORKSPACE_ROUTE_HEADER: "kettu:personal",
                "origin": "http://bridge.internal:8080",
            },
        ),
    )
    assert ok_route.calls[-1].request.headers.get("origin") == target

    # 非法 Host 不参与 CSP 改写
    raw = _workspace_response_headers(
        httpx.Headers({"content-security-policy": "frame-src http://127.0.0.1:49051/frame/"}),
        target=target,
        request_host="evil; host",
        rewrite_frame_csp=True,
    )
    assert "127.0.0.1:49051/frame/" in raw[0][1].decode("latin-1")


def test_disabled_flags_block_proxy_before_lookup(monkeypatch):
    import agent_bridge.agent_workspace.web_mode as web_mode

    runtime = _FakeKettuRuntime(_adapter(), enabled=False)
    middleware = _middleware(runtime)
    status, _, body = _drive(
        middleware,
        _scope("/agent-workspace-kettu/assets/app.js", headers={WORKSPACE_ROUTE_HEADER: "kettu:personal"}),
    )
    assert status == 400
    assert "尚未启用".encode("utf-8") in body
    assert runtime.target_calls == []
    assert (
        _drive(
            middleware,
            _scope(
                "/agent-workspace-kettu/_ab/pair",
                method="POST",
                headers={"origin": "http://bridge.internal:8080", WORKSPACE_ROUTE_HEADER: "kettu:personal"},
            ),
        )[0]
        == 400
    )
    assert runtime.target_calls == [] and runtime.pair_calls == []
    runtime2 = _FakeKettuRuntime(_adapter())
    middleware2 = _middleware(runtime2)
    monkeypatch.setattr(web_mode, "WEB_WORKSPACE_ENABLED", False)
    assert _drive(middleware2, _scope("/agent-workspace-kettu/"))[0] == 403
    assert runtime2.target_calls == []
    assert (
        _drive(
            middleware2,
            _scope(
                "/agent-workspace-kettu/_ab/pair",
                method="POST",
                headers={"origin": "http://bridge.internal:8080", WORKSPACE_ROUTE_HEADER: "kettu:personal"},
            ),
        )[0]
        == 403
    )


def test_p1_13_websocket_watchdog_touch_and_revoke(monkeypatch) -> None:
    import agent_bridge.api.workspace_proxy as workspace_proxy

    monkeypatch.setattr(workspace_proxy, "_WS_REVALIDATE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(workspace_proxy, "_WS_TOUCH_INTERVAL_SECONDS", 0.0)
    middleware = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app,
        service=types.SimpleNamespace(),
        identity_resolver=_identity_resolver(),
    )
    touched = []
    checked = []
    sent = []

    class FakeUpstream:
        def __init__(self):
            self.messages = []

        async def send(self, message):
            self.messages.append(message)

        def __aiter__(self):
            return self._iterate()

        async def _iterate(self):
            yield "hello"
            await asyncio.sleep(10)

    async def receive():
        if not getattr(receive, "done", False):
            receive.done = True
            return {"type": "websocket.receive", "text": "hi"}
        await asyncio.sleep(10)
        return {"type": "websocket.disconnect"}

    async def send(message):
        sent.append(message)

    def validate():
        checked.append(1)
        return False

    def touch():
        touched.append(1)

    async def run():
        try:
            await asyncio.wait_for(
                middleware._pump_websocket(
                    FakeUpstream(),
                    receive,
                    send,
                    validate_ws=validate,
                    touch_ws=touch,
                ),
                timeout=2.0,
            )
        except TimeoutError:
            pytest.fail("WebSocket 权限失效后未主动关闭")

    asyncio.run(run())
    assert touched
    assert checked
    close_frames = [item for item in sent if item.get("type") == "websocket.close"]
    assert close_frames and close_frames[-1]["code"] in {1008, 4001}


def test_p2_02_forward_ws_headers_no_manual_host_and_strips_route_header() -> None:
    from agent_bridge.api.workspace_proxy import _forward_ws_headers, _forward_headers_for_exchange

    adapter = _adapter()
    scope = {
        "type": "websocket",
        "headers": [
            (b"host", b"bridge.internal:8080"),
            (b"origin", b"http://bridge.internal:8080"),
            (WORKSPACE_ROUTE_HEADER.encode("latin-1"), b"kettu:personal"),
            (b"cookie", b"agent_bridge_sso=secret"),
            (b"x-test", b"1"),
        ],
    }
    headers = _forward_ws_headers(scope, "http://127.0.0.1:49051", adapter)
    names = {name.lower() for name, _ in headers}
    assert "host" not in names
    assert "x-agentbridge-workspace-route" not in names
    assert ("origin", "http://127.0.0.1:49051") in headers
    assert ("x-test", "1") in headers
    exchange = _forward_headers_for_exchange(scope, "http://127.0.0.1:49051")
    assert "x-agentbridge-workspace-route" not in {k.lower() for k in exchange}


def test_pair_route_accepts_only_web_sso_cookie():
    runtime = _FakeKettuRuntime(_adapter(), pair_payload=PAIR_PAYLOAD)
    proxy = AgentWorkspaceProxyMiddleware(
        app=_rejecting_app, service=_FakeBridgeService(runtime), identity_resolver=_strict_resolver()
    )
    headers = {"origin": "http://bridge.internal:8080", WORKSPACE_ROUTE_HEADER: "kettu:personal"}
    path = "/agent-workspace-kettu/_ab/pair"
    for credentials in (
        {"x-agent-bridge-user": "user1"},
        {"cookie": "agent_bridge_admin=admin-session"},
        {"cookie": "agent_bridge_sso=invalid"},
    ):
        scope = _scope(path, method="POST", user=None, headers={**headers, **credentials})
        assert _drive(proxy, scope)[0] == 401
    assert not runtime.pair_calls and not runtime.target_calls
    status, _, body = _drive(proxy, _scope(path, method="POST", headers=headers))
    assert status == 200 and json.loads(body) == {"payload": PAIR_PAYLOAD}


@pytest.mark.parametrize("cause", ["target", "restart", "logout", "access"])
def test_real_ws_handshake_routes_binary_frames_and_revokes_access(monkeypatch, cause):
    from websockets.asyncio.server import serve
    from agent_bridge.api import workspace_proxy

    monkeypatch.setattr(workspace_proxy, "_WS_REVALIDATE_INTERVAL_SECONDS", 0.05)
    handshake = []
    sent = []

    async def echo(socket):
        handshake.append(socket.request)
        await socket.send(await socket.recv())
        await socket.wait_closed()

    async def run():
        async with serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            target = f"http://127.0.0.1:{port}"
            runtime = _FakeKettuRuntime(_adapter(), target)
            proxy = _middleware(runtime)
            scope = _scope(
                "/channel",
                scope_type="websocket",
                headers={
                    WORKSPACE_ROUTE_HEADER: "kettu:shared",
                    "origin": "http://bridge.internal:8080",
                },
            )
            scope["scheme"] = "ws"
            incoming = asyncio.Queue()
            incoming.put_nowait({"type": "websocket.connect"})
            incoming.put_nowait({"type": "websocket.receive", "bytes": b"test-frame"})

            async def send(message):
                sent.append(message)
                if message["type"] == "websocket.send":
                    if cause == "restart":
                        runtime.generation += 1
                    elif cause == "logout":
                        from starlette.requests import HTTPConnection
                        proxy.identity_resolver.revoke_session(HTTPConnection(scope))
                    elif cause == "access":
                        from agent_bridge.core.domain import AccessDenied
                        runtime._access_error = AccessDenied("权限变更")
                    else:
                        runtime._target = "http://127.0.0.1:1"

            await asyncio.wait_for(proxy(scope, incoming.get, send), timeout=5)
            assert handshake[0].path == "/channel"
            assert handshake[0].headers.get_all("Host") == [f"127.0.0.1:{port}"]
            assert handshake[0].headers["Origin"] == target
            assert WORKSPACE_ROUTE_HEADER not in handshake[0].headers
            assert "Cookie" not in handshake[0].headers
            assert sent[1]["bytes"] == b"test-frame"
            assert sent[-1]["type"] == "websocket.close" and sent[-1]["code"] == 1008
            assert ("user1", "shared", False) in runtime.target_calls

    asyncio.run(run())


def test_frame_csp_only_rewrites_complete_sources():
    from agent_bridge.api.workspace_headers import _rewrite_kettu_frame_csp

    upstream = "127.0.0.1:49052"
    source = f"http://{upstream}/frame/"
    partial = [source + suffix for suffix in ("*", "other", "?arg", "#part")]
    original = f"default-src {source}; script-src " + " ".join(partial)
    rewritten = _rewrite_kettu_frame_csp(original, upstream_netloc=upstream, request_host="bridge:443")
    assert rewritten == original.replace(source, "http://bridge:443/frame/", 1)
    for invalid in ("[:::]", "bridge:99999", "u@host", "bridge;script-src", "host\r\n"):
        assert _rewrite_kettu_frame_csp(original, upstream_netloc=upstream, request_host=invalid) == original


def test_internal_headers_absent_from_common_forwarder():
    from agent_bridge.api.dashboard_proxy import _forward_headers

    result = _forward_headers([(b"X-AgentBridge-Workspace-Route", b"kettu:shared")], "localhost")
    assert WORKSPACE_ROUTE_HEADER not in {name.lower() for name in result}


@pytest.mark.parametrize("suffix", ["/channel", "/_ab/pair", "/"])
@pytest.mark.parametrize("route", ["", "kettu:shared", "kettu:personal"])
def test_partition_required_before_protocol_dispatch(suffix, route):
    runtime = _FakeKettuRuntime(_adapter())
    proxy = _middleware(runtime)
    path = KETTU_PERSONAL_PROXY_PREFIX + suffix
    headers = {"origin": "http://bridge.internal:8080"}
    if route:
        headers[WORKSPACE_ROUTE_HEADER] = route
    if route != "kettu:personal":
        assert _drive(proxy, _scope(path, method="POST", headers=headers))[0] == 403
    if route != "kettu:personal" or suffix == "/_ab/pair":
        async def run():
            messages = []
            async def send(message):
                messages.append(message)
            async def receive():
                return {"type": "websocket.connect"}
            await proxy(_scope(path, scope_type="websocket", headers=headers), receive, send)
            assert messages[-1]["code"] == 1008
        asyncio.run(run())
    assert not runtime.target_calls and not runtime.pair_calls and not runtime.ensure_calls


def test_tokenized_frame_csp_preserves_token_and_source_boundary():
    from agent_bridge.api.workspace_headers import _rewrite_kettu_frame_csp
    token = "aZ_-" * 10 + "123"
    upstream = "127.0.0.1:49051"
    path = f"/frame/{token}/"
    valid = f"http://{upstream}{path}"
    invalid = f"{valid}x {upstream}/frame/{token}x/ https://bad{upstream}{path}"
    original = f"connect-src {valid} {upstream}{path}; img-src {invalid}"
    assert _rewrite_kettu_frame_csp(original, upstream_netloc=upstream, request_host="bridge:443") == (
        f"connect-src http://bridge:443{path} bridge:443{path}; img-src {invalid}"
    )
