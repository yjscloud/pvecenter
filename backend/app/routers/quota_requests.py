"""额度申请与审批（P2-2）。

* 用户提交：只能给自己提，租户取 principal；提交后给**本租户审批人 + 全部超管**
  写站内消息并发提醒邮件（后台任务，通知失败不影响申请本身）；
* 列表：超管全量；租户管理员本租户；普通用户只看自己；
* 审批：超管或本租户持有 `tenant.quota.manage` / `users.manage` /
  `settings.manage` 的账号；通过后立即写用户额度；
* 不能批自己的申请（超管例外，但审计标 `self_approval`）；拒绝必须填理由。

租户管理员停用 / 离职时申请不会卡死：超管的列表包含全部 pending，可直接审批
（等价于自动转超管，不需要额外的转交任务）；这种兜底审批在审计里标
``fallback=true``，事后能区分「本租户管理员批的」与「超管代批的」。
"""
from __future__ import annotations

import html as html_lib
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from .. import (
    i18n,
    mailer,
    notifications,
    panel_url,
    prefs,
    quota,
    quota_requests,
    security,
    store,
    tenants,
)
from ..schemas import QuotaDecisionIn, QuotaRequestIn

router = APIRouter(prefix="/api", tags=["quota-requests"])

logger = logging.getLogger(__name__)

#: 「谁能审批这张单」的权限集合，必须与 decide 的 ``require_any_permission``
#: 完全一致：少一个就会出现「能批的人收不到通知」。
APPROVER_PERMISSIONS = ("tenant.quota.manage", "users.manage", "settings.manage")

#: 站内消息里点「查看相关资源」的落点。工作台（/dashboard）已经内置了额度申请
#: 待办列表，能一步通过 / 拒绝；跳到租户管理还得再点一次「额度审批」。
APPROVAL_LINK = "/dashboard"


async def _fallback_approval(row: Dict[str, Any], user: Dict[str, Any]) -> bool:
    """这次审批是不是「审批人不可用、由超管兜底」。

    只影响审计里的一枚标记：超管列表本来就包含全部 pending，不需要真的建一条
    转交记录；但事后复盘要能回答「这条申请本来该由本租户管理员批，为什么是他批的」。
    """
    if not security.is_admin(user):
        return False
    tenant_id = str(row.get("tenant_id") or "")
    if not tenant_id:
        return False
    for member in await store.list_users(tenant_id=tenant_id):
        if str(member.get("role") or "") != security.TENANT_ADMIN_ROLE:
            continue
        if not member.get("enabled", True):
            continue
        if str(member.get("status") or store.STATUS_ACTIVE) != store.STATUS_ACTIVE:
            continue
        return False
    return True


def _usable(member: Dict[str, Any]) -> bool:
    """账号现在还能不能干活（启用 + 已审批通过）。"""
    if not member.get("enabled", True):
        return False
    return str(member.get("status") or store.STATUS_ACTIVE) == store.STATUS_ACTIVE


def _can_approve(member: Dict[str, Any]) -> bool:
    return security.is_tenant_admin(member) or any(
        security.has_user_permission(member, perm) for perm in APPROVER_PERMISSIONS
    )


async def _approvers(tenant_id: str, applicant: str) -> List[Dict[str, Any]]:
    """这张申请该推给谁：所有**批得了**这张单的人，除申请人以外。

    两类收件人：

    * 本租户内当前能审批的账号（``tenant_admin`` 或持审批权限的自定义角色）；
    * **全部超管**，不管他在哪个租户 —— ``decide`` 对超管不校验租户，他们本来
      就看得见、批得了任何一张 pending 单。此前只在「本租户找不到审批人」时才
      回落给超管，于是「租户里有管理员、平台超管也想盯一下」的组合下超管一条都
      收不到：明明点得动审批，铃铛里却没有待办。

    申请人自己排除掉 —— 普通账号审批自己的申请会被 decide 直接 403，推给他只是
    多一条点进去就报错的未读（超管自批是允许的，这种「自己给自己发提醒」也仍按
    申请人排除，避免自己催自己）。
    """
    try:
        members = await store.list_users(tenant_id=tenant_id)
    except Exception:  # noqa: BLE001 - 读不到成员不该让申请提交失败
        logger.warning("读取租户成员失败，申请通知将只发给超管", exc_info=True)
        members = []

    picked: Dict[str, Dict[str, Any]] = {}
    for member in members:
        username = str(member.get("username") or "")
        if not username or username == applicant:
            continue
        if _usable(member) and _can_approve(member):
            picked[username] = member

    try:
        everyone = await store.list_users()
    except Exception:  # noqa: BLE001
        logger.warning("读取用户列表失败，超管可能收不到申请通知", exc_info=True)
        everyone = []
    for member in everyone:
        username = str(member.get("username") or "")
        if not username or username == applicant or username in picked:
            continue
        if _usable(member) and security.is_admin(member):
            picked[username] = member

    return list(picked.values())


#: 额度分组 / 字段的展示名（中英各一份，写消息时按当前请求语言取一个）。
_GROUP_TEXT = {
    "vm": ("虚拟机", "VMs"),
    "ct": ("容器", "Containers"),
    "snapshot": ("快照", "Snapshots"),
    "ip": ("独立 IP", "IP addresses"),
}
_FIELD_TEXT = {
    "count": ("数量", "count"),
    "cores": ("CPU", "CPU"),
    "memory_mb": ("内存", "memory"),
    "disk_gb": ("磁盘", "disk"),
    "max_cores": ("单台 CPU", "CPU per guest"),
    "max_memory_mb": ("单台内存", "memory per guest"),
    "max_disk_gb": ("单台磁盘", "disk per guest"),
    "per_guest": ("单台快照数", "snapshots per guest"),
}
#: ``count`` 的单位随分组变：机器论台，快照 / IP 论个。
_COUNT_UNIT = {"vm": "台", "ct": "台", "snapshot": "个", "ip": "个"}


def _format_value(group: str, field: str, value: Any) -> str:
    """把一个额度数字写成「8 核 / 32 GB / 2 台」这样的可读值。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if field in ("memory_mb", "max_memory_mb"):
        return f"{number / 1024:g} GB"
    if field in ("disk_gb", "max_disk_gb"):
        return f"{number:g} GB"
    if field in ("cores", "max_cores"):
        return f"{number:g} " + i18n.pick("核", "core(s)")
    if field == "count":
        return f"{number:g} " + i18n.pick(_COUNT_UNIT.get(group, "个"), "item(s)")
    if field == "per_guest":
        return f"{number:g} " + i18n.pick("个", "item(s)")
    return f"{number:g}"


def _quota_lines(limits: Dict[str, Any]) -> List[str]:
    """把一份申请额度整理成「一行一个分组、只列填了的项」。

    留空 = 不限制、0 = 禁止，这两个语义在审批时最容易被看反，所以线条里只出现
    申请人**明确填了**的值；整组留空就不出现，而不是写一行「全部不限」。
    """
    lines: List[str] = []
    for group, fields in quota.LIMIT_GROUPS.items():
        values = limits.get(group) or {}
        if not isinstance(values, dict):
            continue
        parts: List[str] = []
        for field in fields:
            value = values.get(field)
            if value is None or value == "":
                continue
            label = _FIELD_TEXT.get(field, (field, field))
            parts.append(
                f"{i18n.pick(label[0], label[1])} {_format_value(group, field, value)}"
            )
        if not parts:
            continue
        name = _GROUP_TEXT.get(group, (group, group))
        lines.append(f"{i18n.pick(name[0], name[1])}：" + " · ".join(parts))
    return lines


def _format_limit(group: str, field: str, value: Any) -> str:
    """额度值 → 可读文案；``None`` 是「不限制」，不能写成 0。"""
    if value is None:
        return i18n.pick("不限", "unlimited")
    return _format_value(group, field, value)


def _delta_lines(row: Dict[str, Any]) -> List[str]:
    """增量申请 → 「虚拟机：数量 +2 台（5 台 → 7 台）」。

    带箭头是刻意的：审批人既要知道这次多给多少，也要一眼看到加完是多少。
    基准取提交时的生效额度，目标优先取 ``result``（审批时按最新额度重算后的
    真实结果），没有就回落提交时的预览 ``quota``。
    """
    delta = row.get("delta") or {}
    base = row.get("base") or {}
    target = row.get("result") or row.get("quota") or {}
    if not isinstance(delta, dict):
        return []
    lines: List[str] = []
    for group, fields in quota.LIMIT_GROUPS.items():
        section = delta.get(group)
        if not isinstance(section, dict):
            continue
        parts: List[str] = []
        for field in fields:
            increment = section.get(field)
            if increment is None or increment == "":
                continue
            try:
                inc_value = int(increment)
            except (TypeError, ValueError):
                continue
            if inc_value <= 0:
                continue
            before = (base.get(group) or {}).get(field)
            after = (target.get(group) or {}).get(field)
            label = _FIELD_TEXT.get(field, (field, field))
            arrow = i18n.pick(
                f"（{_format_limit(group, field, before)} → {_format_limit(group, field, after)}）",
                f" ({_format_limit(group, field, before)} → {_format_limit(group, field, after)})",
            )
            parts.append(
                f"{i18n.pick(label[0], label[1])}"
                f" +{_format_value(group, field, inc_value)}{arrow}"
            )
        if not parts:
            continue
        name = _GROUP_TEXT.get(group, (group, group))
        lines.append(f"{i18n.pick(name[0], name[1])}：" + " · ".join(parts))
    return lines


async def _notify_approvers(
    row: Dict[str, Any], request: Request, applicant: str
) -> None:
    """申请落库后提醒审批人：站内消息（每个审批人一条）+ 邮件（尽力而为）。

    这两步都**不在关键路径上**：站内消息写失败、SMTP 不可达，都不能让「提交申请」
    本身失败 —— 申请已经在库里了，前端拿到 500 只会让人重提一遍，凭空多出重复单。
    每个收件人单独 try/except，一个人失败不影响其他人。
    """
    tenant_id = str(row.get("tenant_id") or "")
    approvers = await _approvers(tenant_id, applicant)
    if not approvers:
        logger.info("额度申请没有可用的审批人可通知：%s", tenant_id)
        return

    tenant_name = ""
    try:
        tenant = await tenants.get_tenant(tenant_id)
        tenant_name = str((tenant or {}).get("name") or "")
    except Exception:  # noqa: BLE001 - 只是消息里的一行展示
        tenant_name = ""

    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(row.get("created") or 0)))
    reason = str(row.get("reason") or "").strip()
    is_delta = str(row.get("mode") or "") == quota_requests.MODE_DELTA
    quota_lines = _delta_lines(row) if is_delta else _quota_lines(row.get("quota") or {})

    title = i18n.pick(
        f"[额度申请] {applicant} 申请调整额度",
        f"[Quota request] {applicant} requested a quota change",
    )
    lines = [
        i18n.pick(f"申请人：{applicant}", f"Applicant: {applicant}"),
        i18n.pick(
            f"租户：{tenant_name or tenant_id}",
            f"Tenant: {tenant_name or tenant_id}",
        ),
        i18n.pick(f"提交时间：{when}", f"Submitted: {when}"),
    ]
    if reason:
        lines.append(i18n.pick(f"申请原因：{reason}", f"Reason: {reason}"))
    if quota_lines:
        lines.append("")
        lines.append(
            i18n.pick("申请增量：", "Requested increase:")
            if is_delta
            else i18n.pick("申请额度：", "Requested quota:")
        )
        lines.extend(f"  {line}" for line in quota_lines)
        if is_delta:
            lines.append(i18n.pick("  其余项保持不变。", "  Everything else stays unchanged."))
    lines += [
        "",
        i18n.pick(
            "可在「运行总览 → 工作台」的「额度申请待审批」中直接通过或拒绝。",
            "Approve or decline it under Dashboard → Workbench → pending quota requests.",
        ),
    ]
    body = "\n".join(lines)

    for member in approvers:
        try:
            await notifications.push(
                str(member.get("username") or ""),
                title=title,
                body=body,
                link=APPROVAL_LINK,
                kind="quota_request",
                level="warning",
            )
        except Exception:  # noqa: BLE001 - 单个收件人失败不影响其它人
            logger.warning("推送额度申请站内消息失败", exc_info=True)

    await _mail_approvers(approvers, title, body, request)


async def _mail_approvers(
    approvers: List[Dict[str, Any]],
    subject: str,
    body: str,
    request: Request,
) -> None:
    """给审批人发一封申请提醒邮件；失败只记日志。

    收件人优先用审批人账号里填的邮箱（他们才是要处理这张单的人），一个都没填时
    才回落到「邮件通知」里的管理员收件地址 —— 后者是运维配的总机箱，不是精确
    收件人，但总比整封不发好。
    """
    try:
        cfg = await mailer.load_mail()
        if not mailer.is_configured(cfg):
            logger.info("额度申请邮件通知未配置，已跳过")
            return
        targets: List[str] = []
        for member in approvers:
            email = str(member.get("email") or "").strip()
            if email and email not in targets:
                targets.append(email)
        if not targets:
            targets = await mailer.admin_recipients()
        if not targets:
            logger.info("额度申请没有可用的邮件收件地址，已跳过")
            return

        url = await panel_url.resolve(request)
        footer = f"{url}{APPROVAL_LINK}" if url else ""
        # 申请原因 / 用户名都是用户输入，进 HTML 前必须转义
        html = mailer.wrap_html(
            html_lib.escape(subject),
            [html_lib.escape(line) for line in body.split("\n")],
            html_lib.escape(footer),
        )
        ok, detail = await mailer.send_mail(targets, subject, body, html=html)
        if ok:
            logger.info("额度申请提醒邮件已发送：%s（%s）", targets, detail)
        else:
            logger.info("额度申请邮件未发送：%s", detail)
    except Exception:  # noqa: BLE001 - 邮件失败不能影响申请提交
        logger.warning("发送额度申请邮件失败", exc_info=True)


def _applicant_link(row: Dict[str, Any]) -> str:
    """申请人点开结果通知后该去哪看额度。

    额度胶囊在虚拟机 / 容器列表顶部；只申请了容器额度就落到 ``/lxc``，其余
    （含被拒绝、或两类都申请）一律去 ``/vms`` —— 两边都有同一颗额度入口。
    """
    quota = row.get("quota") or {}
    vm = quota.get("vm") or {}
    ct = quota.get("ct") or {}
    vm_set = isinstance(vm, dict) and any(value is not None for value in vm.values())
    ct_set = isinstance(ct, dict) and any(value is not None for value in ct.values())
    return "/lxc" if ct_set and not vm_set else "/vms"


async def _notify_applicant(
    row: Dict[str, Any], request: Request, approved: bool, note: str
) -> None:
    """审批结果通知申请人：站内消息必发，邮件尽力而为。

    这条通知是「审批到底有没有生效」的唯一闭环：此前审批完什么都不发，申请人
    只能自己猜要不要刷新；通过的是哪一份申请、生效了哪些数字，也无从核对。
    正文里逐项列出实际生效的额度，和页面上的读数对不上时能立刻发现。

    与提交时的审批人通知一样，全部失败只记日志，绝不影响已经完成的审批。
    """
    username = str(row.get("username") or "")
    if not username:
        return
    account = await store.get_user(username)
    if not account:
        logger.info("额度申请 %s 的申请人已不存在，跳过结果通知", row.get("id"))
        return

    approver = str(row.get("decided_by") or "")
    link = _applicant_link(row)
    lang = i18n.DEFAULT_LANG
    try:
        lang = await prefs.get(username, prefs.PREF_LANGUAGE, i18n.DEFAULT_LANG)
    except Exception:  # noqa: BLE001 - 语言读不到就用默认，不能因此漏通知
        logger.warning("读取申请人语言失败，按默认语言通知", exc_info=True)

    with i18n.use_language(lang):
        is_delta = str(row.get("mode") or "") == quota_requests.MODE_DELTA
        quota_lines = (
            _delta_lines(row)
            if is_delta
            else _quota_lines(row.get("quota") or {})
        ) or [i18n.pick("所有项不限制", "No limits on any item")]
        if approved:
            title = i18n.pick("[额度申请] 已通过", "[Quota request] Approved")
            lead = i18n.pick(
                "你的额度申请已通过，新的额度已生效。",
                "Your quota request was approved and the new quota is now in effect.",
            )
            quota_heading = (
                i18n.pick("生效增量：", "Applied increase:")
                if is_delta
                else i18n.pick("生效额度：", "Applied quota:")
            )
        else:
            title = i18n.pick("[额度申请] 未通过", "[Quota request] Declined")
            lead = i18n.pick(
                "你的额度申请未通过。",
                "Your quota request was declined.",
            )
            quota_heading = (
                i18n.pick("申请的增量：", "Requested increase:")
                if is_delta
                else i18n.pick("申请的额度：", "Requested quota:")
            )

        lines = [lead]
        if quota_lines:
            lines += ["", quota_heading, *quota_lines]
        if is_delta:
            lines.append(
                i18n.pick(
                    "其余项保持不变。",
                    "Everything else stays unchanged.",
                )
            )
        if approver:
            lines.append(i18n.pick(f"审批人：{approver}", f"Approver: {approver}"))
        if note:
            lines.append(
                i18n.pick(f"备注：{note}", f"Note: {note}")
                if approved
                else i18n.pick(f"拒绝理由：{note}", f"Reason: {note}")
            )
        lines += [
            "",
            i18n.pick(
                "可在虚拟机 / 容器列表顶部查看当前额度。",
                "Check your current quota at the top of the VM / container list.",
            ),
        ]
        body = "\n".join(lines)

        try:
            await notifications.push(
                username,
                title=title,
                body=body,
                link=link,
                kind="quota_decision",
                level="success" if approved else "danger",
            )
        except Exception:  # noqa: BLE001 - 站内消息失败不影响邮件/审批结果
            logger.warning("推送额度审批结果站内消息失败", exc_info=True)

        try:
            email = str(account.get("email") or "").strip()
            cfg = await mailer.load_mail()
            if not email or not mailer.is_configured(cfg):
                logger.info("额度审批结果邮件未发送：申请人未填邮箱或 SMTP 未配置")
                return
            url = await panel_url.resolve(request)
            subject, text, html = mailer.quota_decision_mail(
                username,
                approved,
                quota_lines,
                approver,
                note,
                f"{url}{link}" if url else "",
            )
            ok, detail = await mailer.send_mail(email, subject, text, html=html)
            if ok:
                logger.info("额度审批结果邮件已发送：%s（%s）", email, detail)
            else:
                logger.info("额度审批结果邮件未发送：%s", detail)
        except Exception:  # noqa: BLE001 - 邮件失败不能影响审批结果
            logger.warning("发送额度审批结果邮件失败", exc_info=True)


def _limit_label(group: str, field: str) -> str:
    """错误提示里的「虚拟机·数量」这类可读名。"""
    group_text = _GROUP_TEXT.get(group, (group, group))
    field_text = _FIELD_TEXT.get(field, (field, field))
    return i18n.pick(
        f"{group_text[0]}·{field_text[0]}", f"{group_text[1]}·{field_text[1]}"
    )


@router.post("/quota/requests")
async def create_quota_request(
    payload: QuotaRequestIn,
    request: Request,
    background: BackgroundTasks,
    user: Dict[str, Any] = Depends(security.get_current_user),
) -> Dict[str, Any]:
    tenant_id = security.tenant_of(user)
    if await tenants.status_of(tenant_id) != tenants.STATUS_ACTIVE:
        raise HTTPException(status_code=403, detail="所属租户已停用，无法提交申请")
    applicant = str(user.get("username") or "")
    mode = quota_requests.MODE_ABSOLUTE
    delta: Optional[Dict[str, Any]] = None
    base: Optional[Dict[str, Any]] = None

    if payload.delta is not None:
        # 增量申请：提交时算一份预览目标，供列表 / 通知展示；真正的写入值在审批
        # 时按当时的生效额度重算（见 quota_requests._target_limits）。
        delta = payload.delta.model_dump()
        base, _source = await quota.effective_limits(
            applicant, str(user.get("role") or ""), tenant_id
        )
        limits, applied, ignored = quota.add_delta(base, delta)
        if ignored:
            names = "、".join(_limit_label(group, field) for group, field in ignored)
            raise HTTPException(
                status_code=400,
                detail=i18n.pick(
                    f"以下项目当前不受限制，无需申请增量：{names}",
                    f"These items are already unlimited; remove them from the request: {names}",
                ),
            )
        if not applied:
            raise HTTPException(
                status_code=400,
                detail=i18n.pick(
                    "请至少填写一项需要增加的额度",
                    "Enter at least one quota increase",
                ),
            )
        mode = quota_requests.MODE_DELTA
    else:
        limits = payload.quota.model_dump()  # type: ignore[union-attr]

    row = await quota_requests.create(
        applicant,
        tenant_id,
        limits,
        payload.reason,
        mode=mode,
        delta=delta,
        base=base,
    )
    await security.audit(
        request,
        user,
        "quota.request",
        target=str(row.get("id") or ""),
        detail={
            "tenant_id": tenant_id,
            "reason": payload.reason,
            "mode": mode,
            "delta": delta,
            "quota": limits,
        },
    )
    # 提醒审批人：放后台做，SMTP 慢 / 不可达时不会把「提交申请」一起拖住
    # （申请已经落库，前端没必要为了一封邮件多等十秒）。同时给申请人自己
    # 留一条「已提交」回执，消息中心里能看到这次申请。
    background.add_task(_notify_approvers, row, request, applicant)
    background.add_task(_confirm_applicant, row)
    return row


async def _confirm_applicant(row: Dict[str, Any]) -> None:
    """给申请人一条「已提交」回执，落在消息中心。

    审批人那边有 ``quota_request`` 待办；申请人自己也应该在消息中心看到回执 ——
    否则「到底提交成功没有」只靠页面上的 Toast，关掉就没了，事后也无从回看。
    这是纯站内消息，不发邮件（申请人刚在页面上操作过，邮件留给审批结果）。
    """
    username = str(row.get("username") or "")
    if not username:
        return
    lang = i18n.DEFAULT_LANG
    try:
        lang = await prefs.get(username, prefs.PREF_LANGUAGE, i18n.DEFAULT_LANG)
    except Exception:  # noqa: BLE001 - 语言读不到就用默认，不能因此漏回执
        logger.warning("读取申请人语言失败，按默认语言写回执", exc_info=True)

    with i18n.use_language(lang):
        is_delta = str(row.get("mode") or "") == quota_requests.MODE_DELTA
        quota_lines = (
            _delta_lines(row)
            if is_delta
            else _quota_lines(row.get("quota") or {})
        ) or [i18n.pick("所有项不限制", "No limits on any item")]
        lines = [
            i18n.pick(
                "你的额度调整申请已提交，正在等待审批。",
                "Your quota adjustment request was submitted and is awaiting approval.",
            ),
            "",
            i18n.pick("申请增量：", "Requested increase:")
            if is_delta
            else i18n.pick("申请额度：", "Requested quota:"),
            *quota_lines,
        ]
        if is_delta:
            lines.append(i18n.pick("其余项保持不变。", "Everything else stays unchanged."))
        reason = str(row.get("reason") or "").strip()
        if reason:
            lines.append(i18n.pick(f"申请原因：{reason}", f"Reason: {reason}"))
        lines += [
            "",
            i18n.pick(
                "审批结果会通过消息中心通知你。",
                "You will be notified of the decision in the message center.",
            ),
        ]
        try:
            await notifications.push(
                username,
                title=i18n.pick("[额度申请] 已提交", "[Quota request] Submitted"),
                body="\n".join(lines),
                link=_applicant_link(row),
                kind="quota_request_sent",
                level="info",
            )
        except Exception:  # noqa: BLE001 - 回执失败不影响申请本身
            logger.warning("推送额度申请回执失败", exc_info=True)


async def _attach_tenant_names(items: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """给每条申请补上租户中文名。

    列表里原本只有 ``tenant_id``（``internal_user`` 这类 slug），审批人看不出
    是哪个租户；租户名在 ``panel_tenants.name`` 里，一次查出全部再按 id 映射，
    比逐条查更省，也避免 100 条列表打出 100 次查询。查不到（已删除 / 旧库）就
    留空，前端回落到 id，不让一次名称补全失败把整张列表打挂。
    """
    if not items:
        return items
    try:
        names = {
            str(item.get("id") or ""): str(item.get("name") or "")
            for item in await tenants.list_tenants()
        }
    except Exception:  # noqa: BLE001 - 名称只是展示，读不到不影响申请数据
        logger.warning("读取租户名称失败，列表将回落为租户 id", exc_info=True)
        return items
    for item in items:
        item["tenant_name"] = names.get(str(item.get("tenant_id") or ""), "")
    return items


@router.get("/quota/requests")
async def list_quota_requests(
    status: Optional[str] = Query(default=None, pattern="^(pending|approved|rejected)$"),
    user: Dict[str, Any] = Depends(security.get_current_user),
) -> Dict[str, Any]:
    if security.is_admin(user):
        items = await quota_requests.list_requests(status=status)
    elif (
        security.is_tenant_admin(user)
        or security.has_user_permission(user, "tenant.quota.manage")
        or security.has_user_permission(user, "users.manage")
        or security.has_user_permission(user, "settings.manage")
    ):
        # 收件口径必须与 decide 的权限一致：审批接口放行 users.manage /
        # settings.manage，列表却只认 tenant.quota.manage 的话，这类账号会出现
        # 「能批，但看不到待批列表」—— 通知里点了也只会看到空的。
        items = await quota_requests.list_requests(
            tenant_id=security.tenant_of(user), status=status
        )
    else:
        items = await quota_requests.list_requests(
            username=str(user.get("username") or ""), status=status
        )
    return {"items": await _attach_tenant_names(items)}


@router.post("/quota/requests/{req_id}/decide")
async def decide_quota_request(
    req_id: str,
    payload: QuotaDecisionIn,
    request: Request,
    background: BackgroundTasks,
    user: Dict[str, Any] = Depends(
        security.require_any_permission(
            "tenant.quota.manage", "users.manage", "settings.manage"
        )
    ),
) -> Dict[str, Any]:
    row = await quota_requests.get(req_id)
    if row is None:
        raise HTTPException(status_code=404, detail="申请不存在")
    if not security.is_admin(user):
        if security.tenant_of(user) != str(row.get("tenant_id") or ""):
            # 404：不确认别的租户有没有这条申请
            raise HTTPException(status_code=404, detail="申请不存在")
        # 四眼原则：审批人不能批自己的申请。超管是兜底角色，允许自批，但审计
        # 会单独标记（见下面的 self_approval），事后能查出来。
        if str(row.get("username") or "") == str(user.get("username") or ""):
            raise HTTPException(status_code=403, detail="不能审批自己的额度申请")
    if row.get("status") != quota_requests.STATUS_PENDING:
        raise HTTPException(status_code=409, detail="该申请已经处理过")
    # 拒绝必须给理由：额度被拒却不知道「差在哪一项、下一步怎么办」，申请人只能
    # 反复重提。通过时理由可选（备注用途）。
    note = str(payload.note or "").strip()
    if not payload.approve and not note:
        raise HTTPException(status_code=400, detail="拒绝申请时必须填写理由")

    try:
        decided = await quota_requests.decide(
            req_id,
            approver=str(user.get("username") or ""),
            approve=bool(payload.approve),
            note=note,
        )
    except Exception as exc:  # noqa: BLE001 - 额度写入失败已回滚为 pending
        logger.exception("审批额度申请 %s 失败", req_id)
        raise HTTPException(
            status_code=500,
            detail="额度写入失败，申请已退回待审批，可以重试",
        ) from exc
    if decided is None:
        raise HTTPException(status_code=409, detail="该申请已经处理过")
    await security.audit(
        request,
        user,
        "quota.request.decide",
        target=req_id,
        detail={
            "approve": bool(payload.approve),
            "username": decided.get("username"),
            "tenant_id": decided.get("tenant_id"),
            "note": note or None,
            "mode": decided.get("mode"),
            "delta": decided.get("delta"),
            "result": decided.get("result"),
            "self_approval": bool(
                str(decided.get("username") or "") == str(user.get("username") or "")
            ),
            "fallback": await _fallback_approval(decided, user),
        },
    )
    # 通知申请人：结果、实际生效的额度、审批人与备注。放后台，SMTP 慢不拖审批。
    background.add_task(_notify_applicant, decided, request, bool(payload.approve), note)
    return decided
