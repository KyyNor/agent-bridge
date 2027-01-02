from __future__ import annotations

import time

import jwt
import pytest
from fastapi.testclient import TestClient

from agent_bridge.agent_workspace.capability import shared_runtime_capability_key
from agent_bridge.api.app import create_app
from agent_bridge.core.domain import AccessDenied


PASSWORD = "internal-admin-123"
NEW_PASSWORD = "internal-admin-456"


def test_bare_browser_can_initialize_password_and_switch_to_admin(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    client = TestClient(app)

    assert client.get("/api/v1/auth/admin/status").json() == {
        "configured": False,
        "active": False,
        "subject_user_id": None,
    }
    assert client.get("/api/v1/access/groups").status_code == 401

    login = client.post("/api/v1/auth/admin/session", json={"password": PASSWORD})

    assert login.status_code == 200
    assert login.json() == {
        "configured": True,
        "active": True,
        "initialized": True,
        "subject_user_id": "anonymous",
    }
    assert "agent_bridge_admin=" in login.headers["set-cookie"]
    assert "HttpOnly" in login.headers["set-cookie"]
    assert client.get("/api/v1/access/groups").status_code == 200
    assert client.get("/api/v1/access/me").json()["is_maintenance_admin"] is True

    with app.state.agent_bridge_service.store.connect() as conn:
        stored = conn.execute(
            "SELECT password_hash FROM admin_access_config WHERE id = 1"
        ).fetchone()[0]
    assert stored.startswith("pbkdf2_sha256$")
    assert PASSWORD not in stored


def test_existing_identity_can_switch_without_replacing_sso_cookie(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    client = TestClient(app)

    login = client.post(
        "/api/v1/auth/admin/session",
        headers={"X-Agent-Bridge-User": "alice"},
        json={"password": PASSWORD},
    )

    assert login.status_code == 200
    assert login.json()["subject_user_id"] == "alice"
    assert client.get("/api/v1/auth/admin/status").json() == {
        "configured": True,
        "active": True,
        "subject_user_id": "alice",
    }
    client.delete("/api/v1/auth/admin/session")
    assert client.get(
        "/api/v1/access/me", headers={"X-Agent-Bridge-User": "alice"}
    ).json()["is_maintenance_admin"] is False


def test_configured_password_rejects_wrong_value_and_accepts_correct_value(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    first = TestClient(app)
    assert first.post("/api/v1/auth/admin/session", json={"password": PASSWORD}).status_code == 200

    second = TestClient(app)
    assert second.post(
        "/api/v1/auth/admin/session", json={"password": "wrong-password"}
    ).status_code == 401
    assert second.get("/api/v1/access/groups").status_code == 401
    assert second.post(
        "/api/v1/auth/admin/session", json={"password": PASSWORD}
    ).status_code == 200
    assert second.get("/api/v1/access/groups").status_code == 200


def test_changing_password_invalidates_existing_admin_sessions(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    client = TestClient(app)
    client.post("/api/v1/auth/admin/session", json={"password": PASSWORD})

    changed = client.put(
        "/api/v1/auth/admin/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )

    assert changed.status_code == 200
    assert changed.json() == {"updated": True}
    assert client.get("/api/v1/auth/admin/status").json()["active"] is False
    assert client.get("/api/v1/access/groups").status_code == 401
    assert client.post(
        "/api/v1/auth/admin/session", json={"password": PASSWORD}
    ).status_code == 401
    assert client.post(
        "/api/v1/auth/admin/session", json={"password": NEW_PASSWORD}
    ).status_code == 200


def test_password_change_requires_admin_identity_and_current_password(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    client = TestClient(app)
    client.post("/api/v1/auth/admin/session", json={"password": PASSWORD})
    client.delete("/api/v1/auth/admin/session")

    denied = client.put(
        "/api/v1/auth/admin/password",
        headers={"X-Agent-Bridge-User": "alice"},
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    wrong = client.put(
        "/api/v1/auth/admin/password",
        headers={"X-Agent-Bridge-User": "root"},
        json={"current_password": "wrong-password", "new_password": NEW_PASSWORD},
    )

    assert denied.status_code == 403
    assert wrong.status_code == 401


def test_password_admin_uses_existing_cross_group_data_bypass(wm_paths) -> None:
    app = create_app(wm_paths, admins={"root"})
    setup = TestClient(app)
    root = {"X-Agent-Bridge-User": "root"}
    setup.post(
        "/api/v1/access/groups",
        headers=root,
        json={"group_key": "team-a", "name": "A 组"},
    )
    setup.post(
        "/api/v1/access/groups",
        headers=root,
        json={"group_key": "team-b", "name": "B 组"},
    )
    setup.put(
        "/api/v1/access/memberships",
        headers=root,
        json={"user_id": "alice", "group_key": "team-a"},
    )
    setup.put(
        "/api/v1/access/memberships",
        headers=root,
        json={"user_id": "bob", "group_key": "team-b"},
    )
    created = setup.post(
        "/api/v1/kbs",
        headers={"X-Agent-Bridge-User": "alice"},
        json={"slug": "private-a", "name": "A 组私有知识库", "visibility": "group"},
    )
    assert created.status_code == 200
    assert setup.get(
        "/api/v1/kbs", headers={"X-Agent-Bridge-User": "bob"}
    ).json() == []

    password_admin = TestClient(app)
    password_admin.post("/api/v1/auth/admin/session", json={"password": PASSWORD})
    visible = password_admin.get("/api/v1/kbs")

    assert visible.status_code == 200
    assert [item["slug"] for item in visible.json()] == ["private-a"]


@pytest.mark.parametrize("admin_only, with_sso", [(True, True), (False, True), (False, False)])
def test_admin_workspace_uses_admin_expiry_and_revokes_exiting_actors(
    wm_paths, monkeypatch, admin_only, with_sso,
):
    secret = "test-admin-and-sso-session-secret-12345"
    wm_paths.config_dir.mkdir(parents=True, exist_ok=True)
    wm_paths.server_config_path.write_text(f'[identity]\nsso_secret = "{secret}"\n', encoding="utf-8")
    app = create_app(wm_paths, admins={"root"})
    service = app.state.agent_bridge_service
    service.access.upsert_group(actor="root", group_key="team", name="测试组")
    service.access.set_user_group(actor="root", user_id="root", group_key="team")
    service.governance.upsert_profile("root", "safe", "安全平面", "", "active")
    client = TestClient(app)
    if with_sso:
        client.cookies.set("agent_bridge_sso", jwt.encode({"user_id": "alice", "exp": int(time.time()) + 300}, secret))
    login = client.post("/api/v1/auth/admin/session", json={"password": PASSWORD})
    assert login.json()["subject_user_id"] == ("alice" if with_sso else "anonymous")
    admin_secret = service.store.access_control.get_admin_access_config()["session_secret"]
    claims = jwt.decode(login.cookies["agent_bridge_admin"], admin_secret, algorithms=["HS256"])

    monkeypatch.setattr(service.pi, "ensure_running", lambda user, *, workspace: {"status": "running"})
    response = client.post(
        "/api/v1/agent-workspace/workspace/authorize?agent=pi",
        headers={"User-Agent": "AgentBridgeClient/1.0"}, json={"profile_key": "safe"},
    )
    assert response.status_code == 200, response.text
    registry = service.pi.capabilities
    admin = registry.current_for_user("root")
    assert admin.expires_at_monotonic == pytest.approx(time.monotonic() + claims["exp"] - time.time(), abs=0.1)
    base = registry.issue(user_id="alice", profile_key="safe", owner_group_key="team")
    shared = registry.issue(
        user_id="root", profile_key="safe", owner_group_key="team",
        key=shared_runtime_capability_key("root"), ttl_seconds=None,
    )
    if admin_only:
        assert client.delete("/api/v1/auth/admin/session").status_code == 200
    else:
        assert client.post("/api/v1/auth/logout", follow_redirects=False).status_code == 303
    with pytest.raises(AccessDenied):
        registry.require(admin.token)
    if with_sso and not admin_only:
        with pytest.raises(AccessDenied):
            registry.require(base.token)
    else:
        assert registry.require(base.token) == base
    assert registry.require(shared.token) == shared


def test_invalid_admin_cookie_cannot_revoke_workspace_capabilities(wm_paths):
    app = create_app(wm_paths, admins={"root"})
    client = TestClient(app)
    registry = app.state.agent_bridge_service.dsh.capabilities
    admin = registry.issue(user_id="root", profile_key="safe", owner_group_key="team")
    headers = {"Cookie": "agent_bridge_admin=invalid", "X-Agent-Bridge-User": "root"}
    assert client.delete("/api/v1/auth/admin/session", headers=headers).status_code == 200
    assert client.post("/api/v1/auth/logout", headers=headers, follow_redirects=False).status_code == 303
    assert registry.require(admin.token) == admin
