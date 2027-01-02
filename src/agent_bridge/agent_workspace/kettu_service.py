"""Kettu 工作台 Runtime 服务。

通用进程托管与代理路由由 :class:`WorkspaceRuntimeService` 承担；本模块只补充
Kettu 特有的几点：

- 一次性非交互配对：按 ``(scope, runtime_key)`` 加锁拉起驻留型
  ``kettu pair --link --yes``，通过有界管道逐行读取并严格校验 payload，私有
  进程输出绝不返回、不落日志；共享实例同时只允许同一发起用户读取配对 payload，
  其他用户并发请求返回 409；
- 根导航引导页所需的实例公钥读取（X25519 私钥在服务端派生公钥）；
- 管理端版本与可用性检查（降权探测、可信可执行文件校验、关闭时不执行命令）；
- 启动失败时仅在确认进程与标记后代退出后恢复离线设置与能力平面托管注入。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import kettu_injection, process_tree, web_mode
from agent_bridge.agent_workspace.process_cleanup import RuntimeProcessController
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
    kettu_binary_from_command,
    normalize_kettu_command,
    redact_kettu_secrets,
    trusted_kettu_executable,
)
from agent_bridge.agent_workspace.launcher import (
    LinuxIdentity,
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
    ConflictError,
    NotFound,
    ValidationError,
    require_admin_user,
)

logger = logging.getLogger(__name__)

KETTU_STATE_DIR_NAME = "kettu-runtimes"
KETTU_PAIR_CAPTURE_TIMEOUT_SECONDS = 15.0
KETTU_PAIR_TTL_SECONDS = 90.0
# 单行输出上限：防止异常子进程输出无限长行占用内存；超限行整行丢弃继续排空。
_MAX_PAIR_LINE_BYTES = 8192


def _safe_pair_error(exit_code: int | None, capture_timeout: float) -> ValidationError:
    """配对失败的对外安全错误：只含退出码/超时分类，绝不回显原始进程输出。"""
    if exit_code is not None:
        return ValidationError(
            "Kettu 配对进程提前退出（exit=%s）；请确认 Kettu 已安装、已启用且可执行命令正确" % exit_code
        )
    return ValidationError(f"Kettu 配对进程在 {capture_timeout:.0f} 秒内未输出配对链接，请稍后重试")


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
        self._pair_controller = RuntimeProcessController(
            mark_env=process_tree.KETTU_PAIR_MARK_ENV, display_name="Kettu 配对"
        )
        self._pair_guard = threading.Lock()
        self._pair_locks: dict[tuple[str, str], threading.Lock] = {}
        self._pair_processes: dict[tuple[str, str], dict[str, Any]] = {}
        self._pair_capture_timeout_seconds = KETTU_PAIR_CAPTURE_TIMEOUT_SECONDS
        self._pair_ttl_seconds = KETTU_PAIR_TTL_SECONDS

    # -- 启用开关与授权 --

    def access_enabled(self) -> bool:
        runtime_config = self._configs.runtime_config_for_runtime()
        return bool(runtime_config.get("kettu_enabled", 1))

    def require_access_enabled(self) -> None:
        if not web_mode.WEB_WORKSPACE_ENABLED:
            raise ValidationError(web_mode.WEB_WORKSPACE_DISABLED_REASON)
        if not self.access_enabled():
            raise ValidationError(
                "Kettu 工作台尚未启用；请在「系统设置 › Agent 工作台 › 运行与模型」"
                "启用 Kettu 并确认已离线部署 kettu-daemon v0.2.4"
            )

    def ensure_running(
        self,
        user_id: str,
        *,
        workspace=None,
        scope: str = WORKSPACE_SCOPE_PERSONAL,
        redact_startup_failure: bool = False,
    ) -> dict[str, Any]:
        self.require_access_enabled()
        scope = normalize_workspace_scope(scope)
        with self._lock:
            if scope == WORKSPACE_SCOPE_SHARED:
                self.require_runtime_target(user_id, scope=scope, touch=False)
            return super().ensure_running(
                user_id,
                workspace=workspace,
                scope=scope,
                redact_startup_failure=redact_startup_failure,
            )

    def authorize_workspace(
        self,
        user_id: str,
        *,
        profile_key: str | None,
        scope: str = WORKSPACE_SCOPE_PERSONAL,
        directory=None,
        session_expires_at: float | None = None,
    ) -> dict[str, Any]:
        self.require_access_enabled()
        return super().authorize_workspace(
            user_id, profile_key=profile_key, scope=scope, directory=directory, session_expires_at=session_expires_at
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
        return self.websocket_snapshot(user_id, scope=scope, touch=touch)[0]

    def websocket_snapshot(self, user_id: str, *, scope: str, touch: bool = False) -> tuple[str | None, tuple]:
        """在同一把锁内复核权限并绑定进程代次，防止原端口重用。"""
        self.require_access_enabled()
        user_id = self._require_user_id(user_id)
        scope = normalize_workspace_scope(scope)
        self._require_scope_supported(scope)
        with self._lock:
            group_key = self._access.actor_group_key(user_id, required=True)
            linux_user = self._linux_user(self._group_config(group_key), group_key)
            runtime_key = self._runtime_key(scope, user_id, linux_user)
            state = self._read_state(scope, runtime_key)
            if state is None:
                return None, ()
            if (
                state.get("user_id") != runtime_key
                or state.get("scope") != scope
                or state.get("linux_user") != linux_user
                or state.get("group_key") != group_key
            ):
                raise AccessDenied("当前工作台归属或映射已变更，请从工作台入口重新进入")
            self._require_profile_read(user_id, state.get("profile_key"))
            target = self._running_target(state)
            if target is not None and touch:
                self._touch_state(scope, runtime_key)
            return target, self._runtime_generation(state)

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
        mark = process_tree.runtime_mark_value(scope, resolved_key)
        if self._runtime_has_live_processes(0, mark):
            raise ValidationError("Kettu 旧实例尚未退出，无法重写配置")
        if self._read_state(scope, resolved_key):
            raise ValidationError("Kettu 旧实例尚未清理，无法重写配置")
        identity = resolve_linux_identity(linux_user, self._passwd_lookup)
        config_dir = self.adapter.config_dir(identity, resolved_key, scope=scope)
        # 先登记恢复意图，覆盖注入期间、Popen 之前的异常和服务退出。
        self._write_state(scope, resolved_key, {
            "agent": self.adapter.slug, "scope": scope, "user_id": resolved_key,
            "group_key": group_key, "linux_user": linux_user, "config_dir": str(config_dir),
            "uid": identity.uid, "gid": identity.gid, "pid": 0, "cleanup_pending": True,
            "started_at": time.time(), "last_access_at": time.time(),
        })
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
            state = self._read_state(scope, resolved_key)
            if state and not self._runtime_has_live_processes(int(state.get("pid") or 0), mark):
                self._stop_state(state, scope, resolved_key)
            raise

    @staticmethod
    def _tail_log(log_path: Path, *, max_chars: int = 2000) -> str:
        # 截取日志尾部会丢掉 URL 前缀，无法保证能识别全部残缺的配对凭据。
        return "已隐藏，请检查服务端运行日志"

    # -- 一次性配对 --

    def _pair_lock_for(self, key: tuple[str, str]) -> threading.Lock:
        with self._pair_guard:
            lock = self._pair_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._pair_locks[key] = lock
            return lock

    def _pair_state(self, user_id: str, scope: str) -> tuple[str, str, dict[str, Any]]:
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

    @staticmethod
    def _runtime_generation(state: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
            state.get(key)
            for key in ("pid", "started_at", "config_dir", "profile_key", "port", "group_key", "linux_user")
        )

    def _revalidate_pair_under_lock(
        self,
        user_id: str,
        scope: str,
        *,
        expected_key: str,
        expected_generation: tuple[Any, ...],
    ) -> tuple[str, str, dict[str, Any], LinuxIdentity, Path]:
        """在 Runtime 锁内重新核验身份、组归属、active Profile、实例代次与目录。"""
        self.require_access_enabled()
        with self._lock:
            group_key = self._access.actor_group_key(user_id, required=True)
            config = self._group_config(group_key)
            linux_user = self._linux_user(config, group_key)
            runtime_key = self._runtime_key(scope, user_id, linux_user)
            if runtime_key != expected_key:
                raise AccessDenied("当前工作台归属或映射已变更，请从工作台入口重新进入")
            state = self._read_state(scope, runtime_key)
            if state is None:
                raise ValidationError("Kettu 工作台未运行，请从工作台入口重新进入")
            if (
                state.get("user_id") != runtime_key
                or state.get("scope") != scope
                or state.get("linux_user") != linux_user
                or state.get("group_key") != group_key
            ):
                raise AccessDenied("当前工作台归属或映射已变更，请从工作台入口重新进入")
            if self._runtime_generation(state) != expected_generation:
                raise AccessDenied("Kettu 工作台实例已变更，请从工作台入口重新进入")
            self._require_profile_read(user_id, state.get("profile_key"))
            if self._running_target(state) is None:
                raise ValidationError("Kettu 工作台未运行，请从工作台入口重新进入")
            identity = resolve_linux_identity(linux_user, self._passwd_lookup)
            runtime_owner = linux_user if scope == WORKSPACE_SCOPE_SHARED else user_id
            config_dir = resolve_kettu_config_dir(identity, runtime_owner, scope=scope)
            if str(config_dir) != str(state.get("config_dir") or ""):
                raise AccessDenied("Kettu 工作台实例目录已变更，请从工作台入口重新进入")
            return linux_user, runtime_key, state, identity, config_dir

    def _cleanup_pair_entry(
        self,
        pair_key: tuple[str, str],
        *,
        generation: str | None = None,
        grace_seconds: float = 2.0,
    ) -> None:
        with self._lock:
            self._reap_pair(pair_key, generation=generation, grace_seconds=grace_seconds)

    def _reap_pair(self, pair_key, *, generation, grace_seconds) -> None:
        with self._pair_guard:
            entry = self._pair_processes.get(pair_key)
            if entry is None:
                return
            if generation is not None and entry.get("generation") != generation:
                return
            entry["payload"] = None
        entry["cancelled"].set()
        entry["payload_event"].set()
        process = entry["process"]
        pid = process.pid
        token = entry["generation"]
        try:
            if process.poll() is None:
                self._terminate_pid(pid, grace_seconds=grace_seconds, mark=None)
            # CLI 可能先于其子进程退出。仅按独立配对标记扫孤儿，避免误杀 daemon。
            controller = self._pair_controller
            controller._terminate_pid(0, grace_seconds=grace_seconds, mark=token)
            try:
                process.wait(timeout=grace_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            if process.poll() is None or controller._alive_targets(controller._collect_runtime_pids(0, token)):
                raise OSError("进程仍存活")
            reader = entry["reader"]
            if reader.is_alive():
                reader.join(timeout=0.5)
            if reader.is_alive():
                raise OSError("管道尚未关闭")
            if entry["stream"] is not None:
                entry["stream"].close()
        except Exception:
            logger.warning("Kettu 配对子树未确认退出，保留登记重试 pid=%s", pid)
            if not entry.get("retry"):
                def retry():
                    with self._lock:
                        entry.pop("retry", None)
                        self._reap_pair(pair_key, generation=token, grace_seconds=1.0)
                timer = threading.Timer(2.0, retry)
                timer.daemon = True
                entry["retry"] = timer
                timer.start()
            return
        with self._pair_guard:
            if self._pair_processes.get(pair_key) is entry:
                self._pair_processes.pop(pair_key)
                if timer := entry.pop("retry", None):
                    timer.cancel()

    def _watch_pair(self, key, entry) -> None:
        """握手成功退出时立即回收，无须等待整个配对窗口过期。"""
        deadline = time.monotonic() + self._pair_ttl_seconds
        while not entry["cancelled"].is_set():
            if entry["process"].poll() is not None:
                self._cleanup_pair_entry(key, generation=entry["generation"])
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._expire_pair_process(key, entry["generation"])
                return
            entry["cancelled"].wait(min(0.1, remaining))

    def _cleanup_pair_for_runtime(self, scope: str, runtime_key: str) -> None:
        self._cleanup_pair_entry((scope, runtime_key), grace_seconds=2.0)

    def _expire_pair_process(self, pair_key: tuple[str, str], generation: str) -> None:
        with self._pair_guard:
            entry = self._pair_processes.get(pair_key)
            if entry is None or entry.get("generation") != generation:
                return
            pid = entry.get("pid")
        logger.info(
            "Kettu 配对进程超过 %ss 未完成配对，执行清理 pair=%s pid=%s",
            self._pair_ttl_seconds,
            pair_key,
            pid,
        )
        self._cleanup_pair_entry(pair_key, generation=generation, grace_seconds=1.0)

    def _read_pair_output(self, pair_key: tuple[str, str], entry: dict[str, Any]) -> None:
        """有界逐行读取配对输出，只保留合法 payload，不保存/不回显原始行。"""
        stream = entry.get("stream")
        try:
            if stream is None:
                return
            while True:
                chunk = stream.readline(_MAX_PAIR_LINE_BYTES + 1)
                if not chunk:
                    break
                if isinstance(chunk, bytes):
                    if len(chunk) > _MAX_PAIR_LINE_BYTES:
                        # 超长行整行丢弃并排空到换行，避免半行误匹配。
                        while chunk and not chunk.endswith(b"\n"):
                            chunk = stream.readline(_MAX_PAIR_LINE_BYTES + 1)
                        continue
                    if not chunk.endswith(b"\n"):
                        # 只接受以换行结束的完整行；EOF 截断残留不参与匹配。
                        continue
                    text = chunk.decode("utf-8", errors="replace")
                else:
                    text = str(chunk)
                    if len(text) > _MAX_PAIR_LINE_BYTES or not text.endswith("\n"):
                        continue
                payload = extract_kettu_pair_payload(text)
                if payload:
                    with self._pair_guard:
                        current = self._pair_processes.get(pair_key)
                        if current is entry and not entry["cancelled"].is_set():
                            if not entry.get("payload"):
                                entry["payload"] = payload
                            entry["payload_event"].set()
        except (OSError, ValueError):
            if not entry["cancelled"].is_set():
                logger.warning("Kettu 配对管道读取失败 pair=%s", pair_key)
        finally:
            event = entry.get("eof_event")
            if event is not None:
                event.set()

    def pair_payload(self, user_id: str, *, scope: str = WORKSPACE_SCOPE_PERSONAL, check_session=None) -> str:
        """按实例串行拉起一次性 ``kettu pair --link --yes``，返回配对 payload。

        payload 只返回给调用方（引导页同源请求），不写日志、不落状态 API。
        """
        self.require_access_enabled()
        normalized_user = self._require_user_id(user_id)
        normalized_scope = normalize_workspace_scope(scope)
        linux_user, runtime_key, state = self._pair_state(normalized_user, normalized_scope)
        expected_generation = self._runtime_generation(state)
        pair_key = (normalized_scope, runtime_key)
        lock = self._pair_lock_for(pair_key)
        with lock:
            with self._lock:
                if check_session and check_session() != normalized_user:
                    raise AccessDenied("当前登录身份已变更")
                # 获得实例配对锁后在 Runtime 锁内重新核验身份/归属/Profile/代次/目录。
                (
                    linux_user,
                    runtime_key,
                    state,
                    identity,
                    config_dir,
                ) = self._revalidate_pair_under_lock(
                    normalized_user,
                    normalized_scope,
                    expected_key=runtime_key,
                    expected_generation=expected_generation,
                )

                with self._pair_guard:
                    existing = self._pair_processes.get(pair_key)
                if existing is not None:
                    same_instance = existing["runtime_generation"] == expected_generation
                    alive = existing["process"].poll() is None
                    if same_instance and alive and existing.get("user_id") != normalized_user:
                        raise ConflictError("该 Kettu 共享工作台正在进行其他用户的配对，请稍后重试")
                    if same_instance and alive and not existing["cancelled"].is_set():
                        payload = str(existing.get("payload") or "")
                        if payload:
                            return payload
                    self._cleanup_pair_entry(
                        pair_key,
                        generation=str(existing.get("generation") or ""),
                        grace_seconds=1.0,
                    )
                    if pair_key in self._pair_processes:
                        raise ConflictError("Kettu 上一次配对尚未清理，请稍后重试")

                try:
                    port = int(state.get("port") or 0)
                except (TypeError, ValueError):
                    port = 0
                mark = process_tree.runtime_mark_value(normalized_scope, runtime_key)
                runtime_owner = linux_user if normalized_scope == WORKSPACE_SCOPE_SHARED else normalized_user
                plan = self.adapter.build_pair_plan(
                    identity=identity,
                    runtime_owner=runtime_owner,
                    scope=normalized_scope,
                    runtime_key=runtime_key,
                    port=port,
                    log_path=self._log_path(normalized_scope, runtime_key),
                )
                generation = uuid.uuid4().hex
                plan.env[self.adapter.mark_env] = mark
                plan.env[process_tree.KETTU_PAIR_MARK_ENV] = generation
                start_capture = getattr(self._launcher, "start_capture", None)
                if not callable(start_capture):
                    raise ValidationError("当前启动器不支持 Kettu 管道配对")
                process = start_capture(
                    command=plan.command,
                    env=plan.env,
                    cwd=identity.home if identity.home.is_dir() else config_dir,
                    identity=identity,
                )
                stream = getattr(process, "stdout", None)
                entry: dict[str, Any] = {
                    "generation": generation,
                    "user_id": normalized_user,
                    "scope": normalized_scope,
                    "runtime_key": runtime_key,
                    "runtime_generation": expected_generation,
                    "process": process,
                    "pid": int(getattr(process, "pid", 0) or 0),
                    "stream": stream,
                    "payload": None,
                    "payload_event": threading.Event(),
                    "eof_event": threading.Event(),
                    "cancelled": threading.Event(),
                }
                reader = threading.Thread(
                    target=self._read_pair_output,
                    args=(pair_key, entry),
                    name="kettu-pair-reader",
                    daemon=True,
                )
                entry["reader"] = reader
                # Popen 后立即登记，确保超时/停止/回收都能跟踪并清理该进程。
                with self._pair_guard:
                    self._pair_processes[pair_key] = entry
                try:
                    reader.start()
                except Exception:
                    self._cleanup_pair_entry(pair_key, generation=generation)
                    raise

            deadline = time.monotonic() + self._pair_capture_timeout_seconds
            failure_exit: int | None = None
            while not entry["cancelled"].is_set():
                payload = str(entry.get("payload") or "")
                if payload:
                    break
                exit_code = process.poll()
                if exit_code is not None:
                    entry["eof_event"].wait(timeout=0.2)
                    payload = str(entry.get("payload") or "")
                    if payload:
                        break
                    failure_exit = int(exit_code)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                entry["payload_event"].wait(timeout=min(0.05, remaining))

            payload = str(entry.get("payload") or "")
            if not payload:
                self._cleanup_pair_entry(pair_key, generation=generation, grace_seconds=1.0)
                logger.warning(
                    "Kettu 一次性配对未完成 scope=%s runtime=%s exit=%s",
                    normalized_scope,
                    runtime_key,
                    failure_exit,
                )
                raise _safe_pair_error(failure_exit, self._pair_capture_timeout_seconds)

            try:
                with self._lock:
                    if check_session and check_session() != normalized_user:
                        raise AccessDenied("当前登录身份已变更")
                    self._revalidate_pair_under_lock(
                        normalized_user,
                        normalized_scope,
                        expected_key=runtime_key,
                        expected_generation=expected_generation,
                    )
                    with self._pair_guard:
                        if self._pair_processes.get(pair_key) is not entry or entry["cancelled"].is_set():
                            raise ConflictError("Kettu 配对已取消，请重新进入")
                        if process.poll() is not None:
                            raise _safe_pair_error(process.returncode, self._pair_capture_timeout_seconds)
                        threading.Thread(
                            target=self._watch_pair,
                            args=(pair_key, entry),
                            name="kettu-pair-watch",
                            daemon=True,
                        ).start()
                    return payload
            except Exception:
                self._cleanup_pair_entry(pair_key, generation=generation)
                raise

    # -- 引导页公钥与版本检查 --

    def instance_public_key(self, user_id: str, *, scope: str = WORKSPACE_SCOPE_PERSONAL) -> dict[str, str] | None:
        """返回目标 runtime 的非敏感实例公钥（引导页判断是否已配对）。"""
        if not self.access_enabled():
            return None
        normalized_user = self._require_user_id(user_id)
        normalized_scope = normalize_workspace_scope(scope)
        with self._lock:
            runtime_key, _ = self._resolve_runtime_key(normalized_user, normalized_scope, None)
            state = self._read_state(normalized_scope, runtime_key)
            if not state or self.require_runtime_target(normalized_user, scope=normalized_scope, touch=False) is None:
                return None
            config_dir = str(state.get("config_dir") or "").strip()
            if not config_dir:
                return None
            return kettu_injection.read_kettu_identity_public_key(Path(config_dir))

    def _probe_identity(self) -> LinuxIdentity:
        """版本探测尽量使用无特权身份执行外部命令。"""
        import pwd

        if os.geteuid() == 0:
            identity = resolve_linux_identity("nobody", self._passwd_lookup)
            if identity.uid <= 0 or identity.gid <= 0:
                raise ValidationError("Kettu 版本探测无法降权")
            return identity
        entry = pwd.getpwuid(os.geteuid())
        return LinuxIdentity(entry.pw_name, entry.pw_uid, entry.pw_gid, Path(entry.pw_dir))

    def _probe_version(self, binary_path: str) -> tuple[bool, str]:
        try:
            identity = self._probe_identity()
        except (KeyError, OSError, ValidationError):
            logger.warning("Kettu 版本探测身份不可用，跳过探测")
            return False, ""
        run_once = getattr(self._launcher, "run_once", None)
        if not callable(run_once):
            run_once = PopenDshLauncher().run_once
        cwd = identity.home if identity.home.is_dir() else Path("/")
        try:
            result = run_once(
                command=[binary_path, "--version"],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(identity.home),
                },
                cwd=cwd,
                identity=identity,
                timeout_seconds=5.0,
                isolated_process_group=True,
            )
        except Exception:
            logger.warning("Kettu 版本探测执行失败 binary=%s", binary_path, exc_info=True)
            return False, ""
        output = (result.stdout or result.stderr or "").strip()
        version = ""
        if output:
            first = redact_kettu_secrets(output.splitlines()[0])
            if re.fullmatch(r"(?:kettu(?:-daemon)?\s+)?v?\d+\.\d+\.\d+(?:[-+][\w.-]+)?", first, re.I):
                version = first[:120]
        probe_ok = (not result.timed_out) and int(result.returncode) == 0
        return probe_ok, version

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
            binary = kettu_binary_from_command(command)
        except ValidationError:
            binary = ""
        binary_path = ""
        installed = False
        if binary:
            if os.sep in binary:
                candidate = Path(binary)
                if candidate.is_absolute() and trusted_kettu_executable(candidate):
                    binary_path = str(candidate)
                    installed = True
            else:
                resolved = shutil.which(binary)
                if resolved and trusted_kettu_executable(Path(resolved)):
                    binary_path = resolved
                    installed = True
        probe_ok = False
        version = ""
        # 关闭时绝不执行外部命令。
        if enabled and installed and binary_path:
            probe_ok, version = self._probe_version(binary_path)
        version_matched = bool(
            probe_ok
            and version
            and re.search(rf"^(?:kettu(?:-daemon)?\s+)?v?{re.escape(KETTU_VERSION)}(?:\s|$)", version, re.I)
        )
        return {
            "enabled": enabled,
            "command": command,
            "binary": binary,
            "binary_path": binary_path,
            "installed": installed,
            "probe_ok": probe_ok,
            "version_matched": version_matched,
            "archive_verified": False,
            "available": bool(enabled and installed and probe_ok and version_matched),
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
        if (scope, runtime_key) in self._pair_processes:
            return False
        return super()._stop_state(state, scope, runtime_key)

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            self.shutdown_pair_processes()
            return super().stop_all()

    def stop(self) -> None:
        super().stop()
        with self._lock:
            self.shutdown_pair_processes()

    def web_command(self) -> str:
        """当前生效的 Kettu 启动命令模板（管理端展示用）。"""
        return normalize_kettu_command(str(self._configs.runtime_config_for_runtime().get("kettu_command") or ""))

    def shutdown_pair_processes(self) -> None:
        """清理本服务跟踪的全部配对进程（测试/停止/收尾使用）。"""
        with self._pair_guard:
            keys = [(key, item["generation"]) for key, item in self._pair_processes.items()]
        for key, generation in keys:
            self._cleanup_pair_entry(key, generation=generation, grace_seconds=1.0)
