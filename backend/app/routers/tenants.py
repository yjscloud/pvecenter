"""租户：多租户边界的管理接口。

租户不是登录身份（见 :mod:`app.tenants`），这里只提供「边界本身」的读写：
列表 / 详情 / 新建 / 编辑 / 停用 / 删除，以及租户层额度。成员管理刻意不在这里
另开一套接口 —— 账号本身就带 ``tenant_id``，``GET /users?tenant_id=`` 与
``PUT /users/{name}`` 的 ``set_tenant`` 已经覆盖，重复一套只会让两处口径打架。

权限边界：

* 读：``tenant.view``；租户管理员只看得到自己那一个租户，跨租户按 **404** 处理
  （与账号一致，403 等于承认「这个租户存在，只是不属于你」）。
* 写：``tenant.settings.manage``。租户管理员也有这个权限点，但**只能改自己租户的
  名称与描述**：停用自己等于自锁，把租户改成 ``shared`` 等于一次性放开全员互见，
  这两件事必须由平台管理员决定。
* 额度：``tenant.quota.manage``，同样只限本租户。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import (
    quota,
    security,
    tenantprefs,
    tenants,
    tenantusage,
    usage_reports,
    usergroups,
)
from ..schemas import QuotaIn, TenantIn, TenantSettingsIn, TenantUpdateIn, UsageReportIn

router = APIRouter(prefix="/api", tags=["tenants"])


def _visible_tenant(user: Dict[str, Any]) -> Optional[str]:
    """当前用户能看到的租户范围；``None`` = 全部（仅超管）。"""
    if security.is_admin(user):
        return None
    return security.tenant_of(user)


def _ensure_visible(user: Dict[str, Any], tenant_id: str) -> None:
    visible = _visible_tenant(user)
    if visible is not None and visible != tenant_id:
        # 404 而不是 403：不暴露「这个租户存在」。
        raise HTTPException(status_code=404, detail=f"租户 {tenant_id} 不存在")


async def _with_counts(row: Dict[str, Any]) -> Dict[str, Any]:
    """补上成员数与组数 —— 列表页要显示，逐行查两次足够（租户数量级很小）。"""
    tenant_id = str(row.get("id") or "")
    return {
        **row,
        "member_count": await tenants.count_members(tenant_id),
        "group_count": await usergroups.count_groups(tenant_id),
    }


async def _load(tenant_id: str) -> Dict[str, Any]:
    found = await tenants.get_tenant(tenant_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"租户 {tenant_id} 不存在")
    return found


@router.get("/tenants")
async def list_tenants(
    user: Dict[str, Any] = Depends(security.require_permission("tenant.view")),
) -> List[Dict[str, Any]]:
    """全部租户（默认租户在前）。租户管理员只返回自己那一个。"""
    items = await tenants.list_tenants()
    visible = _visible_tenant(user)
    if visible is not None:
        items = [item for item in items if str(item.get("id")) == visible]
    return [await _with_counts(item) for item in items]


@router.get("/tenants/{tenant_id}")
async def get_tenant(
    tenant_id: str,
    user: Dict[str, Any] = Depends(security.require_permission("tenant.view")),
) -> Dict[str, Any]:
    _ensure_visible(user, tenant_id)
    return await _with_counts(await _load(tenant_id))


@router.post("/tenants")
async def create_tenant(
    payload: TenantIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.settings.manage")
    ),
) -> Dict[str, Any]:
    """新建租户。只有超管能做：租户管理员不能凭空造出一个新边界。"""
    if not security.is_admin(user):
        raise HTTPException(status_code=403, detail="只有超级管理员可以创建租户")
    try:
        created = await tenants.create_tenant(
            payload.id,
            name=payload.name,
            description=payload.description,
            status=payload.status,
            created_by=str(user.get("username") or ""),
            internal_visibility=payload.internal_visibility,
        )
    except ValueError as exc:
        status = 409 if "已存在" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "tenant.create",
        target=f"tenant/{created.get('id', payload.id)}",
        detail={
            "name": created.get("name"),
            "visibility": created.get("internal_visibility"),
        },
    )
    return await _with_counts(created)


@router.put("/tenants/{tenant_id}")
async def update_tenant(
    tenant_id: str,
    payload: TenantUpdateIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.settings.manage")
    ),
) -> Dict[str, Any]:
    _ensure_visible(user, tenant_id)
    existing = await _load(tenant_id)
    clean_id = str(existing.get("id") or tenant_id)

    if not security.is_admin(user):
        # 租户管理员只能改自己租户的名称与描述；状态与可见性是平台级开关。
        if payload.status is not None and payload.status != existing.get("status"):
            raise HTTPException(status_code=403, detail="只有超级管理员可以停用或启用租户")
        if (
            payload.internal_visibility is not None
            and payload.internal_visibility != existing.get("internal_visibility")
        ):
            raise HTTPException(
                status_code=403, detail="只有超级管理员可以调整租户的内部可见性"
            )
        if payload.name is None and payload.description is None:
            raise HTTPException(status_code=403, detail="没有可修改的字段")

    try:
        updated = await tenants.update_tenant(
            clean_id,
            name=payload.name,
            description=payload.description,
            status=payload.status,
            internal_visibility=payload.internal_visibility,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"租户 {clean_id} 不存在")

    # 停用 = 整租户停服：撤掉成员的全部凭据（会话 / refresh / API Token / 信任设备），
    # 否则「停用」只挡住下一次登录，手里的令牌还能继续用。
    revoked = 0
    if (
        payload.status == tenants.STATUS_DISABLED
        and existing.get("status") != tenants.STATUS_DISABLED
    ):
        revoked = await security.revoke_tenant_sessions(clean_id)

    await security.audit(
        request,
        user,
        "tenant.update",
        target=f"tenant/{clean_id}",
        detail={
            key: value
            for key, value in {
                "name": payload.name,
                "description": payload.description,
                "status": payload.status,
                "visibility": payload.internal_visibility,
                "revoked_sessions": revoked or None,
            }.items()
            if value is not None
        },
    )
    return await _with_counts(updated)


@router.delete("/tenants/{tenant_id}")
async def delete_tenant(
    tenant_id: str,
    request: Request,
    force: bool = Query(False, description="连同租户私有角色 / 用户组 / 配置 / 节点授权一起删除"),
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.settings.manage")
    ),
) -> Dict[str, Any]:
    """删除租户。只有超管能做；默认租户与仍有成员的租户由数据层拒绝。"""
    if not security.is_admin(user):
        raise HTTPException(status_code=403, detail="只有超级管理员可以删除租户")
    _ensure_visible(user, tenant_id)
    try:
        deleted = await tenants.delete_tenant(tenant_id, force=force)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"租户 {tenant_id} 不存在")
    await security.audit(
        request, user, "tenant.delete", target=f"tenant/{tenant_id}"
    )
    return {"deleted": tenant_id}


# ------------------------------------------------------------ 租户级行为开关
@router.get("/tenants/{tenant_id}/settings")
async def get_tenant_settings(
    tenant_id: str,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.settings.manage")
    ),
) -> Dict[str, Any]:
    _ensure_visible(user, tenant_id)
    await _load(tenant_id)
    flags = await tenantprefs.snapshot(tenant_id)
    return {"tenant_id": tenant_id, **flags}


@router.put("/tenants/{tenant_id}/settings")
async def put_tenant_settings(
    tenant_id: str,
    payload: TenantSettingsIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.settings.manage")
    ),
) -> Dict[str, Any]:
    _ensure_visible(user, tenant_id)
    await _load(tenant_id)
    changed: Dict[str, bool] = {}
    if payload.ai_enabled is not None:
        await tenantprefs.set_flag(
            tenant_id,
            tenantprefs.AI_ENABLED,
            payload.ai_enabled,
            updated_by=str(user.get("username") or ""),
        )
        changed["ai_enabled"] = payload.ai_enabled
    if payload.notify_tenant_admins is not None:
        await tenantprefs.set_flag(
            tenant_id,
            tenantprefs.NOTIFY_TENANT_ADMINS,
            payload.notify_tenant_admins,
            updated_by=str(user.get("username") or ""),
        )
        changed["notify_tenant_admins"] = payload.notify_tenant_admins
    await security.audit(
        request, user, "tenant.settings", target=f"tenant/{tenant_id}", detail=changed
    )
    flags = await tenantprefs.snapshot(tenant_id)
    return {"tenant_id": tenant_id, **flags}


# ------------------------------------------------------------------ 租户额度
async def _quota_report(tenant_id: str) -> Dict[str, Any]:
    row = await quota.get_scope_limits(quota.SCOPE_TENANT, tenant_id)
    return {
        "tenant": tenant_id,
        "quota": row["quota"],
        "configured": row["configured"],
        "updated": row["updated"],
        "updated_by": row["updated_by"],
        # 租户额度是「用户/组没配时的兜底」，不是上限；界面文案必须与之一致。
        "fallback": True,
    }


@router.get("/tenants/{tenant_id}/quota")
async def get_tenant_quota(
    tenant_id: str,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.quota.manage")
    ),
) -> Dict[str, Any]:
    _ensure_visible(user, tenant_id)
    await _load(tenant_id)
    return await _quota_report(tenant_id)


@router.put("/tenants/{tenant_id}/quota")
async def put_tenant_quota(
    tenant_id: str,
    payload: QuotaIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_permission("tenant.quota.manage")
    ),
) -> Dict[str, Any]:
    """设置 / 清除租户兜底额度。``quota=None`` = 清除，不是「显式不限」。"""
    _ensure_visible(user, tenant_id)
    await _load(tenant_id)
    # Pydantic 模型不是 dict，直接交给 normalise_limits 会被当成坏值收成空额度，
    # 表现为「保存成功但读回来全是不限」。与用户 / 角色额度走同一套 model_dump。
    limits = payload.quota.model_dump() if payload.quota is not None else None
    try:
        await quota.set_scope_limits(
            quota.SCOPE_TENANT,
            tenant_id,
            limits,
            actor=str(user.get("username") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "tenant.quota",
        target=f"tenant/{tenant_id}",
        detail={"cleared": payload.quota is None},
    )
    return await _quota_report(tenant_id)


# ------------------------------------------------------------------ 用量看板
#: 订阅属于「租户设置」：能改租户行为开关的人也能决定报表发给谁。
REPORT_MANAGE = security.require_permission("tenant.settings.manage")


def _clean_tenant(tenant_id: str) -> str:
    try:
        return tenants.normalise_id(tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/tenants/{tenant_id}/usage")
async def get_tenant_usage(
    tenant_id: str,
    group_id: str = Query(default="", description="只看某个组；留空 = 整个租户"),
    user: Dict[str, Any] = Depends(security.require_permission("tenant.view")),
) -> Dict[str, Any]:
    """租户用量：总量 → 组 → 人三级。数字与额度页同一份读数（见 tenantusage）。"""
    tid = _clean_tenant(tenant_id)
    _ensure_visible(user, tid)
    await _load(tid)
    group = str(group_id or "").strip()
    if group:
        found = await usergroups.get_group(group)
        if found is None or str(found.get("tenant_id") or "") != tid:
            # 与其它租户资源一致：不确认别的租户的组是否存在
            raise HTTPException(status_code=404, detail="用户组不存在")
    return await tenantusage.dashboard(tid, group)


@router.get("/tenants/{tenant_id}/usage/reports")
async def list_usage_reports(
    tenant_id: str,
    user: Dict[str, Any] = Depends(REPORT_MANAGE),
) -> List[Dict[str, Any]]:
    """周期报表订阅列表（含下次到期时间）。"""
    tid = _clean_tenant(tenant_id)
    _ensure_visible(user, tid)
    await _load(tid)
    return await usage_reports.list_reports(tid)


@router.post("/tenants/{tenant_id}/usage/reports")
async def save_usage_report(
    tenant_id: str,
    payload: UsageReportIn,
    request: Request,
    user: Dict[str, Any] = Depends(REPORT_MANAGE),
) -> Dict[str, Any]:
    """新建 / 修改报表订阅。新建时第一封在一个周期之后发出。"""
    tid = _clean_tenant(tenant_id)
    _ensure_visible(user, tid)
    await _load(tid)
    try:
        saved = await usage_reports.save_report(
            tid,
            report_id=str(payload.id or ""),
            group_id=str(payload.group_id or ""),
            period=str(payload.period or ""),
            recipients=payload.recipients,
            enabled=bool(payload.enabled),
            updated_by=str(user.get("username") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "tenant.usage_report.save",
        target=f"tenant/{tid}",
        detail={
            "id": saved.get("id"),
            "period": saved.get("period"),
            "group": saved.get("group_id"),
            "enabled": saved.get("enabled"),
            "recipients": len(saved.get("recipients") or []),
        },
    )
    return saved


@router.delete("/tenants/{tenant_id}/usage/reports/{report_id}")
async def delete_usage_report(
    tenant_id: str,
    report_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(REPORT_MANAGE),
) -> Dict[str, Any]:
    """退订（删除订阅）。"""
    tid = _clean_tenant(tenant_id)
    _ensure_visible(user, tid)
    await _load(tid)
    removed = await usage_reports.delete_report(tid, report_id)
    if not removed:
        raise HTTPException(status_code=404, detail="报表订阅不存在")
    await security.audit(
        request, user, "tenant.usage_report.delete", target=f"tenant/{tid}",
        detail={"id": report_id},
    )
    return {"deleted": report_id}


@router.post("/tenants/{tenant_id}/usage/reports/{report_id}/run")
async def run_usage_report(
    tenant_id: str,
    report_id: str,
    request: Request,
    dry_run: bool = Query(default=True),
    user: Dict[str, Any] = Depends(REPORT_MANAGE),
) -> Dict[str, Any]:
    """立即生成并投递一份（不等周期）。

    ``dry_run`` 默认 True：只渲染并返回标题与「会发给谁」，不实际投递 ——
    配置完订阅点一下「试发」时，空 body / 误触都不会真的发出去（与告警测试
    同一口径）。真发必须显式传 false。
    """
    tid = _clean_tenant(tenant_id)
    _ensure_visible(user, tid)
    await _load(tid)
    report = await usage_reports.get_report(report_id)
    if report is None or str(report.get("tenant_id") or "") != tid:
        raise HTTPException(status_code=404, detail="报表订阅不存在")
    if dry_run:
        data = await tenantusage.dashboard(tid, str(report.get("group_id") or ""))
        content = tenantusage.render_report(data, str(report.get("period") or "weekly"))
        detail = (
            "演练模式：将发往 "
            + "、".join(report.get("recipients") or [])
            + "，未实际投递"
        )
        ok = True
        subject = content["subject"]
    else:
        result = await usage_reports.deliver(report)
        ok, detail, subject = result["ok"], result["detail"], result["subject"]
    await security.audit(
        request,
        user,
        "tenant.usage_report.run",
        target=f"tenant/{tid}",
        result="success" if ok else "failed",
        detail=("演练：" if dry_run else "") + detail,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    return {"ok": True, "detail": detail, "subject": subject, "dry_run": dry_run}
