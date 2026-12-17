"""DSH Bots 工作台 Runtime 服务。

复用 :class:`~agent_bridge.dsh.service.DshRuntimeService` 的全部 DSH 运行机制
（启动、首访 token 入口维护、能力平面、空闲回收、recover），只替换 adapter、
状态目录与插件集。Bots 工作台不接入 Hindsight 原生记忆插件（#55 约定），
因此 ``memory`` 默认为 ``None``；平台记忆仍可经 Profile MCP 能力平面使用。
"""

from __future__ import annotations

from agent_bridge.agent_workspace.adapters.dshbot import DshBotWorkspaceAdapter
from agent_bridge.dsh.service import DshRuntimeService

DSHBOT_STATE_DIR_NAME = "dshbot-runtimes"


class DshBotRuntimeService(DshRuntimeService):
    """DSH Bots Runtime：独立 DSH_HOME/插件集，复用 DSH 生命周期实现。"""

    adapter_class = DshBotWorkspaceAdapter
    state_dir_name = DSHBOT_STATE_DIR_NAME
