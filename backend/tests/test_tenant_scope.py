"""授权内核（P0-7 ～ P0-11）的回归测试。

核心是一条**可见性矩阵**：

| 身份 | 同租户内别人的机器 | 跨租户的机器 |
|---|---|---|
| 管理员 | 可见 | 可见 |
| 区域管理员 | 只在自己区域内可见 | 按区域判定 |
| 租户管理员 | **可见** | **不可见（404）** |
| 普通用户 + 租户 isolated（默认） | 不可见（404） | 不可见（404） |
| 普通用户 + 租户 shared | **可见** | 不可见（404） |

外加三条容易写错的约定：

* ``default`` 租户**恒为 isolated** —— 存量账号全在里面，一旦可切 ``shared``
  就等于一键取消隔离；
* ``visible_owners`` 对区域管理员返回「只有自己」而不是 ``None``，否则区域管理员
  会凭空看见全平台的受管主机；
* ``require_guest_object_if_owned`` 的「无归属就放行」不能跟着改掉。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Awaitable, Callable

import pytest
from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import (  # noqa: E402
    database,
    guestguard,
    ownership,
    scopedsettings,
    security,
    store,
    task_scope,
    tenants,
    usergroups,
)

PASSWORD = "Unit-Test-Pa55word!"
CONN = "c1"
NODE = "pve1"


def _run(scenario: Callable[[], Awaitable[None]]) -> None:
    async def main() -> None:
        await store.init_db()
        await usergroups.init_table()
        await ownership.init_table()
        await scopedsettings.init_table()
        await security.load_roles()
        # 租户管理员角色还没进内置目录（P0-12 才做），这里先手工建一个，
        # 让「按角色名判定」这条分支能被测到。
        await store.save_role(
            "tenant_admin", "租户管理员", "", ["vm.view", "ct.view"]
        )
        try:
            await scenario()
        finally:
            await database.close_pool()

    asyncio.run(main())


@pytest.fixture(autouse=True)
def db(clean_mysql_db):
    yield


async def _user(username: str, role: str = "operator", tenant: str = "default") -> dict:
    await store.create_user(username, PASSWORD, role=role, tenant_id=tenant)
    found = await store.get_user(username)
    assert found is not None
    return found


# --------------------------------------------------------------------- 主体
def test_principal_is_pure_and_complete() -> None:
    async def scenario() -> None:
        user = await _user("alice")
        subject = security.principal(user)
        assert subject["username"] == "alice"
        assert subject["tenant_id"] == "default"
        assert subject["is_admin"] is False
        assert subject["is_region_admin"] is False
        assert subject["is_tenant_admin"] is False
        # 纯函数：传什么返回什么，不会自己去查库补默认租户以外的信息
        assert security.principal({"username": "x"})["tenant_id"] == "default"

    _run(scenario)


# ------------------------------------------------------------- 可见归属集合
def test_visible_owners_for_default_tenant_is_only_self() -> None:
    async def scenario() -> None:
        await _user("alice")
        user = await store.get_user("alice")
        assert await security.visible_owners(user) == {"alice"}

    _run(scenario)


def test_visible_owners_for_admin_is_unbounded() -> None:
    async def scenario() -> None:
        user = await _user("root", role="admin")
        assert await security.visible_owners(user) is None

    _run(scenario)


def test_visible_owners_for_region_admin_is_self_not_all() -> None:
    """区域管理员必须是「只有自己」：``None`` 在受管主机里等于全部可见。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        user = await _user("reg", role="region_admin", tenant="acme")
        assert await security.visible_owners(user) == {"reg"}

    _run(scenario)


def test_visible_owners_follows_tenant_visibility() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("alice", tenant="acme")
        await _user("bob", tenant="acme")

        alice = await store.get_user("alice")
        assert await security.visible_owners(alice) == {"alice"}

        await tenants.update_tenant("acme", internal_visibility="shared")
        assert await security.visible_owners(alice) == {"alice", "bob"}

    _run(scenario)


def test_tenant_admin_sees_whole_tenant() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("boss", role="tenant_admin", tenant="acme")
        await _user("alice", tenant="acme")

        boss = await store.get_user("boss")
        assert await security.visible_owners(boss) == {"boss", "alice"}

    _run(scenario)


def test_tenant_admin_in_default_tenant_stays_isolated() -> None:
    """默认租户里装着升级前的全部账号，租户管理员在这里也不享受全租户视角。"""

    async def scenario() -> None:
        await _user("boss", role="tenant_admin")
        await _user("alice")

        boss = await store.get_user("boss")
        assert await security.visible_owners(boss) == {"boss"}

        subject = security.principal(boss)
        assert await security.can_see_guest(subject, "alice", "default") is False

    _run(scenario)


def test_default_tenant_cannot_be_switched_to_shared() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await tenants.update_tenant("default", internal_visibility="shared")
        assert (
            await tenants.visibility_of("default") == tenants.VISIBILITY_ISOLATED
        )

    _run(scenario)


# --------------------------------------------------------------- 对象级判定
def test_can_see_guest_matrix() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")
        await _user("alice", tenant="acme")
        await _user("bob", tenant="acme")
        await _user("carol", tenant="other")
        await _user("root", role="admin")
        await _user("boss", role="tenant_admin", tenant="acme")

        alice = security.principal(await store.get_user("alice"))
        carol = security.principal(await store.get_user("carol"))
        root = security.principal(await store.get_user("root"))
        boss = security.principal(await store.get_user("boss"))

        # 自己的机器永远可见
        assert await security.can_see_guest(alice, "alice", "acme") is True
        # 同租户但 isolated：不可见
        assert await security.can_see_guest(alice, "bob", "acme") is False
        # 跨租户：不可见
        assert await security.can_see_guest(alice, "carol", "other") is False
        # 管理员：全部可见
        assert await security.can_see_guest(root, "carol", "other") is True
        # 租户管理员：本租户可见、跨租户不可见
        assert await security.can_see_guest(boss, "bob", "acme") is True
        assert await security.can_see_guest(boss, "carol", "other") is False
        # 归属租户为空的存量行：不因租户相同而放行
        assert await security.can_see_guest(alice, "bob", "") is False
        # 对方也没有租户信息
        assert await security.can_see_guest(carol, "bob", "") is False

        # 打开 shared 后同租户可见
        await tenants.update_tenant("acme", internal_visibility="shared")
        assert await security.can_see_guest(alice, "bob", "acme") is True
        # 但仍然跨不出租户
        assert await security.can_see_guest(alice, "carol", "other") is False

    _run(scenario)


def test_can_see_guest_never_allows_region_admin_directly() -> None:
    """区域管理员的放行条件是「连接在区域内」，由 guestguard 先短路；
    本函数一律拒绝，避免将来被直接调用时绕过区域判定。"""

    async def scenario() -> None:
        await _user("reg", role="region_admin")
        reg = security.principal(await store.get_user("reg"))
        assert await security.can_see_guest(reg, "alice", "default") is False

    _run(scenario)


# ------------------------------------------------------------------ 对象守卫
def test_guestguard_blocks_cross_tenant_and_allows_shared() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")
        alice = await _user("alice", tenant="acme")
        await _user("bob", tenant="acme")
        carol = await _user("carol", tenant="other")

        ref = ownership.vm_ref(CONN, NODE, 100)
        await ownership.claim(ownership.KIND_VM, ref, "bob")

        # isolated：alice 看不见 bob 的机器 → 404
        with pytest.raises(HTTPException) as excinfo:
            await guestguard.require_guest_object(
                alice, NODE, 100, ownership.KIND_VM, connection=CONN
            )
        assert excinfo.value.status_code == 404
        # 文案不能带 vmid / node
        assert "100" not in str(excinfo.value.detail)

        # 跨租户同样 404
        with pytest.raises(HTTPException):
            await guestguard.require_guest_object(
                carol, NODE, 100, ownership.KIND_VM, connection=CONN
            )

        # 打开 shared：同租户可见
        await tenants.update_tenant("acme", internal_visibility="shared")
        await guestguard.require_guest_object(
            alice, NODE, 100, ownership.KIND_VM, connection=CONN
        )

        # 归属人自己始终可见
        bob = await store.get_user("bob")
        await guestguard.require_guest_object(
            bob, NODE, 100, ownership.KIND_VM, connection=CONN
        )

    _run(scenario)


def test_guestguard_strict_rejects_unowned_but_if_owned_allows() -> None:
    """存量机器没有归属行：严格版拒绝，``_if_owned`` 放行（窗口期兼容）。"""

    async def scenario() -> None:
        alice = await _user("alice")

        with pytest.raises(HTTPException):
            await guestguard.require_guest_object(
                alice, NODE, 200, ownership.KIND_VM, connection=CONN
            )
        await guestguard.require_guest_object_if_owned(
            alice, NODE, 200, ownership.KIND_VM, connection=CONN
        )

        # 有归属且属于别人时，宽松版照样拦
        await _user("bob")
        await ownership.claim(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, 201), "bob"
        )
        with pytest.raises(HTTPException):
            await guestguard.require_guest_object_if_owned(
                alice, NODE, 201, ownership.KIND_VM, connection=CONN
            )

    _run(scenario)


# ------------------------------------------------------------------ 任务范围
def test_task_scope_isolated_only_own_guests() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        alice = await _user("alice", tenant="acme")
        await _user("bob", tenant="acme")

        await ownership.claim(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, 100), "alice"
        )
        await ownership.claim(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, 101), "bob"
        )

        scope = await task_scope.build_scope(alice)
        assert scope is not None
        assert scope.allows_guest(CONN, NODE, 100) is True
        assert scope.allows_guest(CONN, NODE, 101) is False

    _run(scenario)


def test_task_scope_shared_covers_tenant_members() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        alice = await _user("alice", tenant="acme")
        await _user("bob", tenant="acme")
        await tenants.update_tenant("acme", internal_visibility="shared")

        await ownership.claim(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, 100), "alice"
        )
        await ownership.claim(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, 101), "bob"
        )

        scope = await task_scope.build_scope(alice)
        assert scope is not None
        assert scope.allows_guest(CONN, NODE, 100) is True
        assert scope.allows_guest(CONN, NODE, 101) is True
        # 别的连接不受影响（租户成员集合按连接分别归集）
        assert scope.allows_guest("c2", NODE, 101) is False

    _run(scenario)


def test_task_scope_admin_is_unbounded() -> None:
    async def scenario() -> None:
        root = await _user("root", role="admin")
        assert await task_scope.build_scope(root) is None

    _run(scenario)


# ------------------------------------------------------------------ 缓存指纹
def test_scope_key_contains_tenant_and_user() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        alice = await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        root = await _user("root", role="admin")

        alice_key = security.scope_key(alice)
        bob_key = security.scope_key(bob)
        assert alice_key == "t:acme:u:alice"
        assert bob_key == "t:acme:u:bob"
        # 同租户不同人也必须分档：isolated 下两人看到的集合不同
        assert alice_key != bob_key
        assert security.scope_key(root) == "all"

        # 换租户后指纹立即变化 —— 否则会继续命中旧租户的缓存
        await tenants.create_tenant("other")
        moved = await store.update_user("alice", tenant_id="other", tenant_provided=True)
        assert moved is not None
        assert security.scope_key(moved) == "t:other:u:alice"

    _run(scenario)
