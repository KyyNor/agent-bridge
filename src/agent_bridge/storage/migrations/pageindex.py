"""PageIndex 后端移除后的一次性升级清理。

PageIndex 后端已从代码与依赖中删除。旧版本升级时，启动期在服务就绪前执行
本迁移：删除所有 PageIndex 后端配置及其关联数据，并安全清理
``data/backend/pageindex`` 工作区目录。迁移以 ``data_retention_meta`` 中的
``remove_pageindex_v1`` marker 守卫，重复执行幂等；只清理 PageIndex 相关
数据，不影响其它后端、知识库本身、文档与原始归档。

清理语义约定：
- 仅对当前仍为 PageIndex 的 backend slug（以及没有 backends 行的孤儿
  PageIndex target slug）执行按 slug 的关联清理与引用清空。
- 当前属于 RagFlow/Weknora/Mock 等非 PageIndex 后端的 slug，即使历史
  ``backend_targets.backend_type`` 残留 ``pageindex``，也只修复该 target 的
  ``backend_type``，不删除其同步状态、目录映射、知识库默认后端或 Profile
  检索后端引用。
- 指向已不存在 backend/target 行的孤儿引用无法判断是否源于 PageIndex，
  不猜测清理；运行时按现有回落逻辑处理，必要时由管理员手工修正。
- 磁盘清理通过目录 fd + ``O_NOFOLLOW`` 逐级打开，不跟随软链；被拒绝
  （软链/非普通条目/越界）或发生删除错误时不写 marker，下次启动重试。
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path
from typing import Any

from agent_bridge.core.config import AgentBridgePaths
from agent_bridge.storage.migrations.schema import ensure_data_retention_meta

logger = logging.getLogger(__name__)

PAGEINDEX_CLEANUP_MARKER = "remove_pageindex_v1"
_PAGEINDEX_BACKEND_TYPE = "pageindex"
_SLUG_TABLES = (
    ("backend_folder_mappings", "backend_slug"),
    ("sync_jobs", "backend_slug"),
    ("sync_states", "backend_slug"),
)


def _marker_done(store: Any) -> bool:
    with store.connect() as conn:
        ensure_data_retention_meta(conn)
        row = conn.execute(
            "SELECT value FROM data_retention_meta WHERE key = ?",
            (PAGEINDEX_CLEANUP_MARKER,),
        ).fetchone()
    return row is not None


def _write_marker(store: Any) -> None:
    with store.connect() as conn:
        ensure_data_retention_meta(conn)
        conn.execute(
            """
            INSERT INTO data_retention_meta (key, value, updated_at)
            VALUES (?, 'done', CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (PAGEINDEX_CLEANUP_MARKER,),
        )


def _cleanup_database(store: Any) -> dict[str, int]:
    """删除全部 PageIndex 后端配置与引用；只动 PageIndex 相关行/字段。"""
    counts = {
        "backends": 0,
        "backend_targets": 0,
        "backend_targets_repaired": 0,
        "backend_folder_mappings": 0,
        "sync_jobs": 0,
        "sync_states": 0,
        "knowledge_bases_default_cleared": 0,
        "profile_resource_rules_cleared": 0,
    }
    with store.transaction() as conn:
        current_backends = {
            str(row["slug"]): str(row["backend_type"] or "").strip().lower()
            for row in conn.execute("SELECT slug, backend_type FROM backends")
        }
        current_pageindex_slugs = sorted(
            slug
            for slug, backend_type in current_backends.items()
            if backend_type == _PAGEINDEX_BACKEND_TYPE
        )
        non_pageindex_slugs = sorted(
            slug
            for slug, backend_type in current_backends.items()
            if backend_type != _PAGEINDEX_BACKEND_TYPE
        )
        target_pageindex_slugs = {
            str(row["slug"])
            for row in conn.execute(
                "SELECT DISTINCT slug FROM backend_targets WHERE lower(trim(backend_type)) = ?",
                (_PAGEINDEX_BACKEND_TYPE,),
            )
            if row["slug"]
        }
        all_backend_slugs = set(current_backends)
        orphan_pageindex_slugs = sorted(
            slug for slug in target_pageindex_slugs if slug not in all_backend_slugs
        )
        cleanup_slugs = sorted(set(current_pageindex_slugs) | set(orphan_pageindex_slugs))

        # 当前已是非 PageIndex 后端的 slug：只修复残留的 pageindex target 类型，
        # 绝不按该 slug 清理当前后端的同步数据或引用。
        if non_pageindex_slugs:
            placeholders = ", ".join("?" for _ in non_pageindex_slugs)
            cursor = conn.execute(
                f"""
                UPDATE backend_targets
                SET backend_type = (
                  SELECT backends.backend_type
                  FROM backends
                  WHERE backends.slug = backend_targets.slug
                ),
                    updated_at = CURRENT_TIMESTAMP
                WHERE lower(trim(backend_type)) = ?
                  AND slug IN ({placeholders})
                """,
                (_PAGEINDEX_BACKEND_TYPE, *non_pageindex_slugs),
            )
            counts["backend_targets_repaired"] = max(cursor.rowcount, 0)

        cursor = conn.execute(
            "DELETE FROM backends WHERE lower(trim(backend_type)) = ?",
            (_PAGEINDEX_BACKEND_TYPE,),
        )
        counts["backends"] = max(cursor.rowcount, 0)

        if cleanup_slugs:
            placeholders = ", ".join("?" for _ in cleanup_slugs)
            cursor = conn.execute(
                f"DELETE FROM backend_targets WHERE slug IN ({placeholders})",
                cleanup_slugs,
            )
            counts["backend_targets"] = max(cursor.rowcount, 0)
            for table, column in _SLUG_TABLES:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
                    cleanup_slugs,
                )
                counts[table] = max(cursor.rowcount, 0)
            cursor = conn.execute(
                f"""
                UPDATE knowledge_bases
                SET default_backend_slug = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE default_backend_slug IN ({placeholders})
                """,
                cleanup_slugs,
            )
            counts["knowledge_bases_default_cleared"] = max(cursor.rowcount, 0)
            cursor = conn.execute(
                f"""
                UPDATE profile_resource_rules
                SET retrieval_backend_slug = NULL
                WHERE retrieval_backend_slug IN ({placeholders})
                """,
                cleanup_slugs,
            )
            counts["profile_resource_rules_cleared"] = max(cursor.rowcount, 0)
    return counts


def _remove_directory_fd(dir_fd: int, directory: Path, stats: dict[str, Any]) -> bool:
    """基于目录 fd 递归删除；任何一步都不跟随软链。"""
    try:
        names = os.listdir(dir_fd)
    except OSError as exc:
        logger.warning("PageIndex 数据目录读取失败 path=%s 原因=%s", directory, exc)
        stats["errors"] += 1
        return False
    clean = True
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    for name in names:
        child = directory / name
        try:
            entry_stat = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("PageIndex 数据条目状态读取失败 path=%s 原因=%s", child, exc)
            stats["errors"] += 1
            clean = False
            continue
        mode = entry_stat.st_mode
        try:
            if stat.S_ISLNK(mode):
                # 只移除软链本身，绝不跟随目标。
                os.unlink(name, dir_fd=dir_fd)
                stats["symlinks"] += 1
            elif stat.S_ISDIR(mode):
                try:
                    child_fd = os.open(name, dir_flags | nofollow, dir_fd=dir_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        logger.warning("PageIndex 数据条目为软链或非目录，拒绝进入 path=%s", child)
                        stats["refused"] += 1
                    else:
                        logger.warning("PageIndex 数据子目录打开失败 path=%s 原因=%s", child, exc)
                        stats["errors"] += 1
                    clean = False
                    continue
                try:
                    child_clean = _remove_directory_fd(child_fd, child, stats)
                finally:
                    os.close(child_fd)
                if child_clean:
                    try:
                        os.rmdir(name, dir_fd=dir_fd)
                        stats["directories"] += 1
                    except OSError as exc:
                        logger.warning("PageIndex 数据子目录删除失败 path=%s 原因=%s", child, exc)
                        stats["errors"] += 1
                        clean = False
                else:
                    clean = False
            elif stat.S_ISREG(mode):
                os.unlink(name, dir_fd=dir_fd)
                stats["files"] += 1
            else:
                logger.warning("PageIndex 数据目录含非普通条目，已跳过 path=%s", child)
                stats["refused"] += 1
                clean = False
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("PageIndex 数据条目删除失败 path=%s 原因=%s", child, exc)
            stats["errors"] += 1
            clean = False
    return clean


def _cleanup_disk(paths: AgentBridgePaths) -> dict[str, Any]:
    """安全删除 ``data/backend/pageindex``；不跟随软链、不越出数据目录。"""
    root = paths.data_dir / "backend" / "pageindex"
    stats: dict[str, Any] = {
        "path": str(root),
        "files": 0,
        "directories": 0,
        "symlinks": 0,
        "refused": 0,
        "errors": 0,
    }
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        data_fd = os.open(paths.data_dir, dir_flags)
    except FileNotFoundError:
        return stats
    except OSError as exc:
        logger.warning("PageIndex 数据根目录打开失败 path=%s 原因=%s", paths.data_dir, exc)
        stats["errors"] += 1
        return stats

    try:
        try:
            backend_fd = os.open("backend", dir_flags | nofollow, dir_fd=data_fd)
        except FileNotFoundError:
            return stats
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                logger.warning("PageIndex 上级目录为软链或非目录，拒绝清理 path=%s", root)
                stats["refused"] += 1
            else:
                logger.warning("PageIndex 上级目录打开失败 path=%s 原因=%s", root.parent, exc)
                stats["errors"] += 1
            return stats

        try:
            try:
                root_stat = os.stat("pageindex", dir_fd=backend_fd, follow_symlinks=False)
            except FileNotFoundError:
                return stats
            except OSError as exc:
                logger.warning("PageIndex 数据路径状态读取失败 path=%s 原因=%s", root, exc)
                stats["errors"] += 1
                return stats

            if stat.S_ISLNK(root_stat.st_mode):
                logger.warning("PageIndex 数据路径为软链，拒绝跟随清理 path=%s", root)
                stats["refused"] += 1
                return stats
            if stat.S_ISREG(root_stat.st_mode):
                # 已在无软链的受管 backend 目录 fd 内，安全删除该普通文件。
                try:
                    os.unlink("pageindex", dir_fd=backend_fd)
                    stats["files"] += 1
                except OSError as exc:
                    logger.warning("PageIndex 数据文件删除失败 path=%s 原因=%s", root, exc)
                    stats["errors"] += 1
                return stats
            if not stat.S_ISDIR(root_stat.st_mode):
                logger.warning("PageIndex 数据路径不是普通目录或文件，已跳过 path=%s", root)
                stats["refused"] += 1
                return stats

            try:
                root_fd = os.open("pageindex", dir_flags | nofollow, dir_fd=backend_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    logger.warning("PageIndex 数据路径为软链或非目录，拒绝清理 path=%s", root)
                    stats["refused"] += 1
                else:
                    logger.warning("PageIndex 数据目录打开失败 path=%s 原因=%s", root, exc)
                    stats["errors"] += 1
                return stats
            try:
                clean = _remove_directory_fd(root_fd, root, stats)
            finally:
                os.close(root_fd)
            if clean:
                try:
                    os.rmdir("pageindex", dir_fd=backend_fd)
                    stats["directories"] += 1
                except OSError as exc:
                    logger.warning("PageIndex 数据目录删除失败 path=%s 原因=%s", root, exc)
                    stats["errors"] += 1
            return stats
        finally:
            os.close(backend_fd)
    finally:
        os.close(data_fd)


def remove_pageindex_data(paths: AgentBridgePaths, store: Any) -> dict[str, Any]:
    """一次性清理存量 PageIndex 数据库与磁盘数据；由启动装配在服务就绪前调用。"""
    if _marker_done(store):
        return {"skipped": "marker_done"}

    db_counts = _cleanup_database(store)
    disk_counts = _cleanup_disk(paths)
    summary: dict[str, Any] = {"db": db_counts, "disk": disk_counts}

    # 被拒绝（软链/非普通条目）或删除出错都视为未完成：不写 marker，下次启动重试；
    # 数据库清理本身幂等，已删除的磁盘条目重跑时也会被跳过。
    if disk_counts["errors"] or disk_counts["refused"]:
        summary["marker_written"] = False
        logger.warning(
            "PageIndex 磁盘数据清理未完成，保留 marker 以便下次启动重试 "
            "目录=%s 文件=%d 软链=%d 拒绝=%d 错误=%d",
            disk_counts["path"],
            disk_counts["files"],
            disk_counts["symlinks"],
            disk_counts["refused"],
            disk_counts["errors"],
        )
        return summary

    _write_marker(store)
    summary["marker_written"] = True
    logger.info(
        "PageIndex 已移除：一次性数据清理完成 后端=%d 目标=%d 修复目标=%d 目录映射=%d "
        "同步任务=%d 同步状态=%d 知识库默认后端=%d Profile规则=%d 目录=%d 文件=%d "
        "软链=%d 拒绝=%d marker=%s",
        db_counts["backends"],
        db_counts["backend_targets"],
        db_counts["backend_targets_repaired"],
        db_counts["backend_folder_mappings"],
        db_counts["sync_jobs"],
        db_counts["sync_states"],
        db_counts["knowledge_bases_default_cleared"],
        db_counts["profile_resource_rules_cleared"],
        disk_counts["directories"],
        disk_counts["files"],
        disk_counts["symlinks"],
        disk_counts["refused"],
        PAGEINDEX_CLEANUP_MARKER,
    )
    return summary
