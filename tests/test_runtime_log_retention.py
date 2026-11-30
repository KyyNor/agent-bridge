"""运行日志保留的旧机制退役回归。

runtime log 不再有独立的清理通道：写入路径不触发 prune，保存系统配置后的
立即清理由统一的数据生命周期任务承担（详见 ``test_data_retention.py``）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent_bridge.app.service import AgentBridgeService
from agent_bridge.capability_hub.models import CallLogStatus
from agent_bridge.storage.sqlite import SQLiteStore


def _stamp(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.parametrize(("table", "key", "insert"), [
    ("tool_call_logs", "log_id", """INSERT INTO tool_call_logs
        (id, log_id, actor, entrypoint, status) VALUES (?, ?, ?, 'api', 'ok')"""),
    ("agent_runs", "run_key", """INSERT INTO agent_runs
        (id, run_key, actor, agent_name, ok, prompt) VALUES (?, ?, ?, 'fixture', 1, 'fixture')"""),
])
def test_legacy_runtime_log_migration_preserves_collisions_and_retries(wm_paths, table, key, insert) -> None:
    store = SQLiteStore(wm_paths.db_path, wm_paths.log_db_path)
    store.init_schema()
    with store.connect() as conn:
        conn.executemany(insert, [(1, "legacy-only", "legacy"), (2, "already-copied", "legacy")])
    with store.log_connect() as conn:
        conn.executemany(insert, [(1, "destination-only", "current"), (3, "already-copied", "current")])

    for _ in range(2):
        store.init_schema()
        with store.log_connect() as conn:
            rows = conn.execute(f"SELECT {key}, actor FROM {table} ORDER BY {key}").fetchall()
        assert [tuple(row) for row in rows] == [
            ("already-copied", "current"), ("destination-only", "current"), ("legacy-only", "legacy"),
        ]
        with store.connect() as conn:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_writing_runtime_logs_does_not_prune(wm_paths) -> None:
    service = AgentBridgeService.create(wm_paths, {"root"})
    service.store.init_schema()

    old_log = service.store.create_tool_call_log(
        log_id="old_tool_log",
        actor="root",
        profile_key="dev",
        entrypoint="metamcp_execute",
        source_type="mcp_service",
        source_key="mysql",
        tool_name="query_sql",
        request={"sql": "select 1"},
        response={"rows": [1]},
        status=CallLogStatus.success.value,
    )
    old_run = service.store.agent_runs.create(
        run_key="old_agent_run",
        agent_name="design_script",
        profile_key="dev",
        ok=False,
        prompt="x",
        error="boom",
        events=[],
    )
    old_created_at = _stamp(400)
    with service.store.log_connect() as conn:
        conn.execute(
            "UPDATE tool_call_logs SET created_at = ? WHERE log_id = ?",
            (old_created_at, old_log["log_id"]),
        )
        conn.execute(
            "UPDATE agent_runs SET created_at = ? WHERE run_key = ?",
            (old_created_at, old_run["run_key"]),
        )

    # 再写一条新日志：旧行仍在——写入路径不再附带清理。
    service.store.create_tool_call_log(
        log_id="fresh_tool_log",
        actor="root",
        profile_key="dev",
        entrypoint="metamcp_execute",
        status=CallLogStatus.success.value,
    )
    service.store.agent_runs.create(
        run_key="fresh_agent_run",
        agent_name="design_script",
        profile_key="dev",
        ok=True,
        prompt="y",
        events=[],
    )
    assert service.store.get_tool_call_log(old_log["log_id"]) is not None
    assert service.store.agent_runs.get(old_run["run_key"]) is not None


def test_save_sync_config_cleans_up_with_new_retention_config(wm_paths) -> None:
    service = AgentBridgeService.create(wm_paths, {"root"})
    service.store.init_schema()

    old_log = service.store.create_tool_call_log(
        log_id="old_tool_log",
        actor="root",
        profile_key="dev",
        entrypoint="metamcp_execute",
        request={"sql": "select 1"},
        response={"rows": [1]},
        status=CallLogStatus.success.value,
    )
    old_run = service.store.agent_runs.create(
        run_key="old_agent_run",
        agent_name="design_script",
        profile_key="dev",
        ok=False,
        prompt="x",
        error="boom",
        events=[],
    )
    old_created_at = _stamp(31)
    with service.store.log_connect() as conn:
        conn.execute(
            "UPDATE tool_call_logs SET created_at = ? WHERE log_id = ?",
            (old_created_at, old_log["log_id"]),
        )
        # 明确已结束状态：运行中的 agent_run 受活动任务保护不做 TTL 删除。
        conn.execute(
            "UPDATE agent_runs SET created_at = ?, status = 'completed' WHERE run_key = ?",
            (old_created_at, old_run["run_key"]),
        )

    # 保存 history=30：31 天的记录按新配置立即删除。
    result = service.save_sync_config(
        actor="root",
        code_sync_cron="0 * * * *",
        retention_detail_days=7,
        retention_history_days=30,
    )

    assert result["retention_history_days"] == 30
    assert service.store.get_tool_call_log(old_log["log_id"]) is None
    assert service.store.agent_runs.get(old_run["run_key"]) is None
