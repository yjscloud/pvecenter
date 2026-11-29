"""按作用域覆盖的配置（租户 > 全局）。

为什么不改 ``settings`` 的主键
------------------------------
``settings`` 是一张 ``key -> value`` 的单表 KV，全平台一份。把它改成
``(namespace, key)`` 需要重建主键 —— 那是**不可回滚**的结构变更，而且升级
过程一旦中断就会留下一张半新半旧的表。所以这里走「新表 + 回落」：

* 全局默认值仍然只存在 ``settings`` 里（一份真相，不动）；
* 某个租户要覆盖某一项时，在本表写一行；
* 读取顺序：``panel_scoped_settings(tenant)`` → ``settings``。

本阶段只解析**租户层**。表结构预留了 ``group`` / ``user`` 两个取值，但解析链
**故意不查**它们：

* 计划约束就是「租户 > 全局，后续可插入组层」；
* 组层一旦启用就要先回答「一人多组时谁的配置生效」，那是策略问题不是存储问题；
* 用户级偏好已经有 ``user_prefs``（见 :mod:`app.prefs`），再在这里做一层用户级
  会立刻出现两处真相。

所以写入 ``group`` / ``user`` 会被**显式拒绝**（:data:`RESOLVABLE_SCOPES`）：
让数据写进去却读不出来，比直接报错难查得多。

「命中空值」与「没有这一行」不是一回事
--------------------------------------
* 行不存在 → 回落到全局值；
* 行存在但 ``value`` 是空串 → **显式清空**，不再回落。

这个区分沿用额度模块的既有约定（``app.quota`` 的「配了但留空 ≠ 没配」），
不引入第二套心智模型。

密钥类配置不要明文存这里
------------------------
飞书 token、AI api key 这类值必须先用 :mod:`app.crypto` 加密再写入，
本模块不做自动加密（不同配置项是否需要加密不一样，自动加会让读取方必须知道
该不该解密，反而更容易错）。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, Optional, Tuple

from . import database

logger = logging.getLogger(__name__)

#: 作用域类型：可以写的全部取值。
SCOPE_TENANT = "tenant"
SCOPE_GROUP = "group"
SCOPE_USER = "user"
ALL_SCOPES: Tuple[str, ...] = (SCOPE_TENANT, SCOPE_GROUP, SCOPE_USER)

#: 解析链**当前实际支持**的作用域。加层时改这里 + :func:`effective_setting`，
#: 两处必须同时改：只改一处会出现「写得进去但读不出来」的静默失效。
RESOLVABLE_SCOPES: Tuple[str, ...] = (SCOPE_TENANT,)

#: 键只允许小写字母 / 数字 / 下划线 / 点 / 中划线 / 冒号，最长 128。
_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]*$")

#: 进程内读缓存时长（秒）。与 ``store.SETTINGS_CACHE_TTL`` 取同一个值：
#: 两条读路径的滞后程度必须一致，否则「改了全局立刻生效、改了租户却要等」
#: 会让人以为是覆盖没写进去。
CACHE_TTL = 5.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_scoped_settings (
    -- tenant / group / user（当前只有 tenant 会被解析，见 RESOLVABLE_SCOPES）
    scope_type VARCHAR(16)  NOT NULL,
    -- 租户 id / 组 id / username
    scope_id   VARCHAR(64)  NOT NULL,
    -- 与 settings.`key` 同一命名空间，方便「同一个键换个表」地回落
    `key`      VARCHAR(128) NOT NULL,
    -- 与 settings.value 一样存字符串；JSON 由调用方序列化。
    -- 空串 = 显式清空（不再回落全局），与「没有这一行」不同。
    `value`    TEXT         NOT NULL,
    updated    BIGINT       NOT NULL,
    updated_by VARCHAR(64)  DEFAULT '',
    PRIMARY KEY (scope_type, scope_id, `key`),
    -- 「这个键都在哪些作用域配过」的排查查询
    KEY idx_scoped_by_key (`key`, scope_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

#: ``(scope_type, scope_id, key) -> (写入时间, 值或 None)``。
#: 值为 ``None`` 表示**查过、库里没有**，与「没查过」区分开，否则空配置
#: 每次都要打库。
_cache: Dict[Tuple[str, str, str], Tuple[float, Optional[str]]] = {}


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.commit()


# --------------------------------------------------------------------- 校验
def normalise_scope(scope_type: Any, scope_id: Any) -> Tuple[str, str]:
    """校验作用域；不合法抛 :class:`ValueError`。"""
    kind = str(scope_type or "").strip().lower()
    if kind not in ALL_SCOPES:
        raise ValueError(f"未知的配置作用域：{scope_type}")
    if kind not in RESOLVABLE_SCOPES:
        raise ValueError(
            f"作用域 {kind} 尚未启用：当前只有 {', '.join(RESOLVABLE_SCOPES)} 会参与解析"
        )
    ident = str(scope_id or "").strip()
    if not ident:
        raise ValueError("作用域标识不能为空")
    if len(ident) > 64:
        raise ValueError("作用域标识最长 64 个字符")
    return kind, ident


def normalise_key(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("配置键不能为空")
    if len(text) > 128:
        raise ValueError("配置键最长 128 个字符")
    if not _KEY_PATTERN.match(text):
        raise ValueError("配置键只能包含小写字母、数字、下划线、点、中划线和冒号")
    return text


# --------------------------------------------------------------------- 缓存
def clear_scoped_cache() -> None:
    """清空读缓存（测试清库、外部进程改库后用）。"""
    _cache.clear()


def forget_scoped(scope_type: str, scope_id: str, key: str) -> None:
    """作废单个条目的缓存。"""
    _cache.pop((str(scope_type), str(scope_id), str(key)), None)


def _remember(scope_type: str, scope_id: str, key: str, value: Optional[str]) -> None:
    _cache[(scope_type, scope_id, key)] = (time.time(), value)


def _cached(scope_type: str, scope_id: str, key: str) -> Tuple[bool, Optional[str]]:
    """``(是否命中缓存, 值)``。"""
    entry = _cache.get((scope_type, scope_id, key))
    if entry is None:
        return False, None
    if time.time() - entry[0] >= CACHE_TTL:
        _cache.pop((scope_type, scope_id, key), None)
        return False, None
    return True, entry[1]


# --------------------------------------------------------------------- 读取
async def get_scoped(
    scope_type: str, scope_id: str, key: str
) -> Optional[str]:
    """读某一作用域下的覆盖值；**没有这一行**返回 ``None``（空串是有效值）。

    与 :func:`effective_setting` 的区别：这个函数不做回落，调用方拿到的
    ``None`` 就是「这里没配」。
    """
    kind = str(scope_type or "").strip().lower()
    ident = str(scope_id or "").strip()
    text = str(key or "").strip()
    if not kind or not ident or not text:
        return None

    hit, value = _cached(kind, ident, text)
    if hit:
        return value

    try:
        async with database.connect() as db:
            cursor = await db.execute(
                "SELECT `value` FROM panel_scoped_settings"
                " WHERE scope_type = ? AND scope_id = ? AND `key` = ?",
                (kind, ident, text),
            )
            row = await cursor.fetchone()
    except Exception:  # noqa: BLE001 - 表还没建 / 读库抖动：当作「没配」
        logger.debug(
            "读取按作用域配置失败 scope=%s/%s key=%s", kind, ident, text, exc_info=True
        )
        return None

    value = str(row[0]) if row is not None else None
    _remember(kind, ident, text, value)
    return value


async def effective_setting(key: str, tenant_id: Optional[str] = None) -> Optional[str]:
    """解析链：租户覆盖 → 全局默认。

    ``tenant_id`` 为空时直接走全局（不查覆盖表）：管理员视角、后台作业、
    建表阶段都会在「还不知道是哪个租户」的情况下读配置。
    """
    text = str(key or "").strip()
    if not text:
        return None

    tenant = str(tenant_id or "").strip().lower()
    if tenant and SCOPE_TENANT in RESOLVABLE_SCOPES:
        override = await get_scoped(SCOPE_TENANT, tenant, text)
        if override is not None:
            # 空串是有效值（显式清空），必须原样返回，不能继续回落
            return override

    from . import store  # 局部导入：store 会连带加载 tenants，放模块顶部会拉长导入链

    return await store.get_setting(text)


async def list_scoped(scope_type: str, scope_id: str) -> Dict[str, str]:
    """某个作用域下配置的全部覆盖项（租户设置页用）。"""
    kind = str(scope_type or "").strip().lower()
    ident = str(scope_id or "").strip()
    if kind not in ALL_SCOPES or not ident:
        return {}
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT `key`, `value` FROM panel_scoped_settings"
            " WHERE scope_type = ? AND scope_id = ? ORDER BY `key`",
            (kind, ident),
        )
        return {str(row[0]): str(row[1]) for row in await cursor.fetchall()}


# --------------------------------------------------------------------- 写入
async def set_scoped(
    scope_type: str,
    scope_id: str,
    key: str,
    value: Any,
    updated_by: str = "",
) -> None:
    """写一条覆盖。作用域必须是 :data:`RESOLVABLE_SCOPES` 里的（见模块说明）。"""
    kind, ident = normalise_scope(scope_type, scope_id)
    text = normalise_key(key)
    payload = "" if value is None else str(value)
    async with database.connect() as db:
        await db.execute(
            database.upsert_sql(
                "panel_scoped_settings",
                ["scope_type", "scope_id", "key", "value", "updated", "updated_by"],
                ["scope_type", "scope_id", "key"],
                ["value", "updated", "updated_by"],
            ),
            (kind, ident, text, payload, int(time.time()), str(updated_by or "")),
        )
        await db.commit()
    # 写穿透：本进程必须立刻看到刚写的值，不能等 TTL
    _remember(kind, ident, text, payload)


async def delete_scoped(scope_type: str, scope_id: str, key: str) -> bool:
    """删掉覆盖行 → 该键回到「跟随全局」。返回是否真的删了一行。"""
    kind = str(scope_type or "").strip().lower()
    ident = str(scope_id or "").strip()
    text = str(key or "").strip()
    if not kind or not ident or not text:
        return False
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM panel_scoped_settings"
            " WHERE scope_type = ? AND scope_id = ? AND `key` = ?",
            (kind, ident, text),
        )
        await db.commit()
        deleted = int(cursor.rowcount or 0) > 0
    forget_scoped(kind, ident, text)
    return deleted


async def delete_scope(scope_type: str, scope_id: str) -> int:
    """清掉某个作用域的全部覆盖（删租户 / 删组时调用），返回删除行数。"""
    kind = str(scope_type or "").strip().lower()
    ident = str(scope_id or "").strip()
    if not kind or not ident:
        return 0
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM panel_scoped_settings WHERE scope_type = ? AND scope_id = ?",
            (kind, ident),
        )
        await db.commit()
        removed = int(cursor.rowcount or 0)
    for cache_key in [k for k in _cache if k[0] == kind and k[1] == ident]:
        _cache.pop(cache_key, None)
    return removed
