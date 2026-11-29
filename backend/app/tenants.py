"""租户：多租户隔离的顶层实体。

为什么需要一张独立的租户表
--------------------------
面板此前的隔离模型只到「用户」这一层：可见性、额度、归属全部以 ``username``
为键（见 :mod:`app.ownership`）。这对「一人一个空间」够用，但表达不了
「一个客户 / 一个部门下面有若干人，这些人共享同一份资源与额度」。

租户是**授权主体的上层**，本身不是登录身份：用户仍然用 username 登录，
租户只回答「这个人和哪些人属于同一个边界」。

为什么表名叫 ``panel_tenants`` 而不是 ``tenants``
------------------------------------------------
``tenants`` 太通用了。任何共用同一个 MySQL 实例的历史项目 / 原型都可能留下一张
同名表，而 ``CREATE TABLE IF NOT EXISTS`` 遇到它不会报错、只会静默沿用错误的
结构，后续 INSERT 才炸在「未知的 NOT NULL 列」上，排查成本很高。面板的老表
（``users`` / ``roles``）是 v1 就有的名字没法动，新建的表没有这个包袱，加个
``panel_`` 前缀把冲突面降到零。

几条硬约定
----------
* ``id`` 是**字符串 slug**（``default`` / ``acme``），不是自增整数。它要被
  ``node_scope.subject``、审计 detail、日志直接引用，可读性比省 4 字节重要；
* 内置租户 ``default`` **不可删除**：升级上来的存量用户与资源全部落在它下面，
  删掉等于把面板变成一座空城；
* 删除租户不做级联删用户 —— 必须先迁走成员（见 :func:`delete_tenant`）。
  静默删号是不可逆的，宁可让管理员看到一条明确的错误。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from . import database

logger = logging.getLogger(__name__)

#: 内置默认租户。存量用户、存量资源的 ``tenant_id`` 都是它。
DEFAULT_TENANT_ID = "default"
DEFAULT_TENANT_NAME = "默认租户"

#: 租户状态。停用后成员不可登录、资源对非超管不可见（判定见 app.security）。
STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"
TENANT_STATUSES = (STATUS_ACTIVE, STATUS_DISABLED)

#: 租户内部可见性。``isolated`` = 成员之间仍按归属隔离（等价于升级前的行为）；
#: ``shared`` = 同租户成员互相可见。
#:
#: 默认必须是 ``isolated``：升级后所有存量账号都落在 ``default`` 租户里，
#: 一旦默认 ``shared``，「同租户可见」就会让**全部老用户互相看到对方的机器**，
#: 这是一次静默的越权扩大，而且不会有任何报错提示。
VISIBILITY_ISOLATED = "isolated"
VISIBILITY_SHARED = "shared"
TENANT_VISIBILITIES = (VISIBILITY_ISOLATED, VISIBILITY_SHARED)

#: ``id`` 的长度上限，必须与各表 ``tenant_id VARCHAR(32)`` 保持一致。
MAX_ID_LENGTH = 32

#: ``id`` 只允许小写字母 / 数字 / 下划线 / 点 / 中划线，且必须以字母或数字开头。
#: 限制得这么死是因为它会被拼进审计 detail 与 URL，出现 ``/`` 或空格会很难查。
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_tenants (
    -- 租户标识（slug）。不用自增：要被 node_scope.subject / 审计 detail 直接引用。
    id          VARCHAR(32)  NOT NULL,
    name        VARCHAR(128) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    -- active / disabled。停用不清数据，只挡登录与可见性。
    status      VARCHAR(16)  NOT NULL DEFAULT 'active',
    -- isolated / shared：成员之间是否互相可见。默认 isolated（见模块常量说明）。
    internal_visibility VARCHAR(16) NOT NULL DEFAULT 'isolated',
    created     BIGINT       NOT NULL,
    updated     BIGINT       NOT NULL DEFAULT 0,
    -- 创建人（审计用，不参与鉴权）
    created_by  VARCHAR(64)  DEFAULT '',
    PRIMARY KEY (id),
    KEY idx_tenant_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        # 旧库补列：internal_visibility 是后加的，DEFAULT 'isolated' 即完成存量
        # 回填 —— 这一点至关重要：存量账号全在 default 租户，默认值必须是
        # isolated，否则升级瞬间所有人互相可见。
        await database.add_columns(
            db,
            "panel_tenants",
            (
                (
                    "internal_visibility",
                    "ALTER TABLE panel_tenants ADD COLUMN internal_visibility"
                    " VARCHAR(16) NOT NULL DEFAULT 'isolated'",
                ),
            ),
        )
        await db.commit()


async def ensure_default() -> None:
    """保证默认租户存在（幂等）。

    ``users.tenant_id`` 的列默认值就是 ``default``，所以这一行必须在建用户表之前
    存在；否则「加列即完成回填」这件事就落空了一半。
    """
    existing = await get_tenant(DEFAULT_TENANT_ID)
    if existing is not None:
        return
    now = int(time.time())
    async with database.connect() as db:
        await db.execute(
            "INSERT INTO panel_tenants (id, name, description, status, created, updated,"
            " created_by) VALUES (?, ?, '', ?, ?, ?, 'system')"
            " ON DUPLICATE KEY UPDATE id = id",
            (DEFAULT_TENANT_ID, DEFAULT_TENANT_NAME, STATUS_ACTIVE, now, now),
        )
        await db.commit()


# --------------------------------------------------------------------- 校验
def normalise_id(value: Any) -> str:
    """规范化并校验租户 id；不合法直接抛 :class:`ValueError`。

    ``ValueError`` 而不是 HTTPException：这一层不感知 HTTP，路由层自己翻译状态码。
    """
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError("租户标识不能为空")
    if len(text) > MAX_ID_LENGTH:
        raise ValueError(f"租户标识最长 {MAX_ID_LENGTH} 个字符")
    if not _ID_PATTERN.match(text):
        raise ValueError("租户标识只能包含小写字母、数字、下划线、点和中划线，且以字母或数字开头")
    return text


def clean_name(value: Any, default: str = "") -> str:
    """显示名清洗：去首尾空白，空则退回 ``default``。"""
    text = str(value or "").strip()
    return text or default


def normalise_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in TENANT_STATUSES else STATUS_ACTIVE


def normalise_visibility(value: Any) -> str:
    """规范化内部可见性；未知值一律收敛成 ``isolated``。

    收敛方向刻意选「更严格」的那个：宁可让某个租户少看见几台机器（可排查、
    可重开），也不能因为一个脏值把隔离关掉。
    """
    text = str(value or "").strip().lower()
    return text if text in TENANT_VISIBILITIES else VISIBILITY_ISOLATED


def _row_to_tenant(row: database.Row) -> Dict[str, Any]:
    # internal_visibility 是后补的列：缺失（补列之前的行 / 手工删过列）按
    # isolated 兜底，与 normalise_visibility 的收敛方向一致。
    try:
        visibility = normalise_visibility(row["internal_visibility"])
    except (KeyError, IndexError):
        visibility = VISIBILITY_ISOLATED
    return {
        "id": str(row["id"]),
        "name": row["name"] or str(row["id"]),
        "description": row["description"] or "",
        "status": normalise_status(row["status"]),
        "internal_visibility": visibility,
        "created": int(row["created"] or 0),
        "updated": int(row["updated"] or 0),
        "created_by": row["created_by"] or "",
    }


# --------------------------------------------------------------- 可见性缓存
#: 内部可见性的读缓存。它挂在鉴权链路上（每台机器的每次访问都要问一次），
#: 而它几乎从不变化；不缓存等于每个请求多打一次库。
_VISIBILITY_TTL = 5.0
_visibility_cache: Dict[str, Tuple[float, str]] = {}

#: 租户状态的读缓存。与可见性同一个 TTL：它也在每个请求的鉴权链路上。
#: 停用 / 启用时由 :func:`clear_visibility_cache` 一并清掉，最多 5 秒生效。
_status_cache: Dict[str, Tuple[float, str]] = {}


def clear_visibility_cache(tenant_id: Optional[str] = None) -> None:
    """作废可见性缓存；不传租户则全清（测试清库、批量迁移后调用）。"""
    text = str(tenant_id or "").strip().lower()
    if text:
        _visibility_cache.pop(text, None)
        _status_cache.pop(text, None)
    else:
        _visibility_cache.clear()
        _status_cache.clear()


async def status_of(tenant_id: str) -> str:
    """租户状态（``active`` / ``disabled``），带 5 秒缓存。

    未知租户按 ``disabled`` 处理：能走到这里的都是用户身上已有的 tenant_id，
    查不到说明数据不一致（例如租户被绕过接口直接删掉），此时放行等于把边界
    开在最不该开的地方。
    """
    text = str(tenant_id or "").strip().lower() or DEFAULT_TENANT_ID
    if text == DEFAULT_TENANT_ID:
        # 默认租户永远存在且不可停用（见 update_tenant / delete_tenant），
        # 省掉鉴权链路上最常见的那次读库。
        return STATUS_ACTIVE
    entry = _status_cache.get(text)
    if entry is not None and time.time() - entry[0] < _VISIBILITY_TTL:
        return entry[1]

    found = await get_tenant(text)
    value = (
        str(found.get("status") or STATUS_ACTIVE)
        if found is not None
        else STATUS_DISABLED
    )
    _status_cache[text] = (time.time(), value)
    return value


async def visibility_of(tenant_id: str) -> str:
    """租户的内部可见性，带 5 秒缓存。

    未知租户、停用租户一律返回 ``isolated``：收敛方向必须选「更严格」的那个，
    否则一个查不到的租户会让「同租户可见」凭空成立。
    """
    text = str(tenant_id or "").strip().lower() or DEFAULT_TENANT_ID
    entry = _visibility_cache.get(text)
    if entry is not None and time.time() - entry[0] < _VISIBILITY_TTL:
        return entry[1]

    found = await get_tenant(text)
    if found is None or found.get("status") != STATUS_ACTIVE:
        value = VISIBILITY_ISOLATED
    else:
        value = normalise_visibility(found.get("internal_visibility"))
    _visibility_cache[text] = (time.time(), value)
    return value


# --------------------------------------------------------------------- 读取
async def list_tenants(include_disabled: bool = True) -> List[Dict[str, Any]]:
    """列出全部租户。默认带上停用的，管理界面要能看见并恢复它们。"""
    query = "SELECT * FROM panel_tenants"
    params: tuple = ()
    if not include_disabled:
        query += " WHERE status = ?"
        params = (STATUS_ACTIVE,)
    query += " ORDER BY (id = 'default') DESC, id"
    async with database.connect() as db:
        cursor = await db.execute(query, params)
        return [_row_to_tenant(row) for row in await cursor.fetchall()]


async def get_tenant(tenant_id: str) -> Optional[Dict[str, Any]]:
    text = str(tenant_id or "").strip().lower()
    if not text:
        return None
    async with database.connect() as db:
        cursor = await db.execute("SELECT * FROM panel_tenants WHERE id = ?", (text,))
        row = await cursor.fetchone()
        return _row_to_tenant(row) if row else None


async def tenant_exists(tenant_id: str) -> bool:
    return await get_tenant(tenant_id) is not None


async def ensure_active(tenant_id: str) -> None:
    """要求租户处于可加入状态（存在且未停用），否则抛 ``ValueError``。

    用在「往租户里放东西」的写路径（建号、迁租户、建组）：停用租户还能新增成员
    等于停用只停了一半 —— 后台仍在扩容，启用后凭空多出一批账号。
    """
    text = str(tenant_id or "").strip().lower() or DEFAULT_TENANT_ID
    found = await get_tenant(text)
    if found is None:
        raise ValueError(f"租户 {text} 不存在")
    if str(found.get("status") or STATUS_ACTIVE) != STATUS_ACTIVE:
        raise ValueError("租户已停用，不能新增成员或用户组")


async def count_members(tenant_id: str) -> int:
    """该租户下的账号数。删租户前必须为 0。"""
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM users WHERE tenant_id = ?", (str(tenant_id or ""),)
        )
        (count,) = await cursor.fetchone()
        return int(count)


# --------------------------------------------------------------------- 写入
async def create_tenant(
    tenant_id: str,
    name: str = "",
    description: str = "",
    status: str = STATUS_ACTIVE,
    created_by: str = "",
    internal_visibility: str = VISIBILITY_ISOLATED,
) -> Dict[str, Any]:
    """新建租户。id 重复抛 ``ValueError``（调用方翻译成 409）。"""
    clean_id = normalise_id(tenant_id)
    if await tenant_exists(clean_id):
        raise ValueError(f"租户标识 {clean_id} 已存在")
    now = int(time.time())
    async with database.connect() as db:
        await db.execute(
            "INSERT INTO panel_tenants (id, name, description, status,"
            " internal_visibility, created, updated, created_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clean_id,
                clean_name(name, clean_id),
                str(description or "").strip(),
                normalise_status(status),
                normalise_visibility(internal_visibility),
                now,
                now,
                str(created_by or ""),
            ),
        )
        await db.commit()
    # 新建即可能被读：把可能残留的「不存在」缓存作废
    clear_visibility_cache(clean_id)
    created = await get_tenant(clean_id)
    return created or {}


async def update_tenant(
    tenant_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    status: Optional[str] = None,
    internal_visibility: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """改显示名 / 备注 / 状态 / 内部可见性。``None`` 表示该字段不动。

    **不提供改 id**：id 已经被 ``users.tenant_id``、``node_scope.subject``、
    ``resource_owner.tenant_id`` 多处引用，改名等于一次全库搬迁，且外部脚本与
    URL 会一起失效。真要换标识，按「新建 + 迁成员」走。
    """
    clean_id = str(tenant_id or "").strip().lower()
    if not clean_id:
        return None

    fields: List[str] = []
    values: List[Any] = []
    if status is not None:
        wanted_status = str(status).strip().lower()
        if wanted_status not in TENANT_STATUSES:
            raise ValueError(f"未知的租户状态：{status}")
        if clean_id == DEFAULT_TENANT_ID and wanted_status != STATUS_ACTIVE:
            # 默认租户装着全部存量账号；停用它等于把升级前的所有账号一起停掉，
            # 而管理员的 ensure_tenant_active 对 default 有意跳过，会造成
            # 「显示已停用、实际还能用」的矛盾状态。直接不允许。
            raise ValueError("默认租户不能停用")
    if name is not None:
        fields.append("name = ?")
        values.append(clean_name(name, clean_id))
    if description is not None:
        fields.append("description = ?")
        values.append(str(description).strip())
    if status is not None:
        if str(status).strip().lower() not in TENANT_STATUSES:
            raise ValueError(f"未知的租户状态：{status}")
        if clean_id == DEFAULT_TENANT_ID and str(status).strip().lower() != STATUS_ACTIVE:
            raise ValueError("默认租户不能停用")
        fields.append("status = ?")
        values.append(str(status).strip().lower())
    if internal_visibility is not None:
        wanted = str(internal_visibility).strip().lower()
        if wanted not in TENANT_VISIBILITIES:
            raise ValueError(f"未知的内部可见性：{internal_visibility}")
        if clean_id == DEFAULT_TENANT_ID and wanted != VISIBILITY_ISOLATED:
            # default 租户里装着全部存量账号：把它改成 shared 等于一键取消隔离。
            raise ValueError("默认租户必须保持内部隔离（isolated）")
        fields.append("internal_visibility = ?")
        values.append(wanted)

    if not fields:
        return await get_tenant(clean_id)

    fields.append("updated = ?")
    values.append(int(time.time()))
    values.append(clean_id)
    async with database.connect() as db:
        await db.execute(
            f"UPDATE panel_tenants SET {', '.join(fields)} WHERE id = ?", values
        )
        await db.commit()
    # 可见性 / 状态都可能刚被改：必须立刻作废缓存，否则最长 5 秒内
    # 「关掉隔离」不生效，看起来像配置没保存。
    clear_visibility_cache(clean_id)
    return await get_tenant(clean_id)


async def delete_dependencies(tenant_id: str) -> Dict[str, int]:
    """删除租户前必须处理的依赖行数。为零才允许直接删。

    这些表都没有外键（升级路径要保持向后兼容），删租户不会自动清理；不先看
    数量就删，会留下指向不存在租户的组、私有角色、租户配置与节点授权。
    """
    clean_id = str(tenant_id or "").strip().lower()
    out: Dict[str, int] = {}
    async with database.connect() as db:
        checks = (
            ("groups", "SELECT COUNT(*) FROM user_groups WHERE tenant_id = ?"),
            ("roles", "SELECT COUNT(*) FROM roles WHERE tenant_id = ?"),
            (
                "settings",
                "SELECT COUNT(*) FROM panel_scoped_settings"
                " WHERE scope_type = 'tenant' AND scope_id = ?",
            ),
            (
                "node_scope",
                "SELECT COUNT(*) FROM node_scope"
                " WHERE subject_type = 'tenant' AND subject = ?",
            ),
            (
                "usage_reports",
                "SELECT COUNT(*) FROM usage_reports WHERE tenant_id = ?",
            ),
        )
        for key, sql in checks:
            cursor = await db.execute(sql, (clean_id,))
            row = await cursor.fetchone()
            out[key] = int(row[0] or 0) if row else 0
    return out


async def delete_tenant(tenant_id: str, *, force: bool = False) -> bool:
    """删除租户。默认租户、仍有成员的租户一律拒绝。

    ``force=True`` 时连同租户私有角色、用户组（及其成员关系）、租户级配置、
    节点授权一起删除。仅超管可用，由路由层二次确认。默认（``force=False``）
    遇到这些依赖会拒绝，并在错误里列出数量 —— 静默级联删配置的风险高于收益。

    返回 ``True`` 表示真的删掉了；``False`` 表示本来就不存在。
    """
    clean_id = str(tenant_id or "").strip().lower()
    if not clean_id:
        return False
    if clean_id == DEFAULT_TENANT_ID:
        raise ValueError("默认租户不能删除")
    members = await count_members(clean_id)
    if members:
        raise ValueError(f"该租户下还有 {members} 个账号，请先把他们迁到其它租户")

    deps = await delete_dependencies(clean_id)
    leftover = {key: value for key, value in deps.items() if value}
    if leftover and not force:
        detail = "、".join(f"{key} {value} 行" for key, value in leftover.items())
        raise ValueError(f"租户下仍有配置：{detail}；确认后使用 force 一并删除")

    async with database.connect() as db:
        if leftover:
            await db.execute(
                "DELETE FROM user_group_members WHERE group_id IN"
                " (SELECT id FROM user_groups WHERE tenant_id = ?)",
                (clean_id,),
            )
            await db.execute("DELETE FROM user_groups WHERE tenant_id = ?", (clean_id,))
            await db.execute("DELETE FROM roles WHERE tenant_id = ?", (clean_id,))
            await db.execute(
                "DELETE FROM panel_scoped_settings"
                " WHERE scope_type = 'tenant' AND scope_id = ?",
                (clean_id,),
            )
            await db.execute(
                "DELETE FROM node_scope WHERE subject_type = 'tenant' AND subject = ?",
                (clean_id,),
            )
            await db.execute(
                "DELETE FROM usage_reports WHERE tenant_id = ?", (clean_id,)
            )
        cursor = await db.execute("DELETE FROM panel_tenants WHERE id = ?", (clean_id,))
        await db.commit()
        deleted = int(cursor.rowcount or 0) > 0
    if deleted:
        clear_visibility_cache(clean_id)
        # 归属缓存按「用户」与「租户」分档：租户没了，原成员看到的资源分档、
        # 额度读数都该失效。ownership 顶层 import 了本模块，只能延迟导入。
        from . import ownership  # noqa: PLC0415 - 避开循环依赖

        await ownership.invalidate_caches()
    return deleted
