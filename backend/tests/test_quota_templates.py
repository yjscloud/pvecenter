"""额度模板（P2-3）：保存 / 复用 / 删除不影响已下发值。"""
from __future__ import annotations

from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _user(api, admin, name: str, tenant: str = "default", role: str = "viewer") -> None:
    assert api.post(
        "/api/users",
        json={"username": name, "password": PASSWORD, "role": role, "tenant_id": tenant},
        headers=admin,
    ).status_code == 200


def _login(api, name: str) -> dict:
    resp = api.post("/api/auth/login", json={"username": name, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _create(api, headers, name: str, count: int = 2, tenant: str = "") -> dict:
    resp = api.post(
        "/api/quota/templates",
        json={
            "name": name,
            "quota": {"vm": {"count": count}},
            "tenant_id": tenant,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_template_apply_then_delete_keeps_applied_quota(api) -> None:
    admin = auth_headers(api)
    _user(api, admin, "tpl-u1")
    _user(api, admin, "tpl-u2")

    created = _create(api, admin, "small")
    assert created["name"] == "small"
    assert created["tenant_id"] == ""
    assert created["quota"]["vm"]["count"] == 2

    listed = api.get("/api/quota/templates", headers=admin)
    assert listed.status_code == 200, listed.text
    assert [item["name"] for item in listed.json()] == ["small"]

    resp = api.post(
        f"/api/quota/templates/{created['id']}/apply",
        json={"usernames": ["tpl-u1", "tpl-u2", "missing"], "reason": "ticket-7"},
        headers=admin,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == 2
    result = {item["username"]: item["ok"] for item in body["results"]}
    assert result == {"tpl-u1": True, "tpl-u2": True, "missing": False}

    quota = api.get("/api/users/tpl-u1/quota", headers=admin)
    assert quota.status_code == 200, quota.text
    assert quota.json()["quota"]["vm"]["count"] == 2

    # 删除模板只是删掉「输入副本」，已下发的用户额度不能被回滚
    assert api.delete(
        f"/api/quota/templates/{created['id']}", headers=admin
    ).status_code == 200
    assert api.get("/api/quota/templates", headers=admin).json() == []
    quota = api.get("/api/users/tpl-u1/quota", headers=admin)
    assert quota.json()["quota"]["vm"]["count"] == 2


def test_template_update_renames_and_replaces_quota(api) -> None:
    admin = auth_headers(api)
    created = _create(api, admin, "before", count=1)

    resp = api.put(
        f"/api/quota/templates/{created['id']}",
        json={"name": "after", "quota": {"vm": {"count": 4}}},
        headers=admin,
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["name"] == "after"
    assert updated["quota"]["vm"]["count"] == 4
    assert updated["id"] == created["id"]


def test_template_name_conflict_and_empty_quota(api) -> None:
    admin = auth_headers(api)
    _create(api, admin, "dup")

    conflict = api.post(
        "/api/quota/templates",
        json={"name": "dup", "quota": {"vm": {"count": 1}}},
        headers=admin,
    )
    assert conflict.status_code == 409, conflict.text
    assert "已存在" in conflict.json()["detail"]

    empty = api.post(
        "/api/quota/templates",
        json={"name": "nothing", "quota": {}},
        headers=admin,
    )
    assert empty.status_code == 400, empty.text
    assert empty.json()["detail"] == "模板至少需要填写一项额度"


def test_tenant_admin_template_scope(api) -> None:
    admin = auth_headers(api)
    for tid in ("acme", "beta"):
        assert api.post(
            "/api/tenants", json={"id": tid, "name": tid}, headers=admin
        ).status_code == 200
    _user(api, admin, "tpl-ta", "acme", "tenant_admin")
    _user(api, admin, "tpl-a", "acme")
    _user(api, admin, "tpl-b", "beta")

    global_tpl = _create(api, admin, "global-tpl", count=3)
    _create(api, admin, "beta-tpl", count=5, tenant="beta")
    ta = _login(api, "tpl-ta")
    acme_tpl = _create(api, ta, "acme-tpl", count=1)

    # 租户管理员看得到全局 + 本租户，看不到别家的
    names = {item["name"] for item in api.get("/api/quota/templates", headers=ta).json()}
    assert names == {"global-tpl", "acme-tpl"}
    # 建模板时传别家租户 → 按「租户不存在」拒绝
    denied = api.post(
        "/api/quota/templates",
        json={"name": "sneaky", "quota": {"vm": {"count": 1}}, "tenant_id": "beta"},
        headers=ta,
    )
    assert denied.status_code == 404, denied.text

    # 全局模板可以看 / 可以用，但不能改 / 删
    assert api.delete(
        f"/api/quota/templates/{global_tpl['id']}", headers=ta
    ).status_code == 404

    # 应用时逐用户校验租户边界：本租户成功、跨租户失败
    resp = api.post(
        f"/api/quota/templates/{acme_tpl['id']}/apply",
        json={"usernames": ["tpl-a", "tpl-b"]},
        headers=ta,
    )
    assert resp.status_code == 200, resp.text
    result = {item["username"]: item for item in resp.json()["results"]}
    assert result["tpl-a"]["ok"] is True
    assert result["tpl-b"]["ok"] is False
    assert result["tpl-b"]["error"] == "用户不存在"

    # 超管仍能看到全部模板（含 beta 的）
    all_names = {
        item["name"] for item in api.get("/api/quota/templates", headers=admin).json()
    }
    assert all_names == {"global-tpl", "beta-tpl", "acme-tpl"}
