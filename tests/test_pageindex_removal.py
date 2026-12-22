"""PageIndex 后端移除与升级一次性清理回归测试。"""

from __future__ import annotations

import os
from pathlib import Path

from agent_bridge.app.service import AgentBridgeService
from agent_bridge.core.config import AgentBridgePaths, ensure_directories
from agent_bridge.storage.migrations.pageindex import (
    PAGEINDEX_CLEANUP_MARKER,
    remove_pageindex_data,
)
from agent_bridge.storage.sqlite import SQLiteStore


def _seed_legacy_database(paths: AgentBridgePaths) -> dict[str, int]:
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()

    pi_kb = store.create_kb("legacy-pi", "Legacy Pi", "", created_by="root")
    keep_kb = store.create_kb("keep-kb", "Keep KB", "", created_by="root")
    store.upsert_backend(
        slug="pageindex-main",
        backend_type="pageindex",
        base_url="http://litellm.internal/v1",
        api_key="pageindex-secret",
    )
    store.upsert_backend(
        slug="ragflow-prod",
        backend_type="ragflow",
        base_url="http://ragflow.internal",
        api_key="ragflow-secret",
    )
    store.ensure_backend_target(pi_kb["id"], "pageindex-main", "pageindex")
    store.ensure_backend_target(keep_kb["id"], "pageindex-main", "pageindex")
    store.ensure_backend_target(keep_kb["id"], "orphan-pi", "pageindex")
    store.ensure_backend_target(keep_kb["id"], "ragflow-prod", "ragflow")
    store.update_kb_defaults(pi_kb["id"], "pageindex-main", None)
    store.update_kb_defaults(keep_kb["id"], "ragflow-prod", "agent-keep")

    with store.transaction() as conn:
        doc_id = int(
            conn.execute(
                "INSERT INTO documents (slug, title, owner_user) VALUES ('legacy-doc', 'Legacy Doc', 'root')"
            ).lastrowid
        )
        for kb in (pi_kb, keep_kb):
            conn.execute(
                "INSERT INTO document_kbs (doc_id, kb_id, added_by) VALUES (?, ?, 'root')",
                (doc_id, kb["id"]),
            )
        conn.execute(
            """
            INSERT INTO sync_jobs (doc_id, kb_id, backend_slug, operation, status)
            VALUES (?, ?, 'pageindex-main', 'create', 'pending')
            """,
            (doc_id, pi_kb["id"]),
        )
        conn.execute(
            """
            INSERT INTO sync_jobs (doc_id, kb_id, backend_slug, operation, status)
            VALUES (?, ?, 'ragflow-prod', 'create', 'pending')
            """,
            (doc_id, keep_kb["id"]),
        )
        conn.execute(
            """
            INSERT INTO sync_states (doc_id, kb_id, backend_slug, status)
            VALUES (?, ?, 'pageindex-main', 'synced')
            """,
            (doc_id, pi_kb["id"]),
        )
        conn.execute(
            """
            INSERT INTO sync_states (doc_id, kb_id, backend_slug, status)
            VALUES (?, ?, 'ragflow-prod', 'synced')
            """,
            (doc_id, keep_kb["id"]),
        )
        pi_folder_id = int(
            conn.execute(
                "SELECT id FROM knowledge_folders WHERE kb_id = ? AND parent_id IS NULL AND is_root = 1",
                (pi_kb["id"],),
            ).fetchone()[0]
        )
        keep_folder_id = int(
            conn.execute(
                "SELECT id FROM knowledge_folders WHERE kb_id = ? AND parent_id IS NULL AND is_root = 1",
                (keep_kb["id"],),
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO backend_folder_mappings
              (kb_id, backend_slug, folder_id, backend_folder_id, path_snapshot)
            VALUES (?, 'pageindex-main', ?, 'pi-folder', '/legacy')
            """,
            (pi_kb["id"], pi_folder_id),
        )
        conn.execute(
            """
            INSERT INTO backend_folder_mappings
              (kb_id, backend_slug, folder_id, backend_folder_id, path_snapshot)
            VALUES (?, 'ragflow-prod', ?, 'rf-folder', '/keep')
            """,
            (keep_kb["id"], keep_folder_id),
        )
        conn.execute(
            """
            INSERT INTO project_profiles (profile_key, name, created_by)
            VALUES ('dev', 'Dev', 'root')
            """
        )
        conn.execute(
            """
            INSERT INTO profile_resource_rules
              (profile_key, resource_type, resource_key, retrieval_backend_slug)
            VALUES ('dev', 'wiki_kb', 'legacy-pi', 'pageindex-main')
            """
        )
        conn.execute(
            """
            INSERT INTO profile_resource_rules
              (profile_key, resource_type, resource_key, retrieval_backend_slug)
            VALUES ('dev', 'wiki_kb', 'keep-kb', 'ragflow-prod')
            """
        )
    return {"pi_kb_id": int(pi_kb["id"]), "keep_kb_id": int(keep_kb["id"]), "doc_id": doc_id}


def test_upgrade_cleanup_removes_pageindex_and_preserves_other_data(wm_paths, tmp_path: Path) -> None:
    paths = wm_paths
    ensure_directories(paths)
    ids = _seed_legacy_database(paths)

    # 旧 server.toml 仍保留 pageindex 配置，不能阻止启动或被重新导入。
    paths.server_config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n\n'
        '[backends.pageindex-main]\nbackend_type = "pageindex"\n'
        'base_url = "http://litellm.internal/v1"\napi_key = "server-secret"\n',
        encoding="utf-8",
    )

    pageindex_root = paths.data_dir / "backend" / "pageindex"
    legacy_files = pageindex_root / "pageindex-main" / "workspace"
    legacy_files.mkdir(parents=True)
    (pageindex_root / "pageindex-main" / "kb.json").write_text("{}", encoding="utf-8")
    (pageindex_root / "pageindex-main" / "documents.json").write_text("{}", encoding="utf-8")
    (legacy_files / "index.bin").write_bytes(b"legacy")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep-me.txt"
    sentinel.write_text("do not delete", encoding="utf-8")
    (legacy_files / "outside-link").symlink_to(outside, target_is_directory=True)

    keep_backend_dir = paths.data_dir / "backend" / "ragflow-prod"
    keep_backend_dir.mkdir(parents=True)
    keep_backend_file = keep_backend_dir / "keep.bin"
    keep_backend_file.write_bytes(b"keep")
    archive_file = paths.archive_dir / "legacy-doc.pdf"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_bytes(b"original archive")

    # 服务启动时自动执行一次性升级清理，无需手工触发。
    service = AgentBridgeService.create(paths, {"root"})
    store = service.store
    assert service.registry is not None
    assert "pageindex-main" not in service.registry.list_slugs()
    assert "ragflow-prod" in service.registry.list_slugs()
    assert store.get_backend("pageindex-main") is None
    assert store.get_backend("ragflow-prod") is not None
    # 标记已写入后重复执行幂等跳过。
    assert remove_pageindex_data(paths, store) == {"skipped": "marker_done"}

    with store.connect() as conn:
        target_slugs = {
            (int(row["kb_id"]), row["slug"])
            for row in conn.execute("SELECT kb_id, slug FROM backend_targets")
        }
        assert all(slug not in {"pageindex-main", "orphan-pi"} for _, slug in target_slugs)
        assert (ids["keep_kb_id"], "ragflow-prod") in target_slugs
        assert conn.execute("SELECT count(*) FROM sync_jobs WHERE backend_slug = 'pageindex-main'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sync_states WHERE backend_slug = 'pageindex-main'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM backend_folder_mappings WHERE backend_slug = 'pageindex-main'"
        ).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sync_jobs WHERE backend_slug = 'ragflow-prod'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM sync_states WHERE backend_slug = 'ragflow-prod'").fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM backend_folder_mappings WHERE backend_slug = 'ragflow-prod'"
        ).fetchone()[0] == 1

        pi_kb = conn.execute(
            "SELECT default_backend_slug FROM knowledge_bases WHERE id = ?", (ids["pi_kb_id"],)
        ).fetchone()
        assert pi_kb is not None and pi_kb["default_backend_slug"] is None
        keep_kb = conn.execute(
            "SELECT default_backend_slug, default_agent_id FROM knowledge_bases WHERE id = ?",
            (ids["keep_kb_id"],),
        ).fetchone()
        assert keep_kb["default_backend_slug"] == "ragflow-prod"
        assert keep_kb["default_agent_id"] == "agent-keep"

        pi_rule = conn.execute(
            "SELECT retrieval_backend_slug FROM profile_resource_rules WHERE resource_key = 'legacy-pi'"
        ).fetchone()
        assert pi_rule is not None and pi_rule["retrieval_backend_slug"] is None
        keep_rule = conn.execute(
            "SELECT retrieval_backend_slug FROM profile_resource_rules WHERE resource_key = 'keep-kb'"
        ).fetchone()
        assert keep_rule["retrieval_backend_slug"] == "ragflow-prod"

        # 文档、知识库关联和原始归档保留。
        assert conn.execute("SELECT count(*) FROM documents WHERE id = ?", (ids["doc_id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM document_kbs WHERE doc_id = ?", (ids["doc_id"],)).fetchone()[0] == 2
        assert conn.execute(
            "SELECT value FROM data_retention_meta WHERE key = ?", (PAGEINDEX_CLEANUP_MARKER,)
        ).fetchone()["value"] == "done"

    assert not pageindex_root.exists()
    assert sentinel.exists() and sentinel.read_text(encoding="utf-8") == "do not delete"
    assert keep_backend_file.exists()
    assert archive_file.exists()



def test_upgrade_cleanup_is_triggered_by_service_startup(wm_paths) -> None:
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    store.upsert_backend(slug="pageindex-main", backend_type="pageindex", api_key="secret")
    kb = store.create_kb("legacy-pi", "Legacy Pi", "", created_by="root")
    store.ensure_backend_target(kb["id"], "pageindex-main", "pageindex")
    store.update_kb_defaults(kb["id"], "pageindex-main", None)
    pageindex_root = paths.data_dir / "backend" / "pageindex" / "pageindex-main"
    pageindex_root.mkdir(parents=True)
    (pageindex_root / "kb.json").write_text("{}", encoding="utf-8")

    service = AgentBridgeService.create(paths, {"root"})

    assert service.store.get_backend("pageindex-main") is None
    assert service.registry is not None and "pageindex-main" not in service.registry.list_slugs()
    assert service.store.get_kb_by_slug("legacy-pi")["default_backend_slug"] is None
    assert not pageindex_root.exists()
    assert service.store.list_backend_targets(kb["id"]) == []


def test_upgrade_cleanup_refuses_symlinked_pageindex_root(wm_paths, tmp_path: Path) -> None:
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    outside = tmp_path / "outside-pageindex"
    outside.mkdir()
    sentinel = outside / "kb.json"
    sentinel.write_text("outside", encoding="utf-8")
    pageindex_root = paths.data_dir / "backend" / "pageindex"
    pageindex_root.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, pageindex_root, target_is_directory=True)

    result = remove_pageindex_data(paths, store)

    assert result["disk"]["refused"] == 1
    assert result["marker_written"] is False
    assert pageindex_root.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "outside"
    # 拒绝清理时不写 marker，下次启动重试仍会再次识别并拒绝。
    second = remove_pageindex_data(paths, store)
    assert second.get("skipped") != "marker_done"
    assert second["disk"]["refused"] == 1
    with store.connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM data_retention_meta WHERE key = ?",
            (PAGEINDEX_CLEANUP_MARKER,),
        ).fetchone()[0] == 0


def test_upgrade_cleanup_refuses_symlinked_backend_parent_for_regular_file(
    wm_paths, tmp_path: Path
) -> None:
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    outside = tmp_path / "outside-backend"
    outside.mkdir()
    outside_file = outside / "pageindex"
    outside_file.write_text("outside file", encoding="utf-8")
    backend_dir = paths.data_dir / "backend"
    if backend_dir.exists():
        import shutil

        shutil.rmtree(backend_dir)
    os.symlink(outside, backend_dir, target_is_directory=True)

    result = remove_pageindex_data(paths, store)

    assert result["disk"]["refused"] == 1
    assert result["disk"]["files"] == 0
    assert result["marker_written"] is False
    assert outside_file.read_text(encoding="utf-8") == "outside file"
    with store.connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM data_retention_meta WHERE key = ?",
            (PAGEINDEX_CLEANUP_MARKER,),
        ).fetchone()[0] == 0


def test_upgrade_cleanup_preserves_reused_non_pageindex_slug_data(wm_paths) -> None:
    """改类型/删后复用 slug 时，旧的 pageindex target 不能导致当前后端数据被误删。"""
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    kb = store.create_kb("docs", "Docs", "", created_by="root")
    store.upsert_backend(slug="hybrid", backend_type="ragflow", base_url="http://ragflow")
    # 历史残留：target 仍标记为 pageindex，但当前 backends 已是 ragflow。
    store.ensure_backend_target(kb["id"], "hybrid", "pageindex")
    store.update_kb_defaults(kb["id"], "hybrid", "agent-keep")
    with store.transaction() as conn:
        doc_id = int(
            conn.execute(
                "INSERT INTO documents (slug, title, owner_user) VALUES ('reused-doc', 'Reused', 'root')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO document_kbs (doc_id, kb_id, added_by) VALUES (?, ?, 'root')",
            (doc_id, kb["id"]),
        )
        conn.execute(
            """
            INSERT INTO sync_jobs (doc_id, kb_id, backend_slug, operation, status)
            VALUES (?, ?, 'hybrid', 'create', 'pending')
            """,
            (doc_id, kb["id"]),
        )
        conn.execute(
            """
            INSERT INTO sync_states (doc_id, kb_id, backend_slug, status)
            VALUES (?, ?, 'hybrid', 'synced')
            """,
            (doc_id, kb["id"]),
        )
        folder_id = int(
            conn.execute(
                "SELECT id FROM knowledge_folders WHERE kb_id = ? AND parent_id IS NULL AND is_root = 1",
                (kb["id"],),
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO backend_folder_mappings
              (kb_id, backend_slug, folder_id, backend_folder_id, path_snapshot)
            VALUES (?, 'hybrid', ?, 'rf-folder', '/keep')
            """,
            (kb["id"], folder_id),
        )
        conn.execute(
            "INSERT INTO project_profiles (profile_key, name, created_by) VALUES ('dev', 'Dev', 'root')"
        )
        conn.execute(
            """
            INSERT INTO profile_resource_rules
              (profile_key, resource_type, resource_key, retrieval_backend_slug)
            VALUES ('dev', 'wiki_kb', 'docs', 'hybrid')
            """
        )
    # 同库里真正的 PageIndex 后端仍应正常清理。
    store.upsert_backend(slug="pageindex-main", backend_type="pageindex")
    store.ensure_backend_target(kb["id"], "pageindex-main", "pageindex")

    result = remove_pageindex_data(paths, store)

    assert result["marker_written"] is True
    assert result["db"]["backend_targets_repaired"] == 1
    assert store.get_backend("hybrid")["backend_type"] == "ragflow"
    assert store.get_backend("pageindex-main") is None
    targets = {target["slug"]: target for target in store.list_backend_targets(kb["id"])}
    assert "pageindex-main" not in targets
    assert targets["hybrid"]["backend_type"] == "ragflow"
    assert store.get_kb_by_slug("docs")["default_backend_slug"] == "hybrid"
    with store.connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM sync_jobs WHERE backend_slug = 'hybrid'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM sync_states WHERE backend_slug = 'hybrid'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM backend_folder_mappings WHERE backend_slug = 'hybrid'"
        ).fetchone()[0] == 1
        row = conn.execute(
            "SELECT retrieval_backend_slug FROM profile_resource_rules WHERE resource_key = 'docs'"
        ).fetchone()
        assert row["retrieval_backend_slug"] == "hybrid"


def test_upgrade_cleanup_retries_disk_cleanup_after_error(wm_paths, monkeypatch) -> None:
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    pageindex_root = paths.data_dir / "backend" / "pageindex" / "pageindex-main"
    pageindex_root.mkdir(parents=True)
    (pageindex_root / "kb.json").write_text("{}", encoding="utf-8")
    (pageindex_root / "boom.bin").write_bytes(b"boom")

    import agent_bridge.storage.migrations.pageindex as migration

    real_unlink = os.unlink

    def failing_unlink(path, *args, **kwargs):
        if path == "boom.bin":
            raise OSError("simulated permission error")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(migration.os, "unlink", failing_unlink)
        first = remove_pageindex_data(paths, store)

    assert first["disk"]["errors"] >= 1
    assert first["marker_written"] is False
    with store.connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM data_retention_meta WHERE key = ?",
            (PAGEINDEX_CLEANUP_MARKER,),
        ).fetchone()[0] == 0

    second = remove_pageindex_data(paths, store)
    assert second["marker_written"] is True
    assert not (paths.data_dir / "backend" / "pageindex").exists()


def test_upgrade_cleanup_refuses_special_entries_without_marker(wm_paths) -> None:
    if not hasattr(os, "mkfifo"):
        import pytest

        pytest.skip("os.mkfifo unavailable")
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    pageindex_root = paths.data_dir / "backend" / "pageindex" / "pageindex-main"
    pageindex_root.mkdir(parents=True)
    fifo = pageindex_root / "pipe"
    os.mkfifo(fifo)

    result = remove_pageindex_data(paths, store)

    assert result["disk"]["refused"] == 1
    assert result["marker_written"] is False
    assert fifo.exists()
    fifo.unlink()
    retry = remove_pageindex_data(paths, store)
    assert retry["marker_written"] is True
    assert not (paths.data_dir / "backend" / "pageindex").exists()


def test_service_warns_when_default_backend_missing(wm_paths, caplog) -> None:
    paths = wm_paths
    ensure_directories(paths)
    paths.server_config_path.parent.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(
        'host = "127.0.0.1"\nport = 8765\nadmins = ["root"]\n'
        'default_backend = "pageindex-main"\n',
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        AgentBridgeService.create(paths, {"root"})
    assert "default_backend" in caplog.text
    assert "pageindex-main" in caplog.text


def test_upgrade_cleanup_preserves_unknown_backend_rows(wm_paths) -> None:
    paths = wm_paths
    ensure_directories(paths)
    store = SQLiteStore(paths.db_path, paths.log_db_path)
    store.init_schema()
    store.upsert_backend(slug="future-backend", backend_type="futurex", base_url="http://future")
    store.upsert_backend(slug="pageindex-main", backend_type="pageindex", api_key="secret")
    kb = store.create_kb("docs", "Docs", "", created_by="root")
    store.ensure_backend_target(kb["id"], "future-backend", "futurex")
    store.ensure_backend_target(kb["id"], "pageindex-main", "pageindex")

    remove_pageindex_data(paths, store)

    assert store.get_backend("future-backend") is not None
    assert store.get_backend("pageindex-main") is None
    assert [target["slug"] for target in store.list_backend_targets(kb["id"])] == ["future-backend"]
