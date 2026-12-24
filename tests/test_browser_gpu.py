"""远程浏览器 GPU 硬件编码规划、探测与回退单元测试。"""
from __future__ import annotations

import types

from agent_bridge.agent_workspace import browser_gpu as gpu
from agent_bridge.agent_workspace.browser_gpu import (
    cpu_fallback_gpu_plan,
    gpu_plan_summary,
    gpu_requested_fields,
    is_valid_gpu_selector,
    is_valid_vaapi_device,
    plan_browser_gpu,
    probe_browser_gpu_host,
)


def _caps(**overrides) -> dict:
    base = {
        "nvidia_devices": False,
        "nvidia_runtime": False,
        "nvidia_cdi": False,
        "vaapi_devices": [],
    }
    base.update(overrides)
    return base


def _env_dict(plan: dict) -> dict[str, str]:
    return dict(plan["env"])


def test_nvidia_driver_capabilities_keep_compute_for_nvenc_cuda_driver() -> None:
    # NVENC 的 GStreamer/FFmpeg 编码器初始化通常需要 CUDA 驱动 libcuda.so（compute 能力），
    # 因此保留 compute，同时排除 display/graphics/ngx。
    assert gpu.NVIDIA_DRIVER_CAPABILITIES == "compute,video,utility"


def test_plan_off_and_auto_without_ready_gpu_fall_back_to_cpu() -> None:
    off = plan_browser_gpu(mode="off", runtime_kind="docker", capabilities=_caps())
    assert off["effective"] == "cpu"
    assert off["hardware"] is False
    assert off["run_args"] == []
    assert off["env"] == []
    assert "关闭" in off["reason"]

    # 自动模式只启用 NVIDIA NVENC；无 NVIDIA 设备时保持现有 CPU 环境（不额外加 SELKIES_USE_CPU）。
    auto = plan_browser_gpu(mode="auto", runtime_kind="docker", capabilities=_caps())
    assert auto["effective"] == "cpu"
    assert auto["hardware"] is False
    assert auto["run_args"] == []
    assert auto["env"] == []
    assert "NVIDIA" in auto["reason"]

    # 只有 VAAPI 设备时 auto 不擅自启用（Mesa 25.0.7 VPE 缺陷），需显式选择 vaapi。
    vaapi_only = plan_browser_gpu(
        mode="auto",
        runtime_kind="docker",
        capabilities=_caps(vaapi_devices=["/dev/dri/renderD128"]),
    )
    assert vaapi_only["effective"] == "cpu"
    assert vaapi_only["run_args"] == []


def test_plan_nvidia_auto_uses_docker_gpus_and_selector() -> None:
    caps = _caps(nvidia_devices=True, nvidia_runtime=True)
    plan = plan_browser_gpu(mode="auto", runtime_kind="docker", capabilities=caps)
    assert plan["effective"] == "nvidia"
    assert plan["hardware"] is True
    assert plan["method"] == "gpus"
    assert plan["device"] == "all"
    assert plan["run_args"] == ["--gpus", "all"]
    assert _env_dict(plan) == {
        "NVIDIA_VISIBLE_DEVICES": "all",
        "NVIDIA_DRIVER_CAPABILITIES": "compute,video,utility",
    }
    assert plan["reason"] == ""

    selected = plan_browser_gpu(
        mode="nvidia", device="0,1", runtime_kind="docker", capabilities=caps
    )
    assert selected["run_args"] == ["--gpus", "device=0,1"]
    assert _env_dict(selected)["NVIDIA_VISIBLE_DEVICES"] == "0,1"


def test_plan_nvidia_cdi_for_podman_and_explicit_methods() -> None:
    caps = _caps(nvidia_devices=True, nvidia_cdi=True)
    podman = plan_browser_gpu(
        mode="auto", device="0", runtime_kind="podman", capabilities=caps
    )
    assert podman["effective"] == "nvidia"
    assert podman["method"] == "cdi"
    assert podman["run_args"] == ["--device", "nvidia.com/gpu=0"]
    assert _env_dict(podman)["NVIDIA_VISIBLE_DEVICES"] == "0"
    assert _env_dict(podman)["NVIDIA_DRIVER_CAPABILITIES"] == "compute,video,utility"

    multi = plan_browser_gpu(
        mode="nvidia", device="0,1", method="cdi", runtime_kind="docker", capabilities=caps
    )
    assert multi["run_args"] == [
        "--device", "nvidia.com/gpu=0",
        "--device", "nvidia.com/gpu=1",
    ]

    # Podman 不自动使用 Docker 的 --gpus；显式要求 gpus 时回落 CPU 并给出原因。
    podman_gpus = plan_browser_gpu(
        mode="nvidia", method="gpus", runtime_kind="podman", capabilities=caps
    )
    assert podman_gpus["effective"] == "cpu"
    assert podman_gpus["run_args"] == []
    assert "Podman" in podman_gpus["reason"]

    # Docker 无 nvidia 运行时但存在 CDI 规格时，auto 可以退用 CDI。
    docker_cdi = plan_browser_gpu(
        mode="auto", runtime_kind="docker", capabilities=caps
    )
    assert docker_cdi["effective"] == "nvidia"
    assert docker_cdi["method"] == "cdi"
    assert docker_cdi["run_args"] == ["--device", "nvidia.com/gpu=all"]

    missing_cdi = plan_browser_gpu(
        mode="nvidia",
        method="cdi",
        runtime_kind="docker",
        capabilities=_caps(nvidia_devices=True, nvidia_runtime=True),
    )
    assert missing_cdi["effective"] == "cpu"
    assert "CDI" in missing_cdi["reason"]


def test_plan_vaapi_device_selection_validation_and_fallback() -> None:
    caps = _caps(vaapi_devices=["/dev/dri/renderD128", "/dev/dri/renderD129"])
    default_path = plan_browser_gpu(mode="vaapi", runtime_kind="docker", capabilities=caps)
    assert default_path["effective"] == "vaapi"
    assert default_path["hardware"] is True
    assert default_path["method"] == "device"
    assert default_path["device"] == "/dev/dri"
    assert default_path["run_args"] == ["--device", "/dev/dri:/dev/dri"]
    assert default_path["env"] == []

    specific = plan_browser_gpu(
        mode="vaapi", device="/dev/dri/renderD129", runtime_kind="docker", capabilities=caps
    )
    assert specific["run_args"] == ["--device", "/dev/dri/renderD129:/dev/dri/renderD129"]

    missing = plan_browser_gpu(
        mode="vaapi", device="/dev/dri/renderD130", runtime_kind="docker", capabilities=caps
    )
    assert missing["effective"] == "cpu"
    assert "renderD130" in missing["reason"]

    no_devices = plan_browser_gpu(mode="vaapi", runtime_kind="docker", capabilities=_caps())
    assert no_devices["effective"] == "cpu"
    assert "VAAPI" in no_devices["reason"]

    invalid = plan_browser_gpu(
        mode="vaapi", device="/dev/sda", runtime_kind="docker", capabilities=caps
    )
    assert invalid["effective"] == "cpu"
    assert "不合法" in invalid["reason"]

    # card* 不是 VAAPI 编码使用的渲染节点，校验与探测集合保持一致。
    card_node = plan_browser_gpu(
        mode="vaapi", device="/dev/dri/card0", runtime_kind="docker", capabilities=caps
    )
    assert card_node["effective"] == "cpu"
    assert "不合法" in card_node["reason"]

    invalid_selector = plan_browser_gpu(
        mode="nvidia",
        device="../escape",
        runtime_kind="docker",
        capabilities=_caps(nvidia_devices=True, nvidia_runtime=True),
    )
    assert invalid_selector["effective"] == "cpu"
    assert "不合法" in invalid_selector["reason"]

    # 历史遗留配置：auto 携带 VAAPI 路径时给出明确模式归属原因，不静默按 NVIDIA 解析。
    auto_vaapi_path = plan_browser_gpu(
        mode="auto",
        device="/dev/dri/renderD128",
        runtime_kind="docker",
        capabilities=_caps(nvidia_devices=True, nvidia_runtime=True),
    )
    assert auto_vaapi_path["effective"] == "cpu"
    assert "vaapi" in auto_vaapi_path["reason"]


def test_cpu_fallback_plan_clears_gpu_args_and_forces_cpu_encoding() -> None:
    plan = plan_browser_gpu(
        mode="nvidia",
        device="0",
        runtime_kind="docker",
        capabilities=_caps(nvidia_devices=True, nvidia_runtime=True),
    )
    fallback = cpu_fallback_gpu_plan(plan, "容器内 NVIDIA 设备初始化失败")
    assert fallback["effective"] == "cpu"
    assert fallback["hardware"] is False
    assert fallback["method"] == ""
    assert fallback["device"] == ""
    assert fallback["run_args"] == []
    assert fallback["env"] == [("SELKIES_USE_CPU", "true")]
    assert fallback["reason"] == "容器内 NVIDIA 设备初始化失败"
    # 请求配置保留，digest 稳定，回退容器因此可复用。
    assert fallback["requested_mode"] == "nvidia"
    assert fallback["requested_device"] == "0"


def test_gpu_summary_and_requested_fields_are_lenient() -> None:
    requested = gpu_requested_fields(
        {"gpu_mode": "invalid", "gpu_method": "bogus", "gpu_device": " 0 "}
    )
    assert requested == {"mode": "auto", "method": "auto", "device": "0"}

    summary = gpu_plan_summary(
        plan_browser_gpu(mode="auto", runtime_kind="docker", capabilities=_caps())
    )
    assert summary["mode"] == "auto"
    assert summary["effective"] == "cpu"
    assert summary["hardware"] is False
    assert set(summary) == {
        "mode",
        "method",
        "device",
        "effective",
        "effective_method",
        "effective_device",
        "hardware",
        "reason",
    }


def test_device_validators() -> None:
    for value in ("all", "0", "0,1", "GPU-1234-abcd", "MIG-abc"):
        assert is_valid_gpu_selector(value), value
    for value in ("", "-1", "0 1", "../x", "0,", "a/b", ".", ".."):
        assert not is_valid_gpu_selector(value), value
    for value in ("/dev/dri", "/dev/dri/renderD128", "/dev/dri/renderD129"):
        assert is_valid_vaapi_device(value), value
    for value in (
        "",
        "/dev/sda",
        "/dev/dri/card0",
        "/dev/dri/renderX",
        "/dev/dri/renderD",
        "/dev/dri/../sda",
        "/dev/dri//x",
        "/dev/dri/",
        "relative",
    ):
        assert not is_valid_vaapi_device(value), value


def test_probe_browser_gpu_host_composes_detection(monkeypatch) -> None:
    calls: list[str] = []

    monkeypatch.setattr(gpu, "_nvidia_devices_present", lambda: True)
    monkeypatch.setattr(gpu, "_nvidia_cdi_present", lambda: True)
    monkeypatch.setattr(gpu, "_vaapi_render_devices", lambda: ["/dev/dri/renderD128"])

    def fake_runtime(cli: str) -> bool:
        calls.append(cli)
        return cli == "docker"

    monkeypatch.setattr(gpu, "_docker_nvidia_runtime_present", fake_runtime)

    docker_caps = probe_browser_gpu_host("docker", "docker")
    assert docker_caps == {
        "nvidia_devices": True,
        "nvidia_runtime": True,
        "nvidia_cdi": True,
        "vaapi_devices": ["/dev/dri/renderD128"],
    }
    assert calls == ["docker"]

    podman_caps = probe_browser_gpu_host("podman", "podman")
    assert podman_caps["nvidia_runtime"] is False
    assert podman_caps["nvidia_cdi"] is True
    # Podman 不查询 Docker Runtimes 列表。
    assert calls == ["docker"]

    # 按模式懒探测：off 不调用任何探测；vaapi 不调用 NVIDIA 探测；auto/nvidia 不探测 /dev/dri。
    calls.clear()
    vaapi_only = probe_browser_gpu_host(
        "docker", "docker", need_nvidia=False, need_vaapi=True
    )
    assert vaapi_only["nvidia_devices"] is False
    assert vaapi_only["nvidia_runtime"] is False
    assert vaapi_only["nvidia_cdi"] is False
    assert vaapi_only["vaapi_devices"] == ["/dev/dri/renderD128"]
    assert calls == []

    no_probe = probe_browser_gpu_host(
        "docker", "docker", need_nvidia=False, need_vaapi=False
    )
    assert no_probe == {
        "nvidia_devices": False,
        "nvidia_runtime": False,
        "nvidia_cdi": False,
        "vaapi_devices": [],
    }
    assert calls == []

    monkeypatch.setattr(gpu, "_nvidia_devices_present", lambda: False)
    no_devices = probe_browser_gpu_host("docker", "docker")
    assert no_devices["nvidia_devices"] is False
    assert no_devices["nvidia_runtime"] is False
    assert no_devices["nvidia_cdi"] is False


def test_probe_scope_matches_mode() -> None:
    assert gpu.gpu_probe_scope("off") == (False, False)
    assert gpu.gpu_probe_scope("vaapi") == (False, True)
    assert gpu.gpu_probe_scope("nvidia") == (True, False)
    assert gpu.gpu_probe_scope("auto") == (True, False)
    assert gpu.gpu_probe_scope("unknown") == (True, False)


def test_nvidia_cdi_present_uses_structured_specs_and_yml(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gpu, "_CDI_SPEC_DIRS", (tmp_path,))

    # 仅注释提及 nvidia.com/gpu 不得误判。
    (tmp_path / "comment.yaml").write_text("# nvidia.com/gpu\n", encoding="utf-8")
    assert gpu._nvidia_cdi_present() is False

    # 标准 nvidia-ctk 规格：kind 与 devices 条目；支持 .yml。
    (tmp_path / "comment.yaml").unlink()
    (tmp_path / "nvidia.yml").write_text(
        "cdiVersion: 0.6.0\nkind: nvidia.com/gpu\ndevices:\n  - name: \"0\"\n",
        encoding="utf-8",
    )
    assert gpu._nvidia_cdi_present() is True

    (tmp_path / "nvidia.yml").unlink()
    # 目录存在但 devices 为空不算有效规格。
    (tmp_path / "empty.yaml").write_text(
        "kind: nvidia.com/gpu\ndevices: []\n", encoding="utf-8"
    )
    assert gpu._nvidia_cdi_present() is False

    (tmp_path / "empty.yaml").unlink()
    # JSON 规格与 devices[].name 直接声明形式。
    (tmp_path / "nvidia.json").write_text(
        '{"kind": "vendor.example/gpu", "devices": [{"name": "nvidia.com/gpu"}]}',
        encoding="utf-8",
    )
    assert gpu._nvidia_cdi_present() is True

    (tmp_path / "nvidia.json").unlink()
    (tmp_path / "broken.yaml").write_text("devices: [\n", encoding="utf-8")
    assert gpu._nvidia_cdi_present() is False

    (tmp_path / "broken.yaml").unlink()
    (tmp_path / "other.yaml").write_text(
        "kind: vendor.example/gpu\ndevices:\n  - name: \"0\"\n", encoding="utf-8"
    )
    assert gpu._nvidia_cdi_present() is False


def test_docker_nvidia_runtime_present_parses_info_output(monkeypatch) -> None:
    def run_with(stdout: str, *, returncode: int = 0, exc: Exception | None = None):
        def fake_run(args, **kwargs):
            assert args[0] == "docker" and args[1] == "info"
            if exc is not None:
                raise exc
            return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

        monkeypatch.setattr(gpu.subprocess, "run", fake_run)

    run_with('{"runc": {}, "nvidia": {"path": "nvidia-container-runtime"}}')
    assert gpu._docker_nvidia_runtime_present("docker") is True

    run_with('{"runc": {}}')
    assert gpu._docker_nvidia_runtime_present("docker") is False

    run_with('{"runc": {}}', returncode=1)
    assert gpu._docker_nvidia_runtime_present("docker") is False

    run_with("nvidia runtime present")
    assert gpu._docker_nvidia_runtime_present("docker") is True

    run_with("", exc=OSError("missing"))
    assert gpu._docker_nvidia_runtime_present("docker") is False

    run_with("", exc=gpu.subprocess.TimeoutExpired("docker", 5))
    assert gpu._docker_nvidia_runtime_present("docker") is False
