"""Web 工作台临时停用开关。

暂时禁用 Agent 工作台选择页的「Web 工作台」界面模式，保留网页终端与远程浏览器。
恢复时把 ``WEB_WORKSPACE_ENABLED`` 改为 ``True``；前端对应开关在
``frontend/capabilities/src/lib/workspaceBrowser.ts`` 的 ``WEB_WORKSPACE_ENABLED``。

本开关只拦截公开的 ``mode=web`` 授权/启动入口（含 ``/api/v1/dsh/*`` 别名）；
状态查询、停止与工作台反向代理保持不变，远程浏览器会话路由仍直接调用 runtime
服务启动容器内使用的 Web 工作台页面。
"""

from __future__ import annotations

from agent_bridge.core.domain import ValidationError

WEB_WORKSPACE_ENABLED = False
WEB_WORKSPACE_DISABLED_REASON = "Web 工作台已临时禁用，请使用网页终端或远程浏览器"


def require_web_workspace_enabled(mode: str) -> None:
    """``mode=web`` 被停用时在授权/启动前明确拒绝。"""
    if mode == "web" and not WEB_WORKSPACE_ENABLED:
        raise ValidationError(WEB_WORKSPACE_DISABLED_REASON)
