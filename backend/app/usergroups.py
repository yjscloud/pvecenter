"""用户组：租户内部的第二层授权主体。

为什么在租户之下还要一层组
--------------------------
只有租户的话，「同一个客户下面，运维组能管全部机器、开发组只能管自己的那几台」
这种需求只能靠给每个人单独配一遍权限与额度。组把「一群人」变成可复用的主体：
额度、节点可见性、资源归属都可以挂到组上，人员变动时只改成员表。

三条硬约定
----------
1. **组必须属于某个租户**，且成员也必须是该租户的人 —— 跨租户加组一律拒绝
   （见 :func:`add_member`）。否则「A 租户的组里混进 B 租户的人」会让可见性
   判定彻底失效；
2. 组 id **全局唯一**（``g-xxxxxx``），不是租户内唯一。``node_scope.subject``
   只存一个字符串，不带租户前缀，两个租户各有一个 ``ops`` 组就会在同一张授权表
   里撞车；
3. **允许一人多组**。多组时的解析规则统一为「取最宽松」：可见性 OR、额度取
   最大值。规则写在这里，判定侧（security / quota）只能引用，不能各写一份。

组不嵌套：``user_group_members`` 只存 username，不存 group_id 的父指针。
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Any, Dict, List, Optional

from . import database, tenants, store

logger = logging.getLogger(__name__)

#: 组 id 前缀。带前缀是为了在日志与授权表里一眼看出「这是组不是人」。
GROUP_ID_PREFIX = "g-"

#: 组名长度上限，与各表 ``name VARCHAR(128)`` 对齐。
MAX_NAME_LENGTH = 128

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_groups (
    -- 全局唯一的组 id（见模块说明第 2 条）
    id          VARCHAR(32)  NOT NULL,
    -- 所属租户，必须存在
    tenant_id   VARCHAR(32)  NOT NULL,
    name        VARCHAR(128) NOT NULL,
    description VARCHAR(255) DEFAULT '',
    created     BIGINT       NOT NULL,
    created_by  VARCHAR(64)  DEFAULT '',
    PRIMARY KEY (id),
    -- 组名在租户内唯一：同一个租户里出现两个「运维组」只会让人选错
    UNIQUE KEY uk_group_tenant_name (tenant_id, name),
    KEY idx_group_tenant (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS user_group_members (
    group_id  VARCHAR(32) NOT NULL,
    username  VARCHAR(64) NOT NULL,
    -- 冗余的租户标识：支撑「按租户列成员」以及跨租户加组的强校验
    tenant_id VARCHAR(32) NOT NULL,
    added     BIGINT      NOT NULL,
    added_by  VARCHAR(64) DEFAULT '',
    PRIMARY KEY (group_id, username),
    -- 「我属于哪些组」是每个鉴权请求都要走的热路径
    KEY idx_member_user (username),
    KEY idx_member_tenant (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.commit()


def new_group_id() -> str:
    """生成组 id（``g-`` + 12 位十六进制）。"""
    return f"{GROUP_ID_PREFIX}{secrets.token_hex(6)}"


def clean_name(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("组名不能为空")
    if len(text) > MAX_NAME_LENGTH:
        raise ValueError(f"组名最长 {MAX_NAME_LENGTH} 个字符")
    return text


def _row_to_group(row: database.Row) -> Dict[str, Any]:
    item = {
        "id": str(row["id"]),
        "tenant_id": str(row["tenant_id"] or ""),
        "name": row["name"] or "",
        "description": row["description"] or "",
        "created": int(row["created"] or 0),
        "created_by": row["created_by"] or "",
    }
    # list_groups 的 JOIN 会多带一列；单条查询没有它
    try:
        item["member_count"] = int(row["member_count"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        item["member_count"] = 0
    return item


# --------------------------------------------------------------------- 读取
async def list_groups(tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出组（可按租户过滤），带成员数。"""
    query = (
        "SELECT g.*, COUNT(m.username) AS member_count"
        " FROM user_groups g"
        " LEFT JOIN user_group_members m ON m.group_id = g.id"
    )
    params: tuple = ()
    if tenant_id:
        query += " WHERE g.tenant_id = ?"
        params = (str(tenant_id),)
    query += " GROUP BY g.id, g.tenant_id, g.name, g.description, g.created, g.created_by"
    query += " ORDER BY g.tenant_id, g.name"
    async with database.connect() as db:
        cursor = await db.execute(query, params)
        return [_row_to_group(row) for row in await cursor.fetchall()]


async def get_group(group_id: str) -> Optional[Dict[str, Any]]:
    text = str(group_id or "").strip()
    if not text:
        return None
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT g.*, (SELECT COUNT(*) FROM user_group_members m"
            " WHERE m.group_id = g.id) AS member_count"
            " FROM user_groups g WHERE g.id = ?",
            (text,),
        )
        row = await cursor.fetchone()
        return _row_to_group(row) if row else None


async def list_members(group_id: str) -> List[Dict[str, Any]]:
    """组内成员（按加入时间排序）。"""
    text = str(group_id or "").strip()
    if not text:
        return []
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT username, tenant_id, added, added_by FROM user_group_members"
            " WHERE group_id = ? ORDER BY added, username",
            (text,),
        )
        return [
            {
                "username": str(row["username"]),
                "tenant_id": str(row["tenant_id"] or ""),
                "added": int(row["added"] or 0),
                "added_by": row["added_by"] or "",
            }
            for row in await cursor.fetchall()
        ]


async def groups_of_user(username: str) -> List[Dict[str, Any]]:
    """某个用户所在的全部组。"""
    text = str(username or "").strip()
    if not text:
        return []
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT g.*, (SELECT COUNT(*) FROM user_group_members m2"
            " WHERE m2.group_id = g.id) AS member_count"
            " FROM user_groups g"
            " JOIN user_group_members m ON m.group_id = g.id"
            " WHERE m.username = ? ORDER BY g.tenant_id, g.name",
            (text,),
        )
        return [_row_to_group(row) for row in await cursor.fetchall()]


async def group_ids_of_user(username: str) -> List[str]:
    """只要 id 的版本：鉴权热路径用，少解析几个字段。"""
    text = str(username or "").strip()
    if not text:
        return []
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT group_id FROM user_group_members WHERE username = ?", (text,)
        )
        return [str(row["group_id"]) for row in await cursor.fetchall()]


async def all_memberships() -> Dict[str, List[str]]:
    """一次读完「用户 → 所在组 id」的全量映射。

    给额度总览与告警巡检用：那两处本来就要遍历所有用户，再逐人查一次成员表
    就是 N 次往返。组内成员通常远少于用户数，一次全量读更划算。
    """
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT username, group_id FROM user_group_members"
            " ORDER BY username, group_id"
        )
        rows = await cursor.fetchall()
    out: Dict[str, List[str]] = {}
    for row in rows:
        out.setdefault(str(row["username"]), []).append(str(row["group_id"]))
    return out


async def members_of_tenant(tenant_id: str) -> List[Dict[str, Any]]:
    """租户下所有组成员关系（管理界面「谁在哪些组」用）。"""
    text = str(tenant_id or "").strip()
    if not text:
        return []
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT group_id, username, added, added_by FROM user_group_members"
            " WHERE tenant_id = ? ORDER BY group_id, username",
            (text,),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def count_groups(tenant_id: str) -> int:
    text = str(tenant_id or "").strip()
    if not text:
        return 0
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM user_groups WHERE tenant_id = ?", (text,)
        )
        (count,) = await cursor.fetchone()
        return int(count)


# --------------------------------------------------------------------- 写入
async def create_group(
    tenant_id: str,
    name: str,
    description: str = "",
    created_by: str = "",
    group_id: str = "",
) -> Dict[str, Any]:
    """新建组。租户必须存在，组名在租户内唯一（重复抛 ``ValueError``）。"""
    clean_tenant = str(tenant_id or "").strip().lower()
    if not clean_tenant:
        raise ValueError("组必须属于某个租户")
    # 停用租户不能新建组：否则停用只挡住登录，后台还能继续扩容。
    await tenants.ensure_active(clean_tenant)
    clean = clean_name(name)
    gid = str(group_id or "").strip() or new_group_id()
    now = int(time.time())
    async with database.connect() as db:
        # 先查重：租户内同名会撞 UNIQUE KEY，但那样报出来的是数据库错误码，
        # 路由层没法给出一句人话
        cursor = await db.execute(
            "SELECT id FROM user_groups WHERE tenant_id = ? AND name = ?",
            (clean_tenant, clean),
        )
        if await cursor.fetchone():
            raise ValueError(f"租户内已存在名为「{clean}」的组")
        await db.execute(
            "INSERT INTO user_groups (id, tenant_id, name, description, created,"
            " created_by) VALUES (?, ?, ?, ?, ?, ?)",
            (gid, clean_tenant, clean, str(description or "").strip(), now,
             str(created_by or "")),
        )
        await db.commit()
    created = await get_group(gid)
    return created or {}


async def update_group(
    group_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """改组名 / 备注。租户不允许改：那等于把组连同成员一起搬到别的租户，
    而成员的 ``tenant_id`` 又必须与组一致 —— 这种搬迁必须重建组。"""
    text = str(group_id or "").strip()
    if not text:
        return None
    current = await get_group(text)
    if current is None:
        return None

    fields: List[str] = []
    values: List[Any] = []
    if name is not None:
        clean = clean_name(name)
        if clean != current["name"]:
            async with database.connect() as db:
                cursor = await db.execute(
                    "SELECT id FROM user_groups WHERE tenant_id = ? AND name = ? AND id <> ?",
                    (current["tenant_id"], clean, text),
                )
                if await cursor.fetchone():
                    raise ValueError(f"租户内已存在名为「{clean}」的组")
        fields.append("name = ?")
        values.append(clean)
    if description is not None:
        fields.append("description = ?")
        values.append(str(description).strip())

    if not fields:
        return current

    values.append(text)
    async with database.connect() as db:
        await db.execute(
            f"UPDATE user_groups SET {', '.join(fields)} WHERE id = ?", values
        )
        await db.commit()
    return await get_group(text)


async def delete_group(group_id: str) -> bool:
    """删除组，连带清掉成员关系。

    成员关系是「组 → 人」的授权记录，组没了它就没有意义；与删账号时保留审计
    事实不同，这里不需要留痕（审计日志本身会记下删除动作）。
    """
    text = str(group_id or "").strip()
    if not text:
        return False
    async with database.connect() as db:
        await db.execute("DELETE FROM user_group_members WHERE group_id = ?", (text,))
        cursor = await db.execute("DELETE FROM user_groups WHERE id = ?", (text,))
        await db.commit()
        return int(cursor.rowcount or 0) > 0


async def add_member(
    group_id: str, username: str, added_by: str = ""
) -> Dict[str, Any]:
    """把用户加进组。跨租户、用户不存在、组不存在一律 ``ValueError``。

    三项校验都必须在这里做：路由层可以绕过（脚本、迁移、以后的批量接口），
    而 ``tenant_id`` 不一致会让可见性判定把「别人家的人」当成本租户成员。
    """
    gid = str(group_id or "").strip()
    user_text = str(username or "").strip()
    if not gid or not user_text:
        raise ValueError("组与用户名都不能为空")

    group = await get_group(gid)
    if group is None:
        raise ValueError(f"组 {gid} 不存在")
    user = await store.get_user(user_text)
    if user is None:
        raise ValueError(f"用户 {user_text} 不存在")

    user_tenant = str(user.get("tenant_id") or tenants.DEFAULT_TENANT_ID)
    if user_tenant != group["tenant_id"]:
        raise ValueError(
            f"用户 {user_text} 属于租户 {user_tenant}，不能加入租户"
            f" {group['tenant_id']} 的组"
        )

    now = int(time.time())
    async with database.connect() as db:
        # 重复加入是幂等的：改成 INSERT IGNORE，不报错也不刷新加入时间
        await db.execute(
            "INSERT IGNORE INTO user_group_members (group_id, username, tenant_id,"
            " added, added_by) VALUES (?, ?, ?, ?, ?)",
            (gid, user_text, user_tenant, now, str(added_by or "")),
        )
        await db.commit()
    return {"group_id": gid, "username": user_text, "tenant_id": user_tenant}


async def remove_member(group_id: str, username: str) -> bool:
    """把用户移出组。返回是否真的删掉了一行。"""
    gid = str(group_id or "").strip()
    user_text = str(username or "").strip()
    if not gid or not user_text:
        return False
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM user_group_members WHERE group_id = ? AND username = ?",
            (gid, user_text),
        )
        await db.commit()
        return int(cursor.rowcount or 0) > 0


async def remove_user_from_all_groups(username: str) -> int:
    """清掉某个用户的全部组成员关系（删号 / 换租户时调用）。"""
    text = str(username or "").strip()
    if not text:
        return 0
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM user_group_members WHERE username = ?", (text,)
        )
        await db.commit()
        return int(cursor.rowcount or 0)


async def detach_tenant(tenant_id: str) -> int:
    """清掉某个租户下的全部组与成员（删租户前调用，返回删除的组数）。

    删租户本身要求「没有成员」，但组可以先于成员存在；残留的组会让新租户
    复用同名 id 时撞车（组 id 全局唯一）。
    """
    text = str(tenant_id or "").strip()
    if not text:
        return 0
    async with database.connect() as db:
        await db.execute(
            "DELETE m FROM user_group_members m JOIN user_groups g ON g.id = m.group_id"
            " WHERE g.tenant_id = ?",
            (text,),
        )
        cursor = await db.execute("DELETE FROM user_groups WHERE tenant_id = ?", (text,))
        await db.commit()
        return int(cursor.rowcount or 0)
