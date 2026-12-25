"""每业务用户一个 LinuxServer Chromium 远程浏览器容器。

宿主上的 DSH / Pi / DSH Bots 工作台保持不变；每个业务用户按需启动一个
``lscr.io/linuxserver/chromium`` 容器，容器内 Chromium 通过一次性引导票据自动
登录 Agent Bridge 并打开对应工作台页面。Agent Bridge 只把容器的 Selkies HTTP /
WebSocket 暴露在 ``127.0.0.1`` 动态端口上，用户浏览器经 ``/agent-browser/``
反向代理访问，鉴权与同源校验在平台层完成。

容器 Selkies 每次启动启用随机 Basic Auth 密钥（写入 0600 状态与被挂载的 0600
密钥文件，代理在 HTTP 与 WS 握手注入 Authorization），并使用按数据根隔离的独立
bridge 网络，避免宿主其他容器或本地进程无认证直连。容器 CLI 默认为 Docker，也可
通过 ``AGENT_BRIDGE_DOCKER_BIN=podman``（或 podman-docker 的 ``docker`` 兼容命令）
使用 Podman：Docker 下网络关闭 ICC（``enable_icc=false``）；Podman 不支持该选项，
网络层不阻止同网络容器互访，降级依赖 Selkies 随机 Basic Auth 保护。容器生命周期完全由
本服务托管：状态落盘（``run/browser-runtimes``）、每用户锁防并发重复创建、空闲
守护线程回收、服务启动 ``recover()`` 清理遗留容器、退出 ``stop_all()`` 接入
ShutdownStep。容器运行时不可用或镜像未预拉取时明确降级，不影响现有 Web 与终端工作台。
"""

from __future__ import annotations

import base64
import errno
import ipaddress
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from agent_bridge.agent_workspace.browser_gpu import (
    DEFAULT_BROWSER_GPU_METHOD,
    DEFAULT_BROWSER_GPU_MODE,
    cpu_fallback_gpu_plan,
    empty_gpu_capabilities,
    gpu_plan_summary,
    gpu_plan_without_probe,
    gpu_probe_scope,
    gpu_requested_fields,
    plan_browser_gpu,
    probe_browser_gpu_host,
)
from agent_bridge.agent_workspace.browser_remote import (
    BROWSER_REMOTE_KNOWN_HOSTS_NAME,
    BROWSER_REMOTE_POLICY_SUBDIR,
    BROWSER_REMOTE_PROFILE_SUBDIR,
    BROWSER_REMOTE_SECRET_SUBDIR,
    BROWSER_REMOTE_STATE_DIR_NAME,
    RemoteBrowserConfig,
    RemoteCommandError,
    SSHBrowserRuntime,
    normalize_browser_runtime_location_input,
    remote_config_missing_fields,
    remote_cpu_gpu_plan,
    remote_download_host_dir,
    remote_home_mount_source,
    remote_managed_paths,
)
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
DEFAULT_BROWSER_CPUS = 2
# 固定资源边界：官方要求 --shm-size=1gb；Chromium 多进程需要足够 pids 上限。
BROWSER_PIDS_LIMIT = 2048
# 容器只把 Selkies 端口发布到 127.0.0.1 的动态端口池；并发上限与端口池一致。
BROWSER_PORT_BASE = 48900
BROWSER_PORT_POOL_SIZE = 50
MAX_BROWSER_CONTAINERS = BROWSER_PORT_POOL_SIZE
BROWSER_STARTUP_TIMEOUT_SECONDS = 120.0
BROWSER_REAP_INTERVAL_SECONDS = 60.0
# 远程浏览器默认中文语言环境：LinuxServer 入口在设置 LC_ALL 时派生 LANGUAGE/LANG，
# 并在系统缺少对应 locale 时执行 localedef 生成 zh_CN.UTF-8；固定镜像已含中文字体。
BROWSER_LOCALE = "zh_CN.UTF-8"
BROWSER_LANGUAGE = "zh_CN:zh"
# Chromium 界面语言与页面语言偏好；仅作用于远程浏览器容器内的 Chromium。
BROWSER_CHROMIUM_LOCALE_FLAGS = "--lang=zh-CN --accept-lang=zh-CN,zh"
# 远程浏览器默认低带宽视频流参数：默认固定 1600x900、20 帧、CRF 40，并开放 Selkies
# 范围语法（`<初始值>,<最小>-<最大>`）让用户在侧栏视频设置中调整画质/帧率并立即生效：
# CRF 允许 5-50、帧率允许 8-240；不设置 SELKIES_ENCODER，保持镜像默认的编码器菜单。
# 同时用 Selkies 布尔锁定语法 `false|locked` 关闭音频/麦克风/摄像头/游戏手柄，
# 仅保留视频流与已启用的文件传输、剪贴板；NO_WEBCAM/NO_GAMEPAD 由 LinuxServer 入口跳过
# 虚拟设备，侧栏 UI 与顶部音频/麦克风开关同步隐藏。
# 分享主开关 `SELKIES_ENABLE_SHARING=true|locked` 必须保留开启：同一用户的多个本地页面
# 才能同时加入同一 Selkies 会话（作为控制器并行观看与操作），而不是后连页面顶掉前一个；
# 同时用 `SELKIES_ENABLE_SHARED`/`SELKIES_ENABLE_PLAYER2..4`/`SELKIES_ENABLE_COLLAB`
# 关闭所有分享链接与只读/多人角色，并隐藏分享侧栏，避免生成或暴露 view-only/share 链接。
# UI 布局锁定为单值 `default`（Selkies 2.3.1 对枚举设置单值即锁定并隐藏切换按钮；
# 不是 `default|locked`）：固定左侧默认侧栏，避免 Chrome 90 丢弃 @layer utilities 后
# 切到顶部 wish / 右上角 edge 布局导致侧栏不可见且无法恢复；已保存的 wish/edge
# localStorage 值会被 allowed 列表拒绝并自动回退到 default。
BROWSER_STREAM_ENV: tuple[tuple[str, str], ...] = (
    ("SELKIES_VIDEO_CRF", "40,5-50"),
    ("SELKIES_FRAMERATE", "20,8-240"),
    ("SELKIES_AUDIO_ENABLED", "false|locked"),
    ("SELKIES_MICROPHONE_ENABLED", "false|locked"),
    ("NO_WEBCAM", "true"),
    ("SELKIES_WEBCAM_ENABLED", "false|locked"),
    ("NO_GAMEPAD", "true"),
    ("SELKIES_GAMEPAD_ENABLED", "false|locked"),
    ("SELKIES_ENABLE_SHARING", "true|locked"),
    ("SELKIES_ENABLE_SHARED", "false|locked"),
    ("SELKIES_ENABLE_PLAYER2", "false|locked"),
    ("SELKIES_ENABLE_PLAYER3", "false|locked"),
    ("SELKIES_ENABLE_PLAYER4", "false|locked"),
    ("SELKIES_ENABLE_COLLAB", "false|locked"),
    ("SELKIES_UI_LAYOUT", "default"),
    ("SELKIES_UI_SIDEBAR_SHOW_AUDIO_SETTINGS", "false"),
    ("SELKIES_UI_SIDEBAR_SHOW_SHARING", "false"),
    ("SELKIES_UI_SIDEBAR_SHOW_WEBCAM", "false"),
    ("SELKIES_UI_SIDEBAR_SHOW_GAMEPADS", "false"),
)
# 远程浏览器画面分辨率：按业务用户偏好保存，默认保持固定 1600x900 手动分辨率。
# Selkies 2.3.1 只要收到 `SELKIES_MANUAL_WIDTH`/`SELKIES_MANUAL_HEIGHT` 就会把手动分辨率
# 锁定为手动模式（即使 `SELKIES_MANUAL_RESOLUTION=false`，客户端 resize 请求也会被忽略），
# 因此 `auto` 只写 `SELKIES_MANUAL_RESOLUTION=false` 且不传宽高，让 Selkies 跟随客户端窗口
# 动态调整；预设分辨率才写宽高并开启手动锁定。
BROWSER_RESOLUTION_AUTO = "auto"
BROWSER_RESOLUTION_PRESETS: tuple[str, ...] = ("1280x720", "1600x900", "1920x1080")
DEFAULT_BROWSER_RESOLUTION = "1600x900"
BROWSER_RESOLUTION_OPTIONS: tuple[str, ...] = (BROWSER_RESOLUTION_AUTO, *BROWSER_RESOLUTION_PRESETS)


def normalize_browser_resolution(value: Any) -> str:
    """校验远程浏览器分辨率偏好：auto 或受支持的固定宽高。"""
    cleaned = str(value or "").strip().lower()
    if cleaned not in BROWSER_RESOLUTION_OPTIONS:
        raise ValidationError("远程浏览器分辨率必须是 auto、1280x720、1600x900 或 1920x1080")
    return cleaned


def browser_resolution_env(resolution: str | None = None) -> tuple[tuple[str, str], ...]:
    """生成 Selkies 分辨率环境变量；auto 只关闭手动锁定且不传宽高。"""
    normalized = normalize_browser_resolution(resolution or DEFAULT_BROWSER_RESOLUTION)
    if normalized == BROWSER_RESOLUTION_AUTO:
        return (("SELKIES_MANUAL_RESOLUTION", "false"),)
    width, height = normalized.split("x", 1)
    return (
        ("SELKIES_MANUAL_WIDTH", width),
        ("SELKIES_MANUAL_HEIGHT", height),
        ("SELKIES_MANUAL_RESOLUTION", "true"),
    )
# 容器内 Chromium 启动参数：避免 `/config` 持久化后上次未优雅退出弹出 crash restore
# 气泡挡住工作台页面，并默认使用中文界面。
BROWSER_CHROMIUM_STARTUP_FLAGS = (
    "--disable-session-crashed-bubble --hide-crash-restore-bubble --no-first-run "
    f"{BROWSER_CHROMIUM_LOCALE_FLAGS}"
)
# Chromeless 启动：用 `--app=<URL>` 打开无地址栏、无标签栏的独立应用窗口，配合容器
# `NO_DECOR=true`（LinuxServer 入口转为 `SELKIES_WM_DECORATIONS=false`）去掉窗口标题栏与边框，
# 页面占据 Selkies 整个画面（默认固定 1600x900，自适应模式随客户端窗口）。目标切换时同一 Chromium 进程为新目标新开无边框应用窗口。
BROWSER_CHROMIUM_APP_FLAG = "--app="
# 停止清理失败后的按需启动抑制窗口，避免残留容器继续请求工作台时拉起 runtime。
BROWSER_STOP_AUTOSTART_COOLDOWN_SECONDS = 30.0
# Podman 4.9 下对 LinuxServer Chromium 直接 `rm -f` 的优雅停止可能超过 10 秒并停留在
# Stopping；先 `stop -t 2`（SIGTERM→SIGKILL）再 `rm -f`。
PODMAN_STOP_GRACE_SECONDS = 2
PODMAN_STOP_TIMEOUT_SECONDS = 15.0
# 一次性引导票据与容器内 SSO Cookie 的有效期。
BROWSER_BOOTSTRAP_TTL_SECONDS = 300.0
BROWSER_SESSION_TTL_MINUTES = 720
BROWSER_STATE_DIR_NAME = "browser-runtimes"
BROWSER_PROFILE_DIR_NAME = "browser-profiles"
BROWSER_CONTAINER_PREFIX = "agent-bridge-browser"
BROWSER_NETWORK_PREFIX = "agent-bridge-browser-net"
# Selkies 容器内 Basic Auth 固定用户名；密码每次启动随机生成。
SELKIES_AUTH_USER = "agent-bridge"
SELKIES_AUTH_PASSWORD_FILE = "/run/agent-bridge-selkies-password"
# 远程浏览器下载目录与 Selkies 侧栏文件区共用同一目录：
# <linux home>/<业务用户 ID>/Downloads（容器内同路径挂载，宿主路径相同）。
BROWSER_DOWNLOAD_DIRNAME = "Downloads"
BROWSER_FILE_MANAGER_ENV = "SELKIES_FILE_MANAGER_PATH"
# Debian/Ubuntu Chromium 读取的受管策略目录；下载目录由 DownloadDirectory 策略固定，
# 策略文件按业务用户生成并只读挂载进单个容器，不修改镜像或其他容器。
BROWSER_CHROMIUM_POLICY_MOUNT_DIR = "/etc/chromium/policies/managed"
BROWSER_DOWNLOAD_POLICY_FILENAME = "agent-bridge-downloads.json"
BROWSER_POLICY_STATE_SUBDIR = "policies"
# 远程浏览器容器内 Chromium 统一注入隔离客户端 UA：`/usr/bin/chromium` 会在解析参数前
# `source /etc/chromium.d/*` 并以带引号的 `"$@"` 启动真正的二进制，因此单独挂载一个
# 一行脚本即可保留带空格的 `--user-agent=...`（不能塞进未加引号的 `CHROME_CLI`）。
BROWSER_CLIENT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36 AgentBridgeClient/1.0"
)
BROWSER_CHROMIUM_D_DIR = "/etc/chromium.d"
BROWSER_UA_LAUNCH_FILENAME = "agent-bridge-ua"
BROWSER_CHROMIUM_D_UA_FILE = f"{BROWSER_CHROMIUM_D_DIR}/{BROWSER_UA_LAUNCH_FILENAME}"
# 受管容器环境/挂载规则的配置版本；下载目录策略、桌面壳参数、侧栏路径、GPU 透传、
# 分辨率环境、客户端 UA 挂载或挂载变更时递增，使旧状态文件的 config_digest 不匹配并在下次会话重建容器。
BROWSER_MANAGED_CONFIG_REVISION = 9
# 窗口切换：Selkies 2.3.1 自带窗口管理器与桌面壳（selkies-desktop）。以桌面壳模式启动
# 后在画面顶部提供一条很薄的任务栏：只显示已打开目标窗口的标题按钮，左键点击切换，
# 不提供最小化/关闭按钮；rc.xml 挂载到镜像读取的 XDG 配置路径，保持窗口最大化、
# 保留 Alt+Tab 切换并吞掉关闭/退出类快捷键（不新增端口或特权）。
BROWSER_WM_RC_FILENAME = "wm-rc.xml"
BROWSER_WM_RC_MOUNTS = (
    "/etc/xdg/labwc/rc.xml",
    "/etc/xdg/openbox/rc.xml",
)
# 桌面壳只保留窗口按钮区域：隐藏时钟、音量和显示桌面按钮，面板固定顶部且不自动隐藏。
# Selkies 2.3.1 的 panel_position 只支持 bottom/top；顶部 26px 任务栏下窗口最大化后
# 自动让出 26px 工作区，不遮挡页面。
BROWSER_DESKTOP_ENV: tuple[tuple[str, str], ...] = (
    ("TZ", "Asia/Shanghai"),
    ("SELKIES_DESKTOP_PANEL_HEIGHT", "26"),
    ("SELKIES_DESKTOP_PANEL_POSITION", "top"),
    ("SELKIES_DESKTOP_PANEL_AUTOHIDE", "false"),
    ("SELKIES_DESKTOP_SHOW_CLOCK", "false"),
    ("SELKIES_DESKTOP_SHOW_VOLUME", "false"),
    ("SELKIES_DESKTOP_SHOW_DESKTOP_BUTTON", "false"),
    ("SELKIES_DESKTOP_SHOW_TRAY", "false"),
    ("SELKIES_DESKTOP_SHOW_PAGER", "false"),
    ("SELKIES_DESKTOP_TASKS_ALL_DESKTOPS", "true"),
)
# 容器内 Chromium 由镜像的 LinuxServer wrapper 启动（Wayland/X11 会话 + /config profile）。
# 复用同一容器切换目标时以同一 uid/gid 调用镜像的 with-contenv + wrapped-chromium，
# 从 s6 容器环境读取实际 DISPLAY/WAYLAND/XDG/PATH 等变量（与镜像初始化脚本一致，兼容
# X11/Wayland 切换），由 Chromium 单实例 IPC 在现有进程内打开新的引导 URL，不重启容器
# 或 Chromium 主进程。此路径依赖固定镜像的 /usr/bin/with-contenv 与
# /usr/bin/wrapped-chromium，升级镜像时必须重新验证。
BROWSER_CONTAINER_ENV_WRAPPER = "/usr/bin/with-contenv"
BROWSER_CHROMIUM_WRAPPER = "/usr/bin/wrapped-chromium"
BROWSER_EXEC_TIMEOUT_SECONDS = 15.0
# 切换目标后等待新一次性引导票据被 /agent-browser/bootstrap 消费的有界超时：
# detached exec 的 CLI 返回 0 不代表容器内 Chromium 实际导航成功，只有票据被消费
# 才能确认 wrapper/Chromium 已打开新目标；超时视为失败并回落重建。
BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS = 10.0
# 等待并发 stop_user_session 完成的上限，避免在停止窗口内复用或重建容器。
BROWSER_STOP_WAIT_SECONDS = 45.0

# 引导票据只允许跳转到工作台代理前缀，避免变成开放重定向。
ALLOWED_NEXT_PREFIXES = (
    "/agent-workspace/",
    "/agent-workspace-shared/",
    "/agent-workspace-pi/",
    "/agent-workspace-pi-shared/",
    "/agent-workspace-dshbot/",
    "/agent-workspace-dshbot-shared/",
    "/agent-workspace-orca/",
    "/agent-workspace-orca-shared/",
)

_USER_ID_PATTERN = re.compile(r"^[^/\\\s]+$")
_TICKET_QUERY_PATTERN = re.compile(r"(ticket=)[^&\s'\"]+", re.IGNORECASE)
# Chromium 仅放行指定公钥指纹（SPKI SHA-256 Base64）对应的证书；禁止全局忽略证书错误。
CHROME_SPKI_FLAG = "--ignore-certificate-errors-spki-list"
# HTTP 模式下容器内 Chromium 访问的非回环内网/主机地址：显式视为安全上下文，保证
# crypto.subtle、设备密钥持久化等能力不降级；仅传入单个纯 origin，不含路径或空白。
CHROME_INSECURE_ORIGIN_FLAG = "--unsafely-treat-insecure-origin-as-secure"
_CHROME_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CHROME_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def chromium_insecure_secure_origin(internal_base: str) -> str | None:
    """http 内部地址且 hostname 非原生安全上下文时返回需放行的纯 origin。

    从解析后的 hostname 与可选 port 重建 origin，只接受合法 DNS/IPv4 字符集或
    经 ``ipaddress`` 校验的 IPv6 字面量，天然拒绝逗号（Chromium 多 origin 分隔）、
    控制字符、空白、shell glob 与特殊字符，避免参数拆分或注入。
    """
    base = str(internal_base or "").strip()
    if not base or base.lower().startswith("https://"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in base):
        logger.warning(
            "远程浏览器内部地址包含控制字符，跳过 Chromium 不安全来源放行参数 base=%s",
            sanitize_browser_text(base, max_chars=200),
        )
        return None
    try:
        parts = urlsplit(base)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        logger.warning(
            "远程浏览器内部地址解析失败，跳过 Chromium 不安全来源放行参数 base=%s 原因=%s",
            sanitize_browser_text(base, max_chars=200),
            exc,
        )
        return None
    if parts.scheme.lower() != "http" or not hostname:
        return None
    normalized_host = hostname.strip().lower()
    if normalized_host in _CHROME_LOOPBACK_HOSTS:
        return None
    if parts.username is not None or parts.password is not None:
        logger.warning("远程浏览器内部地址包含凭据，跳过 Chromium 不安全来源放行参数")
        return None
    if ":" in normalized_host:
        try:
            address = ipaddress.ip_address(normalized_host)
        except ValueError:
            logger.warning(
                "远程浏览器内部地址 IPv6 字面量非法，跳过 Chromium 不安全来源放行参数 base=%s",
                sanitize_browser_text(base, max_chars=200),
            )
            return None
        if address.version != 6:
            logger.warning(
                "远程浏览器内部地址主机名不合法，跳过 Chromium 不安全来源放行参数 base=%s",
                sanitize_browser_text(base, max_chars=200),
            )
            return None
        netloc = f"[{normalized_host}]"
    else:
        if not _CHROME_HOSTNAME_RE.fullmatch(normalized_host):
            logger.warning(
                "远程浏览器内部地址包含不安全字符，跳过 Chromium 不安全来源放行参数 base=%s",
                sanitize_browser_text(base, max_chars=200),
            )
            return None
        netloc = normalized_host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"http://{netloc}"


def chromium_launch_args(
    url: str,
    *,
    chrome_spki: str | None = None,
    insecure_origin: str | None = None,
) -> list[str]:
    """构造容器内 Chromium 的启动参数（chromeless `--app=` 与可选证书/不安全来源放行）。"""
    args = BROWSER_CHROMIUM_STARTUP_FLAGS.split()
    if chrome_spki:
        args.append(f"{CHROME_SPKI_FLAG}={chrome_spki}")
    if insecure_origin:
        args.append(f"{CHROME_INSECURE_ORIGIN_FLAG}={insecure_origin}")
    args.append(f"{BROWSER_CHROMIUM_APP_FLAG}{url}")
    return args


def browser_wm_rc_xml() -> str:
    """Selkies 窗口管理器的 openbox 格式 rc.xml：最大化窗口、保留切换、禁关闭快捷键。

    该文件以只读 bind mount 覆盖镜像中的 ``/etc/xdg/labwc/rc.xml`` 与
    ``/etc/xdg/openbox/rc.xml``（Selkies WM 读取系统配置目录，不读取 ``/config`` 下的
    用户 rc.xml）。键盘段必须完整列出所需键位：rc.xml 的 ``<keyboard>`` 会替换内建
    键位表，因此这里显式保留 Alt+Tab / Alt+Shift+Tab 切换，并将关闭/退出类快捷键绑定到
    ``/usr/bin/true`` 由窗口管理器吞掉，避免 Ctrl+W、Ctrl+Shift+W、Alt+F4 等关闭
    chromeless 应用窗口；服务端 ``stop_user_session`` 仍通过容器 CLI 清理容器。
    """
    blocked_keys = (
        "C-w",
        "C-S-w",
        "C-F4",
        "A-F4",
        "C-S-q",
        "C-t",
        "C-S-t",
        "C-S-n",
    )
    keybinds = [
        '    <keybind key="A-Tab"><action name="NextWindow"/></keybind>',
        '    <keybind key="A-S-Tab"><action name="PreviousWindow"/></keybind>',
    ]
    for key in blocked_keys:
        keybinds.append(
            f'    <keybind key="{key}"><action name="Execute">'
            "<command>/usr/bin/true</command></action></keybind>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<openbox_config xmlns="http://openbox.org/3.4/rc">\n'
        "  <applications>\n"
        '    <application class="*">\n'
        "      <maximized>yes</maximized>\n"
        "    </application>\n"
        "  </applications>\n"
        "  <keyboard>\n"
        + "\n".join(keybinds)
        + "\n  </keyboard>\n"
        "</openbox_config>\n"
    )


_SPKI_CACHE_LOCK = threading.Lock()
_SPKI_CACHE: dict[tuple[str, int, int], str] = {}


def _leaf_certificate_spki_sha256_base64(pem_data: bytes) -> str:
    """从 PEM 证书链取第一张（叶子/服务器）证书并返回公钥 SPKI SHA-256 Base64。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    certificates = x509.load_pem_x509_certificates(pem_data)
    if not certificates:
        raise ValueError("PEM 中未找到证书")
    spki_der = certificates[0].public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")


def certificate_spki_sha256_base64(cert_path: str | Path) -> str | None:
    """读取 TLS 证书文件（可含链）并计算叶子证书 SPKI SHA-256 指纹（Base64）。

    结果按解析路径与 mtime/size 缓存，证书文件替换后重新计算；读取或解析失败
    记录 warning 并返回 ``None``，由调用方保持不追加 Chromium 参数的原有行为。
    """
    path = Path(cert_path)
    try:
        resolved = path.resolve(strict=False)
        info = resolved.stat()
    except OSError as exc:
        logger.warning("读取 TLS 证书以计算 SPKI 指纹失败 path=%s 原因=%s", path, exc)
        return None
    cache_key = (str(resolved), info.st_mtime_ns, info.st_size)
    with _SPKI_CACHE_LOCK:
        cached = _SPKI_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        fingerprint = _leaf_certificate_spki_sha256_base64(resolved.read_bytes())
    except Exception as exc:
        logger.warning("解析 TLS 证书公钥 SPKI 指纹失败 path=%s 原因=%s", resolved, exc)
        return None
    with _SPKI_CACHE_LOCK:
        if len(_SPKI_CACHE) >= 32:
            _SPKI_CACHE.clear()
        _SPKI_CACHE[cache_key] = fingerprint
    return fingerprint


def _safe_key(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in value)


def _user_path_key(value: str) -> str:
    """用户 ID → 文件/目录名：安全前缀 + 哈希后缀，保证不同 ID 不撞路径。"""
    safe = _safe_key(value)[:48].strip(".") or "user"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{safe}-{digest}"


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _basic_auth_header(password: str) -> str:
    encoded = base64.b64encode(f"{SELKIES_AUTH_USER}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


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


def _normalize_browser_user_id(user_id: str) -> str:
    """业务用户 ID 作为单个路径段校验：拒绝分隔符、空白、控制字符、. 与 ..。"""
    normalized = str(user_id or "")
    if (
        not normalized
        or not _USER_ID_PATTERN.fullmatch(normalized)
        or normalized in {".", ".."}
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized)
    ):
        raise ValidationError(f"业务用户 ID 不合法：{user_id!r}")
    return normalized


def browser_download_dir(home: str | Path, user_id: str) -> Path:
    """远程浏览器默认下载目录：<linux home>/<业务用户 ID>/Downloads。"""
    normalized = _normalize_browser_user_id(user_id)
    home_path = Path(home)
    if not home_path.is_absolute():
        raise ValidationError(f"Linux 用户 home 目录路径不合法：{home}")
    return home_path / normalized / BROWSER_DOWNLOAD_DIRNAME


def browser_download_policy(download_dir: str | Path) -> dict[str, Any]:
    """Chromium managed policy：把默认下载目录固定到业务用户目录。"""
    return {"DownloadDirectory": str(Path(download_dir))}


def browser_ua_launch_script() -> str:
    """注入容器 Chromium 的 UA 启动脚本（只读挂载到 ``/etc/chromium.d``）。"""
    return f'set -- "--user-agent={BROWSER_CLIENT_USER_AGENT}" "$@"\n'


def _open_browser_subdir(parent_fd: int, name: str, *, uid: int, gid: int) -> int:
    """在父目录 fd 下逐段打开/创建目录，拒绝软链、非目录与越界路径。"""
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValidationError("远程浏览器下载目录路径段不合法")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ValidationError(
                f"创建远程浏览器下载目录失败：{name}（{exc.strerror or exc}）"
            ) from exc
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise ValidationError(
                f"远程浏览器下载目录路径不安全（拒绝软链或非目录）：{name}"
            ) from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValidationError(
                f"远程浏览器下载目录路径不安全（拒绝软链或非目录）：{name}"
            ) from exc
        raise ValidationError(
            f"打开远程浏览器下载目录失败：{name}（{exc.strerror or exc}）"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValidationError(f"远程浏览器下载目录路径不是目录：{name}")
        if os.geteuid() == 0 and (info.st_uid != uid or info.st_gid != gid):
            os.fchown(fd, uid, gid)
            info = os.fstat(fd)
        if info.st_uid != uid or info.st_gid != gid:
            raise ValidationError(
                f"远程浏览器下载目录归属与映射 Linux 用户不一致：{name}（uid={info.st_uid} gid={info.st_gid}）"
            )
        # 目标目录必须让映射 Linux 用户（PUID）可进入与写入。
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o700 != 0o700:
            os.fchmod(fd, mode | 0o700)
        return fd
    except ValidationError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise ValidationError(
            f"设置远程浏览器下载目录权限失败：{name}（{exc.strerror or exc}）"
        ) from exc


def prepare_browser_download_dir(
    home: str | Path, user_id: str, *, uid: int, gid: int
) -> Path:
    """安全创建并校验业务用户下载目录，确保属主为映射 Linux 用户（PUID/PGID）。

    以 root 运行时也绝不对用户可控路径做跟随软链的 mkdir/chown：从 home 目录 fd
    开始逐段使用 O_NOFOLLOW 打开/创建，拒绝软链、越界与路径穿越；目录归属和权限
    通过已打开 fd 的 fchown/fchmod 收敛，避免校验后被替换。
    """
    normalized = _normalize_browser_user_id(user_id)
    home_path = Path(home)
    if not home_path.is_absolute():
        raise ValidationError(f"Linux 用户 home 目录路径不合法：{home}")
    try:
        home_info = os.lstat(home_path)
    except OSError as exc:
        raise ValidationError(f"Linux 用户 home 目录不可用：{home_path}（{exc.strerror or exc}）") from exc
    if stat.S_ISLNK(home_info.st_mode) or not stat.S_ISDIR(home_info.st_mode):
        raise ValidationError(f"Linux 用户 home 目录不合法或为软链：{home_path}")
    open_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(home_path, open_flags)
    except OSError as exc:
        raise ValidationError(f"打开 Linux 用户 home 目录失败：{home_path}（{exc.strerror or exc}）") from exc
    try:
        for segment in (normalized, BROWSER_DOWNLOAD_DIRNAME):
            child_fd = _open_browser_subdir(parent_fd, segment, uid=uid, gid=gid)
            os.close(parent_fd)
            parent_fd = child_fd
    finally:
        os.close(parent_fd)
    return home_path / normalized / BROWSER_DOWNLOAD_DIRNAME


def sanitize_browser_text(value: str, *, max_chars: int = 1200) -> str:
    """清理会进入日志或错误信息的容器运行时文本：隐藏引导票据并截断。"""
    cleaned = _TICKET_QUERY_PATTERN.sub(r"\1***", str(value or ""))
    return cleaned[-max_chars:]


def _runtime_label(kind: str) -> str:
    return "Podman" if kind == "podman" else "Docker"


def _normalize_podman_version(text: str) -> str:
    prefix = "podman version"
    if text.lower().startswith(prefix):
        return text[len(prefix):].strip() or text
    return text


class BrowserContainerError(RuntimeError):
    """容器 CLI 操作失败（消息已清理，不含票据或密钥）。"""


class _TicketSignal:
    """目标切换票据的消费确认信号。"""

    __slots__ = ("event", "outcome")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.outcome = ""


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
        # 仅对显式要求确认的票据建立信号（目标切换路径）；普通启动票据不追踪。
        self._signals: dict[str, _TicketSignal] = {}

    def issue(
        self,
        *,
        user_id: str,
        user_name: str,
        next_path: str,
        track_consumption: bool = False,
        cookie_secure: bool | None = None,
    ) -> str:
        normalized_path = _validate_next_path(next_path)
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        digest = _token_digest(token)
        entry: dict[str, Any] = {
            "user_id": user_id,
            "user_name": user_name or user_id,
            "next_path": normalized_path,
            "expires_at": now + self._ttl_seconds,
        }
        if cookie_secure is not None:
            # 记录签发时实际生效的内部访问地址 scheme，避免本地/远端混合
            # scheme 或签发后配置变化导致 SSO Cookie Secure 标志错误。
            entry["cookie_secure"] = bool(cookie_secure)
        with self._lock:
            self._prune(now)
            # 同一用户只保留最新票据：重新进入时旧的未消费票据立即失效。
            for key, entry_item in list(self._tickets.items()):
                if entry_item.get("user_id") == user_id:
                    self._tickets.pop(key, None)
                    self._revoke_signal_locked(key, "revoked")
            self._tickets[digest] = entry
            if track_consumption:
                self._signals[digest] = _TicketSignal()
            if len(self._tickets) > self._max_entries:
                oldest = min(self._tickets.items(), key=lambda item: item[1]["expires_at"])[0]
                self._tickets.pop(oldest, None)
                self._revoke_signal_locked(oldest, "evicted")
        return token

    def consume(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.monotonic()
        digest = _token_digest(token)
        signal: _TicketSignal | None = None
        with self._lock:
            self._prune(now)
            entry = self._tickets.pop(digest, None)
            if entry is not None:
                signal = self._signals.get(digest)
        if entry is None:
            return None
        if signal is not None:
            signal.outcome = "consumed"
            signal.event.set()
        return dict(entry)

    def wait_for_consumption(self, token: str, timeout: float) -> bool:
        """有界等待指定票据被消费；被撤销、过期或超时均返回 ``False``。"""
        digest = _token_digest(token)
        with self._lock:
            signal = self._signals.get(digest)
        if signal is None:
            return False
        signal.event.wait(max(0.0, timeout))
        with self._lock:
            if self._signals.get(digest) is signal:
                self._signals.pop(digest, None)
        return signal.outcome == "consumed"

    def revoke(self, token: str) -> None:
        if not token:
            return
        digest = _token_digest(token)
        with self._lock:
            self._tickets.pop(digest, None)
            self._revoke_signal_locked(digest, "revoked")

    def revoke_for_user(self, user_id: str) -> None:
        with self._lock:
            for key, entry in list(self._tickets.items()):
                if entry.get("user_id") == user_id:
                    self._tickets.pop(key, None)
                    self._revoke_signal_locked(key, "revoked")

    def revoke_all(self) -> None:
        with self._lock:
            self._tickets.clear()
            for key in list(self._signals):
                self._revoke_signal_locked(key, "revoked")

    def _revoke_signal_locked(self, digest: str, outcome: str) -> None:
        signal = self._signals.pop(digest, None)
        if signal is not None:
            signal.outcome = outcome
            signal.event.set()

    def _prune(self, now: float) -> None:
        expired = [
            key for key, entry in self._tickets.items()
            if float(entry.get("expires_at") or 0.0) <= now
        ]
        for key in expired:
            self._tickets.pop(key, None)
            self._revoke_signal_locked(key, "expired")


class DockerCliBrowserRuntime:
    """Docker / Podman CLI 适配器：不引入容器 SDK，便于测试注入替身。"""

    def __init__(self, docker_bin: str | None = None, *, timeout: float = 60.0) -> None:
        self._docker_bin = docker_bin or os.environ.get("AGENT_BRIDGE_DOCKER_BIN", "docker")
        self._timeout = timeout
        self._runtime_kind: str | None = None
        self._runtime_kind_lock = threading.Lock()
        self._podman_isolation_warned = False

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

    def runtime_kind(self) -> str:
        """检测并缓存当前 CLI 实际是 Docker 还是 Podman。"""
        with self._runtime_kind_lock:
            if self._runtime_kind is None:
                self._runtime_kind = self._detect_runtime_kind()
            return self._runtime_kind

    def _detect_runtime_kind(self) -> str:
        # 可执行文件名或软链目标名含 podman 时无需额外子进程。
        names = [Path(self._docker_bin).name]
        located = (
            self._docker_bin
            if os.sep in self._docker_bin
            else shutil.which(self._docker_bin)
        )
        if located:
            try:
                names.append(Path(os.path.realpath(located)).name)
            except OSError:
                pass
        if any("podman" in name.lower() for name in names):
            return "podman"
        # podman-docker 提供的 docker 兼容命令需要看版本输出区分。
        for args in (["version"], ["--version"]):
            try:
                result = self._run(args, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                continue
            output = f"{result.stdout}\n{result.stderr}".lower()
            if "podman" in output:
                return "podman"
            if "docker" in output:
                return "docker"
        return "docker"

    def _cli_name(self) -> str:
        return "podman" if self.runtime_kind() == "podman" else "docker"

    def _podman_version(self) -> tuple[str | None, str]:
        """Podman 本地可能没有 Server 版本段，依次尝试 Client、Server 与 --version。"""
        errors: list[str] = []
        for args in (
            ["version", "--format", "{{.Client.Version}}"],
            ["version", "--format", "{{.Server.Version}}"],
            ["--version"],
        ):
            try:
                result = self._run(args, timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return None, str(exc)
            stdout = result.stdout.strip()
            if result.returncode == 0:
                if stdout and "<no value>" not in stdout:
                    return _normalize_podman_version(stdout), ""
                raw = (result.stderr or result.stdout).strip()
                if raw and "<no value>" not in raw:
                    errors.append(raw)
            else:
                raw = (result.stderr or result.stdout).strip()
                if raw:
                    errors.append(raw)
        return None, errors[-1] if errors else "无法获取 Podman 版本"

    def status(self) -> dict[str, object]:
        kind = self.runtime_kind()
        if kind == "podman":
            version, error = self._podman_version()
            if version is None:
                message = sanitize_browser_text(error or "无法获取 Podman 版本", max_chars=300)
                return {
                    "available": False,
                    "runtime": kind,
                    "network_isolation": "basic_auth_only",
                    "message": f"Podman 不可用：{message}",
                }
            return {
                "available": True,
                "runtime": kind,
                "network_isolation": "basic_auth_only",
                "version": version,
                "message": "本地 Podman 运行时已就绪",
            }
        try:
            result = self._run(["version", "--format", "{{.Server.Version}}"], timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "available": False,
                "runtime": kind,
                "network_isolation": "icc_disabled",
                "message": f"Docker 不可用：{exc}",
            }
        if result.returncode:
            message = (result.stderr or result.stdout).strip() or "无法连接 Docker daemon"
            return {
                "available": False,
                "runtime": kind,
                "network_isolation": "icc_disabled",
                "message": f"Docker 不可用：{sanitize_browser_text(message, max_chars=300)}",
            }
        return {
            "available": True,
            "runtime": kind,
            "network_isolation": "icc_disabled",
            "version": result.stdout.strip(),
            "message": "本地 Docker 运行时已就绪",
        }

    def image_exists(self, image: str) -> bool:
        try:
            result = self._run(["image", "inspect", image], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def ensure_network(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        """创建/校验远程浏览器独立 bridge 网络。

        Docker 要求关闭容器间通信（ICC=false）；Podman 不支持该 bridge 选项，
        降级为普通 bridge 网络并依赖 Selkies 随机 Basic Auth 保护。
        """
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
        try:
            inspected = self._run(inspect_args, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(
                f"检查远程浏览器隔离网络失败：{sanitize_browser_text(str(exc), max_chars=300)}"
            ) from exc
        if inspected.returncode == 0:
            if inspected.stdout.strip().lower() in {"false", "0"}:
                return
            raise BrowserContainerError(f"远程浏览器隔离网络 {name} 未关闭容器间通信")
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
        try:
            created = self._run(command, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(
                f"创建远程浏览器隔离网络失败：{sanitize_browser_text(str(exc), max_chars=300)}"
            ) from exc
        if created.returncode == 0:
            return
        # 并发启动时另一个进程可能刚创建完同一网络，复查一次。
        try:
            again = self._run(inspect_args, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            again = None
        if again is not None and again.returncode == 0 and again.stdout.strip().lower() in {"false", "0"}:
            return
        message = (created.stderr or created.stdout).strip()
        raise BrowserContainerError(
            f"创建远程浏览器隔离网络失败：{sanitize_browser_text(message, max_chars=400)}"
        )

    def _warn_podman_network_isolation_once(self, name: str) -> None:
        with self._runtime_kind_lock:
            if self._podman_isolation_warned:
                return
            self._podman_isolation_warned = True
        logger.warning(
            "当前容器运行时为 Podman，不支持 com.docker.network.bridge.enable_icc："
            "网络 %s 未在网络层关闭容器间通信，远程浏览器隔离降级为 Selkies 随机 Basic Auth 保护",
            name,
        )

    def _ensure_podman_network(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        self._warn_podman_network_isolation_once(name)
        exists_args = ["network", "inspect", name]
        try:
            inspected = self._run(exists_args, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(
                f"检查远程浏览器隔离网络失败：{sanitize_browser_text(str(exc), max_chars=300)}"
            ) from exc
        if inspected.returncode == 0:
            return
        command = ["network", "create", "--driver", "bridge"]
        for key, value in (labels or {}).items():
            command.extend(["--label", f"{key}={value}"])
        command.append(name)
        try:
            created = self._run(command, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(
                f"创建远程浏览器隔离网络失败：{sanitize_browser_text(str(exc), max_chars=300)}"
            ) from exc
        if created.returncode == 0:
            return
        # 并发启动时另一个进程可能刚创建完同一网络，复查一次。
        try:
            again = self._run(exists_args, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            again = None
        if again is not None and again.returncode == 0:
            return
        message = (created.stderr or created.stdout).strip()
        raise BrowserContainerError(
            f"创建远程浏览器隔离网络失败：{sanitize_browser_text(message, max_chars=400)}"
        )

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
        """在容器内以目标 Linux 用户身份用同一 profile/显示环境打开 URL。

        通过镜像自带的 ``with-contenv`` 读取 s6 容器环境（DISPLAY、WAYLAND_DISPLAY、
        XDG_RUNTIME_DIR、XAUTHORITY、PIXELFLUX_WAYLAND、PATH 等，与镜像初始化脚本
        一致，兼容 Wayland/X11 切换），再调用 ``wrapped-chromium``：Chromium 已运行时
        由单实例 IPC 在现有进程内以 ``--app=<URL>`` 打开新的无边框应用窗口（不产生第二个主进程），未运行时 wrapper
        会清理陈旧 Singleton 锁并启动 Chromium（同时带上启动抑制参数与 https 证书
        SPKI 放行）。命令以 detached exec 执行，避免未运行时阻塞调用方；CLI 启动失败
        只记录已脱敏日志并返回 ``False``，但 detached 进程实际导航是否成功由调用方
        通过新票据消费确认，不能仅凭此返回值判断。
        """
        extra_args = chromium_launch_args(
            url, chrome_spki=chrome_spki, insecure_origin=insecure_origin
        )
        args = [
            "exec", "-d",
            "-u", f"{uid}:{gid}",
            ref,
            BROWSER_CONTAINER_ENV_WRAPPER,
            BROWSER_CHROMIUM_WRAPPER,
            *extra_args,
        ]
        try:
            result = self._run(args, timeout=BROWSER_EXEC_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(
                "远程浏览器容器内打开新目标失败 ref=%s 原因=%s",
                ref,
                sanitize_browser_text(str(exc), max_chars=300),
            )
            return False
        if result.returncode:
            message = (result.stderr or result.stdout or "").strip()
            logger.warning(
                "远程浏览器容器内打开新目标失败 ref=%s 输出=%s",
                ref,
                sanitize_browser_text(message, max_chars=300),
            )
            return False
        return True

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        cli = self._cli_name()
        try:
            result = self._run(["run", "-d", *args], timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BrowserContainerError(f"启动远程浏览器容器失败：{sanitize_browser_text(str(exc), max_chars=300)}") from exc
        if result.returncode:
            message = (result.stderr or result.stdout).strip() or f"{cli} run 失败"
            raise BrowserContainerError(f"启动远程浏览器容器失败：{sanitize_browser_text(message, max_chars=600)}")
        container_id = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
        if not container_id:
            raise BrowserContainerError(f"启动远程浏览器容器失败：{cli} run 未返回容器 ID")
        return container_id

    def inspect_running(self, ref: str) -> bool:
        try:
            result = self._run(["inspect", "-f", "{{.State.Running}}", ref], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0 and result.stdout.strip().lower() == "true"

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
        try:
            result = self._run(["rm", "-f", ref], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode == 0:
            return True
        # 容器已经不存在视为清理成功，避免遗留状态文件。
        return self._container_missing((result.stderr or "") + "\n" + (result.stdout or ""))

    def _remove_podman(self, ref: str) -> bool:
        """Podman 下先短时优雅停止（超时自动 SIGKILL）再强制删除容器。"""
        try:
            stopped = self._run(
                ["stop", "-t", str(PODMAN_STOP_GRACE_SECONDS), ref],
                timeout=PODMAN_STOP_TIMEOUT_SECONDS,
            )
            if stopped.returncode != 0 and not self._container_missing(
                (stopped.stderr or "") + "\n" + (stopped.stdout or "")
            ):
                logger.warning(
                    "podman stop 返回非零，继续尝试 rm -f ref=%s 输出=%s",
                    ref,
                    sanitize_browser_text(
                        (stopped.stderr or stopped.stdout or "").strip(), max_chars=300
                    ),
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # 停止命令异常/超时仍尝试强制删除；rm -f 失败时返回 False 由调用方记录。
            logger.warning(
                "podman stop 失败，继续尝试 rm -f ref=%s 原因=%s",
                ref,
                sanitize_browser_text(str(exc), max_chars=300),
            )
        try:
            result = self._run(["rm", "-f", ref], timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(
                "podman rm -f 失败 ref=%s 原因=%s",
                ref,
                sanitize_browser_text(str(exc), max_chars=300),
            )
            return False
        if result.returncode == 0:
            return True
        if self._container_missing((result.stderr or "") + "\n" + (result.stdout or "")):
            return True
        logger.warning(
            "podman rm -f 返回非零 ref=%s 输出=%s",
            ref,
            sanitize_browser_text(
                (result.stderr or result.stdout or "").strip(), max_chars=300
            ),
        )
        return False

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

    def gpu_capabilities(
        self, *, need_nvidia: bool = True, need_vaapi: bool = True
    ) -> dict[str, Any]:
        """探测当前宿主与容器 CLI 可用的 GPU 透传能力（供服务层缓存）。"""
        return probe_browser_gpu_host(
            self._docker_bin,
            self.runtime_kind(),
            need_nvidia=need_nvidia,
            need_vaapi=need_vaapi,
        )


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
        gpu_probe=None,
        remote_runtime_factory=None,
    ) -> None:
        self.paths = paths
        self._configs = configs
        self._access = access
        self.admins = admins
        self._docker = docker_client or DockerCliBrowserRuntime()
        self._passwd_lookup = passwd_lookup
        self._tickets = tickets or BrowserBootstrapTicketRegistry()
        self._probe_http = probe_http or self._probe_selkies_http
        self._gpu_probe = gpu_probe
        # 远程运行时（SSH 管理操作）：默认不创建任何 SSH 连接，只有用户选择 remote
        # 且管理员配置齐全时才懒构建；工厂可被测试替换为 fake 运行时。
        self._remote_runtime_factory = remote_runtime_factory
        self._remote_runtime_instances: dict[tuple, Any] = {}
        # 远端宿主机上被外部进程占用（探测到监听）的端口，短时跳过避免持续冲突。
        self._remote_port_conflicts: dict[tuple[str, int], float] = {}
        self._remote_port_conflict_seconds = 60.0
        self._remote_status_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self._user_locks: dict[str, threading.RLock] = {}
        self._user_locks_guard = threading.Lock()
        self._starting: set[str] = set()
        # 正在停止远程浏览器的用户：工作台代理在此时跳过按需启动，避免容器内
        # Chromium 在容器停止窗口内把刚停止的 runtime 重新拉起。
        self._stopping: set[str] = set()
        self._autostart_suppressed_until: dict[str, float] = {}
        self._target_cache: dict[str, dict[str, Any]] = {}
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._image_cache: dict[str, tuple[float, bool]] = {}
        self._gpu_caps_cache: dict[tuple[bool, bool], tuple[float, dict[str, Any]]] = {}
        self._status_cache_lock = threading.Lock()
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    # -- 配置与可用性 --

    def _config(self) -> dict[str, Any]:
        return self._configs.browser_config_for_runtime()

    def _known_hosts_path(self) -> str:
        directory = self.paths.run_dir / BROWSER_REMOTE_STATE_DIR_NAME
        return str(directory / BROWSER_REMOTE_KNOWN_HOSTS_NAME)

    def _remote_config(self, config: dict[str, Any] | None = None) -> RemoteBrowserConfig | None:
        resolved = config or self._config()
        remote = resolved.get("remote") or {}
        return RemoteBrowserConfig.from_config(remote, known_hosts_path=self._known_hosts_path())

    def _remote_runtime_for_config(self, remote_config: RemoteBrowserConfig):
        key = remote_config.fingerprint()
        with self._lock:
            runtime = self._remote_runtime_instances.get(key)
        if runtime is not None:
            return runtime
        if self._remote_runtime_factory is not None:
            runtime = self._remote_runtime_factory(remote_config)
        else:
            runtime = SSHBrowserRuntime(remote_config)
        with self._lock:
            self._remote_runtime_instances[key] = runtime
        return runtime

    def _runtime_for_state(self, state: dict[str, Any]):
        if state.get("runtime_kind") != "remote":
            return self._docker
        remote_config = RemoteBrowserConfig.from_state(
            state, known_hosts_path=self._known_hosts_path()
        )
        return self._remote_runtime_for_config(remote_config)

    def _effective_runtime_location(
        self, user_id: str | None, config: dict[str, Any] | None = None
    ) -> tuple[str, RemoteBrowserConfig | None]:
        """解析当前业务用户的实际运行位置：远程未配置时回退本地，不阻断本地使用。"""
        if not user_id:
            return "local", None
        try:
            preference = normalize_browser_runtime_location_input(
                self._configs.browser_runtime_for_user(user_id)
            )
        except Exception:
            preference = "local"
        if preference != "remote":
            return "local", None
        remote_config = self._remote_config(config)
        if remote_config is None:
            return "local", None
        return "remote", remote_config

    def _runtime_kind(self) -> str:
        getter = getattr(self._docker, "runtime_kind", None)
        if callable(getter):
            try:
                return "podman" if str(getter() or "docker") == "podman" else "docker"
            except Exception:
                return "docker"
        return "docker"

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
            kind = self._runtime_kind()
            label = _runtime_label(kind)
            status = {
                "available": False,
                "runtime": kind,
                "message": f"{label} 不可用：{sanitize_browser_text(str(exc), max_chars=300)}",
            }
        with self._status_cache_lock:
            self._status_cache = (now, dict(status))
        return status

    def _cached_image_present(self, image: str) -> bool:
        now = time.monotonic()
        with self._status_cache_lock:
            cached = self._image_cache.get(image)
            if cached is not None and now - cached[0] < 15.0:
                return cached[1]
        try:
            present = bool(self._docker.image_exists(image))
        except Exception:
            present = False
        with self._status_cache_lock:
            self._image_cache[image] = (now, present)
        return present

    def _clear_availability_cache(self) -> None:
        with self._status_cache_lock:
            self._status_cache = None
            self._image_cache.clear()
            self._gpu_caps_cache.clear()
            self._remote_status_cache.clear()

    def _gpu_capabilities(self, mode: Any) -> dict[str, Any]:
        """按 GPU 模式懒探测并缓存 15 秒；off 模式不执行任何宿主探测。"""
        need_nvidia, need_vaapi = gpu_probe_scope(mode)
        if not need_nvidia and not need_vaapi:
            return empty_gpu_capabilities()
        scope = (need_nvidia, need_vaapi)
        now = time.monotonic()
        with self._status_cache_lock:
            cached = self._gpu_caps_cache.get(scope)
        if cached is not None and now - cached[0] < 15.0:
            return dict(cached[1])
        provider = self._gpu_probe
        if provider is None:
            provider = getattr(self._docker, "gpu_capabilities", None)
        capabilities = empty_gpu_capabilities()
        if callable(provider):
            try:
                raw = provider(need_nvidia=need_nvidia, need_vaapi=need_vaapi)
                if isinstance(raw, dict):
                    capabilities = {**capabilities, **raw}
            except Exception:
                logger.warning(
                    "探测远程浏览器 GPU 能力失败，按无 GPU 处理并保持 CPU 编码",
                    exc_info=True,
                )
                capabilities = empty_gpu_capabilities()
        with self._status_cache_lock:
            self._gpu_caps_cache[scope] = (now, dict(capabilities))
        return capabilities

    def _gpu_plan(self, config: dict[str, Any]) -> dict[str, Any]:
        mode = config.get("gpu_mode") or DEFAULT_BROWSER_GPU_MODE
        return plan_browser_gpu(
            mode=mode,
            device=config.get("gpu_device") or "",
            method=config.get("gpu_method") or DEFAULT_BROWSER_GPU_METHOD,
            runtime_kind=self._runtime_kind(),
            capabilities=self._gpu_capabilities(mode),
        )

    def _gpu_runtime_summary(self, user_id: str | None) -> dict[str, Any] | None:
        """返回指定业务用户最新持久化运行态的 GPU 生效/回退信息。"""
        if not user_id:
            return None
        try:
            normalized = self._require_user_id(user_id)
        except ValidationError:
            return None
        state = self._read_state(normalized)
        if not state:
            return None
        return {
            "effective": str(state.get("gpu_effective") or "cpu"),
            "effective_method": str(state.get("gpu_effective_method") or ""),
            "effective_device": str(state.get("gpu_effective_device") or ""),
            "fallback": bool(state.get("gpu_fallback")),
            "reason": str(state.get("gpu_reason") or ""),
        }

    @staticmethod
    def _gpu_state_fields(plan: dict[str, Any], *, fallback: bool = False) -> dict[str, Any]:
        return {
            "gpu_mode": str(plan.get("requested_mode") or DEFAULT_BROWSER_GPU_MODE),
            "gpu_method": str(plan.get("requested_method") or DEFAULT_BROWSER_GPU_METHOD),
            "gpu_device": str(plan.get("requested_device") or ""),
            "gpu_effective": str(plan.get("effective") or "cpu"),
            "gpu_effective_method": str(plan.get("method") or ""),
            "gpu_effective_device": str(plan.get("device") or ""),
            "gpu_fallback": bool(fallback),
            "gpu_reason": str(plan.get("reason") or ""),
        }

    def _gpu_availability(
        self,
        config: dict[str, Any],
        user_id: str | None,
        *,
        runtime_location: str = "local",
    ) -> dict[str, Any]:
        if runtime_location == "remote":
            # 阶段 A 远端只走 CPU 软件编码：不探测本地或远端 GPU。
            plan = remote_cpu_gpu_plan()
        elif not config.get("enabled", True):
            plan = gpu_plan_without_probe(
                config, reason="远程浏览器已关闭，未执行 GPU 探测"
            )
        else:
            plan = self._gpu_plan(config)
        return {
            "plan": gpu_plan_summary(plan),
            "runtime": self._gpu_runtime_summary(user_id),
        }

    def _remote_availability(
        self, config: dict[str, Any] | None = None, *, refresh: bool = False
    ) -> dict[str, Any]:
        """远程容器运行时可用性摘要（不含 SSH 私钥路径）。"""
        resolved = config or self._config()
        image = str(resolved.get("image") or DEFAULT_BROWSER_IMAGE)
        remote_config = self._remote_config(resolved)
        summary: dict[str, Any] = {}
        if remote_config is not None:
            summary = {
                "ssh_target": remote_config.ssh_target,
                "ssh_port": remote_config.ssh_port,
                "proxy_host": remote_config.proxy_host,
                "data_root": remote_config.data_root,
                "home_root": remote_config.home_root,
                "port_pool": remote_config.port_pool_text(),
                "cpus": remote_config.cpus,
                "memory_mb": remote_config.memory_mb,
                "internal_base_url": remote_config.internal_base_url,
            }
        if remote_config is None:
            missing = remote_config_missing_fields(resolved.get("remote") or {})
            detail = f"（缺少：{'、'.join(missing)}）" if missing else ""
            return {
                "configured": False,
                "available": False,
                "reason": f"远程容器运行时尚未配置{detail}",
                "image": image,
                "image_present": False,
                "runtime": None,
                **summary,
            }
        cache_key = (remote_config.fingerprint(), image)
        now = time.monotonic()
        if not refresh:
            with self._status_cache_lock:
                cached = self._remote_status_cache.get(cache_key)
            if cached is not None and now - cached[0] < 15.0:
                return dict(cached[1])
        runtime = self._remote_runtime_for_config(remote_config)
        try:
            status = dict(runtime.status())
        except Exception as exc:
            status = {
                "available": False,
                "runtime": "docker",
                "message": f"远程容器运行时不可用：{sanitize_browser_text(str(exc), max_chars=300)}",
            }
        payload: dict[str, Any] = {
            "configured": True,
            "available": False,
            "reason": "",
            "image": image,
            "image_present": False,
            "runtime": status,
            **summary,
        }
        if not status.get("available"):
            payload["reason"] = str(status.get("message") or "远程容器运行时不可用")
        else:
            try:
                present = bool(runtime.image_exists(image))
            except Exception:
                present = False
            payload["image_present"] = present
            if not present:
                pull_cli = "podman" if str(status.get("runtime") or "docker") == "podman" else "docker"
                payload["reason"] = f"远程浏览器镜像未就绪，请在远程主机执行 {pull_cli} pull {image}"
            else:
                payload["available"] = True
        with self._status_cache_lock:
            self._remote_status_cache[cache_key] = (now, dict(payload))
        return payload

    def remote_availability(self, actor: str, *, refresh: bool = True) -> dict[str, Any]:
        """管理端远程容器运行时状态摘要；仅管理员可读。"""
        from agent_bridge.core.domain import require_admin_user

        require_admin_user(actor, self.admins)
        return self._remote_availability(refresh=refresh)

    def availability(self, *, user_id: str | None = None) -> dict[str, Any]:
        """入口降级判断：配置开关、容器运行时与镜像是否就绪。

        ``gpu.plan`` 是下次启动计划摘要；传入 ``user_id`` 时 ``gpu.runtime``
        返回该用户最新持久化运行态（实际生效模式、回退标记与原因）。
        用户选择远程且管理员配置完整时按远程运行时判断；远程未配置时回退本地。
        """
        config = self._config()
        image = str(config.get("image") or DEFAULT_BROWSER_IMAGE)
        location, remote_config = self._effective_runtime_location(user_id, config)
        gpu = self._gpu_availability(config, user_id, runtime_location=location)
        if not config.get("enabled", True):
            return {
                "available": False,
                "enabled": False,
                "reason": "远程浏览器已在系统管理中关闭",
                "image": image,
                "docker": self.docker_status(),
                "gpu": gpu,
                "runtime_location": location,
                "remote": {"configured": remote_config is not None},
            }
        if location == "remote":
            remote = self._remote_availability(config)
            if not remote.get("available"):
                return {
                    "available": False,
                    "enabled": True,
                    "reason": str(remote.get("reason") or "远程容器运行时不可用"),
                    "image": image,
                    "image_present": bool(remote.get("image_present")),
                    "docker": remote.get("runtime") or {"available": False},
                    "gpu": gpu,
                    "runtime_location": "remote",
                    "remote": {
                        key: value
                        for key, value in remote.items()
                        if key != "runtime"
                    },
                }
            return {
                "available": True,
                "enabled": True,
                "reason": "",
                "image": image,
                "image_present": True,
                "docker": remote.get("runtime") or {"available": True},
                "gpu": gpu,
                "runtime_location": "remote",
                "remote": {
                    key: value
                    for key, value in remote.items()
                    if key != "runtime"
                },
            }
        docker = self.docker_status()
        kind = "podman" if str(docker.get("runtime") or "docker") == "podman" else "docker"
        label = _runtime_label(kind)
        base = {
            "enabled": True,
            "image": image,
            "gpu": gpu,
            "runtime_location": "local",
            "remote": {"configured": self._remote_config(config) is not None},
        }
        if not docker.get("available"):
            return {
                **base,
                "available": False,
                "reason": str(docker.get("message") or f"{label} 不可用"),
                "docker": docker,
            }
        if not self._cached_image_present(image):
            pull_cli = "podman" if kind == "podman" else "docker"
            return {
                **base,
                "available": False,
                "reason": f"远程浏览器镜像未就绪，请在部署机执行 {pull_cli} pull {image}",
                "image_present": False,
                "docker": docker,
            }
        return {
            **base,
            "available": True,
            "reason": "",
            "image_present": True,
            "docker": docker,
        }

    def require_available(self, user_id: str | None = None) -> dict[str, Any]:
        """启动会话前校验；不可用时抛出带明确原因的领域错误。"""
        availability = self.availability(user_id=user_id)
        if availability.get("available"):
            return availability
        if not availability.get("enabled", True):
            raise ValidationError(str(availability.get("reason") or "远程浏览器已在系统管理中关闭"))
        raise BackendUnavailable(str(availability.get("reason") or "远程浏览器不可用"))

    # -- 远程运行时存储与代理目标 --

    def _remote_user_paths(
        self, user_id: str, remote_config: RemoteBrowserConfig, linux_user: str
    ) -> dict[str, str]:
        user_key = _user_path_key(user_id)
        managed = remote_managed_paths(remote_config.data_root, user_key)
        return {
            **managed,
            "user_key": user_key,
            "home_mount_source": remote_home_mount_source(remote_config.home_root, linux_user),
            "download_host_dir": remote_download_host_dir(
                remote_config.home_root, linux_user, user_id
            ),
        }

    def _prepare_remote_storage(
        self,
        user_id: str,
        remote_config: RemoteBrowserConfig,
        runtime,
        identity,
        *,
        linux_user: str,
        download_dir: Path,
        secret_password: str | None = None,
    ) -> dict[str, str]:
        """在远端创建受管目录并写入下载策略、wm-rc.xml 与可选密钥文件。"""
        paths = self._remote_user_paths(user_id, remote_config, linux_user)
        try:
            runtime.ensure_root_dir(remote_config.data_root, create=True, mode=0o755)
            runtime.ensure_subdir(
                remote_config.data_root,
                [BROWSER_REMOTE_PROFILE_SUBDIR],
                uid=identity.uid,
                gid=identity.gid,
                mode=0o700,
            )
            runtime.ensure_subdir(
                remote_config.data_root,
                [BROWSER_REMOTE_PROFILE_SUBDIR, paths["user_key"]],
                uid=identity.uid,
                gid=identity.gid,
                mode=0o700,
            )
            runtime.ensure_subdir(
                remote_config.data_root,
                [BROWSER_REMOTE_POLICY_SUBDIR],
                uid=identity.uid,
                gid=identity.gid,
                mode=0o700,
            )
            runtime.ensure_subdir(
                remote_config.data_root,
                [BROWSER_REMOTE_POLICY_SUBDIR, paths["user_key"]],
                uid=identity.uid,
                gid=identity.gid,
                mode=0o700,
            )
            runtime.ensure_root_dir(remote_config.home_root, create=False)
            for segments in (
                [linux_user],
                [linux_user, user_id],
                [linux_user, user_id, BROWSER_DOWNLOAD_DIRNAME],
            ):
                runtime.ensure_subdir(
                    remote_config.home_root,
                    segments,
                    uid=identity.uid,
                    gid=identity.gid,
                    mode=0o700,
                )
            policy_payload = json.dumps(
                browser_download_policy(download_dir), ensure_ascii=False, sort_keys=True
            )
            runtime.write_managed_file(
                f"{paths['policy_dir']}/{BROWSER_DOWNLOAD_POLICY_FILENAME}",
                policy_payload,
                root=remote_config.data_root,
                uid=identity.uid,
                gid=identity.gid,
                mode=0o600,
                action="写入远端下载策略",
            )
            runtime.write_managed_file(
                paths["wm_rc_file"],
                browser_wm_rc_xml(),
                root=remote_config.data_root,
                uid=identity.uid,
                gid=identity.gid,
                mode=0o644,
                action="写入远端窗口管理器配置",
            )
            runtime.write_managed_file(
                paths["ua_launch_file"],
                browser_ua_launch_script(),
                root=remote_config.data_root,
                uid=identity.uid,
                gid=identity.gid,
                mode=0o644,
                action="写入远端 Chromium UA 启动脚本",
            )
            if secret_password is not None:
                runtime.ensure_subdir(
                    remote_config.data_root,
                    [BROWSER_REMOTE_SECRET_SUBDIR],
                    uid=identity.uid,
                    gid=identity.gid,
                    mode=0o700,
                )
                runtime.write_managed_file(
                    paths["secret_file"],
                    secret_password,
                    root=remote_config.data_root,
                    uid=identity.uid,
                    gid=identity.gid,
                    mode=0o600,
                    action="写入远端 Selkies 密钥",
                )
        except RemoteCommandError as exc:
            if exc.unsafe:
                raise ValidationError(f"远程浏览器{exc.message}") from exc
            raise BackendUnavailable(f"准备远程浏览器存储失败：{exc.message}") from exc
        except ValidationError:
            raise
        return paths

    def _remove_remote_managed_files(self, runtime, state: dict[str, Any]) -> None:
        """尽力清理远端 Selkies 密钥与下载策略目录；/config 持久目录保留。"""
        data_root = str(state.get("remote_data_root") or "")
        if not data_root:
            return
        policy_dir = str(state.get("download_policy_dir") or "")
        secret_file = str(state.get("secret_file") or "")
        for path, recursive in ((secret_file, False), (policy_dir, True)):
            if not path:
                continue
            try:
                runtime.remove_managed_path(path, root=data_root, recursive=recursive)
            except Exception as exc:
                logger.warning(
                    "清理远端浏览器受管文件失败 user=%s path=%s 原因=%s",
                    state.get("user_id"),
                    path,
                    sanitize_browser_text(str(exc), max_chars=200),
                )

    @staticmethod
    def _state_service_port(state: dict[str, Any]) -> int:
        """取状态的 Selkies 服务端口；远端优先 remote_port 以兼容旧隧道状态。"""
        if state.get("runtime_kind") == "remote":
            return int(state.get("remote_port") or state.get("port") or 0)
        return int(state.get("port") or 0)

    def _state_proxy_target(
        self, state: dict[str, Any], *, remote_config: RemoteBrowserConfig | None = None
    ) -> str:
        """解析代理/探测 target：本地回环，远端为直连的远端主机端口。"""
        if state.get("runtime_kind") != "remote":
            port = int(state.get("port") or 0)
            return f"http://127.0.0.1:{port}" if port > 0 else ""
        stored = str(state.get("remote_proxy_target") or "").strip()
        if stored:
            return stored
        port = self._state_service_port(state)
        if port <= 0:
            return ""
        host = str(state.get("remote_proxy_host") or "").strip()
        if not host:
            try:
                config = remote_config or RemoteBrowserConfig.from_state(
                    state, known_hosts_path=self._known_hosts_path()
                )
                host = config.proxy_host
            except Exception:
                host = ""
        if not host:
            return ""
        return f"http://{host}:{port}"

    @staticmethod
    def _drop_legacy_state_fields(state: dict[str, Any]) -> dict[str, Any]:
        """读取旧状态时忽略已移除的 SSH 本地转发字段（不终止任何进程）。"""
        if state.pop("tunnel_pid", None) is not None:
            logger.debug(
                "忽略旧版远程浏览器状态中的 SSH 隧道字段 user=%s", state.get("user_id")
            )
        return state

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
        self.require_available(normalized_user)
        location, remote_config = self._effective_runtime_location(normalized_user, config)
        is_remote = location == "remote" and remote_config is not None
        runtime = (
            self._remote_runtime_for_config(remote_config)
            if is_remote and remote_config is not None
            else self._docker
        )
        group_key = self._access.actor_group_key(normalized_user, required=True)
        group_config = self._configs.group_config_for_runtime(group_key)
        if group_config is None:
            raise ValidationError(f"小组 {group_key} 尚未配置工作台 Linux 用户")
        linux_user = str(group_config.get("linux_user") or group_key)
        identity = resolve_linux_identity(linux_user, self._passwd_lookup)
        home = identity.home
        if is_remote:
            if not home.is_absolute():
                raise ValidationError(f"Linux 用户 {linux_user} 的 home 目录路径不合法：{home}")
        elif not home.exists() or not home.is_dir():
            raise ValidationError(f"Linux 用户 {linux_user} 的 home 目录不存在：{home}")
        # download_dir 始终是容器内路径；远程模式下挂载源由远端 home 根路径拼接。
        download_dir = browser_download_dir(home, normalized_user)
        target_key = f"{agent}:{scope}:{profile_key or ''}:{runtime_started_at or ''}"
        if is_remote and remote_config is not None:
            internal_base = remote_config.internal_base_url
            gpu_plan = remote_cpu_gpu_plan()
        else:
            internal_base = self._internal_base_url(config)
            gpu_plan = self._gpu_plan(config)
        chrome_spki = self._chrome_cert_spki(internal_base)
        insecure_origin = chromium_insecure_secure_origin(internal_base)
        resolution = self._configs.browser_resolution_for_user(normalized_user)
        config_digest = self._config_digest(
            config,
            internal_base,
            chrome_spki,
            insecure_origin=insecure_origin,
            download_dir=download_dir,
            gpu_plan=gpu_plan,
            resolution=resolution,
            runtime_location=location,
            remote_config=remote_config,
        )

        user_lock = self._user_lock(normalized_user)
        stop_deadline = time.monotonic() + BROWSER_STOP_WAIT_SECONDS
        while True:
            if not self._wait_for_stop_completion(normalized_user, deadline=stop_deadline):
                raise BackendUnavailable("远程浏览器正在停止，请稍后重试")
            with user_lock:
                with self._lock:
                    stop_in_progress = normalized_user in self._stopping
                if stop_in_progress:
                    # 停止请求在拿到用户锁前已标记 stopping；释放锁让停止流程完成。
                    continue
                state = self._read_state(normalized_user)
                compatible = self._container_compatible(
                    state,
                    group_key=group_key,
                    linux_user=linux_user,
                    config_digest=config_digest,
                    gpu_plan=gpu_plan,
                    runtime_location=location,
                )
                if compatible and not self.is_stopping(normalized_user):
                    if is_remote and remote_config is not None:
                        self._prepare_remote_storage(
                            normalized_user,
                            remote_config,
                            runtime,
                            identity,
                            linux_user=linux_user,
                            download_dir=download_dir,
                        )
                    else:
                        self._prepare_browser_storage(
                            normalized_user,
                            download_dir=download_dir,
                            identity=identity,
                        )
                    if (
                        state.get("target_key") == target_key
                        and state.get("target_path") == target_path
                    ):
                        with self._lock:
                            self._touch_state_locked(normalized_user, state)
                        logger.info(
                            "远程浏览器复用存量容器 user=%s container=%s port=%s runtime=%s target=%s",
                            normalized_user,
                            state.get("container_id"),
                            state.get("port"),
                            location,
                            target_key,
                        )
                        return self._session_payload(state)
                    switched = self._switch_target(
                        normalized_user,
                        state=state,
                        user_name=user_name,
                        agent=agent,
                        scope=scope,
                        profile_key=profile_key,
                        target_path=target_path,
                        target_key=target_key,
                        runtime_started_at=runtime_started_at,
                        identity=identity,
                        internal_base=internal_base,
                        chrome_spki=chrome_spki,
                        insecure_origin=insecure_origin,
                    )
                    if switched is not None:
                        return self._session_payload(switched)
                    logger.warning(
                        "远程浏览器切换目标失败，回收并重建容器 user=%s container=%s target=%s",
                        normalized_user,
                        state.get("container_id"),
                        target_key,
                    )
                if state is not None:
                    self._stop_user_container(normalized_user, strict=True)
                    self._tickets.revoke_for_user(normalized_user)
                if is_remote and remote_config is not None:
                    policy_dir = None
                else:
                    policy_dir = self._prepare_browser_storage(
                        normalized_user,
                        download_dir=download_dir,
                        identity=identity,
                    )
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
                        runtime_started_at=runtime_started_at,
                        config=config,
                        download_dir=download_dir,
                        policy_dir=policy_dir,
                        internal_base=internal_base,
                        config_digest=config_digest,
                        chrome_spki=chrome_spki,
                        insecure_origin=insecure_origin,
                        gpu_plan=gpu_plan,
                        resolution=resolution,
                        runtime_location=location,
                        remote_config=remote_config,
                        runtime=runtime,
                    )
                except Exception:
                    if not is_remote:
                        self._remove_download_policy(normalized_user)
                    raise
                return self._session_payload(state)

    def require_proxy_target(self, user_id: str) -> dict[str, str] | None:
        """代理层解析当前用户的 Selkies 上游与认证头；不可用/归属变化返回 None。"""
        normalized_user = self._require_user_id(user_id)
        config = self._config()
        if not config.get("enabled", True):
            if self._read_state(normalized_user):
                logger.info("远程浏览器已在系统管理中关闭，停止已有容器 user=%s", normalized_user)
                self._stop_user_container(normalized_user, strict=False)
                self._tickets.revoke_for_user(normalized_user)
            return None
        group_key = self._access.actor_group_key(normalized_user, required=True)
        group_config = self._configs.group_config_for_runtime(group_key)
        linux_user = str(group_config.get("linux_user") or group_key) if group_config else ""
        mismatch = False
        with self._lock:
            state = self._read_state(normalized_user)
            if not state:
                return None
            if (
                not group_config
                or state.get("group_key") != group_key
                or state.get("linux_user") != linux_user
            ):
                mismatch = True
            else:
                cached = self._cached_proxy_info_locked(normalized_user, state)
                if cached is not None:
                    self._touch_state_locked(normalized_user, state)
                    return cached
        if mismatch:
            logger.warning(
                "远程浏览器归属或小组配置变化，回收容器 user=%s old_group=%s new_group=%s",
                normalized_user,
                state.get("group_key"),
                group_key,
            )
            self._stop_user_container(normalized_user, strict=False)
            return None

        ref = str(state.get("container_id") or state.get("container_name") or "")
        port = self._state_service_port(state)
        if not ref or port <= 0:
            self._stop_user_container(normalized_user, strict=False)
            return None

        # Docker inspect / HTTP 探测在用户锁内、全局锁外执行，避免慢容器阻塞其他用户。
        with self._user_lock(normalized_user):
            with self._lock:
                current = self._read_state(normalized_user)
                if not current:
                    return None
                if (
                    current.get("group_key") != group_key
                    or current.get("linux_user") != linux_user
                ):
                    current_mismatch = True
                else:
                    current_mismatch = False
            if current_mismatch:
                self._stop_user_container(normalized_user, strict=False)
                return None
            state = current
            ref = str(state.get("container_id") or state.get("container_name") or "")
            port = self._state_service_port(state)
            if not ref or port <= 0:
                self._stop_user_container(normalized_user, strict=False)
                return None
            state_runtime = str(state.get("runtime_kind") or "local")
            runtime = self._runtime_for_state(state)
            alive = self._container_alive(state)
            if state_runtime == "remote":
                if not alive:
                    # 远端不可达与容器确实不存在要区分：SSH/远端运行时不可达时保留
                    # 本地状态，避免瞬时网络故障误删状态或其他用户容器。
                    try:
                        remote_status = runtime.status()
                    except Exception as exc:
                        remote_status = {
                            "available": False,
                            "message": sanitize_browser_text(str(exc), max_chars=200),
                        }
                    if not remote_status.get("available"):
                        logger.warning(
                            "远程浏览器远端运行时不可达，保留状态不清理 user=%s container=%s 原因=%s",
                            normalized_user,
                            ref,
                            str(remote_status.get("message") or "远程运行时不可用")[:200],
                        )
                        return None
                    logger.info(
                        "远程浏览器远端容器不可用，清理状态 user=%s container=%s",
                        normalized_user,
                        ref,
                    )
                    self._stop_user_container(normalized_user, strict=False)
                    return None
                if not self._probe(port, state):
                    logger.info(
                        "远程浏览器远端容器探测失败，清理状态 user=%s container=%s",
                        normalized_user,
                        ref,
                    )
                    self._stop_user_container(normalized_user, strict=False)
                    return None
            elif not alive or not self._probe(port, state):
                logger.info("远程浏览器容器不可用，清理状态 user=%s container=%s", normalized_user, ref)
                self._stop_user_container(normalized_user, strict=False)
                return None
            target = self._state_proxy_target(state)
            if not target:
                logger.warning(
                    "远程浏览器缺少可用代理目标，清理状态 user=%s container=%s",
                    normalized_user,
                    ref,
                )
                self._stop_user_container(normalized_user, strict=False)
                return None
            password = str(state.get("selkies_password") or "")
            authorization = _basic_auth_header(password) if password else ""
            info = {"target": target, "authorization": authorization}
            with self._lock:
                self._target_cache[normalized_user] = {
                    "checked_at": time.monotonic(),
                    "container_id": state.get("container_id"),
                    "password": password,
                    "target": target,
                    "authorization": authorization,
                }
                self._touch_state_locked(normalized_user, state)
            return info

    def require_target(self, user_id: str) -> str | None:
        """兼容入口：只返回当前用户的 Selkies 上游目标 URL。"""
        info = self.require_proxy_target(user_id)
        return info["target"] if info is not None else None

    def _cached_proxy_info_locked(
        self, user_id: str, state: dict[str, Any]
    ) -> dict[str, str] | None:
        cached = self._target_cache.get(user_id)
        if not cached:
            return None
        if time.monotonic() - float(cached.get("checked_at") or 0.0) > 5.0:
            return None
        if cached.get("container_id") != state.get("container_id"):
            return None
        if cached.get("password") != state.get("selkies_password"):
            return None
        target = self._state_proxy_target(state)
        if not target or cached.get("target") != target:
            return None
        return {"target": target, "authorization": str(cached.get("authorization") or "")}

    def is_stopping(self, user_id: str) -> bool:
        """当前用户是否正在停止远程浏览器（或清理失败后的短时冷却窗口）。"""
        normalized = str(user_id or "")
        now = time.monotonic()
        with self._lock:
            if normalized in self._stopping:
                return True
            deadline = self._autostart_suppressed_until.get(normalized)
            if deadline is None:
                return False
            if deadline <= now:
                self._autostart_suppressed_until.pop(normalized, None)
                return False
            return True

    def stop_user_session(self, user_id: str) -> dict[str, Any]:
        normalized_user = self._require_user_id(user_id)
        with self._lock:
            had_state = self._read_state(normalized_user) is not None
            self._stopping.add(normalized_user)
        stopped = False
        try:
            with self._user_lock(normalized_user):
                stopped = self._stop_user_container(normalized_user, strict=False)
                self._tickets.revoke_for_user(normalized_user)
        finally:
            with self._lock:
                self._stopping.discard(normalized_user)
                if had_state and not stopped:
                    # 容器未能确认删除时保留短时防护，防止残留容器继续请求工作台
                    # 触发 runtime 自动重启。
                    self._autostart_suppressed_until[normalized_user] = (
                        time.monotonic() + BROWSER_STOP_AUTOSTART_COOLDOWN_SECONDS
                    )
                elif stopped:
                    self._autostart_suppressed_until.pop(normalized_user, None)
        return {"user_id": normalized_user, "stopped": bool(stopped)}

    def status(self, user_id: str) -> dict[str, Any]:
        """面向业务用户的状态视图：不暴露端口、容器 ID 与密钥。"""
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
            "runtime_location": self._effective_runtime_location(normalized_user)[0],
        }
        if not state:
            return payload
        alive = self._container_alive(state)
        port = self._state_service_port(state)
        started_at = float(state.get("started_at") or 0.0)
        last_access_at = float(state.get("last_access_at") or started_at)
        if alive and self._probe(port, state):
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
            "runtime_location": str(state.get("runtime_kind") or "local"),
        })
        return payload

    def issue_bootstrap_ticket(self, *, user_id: str, user_name: str, next_path: str) -> str:
        return self._tickets.issue(user_id=user_id, user_name=user_name, next_path=next_path)

    def consume_bootstrap_ticket(self, token: str) -> dict[str, Any] | None:
        return self._tickets.consume(token)

    def _bootstrap_internal_base(self, user_id: str | None = None) -> str:
        """解析引导页实际使用的内部访问地址：远程用户用其远端 internal_base_url。"""
        config = self._config()
        if user_id:
            location, remote_config = self._effective_runtime_location(user_id, config)
            if location == "remote" and remote_config is not None:
                return remote_config.internal_base_url
        return self._internal_base_url(config)

    def session_cookie_secure(self, user_id: str | None = None) -> bool:
        """容器内浏览器访问 Agent Bridge 的实际地址为 HTTPS 时，SSO Cookie 才加 Secure。"""
        return self._bootstrap_internal_base(user_id).strip().lower().startswith("https://")

    def bootstrap_cookie_secure(self, entry: dict[str, Any]) -> bool:
        """引导票据优先使用签发时记录的 Secure 标志；旧票据按用户实际地址推导。"""
        recorded = entry.get("cookie_secure")
        if recorded is not None:
            return bool(recorded)
        user_id = str(entry.get("user_id") or "") or None
        return self.session_cookie_secure(user_id)

    # -- 容器启动与停止 --

    def _chrome_cert_spki(self, internal_base: str) -> str | None:
        """https 内部地址下取 ``server.toml`` 配置证书的 SPKI 指纹；http 返回 ``None``。"""
        if not internal_base.lower().startswith("https://"):
            return None
        if not self.paths.server_config_path.exists():
            return None
        try:
            server = load_server_config(self.paths)
        except Exception as exc:
            logger.warning(
                "读取 server.toml 失败，远程浏览器不追加证书 SPKI 放行参数：%s", exc
            )
            return None
        if not server.is_https or not server.ssl_certfile:
            return None
        try:
            return certificate_spki_sha256_base64(server.ssl_certfile)
        except Exception as exc:
            logger.warning(
                "计算 TLS 证书 SPKI 指纹失败，远程浏览器不追加放行参数 path=%s 原因=%s",
                server.ssl_certfile,
                exc,
            )
            return None

    def _config_digest(
        self,
        config: dict[str, Any],
        internal_base: str,
        chrome_spki: str | None = None,
        *,
        insecure_origin: str | None = None,
        download_dir: Path,
        gpu_plan: dict[str, Any] | None = None,
        resolution: str | None = None,
        runtime_location: str = "local",
        remote_config: RemoteBrowserConfig | None = None,
    ) -> str:
        image = str(config.get("image") or DEFAULT_BROWSER_IMAGE)
        normalized_resolution = normalize_browser_resolution(
            resolution or DEFAULT_BROWSER_RESOLUTION
        )
        is_remote = runtime_location == "remote" and remote_config is not None
        if is_remote and remote_config is not None:
            # 阶段 A 远端固定 CPU：GPU 配置变化不影响远端容器；远程连接/路径/资源
            # 或内部地址变化会进入 digest 并触发重建。
            gpu = {"mode": "off", "method": "auto", "device": ""}
            memory_mb = int(remote_config.memory_mb)
            cpus = int(remote_config.cpus)
            remote_digest = remote_config.digest_fields()
        else:
            gpu = (
                gpu_requested_fields(config)
                if gpu_plan is None
                else {
                    "mode": str(gpu_plan.get("requested_mode") or DEFAULT_BROWSER_GPU_MODE),
                    "method": str(gpu_plan.get("requested_method") or DEFAULT_BROWSER_GPU_METHOD),
                    "device": str(gpu_plan.get("requested_device") or ""),
                }
            )
            memory_mb = int(config.get("memory_mb") or DEFAULT_BROWSER_MEMORY_MB)
            cpus = int(config.get("cpus") or DEFAULT_BROWSER_CPUS)
            remote_digest = None
        payload = {
            "runtime_kind": "remote" if is_remote else "local",
            "image": image,
            "memory_mb": memory_mb,
            "cpus": cpus,
            "internal_base_url": internal_base,
            "cert_spki_sha256": chrome_spki,
            "chrome_insecure_origin": insecure_origin,
            "stream_env": dict(BROWSER_STREAM_ENV),
            "managed_config_revision": BROWSER_MANAGED_CONFIG_REVISION,
            "download_dir": str(download_dir),
            "download_policy": browser_download_policy(download_dir),
            "file_manager_path": str(download_dir),
            "client_user_agent": BROWSER_CLIENT_USER_AGENT,
            "ua_launch_script": browser_ua_launch_script(),
            "desktop_env": dict(BROWSER_DESKTOP_ENV),
            "wm_rc_xml": browser_wm_rc_xml(),
            # GPU 请求配置纳入 digest；实际生效/回退由 _gpu_state_compatible 判断，
            # 使 GPU 启动失败后的 CPU 回退容器能稳定复用而不反复重建。
            "gpu": gpu,
            # 用户分辨率偏好纳入 digest：偏好变化后下次进入必须重建容器，
            # 容器运行期间不热改分辨率。
            "resolution": normalized_resolution,
            # 远程连接、远端路径与资源参数纳入 digest；切换运行位置或远端配置
            # 变化后旧容器不再兼容，按新运行时重建。
            "remote": remote_digest,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _wait_for_stop_completion(self, user_id: str, *, deadline: float) -> bool:
        while True:
            with self._lock:
                active = user_id in self._stopping
            if not active:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def _container_compatible(
        self,
        state: dict[str, Any] | None,
        *,
        group_key: str,
        linux_user: str,
        config_digest: str,
        gpu_plan: dict[str, Any] | None = None,
        runtime_location: str = "local",
    ) -> bool:
        """容器本身是否仍可复用（不含工作台目标）。

        目标（agent/scope/profile/runtime_started_at/target_path）变化只切换页面，
        不重建容器；group_key、linux_user、运行位置、镜像/资源/内部地址/证书 SPKI/
        GPU 生效状态变化或容器不存活/不健康时仍需重建。
        """
        if not state:
            return False
        if str(state.get("runtime_kind") or "local") != runtime_location:
            return False
        if state.get("group_key") != group_key or state.get("linux_user") != linux_user:
            return False
        if state.get("config_digest") != config_digest:
            return False
        if gpu_plan is not None and not self._gpu_state_compatible(state, gpu_plan):
            return False
        if not state.get("selkies_password") or not state.get("secret_file"):
            return False
        port = self._state_service_port(state)
        if port <= 0:
            return False
        return self._container_alive(state) and self._probe(port, state)

    def _gpu_state_compatible(self, state: dict[str, Any], plan: dict[str, Any]) -> bool:
        """已运行容器的 GPU 生效状态是否仍与当前探测计划一致。

        - 当前计划有可用 GPU：已用同一方式/设备运行的容器复用；此前 GPU 启动失败
          并回退 CPU 的容器也复用，避免每次进入都重复失败重试。
        - 当前计划为 CPU：仅有 CPU 容器复用；GPU 消失或关闭后需重建为 CPU。
        """
        requested_state = (
            str(state.get("gpu_mode") or DEFAULT_BROWSER_GPU_MODE),
            str(state.get("gpu_method") or DEFAULT_BROWSER_GPU_METHOD),
            str(state.get("gpu_device") or ""),
        )
        requested_plan = (
            str(plan.get("requested_mode") or DEFAULT_BROWSER_GPU_MODE),
            str(plan.get("requested_method") or DEFAULT_BROWSER_GPU_METHOD),
            str(plan.get("requested_device") or ""),
        )
        if requested_state != requested_plan:
            return False
        state_effective = str(state.get("gpu_effective") or "cpu")
        if plan.get("hardware"):
            if (
                state_effective == str(plan.get("effective") or "")
                and str(state.get("gpu_effective_method") or "") == str(plan.get("method") or "")
                and str(state.get("gpu_effective_device") or "") == str(plan.get("device") or "")
            ):
                return True
            return state_effective == "cpu" and bool(state.get("gpu_fallback"))
        return state_effective == "cpu"

    def _switch_target(
        self,
        user_id: str,
        *,
        state: dict[str, Any],
        user_name: str,
        agent: str,
        scope: str,
        profile_key: str | None,
        target_path: str,
        target_key: str,
        runtime_started_at: str | None,
        identity,
        internal_base: str,
        chrome_spki: str | None = None,
        insecure_origin: str | None = None,
    ) -> dict[str, Any] | None:
        """复用存量容器，把容器内 Chromium 导航到新目标的一次性引导 URL。"""
        ref = str(state.get("container_id") or state.get("container_name") or "")
        if not ref:
            return None
        ticket = self._tickets.issue(
            user_id=user_id,
            user_name=user_name,
            next_path=target_path,
            track_consumption=True,
            cookie_secure=internal_base.strip().lower().startswith("https://"),
        )
        bootstrap_url = (
            f"{internal_base}{BROWSER_BOOTSTRAP_PATH}?ticket={quote(ticket, safe='')}"
        )
        runtime = self._runtime_for_state(state)
        try:
            opened = bool(
                runtime.open_url(
                    ref,
                    bootstrap_url,
                    uid=identity.uid,
                    gid=identity.gid,
                    chrome_spki=chrome_spki,
                    insecure_origin=insecure_origin,
                )
            )
        except Exception as exc:
            logger.warning(
                "远程浏览器容器内打开新目标异常 user=%s container=%s 原因=%s",
                user_id,
                ref,
                sanitize_browser_text(str(exc), max_chars=300),
            )
            opened = False
        if not opened:
            self._tickets.revoke(ticket)
            return None
        if not self._tickets.wait_for_consumption(
            ticket, BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS
        ):
            self._tickets.revoke(ticket)
            logger.warning(
                "远程浏览器新目标导航未确认（引导票据未在 %.0f 秒内被消费），"
                "不更新目标状态并回落重建容器 user=%s container=%s target=%s",
                BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS,
                user_id,
                ref,
                target_key,
            )
            return None
        now = time.time()
        state.update({
            "agent": agent,
            "scope": scope,
            "profile_key": profile_key,
            "runtime_started_at": runtime_started_at,
            "target_path": target_path,
            "target_key": target_key,
            "last_access_at": now,
        })
        with self._lock:
            self._write_state(user_id, state)
        logger.info(
            "远程浏览器复用存量容器并切换目标 user=%s container=%s port=%s target=%s",
            user_id,
            state.get("container_id"),
            state.get("port"),
            target_key,
        )
        return state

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
        runtime_started_at: str | None,
        config: dict[str, Any],
        download_dir: Path,
        policy_dir: Path | None,
        internal_base: str,
        config_digest: str,
        chrome_spki: str | None = None,
        insecure_origin: str | None = None,
        gpu_plan: dict[str, Any] | None = None,
        resolution: str = DEFAULT_BROWSER_RESOLUTION,
        runtime_location: str = "local",
        remote_config: RemoteBrowserConfig | None = None,
        runtime=None,
    ) -> dict[str, Any]:
        total_started = time.monotonic()
        is_remote = runtime_location == "remote" and remote_config is not None
        if is_remote and remote_config is not None:
            runtime = runtime or self._remote_runtime_for_config(remote_config)
            effective_config = {
                **config,
                "memory_mb": remote_config.memory_mb,
                "cpus": remote_config.cpus,
                "internal_base_url": remote_config.internal_base_url,
            }
            gpu_plan = remote_cpu_gpu_plan()
            runtime_kind = runtime.runtime_kind()
        else:
            runtime = runtime or self._docker
            effective_config = config
            gpu_mode = config.get("gpu_mode") or DEFAULT_BROWSER_GPU_MODE
            gpu_plan = gpu_plan or plan_browser_gpu(
                mode=gpu_mode,
                device=config.get("gpu_device") or "",
                method=config.get("gpu_method") or DEFAULT_BROWSER_GPU_METHOD,
                runtime_kind=self._runtime_kind(),
                capabilities=self._gpu_capabilities(gpu_mode),
            )
            runtime_kind = self._runtime_kind()
        image = str(config.get("image") or DEFAULT_BROWSER_IMAGE)
        memory_mb = int(effective_config.get("memory_mb") or DEFAULT_BROWSER_MEMORY_MB)
        cpus = int(effective_config.get("cpus") or DEFAULT_BROWSER_CPUS)
        password = secrets.token_urlsafe(32)
        remote_paths: dict[str, str] = {}
        if is_remote and remote_config is not None:
            remote_paths = self._remote_user_paths(user_id, remote_config, linux_user)
            config_dir_value = remote_paths["profile_dir"]
            secret_path_value = remote_paths["secret_file"]
            policy_dir_value = remote_paths["policy_dir"]
            wm_rc_value: str | Path = remote_paths["wm_rc_file"]
            ua_launch_value: str | Path = remote_paths["ua_launch_file"]
            home_mount_source: str | Path = remote_paths["home_mount_source"]
        else:
            config_dir = self._profile_dir(user_id)
            secret_path = self._secret_path(user_id)
            config_dir_value = config_dir
            secret_path_value = secret_path
            policy_dir_value = policy_dir
            wm_rc_value = None
            ua_launch_value = None
            home_mount_source = identity.home
        with self._lock:
            self._autostart_suppressed_until.pop(user_id, None)
        container_name = self._container_name(user_id)
        network_name = self._network_name()
        now = time.time()
        state: dict[str, Any] = {
            "user_id": user_id,
            "group_key": group_key,
            "linux_user": linux_user,
            "agent": agent,
            "scope": scope,
            "profile_key": profile_key,
            "runtime_started_at": runtime_started_at,
            "target_path": target_path,
            "target_key": target_key,
            "image": image,
            "runtime_kind": "remote" if is_remote else "local",
            "container_runtime": runtime_kind,
            "memory_mb": memory_mb,
            "cpus": cpus,
            "internal_base_url": internal_base,
            "config_digest": config_digest,
            "network": network_name,
            "container_name": container_name,
            "container_id": None,
            "port": None,
            "config_dir": str(config_dir_value),
            "secret_file": str(secret_path_value),
            "download_dir": str(download_dir),
            "download_policy_dir": str(policy_dir_value),
            "file_manager_path": str(download_dir),
            "resolution": normalize_browser_resolution(resolution),
            "selkies_password": password,
            "status": "starting",
            "started_at": now,
            "last_access_at": now,
            **self._gpu_state_fields(gpu_plan),
        }
        if is_remote and remote_config is not None:
            state.update(remote_config.state_fields())
            state.update({
                "home_mount_source": str(home_mount_source),
                "wm_rc_file": str(wm_rc_value),
                "remote_port": None,
                "remote_proxy_target": "",
            })
        # 端口选择、并发槽位预留与初始状态写入必须在同一把服务锁内完成：
        # 不同用户并发首次进入时不会选到同一端口，状态文件也先占住端口。
        with self._lock:
            limit = max(1, int(config.get("max_containers") or DEFAULT_BROWSER_MAX_CONTAINERS))
            # 正在启动的用户既可能已有预写状态，也在 _starting 中；按用户 ID 去重后再计数。
            active_users = {
                str(item.get("user_id") or "")
                for item in self._all_states()
                if str(item.get("user_id") or "") not in {"", user_id}
            }
            active_users |= {uid for uid in self._starting if uid != user_id}
            if len(active_users) >= limit:
                raise ValidationError(
                    f"远程浏览器并发实例已达上限（{limit}），请稍后重试或等待空闲实例回收"
                )
            if is_remote and remote_config is not None:
                # 远程模式：直连远端发布端口，只从远端端口池分配一个端口；
                # 代理、探测与容器 SELKIES_ALLOWED_ORIGINS 共用同一个远端 target。
                port = self._available_remote_port_locked(remote_config)
                state["port"] = port
                state["remote_port"] = port
                state["remote_proxy_target"] = remote_config.proxy_target(port)
                publish_port = port
            else:
                port = self._available_port_locked()
                state["port"] = port
                publish_port = port
            state["publish_port"] = publish_port
            self._starting.add(user_id)
            self._write_state(user_id, state)
            self._mark_managed()
        container_id: str | None = None
        try:
            if is_remote and remote_config is not None:
                if remote_config is not None and self._remote_publish_port_busy(
                    runtime, publish_port
                ):
                    port = self._reallocate_remote_publish_port(
                        user_id, state, remote_config, runtime, busy_port=publish_port
                    )
                    publish_port = port
                remote_paths = self._prepare_remote_storage(
                    user_id,
                    remote_config,
                    runtime,
                    identity,
                    linux_user=linux_user,
                    download_dir=download_dir,
                    secret_password=password,
                )
                config_dir_value = remote_paths["profile_dir"]
                secret_path_value = remote_paths["secret_file"]
                policy_dir_value = remote_paths["policy_dir"]
                wm_rc_value = remote_paths["wm_rc_file"]
                ua_launch_value = remote_paths["ua_launch_file"]
                home_mount_source = remote_paths["home_mount_source"]
                self._safe_remove(container_name, runtime=runtime)
                runtime.ensure_network(network_name, labels=self._network_labels())
            else:
                self._prepare_profile_dir(config_dir, identity)
                self._write_secret_file(user_id, password, identity)
                # 同名遗留容器（例如状态文件丢失）先移除，避免 docker run 名称冲突。
                self._safe_remove(container_name)
                self._docker.ensure_network(network_name, labels=self._network_labels())
            # 把「启动容器 + 等待就绪」作为一个整体重试单元：GPU 参数下无论
            # run 抛错、容器启动后退出还是就绪超时，都清理后以纯 CPU 参数重试一次。
            attempt_plan = gpu_plan
            fallback_used = False
            while True:
                ticket = self._tickets.issue(
                    user_id=user_id,
                    user_name=user_name,
                    next_path=target_path,
                    cookie_secure=internal_base.strip().lower().startswith("https://"),
                )
                bootstrap_url = (
                    f"{internal_base}{BROWSER_BOOTSTRAP_PATH}?ticket={quote(ticket, safe='')}"
                )
                args = self._build_run_args(
                    container_name=container_name,
                    image=image,
                    port=port,
                    identity=identity,
                    config_dir=config_dir_value,
                    secret_file=secret_path_value,
                    policy_dir=policy_dir_value,
                    download_dir=download_dir,
                    network_name=network_name,
                    bootstrap_url=bootstrap_url,
                    user_id=user_id,
                    config=effective_config,
                    chrome_spki=chrome_spki,
                    insecure_origin=insecure_origin,
                    gpu_plan=attempt_plan,
                    resolution=resolution,
                    runtime_location="remote" if is_remote else "local",
                    home_mount_source=home_mount_source,
                    publish_port=publish_port,
                    target_port=port,
                    wm_rc_path=wm_rc_value,
                    ua_launch_path=ua_launch_value,
                    remote_proxy_host=(
                        remote_config.proxy_host
                        if is_remote and remote_config is not None
                        else None
                    ),
                )
                logger.info(
                    "远程浏览器容器开始启动 user=%s runtime=%s location=%s image=%s port=%s remote_port=%s config_dir=%s linux_user=%s network=%s download_dir=%s gpu_mode=%s gpu_effective=%s gpu_method=%s gpu_device=%s",
                    user_id,
                    runtime_kind,
                    "remote" if is_remote else "local",
                    image,
                    port,
                    state.get("remote_port") or "-",
                    config_dir_value,
                    linux_user,
                    network_name,
                    download_dir,
                    attempt_plan.get("requested_mode"),
                    attempt_plan.get("effective"),
                    attempt_plan.get("method") or "-",
                    attempt_plan.get("device") or "-",
                )
                try:
                    container_id = runtime.run_detached(args, timeout=120.0)
                except (BrowserContainerError, RemoteCommandError) as exc:
                    container_id = None
                    if not attempt_plan.get("hardware") or fallback_used:
                        self._tickets.revoke(ticket)
                        if isinstance(exc, RemoteCommandError):
                            raise BrowserContainerError(str(exc)) from exc
                        raise
                    failure = sanitize_browser_text(str(exc), max_chars=240)
                    fallback_reason = f"GPU 容器启动失败，已回退 CPU 编码：{failure}"
                    logger.warning(
                        "远程浏览器 GPU 容器启动失败，自动回退 CPU 编码重试 user=%s "
                        "gpu_effective=%s gpu_method=%s gpu_device=%s 原因=%s",
                        user_id,
                        attempt_plan.get("effective"),
                        attempt_plan.get("method"),
                        attempt_plan.get("device"),
                        failure,
                    )
                    # 失败尝试的引导票据立即作废，不留在内存注册表等待 TTL。
                    self._tickets.revoke(ticket)
                    self._discard_attempt_container(None, container_name, runtime=runtime)
                    attempt_plan = cpu_fallback_gpu_plan(attempt_plan, fallback_reason)
                    state.update(self._gpu_state_fields(attempt_plan, fallback=True))
                    fallback_used = True
                    with self._lock:
                        state["container_id"] = None
                        self._write_state(user_id, state)
                    continue
                state["container_id"] = container_id
                with self._lock:
                    self._write_state(user_id, state)
                if self._wait_until_ready(port, state):
                    break
                tail = runtime.logs(container_id, lines=30) if hasattr(runtime, "logs") else ""
                detail = f"，日志尾部：{tail}" if tail else ""
                if not attempt_plan.get("hardware") or fallback_used:
                    # 最终失败交给外层清理当前容器与状态；未消费票据同时作废。
                    self._tickets.revoke(ticket)
                    raise BackendUnavailable(
                        f"远程浏览器容器在 {BROWSER_STARTUP_TIMEOUT_SECONDS:.0f} 秒内未就绪{detail}"
                    )
                tail_for_reason = sanitize_browser_text(tail, max_chars=160) if tail else ""
                tail_note = f"（日志尾部：{tail_for_reason}）" if tail_for_reason else ""
                fallback_reason = f"GPU 容器启动后未就绪，已回退 CPU 编码{tail_note}"
                logger.warning(
                    "远程浏览器 GPU 容器未就绪，自动回退 CPU 编码重试 user=%s "
                    "gpu_effective=%s gpu_method=%s gpu_device=%s 日志尾部=%s",
                    user_id,
                    attempt_plan.get("effective"),
                    attempt_plan.get("method"),
                    attempt_plan.get("device"),
                    tail_for_reason or "-",
                )
                # 未就绪 GPU 尝试的引导票据立即作废，回退重试再签发新票据。
                self._tickets.revoke(ticket)
                self._discard_attempt_container(container_id, container_name, runtime=runtime)
                container_id = None
                attempt_plan = cpu_fallback_gpu_plan(attempt_plan, fallback_reason)
                state.update(self._gpu_state_fields(attempt_plan, fallback=True))
                fallback_used = True
                with self._lock:
                    state["container_id"] = None
                    self._write_state(user_id, state)
            state["status"] = "running"
            state["last_access_at"] = time.time()
            with self._lock:
                self._write_state(user_id, state)
                self._target_cache.pop(user_id, None)
            logger.info(
                "远程浏览器容器已就绪 user=%s container=%s port=%s location=%s 耗时=%.1fs",
                user_id,
                container_id,
                port,
                "remote" if is_remote else "local",
                time.monotonic() - total_started,
            )
            return state
        except (BackendUnavailable, ValidationError):
            self._cleanup_failed_start(user_id, container_id)
            raise
        except (BrowserContainerError, RemoteCommandError) as exc:
            self._cleanup_failed_start(user_id, container_id)
            logger.error("远程浏览器容器启动失败 user=%s 原因=%s", user_id, exc)
            raise BackendUnavailable(str(exc)) from exc
        except Exception as exc:
            self._cleanup_failed_start(user_id, container_id)
            message = sanitize_browser_text(str(exc), max_chars=300)
            logger.error("远程浏览器容器启动异常 user=%s 原因=%s", user_id, message, exc_info=True)
            raise BackendUnavailable(f"启动远程浏览器容器失败：{message}") from exc
        finally:
            with self._lock:
                self._starting.discard(user_id)

    def _cleanup_failed_start(self, user_id: str, container_id: str | None) -> None:
        state = self._read_state(user_id)
        if state and state.get("runtime_kind") == "remote":
            runtime = self._runtime_for_state(state)
            ref = container_id or self._container_name(user_id)
            if ref:
                try:
                    runtime.remove(ref)
                except Exception:
                    logger.warning(
                        "清理启动失败的远程浏览器容器失败 user=%s container=%s",
                        user_id,
                        ref,
                        exc_info=True,
                    )
            self._remove_remote_managed_files(runtime, state)
            with self._lock:
                self._target_cache.pop(user_id, None)
                self._remove_state(user_id)
            self._tickets.revoke_for_user(user_id)
            return
        if container_id:
            try:
                self._docker.remove(container_id)
            except Exception:
                logger.warning("清理启动失败的远程浏览器容器失败 user=%s container=%s", user_id, container_id, exc_info=True)
        else:
            self._safe_remove(self._container_name(user_id))
        with self._lock:
            self._target_cache.pop(user_id, None)
            self._remove_state(user_id)
        self._remove_secret_file(user_id)
        self._remove_download_policy(user_id)
        self._tickets.revoke_for_user(user_id)

    def _discard_attempt_container(
        self, container_id: str | None, container_name: str, *, runtime=None
    ) -> None:
        """清理本轮未就绪的启动尝试，确保重试前容器与名称已释放。"""
        runtime = runtime or self._docker
        if container_id:
            try:
                runtime.remove(container_id)
            except Exception:
                logger.warning(
                    "清理未就绪远程浏览器容器失败 container=%s",
                    container_id,
                    exc_info=True,
                )
        self._safe_remove(container_name, runtime=runtime)

    def _build_run_args(
        self,
        *,
        container_name: str,
        image: str,
        port: int,
        identity,
        config_dir: Path | str,
        secret_file: Path | str,
        policy_dir: Path | str | None,
        download_dir: Path,
        network_name: str,
        bootstrap_url: str,
        user_id: str,
        config: dict[str, Any],
        chrome_spki: str | None = None,
        insecure_origin: str | None = None,
        gpu_plan: dict[str, Any] | None = None,
        resolution: str = DEFAULT_BROWSER_RESOLUTION,
        runtime_location: str = "local",
        home_mount_source: str | Path | None = None,
        publish_port: int | None = None,
        target_port: int | None = None,
        wm_rc_path: str | Path | None = None,
        ua_launch_path: str | Path | None = None,
        remote_proxy_host: str | None = None,
    ) -> list[str]:
        is_remote = runtime_location == "remote"
        memory_mb = int(config.get("memory_mb") or DEFAULT_BROWSER_MEMORY_MB)
        cpus = int(config.get("cpus") or DEFAULT_BROWSER_CPUS)
        root_label = self._root_label()
        gpu_run_args = [] if is_remote else (list(gpu_plan.get("run_args") or []) if gpu_plan else [])
        gpu_env = [] if is_remote else [
            (str(name), str(value))
            for name, value in (gpu_plan.get("env") or [])
        ] if gpu_plan else []
        # LinuxServer Chromium 的 autostart 以未加引号的 ``wrapped-chromium ${CHROME_CLI}``
        # 展开多个参数，且 wrapper 自带 ``--user-data-dir``；以 ``--app=<URL>`` 打开
        # 无地址栏/标签栏的 chromeless 应用窗口。
        chrome_cli = " ".join(
            chromium_launch_args(
                bootstrap_url, chrome_spki=chrome_spki, insecure_origin=insecure_origin
            )
        )
        resolved_wm_rc = wm_rc_path if wm_rc_path is not None else self._write_wm_rc_file()
        resolved_ua_launch = (
            ua_launch_path if ua_launch_path is not None else self._write_ua_launch_file()
        )
        home_source = home_mount_source if home_mount_source is not None else identity.home
        resolved_publish_port = port if publish_port is None else publish_port
        resolved_target_port = port if target_port is None else target_port
        args = [
            "--name", container_name,
            "--label", "com.agent-bridge.managed=true",
            "--label", "com.agent-bridge.browser=true",
            "--label", f"com.agent-bridge.browser.user={_user_path_key(user_id)}",
            "--label", f"com.agent-bridge.browser.root={root_label}",
            "--hostname", "agent-bridge-browser",
            "--shm-size", "1gb",
            "--memory", f"{memory_mb}m",
            "--cpus", str(cpus),
            "--pids-limit", str(BROWSER_PIDS_LIMIT),
            "--security-opt", "no-new-privileges",
        ]
        if not is_remote:
            # 远端模式必须显式配置远端可达的 internal base URL，不回落 host.docker.internal。
            args.extend(["--add-host", "host.docker.internal:host-gateway"])
        args.extend([
            "--network", network_name,
            # 本地模式只发布到回环；远端模式发布到远端宿主机 0.0.0.0，
            # 由 Agent Bridge 代理与探测经内网直连（仍受随机 Basic Auth 与
            # SELKIES_ALLOWED_ORIGINS 保护，防火墙仅放行 Agent Bridge 主机）。
            "-p",
            f"{'0.0.0.0' if is_remote else '127.0.0.1'}:{resolved_publish_port}:3000",
            *gpu_run_args,
            "--mount", f"type=bind,src={home_source},dst={identity.home}",
            "--mount", f"type=bind,src={config_dir},dst=/config",
            "--mount", f"type=bind,src={secret_file},dst={SELKIES_AUTH_PASSWORD_FILE},readonly",
            # Chromium managed policy（DownloadDirectory）按业务用户生成并只读挂载。
            "--mount", f"type=bind,src={policy_dir},dst={BROWSER_CHROMIUM_POLICY_MOUNT_DIR},readonly",
            # 窗口管理器的 rc.xml 由服务持有，只读挂载到镜像读取的系统 XDG 配置路径。
            *[
                token
                for target in BROWSER_WM_RC_MOUNTS
                for token in ("--mount", f"type=bind,src={resolved_wm_rc},dst={target},readonly")
            ],
            # 隔离客户端 UA：一行脚本挂入 /etc/chromium.d，由镜像 /usr/bin/chromium
            # 在解析参数前 source，使容器内 Chromium 带 AgentBridgeClient/1.0 标识。
            "--mount",
            f"type=bind,src={resolved_ua_launch},dst={BROWSER_CHROMIUM_D_UA_FILE},readonly",
            "--env", f"PUID={identity.uid}",
            "--env", f"PGID={identity.gid}",
            "--env", f"LANG={BROWSER_LOCALE}",
            "--env", f"LC_ALL={BROWSER_LOCALE}",
            "--env", f"LANGUAGE={BROWSER_LANGUAGE}",
            "--env", "TITLE=Agent Bridge",
            "--env", "HARDEN_DESKTOP=true",
            "--env", "START_DOCKER=false",
            # LinuxServer 入口把 NO_DECOR 转为 SELKIES_WM_DECORATIONS=false，
            # 去掉窗口管理器标题栏与边框，配合 Chromium `--app=` 实现 chromeless。
            "--env", "NO_DECOR=true",
            "--env", "SELKIES_MODE=websockets",
            # Selkies 内建窗口管理器 + 桌面壳提供顶部目标切换任务栏；关闭会话模式切换，
            # 隐藏窗口装饰按钮并禁止窗口管理器菜单，键位由挂载的 rc.xml 提供。
            "--env", "SELKIES_WM=true",
            "--env", "SELKIES_DESKTOP=true",
            "--env", "SELKIES_SESSION_SWITCH=false|locked",
            "--env", "SELKIES_WM_BUTTONS=none",
            "--env", "SELKIES_WM_MENUS=false",
            "--env", "SELKIES_WM_KEYBINDS=true",
            *[
                token
                for name, value in BROWSER_DESKTOP_ENV
                for token in ("--env", f"{name}={value}")
            ],
            "--env", "SELKIES_ENABLE_BASIC_AUTH=true",
            "--env", f"CUSTOM_USER={SELKIES_AUTH_USER}",
            "--env", f"SELKIES_BASIC_AUTH_PASSWORD_FILE={SELKIES_AUTH_PASSWORD_FILE}",
            # 远端模式代理直连 http://<远端可达主机>:<远端端口>，Origin 必须与该
            # target origin 一致；本地模式仍使用回环目标。
            "--env",
            (
                f"SELKIES_ALLOWED_ORIGINS=http://{remote_proxy_host}:{resolved_publish_port}"
                if is_remote and remote_proxy_host
                else f"SELKIES_ALLOWED_ORIGINS=http://127.0.0.1:{resolved_target_port}"
            ),
            # 镜像在 HARDEN_DESKTOP=true 下默认关闭 Selkies 文件传输与文件侧栏；
            # 仅显式恢复上传/下载和文件侧栏，不打开应用侧栏、终端或 sudo。
            "--env", "SELKIES_FILE_TRANSFERS=upload,download",
            "--env", "SELKIES_UI_SIDEBAR_SHOW_FILES=true",
            # Selkies 侧栏文件浏览器与上传/下载接口使用同一下载目录（容器内绝对路径）。
            "--env", f"{BROWSER_FILE_MANAGER_ENV}={download_dir}",
            "--env", f"SUBFOLDER={BROWSER_PROXY_PREFIX}",
            "--env", f"CHROME_CLI={chrome_cli}",
            *[
                token
                for name, value in BROWSER_STREAM_ENV
                for token in ("--env", f"{name}={value}")
            ],
            *[
                token
                for name, value in browser_resolution_env(resolution)
                for token in ("--env", f"{name}={value}")
            ],
            *[
                token
                for name, value in gpu_env
                for token in ("--env", f"{name}={value}")
            ],
            image,
        ])
        return args

    def _wait_until_ready(self, port: int, state: dict[str, Any]) -> bool:
        deadline = time.monotonic() + BROWSER_STARTUP_TIMEOUT_SECONDS
        checks = 0
        while time.monotonic() < deadline:
            if self._probe(port, state):
                return True
            # 探测失败时周期性确认容器仍在运行，避免容器已退出却等满超时。
            if checks and checks % 6 == 0 and not self._container_alive(state):
                return False
            checks += 1
            time.sleep(0.5)
        return False

    def _probe_selkies_http(self, port: int, state: dict[str, Any] | None = None) -> bool:
        if port <= 0:
            return False
        base = ""
        if state is not None:
            base = self._state_proxy_target(state)
            if not base and state.get("runtime_kind") == "remote":
                return False
        if not base:
            base = f"http://127.0.0.1:{int(port)}"
        headers: dict[str, str] = {}
        password = str((state or {}).get("selkies_password") or "")
        if password:
            headers["Authorization"] = _basic_auth_header(password)
        try:
            response = httpx.get(
                f"{base.rstrip('/')}{BROWSER_PROXY_PREFIX}/",
                timeout=2.0,
                follow_redirects=False,
                headers=headers or None,
            )
        except Exception:
            return False
        return 200 <= response.status_code < 400

    def _probe(self, port: int, state: dict[str, Any] | None = None) -> bool:
        try:
            return bool(self._probe_http(port, state))
        except TypeError:
            # 兼容只接收端口参数的旧测试替身。
            try:
                return bool(self._probe_http(port))
            except Exception:
                return False
        except Exception:
            return False

    def _container_alive(self, state: dict[str, Any]) -> bool:
        ref = str(state.get("container_id") or state.get("container_name") or "")
        if not ref:
            return False
        runtime = self._runtime_for_state(state)
        try:
            return bool(runtime.inspect_running(ref))
        except Exception:
            return False

    def _stop_user_container(
        self, user_id: str, *, strict: bool
    ) -> bool:
        """停删当前用户的容器；容器 CLI / SSH I/O 在全局锁外执行。

        本地模式保持先移除状态再删除容器；远程模式在无法确认远端删除成功时
        保留状态文件（例如远端暂时不可达），避免误删状态或失去冷却保护。
        """
        with self._user_lock(user_id):
            with self._lock:
                state = self._read_state(user_id)
                if not state:
                    self._target_cache.pop(user_id, None)
                    self._remove_secret_file(user_id)
                    self._remove_download_policy(user_id)
                    return False
                ref = str(state.get("container_id") or state.get("container_name") or "")
                self._target_cache.pop(user_id, None)
                if state.get("runtime_kind") != "remote":
                    self._remove_state(user_id)
            if state.get("runtime_kind") == "remote":
                runtime = self._runtime_for_state(state)
                removed = True
                if ref:
                    try:
                        removed = bool(runtime.remove(ref))
                    except Exception as exc:
                        removed = False
                        logger.warning(
                            "远程浏览器容器停止失败 user=%s container=%s 原因=%s",
                            user_id,
                            ref,
                            sanitize_browser_text(str(exc), max_chars=200),
                        )
                if removed:
                    self._remove_remote_managed_files(runtime, state)
                    with self._lock:
                        self._remove_state(user_id)
                    if state.get("container_id"):
                        logger.info(
                            "远程浏览器容器已停止 user=%s container=%s location=remote",
                            user_id,
                            state.get("container_id"),
                        )
                else:
                    with self._lock:
                        # 状态已剔除旧版 tunnel_pid 等字段；写回以完成兼容清理。
                        self._write_state(user_id, state)
                    if strict:
                        raise BackendUnavailable(
                            "无法停止远程运行时中的远程浏览器容器（远端不可达或删除失败），请稍后重试"
                        )
                    logger.warning(
                        "远程浏览器容器未能确认停止，保留本地状态 user=%s container=%s",
                        user_id,
                        ref,
                    )
                return removed
            self._remove_secret_file(user_id)
            self._remove_download_policy(user_id)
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
                if not removed and strict and self._container_alive(state):
                    raise BackendUnavailable("无法停止已有远程浏览器容器，请稍后重试")
            if removed and state.get("container_id"):
                logger.info("远程浏览器容器已停止 user=%s container=%s", user_id, state.get("container_id"))
            return removed

    def _safe_remove(self, ref: str, *, runtime=None) -> None:
        runtime = runtime or self._docker
        try:
            runtime.remove(ref)
        except Exception:
            logger.debug("预清理远程浏览器同名容器失败 ref=%s", ref)

    # -- 状态文件与路径 --

    def _state_dir(self) -> Path:
        return self.paths.run_dir / BROWSER_STATE_DIR_NAME

    def _state_path(self, user_id: str) -> Path:
        return self._state_dir() / f"{_user_path_key(user_id)}.json"

    def _secret_path(self, user_id: str) -> Path:
        return self._state_dir() / f".{_user_path_key(user_id)}.selkies-password"

    def _policy_root_dir(self) -> Path:
        return self._state_dir() / BROWSER_POLICY_STATE_SUBDIR

    def _policy_dir(self, user_id: str) -> Path:
        return self._policy_root_dir() / _user_path_key(user_id)

    def _prepare_browser_storage(
        self, user_id: str, *, download_dir: Path, identity
    ) -> Path:
        """创建并校验业务用户下载目录，同时写入该用户的 Chromium 下载策略目录。"""
        try:
            prepare_browser_download_dir(
                identity.home,
                user_id,
                uid=identity.uid,
                gid=identity.gid,
            )
            return self._write_download_policy(
                user_id, download_dir=download_dir, identity=identity
            )
        except ValidationError:
            logger.warning(
                "远程浏览器下载目录校验失败 user=%s linux_home=%s path=%s",
                user_id,
                identity.home,
                download_dir,
            )
            raise
        except OSError as exc:
            logger.warning(
                "远程浏览器下载策略准备失败 user=%s path=%s 原因=%s",
                user_id,
                download_dir,
                sanitize_browser_text(str(exc), max_chars=200),
            )
            raise BackendUnavailable(
                f"准备远程浏览器下载目录失败：{sanitize_browser_text(str(exc), max_chars=200)}"
            ) from exc

    def _write_download_policy(
        self, user_id: str, *, download_dir: Path, identity
    ) -> Path:
        root = self._policy_root_dir()
        root.mkdir(parents=True, exist_ok=True)
        try:
            root.chmod(0o700)
            root_info = os.lstat(root)
        except OSError as exc:
            raise ValidationError(f"远程浏览器下载策略目录不可用：{root}（{exc}）") from exc
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise ValidationError(f"远程浏览器下载策略目录不合法：{root}")
        policy_dir = root / _user_path_key(user_id)
        try:
            info = os.lstat(policy_dir)
        except FileNotFoundError:
            try:
                os.mkdir(policy_dir, 0o700)
            except FileExistsError:
                pass
            try:
                info = os.lstat(policy_dir)
            except OSError as exc:
                raise ValidationError(f"创建远程浏览器下载策略目录失败：{policy_dir}（{exc}）") from exc
        except OSError as exc:
            raise ValidationError(f"读取远程浏览器下载策略目录失败：{policy_dir}（{exc}）") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValidationError(f"远程浏览器下载策略目录不合法：{policy_dir}")
        if os.geteuid() == 0:
            os.chown(policy_dir, identity.uid, identity.gid)
            os.chmod(policy_dir, 0o700)
        else:
            if info.st_uid != identity.uid or info.st_gid != identity.gid:
                raise ValidationError(
                    f"远程浏览器下载策略目录归属不一致：{policy_dir}（uid={info.st_uid} gid={info.st_gid}）"
                )
        payload = json.dumps(
            browser_download_policy(download_dir), ensure_ascii=False, sort_keys=True
        )
        target = policy_dir / BROWSER_DOWNLOAD_POLICY_FILENAME
        fd, temp_name = tempfile.mkstemp(
            prefix=".download-policy-", suffix=".tmp", dir=str(policy_dir)
        )
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            if os.geteuid() == 0:
                os.chown(temp_path, identity.uid, identity.gid)
            os.replace(temp_path, target)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return policy_dir

    def _remove_download_policy(self, user_id: str) -> None:
        directory = self._policy_dir(user_id)
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.debug("读取远程浏览器下载策略目录失败 user=%s 原因=%s", user_id, exc)
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            logger.warning("远程浏览器下载策略目录不合法，跳过清理 user=%s path=%s", user_id, directory)
            return
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            logger.debug("清理远程浏览器下载策略目录失败 user=%s 原因=%s", user_id, exc)

    def _remove_policy_leftovers(self) -> None:
        root = self._policy_root_dir()
        try:
            info = os.lstat(root)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.debug("读取远程浏览器下载策略根目录失败 path=%s 原因=%s", root, exc)
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            logger.warning("远程浏览器下载策略根目录不合法，跳过清理 path=%s", root)
            return
        for child in root.iterdir():
            try:
                child_info = os.lstat(child)
                if stat.S_ISLNK(child_info.st_mode):
                    child.unlink(missing_ok=True)
                elif stat.S_ISDIR(child_info.st_mode):
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                logger.debug("清理远程浏览器下载策略残留失败 path=%s", child)
        try:
            root.rmdir()
        except OSError:
            pass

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
        return self.paths.data_dir / BROWSER_PROFILE_DIR_NAME / _user_path_key(user_id)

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

    def _wm_rc_path(self) -> Path:
        return self._state_dir() / BROWSER_WM_RC_FILENAME

    def _write_wm_rc_file(self) -> Path:
        """以原子方式写入当前受管窗口管理器 rc.xml。

        文件位于 root 控制的状态目录（目录 0700），但容器内 Selkies 进程以映射 Linux 用户
        身份读取挂载文件，因此文件本身必须 0644 可读；内容不含密钥。
        """
        path = self._wm_rc_path()
        directory = path.parent
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        payload = browser_wm_rc_xml().encode("utf-8")
        try:
            if path.read_bytes() == payload:
                path.chmod(0o644)
                return path
        except OSError:
            pass
        fd, temp_name = tempfile.mkstemp(prefix=".wm-rc-", suffix=".tmp", dir=str(directory))
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(temp_path, path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return path

    def _ua_launch_path(self) -> Path:
        return self._state_dir() / BROWSER_UA_LAUNCH_FILENAME

    def _write_ua_launch_file(self) -> Path:
        """原子写入容器 Chromium UA 启动脚本（0644，供映射 Linux 用户读取）。"""
        path = self._ua_launch_path()
        directory = path.parent
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        payload = browser_ua_launch_script().encode("utf-8")
        try:
            if path.read_bytes() == payload:
                path.chmod(0o644)
                return path
        except OSError:
            pass
        fd, temp_name = tempfile.mkstemp(prefix=".ua-launch-", suffix=".tmp", dir=str(directory))
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(temp_path, path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return path

    def _write_secret_file(self, user_id: str, password: str, identity) -> Path:
        path = self._secret_path(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        fd, temp_name = tempfile.mkstemp(prefix=".secret-", suffix=".tmp", dir=str(path.parent))
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(password)
            if os.geteuid() == 0:
                os.chown(temp_path, identity.uid, identity.gid)
            os.replace(temp_path, path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return path

    def _remove_secret_file(self, user_id: str) -> None:
        try:
            self._secret_path(user_id).unlink(missing_ok=True)
        except OSError:
            logger.debug("清理远程浏览器密钥文件失败 user=%s", user_id)

    def _read_state(self, user_id: str) -> dict[str, Any] | None:
        path = self._state_path(user_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("远程浏览器状态文件损坏，已忽略 path=%s", path)
            return None
        if isinstance(payload, dict):
            return self._drop_legacy_state_fields(payload)
        return None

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
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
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
                states.append(self._drop_legacy_state_fields(payload))
        return states

    def _available_port_locked(
        self,
        *,
        base: int = BROWSER_PORT_BASE,
        size: int = BROWSER_PORT_POOL_SIZE,
    ) -> int:
        occupied = {
            int(state.get("port") or 0)
            for state in self._all_states()
            if int(state.get("port") or 0) > 0
        }
        for candidate in range(base, base + size):
            if candidate in occupied or self._port_in_use(candidate):
                continue
            return candidate
        raise ValidationError(
            f"远程浏览器本地端口池已耗尽（{base}-{base + size - 1}）"
        )

    def _remote_port_conflict_active(self, ssh_target: str, port: int) -> bool:
        key = (str(ssh_target), int(port))
        marked = self._remote_port_conflicts.get(key)
        if marked is None:
            return False
        if time.monotonic() - marked >= self._remote_port_conflict_seconds:
            self._remote_port_conflicts.pop(key, None)
            return False
        return True

    def _mark_remote_port_conflict(self, ssh_target: str, port: int) -> None:
        self._remote_port_conflicts[(str(ssh_target), int(port))] = time.monotonic()

    def _remote_publish_port_busy(self, runtime, port: int) -> bool:
        """远端宿主机端口是否已被监听；探测不可用时按空闲处理。"""
        probe = getattr(runtime, "port_in_use", None)
        if not callable(probe):
            return False
        try:
            return bool(probe(int(port)))
        except Exception as exc:
            logger.debug("探测远端浏览器端口失败 port=%s 原因=%s", port, exc)
            return False

    def _reallocate_remote_publish_port(
        self,
        user_id: str,
        state: dict[str, Any],
        remote_config: RemoteBrowserConfig,
        runtime,
        *,
        busy_port: int,
    ) -> int:
        """远端端口在宿主机已被占用时改选下一个空闲端口并更新预写状态。"""
        pool_size = remote_config.port_pool_end - remote_config.port_pool_start + 1
        self._mark_remote_port_conflict(remote_config.ssh_target, busy_port)
        for _ in range(max(1, pool_size)):
            with self._lock:
                candidate = self._available_remote_port_locked(remote_config)
                state["port"] = candidate
                state["remote_port"] = candidate
                state["remote_proxy_target"] = remote_config.proxy_target(candidate)
                state["publish_port"] = candidate
                self._write_state(user_id, state)
            if not self._remote_publish_port_busy(runtime, candidate):
                logger.info(
                    "远端浏览器改用可用端口 user=%s host=%s busy_port=%s new_port=%s",
                    user_id,
                    remote_config.proxy_host,
                    busy_port,
                    candidate,
                )
                return candidate
            self._mark_remote_port_conflict(remote_config.ssh_target, candidate)
        raise BackendUnavailable(
            "远端浏览器端口池中没有可用端口，请检查远端主机端口占用或扩大远端端口池"
        )

    def _available_remote_port_locked(self, remote_config: RemoteBrowserConfig) -> int:
        occupied = set()
        for state in self._all_states():
            if state.get("runtime_kind") != "remote":
                continue
            port = self._state_service_port(state)
            if port > 0:
                occupied.add(port)
        for candidate in range(remote_config.port_pool_start, remote_config.port_pool_end + 1):
            if candidate in occupied:
                continue
            if self._remote_port_conflict_active(remote_config.ssh_target, candidate):
                continue
            return candidate
        raise ValidationError(
            "远端浏览器端口池已耗尽（"
            f"{remote_config.port_pool_start}-{remote_config.port_pool_end}）"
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
        return f"{server.scheme}://{host}:{server.port}"

    def _container_name(self, user_id: str) -> str:
        digest = hashlib.sha256(f"{self.paths.root}:{user_id}".encode("utf-8")).hexdigest()[:12]
        return f"{BROWSER_CONTAINER_PREFIX}-{digest}"

    def _network_name(self) -> str:
        return f"{BROWSER_NETWORK_PREFIX}-{self._root_label()}"

    def _network_labels(self) -> dict[str, str]:
        return {
            "com.agent-bridge.managed": "true",
            "com.agent-bridge.browser": "true",
            "com.agent-bridge.browser.root": self._root_label(),
        }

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
            "runtime_location": str(state.get("runtime_kind") or "local"),
        }

    def _user_lock(self, user_id: str) -> threading.RLock:
        with self._user_locks_guard:
            lock = self._user_locks.get(user_id)
            if lock is None:
                lock = threading.RLock()
                self._user_locks[user_id] = lock
            return lock

    @staticmethod
    def _require_user_id(user_id: str) -> str:
        return _normalize_browser_user_id(user_id)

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
        """回收超过空闲阈值或开关关闭后的容器；返回被停止的业务用户列表。"""
        config = self._config()
        enabled = bool(config.get("enabled", True))
        timeout_minutes = int(config.get("idle_timeout_minutes") or 0)
        if enabled and timeout_minutes <= 0:
            return []
        cutoff = time.time() - timeout_minutes * 60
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
                    last_access = float(
                        current.get("last_access_at") or current.get("started_at") or 0.0
                    )
                if not enabled:
                    reason = "远程浏览器已关闭"
                elif last_access >= cutoff:
                    continue
                else:
                    reason = (
                        f"idle_minutes={max(0.0, time.time() - last_access) / 60.0:.1f} "
                        f"threshold={timeout_minutes}"
                    )
                # 容器存活检查与 docker rm 都在全局锁外、用户锁内执行。
                if enabled and not self._container_alive(current):
                    logger.info(
                        "远程浏览器容器已不存在，清理状态 user=%s container=%s",
                        user_id,
                        current.get("container_id"),
                    )
                else:
                    logger.info(
                        "远程浏览器回收 user=%s container=%s 原因=%s",
                        user_id,
                        current.get("container_id"),
                        reason,
                    )
                if self._stop_user_container(user_id, strict=False):
                    stopped.append(user_id)
                self._tickets.revoke_for_user(user_id)
        return stopped

    def _remove_refs_parallel(self, refs: list[str]) -> int:
        unique = list(dict.fromkeys(ref for ref in refs if ref))
        if not unique:
            return 0
        workers = min(16, len(unique))
        removed = 0
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="browser-stop") as pool:
            for ok in pool.map(self._safe_remove_returning, unique):
                if ok:
                    removed += 1
        return removed

    def _remove_secret_leftovers(self) -> None:
        directory = self._state_dir()
        if not directory.exists():
            return
        for path in directory.glob(".*.selkies-password"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("清理远程浏览器遗留密钥文件失败 path=%s", path)

    def _cleanup_managed_states(self, states: list[dict[str, Any]], *, action: str) -> tuple[int, int]:
        """回收遗留状态：本地按原逻辑清理，远端保留不可达用户的状态。"""
        local_refs: list[str] = []
        remote_runtimes: dict[tuple, Any] = {}
        cleaned = 0
        stopped_remote = 0
        with self._lock:
            self._target_cache.clear()
        for state in states:
            user_id = str(state.get("user_id") or "")
            ref = str(state.get("container_id") or state.get("container_name") or "")
            if state.get("runtime_kind") == "remote":
                runtime = self._runtime_for_state(state)
                remote_runtimes[tuple(RemoteBrowserConfig.from_state(
                    state, known_hosts_path=self._known_hosts_path()
                ).fingerprint())] = runtime
                removed = True
                if ref:
                    try:
                        removed = bool(runtime.remove(ref))
                    except Exception as exc:
                        removed = False
                        logger.warning(
                            "远端浏览器容器清理失败（保留状态） user=%s container=%s 原因=%s",
                            user_id,
                            ref,
                            sanitize_browser_text(str(exc), max_chars=200),
                        )
                if removed:
                    self._remove_remote_managed_files(runtime, state)
                    with self._lock:
                        if user_id:
                            self._remove_state(user_id)
                    cleaned += 1
                    stopped_remote += 1
                else:
                    with self._lock:
                        if user_id:
                            # 状态已剔除旧版 tunnel_pid 等字段；写回以完成兼容清理。
                            self._write_state(user_id, state)
                    logger.warning(
                        "远端容器清理未确认，保留状态待下次处理 user=%s container=%s",
                        user_id,
                        ref,
                    )
                continue
            if ref:
                local_refs.append(ref)
            if user_id:
                with self._lock:
                    self._remove_state(user_id)
                self._remove_secret_file(user_id)
                self._remove_download_policy(user_id)
                cleaned += 1
        self._remove_secret_leftovers()
        self._remove_policy_leftovers()
        stopped = stopped_remote + self._remove_refs_parallel(local_refs)
        if self._state_dir().joinpath(".managed").exists():
            # 兜底清理带本数据根标签的孤儿容器（状态文件可能已丢失）。
            try:
                extra = self._docker.list_ids(
                    {"com.agent-bridge.browser.root": self._root_label()}
                )
            except Exception:
                extra = []
                logger.warning("远程浏览器%s遗留容器按标签清理失败", action, exc_info=True)
            stopped += self._remove_refs_parallel(extra)
            for runtime in remote_runtimes.values():
                try:
                    extra_remote = runtime.list_ids(
                        {"com.agent-bridge.browser.root": self._root_label()}
                    )
                except Exception:
                    extra_remote = []
                    logger.warning("远端浏览器%s遗留容器按标签清理失败", action, exc_info=True)
                for ref in extra_remote:
                    try:
                        if runtime.remove(ref):
                            stopped += 1
                    except Exception:
                        logger.warning(
                            "远端浏览器%s按标签清理容器失败 ref=%s", action, ref, exc_info=True
                        )
        return stopped, cleaned

    def recover(self) -> dict[str, int]:
        """服务启动期清理上一进程遗留的受管浏览器容器与状态。

        只有该数据根目录曾经启动过远程浏览器（存在状态文件或托管标记）时才访问
        容器 CLI，避免未使用该功能的部署和单元测试启动期反复调用容器 CLI。
        """
        state_dir = self._state_dir()
        marker = state_dir / ".managed"
        states = self._all_states()
        if not states and not marker.exists():
            return {"stopped": 0, "cleaned": 0}
        stopped, cleaned = self._cleanup_managed_states(states, action="遗留清理")
        self._tickets.revoke_all()
        if stopped or cleaned:
            logger.info(
                "远程浏览器遗留清理完成 stopped=%d cleaned=%d",
                stopped,
                cleaned,
            )
        return {"stopped": stopped, "cleaned": cleaned}

    def _safe_remove_returning(self, ref: str) -> bool:
        try:
            return bool(self._docker.remove(ref))
        except Exception:
            return False

    def stop_all(self) -> dict[str, int]:
        """服务停止期并行回收全部受管容器与状态；浏览器 /config 持久目录保留。"""
        states = self._all_states()
        stopped, _cleaned = self._cleanup_managed_states(states, action="关闭时")
        self._tickets.revoke_all()
        logger.info("远程浏览器全部回收完成 stopped=%d", stopped)
        return {"stopped": stopped}

    def list_runtimes(self, actor: str) -> list[dict[str, Any]]:
        """管理端视图：包含容器 ID、端口等内部细节，但不返回 Selkies 密钥。"""
        from agent_bridge.core.domain import require_admin_user

        require_admin_user(actor, self.admins)
        states = self._all_states()
        result: list[dict[str, Any]] = []
        for state in states:
            started_at = float(state.get("started_at") or 0.0)
            last_access_at = float(state.get("last_access_at") or started_at)
            alive = self._container_alive(state)
            public_state = {
                key: value
                for key, value in state.items()
                if key not in {"selkies_password", "remote_key_path"}
            }
            public_state.update({
                "status": "running" if alive else "stopped",
                "started_at": utc_iso_from_epoch(started_at),
                "last_access_at": utc_iso_from_epoch(last_access_at),
                "idle_minutes": round(max(0.0, time.time() - last_access_at) / 60.0, 1),
                "selkies_auth_enabled": bool(state.get("selkies_password")),
            })
            result.append(public_state)
        return result


def utc_iso_from_epoch(epoch: float | None) -> str | None:
    if not epoch:
        return None
    from datetime import UTC, datetime

    return utc_iso(datetime.fromtimestamp(float(epoch), tz=UTC))
