"""租户私有角色（F-4 / P0-25）。

覆盖：创建时归属、列表按租户过滤、跨租户修改/删除/额度 404、
租户管理员不能创建超出自身权限的角色。
"""
from __future__ import annotations

from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _tenant(api, admin, tid: str) -> None:
    assert api.post(
        "/api/tenants", json={"id": tid, "name": tid.upper()}, headers=admin
    ).status_code == 200


def _user(api, admin, username: str, role: str, tenant: str) -> None:
    resp = api.post(
        "/api/users",
        json={
            "username": username,
            "password": PASSWORD,
            "role": role,
            "tenant_id": tenant,
        },
        headers=admin,
    )
    assert resp.status_code == 200, resp.text


def _login(api, username: str) -> dict:
    resp = api.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _role(api, admin, role_id: str, tenant: str | None, perms=None):
    body = {
        "id": role_id,
        "name": role_id,
        "permissions": perms or ["vm.view", "vm.power"],
    }
    if tenant:
        body["tenant_id"] = tenant
    return api.post("/api/roles", json=body, headers=admin)


def test_roles_are_scoped_by_tenant(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _tenant(api, admin, "beta")
    _user(api, admin, "ta", "tenant_admin", "acme")
    ta = _login(api, "ta")

    assert _role(api, admin, "acme-ops", "acme").status_code == 200
    assert _role(api, admin, "beta-ops", "beta").status_code == 200
    assert _role(api, admin, "global-ops", None).status_code == 200

    # 租户管理员只能看到「本租户 + 全局」
    visible = api.get("/api/roles", headers=ta)
    assert visible.status_code == 200, visible.text
    ids = {item["id"] for item in visible.json()}
    assert "acme-ops" in ids and "global-ops" in ids
    assert "beta-ops" not in ids

    # 跨租户改 / 删 / 查额度一律 404
    assert api.put(
        "/api/roles/beta-ops",
        json={"name": "x", "permissions": ["vm.view"]},
        headers=ta,
    ).status_code == 404
    assert api.delete("/api/roles/beta-ops", headers=ta).status_code == 404
    assert api.get("/api/roles/beta-ops/quota", headers=ta).status_code == 404
    # 全局角色由平台管理，租户管理员同样不能碰
    assert api.delete("/api/roles/global-ops", headers=ta).status_code == 404


def test_tenant_admin_creates_role_in_own_tenant_only(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _tenant(api, admin, "beta")
    _user(api, admin, "ta2", "tenant_admin", "acme")
    ta = _login(api, "ta2")

    created = api.post(
        "/api/roles",
        json={
            "id": "ta-made",
            "name": "ta-made",
            "permissions": ["vm.view", "vm.power"],
            # 故意传别的租户：后端必须忽略，强制落在本租户
            "tenant_id": "beta",
        },
        headers=ta,
    )
    assert created.status_code == 200, created.text
    assert created.json().get("tenant_id") == "acme"

    # 超出自身权限的权限包被拒
    denied = api.post(
        "/api/roles",
        json={
            "id": "too-strong",
            "name": "too-strong",
            "permissions": ["users.manage"],
        },
        headers=ta,
    )
    assert denied.status_code == 403, denied.text
