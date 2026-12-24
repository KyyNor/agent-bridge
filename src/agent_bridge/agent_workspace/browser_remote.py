"""远程浏览器「远程容器运行时」阶段 A：SSH 全远端操作与本地端口转发。

本模块把远程容器生命周期的所有动作收敛在 SSH 边界内：远端 ``docker`` / ``podman``
命令（run/inspect/rm/ps/logs/exec/network/image）、受管文件写入（``/config``、
下载策略、Selkies 密钥、``wm-rc.xml``）、就绪探测所需的本地端口转发，以及隧道
进程生命周期管理。代理层仍连接本机回环端口，因此 ``/agent-browser/`` 代理、同源
校验、Selkies Basic Auth 与一次性引导票据逻辑保持不变。

阶段 A 只支持 CPU 软件编码：远端容器不追加 GPU 参数、不探测远端 GPU，也不改变
本地 GPU 逻辑。SSH 私钥只保存路径，不进入日志、API 响应或前端；所有远端路径经
严格校验并 shell 引号转义，拒绝软链、越界与注入。远端不可达时返回明确错误，
不删除本地状态或其他用户的容器。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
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

# 本地隧道端口池与本地容器端口池（48900-48949）互斥，也与远端端口池隔离。
BROWSER_TUNNEL_PORT_BASE = 49900
BROWSER_TUNNEL_PORT_POOL_SIZE = 50
BROWSER_REMOTE_STATE_DIR_NAME = "browser-remote"
BROWSER_REMOTE_KNOWN_HOSTS_NAME = "known_hosts"
# SSH 隧道进程环境标记：用于校验持久化 tunnel_pid 仍是本服务启动的隧道，
# 并在服务重启后按本实例标记回收孤儿转发进程（不误杀 PID 复用的无关进程）。
BROWSER_TUNNEL_MARK_ENV = "AGENT_BRIDGE_BROWSER_TUNNEL"
BROWSER_TUNNEL_MARK_PREFIX = "agent-bridge-browser-tunnel"
BROWSER_REMOTE_PROFILE_SUBDIR = "profiles"
BROWSER_REMOTE_POLICY_SUBDIR = "policies"
BROWSER_REMOTE_SECRET_SUBDIR = "secrets"
BROWSER_REMOTE_WM_RC_FILENAME = "wm-rc.xml"
BROWSER_REMOTE_CONTAINER_NAME_PREFIX = "agent-bridge-browser"

SSH_CONNECT_TIMEOUT_SECONDS = 10.0
SSH_COMMAND_TIMEOUT_SECONDS = 60.0
SSH_TUNNEL_READY_TIMEOUT_SECONDS = 10.0
SSH_TUNNEL_CLOSE_GRACE_SECONDS = 3.0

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

    @classmethod
    def from_config(
        cls, remote: dict[str, Any], *, known_hosts_path: str
    ) -> RemoteBrowserConfig | None:
        if not remote_config_complete(remote):
            return None
        try:
            start, end = parse_remote_port_pool(remote.get("port_pool"))
            return cls(
                ssh_target=normalize_remote_ssh_target(remote.get("ssh_target")),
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
            )
        except ValidationError as exc:
            logger.warning("远程浏览器配置不完整或非法，暂不可启用：%s", exc)
            return None

    @classmethod
    def from_state(
        cls, state: dict[str, Any], *, known_hosts_path: str
    ) -> RemoteBrowserConfig:
        start, end = parse_remote_port_pool(state.get("remote_port_pool") or DEFAULT_REMOTE_PORT_POOL)
        return cls(
            ssh_target=str(state.get("remote_endpoint") or ""),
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
        }

    def digest_fields(self) -> dict[str, Any]:
        """进入 ``config_digest`` 的远程配置字段（不落明文状态）。"""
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


def _tunnel_instance_id(known_hosts_path: str) -> str:
    return hashlib.sha256(str(known_hosts_path or "").encode("utf-8")).hexdigest()[:16]


def tunnel_marker_prefix(known_hosts_path: str) -> str:
    return f"{BROWSER_TUNNEL_MARK_PREFIX}|{_tunnel_instance_id(known_hosts_path)}|"


def tunnel_marker(
    config: RemoteBrowserConfig, local_port: int, remote_port: int
) -> str:
    return "|".join([
        BROWSER_TUNNEL_MARK_PREFIX,
        _tunnel_instance_id(config.known_hosts_path),
        config.ssh_target,
        str(int(config.ssh_port)),
        str(int(local_port)),
        str(int(remote_port)),
    ])


def _parse_tunnel_marker(marker: str) -> tuple[str, int, int, int] | None:
    parts = str(marker or "").split("|")
    if len(parts) != 6 or parts[0] != BROWSER_TUNNEL_MARK_PREFIX:
        return None
    try:
        ssh_port, local_port, remote_port = int(parts[3]), int(parts[4]), int(parts[5])
    except ValueError:
        return None
    if ssh_port <= 0 or local_port <= 0 or remote_port <= 0 or not parts[2]:
        return None
    return parts[2], ssh_port, local_port, remote_port


@dataclass(frozen=True)
class TunnelIdentityExpectation:
    """校验持久化 PID 是否仍是本次配置启动的 SSH 隧道。"""

    marker: str
    local_port: int
    remote_port: int
    ssh_target: str
    ssh_port: int
    ssh_key_path: str
    known_hosts_path: str

    @classmethod
    def from_config(
        cls, config: RemoteBrowserConfig, local_port: int, remote_port: int
    ) -> "TunnelIdentityExpectation":
        return cls(
            marker=tunnel_marker(config, local_port, remote_port),
            local_port=int(local_port),
            remote_port=int(remote_port),
            ssh_target=config.ssh_target,
            ssh_port=int(config.ssh_port),
            ssh_key_path=config.ssh_key_path,
            known_hosts_path=config.known_hosts_path,
        )


def _parse_env_entries(entries: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            continue
        key, value = entry.split("=", 1)
        if key:
            result[key] = value
    return result


def _read_linux_process_identity(pid: int) -> dict[str, Any] | None:
    proc = Path(f"/proc/{int(pid)}")
    try:
        uid = proc.stat().st_uid
        cmdline = proc.joinpath("cmdline").read_bytes()
        environ = proc.joinpath("environ").read_bytes()
    except OSError:
        return None
    args = [
        item.decode("utf-8", errors="replace")
        for item in cmdline.split(b"\0")
        if item
    ]
    env = _parse_env_entries([
        item.decode("utf-8", errors="replace")
        for item in environ.split(b"\0")
        if item
    ])
    return {"pid": int(pid), "uid": uid, "args": args, "environ": env}


def _read_ps_process_identity(pid: int) -> dict[str, Any] | None:
    try:
        result = subprocess.run(
            ["ps", "eww", "-p", str(int(pid)), "-o", "uid=,command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    line = (result.stdout or "").strip()
    if not line:
        return None
    try:
        uid_text, raw = line.split(None, 1)
        uid = int(uid_text)
    except ValueError:
        return None
    marker = ""
    for token in raw.split():
        if token.startswith(f"{BROWSER_TUNNEL_MARK_ENV}="):
            marker = token.split("=", 1)[1]
            break
    return {
        "pid": int(pid),
        "uid": uid,
        "args": None,
        "raw_args": raw,
        "environ": {BROWSER_TUNNEL_MARK_ENV: marker} if marker else None,
    }


def _process_identity(pid: int) -> dict[str, Any] | None:
    """读取进程身份：Linux 用 /proc，其它平台回退 ps（无 /proc 时环境标记可能缺失）。"""
    if not _pid_alive(pid):
        return None
    if Path("/proc").is_dir():
        return _read_linux_process_identity(pid)
    return _read_ps_process_identity(pid)


def _identity_matches(identity: dict[str, Any] | None, expected: TunnelIdentityExpectation) -> bool:
    if not identity:
        return False
    uid = identity.get("uid")
    if uid is None or int(uid) != os.geteuid():
        return False
    environ = identity.get("environ")
    if not environ or environ.get(BROWSER_TUNNEL_MARK_ENV) != expected.marker:
        return False
    forward = f"127.0.0.1:{int(expected.local_port)}:127.0.0.1:{int(expected.remote_port)}"
    args = identity.get("args")
    if isinstance(args, list):
        if not args or Path(str(args[0])).name != "ssh":
            return False
        if "-N" not in args:
            return False

        def _arg_after(flag: str) -> str | None:
            for index, token in enumerate(args):
                if token == flag and index + 1 < len(args):
                    return str(args[index + 1])
            return None

        if _arg_after("-L") != forward:
            return False
        if str(expected.ssh_target) not in args:
            return False
        if _arg_after("-p") != str(int(expected.ssh_port)):
            return False
        if expected.ssh_key_path and _arg_after("-i") != expected.ssh_key_path:
            return False
        if expected.known_hosts_path:
            if f"UserKnownHostsFile={expected.known_hosts_path}" not in args:
                return False
        return True
    raw = str(identity.get("raw_args") or "")
    if not raw:
        return False
    required = [
        "ssh", "-N", "-L", forward,
        f"UserKnownHostsFile={expected.known_hosts_path}" if expected.known_hosts_path else "",
        str(expected.ssh_target), "-p", str(int(expected.ssh_port)),
    ]
    if expected.ssh_key_path:
        required.extend(["-i", expected.ssh_key_path])
    return all(item in raw for item in required if item)


def _kill_signal(pid: int, sig: int) -> bool:
    try:
        os.kill(int(pid), sig)
        return True
    except OSError:
        return False


def _terminate_owned_pid(
    pid: int, expected: TunnelIdentityExpectation, *, grace_seconds: float
) -> bool:
    """只向身份仍匹配的隧道进程发信号；不匹配/已退出时仅返回并让调用方清状态。"""
    pid = int(pid or 0)
    if pid <= 0 or not _pid_alive(pid):
        return True

    def still_ours() -> bool:
        return _identity_matches(_process_identity(pid), expected)

    if not still_ours():
        logger.warning(
            "SSH 隧道 PID 身份不匹配或已退出，跳过终止并仅清理状态 pid=%s", pid
        )
        return True
    _kill_signal(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if not _pid_alive(pid) or not still_ours():
            return True
        time.sleep(0.05)
    if not _pid_alive(pid) or not still_ours():
        return True
    _kill_signal(pid, signal.SIGKILL)
    deadline = time.monotonic() + max(0.2, grace_seconds)
    while time.monotonic() < deadline:
        if not _pid_alive(pid) or not still_ours():
            return True
        time.sleep(0.05)
    return not _pid_alive(pid) or not still_ours()


def _iter_process_identities() -> Iterator[tuple[int, dict[str, Any]]]:
    if Path("/proc").is_dir():
        try:
            entries = list(os.scandir("/proc"))
        except OSError:
            return
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            identity = _read_linux_process_identity(pid)
            if identity is not None:
                yield pid, identity
        return
    try:
        result = subprocess.run(
            ["ps", "eww", "-axo", "pid=,uid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    if result.returncode != 0:
        return
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, uid = int(parts[0]), int(parts[1])
        raw = parts[2]
        marker = ""
        for token in raw.split():
            if token.startswith(f"{BROWSER_TUNNEL_MARK_ENV}="):
                marker = token.split("=", 1)[1]
                break
        if not marker:
            continue
        yield pid, {
            "pid": pid,
            "uid": uid,
            "args": None,
            "raw_args": raw,
            "environ": {BROWSER_TUNNEL_MARK_ENV: marker},
        }


def recover_orphan_tunnels(known_hosts_path: str) -> int:
    """按本实例环境标记回收遗留的 SSH 端口转发孤儿进程。"""
    prefix = tunnel_marker_prefix(known_hosts_path)
    reclaimed = 0
    for pid, identity in _iter_process_identities():
        environ = identity.get("environ") or {}
        marker = str(environ.get(BROWSER_TUNNEL_MARK_ENV) or "")
        if not marker.startswith(prefix):
            continue
        parsed = _parse_tunnel_marker(marker)
        if parsed is None:
            continue
        ssh_target, ssh_port, local_port, remote_port = parsed
        expected = TunnelIdentityExpectation(
            marker=marker,
            local_port=local_port,
            remote_port=remote_port,
            ssh_target=ssh_target,
            ssh_port=ssh_port,
            ssh_key_path="",
            known_hosts_path=known_hosts_path,
        )
        if not _identity_matches(identity, expected):
            continue
        before = _pid_alive(pid)
        _terminate_owned_pid(pid, expected, grace_seconds=SSH_TUNNEL_CLOSE_GRACE_SECONDS)
        if before:
            reclaimed += 1
            logger.info(
                "已回收遗留 SSH 浏览器隧道 pid=%s local_port=%s remote_port=%s",
                pid,
                local_port,
                remote_port,
            )
    return reclaimed


class SSHTunnelHandle:
    """``ssh -N -L`` 隧道子进程句柄。"""

    def __init__(self, process: subprocess.Popen) -> None:
        self.process = process
        self.pid = int(process.pid)

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def terminate(self) -> None:
        try:
            self.process.terminate()
        except OSError:
            pass

    def wait(self, timeout: float | None = None) -> bool:
        try:
            return self.process.wait(timeout=timeout) is not None
        except Exception:
            return False

    def kill(self) -> None:
        try:
            self.process.kill()
        except OSError:
            pass


class SSHTransport:
    """基于 OpenSSH CLI 的远端命令执行与本地端口转发。"""

    def __init__(
        self,
        config: RemoteBrowserConfig,
        *,
        connect_timeout: float = SSH_CONNECT_TIMEOUT_SECONDS,
        command_timeout: float = SSH_COMMAND_TIMEOUT_SECONDS,
        tunnel_ready_timeout: float = SSH_TUNNEL_READY_TIMEOUT_SECONDS,
    ) -> None:
        self.config = config
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._tunnel_ready_timeout = tunnel_ready_timeout

    def _base_args(self, *, tty: bool = False) -> list[str]:
        _ensure_known_hosts_file(self.config.known_hosts_path)
        args = ["ssh"]
        if not tty:
            args.append("-T")
        args.extend([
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
        ])
        return args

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

    def start_tunnel(self, local_port: int, remote_port: int) -> SSHTunnelHandle:
        argv = [
            *self._base_args(tty=True),
            "-N",
            "-o", "ExitOnForwardFailure=yes",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        ]
        env = os.environ.copy()
        env[BROWSER_TUNNEL_MARK_ENV] = tunnel_marker(self.config, local_port, remote_port)
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        except OSError as exc:
            raise RemoteCommandError(f"启动 SSH 端口转发失败：{exc}") from exc
        handle = SSHTunnelHandle(process)
        deadline = time.monotonic() + self._tunnel_ready_timeout
        while time.monotonic() < deadline:
            if not handle.is_alive():
                raise RemoteCommandError("SSH 端口转发进程提前退出")
            if self._local_port_listening(local_port):
                return handle
            time.sleep(0.1)
        handle.terminate()
        handle.wait(timeout=2.0)
        handle.kill()
        raise RemoteCommandError(f"SSH 端口转发未在 {self._tunnel_ready_timeout:.0f} 秒内就绪")

    @staticmethod
    def _local_port_listening(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            return sock.connect_ex(("127.0.0.1", port)) == 0


class SSHTunnelManager:
    """管理本机 SSH 本地转发进程：启动、存活判断与停止清理。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handles: dict[int, Any] = {}

    def add(self, handle: Any) -> int:
        pid = int(getattr(handle, "pid", 0) or 0)
        if pid <= 0:
            raise RemoteCommandError("SSH 端口转发未返回有效进程 ID")
        with self._lock:
            self._handles[pid] = handle
        return pid

    def is_alive(
        self, pid: int, *, expected: TunnelIdentityExpectation | None = None
    ) -> bool:
        pid = int(pid or 0)
        if pid <= 0:
            return False
        with self._lock:
            handle = self._handles.get(pid)
        if handle is not None:
            try:
                return bool(handle.is_alive())
            except Exception:
                return False
        if expected is None:
            # 缺少身份校验条件的持久化 PID 一律不视为可用，避免 PID 复用误判。
            return False
        return _identity_matches(_process_identity(pid), expected)

    def close(
        self,
        pid: int,
        *,
        expected: TunnelIdentityExpectation | None = None,
        grace_seconds: float = SSH_TUNNEL_CLOSE_GRACE_SECONDS,
    ) -> bool:
        pid = int(pid or 0)
        if pid <= 0:
            return True
        with self._lock:
            handle = self._handles.pop(pid, None)
        if handle is not None:
            try:
                handle.terminate()
                handle.wait(timeout=grace_seconds)
                if handle.is_alive():
                    handle.kill()
                    handle.wait(timeout=grace_seconds)
                return not handle.is_alive()
            except Exception:
                return not self.is_alive(pid, expected=expected)
        if expected is None:
            # 无法校验身份时不发信号，仅让调用方清理状态。
            return True
        return _terminate_owned_pid(pid, expected, grace_seconds=grace_seconds)

    def close_all(self) -> None:
        with self._lock:
            pids = list(self._handles)
        for pid in pids:
            self.close(pid)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class SSHBrowserRuntime:
    """通过 SSH 操作远端 Docker/Podman 的浏览器运行时适配器。

    接口与本地 ``DockerCliBrowserRuntime`` 对齐，并补充远端受管文件写入与
    SSH 本地端口转发的生命周期方法。所有容器操作只在远端执行，不在本机
    执行容器命令；阶段 A 的 ``gpu_capabilities`` 始终返回无 GPU。
    """

    def __init__(
        self,
        config: RemoteBrowserConfig,
        *,
        transport: Any = None,
        tunnel_manager: SSHTunnelManager | None = None,
        timeout: float = SSH_COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        self.config = config
        self.transport = transport or SSHTransport(config)
        self.tunnel_manager = tunnel_manager or SSHTunnelManager()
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
    ) -> bool:
        # 延迟导入避免与 browser_service 循环依赖；复用同一 Chromium 启动参数。
        from agent_bridge.agent_workspace.browser_service import (
            BROWSER_CHROMIUM_WRAPPER,
            BROWSER_CONTAINER_ENV_WRAPPER,
            BROWSER_EXEC_TIMEOUT_SECONDS,
            chromium_launch_args,
        )

        extra_args = chromium_launch_args(url, chrome_spki=chrome_spki)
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

    # -- 隧道 --

    def open_tunnel(self, local_port: int, remote_port: int) -> int:
        handle = self.transport.start_tunnel(local_port, remote_port)
        return self.tunnel_manager.add(handle)

    def _tunnel_expectation(
        self, local_port: int, remote_port: int
    ) -> TunnelIdentityExpectation | None:
        if int(local_port) <= 0 or int(remote_port) <= 0:
            return None
        return TunnelIdentityExpectation.from_config(
            self.config, int(local_port), int(remote_port)
        )

    def tunnel_alive(self, pid: int, *, local_port: int = 0, remote_port: int = 0) -> bool:
        return self.tunnel_manager.is_alive(
            pid, expected=self._tunnel_expectation(local_port, remote_port)
        )

    def close_tunnel(self, pid: int, *, local_port: int = 0, remote_port: int = 0) -> bool:
        return self.tunnel_manager.close(
            pid, expected=self._tunnel_expectation(local_port, remote_port)
        )

    def close_all_tunnels(self) -> None:
        self.tunnel_manager.close_all()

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
            "data_root": self.config.data_root,
            "home_root": self.config.home_root,
            "port_pool": self.config.port_pool_text(),
            "cpus": self.config.cpus,
            "memory_mb": self.config.memory_mb,
            "internal_base_url": self.config.internal_base_url,
        }
