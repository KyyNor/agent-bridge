"""远程浏览器 Selkies HTTP 反向代理。

用户浏览器只访问 Agent Bridge 的 ``/agent-browser/**``；代理按当前登录用户解析
已登记的本地容器端口（只来自 :class:`BrowserContainerService` 状态），复用
dashboard 代理的流式骨架转发 HTTP/SSE，并改写 Location、剥离平台 Cookie 与
Origin。引导端点 ``/agent-browser/bootstrap`` 交给内层路由处理（票据鉴权）。
WebSocket 由 :mod:`agent_bridge.api.routes.workspace_browser` 的 FastAPI WS 路由
转发。
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit, urlunsplit

from starlette.types import ASGIApp, Receive, Scope, Send

from agent_bridge.agent_workspace.browser_service import (
    BROWSER_BOOTSTRAP_PATH,
    BROWSER_PROXY_PREFIX,
)
from agent_bridge.api.dashboard_proxy import (
    RESPONSE_HEADERS_TO_DROP,
    _proxy_stream_response,
)
from agent_bridge.api.workspace_proxy import rewrite_workspace_location
from agent_bridge.core.domain import AgentBridgeError

logger = logging.getLogger(__name__)

_UNAVAILABLE_HTML = (
    "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
    "<title>远程浏览器</title></head><body style=\"font-family: sans-serif; padding: 2rem;\">"
    "<h1>远程浏览器未运行</h1>"
    "<p>远程浏览器未启动或已回收，请返回 Agent Bridge 工作台重新进入。</p>"
    "</body></html>"
).encode("utf-8")


def _header_value(scope: Scope, name: str) -> str | None:
    wanted = name.encode("latin-1")
    for raw_name, raw_value in scope.get("headers", []):
        if bytes(raw_name).lower() == wanted:
            return bytes(raw_value).decode("latin-1")
    return None


def _is_cross_site(scope: Scope) -> bool:
    """跨站元数据或 Origin 与 Host 不一致时拒绝代理请求。"""
    if (_header_value(scope, "sec-fetch-site") or "").lower() == "cross-site":
        return True
    origin = _header_value(scope, "origin")
    if not origin:
        return False
    parts = urlsplit(origin)
    host = _header_value(scope, "host") or str(scope.get("server", ("", 0))[0])
    expected_scheme = str(scope.get("scheme") or "http")
    if not parts.netloc:
        return True
    return parts.scheme != expected_scheme or parts.netloc != host


def _target_origin(target: str) -> str:
    parts = urlsplit(target)
    return f"{parts.scheme}://{parts.netloc}"


def _request_overrides(
    scope: Scope, target: str, authorization: str
) -> dict[str, str | None]:
    overrides: dict[str, str | None] = {
        # 平台 Cookie/身份头不进入容器；换成本容器随机的 Selkies Basic Auth。
        "cookie": None,
        "authorization": authorization or None,
        "x-agent-bridge-user": None,
    }
    origin = _header_value(scope, "origin")
    if origin is not None:
        overrides["origin"] = _target_origin(target)
    referer = _header_value(scope, "referer")
    if referer is not None:
        referer_parts = urlsplit(referer)
        target_parts = urlsplit(target)
        overrides["referer"] = urlunsplit((
            target_parts.scheme,
            target_parts.netloc,
            referer_parts.path,
            referer_parts.query,
            referer_parts.fragment,
        ))
    return overrides


def _response_headers(headers, *, target: str) -> list[tuple[bytes, bytes]]:
    rewritten: list[tuple[bytes, bytes]] = []
    for name, value in headers.multi_items():
        lower = name.lower().encode("latin-1")
        if lower in RESPONSE_HEADERS_TO_DROP:
            continue
        if name.lower() == "location":
            value = rewrite_workspace_location(
                value, target=target, prefix=BROWSER_PROXY_PREFIX
            )
        rewritten.append((name.encode("latin-1"), value.encode("latin-1")))
    return rewritten


async def _send_html(send: Send, status: int, body: bytes) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"text/html; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class AgentBrowserProxyMiddleware:
    """把 ``/agent-browser/**`` HTTP 请求转发到当前用户的 Selkies 容器。"""

    def __init__(self, app: ASGIApp, *, service, identity_resolver) -> None:
        self.app = app
        self.service = service
        self.identity_resolver = identity_resolver

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))
        if not path.startswith(BROWSER_PROXY_PREFIX + "/") and path != BROWSER_PROXY_PREFIX:
            await self.app(scope, receive, send)
            return
        # 引导端点、精确前缀跳转和平台 API 路由由内层 FastAPI 处理。
        if path == BROWSER_BOOTSTRAP_PATH or path == BROWSER_PROXY_PREFIX:
            await self.app(scope, receive, send)
            return

        from fastapi import Request

        try:
            user_id = self.identity_resolver.resolve(Request(scope)).user_id
        except AgentBridgeError as exc:
            await _send_html(send, exc.status_code, exc.message.encode("utf-8"))
            return
        if _is_cross_site(scope):
            await _send_html(send, 403, "拒绝跨站远程浏览器请求".encode("utf-8"))
            return
        try:
            info = await asyncio.to_thread(
                self.service.browser.require_proxy_target, user_id
            )
        except AgentBridgeError as exc:
            await _send_html(send, exc.status_code, exc.message.encode("utf-8"))
            return
        if info is None:
            await _send_html(send, 409, _UNAVAILABLE_HTML)
            return
        target = info["target"]
        authorization = str(info.get("authorization") or "")
        await _proxy_stream_response(
            scope,
            receive,
            send,
            upstream_path=path,
            target=target,
            location_prefix=BROWSER_PROXY_PREFIX,
            location_key="",
            error_label="remote browser proxy failed",
            response_header_builder=lambda headers: _response_headers(
                headers, target=target
            ),
            request_header_overrides=_request_overrides(scope, target, authorization),
        )
