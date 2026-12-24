"""远程浏览器 API、SSO 引导端点与 Selkies WebSocket 代理。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import jwt
from fastapi import APIRouter, Depends, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from agent_bridge.access_control.identity import RequestIdentityResolver
from agent_bridge.agent_workspace.browser_service import (
    BROWSER_PROXY_PREFIX,
    BROWSER_SESSION_TTL_MINUTES,
    sanitize_browser_text,
)
from agent_bridge.agent_workspace.scopes import (
    normalize_workspace_agent,
    normalize_workspace_scope,
)
from agent_bridge.api.routes.workspace_terminal import (
    require_same_origin,
    upstream_close_code,
)
from agent_bridge.api.schemas import (
    WorkspaceBrowserPreferencesRequest,
    WorkspaceBrowserSessionRequest,
)
from agent_bridge.core.domain import AgentBridgeError, BackendUnavailable, ValidationError
from agent_bridge.core.timeutil import utc_now
from agent_bridge.server_runtime.server_process import WS_MAX_MESSAGE_BYTES

logger = logging.getLogger(__name__)


_LOCAL_SECURE_HOSTS = {"localhost", "127.0.0.1", "::1"}


def browser_request_secure_context_ok(
    scheme: str, host: str | None, forwarded_proto: str | None = None
) -> bool:
    """远程浏览器（Selkies 视频流）要求浏览器处于安全上下文。

    HTTPS / localhost / 回环地址视为安全；反向代理终止 TLS 时由 uvicorn 代理头或
    ``X-Forwarded-Proto: https`` 表达（兼容代理头配置差异，避免误伤合法反代）。
    """
    normalized_scheme = str(scheme or "").strip().lower()
    if normalized_scheme in {"https", "wss"}:
        return True
    forwarded = str(forwarded_proto or "").split(",")[0].strip().lower()
    if forwarded == "https":
        return True
    if not host:
        return False
    try:
        hostname = (urlsplit(f"//{str(host).strip()}").hostname or "").lower()
    except ValueError:
        return False
    return hostname in _LOCAL_SECURE_HOSTS


def request_allows_remote_browser(request: Request) -> bool:
    return browser_request_secure_context_ok(
        request.url.scheme,
        request.headers.get("host"),
        request.headers.get("x-forwarded-proto"),
    )


def browser_ws_origin_allowed(scope_scheme: str, origin_header: str, host: str | None) -> bool:
    """WebSocket 同源判断；HTTPS 反代下 uvicorn 代理头会给出 wss scheme。"""
    origin = urlsplit(origin_header or "")
    expected_scheme = "https" if scope_scheme in {"https", "wss"} else "http"
    return bool(host) and origin.scheme == expected_scheme and origin.netloc == host


def _error_html(message: str, *, status_code: int = 400) -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        "<title>远程浏览器</title></head><body style=\"font-family: sans-serif; padding: 2rem;\">"
        f"<h1>无法打开远程浏览器</h1><p>{message}</p></body></html>"
    )
    return HTMLResponse(
        content=body,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _sign_browser_session(identity_resolver: RequestIdentityResolver, entry: dict) -> str:
    config = identity_resolver.config
    if not config.sso_secret:
        raise BackendUnavailable("Agent Bridge 未配置 SSO 密钥，无法为远程浏览器写入登录态")
    now = utc_now()
    payload = {
        config.user_id_claim: entry["user_id"],
        config.user_name_claim: entry["user_name"],
        "iat": now,
        "exp": now + timedelta(minutes=BROWSER_SESSION_TTL_MINUTES),
    }
    return jwt.encode(payload, config.sso_secret, algorithm=config.sso_algorithm)


def _ws_upstream_url(target: str, path: str, query: str) -> str:
    target_parts = urlsplit(target)
    scheme = "wss" if target_parts.scheme == "https" else "ws"
    upstream_path = f"{BROWSER_PROXY_PREFIX}/{path}" if path else f"{BROWSER_PROXY_PREFIX}/"
    return urlunsplit((scheme, target_parts.netloc, upstream_path, query, ""))


def _ws_headers(socket: WebSocket, target: str, authorization: str = "") -> list[tuple[str, str]]:
    target_parts = urlsplit(target)
    target_origin = f"{target_parts.scheme}://{target_parts.netloc}"
    headers: list[tuple[str, str]] = [
        ("host", target_parts.netloc),
        ("origin", target_origin),
    ]
    if authorization:
        headers.append(("authorization", authorization))
    user_agent = socket.headers.get("user-agent")
    if user_agent:
        headers.append(("user-agent", user_agent))
    return headers


async def _relay_websocket(socket: WebSocket, upstream, *, service, user_id: str) -> None:
    async def upstream_to_client() -> None:
        try:
            async for message in upstream:
                if isinstance(message, str):
                    await socket.send_text(message)
                else:
                    await socket.send_bytes(message)
        except (ConnectionClosed, WebSocketDisconnect, OSError):
            pass
        code = upstream_close_code(upstream)
        with suppress(Exception):
            await socket.close(code=code, reason=upstream.close_reason or "")

    async def client_to_upstream() -> None:
        try:
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.receive":
                    if message.get("bytes") is not None:
                        await upstream.send(message["bytes"])
                    else:
                        await upstream.send(str(message.get("text") or ""))
                elif message["type"] == "websocket.disconnect":
                    return
        except (WebSocketDisconnect, ConnectionClosed, RuntimeError, OSError):
            return

    async def keepalive() -> bool:
        # 保持长连接期间刷新空闲时间，并在归属/小组变化时及时断开。
        while True:
            await asyncio.sleep(30)
            alive = await asyncio.to_thread(service.browser.require_proxy_target, user_id)
            if alive is None:
                return False

    keepalive_task = asyncio.create_task(keepalive())
    tasks = [
        asyncio.create_task(upstream_to_client()),
        asyncio.create_task(client_to_upstream()),
        keepalive_task,
    ]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if keepalive_task in done and not keepalive_task.cancelled():
            try:
                still_alive = keepalive_task.result()
            except Exception:
                still_alive = False
            if not still_alive:
                with suppress(RuntimeError, WebSocketDisconnect, OSError):
                    await socket.close(code=4001, reason="远程浏览器已停止或已回收")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def create_browser_routes(service, identity_resolver: RequestIdentityResolver) -> APIRouter:
    router = APIRouter()

    def identity(request: Request):
        return identity_resolver.resolve(request)

    def actor(current_identity=Depends(identity)) -> str:
        return current_identity.user_id

    @router.post("/api/v1/agent-workspace/browser/session")
    def start_browser_session(
        payload: WorkspaceBrowserSessionRequest,
        request: Request,
        current_identity=Depends(identity),
    ) -> dict:
        require_same_origin(request)
        browser = service.browser
        if not identity_resolver.config.sso_secret:
            raise BackendUnavailable("Agent Bridge 未配置 SSO 密钥，无法为远程浏览器签发登录态")
        if not request_allows_remote_browser(request):
            raise ValidationError(
                "远程浏览器需要 HTTPS 或 localhost 访问：当前为未加密的 HTTP 连接，"
                "Selkies 视频流无法工作。请改用 HTTPS 地址（或本机 localhost）打开 Agent Bridge。"
            )
        browser.require_available(current_identity.user_id)
        agent = normalize_workspace_agent(payload.agent)
        scope = normalize_workspace_scope(payload.scope)
        authorized = service.workspace_runtime(agent).authorize_workspace(
            current_identity.user_id,
            profile_key=payload.profile_key,
            scope=scope,
        )
        target_path = str(authorized.get("workspace_url") or "")
        session = browser.ensure_session(
            current_identity.user_id,
            user_name=current_identity.user_name,
            agent=agent,
            scope=scope,
            profile_key=authorized.get("profile_key"),
            target_path=target_path,
            runtime_started_at=authorized.get("started_at"),
        )
        return {
            **session,
            "agent": agent,
            "scope": scope,
            "profile_key": authorized.get("profile_key"),
            "workspace_url": target_path,
        }

    @router.get("/api/v1/agent-workspace/browser/preferences")
    def get_browser_preferences(current_actor: str = Depends(actor)) -> dict:
        return service.dsh_configs.get_browser_preferences(current_actor)

    @router.put("/api/v1/agent-workspace/browser/preferences")
    def save_browser_preferences(
        payload: WorkspaceBrowserPreferencesRequest,
        request: Request,
        current_actor: str = Depends(actor),
    ) -> dict:
        require_same_origin(request)
        return service.dsh_configs.save_browser_preferences(
            current_actor,
            payload.resolution,
            payload.runtime_location,
        )

    @router.get("/api/v1/agent-workspace/browser/remote-status")
    def browser_remote_status(current_actor: str = Depends(actor)) -> dict:
        return service.browser.remote_availability(current_actor, refresh=True)

    @router.get("/api/v1/agent-workspace/browser/status")
    def browser_status(current_actor: str = Depends(actor)) -> dict:
        browser = service.browser
        availability = browser.availability(user_id=current_actor)
        return {
            **browser.status(current_actor),
            "available": bool(availability.get("available")),
            "enabled": bool(availability.get("enabled", True)),
            "unavailable_reason": str(availability.get("reason") or ""),
            "gpu": availability.get("gpu"),
            "runtime_location": str(availability.get("runtime_location") or "local"),
            "remote": availability.get("remote"),
        }

    @router.post("/api/v1/agent-workspace/browser/stop")
    def stop_browser_session(request: Request, current_actor: str = Depends(actor)) -> dict:
        require_same_origin(request)
        return service.browser.stop_user_session(current_actor)

    @router.get("/api/v1/agent-workspace/browser/runtimes")
    def list_browser_runtimes(current_actor: str = Depends(actor)) -> dict:
        return {"runtimes": service.browser.list_runtimes(current_actor)}

    @router.get("/agent-browser/bootstrap")
    def browser_bootstrap(ticket: str = Query(min_length=1, max_length=512)) -> Response:
        # 先校验签发前提再消费一次性票据：配置缺失时不让票据白白作废。
        if not identity_resolver.config.sso_secret:
            return _error_html(
                "Agent Bridge 未配置 SSO 密钥，无法为远程浏览器写入登录态。",
                status_code=503,
            )
        entry = service.browser.consume_bootstrap_ticket(ticket)
        if entry is None:
            return _error_html("登录引导票据无效或已过期，请返回 Agent Bridge 重新进入。", status_code=403)
        try:
            token = _sign_browser_session(identity_resolver, entry)
        except AgentBridgeError as exc:
            return _error_html(exc.message, status_code=exc.status_code)
        config = identity_resolver.config
        response = RedirectResponse(url=str(entry["next_path"]), status_code=303)
        response.set_cookie(
            config.cookie_name,
            token,
            max_age=BROWSER_SESSION_TTL_MINUTES * 60,
            httponly=True,
            secure=service.browser.bootstrap_cookie_secure(entry),
            samesite="lax",
            path="/",
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        logger.info("远程浏览器 SSO 引导完成 user=%s next=%s", entry.get("user_id"), entry.get("next_path"))
        return response

    @router.get(BROWSER_PROXY_PREFIX)
    def browser_root_redirect() -> RedirectResponse:
        return RedirectResponse(url=BROWSER_PROXY_PREFIX + "/", status_code=307)

    @router.websocket(f"{BROWSER_PROXY_PREFIX}/{{path:path}}")
    async def browser_websocket(socket: WebSocket, path: str) -> None:
        # 与网页终端一致：Cookie 鉴权的 WebSocket 必须校验同源 Origin。
        # 反向代理终止 TLS 时由 uvicorn --proxy-headers 将 scope.scheme 置为 wss。
        if not browser_ws_origin_allowed(
            socket.url.scheme,
            socket.headers.get("origin", ""),
            socket.headers.get("host"),
        ):
            await socket.close(code=1008)
            return
        try:
            request = Request({**socket.scope, "type": "http", "method": "GET"})
            user_id = identity_resolver.resolve(request).user_id
        except AgentBridgeError:
            await socket.close(code=1008)
            return
        try:
            info = await asyncio.to_thread(service.browser.require_proxy_target, user_id)
        except AgentBridgeError as exc:
            logger.info("远程浏览器代理目标不可用 user=%s 原因=%s", user_id, exc)
            await socket.close(code=4001, reason="远程浏览器不可用")
            return
        if info is None:
            await socket.close(code=4001, reason="远程浏览器未启动或已回收")
            return
        target = info["target"]
        authorization = str(info.get("authorization") or "")
        query = socket.scope.get("query_string", b"").decode("latin-1")
        upstream_url = _ws_upstream_url(target, path, query)
        subprotocols = [str(item) for item in socket.scope.get("subprotocols", [])] or None
        try:
            async with connect(
                upstream_url,
                additional_headers=_ws_headers(socket, target, authorization),
                subprotocols=subprotocols,
                open_timeout=10.0,
                close_timeout=5.0,
                max_size=WS_MAX_MESSAGE_BYTES,
            ) as upstream:
                await socket.accept(subprotocol=getattr(upstream, "subprotocol", None))
                await _relay_websocket(socket, upstream, service=service, user_id=user_id)
        except (WebSocketException, OSError, asyncio.TimeoutError) as exc:
            logger.warning(
                "远程浏览器 WebSocket 上游连接失败 user=%s path=%s 原因=%s",
                user_id,
                sanitize_browser_text(path, max_chars=200),
                exc,
            )
            with suppress(Exception):
                await socket.close(code=1011, reason="无法连接远程浏览器")

    return router
