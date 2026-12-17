"""AI Vision 接入（issue #56）的配置、按需同步与停用清理测试。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.agent_workspace import ai_vision
from agent_bridge.agent_workspace.launcher import LinuxIdentity, PopenDshLauncher
from agent_bridge.core.domain import ValidationError


def _identity(home: Path) -> LinuxIdentity:
    return LinuxIdentity(user="linux-user", uid=os.getuid(), gid=os.getgid(), home=home)


def _settings(**overrides: Any) -> ai_vision.AiVisionSettings:
    payload = {
        "enabled": True,
        "url": "https://vision.example",
        "email": "ops@example.com",
        "password": "s3cret pass",
        "space_id": "space-1",
        "collection_mode": "full",
    }
    payload.update(overrides)
    return ai_vision.AiVisionSettings(**payload)


class FakeLauncher:
    """记录 ``aiv`` 一次性命令并模拟安装产物（覆盖真实 CLI 行为的最小桩）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_connect = False
        self.fail_login = False
        self.version = "aiv 0.6.0"

    @staticmethod
    def _option(command: list[str], name: str) -> str:
        return command[command.index(name) + 1] if name in command else ""

    def _materialize(self, command: list[str]) -> None:
        agent = command[2]
        config_dir = Path(self._option(command, "--config-dir"))
        managed = config_dir / "aivision" / agent
        version_dir = managed / "versions" / "0.2.1-deadbeef" / ("observ-pi" if agent == "pi" else "observ-dsh")
        version_dir.mkdir(parents=True, exist_ok=True)
        (version_dir / "package.json").write_text("{}", encoding="utf-8")
        (managed / "installation.json").write_text(
            json.dumps({"agent": agent, "version": "0.2.1", "installed_path": str(version_dir)}),
            encoding="utf-8",
        )
        ingest = {
            "base_url": "https://vision.example",
            "agent_uuid": "11111111-2222-3333-4444-555555555555",
            "space_id": "space-1",
            "endpoint": "https://vision.example/otlp",
            "collection_mode": self._option(command, "--collection-mode") or "full",
        }
        (managed / "ingest.json").write_text(json.dumps(ingest), encoding="utf-8")
        telemetry = {
            "enableTelemetry": True,
            "collectionMode": ingest["collection_mode"],
            "ingestConfig": str(managed / "ingest.json"),
        }
        if agent == "pi":
            (config_dir / "observ-pi.json").write_text(json.dumps(telemetry), encoding="utf-8")
            settings_path = config_dir / "settings.json"
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                settings = {}
            packages = [item for item in settings.get("packages", []) if isinstance(item, dict)]
            packages.append({"source": str(version_dir)})
            settings["packages"] = packages
            settings_path.write_text(json.dumps(settings), encoding="utf-8")
        else:
            (managed / "observ-dsh.json").write_text(json.dumps(telemetry), encoding="utf-8")
            profiles = (self._option(command, "--profiles") or "web").split(",")
            block = (
                "# AIVISION-OBSERV-DSH-BEGIN (managed)\n"
                "- id: session-telemetry-otel\n  disabled: true\n"
                "- insert:\n    - id: observ-dsh\n      name: 'observ-dsh'\n"
                f"      config:\n        configFile: {json.dumps(str(managed / 'observ-dsh.json'))}\n"
                "# AIVISION-OBSERV-DSH-END\n"
            )
            for profile in profiles:
                patch = config_dir / "profiles" / profile / "cordis.patch.yml"
                patch.parent.mkdir(parents=True, exist_ok=True)
                existing = patch.read_text(encoding="utf-8") if patch.exists() else ""
                patch.write_text(existing + block, encoding="utf-8")

    def run_once(
        self,
        *,
        command: list[str],
        env: dict[str, str],
        cwd: Path,
        identity: LinuxIdentity,
        timeout_seconds: float,
        stdin_text: str | None = None,
    ) -> tuple[int, str]:
        self.calls.append(
            {
                "command": list(command),
                "env": dict(env),
                "cwd": str(cwd),
                "timeout": timeout_seconds,
                "stdin": stdin_text,
            }
        )
        args = list(command[1:])
        if args[:1] == ["--version"]:
            return 0, self.version + "\n"
        if args[:2] == ["auth", "login"]:
            return (1, "bad credentials") if self.fail_login else (0, "Logged in")
        if args[:2] == ["space", "use"]:
            return 0, "Current space: space-1"
        if args[:1] == ["connect"]:
            if self.fail_connect:
                return 2, "connect failed"
            self._materialize(list(command))
            return 0, "Connected"
        if args[:1] == ["plugin"]:
            return 0, "removed"
        return 0, "ok"


def _commands(launcher: FakeLauncher, verb: str) -> list[list[str]]:
    return [
        call["command"]
        for call in launcher.calls
        if len(call["command"]) > 1 and call["command"][1] == verb
    ]


def test_sync_connects_once_then_skips_and_reconnects_on_change(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "pi-config"
    config_dir.mkdir()
    launcher = FakeLauncher()
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    connector._which = lambda name, path=None: "/usr/bin/aiv"

    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir, label="user1",
    ) is True

    # 登录密码只经 stdin 传递，不入命令行或环境。
    login = _commands(launcher, "auth")[0]
    login_call = next(c for c in launcher.calls if c["command"][1:3] == ["auth", "login"])
    assert login_call["stdin"] == "s3cret pass\n"
    assert "s3cret pass" not in " ".join(login)
    assert "s3cret pass" not in json.dumps(login_call["env"])
    assert login[login.index("--profile") + 1] == ai_vision.ACCOUNT_PROFILE
    assert _commands(launcher, "space")[0][1:3] == ["space", "use"]
    connect = _commands(launcher, "connect")[0]
    assert connect[2] == "pi"
    assert connect[connect.index("--config-dir") + 1] == str(config_dir)
    assert connect[connect.index("--collection-mode") + 1] == "full"
    assert "--profiles" not in connect

    marker_path = ai_vision._marker_path(config_dir, "pi", "web")
    assert marker_path.is_file()
    assert marker_path.stat().st_mode & 0o777 == 0o600
    marker_text = marker_path.read_text(encoding="utf-8")
    assert "s3cret pass" not in marker_text
    marker = json.loads(marker_text)
    assert marker["agent_uuid"] == "11111111-2222-3333-4444-555555555555"
    assert marker["space_id"] == "space-1"

    # 第二次启动：配置未变化且本地登记完整 → 只做版本检查，不重复登录/安装。
    launcher.calls.clear()
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir, label="user1",
    ) is True
    assert [c["command"][1:] for c in launcher.calls] == [["--version"]]

    # 采集模式变化 → 指纹变化，按需重接。
    launcher.calls.clear()
    assert connector.sync(
        _settings(collection_mode="privacy"), agent="pi", block_key="web",
        identity=_identity(home), config_dir=config_dir,
    ) is True
    connect = _commands(launcher, "connect")[0]
    assert connect[connect.index("--collection-mode") + 1] == "privacy"

    # 改密也要重接（密码摘要参与指纹）。
    launcher.calls.clear()
    assert connector.sync(
        _settings(collection_mode="privacy", password="new secret"), agent="pi",
        block_key="web", identity=_identity(home), config_dir=config_dir,
    ) is True
    assert _commands(launcher, "connect")

    # 本地登记被破坏（Pi 包条目丢失）→ 自动修复重接。
    settings_path = config_dir / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["packages"] = []
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    launcher.calls.clear()
    assert connector.sync(
        _settings(collection_mode="privacy", password="new secret"), agent="pi",
        block_key="web", identity=_identity(home), config_dir=config_dir,
    ) is True
    assert _commands(launcher, "connect")


def test_sync_failure_is_non_blocking_and_retries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "pi-config"
    config_dir.mkdir()
    launcher = FakeLauncher()
    launcher.fail_connect = True
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    connector._which = lambda name, path=None: "/usr/bin/aiv"

    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is False
    assert not ai_vision._marker_path(config_dir, "pi", "web").exists()

    # 失败不写成功标记，下次启动重试成功。
    launcher.fail_connect = False
    launcher.calls.clear()
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is True
    assert ai_vision._marker_path(config_dir, "pi", "web").is_file()

    # 未安装 aiv：告警跳过，不抛异常、不执行任何命令。
    missing = tmp_path / "missing-config"
    missing.mkdir()
    connector._which = lambda name, path=None: None
    launcher.calls.clear()
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=missing,
    ) is False
    assert launcher.calls == []


def test_dsh_profiles_and_disable_cleanup_preserve_user_patch(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "dsh-home"
    patch = config_dir / "profiles" / "web" / "cordis.patch.yml"
    patch.parent.mkdir(parents=True)
    patch.write_text(
        "# user header\n- id: user-plugin\n  config:\n    keep: true\n",
        encoding="utf-8",
    )
    launcher = FakeLauncher()
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    connector._which = lambda name, path=None: "/usr/bin/aiv"

    assert connector.sync(
        _settings(), agent="dsh", block_key="web", identity=_identity(home),
        config_dir=config_dir, profiles=("web",), binary_hint="dsh",
    ) is True
    connect = _commands(launcher, "connect")[0]
    assert connect[2] == "dsh"
    assert connect[connect.index("--profiles") + 1] == "web"
    marker = ai_vision._marker_path(config_dir, "dsh", "web")
    assert marker.is_file()
    assert "observ-dsh" in patch.read_text(encoding="utf-8")

    launcher.calls.clear()
    # 停用：只清理托管块与托管的 observ-dsh 插件登记，保留用户补丁。
    assert connector.sync(
        _settings(enabled=False), agent="dsh", block_key="web", identity=_identity(home),
        config_dir=config_dir, profiles=("web",), binary_hint="dsh",
    ) is False
    assert not marker.exists()
    updated = patch.read_text(encoding="utf-8")
    assert "user-plugin" in updated and "keep: true" in updated
    assert ai_vision.DSH_OBSERV_MARK_BEGIN not in updated
    assert "observ-dsh" not in updated
    remove_calls = [c["command"] for c in launcher.calls if "remove" in c["command"]]
    assert remove_calls and remove_calls[0][1:] == [
        "plugin", "--profile", "web", "remove", "observ-dsh"
    ]
    assert not (config_dir / "aivision" / "dsh").exists()


def test_pi_disable_cleanup_removes_only_managed_package(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "pi-config"
    config_dir.mkdir()
    launcher = FakeLauncher()
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    connector._which = lambda name, path=None: "/usr/bin/aiv"

    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is True
    settings_path = config_dir / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["packages"].append({"source": "/opt/user/own-pi-package"})
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    marker = ai_vision._marker_path(config_dir, "pi", "web")
    assert connector.sync(
        _settings(enabled=False), agent="pi", block_key="web",
        identity=_identity(home), config_dir=config_dir,
    ) is False
    assert not marker.exists()
    assert not (config_dir / "observ-pi.json").exists()
    assert not (config_dir / "aivision" / "pi").exists()
    remaining = json.loads(settings_path.read_text(encoding="utf-8"))["packages"]
    assert remaining == [{"source": "/opt/user/own-pi-package"}]


# -- 配置服务与接口 --


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    svc = AgentBridgeService.create(wm_paths, {"root"})
    svc.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    svc.access.create_user(actor="root", user_id="user1")
    svc.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    return svc


def _save_base(service, **overrides: Any) -> dict[str, Any]:
    payload = {
        "web_command": "dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        "idle_timeout_minutes": 120,
        "base_url": "http://model.internal/v1",
        "available_models": ["m1"],
    }
    payload.update(overrides)
    return service.dsh_configs.save_runtime_config("root", **payload)


def test_runtime_config_ai_vision_validation_and_masking(service) -> None:
    initial = service.dsh_configs.get_runtime_config("root")
    assert initial["ai_vision_enabled"] is False
    assert initial["ai_vision_url"] == ""
    assert initial["ai_vision_password_set"] is False
    assert initial["ai_vision_collection_mode"] == "full"
    assert "ai_vision_password" not in initial

    with pytest.raises(ValidationError, match="必须填写 URL、登录邮箱和登录密码"):
        _save_base(service, ai_vision_enabled=True, ai_vision_url="https://vision.example")
    with pytest.raises(ValidationError, match="AI Vision"):
        _save_base(
            service, ai_vision_enabled=True, ai_vision_url="https://user:pw@vision.example",
            ai_vision_email="ops@example.com", ai_vision_password="pw",
        )
    with pytest.raises(ValidationError, match="采集模式"):
        _save_base(
            service, ai_vision_enabled=True, ai_vision_url="https://vision.example",
            ai_vision_email="ops@example.com", ai_vision_password="pw",
            ai_vision_collection_mode="everything",
        )
    with pytest.raises(ValidationError, match="不能包含换行"):
        _save_base(
            service, ai_vision_enabled=True, ai_vision_url="https://vision.example",
            ai_vision_email="ops@example.com", ai_vision_password="pw\nother",
        )

    saved = _save_base(
        service,
        ai_vision_enabled=True,
        ai_vision_url="https://vision.example/",
        ai_vision_email="ops@example.com",
        ai_vision_password="pw-secret",
        ai_vision_space_id="space-1",
        ai_vision_collection_mode="privacy",
    )
    assert saved["ai_vision_enabled"] is True
    assert saved["ai_vision_url"] == "https://vision.example"
    assert saved["ai_vision_email"] == "ops@example.com"
    assert saved["ai_vision_password_set"] is True
    assert saved["ai_vision_space_id"] == "space-1"
    assert saved["ai_vision_collection_mode"] == "privacy"
    assert "pw-secret" not in json.dumps(saved)
    assert "ai_vision_password" not in saved
    internal = service.dsh_configs.ai_vision_config_for_runtime()
    assert internal["password"] == "pw-secret"

    # 旧客户端省略 AI Vision 字段时保留已保存值（含密码）。
    preserved = _save_base(
        service,
        web_command=saved["web_command"],
        base_url=saved["base_url"],
        available_models=["m1"],
        expected_edit_token=saved["edit_token"],
    )
    assert preserved["ai_vision_enabled"] is True
    assert preserved["ai_vision_password_set"] is True
    assert service.dsh_configs.ai_vision_config_for_runtime()["password"] == "pw-secret"

    # 编辑令牌包含密码原值：他处改密后旧令牌必须冲突。
    stale_token = preserved["edit_token"]
    changed = _save_base(
        service,
        ai_vision_enabled=True,
        ai_vision_url="https://vision.example",
        ai_vision_email="ops@example.com",
        ai_vision_password="new-pw",
    )
    assert service.dsh_configs.ai_vision_config_for_runtime()["password"] == "new-pw"
    with pytest.raises(Exception) as conflict:
        _save_base(
            service,
            ai_vision_enabled=True,
            ai_vision_url="https://vision.example",
            ai_vision_email="ops@example.com",
            expected_edit_token=stale_token,
        )
    assert "更新" in str(conflict.value) or "409" in str(conflict.value)

    # 启用状态下清除密码被拒绝；先停用再清除。
    with pytest.raises(ValidationError, match="必须填写 URL、登录邮箱和登录密码"):
        _save_base(service, clear_ai_vision_password=True)
    disabled = _save_base(
        service,
        ai_vision_enabled=False,
        ai_vision_url="",
        clear_ai_vision_password=True,
        expected_edit_token=changed["edit_token"],
    )
    assert disabled["ai_vision_enabled"] is False
    assert disabled["ai_vision_url"] == ""
    assert disabled["ai_vision_password_set"] is False


def test_runtime_config_api_roundtrip_masks_password(service) -> None:
    from fastapi.testclient import TestClient
    from agent_bridge.api.app import create_app

    client = TestClient(create_app(service.paths, {"root"}))
    headers = {"X-Agent-Bridge-User": "root"}
    path = "/api/v1/agent-workspace/runtime-config"
    current = client.get(path, headers=headers).json()

    saved = client.put(
        path,
        headers=headers,
        json={
            "web_command": current["web_command"],
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "ai_vision_enabled": True,
            "ai_vision_url": "https://vision.example",
            "ai_vision_email": "ops@example.com",
            "ai_vision_password": "api-secret",
            "ai_vision_space_id": "space-9",
            "ai_vision_collection_mode": "full",
            "expected_edit_token": current["edit_token"],
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["ai_vision_password_set"] is True
    assert "api-secret" not in json.dumps(body)
    assert body["ai_vision_space_id"] == "space-9"
    reread = client.get("/api/v1/dsh/runtime-config", headers=headers).json()
    assert reread["ai_vision_url"] == "https://vision.example"
    assert reread["ai_vision_password_set"] is True
    assert "api-secret" not in json.dumps(reread)


# -- 四类启动入口与 ACP 的钩子 --


class _PlanLauncher:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_once(self, *, command, env, cwd, identity, timeout_seconds, stdin_text=None):
        self.calls.append({"command": list(command), "stdin": stdin_text})
        return 0, "ok"


def test_workspace_and_terminal_launch_plans_request_ai_vision(
    service, tmp_path, monkeypatch
) -> None:
    from agent_bridge.dsh import injection, plugins
    from agent_bridge.agent_workspace.terminal_adapter import (
        DshTerminalAdapter,
        PiTerminalAdapter,
        TUI_PLUGIN_LIST,
    )

    recorded: list[dict[str, Any]] = []

    def fake_ensure(settings, *, agent, block_key, identity, config_dir, profiles, launcher, binary_hint, label):
        recorded.append(
            {
                "settings": settings,
                "agent": agent,
                "block_key": block_key,
                "config_dir": Path(config_dir),
                "profiles": tuple(profiles),
                "label": label,
            }
        )
        return True

    monkeypatch.setattr(ai_vision, "ensure_ai_vision", fake_ensure)
    _save_base(
        service,
        ai_vision_enabled=True,
        ai_vision_url="https://vision.example",
        ai_vision_email="ops@example.com",
        ai_vision_password="pw",
    )
    service.dsh_configs.save_group_config("root", group_key="groupa", linux_user="groupa")
    home = tmp_path / "linux-home"
    home.mkdir()
    identity = _identity(home)

    # Pi Web
    pi_web = service.pi.adapter
    monkeypatch.setattr(pi_web, "_launcher", _PlanLauncher())
    pi_web.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49123, workspace=None, model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path / "pi.log",
    )
    # Pi 终端（复用 Pi adapter 的 prepare，但标记/tui 配置目录隔离）
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/usr/bin/pi")
    pi_tui = PiTerminalAdapter(
        configs=service.dsh_configs, launcher=_PlanLauncher(), mcp_url="http://127.0.0.1:8080/mcp"
    )
    pi_tui.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49124, workspace=None, model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path / "pi-tui.log",
    )

    # DSH Web / 终端：关闭第三方插件安装与真实 dsh --dump-config 调用。
    monkeypatch.setattr(plugins, "read_plugin_list", lambda: [])
    monkeypatch.setattr(injection, "read_profile_entries", lambda **kwargs: [])
    empty_tui = tmp_path / "dsh-tui-plugins.txt"
    empty_tui.write_text("", encoding="utf-8")
    monkeypatch.setattr("agent_bridge.agent_workspace.terminal_adapter.TUI_PLUGIN_LIST", empty_tui)
    dsh_web = service.dsh.adapter
    monkeypatch.setattr(dsh_web, "_launcher", _PlanLauncher())
    dsh_web.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49125, workspace=None, model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path / "dsh.log",
    )
    dsh_tui = DshTerminalAdapter(
        configs=service.dsh_configs, launcher=_PlanLauncher(), mcp_url="http://127.0.0.1:8080/mcp"
    )
    dsh_tui.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49126, workspace=None, model_binding=service.dsh_configs.model_binding_for("groupa"),
        log_path=tmp_path / "dsh-tui.log",
    )

    assert [entry["agent"] for entry in recorded] == ["pi", "pi", "dsh", "dsh"]
    assert [entry["block_key"] for entry in recorded] == ["web", "tui", "web", "tui"]
    assert [entry["profiles"] for entry in recorded] == [(), (), ("web",), ("tui",)]
    assert recorded[0]["config_dir"] == home / ".config" / "agent-bridge" / "pi" / "user1"
    assert recorded[1]["config_dir"] == home / ".config" / "agent-bridge" / "pi-terminal" / "user1"
    assert recorded[2]["config_dir"] == home / ".config" / "dsh" / "user1"
    assert recorded[3]["config_dir"] == home / ".config" / "agent-bridge" / "dsh-terminal" / "user1"
    assert all(entry["settings"]["password"] == "pw" for entry in recorded)


def test_acp_resolver_requests_ai_vision_for_acp_profile(service, tmp_path, monkeypatch) -> None:
    from agent_bridge.dsh import injection
    from agent_bridge.dsh.agent_runtime import DshAgentRuntimeResolver

    recorded: list[dict[str, Any]] = []

    def fake_ensure(settings, *, agent, block_key, identity, config_dir, profiles, launcher, binary_hint, label):
        recorded.append(
            {
                "agent": agent,
                "block_key": block_key,
                "config_dir": Path(config_dir),
                "profiles": tuple(profiles),
                "label": label,
            }
        )
        return True

    monkeypatch.setattr(ai_vision, "ensure_ai_vision", fake_ensure)
    _save_base(
        service,
        ai_vision_enabled=True,
        ai_vision_url="https://vision.example",
        ai_vision_email="ops@example.com",
        ai_vision_password="pw",
    )
    service.dsh_configs.save_group_config("root", group_key="groupa", linux_user="groupa")
    home = tmp_path / "acp-home"
    home.mkdir()
    # 测试当前进程不是 root，统一用当前 uid 作为目标身份。
    identity = _identity(home)
    resolver = DshAgentRuntimeResolver(
        configs=service.dsh_configs,
        access=service.access,
        passwd_lookup=lambda name: types.SimpleNamespace(
            pw_uid=identity.uid, pw_gid=identity.gid, pw_dir=str(identity.home)
        ),
        config_reader=lambda **kwargs: [],
        launcher=_PlanLauncher(),
    )
    monkeypatch.setattr(
        injection, "resolve_model_overlay",
        lambda **kwargs: [{"id": "llm-pi-ai", "config": {}}],
    )
    binding = resolver.resolve_execution("user1", "groupa")
    assert binding.dsh_home == home / ".config" / "dsh" / "user1"
    assert len(recorded) == 1
    assert recorded[0]["agent"] == "dsh"
    assert recorded[0]["block_key"] == "acp"
    assert recorded[0]["profiles"] == ("acp",)
    assert recorded[0]["config_dir"] == binding.dsh_home
    assert recorded[0]["label"] == "user1"


def test_run_once_passes_secret_via_stdin(tmp_path: Path) -> None:
    """密码经 stdin 传递，不出现在命令参数与环境变量中。"""
    identity = _identity(tmp_path)
    code, output = PopenDshLauncher().run_once(
        command=[sys.executable, "-c", "import sys; print(sys.stdin.readline().strip())"],
        env={"PATH": os.defpath, "HOME": str(tmp_path), "SECRET_MARKER": "not-in-argv"},
        cwd=tmp_path,
        identity=identity,
        timeout_seconds=10,
        stdin_text="pw-from-stdin\n",
    )
    assert code == 0
    assert output.strip() == "pw-from-stdin"
    assert "pw-from-stdin" not in " ".join(
        [sys.executable, "-c", "import sys; print(sys.stdin.readline().strip())"]
    )


# -- aiv 二进制缺失时必须跳过且不阻塞启动 --


class _ForbiddenLauncher:
    """aiv 缺失时不应触发任何一次性命令。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run_once(self, *, command, env, cwd, identity, timeout_seconds, stdin_text=None):
        self.calls.append(list(command))
        raise AssertionError(f"aiv 缺失时不应执行命令：{command!r}")


def test_missing_aiv_binary_skips_all_launch_entries(
    service, tmp_path, monkeypatch, caplog
) -> None:
    import logging

    from agent_bridge.dsh import injection, plugins
    from agent_bridge.dsh.agent_runtime import DshAgentRuntimeResolver
    from agent_bridge.agent_workspace.terminal_adapter import DshTerminalAdapter, PiTerminalAdapter
    from agent_bridge.agent_workspace.adapters.dsh import DshWorkspaceAdapter
    from agent_bridge.agent_workspace.adapters.pi import PiWorkspaceAdapter

    _save_base(
        service,
        ai_vision_enabled=True,
        ai_vision_url="https://vision.example",
        ai_vision_email="ops@example.com",
        ai_vision_password="pw",
    )
    service.dsh_configs.save_group_config("root", group_key="groupa", linux_user="groupa")
    home = tmp_path / "linux-home"
    home.mkdir()
    identity = _identity(home)
    launcher = _ForbiddenLauncher()

    # 模拟运行用户环境：PATH 里只有 pi，没有任何 aiv；显式覆盖路径也不存在。
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_pi = bin_dir / "pi"
    fake_pi.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_pi.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("AGENT_BRIDGE_AIVISION_BIN", str(tmp_path / "missing-aiv"))
    monkeypatch.setattr(plugins, "read_plugin_list", lambda: [])
    monkeypatch.setattr(injection, "resolve_model_overlay", lambda **kwargs: [{"id": "llm-pi-ai", "config": {}}])
    empty_tui = tmp_path / "dsh-tui-plugins.txt"
    empty_tui.write_text("", encoding="utf-8")
    monkeypatch.setattr("agent_bridge.agent_workspace.terminal_adapter.TUI_PLUGIN_LIST", empty_tui)

    binding = service.dsh_configs.model_binding_for("groupa")
    caplog.set_level(logging.WARNING, logger="agent_bridge.agent_workspace.ai_vision")

    # Pi Web
    pi_web = PiWorkspaceAdapter(configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp")
    pi_web_plan = pi_web.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49131, workspace=None, model_binding=binding, log_path=tmp_path / "pi.log",
    )
    # Pi 终端
    pi_tui = PiTerminalAdapter(configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp")
    pi_tui_plan = pi_tui.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49132, workspace=None, model_binding=binding, log_path=tmp_path / "pi-tui.log",
    )
    # DSH Web
    dsh_web = DshWorkspaceAdapter(configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp")
    dsh_web_plan = dsh_web.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49133, workspace=None, model_binding=binding, log_path=tmp_path / "dsh.log",
    )
    # DSH 终端
    dsh_tui = DshTerminalAdapter(configs=service.dsh_configs, launcher=launcher, mcp_url="http://127.0.0.1:8080/mcp")
    dsh_tui_plan = dsh_tui.build_launch_plan(
        identity=identity, runtime_owner="user1", scope="personal", runtime_key="user1",
        port=49134, workspace=None, model_binding=binding, log_path=tmp_path / "dsh-tui.log",
    )
    # DSH ACP
    resolver = DshAgentRuntimeResolver(
        configs=service.dsh_configs,
        access=service.access,
        passwd_lookup=lambda name: types.SimpleNamespace(
            pw_uid=identity.uid, pw_gid=identity.gid, pw_dir=str(identity.home)
        ),
        config_reader=lambda **kwargs: [],
        launcher=launcher,
    )
    acp_binding = resolver.resolve_execution("user1", "groupa")

    assert pi_web_plan.command and pi_tui_plan.command and dsh_web_plan.command and dsh_tui_plan.command
    assert acp_binding.command == "dsh"
    # 五个入口都只记录“未找到 aiv”的告警并跳过，未执行任何命令、未留下接入标记。
    assert launcher.calls == []
    warnings = [record.getMessage() for record in caplog.records]
    missing_logs = [message for message in warnings if "未找到可执行的 aiv CLI" in message]
    assert len(missing_logs) == 5
    assert all("不阻塞启动" in message and "AGENT_BRIDGE_AIVISION_BIN" in message for message in missing_logs)
    assert not any("接入准备异常" in message for message in warnings)
    assert list(home.rglob(".agent-bridge-ai-vision-*.json")) == []


def test_aiv_binary_resolution_checks_override_and_path(tmp_path, monkeypatch, caplog) -> None:
    import logging

    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "pi-config"
    config_dir.mkdir()
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    launcher = FakeLauncher()
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    # 重置注入的 which，使用真实 shutil.which + 当前 PATH。
    connector._which = None
    caplog.set_level(logging.WARNING, logger="agent_bridge.agent_workspace.ai_vision")

    # 显式指向不存在路径且 PATH 无 aiv → 跳过。
    monkeypatch.setenv("AGENT_BRIDGE_AIVISION_BIN", str(tmp_path / "does-not-exist"))
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is False
    assert launcher.calls == []
    assert any("未找到可执行的 aiv CLI" in record.getMessage() for record in caplog.records)

    # 显式路径存在但不可执行且 PATH 无 aiv → 跳过。
    not_exec = tmp_path / "aiv-not-exec"
    not_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    not_exec.chmod(0o644)
    monkeypatch.setenv("AGENT_BRIDGE_AIVISION_BIN", str(not_exec))
    caplog.clear()
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is False
    assert launcher.calls == []
    assert any("未找到可执行的 aiv CLI" in record.getMessage() for record in caplog.records)

    # 显式覆盖无效但 PATH 中存在可执行 aiv → 回退到 PATH 正常接入。
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_aiv = bin_dir / "aiv"
    fake_aiv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_aiv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    assert connector.sync(
        _settings(), agent="pi", block_key="web", identity=_identity(home),
        config_dir=config_dir,
    ) is True
    assert _commands(launcher, "connect")


def test_disable_cleanup_works_without_aiv_binary(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    monkeypatch.setenv("AGENT_BRIDGE_AIVISION_BIN", str(tmp_path / "missing-aiv"))
    identity = _identity(home)
    launcher = FakeLauncher()
    connector = ai_vision.AiVisionConnector(launcher=launcher)
    connector._which = None

    # Pi：存在旧标记与托管包条目时，aiv 缺失也能清理托管登记、保留用户条目。
    pi_dir = tmp_path / "pi-config"
    pi_dir.mkdir()
    managed_pkg = pi_dir / "aivision" / "pi" / "versions" / "0.2.1" / "observ-pi"
    managed_pkg.mkdir(parents=True)
    (pi_dir / "aivision" / "pi" / "ingest.json").write_text("{}", encoding="utf-8")
    (pi_dir / "observ-pi.json").write_text(
        json.dumps({"enableTelemetry": True, "ingestConfig": str(pi_dir / "aivision" / "pi" / "ingest.json")}),
        encoding="utf-8",
    )
    (pi_dir / "settings.json").write_text(
        json.dumps({"packages": [{"source": str(managed_pkg)}, {"source": "/opt/user/own"}]}),
        encoding="utf-8",
    )
    pi_marker = ai_vision._marker_path(pi_dir, "pi", "web")
    pi_marker.write_text(json.dumps({"fingerprint": "old"}), encoding="utf-8")

    assert connector.sync(
        _settings(enabled=False), agent="pi", block_key="web",
        identity=identity, config_dir=pi_dir,
    ) is False
    assert not pi_marker.exists()
    assert not (pi_dir / "observ-pi.json").exists()
    assert not (pi_dir / "aivision" / "pi").exists()
    assert json.loads((pi_dir / "settings.json").read_text(encoding="utf-8"))["packages"] == [
        {"source": "/opt/user/own"}
    ]

    # DSH：移除托管 cordis 块与标记；dsh 二进制与 aiv 均缺失时也不抛异常。
    dsh_dir = tmp_path / "dsh-home"
    patch = dsh_dir / "profiles" / "web" / "cordis.patch.yml"
    patch.parent.mkdir(parents=True)
    patch.write_text(
        "# user header\n- id: user-plugin\n  config:\n    keep: true\n"
        f"{ai_vision.DSH_OBSERV_MARK_BEGIN} (managed)\n"
        "- insert:\n    - id: observ-dsh\n"
        f"{ai_vision.DSH_OBSERV_MARK_END}\n",
        encoding="utf-8",
    )
    managed_dsh = dsh_dir / "aivision" / "dsh"
    managed_dsh.mkdir(parents=True)
    (managed_dsh / "observ-dsh.json").write_text("{}", encoding="utf-8")
    dsh_marker = ai_vision._marker_path(dsh_dir, "dsh", "web")
    dsh_marker.write_text(json.dumps({"fingerprint": "old"}), encoding="utf-8")

    assert connector.sync(
        _settings(enabled=False), agent="dsh", block_key="web", profiles=("web",),
        identity=identity, config_dir=dsh_dir,
    ) is False
    assert not dsh_marker.exists()
    assert not managed_dsh.exists()
    updated = patch.read_text(encoding="utf-8")
    assert "user-plugin" in updated and "keep: true" in updated
    assert ai_vision.DSH_OBSERV_MARK_BEGIN not in updated
    assert "observ-dsh" not in updated
