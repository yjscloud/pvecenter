"""额度模板（P2-3）：把一份额度存成命名模板，再批量下发。

权限与「批量额度」一致（``users.manage`` 或 ``tenant.quota.manage``）：模板是批量
下发的快捷方式，能批量改额度的人才有必要管理它。

租户边界：

* 租户管理员只看得到「全局 + 本租户」模板；
* 不能建 / 改 / 删全局或别家租户的模板（跨租户统一 404，不确认存在性）；
* 应用时逐用户校验（见 :mod:`app.quota_bulk`），跨租户成员只在该条结果里失败。

删除模板不会回滚已下发的额度：模板只是输入副本，不参与继承链。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import quota, quota_bulk, quota_templates, security, tenants
from ..schemas import QuotaTemplateApplyIn, QuotaTemplateIn

router = APIRouter(prefix="/api", tags=["quota-templates"])

_PERM = security.require_any_permission("users.manage", "tenant.quota.manage")


def _visible_tenant(user: Dict[str, Any]) -> Optional[str]:
    """能看到的租户范围；``None`` = 全部（仅超管）。"""
    if security.is_admin(user):
        return None
    return security.tenant_of(user)


def _readable(user: Dict[str, Any], item: Dict[str, Any]) -> bool:
    if security.is_admin(user):
        return True
    return str(item.get("tenant_id") or "") in ("", security.tenant_of(user))


def _writable(user: Dict[str, Any], item: Dict[str, Any]) -> bool:
    """全局模板与别家模板对租户管理员只读。"""
    if security.is_admin(user):
        return True
    return str(item.get("tenant_id") or "") == security.tenant_of(user)


async def _load_readable(user: Dict[str, Any], template_id: str) -> Dict[str, Any]:
    item = await quota_templates.get(template_id)
    if item is None or not _readable(user, item):
        # 404：不确认别家租户有没有这个模板
        raise HTTPException(status_code=404, detail="额度模板不存在")
    return item


async def _load_writable(user: Dict[str, Any], template_id: str) -> Dict[str, Any]:
    item = await _load_readable(user, template_id)
    if not _writable(user, item):
        raise HTTPException(status_code=404, detail="额度模板不存在")
    return item


def _limits_of(payload: QuotaTemplateIn) -> Dict[str, Any]:
    """模板必须至少填一项，否则保存下来的东西应用后什么也不会变。"""
    limits = quota.provided_limits(payload.quota)
    if limits is None:
        raise HTTPException(status_code=400, detail="模板至少需要填写一项额度")
    return limits


async def _tenant_for_create(
    user: Dict[str, Any], requested: str
) -> str:
    """决定新模板落在哪个租户。租户管理员只能建到自己租户。"""
    tenant_id = str(requested or "").strip().lower()
    visible = _visible_tenant(user)
    if visible is not None:
        if tenant_id and tenant_id != visible:
            raise HTTPException(status_code=404, detail="租户不存在")
        return visible
    if tenant_id and not await tenants.tenant_exists(tenant_id):
        raise HTTPException(status_code=404, detail="租户不存在")
    return tenant_id


@router.get("/quota/templates")
async def list_quota_templates(
    user: Dict[str, Any] = Depends(_PERM),
) -> List[Dict[str, Any]]:
    """模板列表。超管看全部；其他人看「全局 + 本租户」。"""
    visible = _visible_tenant(user)
    if visible is None:
        return await quota_templates.list_templates()
    return await quota_templates.list_templates(visible, include_global=True)


@router.post("/quota/templates")
async def create_quota_template(
    payload: QuotaTemplateIn,
    request: Request,
    user: Dict[str, Any] = Depends(_PERM),
) -> Dict[str, Any]:
    """保存当前这份额度为模板。"""
    limits = _limits_of(payload)
    tenant_id = await _tenant_for_create(user, payload.tenant_id)
    try:
        created = await quota_templates.create_template(
            payload.name,
            limits,
            tenant_id=tenant_id,
            description=payload.description,
            created_by=str(user.get("username") or ""),
        )
    except ValueError as exc:
        status = 409 if "已存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "quota.template.create",
        target=str(created.get("id") or ""),
        detail={
            "name": created.get("name"),
            "tenant_id": created.get("tenant_id"),
        },
    )
    return created


@router.put("/quota/templates/{template_id}")
async def update_quota_template(
    template_id: str,
    payload: QuotaTemplateIn,
    request: Request,
    user: Dict[str, Any] = Depends(_PERM),
) -> Dict[str, Any]:
    """改名 / 换额度。模板的租户不允许修改（见 :mod:`app.quota_templates`）。"""
    item = await _load_writable(user, template_id)
    limits = _limits_of(payload)
    try:
        updated = await quota_templates.update_template(
            template_id,
            name=payload.name,
            limits=limits,
            description=payload.description,
            updated_by=str(user.get("username") or ""),
        )
    except ValueError as exc:
        status = 409 if "已存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="额度模板不存在")
    await security.audit(
        request,
        user,
        "quota.template.update",
        target=template_id,
        detail={
            "name": updated.get("name"),
            "tenant_id": updated.get("tenant_id"),
            "previous_name": item.get("name"),
        },
    )
    return updated


@router.delete("/quota/templates/{template_id}")
async def delete_quota_template(
    template_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(_PERM),
) -> Dict[str, Any]:
    """删除模板。已下发给用户的额度不变。"""
    item = await _load_writable(user, template_id)
    removed = await quota_templates.delete_template(template_id)
    if not removed:
        raise HTTPException(status_code=404, detail="额度模板不存在")
    await security.audit(
        request,
        user,
        "quota.template.delete",
        target=template_id,
        detail={
            "name": item.get("name"),
            "tenant_id": item.get("tenant_id"),
        },
    )
    return {"deleted": template_id}


@router.post("/quota/templates/{template_id}/apply")
async def apply_quota_template(
    template_id: str,
    payload: QuotaTemplateApplyIn,
    request: Request,
    user: Dict[str, Any] = Depends(_PERM),
) -> Dict[str, Any]:
    """把模板额度批量写到用户上：逐条回报，一次操作只产生一条汇总审计。"""
    item = await _load_readable(user, template_id)
    outcome = await quota_bulk.apply_to_users(
        payload.usernames, item.get("quota") or None, user
    )
    await security.audit(
        request,
        user,
        "quota.template.apply",
        target=template_id,
        detail={
            "name": item.get("name"),
            "tenant_id": item.get("tenant_id"),
            "count": outcome["applied"],
            "failed": len(outcome["results"]) - outcome["applied"],
            "reason": payload.reason,
        },
    )
    return outcome
