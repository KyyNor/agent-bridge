"""Kettu 工作台 adapter（官方原版 Kettu v0.2.4 daemon 的 Web 模式）。

Kettu 官方提供单包离线发行物 ``kettu-daemon-linux-x64.tar.gz``（内置 Node、
``web/``、``viewers/`` 与 ``kettu`` CLI）。集成要点均来自实机核实，不修改上游
任何 JS/HTML：

- **离线与回环直连**：``remote.direct.web`` 默认关闭且无环境变量，启动前必须
  在 ``<KETTU_DAEMON_DATA>/settings.json`` 预置离线与 ``direct.web=true`` 配置
  （见 :mod:`agent_bridge.agent_workspace.kettu_injection`）；
- **回环监听与隔离**：``KETTU_DAEMON_DATA`` 指向每个 runtime 独立目录，
  ``KETTU_DIRECT_LISTEN=127.0.0.1``、``KETTU_DIRECT_PORT=<port>`` 启动
  ``kettu run``，且跳过共享的 ``$XDG_RUNTIME_DIR/kettu/daemon.json``，同 Linux
  用户多实例天然隔离；
- **control.sock 路径上限**：``<KETTU_DAEMON_DATA>/control.sock`` 的 UTF-8 字节
  数不得超过 103，超过时自动改用稳定的短哈希子目录名（仍超限则明确报错）；
- **非交互配对**：``kettu pair --link --yes`` 输出
  ``https://kettu.sh/pair#<base64url>``，并驻留到浏览器完成 Noise 握手；
  ``#<payload>`` 绝不进入日志、状态 API 或错误摘要；
- **能力平面**：Pi / OpenCode / DSH 的隔离配置经进程环境与托管文件注入，
  capability 只经 ``AGENT_BRIDGE_KETTU_CAPABILITY`` 传递。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import kettu_injection, kettu_paths, process_tree
from agent_bridge.agent_workspace.adapter import WorkspaceLaunchPlan
from agent_bridge.agent_workspace.capability import WorkspaceSelection
from agent_bridge.agent_workspace.kettu_versions import (
    DEFAULT_KETTU_COMMAND,
    kettu_binary_from_command,
    normalize_kettu_command,
    render_kettu_command,
)
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.core.config import managed_subprocess_trust_env
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

KETTU_HOST = "127.0.0.1"
KETTU_PORT_BASE = 49050
KETTU_MAX_INSTANCES = 50
KETTU_STARTUP_TIMEOUT_SECONDS = 90.0
KETTU_STOP_GRACE_SECONDS = 10.0
# control.sock 的 UTF-8 路径字节数硬上限（Kettu daemon 自身校验）。
KETTU_CONTROL_SOCK_MAX_BYTES = 103
_CONTROL_SOCK_NAME = "control.sock"

KETTU_PERSONAL_PROXY_PREFIX = "/agent-workspace-kettu"
KETTU_SHARED_PROXY_PREFIX = "/agent-workspace-kettu-shared"


def control_sock_bytes(config_dir: Path) -> int:
    """``<dir>/control.sock`` 的 UTF-8 字节长度。"""
    return len(str(Path(config_dir) / _CONTROL_SOCK_NAME).encode("utf-8"))


def resolve_kettu_config_dir(
    identity: LinuxIdentity, runtime_owner: str, *, scope: str = "personal"
) -> Path:
    """解析并安全创建 Kettu 数据目录，必要时使用稳定短哈希满足 103 字节上限。

    目录层级固定为 ``<linux home>/.config/agent-bridge/kettu/<scope>/u-<owner>/``
    （个人与共享分目录，杜绝业务用户 ID 与 Linux 用户名相同时共用目录/密钥）；
    若 ``<dir>/control.sock`` 超过 103 字节，改用同 scope 下稳定的
    ``h-<12 位 sha256>`` 目录之外，绝不跟随软链或 chown/chmod 非新建目录。
    """
    if scope not in {"personal", "shared"}:
        raise ValidationError(f"Kettu 数据目录范围不合法：{scope!r}")
    if not runtime_owner or runtime_owner in {".", ".."} or "/" in runtime_owner or "\\" in runtime_owner:
        raise ValidationError(f"Kettu 数据目录所有者标识不合法：{runtime_owner!r}")
    base = identity.home / ".config" / "agent-bridge" / "kettu" / scope
    candidate_name = f"u-{runtime_owner}"
    candidate_dir = base / candidate_name
    if control_sock_bytes(candidate_dir) > KETTU_CONTROL_SOCK_MAX_BYTES:
        digest = hashlib.sha256(
            f"{scope}|{runtime_owner}|{base / runtime_owner}".encode("utf-8")
        ).hexdigest()[:12]
        candidate_name = f"h-{digest}"
        candidate_dir = base / candidate_name
        if control_sock_bytes(candidate_dir) > KETTU_CONTROL_SOCK_MAX_BYTES:
            raise ValidationError(
                "Kettu 数据目录路径过长：<KETTU_DAEMON_DATA>/control.sock 超过 "
                f"{KETTU_CONTROL_SOCK_MAX_BYTES} 字节上限"
                f"（当前 {control_sock_bytes(candidate_dir)} 字节，"
                f"Linux 用户 home={identity.home}）；请缩短 home 路径或使用更短的 Linux 用户名"
            )
        logger.info(
            "Kettu 数据目录路径超过 control.sock 上限，使用短哈希目录 scope=%s owner=%s dir=%s",
            scope,
            runtime_owner,
            candidate_dir,
        )
    return kettu_paths.ensure_dir_chain(
        identity.home,
        (".config", "agent-bridge", "kettu", scope, candidate_name),
        uid=identity.uid,
        gid=identity.gid,
        label="Kettu 配置",
    )


def _kettu_runtime(service, slug: str):
    resolver = getattr(service, "workspace_runtime", None)
    if callable(resolver):
        return resolver(slug)
    return service


class KettuWorkspaceAdapter:
    """官方原版 Kettu daemon Web 工作台 adapter。"""

    slug = "kettu"
    display_name = "Kettu"
    personal_proxy_prefix = KETTU_PERSONAL_PROXY_PREFIX
    shared_proxy_prefix = KETTU_SHARED_PROXY_PREFIX
    mark_env = process_tree.KETTU_RUNTIME_MARK_ENV
    port_base = KETTU_PORT_BASE
    port_pool_size = KETTU_MAX_INSTANCES
    startup_timeout_seconds = KETTU_STARTUP_TIMEOUT_SECONDS
    stop_grace_seconds = KETTU_STOP_GRACE_SECONDS
    probe_path = "/"
    # Kettu 启动/重启必须在确认旧进程与标记后代退出后才恢复或重写托管注入。
    require_clean_stop_before_restart = True
    strict_shared_group_isolation = True
    requires_web_sso = True
    requires_partition_route = True
    pair_path = "/_ab/pair"
    sandbox_frame_prefix = "/frame/"
    monitor_websocket_access = True

    def __init__(self, *, configs, launcher=None, mcp_url: str = "", memory=None, paths=None) -> None:
        self._configs = configs
        self._launcher = launcher
        self.mcp_url = mcp_url
        self._memory = memory
        self._paths = paths

    def supports_scope(self, scope: str) -> bool:
        return True

    def config_dir(
        self, identity: LinuxIdentity, runtime_owner: str, *, scope: str = "personal"
    ) -> Path:
        return resolve_kettu_config_dir(identity, runtime_owner, scope=scope)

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
        runtime_config = self._configs.runtime_config_for_runtime() if self._configs is not None else {}
        if not bool(runtime_config.get("kettu_enabled", 1)):
            raise ValidationError(
                "Kettu 工作台尚未启用；请在「系统设置 › Agent 工作台 › 运行与模型」"
                "启用 Kettu 并确认已离线部署 kettu-daemon v0.2.4"
            )
        template = normalize_kettu_command(
            str(runtime_config.get("kettu_command") or DEFAULT_KETTU_COMMAND)
        )
        command = render_kettu_command(template, port)
        config_dir = self.config_dir(identity, runtime_owner, scope=scope)
        mark = process_tree.runtime_mark_value(scope, runtime_key)
        env = self._build_env(identity, config_dir, port=port, mark=mark)
        capability = workspace.capability if workspace is not None else None
        profile_key = str(workspace.profile_key or "") if workspace is not None else ""
        try:
            kettu_injection.apply_kettu_offline_settings(
                config_dir=config_dir, identity=identity
            )
            if capability is not None and profile_key:
                injected_env = kettu_injection.apply_kettu_capability_injection(
                    config_dir=config_dir,
                    identity=identity,
                    profile_key=profile_key,
                    mcp_url=self.mcp_url,
                    capability_token=capability.token,
                )
                env.update(injected_env)
                env[kettu_injection.KETTU_CAPABILITY_ENV] = capability.token
            else:
                kettu_injection.restore_kettu_capability_injection(
                    config_dir, uid=identity.uid, gid=identity.gid
                )
        except Exception:
            try:
                kettu_injection.restore_kettu_injections(
                    config_dir, uid=identity.uid, gid=identity.gid
                )
            except Exception:
                logger.warning(
                    "Kettu 启动准备失败后恢复托管注入失败 runtime=%s",
                    runtime_key,
                    exc_info=True,
                )
            raise
        logger.info(
            "Kettu 工作台启动准备完成 runtime=%s config_dir=%s command=%s profile=%s",
            runtime_key,
            config_dir,
            " ".join(command),
            profile_key or "-",
        )
        return WorkspaceLaunchPlan(
            command=command,
            env=env,
            log_path=log_path,
            startup_timeout_seconds=KETTU_STARTUP_TIMEOUT_SECONDS,
            probe_path=self.probe_path,
            display_name=self.display_name,
        )

    def build_pair_plan(
        self,
        *,
        identity: LinuxIdentity,
        runtime_owner: str,
        scope: str,
        runtime_key: str,
        port: int,
        log_path: Path,
    ) -> WorkspaceLaunchPlan:
        """构造一次性 ``kettu pair --link --yes`` 启动计划（与 daemon 同身份/目录/标记）。"""
        runtime_config = self._configs.runtime_config_for_runtime() if self._configs is not None else {}
        template = normalize_kettu_command(
            str(runtime_config.get("kettu_command") or DEFAULT_KETTU_COMMAND)
        )
        binary = kettu_binary_from_command(template)
        config_dir = self.config_dir(identity, runtime_owner, scope=scope)
        mark = process_tree.runtime_mark_value(scope, runtime_key)
        env = self._build_env(identity, config_dir, port=port, mark=mark)
        return WorkspaceLaunchPlan(
            command=[binary, "pair", "--link", "--yes"],
            env=env,
            log_path=log_path,
            startup_timeout_seconds=15.0,
            probe_path="/",
            display_name=self.display_name,
        )

    def probe_auth(self, state: dict[str, Any]) -> dict[str, str]:
        return {}

    def blocked_paths(self) -> tuple[str, ...]:
        # Kettu 的 media-worker Service Worker 被隔离在独立 Electron 分区；
        # 代理不额外拦截其资源。
        return ()

    def needs_proxy_auth(self) -> bool:
        return False

    def filter_request_cookies(
        self, cookie_header: str | None, *, authority: str
    ) -> str | None:
        # Kettu 浏览器端以 Noise/Ipsk 设备凭据接入 /channel，不依赖代理注入 Cookie。
        return None

    def _process_still_alive(
        self, state: dict[str, Any], *, scope: str, runtime_key: str
    ) -> bool:
        pid = int(state.get("pid") or 0)
        if pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                return True
            except OSError:
                pass
            else:
                if not process_tree.process_is_zombie(pid):
                    return True
        mark = process_tree.runtime_mark_value(scope, runtime_key)
        try:
            return bool(process_tree.marked_pids(mark, mark_env=self.mark_env))
        except Exception:
            logger.warning(
                "Kettu 进程标记检查失败 runtime=%s，按存活处理", runtime_key
            )
            return True

    def on_stopped(
        self, state: dict[str, Any], *, scope: str, runtime_key: str
    ) -> bool:
        config_dir = str(state.get("config_dir") or "").strip()
        if not config_dir:
            return True
        if self._process_still_alive(state, scope=scope, runtime_key=runtime_key):
            logger.warning(
                "Kettu Runtime 进程尚未确认退出，跳过托管注入恢复 "
                "config_dir=%s scope=%s runtime=%s pid=%s",
                config_dir,
                scope,
                runtime_key,
                state.get("pid"),
            )
            return False
        try:
            kettu_injection.restore_kettu_injections(Path(config_dir), uid=state.get("uid"), gid=state.get("gid"))
            return True
        except Exception:
            logger.warning(
                "Kettu 托管注入恢复失败 config_dir=%s scope=%s runtime=%s",
                config_dir,
                scope,
                runtime_key,
                exc_info=True,
            )
            return False

    def on_recovered(self, state: dict[str, Any], *, scope: str, runtime_key: str) -> None:
        return None

    def browser_bootstrap_html(
        self,
        service,
        *,
        user_id: str,
        workspace_scope: str,
        prefix: str,
    ) -> str | None:
        runtime = _kettu_runtime(service, self.slug)
        getter = getattr(runtime, "instance_public_key", None)
        host_key = ""
        if callable(getter):
            try:
                identity_info = getter(user_id, scope=workspace_scope)
            except Exception:
                logger.warning(
                    "Kettu 实例公钥读取失败 user=%s scope=%s",
                    user_id,
                    workspace_scope,
                    exc_info=True,
                )
                identity_info = None
            if isinstance(identity_info, dict):
                host_key = str(identity_info.get("hostKey") or "")
        return kettu_injection.build_kettu_bootstrap_html(
            host_key=host_key, prefix=prefix
        )

    def _build_env(
        self,
        identity: LinuxIdentity,
        config_dir: Path,
        *,
        port: int,
        mark: str,
    ) -> dict[str, str]:
        env = os.environ.copy()
        env["HOME"] = str(identity.home)
        env["USER"] = identity.user
        env["LOGNAME"] = identity.user
        env["KETTU_DAEMON_DATA"] = str(config_dir)
        env["KETTU_DIRECT_LISTEN"] = KETTU_HOST
        env["KETTU_DIRECT_PORT"] = str(port)
        env[process_tree.KETTU_RUNTIME_MARK_ENV] = mark
        env.update(
            managed_subprocess_trust_env(
                self._paths,
                base_env=env,
                bundle_dir=config_dir,
                bundle_writer=kettu_paths.write_ca_bundle,
                target_uid=identity.uid,
                target_gid=identity.gid,
            )
        )
        return env


def parse_kettu_command_binary(template: str) -> str:
    """供测试/服务读取模板中的可执行文件。"""
    parts = shlex.split(normalize_kettu_command(template))
    return parts[0] if parts else ""
