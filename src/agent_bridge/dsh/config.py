"""DSH Web 的全局与组级配置。

配置分两层：

- 全局运行配置（``dsh_runtime_config``）：启动命令模板、空闲回收阈值，以及
  **公共模型接入**（Base URL、可用模型列表）。Base URL 留空时回落为系统
  「公共模型配置」的 Base URL。
- 组级配置（``dsh_group_configs``）：该组映射的 Linux 用户、默认模型（必须
  取自全局可用模型列表）与敏感 ``api_key``。``api_key`` 读取接口只返回
  ``api_key_set``，写入沿用 ``clear_api_key`` 语义与 ``edit_token`` 乐观并发。
"""

from __future__ import annotations

import logging
import math
import re
import threading
from typing import Any
from urllib.parse import urlparse

from agent_bridge.agent_workspace.models import WorkspaceModel, workspace_model
from agent_bridge.agent_workspace.browser_gpu import (
    DEFAULT_BROWSER_GPU_METHOD,
    DEFAULT_BROWSER_GPU_MODE,
    is_valid_gpu_selector,
    is_valid_vaapi_device,
    normalize_gpu_method_input,
    normalize_gpu_mode_input,
)
from agent_bridge.agent_workspace.browser_remote import (
    BROWSER_RUNTIME_LOCATIONS,
    DEFAULT_BROWSER_RUNTIME_LOCATION,
    DEFAULT_REMOTE_CPUS,
    DEFAULT_REMOTE_DATA_ROOT,
    DEFAULT_REMOTE_MEMORY_MB,
    DEFAULT_REMOTE_PORT_POOL,
    DEFAULT_REMOTE_SSH_PORT,
    normalize_browser_runtime_location,
    normalize_browser_runtime_location_input,
    normalize_remote_cpus,
    normalize_remote_internal_base_url,
    normalize_remote_memory_mb,
    normalize_remote_port_pool,
    normalize_remote_proxy_host,
    normalize_remote_root_path,
    normalize_remote_ssh_key_path,
    normalize_remote_ssh_port,
    normalize_remote_ssh_target,
    remote_config_complete,
    remote_config_missing_fields,
)
from agent_bridge.agent_workspace.browser_service import (
    BROWSER_RESOLUTION_OPTIONS,
    DEFAULT_BROWSER_CPUS,
    DEFAULT_BROWSER_IMAGE,
    DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES,
    DEFAULT_BROWSER_MAX_CONTAINERS,
    DEFAULT_BROWSER_MEMORY_MB,
    DEFAULT_BROWSER_RESOLUTION,
    MAX_BROWSER_CONTAINERS,
    normalize_browser_resolution,
)
from agent_bridge.agent_workspace.orca_versions import (
    DEFAULT_ORCA_SERVE_COMMAND,
    normalize_orca_command,
)
from agent_bridge.agent_workspace.pi_versions import (
    DEFAULT_PI_WEB_COMMAND,
    normalize_pi_web_command,
)
from agent_bridge.core.domain import ValidationError, require_admin_user
from agent_bridge.core.editing import attach_edit_token, require_edit_token
from agent_bridge.core.timeutil import utc_iso
from agent_bridge.dsh.model_fetch import fetch_workspace_models, redact_base_url
from agent_bridge.dsh.model_sync import (
    fallback_default_model,
    merge_catalog,
)

logger = logging.getLogger(__name__)

# 默认启动命令模板；{port} 由 runtime 服务替换为动态分配的 127.0.0.1 端口，
# {patch} 展开为模型接入与 Workspace 能力平面的 ``--patch <配置文件>``（按序可多个），无覆盖文件时为空。
# ``--no-open`` 关闭 DSH 的浏览器自启（工作台经站内反向代理访问）。
DEFAULT_DSH_WEB_COMMAND = "dsh web {patch} --host 127.0.0.1 --port {port} --no-open"
COMMAND_PLACEHOLDERS = ("port", "patch")
# 默认空闲回收：DSH 常被当作持续工作台使用，过短的窗口会频繁触发冷启动；
# 回收严格按 last_access_at（最后一次实际访问/操作）判断，而非启动时间。
DEFAULT_IDLE_TIMEOUT_MINUTES = 720
MIN_IDLE_TIMEOUT_MINUTES = 1
MAX_IDLE_TIMEOUT_MINUTES = 30 * 24 * 60
# token 数量型配置（上下文长度、单次输出上限）的上限。取 10M：已远超当前主流
# 模型的实际取值（上下文最长在 1M 量级，输出上限多在 32K~64K），只为挡住误
# 输入（如把字节数当 token 数填进来），不构成真实能力约束。
MAX_TOKEN_LIMIT_TOKENS = 10_000_000
DEFAULT_MODEL_SYNC_INTERVAL_MINUTES = 10
MIN_MODEL_SYNC_INTERVAL_MINUTES = 1
MAX_MODEL_SYNC_INTERVAL_MINUTES = 1440

_LINUX_USER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]*\$?$")


def normalize_web_command(value: str) -> str:
    """校验并归一化启动命令模板；支持 ``{port}`` 与 ``{patch}`` 占位符。"""
    command = str(value or "").strip() or DEFAULT_DSH_WEB_COMMAND
    if not command or "\n" in command or "\r" in command:
        raise ValidationError("DSH 启动命令不能为空，且不能包含换行")
    if "{" in command:
        unknown = [
            name
            for name in re.findall(r"\{([^{}]*)\}", command)
            if name not in COMMAND_PLACEHOLDERS
        ]
        if unknown:
            raise ValidationError(
                f"DSH 启动命令模板只支持 {'、'.join('{' + item + '}' for item in COMMAND_PLACEHOLDERS)} 占位符，"
                f"检测到：{'、'.join(sorted(set(unknown)))}"
            )
    return command


def normalize_idle_timeout_minutes(value: Any) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("空闲回收时长必须是整数分钟") from exc
    if not MIN_IDLE_TIMEOUT_MINUTES <= timeout <= MAX_IDLE_TIMEOUT_MINUTES:
        raise ValidationError(
            f"空闲回收时长必须在 {MIN_IDLE_TIMEOUT_MINUTES}-{MAX_IDLE_TIMEOUT_MINUTES} 分钟之间"
        )
    return timeout


def normalize_base_url(value: str) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("Base URL 必须是 http 或 https 的完整地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("Base URL 不能包含用户名或密码，鉴权请使用 API Key")
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ValidationError("Base URL 不能包含查询参数或片段")
    return cleaned


def normalize_models(values: list[str] | None) -> list[str]:
    models: list[str] = []
    for raw in values or []:
        name = str(raw).strip()
        if name and name not in models:
            models.append(name)
    return models


def normalize_ai_vision_url(value: Any) -> str:
    """校验 AI Vision 平台 URL：空串表示未配置/停用，非空时须为无凭据查询的 http(s)。"""
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("AI Vision URL 必须是 http 或 https 的完整地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("AI Vision URL 不能包含用户名或密码")
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ValidationError("AI Vision URL 不能包含查询参数或片段")
    return cleaned


def normalize_ai_vision_email(value: Any) -> str:
    email = str(value or "").strip()
    if not email:
        return ""
    if len(email) > 320 or "@" not in email or any(ch in email for ch in "\r\n\t"):
        raise ValidationError("AI Vision 登录邮箱格式不正确")
    return email


def normalize_ai_vision_password(value: Any) -> str:
    password = str(value or "")
    if len(password) > 4096:
        raise ValidationError("AI Vision 密码过长")
    if "\n" in password or "\r" in password:
        raise ValidationError("AI Vision 密码不能包含换行")
    return password


def normalize_ai_vision_space_id(value: Any) -> str:
    space_id = str(value or "").strip()
    if len(space_id) > 128 or any(ch.isspace() or ord(ch) < 32 for ch in space_id):
        raise ValidationError("AI Vision 空间 ID 格式不正确")
    return space_id


def normalize_ai_vision_collection_mode(value: Any) -> str:
    mode = str(value or "").strip().lower() or "full"
    if mode not in {"full", "privacy"}:
        raise ValidationError("AI Vision 采集模式必须是 full 或 privacy")
    return mode


def normalize_browser_image(value: Any) -> str:
    image = str(value or "").strip() or DEFAULT_BROWSER_IMAGE
    if (
        len(image) > 256
        or image.startswith("-")
        or any(ord(ch) < 32 or ch.isspace() for ch in image)
    ):
        raise ValidationError("远程浏览器镜像名称不合法")
    return image


def normalize_browser_idle_timeout_minutes(value: Any) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远程浏览器空闲回收时长必须是整数分钟") from exc
    if isinstance(value, bool) or not 1 <= timeout <= 24 * 60:
        raise ValidationError("远程浏览器空闲回收时长必须在 1-1440 分钟之间")
    return timeout


def normalize_browser_max_containers(value: Any) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远程浏览器最大容器数必须是整数") from exc
    if isinstance(value, bool) or not 1 <= limit <= MAX_BROWSER_CONTAINERS:
        raise ValidationError(
            f"远程浏览器最大容器数必须在 1-{MAX_BROWSER_CONTAINERS} 之间（与本地端口池一致）"
        )
    return limit


BROWSER_MEMORY_MIN_MB = 256
BROWSER_MEMORY_MAX_MB = 65536
BROWSER_CPU_MIN = 1
BROWSER_CPU_MAX = 64


def normalize_browser_memory_mb(value: Any) -> int:
    """校验远程浏览器内存上限（MB 整数，256–65536）。"""
    if isinstance(value, bool):
        raise ValidationError("远程浏览器内存上限必须是整数 MB")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远程浏览器内存上限必须是整数 MB") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValidationError("远程浏览器内存上限必须是整数 MB")
    memory = int(numeric)
    if not BROWSER_MEMORY_MIN_MB <= memory <= BROWSER_MEMORY_MAX_MB:
        raise ValidationError(
            f"远程浏览器内存上限必须在 {BROWSER_MEMORY_MIN_MB}-{BROWSER_MEMORY_MAX_MB} MB 之间"
        )
    return memory


def normalize_browser_cpus(value: Any) -> int:
    """校验远程浏览器 CPU 上限：只允许 1–64 的整数，拒绝小数。"""
    if isinstance(value, bool):
        raise ValidationError("远程浏览器 CPU 上限必须是整数")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("远程浏览器 CPU 上限必须是整数") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValidationError("远程浏览器 CPU 上限必须是整数，不接受小数")
    cpus = int(numeric)
    if not BROWSER_CPU_MIN <= cpus <= BROWSER_CPU_MAX:
        raise ValidationError(
            f"远程浏览器 CPU 上限必须在 {BROWSER_CPU_MIN}-{BROWSER_CPU_MAX} 之间"
        )
    return cpus


def _saved_remote_value(normalizer, raw: Any, default: Any, *, label: str) -> Any:
    """宽松读取远端配置：未知/非法旧值回退默认，避免阻断服务启动。"""
    try:
        return normalizer(raw)
    except ValidationError:
        logger.warning("已保存的远程浏览器%s配置非法，回退默认值 config=global", label)
        return default


def _saved_browser_cpus(raw: Any) -> int:
    """读取已保存 CPU 上限：旧版本小数或非法值回退默认，避免阻断已有部署。"""
    try:
        numeric = float(raw or 0)
    except (TypeError, ValueError):
        return DEFAULT_BROWSER_CPUS
    if not math.isfinite(numeric) or not numeric.is_integer():
        logger.warning("已保存的远程浏览器 CPU 上限不是整数，回退默认值 value=%s", raw)
        return DEFAULT_BROWSER_CPUS
    cpus = int(numeric)
    if not BROWSER_CPU_MIN <= cpus <= BROWSER_CPU_MAX:
        return DEFAULT_BROWSER_CPUS
    return cpus


def normalize_browser_internal_base_url(value: Any) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationError("远程浏览器内部访问地址必须是 http 或 https 的完整地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("远程浏览器内部访问地址不能包含用户名或密码")
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ValidationError("远程浏览器内部访问地址不能包含查询参数或片段")
    return cleaned


def normalize_browser_gpu_mode(value: Any) -> str:
    """校验远程浏览器 GPU 模式：off / auto / nvidia / vaapi。"""
    mode = str(value or "").strip().lower()
    if not mode:
        return DEFAULT_BROWSER_GPU_MODE
    if mode not in {"off", "auto", "nvidia", "vaapi"}:
        raise ValidationError("远程浏览器 GPU 模式必须是 off、auto、nvidia 或 vaapi")
    return mode


def normalize_browser_gpu_method(value: Any) -> str:
    """校验 NVIDIA GPU 透传方式：auto / gpus / cdi。"""
    method = str(value or "").strip().lower()
    if not method:
        return DEFAULT_BROWSER_GPU_METHOD
    if method not in {"auto", "gpus", "cdi"}:
        raise ValidationError("远程浏览器 GPU 透传方式必须是 auto、gpus 或 cdi")
    return method


def browser_gpu_device_compatible(value: Any, *, mode: str) -> bool:
    """判断已保存的 GPU 设备值是否与目标模式兼容（模式切换时用于丢弃旧值）。"""
    device = str(value or "").strip()
    if not device:
        return True
    if mode == "vaapi":
        return is_valid_vaapi_device(device)
    if mode in {"auto", "nvidia"}:
        return is_valid_gpu_selector(device)
    return False


def normalize_browser_gpu_device(value: Any, *, mode: str) -> str:
    """按 GPU 模式校验设备值。

    - ``off``：不接受设备（应留空）；
    - ``vaapi``：``/dev/dri`` 或 ``/dev/dri/renderD<n>`` 渲染节点；
    - ``nvidia``：``all`` 或 GPU 索引/UUID 列表；
    - ``auto``：只接受 NVIDIA 选择器（自动模式仅启用 NVENC，VAAPI 需显式选择）。
    """
    device = str(value or "").strip()
    if not device:
        return ""
    if len(device) > 256 or any(ord(ch) < 32 or ch.isspace() for ch in device):
        raise ValidationError("远程浏览器 GPU 设备格式不合法")
    if mode == "off":
        raise ValidationError("关闭 GPU 模式时不能配置 GPU 设备，请留空")
    if mode == "vaapi":
        if not is_valid_vaapi_device(device):
            raise ValidationError("VAAPI 模式 GPU 设备必须是 /dev/dri 或 /dev/dri/renderD<n> 渲染节点路径")
        return device
    if mode == "nvidia":
        if not is_valid_gpu_selector(device):
            raise ValidationError(
                "NVIDIA 模式 GPU 设备必须是 all 或 GPU 索引/UUID 列表（VAAPI 路径请选择 vaapi 模式）"
            )
        return device
    if is_valid_gpu_selector(device):
        return device
    if is_valid_vaapi_device(device):
        raise ValidationError(
            "auto 模式 GPU 设备只接受 NVIDIA 选择器（all 或 GPU 索引/UUID 列表）；VAAPI 请选择 vaapi 模式"
        )
    raise ValidationError("远程浏览器 GPU 设备格式不合法")


def normalize_model_sync_interval_minutes(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("模型同步间隔必须是整数分钟")
    try:
        interval = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("模型同步间隔必须是整数分钟") from exc
    if not MIN_MODEL_SYNC_INTERVAL_MINUTES <= interval <= MAX_MODEL_SYNC_INTERVAL_MINUTES:
        raise ValidationError(
            f"模型同步间隔必须在 {MIN_MODEL_SYNC_INTERVAL_MINUTES}-"
            f"{MAX_MODEL_SYNC_INTERVAL_MINUTES} 分钟之间"
        )
    return interval


def normalize_model_sync_api_key(value: Any) -> str:
    """校验模型同步专用 API Key；错误消息绝不回显密钥内容。"""
    key = str(value or "").strip()
    if len(key) > 4096:
        raise ValidationError("模型同步 API Key 过长")
    if "\n" in key or "\r" in key:
        raise ValidationError("模型同步 API Key 格式不正确")
    return key


def _resolve_sync_interval(raw: Any) -> int:
    try:
        interval = int(raw or 0)
    except (TypeError, ValueError):
        interval = 0
    if not MIN_MODEL_SYNC_INTERVAL_MINUTES <= interval <= MAX_MODEL_SYNC_INTERVAL_MINUTES:
        return DEFAULT_MODEL_SYNC_INTERVAL_MINUTES
    return interval


def normalize_token_limit(value: int | None, *, label: str) -> int:
    """校验「token 数量」型配置；0 表示不声明（沿用 CLI 自身默认）。

    DSH ``llm-pi-ai`` 的 zod schema 是 ``z.number().step(1).min(1)``（正整数），
    Pi 的 ``models.json`` 要求正数且在合成时对 ``<= 0`` 直接抛错。两个上游的
    口径只在整数上重合，因此这里统一按正整数校验——非整数只会被 Pi 接受、
    被 DSH 拒绝，写死在配置层可以避免注入出一个 DSH 起不来的覆盖文件。
    """
    if value is None:
        return 0
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{label}必须是整数") from exc
    if isinstance(value, float) and limit != value:
        raise ValidationError(f"{label}必须是整数")
    if limit == 0:
        return 0
    if limit < 0 or limit > MAX_TOKEN_LIMIT_TOKENS:
        raise ValidationError(
            f"{label}必须在 0（不声明）或 1-{MAX_TOKEN_LIMIT_TOKENS} 之间"
        )
    return limit


def normalize_context_window(value: int | None) -> int:
    """校验上下文长度；0 表示不声明（沿用 CLI 自身默认）。

    小窗口不再在保存时拒绝：注入侧会按最小兼容窗口抬升并由托管压缩预留
    35000 tokens（见 ``agent_workspace/compaction.py``）。
    """
    return normalize_token_limit(value, label="上下文长度")


def normalize_max_tokens(value: int | None) -> int:
    """校验单次输出上限；0 表示不声明（沿用 CLI 自身默认）。"""
    return normalize_token_limit(value, label="最大输出 token 数")


def _model_configs(
    rows: list[dict[str, Any]], *, previous: list[WorkspaceModel] | None = None
) -> list[WorkspaceModel]:
    """载入目录，或按规范化 ID 将提交的行合并进正在编辑的目录。"""
    if len(rows) > 200:
        raise ValidationError("最多可配置 200 个工作台模型")
    old = {item["id"]: item for item in previous or []}
    result: list[WorkspaceModel] = []
    seen: set[str] = set()
    for row in rows:
        raw_id = row.get("id") if isinstance(row, dict) else None
        model_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not model_id or len(model_id) > 256 or model_id in seen:
            raise ValidationError(f"模型 ID 不能为空、超过 256 字符或重复：{model_id!r}")
        seen.add(model_id)
        prior = old.get(model_id)
        vision = row.get("supports_vision", prior["supports_vision"] if prior else None)
        if vision is not None and not isinstance(vision, bool):
            raise ValidationError(f"模型 {model_id!r} 的图片输入设置必须是布尔值")
        if previous is not None and prior is None and vision is None:
            vision = False
        try:
            window = normalize_context_window(row.get("context_window", prior["context_window"] if prior else 0))
            output = normalize_max_tokens(row.get("max_tokens", prior["max_tokens"] if prior else 0))
        except ValidationError as exc:
            raise ValidationError(f"模型 {model_id!r}：{exc}") from exc
        result.append(workspace_model(model_id, context_window=window, max_tokens=output, supports_vision=vision))
    return result


def _legacy_catalog(
    current: dict[str, Any], models: list[str] | None, vision: dict[str, bool] | None,
    context_window: int | None, max_tokens: int | None,
) -> tuple[list[WorkspaceModel], int, int]:
    """兼容旧接口的整表写入，拒绝用不同的全局数值覆盖逐模型配置。"""
    ids = current["available_models"] if models is None else normalize_models(models)
    if vision is not None and vision.keys() - set(ids):
        raise ValidationError("支持图片的设置只能用于当前可用模型列表中的模型 ID")
    if vision is not None and not all(isinstance(value, bool) for value in vision.values()):
        raise ValidationError("图片输入设置必须是布尔值")
    vision = current["model_vision"] if vision is None else vision
    old = {item["id"]: item for item in current["model_configs"]}
    for field, requested in (("context_window", context_window), ("max_tokens", max_tokens)):
        if requested is not None and requested != current[field] and len({row[field] for row in old.values()}) > 1:
            raise ValidationError("各模型的 token 参数已分别配置，请刷新页面后按模型编辑")
    window = current["context_window"] if context_window is None else normalize_context_window(context_window)
    output = current["max_tokens"] if max_tokens is None else normalize_max_tokens(max_tokens)
    return _model_configs([
        {
            "id": model_id,
            "context_window": old[model_id]["context_window"] if model_id in old and window == current["context_window"] else window,
            "max_tokens": old[model_id]["max_tokens"] if model_id in old and output == current["max_tokens"] else output,
            "supports_vision": vision.get(model_id, None if model_id in old else False),
        }
        for model_id in ids
    ]), window, output


def _legacy_limit(values: set[int], empty: int = 0) -> int:
    # 旧读接口没有表达混合值的方式；0 保留无覆盖语义。
    return next(iter(values)) if len(values) == 1 else (0 if values else empty)


class DshConfigService:
    """DSH 配置的校验、脱敏与并发保护入口。"""

    def __init__(self, *, store, admins: set[str], access) -> None:
        self._store = store
        self.admins = admins
        self._access = access
        # 模型目录同步的进程内互斥锁，避免定时任务与手动触发重叠执行。
        self._model_sync_lock = threading.Lock()
        # 运行配置保存后的调度刷新回调（由 AgentBridgeService 装配）。
        self._runtime_config_saved_hook = None

    def set_runtime_config_saved_hook(self, callback) -> None:
        """注册运行配置保存后的回调，用于刷新模型同步等调度器。"""
        self._runtime_config_saved_hook = callback

    # -- 远程浏览器用户级偏好 --

    def browser_resolution_for_user(self, user_id: str) -> str:
        """读取业务用户的远程浏览器分辨率偏好；未保存或非法旧值回落默认 1600x900。"""
        raw = self._repo.get_browser_resolution(user_id)
        if not raw:
            return DEFAULT_BROWSER_RESOLUTION
        try:
            return normalize_browser_resolution(raw)
        except ValidationError:
            logger.warning(
                "已保存的远程浏览器分辨率偏好非法，回退默认值 user=%s value=%s",
                user_id,
                raw,
            )
            return DEFAULT_BROWSER_RESOLUTION

    def browser_runtime_for_user(self, user_id: str) -> str:
        """读取业务用户的远程浏览器运行位置偏好；未保存或非法旧值回落 local。"""
        raw = self._repo.get_browser_runtime_location(user_id)
        if not raw:
            return DEFAULT_BROWSER_RUNTIME_LOCATION
        try:
            return normalize_browser_runtime_location(raw)
        except ValidationError:
            logger.warning(
                "已保存的远程浏览器运行位置偏好非法，回退默认值 user=%s value=%s",
                user_id,
                raw,
            )
            return DEFAULT_BROWSER_RUNTIME_LOCATION

    def _browser_remote_available(self) -> tuple[bool, str]:
        config = self._resolve_runtime_config()
        remote = {
            "ssh_target": config.get("browser_remote_ssh_target"),
            "ssh_key_path": config.get("browser_remote_ssh_key_path"),
            "data_root": config.get("browser_remote_data_root"),
            "home_root": config.get("browser_remote_home_root"),
            "port_pool": config.get("browser_remote_port_pool"),
            "internal_base_url": config.get("browser_remote_internal_base_url"),
        }
        missing = remote_config_missing_fields(remote)
        if missing:
            return False, f"管理员尚未配置远程容器运行时：{'、'.join(missing)}"
        return True, ""

    def get_browser_preferences(self, actor: str) -> dict[str, Any]:
        """返回当前用户的远程浏览器偏好（分辨率与运行位置）及远程可用性。"""
        remote_configured, remote_reason = self._browser_remote_available()
        return {
            "resolution": self.browser_resolution_for_user(actor),
            "options": list(BROWSER_RESOLUTION_OPTIONS),
            "default_resolution": DEFAULT_BROWSER_RESOLUTION,
            "runtime_location": self.browser_runtime_for_user(actor),
            "runtime_options": list(BROWSER_RUNTIME_LOCATIONS),
            "default_runtime_location": DEFAULT_BROWSER_RUNTIME_LOCATION,
            "remote_configured": remote_configured,
            "remote_unavailable_reason": remote_reason,
        }

    def save_browser_preferences(
        self,
        actor: str,
        resolution: str | None = None,
        runtime_location: str | None = None,
    ) -> dict[str, Any]:
        """保存当前用户的远程浏览器偏好（只影响该用户自己的容器）。"""
        if resolution is None and runtime_location is None:
            raise ValidationError("至少需要提交分辨率或运行位置偏好")
        cleaned_resolution = normalize_browser_resolution(resolution) if resolution is not None else None
        cleaned_location = (
            normalize_browser_runtime_location(runtime_location)
            if runtime_location is not None
            else None
        )
        if cleaned_location == "remote":
            remote_configured, remote_reason = self._browser_remote_available()
            if not remote_configured:
                raise ValidationError(remote_reason)
        saved = self._repo.save_browser_preferences(
            actor,
            resolution=cleaned_resolution,
            runtime_location=cleaned_location,
        )
        logger.info(
            "远程浏览器偏好已保存 user=%s resolution=%s runtime_location=%s",
            actor,
            saved.get("resolution"),
            saved.get("runtime_location"),
        )
        return {
            **self.get_browser_preferences(actor),
            "updated_at": saved.get("updated_at"),
        }

    # -- 组级配置 --

    def list_group_configs(self, actor: str) -> list[dict[str, Any]]:
        require_admin_user(actor, self.admins)
        return [self._public_group_config(config) for config in self._repo.list_group_configs()]

    def get_group_config(self, actor: str, group_key: str) -> dict[str, Any]:
        require_admin_user(actor, self.admins)
        config = self._repo.get_group_config(group_key)
        if config is None:
            raise ValidationError(f"小组 {group_key} 尚未配置 DSH")
        return self._public_group_config(config)

    def group_config_for_runtime(self, group_key: str) -> dict[str, Any] | None:
        """runtime 启动注入用读取入口：返回含 api_key 原值的完整组配置。"""
        return self._repo.get_group_config(group_key)

    def save_group_config(
        self,
        actor: str,
        *,
        group_key: str,
        linux_user: str = "",
        default_model: str = "",
        api_key: str | None = None,
        clear_api_key: bool = False,
        expected_edit_token: str | None = None,
    ) -> dict[str, Any]:
        require_admin_user(actor, self.admins)
        normalized_group = group_key.strip().lower()
        if not normalized_group:
            raise ValidationError("小组标识不能为空")
        if self._access.repository.get_group(normalized_group) is None:
            raise ValidationError(f"小组 {normalized_group} 不存在，请先在小组权限页创建")

        resolved_linux_user = linux_user.strip() or normalized_group
        if not _LINUX_USER_PATTERN.fullmatch(resolved_linux_user):
            raise ValidationError(f"Linux 用户名不合法：{resolved_linux_user!r}")

        cleaned_default = default_model.strip()
        if clear_api_key and api_key and api_key.strip():
            raise ValidationError("不能同时设置和清除 API Key")

        with self._store.transaction():
            current = self._repo.get_group_config(normalized_group)
            require_edit_token(
                expected_edit_token, self._group_config_snapshot(current),
                resource_type="DSH 组配置", resource_key=normalized_group, actor=actor,
            )
            if cleaned_default and cleaned_default not in self._resolve_runtime_config()["available_models"]:
                raise ValidationError(
                    f"默认模型 {cleaned_default!r} 不在全局可用模型列表中，请先在运行配置里添加该模型"
                )
            saved = self._repo.save_group_config(
                group_key=normalized_group,
                linux_user=resolved_linux_user,
                default_model=cleaned_default,
                api_key=api_key.strip() if api_key else None,
                clear_api_key=clear_api_key,
                updated_by=actor,
            )
        logger.info(
            "DSH 组配置已保存 group=%s linux_user=%s default_model=%s api_key_set=%s actor=%s",
            normalized_group,
            resolved_linux_user,
            cleaned_default,
            bool(saved.get("api_key")),
            actor,
        )
        return self._public_group_config(saved)

    # -- 全局运行配置 --

    def get_runtime_config(self, actor: str) -> dict[str, Any]:
        require_admin_user(actor, self.admins)
        resolved = self._resolve_runtime_config()
        return attach_edit_token(
            self._public_runtime_config(resolved),
            self._runtime_config_snapshot(resolved),
        )

    def runtime_config_for_runtime(self) -> dict[str, Any]:
        """runtime 服务读取入口：补齐默认值与 Base URL 回落，不附带 edit token。"""
        return self._resolve_runtime_config()

    def fetch_models(
        self,
        actor: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """从 OpenAI 兼容端点拉取模型列表，并解析上下文与图片元数据。

        ``base_url`` 为 ``None`` 表示请求未携带，沿用已保存的公共接入（缺省
        回落公共模型配置）；空字符串表示表单已清空，直接回落到公共模型配置。
        ``api_key`` 只用于本次拉取，不持久化、不写日志或异常信息。
        """
        require_admin_user(actor, self.admins)
        if base_url is None:
            runtime = self._resolve_runtime_config()
            endpoint = normalize_base_url(str(runtime.get("base_url") or ""))
            source = "saved" if runtime.get("base_url_source") == "global" else "public_model_config"
            if not endpoint:
                raise ValidationError("尚未配置 Base URL，请填写 Base URL 或先配置 Agent 工作台公共模型接入")
        else:
            supplied = normalize_base_url(base_url)
            if supplied:
                endpoint = supplied
                source = "form"
            else:
                endpoint = normalize_base_url(self._public_config_base_url())
                source = "public_model_config"
                if not endpoint:
                    raise ValidationError("表单 Base URL 为空，且公共模型配置尚未设置 Base URL")
        if api_key is None:
            key = str(self._resolve_runtime_config().get("model_sync_api_key") or "").strip()
        else:
            key = str(api_key or "").strip()
        if len(key) > 4096:
            raise ValidationError("API Key 过长")
        if "\n" in key or "\r" in key:
            raise ValidationError("API Key 格式不正确")
        models = fetch_workspace_models(endpoint, api_key=key)
        logger.info(
            "工作台模型列表获取完成 base_url=%s source=%s count=%d actor=%s",
            redact_base_url(endpoint),
            source,
            len(models),
            actor,
        )
        return {"base_url": endpoint, "base_url_source": source, "models": models}

    def save_runtime_config(
        self,
        actor: str,
        *,
        web_command: str,
        idle_timeout_minutes: int,
        base_url: str = "",
        available_models: list[str] | None = None,
        model_vision: dict[str, bool] | None = None,
        pi_web_command: str | None = None,
        orca_command: str | None = None,
        context_window: int | None = None,
        max_tokens: int | None = None,
        model_configs: list[dict[str, Any]] | None = None,
        default_model: str | None = None,
        ai_vision_enabled: bool | None = None,
        ai_vision_url: str | None = None,
        ai_vision_email: str | None = None,
        ai_vision_password: str | None = None,
        clear_ai_vision_password: bool = False,
        ai_vision_space_id: str | None = None,
        ai_vision_collection_mode: str | None = None,
        browser_enabled: bool | None = None,
        browser_image: str | None = None,
        browser_idle_timeout_minutes: int | None = None,
        browser_max_containers: int | None = None,
        browser_memory_mb: int | None = None,
        browser_cpus: int | None = None,
        browser_internal_base_url: str | None = None,
        browser_gpu_mode: str | None = None,
        browser_gpu_device: str | None = None,
        browser_gpu_method: str | None = None,
        browser_remote_ssh_target: str | None = None,
        browser_remote_ssh_port: int | None = None,
        browser_remote_ssh_key_path: str | None = None,
        clear_browser_remote_ssh_key_path: bool = False,
        browser_remote_proxy_host: str | None = None,
        browser_remote_data_root: str | None = None,
        browser_remote_home_root: str | None = None,
        browser_remote_port_pool: str | None = None,
        browser_remote_cpus: int | None = None,
        browser_remote_memory_mb: int | None = None,
        browser_remote_internal_base_url: str | None = None,
        model_sync_enabled: bool | None = None,
        model_sync_interval_minutes: int | None = None,
        model_sync_api_key: str | None = None,
        clear_model_sync_api_key: bool = False,
        expected_edit_token: str | None = None,
    ) -> dict[str, Any]:
        require_admin_user(actor, self.admins)
        with self._store.transaction():
            current = self._resolve_runtime_config()
            require_edit_token(
                expected_edit_token,
                self._runtime_config_snapshot(current),
                resource_type="DSH 运行配置",
                resource_key="global",
                actor=actor,
            )
            cleaned_command = normalize_web_command(web_command)
            cleaned_timeout = normalize_idle_timeout_minutes(idle_timeout_minutes)
            # ``None`` 表示"本次请求未携带"（旧客户端不认识该字段）：保留已保存值，
            # 不能回落到默认值——否则任何旧客户端保存一次配置就会静默清掉管理员
            # 自定义的 Pi 启动命令。显式传空串表示"恢复默认"。
            cleaned_pi_command = (
                normalize_pi_web_command(pi_web_command)
                if pi_web_command is not None
                else str(current.get("pi_web_command") or "") or normalize_pi_web_command("")
            )
            cleaned_orca_command = (
                normalize_orca_command(orca_command)
                if orca_command is not None
                else str(current.get("orca_command") or "") or normalize_orca_command("")
            )
            if model_configs is None:
                catalog, empty_window, empty_output = _legacy_catalog(
                    current, available_models, model_vision, context_window, max_tokens,
                )
            else:
                if any(value is not None for value in (available_models, model_vision, context_window, max_tokens)):
                    raise ValidationError("不能同时提交逐模型配置和旧版全局模型参数")
                catalog = _model_configs(model_configs, previous=current["model_configs"])
                empty_window = empty_output = 0
            cleaned_models = [model["id"] for model in catalog]
            cleaned_vision = {
                model["id"]: model["supports_vision"] for model in catalog if model["supports_vision"] is not None
            }
            cleaned_default = current["default_model"] if default_model is None else default_model.strip()
            if cleaned_default and cleaned_default not in cleaned_models:
                raise ValidationError(f"全局默认模型 {cleaned_default!r} 不在可用列表，请先更改或清除默认模型")
            removed = set(current["available_models"]) - set(cleaned_models)
            if removed:
                in_use = [
                    f'{group["group_key"]}（{group["default_model"]}）'
                    for group in self._repo.list_group_configs() if group["default_model"] in removed
                ]
                if in_use:
                    raise ValidationError(f"请先更改这些小组的默认模型：{'、'.join(in_use)}")
            current_ai = current["ai_vision"]
            resolved_ai_enabled = (
                current_ai["enabled"] if ai_vision_enabled is None else bool(ai_vision_enabled)
            )
            resolved_ai_url = (
                current_ai["url"] if ai_vision_url is None else normalize_ai_vision_url(ai_vision_url)
            )
            resolved_ai_email = (
                current_ai["email"] if ai_vision_email is None else normalize_ai_vision_email(ai_vision_email)
            )
            resolved_ai_space = (
                current_ai["space_id"] if ai_vision_space_id is None
                else normalize_ai_vision_space_id(ai_vision_space_id)
            )
            resolved_ai_mode = (
                current_ai["collection_mode"] if ai_vision_collection_mode is None
                else normalize_ai_vision_collection_mode(ai_vision_collection_mode)
            )
            if clear_ai_vision_password and ai_vision_password:
                raise ValidationError("不能同时设置和清除 AI Vision 密码")
            resolved_ai_password = current_ai["password"]
            if clear_ai_vision_password:
                resolved_ai_password = ""
            elif ai_vision_password is not None and str(ai_vision_password) != "":
                resolved_ai_password = normalize_ai_vision_password(ai_vision_password)
            if resolved_ai_enabled and not (resolved_ai_url and resolved_ai_email and resolved_ai_password):
                raise ValidationError("启用 AI Vision 接入前必须填写 URL、登录邮箱和登录密码")
            resolved_browser_enabled = (
                bool(current["browser_enabled"]) if browser_enabled is None else bool(browser_enabled)
            )
            resolved_browser_image = normalize_browser_image(
                current["browser_image"] if browser_image is None else browser_image
            )
            resolved_browser_idle = normalize_browser_idle_timeout_minutes(
                current["browser_idle_timeout_minutes"]
                if browser_idle_timeout_minutes is None else browser_idle_timeout_minutes
            )
            resolved_browser_max = normalize_browser_max_containers(
                current["browser_max_containers"]
                if browser_max_containers is None else browser_max_containers
            )
            resolved_browser_memory = normalize_browser_memory_mb(
                current["browser_memory_mb"]
                if browser_memory_mb is None else browser_memory_mb
            )
            resolved_browser_cpus = normalize_browser_cpus(
                current["browser_cpus"] if browser_cpus is None else browser_cpus
            )
            resolved_browser_internal_url = normalize_browser_internal_base_url(
                current["browser_internal_base_url"]
                if browser_internal_base_url is None else browser_internal_base_url
            )
            resolved_browser_gpu_mode = normalize_browser_gpu_mode(
                current["browser_gpu_mode"]
                if browser_gpu_mode is None else browser_gpu_mode
            )
            resolved_browser_gpu_method = normalize_browser_gpu_method(
                current["browser_gpu_method"]
                if browser_gpu_method is None else browser_gpu_method
            )
            if browser_gpu_device is None:
                # 旧客户端/模式切换未显式提交设备时保留兼容值；旧设备与当前模式
                # 不兼容（例如 nvidia -> vaapi 或 auto）则自动清空，避免保存失败或
                # 把 VAAPI 路径误当作 NVIDIA 选择器静默回退 CPU。
                legacy_device = str(current["browser_gpu_device"] or "").strip()
                if legacy_device and not browser_gpu_device_compatible(
                    legacy_device, mode=resolved_browser_gpu_mode
                ):
                    logger.info(
                        "远程浏览器 GPU 设备与当前模式不兼容，已自动清空 mode=%s",
                        resolved_browser_gpu_mode,
                    )
                    legacy_device = ""
                resolved_browser_gpu_device = legacy_device
            else:
                resolved_browser_gpu_device = normalize_browser_gpu_device(
                    browser_gpu_device,
                    mode=resolved_browser_gpu_mode,
                )
            resolved_remote_target = normalize_remote_ssh_target(
                current["browser_remote_ssh_target"]
                if browser_remote_ssh_target is None
                else browser_remote_ssh_target
            )
            resolved_remote_port = normalize_remote_ssh_port(
                current["browser_remote_ssh_port"]
                if browser_remote_ssh_port is None
                else browser_remote_ssh_port
            )
            if clear_browser_remote_ssh_key_path and browser_remote_ssh_key_path:
                raise ValidationError("不能同时设置和清除 SSH 私钥路径")
            resolved_remote_key_path = str(current.get("browser_remote_ssh_key_path") or "")
            if clear_browser_remote_ssh_key_path:
                resolved_remote_key_path = ""
            elif browser_remote_ssh_key_path is not None and str(browser_remote_ssh_key_path) != "":
                resolved_remote_key_path = normalize_remote_ssh_key_path(browser_remote_ssh_key_path)
            resolved_remote_proxy_host = normalize_remote_proxy_host(
                current["browser_remote_proxy_host"]
                if browser_remote_proxy_host is None
                else browser_remote_proxy_host
            )
            resolved_remote_data_root = normalize_remote_root_path(
                current["browser_remote_data_root"]
                if browser_remote_data_root is None
                else browser_remote_data_root,
                label="远端数据根目录",
                default=DEFAULT_REMOTE_DATA_ROOT,
            )
            resolved_remote_home_root = normalize_remote_root_path(
                current["browser_remote_home_root"]
                if browser_remote_home_root is None
                else browser_remote_home_root,
                label="远端 home 根路径",
                allow_empty=True,
            )
            resolved_remote_port_pool = normalize_remote_port_pool(
                current["browser_remote_port_pool"]
                if browser_remote_port_pool is None
                else browser_remote_port_pool
            )
            resolved_remote_cpus = normalize_remote_cpus(
                current["browser_remote_cpus"]
                if browser_remote_cpus is None
                else browser_remote_cpus
            )
            resolved_remote_memory = normalize_remote_memory_mb(
                current["browser_remote_memory_mb"]
                if browser_remote_memory_mb is None
                else browser_remote_memory_mb
            )
            resolved_remote_internal_url = normalize_remote_internal_base_url(
                current["browser_remote_internal_base_url"]
                if browser_remote_internal_base_url is None
                else browser_remote_internal_base_url
            )
            resolved_sync_enabled = (
                bool(current.get("model_sync_enabled")) if model_sync_enabled is None
                else bool(model_sync_enabled)
            )
            resolved_sync_interval = (
                _resolve_sync_interval(current.get("model_sync_interval_minutes"))
                if model_sync_interval_minutes is None
                else normalize_model_sync_interval_minutes(model_sync_interval_minutes)
            )
            if clear_model_sync_api_key and model_sync_api_key:
                raise ValidationError("不能同时设置和清除模型同步 API Key")
            resolved_sync_key = str(current.get("model_sync_api_key") or "")
            if clear_model_sync_api_key:
                resolved_sync_key = ""
            elif model_sync_api_key is not None and str(model_sync_api_key).strip():
                resolved_sync_key = normalize_model_sync_api_key(model_sync_api_key)
            saved = self._repo.save_runtime_config(
                web_command=cleaned_command,
                pi_web_command=cleaned_pi_command,
                orca_command=cleaned_orca_command,
                idle_timeout_minutes=cleaned_timeout,
                base_url=normalize_base_url(base_url),
                available_models=cleaned_models,
                model_vision=cleaned_vision,
                context_window=_legacy_limit({row["context_window"] for row in catalog}, empty_window),
                max_tokens=_legacy_limit({row["max_tokens"] for row in catalog}, empty_output),
                model_configs=catalog,
                default_model=cleaned_default,
                ai_vision_enabled=resolved_ai_enabled,
                ai_vision_url=resolved_ai_url,
                ai_vision_email=resolved_ai_email,
                ai_vision_password=resolved_ai_password,
                ai_vision_space_id=resolved_ai_space,
                ai_vision_collection_mode=resolved_ai_mode,
                browser_enabled=resolved_browser_enabled,
                browser_image=resolved_browser_image,
                browser_idle_timeout_minutes=resolved_browser_idle,
                browser_max_containers=resolved_browser_max,
                browser_memory_mb=resolved_browser_memory,
                browser_cpus=resolved_browser_cpus,
                browser_internal_base_url=resolved_browser_internal_url,
                browser_gpu_mode=resolved_browser_gpu_mode,
                browser_gpu_device=resolved_browser_gpu_device,
                browser_gpu_method=resolved_browser_gpu_method,
                browser_remote_ssh_target=resolved_remote_target,
                browser_remote_ssh_port=resolved_remote_port,
                browser_remote_ssh_key_path=resolved_remote_key_path,
                browser_remote_proxy_host=resolved_remote_proxy_host,
                browser_remote_data_root=resolved_remote_data_root,
                browser_remote_home_root=resolved_remote_home_root,
                browser_remote_port_pool=resolved_remote_port_pool,
                browser_remote_cpus=resolved_remote_cpus,
                browser_remote_memory_mb=resolved_remote_memory,
                browser_remote_internal_base_url=resolved_remote_internal_url,
                model_sync_enabled=resolved_sync_enabled,
                model_sync_interval_minutes=resolved_sync_interval,
                model_sync_api_key=resolved_sync_key,
            )
        resolved = self._resolve_runtime_config_from(saved)
        logger.info(
            "DSH 运行配置已保存 web_command=%s idle_timeout_minutes=%s models=%d "
            "ai_vision_enabled=%s ai_vision_url=%s ai_vision_password_set=%s actor=%s",
            cleaned_command,
            cleaned_timeout,
            len(resolved["available_models"]),
            resolved["ai_vision"]["enabled"],
            resolved["ai_vision"]["url"] or "-",
            bool(resolved["ai_vision"]["password"]),
            actor,
        )
        if self._runtime_config_saved_hook is not None:
            try:
                self._runtime_config_saved_hook()
            except Exception:
                logger.warning("运行配置保存后刷新调度器失败", exc_info=True)
        return attach_edit_token(
            self._public_runtime_config(resolved),
            self._runtime_config_snapshot(resolved),
        )

    def model_binding_for(self, group_key: str) -> dict[str, Any]:
        """汇总注入 DSH 进程的模型接入信息（公共接入 + 组级默认模型与密钥）。"""
        runtime = self._resolve_runtime_config()
        group = self._repo.get_group_config(group_key) or {}
        group_default = str(group.get("default_model") or "")
        return {
            "base_url": runtime["base_url"],
            "base_url_source": runtime["base_url_source"],
            "model_configs": runtime["model_configs"],
            "default_model": group_default if group_default in runtime["available_models"] else runtime["default_model"],
            "group_default_model": group_default,
            "api_key": str(group.get("api_key") or ""),
        }

    # -- LiteLLM 模型目录同步 --

    def sync_models_now(self, actor: str) -> dict[str, Any]:
        """管理员手动触发一次模型目录同步。"""
        require_admin_user(actor, self.admins)
        return self.run_model_sync()

    def run_model_sync(self) -> dict[str, Any]:
        """以系统身份执行一次模型目录同步；进程内锁保证不重入。"""
        with self._model_sync_lock:
            return self._run_model_sync_locked()

    def _run_model_sync_locked(self) -> dict[str, Any]:
        runtime = self._resolve_runtime_config()
        run_at = utc_iso()
        endpoint = str(runtime.get("base_url") or "").strip()
        if not endpoint:
            message = "尚未配置 Base URL，跳过模型目录同步"
            logger.warning("模型目录同步跳过：%s", message)
            with self._store.transaction():
                self._repo.update_model_sync_status(last_run_at=run_at, last_error=message)
            return self._model_sync_result("skipped", changed=False, added=0, removed=0)

        try:
            fetched = fetch_workspace_models(
                endpoint,
                api_key=str(runtime.get("model_sync_api_key") or ""),
                include_model_info=True,
            )
            if not fetched:
                logger.warning(
                    "模型目录同步返回空列表，按有效结果清空工作台模型目录 base_url=%s",
                    redact_base_url(endpoint),
                )
            merged = merge_catalog(list(runtime["model_configs"]), fetched)
            catalog = _model_configs([dict(item) for item in merged.models])
            catalog_ids = {str(model["id"]) for model in catalog}
            changed = [dict(item) for item in catalog] != [dict(item) for item in runtime["model_configs"]]
            current_default = str(runtime.get("default_model") or "")
            new_default = fallback_default_model(current_default, catalog) if changed else current_default
            invalid_groups: list[str] = []
            if changed:
                for group in self._repo.list_group_configs():
                    value = str(group.get("default_model") or "")
                    if value and value not in catalog_ids:
                        invalid_groups.append(str(group["group_key"]))
            summary = {
                "added": merged.added,
                "removed": merged.removed,
                "total": len(catalog),
                "changed": changed,
            }
            with self._store.transaction():
                if changed:
                    self._repo.save_model_catalog(
                        available_models=[model["id"] for model in catalog],
                        model_vision={
                            model["id"]: model["supports_vision"]
                            for model in catalog
                            if model["supports_vision"] is not None
                        },
                        context_window=_legacy_limit(
                            {row["context_window"] for row in catalog}, 0
                        ),
                        max_tokens=_legacy_limit({row["max_tokens"] for row in catalog}, 0),
                        model_configs=catalog,
                        default_model=new_default,
                    )
                    self._repo.clear_group_default_models(invalid_groups)
                self._repo.update_model_sync_status(
                    last_run_at=run_at,
                    last_success_at=run_at,
                    last_error="",
                    last_summary=summary,
                )
        except ValidationError as exc:
            message = str(exc) or "模型目录同步失败"
            logger.warning(
                "模型目录同步失败 base_url=%s error=%s",
                redact_base_url(endpoint),
                message,
            )
            with self._store.transaction():
                self._repo.update_model_sync_status(last_run_at=run_at, last_error=message)
            return self._model_sync_result("failed", changed=False, added=0, removed=0)
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            logger.error(
                "模型目录同步异常 base_url=%s error=%s",
                redact_base_url(endpoint),
                message,
                exc_info=True,
            )
            with self._store.transaction():
                self._repo.update_model_sync_status(last_run_at=run_at, last_error=message)
            return self._model_sync_result("failed", changed=False, added=0, removed=0)
        if changed:
            logger.info(
                "模型目录同步完成 base_url=%s total=%d added=%d removed=%d",
                redact_base_url(endpoint),
                len(catalog),
                merged.added,
                merged.removed,
            )
        else:
            logger.info(
                "模型目录同步完成，目录无变化 base_url=%s total=%d",
                redact_base_url(endpoint),
                len(catalog),
            )
        return self._model_sync_result(
            "succeeded", changed=changed, added=merged.added, removed=merged.removed
        )

    def _model_sync_result(
        self, status: str, *, changed: bool, added: int, removed: int
    ) -> dict[str, Any]:
        runtime = self._resolve_runtime_config()
        return {
            "status": status,
            "changed": bool(changed),
            "added": added,
            "removed": removed,
            "total": len(runtime["model_configs"]),
            "last_run_at": str(runtime.get("model_sync_last_run_at") or ""),
            "last_success_at": str(runtime.get("model_sync_last_success_at") or ""),
            "last_error": str(runtime.get("model_sync_last_error") or ""),
            "last_summary": dict(runtime.get("model_sync_last_summary") or {}),
        }

    # -- 内部工具 --

    @property
    def _repo(self):
        return self._store.dsh_config

    def _public_config_base_url(self) -> str:
        """「公共模型配置」的 Base URL，作为全局 Base URL 留空时的回落值。"""
        config = self._store.get_retrieval_probe_llm_config()
        return str(config.get("base_url") or "").strip().rstrip("/")

    def _resolve_runtime_config(self) -> dict[str, Any]:
        return self._resolve_runtime_config_from(self._repo.get_runtime_config())

    def _resolve_runtime_config_from(self, raw: dict[str, Any]) -> dict[str, Any]:
        command = str(raw.get("web_command") or "").strip() or DEFAULT_DSH_WEB_COMMAND
        try:
            timeout = int(raw.get("idle_timeout_minutes") or 0)
        except (TypeError, ValueError):
            timeout = 0
        if timeout <= 0:
            timeout = DEFAULT_IDLE_TIMEOUT_MINUTES
        base_url = str(raw.get("base_url") or "").strip().rstrip("/")
        resolved_base_url = base_url
        source = "global" if base_url else ""
        if not base_url:
            resolved_base_url = self._public_config_base_url()
            source = "public_model_config" if resolved_base_url else ""
        pi_command = str(raw.get("pi_web_command") or "").strip() or DEFAULT_PI_WEB_COMMAND
        # 读路径保持宽松：历史脏值不得阻断全局配置读取、DSH/Pi 启动或空闲回收；
        # 写入时 normalize_orca_command 严格校验。
        orca_command = str(raw.get("orca_command") or "").strip() or DEFAULT_ORCA_SERVE_COMMAND
        catalog = raw.get("model_configs")
        if catalog is None:
            catalog = [
                {
                    "id": model_id, "context_window": raw.get("context_window"), "max_tokens": raw.get("max_tokens"),
                    "supports_vision": raw["model_vision"].get(model_id),
                }
                for model_id in normalize_models(raw.get("available_models"))
            ]
        models = _model_configs(catalog)
        ai_vision = {
            "enabled": bool(raw.get("ai_vision_enabled")),
            "url": str(raw.get("ai_vision_url") or "").strip().rstrip("/"),
            "email": str(raw.get("ai_vision_email") or "").strip(),
            "password": str(raw.get("ai_vision_password") or ""),
            "space_id": str(raw.get("ai_vision_space_id") or "").strip(),
            "collection_mode": (
                str(raw.get("ai_vision_collection_mode") or "full").strip().lower()
                if str(raw.get("ai_vision_collection_mode") or "full").strip().lower() in {"full", "privacy"}
                else "full"
            ),
        }
        browser_enabled = raw.get("browser_enabled")
        browser_image = str(raw.get("browser_image") or "").strip() or DEFAULT_BROWSER_IMAGE
        try:
            browser_idle = int(raw.get("browser_idle_timeout_minutes") or 0)
        except (TypeError, ValueError):
            browser_idle = 0
        if browser_idle <= 0:
            browser_idle = DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES
        try:
            browser_max = int(raw.get("browser_max_containers") or 0)
        except (TypeError, ValueError):
            browser_max = 0
        if browser_max <= 0:
            browser_max = DEFAULT_BROWSER_MAX_CONTAINERS
        try:
            browser_memory = int(raw.get("browser_memory_mb") or 0)
        except (TypeError, ValueError):
            browser_memory = 0
        if browser_memory <= 0:
            browser_memory = DEFAULT_BROWSER_MEMORY_MB
        browser_cpus_value = _saved_browser_cpus(raw.get("browser_cpus"))
        remote_ssh_target = _saved_remote_value(
            normalize_remote_ssh_target,
            raw.get("browser_remote_ssh_target") or "",
            "",
            label="SSH 目标",
        )
        remote_ssh_port = _saved_remote_value(
            normalize_remote_ssh_port,
            raw.get("browser_remote_ssh_port") or DEFAULT_REMOTE_SSH_PORT,
            DEFAULT_REMOTE_SSH_PORT,
            label="SSH 端口",
        )
        remote_ssh_key_path = _saved_remote_value(
            normalize_remote_ssh_key_path,
            raw.get("browser_remote_ssh_key_path") or "",
            "",
            label="SSH 私钥路径",
        )
        remote_proxy_host = _saved_remote_value(
            normalize_remote_proxy_host,
            raw.get("browser_remote_proxy_host") or "",
            "",
            label="远端代理主机地址",
        )
        try:
            remote_data_root = normalize_remote_root_path(
                raw.get("browser_remote_data_root") or DEFAULT_REMOTE_DATA_ROOT,
                label="远端数据根目录",
                default=DEFAULT_REMOTE_DATA_ROOT,
            )
        except ValidationError:
            logger.warning("已保存的远程浏览器远端数据根目录非法，回退默认值 config=global")
            remote_data_root = DEFAULT_REMOTE_DATA_ROOT
        try:
            remote_home_root = normalize_remote_root_path(
                raw.get("browser_remote_home_root") or "",
                label="远端 home 根路径",
                allow_empty=True,
            )
        except ValidationError:
            logger.warning("已保存的远程浏览器远端 home 根路径非法，回退为空 config=global")
            remote_home_root = ""
        remote_port_pool = _saved_remote_value(
            normalize_remote_port_pool,
            raw.get("browser_remote_port_pool") or DEFAULT_REMOTE_PORT_POOL,
            DEFAULT_REMOTE_PORT_POOL,
            label="远端端口池",
        )
        remote_cpus = _saved_remote_value(
            normalize_remote_cpus,
            raw.get("browser_remote_cpus") or DEFAULT_REMOTE_CPUS,
            DEFAULT_REMOTE_CPUS,
            label="远端 CPU",
        )
        remote_memory = _saved_remote_value(
            normalize_remote_memory_mb,
            raw.get("browser_remote_memory_mb") or DEFAULT_REMOTE_MEMORY_MB,
            DEFAULT_REMOTE_MEMORY_MB,
            label="远端内存",
        )
        remote_internal_url = _saved_remote_value(
            normalize_remote_internal_base_url,
            raw.get("browser_remote_internal_base_url") or "",
            "",
            label="远端内部访问地址",
        )
        remote_configured = remote_config_complete({
            "ssh_target": remote_ssh_target,
            "ssh_key_path": remote_ssh_key_path,
            "data_root": remote_data_root,
            "home_root": remote_home_root,
            "port_pool": remote_port_pool,
            "internal_base_url": remote_internal_url,
        })
        return {
            "web_command": command,
            "pi_web_command": pi_command,
            "orca_command": orca_command,
            "idle_timeout_minutes": timeout,
            "saved_base_url": base_url,
            "base_url": resolved_base_url,
            "base_url_source": source,
            "available_models": [model["id"] for model in models],
            "model_vision": {model["id"]: model["supports_vision"] for model in models if model["supports_vision"] is not None},
            "context_window": _legacy_limit({row["context_window"] for row in models}, normalize_context_window(raw.get("context_window"))),
            "max_tokens": _legacy_limit({row["max_tokens"] for row in models}, normalize_max_tokens(raw.get("max_tokens"))),
            "model_configs": models,
            "default_model": str(raw.get("default_model") or ""),
            "ai_vision": ai_vision,
            "browser_enabled": True if browser_enabled is None else bool(browser_enabled),
            "browser_image": browser_image,
            "browser_idle_timeout_minutes": browser_idle,
            "browser_max_containers": browser_max,
            "browser_memory_mb": browser_memory,
            "browser_cpus": browser_cpus_value,
            "browser_internal_base_url": str(raw.get("browser_internal_base_url") or "").strip().rstrip("/"),
            "browser_gpu_mode": normalize_gpu_mode_input(raw.get("browser_gpu_mode")),
            "browser_gpu_device": str(raw.get("browser_gpu_device") or "").strip()[:256],
            "browser_gpu_method": normalize_gpu_method_input(raw.get("browser_gpu_method")),
            "browser_remote_ssh_target": remote_ssh_target,
            "browser_remote_ssh_port": remote_ssh_port,
            "browser_remote_ssh_key_path": remote_ssh_key_path,
            "browser_remote_proxy_host": remote_proxy_host,
            "browser_remote_data_root": remote_data_root,
            "browser_remote_home_root": remote_home_root,
            "browser_remote_port_pool": remote_port_pool,
            "browser_remote_cpus": remote_cpus,
            "browser_remote_memory_mb": remote_memory,
            "browser_remote_internal_base_url": remote_internal_url,
            "browser_remote_configured": remote_configured,
            "model_sync_enabled": bool(raw.get("model_sync_enabled")),
            "model_sync_interval_minutes": _resolve_sync_interval(raw.get("model_sync_interval_minutes")),
            "model_sync_api_key": str(raw.get("model_sync_api_key") or ""),
            "model_sync_last_run_at": str(raw.get("model_sync_last_run_at") or ""),
            "model_sync_last_success_at": str(raw.get("model_sync_last_success_at") or ""),
            "model_sync_last_error": str(raw.get("model_sync_last_error") or ""),
            "model_sync_last_summary": (
                dict(raw.get("model_sync_last_summary"))
                if isinstance(raw.get("model_sync_last_summary"), dict)
                else {}
            ),
            "updated_at": raw.get("updated_at"),
        }

    def ai_vision_config_for_runtime(self) -> dict[str, Any]:
        """runtime 启动准备入口：返回含密码原值的 AI Vision 配置（不进入公开响应）。"""
        return dict(self._resolve_runtime_config()["ai_vision"])

    def browser_config_for_runtime(self) -> dict[str, Any]:
        """远程浏览器容器启动入口：返回已校验的容器配置。"""
        config = self._resolve_runtime_config()
        return {
            "enabled": bool(config["browser_enabled"]),
            "image": str(config["browser_image"]),
            "idle_timeout_minutes": int(config["browser_idle_timeout_minutes"]),
            "max_containers": int(config["browser_max_containers"]),
            "memory_mb": int(config["browser_memory_mb"]),
            "cpus": int(config["browser_cpus"]),
            "internal_base_url": str(config["browser_internal_base_url"]),
            "gpu_mode": str(config["browser_gpu_mode"]),
            "gpu_device": str(config["browser_gpu_device"]),
            "gpu_method": str(config["browser_gpu_method"]),
            "remote": {
                "ssh_target": str(config.get("browser_remote_ssh_target") or ""),
                "ssh_port": int(config.get("browser_remote_ssh_port") or DEFAULT_REMOTE_SSH_PORT),
                # 私钥仅以路径保存在服务私有配置中，不下发 API/日志。
                "ssh_key_path": str(config.get("browser_remote_ssh_key_path") or ""),
                "proxy_host": str(config.get("browser_remote_proxy_host") or ""),
                "data_root": str(config.get("browser_remote_data_root") or DEFAULT_REMOTE_DATA_ROOT),
                "home_root": str(config.get("browser_remote_home_root") or ""),
                "port_pool": str(config.get("browser_remote_port_pool") or DEFAULT_REMOTE_PORT_POOL),
                "cpus": int(config.get("browser_remote_cpus") or DEFAULT_REMOTE_CPUS),
                "memory_mb": int(config.get("browser_remote_memory_mb") or DEFAULT_REMOTE_MEMORY_MB),
                "internal_base_url": str(config.get("browser_remote_internal_base_url") or ""),
            },
        }

    @staticmethod
    def _public_runtime_config(config: dict[str, Any]) -> dict[str, Any]:
        return {
            "web_command": str(config.get("web_command") or ""),
            "pi_web_command": str(config.get("pi_web_command") or ""),
            "orca_command": str(config.get("orca_command") or ""),
            "idle_timeout_minutes": int(config.get("idle_timeout_minutes") or 0),
            "base_url": str(config.get("saved_base_url") or ""),
            "resolved_base_url": str(config.get("base_url") or ""),
            "base_url_source": str(config.get("base_url_source") or ""),
            "available_models": list(config.get("available_models") or []),
            "model_vision": dict(config["model_vision"]),
            "context_window": int(config.get("context_window") or 0),
            "max_tokens": int(config.get("max_tokens") or 0),
            "model_configs": config["model_configs"],
            "default_model": config["default_model"],
            "ai_vision_enabled": bool(config["ai_vision"]["enabled"]),
            "ai_vision_url": str(config["ai_vision"]["url"]),
            "ai_vision_email": str(config["ai_vision"]["email"]),
            "ai_vision_password_set": bool(config["ai_vision"]["password"]),
            "ai_vision_space_id": str(config["ai_vision"]["space_id"]),
            "ai_vision_collection_mode": str(config["ai_vision"]["collection_mode"]),
            "browser_enabled": bool(config.get("browser_enabled", True)),
            "browser_image": str(config.get("browser_image") or ""),
            "browser_idle_timeout_minutes": int(config.get("browser_idle_timeout_minutes") or 0),
            "browser_max_containers": int(config.get("browser_max_containers") or 0),
            "browser_memory_mb": int(config.get("browser_memory_mb") or 0),
            "browser_cpus": int(config.get("browser_cpus") or 0),
            "browser_internal_base_url": str(config.get("browser_internal_base_url") or ""),
            "browser_gpu_mode": str(config.get("browser_gpu_mode") or DEFAULT_BROWSER_GPU_MODE),
            "browser_gpu_device": str(config.get("browser_gpu_device") or ""),
            "browser_gpu_method": str(config.get("browser_gpu_method") or DEFAULT_BROWSER_GPU_METHOD),
            "browser_remote_ssh_target": str(config.get("browser_remote_ssh_target") or ""),
            "browser_remote_ssh_port": int(config.get("browser_remote_ssh_port") or DEFAULT_REMOTE_SSH_PORT),
            "browser_remote_ssh_key_path_set": bool(config.get("browser_remote_ssh_key_path")),
            "browser_remote_proxy_host": str(config.get("browser_remote_proxy_host") or ""),
            "browser_remote_data_root": str(config.get("browser_remote_data_root") or DEFAULT_REMOTE_DATA_ROOT),
            "browser_remote_home_root": str(config.get("browser_remote_home_root") or ""),
            "browser_remote_port_pool": str(config.get("browser_remote_port_pool") or DEFAULT_REMOTE_PORT_POOL),
            "browser_remote_cpus": int(config.get("browser_remote_cpus") or DEFAULT_REMOTE_CPUS),
            "browser_remote_memory_mb": int(config.get("browser_remote_memory_mb") or DEFAULT_REMOTE_MEMORY_MB),
            "browser_remote_internal_base_url": str(config.get("browser_remote_internal_base_url") or ""),
            "browser_remote_configured": bool(config.get("browser_remote_configured")),
            "model_sync_enabled": bool(config.get("model_sync_enabled")),
            "model_sync_interval_minutes": int(
                config.get("model_sync_interval_minutes") or DEFAULT_MODEL_SYNC_INTERVAL_MINUTES
            ),
            "model_sync_api_key_set": bool(config.get("model_sync_api_key")),
            "model_sync_last_run_at": str(config.get("model_sync_last_run_at") or ""),
            "model_sync_last_success_at": str(config.get("model_sync_last_success_at") or ""),
            "model_sync_last_error": str(config.get("model_sync_last_error") or ""),
            "model_sync_last_summary": dict(config.get("model_sync_last_summary") or {}),
            "updated_at": config.get("updated_at"),
        }

    @staticmethod
    def _runtime_config_snapshot(config: dict[str, Any]) -> dict[str, Any]:
        """并发快照只含全局配置自身字段；Base URL 回落值不参与，避免公共模型配置变更误报冲突。"""
        return {
            "web_command": str(config.get("web_command") or ""),
            "pi_web_command": str(config.get("pi_web_command") or ""),
            "orca_command": str(config.get("orca_command") or ""),
            "idle_timeout_minutes": int(config.get("idle_timeout_minutes") or 0),
            "base_url": str(config.get("saved_base_url") or ""),
            "available_models": list(config.get("available_models") or []),
            "model_vision": dict(config["model_vision"]),
            "context_window": int(config.get("context_window") or 0),
            "max_tokens": int(config.get("max_tokens") or 0),
            "model_configs": config["model_configs"],
            "default_model": config["default_model"],
            "ai_vision_enabled": bool(config["ai_vision"]["enabled"]),
            "ai_vision_url": str(config["ai_vision"]["url"]),
            "ai_vision_email": str(config["ai_vision"]["email"]),
            # 快照必须包含秘密原值，以便发现其他页面对秘密的修改。
            "ai_vision_password": str(config["ai_vision"]["password"]),
            "ai_vision_space_id": str(config["ai_vision"]["space_id"]),
            "ai_vision_collection_mode": str(config["ai_vision"]["collection_mode"]),
            "browser_enabled": bool(config.get("browser_enabled", True)),
            "browser_image": str(config.get("browser_image") or ""),
            "browser_idle_timeout_minutes": int(config.get("browser_idle_timeout_minutes") or 0),
            "browser_max_containers": int(config.get("browser_max_containers") or 0),
            "browser_memory_mb": int(config.get("browser_memory_mb") or 0),
            "browser_cpus": int(config.get("browser_cpus") or 0),
            "browser_internal_base_url": str(config.get("browser_internal_base_url") or ""),
            "browser_gpu_mode": str(config.get("browser_gpu_mode") or DEFAULT_BROWSER_GPU_MODE),
            "browser_gpu_device": str(config.get("browser_gpu_device") or ""),
            "browser_gpu_method": str(config.get("browser_gpu_method") or DEFAULT_BROWSER_GPU_METHOD),
            "browser_remote_ssh_target": str(config.get("browser_remote_ssh_target") or ""),
            "browser_remote_ssh_port": int(config.get("browser_remote_ssh_port") or DEFAULT_REMOTE_SSH_PORT),
            # 快照包含私钥路径原值，以便发现其他页面对该配置的修改；不回显客户端。
            "browser_remote_ssh_key_path": str(config.get("browser_remote_ssh_key_path") or ""),
            "browser_remote_proxy_host": str(config.get("browser_remote_proxy_host") or ""),
            "browser_remote_data_root": str(config.get("browser_remote_data_root") or DEFAULT_REMOTE_DATA_ROOT),
            "browser_remote_home_root": str(config.get("browser_remote_home_root") or ""),
            "browser_remote_port_pool": str(config.get("browser_remote_port_pool") or DEFAULT_REMOTE_PORT_POOL),
            "browser_remote_cpus": int(config.get("browser_remote_cpus") or DEFAULT_REMOTE_CPUS),
            "browser_remote_memory_mb": int(config.get("browser_remote_memory_mb") or DEFAULT_REMOTE_MEMORY_MB),
            "browser_remote_internal_base_url": str(config.get("browser_remote_internal_base_url") or ""),
            "model_sync_enabled": bool(config.get("model_sync_enabled")),
            "model_sync_interval_minutes": int(
                config.get("model_sync_interval_minutes") or DEFAULT_MODEL_SYNC_INTERVAL_MINUTES
            ),
            # 快照必须包含秘密原值，以便发现其他页面对秘密的修改。
            "model_sync_api_key": str(config.get("model_sync_api_key") or ""),
        }

    @classmethod
    def _public_group_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        public = {
            "group_key": str(config.get("group_key") or ""),
            "linux_user": str(config.get("linux_user") or ""),
            "default_model": str(config.get("default_model") or ""),
            "api_key_set": bool(config.get("api_key")),
            "updated_by": str(config.get("updated_by") or ""),
            "updated_at": config.get("updated_at") or utc_iso(),
        }
        return attach_edit_token(public, cls._group_config_snapshot(config))

    @staticmethod
    def _group_config_snapshot(config: dict[str, Any] | None) -> dict[str, Any] | None:
        if config is None:
            return None
        return {
            "group_key": str(config.get("group_key") or ""),
            "linux_user": str(config.get("linux_user") or ""),
            "default_model": str(config.get("default_model") or ""),
            # 快照必须包含秘密原值，以便发现其他页面对秘密的修改。
            "api_key": str(config.get("api_key") or ""),
        }
