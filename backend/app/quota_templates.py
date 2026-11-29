"""额度模板（P2-3）。

把一份常用额度存成命名模板，之后批量下发时直接选它，不用每次重填八项数字。
三条约定：

* **模板只是输入副本**。下发时写的是用户额度（``scope_quota``），模板后来被
  改名 / 删除都不影响已下发的值 —— 「删除模板」不能变成一次隐式的额度回滚。
* **按租户隔离**。``tenant_id=''`` 是全局模板（只有超管能建），租户成员只看得到
  「全局 + 本租户」；租户管理员不能改 / 删全局模板，也不能建到别的租户里。
* **不参与继承链**。模板不是一层额度，它不产生任何限制，只是一次填表的快捷方式；
  真正生效的仍是用户 → 组 → 租户 → 角色那条链（见 :mod:`app.quota`）。
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any, Dict, List, Optional

from . import database, quota

#: 模板 id 前缀：与用户组 ``g-`` 同理，日志里一眼看出「这是模板不是人」。
TEMPLATE_ID_PREFIX = "qt-"

#: 与各表列宽对齐
MAX_NAME_LENGTH = 128
MAX_DESC_LENGTH = 255

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_templates (
    id          VARCHAR(32)  NOT NULL,
    name        VARCHAR(128) NOT NULL,
    -- 空串 = 全局模板（仅超管可建）；租户模板必须指向真实租户
    tenant_id   VARCHAR(32)  NOT NULL DEFAULT '',
    quota       TEXT         NOT NULL,
    description VARCHAR(255) NOT NULL DEFAULT '',
    created     BIGINT       NOT NULL DEFAULT 0,
    created_by  VARCHAR(64)  NOT NULL DEFAULT '',
    updated     BIGINT       NOT NULL DEFAULT 0,
    updated_by  VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    -- 模板名在「同一租户（含全局）」内唯一：下拉里出现两个同名项只会让人选错
    UNIQUE KEY uk_quota_tpl_tenant_name (tenant_id, name),
    KEY idx_quota_tpl_tenant (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.commit()


def new_template_id() -> str:
    """生成模板 id（``qt-`` + 12 位十六进制）。"""
    return f"{TEMPLATE_ID_PREFIX}{secrets.token_hex(6)}"


def clean_name(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("模板名不能为空")
    if len(text) > MAX_NAME_LENGTH:
        raise ValueError(f"模板名最长 {MAX_NAME_LENGTH} 个字符")
    return text


def _row_to_template(row: Any) -> Dict[str, Any]:
    try:
        limits = json.loads(row["quota"] or "{}")
    except (TypeError, ValueError):
        # 库里的坏数据不该让整张模板列表打不开：当成「没有额度」展示，
        # 真的应用时再由路由层拒绝。
        limits = {}
    return {
        "id": str(row["id"]),
        "name": row["name"] or "",
        "tenant_id": str(row["tenant_id"] or ""),
        "description": row["description"] or "",
        "quota": quota.normalise_limits(limits),
        "created": int(row["created"] or 0),
        "created_by": row["created_by"] or "",
        "updated": int(row["updated"] or 0),
        "updated_by": row["updated_by"] or "",
    }


# --------------------------------------------------------------------- 读取
async def list_templates(
    tenant_id: Optional[str] = None,
    *,
    include_global: bool = True,
) -> List[Dict[str, Any]]:
    """列出模板。

    ``tenant_id=None`` = 全部（超管）；否则返回该租户的模板，并按
    ``include_global`` 是否连同全局模板一起返回。
    """
    sql = "SELECT * FROM quota_templates"
    params: List[Any] = []
    if tenant_id is not None:
        clean = str(tenant_id or "").strip().lower()
        if include_global:
            sql += " WHERE tenant_id = ? OR tenant_id = ''"
            params.append(clean)
        else:
            sql += " WHERE tenant_id = ?"
            params.append(clean)
    sql += " ORDER BY tenant_id, name"
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [_row_to_template(row) for row in rows]


async def get(template_id: str) -> Optional[Dict[str, Any]]:
    text = str(template_id or "").strip()
    if not text:
        return None
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT * FROM quota_templates WHERE id = ?", (text,)
        )
        row = await cursor.fetchone()
    return _row_to_template(row) if row else None


async def _ensure_name_free(
    tenant_id: str, name: str, *, exclude_id: str = ""
) -> None:
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT id FROM quota_templates WHERE tenant_id = ? AND name = ?",
            (tenant_id, name),
        )
        row = await cursor.fetchone()
    if row and str(row["id"]) != str(exclude_id or ""):
        scope = "全局" if not tenant_id else "该租户"
        raise ValueError(f"{scope}已存在名为「{name}」的模板")


# --------------------------------------------------------------------- 写入
async def create_template(
    name: str,
    limits: Dict[str, Any],
    *,
    tenant_id: str = "",
    description: str = "",
    created_by: str = "",
) -> Dict[str, Any]:
    """新建模板。模板名在同一作用域内唯一（重复抛 ``ValueError``）。"""
    clean_tenant = str(tenant_id or "").strip().lower()
    clean = clean_name(name)
    await _ensure_name_free(clean_tenant, clean)
    template_id = new_template_id()
    now = int(time.time())
    payload = json.dumps(quota.normalise_limits(limits), ensure_ascii=False)
    async with database.connect() as db:
        await db.execute(
            "INSERT INTO quota_templates"
            " (id, name, tenant_id, quota, description, created, created_by,"
            "  updated, updated_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                template_id,
                clean,
                clean_tenant,
                payload,
                str(description or "").strip()[:MAX_DESC_LENGTH],
                now,
                str(created_by or ""),
                now,
                str(created_by or ""),
            ),
        )
        await db.commit()
    created = await get(template_id)
    return created or {}


async def update_template(
    template_id: str,
    *,
    name: str,
    limits: Dict[str, Any],
    description: str = "",
    updated_by: str = "",
) -> Optional[Dict[str, Any]]:
    """改名 / 换额度。**不能换租户**：模板的可见范围跟着租户走，换租户等于
    把它从一批人的下拉里抽走再塞给另一批人，应该新建一个。"""
    text = str(template_id or "").strip()
    if not text:
        return None
    current = await get(text)
    if current is None:
        return None
    clean = clean_name(name)
    await _ensure_name_free(current["tenant_id"], clean, exclude_id=text)
    payload = json.dumps(quota.normalise_limits(limits), ensure_ascii=False)
    async with database.connect() as db:
        await db.execute(
            "UPDATE quota_templates SET name = ?, quota = ?, description = ?,"
            " updated = ?, updated_by = ? WHERE id = ?",
            (
                clean,
                payload,
                str(description or "").strip()[:MAX_DESC_LENGTH],
                int(time.time()),
                str(updated_by or ""),
                text,
            ),
        )
        await db.commit()
    return await get(text)


async def delete_template(template_id: str) -> bool:
    """删除模板。已下发的用户额度不受影响（模板从不被继承链读取）。"""
    text = str(template_id or "").strip()
    if not text:
        return False
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM quota_templates WHERE id = ?", (text,)
        )
        await db.commit()
        return int(cursor.rowcount or 0) > 0
