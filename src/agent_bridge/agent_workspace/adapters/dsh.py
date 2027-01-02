"""DSH 工作台 adapter：把 DSH 特有的启动与注入翻译成通用 runtime 的启动计划。

通用 runtime（:mod:`agent_bridge.agent_workspace.service`）负责进程、端口、
状态文件与回收；本模块只保留 DSH 真正的差异：

- 启动命令模板（``{port}`` / ``{patch}`` 占位符）；
- 插件首装（必须先于 web 进程，装在目标 Linux 用户身份下）；
- 模型接入（``--patch`` 覆盖层，不写 ``settings.yaml``）；
- 能力平面注入（``--patch`` 覆盖文件）；
- 首访鉴权入口（``dsh web: …?token=…`` 横幅捕获与轮换刷新）。

DSH 的配置目录、共享语义、空闲回收与 capability 记账全部由通用 runtime 承担，
本 PR 不改变 DSH 的任何外部行为。
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shlex
import signal
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent_bridge.agent_workspace import ai_vision, process_tree
from agent_bridge.agent_workspace.adapter import WorkspaceLaunchPlan
from agent_bridge.agent_workspace.capability import WorkspaceSelection
from agent_bridge.agent_workspace.scopes import WORKSPACE_SCOPE_PERSONAL
from agent_bridge.agent_workspace.launcher import (
    LinuxIdentity,
    RunCommandResult,
    ensure_user_config_dir,
)
from agent_bridge.agent_workspace.cookies import dsh_session_cookie_name
from agent_bridge.agent_workspace.scopes import WORKSPACE_SCOPE_SHARED
from agent_bridge.core.config import managed_subprocess_trust_env
from agent_bridge.core.domain import ValidationError
from agent_bridge.dsh import injection
from agent_bridge.dsh import plugins
from agent_bridge.dsh.agent_runtime import dsh_binary_from_command
from agent_bridge.dsh.merge_diagnostics import safe_errno
from agent_bridge.dsh.workspace import (
    WORKSPACE_PROXY_PREFIX,
    WORKSPACE_PROXY_SHARED_PREFIX,
    build_mcp_overlay,
    ensure_owner as ensure_overlay_owner,
    mcp_overlay_path as workspace_overlay_path,
    remove_mcp_overlay,
    write_mcp_overlay,
)

logger = logging.getLogger(__name__)

# DSH Web 默认绑定回环：工作站台只能经站内代理访问。
DSH_HOST = "127.0.0.1"
DSH_PORT_BASE = 48400
DSH_MAX_INSTANCES = 50
DSH_STARTUP_TIMEOUT_SECONDS = 60.0
DSH_STOP_GRACE_SECONDS = 5.0

# 单个插件安装（含 npm/pnpm 下载）的最长等待；超时按失败处理、下次启动重试。
PLUGIN_INSTALL_TIMEOUT_SECONDS = 240.0
# 一次 runtime 启动内插件安装的总预算。
PLUGIN_INSTALL_TOTAL_BUDGET_SECONDS = 600.0
# 清理受管 profile 残留 pnpm 进程时 SIGTERM 的等待上限。
PLUGIN_STALE_PROCESS_GRACE_SECONDS = 2.0

# DSH 启动横幅：``dsh web: http://127.0.0.1:<port>/?token=<launch-token>``（可能附带 LAN 地址）
_DSH_WEB_URL_RE = re.compile(r"dsh web:\s*(?P<url>https?://[^\s()]+)")


def _service_module():
    """解析 ``agent_bridge.dsh.service`` 模块（延迟导入，避免循环依赖）。"""
    from importlib import import_module

    return import_module("agent_bridge.dsh.service")


class DshWorkspaceAdapter:
    """DSH Web 的 workspace adapter。"""

    plugin_profile = plugins.PLUGIN_PROFILE
    slug = "dsh"
    display_name = "DeepSeek Harness"
    personal_proxy_prefix = WORKSPACE_PROXY_PREFIX
    shared_proxy_prefix = WORKSPACE_PROXY_SHARED_PREFIX
    mark_env = process_tree.RUNTIME_MARK_ENV
    port_base = DSH_PORT_BASE
    port_pool_size = DSH_MAX_INSTANCES
    startup_timeout_seconds = DSH_STARTUP_TIMEOUT_SECONDS
    stop_grace_seconds = DSH_STOP_GRACE_SECONDS
    #: 就绪探测路径。通用 runtime 的 ``_probe_port`` 直接读该属性，
    #: 缺失会在探测里抛 AttributeError 并被吞成 False，导致永远等不到就绪。
    probe_path = "/"
    #: AI Vision 接入作用域：标记文件与 ``aiv connect dsh --profiles`` 的 profile 列表。
    ai_vision_block_key = "web"
    ai_vision_profiles: tuple[str, ...] = ("web",)

    def __init__(
        self,
        *,
        configs,
        launcher=None,
        passwd_lookup=None,
        mcp_url: str,
        memory=None,
        paths=None,
        workspace_merge=None,
    ) -> None:
        self._configs = configs
        self._launcher = launcher
        self._passwd_lookup = passwd_lookup
        self.mcp_url = mcp_url
        self._memory = memory
        self._paths = paths
        self._workspace_merge = workspace_merge

    def supports_scope(self, scope: str) -> bool:
        return True

    def config_dir(
        self, identity: LinuxIdentity, runtime_owner: str, *, scope: str = "personal"
    ) -> Path:
        """``<linux home>/.config/dsh/<business-user>/``（共享时 owner 即 Linux 用户）。"""
        if self._workspace_merge is not None:
            migrated = self._workspace_merge.profile_override(identity, runtime_owner)
            if migrated is not None:
                return migrated
        return ensure_user_config_dir(
            identity, ".config", "dsh", owner_name=runtime_owner
        )

    def plugin_specs(self) -> list[str]:
        """本 adapter、安装前需要就位的受管插件名单。"""
        return plugins.read_plugin_list()

    def build_launch_plan(
        self,
        *,
        identity: LinuxIdentity,
        runtime_owner: str,
        scope: str,
        runtime_key: str,
        port: int,
        workspace: WorkspaceSelection | None,
        model_binding: dict[str, Any],
        log_path: Path,
    ) -> WorkspaceLaunchPlan:
        config_dir = self.config_dir(identity, runtime_owner)
        runtime_config = self._configs.runtime_config_for_runtime()
        overlay_path = self._write_workspace_overlay(
            config_dir, identity, runtime_owner, workspace
        )
        env = self._build_env(
            identity,
            config_dir,
            model_binding,
            mark=process_tree.runtime_mark_value(scope, runtime_key),
        )
        dsh_binary = dsh_binary_from_command(str(runtime_config.get("web_command") or ""))
        # 插件必须先于 web 进程安装完毕：运行中的 DSH 不会热加载 profile 变更，
        # 后装插件只会在下次重启后出现（首访竞态）。
        merge = self._workspace_merge
        unified = merge is not None and merge.use_union(identity, runtime_owner, scope)
        specs = self.plugin_specs()
        if unified:
            specs = list(dict.fromkeys(specs + plugins.read_bot_plugin_list()))
        trace = merge.candidate_trace(identity, runtime_owner, scope) if unified else None
        if trace is not None:
            trace.enter("candidate_plugins", "candidate_plugins_failed")
        with plugins.candidate_install_diagnostics(trace) if trace is not None else nullcontext():
            failures = self._install_plugins(
                runtime_owner,
                identity=identity,
                config_dir=config_dir,
                dsh_binary=dsh_binary,
                specs=specs,
            )
        if unified and failures:
            if trace is not None:
                from agent_bridge.agent_workspace.service import WorkspaceStartupError

                raise WorkspaceStartupError("candidate_plugins_failed")
            raise ValidationError("DSH 插件并集未安装成功，请检查 npm 源后重试")
        if trace is not None:
            trace.enter("candidate_start", "candidate_start_failed")
        relocation_overlay = merge.prepare_projection(config_dir, identity) if unified else None
        completion_overlay = None
        if self.slug == "dsh" and scope == WORKSPACE_SCOPE_PERSONAL:
            module = Path(injection.__file__).with_name("completion_client") / "host.mjs"
            completion_overlay = injection.write_overlay(
                config_dir / "agent-bridge-completion.patch.yml",
                [{"insert": [{"id": "agent-bridge-completion", "name": module.as_uri()}]}],
                uid=identity.uid, gid=identity.gid,
            )
        # 模型覆盖必须在插件安装之后读取生效配置：首装会初始化 web profile。
        model_overlay_path = self._write_model_overlay(
            config_dir,
            identity,
            model_binding,
            env=env,
            dsh_binary=dsh_binary,
        )
        memory_overlay = None
        if self._memory is not None:
            env, memory_overlay = self._memory.prepare(
                config_dir=config_dir, identity=identity, workspace=workspace, env=env,
                mcp_url=self.mcp_url, harness="dsh", launcher=self._launcher,
            )
        self._sync_ai_vision(
            identity=identity,
            config_dir=config_dir,
            binary_hint=dsh_binary,
            label=runtime_owner,
        )
        command = build_dsh_command(
            str(runtime_config.get("web_command") or ""),
            port,
            patch_paths=[
                path for path in (
                    model_overlay_path, overlay_path, memory_overlay, relocation_overlay, completion_overlay,
                ) if path is not None
            ],
        )
        return WorkspaceLaunchPlan(
            command=command,
            env=env,
            log_path=log_path,
            startup_timeout_seconds=DSH_STARTUP_TIMEOUT_SECONDS,
            probe_path="/",
            display_name=self.display_name,
        )

    def probe_auth(self, state: dict[str, Any]) -> dict[str, str]:
        """DSH 不启用密码，探测不带凭据。

        DSH 的鉴权是启动 token 换会话 Cookie，探测路径无需也不应携带凭据。
        """
        return {}

    def blocked_paths(self) -> tuple[str, ...]:
        """DSH 不需要拦截任何上游路径。"""
        return ()

    def needs_proxy_auth(self) -> bool:
        """DSH 走根导航的 token 换取流程，不需要逐请求鉴权。"""
        return False

    def filter_request_cookies(
        self, cookie_header: str | None, *, authority: str
    ) -> str | None:
        """收敛发往 DSH 的 Cookie：只保留 DSH 自己需要的部分。

        浏览器会把 Agent Bridge 域下的全部 Cookie 送来（``agent_bridge_admin``、
        PostHog 等），它们与 DSH 无关，不透传给上游。保留的范围：

        - 当前 authority 的 ``dsh-auth-<hash>`` 会话 Cookie——其他端口的旧会话
          Cookie 名称不同，对本目标永远无效；
        - 其余 ``dsh-`` 前缀的应用 Cookie。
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

    def on_stopped(self, state: dict[str, Any], *, scope: str, runtime_key: str) -> None:
        # 共享 runtime 停止后移除能力平面覆盖文件，避免下次按需启动带着死 token。
        if scope == WORKSPACE_SCOPE_SHARED:
            config_dir = str(state.get("config_dir") or "")
            if config_dir:
                remove_mcp_overlay(workspace_overlay_path(Path(config_dir)))

    def _sync_ai_vision(
        self,
        *,
        identity: LinuxIdentity,
        config_dir: Path,
        binary_hint: str = "",
        label: str = "",
    ) -> None:
        """按管理员配置准备 AI Vision 接入（按需执行，失败不阻塞启动）。"""
        ai_vision.ensure_for_configs(
            configs=self._configs,
            launcher=self._launcher,
            agent=self.slug,
            block_key=self.ai_vision_block_key,
            profiles=self.ai_vision_profiles,
            identity=identity,
            config_dir=config_dir,
            binary_hint=binary_hint,
            label=label or identity.user,
        )

    # -- 插件首装 --

    def _plugin_env(self, identity: LinuxIdentity, config_dir: Path) -> dict[str, str]:
        """插件安装进程环境：与 web 进程同源，但不携带 API Key。"""
        env = os.environ.copy()
        env["HOME"] = str(identity.home)
        env["USER"] = identity.user
        env["LOGNAME"] = identity.user
        env["DSH_HOME"] = str(config_dir)
        env.update(
            managed_subprocess_trust_env(
                self._paths,
                base_env=env,
                bundle_dir=config_dir,
                target_uid=identity.uid,
                target_gid=identity.gid,
            )
        )
        return env

    def _run_dsh_plugin_command(
        self,
        runner,
        *,
        user_id: str,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
    ) -> RunCommandResult | None:
        """执行一条一次性 dsh 插件命令；进程异常时返回 None（已记日志）。"""
        try:
            return runner(
                command=command,
                env=env,
                cwd=cwd,
                identity=identity,
                timeout_seconds=PLUGIN_INSTALL_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            trace = plugins.candidate_install_trace()
            if trace is not None:
                trace.plugin_failed("plugin_command_failed", error=safe_errno(exc))
            plugins.log_install_detail(logger, logging.ERROR,
                "DSH 插件命令异常 user=%s command=%s 原因=%s", user_id, command[1:], exc
            )
            return None

    def _write_plugin_marker(
        self,
        config_dir: Path,
        marker_path: Path,
        specs: list[str],
        identity: LinuxIdentity,
    ) -> None:
        plugins.write_installed_specs(config_dir, specs)
        try:
            marker_path.chmod(0o600)
        except OSError:
            plugins.log_install_detail(logger, logging.WARNING, "DSH 插件 marker chmod 失败 path=%s", marker_path)
        plugins.ensure_marker_owner(marker_path, uid=identity.uid, gid=identity.gid)

    @staticmethod
    def _plugin_pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # EPERM：进程存在但无权限探测，按存活处理。
            return True
        except OSError as exc:
            # 仅 ESRCH 表示进程不存在；其余错误按存活处理，避免误删运行中的文件。
            return exc.errno != errno.ESRCH
        return True

    @classmethod
    def _plugin_pid_active(cls, pid: int) -> bool:
        return cls._plugin_pid_alive(pid) and not process_tree.process_is_zombie(pid)

    def _invalidate_plugin_state(self, state_path: Path, *, user_id: str) -> None:
        try:
            state_path.unlink(missing_ok=True)
        except OSError as exc:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件状态文件删除失败 path=%s user=%s 原因=%s",
                state_path,
                user_id,
                exc,
            )

    def _terminate_plugin_processes(self, pids: set[int]) -> set[int]:
        """终止已限定的残留 pnpm 进程（SIGTERM→SIGKILL），返回仍存活的 pid。"""
        targets = process_tree.discard_own_process(set(pids))
        if not targets:
            return set()
        for pid in sorted(targets):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + PLUGIN_STALE_PROCESS_GRACE_SECONDS
        while time.monotonic() < deadline and any(
            self._plugin_pid_active(pid) for pid in targets
        ):
            time.sleep(0.05)
        alive = {pid for pid in targets if self._plugin_pid_active(pid)}
        if alive:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件残留 pnpm 进程 SIGTERM 后未退出，升级为 SIGKILL pids=%s",
                sorted(alive),
            )
            for pid in sorted(alive):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            deadline = time.monotonic() + PLUGIN_STALE_PROCESS_GRACE_SECONDS
            while time.monotonic() < deadline and any(
                self._plugin_pid_active(pid) for pid in alive
            ):
                time.sleep(0.05)
        return {pid for pid in targets if self._plugin_pid_active(pid)}

    def _cleanup_profile_pnpm_processes(
        self, user_id: str, *, profile_dir: Path, identity: LinuxIdentity
    ) -> set[int]:
        """清理命令行引用本受管 profile 的残留 pnpm 进程；返回未清理掉的 pid。"""
        pids = process_tree.pnpm_processes_for_path(profile_dir, uid=identity.uid)
        if not pids:
            return set()
        plugins.log_install_detail(logger, logging.WARNING,
            "检测到引用受管 profile 的残留 pnpm 进程，开始清理 user=%s profile=%s pids=%s",
            user_id,
            profile_dir,
            sorted(pids),
        )
        survivors = self._terminate_plugin_processes(pids)
        if survivors:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件残留 pnpm 进程清理后仍存活 user=%s profile=%s pids=%s",
                user_id,
                profile_dir,
                sorted(survivors),
            )
        return survivors

    def _reset_managed_profile(
        self,
        user_id: str,
        *,
        identity: LinuxIdentity,
        config_dir: Path,
        profile_dir: Path,
    ) -> tuple[bool, list[str]]:
        """清理受管 profile 的旧依赖/锁文件；返回 ``(是否全部完成, 已清理项)``。"""
        survivors = self._cleanup_profile_pnpm_processes(
            user_id, profile_dir=profile_dir, identity=identity
        )
        if survivors:
            return False, []
        deps = plugins.remove_managed_profile_dependencies(config_dir, profile_dir)
        labels = list(deps.removed)
        if not deps.ok:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件恢复：受管 profile 依赖清理未完成 user=%s profile=%s 已清理=%s 失败=%s",
                user_id,
                profile_dir,
                ",".join(labels) or "(无)",
                ",".join(deps.failed),
            )
            return False, labels
        locks = plugins.clear_plugin_install_locks(profile_dir)
        labels.extend(locks.removed)
        if not locks.ok:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件恢复：受管 profile 安装锁清理未完成 user=%s profile=%s 已清理=%s 失败=%s",
                user_id,
                profile_dir,
                ",".join(labels) or "(无)",
                ",".join(locks.failed),
            )
            return False, labels
        plugins.log_install_detail(logger, logging.WARNING,
            "DSH 插件恢复：已清理受管 profile 残留 user=%s profile=%s 清理项=%s",
            user_id,
            profile_dir,
            ",".join(labels) or "(无)",
        )
        return True, labels

    def _install_plugins(
        self,
        user_id: str,
        *,
        identity: LinuxIdentity,
        config_dir: Path,
        dsh_binary: str,
        specs: list[str],
    ) -> list[plugins.PluginInstallFailure]:
        """在 web 进程启动前按名单补装插件（幂等、可断点续装、指纹跳过）。

        返回本次安装中失败条目的诊断；失败/超时仍不阻塞启动、不写成功指纹，
        下次启动自动重试。仅当 pnpm 报出受管 profile 可恢复的旧目录冲突
        （ERR_PNPM_EEXIST）、发现遗留安装锁，或标记/指纹与实际安装版本不符时，
        清理受管 profile 的旧依赖并重装；其他失败保持下次启动重试语义。
        """
        failures: list[plugins.PluginInstallFailure] = []
        trace = plugins.candidate_install_trace()
        if not specs:
            return failures
        runner = getattr(self._launcher, "run_once", None)
        if runner is None:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件安装跳过：当前 launcher 不支持一次性命令 user=%s", user_id
            )
            return failures
        # 预算上限可由 ``agent_bridge.dsh.service`` 模块级常量覆盖（既有用例据此
        # 模拟预算耗尽）；默认取本模块常量。
        total_budget = getattr(
            _service_module(), "PLUGIN_INSTALL_TOTAL_BUDGET_SECONDS", None
        )
        if total_budget is None:
            total_budget = PLUGIN_INSTALL_TOTAL_BUDGET_SECONDS
        fingerprint = plugins.compute_plugin_fingerprint(specs)
        state_path = plugins.plugin_state_path(config_dir)
        plugin_state = plugins.read_plugin_state(config_dir)
        profile_dir = plugins.profile_dir_for(config_dir, self.plugin_profile)
        marker_path = plugins.plugin_marker_path(config_dir)
        state_hit = plugin_state is not None and plugin_state.get("fingerprint") == fingerprint
        marker_complete = set(specs) <= set(plugins.read_installed_specs(config_dir))
        integrity_issues = plugins.installed_version_mismatches(profile_dir, specs)
        if state_hit and marker_complete and not integrity_issues:
            plugins.log_install_detail(logger, logging.INFO,
                "DSH 插件依赖未变化，跳过安装 user=%s config_dir=%s fingerprint=%s",
                user_id,
                config_dir,
                fingerprint[:19],
            )
            return failures
        if state_hit:
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件依赖指纹命中但安装校验未通过，将清理受管 profile 后重装 user=%s config_dir=%s marker_complete=%s issues=%s",
                user_id,
                config_dir,
                marker_complete,
                ",".join(
                    f"{package}:{actual}!={expected}"
                    for package, actual, expected in integrity_issues
                )
                or "(无)",
            )
        plugins.log_install_detail(logger, logging.INFO,
            "DSH 插件依赖发生变化，开始安装 user=%s config_dir=%s count=%d",
            user_id,
            config_dir,
            len(specs),
        )
        env = self._plugin_env(identity, config_dir)
        cwd = identity.home if identity.home.is_dir() else config_dir
        budget_deadline = time.monotonic() + total_budget
        recovery_used = False

        def reset_profile(reason: str) -> tuple[bool, list[str]]:
            ok, labels = self._reset_managed_profile(
                user_id,
                identity=identity,
                config_dir=config_dir,
                profile_dir=profile_dir,
            )
            # 清理会移除或可能已部分移除 node_modules；不再信任旧 marker 与指纹。
            self._invalidate_plugin_state(state_path, user_id=user_id)
            self._write_plugin_marker(config_dir, marker_path, [], identity)
            if ok:
                plugins.log_install_detail(logger, logging.WARNING,
                    "DSH 插件恢复清理完成 reason=%s user=%s profile=%s 清理项=%s",
                    reason,
                    user_id,
                    profile_dir,
                    ",".join(labels) or "(无)",
                )
            else:
                plugins.log_install_detail(logger, logging.WARNING,
                    "DSH 插件恢复清理未完成 reason=%s user=%s profile=%s 已清理=%s",
                    reason,
                    user_id,
                    profile_dir,
                    ",".join(labels) or "(无)",
                )
            return ok, labels

        # 遗留安装锁会阻塞后续 dsh 插件命令；指纹命中但实际安装校验失败也需重建。
        had_lock = plugins.has_plugin_install_lock(profile_dir)
        if had_lock or state_hit:
            reasons = []
            if had_lock:
                reasons.append("install_lock")
            if state_hit:
                reasons.append("fingerprint_integrity")
            recovery_used = True
            ok, _labels = reset_profile("+".join(reasons))
            if not ok:
                if trace is not None:
                    trace.plugin_failed("plugin_cleanup_failed")
                failures.append(
                    plugins.PluginInstallFailure(
                        spec=specs[0],
                        exit_code=-1,
                        output="stale plugin install lock or profile busy",
                        kind="lock_failed",
                    )
                )
                plugins.log_install_detail(logger, logging.WARNING,
                    "DSH 插件安装前恢复清理失败，跳过本次安装且不写成功指纹 user=%s profile=%s",
                    user_id,
                    profile_dir,
                )
                return failures
        # profile 模板（package.json + pnpm-workspace.yaml）由 dsh 在首次插件
        # 命令时生成；先落初始化，才能在其上写构建策略声明。
        if not (profile_dir / "package.json").exists():
            init = self._run_dsh_plugin_command(
                runner,
                user_id=user_id,
                command=plugins.build_profile_install_command(dsh_binary, profile=self.plugin_profile),
                env=env,
                cwd=cwd,
                identity=identity,
            )
            if init is None or init.returncode != 0:
                if trace is not None and init is not None:
                    trace.plugin_failed("plugin_init_failed", result=init)
                plugins.log_install_detail(logger, logging.WARNING,
                    "DSH profile 初始化失败 user=%s profile=%s exit=%s（继续尝试插件安装）",
                    user_id,
                    profile_dir,
                    init.returncode if init is not None else "-",
                )
        plugins.ensure_build_blocks(profile_dir)
        installed = plugins.read_installed_specs(config_dir)
        succeeded: list[str] = list(installed)
        attempted = 0
        while True:
            pending = [spec for spec in specs if spec not in succeeded]
            if pending:
                restart = False
                for spec in pending:
                    if time.monotonic() >= budget_deadline:
                        if trace is not None:
                            trace.plugin_failed("plugin_budget_exceeded")
                        plugins.log_install_detail(logger, logging.WARNING,
                            "DSH 插件安装超出总预算 %.0fs，剩余条目下次启动重试 user=%s 剩余=%d",
                            total_budget,
                            user_id,
                            sum(1 for item in specs if item not in succeeded),
                        )
                        if trace is not None:
                            failures.append(plugins.PluginInstallFailure(
                                spec=spec, exit_code=-1, output="", kind="budget_exceeded",
                            ))
                        break
                    attempted += 1
                    started = time.monotonic()
                    result = self._run_dsh_plugin_command(
                        runner,
                        user_id=user_id,
                        command=plugins.build_install_command(
                            dsh_binary, spec, profile=self.plugin_profile
                        ),
                        env=env,
                        cwd=cwd,
                        identity=identity,
                    )
                    if result is None:
                        if trace is not None:
                            failures.append(plugins.PluginInstallFailure(
                                spec=spec, exit_code=-1, output="", kind="command_failed",
                            ))
                        continue
                    exit_code = result.returncode
                    output = result.combined_output
                    elapsed = time.monotonic() - started
                    if exit_code != 0:
                        kind = plugins.classify_plugin_failure(output)
                        if trace is not None:
                            reason = {"eexist": "plugin_install_conflict", "version_mismatch": "plugin_incompatible"}
                            trace.plugin_failed(reason.get(kind, "plugin_install_failed"), result=result)
                        mismatches = plugins.installed_version_mismatches(profile_dir, [spec])
                        installed_version = next(
                            (actual for _pkg, actual, _expected in mismatches if actual is not None),
                            None,
                        )
                        failures.append(
                            plugins.PluginInstallFailure(
                                spec=spec,
                                exit_code=exit_code,
                                output=output if trace is None else "",
                                kind=kind,
                                installed_version=installed_version if trace is None else None,
                            )
                        )
                        plugins.log_install_detail(logger, logging.WARNING,
                            "DSH 插件安装失败 user=%s plugin=%s exit=%s 耗时=%.1fs 诊断=%s 建议=%s 输出尾部=%s（下次启动重试）",
                            user_id,
                            spec,
                            exit_code,
                            elapsed,
                            kind,
                            plugins.plugin_failure_hint(kind),
                            output[-500:] or "(空)",
                        )
                        if (
                            not recovery_used
                            and plugins.is_recoverable_plugin_failure(kind)
                            and time.monotonic() < budget_deadline
                        ):
                            recovery_used = True
                            ok, _labels = reset_profile(f"error:{kind}")
                            if ok:
                                succeeded = []
                                restart = True
                                plugins.log_install_detail(logger, logging.WARNING,
                                    "DSH 插件升级失败，已清理受管 profile 并重试一次 user=%s plugin=%s",
                                    user_id,
                                    spec,
                                )
                                break
                            plugins.log_install_detail(logger, logging.WARNING,
                                "DSH 插件恢复清理未完成 user=%s plugin=%s（保留失败状态，下次启动重试）",
                                user_id,
                                spec,
                            )
                        continue
                    succeeded.append(spec)
                    self._write_plugin_marker(config_dir, marker_path, succeeded, identity)
                    plugins.log_install_detail(logger, logging.INFO,
                        "DSH 插件安装完成 user=%s plugin=%s 耗时=%.1fs",
                        user_id,
                        spec,
                        elapsed,
                    )
                if restart:
                    continue
                if not set(specs) <= set(succeeded):
                    break
            # 写成功指纹前校验精确版本包确实存在且版本一致；缺失/旧版本不得写成功状态。
            issues = plugins.installed_version_mismatches(profile_dir, specs)
            if not issues:
                break
            if trace is not None:
                trace.plugin_failed("plugin_integrity_failed")
            plugins.log_install_detail(logger, logging.WARNING,
                "DSH 插件标记齐全但实际安装校验未通过，不写成功指纹 user=%s profile=%s issues=%s",
                user_id,
                profile_dir,
                ",".join(
                    f"{package}:{actual}!={expected}"
                    for package, actual, expected in issues
                ),
            )
            for package, actual, expected in issues:
                spec = next(
                    (
                        item
                        for item in specs
                        if plugins.spec_package_name(item) == package
                    ),
                    package,
                )
                failures.append(
                    plugins.PluginInstallFailure(
                        spec=spec,
                        exit_code=-1,
                        output=f"expected={expected} actual={actual}" if trace is None else "",
                        kind="missing" if actual is None else "version_mismatch",
                        installed_version=actual if trace is None else None,
                    )
                )
            if not recovery_used and time.monotonic() < budget_deadline:
                recovery_used = True
                ok, _labels = reset_profile("integrity")
                if ok:
                    succeeded = []
                    plugins.log_install_detail(logger, logging.WARNING,
                        "DSH 插件安装校验失败，已清理受管 profile 并重装一次 user=%s",
                        user_id,
                    )
                    continue
                plugins.log_install_detail(logger, logging.WARNING,
                    "DSH 插件恢复清理未完成，保留失败状态 user=%s profile=%s",
                    user_id,
                    profile_dir,
                )
                break
            # 无法再恢复：清空 marker，避免 TUI 误判插件齐全后启动。
            self._write_plugin_marker(config_dir, marker_path, [], identity)
            break
        if set(specs) <= set(succeeded) and not plugins.installed_version_mismatches(
            profile_dir, specs
        ):
            # 只有全部所需插件成功安装且实际存在/版本一致才写入成功指纹。
            plugins.write_plugin_state(config_dir, fingerprint=fingerprint, specs=specs)
            try:
                state_path.chmod(0o600)
            except OSError:
                plugins.log_install_detail(logger, logging.WARNING, "DSH 插件状态 chmod 失败 path=%s", state_path)
            plugins.ensure_marker_owner(state_path, uid=identity.uid, gid=identity.gid)
            if attempted:
                plugins.log_install_detail(logger, logging.INFO,
                    "DSH 插件名单已全部就位 user=%s count=%d fingerprint=%s",
                    user_id,
                    len(specs),
                    fingerprint[:19],
                )
        return failures

    # -- 注入 --

    def _write_workspace_overlay(
        self,
        config_dir: Path,
        identity: LinuxIdentity,
        runtime_owner: str,
        workspace: WorkspaceSelection | None,
    ) -> Path | None:
        """按能力平面写入/清除 DSH ``--patch`` 覆盖文件，返回需注入的路径。"""
        overlay_path = workspace_overlay_path(config_dir)
        if workspace is None:
            # 未指定选择：沿用已存在的注入（例如仅调用 /runtime/ensure 保活）。
            return overlay_path if overlay_path.exists() else None
        capability = workspace.capability
        if not workspace.profile_key or capability is None:
            if overlay_path.exists():
                remove_mcp_overlay(overlay_path)
                logger.info("DSH Workspace 已清除能力平面注入 user=%s", runtime_owner)
            return None
        write_mcp_overlay(
            overlay_path,
            build_mcp_overlay(
                mcp_url=self.mcp_url,
                profile_key=workspace.profile_key,
                capability_token=capability.token,
            ),
        )
        ensure_overlay_owner(overlay_path, uid=identity.uid, gid=identity.gid)
        logger.info(
            "DSH Workspace MCP 覆盖文件已写入 user=%s profile=%s path=%s",
            runtime_owner,
            workspace.profile_key,
            overlay_path,
        )
        return overlay_path

    def _write_model_overlay(
        self,
        config_dir: Path,
        identity: LinuxIdentity,
        binding: dict[str, Any],
        *,
        env: dict[str, str],
        dsh_binary: str,
    ) -> Path | None:
        """把公共接入（Base URL / 模型）与组级默认模型写成 web profile 的 ``--patch`` 覆盖文件。"""
        path = injection.model_overlay_path(config_dir)
        entries = injection.resolve_model_overlay(
            dsh_home=config_dir,
            dsh_binary=dsh_binary,
            profile=self.plugin_profile,
            base_url=str(binding.get("base_url") or ""),
            models=binding.get("model_configs", []),
            default_model=str(binding.get("default_model") or ""),
            env=env,
            cwd=identity.home if identity.home.is_dir() else config_dir,
            identity=identity,
        )
        if entries is None:
            injection.remove_overlay(path)
            if not binding.get("base_url"):
                logger.warning(
                    "DSH 模型接入未配置 Base URL（全局与公共模型配置均为空）config_dir=%s，DSH 将使用自身默认供应商",
                    config_dir,
                )
            else:
                logger.warning(
                    "DSH 模型接入已解析 Base URL（source=%s）但全局可用模型列表为空，"
                    "跳过供应商注入，组级 API Key 不会生效 config_dir=%s，请在 DSH 运行配置中补充可用模型",
                    str(binding.get("base_url_source") or "-"),
                    config_dir,
                )
            return None
        injection.write_overlay(path, entries)
        injection.ensure_owner(path, uid=identity.uid, gid=identity.gid)
        logger.info(
            "DSH 模型覆盖文件已写入 path=%s provider=%s models=%d default_model=%s",
            path,
            injection.MANAGED_PROVIDER_KEY,
            len(binding.get("model_configs") or []),
            binding.get("default_model") or "-",
        )
        return path

    def _build_env(
        self,
        identity: LinuxIdentity,
        config_dir: Path,
        binding: dict[str, Any],
        *,
        mark: str,
    ) -> dict[str, str]:
        """构造 DSH 进程环境：模型配置走 ``--patch`` 覆盖文件，密钥走环境变量。"""
        env = os.environ.copy()
        env["HOME"] = str(identity.home)
        env["USER"] = identity.user
        env["LOGNAME"] = identity.user
        env["DSH_HOME"] = str(config_dir)
        env[process_tree.RUNTIME_MARK_ENV] = mark
        env.update(injection.managed_api_key_env_value(str(binding.get("api_key") or "")))
        # HTTPS 直连模式下让 DSH 的 MCP 客户端（Node）等子进程信任本机证书。
        env.update(
            managed_subprocess_trust_env(
                self._paths,
                base_env=env,
                bundle_dir=config_dir,
                target_uid=identity.uid,
                target_gid=identity.gid,
            )
        )
        return env


def build_dsh_command(template: str, port: int, *, patch_paths: list[Path] | None = None) -> list[str]:
    """渲染启动命令；``{patch}`` 展开为按序叠加的 ``--patch <路径>``（无覆盖文件时为空）。"""
    patch_arg = " ".join(f'--patch {shlex.quote(str(path))}' for path in patch_paths or [])
    try:
        rendered = template.format(port=port, patch=patch_arg)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValidationError(
            f"DSH 启动命令模板不合法：{template!r}（仅支持 {{port}} 与 {{patch}} 占位符）"
        ) from exc
    command = shlex.split(rendered)
    if not command:
        raise ValidationError(f"DSH 启动命令模板不合法：{template!r}")
    return command


def capture_dsh_auth_entry(log_path: Path) -> dict[str, str] | None:
    """从 DSH 运行日志解析 ``dsh web: http://…/?token=…`` 鉴权入口。

    DSH 会在 token 轮换（Connection 重载）时重印横幅，因此以日志中最后一条
    横幅为当前有效入口。
    """
    if not log_path or not log_path.exists():
        return None
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    captured: dict[str, str] | None = None
    for match in _DSH_WEB_URL_RE.finditer(text):
        parsed = urlparse(match.group("url"))
        if not parsed.query:
            continue
        captured = {
            "auth_path": parsed.path or "/",
            "auth_query": parsed.query,
        }
    return captured
