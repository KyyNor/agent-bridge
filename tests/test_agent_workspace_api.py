"""工作台 API 路由的泛化与别名兼容测试（issue #17）。

``/api/v1/agent-workspace/*`` 是统一入口（带 ``agent`` 参数），
``/api/v1/dsh/*`` 作为 DSH 别名保留，至少一个版本内语义等价。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    service = AgentBridgeService.create(wm_paths, {"root"})
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    service.access.create_user(actor="root", user_id="user1")
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupa")
    from agent_bridge.api.app import create_app

    return TestClient(create_app(wm_paths, {"root"}))


def test_agents_catalog_requires_login(client) -> None:
    """Agent 目录必须鉴权：未识别调用者返回 401。"""
    assert client.get("/api/v1/agent-workspace/agents").status_code == 401


def test_isolated_client_download_requires_login_and_serves_installed_file(client, wm_paths) -> None:
    url = "/api/v1/agent-workspace/client/download"
    headers = {"X-Agent-Bridge-User": "user1"}
    assert client.get(url, headers=headers).status_code == 404

    artifact = wm_paths.root / "downloads" / "AgentBridgeClient-win32-x64.exe"
    artifact.parent.mkdir()
    artifact.with_suffix(".zip").write_bytes(b"legacy archive")
    assert client.get(url, headers=headers).status_code == 404
    artifact.write_bytes(b"MZ portable executable")

    assert client.get(url).status_code == 401
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == f'attachment; filename="{artifact.name}"'
    assert response.content == artifact.read_bytes()


def test_agents_catalog_lists_all(client) -> None:
    response = client.get(
        "/api/v1/agent-workspace/agents", headers={"X-Agent-Bridge-User": "user1"}
    )
    assert response.status_code == 200
    agents = {item["agent"]: item for item in response.json()["agents"]}
    assert set(agents) == {"dsh", "pi", "dshbot", "orca", "kettu"}
    assert agents["pi"]["workspace_url"] == "/agent-workspace-pi/"
    assert agents["pi"]["shared_workspace_url"] == "/agent-workspace-pi-shared/"
    assert agents["dsh"]["workspace_url"] == "/agent-workspace/"
    assert agents["dshbot"]["workspace_url"] == "/agent-workspace-dshbot/"
    assert agents["dshbot"]["shared_workspace_url"] == "/agent-workspace-dshbot-shared/"
    assert agents["dshbot"]["supports_shared"] is True
    assert agents["dshbot"]["supports_terminal"] is False
    assert agents["orca"]["workspace_url"] == "/agent-workspace-orca/"
    assert agents["orca"]["shared_workspace_url"] == "/agent-workspace-orca-shared/"
    assert agents["orca"]["supports_shared"] is True
    assert agents["orca"]["supports_terminal"] is False
    assert agents["kettu"]["workspace_url"] == "/agent-workspace-kettu/"
    assert agents["kettu"]["shared_workspace_url"] == "/agent-workspace-kettu-shared/"
    assert agents["kettu"]["supports_shared"] is True
    assert agents["kettu"]["supports_terminal"] is False
    assert all("supports_profile" not in item for item in agents.values())
    assert agents["dsh"]["supports_terminal"] is True
    assert agents["pi"]["supports_terminal"] is True


def test_dsh_alias_matches_generic_route(client) -> None:
    """旧 ``/api/v1/dsh/*`` 与新 ``?agent=dsh`` 返回等价结果。"""
    headers = {"X-Agent-Bridge-User": "user1"}
    legacy = client.get("/api/v1/dsh/runtime?scope=personal", headers=headers)
    generic = client.get(
        "/api/v1/agent-workspace/runtime?agent=dsh&scope=personal", headers=headers
    )
    assert legacy.status_code == generic.status_code == 200
    legacy_body = legacy.json()
    generic_body = generic.json()
    assert legacy_body["scope"] == generic_body["scope"]
    assert legacy_body["status"] == generic_body["status"]
    assert generic_body["agent"] == "dsh"


def test_pi_runtime_route_distinct_from_dsh(client) -> None:
    headers = {"X-Agent-Bridge-User": "user1"}
    dsh = client.get("/api/v1/agent-workspace/runtime?agent=dsh", headers=headers).json()
    pi = client.get("/api/v1/agent-workspace/runtime?agent=pi", headers=headers).json()
    assert dsh["agent"] == "dsh"
    assert pi["agent"] == "pi"


def test_unknown_agent_is_rejected(client) -> None:
    headers = {"X-Agent-Bridge-User": "user1"}
    response = client.get("/api/v1/agent-workspace/runtime?agent=bogus", headers=headers)
    assert response.status_code >= 400


def test_pi_versions_endpoint(client) -> None:
    response = client.get(
        "/api/v1/agent-workspace/pi-versions", headers={"X-Agent-Bridge-User": "user1"}
    )
    assert response.status_code == 200
    payload = response.json()
    assert any(item.startswith("@agegr/pi-web@") for item in payload["packages"])
    assert "{port}" in payload["default_web_command"]


def test_workspace_authorize_accepts_agent_param(client) -> None:
    """未配置组时返回 4xx 而非 5xx：泛化路由行为与 DSH 一致。"""
    response = client.post(
        "/api/v1/agent-workspace/workspace/authorize?agent=pi&mode=terminal",
        headers={"X-Agent-Bridge-User": "user1"},
        json={"profile_key": None, "scope": "personal"},
    )
    assert response.status_code in {200, 400, 403}


def test_runtimes_admin_only(client) -> None:
    """未登录时管理接口必须拒绝。"""
    assert client.get("/api/v1/agent-workspace/runtimes").status_code in {401, 403}
    assert client.get("/api/v1/dsh/runtimes").status_code in {401, 403}

def test_runtime_config_persists_pi_web_command(client) -> None:
    """Pi 启动命令必须真正落库（历史上 Pydantic 会静默丢弃未知字段）。"""
    headers = {"X-Agent-Bridge-User": "root"}  # 运行配置是管理员接口
    current = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()

    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "pi_web_command": "pi-web --no-open --port {port} --hostname 127.0.0.1",
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "expected_edit_token": current.get("edit_token"),
        },
    )
    assert saved.status_code == 200, saved.text
    assert (
        saved.json()["pi_web_command"]
        == "pi-web --no-open --port {port} --hostname 127.0.0.1"
    )
    # 回读确认已持久化
    reread = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()
    assert reread["pi_web_command"] == saved.json()["pi_web_command"]


def test_runtime_config_persists_orca_command(client) -> None:
    """Orca 启动命令模板必须经 API 落库，并在旧客户端未携带时保留。"""
    headers = {"X-Agent-Bridge-User": "root"}
    current = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()
    command = "/opt/orca/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json"
    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "orca_command": command,
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "expected_edit_token": current.get("edit_token"),
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["orca_command"] == command

    current = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()
    legacy = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "expected_edit_token": current.get("edit_token"),
        },
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["orca_command"] == command, "旧客户端保存配置不得清空 Orca 启动命令"


def test_runtime_config_keeps_pi_command_when_field_absent(client) -> None:
    """旧客户端不传 pi_web_command 时，必须保留已保存值而不是重置为默认。"""
    headers = {"X-Agent-Bridge-User": "root"}
    custom = "pi-web --no-open --port {port} --hostname 127.0.0.0.1"
    current = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()
    saved = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "pi_web_command": custom,
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "expected_edit_token": current.get("edit_token"),
        },
    )
    assert saved.status_code == 200
    assert saved.json()["pi_web_command"] == custom

    # 旧客户端：完全不传该字段
    current = client.get(
        "/api/v1/agent-workspace/runtime-config", headers=headers
    ).json()
    legacy = client.put(
        "/api/v1/agent-workspace/runtime-config",
        headers=headers,
        json={
            "web_command": current["web_command"],
            "idle_timeout_minutes": current["idle_timeout_minutes"],
            "base_url": current["base_url"],
            "available_models": current["available_models"],
            "expected_edit_token": current.get("edit_token"),
        },
    )
    assert legacy.status_code == 200
    assert legacy.json()["pi_web_command"] == custom, "旧客户端保存配置不得清空 Pi 启动命令"


def test_runtime_config_round_trips_model_vision_and_legacy_edits(client) -> None:
    path = "/api/v1/agent-workspace/runtime-config"
    headers = {"X-Agent-Bridge-User": "root"}
    initial = client.get(path, headers=headers).json()
    assert initial["model_vision"] == {}
    payload = {"idle_timeout_minutes": 120, "available_models": ["vision", "text", "legacy"]}
    seeded = client.put(path, headers=headers, json={**payload, "expected_edit_token": initial["edit_token"]})
    assert seeded.status_code == 200, seeded.text
    assert seeded.json()["model_vision"] == {"vision": False, "text": False, "legacy": False}
    saved = client.put(path, headers=headers, json={
        **payload, "model_vision": {"vision": True, "text": False}, "expected_edit_token": seeded.json()["edit_token"],
    })
    assert saved.status_code == 200, saved.text
    config = client.get("/api/v1/dsh/runtime-config", headers=headers).json()
    assert config["model_vision"] == {"vision": True, "text": False}

    updated_payload = {**payload, "available_models": ["vision", "legacy", "gpt-4o"]}
    legacy = client.put("/api/v1/dsh/runtime-config", headers=headers, json={
        **updated_payload, "expected_edit_token": config["edit_token"],
    })
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["model_vision"] == {"vision": True, "gpt-4o": False}

    for vision_map, status in [({"unknown": True}, 400), ({"vision": "true"}, 422)]:
        rejected = client.put(path, headers=headers, json={
            **updated_payload, "model_vision": vision_map, "expected_edit_token": legacy.json()["edit_token"],
        })
        assert rejected.status_code == status, rejected.text
    assert client.get(path, headers=headers).json()["model_vision"] == {"vision": True, "gpt-4o": False}

    cleared = client.put(path, headers=headers, json={
        **updated_payload, "model_vision": {}, "expected_edit_token": legacy.json()["edit_token"],
    })
    assert cleared.status_code == 200, cleared.text
    assert client.get(path, headers=headers).json()["model_vision"] == {}


def test_runtime_config_rejects_competing_model_vision_edits(client) -> None:
    path = "/api/v1/agent-workspace/runtime-config"
    headers = {"X-Agent-Bridge-User": "root"}
    payload = {"idle_timeout_minutes": 120, "available_models": ["model", "other"]}
    assert client.put(path, headers=headers, json=payload).status_code == 200
    token = client.get(path, headers=headers).json()["edit_token"]

    def save(model_id: str):
        return client.put(path, headers=headers, json={
            **payload, "model_vision": {"model": model_id == "model", "other": model_id == "other"},
            "expected_edit_token": token,
        })

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, ["model", "other"]))
    assert sorted(response.status_code for response in results) == [200, 409]
    winner = next(response.json() for response in results if response.status_code == 200)
    assert client.get(path, headers=headers).json()["model_vision"] == winner["model_vision"]


def test_workspace_models_round_trip_and_legacy_put_preserves_distinct_limits(client) -> None:
    path = "/api/v1/agent-workspace/runtime-config"
    headers = {"X-Agent-Bridge-User": "root"}
    catalog = [
        {"id": " fast ", "context_window": 128_000, "max_tokens": 16_384, "supports_vision": False},
        {"id": "vision", "context_window": 400_000, "max_tokens": 32_768, "supports_vision": True},
    ]
    current = client.get(path, headers=headers).json()
    base = {"idle_timeout_minutes": 120}
    response = client.put(path, headers=headers, json={
        **base, "model_configs": catalog, "default_model": "vision", "expected_edit_token": current["edit_token"],
    })
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["model_configs"] == [{**catalog[0], "id": "fast"}, catalog[1]]
    assert saved["default_model"] == "vision"
    assert client.get("/api/v1/dsh/runtime-config", headers=headers).json() == saved
    assert client.put(path, headers=headers, json={
        **base, "model_configs": [{"id": "vision", "context_window": 0}], "expected_edit_token": current["edit_token"],
    }).status_code == 409

    legacy_request = {**base, "available_models": ["vision", "fast"], "context_window": 0, "max_tokens": 0}
    reordered = client.put(path, headers=headers, json=legacy_request)
    assert reordered.status_code == 200, reordered.text
    assert reordered.json()["model_configs"] == saved["model_configs"][::-1]
    assert reordered.json()["default_model"] == "vision"
    assert client.put(path, headers=headers, json={**legacy_request, "context_window": 200_000}).status_code == 400

    updated = client.put(path, headers=headers, json={
        **base, "model_configs": [{"id": "vision", "context_window": 0}, {"id": "fast"}, {"id": "new"}],
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["model_configs"] == [
        {**catalog[1], "context_window": 0}, {**catalog[0], "id": "fast"},
        {"id": "new", "context_window": 0, "max_tokens": 0, "supports_vision": False},
    ]
    assert updated.json()["default_model"] == "vision"


@pytest.mark.parametrize(("extra", "status"), [
    ({"model_configs": [{"id": "m"}, {"id": " m"}]}, 400),
    ({"model_configs": [{"id": "m", "context_window": -1}]}, 422),
    ({"model_configs": [{"id": "m", "context_window": True}]}, 422),
    ({"model_configs": [{"id": "m", "max_tokens": 12.5}]}, 422),
    ({"model_configs": [{"id": "m", "supports_vision": "true"}]}, 422),
    ({"model_configs": [{"id": "m"}], "default_model": "other"}, 400),
    ({"model_configs": [{"id": "m"}], "available_models": []}, 400),
])
def test_model_catalog_rejects_invalid_edits(client, extra, status) -> None:
    path = "/api/v1/agent-workspace/runtime-config"
    headers = {"X-Agent-Bridge-User": "root"}
    response = client.put(path, headers=headers, json={"idle_timeout_minutes": 120, **extra})
    assert response.status_code == status, response.text
    assert client.get(path, headers=headers).json()["model_configs"] == []


def test_client_session_ttl_limits_and_legacy_updates(client) -> None:
    path = "/api/v1/agent-workspace/runtime-config"
    headers = {"X-Agent-Bridge-User": "root"}
    config = client.get(path, headers=headers).json()
    assert config["client_session_ttl_minutes"] == 720
    for value, expected in [(14, 422), (43201, 422), (15.5, 422), (15, 200), (43200, 200), (None, 200)]:
        payload = {
            "idle_timeout_minutes": 120, "expected_edit_token": config["edit_token"],
            "client_session_ttl_minutes": value,
        }
        response = client.put(path, headers=headers, json=payload)
        assert response.status_code == expected, response.text
        if expected == 200:
            config = response.json()
            assert config["client_session_ttl_minutes"] == (value or 43200)
    legacy = client.put("/api/v1/dsh/runtime-config", headers=headers, json={
        "idle_timeout_minutes": 60, "expected_edit_token": config["edit_token"],
    })
    assert legacy.status_code == 200
    saved = client.get(path, headers=headers).json()
    assert saved["idle_timeout_minutes"] == 60
    assert saved["client_session_ttl_minutes"] == 43200


def test_web_workspace_mode_requires_isolated_client_ua(client, monkeypatch) -> None:
    """Web 工作台：授权/启动入口在 UA 守门校验失败时拒绝且不触碰 runtime，终端保持可用。"""
    import agent_bridge.agent_workspace.web_mode as web_mode

    service = client.app.state.agent_bridge_service
    calls: list[tuple] = []

    class FakeRuntime:
        def authorize_workspace(self, user_id, *, profile_key, scope="personal", session_expires_at=None):
            calls.append(("authorize", user_id, profile_key, scope))
            return {
                "agent": "dsh",
                "user_id": user_id,
                "scope": scope,
                "status": "running",
                "profile_key": profile_key,
                "workspace_url": "/agent-workspace/",
            }

        def ensure_running(self, user_id, *, scope="personal"):
            calls.append(("ensure", user_id, scope))
            return {"agent": "dsh", "user_id": user_id, "scope": scope, "status": "running"}

    service.workspace_runtime = lambda agent, mode="web": FakeRuntime()
    headers = {"X-Agent-Bridge-User": "user1"}
    client_headers = {**headers, "User-Agent": web_mode.ISOLATED_CLIENT_UA_TOKEN}

    for method, path, body in (
        ("post", "/api/v1/agent-workspace/workspace/authorize?agent=dsh&mode=web", {"profile_key": None}),
        ("post", "/api/v1/dsh/workspace/authorize?mode=web", {"profile_key": None}),
        ("post", "/api/v1/agent-workspace/runtime/ensure?agent=dsh&mode=web", None),
        ("post", "/api/v1/dsh/runtime/ensure?mode=web", None),
    ):
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 400, response.text
        assert "专用隔离客户端" in response.text
        assert "网页终端" in response.text
    assert calls == [], "UA 守门必须在查询/启动 runtime 之前结束"

    # 携带合法隔离客户端 UA 放行。
    authorized = client.post(
        "/api/v1/agent-workspace/workspace/authorize?agent=dsh&mode=web",
        headers=client_headers,
        json={"profile_key": None, "scope": "personal"},
    )
    assert authorized.status_code == 200, authorized.text
    ensured = client.post(
        "/api/v1/agent-workspace/runtime/ensure?agent=dsh&mode=web",
        headers=client_headers,
    )
    assert ensured.status_code == 200, ensured.text
    assert calls == [("authorize", "user1", None, "personal"), ("ensure", "user1", "personal")]

    # 显式关闭总开关时，即使隔离客户端 UA 也被拒绝。
    monkeypatch.setattr(web_mode, "WEB_WORKSPACE_ENABLED", False)
    disabled = client.post(
        "/api/v1/agent-workspace/workspace/authorize?agent=dsh&mode=web",
        headers=client_headers,
        json={"profile_key": None, "scope": "personal"},
    )
    assert disabled.status_code == 400, disabled.text
    assert "Web 工作台已临时禁用" in disabled.text

    terminal = client.post(
        "/api/v1/agent-workspace/workspace/authorize?agent=dsh&mode=terminal",
        headers=headers,
        json={"profile_key": None, "scope": "personal"},
    )
    assert terminal.status_code == 200, terminal.text


def test_dsh_merge_requires_explicit_confirmation(client) -> None:
    url = "/api/v1/agent-workspace/dsh-merge"
    assert client.get(url).status_code == 401
    headers = {"X-Agent-Bridge-User": "user1"}
    assert client.get(url, headers=headers).json() == {"state": "unavailable"}
    assert client.post(url, json={}, headers=headers).status_code == 422
    assert client.post(url, json={"confirm": False}, headers=headers).status_code == 422
    assert client.post(
        url, json={"confirm": True}, headers={**headers, "Origin": "https://other.example"},
    ).status_code == 403
