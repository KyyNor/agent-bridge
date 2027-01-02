"""Kettu 工作台 Runtime 服务。

通用进程托管与代理路由由 :class:`WorkspaceRuntimeService` 承担；本模块只补充
Kettu 特有的几点：

- 一次性非交互配对：按 ``(scope, runtime_key)`` 加锁拉起驻留型
  ``kettu pair --link --yes``，从私有日志中提取一次性 payload 后立即删除日志，
  并设置 90 秒超时清理；停止/回收/启动失败时清理配对进程；
- 根导航引导页所需的实例公钥读取；
- 管理端版本与可用性检查；
- 启动失败时补做离线设置与能力平面托管注入恢复。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import kettu_injection, process_tree
from agent_bridge.agent_workspace.adapters.kettu import (
    KETTU_PORT_BASE,
    KettuWorkspaceAdapter,
    resolve_kettu_config_dir,
)
from agent_bridge.agent_workspace.kettu_versions import (
    DEFAULT_KETTU_COMMAND,
    KETTU_DAEMON_LINUX_ARM64_SHA256,
    KETTU_DAEMON_LINUX_X64_SHA256,
    KETTU_VERSION,
    extract_kettu_pair_payload,
    normalize_kettu_command,
    redact_kettu_secrets,
)
from agent_bridge.agent_workspace.launcher import (
    PopenDshLauncher,
    resolve_linux_identity,
)
from agent_bridge.agent_workspace.scopes import (
    WORKSPACE_SCOPE_PERSONAL,
    WORKSPACE_SCOPE_SHARED,
    normalize_workspace_scope,
)
from agent_bridge.agent_workspace.service import WorkspaceRuntimeService
from agent_bridge.core.config import local_mcp_url
from agent_bridge.core.domain import (
    AccessDenied,
    NotFound,
    ValidationError,
    require_admin_user,
)

logger = logging.getLogger(__name__)

KETTU_STATE_DIR_NAME = "kettu-runtimes"
KETTU_PAIR_CAPTURE_TIMEOUT_SECONDS = 15.0
KETTU_PAIR_TTL_SECONDS = 90.0


class KettuRuntimeService(WorkspaceRuntimeService):
    """Kettu Web 工作台 Runtime：通用 runtime + Kettu adapter + 一次性配对。"""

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
        adapter = KettuWorkspaceAdapter(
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
            state_dir_name=KETTU_STATE_DIR_NAME,
        )
        self._pair_guard = threading.Lock()
        self._pair_locks: dict[tuple[str, str], threading.Lock] = {}
        self._pair_processes: dict[tuple[str, str], dict[str, Any]] = {}
        self._pair_capture_timeout_seconds = KETTU_PAIR_CAPTURE_TIMEOUT_SECONDS
        self._pair_ttl_seconds = KETTU_PAIR_TTL_SECONDS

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
        """按当前有效归属和 active Profile 授权，HTTP/WS 代理与刷新校验共用。"""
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
        redact_startup_failure: bool = False,
    ) -> dict[str, Any]:
        linux_user = self._linux_user(config, group_key)
        resolved_key = runtime_key or self._runtime_key(scope, user_id, linux_user)
        try:
            return super()._start_runtime(
                user_id,
                group_key,
                config,
                workspace=workspace,
                scope=scope,
                runtime_key=resolved_key,
                redact_startup_failure=redact_startup_failure,
            )
        except Exception:
            try:
                identity = resolve_linux_identity(linux_user, self._passwd_lookup)
                runtime_owner = linux_user if scope == "shared" else user_id
                config_dir = self.adapter.config_dir(identity, runtime_owner)
                kettu_injection.restore_kettu_injections(
                    config_dir, uid=identity.uid, gid=identity.gid
                )
            except Exception:
                logger.warning(
                    "Kettu Runtime 启动失败后恢复托管注入失败 runtime=%s",
                    resolved_key,
                    exc_info=True,
                )
            raise

    # -- 一次性配对 --

    def _pair_lock_for(self, key: tuple[str, str]) -> threading.Lock:
        with self._pair_guard:
            lock = self._pair_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._pair_locks[key] = lock
            return lock

    def _pair_state(
        self, user_id: str, scope: str
    ) -> tuple[str, str, dict[str, Any]]:
        """解析已授权 runtime 状态（必要时启动），返回 (linux_user, runtime_key, state)。"""
        target = self.require_runtime_target(user_id, scope=scope, touch=True)
        if target is None:
            self.ensure_running(user_id, scope=scope)
            target = self.require_runtime_target(user_id, scope=scope, touch=True)
        if target is None:
            raise ValidationError("Kettu 工作台未运行，请从工作台入口重新进入")
        with self._lock:
            group_key = self._access.actor_group_key(user_id, required=True)
            config = self._group_config(group_key)
            linux_user = self._linux_user(config, group_key)
            runtime_key = self._runtime_key(scope, user_id, linux_user)
            state = self._read_state(scope, runtime_key)
            if state is None:
                raise ValidationError("Kettu 工作台未运行，请从工作台入口重新进入")
            return linux_user, runtime_key, state

    def _cleanup_pair_entry(
        self, pair_key: tuple[str, str], *, grace_seconds: float = 2.0
    ) -> None:
        with self._pair_guard:
            entry = self._pair_processes.pop(pair_key, None)
        if entry is None:
            return
        timer = entry.get("timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        log_path = entry.get("log_path")
        if log_path:
            try:
                Path(str(log_path)).unlink(missing_ok=True)
            except OSError:
                pass
        process = entry.get("process")
        pid = int(getattr(process, "pid", 0) or 0)
        if pid > 0 and process is not None and process.poll() is None:
            try:
                # 不传 mark：pair 进程与 daemon 使用同一 runtime 标记，传 mark 会误杀 daemon。
                self._terminate_pid(pid, grace_seconds=grace_seconds, mark=None)
            except Exception:
                logger.warning(
                    "Kettu 配对进程清理失败 pid=%s pair=%s", pid, pair_key, exc_info=True
                )

    def _cleanup_pair_for_runtime(self, scope: str, runtime_key: str) -> None:
        self._cleanup_pair_entry((scope, runtime_key), grace_seconds=2.0)

    def _expire_pair_process(
        self, pair_key: tuple[str, str], pid: int
    ) -> None:
        with self._pair_guard:
            entry = self._pair_processes.get(pair_key)
            if entry is None:
                return
            process = entry.get("process")
            if int(getattr(process, "pid", 0) or 0) != pid:
                return
        logger.info(
            "Kettu 配对进程超过 %ss 未完成配对，执行清理 pair=%s pid=%s",
            self._pair_ttl_seconds,
            pair_key,
            pid,
        )
        self._cleanup_pair_entry(pair_key, grace_seconds=1.0)

    @staticmethod
    def _read_text_quietly(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def pair_payload(self, user_id: str, *, scope: str = WORKSPACE_SCOPE_PERSONAL) -> str:
        """按实例串行拉起一次性 ``kettu pair --link --yes``，返回配对 payload。

        payload 只返回给调用方（引导页同源请求），不写日志、不落状态 API。
        """
        normalized_user = self._require_user_id(user_id)
        normalized_scope = normalize_workspace_scope(scope)
        linux_user, runtime_key, state = self._pair_state(normalized_user, normalized_scope)
        pair_key = (normalized_scope, runtime_key)
        lock = self._pair_lock_for(pair_key)
        with lock:
            with self._pair_guard:
                existing = self._pair_processes.get(pair_key)
            if existing is not None:
                process = existing.get("process")
                if process is not None and process.poll() is None:
                    payload = str(existing.get("payload") or "")
                    if payload:
                        return payload
                self._cleanup_pair_entry(pair_key, grace_seconds=1.0)

            identity = resolve_linux_identity(linux_user, self._passwd_lookup)
            runtime_owner = linux_user if normalized_scope == WORKSPACE_SCOPE_SHARED else normalized_user
            config_dir = resolve_kettu_config_dir(identity, runtime_owner)
            try:
                port = int(state.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            mark = process_tree.runtime_mark_value(normalized_scope, runtime_key)
            pair_log_dir = self.paths.run_dir / KETTU_STATE_DIR_NAME
            pair_log_dir.mkdir(parents=True, exist_ok=True)
            try:
                pair_log_dir.chmod(0o700)
            except OSError:
                pass
            log_path = pair_log_dir / f".pair-{uuid.uuid4().hex}.log"
            plan = self.adapter.build_pair_plan(
                identity=identity,
                runtime_owner=runtime_owner,
                scope=normalized_scope,
                runtime_key=runtime_key,
                port=port,
                log_path=log_path,
            )
            plan.env[self.adapter.mark_env] = mark
            try:
                process = self._launcher.start(
                    command=plan.command,
                    env=plan.env,
                    cwd=identity.home if identity.home.is_dir() else config_dir,
                    log_path=log_path,
                    identity=identity,
                )
            except Exception:
                try:
                    log_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            deadline = time.monotonic() + self._pair_capture_timeout_seconds
            payload: str | None = None
            tail = ""
            while True:
                tail = self._read_text_quietly(log_path)
                payload = extract_kettu_pair_payload(tail)
                if payload:
                    break
                if process.poll() is not None:
                    payload = extract_kettu_pair_payload(tail)
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass
            if not payload:
                try:
                    self._terminate_pid(process.pid, grace_seconds=2.0, mark=None)
                except Exception:
                    logger.warning(
                        "Kettu 配对失败后回收进程失败 pid=%s", process.pid, exc_info=True
                    )
                exit_code = process.poll()
                redacted_tail = redact_kettu_secrets(tail)[-500:].strip()
                if exit_code is not None:
                    raise ValidationError(
                        "Kettu 配对进程提前退出（exit=%s）；请确认 Kettu 已安装、"
                        "已启用且可执行命令正确%s"
                        % (exit_code, f"：{redacted_tail}" if redacted_tail else "")
                    )
                raise ValidationError(
                    f"Kettu 配对进程在 {self._pair_capture_timeout_seconds:.0f} 秒内"
                    "未输出配对链接，请稍后重试"
                )
            entry: dict[str, Any] = {
                "process": process,
                "payload": payload,
                "log_path": None,
            }
            timer = threading.Timer(
                self._pair_ttl_seconds,
                self._expire_pair_process,
                args=(pair_key, int(process.pid)),
            )
            timer.daemon = True
            entry["timer"] = timer
            with self._pair_guard:
                self._pair_processes[pair_key] = entry
            timer.start()
            logger.info(
                "Kettu 一次性配对已就绪 scope=%s runtime=%s pid=%s",
                normalized_scope,
                runtime_key,
                process.pid,
            )
            return payload

    # -- 引导页公钥与版本检查 --

    def instance_public_key(
        self, user_id: str, *, scope: str = WORKSPACE_SCOPE_PERSONAL
    ) -> dict[str, str] | None:
        """返回目标 runtime 的非敏感实例公钥（引导页判断是否已配对）。"""
        normalized_user = self._require_user_id(user_id)
        normalized_scope = normalize_workspace_scope(scope)
        with self._lock:
            runtime_key, _ = self._resolve_runtime_key(normalized_user, normalized_scope, None)
            state = self._read_state(normalized_scope, runtime_key)
            if not state:
                return None
            config_dir = str(state.get("config_dir") or "").strip()
            if not config_dir:
                return None
            return kettu_injection.read_kettu_identity_public_key(Path(config_dir))

    def version_status(self, actor: str) -> dict[str, Any]:
        """管理端版本/可用性检查：命令、已解析可执行文件、版本与预期校验值。"""
        require_admin_user(actor, self.admins)
        runtime_config = self._configs.runtime_config_for_runtime()
        raw_command = str(runtime_config.get("kettu_command") or DEFAULT_KETTU_COMMAND)
        try:
            command = normalize_kettu_command(raw_command)
        except ValidationError:
            command = raw_command
        enabled = bool(runtime_config.get("kettu_enabled", 1))
        binary = ""
        try:
            from agent_bridge.agent_workspace.kettu_versions import kettu_binary_from_command

            binary = kettu_binary_from_command(command)
        except ValidationError:
            binary = command.split()[0] if command.split() else ""
        binary_path = ""
        installed = False
        if binary:
            if os.sep in binary:
                candidate = Path(binary)
                binary_path = str(candidate)
                installed = candidate.is_file() and os.access(candidate, os.X_OK)
            else:
                resolved = shutil.which(binary)
                binary_path = resolved or ""
                installed = bool(resolved)
        version = ""
        if installed and binary_path:
            try:
                completed = subprocess.run(
                    [binary_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                output = (completed.stdout or completed.stderr or "").strip()
                if output:
                    version = redact_kettu_secrets(output.splitlines()[0])[:120]
            except (OSError, subprocess.SubprocessError):
                version = ""
        return {
            "enabled": enabled,
            "command": command,
            "binary": binary,
            "binary_path": binary_path,
            "installed": installed,
            "available": installed and enabled,
            "version": version,
            "expected_version": KETTU_VERSION,
            "expected_sha256": {
                "linux-x64": KETTU_DAEMON_LINUX_X64_SHA256,
                "linux-arm64": KETTU_DAEMON_LINUX_ARM64_SHA256,
            },
            "port_base": KETTU_PORT_BASE,
        }

    # -- 停止与清理 --

    def _stop_state(self, state: dict[str, Any], scope: str, runtime_key: str) -> bool:
        self._cleanup_pair_for_runtime(scope, runtime_key)
        return super()._stop_state(state, scope, runtime_key)

    def web_command(self) -> str:
        """当前生效的 Kettu 启动命令模板（管理端展示用）。"""
        return normalize_kettu_command(
            str(self._configs.runtime_config_for_runtime().get("kettu_command") or "")
        )

    def shutdown_pair_processes(self) -> None:
        """清理本服务跟踪的全部配对进程（测试/收尾使用）。"""
        with self._pair_guard:
            keys = list(self._pair_processes)
        for key in keys:
            self._cleanup_pair_entry(key, grace_seconds=1.0)

