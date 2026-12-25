"""远程浏览器「远程容器运行时」阶段 A：SSH 管理远端容器与内网直连浏览器流量。

本模块把远程容器**管理操作**收敛在 SSH 边界内：远端 ``docker`` / ``podman``
命令（run/inspect/rm/ps/logs/exec/network/image）与受管文件写入（``/config``、
下载策略、Selkies 密钥、``wm-rc.xml``）经 SSH 执行。Selkies 视频流与代理流量
不再走 SSH 本地端口转发：远端容器把 Selkies 端口发布到远端宿主机
``0.0.0.0:<remote_port>:3000``，Agent Bridge 的 ``/agent-browser/**`` 代理与就绪
探测直接连接 ``http://<远端可达主机>:<remote_port>``（内网直连，仍是 Agent
Bridge 代理目标）。``SELKIES_ALLOWED_ORIGINS`` 与代理改写后的 Origin 均使用该
远端 target origin，随机 Selkies Basic Auth 保护保持不变。

阶段 A 只支持 CPU 软件编码：远端容器不追加 GPU 参数、不探测远端 GPU，也不改变
本地 GPU 逻辑。SSH 私钥只保存路径，不进入日志、API 响应或前端；所有远端路径经
严格校验并 shell 引号转义，拒绝软链、越界与注入。远端不可达时返回明确错误，
不删除本地状态或其他用户的容器。旧版本状态中的 ``tunnel_pid`` 等本地转发字段
在读取时直接忽略，不尝试终止任何进程。
"""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import shlex
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agent_bridge.agent_workspace.browser_gpu import empty_gpu_capabilities
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

BROWSER_RUNTIME_LOCATION_LOCAL = "local"
BROWSER_RUNTIME_LOCATION_REMOTE = "remote"
BROWSER_RUNTIME_LOCATIONS: tuple[str, ...] = (
    BROWSER_RUNTIME_LOCATION_LOCAL,
    BROWSER_RUNTIME_LOCATION_REMOTE,
)
DEFAULT_BROWSER_RUNTIME_LOCATION = BROWSER_RUNTIME_LOCATION_LOCAL

DEFAULT_REMOTE_SSH_PORT = 22
DEFAULT_REMOTE_DATA_ROOT = "/var/lib/agent-bridge/browser"
DEFAULT_REMOTE_HOME_ROOT = ""
DEFAULT_REMOTE_PORT_POOL = "58900-58949"
DEFAULT_REMOTE_CPUS = 4
DEFAULT_REMOTE_MEMORY_MB = 8192
REMOTE_PORT_POOL_MAX_SIZE = 50
REMOTE_MEMORY_MIN_MB = 256
REMOTE_MEMORY_MAX_MB = 65536
REMOTE_CPU_MIN = 1
REMOTE_CPU_MAX = 64

BROWSER_REMOTE_STATE_DIR_NAME = "browser-remote"
BROWSER_REMOTE_KNOWN_HOSTS_NAME = "known_hosts"
BROWSER_REMOTE_PROFILE_SUBDIR = "profiles"
BROWSER_REMOTE_POLICY_SUBDIR = "policies"
BROWSER_REMOTE_SECRET_SUBDIR = "secrets"
BROWSER_REMOTE_WM_RC_FILENAME = "wm-rc.xml"
BROWSER_REMOTE_UA_LAUNCH_FILENAME = "agent-bridge-ua"
BROWSER_REMOTE_CONTAINER_NAME_PREFIX = "agent-bridge-browser"

SSH_CONNECT_TIMEOUT_SECONDS = 10.0
SSH_COMMAND_TIMEOUT_SECONDS = 60.0

_SSH_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]*$")
_SSH_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:]+\])$"
)
_REMOTE_SEGMENT_RE = re.compile(r"^[^/\\\s]+$")
_REMOTE_PORT_POOL_RE = re.compile(r"^(\d{1,5})\s*-\s*(\d{1,5})$")
_REMOTE_SECRET_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def normalize_browser_runtime_location(value: Any) -> str:
    """严格校验运行位置偏好（local / remote）。"""
    cleaned = str(value or "").strip().lower()
    if cleaned not in BROWSER_RUNTIME_LOCATIONS:
        raise ValidationError("远程浏览器运行位置必须是 local 或 remote")
    return cleaned


def normalize_browser_runtime_location_input(value: Any) -> str:
    """宽松读取运行位置：未知/空值回落 local，避免阻断已有配置。"""
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in BROWSER_RUNTIME_LOCATIONS else DEFAULT_BROWSER_RUNTIME_LOCATION


def normalize_remote_ssh_target(value: Any) -> str:
    """校验 SSH 目标（``user@host``）；空串表示尚未配置。"""
    target = str(value or "").strip()
    if not target:
        return ""
    if len(target) > 256 or any(ord(ch) < 32 or ch.isspace() for ch in target):
        raise ValidationError("远程 SSH 目标格式不合法")
    if target.count("@") != 1:
        raise ValidationError("远程 SSH 目标格式应为 user@host（例如 root@192.168.1.10）")
    user, host = target.split("@", 1)
    if not _SSH_USER_RE.fullmatch(user):
        raise ValidationError("远程 SSH 用户名格式不合法")
    if not host or host.startswith("-") or not _SSH_HOST_RE.fullmatch(host):
        raise ValidationError("远程 SSH 主机名或 IP 格式不合法")
    return target


def normalize_remote_proxy_host(value: Any) -> str:
    """校验 Agent Bridge 直连远端浏览器端口使用的主机地址（为空表示沿用 SSH host）。

    允许主机名、IPv4 与 IPv6（带方括号 ``[::1]`` 或裸 ``::1``，统一规范为带方括号）。
    不接受 scheme、端口、用户名或空白，避免把 URL 片段写进配置。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if any(ord(ch) < 32 or ch.isspace() for ch in raw) or len(raw) > 256:
        raise ValidationError("远端代理主机地址格式不合法")
    if raw.startswith("[") and raw.endswith("]"):
        try:
            address = ipaddress.IPv6Address(raw[1:-1])
        except ValueError as exc:
            raise ValidationError("远端代理主机地址必须是主机名或 IP") from exc
        return f"[{address.compressed}]"
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        if raw.startswith("-") or not _SSH_HOST_RE.fullmatch(raw) or any(ch in raw for ch in ":@"):
            raise ValidationError("远端代理主机地址必须是主机名或 IP")
        return raw
    if address.version == 6:
        return f"[{address.compressed}]"
    return address.compressed


def resolve_remote_proxy_host(ssh_target: Any, proxy_host: Any = "") -> str:
    """解析代理主机：优先显式配置，否则取 SSH 目标中的 host/IP 部分。"""
    explicit = normalize_remote_proxy_host(proxy_host)
    if explicit:
        return explicit
    target = str(ssh_target or "").strip()
    if not target:
        return ""
    host = target.split("@", 1)[1] if "@" in target else target
    return normalize_remote_proxy_host(host)


def normalize_remote_ssh_port(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("远程 SSH 端口必须是 1-65535 的整数")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远程 SSH 端口必须是 1-65535 的整数") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValidationError("远程 SSH 端口必须是 1-65535 的整数")
    port = int(numeric)
    if not 1 <= port <= 65535:
        raise ValidationError("远程 SSH 端口必须是 1-65535 的整数")
    return port


def _validate_remote_absolute_path(value: Any, *, label: str, allow_empty: bool) -> str:
    raw_value = str(value or "")
    if any(ord(ch) < 32 or ord(ch) == 0x7F for ch in raw_value):
        raise ValidationError(f"{label}不能包含空白或控制字符")
    raw = raw_value.strip()
    if not raw:
        if allow_empty:
            return ""
        raise ValidationError(f"{label}不能为空")
    if len(raw) > 1024:
        raise ValidationError(f"{label}过长")
    if any(ch.isspace() for ch in raw):
        raise ValidationError(f"{label}不能包含空白或控制字符")
    if not raw.startswith("/") or raw.startswith("//"):
        raise ValidationError(f"{label}必须是不含空白的绝对路径")
    parts = [part for part in raw.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValidationError(f"{label}格式不合法")
    return "/" + "/".join(parts)


def normalize_remote_ssh_key_path(value: Any) -> str:
    """校验 SSH 私钥路径；只保存路径，不对内容做任何持久化。"""
    return _validate_remote_absolute_path(value, label="SSH 私钥路径", allow_empty=True)


def normalize_remote_root_path(
    value: Any, *, label: str, default: str = "", allow_empty: bool = True
) -> str:
    cleaned = _validate_remote_absolute_path(
        value, label=label, allow_empty=allow_empty or bool(default)
    )
    if not cleaned:
        return default
    if cleaned == "/":
        raise ValidationError(f"{label}不能是根目录")
    return cleaned


def normalize_remote_port_pool(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return DEFAULT_REMOTE_PORT_POOL
    match = _REMOTE_PORT_POOL_RE.fullmatch(raw)
    if not match:
        raise ValidationError("远端端口池格式应为 start-end（例如 58900-58949）")
    start, end = int(match.group(1)), int(match.group(2))
    if not 1024 <= start <= end <= 65535:
        raise ValidationError("远端端口池必须在 1024-65535 之间且起始端口不大于结束端口")
    if end - start + 1 > REMOTE_PORT_POOL_MAX_SIZE:
        raise ValidationError(f"远端端口池最多包含 {REMOTE_PORT_POOL_MAX_SIZE} 个端口")
    return f"{start}-{end}"


def parse_remote_port_pool(value: Any) -> tuple[int, int]:
    normalized = normalize_remote_port_pool(value)
    start, end = normalized.split("-", 1)
    return int(start), int(end)


def normalize_remote_cpus(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("远端容器 CPU 上限必须是整数")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远端容器 CPU 上限必须是整数") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValidationError("远端容器 CPU 上限必须是整数，不接受小数")
    cpus = int(numeric)
    if not REMOTE_CPU_MIN <= cpus <= REMOTE_CPU_MAX:
        raise ValidationError(f"远端容器 CPU 上限必须在 {REMOTE_CPU_MIN}-{REMOTE_CPU_MAX} 之间")
    return cpus


def normalize_remote_memory_mb(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("远端容器内存上限必须是整数 MB")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远端容器内存上限必须是整数 MB") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValidationError("远端容器内存上限必须是整数 MB")
    memory = int(numeric)
    if not REMOTE_MEMORY_MIN_MB <= memory <= REMOTE_MEMORY_MAX_MB:
        raise ValidationError(
            f"远端容器内存上限必须在 {REMOTE_MEMORY_MIN_MB}-{REMOTE_MEMORY_MAX_MB} MB 之间"
        )
    return memory


def normalize_remote_internal_base_url(value: Any) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("远端容器内部访问地址必须是 http 或 https 的完整地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("远端容器内部访问地址不能包含用户名或密码")
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ValidationError("远端容器内部访问地址不能包含查询参数或片段")
    return cleaned


def remote_config_missing_fields(config: dict[str, Any]) -> list[str]:
    """返回远程运行时仍未配置的必需项显示名（空列表表示可启用）。"""
    missing: list[str] = []
    if not str(config.get("ssh_target") or "").strip():
        missing.append("SSH 目标")
    if not str(config.get("ssh_key_path") or "").strip():
        missing.append("SSH 私钥路径")
    if not str(config.get("data_root") or "").strip():
        missing.append("远端数据根目录")
    if not str(config.get("home_root") or "").strip():
        missing.append("远端 home 根路径")
    if not str(config.get("internal_base_url") or "").strip():
        missing.append("远端容器访问地址")
    if not str(config.get("port_pool") or "").strip():
        missing.append("远端端口池")
    return missing


def remote_config_complete(config: dict[str, Any]) -> bool:
    return not remote_config_missing_fields(config)


def _remote_segments_safe(segments: list[str]) -> bool:
    for segment in segments:
        if (
            not segment
            or segment in {".", ".."}
            or not _REMOTE_SEGMENT_RE.fullmatch(segment)
            or any(ord(ch) < 32 or ord(ch) == 0x7F for ch in segment)
        ):
            return False
    return True


@dataclass(frozen=True)
class RemoteBrowserConfig:
    """已解析的远程容器运行时连接与资源参数（不含 SSH 私钥内容）。"""

    ssh_target: str
    ssh_port: int
    ssh_key_path: str
    data_root: str
    home_root: str
    port_pool_start: int
    port_pool_end: int
    cpus: int
    memory_mb: int
    internal_base_url: str
    known_hosts_path: str
    proxy_host: str = ""

    def __post_init__(self) -> None:
        # 直接构造配置时也按 SSH host 推导代理主机，避免遗漏显式配置。
        if not self.proxy_host and self.ssh_target:
            try:
                derived = resolve_remote_proxy_host(self.ssh_target, "")
            except ValidationError:
                derived = ""
            object.__setattr__(self, "proxy_host", derived)

    def proxy_target(self, port: int) -> str:
        """远端 Selkies 的直接访问 target（代理与探测共用）。"""
        if not self.proxy_host:
            raise ValidationError("远端代理主机地址尚未配置")
        return f"http://{self.proxy_host}:{int(port)}"

    def proxy_origin(self, port: int) -> str:
        return self.proxy_target(port)

    @classmethod
    def from_config(
        cls, remote: dict[str, Any], *, known_hosts_path: str
    ) -> RemoteBrowserConfig | None:
        if not remote_config_complete(remote):
            return None
        try:
            start, end = parse_remote_port_pool(remote.get("port_pool"))
            ssh_target = normalize_remote_ssh_target(remote.get("ssh_target"))
            return cls(
                ssh_target=ssh_target,
                ssh_port=normalize_remote_ssh_port(remote.get("ssh_port") or DEFAULT_REMOTE_SSH_PORT),
                ssh_key_path=normalize_remote_ssh_key_path(remote.get("ssh_key_path")),
                data_root=normalize_remote_root_path(
                    remote.get("data_root"), label="远端数据根目录", default=DEFAULT_REMOTE_DATA_ROOT
                ),
                home_root=normalize_remote_root_path(
                    remote.get("home_root"), label="远端 home 根路径", allow_empty=True
                ),
                port_pool_start=start,
                port_pool_end=end,
                cpus=normalize_remote_cpus(remote.get("cpus") or DEFAULT_REMOTE_CPUS),
                memory_mb=normalize_remote_memory_mb(
                    remote.get("memory_mb") or DEFAULT_REMOTE_MEMORY_MB
                ),
                internal_base_url=normalize_remote_internal_base_url(
                    remote.get("internal_base_url")
                ),
                known_hosts_path=known_hosts_path,
                proxy_host=resolve_remote_proxy_host(ssh_target, remote.get("proxy_host")),
            )
        except ValidationError as exc:
            logger.warning("远程浏览器配置不完整或非法，暂不可启用：%s", exc)
            return None

    @classmethod
    def from_state(
        cls, state: dict[str, Any], *, known_hosts_path: str
    ) -> RemoteBrowserConfig:
        start, end = parse_remote_port_pool(state.get("remote_port_pool") or DEFAULT_REMOTE_PORT_POOL)
        ssh_target = str(state.get("remote_endpoint") or "")
        try:
            proxy_host = resolve_remote_proxy_host(
                ssh_target, state.get("remote_proxy_host") or ""
            )
        except ValidationError:
            proxy_host = ""
        return cls(
            ssh_target=ssh_target,
            ssh_port=int(state.get("remote_ssh_port") or DEFAULT_REMOTE_SSH_PORT),
            ssh_key_path=str(state.get("remote_key_path") or ""),
            data_root=str(state.get("remote_data_root") or DEFAULT_REMOTE_DATA_ROOT),
            home_root=str(state.get("remote_home_root") or ""),
            port_pool_start=start,
            port_pool_end=end,
            cpus=int(state.get("cpus") or DEFAULT_REMOTE_CPUS),
            memory_mb=int(state.get("memory_mb") or DEFAULT_REMOTE_MEMORY_MB),
            internal_base_url=str(state.get("internal_base_url") or ""),
            known_hosts_path=known_hosts_path,
            proxy_host=proxy_host,
        )

    def state_fields(self) -> dict[str, Any]:
        """写入服务私有状态文件的远程连接快照（含私钥路径，API 响应会剔除）。"""
        return {
            "remote_endpoint": self.ssh_target,
            "remote_ssh_port": self.ssh_port,
            "remote_key_path": self.ssh_key_path,
            "remote_data_root": self.data_root,
            "remote_home_root": self.home_root,
            "remote_port_pool": f"{self.port_pool_start}-{self.port_pool_end}",
            "remote_proxy_host": self.proxy_host,
        }

    def digest_fields(self) -> dict[str, Any]:
        """进入 ``config_digest`` 的远程配置字段（不落明文状态）。

        ``proxy_mode`` 固定为直连；旧版经 SSH 本地转发的容器 digest 不含该字段，
        升级后自然不兼容并重建为直接发布端口的新容器。
        """
        return {
            "ssh_target": self.ssh_target,
            "ssh_port": self.ssh_port,
            "ssh_key_path": self.ssh_key_path,
            "data_root": self.data_root,
            "home_root": self.home_root,
            "port_pool_start": self.port_pool_start,
            "port_pool_end": self.port_pool_end,
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "internal_base_url": self.internal_base_url,
            "proxy_host": self.proxy_host,
            "proxy_mode": "direct",
        }

    def fingerprint(self) -> tuple[Any, ...]:
        return (
            self.ssh_target,
            self.ssh_port,
            self.ssh_key_path,
            self.data_root,
            self.home_root,
            self.port_pool_start,
            self.port_pool_end,
            self.cpus,
            self.memory_mb,
            self.internal_base_url,
            self.known_hosts_path,
            self.proxy_host,
        )

    def port_pool_text(self) -> str:
        return f"{self.port_pool_start}-{self.port_pool_end}"

    def label(self) -> str:
        return f"{self.ssh_target}:{self.ssh_port}"

    def sanitize(self, value: Any, *, max_chars: int = 400) -> str:
        """清理远端命令输出：隐藏私钥路径并截断。"""
        text = str(value or "")
        if self.ssh_key_path:
            text = text.replace(self.ssh_key_path, "[ssh-key]")
        return text[-max_chars:]


def remote_managed_paths(data_root: str, user_key: str) -> dict[str, str]:
    """按数据根与用户路径键生成远端受管文件路径。"""
    safe_key = str(user_key or "")
    if not _REMOTE_SEGMENT_RE.fullmatch(safe_key) or safe_key in {".", ".."}:
        raise ValidationError("远程浏览器用户路径键不合法")
    root = data_root.rstrip("/")
    return {
        "profile_dir": f"{root}/{BROWSER_REMOTE_PROFILE_SUBDIR}/{safe_key}",
        "policy_dir": f"{root}/{BROWSER_REMOTE_POLICY_SUBDIR}/{safe_key}",
        "secret_dir": f"{root}/{BROWSER_REMOTE_SECRET_SUBDIR}",
        "secret_file": f"{root}/{BROWSER_REMOTE_SECRET_SUBDIR}/{safe_key}.selkies-password",
        "wm_rc_file": f"{root}/{BROWSER_REMOTE_WM_RC_FILENAME}",
        "ua_launch_file": f"{root}/{BROWSER_REMOTE_UA_LAUNCH_FILENAME}",
    }


def remote_home_mount_source(home_root: str, linux_user: str) -> str:
    """远端 home 挂载源：``<home_root>/<linux_user>``，容器内仍挂到 identity.home。"""
    if not _REMOTE_SEGMENT_RE.fullmatch(str(linux_user or "")) or linux_user in {".", ".."}:
        raise ValidationError(f"Linux 用户名称不合法：{linux_user!r}")
    if not home_root:
        raise ValidationError("远端 home 根路径尚未配置")
    return f"{home_root.rstrip('/')}/{linux_user}"


def remote_download_host_dir(home_root: str, linux_user: str, user_id: str) -> str:
    parts = [home_root.rstrip("/"), linux_user, user_id, "Downloads"]
    if not _remote_segments_safe([linux_user, user_id, "Downloads"]):
        raise ValidationError("远程浏览器下载目录路径段不合法")
    return "/".join(parts)


def remote_cpu_gpu_plan() -> dict[str, Any]:
    """阶段 A 远端容器的只读 CPU 计划摘要（不探测远端 GPU）。"""
    return {
        "requested_mode": "off",
        "requested_method": "auto",
        "requested_device": "",
        "effective": "cpu",
        "hardware": False,
        "method": "",
        "device": "",
        "run_args": [],
        "env": [],
        "reason": "远程容器运行时阶段 A 仅支持 CPU 软件编码",
    }


def remote_cpu_gpu_plan_summary() -> dict[str, Any]:
    return {
        "mode": "off",
        "method": "auto",
        "device": "",
        "effective": "cpu",
        "effective_method": "",
        "effective_device": "",
        "hardware": False,
        "reason": "远程容器运行时阶段 A 仅支持 CPU 软件编码",
    }


@dataclass
class RemoteCommandResult:
    returncode: int
    stdout: str
    stderr: str


class RemoteCommandError(RuntimeError):
    """远端 SSH/容器命令失败；``unsafe=True`` 表示路径/软链安全校验拒绝。"""

    def __init__(self, message: str, *, returncode: int = 1, unsafe: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.returncode = returncode
        self.unsafe = unsafe


def _ensure_known_hosts_file(known_hosts_path: str) -> None:
    path = Path(known_hosts_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o700)
    except OSError as exc:
        logger.warning("创建 SSH known_hosts 目录失败 path=%s 原因=%s", path.parent, exc)


class SSHTransport:
    """基于 OpenSSH CLI 的远端管理命令执行（仅管理操作，不承载浏览器流量）。"""

    def __init__(
        self,
        config: RemoteBrowserConfig,
        *,
        connect_timeout: float = SSH_CONNECT_TIMEOUT_SECONDS,
        command_timeout: float = SSH_COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        self.config = config
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout

    def _base_args(self) -> list[str]:
        _ensure_known_hosts_file(self.config.known_hosts_path)
        return [
            "ssh",
            "-T",
            "-o", "BatchMode=yes",
            # 首次连接记录 host key，之后严格校验（key 变化直接拒绝），
            # 避免无条件信任未知主机或每次启动都失效。
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.config.known_hosts_path}",
            "-o", f"ConnectTimeout={int(max(1, min(self._connect_timeout, 60)))}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2",
            "-o", "IdentitiesOnly=yes",
            "-i", self.config.ssh_key_path,
            "-p", str(self.config.ssh_port),
            self.config.ssh_target,
        ]

    def run_remote(
        self,
        command: str,
        *,
        input_text: str | None = None,
        timeout: float | None = None,
    ) -> RemoteCommandResult:
        argv = [*self._base_args(), command]
        effective_timeout = timeout or self._command_timeout
        try:
            result = subprocess.run(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return RemoteCommandResult(124, "", f"SSH 命令执行超时（{effective_timeout:.0f} 秒）")
        except OSError as exc:
            return RemoteCommandResult(255, "", f"无法执行 ssh：{exc}")
        return RemoteCommandResult(result.returncode, result.stdout or "", result.stderr or "")


class SSHBrowserRuntime:
    """通过 SSH 管理远端 Docker/Podman 的浏览器运行时适配器。

    接口与本地 ``DockerCliBrowserRuntime`` 对齐，并补充远端受管文件写入。
    所有容器操作与文件写入只在远端执行，不在本机执行容器命令；浏览器流量
    （Selkies HTTP/WS）由代理与探测直连远端发布端口，不经过 SSH。阶段 A 的
    ``gpu_capabilities`` 始终返回无 GPU。
    """

    def __init__(
        self,
        config: RemoteBrowserConfig,
        *,
        transport: Any = None,
        timeout: float = SSH_COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        self.config = config
        self.transport = transport or SSHTransport(config)
        self._timeout = timeout
        self._runtime_kind: str | None = None
        self._runtime_kind_lock = threading.Lock()
        self._podman_isolation_warned = False

    # -- 命令与错误 --

    def _run(
        self,
        args: list[str],
        *,
        timeout: float | None = None,
        input_text: str | None = None,
    ) -> RemoteCommandResult:
        return self.transport.run_remote(
            self._command_text(self._cli_name(), args),
            input_text=input_text,
            timeout=timeout or self._timeout,
        )

    @staticmethod
    def _command_text(cli: str, args: list[str]) -> str:
        return shlex.join([cli, *args])

    def _error_text(self, result: RemoteCommandResult, fallback: str) -> str:
        raw = (result.stderr or result.stdout or "").strip() or fallback
        return self.config.sanitize(raw, max_chars=400)

    def _run_script(
        self,
        script: str,
        *,
        input_text: str | None = None,
        timeout: float | None = None,
        action: str,
    ) -> RemoteCommandResult:
        result = self.transport.run_remote(
            script, input_text=input_text, timeout=timeout or self._timeout
        )
        if result.returncode == 23:
            raise RemoteCommandError(
                f"{action}失败：远端路径不安全（拒绝软链、越界或非目录）",
                returncode=result.returncode,
                unsafe=True,
            )
        if result.returncode != 0:
            raise RemoteCommandError(
                f"{action}失败：{self.config.sanitize((result.stderr or result.stdout or '').strip(), max_chars=300) or '远端命令返回非零'}",
                returncode=result.returncode,
            )
        return result

    # -- 运行时探测 --

    def runtime_kind(self) -> str:
        with self._runtime_kind_lock:
            if self._runtime_kind is None:
                self._runtime_kind = self._detect_runtime_kind()
            return self._runtime_kind

    def _detect_runtime_kind(self) -> str:
        probe = (
            "sh -c 'if command -v docker >/dev/null 2>&1; then echo docker; "
            "elif command -v podman >/dev/null 2>&1; then echo podman; fi'"
        )
        try:
            result = self.transport.run_remote(probe, timeout=min(self._timeout, 15.0))
        except Exception:
            return "docker"
        if result.returncode == 0:
            value = (result.stdout or "").strip().lower().splitlines()
            if value and value[0] in {"docker", "podman"}:
                return value[0]
        return "docker"

    def _cli_name(self) -> str:
        return "podman" if self.runtime_kind() == "podman" else "docker"

    def _podman_version(self) -> tuple[str | None, str]:
        errors: list[str] = []
        for args in (
            ["version", "--format", "{{.Client.Version}}"],
            ["version", "--format", "{{.Server.Version}}"],
            ["--version"],
        ):
            result = self._run(args, timeout=min(self._timeout, 10.0))
            if result.returncode == 0:
                stdout = (result.stdout or "").strip()
                if stdout and "<no value>" not in stdout:
                    return stdout, ""
                raw = (result.stderr or result.stdout or "").strip()
                if raw and "<no value>" not in raw:
                    errors.append(raw)
            else:
                raw = (result.stderr or result.stdout or "").strip()
                if raw:
                    errors.append(raw)
        return None, errors[-1] if errors else "无法获取远端 Podman 版本"

    def status(self) -> dict[str, object]:
        kind = self.runtime_kind()
        label = self.config.label()
        if kind == "podman":
            version, error = self._podman_version()
            if version is None:
                message = self.config.sanitize(error or "无法获取远端 Podman 版本", max_chars=300)
                return {
                    "available": False,
                    "runtime": kind,
                    "network_isolation": "basic_auth_only",
                    "message": f"远程 Podman 不可用（{label}）：{message}",
                }
            return {
                "available": True,
                "runtime": kind,
                "network_isolation": "basic_auth_only",
                "version": version,
                "message": f"远程 Podman 运行时已就绪（{label}）",
            }
        result = self._run(["version", "--format", "{{.Server.Version}}"], timeout=min(self._timeout, 15.0))
        if result.returncode:
            message = self._error_text(result, "无法连接远端 Docker daemon")
            return {
                "available": False,
                "runtime": kind,
                "network_isolation": "icc_disabled",
                "message": f"远程 Docker 不可用（{label}）：{message}",
            }
        return {
            "available": True,
            "runtime": kind,
            "network_isolation": "icc_disabled",
            "version": (result.stdout or "").strip(),
            "message": f"远程 Docker 运行时已就绪（{label}）",
        }

    def image_exists(self, image: str) -> bool:
        result = self._run(["image", "inspect", image], timeout=min(self._timeout, 15.0))
        return result.returncode == 0

    def ensure_network(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        if self.runtime_kind() == "podman":
            self._ensure_podman_network(name, labels=labels)
            return
        inspect_args = [
            "network",
            "inspect",
            "-f",
            '{{index .Options "com.docker.network.bridge.enable_icc"}}',
            name,
        ]
        inspected = self._run(inspect_args, timeout=min(self._timeout, 15.0))
        if inspected.returncode == 0:
            if (inspected.stdout or "").strip().lower() in {"false", "0"}:
                return
            raise RemoteCommandError(f"远程浏览器隔离网络 {name} 未关闭容器间通信")
        command = [
            "network",
            "create",
            "--driver",
            "bridge",
            "--opt",
            "com.docker.network.bridge.enable_icc=false",
        ]
        for key, value in (labels or {}).items():
            command.extend(["--label", f"{key}={value}"])
        command.append(name)
        created = self._run(command, timeout=min(self._timeout, 30.0))
        if created.returncode == 0:
            return
        again = self._run(inspect_args, timeout=min(self._timeout, 15.0))
        if again.returncode == 0 and (again.stdout or "").strip().lower() in {"false", "0"}:
            return
        raise RemoteCommandError(
            f"创建远程浏览器隔离网络失败：{self._error_text(created, 'network create 失败')}"
        )

    def _warn_podman_network_isolation_once(self, name: str) -> None:
        with self._runtime_kind_lock:
            if self._podman_isolation_warned:
                return
            self._podman_isolation_warned = True
        logger.warning(
            "远程容器运行时为 Podman，不支持 com.docker.network.bridge.enable_icc："
            "网络 %s 未在网络层关闭容器间通信，远程浏览器隔离降级为 Selkies 随机 Basic Auth 保护",
            name,
        )

    def _ensure_podman_network(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        self._warn_podman_network_isolation_once(name)
        inspected = self._run(["network", "inspect", name], timeout=min(self._timeout, 15.0))
        if inspected.returncode == 0:
            return
        command = ["network", "create", "--driver", "bridge"]
        for key, value in (labels or {}).items():
            command.extend(["--label", f"{key}={value}"])
        command.append(name)
        created = self._run(command, timeout=min(self._timeout, 30.0))
        if created.returncode == 0:
            return
        again = self._run(["network", "inspect", name], timeout=min(self._timeout, 15.0))
        if again.returncode == 0:
            return
        raise RemoteCommandError(
            f"创建远程浏览器隔离网络失败：{self._error_text(created, 'network create 失败')}"
        )

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        result = self._run(["run", "-d", *args], timeout=timeout)
        if result.returncode:
            message = (result.stderr or result.stdout or "").strip() or f"{self._cli_name()} run 失败"
            raise RemoteCommandError(
                f"启动远程浏览器容器失败：{self.config.sanitize(message, max_chars=600)}"
            )
        stdout = (result.stdout or "").strip()
        container_id = stdout.splitlines()[0].strip() if stdout else ""
        if not container_id:
            raise RemoteCommandError("启动远程浏览器容器失败：远端 run 未返回容器 ID")
        return container_id

    def inspect_running(self, ref: str) -> bool:
        result = self._run(["inspect", "-f", "{{.State.Running}}", ref], timeout=min(self._timeout, 15.0))
        return result.returncode == 0 and (result.stdout or "").strip().lower() == "true"

    @staticmethod
    def _container_missing(message: str) -> bool:
        lowered = (message or "").lower()
        return any(
            marker in lowered
            for marker in (
                "no such container",
                "no such object",
                "no container with name or id",
                "no container with id or name",
                "container not found",
            )
        )

    def remove(self, ref: str) -> bool:
        if self.runtime_kind() == "podman":
            return self._remove_podman(ref)
        result = self._run(["rm", "-f", ref], timeout=min(self._timeout, 15.0))
        if result.returncode == 0:
            return True
        return self._container_missing((result.stderr or "") + "\n" + (result.stdout or ""))

    def _remove_podman(self, ref: str) -> bool:
        stopped = self._run(["stop", "-t", "2", ref], timeout=min(self._timeout, 20.0))
        if stopped.returncode != 0 and not self._container_missing(
            (stopped.stderr or "") + "\n" + (stopped.stdout or "")
        ):
            logger.warning(
                "远端 podman stop 返回非零，继续尝试 rm -f target=%s 输出=%s",
                self.config.label(),
                self._error_text(stopped, "podman stop 失败"),
            )
        result = self._run(["rm", "-f", ref], timeout=min(self._timeout, 15.0))
        if result.returncode == 0:
            return True
        if self._container_missing((result.stderr or "") + "\n" + (result.stdout or "")):
            return True
        logger.warning(
            "远端 podman rm -f 返回非零 target=%s 输出=%s",
            self.config.label(),
            self._error_text(result, "podman rm -f 失败"),
        )
        return False

    def list_ids(self, labels: dict[str, str]) -> list[str]:
        args = ["ps", "-aq"]
        for key, value in labels.items():
            args.extend(["--filter", f"label={key}={value}"])
        result = self._run(args, timeout=min(self._timeout, 20.0))
        if result.returncode:
            return []
        return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]

    def logs(self, ref: str, *, lines: int = 30) -> str:
        result = self._run(["logs", "--tail", str(lines), ref], timeout=min(self._timeout, 15.0))
        return self.config.sanitize((result.stdout or "") + (result.stderr or ""), max_chars=1200)

    def open_url(
        self,
        ref: str,
        url: str,
        *,
        uid: int,
        gid: int,
        chrome_spki: str | None = None,
        insecure_origin: str | None = None,
    ) -> bool:
        # 延迟导入避免与 browser_service 循环依赖；复用同一 Chromium 启动参数。
        from agent_bridge.agent_workspace.browser_service import (
            BROWSER_CHROMIUM_WRAPPER,
            BROWSER_CONTAINER_ENV_WRAPPER,
            BROWSER_EXEC_TIMEOUT_SECONDS,
            chromium_launch_args,
        )

        extra_args = chromium_launch_args(
            url, chrome_spki=chrome_spki, insecure_origin=insecure_origin
        )
        args = [
            "exec", "-d", "-u", f"{uid}:{gid}", ref,
            BROWSER_CONTAINER_ENV_WRAPPER, BROWSER_CHROMIUM_WRAPPER, *extra_args,
        ]
        result = self._run(args, timeout=BROWSER_EXEC_TIMEOUT_SECONDS)
        if result.returncode:
            logger.warning(
                "远程浏览器容器内打开新目标失败 target=%s ref=%s 输出=%s",
                self.config.label(),
                ref,
                self.config.sanitize((result.stderr or result.stdout or "").strip(), max_chars=300),
            )
            return False
        return True

    def gpu_capabilities(
        self, *, need_nvidia: bool = True, need_vaapi: bool = True
    ) -> dict[str, Any]:
        # 阶段 A 只支持 CPU：不做任何远端 GPU 探测。
        return empty_gpu_capabilities()

    def port_in_use(self, port: int) -> bool:
        """在远端宿主机检查端口是否已被监听（分配远端端口池时避开冲突）。

        探测失败或远端缺少 `ss`/`netstat` 时返回 False（不阻断启动，后续 run
        失败会走统一清理与报错路径）。
        """
        port = int(port)
        if port <= 0:
            return False
        probe = (
            "sh -c '"
            "if command -v ss >/dev/null 2>&1; then listing=$(ss -ltnH 2>/dev/null); "
            "elif command -v netstat >/dev/null 2>&1; then listing=$(netstat -ltn 2>/dev/null); "
            "else echo unknown; exit 0; fi; "
            f"printf \"%s\\n\" \"$listing\" | grep -Eq \"[:.]{port}([^0-9]|$)\" "
            "&& echo in_use || echo free'"
        )
        result = self.transport.run_remote(probe, timeout=min(self._timeout, 15.0))
        if result.returncode != 0:
            return False
        return "in_use" in (result.stdout or "").strip().splitlines()

    # -- 远端受管文件与目录 --

    def ensure_root_dir(self, root: str, *, create: bool = True, mode: int = 0o755) -> None:
        validated = normalize_remote_root_path(root, label="远端根路径", allow_empty=False)
        quoted = shlex.quote(validated)
        if create:
            script = (
                "set -eu\n"
                f"d={quoted}\n"
                'if [ -L "$d" ]; then echo "symlink root" >&2; exit 23; fi\n'
                'mkdir -p "$d"\n'
                'if [ -L "$d" ] || [ ! -d "$d" ]; then echo "invalid root" >&2; exit 23; fi\n'
                f"chmod {mode:o} \"$d\"\n"
            )
        else:
            script = (
                "set -eu\n"
                f"d={quoted}\n"
                'if [ -L "$d" ] || [ ! -d "$d" ]; then echo "invalid root" >&2; exit 23; fi\n'
            )
        self._run_script(script, action="准备远端目录")

    @staticmethod
    def _shell_chain_check(segments: list[str]) -> str:
        """生成在同一远端脚本内逐段校验祖先目录的函数（拒绝软链/非目录）。"""
        lines = [
            "check_chain() {",
            '  p="$root"',
            '  if [ -L "$p" ] || [ ! -d "$p" ]; then echo "invalid root" >&2; exit 23; fi',
        ]
        for segment in segments:
            lines.extend([
                f"  seg={shlex.quote(segment)}",
                '  p="$p/$seg"',
                '  if [ -L "$p" ]; then echo "symlink segment" >&2; exit 23; fi',
                '  if [ ! -d "$p" ]; then echo "not a directory" >&2; exit 23; fi',
            ])
        lines.append("}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _relative_segments(root: str, path: str) -> list[str] | None:
        root_clean = root.rstrip("/")
        if path == root_clean:
            return []
        prefix = root_clean + "/"
        if not path.startswith(prefix):
            return None
        segments = path[len(prefix):].split("/")
        if any(not item or item in {".", ".."} for item in segments):
            return None
        return segments

    def ensure_subdir(
        self,
        root: str,
        segments: list[str],
        *,
        uid: int,
        gid: int,
        mode: int = 0o700,
    ) -> str:
        validated_root = normalize_remote_root_path(root, label="远端根路径", allow_empty=False)
        if not segments or not _remote_segments_safe(segments):
            raise ValidationError("远程浏览器目录路径段不合法")
        full_path = "/".join([validated_root.rstrip("/"), *segments])
        guard = self._shell_chain_check(list(segments))
        create_lines = []
        for segment in segments:
            create_lines.append(
                f"seg={shlex.quote(segment)}\n"
                'p="$p/$seg"\n'
                'if [ -L "$p" ]; then echo "symlink segment" >&2; exit 23; fi\n'
                'if [ -e "$p" ] && [ ! -d "$p" ]; then echo "not a directory" >&2; exit 23; fi\n'
                'if [ ! -e "$p" ]; then mkdir "$p"; fi\n'
                'if [ -L "$p" ] || [ ! -d "$p" ]; then echo "invalid directory" >&2; exit 23; fi'
            )
        script = (
            "set -eu\n"
            f"root={shlex.quote(validated_root)}\n"
            + guard
            + 'p="$root"\n'
            + "\n".join(create_lines)
            + "\n"
            # 创建完成后在 chown/chmod 前重新逐段校验全部祖先与最终目录。
            + "check_chain\n"
            + f"chown -h {int(uid)}:{int(gid)} \"$p\"\n"
            + "check_chain\n"
            + f"chmod {mode:o} \"$p\"\n"
            + "check_chain\n"
        )
        self._run_script(script, action="准备远端目录")
        return full_path

    def write_managed_file(
        self,
        path: str,
        content: str,
        *,
        root: str,
        uid: int,
        gid: int,
        mode: int = 0o600,
        action: str = "写入远端受管文件",
    ) -> None:
        validated_root = normalize_remote_root_path(root, label="远端根路径", allow_empty=False)
        validated_path = normalize_remote_root_path(path, label="远端文件路径", allow_empty=False)
        relative = self._relative_segments(validated_root, validated_path)
        if not relative:
            raise ValidationError("远端受管文件路径越界或不能是根目录")
        parent_segments = relative[:-1]
        guard = self._shell_chain_check(parent_segments)
        target = shlex.quote(validated_path)
        script = (
            "set -eu\n"
            f"root={shlex.quote(validated_root)}\n"
            f"target={target}\n"
            + guard
            # 在任何写/chown/chmod/mv 前在同一脚本内逐段校验所有祖先。
            + "check_chain\n"
            + 'if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
            + 'if [ -e "$target" ] && [ ! -f "$target" ]; then echo "target not a file" >&2; exit 23; fi\n'
            + 'tmp=$(mktemp "${target}.agent-bridge-tmp.XXXXXX")\n'
            + "trap 'rm -f \"$tmp\"' EXIT\n"
            + "umask 077\n"
            + 'cat > "$tmp"\n'
            + "check_chain\n"
            + 'if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
            + 'if [ -e "$target" ] && [ ! -f "$target" ]; then echo "target not a file" >&2; exit 23; fi\n'
            + 'if [ -L "$tmp" ] || [ ! -f "$tmp" ]; then echo "invalid temp file" >&2; exit 23; fi\n'
            + f"chown -h {int(uid)}:{int(gid)} \"$tmp\"\n"
            + f"chmod {mode:o} \"$tmp\"\n"
            # 替换前再次校验全部祖先与最终目标/临时文件，拒绝软链与类型变化。
            + "check_chain\n"
            + 'if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
            + 'if [ -e "$target" ] && [ ! -f "$target" ]; then echo "target not a file" >&2; exit 23; fi\n'
            + 'if [ -L "$tmp" ] || [ ! -f "$tmp" ]; then echo "invalid temp file" >&2; exit 23; fi\n'
            + 'mv -f "$tmp" "$target"\n'
            + "trap - EXIT\n"
        )
        self._run_script(script, input_text=content, action=action)

    def remove_managed_path(self, path: str, *, root: str, recursive: bool = False) -> bool:
        try:
            validated_root = normalize_remote_root_path(root, label="远端根路径", allow_empty=False)
            validated_path = normalize_remote_root_path(path, label="远端路径", allow_empty=False)
        except ValidationError:
            return False
        relative = self._relative_segments(validated_root, validated_path)
        if not relative:
            return False
        parent_segments = relative[:-1]
        guard = self._shell_chain_check(parent_segments)
        target = shlex.quote(validated_path)
        if recursive:
            remove_dir = (
                '    check_chain\n'
                '    if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
                '    rm -rf "$target"\n'
            )
        else:
            remove_dir = '    echo "target is directory" >&2; exit 23\n'
        script = (
            "set -eu\n"
            f"root={shlex.quote(validated_root)}\n"
            f"target={target}\n"
            + guard
            + "check_chain\n"
            + 'if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
            + 'if [ -e "$target" ]; then\n'
            + '  if [ -d "$target" ]; then\n'
            + remove_dir
            + '  elif [ -f "$target" ]; then\n'
            + '    check_chain\n'
            + '    if [ -L "$target" ]; then echo "symlink target" >&2; exit 23; fi\n'
            + '    rm -f "$target"\n'
            + '  else\n'
            + '    echo "unsupported target type" >&2; exit 23\n'
            + '  fi\n'
            + 'fi\n'
        )
        result = self.transport.run_remote(script, timeout=min(self._timeout, 20.0))
        if result.returncode == 23:
            logger.warning(
                "拒绝清理远端受管路径（软链/类型异常或越界） path=%s", path
            )
            return False
        return result.returncode == 0

    def summary(self) -> dict[str, Any]:
        """管理端状态摘要投影（绝不含 SSH 私钥路径）。"""
        return {
            "ssh_target": self.config.ssh_target,
            "ssh_port": self.config.ssh_port,
            "proxy_host": self.config.proxy_host,
            "data_root": self.config.data_root,
            "home_root": self.config.home_root,
            "port_pool": self.config.port_pool_text(),
            "cpus": self.config.cpus,
            "memory_mb": self.config.memory_mb,
            "internal_base_url": self.config.internal_base_url,
        }
