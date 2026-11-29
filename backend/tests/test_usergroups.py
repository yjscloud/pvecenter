"""用户组（P0-3）的回归测试。

重点盯三条不变量 —— 它们一旦破了，可见性判定就会把「别人家的人」当成本租户
成员，而界面上完全看不出来：

1. 组必须属于一个真实存在的租户；
2. 组名在**租户内**唯一，不同租户可以重名；
3. 成员必须与组同租户（跨租户加组一律拒绝）。

其余覆盖 CRUD、幂等加入、删除级联、以及「删租户前清理组」。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Awaitable, Callable

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import database, security, store, tenants, usergroups  # noqa: E402

PASSWORD = "Unit-Test-Pa55word!"


def _run(scenario: Callable[[], Awaitable[None]]) -> None:
    async def main() -> None:
        await store.init_db()
        await usergroups.init_table()
        # create_user 会校验角色存在；这里把内置角色灌进库
        await security.load_roles()
        try:
            await scenario()
        finally:
            await database.close_pool()

    asyncio.run(main())


@pytest.fixture(autouse=True)
def db(clean_mysql_db):
    yield


async def _make_user(username: str, tenant: str = tenants.DEFAULT_TENANT_ID) -> None:
    await store.create_user(username, PASSWORD, role="operator", tenant_id=tenant)


# ------------------------------------------------------------------ 建组约束
def test_group_requires_existing_tenant() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await usergroups.create_group("nope", "运维组")
        with pytest.raises(ValueError):
            await usergroups.create_group("", "运维组")

    _run(scenario)


def test_group_name_unique_within_tenant_only() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")

        first = await usergroups.create_group("acme", "运维组")
        assert first["tenant_id"] == "acme"
        assert first["id"].startswith(usergroups.GROUP_ID_PREFIX)

        # 同一租户内重名：拒绝
        with pytest.raises(ValueError):
            await usergroups.create_group("acme", "运维组")

        # 不同租户重名：允许（组 id 仍然是全局唯一的）
        second = await usergroups.create_group("other", "运维组")
        assert second["id"] != first["id"]

    _run(scenario)


def test_group_name_is_trimmed_and_required() -> None:
    async def scenario() -> None:
        group = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "  运维组  ")
        assert group["name"] == "运维组"
        with pytest.raises(ValueError):
            await usergroups.clean_name("   ")

    _run(scenario)


# ------------------------------------------------------------------ 成员约束
def test_cross_tenant_membership_is_rejected() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        await _make_user("bob")  # 默认租户

        group = await usergroups.create_group("acme", "运维组")

        with pytest.raises(ValueError):
            await usergroups.add_member(group["id"], "bob")
        assert await usergroups.list_members(group["id"]) == []

        # 同租户可以正常加入
        await usergroups.add_member(group["id"], "alice")
        members = await usergroups.list_members(group["id"])
        assert [m["username"] for m in members] == ["alice"]
        assert members[0]["tenant_id"] == "acme"

    _run(scenario)


def test_unknown_group_or_user_is_rejected() -> None:
    async def scenario() -> None:
        await _make_user("alice")
        group = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "运维组")

        with pytest.raises(ValueError):
            await usergroups.add_member("g-missing", "alice")
        with pytest.raises(ValueError):
            await usergroups.add_member(group["id"], "ghost")

    _run(scenario)


def test_add_member_is_idempotent() -> None:
    async def scenario() -> None:
        await _make_user("alice")
        group = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "运维组")

        await usergroups.add_member(group["id"], "alice")
        first = await usergroups.list_members(group["id"])

        await usergroups.add_member(group["id"], "alice")
        second = await usergroups.list_members(group["id"])
        assert len(first) == len(second) == 1

    _run(scenario)


def test_remove_member_reports_whether_row_existed() -> None:
    async def scenario() -> None:
        await _make_user("alice")
        group = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "运维组")
        await usergroups.add_member(group["id"], "alice")

        assert await usergroups.remove_member(group["id"], "alice") is True
        assert await usergroups.remove_member(group["id"], "alice") is False
        assert await usergroups.list_members(group["id"]) == []

    _run(scenario)


# ------------------------------------------------------------------ 读取视角
def test_groups_of_user_and_ids() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        first = await usergroups.create_group("acme", "运维组")
        second = await usergroups.create_group("acme", "开发组")
        await usergroups.add_member(first["id"], "alice")
        await usergroups.add_member(second["id"], "alice")

        ids = set(await usergroups.group_ids_of_user("alice"))
        assert ids == {first["id"], second["id"]}
        assert {g["id"] for g in await usergroups.groups_of_user("alice")} == ids
        # 不在组里的人返回空列表，而不是报错
        assert await usergroups.group_ids_of_user("ghost") == []

    _run(scenario)


def test_list_groups_reports_member_count_and_filters_tenant() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        await _make_user("bob", "acme")

        acme_group = await usergroups.create_group("acme", "运维组")
        await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "默认组")
        await usergroups.add_member(acme_group["id"], "alice")
        await usergroups.add_member(acme_group["id"], "bob")

        acme_groups = await usergroups.list_groups("acme")
        assert [g["name"] for g in acme_groups] == ["运维组"]
        assert acme_groups[0]["member_count"] == 2

        assert len(await usergroups.list_groups()) == 2
        assert await usergroups.count_groups("acme") == 1

    _run(scenario)


# ------------------------------------------------------------------ 修改 / 删除
def test_update_group_rejects_duplicate_name() -> None:
    async def scenario() -> None:
        first = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "运维组")
        await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "开发组")

        with pytest.raises(ValueError):
            await usergroups.update_group(first["id"], name="开发组")

        renamed = await usergroups.update_group(
            first["id"], name="平台组", description="改名"
        )
        assert renamed is not None
        assert renamed["name"] == "平台组"
        assert renamed["description"] == "改名"

    _run(scenario)


def test_delete_group_cascades_members() -> None:
    async def scenario() -> None:
        await _make_user("alice")
        group = await usergroups.create_group(tenants.DEFAULT_TENANT_ID, "运维组")
        await usergroups.add_member(group["id"], "alice")

        assert await usergroups.delete_group(group["id"]) is True
        assert await usergroups.get_group(group["id"]) is None
        assert await usergroups.group_ids_of_user("alice") == []
        # 再删一次返回 False
        assert await usergroups.delete_group(group["id"]) is False

    _run(scenario)


def test_detach_tenant_clears_groups() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        group = await usergroups.create_group("acme", "运维组")
        await usergroups.add_member(group["id"], "alice")

        removed = await usergroups.detach_tenant("acme")
        assert removed == 1
        assert await usergroups.count_groups("acme") == 0
        assert await usergroups.members_of_tenant("acme") == []

    _run(scenario)
