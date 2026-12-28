"""Web 工作台隔离客户端守门。

Web 工作台只允许携带专属 User-Agent 标识 ``AgentBridgeClient/`` 的专用隔离客户端访问。
普通浏览器通过「复制一次性直达链接」交给隔离客户端打开。

``WEB_WORKSPACE_ENABLED`` 保留为总开关（默认 ``True``，由 UA 守门接管访问控制）；
显式设为 ``False`` 仍可一键全局关闭。公开的 ``mode=web`` 授权/启动入口与工作台
反向代理都会校验 UA。网页终端沿用独立鉴权。
"""

from __future__ import annotations

import re

from agent_bridge.core.domain import ValidationError

WEB_WORKSPACE_ENABLED = True
WEB_WORKSPACE_DISABLED_REASON = "Web 工作台已临时禁用，可用时请使用个人网页终端"
ISOLATED_CLIENT_UA_PREFIX = "AgentBridgeClient/"
ISOLATED_CLIENT_UA_TOKEN = "AgentBridgeClient/1.0"
WEB_WORKSPACE_CLIENT_REQUIRED_REASON = (
    "Web 工作台仅支持在专用隔离客户端中使用，请复制直达链接并在隔离客户端中打开，"
    "也可在支持的 Agent 中使用个人网页终端。"
)

# 大小写敏感；标识前后必须是字符串边界或不属于标识字符的分隔符，版本号为点分数字，
# 避免把 ``XAgentBridgeClient/1.0`` 或 ``AgentBridgeClient/1.0-beta`` 误判为合法标识。
_ISOLATED_CLIENT_UA_RE = re.compile(
    r"(?:^|[^A-Za-z0-9._/-])AgentBridgeClient/\d+(?:\.\d+)*(?![A-Za-z0-9._-])"
)


def is_isolated_client_user_agent(user_agent: str | None) -> bool:
    """User-Agent 是否携带合法的 ``AgentBridgeClient/<版本号>`` 标识。"""
    if not user_agent:
        return False
    return _ISOLATED_CLIENT_UA_RE.search(str(user_agent)) is not None


def require_web_workspace_enabled(mode: str, *, user_agent: str | None = None) -> None:
    """``mode=web`` 在授权/启动前校验总开关与隔离客户端 UA。"""
    if mode != "web":
        return
    if not WEB_WORKSPACE_ENABLED:
        raise ValidationError(WEB_WORKSPACE_DISABLED_REASON)
    if not is_isolated_client_user_agent(user_agent):
        raise ValidationError(WEB_WORKSPACE_CLIENT_REQUIRED_REASON)
