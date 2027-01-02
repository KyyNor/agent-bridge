"""DSH Bots 工作台 adapter（``@kadaliao/dsh-bots`` 0.26.1）。

DSH Bots 是 DSH Web 的 Bot 功能层（人格、记忆、多会话、看板）。它作为 DSH
**web profile** 插件安装，必须装在带 ``sessionController`` 的 shipped ``web``
profile 中，不能在普通 DSH 工作台的 DSH_HOME 里混装。因此 dshbot 工作台：

- 复用 :class:`DshWorkspaceAdapter` 的启动命令、模型 ``--patch``、能力平面
  ``--patch``、首访 token 鉴权与进程回收；
- 使用独立 DSH_HOME（``<linux home>/.config/dshbot/<runtime-owner>/``）和
  独立插件清单（通用 Web 插件排除 Hindsight + ``dshbot-plugins.txt``），
  使 Bots 插件、数据与普通 DSH 工作台完全隔离；
- 独立端口段、进程环境标记、runtime 状态目录与代理前缀，停止/回收互不影响。

Bots 插件的数据目录取自 ``DSH_HOME``（``bots/`` 等），因此独立 DSH_HOME 同时
隔离了 Bot 团队、会话与看板数据。
"""

from __future__ import annotations

from pathlib import Path

from agent_bridge.agent_workspace import process_tree
from agent_bridge.agent_workspace.adapters.dsh import (
    DSH_HOST,
    DSH_MAX_INSTANCES,
    DSH_STARTUP_TIMEOUT_SECONDS,
    DSH_STOP_GRACE_SECONDS,
    DshWorkspaceAdapter,
)
from agent_bridge.agent_workspace.launcher import (
    LinuxIdentity,
    ensure_user_config_dir,
)
from agent_bridge.agent_workspace.scopes import WORKSPACE_AGENT_DSHBOT
from agent_bridge.dsh import plugins

DSHBOT_HOST = DSH_HOST
DSHBOT_PORT_BASE = 48800
DSHBOT_MAX_INSTANCES = DSH_MAX_INSTANCES
DSHBOT_STARTUP_TIMEOUT_SECONDS = DSH_STARTUP_TIMEOUT_SECONDS
DSHBOT_STOP_GRACE_SECONDS = DSH_STOP_GRACE_SECONDS

DSHBOT_PERSONAL_PROXY_PREFIX = "/agent-workspace-dshbot"
DSHBOT_SHARED_PROXY_PREFIX = "/agent-workspace-dshbot-shared"


class DshBotWorkspaceAdapter(DshWorkspaceAdapter):
    """DSH Bots 工作台的 adapter：独立 DSH_HOME/插件集，其余复用 DSH 基础设施。"""

    slug = WORKSPACE_AGENT_DSHBOT
    display_name = "DSH Bots"
    personal_proxy_prefix = DSHBOT_PERSONAL_PROXY_PREFIX
    shared_proxy_prefix = DSHBOT_SHARED_PROXY_PREFIX
    mark_env = process_tree.DSHBOT_RUNTIME_MARK_ENV
    port_base = DSHBOT_PORT_BASE
    port_pool_size = DSHBOT_MAX_INSTANCES
    startup_timeout_seconds = DSHBOT_STARTUP_TIMEOUT_SECONDS
    stop_grace_seconds = DSHBOT_STOP_GRACE_SECONDS
    probe_path = "/"

    def config_dir(
        self, identity: LinuxIdentity, runtime_owner: str, *, scope: str = "personal"
    ) -> Path:
        """``<linux home>/.config/dshbot/<runtime-owner>/``（独立 DSH_HOME）。

        通用 DSH 工作台在 ``.config/dsh/`` 下；dshbot 使用独立目录，既避免
        Bots 插件影响普通 DSH 的 web profile，也隔离 Bots 的团队/会话/看板数据。
        """
        return ensure_user_config_dir(
            identity, ".config", "dshbot", owner_name=runtime_owner
        )

    def plugin_specs(self) -> list[str]:
        """通用 Web 插件（排除 Hindsight）+ Bots 专属插件。"""
        return plugins.read_bot_workspace_plugin_list()
