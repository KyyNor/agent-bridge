"""DSH Web Runtime 生命周期与配置管理的单元/接口测试。"""

from __future__ import annotations

import json
import os
import signal
import time
import types
from pathlib import Path

import pytest
import yaml

from agent_bridge.agent_workspace.launcher import RunCommandResult
from agent_bridge.agent_workspace.models import workspace_model
from agent_bridge.dsh import process_tree


def _result(returncode: int, stdout: str = "", *, stderr: str = "") -> RunCommandResult:
    return RunCommandResult(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode = None

    def poll(self) -> int | None:
        return self.returncode


class FakeLauncher:
    def __init__(self, pid: int = 410001) -> None:
        self.next_pid = pid
        self.starts: list[dict] = []
        self.once_calls: list[dict] = []
        self.once_handler = None
        # 跨方法的执行顺序（“先装后启”的竞态断言依赖它）
        self.order: list[tuple[str, object]] = []

    def start(self, *, command, env, cwd, log_path, identity):
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        port = 0
        if "--port" in command:
            try:
                port = int(command[command.index("--port") + 1])
            except (IndexError, ValueError):
                port = 0
        self.starts.append(
            {
                "pid": process.pid,
                "command": list(command),
                "env": dict(env),
                "cwd": str(cwd),
                "log_path": str(log_path),
                "identity": identity,
                "port": port,
            }
        )
        self.order.append(("start", process.pid))
        return process

    @staticmethod
    def _materialize_added_package(command: list[str], env: dict[str, str]) -> None:
        """成功 add 后模拟 pnpm 在受管 profile 写入已安装包版本。"""
        if len(command) < 6 or command[1] != "plugin" or command[4] != "add":
            return
        dsh_home = env.get("DSH_HOME")
        if not dsh_home:
            return
        profile = command[3]
        spec = command[5]
        if "@" in spec[1:]:
            name, _, version = spec.rpartition("@")
        else:
            name, version = spec, "0.0.0"
        package_dir = (
            Path(dsh_home) / "profiles" / profile / "node_modules" / Path(*name.split("/"))
        )
        package_dir.mkdir(parents=True, exist_ok=True)
        (package_dir / "package.json").write_text(
            json.dumps({"name": name, "version": version}), encoding="utf-8"
        )

    def run_once(self, *, command, env, cwd, identity, timeout_seconds):
        self.once_calls.append(
            {
                "command": list(command),
                "env": dict(env),
                "cwd": str(cwd),
                "timeout": timeout_seconds,
            }
        )
        self.order.append(("install", command[-1]))
        if self.once_handler is not None:
            result = self.once_handler(list(command))
        else:
            result = _result(0, "installed")
        if result.returncode == 0:
            self._materialize_added_package(list(command), dict(env))
        return result


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    svc = AgentBridgeService.create(wm_paths, {"root"})
    svc.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    svc.access.create_user(actor="root", user_id="user1")
    svc.access.create_user(actor="root", user_id="user2")
    svc.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    svc.access.set_user_group(actor="root", user_id="user2", group_key="groupa")
    return svc


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "linux-home"
    home.mkdir()
    return home


@pytest.fixture
def passwd_lookup(home):
    def lookup(user: str):
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home / user))

    return lookup


def configure_runtime(service, **overrides) -> None:
    """配置全局公共接入（Base URL + 可用模型）与 groupa 的组级配置。"""
    global_payload = {
        "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        "idle_timeout_minutes": 120,
        "base_url": "http://model.internal/v1",
        "available_models": ["gpt-x", "gpt-y"],
    }
    global_payload.update(overrides)
    service.dsh_configs.save_runtime_config("root", **global_payload)
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user="groupa",
        default_model="gpt-x",
        api_key="sk-secret",
    )


def patch_lifecycle(service, monkeypatch, *, alive_pids: set[int] | None = None, healthy_ports: set[int] | None = None, launcher: FakeLauncher | None = None):
    """替换 pid 存活/端口健康/终止三个进程级副作用，测试内闭环。

    传入 ``launcher`` 时，其启动的实例自动视为存活且健康，模拟真实进程行为。
    """
    alive = set(alive_pids or ())
    healthy = set(healthy_ports or ())
    terminated: list[int] = []

    def fake_pid_alive(pid: int) -> bool:
        if launcher is not None and any(start["pid"] == pid for start in launcher.starts):
            return True
        return pid in alive

    def fake_probe(port: int, state=None) -> bool:
        if launcher is not None and any(int(start["port"]) == port for start in launcher.starts):
            return True
        return port in healthy

    def fake_terminate(pid: int, *, grace_seconds: float, mark: str | None = None) -> bool:
        terminated.append(pid)
        alive.discard(pid)
        healthy.discard(pid)
        return True

    monkeypatch.setattr(service.dsh, "_pid_alive", staticmethod(fake_pid_alive))
    monkeypatch.setattr(service.dsh, "_probe_port", staticmethod(fake_probe))
    monkeypatch.setattr(service.dsh, "_terminate_pid", fake_terminate)
    return terminated


def install_fake_launcher(service, home, passwd_lookup) -> FakeLauncher:
    launcher = FakeLauncher()
    service.dsh._launcher = launcher
    service.dsh._passwd_lookup = passwd_lookup
    return launcher


# -- 配置服务 --


def test_public_model_config_is_global_and_group_config_validation(service) -> None:
    # 默认模型必须来自全局可用模型列表
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=60,
        base_url="http://model.internal/v1",
        available_models=["gpt-x", "gpt-y"],
    )
    with pytest.raises(Exception) as exc_info:
        service.dsh_configs.save_group_config(
            "root", group_key="groupa", default_model="not-listed"
        )
    assert "可用模型" in str(exc_info.value)

    with pytest.raises(Exception):
        service.dsh_configs.save_group_config("root", group_key="missing-group")

    with pytest.raises(Exception):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command="dsh web --port {port}",
            idle_timeout_minutes=60,
            base_url="not-a-url",
            available_models=[],
        )

    saved = service.dsh_configs.save_group_config(
        "root", group_key="groupa", default_model="gpt-x", api_key="sk-secret"
    )
    assert saved["api_key_set"] is True
    assert "api_key" not in saved
    assert saved["default_model"] == "gpt-x"
    # 组配置不再承载公共接入字段
    assert "base_url" not in saved and "available_models" not in saved
    # runtime 读取入口能拿到原值
    raw = service.dsh_configs.group_config_for_runtime("groupa")
    assert raw["api_key"] == "sk-secret"

    with pytest.raises(Exception) as conflict:
        service.dsh_configs.save_group_config(
            "root", group_key="groupa", default_model="gpt-x", expected_edit_token="stale-token"
        )
    assert "更新" in str(conflict.value) or "409" in str(conflict.value)


def test_group_base_url_falls_back_to_public_model_config(service) -> None:
    service.store.save_retrieval_probe_llm_config(
        base_url="http://public-model.internal/v1",
        model="small-model",
        api_key=None,
        clear_api_key=True,
    )
    # 全局 Base URL 留空 → 继承「公共模型配置」
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=60,
        base_url="",
        available_models=["gpt-x"],
    )
    resolved = service.dsh_configs.runtime_config_for_runtime()
    assert resolved["base_url"] == "http://public-model.internal/v1"
    assert resolved["base_url_source"] == "public_model_config"
    binding = service.dsh_configs.model_binding_for("groupa")
    assert binding["base_url"] == "http://public-model.internal/v1"

    # 显式配置优先
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=60,
        base_url="http://dsh-model.internal/v1",
        available_models=["gpt-x"],
    )
    assert service.dsh_configs.runtime_config_for_runtime()["base_url"] == "http://dsh-model.internal/v1"


def test_group_config_api_key_clear_semantics(service) -> None:
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=60,
        base_url="",
        available_models=["m1"],
    )
    service.dsh_configs.save_group_config("root", group_key="groupa", default_model="m1", api_key="sk-1")
    cleared = service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        default_model="m1",
        clear_api_key=True,
        expected_edit_token=service.dsh_configs.get_group_config("root", "groupa")["edit_token"],
    )
    assert cleared["api_key_set"] is False
    assert service.dsh_configs.group_config_for_runtime("groupa")["api_key"] == ""


def test_runtime_config_roundtrip_and_defaults(service) -> None:
    default_config = service.dsh_configs.get_runtime_config("root")
    assert default_config["web_command"]
    assert default_config["idle_timeout_minutes"] > 0
    assert "{patch}" in default_config["web_command"]

    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh-server run --port {port}",
        idle_timeout_minutes=30,
        base_url="http://model.internal/v1",
        available_models=["m1", "m1", "m2"],
        expected_edit_token=default_config["edit_token"],
    )
    assert saved["web_command"] == "dsh-server run --port {port}"
    assert saved["available_models"] == ["m1", "m2"]
    assert service.dsh_configs.runtime_config_for_runtime()["idle_timeout_minutes"] == 30

    with pytest.raises(Exception):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command="",
            idle_timeout_minutes=0,
            base_url="",
            available_models=[],
            expected_edit_token=saved["edit_token"],
        )
    # 未知占位符必须被拒绝，避免启动时才炸
    with pytest.raises(Exception):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command="dsh web --port {port} --unknown {x}",
            idle_timeout_minutes=30,
            base_url="",
            available_models=[],
            expected_edit_token=saved["edit_token"],
        )


def test_runtime_context_window_roundtrip_and_validation(service) -> None:
    """上下文长度：可保存/回显，非法值被拒，未携带时保留已保存值。"""
    configure_runtime(service, context_window=262144)
    config = service.dsh_configs.get_runtime_config("root")
    assert config["context_window"] == 262144
    assert all(row["context_window"] == 262144 for row in service.dsh_configs.model_binding_for("groupa")["model_configs"])

    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=config["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        context_window=131072,
        expected_edit_token=config["edit_token"],
    )
    assert saved["context_window"] == 131072

    # 显式 0 = 恢复为不声明
    cleared = service.dsh_configs.save_runtime_config(
        "root",
        web_command=saved["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        context_window=0,
        expected_edit_token=saved["edit_token"],
    )
    assert cleared["context_window"] == 0

    # 未携带（None，旧客户端）必须保留已保存值，不能静默清掉
    preserved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=cleared["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        expected_edit_token=cleared["edit_token"],
    )
    assert preserved["context_window"] == 0

    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=preserved["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        context_window=262144,
        expected_edit_token=preserved["edit_token"],
    )
    # 旧客户端语义：不带该字段保存，已配置值仍在
    assert saved["context_window"] == 262144

    for invalid in (-1, 10_000_001):
        with pytest.raises(Exception):
            service.dsh_configs.save_runtime_config(
                "root",
                web_command=saved["web_command"],
                idle_timeout_minutes=120,
                base_url="http://model.internal/v1",
                available_models=["gpt-x"],
                context_window=invalid,
                expected_edit_token=saved["edit_token"],
            )


def test_runtime_max_tokens_roundtrip_and_validation(service) -> None:
    """单次输出上限：语义与上下文长度完全一致（未携带保留 / 0 清空 / 非法拒绝）。"""
    configure_runtime(service, context_window=262144, max_tokens=32768)
    config = service.dsh_configs.get_runtime_config("root")
    assert config["max_tokens"] == 32768
    binding = service.dsh_configs.model_binding_for("groupa")
    assert [row["max_tokens"] for row in binding["model_configs"]] == [32768, 32768]
    # 两个字段互不影响
    assert [row["context_window"] for row in binding["model_configs"]] == [262144, 262144]

    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=config["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        max_tokens=65536,
        expected_edit_token=config["edit_token"],
    )
    assert saved["max_tokens"] == 65536
    assert saved["context_window"] == 262144

    # 只带 max_tokens 保存时，context_window 不能被清掉
    preserved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=saved["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        max_tokens=0,
        expected_edit_token=saved["edit_token"],
    )
    assert preserved["max_tokens"] == 0
    assert preserved["context_window"] == 262144

    kept = service.dsh_configs.save_runtime_config(
        "root",
        web_command=preserved["web_command"],
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        expected_edit_token=preserved["edit_token"],
    )
    assert kept["max_tokens"] == 0
    assert kept["context_window"] == 262144

    for invalid in (-1, 10_000_001):
        with pytest.raises(Exception):
            service.dsh_configs.save_runtime_config(
                "root",
                web_command=kept["web_command"],
                idle_timeout_minutes=120,
                base_url="http://model.internal/v1",
                available_models=["gpt-x"],
                max_tokens=invalid,
                expected_edit_token=kept["edit_token"],
            )


def test_runtime_token_limits_defaults_to_zero(service) -> None:
    """未配置的部署读到 0（不声明），注入产物与改动前完全一致。"""
    config = service.dsh_configs.get_runtime_config("root")
    assert config["context_window"] == 0
    assert config["max_tokens"] == 0

    from agent_bridge.dsh import injection

    provider = injection.build_provider_entry(base_url="http://x/v1", models=[workspace_model("m1")])
    assert provider["models"] == [{"id": "m1", "name": "m1"}]


def test_model_overlay_declares_token_limits_per_model(service, home, monkeypatch) -> None:
    """覆盖文件逐模型写 contextWindow / maxTokens；不靠 llm-pi-ai 的默认值。"""
    from agent_bridge.dsh import injection

    configure_runtime(service, context_window=262144, max_tokens=32768)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    monkeypatch.setattr(injection, "read_profile_entries", lambda **kwargs: [{"id": "compaction-basic", "name": "@deepseek-ai/dsh-compaction-basic"}])

    path = service.dsh._write_model_overlay(
        config_dir,
        types.SimpleNamespace(uid=os.getuid(), gid=os.getgid(), home=home / "groupa"),
        service.dsh_configs.model_binding_for("groupa"),
        env={"DSH_HOME": str(config_dir)},
        dsh_binary="dsh",
    )
    entries = {
        entry["id"]: entry["config"]
        for entry in injection.load_entry_list(path.read_text(encoding="utf-8"))
    }
    models = entries["llm-pi-ai"]["providers"]["agent-bridge"]["models"]
    assert [item["contextWindow"] for item in models] == [262144, 262144]
    assert [item["maxTokens"] for item in models] == [32768, 32768]
    # 不使用 defaultContextWindow：内置目录里同名 shipped 模型（如 deepseek-flash）
    # 会按 entry → base → default 的顺序抢先解析，落不到管理员配置的值。
    assert "defaultContextWindow" not in entries["llm-pi-ai"]


@pytest.mark.parametrize(
    ("agent", "mode", "scope"),
    [("dsh", "web", "personal"), ("dsh", "web", "shared"), ("dsh", "terminal", "personal"),
     ("pi", "web", "personal"), ("pi", "web", "shared"), ("pi", "terminal", "personal")],
)
def test_workspace_startup_writes_per_model_config(service, home, monkeypatch, agent, mode, scope) -> None:
    from agent_bridge.agent_workspace.launcher import LinuxIdentity
    from agent_bridge.dsh import injection

    models = ["gpt-x", "gpt-y", "legacy"]
    configure_runtime(service, available_models=models)
    configure_runtime(service, available_models=models, model_vision={"gpt-x": True, "gpt-y": False})
    before = service.dsh_configs.get_runtime_config("root")
    service.dsh_configs.save_runtime_config(
        "root", web_command=before["web_command"], idle_timeout_minutes=120, base_url=before["base_url"],
        model_configs=[
            workspace_model("gpt-x", context_window=200_000, max_tokens=32_768, supports_vision=True),
            workspace_model("gpt-y", context_window=400_000, max_tokens=16_384, supports_vision=False),
            {"id": "legacy"},
        ],
        default_model="gpt-y",
    )
    if scope == "personal":
        service.dsh_configs.save_group_config("root", group_key="groupa", default_model="")
    expected_default = "gpt-y" if scope == "personal" else "gpt-x"
    own_model = {"id": "gpt-y", "input": ["text", "image"]}
    identity = LinuxIdentity(user="groupa", uid=os.getuid(), gid=os.getgid(), home=home)
    adapter = service.workspace_runtime(agent, mode=mode).adapter
    monkeypatch.setattr(adapter, "_launcher", FakeLauncher())
    owner = "groupa" if scope == "shared" else "user1"
    config_dir = adapter.config_dir(identity, owner)
    if agent == "dsh":
        monkeypatch.setattr(injection, "read_profile_entries", lambda **kwargs: [
            {"id": "llm-pi-ai", "config": {"providers": {"own": {"models": [own_model]}}}},
            {"id": "compressor", "name": "@deepseek-ai/dsh-compaction-basic", "config": {}},
        ])
    else:
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/" + name)
        (config_dir / "models.json").write_text(json.dumps({"providers": {"own": {"models": [own_model]}}}))

    plan = adapter.build_launch_plan(
        identity=identity, runtime_owner=owner, scope=scope, runtime_key=owner, port=48601,
        workspace=None, model_binding=service.dsh_configs.model_binding_for("groupa"), log_path=home / "runtime.log",
    )
    if agent == "dsh":
        path = injection.model_overlay_path(Path(plan.env["DSH_HOME"]))
        assert str(path) in plan.command
        entries = injection.load_entry_list(path.read_text())
        providers = next(entry["config"]["providers"] for entry in entries if entry["id"] == "llm-pi-ai")
        default = next(entry["config"] for entry in entries if entry["id"] == "agent-default-model")
        assert default == {"provider": "agent-bridge", "model": expected_default}
        policies = next(entry["config"]["modelPolicies"] for entry in entries if entry["id"] == "compressor")
        assert [(rule["model"], rule["headroomTokens"]) for rule in policies] == [
            ("gpt-x", 35_000 - 32_768), ("gpt-y", 60_000 - 16_384),
        ]
    else:
        path = Path(plan.env["PI_CODING_AGENT_DIR"]) / "models.json"
        providers = json.loads(path.read_text())["providers"]
        settings = json.loads(path.with_name("settings.json").read_text())
        assert (settings["defaultProvider"], settings["defaultModel"]) == ("agent-bridge", expected_default)
        assert settings["compaction"]["modelOverrides"] == {
            "agent-bridge/gpt-x": {"reserveTokens": 35_000},
            "agent-bridge/gpt-y": {"reserveTokens": 60_000},
        }
    assert providers["own"]["models"] == [own_model]
    models = {model["id"]: model for model in providers["agent-bridge"]["models"]}
    assert models["gpt-x"]["input"] == ["text", "image"]
    assert models["gpt-y"]["input"] == ["text"]
    assert (models["gpt-x"]["contextWindow"], models["gpt-x"]["maxTokens"]) == (200_000, 32_768)
    assert (models["gpt-y"]["contextWindow"], models["gpt-y"]["maxTokens"]) == (400_000, 16_384)
    assert models["legacy"] == {"id": "legacy", "name": "legacy"}


def test_model_defaults_block_removing_referenced_models(service) -> None:
    from agent_bridge.core.domain import ValidationError

    configure_runtime(service)

    def save(ids, **kwargs):
        return service.dsh_configs.save_runtime_config(
            "root", web_command="", idle_timeout_minutes=120, model_configs=[{"id": key} for key in ids], **kwargs,
        )

    save(["gpt-x", "gpt-y"], default_model="gpt-y")
    with pytest.raises(ValidationError, match="全局默认模型.*gpt-y"):
        save(["gpt-x"])
    with pytest.raises(ValidationError, match="groupa.*gpt-x"):
        save(["gpt-y"])
    service.dsh_configs.save_group_config("root", group_key="groupa", default_model="")
    assert service.dsh_configs.model_binding_for("groupa")["default_model"] == "gpt-y"
    save(["gpt-y"], default_model="")
    assert service.dsh_configs.model_binding_for("groupa")["default_model"] == ""


def test_config_endpoints_require_admin(service) -> None:
    from fastapi.testclient import TestClient
    from agent_bridge.api.app import create_app

    client = TestClient(create_app(service.paths, {"root"}))
    assert client.get("/api/v1/dsh/group-configs", headers={"X-Agent-Bridge-User": "user1"}).status_code == 403
    assert client.get("/api/v1/dsh/group-configs", headers={"X-Agent-Bridge-User": "root"}).status_code == 200


# -- Runtime 生命周期 --


def test_ensure_running_starts_reuses_and_injects_settings(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)

    first = service.dsh.ensure_running("user1")
    assert first["status"] == "running"
    assert "port" not in first and "pid" not in first
    assert first["group_key"] == "groupa"

    assert len(launcher.starts) == 1
    start = launcher.starts[0]
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    assert start["env"]["DSH_HOME"] == str(config_dir)
    assert start["env"]["HOME"] == str(home / "groupa")
    # API Key 只通过环境变量传递；Base URL/模型走 --patch 模型覆盖文件
    assert start["env"]["AGENT_BRIDGE_DSH_API_KEY"] == "sk-secret"
    for legacy_key in ("DSH_BASE_URL", "DSH_API_KEY", "DSH_DEFAULT_MODEL", "DSH_AVAILABLE_MODELS"):
        assert legacy_key not in start["env"]
    assert start["cwd"] == str(home / "groupa")
    assert "{port}" not in " ".join(start["command"]) and "{patch}" not in " ".join(start["command"])
    assert "--no-open" in start["command"]

    # 配置目录确实创建在 Linux 用户 home 下，而不是 Agent Bridge data 目录
    assert config_dir.is_dir()
    assert not (service.paths.data_dir / "dsh").exists()

    # 模型覆盖文件收到公共 Base URL、模型目录与组级默认模型，并经 --patch 注入；
    # DSH 0.2 已移除 settings.yaml，不再写该文件。
    overlay_path = config_dir / "agent-bridge-model.patch.yml"
    assert start["command"][start["command"].index("--patch") + 1] == str(overlay_path)
    assert overlay_path.stat().st_mode & 0o777 == 0o600
    assert not (config_dir / "settings.yaml").exists()
    entries = {entry["id"]: entry["config"] for entry in yaml.safe_load(overlay_path.read_text(encoding="utf-8"))}
    provider = entries["llm-pi-ai"]["providers"]["agent-bridge"]
    assert provider["baseURL"] == "http://model.internal/v1"
    assert provider["api"] == "openai-completions"
    assert provider["apiKeyEnv"] == "AGENT_BRIDGE_DSH_API_KEY"
    assert [model["id"] for model in provider["models"]] == ["gpt-x", "gpt-y"]
    assert entries["agent-default-model"] == {"provider": "agent-bridge", "model": "gpt-x"}

    # 第二次进入复用同一个实例
    second = service.dsh.ensure_running("user1")
    assert second["status"] == "running"
    assert len(launcher.starts) == 1

    # 同 group 的另一个业务用户目录互相隔离
    third = service.dsh.ensure_running("user2")
    assert third["status"] == "running"
    assert len(launcher.starts) == 2
    assert launcher.starts[1]["env"]["DSH_HOME"] == str(home / "groupa" / ".config" / "dsh" / "user2")


def test_model_overlay_preserves_user_providers_and_js_expressions(service, home, monkeypatch) -> None:
    """DSH patch 整体替换 config：必须把当前生效的用户供应商与 ``!!js`` 表达式原样合并。"""
    from agent_bridge.dsh import injection

    configure_runtime(service)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    # 尚未被 DSH 0.2 迁移的遗留 settings.yaml 中的用户供应商同样保留，且文件不被改写
    legacy = "llm-pi-ai:\n  providers:\n    legacy-own:\n      baseURL: http://legacy/v1\n"
    (config_dir / "settings.yaml").write_text(legacy, encoding="utf-8")
    calls: list[dict] = []

    def fake_reader(**kwargs):
        calls.append(kwargs)
        return [{"id": "llm-pi-ai", "config": injection.load_entry_list(
            "providers:\n"
            "  user-own:\n"
            "    baseURL: http://user/v1\n"
            "  agent-bridge:\n"
            "    baseURL: http://stale/v1\n"
            "cacheDir: !!js dshHomePath('llm-cache')\n"
        )}]

    monkeypatch.setattr(injection, "read_profile_entries", fake_reader)
    path = service.dsh._write_model_overlay(
        config_dir,
        types.SimpleNamespace(uid=os.getuid(), gid=os.getgid(), home=home / "groupa"),
        service.dsh_configs.model_binding_for("groupa"),
        env={"DSH_HOME": str(config_dir)},
        dsh_binary="dsh",
    )

    assert calls and calls[0]["profile"] == "web"
    entries = {
        entry["id"]: entry["config"]
        for entry in injection.load_entry_list(path.read_text(encoding="utf-8"))
    }
    cache_dir = entries["llm-pi-ai"]["cacheDir"]
    assert (cache_dir.tag, cache_dir.value) == ("tag:yaml.org,2002:js", "dshHomePath('llm-cache')")
    providers = entries["llm-pi-ai"]["providers"]
    assert providers["user-own"] == {"baseURL": "http://user/v1"}
    assert providers["legacy-own"] == {"baseURL": "http://legacy/v1"}
    assert providers["agent-bridge"]["baseURL"] == "http://model.internal/v1"
    assert (config_dir / "settings.yaml").read_text(encoding="utf-8") == legacy

    # DSH 迁移后原文件改名为 .imported（覆盖层接管的 llm-pi-ai 段被拒绝迁移，
    # 只留在改名文件里）：遗留供应商仍需保留
    (config_dir / "settings.yaml").rename(config_dir / "settings.yaml.imported")
    path = service.dsh._write_model_overlay(
        config_dir,
        types.SimpleNamespace(uid=os.getuid(), gid=os.getgid(), home=home / "groupa"),
        service.dsh_configs.model_binding_for("groupa"),
        env={"DSH_HOME": str(config_dir)},
        dsh_binary="dsh",
    )
    entries = {
        entry["id"]: entry["config"]
        for entry in injection.load_entry_list(path.read_text(encoding="utf-8"))
    }
    assert set(entries["llm-pi-ai"]["providers"]) == {"legacy-own", "user-own", "agent-bridge"}


def test_model_overlay_falls_back_to_managed_provider_when_dump_fails(service, home, monkeypatch, caplog) -> None:
    import logging

    from agent_bridge.dsh import injection

    configure_runtime(service)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)

    def broken_reader(**_kwargs):
        raise RuntimeError("dsh --dump-config 退出码 1")

    monkeypatch.setattr(injection, "read_profile_entries", broken_reader)
    with caplog.at_level(logging.WARNING, logger="agent_bridge.dsh.injection"):
        path = service.dsh._write_model_overlay(
            config_dir,
            types.SimpleNamespace(uid=os.getuid(), gid=os.getgid(), home=home / "groupa"),
            service.dsh_configs.model_binding_for("groupa"),
            env={},
            dsh_binary="dsh",
        )
    entries = {entry["id"]: entry["config"] for entry in yaml.safe_load(path.read_text(encoding="utf-8"))}
    assert list(entries["llm-pi-ai"]["providers"]) == ["agent-bridge"]
    assert any("仅注入托管供应商" in record.message for record in caplog.records)


def test_inject_settings_warns_when_models_catalog_empty(service, home, caplog) -> None:
    """Base URL 已解析但全局可用模型为空：跳过供应商注入必须留下告警。

    此时不生成模型覆盖文件（并清理旧文件），apiKeyEnv 无处挂靠，
    组级 API Key 即使注入进程环境也不会生效——静默跳过会让“密钥没进去”
    无法从日志定位。
    """
    import logging

    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=60,
        base_url="http://model.internal/v1",
        available_models=[],
    )
    service.dsh_configs.save_group_config(
        "root", group_key="groupa", linux_user="groupa", default_model="", api_key="sk-secret"
    )
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    stale = config_dir / "agent-bridge-model.patch.yml"
    stale.write_text("[]\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="agent_bridge.dsh.service"):
        written = service.dsh._write_model_overlay(
            config_dir,
            types.SimpleNamespace(uid=os.getuid(), gid=os.getgid(), home=home / "groupa"),
            service.dsh_configs.model_binding_for("groupa"),
            env={},
            dsh_binary="dsh",
        )

    assert written is None
    assert not stale.exists()
    assert not (config_dir / "settings.yaml").exists()
    assert any(
        "全局可用模型列表为空" in record.message and "API Key 不会生效" in record.message
        for record in caplog.records
    )


# -- 插件首装 --


def test_plugin_list_parsing_and_marker_roundtrip(tmp_path) -> None:
    """名单解析：忽略注释/空行/重复；marker 可读写；命令形态固定。"""
    from agent_bridge.dsh import plugins

    text = "\n".join(
        [
            "# Agent Bridge 托管的 DSH 插件名单",
            "",
            "@linxin666/dsh-client-ui-task-board@latest",
            "  dsh-context  # 行内注释",
            "@linxin666/dsh-client-ui-task-board@latest",
            "",
        ]
    )
    assert plugins.parse_plugin_list(text) == [
        "@linxin666/dsh-client-ui-task-board@latest",
        "dsh-context",
    ]
    # 包内名单随版本发布：文件必须存在且解析出非空 spec 列表
    assert plugins.plugin_list_path().name == "dsh-plugins.txt"
    packaged = plugins.read_plugin_list()
    assert packaged and "@linxin666/dsh-client-ui-task-board@0.4.21" in packaged
    plugins.write_installed_specs(tmp_path, ["a", "b"])
    assert plugins.read_installed_specs(tmp_path) == ["a", "b"]
    assert plugins.plugin_marker_path(tmp_path).name == "agent-bridge-plugins.txt"
    assert plugins.build_install_command("dsh", "dsh-context") == [
        "dsh",
        "plugin",
        "--profile",
        "web",
        "add",
        "dsh-context",
    ]


def test_packaged_plugin_list_is_pinned() -> None:
    """版本名单必须钉住精确版本：同一 Agent Bridge 版本装出一致的插件集。"""
    from agent_bridge.dsh import plugins

    specs = plugins.read_plugin_list()
    assert specs, "包内插件名单不应为空"
    for spec in specs:
        # 作用域包自身以 @ 开头，版本分隔符取最后一个 @
        name, _, version = spec.rpartition("@")
        assert name.strip("@") and version, f"插件缺少精确版本：{spec}"
        assert version[0].isdigit(), f"插件版本未钉住（浮动 tag 或范围）：{spec}"


def _seed_profile(
    config_dir: Path,
    *,
    allow_builds: dict[str, bool] | None = None,
    profile: str = "web",
) -> Path:
    """模拟 dsh 已初始化的 profile（package.json + pnpm-workspace.yaml）。"""
    profile_dir = config_dir / "profiles" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "package.json").write_text(
        f'{{"name":"dsh-profile-{profile}","private":true}}', encoding="utf-8"
    )
    payload = "packages:\n  - .\n\nnodeLinker: hoisted\n"
    if allow_builds is not None:
        payload += "\nallowBuilds:\n" + "".join(
            f"  {name}: {'true' if flag else 'false'}\n" for name, flag in allow_builds.items()
        )
    (profile_dir / "pnpm-workspace.yaml").write_text(payload, encoding="utf-8")
    return profile_dir


def test_ensure_build_blocks_writes_deny_and_is_idempotent(tmp_path) -> None:
    """声明不构建：写入 allowBuilds 拒绝项、清理历史放行、保留其余配置。"""
    from agent_bridge.dsh import plugins

    config_dir = tmp_path / "dsh-home"
    profile = _seed_profile(config_dir, allow_builds={"some-pkg": True})
    yaml_path = profile / "pnpm-workspace.yaml"
    # 早期版本写入的放行条目必须被清掉，避免放行/拒绝并存
    payload = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    payload["onlyBuiltDependencies"] = ["node-pty", "esbuild"]
    payload["minimumReleaseAge"] = 1440
    payload["minimumReleaseAgeExclude"] = ["user-pkg@1.0.0"]
    payload["shamefullyHoist"] = True
    yaml_path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")

    assert plugins.ensure_build_blocks(profile) is True
    saved = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert saved["allowBuilds"] == {"some-pkg": True, "node-pty": False}
    assert saved["onlyBuiltDependencies"] == ["esbuild"]
    assert saved["minimumReleaseAge"] == 0
    # 用户已有键原样保留
    assert saved["minimumReleaseAgeExclude"] == ["user-pkg@1.0.0"]
    assert saved["shamefullyHoist"] is True
    assert saved["packages"] == ["."] and saved["nodeLinker"] == "hoisted"

    assert plugins.ensure_build_blocks(profile) is False
    # profile 尚未初始化（dsh 会先写模板）时不建文件
    assert plugins.ensure_build_blocks(tmp_path / "missing-profile") is False


def test_install_plugins_records_marker_and_retries_failures(
    service, home, passwd_lookup
) -> None:
    """安装成功才写 marker；失败条目下次启动只补装失败项。"""
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    results = {"dsh-context": _result(0, "ok"), "deepseek-idesign": _result(1, "pnpm ERR")}
    launcher.once_handler = lambda command: results[command[-1]]
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    specs = ["dsh-context", "deepseek-idesign"]

    service.dsh._install_plugins(
        "user1", identity=identity, config_dir=config_dir, dsh_binary="dsh", specs=specs
    )
    assert [call["command"] for call in launcher.once_calls] == [
        ["dsh", "plugin", "--profile", "web", "add", "dsh-context"],
        ["dsh", "plugin", "--profile", "web", "add", "deepseek-idesign"],
    ]
    # 安装环境指向用户 DSH_HOME，且不携带组级 API Key
    env = launcher.once_calls[0]["env"]
    assert env["DSH_HOME"] == str(config_dir)
    assert "AGENT_BRIDGE_DSH_API_KEY" not in env
    # 原生依赖已在安装前显式声明不构建（避免构建失败拖垮整份名单）
    blocked = yaml.safe_load((profile / "pnpm-workspace.yaml").read_text(encoding="utf-8"))
    assert blocked["allowBuilds"] == {"node-pty": False}
    assert blocked["minimumReleaseAge"] == 0
    marker = config_dir / "agent-bridge-plugins.txt"
    assert plugins.read_installed_specs(config_dir) == ["dsh-context"]
    assert oct(marker.stat().st_mode & 0o777) == "0o600"

    launcher.once_handler = lambda command: _result(0, "ok")
    service.dsh._install_plugins(
        "user1", identity=identity, config_dir=config_dir, dsh_binary="dsh", specs=specs
    )
    assert [call["command"][-1] for call in launcher.once_calls[2:]] == ["deepseek-idesign"]
    assert plugins.read_installed_specs(config_dir) == ["dsh-context", "deepseek-idesign"]


def test_install_plugins_initializes_profile_before_build_blocks_and_adds(
    service, home, passwd_lookup
) -> None:
    """首次初始化顺序：profile 模板 → 放行构建 → 逐个 add。"""
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)

    def handler(command: list[str]) -> RunCommandResult:
        if command[-1] == "install":  # dsh 初始化 profile 模板
            _seed_profile(config_dir)
        return _result(0, "ok")

    launcher.once_handler = handler
    service.dsh._install_plugins(
        "user1", identity=identity, config_dir=config_dir, dsh_binary="dsh", specs=["dsh-context"]
    )
    assert [call["command"] for call in launcher.once_calls] == [
        ["dsh", "plugin", "--profile", "web", "install"],
        ["dsh", "plugin", "--profile", "web", "add", "dsh-context"],
    ]
    blocked = yaml.safe_load(
        (config_dir / "profiles" / "web" / "pnpm-workspace.yaml").read_text(encoding="utf-8")
    )
    assert blocked["allowBuilds"] == {"node-pty": False}
    assert plugins.read_installed_specs(config_dir) == ["dsh-context"]


def test_install_plugins_writes_build_blocks_without_commands(
    service, home, passwd_lookup
) -> None:
    """名单已就位：只补写不构建声明，不执行任何 dsh 命令。"""
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    launcher.once_handler = lambda command: _result(0, "ok")
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)  # 无 build 声明
    plugins.write_installed_specs(config_dir, ["dsh-context"])  # 名单已就位

    service.dsh._install_plugins(
        "user1", identity=identity, config_dir=config_dir, dsh_binary="dsh", specs=["dsh-context"]
    )
    assert launcher.once_calls == []
    blocked = yaml.safe_load(
        (config_dir / "profiles" / "web" / "pnpm-workspace.yaml").read_text(encoding="utf-8")
    )
    assert blocked["allowBuilds"] == {"node-pty": False}


def test_install_plugins_recovers_from_eexist_by_cleaning_managed_profile(
    service, home, passwd_lookup, monkeypatch
) -> None:
    """旧 profile 升级报 pnpm EEXIST：限定清理后重试一次并重装完整名单。"""
    import agent_bridge.agent_workspace.process_tree as ws_process_tree
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    old_package = profile / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
    old_package.mkdir(parents=True)
    (old_package / "package.json").write_text(
        '{"name":"@deepseek-harness-tui/dsh-tui","version":"0.16.1"}', encoding="utf-8"
    )
    (profile / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (profile / "user-settings.json").write_text('{"user":true}', encoding="utf-8")
    (config_dir / "keep.txt").write_text("keep", encoding="utf-8")
    plugins.write_installed_specs(
        config_dir,
        [
            "@deepseek-harness-tui/dsh-tui@0.16.1",
            "@vectorize-io/hindsight-coding-agents@0.8.7",
        ],
    )
    specs = [
        "@deepseek-harness-tui/dsh-tui@0.21.3",
        "@vectorize-io/hindsight-coding-agents@0.8.7",
    ]
    calls: list[str] = []
    cleanup_seen: list[dict[str, bool]] = []

    def handler(command: list[str]) -> RunCommandResult:
        spec = command[-1]
        calls.append(spec)
        cleanup_seen.append(
            {
                "node_modules": (profile / "node_modules").exists(),
                "lock": (profile / "pnpm-lock.yaml").exists(),
            }
        )
        if len(calls) == 1:
            return _result(
                1,
                "ERR_PNPM_EEXIST: rename .../dsh-tui/node_modules -> "
                ".../dsh-tui_tmp_.../node_modules",
            )
        return _result(0, "ok")

    launcher.once_handler = handler
    monkeypatch.setattr(ws_process_tree, "pnpm_processes_for_path", lambda *a, **k: set())
    failures = service.dsh._install_plugins(
        "user1", identity=identity, config_dir=config_dir, dsh_binary="dsh", specs=specs
    )

    assert calls == [specs[0], specs[0], specs[1]]
    assert cleanup_seen[0] == {"node_modules": True, "lock": True}
    assert cleanup_seen[1] == {"node_modules": False, "lock": False}
    assert cleanup_seen[2] == {"node_modules": True, "lock": False}
    assert plugins.read_installed_specs(config_dir) == specs
    assert {failure.kind for failure in failures} == {"eexist"}
    # 受管清单外文件、package.json 与用户配置保留
    assert (profile / "package.json").exists()
    assert (profile / "user-settings.json").read_text(encoding="utf-8") == '{"user":true}'
    assert (config_dir / "keep.txt").exists()
    # 清理重装后写入成功指纹与 minimumReleaseAge 策略
    assert plugins.plugin_state_path(config_dir).exists()
    policy = yaml.safe_load((profile / "pnpm-workspace.yaml").read_text(encoding="utf-8"))
    assert policy["allowBuilds"] == {"node-pty": False}
    assert policy["minimumReleaseAge"] == 0


def test_install_plugins_eexist_retry_is_bounded(
    service, home, passwd_lookup, monkeypatch
) -> None:
    """EEXIST 只清理并重试一次，持续失败不无限循环、不写成功指纹。"""
    import agent_bridge.agent_workspace.process_tree as ws_process_tree
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    (profile / "node_modules").mkdir()
    launcher.once_handler = lambda command: _result(1, "ERR_PNPM_EEXIST: rename failed")
    monkeypatch.setattr(ws_process_tree, "pnpm_processes_for_path", lambda *a, **k: set())

    failures = service.dsh._install_plugins(
        "user1",
        identity=identity,
        config_dir=config_dir,
        dsh_binary="dsh",
        specs=["dsh-context@1.0.0"],
    )
    assert len(launcher.once_calls) == 2
    assert [failure.kind for failure in failures] == ["eexist", "eexist"]
    assert plugins.read_installed_specs(config_dir) == []
    assert not plugins.plugin_state_path(config_dir).exists()
    assert not (profile / "node_modules").exists()


def test_install_plugins_generic_failure_preserves_profile_dependencies(
    service, home, passwd_lookup
) -> None:
    """非可恢复失败（如内网源 404/500）不得清理已有依赖。"""
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    (profile / "node_modules").mkdir()
    (profile / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    launcher.once_handler = lambda command: _result(1, "ERR_PNPM_FETCH_404 package not found")

    failures = service.dsh._install_plugins(
        "user1",
        identity=identity,
        config_dir=config_dir,
        dsh_binary="dsh",
        specs=["dsh-context@1.0.0"],
    )
    assert len(launcher.once_calls) == 1
    assert [failure.kind for failure in failures] == ["generic"]
    assert (profile / "node_modules").exists()
    assert (profile / "pnpm-lock.yaml").exists()


def test_install_plugins_stale_lock_cleans_scoped_profile_before_commands(
    service, home, passwd_lookup, monkeypatch
) -> None:
    """遗留安装锁：只清理受管 profile 与引用该 profile 的 pnpm 进程。"""
    import agent_bridge.agent_workspace.process_tree as ws_process_tree
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    (profile / "node_modules").mkdir()
    (profile / "node_modules" / "old-sentinel").write_text("old", encoding="utf-8")
    (profile / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    home_lock = config_dir / ".plugin-manager" / "run.json"
    home_lock.parent.mkdir()
    home_lock.write_text('{"pid": 424242}', encoding="utf-8")
    profile_lock = profile / ".plugin-manager" / "run.json"
    profile_lock.parent.mkdir()
    profile_lock.write_text('{"pid": 424242}', encoding="utf-8")
    (profile / "user-settings.json").write_text("{}", encoding="utf-8")

    calls: list[tuple[Path, int | None]] = []

    def fake_processes(path, *, uid=None, **kwargs):
        calls.append((Path(path), uid))
        return {424242}

    terminated: list[list[int]] = []
    adapter = service.dsh.adapter
    monkeypatch.setattr(ws_process_tree, "pnpm_processes_for_path", fake_processes)
    monkeypatch.setattr(
        adapter,
        "_terminate_plugin_processes",
        lambda pids: terminated.append(sorted(pids)) or set(),
    )
    failures = service.dsh._install_plugins(
        "user1",
        identity=identity,
        config_dir=config_dir,
        dsh_binary="dsh",
        specs=["dsh-context"],
    )

    assert failures == []
    assert calls == [(profile, identity.uid)]
    assert terminated == [[424242]]
    # 只清理当前 profile 目录内的锁，DSH_HOME 根级锁可能属于同 DSH_HOME 其他 profile，必须保留
    assert not profile_lock.exists()
    assert home_lock.exists()
    # 清理发生在重装前：旧依赖文件已消失（安装成功后 node_modules 会由新包重建）
    assert not (profile / "node_modules" / "old-sentinel").exists()
    assert not (profile / "pnpm-lock.yaml").exists()
    assert (profile / "user-settings.json").exists()
    assert [call["command"][-1] for call in launcher.once_calls] == ["dsh-context"]
    assert plugins.read_installed_specs(config_dir) == ["dsh-context"]


def test_install_plugins_stale_lock_keeps_files_when_process_survives(
    service, home, passwd_lookup, monkeypatch
) -> None:
    """残留 pnpm 进程无法清理时不得删除锁/依赖，仅记录并保留下次重试。"""
    import agent_bridge.agent_workspace.process_tree as ws_process_tree
    from agent_bridge.dsh.launcher import resolve_linux_identity

    launcher = install_fake_launcher(service, home, passwd_lookup)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    profile = _seed_profile(config_dir)
    (profile / "node_modules").mkdir()
    lock = profile / ".plugin-manager" / "run.json"
    lock.parent.mkdir()
    lock.write_text('{"pid": 424242}', encoding="utf-8")
    # marker 看似齐全但状态文件缺失：清理失败时不得写出成功指纹或信任旧 marker
    from agent_bridge.dsh import plugins

    plugins.write_installed_specs(config_dir, ["dsh-context"])
    plugins.write_plugin_state(
        config_dir,
        fingerprint=plugins.compute_plugin_fingerprint(["dsh-context"]),
        specs=["dsh-context"],
    )
    state_path = plugins.plugin_state_path(config_dir)
    state_path.unlink()
    launcher.once_handler = lambda command: _result(1, "install lock busy")

    monkeypatch.setattr(ws_process_tree, "pnpm_processes_for_path", lambda *a, **k: {424242})
    monkeypatch.setattr(
        service.dsh.adapter,
        "_terminate_plugin_processes",
        lambda pids: {424242},
    )
    failures = service.dsh._install_plugins(
        "user1",
        identity=identity,
        config_dir=config_dir,
        dsh_binary="dsh",
        specs=["dsh-context"],
    )
    assert lock.exists()
    assert (profile / "node_modules").exists()
    assert [failure.kind for failure in failures] == ["lock_failed"]
    assert not state_path.exists()
    assert plugins.read_installed_specs(config_dir) == []
    assert launcher.once_calls == []


def test_tui_plugin_failure_reports_version_mismatch_and_eexist(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    """TUI 安装失败提示包含旧版本不兼容与 EEXIST 诊断，且不触碰 Web profile。"""
    import agent_bridge.agent_workspace.process_tree as ws_process_tree
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter, TUI_PLUGIN_LIST
    from agent_bridge.core.domain import ValidationError
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    configure_runtime(service)
    service.dsh._passwd_lookup = passwd_lookup
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "dsh-terminal" / "user1"
    profile = config_dir / "profiles" / "tui"
    profile.mkdir(parents=True)
    (profile / "package.json").write_text('{"name":"dsh-profile-tui"}', encoding="utf-8")
    (profile / "pnpm-workspace.yaml").write_text(
        "packages:\n  - .\n\nnodeLinker: hoisted\n", encoding="utf-8"
    )
    old_package = profile / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
    old_package.mkdir(parents=True)
    (old_package / "package.json").write_text(
        '{"name":"@deepseek-harness-tui/dsh-tui","version":"0.16.1"}', encoding="utf-8"
    )
    launcher = FakeLauncher()
    launcher.once_handler = lambda command: _result(
        1,
        "ERR_PNPM_EEXIST: rename .../dsh-tui/node_modules -> .../dsh-tui_tmp_.../node_modules",
    )
    adapter = DshTerminalAdapter(
        configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp"
    )
    monkeypatch.setattr(ws_process_tree, "pnpm_processes_for_path", lambda *a, **k: set())
    specs = plugins.parse_plugin_list(TUI_PLUGIN_LIST.read_text(encoding="utf-8"))

    with pytest.raises(ValidationError) as error:
        adapter.build_launch_plan(
            identity=identity,
            runtime_owner="user1",
            scope="personal",
            runtime_key="user1",
            port=48601,
            workspace=None,
            model_binding=service.dsh_configs.model_binding_for("groupa"),
            log_path=tmp_path/"tui.log",
        )
    message = str(error.value)
    assert "DSH TUI 插件未安装完成" in message
    assert "0.16.1" in message and "0.21.3" in message
    assert "skipping profile bundle" in message
    assert "ERR_PNPM_EEXIST" in message
    assert "node_modules" in message and "pnpm-lock.yaml" in message
    assert ".plugin-manager/run.json" in message
    assert all(call["command"][:4] == ["dsh", "plugin", "--profile", "tui"] for call in launcher.once_calls)
    # 只在 TUI profile 写入 pnpm 策略，不触碰 Web profile/DHS_HOME
    tui_policy = yaml.safe_load((profile / "pnpm-workspace.yaml").read_text(encoding="utf-8"))
    assert tui_policy["minimumReleaseAge"] == 0
    assert not (config_dir / "profiles" / "web").exists()
    assert not (home / "groupa" / ".config" / "dsh").exists()


def test_tui_mismatch_guard_reports_installed_version_and_cleanup_steps(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    """TUI 入口兜底校验：标记齐全但实际包仍是旧版本时拒绝启动并给出清理步骤。"""
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter, TUI_PLUGIN_LIST
    from agent_bridge.core.domain import ValidationError
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    configure_runtime(service)
    service.dsh._passwd_lookup = passwd_lookup
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "dsh-terminal" / "user1"
    profile = config_dir / "profiles" / "tui"
    profile.mkdir(parents=True)
    (profile / "package.json").write_text('{"name":"dsh-profile-tui"}', encoding="utf-8")
    (profile / "pnpm-workspace.yaml").write_text(
        "packages:\n  - .\n\nnodeLinker: hoisted\n", encoding="utf-8"
    )
    specs = plugins.parse_plugin_list(TUI_PLUGIN_LIST.read_text(encoding="utf-8"))
    plugins.write_installed_specs(config_dir, specs)
    old_package = profile / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
    old_package.mkdir(parents=True)
    (old_package / "package.json").write_text(
        '{"name":"@deepseek-harness-tui/dsh-tui","version":"0.16.1"}', encoding="utf-8"
    )
    launcher = FakeLauncher()
    adapter = DshTerminalAdapter(
        configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp"
    )
    # 隔离入口兜底逻辑：模拟本次安装阶段被跳过且 marker 状态未变
    monkeypatch.setattr(adapter, "_install_plugins", lambda *args, **kwargs: [])

    with pytest.raises(ValidationError) as error:
        adapter.build_launch_plan(
            identity=identity,
            runtime_owner="user1",
            scope="personal",
            runtime_key="user1",
            port=48602,
            workspace=None,
            model_binding=service.dsh_configs.model_binding_for("groupa"),
            log_path=tmp_path/"tui.log",
        )
    message = str(error.value)
    assert "DSH TUI 插件版本不匹配" in message
    assert "0.16.1" in message and "0.21.3" in message
    assert "skipping profile bundle" in message
    assert "node_modules" in message and "pnpm-lock.yaml" in message
    assert ".plugin-manager/run.json" in message
    assert launcher.once_calls == []


def test_tui_fingerprint_hit_with_old_package_reinstalls(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    """指纹命中但实际包仍是旧版本时不跳过，自动清理受管 profile 并重装。"""
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter, TUI_PLUGIN_LIST
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    configure_runtime(service)
    service.dsh._passwd_lookup = passwd_lookup
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "dsh-terminal" / "user1"
    profile = config_dir / "profiles" / "tui"
    profile.mkdir(parents=True)
    (profile / "package.json").write_text('{"name":"dsh-profile-tui"}', encoding="utf-8")
    (profile / "pnpm-workspace.yaml").write_text(
        "packages:\n  - .\n\nnodeLinker: hoisted\n", encoding="utf-8"
    )
    specs = plugins.parse_plugin_list(TUI_PLUGIN_LIST.read_text(encoding="utf-8"))
    plugins.write_installed_specs(config_dir, specs)
    plugins.write_plugin_state(
        config_dir,
        fingerprint=plugins.compute_plugin_fingerprint(specs),
        specs=specs,
    )
    old_package = profile / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
    old_package.mkdir(parents=True)
    (old_package / "package.json").write_text(
        '{"name":"@deepseek-harness-tui/dsh-tui","version":"0.16.1"}', encoding="utf-8"
    )
    launcher = FakeLauncher()
    adapter = DshTerminalAdapter(
        configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp"
    )
    monkeypatch.setattr(
        "agent_bridge.agent_workspace.process_tree.pnpm_processes_for_path",
        lambda *args, **kwargs: set(),
    )

    plan = adapter.build_launch_plan(
        identity=identity,
        runtime_owner="user1",
        scope="personal",
        runtime_key="user1",
        port=48603,
        workspace=None,
        model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path/"tui.log",
    )
    dsh_index = plan.command.index("dsh")
    assert plan.command[dsh_index : dsh_index + 3] == ["dsh", "--profile", "tui"]
    added = [call["command"][-1] for call in launcher.once_calls]
    assert added == specs
    assert plugins.installed_version_mismatches(profile, specs) == []
    assert plugins.read_installed_specs(config_dir) == specs
    assert plugins.plugin_state_path(config_dir).exists()


def test_tui_manual_cleanup_then_next_start_reinstalls(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    """按提示手工清掉 node_modules/pnpm-lock/锁后，指纹命中必须触发重装。"""
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter, TUI_PLUGIN_LIST
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity

    configure_runtime(service)
    service.dsh._passwd_lookup = passwd_lookup
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "agent-bridge" / "dsh-terminal" / "user1"
    profile = config_dir / "profiles" / "tui"
    profile.mkdir(parents=True)
    (profile / "package.json").write_text('{"name":"dsh-profile-tui"}', encoding="utf-8")
    (profile / "pnpm-workspace.yaml").write_text(
        "packages:\n  - .\n\nnodeLinker: hoisted\n", encoding="utf-8"
    )
    specs = plugins.parse_plugin_list(TUI_PLUGIN_LIST.read_text(encoding="utf-8"))
    plugins.write_installed_specs(config_dir, specs)
    plugins.write_plugin_state(
        config_dir,
        fingerprint=plugins.compute_plugin_fingerprint(specs),
        specs=specs,
    )
    old_package = profile / "node_modules" / "@deepseek-harness-tui" / "dsh-tui"
    old_package.mkdir(parents=True)
    (old_package / "package.json").write_text(
        '{"name":"@deepseek-harness-tui/dsh-tui","version":"0.16.1"}', encoding="utf-8"
    )
    (profile / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    lock = profile / ".plugin-manager" / "run.json"
    lock.parent.mkdir()
    lock.write_text('{"pid": 1}', encoding="utf-8")
    # 模拟用户按报错提示手工清理（marker 与指纹状态仍残留）
    import shutil

    shutil.rmtree(profile / "node_modules")
    (profile / "pnpm-lock.yaml").unlink()
    lock.unlink()
    launcher = FakeLauncher()
    adapter = DshTerminalAdapter(
        configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp"
    )
    monkeypatch.setattr(
        "agent_bridge.agent_workspace.process_tree.pnpm_processes_for_path",
        lambda *args, **kwargs: set(),
    )

    plan = adapter.build_launch_plan(
        identity=identity,
        runtime_owner="user1",
        scope="personal",
        runtime_key="user1",
        port=48604,
        workspace=None,
        model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path/"tui.log",
    )
    dsh_index = plan.command.index("dsh")
    assert plan.command[dsh_index : dsh_index + 3] == ["dsh", "--profile", "tui"]
    assert [call["command"][-1] for call in launcher.once_calls] == specs
    assert plugins.read_installed_specs(config_dir) == specs
    assert plugins.installed_plugin_version(profile, specs[0]) == "0.21.3"
    assert plugins.plugin_state_path(config_dir).exists()


def test_web_tui_dshbot_managed_profiles_are_isolated(service, home) -> None:
    """Web / TUI / DSH Bots 的受管 profile 目录与 pnpm 策略互相隔离。"""
    from agent_bridge.agent_workspace.adapters.dsh import DshWorkspaceAdapter
    from agent_bridge.agent_workspace.adapters.dshbot import DshBotWorkspaceAdapter
    from agent_bridge.agent_workspace.launcher import LinuxIdentity
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter
    from agent_bridge.dsh import plugins

    identity = LinuxIdentity(user="groupa", uid=os.getuid(), gid=os.getgid(), home=home)
    entries = [
        (
            DshWorkspaceAdapter(
                configs=service.dsh_configs, mcp_url="http://127.0.0.1:8080/mcp"
            ),
            "web",
            "web-user-key",
        ),
        (
            DshTerminalAdapter(
                configs=service.dsh_configs, mcp_url="http://127.0.0.1:8080/mcp"
            ),
            "tui",
            "tui-user-key",
        ),
        (
            DshBotWorkspaceAdapter(
                configs=service.dsh_configs, mcp_url="http://127.0.0.1:8080/mcp"
            ),
            "web",
            "dshbot-user-key",
        ),
    ]
    config_dirs = [adapter.config_dir(identity, "user1") for adapter, _, _ in entries]
    assert config_dirs == [
        home / ".config" / "dsh" / "user1",
        home / ".config" / "agent-bridge" / "dsh-terminal" / "user1",
        home / ".config" / "dshbot" / "user1",
    ]
    for (adapter, profile, user_key), config_dir in zip(entries, config_dirs):
        profile_dir = plugins.profile_dir_for(config_dir, profile)
        profile_dir.mkdir(parents=True)
        (profile_dir / "pnpm-workspace.yaml").write_text(
            f"packages:\n  - .\nuserKey: {user_key}\n", encoding="utf-8"
        )
    for (adapter, profile, user_key), config_dir in zip(entries, config_dirs):
        profile_dir = plugins.profile_dir_for(config_dir, profile)
        assert plugins.ensure_build_blocks(profile_dir) is True
        saved = yaml.safe_load((profile_dir / "pnpm-workspace.yaml").read_text(encoding="utf-8"))
        assert saved["minimumReleaseAge"] == 0
        assert saved["allowBuilds"] == {"node-pty": False}
        assert saved["userKey"] == user_key


def test_classify_plugin_failure_and_spec_version() -> None:
    from agent_bridge.dsh import plugins

    assert plugins.classify_plugin_failure("ERR_PNPM_EEXIST: rename x") == "eexist"
    assert plugins.classify_plugin_failure("EEXIST: rename /x/node_modules/a failed") == "eexist"
    assert plugins.classify_plugin_failure("ERR_PNPM_ENOTEMPTY: dir not empty") == "eexist"
    assert plugins.classify_plugin_failure("EEXIST: file already exists /tmp/foo") == "generic"
    assert plugins.classify_plugin_failure("ENOTEMPTY: directory not empty /tmp/foo") == "generic"
    assert (
        plugins.classify_plugin_failure('skipping profile bundle "@deepseek-harness-tui/dsh-tui"')
        == "version_mismatch"
    )
    assert (
        plugins.classify_plugin_failure("engines.dsh: requires dsh >=0.3.0, current 0.2.2")
        == "version_mismatch"
    )
    assert (
        plugins.classify_plugin_failure("@deepseek-ai/dsh peer dependency mismatch")
        == "version_mismatch"
    )
    assert plugins.classify_plugin_failure("Package foo is not compatible with Node 18") == "generic"
    assert plugins.classify_plugin_failure("requires dsh from something else") == "generic"
    assert plugins.classify_plugin_failure("registry returned 500") == "generic"

    assert plugins.spec_version("@scope/pkg@0.21.3") == "0.21.3"
    assert plugins.spec_version("pkg@1.2.3") == "1.2.3"
    assert plugins.spec_version("pkg@1.2.3-beta.1") == "1.2.3-beta.1"
    assert plugins.spec_version("pkg") is None
    assert plugins.spec_version("@scope/pkg") is None
    assert plugins.spec_version("@scope/pkg@^0.21.3") is None
    assert plugins.spec_version("@scope/pkg@latest") is None


def test_installed_version_mismatches_reports_missing_exact_package(tmp_path) -> None:
    from agent_bridge.dsh import plugins

    profile = tmp_path / "profiles" / "tui"
    profile.mkdir(parents=True)
    assert plugins.installed_version_mismatches(profile, ["@scope/pkg@1.0.0"]) == [
        ("@scope/pkg", None, "1.0.0")
    ]
    package = profile / "node_modules" / "@scope" / "pkg"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name":"@scope/pkg","version":"0.9.0"}', encoding="utf-8")
    assert plugins.installed_version_mismatches(profile, ["@scope/pkg@1.0.0"]) == [
        ("@scope/pkg", "0.9.0", "1.0.0")
    ]


def test_plugin_cleanup_rejects_escape_and_reports_failures(tmp_path) -> None:
    from agent_bridge.dsh import plugins

    config_dir = tmp_path / "config" / "dsh"
    config_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")

    # profile 位于受管 DSH_HOME 外：拒绝清理并报告失败
    outside_profile = outside / "profiles" / "tui"
    (outside_profile / "node_modules").mkdir(parents=True)
    outcome = plugins.remove_managed_profile_dependencies(config_dir, outside_profile)
    assert not outcome.ok
    assert outcome.failed
    assert (outside_profile / "node_modules").exists()

    # node_modules 为指向外部的符号链接：只删链接本身，不跟随删除外部目标
    profile = config_dir / "profiles" / "tui"
    profile.mkdir(parents=True)
    (profile / "node_modules").symlink_to(outside, target_is_directory=True)
    outcome = plugins.remove_managed_profile_dependencies(config_dir, profile)
    assert outcome.ok
    assert "node_modules" in outcome.removed
    assert not (profile / "node_modules").exists()
    assert (outside / "keep.txt").exists()

    # .plugin-manager 为指向外部的符号链接：拒绝清理外部 run.json
    profile2 = config_dir / "profiles" / "web"
    profile2.mkdir(parents=True)
    outside_lock_dir = outside / "pm"
    outside_lock_dir.mkdir()
    outside_lock = outside_lock_dir / "run.json"
    outside_lock.write_text('{"pid":1}', encoding="utf-8")
    (profile2 / ".plugin-manager").symlink_to(outside_lock_dir, target_is_directory=True)
    outcome = plugins.clear_plugin_install_locks(profile2)
    assert not outcome.ok
    assert outcome.failed
    assert outside_lock.exists()

    # 锁路径为目录：拒绝删除并报告失败
    profile3 = config_dir / "profiles" / "tui2"
    lock_dir = profile3 / ".plugin-manager" / "run.json"
    lock_dir.mkdir(parents=True)
    outcome = plugins.clear_plugin_install_locks(profile3)
    assert not outcome.ok
    assert lock_dir.exists()


def test_reset_managed_profile_failure_is_reported(service, home, passwd_lookup, tmp_path) -> None:
    """清理被跳过/存在安全边界问题时 _reset_managed_profile 返回 False。"""
    from agent_bridge.dsh.launcher import resolve_linux_identity

    identity = resolve_linux_identity("groupa", passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    profile = config_dir / "profiles" / "web"
    profile.mkdir(parents=True)
    (profile / "node_modules").mkdir()
    (profile / "node_modules" / "sentinel").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "run.json").write_text("{}", encoding="utf-8")
    (profile / ".plugin-manager").symlink_to(outside, target_is_directory=True)
    ok, labels = service.dsh.adapter._reset_managed_profile(
        "user1",
        identity=identity,
        config_dir=config_dir,
        profile_dir=profile,
    )
    assert ok is False
    # 返回值反映实际清理结果：node_modules 已删除，外部锁未被触碰
    assert labels == ["node_modules"]
    assert not (profile / "node_modules").exists()
    assert (outside / "run.json").exists()


def test_terminate_plugin_processes_escalates_and_treats_eperm_alive(
    service, monkeypatch
) -> None:
    import errno

    import agent_bridge.agent_workspace.adapters.dsh as adapter_module

    adapter = service.dsh.adapter
    monkeypatch.setattr(adapter_module, "PLUGIN_STALE_PROCESS_GRACE_SECONDS", 0.01)
    signals: list[tuple[int, int]] = []
    state = {"alive": True}

    def fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            if not state["alive"]:
                raise ProcessLookupError(errno.ESRCH, "no such process")
            return None
        signals.append((pid, sig))
        if sig == signal.SIGKILL:
            state["alive"] = False

    monkeypatch.setattr(adapter_module.os, "kill", fake_kill)
    assert adapter._plugin_pid_alive(424242) is True
    assert adapter._terminate_plugin_processes({424242}) == set()
    assert [sig for _pid, sig in signals] == [signal.SIGTERM, signal.SIGKILL]

    # 等待循环排除僵尸：进程存在但为僵尸时不再升级 SIGKILL
    signals.clear()
    state["alive"] = True
    monkeypatch.setattr(adapter_module.process_tree, "process_is_zombie", lambda pid: True)
    assert adapter._terminate_plugin_processes({424242}) == set()
    assert [sig for _pid, sig in signals] == [signal.SIGTERM]
    monkeypatch.setattr(adapter_module.process_tree, "process_is_zombie", lambda pid: False)

    state["alive"] = False
    assert adapter._plugin_pid_alive(424242) is False

    def denied(pid: int, sig: int) -> None:
        raise PermissionError(errno.EPERM, "operation not permitted")

    monkeypatch.setattr(adapter_module.os, "kill", denied)
    assert adapter._plugin_pid_alive(424242) is True
    assert adapter._terminate_plugin_processes({424242}) == {424242}


# -- 空闲回收默认值与插件依赖指纹（issue #14） --


def test_default_idle_timeout_is_720_and_explicit_config_preserved(service) -> None:
    from agent_bridge.dsh.config import DEFAULT_IDLE_TIMEOUT_MINUTES

    assert DEFAULT_IDLE_TIMEOUT_MINUTES == 720
    # 未显式保存（无配置行 / 行值为 0）时回落新默认 720。
    assert service.dsh_configs.runtime_config_for_runtime()["idle_timeout_minutes"] == 720
    with service.store.connect() as conn:
        conn.execute(
            "INSERT INTO dsh_runtime_config (id, idle_timeout_minutes) VALUES (1, 0)"
            " ON CONFLICT(id) DO UPDATE SET idle_timeout_minutes = 0"
        )
    assert service.dsh_configs.runtime_config_for_runtime()["idle_timeout_minutes"] == 720
    # 已显式保存的值（如升级前的 120）不被默认值覆盖。
    with service.store.connect() as conn:
        conn.execute("UPDATE dsh_runtime_config SET idle_timeout_minutes = 120 WHERE id = 1")
    assert service.dsh_configs.runtime_config_for_runtime()["idle_timeout_minutes"] == 120


def test_plugin_fingerprint_hit_skips_all_install_commands(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    list_path = tmp_path / "dsh-plugins.txt"
    list_path.write_text("dsh-context\ndeepseek-idesign\n", encoding="utf-8")
    monkeypatch.setattr(plugins, "plugin_list_path", lambda: list_path)
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: [])
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)

    service.dsh.ensure_running("user1")
    first_install_commands = len(launcher.once_calls)
    assert first_install_commands == 2
    state_path = plugins.plugin_state_path(config_dir)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["fingerprint"] == plugins.compute_plugin_fingerprint(
        ["dsh-context", "deepseek-idesign"]
    )
    assert state["plugins"] == ["dsh-context", "deepseek-idesign"]

    # 依赖未变化：重启完全跳过插件安装命令（零 run_once）。
    service.dsh._stop_state(service.dsh._read_state("personal", "user1"), "personal", "user1")
    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == first_install_commands
    assert (
        json.loads(state_path.read_text(encoding="utf-8"))["fingerprint"] == state["fingerprint"]
    )


def test_plugin_fingerprint_change_triggers_reinstall(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    list_path = tmp_path / "dsh-plugins.txt"
    list_path.write_text("dsh-context\n", encoding="utf-8")
    monkeypatch.setattr(plugins, "plugin_list_path", lambda: list_path)
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: [])
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)

    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 1
    # 名单版本变化（版本号变化）→ 重新执行安装。
    list_path.write_text("dsh-context@0.9.0\n", encoding="utf-8")
    service.dsh._stop_state(service.dsh._read_state("personal", "user1"), "personal", "user1")
    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 2
    state = json.loads(plugins.plugin_state_path(config_dir).read_text(encoding="utf-8"))
    assert state["plugins"] == ["dsh-context@0.9.0"]


def test_plugin_failure_does_not_write_success_fingerprint_and_retries(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    from agent_bridge.core.domain import ValidationError
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    list_path = tmp_path / "dsh-plugins.txt"
    list_path.write_text("dsh-context\ndsh-broken\n", encoding="utf-8")
    monkeypatch.setattr(plugins, "plugin_list_path", lambda: list_path)
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: [])
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)

    def handler(command: list[str]) -> RunCommandResult:
        return _result(1, "install failed") if "dsh-broken" in command else _result(0, "installed")

    launcher.once_handler = handler
    with pytest.raises(ValidationError, match="插件并集未安装成功"):
        service.dsh.ensure_running("user1")
    assert not launcher.starts
    state_path = plugins.plugin_state_path(config_dir)
    # 安装失败：不写成功指纹
    assert not state_path.exists()
    commands_after_first_start = len(launcher.once_calls)

    # 下次启动重试失败条目（成功条目不重装），全部就位后才写指纹。
    launcher.once_handler = None
    service.dsh.ensure_running("user1")
    retried_specs = [
        call["command"][-1] for call in launcher.once_calls[commands_after_first_start:]
    ]
    assert retried_specs == ["dsh-broken"]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["plugins"] == ["dsh-context", "dsh-broken"]


def test_plugin_corrupted_state_rechecks_and_rewrites(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    list_path = tmp_path / "dsh-plugins.txt"
    list_path.write_text("dsh-context\n", encoding="utf-8")
    monkeypatch.setattr(plugins, "plugin_list_path", lambda: list_path)
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: [])
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)

    service.dsh.ensure_running("user1")
    state_path = plugins.plugin_state_path(config_dir)
    state_path.write_text("{not-json", encoding="utf-8")

    # 状态损坏：重新校验；marker 齐全时无需执行安装命令即可补写指纹。
    service.dsh._stop_state(service.dsh._read_state("personal", "user1"), "personal", "user1")
    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 1
    assert json.loads(state_path.read_text(encoding="utf-8"))["plugins"] == ["dsh-context"]


def test_plugin_fingerprint_is_stable_and_version_sensitive(tmp_path) -> None:
    from agent_bridge.dsh import plugins

    base = plugins.compute_plugin_fingerprint(["a@1", "b@2"])
    assert base == plugins.compute_plugin_fingerprint(["a@1", "b@2"])
    # 顺序与内容都影响指纹
    assert base != plugins.compute_plugin_fingerprint(["b@2", "a@1"])
    assert base != plugins.compute_plugin_fingerprint(["a@2", "b@2"])
    assert base != plugins.compute_plugin_fingerprint(["a@1", "b@2", "c@3"])
    assert base.startswith("sha256:")


def test_plugins_install_before_web_start_and_only_once(
    service, home, passwd_lookup, monkeypatch, tmp_path
) -> None:
    """插件必须在 web 进程启动前装完（运行中的 DSH 不热加载），且只装一次。"""
    from agent_bridge.dsh import plugins

    configure_runtime(service)
    # 名单内置于包内：测试用受控名单文件替换读取入口
    list_path = tmp_path / "dsh-plugins.txt"
    list_path.write_text("dsh-context\ndeepseek-idesign\n", encoding="utf-8")
    monkeypatch.setattr(plugins, "plugin_list_path", lambda: list_path)
    monkeypatch.setattr(plugins, "read_bot_plugin_list", lambda: [])
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir)

    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 2
    # 竞态回归：所有安装动作都发生在 web 进程 start 之前
    first_start_index = next(i for i, entry in enumerate(launcher.order) if entry[0] == "start")
    assert all(entry[0] == "install" for entry in launcher.order[:first_start_index])
    assert plugins.read_installed_specs(config_dir) == ["dsh-context", "deepseek-idesign"]

    # 重启 runtime：marker 齐全，直接启动、不再执行任何安装命令
    service.dsh._stop_state(service.dsh._read_state("personal", "user1"), "personal", "user1")
    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 2
    second_start_index = len(launcher.order) - 1
    assert launcher.order[second_start_index][0] == "start"

    # 名单缺失（等价于版本名单为空）同样零执行
    list_path.unlink()
    service.dsh._stop_state(service.dsh._read_state("personal", "user1"), "personal", "user1")
    service.dsh.ensure_running("user1")
    assert len(launcher.once_calls) == 2


def test_install_plugins_stops_at_total_budget(service, home, passwd_lookup, monkeypatch) -> None:
    """安装总预算耗尽后停止尝试，不影响后续启动；已装条目保留。"""
    from agent_bridge.dsh import plugins
    from agent_bridge.dsh.launcher import resolve_linux_identity
    from agent_bridge.dsh import service as service_module

    launcher = install_fake_launcher(service, home, passwd_lookup)
    launcher.once_handler = lambda command: _result(0, "ok")
    monkeypatch.setattr(service_module, "PLUGIN_INSTALL_TOTAL_BUDGET_SECONDS", 0.0)
    identity = resolve_linux_identity("groupa", service.dsh._passwd_lookup)
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    _seed_profile(config_dir, allow_builds={"node-pty": False})  # 构建声明已就位，隔离预算行为

    service.dsh._install_plugins(
        "user1",
        identity=identity,
        config_dir=config_dir,
        dsh_binary="dsh",
        specs=["dsh-context", "deepseek-idesign"],
    )
    assert launcher.once_calls == []
    assert plugins.read_installed_specs(config_dir) == []


def test_command_template_renders_patch_placeholder(service) -> None:
    command = service.dsh._build_command(
        "dsh web {patch} --host 127.0.0.1 --port {port} --no-open", 48500
    )
    assert command == ["dsh", "web", "--host", "127.0.0.1", "--port", "48500", "--no-open"]
    with_patch = service.dsh._build_command(
        "dsh web {patch} --port {port}",
        48500,
        patch_paths=[
            Path("/home/u/.config/dsh/user1/agent-bridge-model.patch.yml"),
            Path("/home/u/my dir/agent-bridge-mcp.patch.yml"),
        ],
    )
    # 多份覆盖文件按序叠加（模型在前、MCP 在后），路径含空格时正确转义
    assert with_patch == [
        "dsh",
        "web",
        "--patch",
        "/home/u/.config/dsh/user1/agent-bridge-model.patch.yml",
        "--patch",
        "/home/u/my dir/agent-bridge-mcp.patch.yml",
        "--port",
        "48500",
    ]


def test_auth_entry_is_captured_from_start_log(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)

    log_path = service.paths.logs_dir / "dsh-runtimes" / "user1.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "dsh web: http://127.0.0.1:48500/?token=launch-token-abc (LAN: http://10.0.0.2:48500/?token=launch-token-abc)\n",
        encoding="utf-8",
    )
    service.dsh.ensure_running("user1")
    state = service.dsh._read_state("personal", "user1")
    assert state["auth_path"] == "/"
    assert state["auth_query"] == "token=launch-token-abc"
    assert service.dsh.workspace_auth("user1") == ("/", "token=launch-token-abc")


def test_auth_entry_missing_is_tolerated(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)
    result = service.dsh.ensure_running("user1")
    assert result["status"] == "running"
    assert service.dsh.workspace_auth("user1") is None


def test_ensure_running_rejects_unassigned_or_unconfigured(service) -> None:
    service.access.create_user(actor="root", user_id="lonely")
    with pytest.raises(Exception):
        service.dsh.ensure_running("lonely")

    configure_runtime(service)
    service.access.create_user(actor="root", user_id="other-group-user")
    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.access.set_user_group(actor="root", user_id="other-group-user", group_key="groupb")
    with pytest.raises(Exception) as exc_info:
        service.dsh.ensure_running("other-group-user")
    assert "尚未配置" in str(exc_info.value)


def test_dead_process_state_is_restarted(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    terminated = patch_lifecycle(service, monkeypatch, launcher=launcher)

    state = {
        "user_id": "user1",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": 400123,
        "port": 48400,
        "config_dir": str(home / "groupa" / ".config" / "dsh" / "user1"),
        "log_path": str(service.paths.logs_dir / "dsh-runtimes" / "user1.log"),
        "started_at": time.time() - 3600,
        "last_access_at": time.time() - 3600,
    }
    service.dsh._write_state("personal", "user1", state)

    result = service.dsh.ensure_running("user1")
    assert result["status"] == "running"
    assert len(launcher.starts) == 1
    assert terminated == []  # 进程已死，无需发信号
    assert service.dsh._read_state("personal", "user1")["pid"] == launcher.starts[0]["pid"]


def test_wedged_process_is_restarted_after_timeout(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    # 老实例存活但端口长期不健康（启动早已超过就绪窗口）
    terminated = patch_lifecycle(service, monkeypatch, alive_pids={400123}, launcher=launcher)

    state = {
        "user_id": "user1",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": 400123,
        "port": 48400,
        "config_dir": "",
        "log_path": "",
        "started_at": time.time() - 3600,
        "last_access_at": time.time() - 3600,
    }
    service.dsh._write_state("personal", "user1", state)

    result = service.dsh.ensure_running("user1")
    assert result["status"] == "running"
    assert terminated == [400123]
    assert len(launcher.starts) == 1


def test_starting_instance_is_reused_without_restart(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    # 老实例存活、尚未通过健康探测，但仍在启动窗口内：不重启，返回 starting
    patch_lifecycle(service, monkeypatch, alive_pids={400124})

    state = {
        "user_id": "user1",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": 400124,
        "port": 48400,
        "config_dir": "",
        "log_path": "",
        "started_at": time.time() - 5,
        "last_access_at": time.time() - 5,
    }
    service.dsh._write_state("personal", "user1", state)

    result = service.dsh.ensure_running("user1")
    assert result["status"] == "starting"
    assert launcher.starts == []


def test_group_change_restarts_runtime(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.dsh_configs.save_group_config("root", group_key="groupb", default_model="gpt-x")

    old_pid = 410100
    terminated = patch_lifecycle(
        service, monkeypatch, alive_pids={old_pid}, healthy_ports={48400}, launcher=launcher
    )
    state = {
        "user_id": "user1",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": old_pid,
        "port": 48400,
        "config_dir": "",
        "log_path": "",
        "started_at": time.time(),
        "last_access_at": time.time(),
    }
    service.dsh._write_state("personal", "user1", state)

    service.access.set_user_group(actor="root", user_id="user1", group_key="groupb")
    result = service.dsh.ensure_running("user1")
    assert result["status"] == "running"
    assert result["group_key"] == "groupb"
    assert terminated == [old_pid]


def test_stop_runtime_keeps_config_dir(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    pid = 410200
    patch_lifecycle(service, monkeypatch, alive_pids={pid}, healthy_ports={48400})
    config_dir = home / "groupa" / ".config" / "dsh" / "user1"
    config_dir.mkdir(parents=True)
    (config_dir / "session.json").write_text("{}", encoding="utf-8")
    state = {
        "user_id": "user1",
        "group_key": "groupa",
        "linux_user": "groupa",
        "pid": pid,
        "port": 48400,
        "config_dir": str(config_dir),
        "log_path": "",
        "started_at": time.time(),
        "last_access_at": time.time(),
    }
    service.dsh._write_state("personal", "user1", state)

    stopped = service.dsh.stop_runtime("user1")
    assert stopped["stopped"] is True
    assert service.dsh._read_state("personal", "user1") is None
    # 停止 Runtime 不删除用户 DSH 配置和 session 数据
    assert (config_dir / "session.json").exists()


# -- Runtime 子进程全量回收 --


def _install_fake_process_world(service, monkeypatch, *, tree: dict[int, int], marked: set[int], stubborn: set[int]):
    """替换 _terminate_pid 依赖的进程世界：父进程表 tree、标记命中 marked。

    返回 (signals, alive)：signals 记录 (pid, 信号) 的发送序列；alive 是
    当期存活 pid 集合。stubborn 中的 pid 模拟忽略 SIGTERM 的卡死进程，
    只对 SIGKILL 退出。
    """
    import signal as signal_module

    alive = {pid for pid in tree} | set(marked)
    signals: list[tuple[int, int]] = []

    def fake_pid_alive(pid: int) -> bool:
        return pid in alive

    def fake_signal(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        if pid not in alive:
            return
        needed = {signal_module.SIGKILL} if pid in stubborn else {
            signal_module.SIGTERM,
            signal_module.SIGKILL,
        }
        if sig in needed:
            alive.discard(pid)

    def fake_descendants(root_pid: int, *, parent_map=None) -> set[int]:
        children: dict[int, list[int]] = {}
        for pid, ppid in tree.items():
            children.setdefault(ppid, []).append(pid)
        found = {root_pid} if root_pid in tree else set()
        queue = [root_pid]
        while queue:
            for child in children.get(queue.pop(), ()):
                if child not in found:
                    found.add(child)
                    queue.append(child)
        return found

    def fake_marked_pids(mark: str, *, mark_env="", proc_root=None) -> set[int]:
        return set(marked) if mark == "personal:user1" else set()

    monkeypatch.setattr(service.dsh, "_pid_alive", staticmethod(fake_pid_alive))
    monkeypatch.setattr(service.dsh, "_signal_process", staticmethod(fake_signal))
    monkeypatch.setattr("agent_bridge.dsh.process_tree.descendants", fake_descendants)
    monkeypatch.setattr("agent_bridge.dsh.process_tree.marked_pids", fake_marked_pids)
    return signals, alive


def test_terminate_pid_sweeps_detached_children_and_orphans(service, monkeypatch) -> None:
    # DSH 子进程各自 detached（独立进程组），主进程组信号覆盖不到：
    # 100(root) → 101/102（detached 后代），200 是父链已断、只能靠环境
    # 标记定位的孤儿；102 卡死、需升级 SIGKILL。
    signals, alive = _install_fake_process_world(
        service,
        monkeypatch,
        tree={100: 1, 101: 100, 102: 100},
        marked={200},
        stubborn={102},
    )

    stopped = service.dsh._terminate_pid(
        100, grace_seconds=0.2, mark=process_tree.runtime_mark_value("personal", "user1")
    )
    assert stopped is True
    assert not alive

    import signal as signal_module

    term_targets = {pid for pid, sig in signals if sig == signal_module.SIGTERM}
    kill_targets = {pid for pid, sig in signals if sig == signal_module.SIGKILL}
    # SIGTERM 覆盖主进程、detached 后代与环境标记孤儿
    assert term_targets == {100, 101, 102, 200}
    # 只有卡死的 102 升级 SIGKILL
    assert kill_targets == {102}


def test_terminate_pid_sweeps_marked_orphans_after_root_exit(service, monkeypatch) -> None:
    # 主进程已死（崩溃后被发现）：环境标记命中的遗留子进程仍要回收
    signals, alive = _install_fake_process_world(
        service, monkeypatch, tree={}, marked={300}, stubborn=set()
    )

    stopped = service.dsh._terminate_pid(
        100, grace_seconds=0.1, mark=process_tree.runtime_mark_value("personal", "user1")
    )
    assert stopped is True
    assert not alive
    assert (300, signal.SIGTERM) in signals

    # 无标记且主进程不在：维持原语义，视为无可停止
    signals.clear()
    assert service.dsh._terminate_pid(100, grace_seconds=0.1) is False
    assert not signals


def test_terminate_pid_without_mark_only_reaches_process_tree(service, monkeypatch) -> None:
    # 旧 state（未带标记的历史实例）启动的进程：只靠父进程树回收；
    # 父链已断且无标记的孤儿（999）无法定位，这是历史实例的已知边界。
    signals, alive = _install_fake_process_world(
        service, monkeypatch, tree={100: 1, 101: 100}, marked={999}, stubborn=set()
    )

    stopped = service.dsh._terminate_pid(100, grace_seconds=0.1)
    assert stopped is True
    assert alive == {999}
    assert {pid for pid, _ in signals} == {100, 101}


def test_stop_runtime_passes_runtime_mark_to_termination(service, monkeypatch) -> None:
    captured: list[dict] = []

    def fake_terminate(pid: int, *, grace_seconds: float, mark: str | None = None) -> bool:
        captured.append({"pid": pid, "mark": mark})
        return True

    monkeypatch.setattr(service.dsh, "_terminate_pid", fake_terminate)
    service.dsh._write_state(
        "personal",
        "user1",
        {
            "user_id": "user1",
            "group_key": "groupa",
            "linux_user": "groupa",
            "pid": 410400,
            "port": 48400,
            "config_dir": "",
            "log_path": "",
            "started_at": time.time(),
            "last_access_at": time.time(),
        },
    )

    service.dsh.stop_runtime("user1")
    assert captured == [{"pid": 410400, "mark": "personal:user1"}]


def test_runtime_mark_is_injected_into_web_process_env(
    service, home, passwd_lookup, monkeypatch
) -> None:
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)

    service.dsh.ensure_running("user1")
    assert launcher.starts[0]["env"][process_tree.RUNTIME_MARK_ENV] == "personal:user1"


def test_https_mode_passes_managed_ca_bundle_to_launcher_and_plugin_env(
    service, home, passwd_lookup, monkeypatch, self_signed_cert
) -> None:
    from agent_bridge.core.config import MANAGED_CA_BUNDLE_FILENAME, MANAGED_SUBPROCESS_CA_ENV_VARS

    for name in MANAGED_SUBPROCESS_CA_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    cert, key = self_signed_cert
    paths = service.paths
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n'
        'mode = "https"\n'
        f'ssl_certfile = "{cert}"\nssl_keyfile = "{key}"\n',
        encoding="utf-8",
    )
    configure_runtime(service)
    launcher = install_fake_launcher(service, home, passwd_lookup)
    patch_lifecycle(service, monkeypatch, launcher=launcher)

    service.dsh.ensure_running("user1")

    web_env = launcher.starts[0]["env"]
    bundle = Path(web_env["SSL_CERT_FILE"])
    assert bundle.name == MANAGED_CA_BUNDLE_FILENAME
    assert bundle.is_file()
    assert web_env["NODE_EXTRA_CA_CERTS"] == str(bundle)
    assert web_env["REQUESTS_CA_BUNDLE"] == str(bundle)
    assert "NODE_TLS_REJECT_UNAUTHORIZED" not in web_env
    text = bundle.read_text(encoding="utf-8")
    assert cert.read_text(encoding="utf-8").strip() in text
    assert launcher.once_calls, "DSH 插件首装应执行一次"
    plugin_env = launcher.once_calls[0]["env"]
    for var in MANAGED_SUBPROCESS_CA_ENV_VARS:
        assert plugin_env[var] == str(bundle)


def test_idle_reaper_stops_expired_only(service, home, passwd_lookup, monkeypatch) -> None:
    configure_runtime(service)
    install_fake_launcher(service, home, passwd_lookup)
    terminated = patch_lifecycle(service, monkeypatch, alive_pids={410300, 410301}, healthy_ports={48400, 48401})
    old = time.time() - 10 * 24 * 60 * 60
    for user_id, pid, port, last_access in (("user1", 410300, 48400, old), ("user2", 410301, 48401, time.time())):
        service.dsh._write_state(
            "personal",
            user_id,
            {
                "user_id": user_id,
                "group_key": "groupa",
                "linux_user": "groupa",
                "pid": pid,
                "port": port,
                "config_dir": "",
                "log_path": "",
                "started_at": last_access,
                "last_access_at": last_access,
            },
        )

    stopped = service.dsh.stop_idle_expired()
    assert stopped == ["user1"]
    assert service.dsh._read_state("personal", "user1") is None
    assert service.dsh._read_state("personal", "user2") is not None
    assert 410300 in terminated and 410301 not in terminated


def test_touch_refreshes_last_access(service, monkeypatch) -> None:
    old = time.time() - 3600
    service.dsh._write_state(
        "personal",
        "user1",
        {
            "user_id": "user1",
            "group_key": "groupa",
            "linux_user": "groupa",
            "pid": 410400,
            "port": 48400,
            "config_dir": "",
            "log_path": "",
            "started_at": old,
            "last_access_at": old,
        },
    )
    service.dsh.touch_runtime("user1")
    assert service.dsh._read_state("personal", "user1")["last_access_at"] > old


def test_recover_cleans_dead_and_keeps_alive(service, monkeypatch) -> None:
    patch_lifecycle(service, monkeypatch, alive_pids={410500}, healthy_ports={48400})
    for user_id, pid in (("user1", 410500), ("user2", 410501)):
        service.dsh._write_state(
            "personal",
            user_id,
            {
                "user_id": user_id,
                "group_key": "groupa",
                "linux_user": "groupa",
                "pid": pid,
                "port": 48400,
                "config_dir": "",
                "log_path": "",
                "started_at": time.time(),
                "last_access_at": time.time(),
            },
        )
    result = service.dsh.recover()
    assert result == {"kept": 1, "cleaned": 1, "stopped_shared": 0}
    assert service.dsh._read_state("personal", "user1") is not None
    assert service.dsh._read_state("personal", "user2") is None


def test_port_pool_skips_occupied(service, monkeypatch) -> None:
    service.dsh._write_state(
            "personal", "user2", {
            "user_id": "user2",
            "group_key": "groupa",
            "linux_user": "groupa",
            "pid": 410600,
            "port": 48400,
            "config_dir": "",
            "log_path": "",
            "started_at": time.time(),
            "last_access_at": time.time(),
        },
    )
    patch_lifecycle(service, monkeypatch, alive_pids={410600})
    monkeypatch.setattr(service.dsh, "_port_in_use", staticmethod(lambda port: port == 48401))
    assert service.dsh._available_port() == 48402


def test_require_runtime_target_reads_registered_state_only(service, monkeypatch) -> None:
    patch_lifecycle(service, monkeypatch, alive_pids={410700}, healthy_ports={48410})
    service.dsh._write_state(
            "personal", "user1", {
            "user_id": "user1",
            "group_key": "groupa",
            "linux_user": "groupa",
            "pid": 410700,
            "port": 48410,
            "config_dir": "",
            "log_path": "",
            "started_at": time.time(),
            "last_access_at": time.time() - 600,
        },
    )
    target = service.dsh.require_runtime_target("user1")
    assert target == "http://127.0.0.1:48410"
    # 访问刷新了空闲时间
    assert service.dsh._read_state("personal", "user1")["last_access_at"] > time.time() - 60
    assert service.dsh.require_runtime_target("user2") is None


# -- API 集成 --


def test_dsh_runtime_api_flow(service, home, passwd_lookup, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from agent_bridge.api.app import create_app

    # 该用例验证 Web 工作台 runtime ensure/stop 的既有 API 路径；当前 Web 入口默认停用。
    monkeypatch.setattr("agent_bridge.agent_workspace.web_mode.WEB_WORKSPACE_ENABLED", True)
    configure_runtime(service)
    client = TestClient(create_app(service.paths, {"root"}))
    headers_user = {"X-Agent-Bridge-User": "user1", "User-Agent": "Mozilla/5.0 AgentBridgeClient/1.0"}
    headers_root = {"X-Agent-Bridge-User": "root"}

    # create_app 会基于同一数据目录装配新的 service；进程类 fakes 需装在 app 实例上
    app_service = client.app.state.agent_bridge_service
    install_fake_launcher(app_service, home, passwd_lookup)

    status = client.get("/api/v1/dsh/runtime", headers=headers_user).json()
    assert status["status"] == "stopped"

    # 先经 API 保存全局运行配置与组级配置
    runtime_saved = client.put(
        "/api/v1/dsh/runtime-config",
        headers=headers_root,
        json={
            "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
            "idle_timeout_minutes": 120,
            "base_url": "http://model.internal/v1",
            "available_models": ["gpt-x", "gpt-y"],
            "expected_edit_token": client.get("/api/v1/dsh/runtime-config", headers=headers_root).json()["edit_token"],
        },
    )
    assert runtime_saved.status_code == 200, runtime_saved.text
    assert runtime_saved.json()["available_models"] == ["gpt-x", "gpt-y"]

    saved = client.put(
        "/api/v1/dsh/group-configs/groupa",
        headers=headers_root,
        json={"linux_user": "groupa", "default_model": "gpt-x", "api_key": "sk-secret"},
    )
    assert saved.status_code == 200
    assert saved.json()["api_key_set"] is True
    assert "api_key" not in saved.json()
    # API 也拒绝不在全局列表中的默认模型
    rejected = client.put(
        "/api/v1/dsh/group-configs/groupa",
        headers=headers_root,
        json={"default_model": "nope", "expected_edit_token": saved.json()["edit_token"]},
    )
    assert rejected.status_code == 400

    launcher = app_service.dsh._launcher
    patch_lifecycle(app_service, monkeypatch, launcher=launcher)

    ensured = client.post("/api/v1/dsh/runtime/ensure", headers=headers_user)
    assert ensured.status_code == 200
    payload = ensured.json()
    assert payload["status"] == "running"
    assert "port" not in payload and "pid" not in payload

    # 管理端可以看到端口等细节，普通用户被拒绝
    listed = client.get("/api/v1/dsh/runtimes", headers=headers_root).json()
    assert listed["runtimes"][0]["port"] > 0
    assert client.get("/api/v1/dsh/runtimes", headers=headers_user).status_code == 403

    stopped = client.post("/api/v1/dsh/runtime/stop", headers=headers_user)
    assert stopped.status_code == 200
    assert stopped.json()["stopped"] is True

    # 未识别身份的调用被拒绝
    assert client.get("/api/v1/dsh/runtime").status_code == 401


def test_dsh_runtime_config_api_roundtrip(service) -> None:
    from fastapi.testclient import TestClient
    from agent_bridge.api.app import create_app

    client = TestClient(create_app(service.paths, {"root"}))
    headers_root = {"X-Agent-Bridge-User": "root"}

    current = client.get("/api/v1/dsh/runtime-config", headers=headers_root)
    assert current.status_code == 200
    saved = client.put(
        "/api/v1/dsh/runtime-config",
        headers=headers_root,
        json={
            "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
            "idle_timeout_minutes": 90,
            "base_url": "http://model.internal/v1",
            "available_models": ["m1"],
            "expected_edit_token": current.json()["edit_token"],
        },
    )
    assert saved.status_code == 200
    assert saved.json()["idle_timeout_minutes"] == 90

    conflict = client.put(
        "/api/v1/dsh/runtime-config",
        headers=headers_root,
        json={
            "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
            "idle_timeout_minutes": 90,
            "base_url": "http://model.internal/v1",
            "available_models": ["m1"],
            "expected_edit_token": "stale",
        },
    )
    assert conflict.status_code == 409


# -- 公共模型接入迁移 --

_LEGACY_GROUP_LLM_COLUMNS = {
    "base_url": "TEXT NOT NULL DEFAULT ''",
    "available_models_json": "TEXT NOT NULL DEFAULT '[]'",
}


def _legacy_dsh_store(tmp_path, *, group_rows: list[tuple], runtime_row: tuple | None):
    """构造升级前的库：base_url/可用模型还挂在组配置上。"""
    from agent_bridge.storage.sqlite import SQLiteStore

    store = SQLiteStore(tmp_path / "legacy.db")
    store.init_schema()
    with store.connect() as conn:
        for column, definition in _LEGACY_GROUP_LLM_COLUMNS.items():
            conn.execute(f"ALTER TABLE dsh_group_configs ADD COLUMN {column} {definition}")
        for group_key, base_url, models_json in group_rows:
            conn.execute(
                "INSERT INTO dsh_group_configs"
                " (group_key, linux_user, default_model, base_url, available_models_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (group_key, group_key, "gpt-x", base_url, models_json),
            )
        if runtime_row is not None:
            conn.execute(
                "INSERT INTO dsh_runtime_config (id, web_command, idle_timeout_minutes, base_url, available_models_json)"
                " VALUES (1, ?, ?, ?, ?)",
                runtime_row,
            )
    return store


def _dsh_public_config(store) -> tuple[str, list[str]]:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT base_url, available_models_json FROM dsh_runtime_config WHERE id = 1"
        ).fetchone()
    return (row[0], json.loads(row[1])) if row else ("", [])


def test_client_session_ttl_migration_preserves_saved_values(tmp_path) -> None:
    from agent_bridge.storage.sqlite import SQLiteStore

    store = SQLiteStore(tmp_path / "legacy.db")
    store.init_schema()
    with store.connect() as conn:
        conn.execute("ALTER TABLE dsh_runtime_config DROP COLUMN client_session_ttl_minutes")
        conn.execute("INSERT INTO dsh_runtime_config (id, idle_timeout_minutes) VALUES (1, 90)")
    store.migrate_phase2()
    config = store.dsh_config.get_runtime_config()
    assert config["client_session_ttl_minutes"] == 720
    assert config["idle_timeout_minutes"] == 90
    with store.connect() as conn:
        conn.execute("UPDATE dsh_runtime_config SET client_session_ttl_minutes = 45")
    store.migrate_phase2()
    assert store.dsh_config.get_runtime_config()["client_session_ttl_minutes"] == 45


def test_model_vision_migration_preserves_existing_model_catalog(tmp_path) -> None:
    from agent_bridge.storage.sqlite import SQLiteStore

    store = SQLiteStore(tmp_path / "legacy.db")
    store.init_schema()
    with store.connect() as conn:
        conn.execute("ALTER TABLE dsh_runtime_config DROP COLUMN model_vision_json")
        conn.execute(
            "INSERT INTO dsh_runtime_config (id, available_models_json) VALUES (1, ?)",
            ('["legacy"]',),
        )

    store.migrate_phase2()
    config = store.dsh_config.get_runtime_config()
    assert config["available_models"] == ["legacy"]
    assert config["model_vision"] == {}
    store.dsh_config.save_runtime_config(
        web_command="", idle_timeout_minutes=120, base_url="", available_models=["legacy"], model_vision={"legacy": True},
    )
    store.migrate_phase2()
    assert store.dsh_config.get_runtime_config()["model_vision"] == {"legacy": True}


def test_legacy_model_limits_are_preserved_when_upgrading_and_saving(service) -> None:
    store = service.dsh_configs._store
    with store.connect() as conn:
        conn.execute("ALTER TABLE dsh_runtime_config DROP COLUMN model_configs_json")
        conn.execute("ALTER TABLE dsh_runtime_config DROP COLUMN default_model")
        conn.execute(
            """INSERT INTO dsh_runtime_config
                (id, available_models_json, model_vision_json, context_window, max_tokens)
                VALUES (1, ?, ?, 200000, 32768)""",
            ('["gpt-x","legacy"]', '{"gpt-x":true}'),
        )
        conn.execute("INSERT INTO dsh_group_configs (group_key, default_model) VALUES ('groupa', 'legacy')")
    store.migrate_phase2()
    current = service.dsh_configs.get_runtime_config("root")
    assert current["default_model"] == ""
    assert current["model_configs"] == [
        workspace_model("gpt-x", context_window=200_000, max_tokens=32_768, supports_vision=True),
        workspace_model("legacy", context_window=200_000, max_tokens=32_768),
    ]
    assert service.dsh_configs.model_binding_for("groupa")["default_model"] == "legacy"
    saved = service.dsh_configs.save_runtime_config(
        "root", web_command="", idle_timeout_minutes=120, expected_edit_token=current["edit_token"],
        model_configs=[{"id": "gpt-x", "max_tokens": 16_384}, {"id": "legacy"}],
    )
    store.migrate_phase2()
    assert service.dsh_configs.get_runtime_config("root") == saved
    assert [row["max_tokens"] for row in saved["model_configs"]] == [16_384, 32_768]


def test_dsh_public_llm_config_backfilled_from_legacy_group_columns(tmp_path: Path) -> None:
    """升级不得静默丢弃已保存的 Base URL / 可用模型（否则 DSH 退回内置供应商）。"""
    store = _legacy_dsh_store(
        tmp_path,
        group_rows=[
            ("groupa", "https://gateway.internal/v1", '["gpt-x"]'),
            ("groupb", "", '["gpt-y"]'),
            ("groupc", "", "not-json"),
        ],
        runtime_row=("dsh web {port}", 120, "", "[]"),
    )

    store.migrate_phase2()

    assert _dsh_public_config(store) == ("https://gateway.internal/v1", ["gpt-x", "gpt-y"])
    with store.connect() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(dsh_group_configs)")}
    assert "base_url" not in columns
    assert "available_models_json" not in columns

    # 幂等：重复迁移不再改动
    store.migrate_phase2()
    assert _dsh_public_config(store) == ("https://gateway.internal/v1", ["gpt-x", "gpt-y"])


def test_dsh_public_llm_config_backfill_keeps_newer_global_values(tmp_path: Path) -> None:
    store = _legacy_dsh_store(
        tmp_path,
        group_rows=[("groupa", "https://legacy.internal/v1", '["legacy-model"]')],
        runtime_row=("dsh web {port}", 120, "https://current.internal/v1", '["current-model"]'),
    )

    store.migrate_phase2()

    assert _dsh_public_config(store) == ("https://current.internal/v1", ["current-model"])


def test_dsh_public_llm_config_backfill_without_legacy_values(tmp_path: Path) -> None:
    """旧组也没有配置时不建全局行，保持“未配置”的语义与告警。"""
    store = _legacy_dsh_store(
        tmp_path,
        group_rows=[("groupa", "", "[]")],
        runtime_row=None,
    )

    store.migrate_phase2()

    assert _dsh_public_config(store) == ("", [])
