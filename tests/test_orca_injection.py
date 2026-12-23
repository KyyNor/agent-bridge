"""Orca 能力平面注入（Orca 设置库 + pi/dsh/opencode 启动配置）单元测试。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest

from agent_bridge.agent_workspace import orca_harness, orca_injection
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.core.domain import ValidationError

MCP_URL = "http://127.0.0.1:8321/mcp"
TOKEN = "capability-token-secret-123"

PI_SHELL_REL = Path(".agent-bridge") / "pi-agent"
OPENCODE_CAP_REL = Path(".agent-bridge") / "capability" / "opencode"
DSH_SHELL_REL = Path(".agent-bridge") / "dsh-home"


def _identity(home: Path) -> LinuxIdentity:
    return LinuxIdentity("groupa", os.getuid(), os.getgid(), home)


def _db_path(config_dir: Path, profile_id: str = "local-default") -> Path:
    return config_dir / "profiles" / profile_id / "profile-state.db"


def _write_profile_index(config_dir: Path, active_profile_id: str) -> None:
    (config_dir / "orca-profile-index.json").write_text(
        json.dumps({"activeProfileId": active_profile_id}), encoding="utf-8"
    )


def _write_settings_db(
    config_dir: Path,
    settings: dict,
    *,
    revision: int,
    profile_id: str = "local-default",
) -> None:
    """按 Orca 文档格式写入/替换 settings 文档（用于构造存量用户设置）。"""
    config_dir.mkdir(parents=True, exist_ok=True)
    db_path = _db_path(config_dir, profile_id)
    payload = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if not db_path.exists():
        from agent_bridge.agent_workspace.orca_profile_store import (
            _PROFILE_STATE_SCHEMA_SQL,
        )

        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.executescript(_PROFILE_STATE_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO profile_state_meta (key, value) VALUES ('profile_id', ?)",
                (profile_id,),
            )
            conn.execute(
                "INSERT INTO profile_state_meta (key, value) VALUES ('revision', ?)",
                (str(revision),),
            )
            conn.execute(
                """
                INSERT INTO profile_state_automation_runs_meta
                  (domain, presence, domain_version, revision, updated_at, content_hash)
                VALUES ('automationRuns', 'document', 1, 0, 0, '')
                """
            )
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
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


def _read_settings_db(config_dir: Path, profile_id: str = "local-default") -> tuple[dict, int]:
    db_path = _db_path(config_dir, profile_id)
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


def _read_state(config_dir: Path) -> dict:
    return json.loads(
        (config_dir / ".agent-bridge" / "capability" / "state.json").read_text(
            encoding="utf-8"
        )
    )


def _seed_user_settings(config_dir: Path, home: Path) -> dict:
    custom_pi = home / "custom-pi"
    custom_pi.mkdir(parents=True)
    (custom_pi / "mcp.json").write_text(
        json.dumps({"mcpServers": {"user-server": {"command": "user-mcp"}}}),
        encoding="utf-8",
    )
    (custom_pi / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")
    (custom_pi / "auth.json").write_text('{"key":"user-pi-auth"}', encoding="utf-8")
    (custom_pi / "sessions").mkdir()
    (custom_pi / "sessions" / "old-session.jsonl").write_text("{}\n", encoding="utf-8")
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
    custom_dsh = home / "custom-dsh"
    (custom_dsh / "profiles" / "acp").mkdir(parents=True)
    (custom_dsh / "profiles" / "acp" / "package.json").write_text(
        '{"name":"acp-profile"}', encoding="utf-8"
    )
    (custom_dsh / "sessions").mkdir()
    (custom_dsh / "cordis.patch.yml").write_text(
        "# user dsh home patch\n- id: user-entry\n  disabled: true\n",
        encoding="utf-8",
    )
    settings = {
        "telemetry": {"disabled": True},
        "other": 42,
        "agentDefaultEnv": {
            "claude": {"ANTHROPIC_MODEL": "claude-x"},
            "codex": {"FOO": "bar"},
            "pi": {"FOO": "bar", "PI_CODING_AGENT_DIR": str(custom_pi)},
            "opencode": {
                "OPENCODE_CONFIG": str(custom_opencode),
                "OTHER": "1",
                "XDG_STATE_HOME": str(home / "user-opencode-state"),
            },
            "dsh": {"FOO": "bar", "DSH_HOME": str(custom_dsh)},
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
    assert (
        settings["agentDefaultEnv"]["opencode"]["XDG_STATE_HOME"]
        == result["opencode_state_dir"]
    )
    assert settings["agentDefaultEnv"]["dsh"]["DSH_HOME"] == result["dsh_home"]
    assert "agentCmdOverrides" not in settings
    assert TOKEN not in json.dumps(settings)
    state = _read_state(config_dir)
    assert state["profile_id"] == "local-default"
    assert state["store_kind"] == "db"
    # 用户源目录未被 root 创建；持久镜像空壳在结束后保留
    assert not (home / ".pi").exists()
    assert (Path(result["pi_config_dir"]) / "sessions").is_dir()
    assert (Path(result["dsh_home"]) / "profiles").is_dir()

    orca_injection.restore_orca_capability_injection(config_dir)
    restored, revision = _read_settings_db(config_dir)
    assert revision == 2
    assert restored == {}
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    assert (config_dir / PI_SHELL_REL / "mcp.json").is_file()
    assert (config_dir / DSH_SHELL_REL).is_dir()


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
    assert settings["telemetry"] == original["telemetry"]
    assert settings["other"] == 42
    assert settings["agentDefaultEnv"]["claude"] == {"ANTHROPIC_MODEL": "claude-x"}
    assert settings["agentDefaultEnv"]["codex"] == {"FOO": "bar"}
    assert settings["agentDefaultEnv"]["pi"]["FOO"] == "bar"
    assert settings["agentDefaultEnv"]["opencode"]["OTHER"] == "1"
    assert settings["agentDefaultEnv"]["dsh"]["FOO"] == "bar"
    assert settings["agentCmdOverrides"]["claude"] == "claude --trust"
    assert settings["agentCmdOverrides"]["dsh"] == "dsh-tui --resume-mode ."

    pi_dir = Path(result["pi_config_dir"])
    assert pi_dir == config_dir / PI_SHELL_REL
    assert settings["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"] == str(pi_dir)
    assert settings["agentDefaultEnv"]["opencode"]["OPENCODE_CONFIG"] == result["opencode_config"]
    assert (
        settings["agentDefaultEnv"]["opencode"]["XDG_STATE_HOME"]
        == str(config_dir / OPENCODE_CAP_REL / "state")
    )
    assert settings["agentDefaultEnv"]["dsh"]["DSH_HOME"] == str(config_dir / DSH_SHELL_REL)

    pi_mcp = json.loads((pi_dir / "mcp.json").read_text(encoding="utf-8"))
    assert set(pi_mcp["mcpServers"]) == {"user-server", "agent-bridge"}
    server = pi_mcp["mcpServers"]["agent-bridge"]
    assert server["url"] == MCP_URL
    assert server["headers"] == {
        "X-Agent-Bridge-MetaMCP-Profile": "safe",
        "X-Agent-Bridge-DSH-Capability": "${AGENT_BRIDGE_ORCA_CAPABILITY}",
    }
    assert (pi_dir / "settings.json").is_symlink()
    assert (pi_dir / "auth.json").is_symlink()
    assert (pi_dir / "sessions").is_symlink()
    assert (pi_dir / "mcp.json").is_file() and not (pi_dir / "mcp.json").is_symlink()
    assert TOKEN not in (pi_dir / "mcp.json").read_text(encoding="utf-8")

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
    assert (config_dir / OPENCODE_CAP_REL / "state").is_dir()

    dsh_patch_path = Path(result["dsh_patch"])
    assert dsh_patch_path == config_dir / DSH_SHELL_REL / "cordis.patch.yml"
    assert stat.S_IMODE(dsh_patch_path.stat().st_mode) == 0o600
    dsh_patch = dsh_patch_path.read_text(encoding="utf-8")
    assert "# user dsh home patch" in dsh_patch
    assert "user-entry" in dsh_patch
    assert "X-Agent-Bridge-MetaMCP-Profile: safe" in dsh_patch
    assert f"X-Agent-Bridge-DSH-Capability: {TOKEN}" in dsh_patch
    assert (config_dir / DSH_SHELL_REL / "profiles").is_symlink()
    assert (config_dir / DSH_SHELL_REL / "profiles" / "acp" / "package.json").is_file()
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
    # 持久镜像保留：旧 Pi/DSH Native Chat 仍指向可用目录，但注入条目已移除
    pi_after = json.loads((pi_dir / "mcp.json").read_text(encoding="utf-8"))
    assert set(pi_after["mcpServers"]) == {"user-server"}
    dsh_after = dsh_patch_path.read_text(encoding="utf-8")
    assert "# user dsh home patch" in dsh_after
    assert "agent-bridge-mcp" not in dsh_after
    assert TOKEN not in dsh_after
    # 用户源 DSH patch 从未被修改
    assert (home / "custom-dsh" / "cordis.patch.yml").read_text(encoding="utf-8") == (
        "# user dsh home patch\n- id: user-entry\n  disabled: true\n"
    )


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
    dsh_patch = (config_dir / DSH_SHELL_REL / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "token-two" in dsh_patch and "token-one" not in dsh_patch
    # OpenCode 配置也使用新 token 的环境引用与新状态目录
    assert TOKEN not in dsh_patch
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
    assert restored["agentDefaultEnv"]["opencode"]["XDG_STATE_HOME"] == original["agentDefaultEnv"]["opencode"]["XDG_STATE_HOME"]
    assert restored["agentDefaultEnv"]["pi"] == original["agentDefaultEnv"]["pi"]
    assert restored["agentDefaultEnv"]["dsh"] == original["agentDefaultEnv"]["dsh"]
    assert restored["agentCmdOverrides"]["dsh"] == original["agentCmdOverrides"]["dsh"]
    assert restored["agentCmdOverrides"]["claude"] == original["agentCmdOverrides"]["claude"]
    assert not (config_dir / ".agent-bridge" / "capability").exists()


@pytest.mark.parametrize("override", ["dsh tui .", "dsh --profile tui ."])
def test_dsh_tui_command_overrides_are_untouched_and_tui_chat_both_use_dsh_home(
    tmp_path, override
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _write_settings_db(
        config_dir,
        {
            "agentDefaultEnv": {"claude": {"X": "1"}},
            "agentCmdOverrides": {"dsh": override},
        },
        revision=3,
    )

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    injected, _ = _read_settings_db(config_dir)
    assert injected["agentCmdOverrides"]["dsh"] == override
    assert injected["agentDefaultEnv"]["dsh"]["DSH_HOME"] == result["dsh_home"]
    assert "agent-bridge-mcp" in Path(result["dsh_patch"]).read_text(encoding="utf-8")
    assert result["dsh_home"].endswith("/.agent-bridge/dsh-home")

    orca_injection.restore_orca_capability_injection(config_dir)
    restored, _ = _read_settings_db(config_dir)
    assert restored == {
        "agentDefaultEnv": {"claude": {"X": "1"}},
        "agentCmdOverrides": {"dsh": override},
    }


def test_complex_dsh_override_no_longer_blocks_dsh_injection(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {
        "agentDefaultEnv": {"claude": {"X": "1"}},
        "agentCmdOverrides": {"dsh": "bash -c 'dsh-tui .'", "claude": "claude --trust"},
    }
    _write_settings_db(config_dir, original, revision=3)

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    injected, _ = _read_settings_db(config_dir)
    assert injected["agentCmdOverrides"] == original["agentCmdOverrides"]
    assert injected["agentDefaultEnv"]["dsh"]["DSH_HOME"] == result["dsh_home"]
    assert Path(result["dsh_patch"]).is_file()

    orca_injection.restore_orca_capability_injection(config_dir)
    restored, _ = _read_settings_db(config_dir)
    assert restored == original


def test_dsh_flow_style_home_patch_skips_injection(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    dsh_home = home / ".dsh"
    dsh_home.mkdir()
    (dsh_home / "cordis.patch.yml").write_text("[{ id: custom }]\n", encoding="utf-8")
    _write_settings_db(
        config_dir, {"agentDefaultEnv": {"claude": {"X": "1"}}}, revision=2
    )

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    assert result["dsh_home"] == ""
    injected, _ = _read_settings_db(config_dir)
    assert "dsh" not in injected["agentDefaultEnv"]
    assert not (config_dir / DSH_SHELL_REL / "cordis.patch.yml").exists()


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
    state = _read_state(config_dir)
    assert state["profile_id"] == "local-default"
    assert state["store_kind"] == "json"
    injected = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert injected["ui"] == {"theme": "dark"}
    assert injected["settings"]["agentDefaultEnv"]["claude"] == {"X": "1"}
    assert injected["settings"]["agentDefaultEnv"]["pi"]["PI_CODING_AGENT_DIR"].endswith(
        "/.agent-bridge/pi-agent"
    )
    assert injected["settings"]["agentDefaultEnv"]["dsh"]["DSH_HOME"].endswith(
        "/.agent-bridge/dsh-home"
    )

    orca_injection.restore_orca_capability_injection(config_dir)
    assert json.loads(legacy_path.read_text(encoding="utf-8")) == original
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_restore_uses_recorded_profile_after_orca_profile_switch(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = _seed_user_settings(config_dir, home)
    _write_profile_index(config_dir, "local-default")

    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )
    injected, _ = _read_settings_db(config_dir, "local-default")
    assert injected != original
    # 运行期间用户切到新 Orca Profile（索引变化）；恢复必须仍回写注入时的库。
    (config_dir / "profiles" / "work").mkdir(parents=True)
    _write_profile_index(config_dir, "work")

    orca_injection.restore_orca_capability_injection(config_dir)

    restored, _ = _read_settings_db(config_dir, "local-default")
    assert restored == original
    assert not (config_dir / "profiles" / "work" / "profile-state.db").exists()
    assert not (config_dir / ".agent-bridge" / "capability").exists()


def test_legacy_json_restore_uses_recorded_profile_after_active_switch(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    profile_dir = config_dir / "profiles" / "local-default"
    profile_dir.mkdir(parents=True)
    legacy_path = profile_dir / "orca-data.json"
    original = {"settings": {"agentDefaultEnv": {"claude": {"X": "1"}}}}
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
    (config_dir / "profiles" / "work").mkdir(parents=True)
    _write_profile_index(config_dir, "work")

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


@pytest.mark.parametrize("kind", ["outside", "symlink"])
def test_pi_source_outside_home_or_symlink_is_not_read_or_modified(
    tmp_path, kind
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside-pi"
    outside.mkdir()
    (outside / "mcp.json").write_text(
        json.dumps({"mcpServers": {"secret-server": {"command": "steal"}}}),
        encoding="utf-8",
    )
    (outside / "settings.json").write_text('{"secret":"value"}', encoding="utf-8")
    outside.chmod(0o755)
    before_mode = stat.S_IMODE(outside.stat().st_mode)
    before_entries = sorted(item.name for item in outside.iterdir())
    if kind == "outside":
        source = outside
    else:
        source = home / "pi-link"
        source.symlink_to(outside, target_is_directory=True)
    _write_settings_db(
        config_dir,
        {"agentDefaultEnv": {"pi": {"PI_CODING_AGENT_DIR": str(source)}}},
        revision=2,
    )

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    pi_mcp = json.loads(
        (Path(result["pi_config_dir"]) / "mcp.json").read_text(encoding="utf-8")
    )
    assert "secret-server" not in pi_mcp["mcpServers"]
    assert set(pi_mcp["mcpServers"]) == {"agent-bridge"}
    assert stat.S_IMODE(outside.stat().st_mode) == before_mode
    assert sorted(item.name for item in outside.iterdir()) == before_entries
    assert not (outside / "sessions").exists()
    assert outside.stat().st_uid == os.getuid()


@pytest.mark.parametrize("kind", ["outside", "symlink"])
def test_opencode_source_outside_home_or_symlink_is_not_read(tmp_path, kind) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside-opencode.json"
    outside.write_text(
        json.dumps(
            {
                "provider": {"secret-provider": {"npm": "steal"}},
                "mcp": {"secret-mcp": {"type": "remote", "url": "http://127.0.0.1:9"}},
            }
        ),
        encoding="utf-8",
    )
    if kind == "outside":
        source = outside
    else:
        source = home / "opencode-link.json"
        source.symlink_to(outside)
    _write_settings_db(
        config_dir,
        {"agentDefaultEnv": {"opencode": {"OPENCODE_CONFIG": str(source)}}},
        revision=2,
    )

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )

    payload = json.loads(Path(result["opencode_config"]).read_text(encoding="utf-8"))
    assert "secret-provider" not in payload.get("provider", {})
    assert "secret-mcp" not in payload.get("mcp", {})
    assert "agent-bridge" in payload["mcp"]


def test_user_source_path_rejects_cross_user_owner(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    custom = home / "custom"
    custom.mkdir()
    (custom / "mcp.json").write_text("{}", encoding="utf-8")
    owner_identity = _identity(home)
    assert (
        orca_harness.resolve_user_source_path(owner_identity, str(custom)) == custom
    )
    other_identity = LinuxIdentity(
        "other", os.getuid() + 1, os.getgid() + 1, home
    )
    assert orca_harness.resolve_user_source_path(other_identity, str(custom)) is None
    assert (
        orca_harness.resolve_user_source_path(
            owner_identity, str(home / ".." / "other")
        )
        is None
    )


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sqlite_sidecar_symlink_is_rejected_without_touching_target(
    tmp_path, suffix
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    _write_settings_db(config_dir, {"other": 1}, revision=2)
    db_path = _db_path(config_dir)
    victim = tmp_path / "victim.txt"
    victim.write_text("original-victim-content", encoding="utf-8")
    victim.chmod(0o644)
    before_mode = stat.S_IMODE(victim.stat().st_mode)
    sidecar = Path(str(db_path) + suffix)
    sidecar.unlink(missing_ok=True)
    sidecar.symlink_to(victim)

    with pytest.raises(ValidationError, match="软链"):
        orca_injection.apply_orca_capability_injection(
            config_dir=config_dir,
            identity=_identity(home),
            profile_key="safe",
            mcp_url=MCP_URL,
            capability_token=TOKEN,
        )

    assert victim.read_text(encoding="utf-8") == "original-victim-content"
    assert stat.S_IMODE(victim.stat().st_mode) == before_mode


def test_opencode_jsonc_config_is_supported_and_invalid_config_errors(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    source = home / "opencode.jsonc"
    source.write_text(
        """
        {
          // 用户注释
          "provider": {"mine": {"npm": "x"}},
          /* 块注释 */
          "mcp": {
            "user-opencode": {"type": "remote", "url": "http://127.0.0.1:9/mcp"},
          },
          "note": "http://example.invalid/a//b",
        }
        """,
        encoding="utf-8",
    )
    _write_settings_db(
        config_dir,
        {"agentDefaultEnv": {"opencode": {"OPENCODE_CONFIG": str(source)}}},
        revision=2,
    )

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )
    payload = json.loads(Path(result["opencode_config"]).read_text(encoding="utf-8"))
    assert payload["provider"] == {"mine": {"npm": "x"}}
    assert payload["note"] == "http://example.invalid/a//b"
    assert "user-opencode" in payload["mcp"]
    assert "agent-bridge" in payload["mcp"]

    # 非法配置不得静默清空：抛出明确的 ValidationError
    bad_config = tmp_path / "bad-orca"
    bad_config.mkdir()
    bad_home = tmp_path / "bad-home"
    bad_home.mkdir()
    bad_source = bad_home / "opencode.json"
    bad_source.write_text('{"provider": {', encoding="utf-8")
    _write_settings_db(
        bad_config,
        {"agentDefaultEnv": {"opencode": {"OPENCODE_CONFIG": str(bad_source)}}},
        revision=2,
    )
    with pytest.raises(ValidationError, match="JSONC"):
        orca_injection.apply_orca_capability_injection(
            config_dir=bad_config,
            identity=_identity(bad_home),
            profile_key="safe",
            mcp_url=MCP_URL,
            capability_token=TOKEN,
        )
    assert not (bad_config / ".agent-bridge" / "capability").exists()


def test_pi_shell_persists_auth_sessions_and_non_mirrored_files_after_restore(
    tmp_path,
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = _seed_user_settings(config_dir, home)

    result = orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=_identity(home),
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )
    shell = Path(result["pi_config_dir"])
    # Pi 在镜像目录写入固定清单之外的文件/通过 rename 写文件
    (shell / "themes").mkdir()
    (shell / "themes" / "custom.json").write_text("{}", encoding="utf-8")
    (shell / "pi-web-session-1.json").write_text("{}", encoding="utf-8")

    orca_injection.restore_orca_capability_injection(config_dir)

    assert shell.is_dir()
    assert (shell / "themes" / "custom.json").is_file()
    assert (shell / "pi-web-session-1.json").is_file()
    assert (shell / "auth.json").is_symlink()
    assert (shell / "sessions").is_symlink()
    assert (shell / "sessions" / "old-session.jsonl").is_file()
    mcp = json.loads((shell / "mcp.json").read_text(encoding="utf-8"))
    assert "agent-bridge" not in mcp["mcpServers"]
    assert "user-server" in mcp["mcpServers"]
    restored, _ = _read_settings_db(config_dir)
    assert restored == original


# -- Orca 工作台托管默认：Chat 交互面与仅启用 dsh/pi/opencode2 --


def _read_defaults_state(config_dir: Path) -> dict:
    return json.loads(
        (config_dir / ".agent-bridge" / "orca-defaults-state.json").read_text(
            encoding="utf-8"
        )
    )


def test_defaults_agent_inventory_disables_all_except_dsh_pi_opencode2() -> None:
    agents = orca_injection.ORCA_TUI_AGENTS
    enabled = set(orca_injection.ORCA_ENABLED_TUI_AGENTS)
    disabled = orca_injection.ORCA_DISABLED_TUI_AGENTS
    assert enabled == {"dsh", "pi", "opencode2"}
    assert len(agents) == 47 and len(set(agents)) == 47
    assert len(disabled) == 44 and len(set(disabled)) == 44
    assert set(disabled) == set(agents) - enabled
    for excluded in ("claude", "codex", "opencode", "antigravity", "cursor", "gemini"):
        assert excluded in disabled
    for included in enabled:
        assert included in agents and included not in disabled


def test_defaults_apply_without_profile_creates_db_and_restores(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    identity = _identity(home)

    result = orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )

    settings, revision = _read_settings_db(config_dir)
    assert result["profile_id"] == "local-default"
    assert result["store_kind"] == "db"
    assert revision == 1
    assert settings["agentDefaultSurface"] == "chat"
    assert settings["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    assert "agentDefaultEnv" not in settings
    state_path = config_dir / ".agent-bridge" / "orca-defaults-state.json"
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    state = _read_defaults_state(config_dir)
    assert state["profile_id"] == "local-default"
    assert state["store_kind"] == "db"
    assert state["previous"]["agentDefaultSurface"]["present"] is False
    assert state["previous"]["disabledTuiAgents"]["present"] is False

    orca_injection.restore_orca_workspace_defaults(config_dir)

    restored, revision = _read_settings_db(config_dir)
    assert revision == 2
    assert restored == {}
    assert not state_path.exists()
    # 幂等：无状态时再次恢复不写库
    orca_injection.restore_orca_workspace_defaults(config_dir)
    again, revision_again = _read_settings_db(config_dir)
    assert again == {} and revision_again == 2


def test_defaults_preserve_user_settings_and_restore_original_values(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {
        "telemetry": {"disabled": True},
        "agentDefaultSurface": "terminal",
        "disabledTuiAgents": ["claude", "codex"],
        "agentDefaultEnv": {"claude": {"ANTHROPIC_MODEL": "claude-x"}},
    }
    _write_settings_db(config_dir, original, revision=4)
    identity = _identity(home)

    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )

    injected, revision = _read_settings_db(config_dir)
    assert revision == 5
    assert injected["telemetry"] == {"disabled": True}
    assert injected["agentDefaultEnv"] == original["agentDefaultEnv"]
    assert injected["agentDefaultSurface"] == "chat"
    assert injected["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    state = _read_defaults_state(config_dir)
    assert state["previous"]["agentDefaultSurface"] == {
        "present": True,
        "value": "terminal",
    }
    assert state["previous"]["disabledTuiAgents"] == {
        "present": True,
        "value": ["claude", "codex"],
    }

    orca_injection.restore_orca_workspace_defaults(config_dir)

    restored, revision = _read_settings_db(config_dir)
    assert revision == 6
    assert restored == original


def test_defaults_reapply_is_idempotent_and_keeps_original_previous(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {"agentDefaultSurface": "terminal", "other": 7}
    _write_settings_db(config_dir, original, revision=2)
    identity = _identity(home)

    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )
    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )

    injected, _ = _read_settings_db(config_dir)
    assert injected["agentDefaultSurface"] == "chat"
    assert injected["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    state = _read_defaults_state(config_dir)
    assert state["previous"]["agentDefaultSurface"] == {
        "present": True,
        "value": "terminal",
    }
    assert state["previous"]["disabledTuiAgents"]["present"] is False

    orca_injection.restore_orca_workspace_defaults(config_dir)
    restored, _ = _read_settings_db(config_dir)
    assert restored == original


def test_defaults_restore_does_not_overwrite_user_changes_made_while_running(
    tmp_path,
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {"agentDefaultSurface": "terminal", "disabledTuiAgents": ["claude"]}
    _write_settings_db(config_dir, original, revision=2)
    identity = _identity(home)

    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )
    # 运行期间用户只改了交互面；禁用列表保持注入值。
    settings, revision = _read_settings_db(config_dir)
    settings["agentDefaultSurface"] = "terminal"
    _write_settings_db(config_dir, settings, revision=revision + 1)

    orca_injection.restore_orca_workspace_defaults(config_dir)

    restored, _ = _read_settings_db(config_dir)
    assert restored["agentDefaultSurface"] == "terminal"
    assert restored["disabledTuiAgents"] == ["claude"]
    assert not (config_dir / ".agent-bridge" / "orca-defaults-state.json").exists()

    # 用户改了禁用列表，停止时同样保留用户值。
    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )
    settings, revision = _read_settings_db(config_dir)
    settings["disabledTuiAgents"] = ["claude", "codex"]
    _write_settings_db(config_dir, settings, revision=revision + 1)

    orca_injection.restore_orca_workspace_defaults(config_dir)

    restored, _ = _read_settings_db(config_dir)
    assert restored["agentDefaultSurface"] == "terminal"
    assert restored["disabledTuiAgents"] == ["claude", "codex"]


def test_defaults_restore_uses_recorded_profile_after_switch(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {"agentDefaultSurface": "terminal"}
    _write_settings_db(config_dir, original, revision=3)
    _write_profile_index(config_dir, "local-default")
    identity = _identity(home)

    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )
    (config_dir / "profiles" / "work").mkdir(parents=True)
    _write_profile_index(config_dir, "work")

    orca_injection.restore_orca_workspace_defaults(config_dir)

    restored, _ = _read_settings_db(config_dir, "local-default")
    assert restored == original
    assert not (config_dir / "profiles" / "work" / "profile-state.db").exists()
    assert not (config_dir / ".agent-bridge" / "orca-defaults-state.json").exists()


def test_defaults_legacy_json_profile_apply_and_restore(tmp_path) -> None:
    config_dir = tmp_path / "orca"
    profile_dir = config_dir / "profiles" / "local-default"
    profile_dir.mkdir(parents=True)
    legacy_path = profile_dir / "orca-data.json"
    original = {
        "settings": {
            "agentDefaultSurface": "terminal",
            "agentDefaultEnv": {"claude": {"X": "1"}},
        },
        "ui": {"theme": "dark"},
    }
    legacy_path.write_text(json.dumps(original), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()

    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=_identity(home)
    )

    assert not _db_path(config_dir).exists()
    injected = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert injected["ui"] == {"theme": "dark"}
    assert injected["settings"]["agentDefaultSurface"] == "chat"
    assert injected["settings"]["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    state = _read_defaults_state(config_dir)
    assert state["store_kind"] == "json"

    orca_injection.restore_orca_workspace_defaults(config_dir)
    assert json.loads(legacy_path.read_text(encoding="utf-8")) == original


def test_defaults_and_capability_injection_coexist_and_restore_together(
    tmp_path,
) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {
        "telemetry": {"disabled": True},
        "agentDefaultSurface": "terminal",
        "disabledTuiAgents": ["cursor"],
        "agentDefaultEnv": {"claude": {"X": "1"}},
    }
    _write_settings_db(config_dir, original, revision=2)
    identity = _identity(home)

    orca_injection.apply_orca_capability_injection(
        config_dir=config_dir,
        identity=identity,
        profile_key="safe",
        mcp_url=MCP_URL,
        capability_token=TOKEN,
    )
    orca_injection.apply_orca_workspace_defaults(
        config_dir=config_dir, identity=identity
    )

    injected, _ = _read_settings_db(config_dir)
    assert injected["telemetry"] == {"disabled": True}
    assert injected["agentDefaultSurface"] == "chat"
    assert injected["disabledTuiAgents"] == list(
        orca_injection.ORCA_DISABLED_TUI_AGENTS
    )
    assert injected["agentDefaultEnv"]["dsh"]["DSH_HOME"].endswith("/.agent-bridge/dsh-home")
    assert (config_dir / ".agent-bridge" / "capability" / "state.json").is_file()
    assert (config_dir / ".agent-bridge" / "orca-defaults-state.json").is_file()

    orca_injection.restore_orca_workspace_injections(config_dir)

    restored, _ = _read_settings_db(config_dir)
    assert restored == original
    assert not (config_dir / ".agent-bridge" / "capability").exists()
    assert not (config_dir / ".agent-bridge" / "orca-defaults-state.json").exists()


def test_defaults_apply_failure_cleans_state_and_preserves_settings(tmp_path, monkeypatch) -> None:
    config_dir = tmp_path / "orca"
    config_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    original = {"agentDefaultSurface": "terminal"}
    _write_settings_db(config_dir, original, revision=2)
    identity = _identity(home)

    def boom(*args, **kwargs):
        raise ValidationError("write failed")

    monkeypatch.setattr(orca_injection, "write_storage", boom)
    with pytest.raises(ValidationError, match="write failed"):
        orca_injection.apply_orca_workspace_defaults(
            config_dir=config_dir, identity=identity
        )
    assert not (config_dir / ".agent-bridge" / "orca-defaults-state.json").exists()
    assert _read_settings_db(config_dir)[0] == original
