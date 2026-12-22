"""Orca Profile 设置库的安全读写。

Orca 把全局设置保存在 ``<ORCA_USER_DATA_PATH>/profiles/<active>/profile-state.db``
的 ``profile_state_documents``（``domain=settings``）文档里，旧版 Profile 则是
``orca-data.json``。本模块只负责：

- 托管路径（Orca 配置目录之内）的逐段无软链校验、目录准备与文件权限收紧；
- 按 Orca 的 v3 schema / 修订号 / 内容哈希读写设置文档；
- 对 SQLite 主库与 ``-wal`` / ``-shm`` / ``-journal`` 全部拒绝软链，并用
  ``O_NOFOLLOW`` 文件描述符收紧权限，避免 root 跟随用户预置软链提权。

用户可写配置路径（Pi / OpenCode / DSH 的源目录或文件）的边界校验在
:mod:`agent_bridge.agent_workspace.orca_harness` 中完成，这里只处理
Agent Bridge 自己拥有的 Orca 托管目录。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent_bridge.agent_workspace import safe_files
from agent_bridge.core.domain import ValidationError

logger = logging.getLogger(__name__)

DEFAULT_PROFILE_ID = "local-default"
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

MANAGED_DIR_NAME = ".agent-bridge"
CAPABILITY_DIR_NAME = "capability"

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


@dataclass(frozen=True)
class SettingsStore:
    kind: str  # "db" | "json" | "new"
    path: Path
    profile_id: str
    settings: dict[str, Any]
    revision: int
    root: dict[str, Any] | None = None


# -- 托管路径与文件安全工具 --


def capability_dir(config_dir: Path) -> Path:
    return config_dir / MANAGED_DIR_NAME / CAPABILITY_DIR_NAME


def managed_root(config_dir: Path) -> Path:
    return config_dir / MANAGED_DIR_NAME


def assert_safe_managed_path(root: Path, path: Path) -> None:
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


def ensure_safe_managed_dir(
    root: Path, path: Path, *, uid: int, gid: int, mode: int = 0o700
) -> Path:
    """在 Agent Bridge 拥有的 Orca 配置目录内创建目录并归属目标用户。

    只用于 ``config_dir`` 之内的托管路径；绝不对用户源配置目录调用。
    """
    assert_safe_managed_path(root, path)
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        current.mkdir(exist_ok=True)
        try:
            current.chmod(mode)
        except OSError:
            logger.warning("Orca 托管目录 chmod 失败 path=%s", current)
        _chown_path_quietly(current, uid, gid)
    return path


def _chown_path_quietly(path: Path, uid: int, gid: int) -> None:
    if os.geteuid() != 0 or uid == os.geteuid():
        return
    try:
        os.chown(path, uid, gid)
    except OSError as exc:
        logger.warning("Orca 托管路径 chown 失败 path=%s uid=%s 原因=%s", path, uid, exc)


def tighten_file_nofollow(path: Path, uid: int, gid: int, *, mode: int = 0o600) -> None:
    """用 ``O_NOFOLLOW`` 文件描述符收紧托管文件权限与归属。

    文件缺失或已被替换成软链/非普通文件时只记 warning，绝不跟随软链。
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Orca 托管文件不可安全打开 path=%s 原因=%s", path, exc)
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            logger.warning("拒绝收紧非普通文件 path=%s", path)
            return
        try:
            os.fchmod(fd, mode)
        except OSError as exc:
            logger.warning("Orca 托管文件 fchmod 失败 path=%s 原因=%s", path, exc)
        if os.geteuid() == 0 and uid != os.geteuid():
            try:
                os.fchown(fd, uid, gid)
            except OSError as exc:
                logger.warning(
                    "Orca 托管文件 fchown 失败 path=%s uid=%s 原因=%s",
                    path,
                    uid,
                    exc,
                )
    finally:
        os.close(fd)


def remove_tree(path: Path) -> None:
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
        remove_tree(child)
    try:
        path.rmdir()
    except OSError as exc:
        logger.warning("Orca 托管目录删除失败 path=%s 原因=%s", path, exc)


def remove_capability_tree(config_dir: Path) -> None:
    capability = capability_dir(config_dir)
    try:
        assert_safe_managed_path(config_dir, capability)
    except ValidationError:
        logger.warning("拒绝清理越界/软链的 Orca 托管目录 path=%s", capability)
        return
    remove_tree(capability)
    try:
        managed_root(config_dir).rmdir()
    except OSError:
        pass


# -- Profile 存储定位与读写 --


def active_profile_id(config_dir: Path) -> str:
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


def _sqlite_sidecar_paths(db_path: Path) -> tuple[Path, Path, Path, Path]:
    base = str(db_path)
    return (
        db_path,
        Path(base + "-wal"),
        Path(base + "-shm"),
        Path(base + "-journal"),
    )


def assert_sqlite_sidecars_safe(db_path: Path) -> None:
    """SQLite 打开前后检查主库与全部 sidecar：拒绝软链与非普通文件。"""
    for candidate in _sqlite_sidecar_paths(db_path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValidationError(f"Orca 配置数据库文件不能是软链：{candidate}")
        if not stat.S_ISREG(info.st_mode):
            raise ValidationError(f"Orca 配置数据库路径不是普通文件：{candidate}")


def _tighten_sqlite_files(db_path: Path, uid: int, gid: int) -> None:
    for candidate in _sqlite_sidecar_paths(db_path):
        tighten_file_nofollow(candidate, uid, gid)


def _sqlite_uri(db_path: Path, *, mode: str) -> str:
    # URI 的 nofollow=1 对应 SQLITE_OPEN_NOFOLLOW：主库是软链时直接拒绝打开。
    return f"file:{quote(str(db_path))}?mode={mode}&nofollow=1"


def _read_settings_db(db_path: Path, profile_id: str) -> tuple[dict[str, Any], int]:
    assert_sqlite_sidecars_safe(db_path)
    try:
        conn = sqlite3.connect(_sqlite_uri(db_path, mode="ro"), uri=True, timeout=5.0)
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


def _read_json_store(
    config_dir: Path, legacy_path: Path, profile_id: str
) -> SettingsStore:
    assert_safe_managed_path(config_dir, legacy_path)
    if legacy_path.is_symlink():
        raise ValidationError(f"Orca 旧版配置不能是软链：{legacy_path}")
    root = safe_files.read_managed_json(legacy_path, label="Orca 旧版配置")
    stored = root.get("settings") if isinstance(root, dict) else None
    settings = stored if isinstance(stored, dict) else {}
    return SettingsStore(
        "json", legacy_path, profile_id, copy_settings(settings), 0, root
    )


def copy_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """深拷贝纯 JSON 设置对象，避免调用方共享可变引用。"""
    return json.loads(json.dumps(settings, ensure_ascii=False))


def read_storage(
    config_dir: Path,
    *,
    profile_id: str | None = None,
    store_kind: str | None = None,
) -> SettingsStore:
    """读取指定 Profile 的设置存储。

    不传 ``profile_id``/``store_kind`` 时按当前 active profile 探测；
    ``restore`` 必须传入注入时记录的精确值，避免运行期间切换 Orca Profile
    导致恢复写错配置库。
    """
    if profile_id is not None:
        if not _PROFILE_ID_RE.fullmatch(profile_id):
            raise ValidationError(f"Orca Profile ID 非法：{profile_id!r}")
        if store_kind not in {"db", "json"}:
            raise ValidationError(f"Orca 存储类型非法：{store_kind!r}")
        profile_dir = config_dir / "profiles" / profile_id
        db_path = profile_dir / "profile-state.db"
        legacy_path = profile_dir / "orca-data.json"
        if store_kind == "json":
            assert_safe_managed_path(config_dir, legacy_path)
            if not legacy_path.exists() and not legacy_path.is_symlink():
                raise ValidationError(f"Orca 注入记录的旧版配置已不存在：{legacy_path}")
            return _read_json_store(config_dir, legacy_path, profile_id)
        assert_safe_managed_path(config_dir, db_path)
        if not db_path.exists() and not db_path.is_symlink():
            raise ValidationError(f"Orca 注入记录的配置数据库已不存在：{db_path}")
        if db_path.is_symlink():
            raise ValidationError(f"Orca 配置数据库不能是软链：{db_path}")
        settings, revision = _read_settings_db(db_path, profile_id)
        return SettingsStore("db", db_path, profile_id, settings, revision)

    active_id = active_profile_id(config_dir)
    profile_dir = config_dir / "profiles" / active_id
    db_path = profile_dir / "profile-state.db"
    legacy_path = profile_dir / "orca-data.json"
    if db_path.exists() or db_path.is_symlink():
        if db_path.is_symlink():
            raise ValidationError(f"Orca 配置数据库不能是软链：{db_path}")
        assert_safe_managed_path(config_dir, db_path)
        settings, revision = _read_settings_db(db_path, active_id)
        return SettingsStore("db", db_path, active_id, settings, revision)
    if legacy_path.exists() or legacy_path.is_symlink():
        assert_safe_managed_path(config_dir, legacy_path)
        return _read_json_store(config_dir, legacy_path, active_id)
    assert_safe_managed_path(config_dir, db_path)
    return SettingsStore("new", db_path, active_id, {}, 0)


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
    assert_safe_managed_path(config_dir, db_path)
    assert_sqlite_sidecars_safe(db_path)
    exists = db_path.exists()
    if not exists:
        _create_settings_db(
            config_dir, db_path, profile_id, payload, digest, uid=uid, gid=gid
        )
        return True
    try:
        conn = sqlite3.connect(_sqlite_uri(db_path, mode="rw"), uri=True, timeout=5.0)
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
    # 写入结束（SQLite 可能创建/改写了 sidecar）后再检查并拒绝软链，
    # 仅通过 O_NOFOLLOW fd 收紧权限，绝不跟随路径。
    assert_sqlite_sidecars_safe(db_path)
    _tighten_sqlite_files(db_path, uid, gid)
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
    parent = ensure_safe_managed_dir(
        config_dir, db_path.parent, uid=uid, gid=gid, mode=0o700
    )
    tmp = parent / f".{db_path.name}.agent-bridge-{secrets.token_hex(8)}.tmp"
    marker_path = Path(str(db_path) + ".authority")
    try:
        conn = sqlite3.connect(
            _sqlite_uri(tmp, mode="rwc"), uri=True, timeout=5.0
        )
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
        tighten_file_nofollow(tmp, uid, gid)
        assert_sqlite_sidecars_safe(db_path)
        os.replace(tmp, db_path)
        _tighten_sqlite_files(db_path, uid, gid)
        if safe_files.write_text_secure(
            marker_path,
            "sqlite\n",
            uid=uid,
            gid=gid,
            label="Orca profile authority marker",
        ):
            tighten_file_nofollow(marker_path, uid, gid)
    except (sqlite3.Error, OSError, ValidationError) as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError(f"Orca 配置数据库初始化失败：{db_path}") from exc


def write_storage(
    config_dir: Path,
    store: SettingsStore,
    settings: dict[str, Any],
    *,
    uid: int,
    gid: int,
) -> bool:
    if store.kind == "json":
        root = copy_settings(store.root) if isinstance(store.root, dict) else {}
        root["settings"] = settings
        safe_files.write_managed_json_atomic(
            store.path, root, uid=uid, gid=gid, label="Orca 旧版配置"
        )
        tighten_file_nofollow(store.path, uid, gid)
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
