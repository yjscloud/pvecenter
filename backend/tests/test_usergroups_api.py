"""用户组接口（``/api/user-groups``）的端到端回归。

组是租户内的「一组人」，成员必须与组同租户。这里锚定三件事：

* 权限：读 / 写都要求 ``tenant.member.manage``，普通账号 403；
* 范围：租户管理员只能看到 / 操作自己租户的组，跨租户按 404；
* 一致性：跨租户加人必须 400（不是静默忽略），重复加人是幂等的。
"""
from __future__ import annotations

from typing import Dict

from test_api_routes import api, auth_headers  # noqa: F401  (pytest fixture)

PASSWORD = "Group-Api-Pa55word"


def _create_tenant(client, admin: Dict[str, str], tenant_id: str):
    resp = client.post(
        "/api/tenants",
        json={"id": tenant_id, "name": tenant_id.upper()},
        headers=admin,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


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
    resp = client.post("/api/users", json=body, headers=admin)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _login(client, username: str) -> Dict[str, str]:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _create_group(client, headers: Dict[str, str], name: str, tenant_id: str = "acme"):
    return client.post(
        "/api/user-groups",
        json={"name": name, "tenant_id": tenant_id},
        headers=headers,
    )


class TestGroupScope:
    def test_list_requires_member_manage(self, api) -> None:
        admin = auth_headers(api)
        _create_user(api, admin, "alice")
        headers = _login(api, "alice")

        assert api.get("/api/user-groups", headers=headers).status_code == 403

    def test_tenant_admin_sees_only_own_groups(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_tenant(api, admin, "other")
        assert _create_group(api, admin, "运维组", "acme").status_code == 200
        assert _create_group(api, admin, "开发组", "other").status_code == 200

        _create_user(api, admin, "boss", role="tenant_admin", tenant_id="acme")
        headers = _login(api, "boss")

        listed = api.get("/api/user-groups", headers=headers)
        assert listed.status_code == 200, listed.text
        assert [item["name"] for item in listed.json()] == ["运维组"]

        # 跨租户：既不能按参数偷看，也不能按 id 直接取
        peek = api.get("/api/user-groups?tenant_id=other", headers=headers)
        assert peek.status_code == 404

        other_ids = [
            item["id"]
            for item in api.get("/api/user-groups", headers=admin).json()
            if item["tenant_id"] == "other"
        ]
        assert other_ids
        assert api.get(f"/api/user-groups/{other_ids[0]}", headers=headers).status_code == 404

    def test_create_in_other_tenant_is_404_for_tenant_admin(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_tenant(api, admin, "other")
        _create_user(api, admin, "boss", role="tenant_admin", tenant_id="acme")
        headers = _login(api, "boss")

        resp = _create_group(api, headers, "偷建组", "other")
        assert resp.status_code == 404, resp.text

        # 不传租户 = 建在自己租户；后端强制归属
        own = api.post("/api/user-groups", json={"name": "自建组"}, headers=headers)
        assert own.status_code == 200, own.text
        assert own.json()["tenant_id"] == "acme"


class TestGroupCrud:
    def test_create_validation_and_conflict(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")

        missing = api.post(
            "/api/user-groups", json={"name": "无租户组"}, headers=admin
        )
        assert missing.status_code == 400, missing.text

        ghost = _create_group(api, admin, "幽灵组", "ghost")
        assert ghost.status_code == 400, ghost.text

        assert _create_group(api, admin, "运维组").status_code == 200
        dup = _create_group(api, admin, "运维组")
        assert dup.status_code == 409, dup.text

    def test_update_and_delete(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        created = _create_group(api, admin, "运维组").json()

        renamed = api.put(
            f"/api/user-groups/{created['id']}",
            json={"name": "平台组", "description": "平台运维"},
            headers=admin,
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "平台组"

        assert (
            api.delete(f"/api/user-groups/{created['id']}", headers=admin).status_code
            == 200
        )
        assert api.get(f"/api/user-groups/{created['id']}", headers=admin).status_code == 404


class TestGroupMembers:
    def test_add_and_remove_member(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_user(api, admin, "bob", tenant_id="acme")
        group = _create_group(api, admin, "运维组").json()

        added = api.post(
            f"/api/user-groups/{group['id']}/members",
            json={"username": "bob"},
            headers=admin,
        )
        assert added.status_code == 200, added.text
        assert added.json()["tenant_id"] == "acme"

        # 重复加入幂等：不报错，成员仍只有一份
        again = api.post(
            f"/api/user-groups/{group['id']}/members",
            json={"username": "bob"},
            headers=admin,
        )
        assert again.status_code == 200, again.text
        members = api.get(f"/api/user-groups/{group['id']}/members", headers=admin)
        assert [item["username"] for item in members.json()] == ["bob"]

        # 组列表的成员数同步
        listed = api.get("/api/user-groups", headers=admin)
        assert listed.json()[0]["member_count"] == 1

        removed = api.delete(
            f"/api/user-groups/{group['id']}/members/bob", headers=admin
        )
        assert removed.status_code == 200, removed.text
        assert api.get(f"/api/user-groups/{group['id']}/members", headers=admin).json() == []

    def test_cross_tenant_member_rejected(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_tenant(api, admin, "other")
        _create_user(api, admin, "outsider", tenant_id="other")
        group = _create_group(api, admin, "运维组").json()

        resp = api.post(
            f"/api/user-groups/{group['id']}/members",
            json={"username": "outsider"},
            headers=admin,
        )
        assert resp.status_code == 400, resp.text
        assert "租户" in resp.json()["detail"]

    def test_tenant_admin_manages_own_group_members(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_tenant(api, admin, "other")
        _create_user(api, admin, "carol", tenant_id="acme")
        _create_user(api, admin, "outsider", tenant_id="other")
        _create_user(api, admin, "boss", role="tenant_admin", tenant_id="acme")
        headers = _login(api, "boss")

        created = api.post("/api/user-groups", json={"name": "运维组"}, headers=headers)
        assert created.status_code == 200, created.text
        gid = created.json()["id"]

        ok = api.post(
            f"/api/user-groups/{gid}/members",
            json={"username": "carol"},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text

        rejected = api.post(
            f"/api/user-groups/{gid}/members",
            json={"username": "outsider"},
            headers=headers,
        )
        assert rejected.status_code == 400, rejected.text

    def test_delete_group_clears_members(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_user(api, admin, "bob", tenant_id="acme")
        group = _create_group(api, admin, "运维组").json()
        api.post(
            f"/api/user-groups/{group['id']}/members",
            json={"username": "bob"},
            headers=admin,
        )

        assert api.delete(f"/api/user-groups/{group['id']}", headers=admin).status_code == 200
        assert (
            api.get(f"/api/user-groups/{group['id']}/members", headers=admin).status_code
            == 404
        )


class TestGroupQuota:
    """P2-1 的中间层：组额度是「成员没配个人额度时」的继承值。"""

    def _group_with_member(self, api, admin) -> str:
        _create_tenant(api, admin, "acme")
        group = _create_group(api, admin, "ops-quota", "acme").json()
        _create_user(api, admin, "alice-q", tenant_id="acme")
        assert api.post(
            f"/api/user-groups/{group['id']}/members",
            json={"username": "alice-q"},
            headers=admin,
        ).status_code == 200
        return group["id"]

    def test_group_quota_is_inherited_by_member(self, api) -> None:
        admin = auth_headers(api)
        gid = self._group_with_member(api, admin)

        assert api.get(f"/api/user-groups/{gid}/quota", headers=admin).json()[
            "configured"
        ] is False
        saved = api.put(
            f"/api/user-groups/{gid}/quota",
            json={"quota": {"vm": {"count": 2}}},
            headers=admin,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["configured"] is True
        assert saved.json()["quota"]["vm"]["count"] == 2

        me = api.get("/api/quota/me", headers=_login(api, "alice-q"))
        assert me.status_code == 200, me.text
        assert me.json()["source"] == "group"
        assert me.json()["groups"]["vm"]["limits"]["count"] == 2

    def test_clearing_group_quota_restores_inheritance(self, api) -> None:
        admin = auth_headers(api)
        gid = self._group_with_member(api, admin)
        api.put(
            f"/api/user-groups/{gid}/quota",
            json={"quota": {"vm": {"count": 2}}},
            headers=admin,
        )

        cleared = api.put(
            f"/api/user-groups/{gid}/quota",
            json={"quota": None},
            headers=admin,
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["configured"] is False

        me = api.get("/api/quota/me", headers=_login(api, "alice-q"))
        assert me.json()["groups"]["vm"]["limits"]["count"] is None
        assert me.json()["source"] != "group"

    def test_tenant_admin_cannot_touch_other_tenant_group_quota(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        _create_tenant(api, admin, "other")
        group = _create_group(api, admin, "other-ops", "other").json()
        _create_user(api, admin, "boss-q", role="tenant_admin", tenant_id="acme")
        headers = _login(api, "boss-q")

        # 跨租户读/写都按「不存在」处理，不确认组的存在
        assert (
            api.get(f"/api/user-groups/{group['id']}/quota", headers=headers).status_code
            == 404
        )
        assert (
            api.put(
                f"/api/user-groups/{group['id']}/quota",
                json={"quota": {"vm": {"count": 1}}},
                headers=headers,
            ).status_code
            == 404
        )

    def test_quota_write_requires_quota_permission(self, api) -> None:
        admin = auth_headers(api)
        _create_tenant(api, admin, "acme")
        group = _create_group(api, admin, "plain", "acme").json()
        _create_user(api, admin, "member-q", tenant_id="acme")

        # 普通成员有成员读权限也没有额度权限
        headers = _login(api, "member-q")
        assert (
            api.get(f"/api/user-groups/{group['id']}/quota", headers=headers).status_code
            == 403
        )
