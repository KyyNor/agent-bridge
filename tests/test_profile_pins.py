from __future__ import annotations

import json

import pytest

from agent_bridge.capability_hub.governance import CapabilityGovernanceService
from agent_bridge.capability_hub.models import ProfileRuleEffect, SourceType
from agent_bridge.core.config import AgentBridgePaths
from agent_bridge.core.domain import ValidationError
from agent_bridge.storage.sqlite import SQLiteStore


def _profile(store: SQLiteStore) -> None:
    store.upsert_project_profile(
        profile_key="safe-readonly",
        name="Safe Readonly",
        description="",
        status="active",
        created_by="root",
    )


def _service_with_tools(store: SQLiteStore, service_key: str = "mysql") -> None:
    store.create_mcp_service(
        service_key=service_key,
        name=service_key.upper(),
        endpoint_url=f"https://{service_key}.test/mcp",
        headers={},
        description="",
        tags=[],
        created_by="root",
    )
    store.update_mcp_service_status(service_key, "enabled")
    store.upsert_mcp_tool(
        service_key=service_key,
        tool_name="query_users",
        display_name="Query Users",
        description="Find users",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        tags=[],
        examples=[],
    )
    store.upsert_mcp_tool(
        service_key=service_key,
        tool_name="delete_user",
        display_name="Delete User",
        description="Delete users",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}},
        tags=[],
        examples=[],
    )


def _log_execute(store: SQLiteStore, log_id: str, service_key: str, tool_name: str = "query_users") -> None:
    store.create_tool_call_log(
        log_id=log_id,
        actor="root",
        profile_key="safe-readonly",
        entrypoint="metamcp_execute",
        source_type=SourceType.mcp_service.value,
        source_key=service_key,
        tool_name=tool_name,
        request={},
        response={},
        status="success",
    )


def test_profile_manual_pin_rules_round_trip_by_service(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)

    with store.connect() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(profile_pin_rules)").fetchall()}
    assert "tool_type" not in columns

    store.replace_profile_pin_rules(
        "safe-readonly",
        [
            {"service_key": "mysql", "created_by": "root"},
            {"service_key": "jira", "created_by": "root"},
            {"service_key": "mysql", "created_by": "root"},
        ],
    )

    rows = store.list_profile_pin_rules("safe-readonly")
    assert [row["service_key"] for row in rows] == ["jira", "mysql"]
    assert all("tool_type" not in row for row in rows)


def test_profile_auto_pin_settings_round_trip(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)

    settings = store.upsert_profile_pin_settings(
        profile_key="safe-readonly",
        mode="ratio",
        ratio_percent=10,
        count=None,
        auto_cache=None,
    )

    assert settings["mode"] == "ratio"
    assert settings["ratio_percent"] == 10
    assert settings["count"] is None
    assert store.get_profile_pin_settings("safe-readonly")["mode"] == "ratio"


def test_governance_accepts_legacy_tool_type_payload_and_pins_all_active_tools(
    wm_paths: AgentBridgePaths,
) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    _service_with_tools(store)
    store.replace_profile_source_rules(
        "safe-readonly",
        [{"source_type": SourceType.mcp_service.value, "source_key": "mysql", "effect": "allow"}],
    )
    governance = CapabilityGovernanceService(store=store, admins={"root"})

    preview = governance.replace_profile_pins(
        "root",
        "safe-readonly",
        [
            {"service_key": "mysql", "tool_type": "search"},
            {"service_key": "mysql", "tool_type": "detail"},
        ],
    )

    assert [(group["service_key"], group["source"]) for group in preview["groups"]] == [
        ("mysql", "manual")
    ]
    assert "tool_type" not in preview["groups"][0]
    assert sorted(tool["tool_name"] for tool in preview["tools"]) == ["delete_user", "query_users"]
    assert [tool["generated_tool_name"] for tool in preview["tools"]] == [
        "pin_mysql_delete_user",
        "pin_mysql_query_users",
    ]
    assert all("tool_type" not in tool for tool in preview["tools"])
    assert all(tool["source"] == "manual" for tool in preview["tools"])

    with pytest.raises(ValidationError, match="service_key is required"):
        governance.replace_profile_pins("root", "safe-readonly", [{"tool_type": "search"}])


def test_compute_profile_pin_preview_filters_to_allowed_services_and_active_tools(
    wm_paths: AgentBridgePaths,
) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    _service_with_tools(store, "mysql")
    _service_with_tools(store, "jira")
    with store.connect() as conn:
        conn.execute(
            "UPDATE mcp_tools SET status = 'inactive' WHERE service_key = 'mysql' AND tool_name = 'delete_user'"
        )
    store.replace_profile_source_rules(
        "safe-readonly",
        [
            {
                "source_type": SourceType.mcp_service.value,
                "source_key": "mysql",
                "effect": ProfileRuleEffect.allow.value,
            }
        ],
    )
    governance = CapabilityGovernanceService(store=store, admins={"root"})
    governance.replace_profile_pins(
        "root",
        "safe-readonly",
        [{"service_key": "mysql"}, {"service_key": "jira"}],
    )

    preview = governance.profile_pin_preview("root", "safe-readonly")

    assert [(group["service_key"], group["source"]) for group in preview["groups"]] == [
        ("mysql", "manual")
    ]
    assert [tool["generated_tool_name"] for tool in preview["tools"]] == ["pin_mysql_query_users"]


def test_auto_pin_count_adds_highest_called_service_without_trimming_manual(
    wm_paths: AgentBridgePaths,
) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    _service_with_tools(store, "mysql")
    _service_with_tools(store, "jira")
    store.replace_profile_source_rules(
        "safe-readonly",
        [
            {"source_type": SourceType.mcp_service.value, "source_key": "mysql", "effect": "allow"},
            {"source_type": SourceType.mcp_service.value, "source_key": "jira", "effect": "allow"},
        ],
    )
    _log_execute(store, "call_jira_1", "jira")
    governance = CapabilityGovernanceService(store=store, admins={"root"})
    governance.replace_profile_pins(
        "root",
        "safe-readonly",
        [{"service_key": "mysql"}],
    )
    governance.update_profile_pin_settings("root", "safe-readonly", mode="count", ratio_percent=None, count=2)

    preview = governance.profile_pin_preview("root", "safe-readonly")

    assert [(g["service_key"], g["source"]) for g in preview["groups"]] == [
        ("mysql", "manual"),
        ("jira", "auto"),
    ]
    assert next(g for g in preview["groups"] if g["service_key"] == "jira")["calls"] == 1
    assert sorted(tool["generated_tool_name"] for tool in preview["tools"]) == [
        "pin_jira_delete_user",
        "pin_jira_query_users",
        "pin_mysql_delete_user",
        "pin_mysql_query_users",
    ]
    assert store.get_profile_pin_settings("safe-readonly")["auto_cache_json"] is not None


def test_auto_pin_ratio_groups_calls_by_service_and_rounds_up(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    for service_key in ("svc-a", "svc-b", "svc-c"):
        _service_with_tools(store, service_key)
    store.replace_profile_source_rules(
        "safe-readonly",
        [
            {"source_type": SourceType.mcp_service.value, "source_key": service_key, "effect": "allow"}
            for service_key in ("svc-a", "svc-b", "svc-c")
        ],
    )
    # 同一服务的不同工具调用应聚合为同一个服务计数。
    _log_execute(store, "call_a_1", "svc-a", "query_users")
    _log_execute(store, "call_a_2", "svc-a", "delete_user")
    _log_execute(store, "call_b_1", "svc-b", "query_users")
    governance = CapabilityGovernanceService(store=store, admins={"root"})

    preview = governance.update_profile_pin_settings(
        "root",
        "safe-readonly",
        mode="ratio",
        ratio_percent=50,
    )

    assert [(g["service_key"], g["source"], g["calls"]) for g in preview["groups"]] == [
        ("svc-a", "auto", 2),
        ("svc-b", "auto", 1),
    ]
    assert all(tool["service_key"] != "svc-c" for tool in preview["tools"])
    assert sorted(tool["generated_tool_name"] for tool in preview["tools"]) == [
        "pin_svc_a_delete_user",
        "pin_svc_a_query_users",
        "pin_svc_b_delete_user",
        "pin_svc_b_query_users",
    ]
    cached = json.loads(store.get_profile_pin_settings("safe-readonly")["auto_cache_json"])
    assert cached["groups"] == [
        {"service_key": "svc-a", "source": "auto", "calls": 2},
        {"service_key": "svc-b", "source": "auto", "calls": 1},
    ]


def test_replace_profile_rules_clears_auto_pin_cache(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    _service_with_tools(store, "mysql")
    _service_with_tools(store, "jira")
    store.replace_profile_source_rules(
        "safe-readonly",
        [
            {"source_type": SourceType.mcp_service.value, "source_key": "mysql", "effect": "allow"},
            {"source_type": SourceType.mcp_service.value, "source_key": "jira", "effect": "allow"},
        ],
    )
    _log_execute(store, "call_jira_1", "jira")
    governance = CapabilityGovernanceService(store=store, admins={"root"})
    governance.update_profile_pin_settings("root", "safe-readonly", mode="count", count=1)
    assert store.get_profile_pin_settings("safe-readonly")["auto_cache_json"] is not None

    governance.replace_profile_rules(
        "root",
        "safe-readonly",
        [
            {
                "source_type": SourceType.mcp_service.value,
                "source_key": "mysql",
                "effect": ProfileRuleEffect.allow.value,
            }
        ],
    )

    assert store.get_profile_pin_settings("safe-readonly")["auto_cache_json"] is None


def test_governance_accepts_profile_pin_setting_aliases(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    governance = CapabilityGovernanceService(store=store, admins={"root"})

    preview = governance.update_profile_pin_settings(
        "root",
        "safe-readonly",
        mode="count",
        count=2,
    )

    assert preview["settings"]["mode"] == "count"
    assert preview["settings"]["count"] == 2
    assert preview["settings"]["ratio_percent"] is None


def test_profile_pin_preview_rejects_generated_tool_name_collision(wm_paths: AgentBridgePaths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    _service_with_tools(store, "foo-bar")
    _service_with_tools(store, "foo_bar")
    store.replace_profile_source_rules(
        "safe-readonly",
        [
            {
                "source_type": SourceType.mcp_service.value,
                "source_key": "foo-bar",
                "effect": ProfileRuleEffect.allow.value,
            },
            {
                "source_type": SourceType.mcp_service.value,
                "source_key": "foo_bar",
                "effect": ProfileRuleEffect.allow.value,
            },
        ],
    )
    store.replace_profile_pin_rules(
        "safe-readonly",
        [
            {"service_key": "foo-bar", "created_by": "root"},
            {"service_key": "foo_bar", "created_by": "root"},
        ],
    )
    governance = CapabilityGovernanceService(store=store, admins={"root"})

    with pytest.raises(ValidationError, match="pinned tool name collision: pin_foo_bar_delete_user"):
        governance.profile_pin_preview("root", "safe-readonly")


def test_migration_dedupes_legacy_pin_rules_by_service_and_is_idempotent(
    wm_paths: AgentBridgePaths,
) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    _profile(store)
    store.upsert_profile_pin_settings(
        profile_key="safe-readonly",
        mode="ratio",
        ratio_percent=10,
        count=None,
        auto_cache={"groups": [{"service_key": "mysql", "tool_type": "search", "source": "auto"}]},
    )
    with store.connect() as conn:
        conn.execute("DROP TABLE profile_pin_rules")
        conn.execute(
            """
            CREATE TABLE profile_pin_rules (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              profile_key TEXT NOT NULL REFERENCES project_profiles(profile_key) ON DELETE CASCADE,
              service_key TEXT NOT NULL,
              tool_type TEXT NOT NULL,
              created_by TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              UNIQUE (profile_key, service_key, tool_type)
            )
            """
        )
        conn.execute(
            "INSERT INTO profile_pin_rules (profile_key, service_key, tool_type, created_by) VALUES (?, ?, ?, ?)",
            ("safe-readonly", "mysql", "search", "root"),
        )
        conn.execute(
            "INSERT INTO profile_pin_rules (profile_key, service_key, tool_type, created_by) VALUES (?, ?, ?, ?)",
            ("safe-readonly", "mysql", "detail", "root"),
        )
        conn.execute(
            "INSERT INTO profile_pin_rules (profile_key, service_key, tool_type, created_by) VALUES (?, ?, ?, ?)",
            ("safe-readonly", "jira", "overview", "root"),
        )

    store.init_schema()

    with store.connect() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(profile_pin_rules)").fetchall()}
    assert "tool_type" not in columns
    rows = store.list_profile_pin_rules("safe-readonly")
    assert [(row["service_key"], row["created_by"]) for row in rows] == [
        ("jira", "root"),
        ("mysql", "root"),
    ]
    settings = store.get_profile_pin_settings("safe-readonly")
    assert settings["auto_cache_json"] is None
    assert settings["auto_cache_computed_at"] is None

    # 重复执行迁移不会破坏已迁移数据或清掉之后新算出的缓存。
    store.upsert_profile_pin_settings(
        profile_key="safe-readonly",
        mode="ratio",
        ratio_percent=10,
        count=None,
        auto_cache={"groups": [{"service_key": "mysql", "source": "auto", "calls": 2}]},
    )
    store.init_schema()
    assert [(row["service_key"]) for row in store.list_profile_pin_rules("safe-readonly")] == ["jira", "mysql"]
    assert store.get_profile_pin_settings("safe-readonly")["auto_cache_json"] == (
        '{"groups": [{"service_key": "mysql", "source": "auto", "calls": 2}]}'
    )
