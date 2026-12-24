"""LiteLLM 模型目录定时同步：元数据、合并规则、默认回落、配置与调度。"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from agent_bridge.core.domain import ConflictError, ValidationError
from agent_bridge.dsh.model_sync import (
    MAX_NEW_MODEL_MAX_TOKENS,
    MIN_FALLBACK_OUTPUT_TOKENS,
    default_max_tokens,
)

BASE = "https://litellm.example/v1"


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    svc = AgentBridgeService.create(wm_paths, {"root"})
    svc.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    svc.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    svc.access.create_user(actor="root", user_id="user1")
    svc.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    return svc


def _save_config(service, **overrides):
    current = service.dsh_configs.get_runtime_config("root")
    payload = {
        "web_command": current["web_command"],
        "idle_timeout_minutes": 120,
        "base_url": BASE,
        "expected_edit_token": current["edit_token"],
    }
    payload.update(overrides)
    return service.dsh_configs.save_runtime_config("root", **payload)


def _configure_models(
    service,
    models: list[dict],
    *,
    default_model: str = "",
    sync_key: str = "sync-secret",
    enabled: bool = True,
    interval: int = 10,
):
    return _save_config(
        service,
        model_configs=models,
        default_model=default_model,
        model_sync_enabled=enabled,
        model_sync_interval_minutes=interval,
        model_sync_api_key=sync_key,
    )


# -- 新增模型输出上限兜底公式 --


@pytest.mark.parametrize(
    ("context_window", "max_output", "expected"),
    [
        (512 * 1024, 0, 65536),
        (128 * 1024, 0, 16384),
        (0, 0, 16384),
        (1, 0, 16384),
        (131_071, 0, 16384),
        (131_072, 0, 16384),
        (163_840, 0, 20480),
        (524_287, 0, 65535),
        (524_288, 0, 65536),
        (2_000_000, 0, 65536),
        (128 * 1024, 4096, 4096),
        (128 * 1024, 100_000, 65536),
        (0, 100_000, 65536),
        (0, 4096, 4096),
        (10_000_000, 65_536, 65536),
        # 非法元数据按 0 / 缺省处理
        (-1, -5, 16384),
        ("bad", "bad", 16384),
        (131_072.5, 0, 16384),
        (True, 0, 16384),
        (10_000_001, 0, 16384),
        (131_072, 10_000_001, 65536),
        (0, 10_000_001, 65536),
    ],
)
def test_default_max_tokens_formula_branches(context_window, max_output, expected):
    assert default_max_tokens(context_window, max_output) == expected


def test_default_max_tokens_constants_are_centralized():
    assert MAX_NEW_MODEL_MAX_TOKENS == 65536
    assert MIN_FALLBACK_OUTPUT_TOKENS == 16384


# -- 拉取与元数据 --


@respx.mock
def test_fetch_merges_models_and_model_info_metadata():
    route = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "m1", "max_input_tokens": 200_000, "max_output_tokens": 8192},
                    {"id": "m2"},
                ]
            },
        )
    )
    info = respx.get("https://litellm.example/model/info").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "m1",
                        "model_info": {
                            "max_input_tokens": 128_000,
                            "max_output_tokens": 8192,
                            "supports_vision": True,
                        },
                    },
                    {
                        "model_name": "m2",
                        "model_info": {
                            "max_input_tokens": 32_000,
                            "max_tokens": 4096,
                            "supports_vision": False,
                        },
                    },
                ]
            },
        )
    )

    from agent_bridge.dsh.model_fetch import fetch_workspace_models

    models = fetch_workspace_models(BASE, api_key="sync-secret", include_model_info=True)

    assert route.calls.last.request.headers["authorization"] == "Bearer sync-secret"
    assert info.calls.last.request.headers["authorization"] == "Bearer sync-secret"
    by_id = {item["id"]: item for item in models}
    # /models 已有的上下文与输出上限不被 /model/info 覆盖
    assert by_id["m1"] == {
        "id": "m1",
        "context_window": 200_000,
        "context_source": "models",
        "max_output_tokens": 8192,
        "supports_vision": True,
    }
    assert by_id["m2"] == {
        "id": "m2",
        "context_window": 32_000,
        "context_source": "model_info",
        "max_output_tokens": 4096,
        "supports_vision": False,
    }


@respx.mock
def test_model_info_404_falls_back_to_v1_model_info():
    base = "https://litellm.example/prefix/v1"
    respx.get(f"{base}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "m1", "max_input_tokens": 32_000}]})
    )
    primary = respx.get("https://litellm.example/prefix/model/info").respond(404)
    fallback = respx.get(f"{base}/model/info").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "m1",
                        "model_info": {
                            "max_output_tokens": 2048,
                            "supports_vision": True,
                        },
                    }
                ]
            },
        )
    )

    from agent_bridge.dsh.model_fetch import fetch_workspace_models

    models = fetch_workspace_models(base, api_key="k", include_model_info=True)

    assert primary.called and fallback.called
    assert models == [{
        "id": "m1",
        "context_window": 32_000,
        "context_source": "models",
        "max_output_tokens": 2048,
        "supports_vision": True,
    }]


@respx.mock
def test_model_info_duplicate_deployments_merge_non_empty_fields():
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "dup"}]})
    )
    respx.get("https://litellm.example/model/info").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "dup",
                        "model_info": {
                            "max_input_tokens": 64_000,
                            "max_output_tokens": None,
                            "supports_vision": None,
                        },
                    },
                    {
                        "model_name": "dup",
                        "model_info": {
                            "max_input_tokens": 99_999,
                            "max_output_tokens": 2048,
                            "max_tokens": 8192,
                            "supports_vision": True,
                        },
                    },
                ]
            },
        )
    )

    from agent_bridge.dsh.model_fetch import fetch_workspace_models

    models = fetch_workspace_models(BASE, api_key="k", include_model_info=True)
    assert models == [{
        "id": "dup",
        "context_window": 64_000,
        "context_source": "model_info",
        "max_output_tokens": 2048,
        "supports_vision": True,
    }]


# -- 合并、删除、空列表与失败保护 --


def test_sync_adds_new_keeps_manual_values_and_removes_deleted(service, monkeypatch):
    _configure_models(
        service,
        [
            {"id": "m1", "context_window": 111, "max_tokens": 222, "supports_vision": True},
            {"id": "m2", "context_window": 333, "max_tokens": 444, "supports_vision": False},
        ],
        default_model="m2",
    )
    service.dsh_configs.save_group_config(
        "root", group_key="groupa", linux_user="groupa", default_model="m2", api_key="sk-a"
    )
    service.dsh_configs.save_group_config(
        "root", group_key="groupb", linux_user="groupb", default_model="m1", api_key="sk-b"
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "m1", "context_window": 999_999, "max_output_tokens": 50_000, "supports_vision": False},
            {"id": "m3", "context_window": 524_288, "max_output_tokens": 0, "supports_vision": True},
        ],
    )

    result = service.dsh_configs.run_model_sync()

    assert result["status"] == "succeeded"
    assert result["changed"] is True
    assert result["added"] == 1
    assert result["removed"] == 1
    assert result["total"] == 2
    assert result["last_error"] == ""
    assert result["last_summary"] == {"added": 1, "removed": 1, "total": 2, "changed": True}
    assert result["last_run_at"] and result["last_success_at"]

    config = service.dsh_configs.get_runtime_config("root")
    assert [row["id"] for row in config["model_configs"]] == ["m1", "m3"]
    # 已有模型的人工配置保持不变
    assert config["model_configs"][0] == {
        "id": "m1", "context_window": 111, "max_tokens": 222, "supports_vision": True,
    }
    # 新增模型按公式与元数据写入
    assert config["model_configs"][1] == {
        "id": "m3", "context_window": 524_288, "max_tokens": 65536, "supports_vision": True,
    }
    # 全局默认失效 -> 选上下文最大的新模型
    assert config["default_model"] == "m3"
    assert config["available_models"] == ["m1", "m3"]
    # 组级默认失效 -> 清空；仍有效的保留
    groupa = service.dsh_configs.get_group_config("root", "groupa")
    groupb = service.dsh_configs.get_group_config("root", "groupb")
    assert groupa["default_model"] == ""
    assert groupb["default_model"] == "m1"
    assert service.dsh_configs.model_binding_for("groupa")["default_model"] == "m3"
    account = service.dsh_configs.group_config_for_runtime("groupa")
    assert account["api_key"] == "sk-a"


def test_sync_no_catalog_change_does_not_write_config_row(service, monkeypatch):
    _configure_models(
        service,
        [{"id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": True}],
        default_model="",
    )
    before = service.dsh_configs.get_runtime_config("root")
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "m1", "context_window": 1, "max_output_tokens": 1, "supports_vision": False},
        ],
    )

    result = service.dsh_configs.run_model_sync()

    assert result["status"] == "succeeded"
    assert result["changed"] is False
    assert result["added"] == 0 and result["removed"] == 0
    after = service.dsh_configs.get_runtime_config("root")
    assert after["model_configs"] == before["model_configs"]
    assert after["default_model"] == ""
    # 无变化不刷新 updated_at / edit_token
    assert after["updated_at"] == before["updated_at"]
    assert after["edit_token"] == before["edit_token"]
    assert after["model_sync_last_run_at"]
    assert after["model_sync_last_success_at"]
    assert after["model_sync_last_summary"] == {
        "added": 0, "removed": 0, "total": 1, "changed": False,
    }


def test_sync_empty_list_clears_catalog_default_and_warns(service, monkeypatch, caplog):
    _configure_models(
        service,
        [{"id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": False}],
        default_model="m1",
    )
    service.dsh_configs.save_group_config(
        "root", group_key="groupa", linux_user="groupa", default_model="m1", api_key=""
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [],
    )
    caplog.set_level(logging.WARNING, logger="agent_bridge.dsh.config")

    result = service.dsh_configs.run_model_sync()

    assert result["status"] == "succeeded"
    assert result["changed"] is True
    assert result["removed"] == 1 and result["total"] == 0
    config = service.dsh_configs.get_runtime_config("root")
    assert config["model_configs"] == []
    assert config["available_models"] == []
    assert config["default_model"] == ""
    assert service.dsh_configs.get_group_config("root", "groupa")["default_model"] == ""
    assert any("空列表" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("response", "error_hint"),
    [
        (httpx.Response(401, text="bad key sync-secret"), "鉴权失败"),
        (httpx.Response(500, text="boom"), "HTTP 500"),
        (httpx.ReadTimeout("slow"), "超时"),
        (httpx.Response(200, text="not-json"), "不是合法 JSON"),
    ],
)
@respx.mock
def test_primary_failure_keeps_catalog_and_default(service, response, error_hint):
    _configure_models(
        service,
        [{"id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": True}],
        default_model="m1",
    )
    before = service.dsh_configs.get_runtime_config("root")
    route = respx.get(f"{BASE}/models")
    if isinstance(response, Exception):
        route.mock(side_effect=response)
    else:
        route.mock(return_value=response)

    result = service.dsh_configs.run_model_sync()

    assert result["status"] == "failed"
    assert result["changed"] is False
    assert error_hint in result["last_error"]
    assert "sync-secret" not in result["last_error"]
    after = service.dsh_configs.get_runtime_config("root")
    assert after["model_configs"] == before["model_configs"]
    assert after["default_model"] == "m1"
    assert after["model_sync_last_run_at"]
    assert after["model_sync_last_success_at"] == ""
    assert after["updated_at"] == before["updated_at"]
    assert after["edit_token"] == before["edit_token"]


@respx.mock
def test_model_info_failure_degrades_and_still_syncs_new_model(service, caplog):
    _configure_models(service, [], default_model="")
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "m1", "max_input_tokens": 128_000, "max_output_tokens": 4096},
                ]
            },
        )
    )
    respx.get("https://litellm.example/model/info").respond(500)
    respx.get("https://litellm.example/api/models/details").respond(404)
    caplog.set_level(logging.WARNING, logger="agent_bridge.dsh.model_fetch")

    result = service.dsh_configs.run_model_sync()

    assert result["status"] == "succeeded"
    config = service.dsh_configs.get_runtime_config("root")
    assert config["model_configs"] == [{
        "id": "m1",
        "context_window": 128_000,
        "max_tokens": 4096,
        "supports_vision": False,
    }]
    assert any("降级" in record.message for record in caplog.records)


def test_sync_failure_after_success_preserves_last_success_and_summary(service, monkeypatch):
    _configure_models(
        service,
        [{"id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": True}],
        default_model="m1",
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "m1", "context_window": 128_000},
        ],
    )
    first = service.dsh_configs.run_model_sync()
    assert first["status"] == "succeeded"
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: (_ for _ in ()).throw(
            ValidationError("模拟失败")
        ),
    )
    second = service.dsh_configs.run_model_sync()
    assert second["status"] == "failed"
    assert second["last_success_at"] == first["last_success_at"]
    assert second["last_run_at"] >= first["last_run_at"]
    assert second["last_error"] == "模拟失败"
    assert second["last_summary"] == {
        "added": 0, "removed": 0, "total": 1, "changed": False,
    }
    assert service.dsh_configs.get_runtime_config("root")["model_configs"] == [{
        "id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": True,
    }]


def test_sync_skips_when_base_url_missing(service):
    current = service.dsh_configs.get_runtime_config("root")
    service.dsh_configs.save_runtime_config(
        "root",
        web_command=current["web_command"],
        idle_timeout_minutes=120,
        base_url="",
        expected_edit_token=current["edit_token"],
    )
    # 公共模型连接也没有 Base URL
    result = service.dsh_configs.run_model_sync()
    assert result["status"] == "skipped"
    assert "Base URL" in result["last_error"]
    config = service.dsh_configs.get_runtime_config("root")
    assert config["model_sync_last_run_at"]
    assert config["model_sync_last_error"] == result["last_error"]
    assert config["model_configs"] == []


# -- 默认模型回落规则 --


def test_default_fallback_tie_breaks_by_catalog_order_and_all_zero(service, monkeypatch):
    _configure_models(
        service,
        [
            {"id": "low", "context_window": 100, "max_tokens": 1, "supports_vision": False},
            {"id": "tie-a", "context_window": 500, "max_tokens": 1, "supports_vision": False},
            {"id": "tie-b", "context_window": 500, "max_tokens": 1, "supports_vision": False},
            {"id": "old", "context_window": 9999, "max_tokens": 1, "supports_vision": False},
        ],
        default_model="old",
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "tie-b", "context_window": 500},
            {"id": "low", "context_window": 100},
            {"id": "tie-a", "context_window": 500},
        ],
    )

    result = service.dsh_configs.run_model_sync()
    assert result["status"] == "succeeded"
    assert service.dsh_configs.get_runtime_config("root")["default_model"] == "tie-a"

    # 全 0 上下文：取目录中首个模型
    _configure_models(
        service,
        [{"id": "a", "context_window": 0, "max_tokens": 0, "supports_vision": False}],
        default_model="",
        sync_key="",
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "z", "context_window": 0},
            {"id": "y", "context_window": 0},
        ],
    )
    service.dsh_configs.run_model_sync()
    assert service.dsh_configs.get_runtime_config("root")["default_model"] == ""


def test_default_empty_stays_empty_after_catalog_change(service, monkeypatch):
    _configure_models(
        service,
        [{"id": "old", "context_window": 100, "max_tokens": 1, "supports_vision": False}],
        default_model="",
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "new", "context_window": 100_000},
        ],
    )
    service.dsh_configs.run_model_sync()
    assert service.dsh_configs.get_runtime_config("root")["default_model"] == ""


def test_default_fallback_all_zero_remaining_models(service, monkeypatch):
    _configure_models(
        service,
        [
            {"id": "old", "context_window": 0, "max_tokens": 0, "supports_vision": False},
            {"id": "a", "context_window": 0, "max_tokens": 0, "supports_vision": False},
            {"id": "b", "context_window": 0, "max_tokens": 0, "supports_vision": False},
        ],
        default_model="old",
    )
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: [
            {"id": "a", "context_window": 0},
            {"id": "b", "context_window": 0},
        ],
    )
    service.dsh_configs.run_model_sync()
    assert service.dsh_configs.get_runtime_config("root")["default_model"] == "a"


# -- 配置与秘密字段 --


def test_sync_config_secret_roundtrip_preserve_clear_and_conflict(service):
    initial = service.dsh_configs.get_runtime_config("root")
    assert initial["model_sync_enabled"] is False
    assert initial["model_sync_interval_minutes"] == 10
    assert initial["model_sync_api_key_set"] is False
    assert initial["model_sync_last_run_at"] == ""
    assert initial["model_sync_last_summary"] == {}
    assert "model_sync_api_key" not in initial

    saved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=initial["web_command"],
        idle_timeout_minutes=120,
        base_url=BASE,
        model_sync_enabled=True,
        model_sync_interval_minutes=15,
        model_sync_api_key="sync-secret-1",
        expected_edit_token=initial["edit_token"],
    )
    assert saved["model_sync_enabled"] is True
    assert saved["model_sync_interval_minutes"] == 15
    assert saved["model_sync_api_key_set"] is True
    assert "model_sync_api_key" not in saved
    assert "sync-secret-1" not in str(saved)
    assert saved["edit_token"] != initial["edit_token"]
    assert (
        service.dsh_configs.runtime_config_for_runtime()["model_sync_api_key"]
        == "sync-secret-1"
    )

    # 未携带（None）保留原值
    preserved = service.dsh_configs.save_runtime_config(
        "root",
        web_command=saved["web_command"],
        idle_timeout_minutes=120,
        base_url=BASE,
        expected_edit_token=saved["edit_token"],
    )
    assert preserved["model_sync_enabled"] is True
    assert preserved["model_sync_interval_minutes"] == 15
    assert preserved["model_sync_api_key_set"] is True
    assert (
        service.dsh_configs.runtime_config_for_runtime()["model_sync_api_key"]
        == "sync-secret-1"
    )

    # 编辑令牌快照包含秘密原值：仅更换 Key 也会改变令牌并拒绝旧令牌
    rotated = service.dsh_configs.save_runtime_config(
        "root",
        web_command=preserved["web_command"],
        idle_timeout_minutes=120,
        base_url=BASE,
        model_sync_api_key="sync-secret-2",
        expected_edit_token=preserved["edit_token"],
    )
    assert rotated["edit_token"] != preserved["edit_token"]
    with pytest.raises(ConflictError):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command=rotated["web_command"],
            idle_timeout_minutes=120,
            base_url=BASE,
            expected_edit_token=preserved["edit_token"],
        )

    cleared = service.dsh_configs.save_runtime_config(
        "root",
        web_command=rotated["web_command"],
        idle_timeout_minutes=120,
        base_url=BASE,
        clear_model_sync_api_key=True,
        expected_edit_token=rotated["edit_token"],
    )
    assert cleared["model_sync_api_key_set"] is False
    assert service.dsh_configs.runtime_config_for_runtime()["model_sync_api_key"] == ""

    with pytest.raises(ValidationError):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command=cleared["web_command"],
            idle_timeout_minutes=120,
            base_url=BASE,
            model_sync_api_key="new-key",
            clear_model_sync_api_key=True,
            expected_edit_token=cleared["edit_token"],
        )

    for bad_interval in (0, 1441, "abc", True):
        with pytest.raises(ValidationError):
            service.dsh_configs.save_runtime_config(
                "root",
                web_command=cleared["web_command"],
                idle_timeout_minutes=120,
                base_url=BASE,
                model_sync_interval_minutes=bad_interval,
                expected_edit_token=cleared["edit_token"],
            )


def test_sync_key_validation_does_not_echo_secret():
    with pytest.raises(ValidationError) as exc:
        from agent_bridge.dsh.config import normalize_model_sync_api_key

        normalize_model_sync_api_key("line1\nline2")
    assert "line1" not in str(exc.value)


def test_model_sync_columns_migration_adds_defaults_without_losing_catalog(tmp_path):
    from agent_bridge.storage.sqlite import SQLiteStore

    store = SQLiteStore(tmp_path / "legacy.db")
    store.init_schema()
    models = [{
        "id": "m1", "context_window": 128_000, "max_tokens": 8192, "supports_vision": True,
    }]
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO dsh_runtime_config
              (id, base_url, available_models_json, model_vision_json, model_configs_json, default_model)
            VALUES (1, 'http://legacy.example/v1', ?, ?, ?, 'm1')
            """,
            (json.dumps(["m1"]), json.dumps({"m1": True}), json.dumps(models)),
        )
        for column in (
            "model_sync_enabled",
            "model_sync_interval_minutes",
            "model_sync_api_key",
            "model_sync_last_run_at",
            "model_sync_last_success_at",
            "model_sync_last_error",
            "model_sync_last_summary_json",
        ):
            conn.execute(f"ALTER TABLE dsh_runtime_config DROP COLUMN {column}")

    store.migrate_phase2()
    # 迁移幂等
    store.migrate_phase2()
    config = store.dsh_config.get_runtime_config()
    assert config["base_url"] == "http://legacy.example/v1"
    assert config["model_configs"] == models
    assert config["default_model"] == "m1"
    assert config["model_sync_enabled"] == 0
    assert config["model_sync_interval_minutes"] == 10
    assert config["model_sync_api_key"] == ""
    assert config["model_sync_last_run_at"] == ""
    assert config["model_sync_last_success_at"] == ""
    assert config["model_sync_last_error"] == ""
    assert config["model_sync_last_summary"] == {}


def test_api_sync_config_fields_and_manual_sync(client, monkeypatch):
    headers = {"X-Agent-Bridge-User": "root"}
    current = client.get("/api/v1/agent-workspace/runtime-config", headers=headers)
    assert current.status_code == 200
    default = current.json()
    assert default["model_sync_enabled"] is False
    assert default["model_sync_interval_minutes"] == 10
    assert default["model_sync_api_key_set"] is False

    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": default["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "model_sync_enabled": True,
            "model_sync_interval_minutes": 15,
            "model_sync_api_key": "api-sync-secret",
            "expected_edit_token": default["edit_token"],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["model_sync_api_key_set"] is True
    assert "api-sync-secret" not in saved.text
    assert "model_sync_api_key" not in saved.json()

    # 未携带同步字段时保留原值
    preserved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": default["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "expected_edit_token": saved.json()["edit_token"],
        },
    )
    assert preserved.status_code == 200, preserved.text
    assert preserved.json()["model_sync_enabled"] is True
    assert preserved.json()["model_sync_interval_minutes"] == 15
    assert preserved.json()["model_sync_api_key_set"] is True

    # 非法 API Key 不回显明文
    bad_key = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": default["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "model_sync_api_key": "line1\nline2",
            "expected_edit_token": preserved.json()["edit_token"],
        },
    )
    assert bad_key.status_code == 400
    assert "line1" not in bad_key.text

    cleared = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": default["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "clear_model_sync_api_key": True,
            "expected_edit_token": preserved.json()["edit_token"],
        },
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["model_sync_api_key_set"] is False

    # 手动立即同步接口（管理员）
    current2 = cleared.json()
    # 直接通过 app 的服务更新模型目录，确保手动接口执行合并
    app_service = client.app.state.agent_bridge_service
    saved_catalog = app_service.dsh_configs.save_runtime_config(
        "root",
        web_command=current2["web_command"],
        idle_timeout_minutes=120,
        base_url=BASE,
        model_configs=[{"id": "old", "context_window": 100, "max_tokens": 1, "supports_vision": False}],
        default_model="old",
        expected_edit_token=current2["edit_token"],
    )
    calls = []
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="", include_model_info=False: calls.append(
            (endpoint, api_key, include_model_info)
        ) or [{"id": "new", "context_window": 128_000, "supports_vision": True}],
    )
    synced = client.post(
        "/api/v1/agent-workspace/runtime-config/models/sync", headers=headers
    )
    assert synced.status_code == 200, synced.text
    payload = synced.json()
    assert payload["status"] == "succeeded"
    assert payload["changed"] is True
    assert payload["added"] == 1 and payload["removed"] == 1
    assert calls == [(BASE, "", True)]
    assert payload["config"]["model_configs"] == [{
        "id": "new", "context_window": 128_000, "max_tokens": 16384, "supports_vision": True,
    }]
    assert payload["config"]["default_model"] == "new"
    assert payload["config"]["model_sync_last_run_at"]
    assert payload["config"]["model_sync_last_summary"] == {
        "added": 1, "removed": 1, "total": 1, "changed": True,
    }

    # 非管理员不可手动同步；旧编辑令牌保存配置应冲突
    assert client.post(
        "/api/v1/agent-workspace/runtime-config/models/sync",
        headers={"X-Agent-Bridge-User": "user1"},
    ).status_code == 403
    conflict = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current2["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "expected_edit_token": saved_catalog["edit_token"],
        },
    )
    assert conflict.status_code == 409

    # DSH 别名等价
    alias = client.post("/api/v1/dsh/runtime-config/models/sync", headers=headers)
    assert alias.status_code == 200, alias.text
    assert alias.json()["status"] == "succeeded"


def test_manual_fetch_falls_back_to_saved_sync_key(client, monkeypatch):
    headers = {"X-Agent-Bridge-User": "root"}
    current = client.get("/api/v1/agent-workspace/runtime-config", headers=headers).json()
    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "idle_timeout_minutes": 120,
            "base_url": BASE,
            "model_sync_api_key": "saved-sync-key",
            "expected_edit_token": current["edit_token"],
        },
    )
    assert saved.status_code == 200, saved.text
    calls = []
    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="": calls.append(api_key) or [
            {"id": "m1", "context_window": 0, "context_source": "none"}
        ],
    )
    response = client.post(
        "/api/v1/agent-workspace/runtime-config/models", headers=headers, json={}
    )
    assert response.status_code == 200, response.text
    assert calls == ["saved-sync-key"]
    explicit = client.post(
        "/api/v1/agent-workspace/runtime-config/models",
        headers=headers,
        json={"api_key": "override-key"},
    )
    assert explicit.status_code == 200, explicit.text
    assert calls[-1] == "override-key"


# -- 调度器 --


def test_model_sync_scheduler_registers_refreshes_and_removes(service):
    from agent_bridge.system_config.model_sync_scheduler import (
        MODEL_SYNC_JOB_ID,
        ModelSyncScheduler,
    )

    scheduler = ModelSyncScheduler(service.dsh_configs)
    scheduler.start()
    try:
        status = scheduler.get_status()
        assert status["running"] is True
        assert status["enabled"] is False
        assert status["jobs"] == []

        _save_config(
            service,
            model_sync_enabled=True,
            model_sync_interval_minutes=15,
            model_sync_api_key="sync-key",
        )
        scheduler.refresh()
        status = scheduler.get_status()
        assert status["running"] is True
        assert status["enabled"] is True
        assert status["interval_minutes"] == 15
        assert status["base_url_configured"] is True
        assert len(status["jobs"]) == 1
        assert status["jobs"][0]["id"] == MODEL_SYNC_JOB_ID
        job = scheduler._scheduler.get_job(MODEL_SYNC_JOB_ID)
        assert job.trigger.interval == timedelta(minutes=15)
        assert job.max_instances == 1
        assert job.coalesce is True

        runtime = service.dsh_configs.get_runtime_config("root")
        _save_config(
            service,
            model_sync_enabled=False,
            model_sync_interval_minutes=15,
            expected_edit_token=runtime["edit_token"],
        )
        scheduler.refresh()
        assert scheduler.get_status()["jobs"] == []

        # 纳入服务级调度状态
        service.model_sync_scheduler = scheduler
        combined = service.get_scheduler_status("root")
        assert "model_sync" in combined
        assert combined["model_sync"]["running"] is True
    finally:
        scheduler.stop()
    assert scheduler.get_status()["running"] is False
    assert scheduler.get_status()["jobs"] == []


def test_model_sync_scheduler_requires_base_url(service):
    from agent_bridge.system_config.model_sync_scheduler import ModelSyncScheduler

    current = service.dsh_configs.get_runtime_config("root")
    service.dsh_configs.save_runtime_config(
        "root",
        web_command=current["web_command"],
        idle_timeout_minutes=120,
        base_url="",
        model_sync_enabled=True,
        expected_edit_token=current["edit_token"],
    )
    scheduler = ModelSyncScheduler(service.dsh_configs)
    scheduler.start()
    try:
        status = scheduler.get_status()
        assert status["running"] is True
        assert status["enabled"] is True
        assert status["base_url_configured"] is False
        assert status["jobs"] == []
    finally:
        scheduler.stop()


def test_saving_runtime_config_refreshes_scheduler_hook(service):
    from agent_bridge.system_config.model_sync_scheduler import (
        MODEL_SYNC_JOB_ID,
        ModelSyncScheduler,
    )

    scheduler = service.model_sync_scheduler
    scheduler.start()
    try:
        assert scheduler.get_status()["jobs"] == []
        _save_config(
            service,
            model_sync_enabled=True,
            model_sync_interval_minutes=20,
            model_sync_api_key="sync-key",
        )
        status = scheduler.get_status()
        assert status["jobs"][0]["id"] == MODEL_SYNC_JOB_ID
        assert (
            scheduler._scheduler.get_job(MODEL_SYNC_JOB_ID).trigger.interval
            == timedelta(minutes=20)
        )
    finally:
        scheduler.stop()


def test_model_sync_scheduler_run_job_invokes_service(service, monkeypatch):
    from agent_bridge.system_config.model_sync_scheduler import ModelSyncScheduler

    calls = []
    monkeypatch.setattr(
        service.dsh_configs,
        "run_model_sync",
        lambda: calls.append(True) or {"status": "succeeded", "added": 0, "removed": 0},
    )
    scheduler = ModelSyncScheduler(service.dsh_configs)
    scheduler._run_model_sync()
    assert calls == [True]


@pytest.fixture
def client(wm_paths):
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.api.app import create_app

    service = AgentBridgeService.create(wm_paths, {"root"})
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    service.access.create_user(actor="root", user_id="user1")
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    return TestClient(create_app(wm_paths, {"root"}))
