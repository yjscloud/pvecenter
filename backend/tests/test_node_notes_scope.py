"""节点备注的租户作用域（F-6 / P0-6）。"""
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


def test_tenant_note_overrides_global_and_is_isolated(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _tenant(api, admin, "beta")
    _user(api, admin, "ta", "tenant_admin", "acme")
    _user(api, admin, "tb", "tenant_admin", "beta")
    ta, tb = _login(api, "ta"), _login(api, "tb")

    # 超管写全局
    assert api.put(
        "/api/node-notes", json={"pve1": "global"}, headers=admin
    ).status_code == 200
    # 租户管理员写本租户
    saved = api.put(
        "/api/node-notes?scope=tenant", json={"pve1": "acme-only"}, headers=ta
    )
    assert saved.status_code == 200, saved.text
    assert saved.json().get("tenant_id") == "acme"

    # 本租户读到覆盖值；别的租户仍是全局值
    assert api.get("/api/node-notes", headers=ta).json()["notes"]["pve1"] == "acme-only"
    assert api.get("/api/node-notes", headers=tb).json()["notes"]["pve1"] == "global"

    # 没有对应权限的账号不能写
    _user(api, admin, "op", "operator", "acme")
    op = _login(api, "op")
    assert api.put(
        "/api/node-notes?scope=tenant", json={"pve1": "x"}, headers=op
    ).status_code == 403
    assert api.put(
        "/api/node-notes", json={"pve1": "x"}, headers=op
    ).status_code == 403
