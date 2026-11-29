"""注册码 / 邀请链接绑定租户（P2-4）。"""
from __future__ import annotations

from app import store
from app.config import settings
from conftest import connect
from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _set_mode(mode: str) -> None:
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO settings (`key`, value) VALUES ('registration_mode', %s)"
                " ON DUPLICATE KEY UPDATE value = VALUES(value)",
                (mode,),
            )
    finally:
        conn.close()
    store.clear_settings_cache()


def _tenant(api, admin, tid: str) -> None:
    assert api.post(
        "/api/tenants", json={"id": tid, "name": tid.upper()}, headers=admin
    ).status_code == 200


def test_registration_code_creates_user_in_bound_tenant(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _set_mode("code")

    issued = api.post(
        "/api/config/registration/codes",
        json={
            "kind": "code",
            "role": "viewer",
            "requires_approval": False,
            "max_uses": 1,
            "tenant_id": "acme",
        },
        headers=admin,
    )
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    assert issued.json()["tenant_id"] == "acme"

    registered = api.post(
        "/api/auth/register",
        json={
            "username": "newbie",
            "password": PASSWORD,
            "email": "newbie@example.com",
            "invite_code": code,
        },
    )
    assert registered.status_code in (200, 201), registered.text

    created = api.get("/api/users/newbie", headers=admin)
    assert created.status_code == 200, created.text
    assert created.json()["tenant_id"] == "acme"


def test_invite_link_is_bound_to_tenant(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "beta")
    _set_mode("invite")

    issued = api.post(
        "/api/config/invites",
        json={
            "role": "viewer",
            "requires_approval": False,
            "max_uses": 1,
            "ttl_days": 1,
            "tenant_id": "beta",
        },
        headers=admin,
    )
    assert issued.status_code == 200, issued.text
    token = issued.json()["token"]

    registered = api.post(
        "/api/auth/register",
        json={
            "username": "invitee",
            "password": PASSWORD,
            "email": "invitee@example.com",
            "invite_token": token,
        },
    )
    assert registered.status_code in (200, 201), registered.text
    created = api.get("/api/users/invitee", headers=admin)
    assert created.status_code == 200, created.text
    assert created.json()["tenant_id"] == "beta"


def test_disabled_tenant_credential_is_rejected(api) -> None:
    """停用租户的凭证不能再建号，而且不会白扣一次使用次数（由 release 负责）。"""
    admin = auth_headers(api)
    _tenant(api, admin, "gone")
    _set_mode("code")

    issued = api.post(
        "/api/config/registration/codes",
        json={
            "kind": "code",
            "role": "viewer",
            "requires_approval": False,
            "max_uses": 1,
            "tenant_id": "gone",
        },
        headers=admin,
    )
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]

    assert api.put(
        "/api/tenants/gone", json={"status": "disabled"}, headers=admin
    ).status_code == 200

    registered = api.post(
        "/api/auth/register",
        json={
            "username": "blocked",
            "password": PASSWORD,
            "email": "blocked@example.com",
            "invite_code": code,
        },
    )
    assert registered.status_code == 400, registered.text
    assert "租户已停用" in registered.json()["detail"]
    assert api.get("/api/users/blocked", headers=admin).status_code == 404


def test_legacy_credential_without_tenant_falls_back_to_default(api) -> None:
    """历史凭证（没有租户列 / 值为空）注册出来的账号落在默认租户。"""
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _set_mode("code")

    issued = api.post(
        "/api/config/registration/codes",
        json={
            "kind": "code",
            "role": "viewer",
            "requires_approval": False,
            "max_uses": 1,
            "tenant_id": "acme",
        },
        headers=admin,
    )
    assert issued.status_code == 200, issued.text
    row = issued.json()
    # 模拟升级前的存量行：列已补上但值为空（迁移前它就是「没有租户」的意思）
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE registration_codes SET tenant_id = '' WHERE id = %s",
                (row["id"],),
            )
    finally:
        conn.close()

    registered = api.post(
        "/api/auth/register",
        json={
            "username": "legacy",
            "password": PASSWORD,
            "email": "legacy@example.com",
            "invite_code": row["code"],
        },
    )
    assert registered.status_code in (200, 201), registered.text
    created = api.get("/api/users/legacy", headers=admin)
    assert created.status_code == 200, created.text
    assert created.json()["tenant_id"] == "default"
