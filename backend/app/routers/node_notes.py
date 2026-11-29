"""节点备注：面板侧为 PVE 节点保存的自定义说明。

PVE 本身没有「备注/别名」这类自由文本字段，所以由面板自己存一份
（配置 KV），用于让运维在节点卡片上标记用途、机房、负责人等信息。

键的格式是 ``<连接id>|<节点名>``（见前端 ``nodeNoteKey``）：节点名在每套 PVE
上都是本地的，两台主机默认安装名都可能叫 ``pve1``，只按节点名存一份会让编辑
一边覆盖另一边。旧版本写入的「只有节点名」的键原样保留，读取时回落兼容，
用户再次编辑该节点时由前端迁移到新键。

存储位置（多租户改造后）
------------------------
* **全局**备注仍然存在 ``settings.node_notes``，值结构完全不变；
* 某个租户要写自己的一套时，写到 ``panel_scoped_settings`` 的
  ``(tenant, <租户id>, node_notes)`` 行；
* 读取顺序：租户覆盖 → 全局（见 :func:`app.scopedsettings.effective_setting`）。

写入默认仍然是**全局**，这是刻意的：P0 阶段还没有「租户管理员」这个角色，
如果直接把写入改成「写本租户」，超管在默认租户里维护的备注会对其它租户立刻
不可见，而没人有能力去维护自己那份 —— 结果是所有租户都看不到备注。
等租户管理员（P0-12）落地后，前端再用 ``?scope=tenant`` 显式写本租户。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import scopedsettings, security, store

router = APIRouter(prefix="/api", tags=["node-notes"])
NOTES_KEY = "node_notes"

SCOPE_GLOBAL = "global"
SCOPE_TENANT = "tenant"


def _parse(raw: Optional[str]) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


async def _load(tenant_id: Optional[str] = None) -> Dict[str, str]:
    """读备注：本租户覆盖优先，没有则回落全局。值结构两者完全一致。"""
    return _parse(await scopedsettings.effective_setting(NOTES_KEY, tenant_id))


async def _load_global() -> Dict[str, str]:
    """只读全局那一份（存量迁移用，不能被租户覆盖影响）。"""
    return _parse(await store.get_setting(NOTES_KEY))


async def migrate_legacy_keys() -> int:
    """把「只有节点名」的旧键固定到升级时的当前连接。

    旧版本不分连接，两台 PVE 都叫 ``pve1`` 时编辑一边就覆盖另一边。升级后键
    形如 ``<连接id>|<节点>``；这里把存量备注搬到当时「当前连接」名下并删掉旧键
    —— 旧数据本来就没有连接信息，不选一个就会继续对所有同名节点生效。
    还没配置任何连接（``active`` 为空）时不动，等首次连接建好后的下次启动再迁。

    只处理**全局**那份：旧键都是多租户改造之前写的，不可能存在于租户覆盖行里。
    """
    notes = await _load_global()
    legacy = {k: v for k, v in notes.items() if "|" not in k}
    active = str(store.get_active_connection_id() or "")
    if not legacy or not active:
        return 0
    for node, text in legacy.items():
        notes.setdefault(f"{active}|{node}", text)
        notes.pop(node, None)
    await store.set_setting(NOTES_KEY, json.dumps(notes, ensure_ascii=False))
    return len(legacy)


@router.get("/node-notes")
async def get_node_notes(
    user: Dict[str, Any] = Depends(security.require_permission("node.view")),
) -> Dict[str, Any]:
    tenant_id = str(user.get("tenant_id") or "") or None
    notes = await _load(tenant_id)
    # 附带来源信息：前端将来要显示「本租户已自定义」时不必再猜。老前端忽略即可。
    source = SCOPE_GLOBAL
    if tenant_id:
        try:
            if await scopedsettings.get_scoped(
                scopedsettings.SCOPE_TENANT, tenant_id, NOTES_KEY
            ) is not None:
                source = SCOPE_TENANT
        except ValueError:
            source = SCOPE_GLOBAL
    return {"notes": notes, "source": source, "tenant_id": tenant_id}


@router.put("/node-notes")
async def save_node_notes(
    payload: Dict[str, str],
    request: Request,
    scope: str = Query(
        default=SCOPE_GLOBAL,
        pattern=r"^(global|tenant)$",
        description="写入目标：global = 全平台默认（默认值，保持改造前的行为）；"
        "tenant = 当前用户所属租户的覆盖",
    ),
    # 权限按 scope 分流：全局备注是平台配置（settings.manage），租户备注是
    # 租户自己的配置（tenant.settings.manage）。租户管理员没有前者，否则
    # P0-6 的「租户级备注」对他们永远只能读不能写。
    user: Dict[str, Any] = Depends(security.get_current_user),
) -> Dict[str, Any]:
    allowed = (
        security.has_user_permission(user, "settings.manage")
        if scope == SCOPE_GLOBAL
        else security.has_user_permission(user, "settings.manage")
        or security.has_user_permission(user, "tenant.settings.manage")
    )
    if not allowed:
        raise HTTPException(status_code=403, detail="没有修改节点备注的权限")

    tenant_id = str(user.get("tenant_id") or "") or None
    if scope == SCOPE_TENANT:
        if not tenant_id:
            # 没有租户归属就没法确定往哪一行写；宁可报错也不静默写全局，
            # 否则「我以为只改了本租户」会变成一次全局改动。
            return {"notes": payload, "scope": SCOPE_GLOBAL, "tenant_id": None}
        await scopedsettings.set_scoped(
            scopedsettings.SCOPE_TENANT,
            tenant_id,
            NOTES_KEY,
            json.dumps(payload, ensure_ascii=False),
            updated_by=str(user.get("username") or ""),
        )
    else:
        await store.set_setting(NOTES_KEY, json.dumps(payload, ensure_ascii=False))

    await security.audit(
        request, user, "node_notes.save", target="node_notes",
        detail={
            "count": len(payload),
            "scope": scope if tenant_id or scope == SCOPE_GLOBAL else SCOPE_GLOBAL,
            "tenant_id": tenant_id if scope == SCOPE_TENANT else None,
        },
    )
    return {
        "notes": payload,
        "scope": scope if tenant_id or scope == SCOPE_GLOBAL else SCOPE_GLOBAL,
        "tenant_id": tenant_id if scope == SCOPE_TENANT else None,
    }
