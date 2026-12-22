"""每业务用户一个 LinuxServer Chromium 远程浏览器容器。

宿主上的 DSH / Pi / DSH Bots 工作台保持不变；每个业务用户按需启动一个
``lscr.io/linuxserver/chromium`` 容器，容器内 Chromium 通过一次性引导票据自动
登录 Agent Bridge 并打开对应工作台页面。Agent Bridge 只把容器的 Selkies HTTP /
WebSocket 暴露在 ``127.0.0.1`` 动态端口上，用户浏览器经 ``/agent-browser/``
反向代理访问，鉴权与同源校验在平台层完成。

容器生命周期完全由本服务托管：状态落盘（``run/browser-runtimes``）、每用户锁
防并发重复创建、空闲守护线程回收、服务启动 ``recover()`` 清理遗留容器、退出
``stop_all()`` 接入 ShutdownStep。Docker 不可用或镜像未预拉取时明确降级，不
影响现有 Web 与终端工作台。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from agent_bridge.agent_workspace.launcher import resolve_linux_identity
from agent_bridge.core.config import load_server_config
from agent_bridge.core.domain import BackendUnavailable, ValidationError
from agent_bridge.core.timeutil import utc_iso

logger = logging.getLogger(__name__)

# 代理与引导路径：Selkies 通过 SUBFOLDER 挂载在同一前缀下。
BROWSER_PROXY_PREFIX = "/agent-browser"
BROWSER_BOOTSTRAP_PATH = "/agent-browser/bootstrap"

# 镜像固定在 2026-12-19 的 Selkies 栈版本；升级镜像时同步更新本常量。
DEFAULT_BROWSER_IMAGE = "lscr.io/linuxserver/chromium:version-4e17f678"
DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES = 30
DEFAULT_BROWSER_MAX_CONTAINERS = 10
DEFAULT_BROWSER_MEMORY_MB = 2048
DEFAULT_BROWSER_CPUS = 2.0
# 固定资源边界：官方要求 --shm-size=1gb；Chromium 多进程需要足够 pids 上限。
BROWSER_PIDS_LIMIT = 2048
# 容器只把 Selkies 端口发布到 127.0.0.1 的动态端口池。
BROWSER_PORT_BASE = 48900
BROWSER_PORT_POOL_SIZE = 50
BROWSER_STARTUP_TIMEOUT_SECONDS = 120.0
BROWSER_REAP_INTERVAL_SECONDS = 60.0
# 一次性引导票据与容器内 SSO Cookie 的有效期。
BROWSER_BOOTSTRAP_TTL_SECONDS = 300.0
BROWSER_SESSION_TTL_MINUTES = 720
BROWSER_STATE_DIR_NAME = "browser-runtimes"
BROWSER_PROFILE_DIR_NAME = "browser-profiles"
BROWSER_CONTAINER_PREFIX = "agent-bridge-browser"

# 引导票据只允许跳转到工作台代理前缀，避免变成开放重定向。
ALLOWED_NEXT_PREFIXES = (
    "/agent-workspace/",
    "/agent-workspace-shared/",
    "/agent-workspace-pi/",
    "/agent-workspace-pi-shared/",
    "/agent-workspace-dshbot/",
    "/agent-workspace-dshbot-shared/",
)

_USER_ID_PATTERN = re.compile(r"^[^/\\\s]+$")
_TICKET_QUERY_PATTERN = re.compile(r"(ticket=)[^&\s'\"]+", re.IGNORECASE)


def _safe_key(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in value)


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _validate_next_path(value: str) -> str:
    path = str(value or "").strip()
    if (
        not path.startswith("/")
        or path.startswith("//")
        or len(path) > 1024
        or any(ch in path for ch in "\r\n\t")
    ):
        raise ValidationError("远程浏览器目标路径不合法")
    if not any(path.startswith(prefix) for prefix in ALLOWED_NEXT_PREFIXES):
        raise ValidationError("远程浏览器只允许打开工作台页面")
    return path


def sanitize_browser_text(value: str, *, max_chars: int = 1200) -> str:
    """清理会进入日志或错误信息的容器/Docker 文本：隐藏引导票据并截断。"""
    cleaned = _TICKET_QUERY_PATTERN.sub(r"\1***", str(value or ""))
    return cleaned[-max_chars:]


class BrowserContainerError(RuntimeError):
    """Docker CLI 操作失败（消息已清理，不含票据）。"""


class BrowserBootstrapTicketRegistry:
    """进程内一次性引导票据：绑定业务用户与目标路径，短时有效且只能消费一次。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = BROWSER_BOOTSTRAP_TTL_SECONDS,
        max_entries: int = 1024,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._tickets: dict[str, dict[str, Any]] = {}

    def issue(self, *, user_id: str, user_name: str, next_path: str) -> str:
        normalized_path = _validate_next_path(next_path)
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune(now)
            # 同一用户只保留最新票据：重新进入时旧的未消费票据立即失效。
            for key, entry in list(self._tickets.items()):
                if entry.get("user_id") == user_id:
                    self._tickets.pop(key, None)
            self._tickets[_token_digest(token)] = {
                "user_id": user_id,
                "user_name": user_name or user_id,
                "next_path": normalized_path,
                "expires_at": now + self._ttl_seconds,
            }
            if len(self._tickets) > self._max_entries:
                oldest = min(self._tickets.items(), key=lambda item: item[1]["expires_at"])[0]
                self._tickets.pop(oldest, None)
        return token

    def consume(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            entry = self._tickets.pop(_token_digest(token), None)
        return dict(entry) if entry is not None else None

    def revoke_for_user(self, user_id: str) -> None:
        with self._lock:
            for key, entry in list(self._tickets.items()):
                if entry.get("user_id") == user_id:
                    self._tickets.pop(key, None)

    def revoke_all(self) -> None:
        with self._lock:
            self._tickets.clear()

    def _prune(self, now: float) -> None:
        expired = [
            key for key, entry in self._tickets.items()
            if float(entry.get("expires_at") or 0.0) <= now
        ]
        for key in expired:
            self._tickets.pop(key, None)


class DockerCliBrowserRuntime:
    """Docker CLI 适配器：不引入 Docker SDK，便于测试注入替身。"""

    def __init__(self, docker_bin: str | None = None, *, timeout: float = 60.0) -> None:
        self._docker_bin = docker_bin or os.environ.get("AGENT_BRIDGE_DOCKER_BIN", "docker")
        self._timeout = timeout

    def _run(
        self,
        args: list[str],
        *,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self._docker_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout or self._timeout,
            check=False,
        )

    def status(self) -> dict[str, object]:
        try:
            result = self._run(["version", "--format", "{{.Server.Version}}"], timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"available": False, "message": f"Docker 不可用：{exc}"}
        if result.returncode:
            message = (result.stderr or result.stdout).strip() or "无法连接 Docker daemon"
            return {"available": False, "message": f"Docker 不可用：{sanitize_browser_text(message, max_chars=300)}"}
        return {"available": True, "version": result.stdout.strip(), "message": "本地 Docker 运行时已就绪"}

    def image_exists(self, image: str) -> bool:
        try:
            result = self._run(["image", "inspect", image], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        try:
            result = self._run(["run", "-d", *args], timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(f"启动远程浏览器容器失败：{sanitize_browser_text(str(exc), max_chars=300)}") from exc
        if result.returncode:
            message = (result.stderr or result.stdout).strip() or "docker run 失败"
            raise BrowserContainerError(f"启动远程浏览器容器失败：{sanitize_browser_text(message, max_chars=600)}")
        container_id = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
        if not container_id:
            raise BrowserContainerError("启动远程浏览器容器失败：docker run 未返回容器 ID")
        return container_id

    def inspect_running(self, ref: str) -> bool:
        try:
            result = self._run(["inspect", "-f", "{{.State.Running}}", ref], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0 and result.stdout.strip().lower() == "true"

    def remove(self, ref: str) -> bool:
        try:
            result = self._run(["rm", "-f", ref], timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode == 0:
            return True
        message = (result.stderr or result.stdout).lower()
        # 容器已经不存在视为清理成功，避免遗留状态文件。
        return "no such container" in message or "no such object" in message

    def list_ids(self, labels: dict[str, str]) -> list[str]:
        args = ["ps", "-aq"]
        for key, value in labels.items():
            args.extend(["--filter", f"label={key}={value}"])
        try:
            result = self._run(args, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return []
        if result.returncode:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def logs(self, ref: str, *, lines: int = 30) -> str:
        try:
            result = self._run(["logs", "--tail", str(lines), ref], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return sanitize_browser_text((result.stdout or "") + (result.stderr or ""), max_chars=1200)


class BrowserContainerService:
    """按业务用户托管远程浏览器容器。"""

    def __init__(
        self,
        *,
        paths,
        configs,
        access,
        admins: set[str],
        docker_client=None,
        passwd_lookup=None,
        tickets: BrowserBootstrapTicketRegistry | None = None,
        probe_http=None,
    ) -> None:
        self.paths = paths
        self._configs = configs
        self._access = access
        self.admins = admins
        self._docker = docker_client or DockerCliBrowserRuntime()
        self._passwd_lookup = passwd_lookup
        self._tickets = tickets or BrowserBootstrapTicketRegistry()
        self._probe_http = probe_http or self._probe_selkies_http
        self._lock = threading.RLock()
        self._user_locks: dict[str, threading.Lock] = {}
        self._user_locks_guard = threading.Lock()
        self._starting: set[str] = set()
        self._target_cache: dict[str, tuple[float, str]] = {}
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._status_cache_lock = threading.Lock()
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    # -- 配置与可用性 --

    def _config(self) -> dict[str, Any]:
        return self._configs.browser_config_for_runtime()

    def docker_status(self, *, refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._status_cache_lock:
            if not refresh and self._status_cache is not None:
                cached_at, cached = self._status_cache
                if now - cached_at < 15.0:
                    return dict(cached)
        try:
            status = dict(self._docker.status())
        except Exception as exc:  # 防御自定义 docker 客户端抛错
            status = {"available": False, "message": f"Docker 不可用：{sanitize_browser_text(str(exc), max_chars=300)}"}
        with self._status_cache_lock:
            self._status_cache = (now, dict(status))
        return status

    def availability(self) -> dict[str, Any]:
        """入口降级判断：配置开关、Docker daemon 与镜像是否就绪。"""
        config = self._config()
        image = str(config.get("image") or DEFAULT_BROWSER_IMAGE)
        if not config.get("enabled", True):
            return {
                "available": False,
                "enabled": False,
                "reason": "远程浏览器已在系统管理中关闭",
                "image": image,
                "docker": self.docker_status(),
            }
        docker = self.docker_status()
        if not docker.get("available"):
            return {
                "available": False,
                "enabled": True,
                "reason": str(docker.get("message") or "Docker 不可用"),
                "image": image,
                "docker": docker,
            }
        try:
            image_present = bool(self._docker.image_exists(image))
        except Exception:
            image_present = False
        if not image_present:
            return {
                "available": False,
                "enabled": True,
                "reason": f"远程浏览器镜像未就绪，请在部署机执行 docker pull {image}",
                "image": image,
                "image_present": False,
                "docker": docker,
            }
        return {
            "available": True,
            "enabled": True,
            "reason": "",
            "image": image,
            "image_present": True,
            "docker": docker,
        }

    def require_available(self) -> dict[str, Any]:
        """启动会话前校验；不可用时抛出带明确原因的领域错误。"""
        availability = self.availability()
        if availability.get("available"):
            return availability
        if not availability.get("enabled", True):
            raise ValidationError(str(availability.get("reason") or "远程浏览器已在系统管理中关闭"))
        raise BackendUnavailable(str(availability.get("reason") or "远程浏览器不可用"))

    # -- 会话入口 --

    def ensure_session(
        self,
        user_id: str,
        *,
        user_name: str,
        agent: str,
        scope: str,
        profile_key: str | None,
        target_path: str,
        runtime_started_at: str | None = None,
    ) -> dict[str, Any]:
        """确保当前业务用户的远程浏览器容器运行并自动打开目标工作台页面。"""
        normalized_user = self._require_user_id(user_id)
        if scope not in {"personal", "shared"}:
            raise ValidationError(f"工作空间范围不合法：{scope!r}")
        target_path = _validate_next_path(target_path)
        config = self._config()
        self.require_available()
        group_key = self._access.actor_group_key(normalized_user, required=True)
        group_config = self._configs.group_config_for_runtime(group_key)
        if group_config is None:
            raise ValidationError(f"小组 {group_key} 尚未配置工作台 Linux 用户")
        linux_user = str(group_config.get("linux_user") or group_key)
        identity = resolve_linux_identity(linux_user, self._passwd_lookup)
        home = identity.home
        if not home.exists() or not home.is_dir():
            raise ValidationError(f"Linux 用户 {linux_user} 的 home 目录不存在：{home}")
        target_key = f"{agent}:{scope}:{profile_key or ''}:{runtime_started_at or ''}"

        user_lock = self._user_lock(normalized_user)
        with user_lock:
            state = self._read_state(normalized_user)
            if self._is_reusable(state, target_key):
                self._touch_state_locked(normalized_user, state)
                logger.info(
                    "远程浏览器复用存量容器 user=%s container=%s port=%s target=%s",
                    normalized_user,
                    state.get("container_id"),
                    state.get("port"),
                    target_key,
                )
                return self._session_payload(state)
            if state is not None:
                self._stop_state_locked(normalized_user, state, strict=True)
            self._reserve_slot(normalized_user, config)
            try:
                state = self._start_container(
                    normalized_user,
                    user_name=user_name,
                    group_key=group_key,
                    linux_user=linux_user,
                    identity=identity,
                    agent=agent,
                    scope=scope,
                    profile_key=profile_key,
                    target_path=target_path,
                    target_key=target_key,
                    config=config,
                )
            finally:
                self._release_slot(normalized_user)
        return self._session_payload(state)

    def require_target(self, user_id: str) -> str | None:
        """代理层解析当前用户的 Selkies 上游；未运行或归属变化返回 None。"""
        normalized_user = self._require_user_id(user_id)
        with self._lock:
            state = self._read_state(normalized_user)
            if not state:
                return None
            group_key = self._access.actor_group_key(normalized_user, required=True)
            group_config = self._configs.group_config_for_runtime(group_key)
            linux_user = str(group_config.get("linux_user") or group_key) if group_config else ""
            if (
                not group_config
                or state.get("group_key") != group_key
                or state.get("linux_user") != linux_user
            ):
                logger.warning(
                    "远程浏览器归属或小组配置变化，回收容器 user=%s old_group=%s new_group=%s",
                    normalized_user,
                    state.get("group_key"),
                    group_key,
                )
                self._stop_state_locked(normalized_user, state, strict=False)
                return None
            ref = str(state.get("container_id") or state.get("container_name") or "")
            port = int(state.get("port") or 0)
            if not ref or port <= 0:
                self._stop_state_locked(normalized_user, state, strict=False)
                return None
            target = f"http://127.0.0.1:{port}"
            cached = self._target_cache.get(normalized_user)
            if cached is not None and cached[1] == target and time.monotonic() - cached[0] < 5.0:
                self._touch_state_locked(normalized_user, state)
                return target
            if not self._container_alive(state) or not self._probe(port):
                logger.info("远程浏览器容器不可用，清理状态 user=%s container=%s", normalized_user, ref)
                self._target_cache.pop(normalized_user, None)
                self._stop_state_locked(normalized_user, state, strict=False)
                return None
            self._target_cache[normalized_user] = (time.monotonic(), target)
            self._touch_state_locked(normalized_user, state)
            return target

    def stop_user_session(self, user_id: str) -> dict[str, Any]:
        normalized_user = self._require_user_id(user_id)
        with self._user_lock(normalized_user):
            with self._lock:
                state = self._read_state(normalized_user)
                stopped = self._stop_state_locked(normalized_user, state, strict=False) if state else False
            self._tickets.revoke_for_user(normalized_user)
        return {"user_id": normalized_user, "stopped": bool(stopped)}

    def status(self, user_id: str) -> dict[str, Any]:
        """面向业务用户的状态视图：不暴露端口与容器 ID。"""
        normalized_user = self._require_user_id(user_id)
        state = self._read_state(normalized_user)
        payload: dict[str, Any] = {
            "user_id": normalized_user,
            "status": "stopped",
            "agent": None,
            "scope": None,
            "profile_key": None,
            "linux_user": "",
            "started_at": None,
            "last_access_at": None,
            "idle_minutes": None,
            "browser_url": BROWSER_PROXY_PREFIX + "/",
        }
        if not state:
            return payload
        alive = self._container_alive(state)
        port = int(state.get("port") or 0)
        started_at = float(state.get("started_at") or 0.0)
        last_access_at = float(state.get("last_access_at") or started_at)
        if alive and self._probe(port):
            status = "running"
        elif alive and (time.time() - started_at) < BROWSER_STARTUP_TIMEOUT_SECONDS:
            status = "starting"
        elif alive:
            status = "unhealthy"
        else:
            status = "stopped"
        payload.update({
            "status": status,
            "agent": state.get("agent"),
            "scope": state.get("scope"),
            "profile_key": state.get("profile_key"),
            "linux_user": str(state.get("linux_user") or ""),
            "started_at": utc_iso_from_epoch(started_at),
            "last_access_at": utc_iso_from_epoch(last_access_at),
            "idle_minutes": round(max(0.0, time.time() - last_access_at) / 60.0, 1),
        })
        return payload

    def issue_bootstrap_ticket(self, *, user_id: str, user_name: str, next_path: str) -> str:
        return self._tickets.issue(user_id=user_id, user_name=user_name, next_path=next_path)

    def consume_bootstrap_ticket(self, token: str) -> dict[str, Any] | None:
        return self._tickets.consume(token)

    def session_cookie_secure(self) -> bool:
        """容器内浏览器访问 Agent Bridge 的地址为 HTTPS 时，SSO Cookie 才加 Secure。"""
        return self._internal_base_url(self._config()).startswith("https://")

    # -- 容器启动与停止 --

    def _is_reusable(self, state: dict[str, Any] | None, target_key: str) -> bool:
        if not state or state.get("target_key") != target_key:
            return False
        port = int(state.get("port") or 0)
        return port > 0 and self._container_alive(state) and self._probe(port)

    def _start_container(
        self,
        user_id: str,
        *,
        user_name: str,
        group_key: str,
        linux_user: str,
        identity,
        agent: str,
        scope: str,
        profile_key: str | None,
        target_path: str,
        target_key: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        total_started = time.monotonic()
        image = str(config.get("image") or DEFAULT_BROWSER_IMAGE)
        port = self._available_port()
        config_dir = self._profile_dir(user_id)
        self._prepare_profile_dir(config_dir, identity)
        internal_base = self._internal_base_url(config)
        ticket = self._tickets.issue(
            user_id=user_id, user_name=user_name, next_path=target_path
        )
        bootstrap_url = (
            f"{internal_base}{BROWSER_BOOTSTRAP_PATH}?ticket={quote(ticket, safe='')}"
        )
        container_name = self._container_name(user_id)
        state: dict[str, Any] = {
            "user_id": user_id,
            "group_key": group_key,
            "linux_user": linux_user,
            "agent": agent,
            "scope": scope,
            "profile_key": profile_key,
            "target_path": target_path,
            "target_key": target_key,
            "container_name": container_name,
            "container_id": None,
            "port": port,
            "config_dir": str(config_dir),
            "status": "starting",
            "started_at": time.time(),
            "last_access_at": time.time(),
        }
        # 先落状态再启动：进程在 docker run 与状态写入之间崩溃时，recover()
        # 仍能按 container_name 清理遗留容器。
        self._write_state(user_id, state)
        self._mark_managed()
        # 同名遗留容器（例如状态文件丢失）先移除，避免 docker run 名称冲突。
        self._safe_remove(container_name)
        args = self._build_run_args(
            container_name=container_name,
            image=image,
            port=port,
            identity=identity,
            config_dir=config_dir,
            bootstrap_url=bootstrap_url,
            user_id=user_id,
            config=config,
        )
        logger.info(
            "远程浏览器容器开始启动 user=%s image=%s port=%s config_dir=%s linux_user=%s",
            user_id,
            image,
            port,
            config_dir,
            linux_user,
        )
        try:
            container_id = self._docker.run_detached(args, timeout=120.0)
        except BrowserContainerError as exc:
            self._remove_state(user_id)
            self._tickets.revoke_for_user(user_id)
            logger.error("远程浏览器容器启动失败 user=%s 原因=%s", user_id, exc)
            raise BackendUnavailable(str(exc)) from exc
        except Exception as exc:
            self._remove_state(user_id)
            self._tickets.revoke_for_user(user_id)
            message = sanitize_browser_text(str(exc), max_chars=300)
            logger.error("远程浏览器容器启动异常 user=%s 原因=%s", user_id, message, exc_info=True)
            raise BackendUnavailable(f"启动远程浏览器容器失败：{message}") from exc
        state["container_id"] = container_id
        self._write_state(user_id, state)
        if not self._wait_until_ready(port, state):
            tail = self._docker.logs(container_id, lines=30) if hasattr(self._docker, "logs") else ""
            self._stop_state_locked(user_id, state, strict=False)
            self._tickets.revoke_for_user(user_id)
            detail = f"，日志尾部：{tail}" if tail else ""
            raise BackendUnavailable(
                f"远程浏览器容器在 {BROWSER_STARTUP_TIMEOUT_SECONDS:.0f} 秒内未就绪{detail}"
            )
        state["status"] = "running"
        state["last_access_at"] = time.time()
        self._write_state(user_id, state)
        logger.info(
            "远程浏览器容器已就绪 user=%s container=%s port=%s 耗时=%.1fs",
            user_id,
            container_id,
            port,
            time.monotonic() - total_started,
        )
        return state

    def _build_run_args(
        self,
        *,
        container_name: str,
        image: str,
        port: int,
        identity,
        config_dir: Path,
        bootstrap_url: str,
        user_id: str,
        config: dict[str, Any],
    ) -> list[str]:
        memory_mb = int(config.get("memory_mb") or DEFAULT_BROWSER_MEMORY_MB)
        cpus = float(config.get("cpus") or DEFAULT_BROWSER_CPUS)
        root_label = self._root_label()
        return [
            "--name", container_name,
            "--label", "com.agent-bridge.managed=true",
            "--label", "com.agent-bridge.browser=true",
            "--label", f"com.agent-bridge.browser.user={_safe_key(user_id)}",
            "--label", f"com.agent-bridge.browser.root={root_label}",
            "--hostname", "agent-bridge-browser",
            "--shm-size", "1gb",
            "--memory", f"{memory_mb}m",
            "--cpus", str(cpus),
            "--pids-limit", str(BROWSER_PIDS_LIMIT),
            "--security-opt", "no-new-privileges",
            "--add-host", "host.docker.internal:host-gateway",
            "-p", f"127.0.0.1:{port}:3000",
            "--mount", f"type=bind,src={identity.home},dst={identity.home}",
            "--mount", f"type=bind,src={config_dir},dst=/config",
            "--env", f"PUID={identity.uid}",
            "--env", f"PGID={identity.gid}",
            "--env", "TITLE=Agent Bridge",
            "--env", "HARDEN_DESKTOP=true",
            "--env", "START_DOCKER=false",
            "--env", "SELKIES_MODE=websockets",
            "--env", "SELKIES_ENABLE_BASIC_AUTH=false",
            "--env", f"SUBFOLDER={BROWSER_PROXY_PREFIX}",
            "--env", f"CHROME_CLI={bootstrap_url}",
            image,
        ]

    def _wait_until_ready(self, port: int, state: dict[str, Any]) -> bool:
        deadline = time.monotonic() + BROWSER_STARTUP_TIMEOUT_SECONDS
        checks = 0
        while time.monotonic() < deadline:
            if self._probe(port):
                return True
            # 探测失败时周期性确认容器仍在运行，避免容器已退出却等满超时。
            if checks and checks % 6 == 0 and not self._container_alive(state):
                return False
            checks += 1
            time.sleep(0.5)
        return False

    def _probe_selkies_http(self, port: int) -> bool:
        if port <= 0:
            return False
        try:
            response = httpx.get(
                f"http://127.0.0.1:{port}{BROWSER_PROXY_PREFIX}/",
                timeout=2.0,
                follow_redirects=False,
            )
        except Exception:
            return False
        return 200 <= response.status_code < 400

    def _probe(self, port: int) -> bool:
        try:
            return bool(self._probe_http(port))
        except Exception:
            return False

    def _container_alive(self, state: dict[str, Any]) -> bool:
        ref = str(state.get("container_id") or state.get("container_name") or "")
        if not ref:
            return False
        try:
            return bool(self._docker.inspect_running(ref))
        except Exception:
            return False

    def _stop_state_locked(
        self, user_id: str, state: dict[str, Any], *, strict: bool
    ) -> bool:
        ref = str(state.get("container_id") or state.get("container_name") or "")
        removed = True
        if ref:
            try:
                removed = bool(self._docker.remove(ref))
            except Exception as exc:
                removed = False
                logger.warning(
                    "远程浏览器容器停止失败 user=%s container=%s 原因=%s",
                    user_id,
                    ref,
                    sanitize_browser_text(str(exc), max_chars=200),
                )
            if not removed and self._container_alive(state):
                if strict:
                    raise BackendUnavailable("无法停止已有远程浏览器容器，请稍后重试")
                return False
        self._target_cache.pop(user_id, None)
        self._remove_state(user_id)
        if removed:
            logger.info("远程浏览器容器已停止 user=%s container=%s", user_id, state.get("container_id"))
        return removed

    def _safe_remove(self, ref: str) -> None:
        try:
            self._docker.remove(ref)
        except Exception:
            logger.debug("预清理远程浏览器同名容器失败 ref=%s", ref)

    def _reserve_slot(self, user_id: str, config: dict[str, Any]) -> None:
        limit = max(1, int(config.get("max_containers") or DEFAULT_BROWSER_MAX_CONTAINERS))
        with self._lock:
            others = [
                state for state in self._all_states()
                if str(state.get("user_id") or "") != user_id
            ]
            in_flight = len(self._starting)
            if len(others) + in_flight >= limit:
                raise ValidationError(
                    f"远程浏览器并发实例已达上限（{limit}），请稍后重试或等待空闲实例回收"
                )
            self._starting.add(user_id)

    def _release_slot(self, user_id: str) -> None:
        with self._lock:
            self._starting.discard(user_id)

    # -- 状态文件与路径 --

    def _state_dir(self) -> Path:
        return self.paths.run_dir / BROWSER_STATE_DIR_NAME

    def _state_path(self, user_id: str) -> Path:
        return self._state_dir() / f"{_safe_key(user_id)}.json"

    def _mark_managed(self) -> None:
        directory = self._state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        marker = directory / ".managed"
        if not marker.exists():
            try:
                marker.write_text("1", encoding="utf-8")
                marker.chmod(0o600)
            except OSError as exc:
                logger.warning("远程浏览器托管标记写入失败 path=%s 原因=%s", marker, exc)

    def _profile_dir(self, user_id: str) -> Path:
        return self.paths.data_dir / BROWSER_PROFILE_DIR_NAME / _safe_key(user_id)

    def _prepare_profile_dir(self, config_dir: Path, identity) -> None:
        config_dir.mkdir(parents=True, exist_ok=True)
        try:
            config_dir.chmod(0o700)
        except OSError as exc:
            logger.warning("远程浏览器配置目录 chmod 失败 path=%s 原因=%s", config_dir, exc)
        if os.geteuid() == 0:
            try:
                os.chown(config_dir, identity.uid, identity.gid)
            except OSError as exc:
                logger.warning(
                    "远程浏览器配置目录 chown 失败 path=%s uid=%s 原因=%s",
                    config_dir,
                    identity.uid,
                    exc,
                )

    def _read_state(self, user_id: str) -> dict[str, Any] | None:
        path = self._state_path(user_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("远程浏览器状态文件损坏，已忽略 path=%s", path)
            return None
        return payload if isinstance(payload, dict) else None

    def _write_state(self, user_id: str, state: dict[str, Any]) -> None:
        directory = self._state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        target = self._state_path(user_id)
        fd, temp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(directory))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
            try:
                temp_path.chmod(0o600)
            except OSError:
                pass
            os.replace(temp_path, target)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

    def _touch_state_locked(self, user_id: str, state: dict[str, Any]) -> None:
        now = time.time()
        # 静默页面的连续资源请求不逐次重写状态文件；空闲阈值是分钟级。
        if now - float(state.get("last_access_at") or 0.0) < 1.0:
            return
        state["last_access_at"] = now
        self._write_state(user_id, state)

    def _remove_state(self, user_id: str) -> None:
        self._state_path(user_id).unlink(missing_ok=True)

    def _all_states(self) -> list[dict[str, Any]]:
        directory = self._state_dir()
        if not directory.exists():
            return []
        states: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                logger.warning("远程浏览器状态文件损坏，已移除 path=%s", path)
                path.unlink(missing_ok=True)
                continue
            if isinstance(payload, dict) and payload.get("user_id"):
                states.append(payload)
        return states

    def _available_port(self) -> int:
        occupied = {
            int(state.get("port") or 0)
            for state in self._all_states()
            if int(state.get("port") or 0) > 0
        }
        for candidate in range(BROWSER_PORT_BASE, BROWSER_PORT_BASE + BROWSER_PORT_POOL_SIZE):
            if candidate in occupied or self._port_in_use(candidate):
                continue
            return candidate
        raise ValidationError(
            f"远程浏览器本地端口池已耗尽（{BROWSER_PORT_BASE}-{BROWSER_PORT_BASE + BROWSER_PORT_POOL_SIZE - 1}）"
        )

    @staticmethod
    def _port_in_use(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def _internal_base_url(self, config: dict[str, Any]) -> str:
        configured = str(config.get("internal_base_url") or "").strip().rstrip("/")
        if configured:
            return configured
        server = load_server_config(self.paths)
        host = str(server.host or "").strip()
        if host in {"", "127.0.0.1", "localhost", "::1", "0.0.0.0", "::", "[::]"}:
            host = "host.docker.internal"
        elif ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{server.port}"

    def _container_name(self, user_id: str) -> str:
        digest = hashlib.sha256(f"{self.paths.root}:{user_id}".encode("utf-8")).hexdigest()[:12]
        return f"{BROWSER_CONTAINER_PREFIX}-{digest}"

    def _root_label(self) -> str:
        return hashlib.sha256(str(self.paths.root).encode("utf-8")).hexdigest()[:12]

    def _session_payload(self, state: dict[str, Any]) -> dict[str, Any]:
        started_at = float(state.get("started_at") or 0.0)
        last_access_at = float(state.get("last_access_at") or started_at)
        return {
            "status": "running",
            "agent": state.get("agent"),
            "scope": state.get("scope"),
            "profile_key": state.get("profile_key"),
            "linux_user": str(state.get("linux_user") or ""),
            "browser_url": BROWSER_PROXY_PREFIX + "/",
            "target_path": state.get("target_path"),
            "started_at": utc_iso_from_epoch(started_at),
            "last_access_at": utc_iso_from_epoch(last_access_at),
            "idle_minutes": round(max(0.0, time.time() - last_access_at) / 60.0, 1),
        }

    def _user_lock(self, user_id: str) -> threading.Lock:
        with self._user_locks_guard:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.Lock()
                self._user_locks[user_id] = lock
            return lock

    @staticmethod
    def _require_user_id(user_id: str) -> str:
        normalized = str(user_id or "").strip()
        if not normalized or not _USER_ID_PATTERN.fullmatch(normalized) or normalized in {".", ".."}:
            raise ValidationError(f"业务用户 ID 不合法：{user_id!r}")
        return normalized

    # -- 生命周期：回收线程、启动恢复与关闭 --

    def start(self) -> None:
        if self._reaper_thread is not None:
            return
        self._reaper_stop.clear()
        self._reaper_thread = threading.Thread(
            target=self._reap_loop,
            name="agent-bridge-browser-reaper",
            daemon=True,
        )
        self._reaper_thread.start()
        logger.info("远程浏览器空闲回收线程已启动 interval=%.0fs", BROWSER_REAP_INTERVAL_SECONDS)

    def stop(self) -> None:
        self._reaper_stop.set()
        thread = self._reaper_thread
        self._reaper_thread = None
        if thread is not None:
            thread.join(timeout=BROWSER_REAP_INTERVAL_SECONDS + 5.0)
        logger.info("远程浏览器空闲回收线程已停止")

    def _reap_loop(self) -> None:
        while not self._reaper_stop.wait(BROWSER_REAP_INTERVAL_SECONDS):
            try:
                self.stop_idle_expired()
            except Exception:
                logger.warning("远程浏览器空闲回收扫描失败", exc_info=True)

    def stop_idle_expired(self) -> list[str]:
        """回收超过空闲阈值的容器；返回被停止的业务用户列表。"""
        timeout_minutes = int(self._config().get("idle_timeout_minutes") or 0)
        if timeout_minutes <= 0:
            return []
        cutoff = time.time() - timeout_minutes * 60
        with self._lock:
            snapshot = self._all_states()
        stopped: list[str] = []
        for state in snapshot:
            user_id = str(state.get("user_id") or "")
            if not user_id:
                continue
            with self._user_lock(user_id):
                with self._lock:
                    current = self._read_state(user_id)
                    if not current:
                        continue
                    if not self._container_alive(current):
                        self._stop_state_locked(user_id, current, strict=False)
                        continue
                    last_access = float(
                        current.get("last_access_at") or current.get("started_at") or 0.0
                    )
                    if last_access >= cutoff:
                        continue
                    logger.info(
                        "远程浏览器空闲回收 user=%s container=%s idle_minutes=%.1f threshold=%d",
                        user_id,
                        current.get("container_id"),
                        max(0.0, time.time() - last_access) / 60.0,
                        timeout_minutes,
                    )
                    if self._stop_state_locked(user_id, current, strict=False):
                        stopped.append(user_id)
                    self._tickets.revoke_for_user(user_id)
        return stopped

    def recover(self) -> dict[str, int]:
        """服务启动期清理上一进程遗留的受管浏览器容器与状态。

        只有该数据根目录曾经启动过远程浏览器（存在状态文件或托管标记）时才访问
        Docker，避免未使用该功能的部署和单元测试在启动期反复调用 Docker CLI。
        """
        state_dir = self._state_dir()
        states = self._all_states()
        marker = state_dir / ".managed"
        if not states and not marker.exists():
            return {"stopped": 0, "cleaned": 0}
        stopped = 0
        cleaned = 0
        with self._lock:
            self._target_cache.clear()
            for state in states:
                user_id = str(state.get("user_id") or "")
                ref = str(state.get("container_id") or state.get("container_name") or "")
                removed = False
                if ref:
                    try:
                        removed = bool(self._docker.remove(ref))
                    except Exception as exc:
                        logger.warning(
                            "远程浏览器遗留容器清理失败 user=%s container=%s 原因=%s",
                            user_id,
                            ref,
                            sanitize_browser_text(str(exc), max_chars=200),
                        )
                if removed:
                    stopped += 1
                if user_id:
                    self._remove_state(user_id)
                    cleaned += 1
            # 兜底清理带本数据根标签的孤儿容器（状态文件可能已丢失）。
            try:
                for container_id in self._docker.list_ids(
                    {"com.agent-bridge.browser.root": self._root_label()}
                ):
                    if self._safe_remove_returning(container_id):
                        stopped += 1
            except Exception:
                logger.warning("远程浏览器遗留容器按标签清理失败", exc_info=True)
            self._tickets.revoke_all()
        if stopped or cleaned:
            logger.info("远程浏览器遗留清理完成 stopped=%d cleaned=%d", stopped, cleaned)
        return {"stopped": stopped, "cleaned": cleaned}

    def _safe_remove_returning(self, ref: str) -> bool:
        try:
            return bool(self._docker.remove(ref))
        except Exception:
            return False

    def stop_all(self) -> dict[str, int]:
        """服务停止期回收全部受管容器与状态；浏览器 /config 持久目录保留。"""
        stopped = 0
        with self._lock:
            self._target_cache.clear()
            for state in self._all_states():
                user_id = str(state.get("user_id") or "")
                if user_id and self._stop_state_locked(user_id, state, strict=False):
                    stopped += 1
            marker = self._state_dir() / ".managed"
            if marker.exists():
                try:
                    for container_id in self._docker.list_ids(
                        {"com.agent-bridge.browser.root": self._root_label()}
                    ):
                        if self._safe_remove_returning(container_id):
                            stopped += 1
                except Exception:
                    logger.warning("远程浏览器关闭时按标签清理失败", exc_info=True)
            self._tickets.revoke_all()
        logger.info("远程浏览器全部回收完成 stopped=%d", stopped)
        return {"stopped": stopped}

    def list_runtimes(self, actor: str) -> list[dict[str, Any]]:
        """管理端视图：包含容器 ID、端口等内部细节。"""
        from agent_bridge.core.domain import require_admin_user

        require_admin_user(actor, self.admins)
        states = self._all_states()
        result: list[dict[str, Any]] = []
        for state in states:
            started_at = float(state.get("started_at") or 0.0)
            last_access_at = float(state.get("last_access_at") or started_at)
            alive = self._container_alive(state)
            result.append({
                **state,
                "status": "running" if alive else "stopped",
                "started_at": utc_iso_from_epoch(started_at),
                "last_access_at": utc_iso_from_epoch(last_access_at),
                "idle_minutes": round(max(0.0, time.time() - last_access_at) / 60.0, 1),
            })
        return result


def utc_iso_from_epoch(epoch: float | None) -> str | None:
    if not epoch:
        return None
    from datetime import UTC, datetime

    return utc_iso(datetime.fromtimestamp(float(epoch), tz=UTC))
