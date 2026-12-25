"""远程浏览器 Selkies HTTP 反向代理。

用户浏览器只访问 Agent Bridge 的 ``/agent-browser/**``；代理按当前登录用户解析
已登记的 Selkies 上游（本地容器回环端口，或远端运行时直连的远端主机端口），复用
dashboard 代理的流式骨架转发 HTTP/SSE，并改写 Location、剥离平台 Cookie 与
Origin。引导端点 ``/agent-browser/bootstrap`` 交给内层路由处理（票据鉴权）。
WebSocket 由 :mod:`agent_bridge.api.routes.workspace_browser` 的 FastAPI WS 路由
转发。
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlsplit, urlunsplit

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_bridge.agent_workspace.browser_service import (
    BROWSER_BOOTSTRAP_PATH,
    BROWSER_PROXY_PREFIX,
)
from agent_bridge.api.dashboard_proxy import (
    RESPONSE_HEADERS_TO_DROP,
    _forward_headers,
    _proxy_stream_response,
    _read_body,
)
from agent_bridge.api.workspace_proxy import rewrite_workspace_location
from agent_bridge.core.domain import AgentBridgeError

logger = logging.getLogger(__name__)

# Selkies 前端预检脚本：纯 HTTP 访问时浏览器没有安全上下文/WebCodecs，容器镜像自带的
# 预检在 ``window.isSecureContext === false`` 分支直接报错终止，导致无法连上 ws:// 出帧。
# HTTP 模式下在代理层改写该分支，调用镜像原生的 jpeg 回落函数并返回成功，让 Selkies
# 以 jpeg 分条流 + ws:// + Canvas 渲染；HTTPS 模式原样透传，本地回环安全上下文仍走
# WebCodecs 完整能力。
SELKIES_CORE_JS_PATH = f"{BROWSER_PROXY_PREFIX}/selkies-core.js"
_SELKIES_PREFLIGHT_RE = re.compile(
    r"window\.isSecureContext\?\((?P<secure>.{0,1200}?VideoDecoder API unavailable"
    r".{0,600}?,\s*(?P<fallback>[A-Za-z_$][A-Za-z0-9_$]*)\(\).{0,400}?)"
    r"\):\((?P<insecure>.{0,1500}?FATAL: Not in a secure context.{0,1500}?),!1\)",
    re.DOTALL,
)
_SELKIES_INSECURE_FALLBACK = (
    "console.warn(`Selkies: insecure context; falling back to jpeg encoder.`),"
    "{fallback}(),!0"
)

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


def patch_selkies_core_js(source: str) -> str | None:
    """把 Selkies 预检的不安全上下文分支改为 jpeg 回落。

    仅当稳定字面量锚定的预检三元表达式恰好命中一次时返回改写后的脚本；
    结构不匹配（例如上游镜像改版）返回 ``None``，由调用方原样透传。
    安全上下文分支（``window.VideoDecoder === undefined`` / 正常 WebCodecs）
    保持原样。
    """
    matches = list(_SELKIES_PREFLIGHT_RE.finditer(source))
    if len(matches) != 1:
        return None
    match = matches[0]
    fallback = match.group("fallback")
    replacement = (
        f"window.isSecureContext?({match.group('secure')}):("
        + _SELKIES_INSECURE_FALLBACK.format(fallback=fallback)
        + ")"
    )
    return source[:match.start()] + replacement + source[match.end():]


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


async def _send_text(send: Send, status: int, body: bytes) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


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


def _core_js_headers(
    headers, *, target: str, body_length: int
) -> list[tuple[bytes, bytes]]:
    """构造改写后脚本的响应头：去掉缓存校验/编码头并强制 no-cache。"""
    dropped = {b"etag", b"content-encoding", b"content-length", b"cache-control"}
    rewritten = [
        (name, value)
        for name, value in _response_headers(headers, target=target)
        if name.lower() not in dropped
    ]
    rewritten.append((b"cache-control", b"no-cache"))
    rewritten.append((b"content-length", str(body_length).encode("ascii")))
    return rewritten


async def _proxy_selkies_core_js(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    target: str,
    request_header_overrides: dict[str, str | None],
) -> None:
    """HTTP 模式下拉取并改写 Selkies 预检脚本，避免浏览器因非安全上下文中止。"""
    body = await _read_body(receive)
    if body is None:
        return
    target_parts = urlsplit(target)
    query = scope.get("query_string", b"").decode("latin-1")
    upstream_url = urlunsplit((
        target_parts.scheme,
        target_parts.netloc,
        SELKIES_CORE_JS_PATH,
        query,
        "",
    ))
    # 不以条件请求/压缩请求上游：命中 304 会绕过改写，压缩体会增加解压分支。
    skip = {"if-none-match", "if-modified-since", "accept-encoding"}
    headers = {
        key: value
        for key, value in _forward_headers(
            scope.get("headers", []), target_parts.netloc
        ).items()
        if key.lower() not in skip
    }
    headers["accept-encoding"] = "identity"
    for name, value in request_header_overrides.items():
        for existing in [key for key in headers if key.lower() == name.lower()]:
            del headers[existing]
        if value is not None:
            headers[name] = value
    timeout = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
            response = await client.request("GET", upstream_url, headers=headers)
    except httpx.HTTPError as exc:
        await _send_text(send, 502, f"remote browser proxy failed: {exc}".encode("utf-8"))
        return
    payload = response.content
    patched: bytes | None = None
    if response.status_code == 200:
        try:
            source = payload.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning(
                "远程浏览器 Selkies 核心脚本不是 UTF-8，跳过安全上下文补丁 target=%s",
                _target_origin(target),
            )
        else:
            rewritten = patch_selkies_core_js(source)
            if rewritten is None:
                logger.warning(
                    "远程浏览器 Selkies 核心脚本未匹配安全上下文预检结构，原样返回 target=%s",
                    _target_origin(target),
                )
            else:
                patched = rewritten.encode("utf-8")
    final_body = patched if patched is not None else payload
    headers_out = _core_js_headers(
        response.headers, target=target, body_length=len(final_body)
    )
    await send({
        "type": "http.response.start",
        "status": response.status_code,
        "headers": headers_out,
    })
    await send({"type": "http.response.body", "body": final_body})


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
        request_overrides = _request_overrides(scope, target, authorization)
        if (
            str(scope.get("method", "GET")).upper() == "GET"
            and path == SELKIES_CORE_JS_PATH
            and str(scope.get("scheme") or "http") != "https"
        ):
            await _proxy_selkies_core_js(
                scope,
                receive,
                send,
                target=target,
                request_header_overrides=request_overrides,
            )
            return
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
            request_header_overrides=request_overrides,
        )
