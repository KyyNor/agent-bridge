"""Orca 工作台能力平面注入：通过 Orca 设置把 Profile MCP 下发给三个 harness。

Orca 负责承载 Web 客户端并启动 ``pi`` / ``dsh`` / ``opencode`` 终端；它把全局
设置保存在 ``<ORCA_USER_DATA_PATH>/profiles/<active-profile>/profile-state.db``
的 ``profile_state_documents``（``domain=settings``）文档里。本模块在 Orca
**停止时**安全地合并这些设置，让选中能力平面在三个 harness 中生效：

- **pi**：把 ``agentDefaultEnv.pi.PI_CODING_AGENT_DIR`` 指向托管隔离目录，
  目录里镜像用户原有 Pi 配置并写入合并后的 ``mcp.json``；capability token 只经
  Orca 进程环境变量 ``AGENT_BRIDGE_ORCA_CAPABILITY`` 展开，不写盘。
- **opencode**：把 ``agentDefaultEnv.opencode.OPENCODE_CONFIG`` 指向托管合并
  配置；保留用户已有配置与 ``OPENCODE_CONFIG_DIR`` 由 Orca 管理的状态钩子插件，
  token 用 OpenCode 的 ``{env:AGENT_BRIDGE_ORCA_CAPABILITY}`` 引用。
- **dsh**：在托管目录写 0600 的 ``--patch`` 覆盖文件（与现有 DSH 能力平面注入
  同构），并把 ``agentCmdOverrides.dsh`` 改为在宿主参数位置插入 ``--patch``
  的命令；原有简单命令覆盖会被保留，复杂 shell 覆盖保持原样并跳过 DSH 注入。
- 其他 harness（claude/codex/...）不修改。

所有写入只改本模块记录的子键并保存原值；``restore_orca_capability_injection``
在停止/切换时只恢复仍等于注入值的子键、清理托管文件，不覆盖用户在运行期间
自行修改的值。配置库与 JSON 文件的写入都按 Orca 的文档/修订号/哈希语义进行。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from agent_bridge.agent_workspace import safe_files
from agent_bridge.agent_workspace.launcher import LinuxIdentity
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

ORCA_CAPABILITY_ENV = "AGENT_BRIDGE_ORCA_CAPABILITY"
PROFILE_HEADER = "X-Agent-Bridge-MetaMCP-Profile"
CAPABILITY_HEADER = "X-Agent-Bridge-DSH-Capability"

PI_SERVER_KEY = "agent-bridge"
MCP_TIMEOUT_SECONDS = 300

DEFAULT_PROFILE_ID = "local-default"
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_PI_SETTING_PATH = ("agentDefaultEnv", "pi", "PI_CODING_AGENT_DIR")
_OPENCODE_SETTING_PATH = ("agentDefaultEnv", "opencode", "OPENCODE_CONFIG")
_DSH_SETTINGS_PATH = ("agentCmdOverrides", "dsh")

_STATE_VERSION = 1
_STATE_FILENAME = "state.json"
_MANAGED_DIR_NAME = ".agent-bridge"
_CAPABILITY_DIR_NAME = "capability"

_MISSING = object()

_PROFILE_STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS profile_state_meta (
  key TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_state_documents (
  domain TEXT PRIMARY KEY NOT NULL,
  payload TEXT NOT NULL,
  domain_version INTEGER NOT NULL,
  revision INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_state_automation_runs_meta (
  domain TEXT PRIMARY KEY NOT NULL,
  presence TEXT NOT NULL,
  domain_version INTEGER NOT NULL,
  revision INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_state_automation_runs (
  run_id TEXT PRIMARY KEY NOT NULL,
  ordinal INTEGER NOT NULL,
  payload TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  revision INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
"""

# 需要保留在用户真实 Pi 目录里的常见目录/文件：托管目录只放合并后的 mcp.json，
# 其余条目用软链指回源目录，避免隔离目录导致登录态/会话/扩展丢失。
_PI_MIRRORED_DIRS = ("sessions", "extensions", "skills", "prompts", "tools", "bin")
_PI_VIRTUAL_FILES = (
    "auth.json",
    "settings.json",
    "models.json",
    "models-store.json",
    "provider-keys.json",
)


@dataclass(frozen=True)
class _SettingsStore:
    kind: str  # "db" | "json" | "new"
    path: Path
    profile_id: str
    settings: dict[str, Any]
    revision: int
    root: dict[str, Any] | None = None


# -- 基础路径/文件安全工具 --


def _capability_dir(config_dir: Path) -> Path:
    return config_dir / _MANAGED_DIR_NAME / _CAPABILITY_DIR_NAME


def _state_path(config_dir: Path) -> Path:
    return _capability_dir(config_dir) / _STATE_FILENAME


def _path_key(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _path_from_key(key: str) -> tuple[str, ...]:
    return tuple(part for part in str(key).split(".") if part)


def _assert_safe_path(root: Path, path: Path) -> None:
    """拒绝 root 之下任何路径段的软链，避免以 root 写入用户可控目录时逃逸。"""
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValidationError(f"Orca 托管路径越界：{path}") from exc
    current = root
    try:
        if current.is_symlink():
            raise ValidationError(f"Orca 配置目录不能是软链：{root}")
    except OSError:
        pass
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                raise ValidationError(f"Orca 托管路径不能包含软链：{current}")
        except OSError:
            continue


def _ensure_safe_dir(
    root: Path, path: Path, *, uid: int, gid: int, mode: int = 0o700
) -> Path:
    _assert_safe_path(root, path)
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        current.mkdir(exist_ok=True)
        try:
            current.chmod(mode)
        except OSError:
            logger.warning("Orca 托管目录 chmod 失败 path=%s", current)
        _chown_quietly(current, uid, gid)
    return path


def _chown_quietly(path: Path, uid: int, gid: int) -> None:
    if os.geteuid() != 0 or uid == os.geteuid():
        return
    try:
        os.chown(path, uid, gid)
    except OSError as exc:
        logger.warning("Orca 托管文件 chown 失败 path=%s uid=%s 原因=%s", path, uid, exc)


def _tighten_file(path: Path, uid: int, gid: int) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        logger.warning("Orca 托管文件 chmod 失败 path=%s", path)
    _chown_quietly(path, uid, gid)


def _remove_tree(path: Path) -> None:
    """递归删除，但绝不跟随软链（软链只删链接本身）。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Orca 托管文件删除失败 path=%s 原因=%s", path, exc)
        return
    try:
        children = list(path.iterdir())
    except OSError as exc:
        logger.warning("Orca 托管目录读取失败 path=%s 原因=%s", path, exc)
        return
    for child in children:
        _remove_tree(child)
    try:
        path.rmdir()
    except OSError as exc:
        logger.warning("Orca 托管目录删除失败 path=%s 原因=%s", path, exc)


def _remove_capability_tree(config_dir: Path) -> None:
    capability = _capability_dir(config_dir)
    managed_root = config_dir / _MANAGED_DIR_NAME
    try:
        _assert_safe_path(config_dir, capability)
    except ValidationError:
        logger.warning("拒绝清理越界/软链的 Orca 托管目录 path=%s", capability)
        return
    _remove_tree(capability)
    # .agent-bridge 是空壳时一并移除；保留用户自己的内容。
    try:
        managed_root.rmdir()
    except OSError:
        pass


# -- 设置读写辅助 --


def _get_path(settings: dict[str, Any], path: tuple[str, ...], default: Any = _MISSING) -> Any:
    current: Any = settings
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return default
        current = current[part]
    return current


def _set_path(settings: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current: Any = settings
    for index, part in enumerate(path):
        if index == len(path) - 1:
            current[part] = copy.deepcopy(value)
            return
        child = current.get(part, _MISSING)
        if child is _MISSING:
            child = {}
            current[part] = child
        if not isinstance(child, dict):
            raise ValidationError(
                f"Orca 设置结构异常：{_path_key(path[: index + 1])} 不是对象，拒绝覆盖"
            )
        current = child


def _delete_path(settings: dict[str, Any], path: tuple[str, ...]) -> None:
    stack: list[tuple[dict[str, Any], str]] = []
    current: Any = settings
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return
        stack.append((current, part))
        current = current[part]
    parent, last = stack[-1]
    parent.pop(last, None)


def _active_profile_id(config_dir: Path) -> str:
    index_path = config_dir / "orca-profile-index.json"
    try:
        if index_path.exists():
            data = safe_files.read_managed_json(index_path, label="Orca profile index")
            active = data.get("activeProfileId") if isinstance(data, dict) else None
            if (
                isinstance(active, str)
                and active
                and active not in {".", ".."}
                and _PROFILE_ID_RE.fullmatch(active)
            ):
                return active
    except Exception:
        logger.warning("Orca profile index 读取失败 path=%s", index_path, exc_info=True)
    return DEFAULT_PROFILE_ID


def _storage_paths(config_dir: Path) -> tuple[str, Path, Path, Path]:
    profile_id = _active_profile_id(config_dir)
    profile_dir = config_dir / "profiles" / profile_id
    return (
        profile_id,
        profile_dir,
        profile_dir / "profile-state.db",
        profile_dir / "orca-data.json",
    )


def _read_settings_db(db_path: Path, profile_id: str) -> tuple[dict[str, Any], int]:
    try:
        conn = sqlite3.connect(
            f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=5.0
        )
    except sqlite3.Error as exc:
        raise ValidationError(f"Orca 配置数据库无法打开：{db_path}") from exc
    try:
        identity_row = conn.execute(
            "SELECT value FROM profile_state_meta WHERE key = 'profile_id'"
        ).fetchone()
        if identity_row is None or str(identity_row[0]) != profile_id:
            raise ValidationError(f"Orca 配置数据库 profile 身份不匹配：{db_path}")
        revision_row = conn.execute(
            "SELECT value FROM profile_state_meta WHERE key = 'revision'"
        ).fetchone()
        try:
            revision = int(revision_row[0]) if revision_row is not None else 0
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Orca 配置数据库 revision 非法：{db_path}") from exc
        row = conn.execute(
            "SELECT payload FROM profile_state_documents WHERE domain = 'settings'"
        ).fetchone()
        settings: dict[str, Any] = {}
        if row is not None:
            parsed = json.loads(str(row[0]))
            if not isinstance(parsed, dict):
                raise ValidationError("Orca 配置数据库中的 settings 不是 JSON 对象")
            settings = parsed
        return settings, revision
    except (sqlite3.Error, ValueError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Orca 配置数据库无法读取：{db_path}") from exc
    finally:
        conn.close()


def _read_storage(config_dir: Path) -> _SettingsStore:
    profile_id, _profile_dir, db_path, legacy_path = _storage_paths(config_dir)
    if db_path.exists() or db_path.is_symlink():
        if db_path.is_symlink():
            raise ValidationError(f"Orca 配置数据库不能是软链：{db_path}")
        _assert_safe_path(config_dir, db_path)
        settings, revision = _read_settings_db(db_path, profile_id)
        return _SettingsStore("db", db_path, profile_id, settings, revision)
    if legacy_path.exists() or legacy_path.is_symlink():
        _assert_safe_path(config_dir, legacy_path)
        if legacy_path.is_symlink():
            raise ValidationError(f"Orca 旧版配置不能是软链：{legacy_path}")
        root = safe_files.read_managed_json(legacy_path, label="Orca 旧版配置")
        stored = root.get("settings") if isinstance(root, dict) else None
        settings = stored if isinstance(stored, dict) else {}
        return _SettingsStore("json", legacy_path, profile_id, copy.deepcopy(settings), 0, root)
    _assert_safe_path(config_dir, db_path)
    return _SettingsStore("new", db_path, profile_id, {}, 0)


def _write_settings_db(
    config_dir: Path,
    db_path: Path,
    profile_id: str,
    settings: dict[str, Any],
    *,
    uid: int,
    gid: int,
) -> bool:
    """按 Orca 文档格式写入 settings 文档；返回是否发生写入。"""
    payload = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    exists = db_path.exists()
    if not exists:
        _create_settings_db(
            config_dir, db_path, profile_id, payload, digest, uid=uid, gid=gid
        )
        return True
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error as exc:
        raise ValidationError(f"Orca 配置数据库无法打开：{db_path}") from exc
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT payload FROM profile_state_documents WHERE domain = 'settings'"
        ).fetchone()
        if row is not None and str(row[0]) == payload:
            conn.rollback()
            return False
        revision_row = conn.execute(
            "SELECT value FROM profile_state_meta WHERE key = 'revision'"
        ).fetchone()
        try:
            revision = int(revision_row[0]) if revision_row is not None else 0
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Orca 配置数据库 revision 非法：{db_path}") from exc
        next_revision = revision + 1
        updated_at = int(time.time() * 1000)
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
            (payload, next_revision, updated_at, digest),
        )
        conn.execute(
            """
            INSERT INTO profile_state_meta (key, value) VALUES ('revision', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(next_revision),),
        )
        conn.commit()
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise ValidationError(f"Orca 配置数据库写入失败：{db_path}") from exc
    finally:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        conn.close()
    for candidate in (
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
    ):
        if candidate.exists():
            _tighten_file(candidate, uid, gid)
    return True


def _create_settings_db(
    config_dir: Path,
    db_path: Path,
    profile_id: str,
    payload: str,
    digest: str,
    *,
    uid: int,
    gid: int,
) -> None:
    parent = _ensure_safe_dir(config_dir, db_path.parent, uid=uid, gid=gid, mode=0o700)
    tmp = parent / f".{db_path.name}.agent-bridge-{secrets.token_hex(8)}.tmp"
    marker_path = Path(str(db_path) + ".authority")
    try:
        conn = sqlite3.connect(str(tmp))
        try:
            conn.executescript(_PROFILE_STATE_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO profile_state_meta (key, value) VALUES ('profile_id', ?)",
                (profile_id,),
            )
            conn.execute(
                "INSERT INTO profile_state_meta (key, value) VALUES ('revision', '1')"
            )
            conn.execute(
                """
                INSERT INTO profile_state_automation_runs_meta
                  (domain, presence, domain_version, revision, updated_at, content_hash)
                VALUES ('automationRuns', 'document', 1, 0, 0, '')
                """
            )
            conn.execute(
                """
                INSERT INTO profile_state_documents
                  (domain, payload, domain_version, revision, updated_at, content_hash)
                VALUES ('settings', ?, 1, 1, ?, ?)
                """,
                (payload, int(time.time() * 1000), digest),
            )
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
        finally:
            conn.close()
        _tighten_file(tmp, uid, gid)
        os.replace(tmp, db_path)
        if safe_files.write_text_secure(
            marker_path, "sqlite\n", uid=uid, gid=gid, label="Orca profile authority marker"
        ):
            _tighten_file(marker_path, uid, gid)
    except (sqlite3.Error, OSError) as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValidationError(f"Orca 配置数据库初始化失败：{db_path}") from exc


def _write_storage(
    config_dir: Path,
    store: _SettingsStore,
    settings: dict[str, Any],
    *,
    uid: int,
    gid: int,
) -> bool:
    if store.kind == "json":
        root = copy.deepcopy(store.root) if isinstance(store.root, dict) else {}
        root["settings"] = settings
        safe_files.write_managed_json_atomic(
            store.path, root, uid=uid, gid=gid, label="Orca 旧版配置"
        )
        _tighten_file(store.path, uid, gid)
        return True
    db_path = (
        store.path
        if store.kind == "db"
        else config_dir / "profiles" / store.profile_id / "profile-state.db"
    )
    return _write_settings_db(
        config_dir,
        db_path,
        store.profile_id,
        settings,
        uid=uid,
        gid=gid,
    )


# -- Pi / OpenCode / DSH 注入文件 --


def _prepare_pi_files(
    *,
    config_dir: Path,
    capability_dir: Path,
    identity: LinuxIdentity,
    source_dir: Path,
    profile_key: str,
    mcp_url: str,
) -> Path:
    agent_dir = capability_dir / "pi" / "agent"
    _ensure_safe_dir(
        config_dir, agent_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    source = source_dir
    if not source.is_absolute():
        source = identity.home / source
    try:
        source.mkdir(parents=True, exist_ok=True)
        source.chmod(0o700)
        _chown_quietly(source, identity.uid, identity.gid)
    except OSError:
        logger.warning("Orca Pi 源配置目录准备失败 path=%s", source, exc_info=True)
    if source.is_dir():
        for entry in sorted(source.iterdir(), key=lambda item: item.name):
            if entry.name == "mcp.json":
                continue
            destination = agent_dir / entry.name
            try:
                os.symlink(str(entry), str(destination))
            except OSError:
                logger.warning(
                    "Orca Pi 配置镜像失败 source=%s target=%s", entry, destination, exc_info=True
                )
    for name in _PI_MIRRORED_DIRS:
        destination = agent_dir / name
        if destination.exists() or destination.is_symlink():
            continue
        source_entry = source / name
        try:
            if not source_entry.exists() and not source_entry.is_symlink():
                source_entry.mkdir(parents=True, exist_ok=True)
                source_entry.chmod(0o700)
                _chown_quietly(source_entry, identity.uid, identity.gid)
            os.symlink(str(source_entry), str(destination))
        except OSError:
            logger.warning("Orca Pi 目录镜像失败 source=%s", source_entry, exc_info=True)
    for name in _PI_VIRTUAL_FILES:
        destination = agent_dir / name
        if destination.exists() or destination.is_symlink():
            continue
        source_entry = source / name
        if source_entry.exists() or source_entry.is_symlink():
            try:
                os.symlink(str(source_entry), str(destination))
            except OSError:
                logger.warning(
                    "Orca Pi 文件镜像失败 source=%s", source_entry, exc_info=True
                )
        else:
            # 悬空软链让 Pi 首次写入（如登录凭据）落回用户的真实配置目录。
            try:
                os.symlink(str(source_entry), str(destination))
            except OSError:
                logger.warning(
                    "Orca Pi 文件占位失败 source=%s", source_entry, exc_info=True
                )
    existing = safe_files.read_managed_json(
        source / "mcp.json", label="Orca Pi mcp 配置"
    )
    servers = dict(existing.get("mcpServers") or {})
    servers[PI_SERVER_KEY] = {
        "url": mcp_url,
        "headers": {
            PROFILE_HEADER: profile_key,
            CAPABILITY_HEADER: "${" + ORCA_CAPABILITY_ENV + "}",
        },
        "timeout": MCP_TIMEOUT_SECONDS,
        "exposure": "direct",
    }
    payload = dict(existing)
    payload["mcpServers"] = servers
    target = agent_dir / "mcp.json"
    safe_files.write_managed_json_atomic(
        target, payload, uid=identity.uid, gid=identity.gid, label="Orca Pi mcp 配置"
    )
    _tighten_file(target, identity.uid, identity.gid)
    return agent_dir


def _prepare_opencode_files(
    *,
    config_dir: Path,
    capability_dir: Path,
    identity: LinuxIdentity,
    source_config: str,
    profile_key: str,
    mcp_url: str,
) -> Path:
    target_dir = capability_dir / "opencode"
    _ensure_safe_dir(
        config_dir, target_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    base: dict[str, Any] = {}
    if source_config:
        source_path = Path(source_config)
        if not source_path.is_absolute():
            source_path = identity.home / source_path
        if source_path.exists():
            base = safe_files.read_managed_json(
                source_path, label="Orca OpenCode 配置"
            )
    payload = copy.deepcopy(base)
    mcp = payload.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
    nested = mcp.get("servers")
    servers = nested if isinstance(nested, dict) else mcp
    servers["agent-bridge"] = {
        "type": "remote",
        "url": mcp_url,
        "headers": {
            PROFILE_HEADER: profile_key,
            CAPABILITY_HEADER: "{env:" + ORCA_CAPABILITY_ENV + "}",
        },
        "enabled": True,
    }
    payload["mcp"] = mcp
    target = target_dir / "opencode.json"
    safe_files.write_managed_json_atomic(
        target, payload, uid=identity.uid, gid=identity.gid, label="Orca OpenCode 配置"
    )
    _tighten_file(target, identity.uid, identity.gid)
    return target


def _merge_dsh_override(override: str, patch_path: Path) -> list[str] | None:
    if any(char in override for char in ";&|<>`$()\n"):
        return None
    try:
        tokens = shlex.split(override, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    index = 0
    while index < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index]):
        index += 1
    if index >= len(tokens):
        return None
    basename = os.path.basename(tokens[index])
    if basename not in {"dsh-tui", "dst", "dsh"}:
        return None
    return tokens[: index + 1] + ["--patch", str(patch_path)] + tokens[index + 1 :]


def _prepare_dsh_files(
    *,
    config_dir: Path,
    capability_dir: Path,
    identity: LinuxIdentity,
    source_override: str,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> str | None:
    target_dir = capability_dir / "dsh"
    _ensure_safe_dir(
        config_dir, target_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    patch_path = target_dir / "agent-bridge-mcp.patch.yml"
    overlay = [
        {
            "insert": [
                {
                    "id": "agent-bridge-mcp",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "transport": "streamable-http",
                        "serverName": "agent-bridge",
                        "url": mcp_url,
                        "headers": {
                            PROFILE_HEADER: profile_key,
                            CAPABILITY_HEADER: capability_token,
                        },
                        "toolCallTimeoutMs": MCP_TIMEOUT_SECONDS * 1000,
                        "failOnStartupError": False,
                    },
                }
            ]
        }
    ]
    text = yaml.safe_dump(overlay, allow_unicode=True, sort_keys=False)
    if not safe_files.write_text_secure(
        patch_path,
        text,
        uid=identity.uid,
        gid=identity.gid,
        label="Orca DSH MCP 覆盖文件",
    ):
        return None
    _tighten_file(patch_path, identity.uid, identity.gid)
    override = source_override.strip()
    if not override:
        tokens = ["dsh-tui", "--patch", str(patch_path), "."]
    else:
        merged = _merge_dsh_override(override, patch_path)
        if merged is None:
            logger.warning(
                "Orca DSH 命令覆盖包含复杂 shell 语法或非 dsh-tui 入口，保留原值并跳过 DSH 能力平面注入"
            )
            try:
                patch_path.unlink(missing_ok=True)
                target_dir.rmdir()
            except OSError:
                pass
            return None
        tokens = merged
    return shlex.join(tokens)


# -- 注入/恢复主流程 --


def _state_payload(
    *,
    original: dict[str, Any],
    desired: dict[tuple[str, ...], str],
) -> dict[str, Any]:
    previous: dict[str, dict[str, Any]] = {}
    parents: dict[str, bool] = {}
    injected: dict[str, str] = {}
    for path, value in desired.items():
        key = _path_key(path)
        current = _get_path(original, path, _MISSING)
        previous[key] = {
            "present": current is not _MISSING,
            "value": None if current is _MISSING else copy.deepcopy(current),
        }
        injected[key] = value
        for index in range(1, len(path)):
            parent = path[:index]
            parent_key = _path_key(parent)
            if parent_key not in parents:
                existed = _get_path(original, parent, _MISSING)
                parents[parent_key] = isinstance(existed, dict)
    return {
        "version": _STATE_VERSION,
        "injected": injected,
        "previous": previous,
        "parents": parents,
    }


def _load_injection_state(config_dir: Path) -> dict[str, Any] | None:
    state_path = _state_path(config_dir)
    if not state_path.exists() and not state_path.is_symlink():
        return None
    try:
        _assert_safe_path(config_dir, state_path)
    except ValidationError:
        logger.warning("拒绝读取软链/越界形式的 Orca 能力平面状态 path=%s", state_path)
        return None
    payload = safe_files.read_managed_json(state_path, label="Orca 能力平面状态")
    if not isinstance(payload, dict) or payload.get("version") != _STATE_VERSION:
        logger.warning("Orca 能力平面状态无效 path=%s", state_path)
        return None
    return payload


def _resolve_owner(config_dir: Path, uid: int | None, gid: int | None) -> tuple[int, int]:
    if uid is not None and gid is not None:
        return uid, gid
    try:
        info = config_dir.stat()
        return int(info.st_uid), int(info.st_gid)
    except OSError:
        return os.geteuid(), os.getegid()


def restore_orca_capability_injection(
    config_dir: Path,
    *,
    uid: int | None = None,
    gid: int | None = None,
) -> None:
    """恢复注入前设置并清理 Orca 托管注入文件；无状态时只清残留文件。"""
    config_dir = Path(config_dir)
    if not config_dir.exists():
        return
    resolved_uid, resolved_gid = _resolve_owner(config_dir, uid, gid)
    state = _load_injection_state(config_dir)
    if not state:
        if _capability_dir(config_dir).exists() or _capability_dir(config_dir).is_symlink():
            _remove_capability_tree(config_dir)
        return
    injected = state.get("injected")
    previous = state.get("previous")
    parents = state.get("parents")
    if not isinstance(injected, dict) or not isinstance(previous, dict):
        logger.warning("Orca 能力平面状态字段缺失 config_dir=%s", config_dir)
        _remove_capability_tree(config_dir)
        return
    store = _read_storage(config_dir)
    current = copy.deepcopy(store.settings)
    restored = copy.deepcopy(current)
    changed = False
    for key, value in injected.items():
        path = _path_from_key(key)
        if not path:
            continue
        current_value = _get_path(current, path, _MISSING)
        if current_value != value:
            logger.warning(
                "Orca 设置 %s 已被修改或缺失，保留当前值并跳过恢复", key
            )
            continue
        entry = previous.get(key)
        if isinstance(entry, dict) and entry.get("present"):
            _set_path(restored, path, entry.get("value"))
        else:
            _delete_path(restored, path)
        changed = True
    if changed and isinstance(parents, dict):
        for parent_key, existed in sorted(
            parents.items(), key=lambda item: -len(item[0].split("."))
        ):
            if existed:
                continue
            parent_path = _path_from_key(parent_key)
            parent_value = _get_path(restored, parent_path, _MISSING)
            if parent_value == {}:
                _delete_path(restored, parent_path)
    if changed and restored != current:
        _write_storage(
            config_dir, store, restored, uid=resolved_uid, gid=resolved_gid
        )
    _remove_capability_tree(config_dir)
    logger.info("Orca 能力平面注入已清理 config_dir=%s", config_dir)


def apply_orca_capability_injection(
    *,
    config_dir: Path,
    identity: LinuxIdentity,
    profile_key: str,
    mcp_url: str,
    capability_token: str,
) -> dict[str, str]:
    """把能力平面写入 Orca 对 pi/dsh/opencode 的启动配置；返回注入的配置路径。"""
    config_dir = Path(config_dir)
    profile_key = str(profile_key or "").strip()
    if not profile_key or not capability_token:
        raise ValidationError("Orca 能力平面注入缺少 profile_key 或 capability")
    if not mcp_url:
        raise ValidationError("Orca 能力平面注入缺少 MCP 地址")
    # 先撤销上一次注入，确保切换 Profile/重启时用户设置与文件从干净状态重建。
    restore_orca_capability_injection(
        config_dir, uid=identity.uid, gid=identity.gid
    )
    capability_dir = _capability_dir(config_dir)
    _ensure_safe_dir(
        config_dir, capability_dir, uid=identity.uid, gid=identity.gid, mode=0o700
    )
    store = _read_storage(config_dir)
    original = copy.deepcopy(store.settings)

    pi_source = _get_path(original, _PI_SETTING_PATH, _MISSING)
    if not isinstance(pi_source, str) or not pi_source.strip():
        pi_source = str(identity.home / ".pi" / "agent")
    pi_dir = _prepare_pi_files(
        config_dir=config_dir,
        capability_dir=capability_dir,
        identity=identity,
        source_dir=Path(pi_source),
        profile_key=profile_key,
        mcp_url=mcp_url,
    )

    opencode_source = _get_path(original, _OPENCODE_SETTING_PATH, _MISSING)
    opencode_file = _prepare_opencode_files(
        config_dir=config_dir,
        capability_dir=capability_dir,
        identity=identity,
        source_config=opencode_source if isinstance(opencode_source, str) else "",
        profile_key=profile_key,
        mcp_url=mcp_url,
    )

    dsh_source = _get_path(original, _DSH_SETTINGS_PATH, _MISSING)
    dsh_command = _prepare_dsh_files(
        config_dir=config_dir,
        capability_dir=capability_dir,
        identity=identity,
        source_override=dsh_source if isinstance(dsh_source, str) else "",
        profile_key=profile_key,
        mcp_url=mcp_url,
        capability_token=capability_token,
    )

    desired: dict[tuple[str, ...], str] = {
        _PI_SETTING_PATH: str(pi_dir),
        _OPENCODE_SETTING_PATH: str(opencode_file),
    }
    if dsh_command is not None:
        desired[_DSH_SETTINGS_PATH] = dsh_command
    state = _state_payload(original=original, desired=desired)
    new_settings = copy.deepcopy(original)
    for path, value in desired.items():
        _set_path(new_settings, path, value)
    state_path = _state_path(config_dir)
    safe_files.write_managed_json_atomic(
        state_path,
        state,
        uid=identity.uid,
        gid=identity.gid,
        label="Orca 能力平面状态",
    )
    _tighten_file(state_path, identity.uid, identity.gid)
    try:
        _write_storage(
            config_dir,
            store,
            new_settings,
            uid=identity.uid,
            gid=identity.gid,
        )
    except Exception:
        # 配置库事务未提交时不会留下半成品；移除状态与配置文件，保留原设置。
        _remove_capability_tree(config_dir)
        raise
    logger.info(
        "Orca 能力平面注入完成 config_dir=%s profile=%s pi=%s opencode=%s dsh=%s",
        config_dir,
        profile_key,
        pi_dir,
        opencode_file,
        "yes" if dsh_command is not None else "skipped",
    )
    return {
        "pi_config_dir": str(pi_dir),
        "opencode_config": str(opencode_file),
        "dsh_command": dsh_command or "",
    }
