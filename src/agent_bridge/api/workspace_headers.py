"""工作台分区路由头、同源校验与上游 HTTP / WebSocket 头处理。"""

import re
from urllib.parse import urlsplit, urlunsplit

import httpx
from starlette.types import Scope

from agent_bridge.agent_workspace.scopes import (
    WORKSPACE_AGENT_KETTU,
    WORKSPACE_SCOPE_PERSONAL,
    WORKSPACE_SCOPE_SHARED,
)
from agent_bridge.api.dashboard_proxy import (
    HOP_BY_HOP_HEADERS,
    RESPONSE_HEADERS_TO_DROP,
    _forward_headers,
)
from agent_bridge.dsh.workspace import WORKSPACE_PROXY_PREFIX

_HOST_AUTHORITY_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$")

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
    if host is not None:
        return host
    server = scope.get("server") or ("", 0)
    hostname = str(server[0] or "")
    port = int(server[1] or 0)
    if hostname and port:
        return f"{hostname}:{port}"
    return hostname


def _header_value(scope: Scope, name: str) -> str | None:
    wanted = name.encode("latin-1")
    values = [bytes(value).decode("latin-1") for key, value in scope.get("headers", []) if bytes(key).lower() == wanted]
    if len(values) > 1 and name in {"origin", "host", WORKSPACE_ROUTE_HEADER}:
        return ""  # 重复的单值头不参与同源判断或分区路由。
    return values[0] if values else None


def _origin_override(scope: Scope, target: str, *, preserve_null_origin: bool = False) -> dict[str, str]:
    """把浏览器 Origin 改写为上游 origin（无 Origin 时不注入）。

    DSH 的 ``/api/**`` 浏览器信任栅栏要求 Host 为回环地址且 Origin 与之匹配，
    透传 Agent Bridge 的 Origin 会被拒绝（403）。Kettu ``/frame/`` 沙箱页由
    iframe 发起请求时浏览器发 ``Origin: null``，该路径必须原样保留以便上游
    ``frameCors()`` 返回 ``Access-Control-Allow-Origin: null``。
    """
    origin = _header_value(scope, "origin")
    if origin is None:
        return {}
    if preserve_null_origin and origin.strip().lower() == "null":
        return {"origin": "null"}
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


def _request_overrides(
    scope: Scope,
    target: str,
    adapter,
    *,
    preserve_null_origin: bool = False,
) -> dict[str, str | None]:
    """通用请求头覆盖：Origin 改写 + 浏览器信号补齐 + Cookie 收敛到后端范围。

    Cookie 过滤由 adapter 决定（DSH 保留 ``dsh-*``、Pi 保留 ``pi_*``），平台
    会话与统计 Cookie 一律不透传。
    """
    authority = urlsplit(target).netloc
    return {
        **_origin_override(scope, target, preserve_null_origin=preserve_null_origin),
        **_browser_marker_override(scope),
        # 路由头仅用于代理分流，绝不透传给上游。
        WORKSPACE_ROUTE_HEADER: None,
        "cookie": adapter.filter_request_cookies(_header_value(scope, "cookie"), authority=authority),
    }


def _forward_headers_for_exchange(scope: Scope, target: str) -> dict[str, str]:  # noqa: D401
    """构造 token→Cookie 交换请求头：不带任何浏览器 Cookie。

    交换必须从干净会话开始：真实 DSH 在命中旧会话 Cookie 时可能只回 303 而
    不重新下发 Set-Cookie，代理因此检测不到新 Cookie、把 303 原样转回浏览器，
    形成根导航的无限重定向。平台会话、统计等无关 Cookie 同样不进上游。
    """
    headers = _forward_headers(scope.get("headers", []), urlsplit(target).netloc)
    for name in list(headers):
        if name.lower() in {"cookie", "origin"}:
            del headers[name]
    headers.update(_origin_override(scope, target))
    return headers


def _valid_authority(value: str) -> bool:
    if not _HOST_AUTHORITY_RE.fullmatch(value):
        return False
    try:
        authority = urlsplit("//" + value)
        return bool(authority.hostname) and authority.port != 0
    except ValueError:
        return False


def _origin_matches_request(scope: Scope) -> bool:
    scheme = {"ws": "http", "wss": "https", "http": "http", "https": "https"}.get(scope.get("scheme", "http"))
    host = _header_value(scope, "host") or ""
    origin = _header_value(scope, "origin") or ""
    if not scheme or not _valid_authority(host) or not origin.startswith(scheme + "://"):
        return False
    if not _valid_authority(origin[len(scheme) + 3 :]):
        return False
    request = urlsplit(f"{scheme}://{host}")
    source = urlsplit(origin)
    default = 443 if scheme == "https" else 80
    return request.hostname == source.hostname and (request.port or default) == (source.port or default)


def _is_same_origin_websocket(scope: Scope) -> bool:
    return _origin_matches_request(scope)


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


def _rewrite_kettu_frame_csp(value: str, *, upstream_netloc: str, request_host: str) -> str:
    """只改写 CSP 源列表里完整匹配的 ``<scheme>://<upstream>/frame/`` 源。"""
    if not upstream_netloc or not request_host:
        return value
    if not _valid_authority(request_host):
        return value
    pattern = re.compile(
        r"(?<!\S)(?P<scheme>(?:https?|wss?)://)?" + re.escape(upstream_netloc) + r"/frame/(?=[\s;,]|$)",
        re.IGNORECASE,
    )
    return pattern.sub(
        lambda match: (match.group("scheme") or "") + request_host + "/frame/",
        value,
    )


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
        if rewrite_frame_csp and request_host and name.lower() == "content-security-policy":
            # Kettu /frame/ 沙箱 CSP 写死回环上游 netloc；坐落到平台 Host 才能
            # 在反代下正常加载预览脚本，其余安全头（含 X-Frame-Options: DENY）保留。
            value = _rewrite_kettu_frame_csp(
                value,
                upstream_netloc=upstream_netloc,
                request_host=request_host,
            )
        rewritten.append((name.encode("latin-1"), value.encode("latin-1")))
    return rewritten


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
    # Host 由 websockets 客户端按 upstream_url 自动生成，手动添加会导致重复 Host。
    forwarded: list[tuple[str, str]] = []
    for name, value in scope.get("headers", []):
        lower = bytes(name).lower()
        if lower in HOP_BY_HOP_HEADERS or lower in _WS_HANDSHAKE_HEADERS:
            continue
        if lower == WORKSPACE_ROUTE_HEADER.encode("latin-1"):
            continue
        if lower == b"cookie":
            cookies = adapter.filter_request_cookies(bytes(value).decode("latin-1"), authority=target_parts.netloc)
            if cookies is None:
                continue
            forwarded.append(("cookie", cookies))
            continue
        forwarded.append((bytes(name).decode("latin-1"), bytes(value).decode("latin-1")))
    forwarded.append(("origin", target_origin))
    return forwarded


def _kettu_pair_rejection(scope: Scope, workspace_scope: str) -> tuple[int, str, list[tuple[bytes, bytes]]] | None:
    """校验 Kettu 一次性配对请求的方法、同源 Origin 与分区范围一致性。"""
    if str(scope.get("method", "GET")).upper() != "POST":
        return (405, "Kettu 配对接口仅支持 POST", [(b"allow", b"POST")])
    if not _origin_matches_request(scope):
        return (403, "拒绝跨站或缺少同源 Origin 的 Kettu 配对请求", [])
    if (_header_value(scope, "sec-fetch-site") or "").strip().lower() == "cross-site":
        return (403, "拒绝跨站 Kettu 配对请求", [])
    raw_header = _header_value(scope, WORKSPACE_ROUTE_HEADER)
    if raw_header is not None:
        parsed = WORKSPACE_ROUTE_HEADER_VALUES.get(raw_header.strip().lower())
        if parsed is None or parsed[0] != WORKSPACE_AGENT_KETTU or parsed[1] != workspace_scope:
            return (403, "Kettu 分区路由头与前缀范围不一致", [])
    return None
