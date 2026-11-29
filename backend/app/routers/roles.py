"""角色与权限目录。

角色 = 一组权限的命名预设，admin 可以自定义；创建用户时先选角色当模板，
再按需勾选调整该用户的具体权限。

约定：
* 内置角色 ``admin`` 不可修改、不可删除（避免把自己锁死）。
* 仍然有用户在使用的角色不可删除。
* 任何角色变更后调用 ``security.load_roles()`` 刷新进程内缓存。
"""
from __future__ import annotations

import secrets
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import i18n, quota, security, store, tenants
from ..schemas import QuotaIn, RoleIn

router = APIRouter(prefix="/api", tags=["roles"])

# 角色是「租户内的权限包」：租户管理员凭 tenant.settings.manage 管理本租户角色，
# 平台侧仍用 users.view / users.manage。两个入口共用同一套租户过滤（见 _ensure_role_scope）。
ROLE_VIEW = security.require_any_permission("users.view", "tenant.settings.manage")
ROLE_MANAGE = security.require_any_permission("users.manage", "tenant.settings.manage")


@router.get("/permissions/catalog")
async def permission_catalog(
    user: Dict[str, Any] = Depends(ROLE_VIEW),
) -> List[Dict[str, Any]]:
    """按域分组的权限清单，供勾选界面渲染（label / desc 按请求语言返回）。"""
    return i18n.localize_permission_catalog(security.PERMISSION_CATALOG)



def _role_tenant(role: Dict[str, Any]) -> str:
    return str(role.get("tenant_id") or "").strip().lower()


def _ensure_role_scope(user: Dict[str, Any], role: Dict[str, Any]) -> None:
    """租户管理员只能操作本租户的私有角色；全局角色仍归超管。

    **404 而不是 403**：与客户机 / 账号一致，不确认「这个角色存在」。
    """
    if security.is_admin(user):
        return
    own = security.tenant_of(user)
    # 默认租户里的自定义 users.manage 账号沿用改造前的平台视角（含全局角色）；
    # 只有真正落在某个租户里的账号才按租户收口。
    if own == tenants.DEFAULT_TENANT_ID:
        return
    if _role_tenant(role) != own:
        raise HTTPException(status_code=404, detail="角色不存在")


def _create_tenant_for(user: Dict[str, Any], payload: RoleIn) -> str:
    """创建时的归属租户；空串 = 全局角色。"""
    if security.is_admin(user):
        return str(payload.tenant_id or "").strip().lower()
    own = security.tenant_of(user)
    return "" if own == tenants.DEFAULT_TENANT_ID else own


@router.get("/roles")
async def list_roles(
    user: Dict[str, Any] = Depends(ROLE_VIEW),
) -> List[Dict[str, Any]]:
    # 超管看全量；其余账号只看「本租户私有角色 + 全局角色」。与 /users/roles
    # 共用同一套 store 过滤，避免两个接口对「私有角色」给出不同答案。
    own_tenant = security.tenant_of(user)
    scope_tenant = (
        None
        if security.is_admin(user) or own_tenant == tenants.DEFAULT_TENANT_ID
        else own_tenant
    )
    roles = await store.list_roles(tenant_id=scope_tenant)
    for item in roles:
        item["user_count"] = await store.count_users_with_role(str(item["id"]))
        # 内置角色名按请求语言返回；自定义角色名是用户输入的原文，
        # 译表里查不到就原样透传（见 i18n.tr）
        item["name"] = i18n.tr(item.get("name"))
        item["description"] = i18n.tr(item.get("description"))
    return roles


@router.post("/roles")
async def create_role(
    payload: RoleIn,
    request: Request,
    user: Dict[str, Any] = Depends(ROLE_MANAGE),
) -> Dict[str, Any]:
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写角色名称")

    role_id = (payload.id or "").strip() or f"role_{secrets.token_hex(4)}"
    if await store.get_role(role_id):
        raise HTTPException(status_code=409, detail="角色标识已存在")

    # 权限键必须落在目录里：拼错一个以前是静默失效（勾了不生效、谁都不报错），
    # 而 "*" 等于凭空造出第二个超管（见 security.validate_permissions）。
    # 同时按新角色的 id 校验「适用角色」：vm.assign 这类只对管理员 / 区域管理员
    # 成立的能力，自定义角色拿到也不会生效，不如当场拒绝（界面已置灰）。
    permissions = security.validate_permissions(payload.permissions, role_id=role_id)
    # 建角色 = 造一个可被授予的权限包。被委派的用户管理员不能借此造出
    # 超出自己权限的角色，也不能靠它把能力搬到自己身上（自我提权另有专门拦截）。
    security.ensure_can_grant_permissions(user, permissions)

    tenant_id = _create_tenant_for(user, payload)
    if tenant_id:
        try:
            await tenants.ensure_active(tenant_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    saved = await store.save_role(
        role_id,
        name,
        payload.description or "",
        permissions,
        builtin=False,
        tenant_id=tenant_id or None,
        tenant_provided=True,
    )
    await security.load_roles()
    await security.audit(
        request, user, "role.create", target=f"role/{role_id}",
        detail={"permissions": permissions},
    )
    saved["user_count"] = 0
    return saved


@router.put("/roles/{role_id}")
async def update_role(
    role_id: str,
    payload: RoleIn,
    request: Request,
    user: Dict[str, Any] = Depends(ROLE_MANAGE),
) -> Dict[str, Any]:
    existing = await store.get_role(role_id)
    if not existing:
        raise HTTPException(status_code=404, detail="角色不存在")
    if role_id == "admin":
        raise HTTPException(
            status_code=400, detail="内置的「超级管理员」角色不可修改"
        )
    _ensure_role_scope(user, existing)
    # 改别人的角色 = 改所有持有者能做什么：自己都没有的权限，不许从别人身上削掉，
    # 也不许在这个角色上加（后者由下面的 ensure_can_grant_permissions 兜住）
    await security.ensure_can_manage_role(user, role_id)

    # 同创建：权限键必须在目录里，且适用角色要对得上（见 create_role）
    permissions = security.validate_permissions(payload.permissions, role_id=role_id)
    security.ensure_can_grant_permissions(user, permissions)

    # 归属租户：非超管强制本租户；超管按 set_tenant 决定（不传则保持原样）。
    if not security.is_admin(user):
        own = security.tenant_of(user)
        if own == tenants.DEFAULT_TENANT_ID:
            role_tenant, role_tenant_provided = None, False
        else:
            role_tenant, role_tenant_provided = own, True
    elif payload.set_tenant:
        role_tenant = str(payload.tenant_id or "").strip().lower()
        role_tenant_provided = True
        if role_tenant:
            try:
                await tenants.ensure_active(role_tenant)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        role_tenant, role_tenant_provided = None, False

    saved = await store.save_role(
        role_id,
        (payload.name or "").strip() or str(existing["name"]),
        payload.description or str(existing.get("description") or ""),
        permissions,
        builtin=bool(existing.get("builtin")),
        tenant_id=role_tenant or None,
        tenant_provided=role_tenant_provided,
    )
    await security.load_roles()
    await security.audit(
        request, user, "role.update", target=f"role/{role_id}",
        detail={"permissions": permissions},
    )
    saved["user_count"] = await store.count_users_with_role(role_id)
    return saved


@router.delete("/roles/{role_id}")
async def delete_role(
    role_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(ROLE_MANAGE),
) -> Dict[str, Any]:
    existing = await store.get_role(role_id)
    if not existing:
        raise HTTPException(status_code=404, detail="角色不存在")
    if existing.get("builtin"):
        raise HTTPException(status_code=400, detail="内置角色不可删除")
    _ensure_role_scope(user, existing)
    # 删角色同样是一次授权面变更：含自己没有的权限的角色不许由被委派者删除
    await security.ensure_can_manage_role(user, role_id)

    in_use = await store.count_users_with_role(role_id)
    if in_use > 0:
        raise HTTPException(
            status_code=400, detail=f"仍有 {in_use} 个用户在使用该角色，请先改派"
        )

    await store.delete_role(role_id)
    await security.load_roles()
    await security.audit(request, user, "role.delete", target=f"role/{role_id}")
    return {"deleted": role_id}


# --------------------------------------------------------- 资源额度（角色默认）
async def _role_quota_report(role_id: str) -> Dict[str, Any]:
    row = await quota.get_role_limits(role_id)
    return {
        "role": role_id,
        "quota": row["quota"],
        "configured": row["configured"],
        # 有多少人的额度会从这份默认里来 —— 界面据此提醒「改这里会影响到谁」
        "user_count": await store.count_users_with_role(role_id),
        "bypass": role_id == "admin",
    }


@router.get("/roles/{role_id}/quota")
async def get_role_quota(
    role_id: str,
    user: Dict[str, Any] = Depends(ROLE_VIEW),
) -> Dict[str, Any]:
    """角色默认资源额度。没单独配过额度的用户，就按这份走。"""
    role = await store.get_role(role_id)
    if not role:
        raise HTTPException(status_code=404, detail="角色不存在")
    _ensure_role_scope(user, role)
    return await _role_quota_report(role_id)


@router.put("/roles/{role_id}/quota")
async def put_role_quota(
    role_id: str,
    payload: QuotaIn,
    request: Request,
    user: Dict[str, Any] = Depends(ROLE_MANAGE),
) -> Dict[str, Any]:
    """设置 / 清除角色默认额度。

    ``quota`` 传 ``null`` = 该角色没有默认额度（用户级也没配时不限制）。
    超管角色不收：``admin`` 本来就不受额度约束，给它配一份只会造成
    「配了会生效」的错觉 —— 与「内置超管角色不可修改」同一条理由。
    """
    role = await store.get_role(role_id)
    if not role:
        raise HTTPException(status_code=404, detail="角色不存在")
    _ensure_role_scope(user, role)
    if role_id == "admin":
        raise HTTPException(
            status_code=400, detail="内置的「超级管理员」不受额度限制，无需设置"
        )

    before = await quota.get_role_limits(role_id)
    limits = payload.quota.model_dump() if payload.quota is not None else None
    saved = await quota.set_role_limits(role_id, limits)
    await security.audit(
        request,
        user,
        "quota.role.set",
        target=f"role/{role_id}",
        detail={
            "before": before["quota"] if before["configured"] else "未配置",
            "after": saved["quota"] if saved["configured"] else "未配置",
        },
    )
    return await _role_quota_report(role_id)
