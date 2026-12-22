"""PageIndex 后端移除后的一次性升级清理。

PageIndex 后端已从代码与依赖中删除。旧版本升级时，启动期在服务就绪前执行
本迁移：删除所有 PageIndex 后端配置及其关联数据，并安全清理
``data/backend/pageindex`` 工作区目录。迁移以 ``data_retention_meta`` 中的
``remove_pageindex_v1`` marker 守卫，重复执行幂等；只清理 PageIndex 相关
数据，不影响其它后端、知识库本身、文档与原始归档。
"""

from __future__ import annotations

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
        "backend_folder_mappings": 0,
        "sync_jobs": 0,
        "sync_states": 0,
        "knowledge_bases_default_cleared": 0,
        "profile_resource_rules_cleared": 0,
    }
    with store.transaction() as conn:
        rows = conn.execute(
            """
            SELECT slug FROM backends
            WHERE lower(trim(backend_type)) = ?
            UNION
            SELECT slug FROM backend_targets
            WHERE lower(trim(backend_type)) = ?
            """,
            (_PAGEINDEX_BACKEND_TYPE, _PAGEINDEX_BACKEND_TYPE),
        ).fetchall()
        slugs = sorted({str(row[0]) for row in rows if row[0]})

        cursor = conn.execute(
            "DELETE FROM backends WHERE lower(trim(backend_type)) = ?",
            (_PAGEINDEX_BACKEND_TYPE,),
        )
        counts["backends"] = max(cursor.rowcount, 0)
        cursor = conn.execute(
            "DELETE FROM backend_targets WHERE lower(trim(backend_type)) = ?",
            (_PAGEINDEX_BACKEND_TYPE,),
        )
        counts["backend_targets"] = max(cursor.rowcount, 0)

        if slugs:
            placeholders = ", ".join("?" for _ in slugs)
            cursor = conn.execute(
                f"DELETE FROM backend_targets WHERE slug IN ({placeholders})",
                slugs,
            )
            counts["backend_targets"] += max(cursor.rowcount, 0)
            for table, column in _SLUG_TABLES:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
                    slugs,
                )
                counts[table] = max(cursor.rowcount, 0)
            cursor = conn.execute(
                f"""
                UPDATE knowledge_bases
                SET default_backend_slug = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE default_backend_slug IN ({placeholders})
                """,
                slugs,
            )
            counts["knowledge_bases_default_cleared"] = max(cursor.rowcount, 0)
            cursor = conn.execute(
                f"""
                UPDATE profile_resource_rules
                SET retrieval_backend_slug = NULL
                WHERE retrieval_backend_slug IN ({placeholders})
                """,
                slugs,
            )
            counts["profile_resource_rules_cleared"] = max(cursor.rowcount, 0)
    return counts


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
    try:
        root_stat = os.lstat(root)
    except FileNotFoundError:
        return stats
    except OSError as exc:
        logger.warning("PageIndex 数据目录状态读取失败 path=%s 原因=%s", root, exc)
        stats["errors"] += 1
        return stats

    if stat.S_ISLNK(root_stat.st_mode):
        logger.warning("PageIndex 数据目录为软链，拒绝跟随清理 path=%s", root)
        stats["refused"] += 1
        return stats
    if not stat.S_ISDIR(root_stat.st_mode):
        if stat.S_ISREG(root_stat.st_mode):
            try:
                os.unlink(root)
                stats["files"] += 1
            except OSError as exc:
                logger.warning("PageIndex 数据文件删除失败 path=%s 原因=%s", root, exc)
                stats["errors"] += 1
        else:
            logger.warning("PageIndex 数据路径不是普通目录，已跳过 path=%s", root)
            stats["refused"] += 1
        return stats

    if root.parent.is_symlink():
        logger.warning("PageIndex 上级目录为软链，拒绝清理 path=%s", root)
        stats["refused"] += 1
        return stats
    try:
        resolved_root = root.resolve(strict=False)
        resolved_data = paths.data_dir.resolve(strict=False)
    except OSError as exc:
        logger.warning("PageIndex 数据目录解析失败 path=%s 原因=%s", root, exc)
        stats["errors"] += 1
        return stats
    if resolved_root == resolved_data or not resolved_root.is_relative_to(resolved_data):
        logger.warning("PageIndex 数据目录越出数据根目录，拒绝清理 path=%s", root)
        stats["refused"] += 1
        return stats

    def _remove_directory(directory: Path) -> bool:
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            logger.warning("PageIndex 数据目录读取失败 path=%s 原因=%s", directory, exc)
            stats["errors"] += 1
            return False
        clean = True
        for entry in entries:
            child = Path(entry.path)
            try:
                if entry.is_symlink():
                    # 只移除软链本身，绝不跟随目标。
                    os.unlink(child)
                    stats["symlinks"] += 1
                elif entry.is_dir(follow_symlinks=False):
                    if not _remove_directory(child):
                        clean = False
                elif entry.is_file(follow_symlinks=False):
                    os.unlink(child)
                    stats["files"] += 1
                else:
                    logger.warning("PageIndex 数据目录含非普通条目，已跳过 path=%s", child)
                    stats["refused"] += 1
                    clean = False
            except OSError as exc:
                logger.warning("PageIndex 数据条目删除失败 path=%s 原因=%s", child, exc)
                stats["errors"] += 1
                clean = False
        if clean:
            try:
                os.rmdir(directory)
                stats["directories"] += 1
            except OSError as exc:
                logger.warning("PageIndex 数据目录删除失败 path=%s 原因=%s", directory, exc)
                stats["errors"] += 1
                clean = False
        return clean

    _remove_directory(root)
    return stats


def remove_pageindex_data(paths: AgentBridgePaths, store: Any) -> dict[str, Any]:
    """一次性清理存量 PageIndex 数据库与磁盘数据；由启动装配在服务就绪前调用。"""
    if _marker_done(store):
        return {"skipped": "marker_done"}

    db_counts = _cleanup_database(store)
    disk_counts = _cleanup_disk(paths)
    summary: dict[str, Any] = {"db": db_counts, "disk": disk_counts}

    if disk_counts["errors"]:
        # 不写 marker，下次启动重试；数据库清理本身幂等。
        summary["marker_written"] = False
        logger.warning(
            "PageIndex 磁盘数据清理未完全成功，保留 marker 以便下次启动重试 "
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
        "PageIndex 已移除：一次性数据清理完成 后端=%d 目标=%d 目录映射=%d 同步任务=%d "
        "同步状态=%d 知识库默认后端=%d Profile规则=%d 目录=%d 文件=%d 软链=%d 拒绝=%d marker=%s",
        db_counts["backends"],
        db_counts["backend_targets"],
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
