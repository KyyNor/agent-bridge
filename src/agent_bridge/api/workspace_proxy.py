"""Agent 工作台反向代理：``/agent-workspace[-pi|-dshbot]**`` → 当前用户的个人
runtime，``/agent-workspace[-pi|-dshbot]-shared/**`` → 当前用户所属 Linux 用户的
共享 runtime。

每个 Coding Agent 后端使用独立前缀（DSH 为 ``/agent-workspace``，Pi 为
``/agent-workspace-pi``，DSH Bots 为 ``/agent-workspace-dshbot``），前缀是代理
判定 (agent, scope) 的唯一依据。

复用 dashboard 代理的流式转发骨架（HTTP/SSE 逐块转发、断连检测、hop-by-hop
头剥离），并补充 Workspace 必需的语义：

- 目标只能来自当前业务用户已登记的 runtime 状态（``require_runtime_target``），
  不接受 URL 参数指定任意 localhost 端口；共享范围的目标由业务用户所属
  小组映射的 Linux 用户推导，映射不到即视为未运行；
- 未运行时兜底触发 ``ensure_running``（线程化，避免阻塞事件循环）；
- HTTP/WebSocket 双通道；Host/Origin 改写为目标 origin，Location 统一重写回
  对应工作台前缀，浏览器地址保持 Agent Bridge 域名与端口；
- DSH 系前端（0.2.2 渲染 ``<base href="./">``；旧版或部分插件仍用根绝对路径）请求资源、插件与 ``/api/**``，
  这些请求虽不在前缀下但属于工作台，按 ``workspace_escape_path`` 认领；
  scope 依据 Referer 的工作台前缀判定，嵌套文档（插件 studio 等根路径页面）
  的后续子资源按代理内短期记忆继续归属最近认领它的 scope；
- 根导航由代理在服务端完成 DSH 的 token→Cookie 换取，token 既不出现在浏览器
  地址栏，也不会因 runtime 重启后的旧 Cookie 而卡死在 401；换取请求不带任何
  浏览器 Cookie（旧会话会让真实 DSH 只回 303 而不下发新 Cookie，形成无限
  重定向），其余发往 DSH 的 Cookie 也收敛为 DSH 自己的（``dsh-`` 前缀）。
  DSH 的启动 token 会随 Connection 重载轮换并重印横幅，换取失败时重扫日志
  取最新 token 重试一次；仍失败则不带 token 直接代理原请求（既有会话有效
  则 200，否则如实 401），绝不把带 token 查询的 303 回放给浏览器；
- 代理命中即刷新 runtime ``last_access_at``，供空闲回收使用。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from contextlib import suppress
from urllib.parse import urlsplit, urlunsplit

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_bridge.api.dashboard_proxy import (
    HOP_BY_HOP_HEADERS,
    RESPONSE_HEADERS_TO_DROP,
    _forward_headers,
    _proxy_stream_response,
)
from agent_bridge.core.domain import AgentBridgeError, BackendUnavailable
from agent_bridge.server_runtime.server_process import WS_MAX_MESSAGE_BYTES
from agent_bridge.agent_workspace.adapters import ADAPTERS
from agent_bridge.agent_workspace.adapters.dshbot import (
    DSHBOT_PERSONAL_PROXY_PREFIX,
    DSHBOT_SHARED_PROXY_PREFIX,
)
from agent_bridge.agent_workspace.adapters.kettu import (
    KETTU_PERSONAL_PROXY_PREFIX,
    KETTU_SHARED_PROXY_PREFIX,
)
from agent_bridge.agent_workspace.adapters.orca import (
    ORCA_PERSONAL_PROXY_PREFIX,
    ORCA_SHARED_PROXY_PREFIX,
)
from agent_bridge.agent_workspace.adapters.pi import (
    PI_PERSONAL_PROXY_PREFIX as PI_PROXY_PREFIX,
    PI_SHARED_PROXY_PREFIX as PI_PROXY_SHARED_PREFIX,
    PI_SESSION_COOKIE,
    exchange_session_cookie,
)
from agent_bridge.agent_workspace.cookies import dsh_session_cookie_name
from agent_bridge.agent_workspace.completion_sources import HTTP_SOURCES, WEBSOCKET_SOURCES
from agent_bridge.agent_workspace.completions import CompletionInbox
from agent_bridge.agent_workspace.web_mode import (
    WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
    is_isolated_client_user_agent,
)
from agent_bridge.agent_workspace.scopes import (
    WORKSPACE_AGENT_DSH,
    WORKSPACE_AGENT_DSHBOT,
    WORKSPACE_AGENT_KETTU,
    WORKSPACE_AGENT_ORCA,
    WORKSPACE_AGENT_PI,
)
from agent_bridge.dsh.workspace import (
    WORKSPACE_PROXY_PREFIX,
    WORKSPACE_PROXY_SHARED_PREFIX,
    WORKSPACE_SCOPE_PERSONAL,
    WORKSPACE_SCOPE_SHARED,
)

logger = logging.getLogger(__name__)

# ensure_running 最长等待：启动探测窗口（60s）加回收余量，并覆盖首次初始化
# 时先于 web 进程同步执行的插件安装（冷缓存下载较慢，超时后重试可续装）。
ENSURE_TIMEOUT_SECONDS = 240.0
_WS_CLOSE_TIMEOUT_SECONDS = 5.0
# 上游 WebSocket 单条消息上限。websockets 客户端默认只有 1 MiB，DSH 的
# ``/api/remote.mux`` 会推送更大的帧（文件内容、大段输出），超限即以 1009 断开。
# 浏览器侧由 uvicorn ``--ws-max-size`` 控制，两处共用 WS_MAX_MESSAGE_BYTES（64 MiB）。
_EXCHANGE_TIMEOUT_SECONDS = 30.0

# Agent Bridge 自身占用的根路径前缀。工作台的逃逸路由（见 workspace_escape_path）
# 必须让开这些前缀，避免抢走平台自己的接口与静态资源。
RESERVED_PATH_PREFIXES = (
    "/api/v1",
    "/agent-bridge",
    "/agent-workspace",
    "/agent-workspace-shared",
    "/agent-workspace-pi",
    "/agent-workspace-pi-shared",
    "/agent-workspace-dshbot",
    "/agent-workspace-dshbot-shared",
    "/agent-browser",
    "/agent-client",
    "/agent-workspace-orca",
    "/agent-workspace-orca-shared",
    "/agent-workspace-kettu",
    "/agent-workspace-kettu-shared",
    "/static/capabilities",
    "/dashboard",
    "/memory-dashboard",
    "/health",
)

# 每个 Agent 的两个前缀（个人 / 共享）。
PROXY_PREFIXES_BY_AGENT = {
    WORKSPACE_AGENT_DSH: {
        "personal": WORKSPACE_PROXY_PREFIX,
        "shared": WORKSPACE_PROXY_SHARED_PREFIX,
    },
    WORKSPACE_AGENT_PI: {
        "personal": PI_PROXY_PREFIX,
        "shared": PI_PROXY_SHARED_PREFIX,
    },
    WORKSPACE_AGENT_DSHBOT: {
        "personal": DSHBOT_PERSONAL_PROXY_PREFIX,
        "shared": DSHBOT_SHARED_PROXY_PREFIX,
    },
    WORKSPACE_AGENT_ORCA: {
        "personal": ORCA_PERSONAL_PROXY_PREFIX,
        "shared": ORCA_SHARED_PROXY_PREFIX,
    },
    WORKSPACE_AGENT_KETTU: {
        "personal": KETTU_PERSONAL_PROXY_PREFIX,
        "shared": KETTU_SHARED_PROXY_PREFIX,
    },
}

# 代理前缀 → (agent, scope)：个人与小组共享工作台各自独立路由目标。
PROXY_PREFIX_ROUTES = {
    WORKSPACE_PROXY_PREFIX: (WORKSPACE_AGENT_DSH, WORKSPACE_SCOPE_PERSONAL),
    WORKSPACE_PROXY_SHARED_PREFIX: (WORKSPACE_AGENT_DSH, WORKSPACE_SCOPE_SHARED),
    PI_PROXY_PREFIX: (WORKSPACE_AGENT_PI, WORKSPACE_SCOPE_PERSONAL),
    PI_PROXY_SHARED_PREFIX: (WORKSPACE_AGENT_PI, WORKSPACE_SCOPE_SHARED),
    DSHBOT_PERSONAL_PROXY_PREFIX: (WORKSPACE_AGENT_DSHBOT, WORKSPACE_SCOPE_PERSONAL),
    DSHBOT_SHARED_PROXY_PREFIX: (WORKSPACE_AGENT_DSHBOT, WORKSPACE_SCOPE_SHARED),
    ORCA_PERSONAL_PROXY_PREFIX: (WORKSPACE_AGENT_ORCA, WORKSPACE_SCOPE_PERSONAL),
    ORCA_SHARED_PROXY_PREFIX: (WORKSPACE_AGENT_ORCA, WORKSPACE_SCOPE_SHARED),
    KETTU_PERSONAL_PROXY_PREFIX: (WORKSPACE_AGENT_KETTU, WORKSPACE_SCOPE_PERSONAL),
    KETTU_SHARED_PROXY_PREFIX: (WORKSPACE_AGENT_KETTU, WORKSPACE_SCOPE_SHARED),
}

# 前缀按长度降序匹配：``/agent-workspace-pi-shared`` 必须先于
# ``/agent-workspace-pi`` 命中，否则共享入口会被个人前缀抢先；dshbot 同理。
_MATCHED_PREFIXES = sorted(PROXY_PREFIX_ROUTES, key=len, reverse=True)

# 隔离客户端分区路由头：Kettu 前端以根路径（/、/pair、/assets、/channel、
# /frame、/sandbox/plugin）请求，同一源站下由 Electron 分区注入该头确定性分流
# 到对应 Kettu 个人/共享实例。头仅用于路由分流，绝不授予权限，转发上游前剥离。
WORKSPACE_ROUTE_HEADER = "x-agentbridge-workspace-route"
WORKSPACE_ROUTE_HEADER_VALUES = {
    "kettu:personal": (WORKSPACE_AGENT_KETTU, WORKSPACE_SCOPE_PERSONAL),
    "kettu:shared": (WORKSPACE_AGENT_KETTU, WORKSPACE_SCOPE_SHARED),
}


def _workspace_route_header(scope: Scope) -> tuple[str, str] | None:
    value = (_header_value(scope, WORKSPACE_ROUTE_HEADER) or "").strip().lower()
    return WORKSPACE_ROUTE_HEADER_VALUES.get(value)


def _request_host(scope: Scope) -> str:
    """浏览器请求 Host（用于 /frame/ CSP 回改写与同源判断）。"""
    host = _header_value(scope, "host")
    if host:
        return host
    server = scope.get("server") or ("", 0)
    hostname = str(server[0] or "")
    port = int(server[1] or 0)
    if hostname and port:
        return f"{hostname}:{port}"
    return hostname


def _resolve_runtime_service(service, agent: str):
    """按 agent 取工作台 runtime 服务。

    优先使用装配根的 ``workspace_runtime``（按注册表分发）；缺少该入口时回落到
    历史的 ``service.dsh``，保持既有装配与测试替身可用。
    """
    resolver = getattr(service, "workspace_runtime", None)
    if callable(resolver):
        return resolver(agent)
    if agent == WORKSPACE_AGENT_DSH:
        return service.dsh
    raise BackendUnavailable("该 Agent 的工作台服务尚未注册")


def _scope_prefix(workspace_scope: str, agent: str = WORKSPACE_AGENT_DSH) -> str:
    """(agent, scope) 对应的代理前缀。"""
    key = "shared" if workspace_scope == WORKSPACE_SCOPE_SHARED else "personal"
    return PROXY_PREFIXES_BY_AGENT[agent][key]


def match_workspace_path(path: str, prefix: str = WORKSPACE_PROXY_PREFIX) -> str | None:
    """匹配指定前缀，返回去前缀后的上游路径。"""
    if path == prefix:
        return "/"
    with_slash = prefix + "/"
    if path.startswith(with_slash):
        suffix = path[len(with_slash):]
        return f"/{suffix}"
    return None


def match_workspace_route(path: str) -> tuple[str, str, str] | None:
    """匹配任一工作台前缀，返回 ``(agent, scope, 上游路径)``。

    个人与小组共享、DSH / Pi / DSH Bots 是同一浏览器中可同时打开的入口，前缀即代理判定
    (agent, scope) 的唯一依据。共享前缀必须先于个人前缀匹配。
    """
    for prefix in _MATCHED_PREFIXES:
        agent, workspace_scope = PROXY_PREFIX_ROUTES[prefix]
        upstream_path = match_workspace_path(path, prefix)
        if upstream_path is not None:
            return agent, workspace_scope, upstream_path
    return None


def is_reserved_path(path: str) -> bool:
    """路径是否属于 Agent Bridge 自身的接口或静态资源。"""
    return any(
        path == reserved or path.startswith(reserved + "/")
        for reserved in RESERVED_PATH_PREFIXES
    )


def workspace_escape_path(scope: Scope) -> str | None:
    """非前缀路径中实际属于工作台的请求路径；不属于则返回 None。

    DSH 前端期望独占源站根路径，所有资源、插件模块和 ``/api/**`` 都用根绝对
    路径请求，因此需要在前缀之外认领它们：

    - HTTP：这些请求由工作台页面发起，携带 ``Referer: …/agent-workspace/…``；
      工作台内的嵌套文档（插件 studio 等页面本身也服务在根路径下，如
      ``/ipollowork-design/studio/``）的子资源与接口请求，Referer 已不在
      ``/agent-workspace/`` 下——同 authority 且指向非保留路径的 Referer
      同样认领（外部站点因 authority 不同被排除）；
    - WebSocket：浏览器不发送 Referer（DSH 的 ``/api/remote.mux`` 只有同源
      ``Origin``），而 Agent Bridge 自身没有 WS 端点，因此同源 WS 归工作台。

    其余路径（含 ``/api/v1/**`` 等保留前缀）一律不进代理。
    """
    path = str(scope.get("path", ""))
    if not path.startswith("/") or is_reserved_path(path):
        return None
    if scope.get("type") == "websocket":
        return path if _is_same_origin_websocket(scope) else None
    if scope.get("type") != "http":
        return None
    referer = _header_value(scope, "referer")
    if referer is None:
        return None
    parsed = urlsplit(referer)
    referer_path = parsed.path
    if _is_workspace_referer_path(referer_path):
        return path
    if _same_authority_referer(scope, parsed.netloc) and not is_reserved_path(referer_path or "/"):
        return path
    return None


def _is_workspace_referer_path(referer_path: str) -> bool:
    """Referer 是否指向任一工作台前缀（任一 Agent 的个人/共享页面）。"""
    return any(
        referer_path == prefix or referer_path.startswith(prefix + "/")
        for prefix in PROXY_PREFIX_ROUTES
    )


def workspace_route_for_referer(referer_path: str) -> tuple[str, str] | None:
    """按 Referer 前缀判定 ``(agent, scope)``；不属于工作台返回 None。"""
    for prefix in _MATCHED_PREFIXES:
        if referer_path == prefix or referer_path.startswith(prefix + "/"):
            return PROXY_PREFIX_ROUTES[prefix]
    return None


def _same_authority_referer(scope: Scope, netloc: str) -> bool:
    """Referer 与请求 Host 是否同 authority（防外部站点 Referer 触发转发）。"""
    if not netloc:
        return False
    host = _header_value(scope, "host")
    if not host:
        return False
    return netloc.lower() == host.lower()


def _header_value(scope: Scope, name: str) -> str | None:
    wanted = name.encode("latin-1")
    for raw_name, raw_value in scope.get("headers", []):
        if bytes(raw_name).lower() == wanted:
            return bytes(raw_value).decode("latin-1")
    return None


def _origin_override(scope: Scope, target: str) -> dict[str, str]:
    """把浏览器 Origin 改写为上游 origin（无 Origin 时不注入）。

    DSH 的 ``/api/**`` 浏览器信任栅栏要求 Host 为回环地址且 Origin 与之匹配，
    透传 Agent Bridge 的 Origin 会被拒绝（403）。
    """
    if _header_value(scope, "origin") is None:
        return {}
    parts = urlsplit(target)
    return {"origin": f"{parts.scheme}://{parts.netloc}"}


def _browser_marker_override(scope: Scope) -> dict[str, str]:
    """为缺少浏览器信号的请求补 ``Sec-Fetch-Site: same-origin``。

    部分 DSH 插件（如 task-board）的控制面路由要求请求携带浏览器信号标记：
    ``Sec-Fetch-Site: same-origin`` 或任意 ``Origin``。真实浏览器的同源请求
    本就带其一；但 Safari/WebKit 不发 Fetch Metadata、重放工具也不会带，请求
    会被插件栅栏以 403 拒绝。代理是这些请求的已认证入口（业务身份与 runtime
    目标都由平台校验），因此在两种信号都缺席时补齐同源标记；浏览器已带值的
    请求原样透传（含显式的 ``cross-site``，绝不改写成同源）。
    """
    if _header_value(scope, "sec-fetch-site") is not None:
        return {}
    if _header_value(scope, "origin") is not None:
        return {}
    return {"sec-fetch-site": "same-origin"}


def _request_overrides(scope: Scope, target: str, adapter) -> dict[str, str | None]:
    """通用请求头覆盖：Origin 改写 + 浏览器信号补齐 + Cookie 收敛到后端范围。

    Cookie 过滤由 adapter 决定（DSH 保留 ``dsh-*``、Pi 保留 ``pi_*``），平台
    会话与统计 Cookie 一律不透传。
    """
    authority = urlsplit(target).netloc
    return {
        **_origin_override(scope, target),
        **_browser_marker_override(scope),
        # 路由头仅用于代理分流，绝不透传给上游。
        WORKSPACE_ROUTE_HEADER: None,
        "cookie": adapter.filter_request_cookies(
            _header_value(scope, "cookie"), authority=authority
        ),
    }


def _forward_headers_for_exchange(scope: Scope, target: str) -> dict[str, str]:  # noqa: D401
    """构造 token→Cookie 交换请求头：不带任何浏览器 Cookie。

    交换必须从干净会话开始：真实 DSH 在命中旧会话 Cookie 时可能只回 303 而
    不重新下发 Set-Cookie，代理因此检测不到新 Cookie、把 303 原样转回浏览器，
    形成根导航的无限重定向。平台会话、统计等无关 Cookie 同样不进上游。
    """
    headers = _forward_headers(scope.get("headers", []), urlsplit(target).netloc)
    headers.pop("cookie", None)
    headers.update(_origin_override(scope, target))
    return headers


def _is_same_origin_websocket(scope: Scope) -> bool:
    """WS 握手是否来自本站页面（Origin 与请求 Host 同 authority）。"""
    origin = _header_value(scope, "origin")
    if origin is None:
        return False
    origin_parts = urlsplit(origin)
    host = _header_value(scope, "host") or str(scope.get("server", ("", 0))[0])
    if not origin_parts.netloc:
        return False
    return origin_parts.netloc == host


def rewrite_workspace_location(location: str, *, target: str, prefix: str = WORKSPACE_PROXY_PREFIX) -> str:
    """把上游 Location 重写回 Workspace 前缀，浏览器不感知 DSH 端口。"""
    parts = urlsplit(location)
    target_parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        if parts.scheme not in {"http", "https"} or parts.netloc != target_parts.netloc:
            return location
    path = parts.path or "/"
    if path.startswith(f"{prefix}/") or path == prefix:
        rewritten_path = path
    elif path.startswith("/"):
        rewritten_path = f"{prefix}{path}"
    else:
        rewritten_path = f"{prefix}/{path}"
    return urlunsplit(("", "", rewritten_path, parts.query, parts.fragment))


def _workspace_response_headers(
    headers: httpx.Headers,
    *,
    target: str,
    prefix: str = WORKSPACE_PROXY_PREFIX,
    request_host: str = "",
    rewrite_frame_csp: bool = False,
) -> list[tuple[bytes, bytes]]:
    upstream_netloc = urlsplit(target).netloc
    rewritten: list[tuple[bytes, bytes]] = []
    for name, value in headers.multi_items():
        lower = name.lower().encode("latin-1")
        if lower in RESPONSE_HEADERS_TO_DROP:
            continue
        if name.lower() == "location":
            value = rewrite_workspace_location(value, target=target, prefix=prefix)
        if (
            rewrite_frame_csp
            and request_host
            and name.lower() == "content-security-policy"
        ):
            # Kettu /frame/ 沙箱 CSP 写死回环上游 netloc；坐落到平台 Host 才能
            # 在反代下正常加载预览脚本，其余安全头（含 X-Frame-Options: DENY）保留。
            value = value.replace(
                f"{upstream_netloc}/frame/", f"{request_host}/frame/"
            )
        rewritten.append((name.encode("latin-1"), value.encode("latin-1")))
    return rewritten


def _session_cookie_pair(headers: httpx.Headers, authority: str) -> str | None:
    """从 DSH 响应中取出 ``dsh-auth-*`` 会话 Cookie 的 ``name=value``。"""
    name = dsh_session_cookie_name(authority)
    for raw in headers.get_list("set-cookie"):
        pair = raw.split(";", 1)[0].strip()
        if pair.partition("=")[0].strip() == name and "=" in pair:
            return pair
    return None


def _session_cookie_headers(headers: httpx.Headers, authority: str) -> list[tuple[bytes, bytes]]:
    """原样转发 DSH 写入的会话 Cookie（保留 Path=/ 等属性）。

    工作台请求可能落在 ``/api/**`` 等前缀之外的路径上，Cookie 必须覆盖整站才能
    被浏览器回传；该 Cookie 为 HttpOnly + SameSite=Strict，只经本代理送往 DSH。
    """
    name = dsh_session_cookie_name(authority)
    forwarded: list[tuple[bytes, bytes]] = []
    for raw in headers.get_list("set-cookie"):
        if raw.split(";", 1)[0].partition("=")[0].strip() == name:
            forwarded.append((b"set-cookie", raw.encode("latin-1")))
    return forwarded


def _merge_session_cookie(cookie_header: str | None, *, authority: str, pair: str) -> str:
    """用刚换取的会话 Cookie 替换同名旧值，保留其他 Cookie。"""
    name = dsh_session_cookie_name(authority)
    kept = [
        segment.strip()
        for segment in (cookie_header or "").split(";")
        if segment.strip() and segment.split("=", 1)[0].strip() != name
    ]
    kept.append(pair)
    return "; ".join(kept)


def _dsh_request_cookies(cookie_header: str | None, *, authority: str) -> str | None:
    """收敛发往 DSH 的 Cookie：只保留 DSH 自己需要的部分。

    浏览器会把 Agent Bridge 域下的全部 Cookie 送来（``agent_bridge_admin``、
    PostHog 等），它们与 DSH 无关，不透传给上游。保留的范围：

    - 当前 authority 的 ``dsh-auth-<hash>`` 会话 Cookie——其他端口的旧会话
      Cookie 名称不同，对本目标永远无效；
    - 其余 ``dsh-`` 前缀的应用 Cookie。

    返回 ``None`` 表示没有可转发内容，调用方应删除 Cookie 头而非发送空值。
    """
    session = dsh_session_cookie_name(authority)
    kept: list[str] = []
    for segment in (cookie_header or "").split(";"):
        segment = segment.strip()
        if not segment:
            continue
        cookie_name = segment.partition("=")[0].strip()
        if not cookie_name.startswith("dsh-"):
            continue
        if cookie_name.startswith("dsh-auth-") and cookie_name != session:
            continue
        kept.append(segment)
    return "; ".join(kept) if kept else None


def is_blocked_asset(adapter, path: str) -> bool:
    """路径是否命中该 adapter 声明的必须拦截的上游资源。"""
    blocked = adapter.blocked_paths()
    if not blocked:
        return False
    bare = path.split("?", 1)[0]
    return bare in blocked


def _redirect_target(location: str, *, target: str) -> tuple[str, str]:
    """把上游 Location 解析成上游路径与查询串；外部地址退化为根路径。"""
    parts = urlsplit(location)
    if parts.scheme or parts.netloc:
        if parts.scheme not in {"http", "https"} or parts.netloc != urlsplit(target).netloc:
            return "/", ""
    return parts.path or "/", parts.query


# 上游握手由 websockets client 自行生成；下游的握手/协商头必须剥离，
# 避免重复的 Sec-WebSocket-Key 等导致上游 400。Cookie 需要透传给 DSH。
_WS_HANDSHAKE_HEADERS = {
    b"host",
    b"origin",
    b"sec-websocket-key",
    b"sec-websocket-version",
    b"sec-websocket-protocol",
    b"sec-websocket-extensions",
    b"sec-websocket-accept",
}


def _forward_ws_headers(scope: Scope, target: str, adapter) -> list[tuple[str, str]]:
    """构造上游 WS 握手头：Host/Origin 指向目标，剥离握手与 hop-by-hop 头。

    Cookie 收敛由 adapter 决定（DSH/DSHBOT 保留 ``dsh-*``、Pi 保留 ``pi_*``）：
    会话 Cookie 必须透传给上游，但平台会话、统计等无关 Cookie 不进上游。
    """
    target_parts = urlsplit(target)
    target_origin = f"{target_parts.scheme}://{target_parts.netloc}"
    forwarded: list[tuple[str, str]] = [("host", target_parts.netloc)]
    for name, value in scope.get("headers", []):
        lower = bytes(name).lower()
        if lower in HOP_BY_HOP_HEADERS or lower in _WS_HANDSHAKE_HEADERS:
            continue
        if lower == WORKSPACE_ROUTE_HEADER.encode("latin-1"):
            continue
        if lower == b"cookie":
            cookies = adapter.filter_request_cookies(
                bytes(value).decode("latin-1"), authority=target_parts.netloc
            )
            if cookies is None:
                continue
            forwarded.append(("cookie", cookies))
            continue
        forwarded.append((bytes(name).decode("latin-1"), bytes(value).decode("latin-1")))
    forwarded.append(("origin", target_origin))
    return forwarded


class AgentWorkspaceProxyMiddleware:
    # 前缀外认领路径 → scope 的短期记忆，按 ``(user_id, path)`` 隔离：不同
    # 浏览器用户的认领互不可见，避免一个用户的 shared 工作台认领 ``/studio/``
    # 后把另一个用户的同路径请求带偏。嵌套文档（插件 studio 等根路径页面）
    # 的后续子资源 Referer 不再带工作台前缀，按“该用户最近一次认领该路径的
    # scope”继续归属；TTL 过期或被同用户另一 scope 重新认领时自然更新。
    # 同一用户同时打开 personal/shared 且出现同名嵌套页面的多 tab 场景仍为
    # 已知限制（记忆按用户内最近认领为准）。
    _CLAIM_TTL_SECONDS = 6 * 60 * 60
    _CLAIM_MAX_ENTRIES = 4096

    def __init__(self, app: ASGIApp, *, service, identity_resolver, completions: CompletionInbox | None = None) -> None:
        self.app = app
        self.service = service
        self.identity_resolver = identity_resolver
        self.completions = completions
        self._claimed_scopes: dict[tuple[str, str], tuple[tuple[str, str], float]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        client_ok = is_isolated_client_user_agent(_header_value(scope, "user-agent"))
        route = match_workspace_route(path)
        header_route = None
        if route is None and client_ok and not is_reserved_path(path):
            # 确定性分区路由头：仅隔离客户端 UA 且非保留路径时生效；不改写
            # 已命中工作台前缀的请求，避免跨 Agent 前缀被头带偏。
            header_route = _workspace_route_header(scope)
        if route is not None:
            agent, workspace_scope, upstream_path = route
        elif header_route is not None:
            agent, workspace_scope = header_route
            upstream_path = path
        else:
            escaped = self._resolve_escape_route(scope, self._current_user_id(scope))
            if escaped is None:
                await self.app(scope, receive, send)
                return
            agent, workspace_scope, upstream_path = escaped
        prefix = _scope_prefix(workspace_scope, agent)

        # 统一 UA 守门：所有工作台前缀与逃逸请求（HTTP/WebSocket）只允许专用隔离客户端访问。
        if not client_ok:
            if scope["type"] == "websocket":
                logger.warning(
                    "拒绝非隔离客户端工作台 WebSocket path=%s", path
                )
                connect_message = await receive()
                if connect_message.get("type") == "websocket.connect":
                    await send(
                        {
                            "type": "websocket.close",
                            "code": 1008,
                            "reason": "Web 工作台仅支持专用隔离客户端",
                        }
                    )
                return
            await _send_client_required_html(send)
            return

        merge = getattr(self.service, "dsh_workspace_merge", None)
        if merge is not None and agent == WORKSPACE_AGENT_DSHBOT and workspace_scope == WORKSPACE_SCOPE_PERSONAL:
            user_id = self._current_user_id(scope)
            if user_id and merge.resolve(agent, user_id, workspace_scope).adapter.slug == WORKSPACE_AGENT_DSH:
                if scope["type"] == "websocket":
                    if (await receive()).get("type") == "websocket.connect":
                        await send({"type": "websocket.close", "code": 1008})
                    return
                if scope["type"] == "http" and route is not None:
                    from starlette.responses import RedirectResponse

                    query = scope.get("query_string", b"").decode("latin-1")
                    target_path = _scope_prefix(workspace_scope, WORKSPACE_AGENT_DSH) + upstream_path
                    await RedirectResponse(target_path + ("?" + query if query else ""), status_code=307)(
                        scope, receive, send,
                    )
                    return
                agent = WORKSPACE_AGENT_DSH
                prefix = _scope_prefix(workspace_scope, agent)

        # 由 adapter 声明必须硬拦的上游资源（例如以 scope "/" 注册、会接管
        # 整个源站的 service worker）。代理只执行拦截，不含后端知识。
        adapter = self._adapter_for(agent)
        if is_blocked_asset(adapter, path):
            logger.warning(
                "已拦截 %s 的越界资源请求 path=%s",
                adapter.display_name,
                path,
            )
            await _send_plain(send, 404, b"Not Found")
            return

        if scope["type"] == "websocket":
            await self._proxy_websocket(
                scope, receive, send, upstream_path, workspace_scope, agent
            )
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from fastapi import Request

        try:
            identity = self.identity_resolver.resolve(Request(scope))
            user_id = identity.user_id
            target = await self._resolve_target(user_id, workspace_scope, agent)
        except AgentBridgeError as exc:
            await _send_plain(send, exc.status_code, exc.message.encode("utf-8"))
            return
        if target is None:
            await _send_plain(
                send, 404, "当前用户没有运行中的 Agent 工作台".encode("utf-8")
            )
            return
        request_host = _request_host(scope)
        rewrite_frame_csp = (
            agent == WORKSPACE_AGENT_KETTU and upstream_path.startswith("/frame/")
        )

        # Kettu 同源一次性配对接口：由引导页调用，返回载荷后驻留配对进程。
        if agent == WORKSPACE_AGENT_KETTU and upstream_path == "/_ab/pair":
            await self._handle_kettu_pair(
                send,
                scope,
                user_id=user_id,
                workspace_scope=workspace_scope,
            )
            return

        # 可选的后端根导航引导页：需要浏览器端持有一次性配对数据并改写
        # WebSocket endpoint 的后端（Orca / Kettu）由 adapter 返回引导 HTML；
        # 其他后端不实现该钩子，按原流程转发。
        if upstream_path == "/" and str(scope.get("method", "GET")) == "GET":
            bootstrap = getattr(adapter, "browser_bootstrap_html", None)
            if callable(bootstrap):
                try:
                    html = await asyncio.to_thread(
                        bootstrap,
                        self.service,
                        user_id=user_id,
                        workspace_scope=workspace_scope,
                        prefix=prefix,
                    )
                except Exception:
                    logger.warning(
                        "%s 工作台引导页生成失败 user=%s scope=%s",
                        adapter.display_name,
                        user_id,
                        workspace_scope,
                        exc_info=True,
                    )
                    html = None
                if html is not None:
                    await _send_html(send, html)
                    return
                logger.warning(
                    "%s 工作台引导页不可用（未获取到配对入口），回落到上游页面 user=%s scope=%s",
                    adapter.display_name,
                    user_id,
                    workspace_scope,
                )

        if adapter.needs_proxy_auth():
            # 需要代理鉴权的后端（Pi）：由 adapter 用后端自己的凭据来源换取
            # 上游 Cookie，浏览器不接触密码/token；Cookie 过滤也交给 adapter，
            # 换取失败时回落到浏览器自带且已按后端范围收敛的 Cookie。
            authority = urlsplit(target).netloc
            browser_cookie = adapter.filter_request_cookies(
                _header_value(scope, "cookie"), authority=authority
            )
            cookie = await adapter.resolve_upstream_auth(
                self.service,
                user_id=user_id,
                target=target,
                workspace_scope=workspace_scope,
                browser_cookie=browser_cookie,
            )
            upstream_cookie = cookie or browser_cookie
            observer = None
            source = HTTP_SOURCES.get(agent)
            if (self.completions is not None and source and upstream_cookie
                    and workspace_scope == WORKSPACE_SCOPE_PERSONAL and scope.get("method") == "GET"):
                matcher, factory = source
                match = matcher.fullmatch(upstream_path)
                publish = self._completion_publisher(identity, agent, target) if match else None
                if match and publish:
                    observer = factory(
                        match[1], target, upstream_cookie, publish,
                    ).feed
            await _proxy_stream_response(
                scope,
                receive,
                send,
                upstream_path=upstream_path,
                target=target,
                location_prefix=prefix,
                location_key="",
                error_label=f"{adapter.display_name} workspace proxy failed",
                response_header_builder=lambda headers: _workspace_response_headers(
                    headers,
                    target=target,
                    prefix=prefix,
                    request_host=request_host,
                    rewrite_frame_csp=rewrite_frame_csp,
                ),
                request_header_overrides={
                    **_request_overrides(scope, target, adapter),
                    "cookie": upstream_cookie,
                    **({"accept-encoding": "identity"} if observer else {}),
                },
                sse_observer=observer,
            )
            return

        auth = self._workspace_auth(
            user_id, upstream_path, scope, workspace_scope, agent
        )
        if auth is not None:
            auth_path, auth_query = auth
            await self._proxy_root_navigation(
                scope,
                receive,
                send,
                user_id=user_id,
                target=target,
                upstream_path=auth_path,
                auth_query=auth_query,
                prefix=prefix,
                workspace_scope=workspace_scope,
                agent=agent,
            )
            return

        await _proxy_stream_response(
            scope,
            receive,
            send,
            upstream_path=upstream_path,
            target=target,
            location_prefix=prefix,
            location_key="",
            error_label=f"{adapter.display_name} workspace proxy failed",
            response_header_builder=lambda headers: _workspace_response_headers(
                headers,
                target=target,
                prefix=prefix,
                request_host=request_host,
                rewrite_frame_csp=rewrite_frame_csp,
            ),
            request_header_overrides=_request_overrides(scope, target, adapter),
        )

    async def _handle_kettu_pair(
        self,
        send: Send,
        scope: Scope,
        *,
        user_id: str,
        workspace_scope: str,
    ) -> None:
        """处理 Kettu 引导页的一次性配对请求；payload 只返回一次且不写日志。"""
        if str(scope.get("method", "GET")).upper() != "POST":
            await _send_json(
                send,
                405,
                {"detail": "Kettu 配对接口仅支持 POST"},
                headers=[(b"allow", b"POST")],
            )
            return
        origin = _header_value(scope, "origin")
        host = _header_value(scope, "host") or ""
        if origin is not None:
            parsed = urlsplit(origin)
            if not host or parsed.netloc.lower() != host.lower():
                await _send_json(send, 403, {"detail": "拒绝跨站 Kettu 配对请求"})
                return
        if (_header_value(scope, "sec-fetch-site") or "").strip().lower() == "cross-site":
            await _send_json(send, 403, {"detail": "拒绝跨站 Kettu 配对请求"})
            return
        runtime = _resolve_runtime_service(self.service, WORKSPACE_AGENT_KETTU)
        pair = getattr(runtime, "pair_payload", None)
        if not callable(pair):
            await _send_json(send, 503, {"detail": "Kettu 工作台暂不可用"})
            return
        try:
            payload = await asyncio.to_thread(
                pair, user_id, scope=workspace_scope
            )
        except AgentBridgeError as exc:
            await _send_json(send, exc.status_code, {"detail": exc.message})
            return
        except Exception:
            logger.warning(
                "Kettu 一次性配对失败 user=%s scope=%s", user_id, workspace_scope, exc_info=True
            )
            await _send_json(send, 502, {"detail": "Kettu 配对失败，请稍后重试"})
            return
        await _send_json(send, 200, {"payload": payload})

    def _adapter_for(self, agent: str):
        """取该 agent 的 adapter（用于取后端特定钩子）。

        旧替身/历史装配可能没有 ``adapter`` 属性，此时回落到按 agent 构造的
        默认 adapter，保证 Cookie 过滤等钩子始终可用。
        """
        runtime = _resolve_runtime_service(self.service, agent)
        adapter = getattr(runtime, "adapter", None)
        if adapter is not None:
            return adapter
        adapter_cls = ADAPTERS.get(agent)
        if adapter_cls is None:
            raise BackendUnavailable(f"未知的工作台 Agent：{agent}")
        return adapter_cls(configs=getattr(self.service, "dsh_configs", None), mcp_url="")

    def _completion_publisher(self, identity, agent: str, target: str):
        inbox = self.completions
        if inbox is None or getattr(identity, "source", None) != "web_sso":
            return None
        try:
            runtime = _resolve_runtime_service(self.service, agent)
            active = runtime.authorize_personal_runtime_target(identity.user_id, target)
        except AgentBridgeError:
            return None
        if active is None:
            return None
        generation, _ = active
        return lambda result: inbox.publish(identity.user_id, agent, target, generation, result)

    def _current_user_id(self, scope: Scope) -> str:
        """解析当前业务用户（认领隔离维度）；解析失败返回空串，仅影响记忆键。"""
        from starlette.requests import HTTPConnection

        try:
            return str(self.identity_resolver.resolve(HTTPConnection(scope)).user_id or "")
        except Exception:
            return ""

    def _resolve_escape_route(
        self, scope: Scope, user_id: str = ""
    ) -> tuple[str, str, str] | None:
        """前缀外请求的归属解析：返回 ``(agent, scope, 上游路径)``。

        HTTP 按 Referer 认领：Referer 指向任一工作台前缀时，(agent, scope) 即
        该前缀；嵌套文档等非前缀 Referer 先查该用户的短期记忆（该用户最近把哪
        条路径认领给了哪个 agent/scope），再走同 authority 非保留路径兜底（默认
        DSH 个人）。WebSocket 无 Referer，按同源 Origin 认领，默认 DSH 个人范围。
        """
        upstream_path = workspace_escape_path(scope)
        if upstream_path is None:
            return None
        referer = _header_value(scope, "referer")
        if referer is not None:
            parsed = urlsplit(referer)
            referer_path = parsed.path
            route = workspace_route_for_referer(referer_path)
            if route is not None:
                agent, workspace_scope = route
                # 记录当前请求路径：嵌套页面的子资源将以它为 Referer。
                self._remember_claim(user_id, upstream_path, route)
                return agent, workspace_scope, upstream_path
            remembered = self._claimed_route_for(user_id, referer_path)
            if remembered is not None:
                self._remember_claim(user_id, upstream_path, remembered)
                return remembered[0], remembered[1], upstream_path
        # 兜底保持 DSH 既有语义：归到 (dsh, personal)。DSH 插件的嵌套文档（如
        # ``/ipollowork-design/studio/``）在认领记忆过期或服务重启后只能靠它继续
        # 工作。Pi 不依赖这条兜底——pi-web 0.22.2 实测不会 pushState 到无前缀
        # 路径，其请求总能经前缀 Referer 或认领记忆归属；若将来实测发现会，应为
        # Pi 单独设计归属规则，而不是改动 DSH 的兜底。
        default = (WORKSPACE_AGENT_DSH, WORKSPACE_SCOPE_PERSONAL)
        self._remember_claim(user_id, upstream_path, default)
        return default[0], default[1], upstream_path

    def _remember_claim(
        self, user_id: str, path: str, route: tuple[str, str]
    ) -> None:
        """记录（或刷新）某用户路径被某 scope 的页面认领；带 TTL 与容量上限。"""
        if not path or path == "/":
            return
        now = time.monotonic()
        if len(self._claimed_scopes) >= self._CLAIM_MAX_ENTRIES:
            self._claimed_scopes = {
                key: (value, seen)
                for key, (value, seen) in self._claimed_scopes.items()
                if now - seen < self._CLAIM_TTL_SECONDS
            }
        if len(self._claimed_scopes) >= self._CLAIM_MAX_ENTRIES:
            oldest = min(self._claimed_scopes.items(), key=lambda item: item[1][1])[0]
            self._claimed_scopes.pop(oldest, None)
        self._claimed_scopes[(user_id, path)] = (route, now)

    def _claimed_route_for(self, user_id: str, path: str) -> tuple[str, str] | None:
        remembered = self._claimed_scopes.get((user_id, path))
        if remembered is None:
            return None
        route, seen = remembered
        if time.monotonic() - seen >= self._CLAIM_TTL_SECONDS:
            self._claimed_scopes.pop((user_id, path), None)
            return None
        return route

    def _workspace_auth(
        self,
        user_id: str,
        upstream_path: str,
        scope: Scope,
        workspace_scope: str,
        agent: str = WORKSPACE_AGENT_DSH,
    ) -> tuple[str, str] | None:
        """根导航需要补 DSH 系启动 token 时返回该鉴权入口。

        只在根导航（DSH/DSHBOT 应用入口）补：其他路径必须已有会话 Cookie，
        浏览器带着 URL 里的 token 再次访问时也不再覆盖查询串。
        """
        if upstream_path != "/" or str(scope.get("method", "GET")) not in {"GET", "HEAD"}:
            return None
        if "token=" in scope.get("query_string", b"").decode("latin-1"):
            return None
        runtime = _resolve_runtime_service(self.service, agent)
        workspace_auth = getattr(runtime, "workspace_auth", None)
        if not callable(workspace_auth):
            return None
        return workspace_auth(user_id, scope=workspace_scope)

    async def _perform_exchange(
        self,
        scope: Scope,
        *,
        user_id: str,
        target: str,
        upstream_path: str,
        auth_query: str,
        display_name: str = "Workspace",
    ) -> httpx.Response | None:
        """发起一次 token→Cookie 交换请求；网络异常时返回 None。"""
        headers = _forward_headers_for_exchange(scope, target)
        exchange_url = urlunsplit(
            (urlsplit(target).scheme, urlsplit(target).netloc, upstream_path, auth_query, "")
        )
        timeout = httpx.Timeout(connect=10.0, read=_EXCHANGE_TIMEOUT_SECONDS, write=10.0, pool=10.0)
        try:
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
                return await client.request(
                    str(scope.get("method", "GET")), exchange_url, headers=headers
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "%s Workspace 首访鉴权请求失败 user=%s url=%s 原因=%s",
                display_name,
                user_id,
                exchange_url,
                exc,
            )
            return None

    async def _proxy_root_navigation(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        user_id: str,
        target: str,
        upstream_path: str,
        auth_query: str,
        prefix: str = WORKSPACE_PROXY_PREFIX,
        workspace_scope: str = WORKSPACE_SCOPE_PERSONAL,
        agent: str = WORKSPACE_AGENT_DSH,
    ) -> None:
        """服务端完成 DSH 系首次鉴权：带 token 换取会话 Cookie 后转发最终页面。

        每次根导航都先尝试 ``GET /?token=…`` 换取（换取请求不带任何浏览器
        Cookie，见 ``_forward_headers_for_exchange``），成功后在服务端吞掉
        DSH 的 303、携带新鲜 Cookie follow 最终页面，浏览器直接拿到 200。

        DSH/DSHBOT 的启动 token 会随 Connection 重载静默轮换并重印横幅，状态里
        捕获的入口可能已过期（交换 401）；因此换取失败时先重扫日志取最新
        token 重试一次。仍换取不到（token 与浏览器会话双双失效）时改按原请求
        直接代理、不带 token 查询：浏览器既有会话有效则照常 200，否则如实收到
        DSH 的 401。绝不把带 token 查询的响应回放给浏览器——DSH 对“已认证 +
        token 查询”只回去掉查询串的 303 且不下发 Set-Cookie，回放会让浏览器
        在工作台入口上无限重定向。
        """
        target_parts = urlsplit(target)
        authority = target_parts.netloc
        adapter = self._adapter_for(agent)
        runtime = _resolve_runtime_service(self.service, agent)

        exchange = await self._perform_exchange(
            scope,
            user_id=user_id,
            target=target,
            upstream_path=upstream_path,
            auth_query=auth_query,
            display_name=adapter.display_name,
        )
        if exchange is None:
            await _send_plain(
                send,
                502,
                f"{adapter.display_name} workspace proxy failed: exchange request error".encode(),
            )
            return

        pair = _session_cookie_pair(exchange.headers, authority)
        if pair is None:
            refresh_auth = getattr(runtime, "refresh_workspace_auth", None)
            refreshed = None
            if callable(refresh_auth):
                try:
                    refreshed = await asyncio.to_thread(
                        refresh_auth, user_id, scope=workspace_scope
                    )
                except Exception as exc:
                    logger.warning(
                        "%s Workspace 重扫鉴权横幅失败 user=%s 原因=%s（沿用既有入口继续）",
                        adapter.display_name,
                        user_id,
                        exc,
                    )
                    refreshed = None
            if refreshed is not None and refreshed[1] != auth_query:
                logger.info(
                    "%s Workspace 启动 token 已轮换 user=%s，使用最新鉴权入口重试换取",
                    adapter.display_name,
                    user_id,
                )
                retry = await self._perform_exchange(
                    scope,
                    user_id=user_id,
                    target=target,
                    upstream_path=refreshed[0],
                    auth_query=refreshed[1],
                    display_name=adapter.display_name,
                )
                if retry is not None:
                    exchange = retry
                    pair = _session_cookie_pair(exchange.headers, authority)

        if pair is None:
            logger.warning(
                "%s Workspace 未换取到会话 Cookie user=%s status=%s（改按原请求直连代理）",
                adapter.display_name,
                user_id,
                exchange.status_code,
            )
            await _proxy_stream_response(
                scope,
                receive,
                send,
                upstream_path=upstream_path,
                target=target,
                location_prefix=prefix,
                location_key="",
                error_label=f"{adapter.display_name} workspace proxy failed",
                response_header_builder=lambda headers: _workspace_response_headers(
                    headers, target=target, prefix=prefix
                ),
                request_header_overrides=_request_overrides(scope, target, adapter),
            )
            return

        location = exchange.headers.get("location")
        if location:
            follow_path, follow_query = _redirect_target(location, target=target)
        else:
            follow_path, follow_query = upstream_path, ""
        logger.info(
            "%s Workspace 首访鉴权完成 user=%s status=%s follow=%s",
            adapter.display_name,
            user_id,
            exchange.status_code,
            follow_path,
        )
        await _proxy_stream_response(
            scope,
            receive,
            send,
            upstream_path=follow_path,
            target=target,
            location_prefix=prefix,
            location_key="",
            error_label=f"{adapter.display_name} workspace proxy failed",
            response_header_builder=lambda headers: _workspace_response_headers(
                headers, target=target, prefix=prefix
            ),
            query_override=follow_query,
            request_header_overrides={
                "cookie": _merge_session_cookie(
                    adapter.filter_request_cookies(
                        _header_value(scope, "cookie"), authority=authority
                    ),
                    authority=authority,
                    pair=pair,
                ),
                **_origin_override(scope, target),
            },
            extra_response_headers=_session_cookie_headers(exchange.headers, authority),
        )

    async def _resolve_target(
        self, user_id: str, workspace_scope: str, agent: str = WORKSPACE_AGENT_DSH
    ) -> str | None:
        runtime = _resolve_runtime_service(self.service, agent)
        target = runtime.require_runtime_target(user_id, scope=workspace_scope)
        if target is not None:
            return target
        logger.info(
            "工作台按需启动 agent=%s user=%s scope=%s", agent, user_id, workspace_scope
        )
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    runtime.ensure_running, user_id, scope=workspace_scope
                ),
                timeout=ENSURE_TIMEOUT_SECONDS,
            )
        except AgentBridgeError:
            # AccessDenied/ValidationError etc. maintain their original status codes and are
            # returned directly to the caller (e.g., users without a group receive 403)
            raise
        except TimeoutError:
            logger.warning(
                "工作台按需启动超时 agent=%s user=%s scope=%s timeout=%.0fs",
                agent, user_id, workspace_scope, ENSURE_TIMEOUT_SECONDS,
            )
            raise BackendUnavailable(
                "工作台启动超时，请稍后重试"
            ) from None
        return runtime.require_runtime_target(user_id, scope=workspace_scope)

    async def _proxy_websocket(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        upstream_path: str,
        workspace_scope: str = WORKSPACE_SCOPE_PERSONAL,
        agent: str = WORKSPACE_AGENT_DSH,
    ) -> None:
        from websockets.asyncio.client import connect
        from websockets.exceptions import WebSocketException

        connect_message = await receive()
        if connect_message.get("type") != "websocket.connect":
            return
        # 所有工作台 WebSocket（含前缀路由 /agent-workspace-orca*/ws 与逃逸路由）
        # 必须通过同源 Origin 校验，防止跨站 WebSocket 劫持（CSWSH）。校验通过后
        # 才解析身份与目标，避免恶意页面触发远端冷启动或上游连接。
        if not _is_same_origin_websocket(scope):
            logger.warning(
                "拒绝非同源工作台 WebSocket 连接 path=%s origin=%s",
                scope.get("path"),
                _header_value(scope, "origin"),
            )
            await send(
                {"type": "websocket.close", "code": 1008, "reason": "WebSocket Origin 校验失败"}
            )
            return
        # Request 会断言 http scope；HTTPConnection 对 websocket scope 同样
        # 提供 headers/cookies，可直接用于身份解析。
        from starlette.requests import HTTPConnection

        adapter = self._adapter_for(agent)
        try:
            identity = self.identity_resolver.resolve(HTTPConnection(scope))
            user_id = identity.user_id
            target = await self._resolve_target(user_id, workspace_scope, agent)
        except AgentBridgeError as exc:
            await send({"type": "websocket.close", "code": 1008, "reason": exc.message})
            return
        if target is None:
            await send({
                "type": "websocket.close",
                "code": 1011,
                "reason": f"{adapter.display_name} 工作台未运行",
            })
            return

        target_parts = urlsplit(target)
        scheme = "wss" if target_parts.scheme == "https" else "ws"
        query = scope.get("query_string", b"").decode("latin-1")
        upstream_url = urlunsplit((scheme, target_parts.netloc, upstream_path, query, ""))
        subprotocols = [str(item) for item in scope.get("subprotocols", [])]
        headers = _forward_ws_headers(scope, target, adapter)

        try:
            async with connect(
                upstream_url,
                additional_headers=headers,
                subprotocols=subprotocols or None,
                open_timeout=10.0,
                close_timeout=_WS_CLOSE_TIMEOUT_SECONDS,
                max_size=WS_MAX_MESSAGE_BYTES,
            ) as upstream:
                negotiated = getattr(upstream, "subprotocol", None)
                await send({
                    "type": "websocket.accept",
                    "subprotocol": negotiated,
                    "headers": [],
                })
                observer = None
                source = WEBSOCKET_SOURCES.get((agent, upstream_path))
                if self.completions is not None and source and workspace_scope == WORKSPACE_SCOPE_PERSONAL:
                    publish = self._completion_publisher(identity, agent, target)
                    if publish:
                        observer = source(publish)
                await self._pump_websocket(upstream, receive, send, observer)
        except (WebSocketException, OSError, asyncio.TimeoutError) as exc:
            logger.warning(
                "%s Workspace WebSocket 上游连接失败 user=%s url=%s 原因=%s",
                adapter.display_name,
                user_id,
                upstream_path,
                exc,
            )
            with suppress(Exception):
                await send({
                    "type": "websocket.close",
                    "code": 1011,
                    "reason": f"无法连接 {adapter.display_name} 工作台",
                })

    async def _pump_websocket(self, upstream, receive: Receive, send: Send, observer=None) -> None:
        """双向转发：任一方向结束即收尾，双向异常都关闭对端。"""

        async def upstream_to_client() -> None:
            async for message in upstream:
                if observer is not None and isinstance(message, str):
                    observer.server_frame(message)
                if isinstance(message, str):
                    await send({"type": "websocket.send", "text": message})
                else:
                    await send({"type": "websocket.send", "bytes": message})

        downstream_code: dict[str, int] = {"code": 1000}

        async def client_to_upstream() -> None:
            while True:
                message = await receive()
                if message["type"] == "websocket.receive":
                    data = message.get("bytes")
                    if data is None:
                        text = str(message.get("text") or "")
                        if observer is not None:
                            observer.client_frame(text)
                        await upstream.send(text)
                    else:
                        await upstream.send(data)
                elif message["type"] == "websocket.disconnect":
                    downstream_code["code"] = int(message.get("code") or 1000)
                    return

        tasks = [
            asyncio.create_task(upstream_to_client(), name="dsh-ws-upstream-to-client"),
            asyncio.create_task(client_to_upstream(), name="dsh-ws-client-to-upstream"),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                task.result()
        except Exception:
            logger.info("Workspace WebSocket 连接结束", exc_info=True)
        finally:
            with suppress(Exception):
                await send({
                    "type": "websocket.close",
                    "code": downstream_code["code"],
                })


def _target_origin(target: str) -> str:
    parts = urlsplit(target)
    return f"{parts.scheme}://{parts.netloc}"


async def _send_html(send: Send, html: str) -> None:
    body = html.encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"content-type", b"text/html; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"SAMEORIGIN"),
            (b"content-security-policy", b"frame-ancestors 'self'"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _send_client_required_html(send: Send) -> None:
    """普通浏览器访问工作台时返回中文提示页（403，不缓存）。"""
    body = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>Agent 工作台</title></head>"
        "<body style=\"font-family: sans-serif; padding: 2rem;\">"
        "<h1>需要使用专用隔离客户端</h1>"
        f"<p>{WEB_WORKSPACE_CLIENT_REQUIRED_REASON}。</p>"
        "</body></html>"
    ).encode("utf-8")
    await _send_plain(
        send,
        403,
        body,
        headers=[
            (b"content-type", b"text/html; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    )


async def _send_json(
    send: Send,
    status: int,
    payload: dict,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response_headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if headers:
        response_headers.extend(headers)
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": response_headers,
    })
    await send({"type": "http.response.body", "body": body})


async def _send_plain(send: Send, status: int, body: bytes, *, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": headers or [(b"content-type", b"text/plain; charset=utf-8")],
    })
    await send({"type": "http.response.body", "body": body})
