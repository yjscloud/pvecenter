"""租户级行为开关（R-2）。"""
from __future__ import annotations

from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _tenant(api, admin, tid: str) -> None:
    assert api.post(
        "/api/tenants", json={"id": tid, "name": tid.upper()}, headers=admin
    ).status_code == 200


def _user(api, admin, username: str, role: str, tenant: str) -> None:
    assert api.post(
        "/api/users",
        json={
            "username": username,
            "password": PASSWORD,
            "role": role,
            "tenant_id": tenant,
        },
        headers=admin,
    ).status_code == 200


def _login(api, username: str) -> dict:
    resp = api.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def test_tenant_settings_scope_and_ai_switch(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _tenant(api, admin, "beta")
    _user(api, admin, "ta", "tenant_admin", "acme")
    _user(api, admin, "tb", "tenant_admin", "beta")
    _user(api, admin, "op", "operator", "acme")
    # AI 入口要求 baseline.view（operator 默认没有），这里只加这一项用于验证开关
    for who in ("op", "tb"):
        assert api.put(
            f"/api/users/{who}",
            json={"permissions": ["baseline.view"], "set_permissions": True},
            headers=admin,
        ).status_code == 200
    ta, tb, op = _login(api, "ta"), _login(api, "tb"), _login(api, "op")

    # 平台侧默认关闭；先打开，才能验证「只关某个租户」
    assert api.put(
        "/api/ai/config", json={"enabled": True}, headers=admin
    ).status_code == 200

    defaults = api.get("/api/tenants/acme/settings", headers=ta)
    assert defaults.status_code == 200, defaults.text
    assert defaults.json()["ai_enabled"] is True
    assert defaults.json()["notify_tenant_admins"] is False

    # 跨租户读写 404
    assert api.get("/api/tenants/beta/settings", headers=ta).status_code == 404
    assert api.put(
        "/api/tenants/beta/settings",
        json={"ai_enabled": False},
        headers=ta,
    ).status_code == 404

    # 租户管理员关闭本租户 AI
    saved = api.put(
        "/api/tenants/acme/settings", json={"ai_enabled": False}, headers=ta
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["ai_enabled"] is False

    # 本租户成员的 AI 配置立即变为 disabled；另一租户不受影响
    mine = api.get("/api/ai/my-providers", headers=op)
    assert mine.status_code == 200, mine.text
    assert mine.json().get("enabled") is False
    other = api.get("/api/ai/my-providers", headers=tb)
    assert other.status_code == 200, other.text
    assert other.json().get("enabled") is not False

    # 没有 tenant.settings.manage 的账号不能改
    assert api.put(
        "/api/tenants/acme/settings",
        json={"notify_tenant_admins": True},
        headers=op,
    ).status_code == 403
