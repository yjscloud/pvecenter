"""租户管理接口（``/api/tenants``）的端到端回归。

覆盖的是「边界本身」的读写：列表 / 详情 / 新建 / 编辑 / 删除 / 租户兜底额度，
以及三类最容易写错、出了事又最难察觉的边界：

* **跨租户一律 404**，不是 403 —— 403 等于承认「这个租户存在，只是不属于你」；
* **租户管理员改不了状态与可见性**：停用自己等于自锁，改成 ``shared`` 等于
  一次性放开全员互见；
* **默认租户**不可停用 / 删除 / 改成 shared，有成员的租户不可删。

成员本身不在这里造：账号自带 ``tenant_id``，``GET /users?tenant_id=`` 与
``PUT /users/{name}`` 的 ``set_tenant`` 已经覆盖（本文件只在验证计数时顺带用）。
"""
from __future__ import annotations

from typing import Dict

import pytest

from test_api_routes import api, auth_headers  # noqa: F401  (pytest fixture)

PASSWORD = "Tenant-Api-Pa55word"


def _create_tenant(client, admin: Dict[str, str], tenant_id: str, **extra):
    body = {"id": tenant_id, "name": tenant_id.upper(), **extra}
    return client.post("/api/tenants", json=body, headers=admin)


def _create_user(
    client,
    admin: Dict[str, str],
    username: str,
    role: str = "operator",
    tenant_id: str | None = None,
):
    body = {"username": username, "password": PASSWORD, "role": role}
    if tenant_id is not None:
        body["tenant_id"] = tenant_id
    return client.post("/api/users", json=body, headers=admin)


def _login(client, username: str) -> Dict[str, str]:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _tenant_admin(client, admin: Dict[str, str], tenant_id: str) -> Dict[str, str]:
    """在 ``tenant_id`` 里建一个租户管理员并登录。换租户之后必须重新登录：
    token 里带着 ``tenant_id``，旧票仍按旧租户计算可见范围。"""
    created = _create_user(client, admin, "boss", role="tenant_admin", tenant_id=tenant_id)
    assert created.status_code == 200, created.text
    return _login(client, "boss")


class TestTenantRead:
    def test_list_requires_tenant_view(self, api) -> None:
        """operator 没有任何 tenant.* 权限：列表必须是 403，而不是空数组。"""
        admin = auth_headers(api)
        created = _create_user(api, admin, "alice")
        assert created.status_code == 200, created.text
        headers = _login(api, "alice")

        resp = api.get("/api/tenants", headers=headers)
        assert resp.status_code == 403, resp.text

    def test_admin_sees_default_tenant_with_counts(self, api) -> None:
        admin = auth_headers(api)
        resp = api.get("/api/tenants", headers=admin)
        assert resp.status_code == 200, resp.text
        items = resp.json()
        default = next(item for item in items if item["id"] == "default")
        assert default["status"] == "active"
        assert default["internal_visibility"] == "isolated"
        # 计数由接口补齐，前端列表直接显示，不该再逐行请求
        assert default["member_count"] >= 1
        assert default["group_count"] == 0

    def test_detail_and_404(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200

        ok = api.get("/api/tenants/acme", headers=admin)
        assert ok.status_code == 200
        assert ok.json()["name"] == "ACME"

        missing = api.get("/api/tenants/ghost", headers=admin)
        assert missing.status_code == 404

    def test_tenant_admin_sees_only_own_tenant(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        assert _create_tenant(api, admin, "other").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        listed = api.get("/api/tenants", headers=headers)
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()] == ["acme"]

        # 跨租户按 404：不暴露「这个租户存在」
        assert api.get("/api/tenants/other", headers=headers).status_code == 404
        assert api.get("/api/tenants/default", headers=headers).status_code == 404

    def test_my_tenant_readable_without_tenant_view(self, api) -> None:
        """个人中心的「我所在的租户」不依赖 ``tenant.view``。

        普通账号读 ``/tenants`` 是 403，但「我在哪个租户里」属于它自己的事实。
        接口只按登录身份返回，不接受任何入参，也不夹带管理面字段。
        """
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme", name="Acme Lab").status_code == 200
        assert (
            _create_user(api, admin, "alice", tenant_id="acme").status_code == 200
        )
        headers = _login(api, "alice")

        assert api.get("/api/tenants", headers=headers).status_code == 403

        mine = api.get("/api/auth/tenant", headers=headers)
        assert mine.status_code == 200, mine.text
        body = mine.json()
        assert body["id"] == "acme"
        assert body["name"] == "Acme Lab"
        assert body["status"] == "active"
        assert "member_count" not in body

        # 带上别人的 id 也不会串租户：入参不参与判定
        other = api.get("/api/auth/tenant?tenant_id=default", headers=headers)
        assert other.status_code == 200
        assert other.json()["id"] == "acme"


class TestTenantWrite:
    def test_create_requires_admin(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        # tenant_admin 有 tenant.settings.manage，但不能凭空造出新边界
        resp = api.post(
            "/api/tenants",
            json={"id": "sneaky", "name": "Sneaky"},
            headers=headers,
        )
        assert resp.status_code == 403, resp.text
        assert api.get("/api/tenants/sneaky", headers=admin).status_code == 404

    def test_create_validates_id_and_conflict(self, api) -> None:
        admin = auth_headers(api)
        bad = _create_tenant(api, admin, "Bad/Id")
        assert bad.status_code == 400, bad.text

        assert _create_tenant(api, admin, "acme").status_code == 200
        dup = _create_tenant(api, admin, "acme")
        assert dup.status_code == 409, dup.text

    def test_tenant_admin_can_rename_own_only(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        assert _create_tenant(api, admin, "other").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        renamed = api.put(
            "/api/tenants/acme",
            json={"name": "ACME 客户", "description": "备注"},
            headers=headers,
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "ACME 客户"

        # 跨租户写同样是 404
        cross = api.put(
            "/api/tenants/other", json={"name": "被改名"}, headers=headers
        )
        assert cross.status_code == 404

    def test_tenant_admin_cannot_toggle_status_or_visibility(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        disabled = api.put(
            "/api/tenants/acme", json={"status": "disabled"}, headers=headers
        )
        assert disabled.status_code == 403, disabled.text

        shared = api.put(
            "/api/tenants/acme",
            json={"internal_visibility": "shared"},
            headers=headers,
        )
        assert shared.status_code == 403, shared.text

        # 即使值没变也算「试图改平台级开关」以外的情况：重复提交同名不应报错
        same = api.put(
            "/api/tenants/acme", json={"name": "ACME"}, headers=headers
        )
        assert same.status_code == 200, same.text

    def test_admin_can_toggle_status_and_visibility(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200

        resp = api.put(
            "/api/tenants/acme",
            json={"status": "disabled", "internal_visibility": "shared"},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "disabled"
        assert resp.json()["internal_visibility"] == "shared"

        back = api.put(
            "/api/tenants/acme", json={"status": "active"}, headers=admin
        )
        assert back.status_code == 200, back.text
        assert back.json()["status"] == "active"


class TestTenantProtection:
    def test_default_tenant_is_protected(self, api) -> None:
        admin = auth_headers(api)

        assert (
            api.put(
                "/api/tenants/default", json={"status": "disabled"}, headers=admin
            ).status_code
            == 400
        )
        assert (
            api.put(
                "/api/tenants/default",
                json={"internal_visibility": "shared"},
                headers=admin,
            ).status_code
            == 400
        )
        assert api.delete("/api/tenants/default", headers=admin).status_code == 400

    def test_tenant_with_members_cannot_be_deleted(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        created = _create_user(api, admin, "bob", tenant_id="acme")
        assert created.status_code == 200, created.text

        detail = api.get("/api/tenants/acme", headers=admin)
        assert detail.json()["member_count"] == 1

        blocked = api.delete("/api/tenants/acme", headers=admin)
        assert blocked.status_code == 400, blocked.text
        assert "1" in blocked.json()["detail"]

        # 迁走成员后才允许删（走用户接口的 set_tenant，仅超管）
        moved = api.put(
            "/api/users/bob",
            json={"tenant_id": "default", "set_tenant": True},
            headers=admin,
        )
        assert moved.status_code == 200, moved.text
        assert api.delete("/api/tenants/acme", headers=admin).status_code == 200
        assert api.get("/api/tenants/acme", headers=admin).status_code == 404

    def test_delete_requires_admin(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        resp = api.delete("/api/tenants/acme", headers=headers)
        assert resp.status_code == 403, resp.text


class TestTenantQuota:
    def test_quota_roundtrip(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200

        initial = api.get("/api/tenants/acme/quota", headers=admin)
        assert initial.status_code == 200, initial.text
        body = initial.json()
        assert body["configured"] is False
        assert body["quota"] is None
        # 租户额度是兜底，不是上限 —— 界面文案依赖这个标记
        assert body["fallback"] is True

        saved = api.put(
            "/api/tenants/acme/quota",
            json={"quota": {"vm": {"count": 3}}},
            headers=admin,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["configured"] is True
        assert saved.json()["quota"]["vm"]["count"] == 3

        cleared = api.put(
            "/api/tenants/acme/quota", json={"quota": None}, headers=admin
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["configured"] is False
        assert cleared.json()["quota"] is None

    def test_quota_is_scoped_to_own_tenant(self, api) -> None:
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        assert _create_tenant(api, admin, "other").status_code == 200
        headers = _tenant_admin(api, admin, "acme")

        own = api.get("/api/tenants/acme/quota", headers=headers)
        assert own.status_code == 200, own.text

        cross = api.get("/api/tenants/other/quota", headers=headers)
        assert cross.status_code == 404, cross.text

        write = api.put(
            "/api/tenants/other/quota",
            json={"quota": {"vm": {"count": 1}}},
            headers=headers,
        )
        assert write.status_code == 404, write.text

    def test_quota_requires_quota_permission(self, api) -> None:
        """没有 tenant.* 权限的普通账号连列表都读不到，额度自然也是 403。"""
        admin = auth_headers(api)
        assert _create_tenant(api, admin, "acme").status_code == 200
        assert _create_user(api, admin, "reader").status_code == 200
        headers = _login(api, "reader")

        assert api.get("/api/tenants", headers=headers).status_code == 403
        assert api.get("/api/tenants/acme/quota", headers=headers).status_code == 403
