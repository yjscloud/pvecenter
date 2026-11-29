"""多租户数据模型（P0-1 ～ P0-4）的回归测试。

只碰面板自己的库，不连 PVE。覆盖四件事：

1. **租户实体**：默认租户自动落库、id 校验、不能删默认租户、有成员时不能删；
2. **用户 ↔ 租户**：新建账号默认落在默认租户、未知租户被拒、换租户时连带
   清理组成员关系并同步资源归属的 ``tenant_id``；
3. **角色 ↔ 租户**：租户私有角色只对该租户可见，内置角色不允许挂租户；
4. **节点授权主体**：``tenant`` / ``group`` 行能生效，且优先级为
   user > group > tenant > role > 默认 > 无行（组为多组 OR），``node='*'``
   覆盖整条连接。

注意：面板用的是**全局** aiomysql 连接池，池里的连接绑定在创建它的事件循环
上。所以每个用例必须把所有异步动作放进同一个 ``asyncio.run``，结束时关掉池。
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

from app import database, ownership, security, store, tenants, usergroups  # noqa: E402

#: 建号用的固定口令。create_user 本身不做强度校验（那一步在路由层），
#: 这里只要不是空串即可。
PASSWORD = "Unit-Test-Pa55word!"

CONN = "c1"


def _run(scenario: Callable[[], Awaitable[None]]) -> None:
    """建表 → 跑场景 → 关池，全部在同一个事件循环里。"""

    async def main() -> None:
        await store.init_db()
        await usergroups.init_table()
        await ownership.init_table()
        await security.load_roles()
        try:
            await scenario()
        finally:
            await database.close_pool()

    asyncio.run(main())


@pytest.fixture(autouse=True)
def db(clean_mysql_db):
    """每个用例前清库；建表交给 :func:`_run`（必须和用例动作同一个循环）。"""
    yield


async def _make_user(username: str, tenant: str = tenants.DEFAULT_TENANT_ID) -> dict:
    return await store.create_user(
        username, PASSWORD, role="operator", tenant_id=tenant
    )


async def _make_group(tenant: str, name: str) -> dict:
    return await usergroups.create_group(tenant, name, created_by="admin")


# ------------------------------------------------------------------ 租户实体
def test_default_tenant_is_bootstrapped() -> None:
    async def scenario() -> None:
        found = await tenants.get_tenant(tenants.DEFAULT_TENANT_ID)
        assert found is not None
        assert found["status"] == tenants.STATUS_ACTIVE
        # 幂等：再跑一次首启不应该报错，也不应该多出一行
        await tenants.ensure_default()
        all_ids = [item["id"] for item in await tenants.list_tenants()]
        assert all_ids.count(tenants.DEFAULT_TENANT_ID) == 1

    _run(scenario)


def test_tenant_crud_and_id_validation() -> None:
    async def scenario() -> None:
        created = await tenants.create_tenant("acme", "ACME 公司", "测试租户")
        assert created["id"] == "acme"
        assert created["name"] == "ACME 公司"

        # id 规范化：大小写与首尾空白都会被收掉
        upper = await tenants.create_tenant("  Beta-1  ")
        assert upper["id"] == "beta-1"

        # 非法 id：大写被规范化，所以用一个确实不合法的字符
        for bad in ("", "acme/ops", "_acme", "a" * 40):
            with pytest.raises(ValueError):
                await tenants.normalise_id(bad)

        # 重复 id
        with pytest.raises(ValueError):
            await tenants.create_tenant("acme")

        updated = await tenants.update_tenant("acme", name="ACME 2", status="disabled")
        assert updated is not None
        assert updated["name"] == "ACME 2"
        assert updated["status"] == tenants.STATUS_DISABLED

        # 未配置的状态一律收敛成 active，不报错也不写入脏值
        assert tenants.normalise_status("weird") == tenants.STATUS_ACTIVE

    _run(scenario)


def test_default_tenant_cannot_be_disabled_or_deleted() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await tenants.delete_tenant(tenants.DEFAULT_TENANT_ID)
        with pytest.raises(ValueError):
            await tenants.update_tenant(
                tenants.DEFAULT_TENANT_ID, status=tenants.STATUS_DISABLED
            )
        assert await tenants.get_tenant(tenants.DEFAULT_TENANT_ID) is not None

    _run(scenario)


def test_delete_tenant_requires_no_members() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")

        with pytest.raises(ValueError):
            await tenants.delete_tenant("acme")
        assert await tenants.count_members("acme") == 1

        assert await store.delete_user("alice")
        assert await tenants.delete_tenant("acme") is True
        assert await tenants.get_tenant("acme") is None
        # 再删一次返回 False，而不是抛错
        assert await tenants.delete_tenant("acme") is False

    _run(scenario)


# --------------------------------------------------------------- 用户 ↔ 租户
def test_users_default_to_default_tenant() -> None:
    async def scenario() -> None:
        created = await _make_user("alice")
        assert created["tenant_id"] == tenants.DEFAULT_TENANT_ID
        found = await store.get_user("alice")
        assert found is not None
        assert found["tenant_id"] == tenants.DEFAULT_TENANT_ID

    _run(scenario)


def test_create_user_with_unknown_tenant_is_rejected() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await _make_user("alice", "nope")
        assert await store.get_user("alice") is None

    _run(scenario)


def test_list_users_filters_by_tenant() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice")
        await _make_user("bob", "acme")

        # init_db 会通过 ADMIN_USERNAME 建一个管理员，它也在默认租户里
        default_names = {
            u["username"]
            for u in await store.list_users(tenant_id=tenants.DEFAULT_TENANT_ID)
        }
        assert "alice" in default_names
        assert "bob" not in default_names

        acme_only = await store.list_users(tenant_id="acme")
        assert {u["username"] for u in acme_only} == {"bob"}
        # 不传租户时行为与改造前一致（全量）
        assert len(await store.list_users()) == len(default_names) + 1

    _run(scenario)


def test_user_tenant_change_cascades_groups_and_resources() -> None:
    """换租户必须连带清组、同步资源归属 —— 两处留旧值就会自相矛盾。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        group = await _make_group("acme", "运维组")
        await usergroups.add_member(group["id"], "alice", added_by="admin")
        assert [g["id"] for g in await usergroups.groups_of_user("alice")] == [
            group["id"]
        ]

        await ownership.claim(ownership.KIND_VM, "c1:pve1:100", "alice")
        row = await ownership.get_owner_row(ownership.KIND_VM, "c1:pve1:100")
        assert row is not None and row["tenant_id"] == "acme"

        updated = await store.update_user(
            "alice", tenant_id=tenants.DEFAULT_TENANT_ID, tenant_provided=True
        )
        assert updated is not None
        assert updated["tenant_id"] == tenants.DEFAULT_TENANT_ID

        # 组成员关系跨了租户边界，必须被清掉
        assert await usergroups.groups_of_user("alice") == []
        # 资源归属的租户冗余必须跟着人走
        row = await ownership.get_owner_row(ownership.KIND_VM, "c1:pve1:100")
        assert row is not None and row["tenant_id"] == tenants.DEFAULT_TENANT_ID

    _run(scenario)


def test_user_tenant_unchanged_does_not_touch_groups() -> None:
    """「提交原值」不应该被当成换租户：组关系不能被误清。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        group = await _make_group("acme", "运维组")
        await usergroups.add_member(group["id"], "alice")

        await store.update_user("alice", tenant_id="acme", tenant_provided=True)
        assert [g["id"] for g in await usergroups.groups_of_user("alice")] == [
            group["id"]
        ]

    _run(scenario)


# --------------------------------------------------------------- 角色 ↔ 租户
def test_tenant_private_roles_are_isolated() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")

        await store.save_role(
            "t-acme-ops",
            "ACME 运维",
            "",
            ["vm.view", "vm.power"],
            tenant_id="acme",
            tenant_provided=True,
        )

        acme_ids = {r["id"] for r in await store.list_roles("acme")}
        other_ids = {r["id"] for r in await store.list_roles("other")}
        assert "t-acme-ops" in acme_ids
        assert "t-acme-ops" not in other_ids
        # 全局角色（内置）两个租户都该看到
        assert "operator" in acme_ids and "operator" in other_ids

        only_private = await store.list_roles("acme", include_global=False)
        assert [r["id"] for r in only_private] == ["t-acme-ops"]

        # 不带租户 = 全量（启动时缓存加载与管理员总览走这条）
        assert "t-acme-ops" in {r["id"] for r in await store.list_roles()}

    _run(scenario)


def test_builtin_role_cannot_belong_to_tenant() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await store.save_role(
                "operator",
                "普通用户",
                "",
                ["vm.view"],
                builtin=True,
                tenant_id="acme",
                tenant_provided=True,
            )

    _run(scenario)


def test_role_tenant_is_not_reset_by_unrelated_edit() -> None:
    """不带 tenant_provided 的保存不能把私有角色悄悄变回全局角色。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await store.save_role(
            "t-acme-ops",
            "ACME 运维",
            "",
            ["vm.view"],
            tenant_id="acme",
            tenant_provided=True,
        )
        await store.save_role("t-acme-ops", "ACME 运维（改名）", "", ["vm.view"])
        found = await store.get_role("t-acme-ops")
        assert found is not None
        assert found["tenant_id"] == "acme"

    _run(scenario)


# ------------------------------------------------------------- 节点授权主体
def _operator(username: str, tenant: str) -> dict:
    return {"username": username, "role": "operator", "tenant_id": tenant}


def test_node_scope_tenant_row_hides_node() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await store.save_node_scope(CONN, "pve1", "tenant", "acme", False)

        acme_visible = await security.node_visibility(_operator("alice", "acme"))
        other_visible = await security.node_visibility(
            _operator("bob", tenants.DEFAULT_TENANT_ID)
        )
        assert acme_visible(CONN, "pve1") is False
        assert other_visible(CONN, "pve1") is True
        # 别的节点不受影响
        assert acme_visible(CONN, "pve2") is True

    _run(scenario)


def test_node_scope_wildcard_node_covers_connection() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await store.save_node_scope(CONN, "*", "tenant", "acme", False)

        visible = await security.node_visibility(_operator("alice", "acme"))
        assert visible(CONN, "pve1") is False
        assert visible(CONN, "pve9") is False
        # 整条连接的通配不能串到别的连接
        assert visible("c2", "pve1") is True

    _run(scenario)


def test_node_scope_group_beats_tenant() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        group = await _make_group("acme", "运维组")
        await usergroups.add_member(group["id"], "alice")

        await store.save_node_scope(CONN, "pve1", "tenant", "acme", False)
        await store.save_node_scope(CONN, "pve1", "group", group["id"], True)

        visible = await security.node_visibility(_operator("alice", "acme"))
        assert visible(CONN, "pve1") is True

    _run(scenario)


def test_node_scope_multiple_groups_use_or() -> None:
    """一人多组时取最宽松：一组放行即放行。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        deny_group = await _make_group("acme", "受限组")
        allow_group = await _make_group("acme", "放行组")
        await usergroups.add_member(deny_group["id"], "alice")
        await usergroups.add_member(allow_group["id"], "alice")

        await store.save_node_scope(CONN, "pve1", "group", deny_group["id"], False)
        await store.save_node_scope(CONN, "pve1", "group", allow_group["id"], True)

        visible = await security.node_visibility(_operator("alice", "acme"))
        assert visible(CONN, "pve1") is True

    _run(scenario)


def test_node_scope_user_beats_group() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _make_user("alice", "acme")
        group = await _make_group("acme", "受限组")
        await usergroups.add_member(group["id"], "alice")

        await store.save_node_scope(CONN, "pve1", "group", group["id"], False)
        await store.save_node_scope(CONN, "pve1", "user", "alice", True)

        visible = await security.node_visibility(_operator("alice", "acme"))
        assert visible(CONN, "pve1") is True

    _run(scenario)


def test_node_scope_rejects_unknown_subject_type() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await store.save_node_scope(CONN, "pve1", "org", "x", False)

    _run(scenario)
