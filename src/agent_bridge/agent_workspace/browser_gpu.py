"""远程浏览器容器的 GPU 硬件编码探测与启动参数规划。

本模块只负责把管理员配置与宿主能力探测结果转换为 ``docker/podman run`` 参数
与环境变量，以及启动失败时生成 CPU 回退参数；容器生命周期、状态持久化与回退
重试由 ``BrowserContainerService`` 编排。

安全边界：GPU 只通过 ``--gpus``（nvidia-container-toolkit 运行时）或
``--device nvidia.com/gpu=...``（CDI）以及 ``--device /dev/dri...``（VAAPI）
传入，不添加 ``--privileged``、不挂载容器运行时 socket，也不额外添加宿主驱动库
bind mount；``--gpus``/CDI 由 NVIDIA 容器运行时按自身机制注入所需驱动库与设备
节点，这是该透传方式的固有行为。NVIDIA 申请 ``compute,video,utility`` 能力：
``video`` 提供 NVENC/NVDEC，``utility`` 提供驱动基础工具，``compute`` 提供
``libcuda.so``/CUDA 驱动（GStreamer/FFmpeg 的 NVENC 编码器初始化通常依赖它），
仍不申请 ``display``/``graphics``/``ngx``。无法确认设备/运行时可用时返回 CPU 计划，
由调用方保持现有软件编码行为。
"""

from __future__ import annotations

import json
import logging
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BROWSER_GPU_MODE_OFF = "off"
BROWSER_GPU_MODE_AUTO = "auto"
BROWSER_GPU_MODE_NVIDIA = "nvidia"
BROWSER_GPU_MODE_VAAPI = "vaapi"
BROWSER_GPU_MODES = (
    BROWSER_GPU_MODE_AUTO,
    BROWSER_GPU_MODE_OFF,
    BROWSER_GPU_MODE_NVIDIA,
    BROWSER_GPU_MODE_VAAPI,
)
DEFAULT_BROWSER_GPU_MODE = BROWSER_GPU_MODE_AUTO

BROWSER_GPU_METHOD_AUTO = "auto"
BROWSER_GPU_METHOD_GPUS = "gpus"
BROWSER_GPU_METHOD_CDI = "cdi"
BROWSER_GPU_METHODS = (
    BROWSER_GPU_METHOD_AUTO,
    BROWSER_GPU_METHOD_GPUS,
    BROWSER_GPU_METHOD_CDI,
)
DEFAULT_BROWSER_GPU_METHOD = BROWSER_GPU_METHOD_AUTO

BROWSER_VAAPI_DEVICE_ROOT = "/dev/dri"
NVIDIA_CDI_DEVICE_PREFIX = "nvidia.com/gpu"
# NVENC / 视频编解码与基础驱动工具所需的 NVIDIA 驱动能力集合：
# compute 提供 libcuda.so/CUDA 驱动，真实 GStreamer/FFmpeg NVENC 通常依赖它初始化；
# 保留 video/utility，仍不申请 display/graphics/ngx，避免扩大驱动能力面。
NVIDIA_DRIVER_CAPABILITIES = "compute,video,utility"
_NVIDIA_RUNTIME_NAME = "nvidia"
_CDI_SPEC_DIRS = (
    Path("/etc/cdi"),
    Path("/var/run/cdi"),
    Path("/run/cdi"),
)
_CDI_SPEC_MAX_BYTES = 1_000_000
_NVIDIA_DEVICE_GLOB = "nvidia[0-9]*"
_VAAPI_RENDER_GLOB = "renderD*"

# 设备选择器只允许 GPU 索引/UUID 组合；VAAPI 仅允许 /dev/dri 或其下的
# renderD* 渲染节点（_vaapi_render_devices 也只探测该集合）。
_GPU_SELECTOR_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*$")
_VAAPI_DEVICE_RE = re.compile(r"^/dev/dri(?:/renderD[0-9]+)?$")


def normalize_gpu_mode_input(value: Any) -> str:
    """把配置值规范为已知 GPU 模式；未知/空值回到默认自动模式。"""
    mode = str(value or "").strip().lower()
    return mode if mode in BROWSER_GPU_MODES else DEFAULT_BROWSER_GPU_MODE


def normalize_gpu_method_input(value: Any) -> str:
    """把配置值规范为已知 NVIDIA 透传方式；未知/空值回到自动方式。"""
    method = str(value or "").strip().lower()
    return method if method in BROWSER_GPU_METHODS else DEFAULT_BROWSER_GPU_METHOD


def is_valid_gpu_selector(value: str) -> bool:
    """校验 NVIDIA GPU 选择器（``all``、索引或 UUID 列表）。"""
    selector = str(value or "").strip()
    if not selector or len(selector) > 256 or selector.startswith("-"):
        return False
    if not _GPU_SELECTOR_RE.fullmatch(selector):
        return False
    return all(part not in {".", ".."} for part in selector.split(","))


def is_valid_vaapi_device(value: str) -> bool:
    """校验 VAAPI 设备路径（仅允许 ``/dev/dri`` 或其下 ``renderD<n>`` 渲染节点）。"""
    path = str(value or "").strip()
    if not path or len(path) > 256 or ".." in path or "//" in path:
        return False
    return bool(_VAAPI_DEVICE_RE.fullmatch(path))


def empty_gpu_capabilities() -> dict[str, Any]:
    """未提供探测能力时的保守结果：无 GPU。"""
    return {
        "nvidia_devices": False,
        "nvidia_runtime": False,
        "nvidia_cdi": False,
        "vaapi_devices": [],
    }


def _nvidia_devices_present() -> bool:
    try:
        if not Path("/dev/nvidiactl").exists():
            return False
        return any(Path("/dev").glob(_NVIDIA_DEVICE_GLOB))
    except OSError:
        return False


def _docker_nvidia_runtime_present(runtime_cli: str) -> bool:
    """检查 Docker ``info`` 的 Runtimes 列表是否注册 ``nvidia`` 运行时。"""
    try:
        result = subprocess.run(
            [runtime_cli, "info", "--format", "{{json .Runtimes}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    output = (result.stdout or "").strip()
    if not output:
        return False
    try:
        runtimes = json.loads(output)
    except ValueError:
        return _NVIDIA_RUNTIME_NAME in output.lower()
    if isinstance(runtimes, dict):
        return any(str(name).lower() == _NVIDIA_RUNTIME_NAME for name in runtimes)
    return _NVIDIA_RUNTIME_NAME in output.lower()


def _cdi_spec_declares_nvidia_gpu(data: Any) -> bool:
    """结构化判断 CDI 规格是否声明 NVIDIA GPU 设备。

    标准 CDI 规格（``nvidia-ctk cdi generate``）使用 ``kind: nvidia.com/gpu``
    并在 ``devices`` 中列出设备条目；同时兼容 ``devices[].name`` 直接等于
    ``nvidia.com/gpu`` 的写法。仅注释/字符串提及不算有效声明。
    """
    if not isinstance(data, dict):
        return False
    devices = data.get("devices")
    if not isinstance(devices, list) or not devices:
        return False
    named_devices = [
        str(item.get("name") or "").strip()
        for item in devices
        if isinstance(item, dict)
    ]
    if any(name == NVIDIA_CDI_DEVICE_PREFIX for name in named_devices):
        return True
    kind = str(data.get("kind") or "").strip()
    if kind != NVIDIA_CDI_DEVICE_PREFIX:
        return False
    return any(named_devices)


def _load_cdi_spec(path: Path, text: str) -> Any:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return json.loads(text)
    import yaml

    return yaml.safe_load(text)


def _nvidia_cdi_present() -> bool:
    """检查常见 CDI 规格目录是否存在声明 NVIDIA GPU 设备的 YAML/JSON。"""
    for directory in _CDI_SPEC_DIRS:
        try:
            if not directory.is_dir():
                continue
            candidates = sorted(directory.glob("*.yaml"))
            for suffix in ("*.yml", "*.json"):
                candidates.extend(sorted(directory.glob(suffix)))
        except OSError:
            continue
        for path in candidates:
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > _CDI_SPEC_MAX_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                data = _load_cdi_spec(path, text)
            except Exception:
                continue
            if _cdi_spec_declares_nvidia_gpu(data):
                return True
    return False


def _vaapi_render_devices() -> list[str]:
    try:
        base = Path(BROWSER_VAAPI_DEVICE_ROOT)
        if not base.is_dir():
            return []
        return sorted(
            str(path)
            for path in base.glob(_VAAPI_RENDER_GLOB)
            if path.exists()
        )
    except OSError:
        return []


def gpu_probe_scope(mode: Any) -> tuple[bool, bool]:
    """按模式返回 ``(need_nvidia, need_vaapi)``，避免无关宿主探测。

    ``off`` 不探测；``vaapi`` 只查 ``/dev/dri/renderD*``；``auto``/``nvidia``
    只查 NVIDIA 设备与运行时/CDI（自动模式不启用 VAAPI）。
    """
    normalized = normalize_gpu_mode_input(mode)
    if normalized == BROWSER_GPU_MODE_OFF:
        return False, False
    if normalized == BROWSER_GPU_MODE_VAAPI:
        return False, True
    return True, False


def probe_browser_gpu_host(
    runtime_cli: str,
    runtime_kind: str,
    *,
    need_nvidia: bool = True,
    need_vaapi: bool = True,
) -> dict[str, Any]:
    """探测 Agent Bridge 宿主上的 GPU 与容器运行时能力（结果由调用方缓存）。

    NVIDIA 要求同时存在驱动设备节点与可用的容器运行时（Docker 的
    ``nvidia`` 运行时或 CDI 规格）；缺少任一项时不会生成 GPU 参数。
    """
    nvidia_devices = bool(need_nvidia and _nvidia_devices_present())
    nvidia_runtime = False
    nvidia_cdi = False
    if nvidia_devices:
        if runtime_kind != "podman":
            nvidia_runtime = _docker_nvidia_runtime_present(runtime_cli)
        nvidia_cdi = _nvidia_cdi_present()
    return {
        "nvidia_devices": nvidia_devices,
        "nvidia_runtime": nvidia_runtime,
        "nvidia_cdi": nvidia_cdi,
        "vaapi_devices": _vaapi_render_devices() if need_vaapi else [],
    }


def _cpu_plan(
    requested_mode: str,
    requested_method: str,
    requested_device: str,
    reason: str,
    *,
    force_cpu_env: bool = False,
) -> dict[str, Any]:
    return {
        "requested_mode": requested_mode,
        "requested_method": requested_method,
        "requested_device": requested_device,
        "effective": "cpu",
        "hardware": False,
        "method": "",
        "device": "",
        "run_args": [],
        "env": [("SELKIES_USE_CPU", "true")] if force_cpu_env else [],
        "reason": reason,
    }


def _nvidia_method_ready(
    method: str, runtime_kind: str, capabilities: dict[str, Any]
) -> bool:
    if method == BROWSER_GPU_METHOD_GPUS:
        # nvidia 运行时属于 Docker 的登记运行时；Podman 走 CDI（或显式 --gpus 试错）。
        if runtime_kind == "podman":
            return False
        return bool(capabilities.get("nvidia_devices")) and bool(
            capabilities.get("nvidia_runtime")
        )
    if method == BROWSER_GPU_METHOD_CDI:
        return bool(capabilities.get("nvidia_devices")) and bool(
            capabilities.get("nvidia_cdi")
        )
    return False


def _nvidia_candidate_methods(runtime_kind: str, method: str) -> list[str]:
    if method != BROWSER_GPU_METHOD_AUTO:
        return [method]
    if runtime_kind == "podman":
        return [BROWSER_GPU_METHOD_CDI, BROWSER_GPU_METHOD_GPUS]
    return [BROWSER_GPU_METHOD_GPUS, BROWSER_GPU_METHOD_CDI]


def _nvidia_missing_reason(
    method: str, runtime_kind: str, capabilities: dict[str, Any]
) -> str:
    if not capabilities.get("nvidia_devices"):
        return "未检测到 NVIDIA 设备（/dev/nvidiactl）"
    if method == BROWSER_GPU_METHOD_CDI:
        return "未检测到 NVIDIA CDI 规格（/etc/cdi 或 /var/run/cdi）"
    if runtime_kind == "podman":
        return "Podman 不支持 Docker 的 --gpus 透传，请改选 CDI"
    return "未检测到 nvidia-container-toolkit 注册的 nvidia 运行时"


def _nvidia_plan(
    selector: str,
    method: str,
    requested_mode: str,
    requested_method: str,
    requested_device: str,
) -> dict[str, Any]:
    if method == BROWSER_GPU_METHOD_GPUS:
        gpus_value = "all" if selector == "all" else f"device={selector}"
        run_args = ["--gpus", gpus_value]
    else:
        tokens = ["all"] if selector == "all" else [part for part in selector.split(",") if part]
        run_args = []
        for token in tokens:
            run_args.extend(["--device", f"{NVIDIA_CDI_DEVICE_PREFIX}={token}"])
    return {
        "requested_mode": requested_mode,
        "requested_method": requested_method,
        "requested_device": requested_device,
        "effective": BROWSER_GPU_MODE_NVIDIA,
        "hardware": True,
        "method": method,
        "device": selector,
        "run_args": run_args,
        "env": [
            ("NVIDIA_VISIBLE_DEVICES", selector),
            ("NVIDIA_DRIVER_CAPABILITIES", NVIDIA_DRIVER_CAPABILITIES),
        ],
        "reason": "",
    }


def _vaapi_plan(
    requested_mode: str,
    requested_method: str,
    requested_device: str,
    capabilities: dict[str, Any],
) -> dict[str, Any]:
    devices = [
        str(item)
        for item in (capabilities.get("vaapi_devices") or [])
        if str(item)
    ]
    path = requested_device or BROWSER_VAAPI_DEVICE_ROOT
    if not is_valid_vaapi_device(path):
        return _cpu_plan(
            requested_mode,
            requested_method,
            requested_device,
            f"VAAPI 设备路径不合法：{path}",
        )
    if path == BROWSER_VAAPI_DEVICE_ROOT:
        ready = bool(devices)
    else:
        ready = path in devices
    if not ready:
        reason = (
            "未检测到可用的 VAAPI 渲染节点（/dev/dri/renderD*）"
            if path == BROWSER_VAAPI_DEVICE_ROOT
            else f"未检测到配置的 VAAPI 设备：{path}"
        )
        return _cpu_plan(requested_mode, requested_method, requested_device, reason)
    return {
        "requested_mode": requested_mode,
        "requested_method": requested_method,
        "requested_device": requested_device,
        "effective": BROWSER_GPU_MODE_VAAPI,
        "hardware": True,
        "method": "device",
        "device": path,
        "run_args": ["--device", f"{path}:{path}"],
        "env": [],
        "reason": "",
    }


def plan_browser_gpu(
    *,
    mode: Any,
    device: Any = "",
    method: Any = BROWSER_GPU_METHOD_AUTO,
    runtime_kind: str = "docker",
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据配置与探测结果生成 GPU 启动计划；不可用时回落到 CPU 计划。

    返回字典包含请求字段（``requested_*``）、生效结果（``effective``/
    ``hardware``/``method``/``device``）、容器参数（``run_args``）、环境变量
    （``env``）与回退原因（``reason``）。
    """
    normalized_mode = normalize_gpu_mode_input(mode)
    normalized_method = normalize_gpu_method_input(method)
    normalized_device = str(device or "").strip()
    caps = {**empty_gpu_capabilities(), **(capabilities or {})}
    kind = "podman" if str(runtime_kind or "").lower() == "podman" else "docker"

    if normalized_mode == BROWSER_GPU_MODE_OFF:
        return _cpu_plan(
            normalized_mode, normalized_method, normalized_device, "GPU 硬件编码已关闭"
        )

    if normalized_mode == BROWSER_GPU_MODE_VAAPI:
        return _vaapi_plan(
            normalized_mode, normalized_method, normalized_device, caps
        )

    selector = normalized_device or "all"
    if not is_valid_gpu_selector(selector):
        if is_valid_vaapi_device(normalized_device):
            if normalized_mode == BROWSER_GPU_MODE_AUTO:
                reason = "auto 模式只接受 NVIDIA GPU 选择器；VAAPI 请显式选择 vaapi 模式"
            else:
                reason = "NVIDIA 模式 GPU 设备必须是 all 或 GPU 索引/UUID 列表（VAAPI 路径请选择 vaapi 模式）"
        else:
            reason = "NVIDIA GPU 设备选择器不合法"
        return _cpu_plan(
            normalized_mode,
            normalized_method,
            normalized_device,
            reason,
        )

    if not caps.get("nvidia_devices"):
        if normalized_mode == BROWSER_GPU_MODE_AUTO:
            reason = "未检测到 NVIDIA 设备；自动模式回退 CPU 编码（VAAPI 需显式启用）"
        else:
            reason = "未检测到 NVIDIA 设备（/dev/nvidiactl）"
        return _cpu_plan(
            normalized_mode, normalized_method, normalized_device, reason
        )

    candidates = _nvidia_candidate_methods(kind, normalized_method)
    for candidate in candidates:
        if _nvidia_method_ready(candidate, kind, caps):
            return _nvidia_plan(
                selector,
                candidate,
                normalized_mode,
                normalized_method,
                normalized_device,
            )

    reason = _nvidia_missing_reason(candidates[0], kind, caps)
    if normalized_mode == BROWSER_GPU_MODE_AUTO:
        reason = f"{reason}；自动模式回退 CPU 编码（VAAPI 需显式启用）"
    return _cpu_plan(normalized_mode, normalized_method, normalized_device, reason)


def cpu_fallback_gpu_plan(plan: dict[str, Any], reason: str) -> dict[str, Any]:
    """构造 GPU 启动失败后的 CPU 回退计划：清除设备参数并强制 Selkies CPU 编码。"""
    return {
        "requested_mode": str(plan.get("requested_mode") or DEFAULT_BROWSER_GPU_MODE),
        "requested_method": str(plan.get("requested_method") or DEFAULT_BROWSER_GPU_METHOD),
        "requested_device": str(plan.get("requested_device") or ""),
        "effective": "cpu",
        "hardware": False,
        "method": "",
        "device": "",
        "run_args": [],
        "env": [("SELKIES_USE_CPU", "true")],
        "reason": str(reason or "GPU 硬件编码不可用，已回退 CPU 编码"),
    }


def gpu_requested_fields(config: dict[str, Any]) -> dict[str, str]:
    """配置中的请求 GPU 字段（纳入 ``config_digest``，保持回退后容器可复用）。"""
    return {
        "mode": normalize_gpu_mode_input(config.get("gpu_mode")),
        "method": normalize_gpu_method_input(config.get("gpu_method")),
        "device": str(config.get("gpu_device") or "").strip(),
    }


def gpu_plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """可用性接口和管理端展示用的只读 GPU 摘要（不含任何密钥）。"""
    return {
        "mode": str(plan.get("requested_mode") or DEFAULT_BROWSER_GPU_MODE),
        "method": str(plan.get("requested_method") or DEFAULT_BROWSER_GPU_METHOD),
        "device": str(plan.get("requested_device") or ""),
        "effective": str(plan.get("effective") or "cpu"),
        "effective_method": str(plan.get("method") or ""),
        "effective_device": str(plan.get("device") or ""),
        "hardware": bool(plan.get("hardware")),
        "reason": str(plan.get("reason") or ""),
    }


def gpu_plan_without_probe(config: dict[str, Any], *, reason: str) -> dict[str, Any]:
    """未执行宿主探测（例如远程浏览器已关闭）时的只读 CPU 计划摘要。"""
    requested = gpu_requested_fields(config)
    return {
        "requested_mode": requested["mode"],
        "requested_method": requested["method"],
        "requested_device": requested["device"],
        "effective": "cpu",
        "hardware": False,
        "method": "",
        "device": "",
        "run_args": [],
        "env": [],
        "reason": str(reason or "未执行 GPU 探测"),
    }
