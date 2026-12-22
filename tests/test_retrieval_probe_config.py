from fastapi.testclient import TestClient

from agent_bridge.api.app import create_app
from agent_bridge.storage.sqlite import SQLiteStore


def test_retrieval_probe_llm_config_round_trip(wm_paths) -> None:
    store = SQLiteStore(wm_paths.db_path)
    store.init_schema()
    saved = store.save_retrieval_probe_llm_config(
        base_url="http://llm.test/v1",
        model="qwen2.5-3b-instruct",
        api_key="secret",
        clear_api_key=False,
    )
    assert saved["api_key"] == "secret"
    assert store.get_retrieval_probe_llm_config()["model"] == "qwen2.5-3b-instruct"


def test_llm_config_api_masks_preserves_and_clears_key(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        response = client.put("/api/v1/retrieval-probe/llm-config", headers=headers, json={
            "base_url": "http://llm.test/v1", "model": "small", "api_key": "secret",
        })
        assert response.status_code == 200
        assert response.json()["api_key_set"] is True
        assert "api_key" not in response.json()
        retained = client.put("/api/v1/retrieval-probe/llm-config", headers=headers, json={
            "base_url": "http://llm.test/v1", "model": "small", "api_key": "",
        })
        assert retained.json()["api_key_set"] is True
        cleared = client.put("/api/v1/retrieval-probe/llm-config", headers=headers, json={
            "base_url": "http://llm.test/v1", "model": "small", "clear_api_key": True,
        })
        assert cleared.json()["api_key_set"] is False


def test_llm_config_api_clears_to_unconfigured_and_validates_empty_combinations(wm_paths) -> None:
    from agent_bridge.app.service import AgentBridgeService

    app = create_app(wm_paths, admins={"root"})
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        path = "/api/v1/retrieval-probe/llm-config"
        initial = client.get(path, headers=headers)
        assert initial.status_code == 200
        assert initial.json()["base_url"] == ""
        assert initial.json()["model"] == ""
        assert initial.json()["api_key_set"] is False

        saved = client.put(path, headers=headers, json={
            "base_url": "https://example.com/v1", "model": "small", "api_key": "secret",
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["base_url"] == "https://example.com/v1"
        assert saved.json()["model"] == "small"
        assert saved.json()["api_key_set"] is True

        # 只填一半视为非法组合（400，不是 422）。
        for partial in (
            {"base_url": "", "model": "small"},
            {"base_url": "https://example.com/v1", "model": ""},
        ):
            rejected = client.put(path, headers=headers, json=partial)
            assert rejected.status_code == 400, rejected.text
            assert "同时" in rejected.json()["detail"]
        bad_clear = client.put(path, headers=headers, json={
            "base_url": "", "model": "", "api_key": "new-secret",
        })
        assert bad_clear.status_code == 400
        # 非法 URL 校验保持原样（不会因允许空值而放松）
        invalid_url = client.put(path, headers=headers, json={
            "base_url": "ftp://example.com/v1", "model": "small",
        })
        assert invalid_url.status_code == 400

        cleared = client.put(
            path,
            headers=headers,
            json={
                "base_url": "",
                "model": "",
                "api_key": "",
                "clear_api_key": True,
                "expected_edit_token": saved.json()["edit_token"],
            },
        )
        assert cleared.status_code == 200, cleared.text
        body = cleared.json()
        assert body["base_url"] == ""
        assert body["model"] == ""
        assert body["api_key_set"] is False
        assert body["edit_token"] != saved.json()["edit_token"]
        after = client.get(path, headers=headers).json()
        assert after["base_url"] == ""
        assert after["model"] == ""
        assert after["api_key_set"] is False
        assert after["edit_token"] == body["edit_token"]

        # 清空后重新保存其他值正常
        restored = client.put(
            path,
            headers=headers,
            json={
                "base_url": "http://llm.internal/v1",
                "model": "other",
                "api_key": "key-2",
                "expected_edit_token": body["edit_token"],
            },
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["base_url"] == "http://llm.internal/v1"
        assert restored.json()["model"] == "other"
        assert restored.json()["api_key_set"] is True

        # 清空后 REST 消费方视为未配置，不保留旧连接
        service: AgentBridgeService = app.state.agent_bridge_service
        client.put(path, headers=headers, json={"base_url": "", "model": ""})
        stored = service.store.get_retrieval_probe_llm_config()
        assert stored["base_url"] == ""
        assert stored["model"] == ""
        assert stored["api_key"] == ""
