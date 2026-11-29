"""停用租户的运行时语义（F-1）。

界面承诺「成员无法登录、资源对非超级管理员不可见」。这里把它钉成：
停用即撤销成员凭据（旧 token 立刻失效）、登录 / 刷新被拒、停用租户不能再加人；
重新启用后恢复。
"""
from __future__ import annotations

import pytest

from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _login(api, username: str, password: str = PASSWORD):
    return api.post(
        "/api/auth/login", json={"username": username, "password": password}
    )


def _make_tenant(api, admin, tenant_id: str) -> None:
    resp = api.post(
        "/api/tenants", json={"id": tenant_id, "name": tenant_id.upper()}, headers=admin
    )
    assert resp.status_code == 200, resp.text


def _make_user(api, admin, username: str, tenant_id: str) -> None:
    resp = api.post(
        "/api/users",
        json={
            "username": username,
            "password": PASSWORD,
            "role": "operator",
            "tenant_id": tenant_id,
        },
        headers=admin,
    )
    assert resp.status_code == 200, resp.text


def _set_status(api, admin, tenant_id: str, status: str):
    return api.put(
        f"/api/tenants/{tenant_id}", json={"status": status}, headers=admin
    )


def test_disable_tenant_revokes_sessions_and_blocks_login(api) -> None:
    admin = auth_headers(api)
    _make_tenant(api, admin, "acme")
    _make_user(api, admin, "alice", "acme")

    login = _login(api, "alice")
    assert login.status_code == 200, login.text
    alice = {"Authorization": "Bearer " + login.json()["access_token"]}
    # 停用前能正常访问
    assert api.get("/api/vms", headers=alice).status_code == 200
    # 记住 refresh cookie：停用后它必须一并失效
    refresh_cookie = api.cookies.get("panel_refresh")
    assert refresh_cookie

    disabled = _set_status(api, admin, "acme", "disabled")
    assert disabled.status_code == 200, disabled.text

    # 旧 access token 立刻失效（token_version 被 bump），而不是继续用到过期
    assert api.get("/api/vms", headers=alice).status_code in (401, 403)

    # 新登录被拒，文案说清是租户停用而不是密码错误
    denied = _login(api, "alice")
    assert denied.status_code == 403, denied.text
    assert "租户已停用" in denied.text

    # refresh 也不能续命
    api.cookies.set("panel_refresh", refresh_cookie)
    refreshed = api.post("/api/auth/refresh")
    # 停用时已经撤销了 refresh 会话，所以这里是 401；即便会话没被撤，
    # 租户状态检查也会把它挡成 403 —— 两者都算「不能续命」。
    assert refreshed.status_code in (401, 403), refreshed.text

    # 重新启用后可以正常登录
    enabled = _set_status(api, admin, "acme", "active")
    assert enabled.status_code == 200, enabled.text
    again = _login(api, "alice")
    assert again.status_code == 200, again.text


def test_disabled_tenant_rejects_new_members(api) -> None:
    admin = auth_headers(api)
    _make_tenant(api, admin, "beta")
    assert _set_status(api, admin, "beta", "disabled").status_code == 200

    resp = api.post(
        "/api/users",
        json={
            "username": "bob",
            "password": PASSWORD,
            "role": "viewer",
            "tenant_id": "beta",
        },
        headers=admin,
    )
    assert resp.status_code == 400, resp.text
    assert "停用" in resp.text


def test_disable_tenant_keeps_admin_access(api) -> None:
    """管理员是平台侧运维：停用任何租户都不该把他自己挡在门外。"""
    admin = auth_headers(api)
    _make_tenant(api, admin, "gamma")
    assert _set_status(api, admin, "gamma", "disabled").status_code == 200
    assert api.get("/api/tenants", headers=admin).status_code == 200


def test_disabled_tenant_blocks_existing_token_without_revocation(api) -> None:
    """绕过「停用即撤销」的路径：只改状态、不 bump token_version，旧 token 仍要被挡。

    这条覆盖 ``ensure_tenant_active`` 本身（登录/刷新/会话共用的那道闸），
    避免以后有人把停用逻辑简化成「只撤会话」而漏掉鉴权链。
    """
    from app import tenants
    from conftest import connect
    from app.config import settings

    admin = auth_headers(api)
    _make_tenant(api, admin, "delta")
    _make_user(api, admin, "carol", "delta")
    login = _login(api, "carol")
    assert login.status_code == 200, login.text
    carol = {"Authorization": "Bearer " + login.json()["access_token"]}

    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE panel_tenants SET status = %s WHERE id = %s",
                ("disabled", "delta"),
            )
    finally:
        conn.close()
    tenants.clear_visibility_cache("delta")

    assert api.get("/api/vms", headers=carol).status_code == 403
    denied = _login(api, "carol")
    assert denied.status_code == 403
    assert "租户已停用" in denied.text
