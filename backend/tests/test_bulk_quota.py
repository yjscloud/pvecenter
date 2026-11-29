"""批量额度（P2-3）。"""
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


def test_bulk_quota_applies_and_reports_per_user(api) -> None:
    admin = auth_headers(api)
    _user(api, admin, "u1")
    _user(api, admin, "u2")

    resp = api.post(
        "/api/quota/bulk",
        json={
            "usernames": ["u1", "u2", "missing"],
            "quota": {"vm": {"count": 2}},
            "reason": "ticket-1",
        },
        headers=admin,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] == 2
    ok = {item["username"]: item["ok"] for item in body["results"]}
    assert ok == {"u1": True, "u2": True, "missing": False}

    quota = api.get("/api/users/u1/quota", headers=admin)
    assert quota.status_code == 200, quota.text
    assert quota.json()["quota"]["vm"]["count"] == 2


def test_tenant_admin_cannot_batch_cross_tenant(api) -> None:
    admin = auth_headers(api)
    for tid in ("acme", "beta"):
        assert api.post(
            "/api/tenants", json={"id": tid, "name": tid}, headers=admin
        ).status_code == 200
    _user(api, admin, "ta", "acme", "tenant_admin")
    _user(api, admin, "u-a", "acme")
    _user(api, admin, "u-b", "beta")
    ta = _login(api, "ta")

    resp = api.post(
        "/api/quota/bulk",
        json={"usernames": ["u-a", "u-b"], "quota": {"vm": {"count": 1}}},
        headers=ta,
    )
    assert resp.status_code == 200, resp.text
    result = {item["username"]: item for item in resp.json()["results"]}
    assert result["u-a"]["ok"] is True
    assert result["u-b"]["ok"] is False
    # 跨租户不确认用户存在
    assert result["u-b"]["error"] == "用户不存在"
