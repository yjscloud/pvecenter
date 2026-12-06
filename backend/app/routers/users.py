"""Panel user management."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from .. import alerting, frp, i18n, mailer, ownership, panel_url, prefs, quota, security, store, tenants
from ..schemas import ApprovalRequest, QuotaIn, UserCreate, UserUpdate

logger = logging.getLogger(__name__)


async def _notify_decision(
    record: Dict[str, Any],
    decision: str,
    role_label: str,
    reason: str,
    request: Request,
) -> str:
    """把审批结果邮件通知注册用户，返回一句可写进审计的说明。

    与注册通知同理：邮件不在关键路径上，没邮箱 / 没配置 / 发失败都只记录原因，
    不影响「审批已经生效」这件事。
    """
    to = str(record.get("email") or "").strip()
    if not to:
        return "该账号没有邮箱，已跳过"
    cfg = await mailer.load_mail()
    if not mailer.is_configured(cfg):
        return "邮件通知未配置，已跳过"

    # 对外链接优先用「面板全局地址」；未配置才回落到本次请求的 Host
    url = await panel_url.resolve(request)

    # 审批通知按**收件人**的语言渲染：收件人就是被审批的那个用户，
    # 其语言存在 user_prefs 里，与管理员当前界面语言无关。
    recipient = str(record.get("username") or "")
    lang = await prefs.get(recipient, prefs.PREF_LANGUAGE, i18n.DEFAULT_LANG)
    with i18n.use_language(lang):
        if decision == "approve":
            subject, text, html = mailer.approval_mail(recipient, role_label, url)
        else:
            subject, text, html = mailer.rejection_mail(recipient, reason, url)

    ok, detail = await mailer.send_mail(to, subject, text, html=html)
    return detail if ok else f"通知用户失败：{detail}"


async def _notify_decision_bg(
    record: Dict[str, Any],
    decision: str,
    role_label: str,
    reason: str,
    request: Request,
) -> None:
    """后台发送审批结果邮件。

    SMTP 连接慢或超时是审批按钮「转很久」的根源：审批写入本身只要毫秒级，
    但过去在响应前 await 发信，管理员得等 SMTP 握手 / 超时。这里把发信移到
    响应之后（Starlette BackgroundTasks），失败只记日志，不影响审批结果。
    """
    try:
        note = await _notify_decision(record, decision, role_label, reason, request)
        logger.info(
            "审批通知（%s / %s）：%s", record.get("username"), decision, note
        )
    except Exception:  # noqa: BLE001 - 后台任务不能把审批结果带崩
        logger.warning(
            "审批通知发送失败：%s / %s",
            record.get("username"),
            decision,
            exc_info=True,
        )


router = APIRouter(prefix="/api", tags=["users"])


# NOTE: this route must be declared before ``/users/{username}`` or FastAPI
# would match "roles" as a username.
@router.get("/users/roles")
async def list_roles(
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.view", "tenant.member.manage")
    ),
) -> List[Dict[str, Any]]:
    """角色目录（含 admin 自建的角色），用于用户界面的下拉与权限预勾选。

    **只给能管用户的人**（``users.view``，与 /api/roles 同一道门）。角色模型
    本身就是管理面信息：即便只回「名字 + 说明」，一整套 admin / operator /
    region_admin / viewer 的四层分工也足够让普通账号判断该攻击谁、拿到哪个
    角色收益最大。普通用户自己的角色与生效权限在 ``/api/auth/my-permissions``
    里已经有只读视图，不需要这份目录（BUG-018）。
    """
    can_see_permissions = True
    # 租户管理员只看「本租户私有角色 + 全局角色」；再按可分配性过滤一遍，
    # 否则下拉里会出现 admin / region_admin，点了必然 403（口径见
    # security.can_assign_role_id，与写入侧的 ensure_can_assign_role 同源）。
    scope_tenant = (
        security.tenant_of(user) if security.is_tenant_admin(user) else None
    )
    roles = await store.list_roles(tenant_id=scope_tenant)
    items: List[Dict[str, Any]] = []
    for item in roles:
        if not security.can_assign_role_id(user, item):
            continue
        # 同时给出 id 与 role：前端新的角色模型用 id，旧代码用 role
        entry: Dict[str, Any] = {
            "id": item["id"],
            "role": item["id"],
            # 内置角色的名称与说明按请求语言返回（与 /api/roles 保持一致，
            # 否则这里会原样吐出库里存的中文，英文界面下角色卡片仍是中文）。
            # 自定义角色是用户自己起的名字，译表查不到就原样透传（见 i18n.tr）。
            "name": i18n.tr(item.get("name") or item["id"]),
            "description": i18n.tr(item.get("description") or ""),
            "builtin": bool(item.get("builtin")),
        }
        if can_see_permissions:
            entry["permissions"] = item.get("permissions") or []
        items.append(entry)
    return items


@router.get("/users/assignable")
async def list_assignable_users(
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.assign", "ct.assign")
    ),
) -> List[Dict[str, Any]]:
    """指派归属时可选的人：只有用户名与角色 id，且只列可登录的账号。

    为什么单开一条而不是复用 ``GET /users``：那张表的门槛是 ``users.view``，
    而区域管理员有 ``vm.assign`` / ``ct.assign``、**没有** ``users.view`` ——
    指派弹窗的选人框会直接 403、看起来像「下拉里没有任何人」。反过来把
    ``users.view`` 一并给出去，等于把整个账号目录（邮箱、审批状态、有效期、
    区域、最后登录…）开放给一个只管机器的人。

    给出的信息量刻意压到最低：归属在库里就是用户名字符串，能读某台机器的
    ``/owner`` 的人本来就看得到归属人是谁，这里只是把「可选的人」列出来。
    待审批 / 已停用的账号不列（登不进来，指派给他没有意义）。
    """
    # 租户管理员只能指派给本租户的人：列全平台既暴露别的租户的账号名，
    # 指派出去也不会生效（改派接口会拒绝跨租户目标）。
    # 区域管理员同理：他们能看见区域内其它租户的机器，但归属改派被限制在
    # 本租户内（见 security.ensure_can_assign_in_tenant），候选人也必须一致，
    # 否则下拉里会出现「选了也 403」的账号（测试风险 R1）。
    scope_tenant = (
        security.tenant_of(user)
        if (
            security.is_tenant_admin(user)
            or security.is_region_admin(user)
        )
        else None
    )
    users = await store.list_users(tenant_id=scope_tenant)
    return [
        {
            "username": str(item.get("username") or ""),
            "role": str(item.get("role") or ""),
        }
        for item in users
        if item.get("enabled", True)
        and str(item.get("status") or store.STATUS_ACTIVE) == store.STATUS_ACTIVE
    ]


@router.get("/users/regions")
async def list_regions(
    user: Dict[str, Any] = Depends(security.require_permission("users.view")),
) -> List[str]:
    """可指派的区域名（来自各 PVE 连接上的 region 标签）。

    区域不是独立实体，界面上「可管理区域」的多选项就是这份清单。未填区域的
    连接不会出现在这里 —— 没有区域名的连接不归任何区域管理员管（见
    :func:`security.region_in_scope`）。
    """
    return store.connection_regions()


@router.get("/users")
async def list_users(
    status: Optional[str] = Query(
        default=None,
        pattern="^(active|pending|rejected)$",
        description="按审批状态过滤；不传则返回全部",
    ),
    tenant_id: Optional[str] = Query(
        default=None,
        max_length=32,
        description="按所属租户过滤；不传则返回全部",
    ),
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.view", "tenant.view")
    ),
) -> List[Dict[str, Any]]:
    # 租户管理员：忽略入参，强制只看本租户。放行入参等于让他改一个 ?tenant=xxx
    # 就读到别的租户成员的邮箱与登录记录。
    if security.is_tenant_admin(user):
        tenant_id = security.tenant_of(user)
    return await store.list_users(status=status, tenant_id=tenant_id)


def _user_view(found: Dict[str, Any]) -> Dict[str, Any]:
    """用户接口的统一返回形状：**绝不包含**凭据字段。

    ``store.get_user`` 返回的是数据库原始行，登录校验需要其中的
    ``password_hash``，但任何 HTTP 响应都不该把它带出去。写接口（改资料、
    审批通过 / 拒绝）过去直接 ``return updated``，于是管理员和租户管理员能
    拿到 bcrypt 哈希、TOTP secret 与恢复码；这里收成一个白名单。
    """
    return {
        "id": found.get("id"),
        "username": str(found.get("username") or ""),
        "role": str(found.get("role") or ""),
        "email": found.get("email") or "",
        "enabled": bool(found.get("enabled", True)),
        "created": found.get("created", 0),
        "status": found.get("status", store.STATUS_ACTIVE),
        # None = 继承角色权限；有值 = 用户级覆盖（界面据此预填勾选）
        "permissions_override": found.get("permissions_override"),
        "permissions": security.effective_permissions(found),
        # 账号有效期：0 = 永不过期；expiry_frozen 非 0 = 已到期冻结（已关机）
        "expires_at": found.get("expires_at", 0),
        "expiry_frozen": found.get("expiry_frozen", 0),
        # 最近一次成功登录（Unix 秒）；0 = 建号后还没登录过
        "last_login": found.get("last_login", 0),
        # 区域管理员可管理的区域（空 = 不按区域限制）
        "regions": found.get("regions") or [],
        # 所属租户（存量账号恒为 default）
        "tenant_id": found.get("tenant_id") or "default",
    }


@router.get("/users/{username}")
async def get_user(
    username: str,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.view", "tenant.view")
    ),
) -> Dict[str, Any]:
    found = await store.get_user(username)
    # 跨租户按「不存在」处理：承认存在等于泄露别的租户有哪些账号
    if found:
        security.ensure_can_view_account(user, found)
    if not found:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    return _user_view(found)


@router.post("/users")
async def create_user(
    payload: UserCreate,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    if await store.get_user(payload.username):
        raise HTTPException(
            status_code=409, detail=f"用户名 {payload.username} 已存在"
        )

    # 租户管理员建号只能建到自己租户里。这里**静默改写**而不是报错：前端表单
    # 会带一个他看不见的默认租户字段，报错会让他卡在一个改不了的输入上。
    # 改写本身进审计（见下方 detail.tenant_id），事后可查。
    if security.is_tenant_admin(user):
        payload.tenant_id = security.tenant_of(user)

    # 停用租户不能新增成员：否则停用只挡住登录，后台还能继续把人塞进去。
    if not security.is_admin(user) or payload.tenant_id != "default":
        try:
            await tenants.ensure_active(payload.tenant_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 建号 = 造一份新的登录凭据：口令强度与注册 / 自助改密保持一致
    security.validate_password_strength(payload.password, field="密码")

    role_id = (payload.role or "viewer").strip()
    if not await store.get_role(role_id):
        raise HTTPException(status_code=400, detail=f"角色 {role_id} 不存在")
    # 授予链边界：不能建 / 批准一个权限高于自己的账号（含 admin 角色本身）
    await security.ensure_can_assign_role(user, role_id)

    # None = 跟随角色权限；给了列表 = 用户级覆盖。两种都先过目录白名单 ——
    # 这条路径同样是权限的写入口，拼错的键会静默失效、"*" 会凭空造超管。
    # 覆盖也要按**这个账号的角色**校验适用角色：给 operator 单独勾上 vm.assign，
    # 和给 operator 角色勾上是同一件不生效的事。
    permissions = security.validate_permissions(payload.permissions, role_id=role_id)
    # 用户级覆盖同样是「授予」，逐项比对授予者自己的权限
    security.ensure_can_grant_permissions(user, permissions)

    created = await store.create_user(
        payload.username,
        payload.password,
        role_id,
        payload.email,
        permissions=permissions,
        expires_at=payload.expires_at,
        regions=payload.regions,
        tenant_id=payload.tenant_id,
    )

    await security.audit(
        request, user, "user.create", target=payload.username,
        detail={
            "role": role_id,
            "permissions": permissions,
            "expires_at": payload.expires_at or 0,
            "regions": list(created.get("regions") or []),
            "tenant_id": created.get("tenant_id") or "default",
        },
    )
    return created


def _self_privilege_change(existing: Dict[str, Any], payload: Any) -> bool:
    """这次提交是否真的在动「自己的权限面」。

    只比值、不看字段是否存在：管理页把整张表单原样提交回来时，值没变就不该拦
    （否则管理员改自己的邮箱都会被 403）。真正改变角色 / 权限 / 启用状态 /
    账号状态 / 有效期 / 区域时才算提权尝试。
    """
    if payload.role is not None and payload.role != str(existing.get("role") or ""):
        return True
    if payload.enabled is not None and bool(payload.enabled) != bool(
        existing.get("enabled", True)
    ):
        return True
    if payload.status is not None and payload.status != str(
        existing.get("status") or store.STATUS_ACTIVE
    ):
        return True
    if payload.expires_at is not None and float(payload.expires_at or 0) != float(
        existing.get("expires_at") or 0
    ):
        return True
    if payload.set_regions:
        current = sorted(security.user_regions(existing))
        wanted = sorted(
            {str(item).strip() for item in (payload.regions or []) if str(item).strip()}
        )
        if current != wanted:
            return True
    # 换租户等同于换一套可见范围与额度：自己把自己搬到另一个租户必须由别人操作
    if payload.set_tenant:
        current_tenant = str(existing.get("tenant_id") or "default")
        wanted_tenant = str(payload.tenant_id or "").strip().lower() or "default"
        if wanted_tenant != current_tenant:
            return True
    if payload.set_permissions:
        raw = existing.get("permissions_override")
        current = sorted({str(p) for p in raw}) if raw is not None else None
        wanted = (
            None
            if payload.permissions is None
            else sorted({str(p) for p in payload.permissions})
        )
        if wanted != current:
            return True
    return False


@router.put("/users/{username}")
async def update_user(
    username: str,
    payload: UserUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")

    # 换租户只有超级管理员能做：它等价于把这个人连同他名下的机器一起搬走，
    # 是跨租户的数据迁移动作，不属于「成员管理」。
    if payload.set_tenant and not security.is_admin(user):
        raise HTTPException(
            status_code=403, detail="只有超级管理员可以调整账号所属租户"
        )
    if payload.set_tenant and payload.tenant_id:
        try:
            await tenants.ensure_active(payload.tenant_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 授予链的两条边界（安全审计：users.manage 曾可自我提权为 admin）：
    #  1. 不能动权限高于自己的账号 —— 否则「重置对方密码」就是一条接管路径；
    #  2. 不能改自己的角色 / 权限 / 状态 —— 自我提权是同一个洞的最短路径。
    # 第三条由 ensure_can_manage_account 内部补上：租户管理员不能碰别的租户成员。
    await security.ensure_can_manage_account(user, existing)
    if _self_privilege_change(existing, payload):
        security.ensure_not_self_elevation(user, username)

    # 管理员重置他人密码同样要过硬强度这一关（schema 已限长度，这里管内容）
    if payload.password:
        security.validate_password_strength(payload.password, field="密码")

    # Guard against locking everyone out of the panel.
    if existing["role"] == "admin" and (
        payload.role is not None and payload.role != "admin"
        or payload.enabled is False
    ):
        if await store.count_admins() <= 1:
            raise HTTPException(
                status_code=409,
                detail="不能降级或禁用最后一个管理员账号",
            )

    # 给最后一个管理员设有效期，等价于「到点自动把唯一的超管锁在门外」——
    # 与上面那条防呆同源，直接拒绝。
    if (
        payload.expires_at
        and payload.expires_at > 0
        and existing["role"] == "admin"
        and await store.count_admins() <= 1
    ):
        raise HTTPException(
            status_code=409,
            detail="不能给最后一个管理员账号设置有效期",
        )

    if payload.role is not None and not await store.get_role(payload.role):
        raise HTTPException(status_code=400, detail=f"角色 {payload.role} 不存在")
    # 换角色也是「授予」：目标角色不能超过授予者自己的权限
    if payload.role is not None:
        await security.ensure_can_assign_role(user, payload.role)

    if payload.status is not None and payload.status not in store.USER_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"未知的账号状态：{payload.status}",
        )

    # 只有真的要设覆盖时才校验 —— 关闭覆盖时 payload.permissions 没有意义，
    # store 也按 permissions_provided 决定写不写。角色按「改完之后」的那个算：
    # 同一次请求里既换角色又给覆盖时，要按新角色判断适用角色。
    permissions = (
        security.validate_permissions(
            payload.permissions, role_id=(payload.role or existing["role"])
        )
        if payload.set_permissions
        else None
    )
    # 用户级覆盖逐项比对授予者自己的权限（`*` 不在这条路径上，见 validate_permissions）
    security.ensure_can_grant_permissions(user, permissions)

    updated = await store.update_user(
        username,
        role=payload.role,
        email=payload.email,
        enabled=payload.enabled,
        password=payload.password,
        permissions=permissions,
        permissions_provided=payload.set_permissions,
        status=payload.status,
        expires_at=payload.expires_at,
        regions=payload.regions,
        regions_provided=payload.set_regions,
        tenant_id=payload.tenant_id,
        tenant_provided=payload.set_tenant,
    )

    detail: Dict[str, Any] = {
        "role": payload.role,
        "enabled": payload.enabled,
        "status": payload.status,
        "password_changed": bool(payload.password),
        "permissions": permissions,
        "expires_at": payload.expires_at,
        "regions": payload.regions if payload.set_regions else None,
        "tenant_id": payload.tenant_id if payload.set_tenant else None,
    }

    # 动到「还能不能继续用这个凭据」的字段时，把对方的所有凭据一并作废：
    # 管理员改了密码 / 角色 / 状态，却让旧 token 继续用满 12 小时等于没改；
    # API Token 更要一起吊销 —— 它可能永不过期，漏掉它「禁用账号」就形同虚设。
    if (
        payload.password
        or payload.enabled is False
        or payload.role is not None
        or payload.status is not None
        # 把有效期设成已经过去的时间 = 立即冻结：旧 token 不能再用满 12 小时
        or (
            payload.expires_at is not None
            and 0 < payload.expires_at <= time.time()
        )
    ):
        revoked = await security.revoke_user_credentials(username)
        detail["sessions_revoked"] = revoked["sessions"]
        detail["api_tokens_revoked"] = revoked["api_tokens"]

    if not updated:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    await security.audit(request, user, "user.update", target=username, detail=detail)
    return _user_view(updated)


# --------------------------------------------------------- 资源额度（用户级）
async def _quota_report(existing: Dict[str, Any]) -> Dict[str, Any]:
    """额度读数的统一形状：用户级配置 + 角色默认 + 最终生效值 + 名下用量。

    ``bypass`` 表示这个人根本不受额度约束（超管，或带 ``*`` 的自定义角色）——
    界面据此把整块置灰，免得管理员配完了以为会生效。

    ``usage`` 是顺手带上的：管理员要知道「他名下已经用了多少」才配得准。读数
    拿不到时给 ``None`` 而不是让整个请求失败 —— 「看额度」不该被一次 PVE 抖动
    挡在门外（真正下发时的额度校验仍然是 fail-closed）。
    """
    username = str(existing["username"])
    role = str(existing.get("role") or "")
    detail = await quota.resolve_detail(username, role, existing.get("tenant_id"))
    effective, source = detail["limits"], detail["source"]

    usage: Optional[Dict[str, Any]] = None
    try:
        # 复用用户侧那份读数（/api/quota/me 的同一份）：三组用量的口径、以及
        # 「没配快照额度就不去逐台枚举」的取舍都只在一处维护
        report = await quota.resource_report(existing)
        groups = report.get("groups") or {}
        usage = {
            "vm": (groups.get("vm") or {}).get("usage"),
            "ct": (groups.get("ct") or {}).get("usage"),
            "snapshot": (groups.get("snapshot") or {}).get("usage"),
            "error": (groups.get("vm") or {}).get("error") or "",
        }
    except Exception:  # noqa: BLE001 - 读数拿不到不该让「看额度」失败
        pass

    user_row = detail["user"]
    role_row = detail["role"]
    tenant_row = detail["tenant"]
    return {
        "username": username,
        "role": role,
        "quota": user_row["quota"],
        "configured": user_row["configured"],
        "updated": user_row["updated"],
        "updated_by": user_row["updated_by"],
        "role_quota": role_row["quota"],
        "role_configured": role_row["configured"],
        # 租户与组两层：管理员要看清「这份额度是谁给的」，否则改完用户级以为
        # 生效了，实际被更外层（或更宽松的组）盖着
        "tenant": {
            "id": detail["tenant_id"],
            "configured": tenant_row["configured"],
            "quota": tenant_row["quota"],
        },
        "user_groups": detail["groups"],
        "effective": effective,
        "source": source,
        "bypass": "*" in security.effective_permissions(existing),
        "usage": usage,
    }


@router.get("/users/{username}/quota")
async def get_user_quota(
    username: str,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.view", "tenant.quota.manage")
    ),
) -> Dict[str, Any]:
    """某个用户的资源额度（只读配置，不含用量）。

    ``users.view`` 就够：能看用户列表的人本来就看得到角色与权限覆盖，
    额度并不额外泄露什么。真正的用量读数是用户自己的 ``/api/quota/me``。

    租户管理员用 ``tenant.quota.manage`` 进这道门，并且只能看本租户成员。
    """
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    security.ensure_can_view_account(user, existing)
    return await _quota_report(existing)


@router.put("/users/{username}/quota")
async def put_user_quota(
    username: str,
    payload: QuotaIn,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.quota.manage")
    ),
) -> Dict[str, Any]:
    """设置 / 清除某个用户的资源额度。

    ``quota`` 传 ``null`` = 清除这份配置（回到继承角色默认）；传一份则整份覆盖，
    其中没填的字段表示「这一项不限制」。

    与改密码 / 改角色不同，这里**不要求二次确认**：它不动凭据，也不改变这个人
    能做什么操作，只改他能占多少资源 —— 与全局额度那条路径（``settings.manage``）
    的强度保持一致。
    """
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    # 额度是「改」的动作，跨租户一律按不存在处理（与其它写接口同口径）
    security.ensure_can_view_account(user, existing)

    before = await quota.get_user_limits(username)
    limits = payload.quota.model_dump() if payload.quota is not None else None
    saved = await quota.set_user_limits(
        username, limits, actor=str(user.get("username") or "")
    )
    await security.audit(
        request,
        user,
        "quota.user.set",
        target=username,
        detail={
            "before": before["quota"] if before["configured"] else "继承角色默认",
            "after": saved["quota"] if saved["configured"] else "继承角色默认",
        },
    )
    return await _quota_report(existing)


@router.post("/users/{username}/revoke-sessions")
async def revoke_user_sessions(
    username: str,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """把某个账号从所有设备上踢下线。

    会话版本 +1：所有已经发出去的 access token 立刻失效（不用等过期），
    同时撤销它的 refresh 会话 —— 否则对方刷新一下又回来了。
    """
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    # 踢下线不改权限，但能让更强的账号立刻失去凭据 —— 同样受授予链限制
    await security.ensure_can_manage_account(user, existing)

    revoked = await security.revoke_user_credentials(username)
    await security.audit(
        request,
        user,
        "user.revoke_sessions",
        target=username,
        detail={
            "sessions_revoked": revoked["sessions"],
            "api_tokens_revoked": revoked["api_tokens"],
        },
    )
    return {
        "ok": True,
        "sessions_revoked": revoked["sessions"],
        "api_tokens_revoked": revoked["api_tokens"],
        "token_version": revoked["token_version"],
    }


@router.post("/users/{username}/approve")
async def approve_user(
    username: str,
    payload: ApprovalRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
    # 审批 = 放行一个新账号登录面板，属于账号生命周期操作
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """审批通过一条注册申请，并当场把角色、权限与所属租户定下来。

    角色/权限一起在这里给定，省掉「先通过、再编辑」两次操作。请求里没带角色时
    **沿用账号当前角色** —— 邀请链接在注册那一刻就把角色写进去了，审批只负责
    放行，不该因为管理员没重新选一次就把人打回 viewer。

    租户同理：请求带了 tenant_id 就按审批人的选择写回注册记录；没带则沿用注册
    时写入的租户，保持旧调用方（脚本 / 旧前端）的行为不变。
    """
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    if existing.get("status", store.STATUS_ACTIVE) == store.STATUS_ACTIVE:
        raise HTTPException(status_code=409, detail=f"用户 {username} 已是正常状态")
    # 审批是「改」账号状态：租户管理员只能批本租户的注册申请
    security.ensure_same_tenant(user, existing)

    wanted_tenant: Optional[str] = None
    if payload.tenant_id is not None:
        wanted_tenant = str(payload.tenant_id).strip().lower()
        if not wanted_tenant:
            raise HTTPException(status_code=400, detail="请选择用户所属租户")
        try:
            await tenants.ensure_active(wanted_tenant)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 换租户与 PUT /users 同口径：等于把人连同名下资源搬去另一个租户，
        # 租户管理员只能确认本租户，不能借审批把人迁出去。
        current_tenant = str(
            existing.get("tenant_id") or tenants.DEFAULT_TENANT_ID
        )
        if wanted_tenant != current_tenant and not security.is_admin(user):
            raise HTTPException(
                status_code=403, detail="只有超级管理员可以在审批时调整账号所属租户"
            )

    role_id = (payload.role or existing.get("role") or "viewer").strip()
    role = await store.get_role(role_id)
    if not role:
        raise HTTPException(status_code=400, detail=f"角色 {role_id} 不存在")
    # 授予链边界：不能建 / 批准一个权限高于自己的账号（含 admin 角色本身）
    await security.ensure_can_assign_role(user, role_id)

    permissions = (
        security.validate_permissions(payload.permissions, role_id=role_id)
        if payload.set_permissions
        else None
    )
    security.ensure_can_grant_permissions(user, permissions)

    updated = await store.update_user(
        username,
        role=role_id,
        status=store.STATUS_ACTIVE,
        permissions=permissions,
        permissions_provided=payload.set_permissions,
        tenant_id=wanted_tenant,
        tenant_provided=wanted_tenant is not None,
    )

    if not updated:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    background_tasks.add_task(
        _notify_decision_bg,
        updated,
        "approve",
        role.get("name") or role_id,
        "",
        request,
    )

    await security.audit(
        request, user, "user.approve", target=username,
        detail={
            "role": role_id,
            "permissions": permissions,
            "tenant_id": wanted_tenant
            or str(existing.get("tenant_id") or tenants.DEFAULT_TENANT_ID),
            "mail": "审批结果邮件已转入后台发送",
        },
    )
    return _user_view(updated)


@router.post("/users/{username}/reject")
async def reject_user(
    username: str,
    payload: ApprovalRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
) -> Dict[str, Any]:
    """拒绝一条注册申请。

    账号保留在库里（状态 rejected）而不是直接删掉：这样用户名不会被别人
    重新抢注，管理员事后也能看出「这个人申请过、被拒了」。
    """
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    if existing.get("status", store.STATUS_ACTIVE) == store.STATUS_REJECTED:
        raise HTTPException(status_code=409, detail=f"用户 {username} 已被拒绝过")
    # 拒绝 = 把账号按在门外，对更强的账号同样是越权
    await security.ensure_can_manage_account(user, existing)

    updated = await store.update_user(username, status=store.STATUS_REJECTED)
    if not updated:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")

    reason = (payload.reason or "").strip()
    background_tasks.add_task(
        _notify_decision_bg, updated, "reject", "", reason, request
    )

    await security.audit(
        request, user, "user.reject", target=username,
        detail={"reason": reason, "mail": "审批结果邮件已转入后台发送"},
    )
    return _user_view(updated)


@router.delete("/users/{username}")
async def delete_user(
    username: str,
    request: Request,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("users.manage", "tenant.member.manage")
    ),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    existing = await store.get_user(username)
    if not existing:
        raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")
    # 删号比改密更彻底：被委派者不能删掉比自己权限高的账号
    await security.ensure_can_manage_account(user, existing)

    if existing["username"] == user["username"]:
        raise HTTPException(status_code=409, detail="不能删除当前登录的账号")

    if existing["role"] == "admin" and await store.count_admins() <= 1:
        raise HTTPException(status_code=409, detail="不能删除最后一个管理员账号")

    await store.delete_user(username)
    # 归属行必须一起清：留着指向已删除账号的记录，各处解析都会退化成「没有归属」
    # 或「归属无效」，而这两种情况在不同读路径上的兜底并不一致（见
    # ownership.forget_user 的说明）。清掉之后资源变无主，由管理员重新指派。
    owners_removed = await ownership.forget_user(username)
    # 派生数据按各自的语义收尾（见两个函数的说明）：
    #   * 告警规则转无主 —— 监控不能因删号出现真空，评估时归第一个管理员；
    #   * 穿透规则直接删 —— 它是活的公网通道，账号没了没有保留的理由。
    rules_detached = await alerting.detach_owner(username)
    frp_dropped = await frp.drop_rules_of(username)
    await security.audit(
        request, user, "user.delete", target=username,
        detail={
            "owners_removed": owners_removed,
            "alert_rules_detached": rules_detached,
            "frp_rules_dropped": frp_dropped,
        },
    )
    return {
        "deleted": True,
        "username": username,
        "owners_removed": owners_removed,
        "alert_rules_detached": rules_detached,
        "frp_rules_dropped": frp_dropped,
    }
