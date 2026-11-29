"""运维代管（P2-7）的边界测试。

「双角色」= 归属人（决定额度、能改派）+ 代管人（能运维）。这几条是最容易写错
也最容易悄悄退化的：

* 代管是**显式行**，不是「同租户所以能看」—— 同租户的其他人仍然 404；
* 代管不能跨租户（代管行只是授权，不能穿透租户隔离）；
* 代管人能运维、**不能**转移归属；
* 机器删除 / 账号删除都要把代管行清掉，否则单机鉴权会把幽灵名字当成有效授权；
* 列表与备份归档要按同一口径把「我代管的」算进可见范围。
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
    security,
    store,
    tenants,
)
from app.routers import storages  # noqa: E402

PASSWORD = "Unit-Test-Pa55word!"
CONN = "c1"
NODE = "pve1"
VMID = 100


def _run(scenario: Callable[[], Awaitable[None]]) -> None:
    async def main() -> None:
        await store.init_db()
        await ownership.init_table()
        await security.load_roles()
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


async def _claim(owner: str, kind: str = ownership.KIND_VM) -> str:
    ref = ownership.vm_ref(CONN, NODE, VMID)
    await ownership.claim(kind, ref, owner)
    return ref


# ------------------------------------------------------------------ 单机鉴权
def test_steward_can_operate_guest_in_same_tenant() -> None:
    """isolated 租户里，代管人不是归属人也能通过单机校验。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        alice = await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        await _claim("alice")
        await ownership.set_steward(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID), "bob"
        )

        # 不抛异常即为通过；归属人自己当然也可以
        await guestguard.require_guest_object(
            bob, NODE, VMID, ownership.KIND_VM, connection=CONN
        )
        await guestguard.require_guest_object(
            alice, NODE, VMID, ownership.KIND_VM, connection=CONN
        )

    _run(scenario)


def test_revoking_steward_takes_effect_immediately() -> None:
    """撤除代管后下一次请求就 404 —— 鉴权每次现查库，没有需要等待的缓存。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        ref = await _claim("alice")
        await ownership.set_steward(ownership.KIND_VM, ref, "bob")
        await guestguard.require_guest_object(
            bob, NODE, VMID, ownership.KIND_VM, connection=CONN
        )

        await ownership.set_steward(ownership.KIND_VM, ref, "")
        with pytest.raises(HTTPException) as err:
            await guestguard.require_guest_object(
                bob, NODE, VMID, ownership.KIND_VM, connection=CONN
            )
        assert err.value.status_code == 404

    _run(scenario)


def test_plain_tenant_member_without_steward_row_is_404() -> None:
    """同租户但不是代管人 —— 隔离租户下必须仍是 404（代管不是「同租户可见」）。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        await _claim("alice")

        with pytest.raises(HTTPException) as err:
            await guestguard.require_guest_object(
                bob, NODE, VMID, ownership.KIND_VM, connection=CONN
            )
        assert err.value.status_code == 404

    _run(scenario)


def test_steward_from_another_tenant_is_404() -> None:
    """代管行不能穿透租户隔离：写入侧会拒，读取侧再兜一层。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")
        await _user("alice", tenant="acme")
        carol = await _user("carol", tenant="other")
        await _claim("alice")
        await ownership.set_steward(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID), "carol"
        )

        with pytest.raises(HTTPException) as err:
            await guestguard.require_guest_object(
                carol, NODE, VMID, ownership.KIND_VM, connection=CONN
            )
        assert err.value.status_code == 404

    _run(scenario)


def test_steward_cannot_transfer_ownership() -> None:
    """代管只换运维权，不换归属权；管理员不受这条限制。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("alice", tenant="acme")
        boss = await _user("boss", role="tenant_admin", tenant="acme")
        root = await _user("root", role="admin")
        await _claim("alice")
        await ownership.set_steward(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID), "boss"
        )

        with pytest.raises(HTTPException) as err:
            await guestguard.ensure_can_transfer_ownership(
                boss, ownership.KIND_VM, CONN, NODE, VMID
            )
        assert err.value.status_code == 403

        # 超管可以处理归属争议
        await guestguard.ensure_can_transfer_ownership(
            root, ownership.KIND_VM, CONN, NODE, VMID
        )

    _run(scenario)


def test_steward_without_row_passes_transfer_guard() -> None:
    """没有代管行的人不受这条限制（是否允许改派由权限点与租户边界决定）。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        alice = await _user("alice", tenant="acme")
        await _claim("alice")
        await guestguard.ensure_can_transfer_ownership(
            alice, ownership.KIND_VM, CONN, NODE, VMID
        )

    _run(scenario)


# ------------------------------------------------------------------ 写入校验
def test_set_steward_takes_effect_and_is_audited() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        boss = await _user("boss", role="tenant_admin", tenant="acme")
        alice = await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        ref = await _claim("alice")

        result = await guestguard.set_guest_steward(
            boss,
            None,
            kind=ownership.KIND_VM,
            connection=CONN,
            node=NODE,
            vmid=VMID,
            steward="bob",
            owner_tenant="acme",
            action_prefix="vm",
            reason="值班交接",
        )
        assert result == {"steward": "bob", "previous_steward": None}
        assert await ownership.get_steward(ownership.KIND_VM, ref) == "bob"
        # 归属没有被顺带改掉
        assert await ownership.get_owner(ownership.KIND_VM, ref) == "alice"
        audit = await store.list_audit(action="vm.steward")
        assert audit["items"], "代管变更必须留下审计"
        assert audit["items"][0]["target"] == f"{NODE}/{VMID}"

        # 空值 = 撤销，返回变更前的人
        cleared = await guestguard.set_guest_steward(
            boss,
            None,
            kind=ownership.KIND_VM,
            connection=CONN,
            node=NODE,
            vmid=VMID,
            steward="",
            owner_tenant="acme",
            action_prefix="vm",
        )
        assert cleared == {"steward": None, "previous_steward": "bob"}
        assert await ownership.get_steward(ownership.KIND_VM, ref) is None

    _run(scenario)


def test_tenant_admin_cannot_assign_steward_outside_tenant() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await tenants.create_tenant("other")
        boss = await _user("boss", role="tenant_admin", tenant="acme")
        await _user("alice", tenant="acme")
        await _user("carol", tenant="other")
        await _claim("alice")

        with pytest.raises(HTTPException) as err:
            await guestguard.set_guest_steward(
                boss,
                None,
                kind=ownership.KIND_VM,
                connection=CONN,
                node=NODE,
                vmid=VMID,
                steward="carol",
                owner_tenant="acme",
                action_prefix="vm",
            )
        assert err.value.status_code in (400, 403)

    _run(scenario)


def test_set_steward_rejects_unknown_user() -> None:
    async def scenario() -> None:
        root = await _user("root", role="admin")
        await _claim("root")

        with pytest.raises(HTTPException) as err:
            await guestguard.set_guest_steward(
                root,
                None,
                kind=ownership.KIND_VM,
                connection=CONN,
                node=NODE,
                vmid=VMID,
                steward="ghost",
                owner_tenant="default",
                action_prefix="vm",
            )
        assert err.value.status_code == 404

    _run(scenario)


# ------------------------------------------------------------------ 清理路径
def test_forget_user_clears_steward_rows() -> None:
    """删号后不能留下「幽灵代管人」—— 否则单机鉴权会认一个不存在的账号。"""

    async def scenario() -> None:
        await _user("alice")
        await _user("bob")
        ref = await _claim("alice")
        await ownership.set_steward(ownership.KIND_VM, ref, "bob")
        assert await ownership.get_steward(ownership.KIND_VM, ref) == "bob"

        await ownership.forget_user("bob")
        assert await ownership.get_steward(ownership.KIND_VM, ref) is None

    _run(scenario)


def test_forget_guest_clears_steward_rows() -> None:
    async def scenario() -> None:
        await _user("alice")
        await _user("bob")
        await _claim("alice")
        await ownership.set_steward(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID), "bob"
        )
        await ownership.forget_guest(CONN, NODE, VMID)
        assert (
            await ownership.get_steward(
                ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID)
            )
            is None
        )

    _run(scenario)


# -------------------------------------------------------------- 备份归档可见性
def test_backup_archive_visible_to_steward() -> None:
    """归档跟着机器归属走，但代管人要在备份页看得到自己代管的那台。"""

    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await _user("alice", tenant="acme")
        bob = await _user("bob", tenant="acme")
        await _claim("alice")
        await ownership.set_steward(
            ownership.KIND_VM, ownership.vm_ref(CONN, NODE, VMID), "bob"
        )
        archives = [{"vmid": VMID, "notes": "", "volid": f"pbs:backup/vm/{VMID}"}]

        visible = await storages._scope_backup_archives(archives, bob, NODE, CONN)
        assert [item["vmid"] for item in visible] == [VMID]

        # 同租户的非代管成员仍然看不到
        carol = await _user("carol", tenant="acme")
        assert await storages._scope_backup_archives(archives, carol, NODE, CONN) == []

    _run(scenario)
