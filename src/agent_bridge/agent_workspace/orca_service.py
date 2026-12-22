"""Orca 工作台 Runtime 服务。

通用进程托管与代理路由由 :class:`WorkspaceRuntimeService` 承担；本模块只
补充 Orca 特有的两点：

- 启动完成后从运行日志解析 ``--json`` 就绪行里的配对入口（``pairing.url`` /
  ``webClientUrl``），把设备 token 只保存在 0600 状态文件中，供根导航引导页
  在浏览器端改写到站内代理 WebSocket；
- 提供 :meth:`pairing_entry` 给 adapter 的 ``browser_bootstrap_html`` 使用。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from agent_bridge.agent_runtime.service import DEFAULT_MCP_URL
from agent_bridge.agent_workspace.adapters.orca import (
    OrcaWorkspaceAdapter,
    capture_orca_readiness,
)
from agent_bridge.agent_workspace.launcher import PopenDshLauncher
from agent_bridge.agent_workspace.orca_versions import normalize_orca_command
from agent_bridge.agent_workspace.service import WorkspaceRuntimeService
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

ORCA_STATE_DIR_NAME = "orca-runtimes"
# 就绪 HTTP 探测成功后，等待 stdout 就绪 JSON 落盘的最长时间。
ORCA_PAIRING_CAPTURE_TIMEOUT_SECONDS = 10.0


class OrcaRuntimeService(WorkspaceRuntimeService):
    """Orca Web 工作台 Runtime：通用 runtime + Orca adapter + 配对入口捕获。"""

    def __init__(
        self,
        *,
        paths,
        configs,
        access,
        admins: set[str],
        launcher=None,
        passwd_lookup=None,
        mcp_url: str | None = None,
        memory=None,
    ) -> None:
        resolved_mcp_url = mcp_url or DEFAULT_MCP_URL
        adapter = OrcaWorkspaceAdapter(
            configs=configs,
            launcher=launcher,
            mcp_url=resolved_mcp_url,
            memory=memory,
        )
        super().__init__(
            adapter=adapter,
            paths=paths,
            configs=configs,
            access=access,
            admins=admins,
            launcher=launcher or PopenDshLauncher(),
            passwd_lookup=passwd_lookup,
            mcp_url=resolved_mcp_url,
            state_dir_name=ORCA_STATE_DIR_NAME,
        )

    def _start_runtime(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        state = super()._start_runtime(*args, **kwargs)
        scope = str(state.get("scope") or "personal")
        runtime_key = str(state.get("user_id") or "")
        captured = self._wait_for_pairing_entry(state)
        if captured is None:
            self._stop_state(state, scope, runtime_key)
            raise ValidationError(
                "Orca Runtime 启动后未在日志中找到配对入口，"
                "请确认启动命令包含 --json 或输出 Pairing URL（日志：%s）"
                % state.get("log_path")
            )
        if not captured.get("web_client_url"):
            self._stop_state(state, scope, runtime_key)
            raise ValidationError(
                "Orca Runtime 未提供 Web 客户端静态页面；"
                "请使用包含静态页面的 AppImage / .deb / .rpm 安装包并确认启动命令支持 --web-client-root"
            )
        state.update(captured)
        # 配对 URL 内含设备 token：记入 auth_secret 让通用状态写入收紧到 0600，
        # 且不会被 _public_status 返回给用户态接口。
        state["auth_secret"] = str(captured["pairing_url"])
        self._write_state(scope, runtime_key, state)
        logger.info(
            "Orca Runtime 配对入口已捕获 scope=%s runtime=%s web_client=%s",
            scope,
            runtime_key,
            "yes",
        )
        return state

    def _wait_for_pairing_entry(self, state: dict[str, Any]) -> dict[str, str] | None:
        log_path = Path(str(state.get("log_path") or ""))
        deadline = time.monotonic() + ORCA_PAIRING_CAPTURE_TIMEOUT_SECONDS
        while True:
            captured = capture_orca_readiness(log_path)
            if captured is not None:
                return captured
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def pairing_entry(
        self, user_id: str, *, scope: str = "personal"
    ) -> str | None:
        """返回目标 runtime 的 Orca 配对 URL（仅供 adapter 引导页使用）。"""
        from agent_bridge.agent_workspace.scopes import normalize_workspace_scope

        normalized_user = self._require_user_id(user_id)
        normalized_scope = normalize_workspace_scope(scope)
        with self._lock:
            runtime_key, _ = self._resolve_runtime_key(
                normalized_user, normalized_scope, None
            )
            state = self._read_state(normalized_scope, runtime_key)
            if not state:
                return None
            pairing_url = str(state.get("pairing_url") or "").strip()
            return pairing_url or None

    def web_command(self) -> str:
        """当前生效的 Orca 启动命令模板（管理端展示用）。"""
        return normalize_orca_command(
            str(self._configs.runtime_config_for_runtime().get("orca_command") or "")
        )
