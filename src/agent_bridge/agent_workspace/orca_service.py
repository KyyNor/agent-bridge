"""Orca 工作台 Runtime 服务。

通用进程托管与代理路由由 :class:`WorkspaceRuntimeService` 承担；本模块只
补充 Orca 特有的几点：

- 启动完成后从运行日志解析 ``--json`` 就绪行里的配对入口（``pairing.url`` /
  ``webClientUrl``），把设备 token 只保存在 0600 状态文件中，供根导航引导页
  在浏览器端改写到站内代理 WebSocket；
- 提供 :meth:`pairing_entry` 给 adapter 的 ``browser_bootstrap_html`` 使用；
- 启动失败时补做能力平面注入恢复（通用 runtime 只在正常停止路径调用
  ``on_stopped``）。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from agent_bridge.core.config import local_mcp_url
from agent_bridge.agent_workspace import orca_injection
from agent_bridge.agent_workspace.adapters.orca import (
    OrcaPairingUnavailableError,
    OrcaWorkspaceAdapter,
    capture_orca_readiness,
)
from agent_bridge.agent_workspace.launcher import (
    PopenDshLauncher,
    resolve_linux_identity,
)
from agent_bridge.agent_workspace.orca_versions import (
    normalize_orca_command,
    redact_orca_secrets,
)
from agent_bridge.agent_workspace.scopes import (
    WORKSPACE_SCOPE_PERSONAL,
    WORKSPACE_SCOPE_SHARED,
    normalize_workspace_scope,
)
from agent_bridge.agent_workspace.service import WorkspaceRuntimeService
from agent_bridge.core.domain import AccessDenied, NotFound, ValidationError

logger = logging.getLogger(__name__)

ORCA_STATE_DIR_NAME = "orca-runtimes"
# 就绪 HTTP 探测成功后，等待 stdout 就绪 JSON 落盘的最长时间。
ORCA_PAIRING_CAPTURE_TIMEOUT_SECONDS = 10.0


class OrcaRuntimeService(WorkspaceRuntimeService):
    """Orca Web 工作台 Runtime：通用 runtime + Orca adapter + 配对入口捕获。"""

    require_current_personal_linux_mapping = True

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
        resolved_mcp_url = mcp_url or local_mcp_url(paths)
        adapter = OrcaWorkspaceAdapter(
            configs=configs,
            launcher=launcher,
            mcp_url=resolved_mcp_url,
            memory=memory,
            paths=paths,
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

    def _require_profile_read(self, user_id: str, profile_key: str | None) -> dict[str, Any] | None:
        try:
            profile = super()._require_profile_read(user_id, profile_key)
        except NotFound as exc:
            raise AccessDenied("当前工作台的能力平面已不可访问") from exc
        if profile is not None and profile.get("status") != "active":
            raise AccessDenied("当前工作台的能力平面已停用")
        return profile

    def require_runtime_target(
        self, user_id: str, *, scope: str = WORKSPACE_SCOPE_PERSONAL, touch: bool = True
    ) -> str | None:
        """按当前有效归属和 active Profile 授权，预检与 HTTP/WS 代理共用。"""
        user_id = self._require_user_id(user_id)
        scope = normalize_workspace_scope(scope)
        self._require_scope_supported(scope)
        with self._lock:
            group_key = self._access.actor_group_key(user_id, required=True)
            linux_user = self._linux_user(self._group_config(group_key), group_key)
            runtime_key = self._runtime_key(scope, user_id, linux_user)
            state = self._read_state(scope, runtime_key)
            if state is None:
                return None
            if (
                state.get("user_id") != runtime_key
                or state.get("scope") != scope
                or state.get("linux_user") != linux_user
                or (scope != WORKSPACE_SCOPE_SHARED and state.get("group_key") != group_key)
            ):
                raise AccessDenied("当前工作台归属或映射已变更，请从工作台入口重新进入")
            self._require_profile_read(user_id, state.get("profile_key"))
            target = self._running_target(state)
            if target is not None and touch:
                self._touch_state(scope, runtime_key)
            return target

    def _start_runtime(
        self,
        user_id: str,
        group_key: str,
        config: dict[str, Any],
        *,
        workspace=None,
        scope: str = "personal",
        runtime_key: str | None = None,
    ) -> dict[str, Any]:
        # 日志以追加模式写入：记录启动前偏移，只扫描本次启动新增的输出，
        # 避免误捕上次运行已作废的 pairing URL / deviceToken。
        linux_user = self._linux_user(config, group_key)
        resolved_key = runtime_key or self._runtime_key(scope, user_id, linux_user)
        log_path = self._log_path(scope, resolved_key)
        min_offset = 0
        try:
            if log_path.exists():
                min_offset = int(log_path.stat().st_size)
        except OSError:
            min_offset = 0
        try:
            state = super()._start_runtime(
                user_id,
                group_key,
                config,
                workspace=workspace,
                scope=scope,
                runtime_key=resolved_key,
            )
        except Exception:
            # 启动失败（含就绪超时/进程早退）时通用 runtime 不会调用 on_stopped，
            # 这里补做能力平面设置与托管文件恢复，避免用户之后启动 Orca 带着旧注入。
            try:
                identity = resolve_linux_identity(linux_user, self._passwd_lookup)
                runtime_owner = linux_user if scope == "shared" else user_id
                config_dir = self.adapter.config_dir(identity, runtime_owner, scope=scope)
                orca_injection.restore_orca_workspace_injections(
                    config_dir, uid=identity.uid, gid=identity.gid
                )
            except Exception:
                logger.warning(
                    "Orca Runtime 启动失败后恢复能力平面注入失败 runtime=%s",
                    resolved_key,
                    exc_info=True,
                )
            raise
        state_scope = str(state.get("scope") or "personal")
        state_key = str(state.get("user_id") or "")
        expected_port = int(state.get("port") or 0)
        try:
            captured = self._wait_for_pairing_entry(
                state, min_offset=min_offset, expected_port=expected_port
            )
        except OrcaPairingUnavailableError as exc:
            self._stop_state(state, state_scope, state_key)
            raise ValidationError(str(exc)) from exc
        if captured is None:
            self._stop_state(state, state_scope, state_key)
            raise ValidationError(
                "Orca Runtime 启动后未在本次启动日志中找到配对入口，"
                "请确认启动命令包含 --json 或输出 Pairing URL 与 Web client URL，"
                "且未附加 --no-pairing（日志：%s）" % state.get("log_path")
            )
        if not captured.get("web_client_url"):
            self._stop_state(state, state_scope, state_key)
            raise ValidationError(
                "Orca Runtime 未提供 Web 客户端静态页面；"
                "请使用包含静态 Web 客户端（web-index.html 与 assets/）的 Orca 桌面安装包"
                "（AppImage / .deb / .rpm），不要使用纯 server 发行物"
            )
        state.update(captured)
        state["log_min_offset"] = min_offset
        # 配对 URL 内含设备 token：记入 auth_secret 让通用状态写入收紧到 0600，
        # 且不会被 _public_status 返回给用户态接口。
        state["auth_secret"] = str(captured["pairing_url"])
        self._write_state(state_scope, state_key, state)
        logger.info(
            "Orca Runtime 配对入口已捕获 scope=%s runtime=%s web_client=%s",
            state_scope,
            state_key,
            "yes",
        )
        return state

    def _wait_for_pairing_entry(
        self,
        state: dict[str, Any],
        *,
        min_offset: int = 0,
        expected_port: int | None = None,
    ) -> dict[str, str] | None:
        log_path = Path(str(state.get("log_path") or ""))
        process = self._processes.get(int(state.get("pid") or 0))
        deadline = time.monotonic() + ORCA_PAIRING_CAPTURE_TIMEOUT_SECONDS
        while True:
            captured = capture_orca_readiness(
                log_path, min_offset=min_offset, expected_port=expected_port
            )
            if captured is not None:
                return captured
            if process is not None and process.poll() is not None:
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    @staticmethod
    def _tail_log(log_path: Path, *, max_chars: int = 2000) -> str:
        """启动失败时的日志摘要：整段先脱敏再截尾，避免回显配对令牌。"""
        if not log_path or not Path(log_path).exists():
            return ""
        try:
            text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""
        return redact_orca_secrets(text)[-max_chars:].strip()

    def pairing_entry(
        self, user_id: str, *, scope: str = "personal"
    ) -> str | None:
        """返回目标 runtime 的 Orca 配对 URL（仅供 adapter 引导页使用）。

        状态文件缺少 ``pairing_url`` 时按启动偏移重扫运行日志自愈；仍不可得时
        返回 None，由代理回落到上游页面并记录告警。
        """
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
            if pairing_url:
                return pairing_url
            try:
                min_offset = int(state.get("log_min_offset") or 0)
            except (TypeError, ValueError):
                min_offset = 0
            try:
                expected_port = int(state.get("port") or 0) or None
            except (TypeError, ValueError):
                expected_port = None
            log_path = Path(str(state.get("log_path") or ""))
            try:
                captured = capture_orca_readiness(
                    log_path,
                    min_offset=min_offset,
                    expected_port=expected_port,
                )
            except ValidationError:
                captured = None
            if not captured or not captured.get("pairing_url"):
                return None
            state.update(captured)
            state["auth_secret"] = str(captured["pairing_url"])
            self._write_state(normalized_scope, runtime_key, state)
            logger.info(
                "Orca Runtime 配对入口已从日志重扫恢复 scope=%s runtime=%s",
                normalized_scope,
                runtime_key,
            )
            return str(captured["pairing_url"])

    def web_command(self) -> str:
        """当前生效的 Orca 启动命令模板（管理端展示用）。"""
        return normalize_orca_command(
            str(self._configs.runtime_config_for_runtime().get("orca_command") or "")
        )
