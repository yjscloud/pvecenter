"""配置命名空间（P0-5）的回归测试。

覆盖四件必须成立的事：

1. **覆盖与回落**：租户写了覆盖就读覆盖，没写就读全局；
2. **空串不等于没配**：显式清空之后**不能**再回落全局（这是最容易写错的一条）；
3. **作用域限制**：``group`` / ``user`` 结构上预留但当前拒绝写入 —— 写进去
   读不出来是最难查的一类静默失效；
4. **缓存**：写穿透（写完立刻能读到）+ 清缓存后重新从库里取。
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

from app import database, scopedsettings, store, tenants  # noqa: E402

PASSWORD = "Unit-Test-Pa55word!"


def _run(scenario: Callable[[], Awaitable[None]]) -> None:
    async def main() -> None:
        await store.init_db()
        await scopedsettings.init_table()
        try:
            await scenario()
        finally:
            await database.close_pool()

    asyncio.run(main())


@pytest.fixture(autouse=True)
def db(clean_mysql_db):
    """每个用例前清库；建表交给 :func:`_run`（同一个事件循环）。"""
    yield


# ------------------------------------------------------------------ 基本读写
def test_tenant_override_wins_over_global() -> None:
    async def scenario() -> None:
        await tenants.create_tenant("acme")
        await store.set_setting("demo.key", "global-value")
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "acme-value")

        assert await scopedsettings.effective_setting("demo.key", "acme") == "acme-value"
        # 别的租户仍然读全局
        assert (
            await scopedsettings.effective_setting("demo.key", "default")
            == "global-value"
        )
        # 不指定租户（管理员 / 后台作业）也读全局
        assert await scopedsettings.effective_setting("demo.key") == "global-value"

    _run(scenario)


def test_missing_row_falls_back_to_global() -> None:
    async def scenario() -> None:
        await store.set_setting("demo.key", "global-value")
        assert await scopedsettings.effective_setting("demo.key", "acme") == "global-value"
        # 两边都没有 → None（不是空串）
        assert await scopedsettings.effective_setting("nope.key", "acme") is None

    _run(scenario)


def test_empty_string_is_an_explicit_clear_not_a_fallback() -> None:
    """显式清空之后必须**停止回落**，否则「我想让这个租户用默认值」无法表达。"""

    async def scenario() -> None:
        await store.set_setting("demo.key", "global-value")
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "")
        assert await scopedsettings.effective_setting("demo.key", "acme") == ""

    _run(scenario)


def test_delete_override_returns_to_global() -> None:
    async def scenario() -> None:
        await store.set_setting("demo.key", "global-value")
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "acme-value")

        assert await scopedsettings.delete_scoped("tenant", "acme", "demo.key") is True
        assert (
            await scopedsettings.effective_setting("demo.key", "acme")
            == "global-value"
        )
        # 再删一次返回 False（本来就是没有）
        assert await scopedsettings.delete_scoped("tenant", "acme", "demo.key") is False

    _run(scenario)


def test_get_scoped_does_not_fall_back() -> None:
    """``get_scoped`` 是「只看这一层」，不能悄悄回落到全局。"""

    async def scenario() -> None:
        await store.set_setting("demo.key", "global-value")
        assert await scopedsettings.get_scoped("tenant", "acme", "demo.key") is None

    _run(scenario)


# ------------------------------------------------------------------ 作用域限制
def test_group_and_user_scope_are_rejected_for_writes() -> None:
    async def scenario() -> None:
        for kind in ("group", "user"):
            with pytest.raises(ValueError):
                await scopedsettings.set_scoped(kind, "x", "demo.key", "v")
        # 完全非法的类型
        with pytest.raises(ValueError):
            await scopedsettings.set_scoped("org", "x", "demo.key", "v")

    _run(scenario)


def test_scope_and_key_validation() -> None:
    async def scenario() -> None:
        with pytest.raises(ValueError):
            await scopedsettings.set_scoped("tenant", "", "demo.key", "v")
        with pytest.raises(ValueError):
            await scopedsettings.set_scoped("tenant", "a" * 65, "demo.key", "v")
        for bad_key in ("", "Upper.Key", "with space", "-leading"):
            with pytest.raises(ValueError):
                await scopedsettings.set_scoped("tenant", "acme", bad_key, "v")

    _run(scenario)


# ------------------------------------------------------------------ 列表 / 清理
def test_list_scoped_returns_all_keys_of_scope() -> None:
    async def scenario() -> None:
        await scopedsettings.set_scoped("tenant", "acme", "a.key", "1")
        await scopedsettings.set_scoped("tenant", "acme", "b.key", "2")
        await scopedsettings.set_scoped("tenant", "other", "c.key", "3")

        items = await scopedsettings.list_scoped("tenant", "acme")
        assert items == {"a.key": "1", "b.key": "2"}

    _run(scenario)


def test_delete_scope_clears_everything_for_that_scope() -> None:
    async def scenario() -> None:
        await scopedsettings.set_scoped("tenant", "acme", "a.key", "1")
        await scopedsettings.set_scoped("tenant", "acme", "b.key", "2")
        await scopedsettings.set_scoped("tenant", "other", "c.key", "3")

        removed = await scopedsettings.delete_scope("tenant", "acme")
        assert removed == 2
        assert await scopedsettings.list_scoped("tenant", "acme") == {}
        # 别的租户不受影响
        assert await scopedsettings.list_scoped("tenant", "other") == {"c.key": "3"}

    _run(scenario)


# ------------------------------------------------------------------ 缓存行为
def test_write_through_cache() -> None:
    """写完立刻读必须是最新值，不能等 5 秒 TTL。"""

    async def scenario() -> None:
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "v1")
        assert await scopedsettings.effective_setting("demo.key", "acme") == "v1"
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "v2")
        assert await scopedsettings.effective_setting("demo.key", "acme") == "v2"

        await scopedsettings.delete_scoped("tenant", "acme", "demo.key")
        # 删完必须回到「没有这一行」的语义，而不是残留 v2
        assert await scopedsettings.get_scoped("tenant", "acme", "demo.key") is None

    _run(scenario)


def test_clear_scoped_cache_forces_reread() -> None:
    async def scenario() -> None:
        await scopedsettings.set_scoped("tenant", "acme", "demo.key", "v1")
        # 绕过本模块直接改库，模拟另一个进程写入
        async with database.connect() as db:
            await db.execute(
                "UPDATE panel_scoped_settings SET `value` = 'v2' WHERE scope_id = 'acme'"
            )
            await db.commit()
        # 缓存还在，读到旧值（这正说明缓存生效）
        assert await scopedsettings.get_scoped("tenant", "acme", "demo.key") == "v1"
        scopedsettings.clear_scoped_cache()
        assert await scopedsettings.get_scoped("tenant", "acme", "demo.key") == "v2"

    _run(scenario)
