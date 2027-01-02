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
- **能力平面**：启动前由 :mod:`agent_bridge.agent_workspace.orca_injection`
  修改 Orca 的 ``profile-state.db`` / ``orca-data.json`` 设置，把 Profile MCP
  注入 Orca 启动的 pi/dsh/opencode（DSH 同时经进程环境 ``DSH_HOME`` 隔离 home
  patch）；capability 经进程环境 ``AGENT_BRIDGE_ORCA_CAPABILITY`` 传给子进程，
  确认进程退出后恢复用户原设置并保留 Pi/DSH 持久镜像空壳。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from agent_bridge.agent_workspace import process_tree
from agent_bridge.agent_workspace import orca_injection
from agent_bridge.agent_workspace.adapter import WorkspaceLaunchPlan
from agent_bridge.agent_workspace.capability import WorkspaceSelection
from agent_bridge.agent_workspace.launcher import LinuxIdentity, ensure_user_config_dir
from agent_bridge.agent_workspace.orca_versions import normalize_orca_command
from agent_bridge.core.config import managed_subprocess_trust_env
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

ORCA_HOST = "127.0.0.1"
ORCA_PORT_BASE = 49000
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


class OrcaPairingUnavailableError(ValidationError):
    """新的就绪输出明确表明 Orca 已禁用配对入口（``pairing.available=false``）。"""


def _url_port(value: str) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return urlsplit(raw).port
    except ValueError:
        return None


def _port_matches(ports: set[int], expected_port: int | None) -> bool:
    """有期望端口时要求记录中的本地端口全部与之相符（且至少能解析出端口）。"""
    if expected_port is None or expected_port <= 0:
        return True
    if not ports:
        return False
    return expected_port in ports and all(port == expected_port for port in ports)


def capture_orca_readiness(
    log_path: Path,
    *,
    min_offset: int = 0,
    expected_port: int | None = None,
) -> dict[str, str] | None:
    """从 Orca 运行日志解析本次启动的配对入口。

    优先解析 ``--json`` 输出的一行 ``{"type":"orca_server_ready", ...}``；
    管理员自定义命令未带 ``--json`` 时回退解析人类可读的
    ``Web client URL: ...`` / ``Pairing URL: ...`` 行。

    ``min_offset`` 只扫描启动前日志长度之后的新增内容，避免 Orca 追加写日志
    时误捕上一次运行已作废的配对 URL；``expected_port`` 要求记录中的本地端点
    与本次分配的端口一致。新输出明确打印 ``pairing.available: false`` 时抛出
    :class:`OrcaPairingUnavailableError`，调用方立即失败而不是回溯旧记录。
    """
    if not log_path or not log_path.exists():
        return None
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, int(min_offset or 0))
            if size < start:
                # 日志被外部截断/轮转：从头扫描新内容。
                start = 0
            read_start = max(start, size - _READINESS_LOG_TAIL_BYTES)
            handle.seek(read_start)
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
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
        if not isinstance(pairing, dict):
            continue
        ports = {
            port
            for port in (
                _url_port(payload.get("endpoint")),
                _url_port(payload.get("boundEndpoint")),
                _url_port(pairing.get("endpoint")),
                _url_port(pairing.get("webClientUrl")),
            )
            if port is not None
        }
        if not _port_matches(ports, expected_port):
            continue
        if pairing.get("available") is False:
            raise OrcaPairingUnavailableError(
                "Orca 启动输出表明配对入口不可用（pairing.available=false）；"
                "请移除 --no-pairing，或检查启动命令是否隐藏了配对信息"
            )
        if not pairing.get("available"):
            continue
        pairing_url = str(pairing.get("url") or "").strip()
        if not pairing_url:
            continue
        return {
            "pairing_url": pairing_url,
            "web_client_url": str(pairing.get("webClientUrl") or "").strip(),
            "endpoint": str(pairing.get("endpoint") or "").strip(),
        }
    web_urls = _WEB_CLIENT_URL_RE.findall(text)
    pairing_urls = _PAIRING_URL_RE.findall(text)
    if not pairing_urls:
        return None
    web_client_url = web_urls[-1].strip() if web_urls else ""
    if expected_port is not None and expected_port > 0:
        web_port = _url_port(web_client_url)
        if web_port is not None and web_port != expected_port:
            return None
    return {
        "pairing_url": pairing_urls[-1].strip(),
        "web_client_url": web_client_url,
        "endpoint": "",
    }


def _decode_pairing_offer(pairing_url: str) -> dict[str, Any] | None:
    """解码 ``orca://pair?code=...``（或裸 base64url code）为配对 offer 字典。"""
    raw = str(pairing_url or "").strip()
    if not raw:
        return None
    code = raw
    if raw.startswith("orca://"):
        try:
            parts = urlsplit(raw)
        except ValueError:
            return None
        if parts.scheme != "orca" or parts.netloc != "pair":
            return None
        values = parse_qs(parts.query).get("code") or []
        if not values:
            return None
        code = values[0].strip()
    if not code:
        return None
    try:
        padding = "=" * (-len(code) % 4)
        decoded = base64.urlsafe_b64decode(code + padding)
        offer = json.loads(decoded.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return offer if isinstance(offer, dict) else None


def _sanitize_pairing_offer(pairing_url: str) -> dict[str, Any] | None:
    """剥离内部回环 endpoint，避免动态端口出现在下发给浏览器的 HTML 中。"""
    offer = _decode_pairing_offer(pairing_url)
    if offer is None:
        return None
    sanitized = dict(offer)
    for field in ("endpoint", "boundEndpoint", "advertisedEndpoint"):
        sanitized.pop(field, None)
    return sanitized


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
    <p id="orca-bootstrap-status">正在连接 Orca 工作台…</p>
    <script>
      (function () {
        var prefix = __PREFIX_JSON__;
        var offer = __OFFER_JSON__;
        var bootstrapError = __ERROR_JSON__;
        var managedDefaults = __MANAGED_DEFAULTS_JSON__;
        var settingsStorageKey = __SETTINGS_STORAGE_KEY_JSON__;
        var defaultsMarkerKey = __DEFAULTS_MARKER_KEY_JSON__;
        var statusNode = document.getElementById("orca-bootstrap-status");
        function readJsonValue(raw) {
          try {
            return JSON.parse(raw);
          } catch (error) {
            return null;
          }
        }
        function sameStringSet(left, right) {
          if (!Array.isArray(left) || !Array.isArray(right)) return false;
          var leftSet = {};
          var rightSet = {};
          for (var i = 0; i < left.length; i += 1) leftSet[String(left[i])] = true;
          for (var j = 0; j < right.length; j += 1) rightSet[String(right[j])] = true;
          var leftKeys = Object.keys(leftSet);
          if (leftKeys.length !== Object.keys(rightSet).length) return false;
          for (var k = 0; k < leftKeys.length; k += 1) {
            if (!rightSet[leftKeys[k]]) return false;
          }
          return true;
        }
        function seedManagedDefaults() {
          try {
            var rawSettings = window.localStorage.getItem(settingsStorageKey);
            var parsedSettings = rawSettings ? readJsonValue(rawSettings) : {};
            var settings =
              parsedSettings && typeof parsedSettings === "object" && !Array.isArray(parsedSettings)
                ? parsedSettings
                : {};
            var marker = readJsonValue(window.localStorage.getItem(defaultsMarkerKey));
            var injected =
              marker &&
              typeof marker === "object" &&
              marker.injected &&
              typeof marker.injected === "object" &&
              !Array.isArray(marker.injected)
                ? marker.injected
                : null;
            var nextInjected = {};
            var surfaceKey = "agentDefaultSurface";
            var currentSurface = settings[surfaceKey];
            // 首次进入直接写入托管默认；之后只在当前值仍等于上次托管注入值时更新，
            // 保留用户在浏览器里显式改过的取值。
            if (
              !injected ||
              currentSurface === undefined ||
              currentSurface === injected[surfaceKey]
            ) {
              settings[surfaceKey] = managedDefaults[surfaceKey];
              nextInjected[surfaceKey] = managedDefaults[surfaceKey];
            } else if (injected[surfaceKey] !== undefined) {
              nextInjected[surfaceKey] = injected[surfaceKey];
            }
            var disabledKey = "disabledTuiAgents";
            var currentDisabled = settings[disabledKey];
            var previousDisabled = injected ? injected[disabledKey] : undefined;
            if (
              !injected ||
              currentDisabled === undefined ||
              currentDisabled === null ||
              (previousDisabled !== undefined &&
                sameStringSet(currentDisabled, previousDisabled))
            ) {
              settings[disabledKey] = managedDefaults[disabledKey].slice();
              nextInjected[disabledKey] = managedDefaults[disabledKey].slice();
            } else if (previousDisabled !== undefined) {
              nextInjected[disabledKey] = previousDisabled;
            }
            window.localStorage.setItem(settingsStorageKey, JSON.stringify(settings));
            window.localStorage.setItem(
              defaultsMarkerKey,
              JSON.stringify({ version: 1, injected: nextInjected })
            );
          } catch (error) {
            // 浏览器禁用 localStorage 时忽略，不能阻塞 Orca 工作台加载。
          }
        }
        function showError(message) {
          if (statusNode) statusNode.textContent = message;
        }
        function encodeBase64Url(value) {
          var bytes = new TextEncoder().encode(value);
          var binary = "";
          for (var index = 0; index < bytes.length; index += 1) {
            binary += String.fromCharCode(bytes[index]);
          }
          return btoa(binary).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
        }
        try {
          if (bootstrapError) {
            showError(bootstrapError);
            return;
          }
          if (!offer || typeof offer !== "object") {
            showError("Orca 配对数据无效，请关闭页面后重新进入工作台。");
            return;
          }
          var rewritten = {};
          for (var key in offer) {
            if (Object.prototype.hasOwnProperty.call(offer, key)) rewritten[key] = offer[key];
          }
          rewritten.endpoint =
            (location.protocol === "https:" ? "wss://" : "ws://") +
            location.host +
            prefix +
            "/ws";
          seedManagedDefaults();
          var pairingCode = "orca://pair?code=" + encodeBase64Url(JSON.stringify(rewritten));
          location.replace(
            prefix + "/web-index.html#pairing=" + encodeURIComponent(pairingCode)
          );
        } catch (error) {
          showError("无法连接 Orca 工作台，请关闭页面后重新进入。");
        }
      })();
    </script>
  </body>
</html>
"""


def build_browser_bootstrap_html(*, pairing_url: str, prefix: str) -> str:
    """构造根导航引导页：服务端剥离内部回环 endpoint，浏览器端改写为站内代理。"""
    normalized_prefix = "/" + str(prefix or "").strip("/")
    if normalized_prefix == "/":
        raise ValidationError("Orca 代理前缀不能为空")
    prefix_json = json.dumps(normalized_prefix)
    managed_defaults_json = json.dumps(
        orca_injection.managed_orca_defaults(), ensure_ascii=False
    ).replace("</", "<\\/")
    settings_storage_key_json = json.dumps(
        orca_injection.ORCA_WEB_SETTINGS_STORAGE_KEY
    )
    defaults_marker_key_json = json.dumps(
        orca_injection.ORCA_WEB_DEFAULTS_MARKER_KEY
    )
    sanitized_offer = _sanitize_pairing_offer(pairing_url)
    if sanitized_offer is None:
        offer_json = "null"
        error_json = json.dumps("Orca 配对数据无效，请关闭页面后重新进入工作台。")
    else:
        offer_json = json.dumps(sanitized_offer, ensure_ascii=False).replace("</", "<\\/")
        error_json = json.dumps("")
    return (
        _BOOTSTRAP_TEMPLATE.replace("__PREFIX_JSON__", prefix_json)
        .replace("__OFFER_JSON__", offer_json)
        .replace("__ERROR_JSON__", error_json)
        .replace("__MANAGED_DEFAULTS_JSON__", managed_defaults_json)
        .replace("__SETTINGS_STORAGE_KEY_JSON__", settings_storage_key_json)
        .replace("__DEFAULTS_MARKER_KEY_JSON__", defaults_marker_key_json)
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

    def __init__(self, *, configs, launcher=None, mcp_url: str = "", memory=None, paths=None) -> None:
        self._configs = configs
        self._launcher = launcher
        self.mcp_url = mcp_url
        self._memory = memory
        self._paths = paths

    def supports_scope(self, scope: str) -> bool:
        # 与 DSH/Pi 同一信任模型：个人按业务用户隔离配置目录，共享按 Linux 用户。
        return True

    def config_dir(
        self, identity: LinuxIdentity, runtime_owner: str, *, scope: str = "personal"
    ) -> Path:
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
        capability = workspace.capability if workspace is not None else None
        profile_key = str(workspace.profile_key or "") if workspace is not None else ""
        capability_applied = False
        if capability is not None and profile_key:
            injected = orca_injection.apply_orca_capability_injection(
                config_dir=config_dir,
                identity=identity,
                profile_key=profile_key,
                mcp_url=self.mcp_url,
                capability_token=capability.token,
            )
            capability_applied = True
            # cap 只经 Orca 进程环境传给由其启动的 pi/dsh/opencode，不写进设置库。
            env[orca_injection.ORCA_CAPABILITY_ENV] = capability.token
            # Orca 的 DSH hook 服务读取 process.env.DSH_HOME；与设置里的
            # agentDefaultEnv.dsh.DSH_HOME 指向同一持久镜像目录，使 TUI 与
            # Native Chat/ACP 都加载托管 cordis.patch.yml，同时 Orca hooks 也落
            # 在该隔离目录而不是用户真实 ~/.dsh。
            dsh_home = str(injected.get("dsh_home") or "").strip()
            if dsh_home:
                env["DSH_HOME"] = dsh_home
        else:
            # 未选能力平面或缺少 capability：恢复用户设置并清理上一次注入文件。
            orca_injection.restore_orca_capability_injection(
                config_dir, uid=identity.uid, gid=identity.gid
            )
        try:
            # 无论是否选择能力平面，都托管 Orca 的默认交互面（Chat）与 Agent 启用范围。
            orca_injection.apply_orca_workspace_defaults(
                config_dir=config_dir, identity=identity
            )
        except Exception:
            if capability_applied:
                try:
                    orca_injection.restore_orca_capability_injection(
                        config_dir, uid=identity.uid, gid=identity.gid
                    )
                except Exception:
                    logger.warning(
                        "Orca 默认设置注入失败后恢复能力平面注入失败 runtime=%s",
                        runtime_key,
                        exc_info=True,
                    )
            raise
        logger.info(
            "Orca 工作台启动准备完成 runtime=%s config_dir=%s command=%s profile=%s",
            runtime_key,
            config_dir,
            command,
            profile_key or "-",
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

    def _process_still_alive(
        self, state: dict[str, Any], *, scope: str, runtime_key: str
    ) -> bool:
        """确认 Orca 主进程与带标记进程都已退出；未退出时不得改写设置库。"""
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
            return bool(
                process_tree.marked_pids(mark, mark_env=self.mark_env)
            )
        except Exception:
            logger.warning(
                "Orca 进程标记检查失败 runtime=%s，按存活处理", runtime_key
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
                "Orca Runtime 进程尚未确认退出，跳过能力平面注入恢复 "
                "config_dir=%s scope=%s runtime=%s pid=%s",
                config_dir,
                scope,
                runtime_key,
                state.get("pid"),
            )
            return False
        try:
            orca_injection.restore_orca_workspace_injections(Path(config_dir))
            return True
        except Exception:
            logger.warning(
                "Orca 能力平面注入恢复失败 config_dir=%s scope=%s runtime=%s",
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
        """根导航引导页：把 Orca 配对入口转换为经站内代理的 WebSocket 地址。"""
        runtime = _orca_runtime(service, self.slug)
        getter = getattr(runtime, "pairing_entry", None)
        if not callable(getter):
            return None
        try:
            pairing_url = getter(user_id, scope=workspace_scope)
        except Exception:
            logger.warning(
                "Orca 配对入口读取失败 user=%s scope=%s", user_id, workspace_scope, exc_info=True
            )
            return None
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
        try:
            command = shlex.split(rendered)
        except ValueError as exc:
            raise ValidationError(
                f"Orca 启动命令模板引号不匹配：{template!r}"
            ) from exc
        if not command:
            raise ValidationError(f"Orca 启动命令模板不合法：{template!r}")
        return command

    def _build_env(
        self,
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
        # HTTPS 直连模式下让 Orca 及其派生的 Pi/DSH/OpenCode 子进程信任本机证书。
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


def _orca_runtime(service, slug: str):
    """从代理传入的装配根取 Orca runtime；直接传入 runtime 时原样使用。"""
    resolver = getattr(service, "workspace_runtime", None)
    if callable(resolver):
        return resolver(slug)
    return service
