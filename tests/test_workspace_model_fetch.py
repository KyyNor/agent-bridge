"""工作台模型列表自动获取：端点解析、兼容兜底、鉴权与错误。"""
from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from agent_bridge.core.domain import ValidationError
from agent_bridge.dsh.model_fetch import fetch_workspace_models

BASE = "https://gateway.example/v1"


@pytest.fixture
def client(wm_paths):
    from agent_bridge.app.service import AgentBridgeService
    from agent_bridge.api.app import create_app

    service = AgentBridgeService.create(wm_paths, {"root"})
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    service.access.create_user(actor="root", user_id="user1")
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    return TestClient(create_app(wm_paths, {"root"}))


@respx.mock
def test_parses_direct_metadata_fields_and_sends_only_temporary_key():
    route = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "vllm-model", "max_model_len": 131_072},
                    {
                        "id": "bifrost-model",
                        "context_length": 200_000,
                        "max_input_tokens": 190_000,
                        "max_output_tokens": 8_192,
                        "modalities": {"input": ["text", "image"]},
                    },
                    {"id": "input-tokens-model", "max_input_tokens": 64_000},
                    {"id": "bare-model"},
                ],
            },
        )
    )
    respx.get("https://gateway.example/api/models/details").respond(404)
    respx.get(f"{BASE}/models/bare-model").respond(401)

    models = fetch_workspace_models(BASE, api_key="task-secret")

    assert route.calls.last.request.headers["authorization"] == "Bearer task-secret"
    by_id = {item["id"]: item for item in models}
    assert by_id["vllm-model"] == {
        "id": "vllm-model", "context_window": 131_072, "context_source": "models",
    }
    assert by_id["bifrost-model"] == {
        "id": "bifrost-model", "context_window": 200_000, "context_source": "models",
        "max_output_tokens": 8_192, "supports_vision": True,
    }
    assert by_id["input-tokens-model"]["context_window"] == 64_000
    assert by_id["input-tokens-model"]["context_source"] == "models"
    assert by_id["bare-model"] == {
        "id": "bare-model", "context_window": 0, "context_source": "none",
    }


@respx.mock
def test_management_details_endpoint_fills_missing_context_and_vision():
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}]})
    )
    respx.get("https://gateway.example/api/models/details").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [
                    {
                        "id": "m1",
                        "context_length": 131_072,
                        "max_output_tokens": 16_384,
                        "architecture": {"input_modalities": ["text", "image"]},
                    },
                    {"model": "m2", "max_input_tokens": 65_536},
                ]
            },
        )
    )
    single = respx.get(f"{BASE}/models/m1").respond(500)

    models = fetch_workspace_models(BASE)

    by_id = {item["id"]: item for item in models}
    assert by_id["m1"] == {
        "id": "m1", "context_window": 131_072, "context_source": "details",
        "max_output_tokens": 16_384, "supports_vision": True,
    }
    assert by_id["m2"] == {
        "id": "m2", "context_window": 65_536, "context_source": "details",
    }
    assert not single.called


@respx.mock
def test_single_model_endpoint_fills_remaining_context():
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "m1"}]})
    )
    respx.get("https://gateway.example/api/models/details").respond(401)
    detail = respx.get(f"{BASE}/models/m1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "m1",
                "context_length": 8_192,
                "max_output_tokens": 2_048,
                "modalities": {"input": ["text"]},
            },
        )
    )

    models = fetch_workspace_models(BASE)

    assert detail.called
    assert models == [{
        "id": "m1", "context_window": 8_192, "context_source": "model",
        "max_output_tokens": 2_048, "supports_vision": False,
    }]


@respx.mock
def test_no_api_key_sends_no_authorization_header():
    route = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": "m1", "context_window": 128_000, "modalities": {"input": ["text"]}}]},
        )
    )
    models = fetch_workspace_models(BASE)
    assert models[0]["context_window"] == 128_000
    assert "authorization" not in route.calls.last.request.headers


@respx.mock
def test_primary_endpoint_errors_are_clear_and_do_not_leak_key():
    auth = respx.get(f"{BASE}/models").mock(return_value=httpx.Response(401, text="bad key task-secret"))
    with pytest.raises(ValidationError) as exc:
        fetch_workspace_models(BASE, api_key="task-secret")
    assert "鉴权失败" in str(exc.value)
    assert "task-secret" not in str(exc.value)
    assert auth.called

    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(500, text="boom task-secret"))
    with pytest.raises(ValidationError) as exc:
        fetch_workspace_models(BASE, api_key="task-secret")
    assert "HTTP 500" in str(exc.value)
    assert "task-secret" not in str(exc.value)

    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, text="not-json"))
    with pytest.raises(ValidationError, match="不是合法 JSON"):
        fetch_workspace_models(BASE)

    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": {"x": 1}}))
    with pytest.raises(ValidationError, match="响应格式"):
        fetch_workspace_models(BASE)


@respx.mock
def test_timeout_and_network_errors_are_clear():
    respx.get(f"{BASE}/models").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ValidationError, match="超时"):
        fetch_workspace_models(BASE)

    respx.get(f"{BASE}/models").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ValidationError, match="无法连接"):
        fetch_workspace_models(BASE)


def test_fetch_endpoint_requires_admin(client):
    for path in (
        "/api/v1/agent-workspace/runtime-config/models",
        "/api/v1/dsh/runtime-config/models",
    ):
        assert client.post(path, headers={"X-Agent-Bridge-User": "user1"}, json={}).status_code == 403
        assert client.post(path, json={}).status_code in {401, 403}


def test_fetch_endpoint_uses_saved_base_url_and_hides_key(client, monkeypatch):
    headers = {"X-Agent-Bridge-User": "root"}
    current = client.get("/api/v1/agent-workspace/runtime-config", headers=headers).json()
    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": "http://saved.example/v1/",
            "expected_edit_token": current["edit_token"],
        },
    )
    assert saved.status_code == 200, saved.text

    calls = []

    def fake_fetch(endpoint: str, *, api_key: str = ""):
        calls.append((endpoint, api_key))
        return [{
            "id": "m1", "context_window": 128_000, "context_source": "models",
            "supports_vision": True,
        }]

    monkeypatch.setattr("agent_bridge.dsh.config.fetch_workspace_models", fake_fetch)
    bad_key = client.post(
        "/api/v1/agent-workspace/runtime-config/models",
        headers=headers,
        json={"api_key": "line1\nline2"},
    )
    assert bad_key.status_code == 400
    assert "格式不正确" in bad_key.text
    assert "line1" not in bad_key.text
    response = client.post(
        "/api/v1/agent-workspace/runtime-config/models",
        headers=headers,
        json={"api_key": "fetch-only-secret"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["base_url"] == "http://saved.example/v1"
    assert payload["models"][0]["id"] == "m1"
    assert "fetch-only-secret" not in response.text
    assert calls == [("http://saved.example/v1", "fetch-only-secret")]
    stored = client.get("/api/v1/agent-workspace/runtime-config", headers=headers)
    assert "fetch-only-secret" not in stored.text


def test_fetch_endpoint_alias_and_missing_base_url(client, monkeypatch):
    headers = {"X-Agent-Bridge-User": "root"}
    response = client.post("/api/v1/dsh/runtime-config/models", headers=headers, json={})
    assert response.status_code == 400, response.text
    assert "Base URL" in response.json()["detail"]

    monkeypatch.setattr(
        "agent_bridge.dsh.config.fetch_workspace_models",
        lambda endpoint, *, api_key="": [{"id": "a", "context_window": 0, "context_source": "none"}],
    )
    explicit = client.post(
        "/api/v1/dsh/runtime-config/models",
        headers=headers,
        json={"base_url": "http://explicit.example/v1", "api_key": "k"},
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["base_url"] == "http://explicit.example/v1"


def test_runtime_config_saves_small_context_window(client):
    headers = {"X-Agent-Bridge-User": "root"}
    path = "/api/v1/agent-workspace/runtime-config"
    response = client.put(path, headers=headers, json={
        "idle_timeout_minutes": 120,
        "model_configs": [{"id": "small", "context_window": 8_000, "max_tokens": 2_048}],
        "default_model": "small",
    })
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["model_configs"] == [{
        "id": "small", "context_window": 8_000, "max_tokens": 2_048, "supports_vision": False,
    }]
    assert saved["default_model"] == "small"
