"""用户组：租户内的「一组人」，用于把归属 / 授权一次发给多个人。

组本身不是登录身份，也不参与 RBAC 的判定链 —— 它只回答「这批人一起被授权」。
数据层与成员一致性校验已经在 :mod:`app.usergroups` 里做完了，这里只负责
HTTP 语义：可见范围、错误码与审计。

权限边界与租户一致：

* 读写都要求 ``tenant.member.manage``（管理员天然通过）；
* 租户管理员只能碰自己租户的组，跨租户按 **404** 处理；
* 组不能跨租户移动（见 :func:`app.usergroups.update_group` 的说明），
  因此更新接口没有 ``tenant_id`` 字段。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import quota, security, usergroups
from ..schemas import GroupMemberIn, QuotaIn, UserGroupIn, UserGroupUpdateIn

router = APIRouter(prefix="/api", tags=["user-groups"])


def _visible_tenant(user: Dict[str, Any]) -> Optional[str]:
    """当前用户能看到的租户范围；``None`` = 全部（仅超管）。"""
    if security.is_admin(user):
        return None
    return security.tenant_of(user)


def _ensure_visible(user: Dict[str, Any], tenant_id: str) -> None:
    visible = _visible_tenant(user)
    if visible is not None and visible != str(tenant_id or "").strip().lower():
        # 404 而不是 403：不暴露「这个组存在」。
        raise HTTPException(status_code=404, detail="用户组不存在")


async def _load_visible_group(user: Dict[str, Any], group_id: str) -> Dict[str, Any]:
    group = await usergroups.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="用户组不存在")
    _ensure_visible(user, str(group.get("tenant_id") or ""))
    return group


@router.get("/user-groups")
async def list_user_groups(
    tenant_id: Optional[str] = Query(None, description="按租户过滤（仅超管有效）"),
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> List[Dict[str, Any]]:
    """列出组。租户管理员无论传什么都只看得到自己租户。"""
    visible = _visible_tenant(user)
    if visible is not None:
        if tenant_id and str(tenant_id).strip().lower() != visible:
            raise HTTPException(status_code=404, detail="租户不存在")
        tenant_id = visible
    return await usergroups.list_groups(tenant_id)


@router.get("/user-groups/{group_id}")
async def get_user_group(
    group_id: str,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    return await _load_visible_group(user, group_id)


@router.post("/user-groups")
async def create_user_group(
    payload: UserGroupIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    visible = _visible_tenant(user)
    tenant_id = str(payload.tenant_id or "").strip().lower()
    if visible is not None:
        # 租户管理员建组只能建到自己租户里；跨租户请求直接 404。
        if tenant_id and tenant_id != visible:
            raise HTTPException(status_code=404, detail="租户不存在")
        tenant_id = visible
    try:
        created = await usergroups.create_group(
            tenant_id,
            payload.name,
            description=payload.description,
            created_by=str(user.get("username") or ""),
        )
    except ValueError as exc:
        status = 409 if "已存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "user_group.create",
        target=f"group/{created.get('id', '')}",
        detail={"tenant_id": created.get("tenant_id"), "name": created.get("name")},
    )
    return created


@router.put("/user-groups/{group_id}")
async def update_user_group(
    group_id: str,
    payload: UserGroupUpdateIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    group = await _load_visible_group(user, group_id)
    try:
        updated = await usergroups.update_group(
            str(group.get("id") or group_id),
            name=payload.name,
            description=payload.description,
        )
    except ValueError as exc:
        status = 409 if "已存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="用户组不存在")
    await security.audit(
        request,
        user,
        "user_group.update",
        target=f"group/{group.get('id') or group_id}",
        detail={
            key: value
            for key, value in {
                "name": payload.name,
                "description": payload.description,
            }.items()
            if value is not None
        },
    )
    return updated


@router.delete("/user-groups/{group_id}")
async def delete_user_group(
    group_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    group = await _load_visible_group(user, group_id)
    deleted = await usergroups.delete_group(str(group.get("id") or group_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="用户组不存在")
    await security.audit(
        request,
        user,
        "user_group.delete",
        target=f"group/{group.get('id') or group_id}",
        detail={"name": group.get("name"), "tenant_id": group.get("tenant_id")},
    )
    return {"deleted": group_id}


@router.get("/user-groups/{group_id}/members")
async def list_group_members(
    group_id: str,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> List[Dict[str, Any]]:
    await _load_visible_group(user, group_id)
    return await usergroups.list_members(group_id)


@router.post("/user-groups/{group_id}/members")
async def add_group_member(
    group_id: str,
    payload: GroupMemberIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    await _load_visible_group(user, group_id)
    try:
        added = await usergroups.add_member(
            group_id,
            payload.username,
            added_by=str(user.get("username") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "user_group.member_add",
        target=f"group/{group_id}",
        detail={"username": payload.username},
    )
    return added


@router.delete("/user-groups/{group_id}/members/{username}")
async def remove_group_member(
    group_id: str,
    username: str,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.member.manage")
    ),
) -> Dict[str, Any]:
    await _load_visible_group(user, group_id)
    removed = await usergroups.remove_member(group_id, username)
    if not removed:
        raise HTTPException(status_code=404, detail="该用户不在组内")
    await security.audit(
        request,
        user,
        "user_group.member_remove",
        target=f"group/{group_id}",
        detail={"username": username},
    )
    return {"removed": username}


# ------------------------------------------------------------------ 组额度
#: 组额度属于「额度管理」而不是「组成员管理」：能改租户额度的人也能改组额度，
#: 但只发过成员管理权限的人不该顺手放宽一批人的资源上限。
_QUOTA_PERM = security.require_permission("tenant.quota.manage")


async def _group_quota_report(group: Dict[str, Any]) -> Dict[str, Any]:
    group_id = str(group.get("id") or "")
    row = await quota.get_scope_limits(quota.SCOPE_GROUP, group_id)
    return {
        "group_id": group_id,
        "tenant_id": str(group.get("tenant_id") or ""),
        "quota": row["quota"],
        "configured": row["configured"],
        "updated": row["updated"],
        "updated_by": row["updated_by"],
        # 组额度是「成员没配个人额度时的继承层」，不是上限；界面文案要一致。
        "fallback": True,
    }


@router.get("/user-groups/{group_id}/quota")
async def get_group_quota(
    group_id: str,
    user: Dict[str, Any] = Depends(_QUOTA_PERM),
) -> Dict[str, Any]:
    """组额度（成员未配个人额度时继承）。

    读取与 :func:`app.quota.group_limits_of_user` 同源；这里只是把它显式读出来，
    让界面上能回答「这批人为什么被额度卡住」。
    """
    group = await _load_visible_group(user, group_id)
    return await _group_quota_report(group)


@router.put("/user-groups/{group_id}/quota")
async def put_group_quota(
    group_id: str,
    payload: QuotaIn,
    request: Request,
    user: Dict[str, Any] = Depends(_QUOTA_PERM),
) -> Dict[str, Any]:
    """设置 / 清除组额度。``quota=None`` = 清除、回到继承（不是「显式不限」）。"""
    group = await _load_visible_group(user, group_id)
    # Pydantic 模型不是 dict：直接交给 normalise_limits 会被当成坏值收成空额度，
    # 表现为「保存成功但读回来全是不限」（与租户额度同一处坑）。
    limits = payload.quota.model_dump() if payload.quota is not None else None
    try:
        await quota.set_scope_limits(
            quota.SCOPE_GROUP,
            group_id,
            limits,
            actor=str(user.get("username") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "group.quota",
        target=f"group/{group_id}",
        detail={
            "tenant_id": str(group.get("tenant_id") or ""),
            "cleared": payload.quota is None,
        },
    )
    return await _group_quota_report(group)
