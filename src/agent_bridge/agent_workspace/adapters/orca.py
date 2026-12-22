"""Orca 工作台 adapter（桌面 AppImage 的 ``serve`` / Web 模式）。

Orca 本身是 Electron 桌面 IDE，但它的 AppImage / 安装包里同时打包了静态
Web 客户端（``out/renderer`` 里的 ``web-index.html`` 与 ``assets/``），
``orca-ide serve``（或 ``<AppImage> serve``）会在回环端口上同时提供：

- 静态 Web 客户端：``GET /`` → ``web-index.html``，``GET /assets/...``；
- 同一端口上的 WebSocket RPC：浏览器端用 E2EE + 设备 token 完成鉴权；
- 启动就绪 JSON（``--json``）中的配对入口：``pairing.url`` 与
  ``pairing.webClientUrl``。

集成要点（均来自 Orca 的公开启动契约，不 fork、不打补丁）：

- **启动**：``orca-ide serve --port <p> --bind 127.0.0.1 --json``，命令模板可配置；
  模板也可直接指向 AppImage 路径（AppRun 会拦截 ``serve`` 并转交内置 CLI）。
- **数据隔离**：``ORCA_USER_DATA_PATH`` / ``ORCA_USER_DATA`` 指向每个 runtime
  独立的 0700 配置目录；个人范围按业务用户、共享范围按 Linux 用户隔离。
- **生命周期**：复用通用 WorkspaceRuntimeService 的动态端口、就绪探测、
  空闲回收、进程树 + 环境标记回收；独立进程标记
  ``AGENT_BRIDGE_ORCA_RUNTIME``，不与 DSH/Pi/DSHBots 互杀。
- **Web 代理**：Orca Web 客户端要求浏览器持有配对设备 token 并自行完成
  WebSocket 握手，不能靠代理注入 Cookie。adapter 在根导航时返回一个引导页，
  由浏览器把配对入口里的 ``endpoint`` 改写为站内代理的 WebSocket 地址
  （``ws(s)://<bridge>/<prefix>/ws``）后再跳转到 ``web-index.html#pairing=...``；
  token 不经过 API 响应，也不进入上游日志之外的持久化状态（仅 0600 状态文件）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

from agent_bridge.agent_workspace import process_tree
from agent_bridge.agent_workspace.adapter import WorkspaceLaunchPlan
from agent_bridge.agent_workspace.capability import WorkspaceSelection
from agent_bridge.agent_workspace.launcher import LinuxIdentity, ensure_user_config_dir
from agent_bridge.agent_workspace.orca_versions import normalize_orca_command
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

ORCA_HOST = "127.0.0.1"
ORCA_PORT_BASE = 48900
ORCA_MAX_INSTANCES = 50
ORCA_STARTUP_TIMEOUT_SECONDS = 120.0
ORCA_STOP_GRACE_SECONDS = 10.0

ORCA_PERSONAL_PROXY_PREFIX = "/agent-workspace-orca"
ORCA_SHARED_PROXY_PREFIX = "/agent-workspace-orca-shared"

ORCA_READY_TYPE = "orca_server_ready"
_WEB_CLIENT_URL_RE = re.compile(r"^Web client URL:\s*(\S+)\s*$", re.MULTILINE)
_PAIRING_URL_RE = re.compile(r"^Pairing URL:\s*(\S+)\s*$", re.MULTILINE)
# 读取日志尾部即可；配对 JSON 在启动就绪后打印一次。
_READINESS_LOG_TAIL_BYTES = 2 * 1024 * 1024


def capture_orca_readiness(log_path: Path) -> dict[str, str] | None:
    """从 Orca 运行日志解析配对入口。

    优先解析 ``--json`` 输出的一行 ``{"type":"orca_server_ready", ...}``；
    管理员自定义命令未带 ``--json`` 时回退解析人类可读的
    ``Web client URL: ...`` / ``Pairing URL: ...`` 行。取日志中最后一条有效
    入口（重复启动/轮换时以最新为准）。
    """
    if not log_path or not log_path.exists():
        return None
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _READINESS_LOG_TAIL_BYTES))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    captured: dict[str, str] | None = None
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("type") != ORCA_READY_TYPE:
            continue
        pairing = payload.get("pairing")
        if not isinstance(pairing, dict) or not pairing.get("available"):
            continue
        pairing_url = str(pairing.get("url") or "").strip()
        if not pairing_url:
            continue
        captured = {
            "pairing_url": pairing_url,
            "web_client_url": str(pairing.get("webClientUrl") or "").strip(),
            "endpoint": str(pairing.get("endpoint") or "").strip(),
        }
        break
    if captured is not None:
        return captured
    web_urls = _WEB_CLIENT_URL_RE.findall(text)
    pairing_urls = _PAIRING_URL_RE.findall(text)
    if not pairing_urls:
        return None
    return {
        "pairing_url": pairing_urls[-1].strip(),
        "web_client_url": web_urls[-1].strip() if web_urls else "",
        "endpoint": "",
    }


_BOOTSTRAP_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Orca</title>
    <style>
      html, body { height: 100%; margin: 0; background: #0b0d12; color: #e5e7eb;
        font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
      body { display: flex; align-items: center; justify-content: center; }
    </style>
  </head>
  <body>
    <p>正在连接 Orca 工作台…</p>
    <script>
      (function () {
        var prefix = __PREFIX_JSON__;
        var pairingUrl = __PAIRING_URL_JSON__;
        function decodeBase64Url(value) {
          var normalized = value.replace(/-/g, "+").replace(/_/g, "/");
          while (normalized.length % 4) normalized += "=";
          var binary = atob(normalized);
          var bytes = new Uint8Array(binary.length);
          for (var index = 0; index < binary.length; index += 1) {
            bytes[index] = binary.charCodeAt(index);
          }
          return new TextDecoder().decode(bytes);
        }
        function encodeBase64Url(value) {
          var bytes = new TextEncoder().encode(value);
          var binary = "";
          for (var index = 0; index < bytes.length; index += 1) {
            binary += String.fromCharCode(bytes[index]);
          }
          return btoa(binary).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
        }
        var target = prefix + "/web-index.html";
        try {
          var code = pairingUrl;
          if (pairingUrl.indexOf("orca://") === 0) {
            var parsed = new URL(pairingUrl);
            code = parsed.searchParams.get("code") || pairingUrl;
          }
          var offer = JSON.parse(decodeBase64Url(code));
          offer.endpoint =
            (location.protocol === "https:" ? "wss://" : "ws://") +
            location.host +
            prefix +
            "/ws";
          var rewritten = "orca://pair?code=" + encodeBase64Url(JSON.stringify(offer));
          location.replace(target + "#pairing=" + encodeURIComponent(rewritten));
        } catch (error) {
          location.replace(target + "#pairing=" + encodeURIComponent(pairingUrl));
        }
      })();
    </script>
  </body>
</html>
"""


def build_browser_bootstrap_html(*, pairing_url: str, prefix: str) -> str:
    """构造根导航引导页：在浏览器端把配对 endpoint 改写到站内代理。"""
    normalized_prefix = "/" + str(prefix or "").strip("/")
    if normalized_prefix == "/":
        raise ValidationError("Orca 代理前缀不能为空")
    prefix_json = json.dumps(normalized_prefix)
    pairing_json = json.dumps(str(pairing_url)).replace("</", "<\\/")
    return _BOOTSTRAP_TEMPLATE.replace("__PREFIX_JSON__", prefix_json).replace(
        "__PAIRING_URL_JSON__", pairing_json
    )


class OrcaWorkspaceAdapter:
    """Orca 桌面 AppImage ``serve`` / Web 工作台 adapter。"""

    slug = "orca"
    display_name = "Orca"
    personal_proxy_prefix = ORCA_PERSONAL_PROXY_PREFIX
    shared_proxy_prefix = ORCA_SHARED_PROXY_PREFIX
    mark_env = process_tree.ORCA_RUNTIME_MARK_ENV
    port_base = ORCA_PORT_BASE
    port_pool_size = ORCA_MAX_INSTANCES
    startup_timeout_seconds = ORCA_STARTUP_TIMEOUT_SECONDS
    stop_grace_seconds = ORCA_STOP_GRACE_SECONDS
    probe_path = "/"

    def __init__(self, *, configs, launcher=None, mcp_url: str = "", memory=None) -> None:
        self._configs = configs
        self._launcher = launcher
        self.mcp_url = mcp_url
        self._memory = memory

    def supports_scope(self, scope: str) -> bool:
        # 与 DSH/Pi 同一信任模型：个人按业务用户隔离配置目录，共享按 Linux 用户。
        return True

    def config_dir(self, identity: LinuxIdentity, runtime_owner: str) -> Path:
        """``<linux home>/.config/agent-bridge/orca/<runtime-owner>/``。

        作为 Orca 的 ``ORCA_USER_DATA_PATH`` / ``ORCA_USER_DATA``：Orca 的项目、
        worktree、终端、标签页、配对设备与会话状态全部落在这个 0700 目录下。
        """
        return ensure_user_config_dir(
            identity, ".config", "agent-bridge", "orca", owner_name=runtime_owner
        )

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
        template = normalize_orca_command(str(runtime_config.get("orca_command") or ""))
        command = self._build_command(template, port)
        env = self._build_env(
            identity,
            config_dir,
            mark=process_tree.runtime_mark_value(scope, runtime_key),
        )
        logger.info(
            "Orca 工作台启动准备完成 runtime=%s config_dir=%s command=%s",
            runtime_key,
            config_dir,
            command,
        )
        return WorkspaceLaunchPlan(
            command=command,
            env=env,
            log_path=log_path,
            startup_timeout_seconds=ORCA_STARTUP_TIMEOUT_SECONDS,
            probe_path=self.probe_path,
            display_name=self.display_name,
        )

    def probe_auth(self, state: dict[str, Any]) -> dict[str, str]:
        # 静态页与就绪探测不要求鉴权；WebSocket 鉴权由浏览器配对 token 完成。
        return {}

    def blocked_paths(self) -> tuple[str, ...]:
        # Orca 静态处理只允许 web-index.html 与 assets/cmaps/standard_fonts/wasm，
        # 不注册根作用域 service worker，无需额外拦截。
        return ()

    def needs_proxy_auth(self) -> bool:
        return False

    def filter_request_cookies(
        self, cookie_header: str | None, *, authority: str
    ) -> str | None:
        # Orca 的会话鉴权在 WebSocket E2EE 层，不依赖浏览器 Cookie；
        # 平台 Cookie 与统计 Cookie 一律不透传。
        return None

    def on_stopped(self, state: dict[str, Any], *, scope: str, runtime_key: str) -> None:
        return None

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
        """根导航引导页：把 Orca 配对入口转换为经站内代理的 WebSocket 地址。"""
        runtime = _orca_runtime(service, self.slug)
        getter = getattr(runtime, "pairing_entry", None)
        if not callable(getter):
            return None
        pairing_url = getter(user_id, scope=workspace_scope)
        if not pairing_url:
            return None
        return build_browser_bootstrap_html(pairing_url=str(pairing_url), prefix=prefix)

    # -- 启动命令与环境 --

    @staticmethod
    def _build_command(template: str, port: int) -> list[str]:
        try:
            rendered = template.format(port=port)
        except (KeyError, IndexError, ValueError) as exc:
            raise ValidationError(
                f"Orca 启动命令模板不合法：{template!r}（仅支持 {{port}} 占位符）"
            ) from exc
        command = shlex.split(rendered)
        if not command:
            raise ValidationError(f"Orca 启动命令模板不合法：{template!r}")
        return command

    @staticmethod
    def _build_env(
        identity: LinuxIdentity,
        config_dir: Path,
        *,
        mark: str,
    ) -> dict[str, str]:
        """构造 Orca 进程环境：数据目录指向独立 profile，密钥只留在进程内。"""
        env = os.environ.copy()
        env["HOME"] = str(identity.home)
        env["USER"] = identity.user
        env["LOGNAME"] = identity.user
        # orca-ide 读取 ORCA_USER_DATA_PATH 选择 profile；orcad 直接读取
        # ORCA_USER_DATA。两者都指向同一隔离目录，避免 CLI 与子进程选错 profile。
        env["ORCA_USER_DATA_PATH"] = str(config_dir)
        env["ORCA_USER_DATA"] = str(config_dir)
        env[process_tree.ORCA_RUNTIME_MARK_ENV] = mark
        return env


def _orca_runtime(service, slug: str):
    """从代理传入的装配根取 Orca runtime；直接传入 runtime 时原样使用。"""
    resolver = getattr(service, "workspace_runtime", None)
    if callable(resolver):
        return resolver(slug)
    return service
