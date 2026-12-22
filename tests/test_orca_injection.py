"""Orca 能力平面注入（Orca 设置库 + pi/dsh/opencode 启动配置）单元测试。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from agent_bridge.agent_workspace import orca_injection
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.core.domain import ValidationError

MCP_URL = "http://127.0.0.1:8321/mcp"
TOKEN = "capability-token-secret-123"


def _identity(home: Path) -> LinuxIdentity:
    return LinuxIdentity("groupa", os.getuid(), os.getgid(), home)


def _db_path(config_dir: Path) -> Path:
    return config_dir / "profiles" / "local-default" / "profile-state.db"


def _write_settings_db(config_dir: Path, settings: dict, *, revision: int) -> None:
    """按 Orca 文档格式写入/替换 settings 文档（用于构造存量用户设置）。"""
    db_path = _db_path(config_dir)
    payload = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if not db_path.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # 先用模块创建合法空库，再改写 settings 文档。
        orca_injection.apply_orca_capability_injection(
            config_dir=config_dir,
            identity=_identity(config_dir.parent),
            profile_key="seed",
            mcp_url=MCP_URL,
            capability_token="seed-token",
        )
        orca_injection.restore_orca_capability_injection(config_dir)
        revision = max(revision, 2)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO profile_state_documents
              (domain, payload, domain_version, revision, updated_at, content_hash)
            VALUES ('settings', ?, 1, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
              payload = excluded.payload,
              domain_version = excluded.domain_version,
              revision = excluded.revision,
              updated_at = excluded.updated_at,
              content_hash = excluded.content_hash
            """,
            (payload, revision, 1_700_000_000_000, digest),
        )
        conn.execute(
            """
            INSERT INTO profile_state_meta (key, value) VALUES ('revision', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(revision),),
        )
        conn.commit()


def _read_settings_db(config_dir: Path) -> tuple[dict, int]:
    db_path = _db_path(config_dir)
    with sqlite3.connect(db_path) as conn:
        revision_row = conn.execute(
            "SELECT value FROM profile_state_meta WHERE key = 'revision'"
        ).fetchone()
        row = conn.execute(
            "SELECT payload, revision, content_hash, domain_version "
            "FROM profile_state_documents WHERE domain = 'settings'"
        ).fetchone()
    assert row is not None
    payload, doc_revision, digest, domain_version = row
    assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == digest
    assert domain_version == 1
    assert int(doc_revision) == int(revision_row[0])
    return json.loads(payload), int(revision_row[0])


def _seed_user_settings(config_dir: Path, home: Path) -> dict:
    custom_pi = home / "custom-pi"
    custom_pi.mkdir(parents=True)
    (custom_pi / "mcp.json").write_text(
        json.dumps({"mcpServers": {"user-server": {"command": "user-mcp"}}}),
        encoding="utf-8",
    )
    (custom_pi / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
    custom_opencode = home / "custom-opencode.json"
    custom_opencode.write_text(
        json.dumps(
            {
                "provider": {"mine": {"npm": "x"}},
                "mcp": {"user-opencode": {"type": "remote", "url": "http://127.0.0.1:9/mcp"}},
            }
        ),
        encoding="utf-8",
    )
    settings = {
        "telemetry": {"disabled": True},
        "other": 42,
        "agentDefaultEnv": {
            "claude": {"ANTHROPIC_MODEL": "claude-x"},
            "codex": {"FOO": "bar"},
            "pi": {"FOO": "bar", "PI_CODING_AGENT_DIR": str(custom_pi)},
            "opencode": {"OPENCODE_CONFIG": str(custom_opencode), "OTHER": "1"},
        },
        "agentCmdOverrides": {"claude": "claude --trust", "dsh": "dsh-tui --resume-mode ."},
    }
    _write_settings_db(config_dir, settings, revision=5)
    return settings


def test_fresh_profile_creates_valid_orca_database_and_can_restore(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    identity = _identity(home)

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    db_path = _db_path(config_dir)
    assert db_path.exists()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert (Path(str(db_path) + ".authority")).read_text(encoding="utf-8") == "sqlite\n"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        meta = dict(conn.execute("SELECT key, value FROM profile_state_meta").fetchall())
        assert meta["profile_id"] == "local-default"
        assert meta["revision"] == "1"
        runs_meta = conn.execute(
            "SELECT domain, presence, domain_version, revision FROM "
            "profile_state_automation_runs_meta"
        ).fetchone()
        assert runs_meta == ("automationRuns", "document", 1, 0)
    settings, revision = _read_settings_db(config_dir)
    assert revision == 1
    assert settings["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"] == result["pi_config_dir"]
    assert settings["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] == result["opencode_config"]
    assert "--patch" in settings["agentCmdOverrides"]["dsh"]
    assert TOKEN not in json.dumps(settings)
    # 用户真实 Pi 配置目录被创建并保留会话/扩展目录
    source_pi = home / ".pi" / "agent"
    assert (source_pi / "sessions").is_dir()
    assert (source_pi / "extensions").is_dir()
    assert (Path(result["pi_config_dir"]) / "sessions").is_symlink()

    orca_injection.restore_orca_capability_injection(config_dir)
    restored, revision = _read_settings_db(config_dir)
    assert revision == 2
    assert restored == {}
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_apply_injects_three_harnesses_and_restores_user_settings(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = _seed_user_settings(config_dir, home)
    identity = _identity(home)

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    settings, revision = _read_settings_db(config_dir)
    assert revision == 6
    # 无关设置与其它 harness 原样保留
    assert settings["telemetry"] == original["telemetry"]
    assert settings["other"] == 42
    assert settings["agentDefaultEnv"]["claude"] == {"ANTHROPIC_MODEL": "claude-x"}
    assert settings["agentDefaultEnv"]["codex"] == {"FOO": "bar"}
    assert settings["agentDefaultEnv"]["pi"]["FOO"] == "bar"
    assert settings["agentDefaultEnv"]["opencode"]["OTHER"] == "1"
    assert settings["agentCmdOverrides"]["claude"] == "claude --trust"
    # 注入值
    pi_dir = Path(result["pi_config_dir"])
    assert settings["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"] == str(pi_dir)
    assert settings["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] == result["opencode_config"]
    dsh_command = settings["agentCmdOverrides"]["dsh"]
    assert dsh_command.startswith("dsh-tui --patch ")
    assert "--resume-mode" in dsh_command and dsh_command.endswith(" .")
    # Pi：合并用户 mcp 与配置镜像，token 用环境变量引用
    pi_mcp = json.loads((pi_dir / "mcp.json").read_text(encoding="utf-8"))
    assert set(pi_mcp["mcpServers"]) == {"user-server", "agent-bridge"}
    server = pi_mcp["mcpServers"]["agent-bridge"]
    assert server["url"] == MCP_URL
    assert server["headers"] == {
        "X-Agent-Bridge-MetaMCP-Profile": "safe",
        "X-Agent-Bridge-DSH-Capability": "${AGENT_BRIDGE_ORCA_CAPABILITY}",
    }
    assert (pi_dir / "settings.json").is_symlink()
    assert (pi_dir / "mcp.json").is_file() and not (pi_dir / "mcp.json").is_symlink()
    assert TOKEN not in (pi_dir / "mcp.json").read_text(encoding="utf-8")
    # OpenCode：保留用户 provider/mcp，agent-bridge 用 {env:...} 引用 token
    opencode_payload = json.loads(
        Path(result["opencode_config"]).read_text(encoding="utf-8")
    )
    assert opencode_payload["provider"] == {"mine": {"npm": "x"}}
    assert "user-opencode" in opencode_payload["mcp"]
    oc_server = opencode_payload["mcp"]["agent-bridge"]
    assert oc_server == {
        "type": "remote",
        "url": MCP_URL,
        "headers": {
            "X-Agent-Bridge-MetaMCP-Profile": "safe",
            "X-Agent-Bridge-DSH-Capability": "{env:AGENT_BRIDGE_ORCA_CAPABILITY}",
        },
        "enabled": True,
    }
    assert TOKEN not in Path(result["opencode_config"]).read_text(encoding="utf-8")
    # DSH：0600 patch 文件（沿用 DSH 现有直写 token 约定）且 --patch 在宿主参数位置
    patch_path = pi_dir.parent.parent / "dsh" / "agent-bridge-mcp.patch.yml"
    assert patch_path.is_file()
    assert stat.S_IMODE(patch_path.stat().st_mode) == 0o600
    patch_text = patch_path.read_text(encoding="utf-8")
    assert "X-Agent-Bridge-MetaMCP-Profile: safe" in patch_text
    assert f"X-Agent-Bridge-DSH-Capability: {TOKEN}" in patch_text
    assert str(patch_path) in dsh_command
    assert TOKEN not in json.dumps(settings)
    state_text = (config_dir / ".agent-bridge" / "capability" / "state.json").read_text(
        encoding="utf-8"
    )
    assert TOKEN not in state_text

    orca_injection.restore_orca_capability_injection(config_dir)

    restored, revision = _read_settings_db(config_dir)
    assert revision == 7
    assert restored == original
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_profile_switch_reinjects_and_preserves_user_edits(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = _seed_user_settings(config_dir, home)
    identity = _identity(home)

    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token="token-one",
    )
    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="other",
        mcp_url=MCP_URL,
        capability_token="token-two",
    )
    settings, _ = _read_settings_db(config_dir)
    pi_dir = Path(settings["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"])
    pi_mcp = json.loads((pi_dir / "mcp.json").read_text(encoding="utf-8"))
    assert pi_mcp["mcpServers"]["agent-bridge"]["headers"][
        "X-Agent-Bridge-MetaMCP-Profile"
    ] == "other"
    dsh_patch = pi_dir.parent.parent / "dsh" / "agent-bridge-mcp.patch.yml"
    assert "token-two" in dsh_patch.read_text(encoding="utf-8")
    # 运行期间用户自行修改的设置：恢复时跳过该项，不覆盖用户的新值。
    settings, revision = _read_settings_db(config_dir)
    settings["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] = "user-changed-opencode"
    settings["agentDefaultEnv"]["opencode"]["NEW"] = "kept"
    _write_settings_db(config_dir, settings, revision=revision + 1)

    orca_injection.restore_orca_capability_injection(config_dir)

    restored, _ = _read_settings_db(config_dir)
    assert restored["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] == "user-changed-opencode"
    assert restored["agentDefaultEnv"]["opencode"]["NEW"] == "kept"
    assert restored["agentDefaultEnv"]["opencode"]["OTHER"] == original["agentDefaultEnv"]["opencode"]["OTHER"]
    assert restored["agentDefaultEnv"]["pi"] == original["agentDefaultEnv"]["pi"]
    assert restored["agentCmdOverrides"]["dsh"] == original["agentCmdOverrides"]["dsh"]
    assert restored["agentCmdOverrides"]["claude"] == original["agentCmdOverrides"]["claude"]
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_complex_dsh_override_is_preserved_and_dsh_injection_skipped(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    custom = "bash -c 'dsh-tui .'"
    settings = {
        "agentDefaultEnv": {"claude": {"X": "1"}},
        "agentCmdOverrides": {"dsh": custom, "claude": "claude --trust"},
    }
    _write_settings_db(config_dir, settings, revision=3)

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    injected, _ = _read_settings_db(config_dir)
    assert injected["agentCmdOverrides"]["dsh"] == custom
    assert injected["agentCmdOverrides"]["claude"] == "claude --trust"
    assert injected["agentDefaultEnv"]["claude"] == {"X": "1"}
    assert result["dsh_command"] == ""
    assert not (config_dir / ".agent-bridge" / "capability" / "dsh").exists()
    assert Path(result["pi_config_dir"]).is_dir()
    assert Path(result["opencode_config"]).is_file()

    orca_injection.restore_orca_capability_injection(config_dir)
    restored, _ = _read_settings_db(config_dir)
    assert restored == settings


def test_legacy_json_profile_is_updated_and_restored(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    profile_dir = config_dir / "profiles" / "local-default"
    profile_dir.mkdir(parents=True)
    legacy_path = profile_dir / "orca-data.json"
    original = {
        "settings": {
            "agentDefaultEnv": {"claude": {"X": "1"}},
            "agentCmdOverrides": {"claude": "claude --trust"},
        },
        "ui": {"theme": "dark"},
    }
    legacy_path.write_text(json.dumps(original), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()

    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    assert not _db_path(config_dir).exists()
    injected = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert injected["ui"] == {"theme": "dark"}
    assert injected["settings"]["agentDefaultEnv"]["claude"] == {"X": "1"}
    assert injected["settings"]["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"].endswith(
        "/.agent-bridge/capability/pi/agent"
    )
    assert "--patch" in injected["settings"]["agentCmdOverrides"]["dsh"]

    orca_injection.restore_orca_capability_injection(config_dir)
    assert json.loads(legacy_path.read_text(encoding="utf-8")) == original
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_symlinked_managed_path_is_rejected_without_touching_target(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    # 用户预置软链试图把托管目录重定向到外部目录
    (config_dir / ".agent-bridge").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValidationError, match="软链"):
        orca_injection.apply_orca_capability_injection(
            config_dir=config_dir,
            identity=_identity(home),
            profile_key="safe",
            mcp_url=MCP_URL,
            capability_token=TOKEN,
        )

    assert list(outside.iterdir()) == []
