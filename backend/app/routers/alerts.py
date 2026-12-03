"""监控告警接口：规则、飞书配置、历史与手动检测。

告警配置按用户隔离：规则、通知通道、历史记录各归属到使用它的用户
（规则的 ``username`` 字段）。管理员（``security.visible_owner`` 返回 ``None``）
可见并统计全部用户的规则与历史，普通用户只看得到自己的。
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import alerting, i18n, mailer, security, store

router = APIRouter(prefix="/api/alerts", tags=["alerts"])

ALERT_VIEW = security.require_permission("alert.view")
ALERT_MANAGE = security.require_permission("alert.manage")


def _masked_feishu(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """对外只暴露打码后的 Webhook，明文地址与签名密钥永不回传前端。"""
    webhook = str(cfg.get("webhook") or "")
    secret = str(cfg.get("secret") or "")
    safe = dict(cfg)
    safe["webhook"] = ""
    safe["secret"] = ""
    return {
        "feishu": safe,
        "webhook_set": bool(webhook),
        "webhook_masked": alerting.mask_webhook(webhook),
        "secret_set": bool(secret),
    }


def _masked_hook(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """通用 Webhook 配置对外只说「配没配」，明文地址与签名密钥永不回传。

    字段名刻意与飞书那组（``webhook_set`` / ``webhook_masked``）区分开：
    两者同名会让前端把通用 Webhook 的状态错当成飞书的。
    """
    url = str(cfg.get("webhook") or "")
    secret = str(cfg.get("secret") or "")
    sign_secret = str(cfg.get("sign_secret") or "")
    safe = dict(cfg)
    safe["webhook"] = ""
    safe["secret"] = ""
    safe["sign_secret"] = ""
    return {
        "hook": safe,
        "hook_set": bool(url),
        "hook_masked": alerting.mask_webhook(url),
        "hook_secret_set": bool(secret),
        "hook_sign_secret_set": bool(sign_secret),
    }


def _own(user: Dict[str, Any]) -> str:
    """当前登录用户名：他的规则、通知通道与历史都挂在这个名字下。"""
    return str(user.get("username") or "")


def _localized_notify_sources() -> List[Dict[str, str]]:
    """推送来源开关的名称与说明。

    常量本身保持中文：它同时是审计日志与内部日志的用词（见
    ``alerting.NOTIFY_LABELS``），在这里按请求语言渲染才是对的出口。
    """
    return [
        {
            "id": item["id"],
            "label": i18n.tr(item["label"]),
            "description": i18n.tr(item["description"]),
            # 资源子域带 group，前端据此把父开关与分项收在一组；
            # 其余来源没有该字段，保持原来的平铺。
            "group": item.get("group", ""),
        }
        for item in alerting.NOTIFY_SOURCES
    ]


def _localized_presets() -> Dict[str, Dict[str, str]]:
    """Webhook 请求体预设：只翻译名称，模板本身是 JSON，不能动。"""
    return {
        key: {**preset, "label": i18n.tr(str(preset.get("label") or ""))}
        for key, preset in alerting.WEBHOOK_PRESETS.items()
    }


def _localized_metrics() -> Dict[str, str]:
    """指标名（cpu / mem / …）→ 展示名，前端拿它渲染规则与历史里的指标列。"""
    return {key: i18n.tr(value) for key, value in alerting.METRIC_LABELS.items()}


def _localized_severities() -> List[Dict[str, str]]:
    return [
        {"id": severity, "label": i18n.tr(alerting.SEVERITY_LABELS[severity])}
        for severity in alerting.SEVERITIES
    ]


def _rule_override_diff(
    before: List[Dict[str, Any]], after: List[Dict[str, Any]], username: str
) -> List[Dict[str, Any]]:
    """规则保存时真正变化的「通知相关」字段。

    以前审计只记「保存了 N 条」——出问题时回答不了「谁把这条规则的邮件关了」。
    这里按规则给出 before→after，内容只包含开关/级别/静默/模板引用，**不记模板
    正文**（可能含业务信息），也不记 Webhook 地址/密钥。
    """
    old = {
        str(rule.get("id")): rule
        for rule in before
        if alerting.owner_of(rule) == username
    }
    changes: List[Dict[str, Any]] = []
    for rule in after:
        if alerting.owner_of(rule) != username:
            continue
        rid = str(rule.get("id"))
        previous = old.get(rid)
        if previous is None:
            changes.append({"rule": str(rule.get("name") or rid), "created": True})
            continue
        item: Dict[str, Any] = {}
        old_channels = alerting.normalise_rule_channels(previous.get("channels"))
        new_channels = alerting.normalise_rule_channels(rule.get("channels"))
        channel_diff = {
            channel: f"{old_channels[channel]}->{new_channels[channel]}"
            for channel in alerting.RULE_CHANNELS
            if old_channels[channel] != new_channels[channel]
        }
        if channel_diff:
            item["channels"] = channel_diff
        for field in (
            "severity",
            "silence_until",
            "maintenance",
            "template_id",
        ):
            if previous.get(field) != rule.get(field):
                item[field] = {"before": previous.get(field), "after": rule.get(field)}
        old_tpl = alerting.normalise_rule_template(previous.get("template"))
        new_tpl = alerting.normalise_rule_template(rule.get("template"))
        if old_tpl != new_tpl:
            item["template"] = {
                "before_enabled": old_tpl["enabled"],
                "after_enabled": new_tpl["enabled"],
                "changed": True,
            }
        if item:
            changes.append({"rule": str(rule.get("name") or rid), **item})
    # 审计是给人看的，不是数据备份：最多列 20 条变化，其余用数量交代
    return changes[:20]


def _localized_history(
    rows: List[Dict[str, Any]], *, include_message: bool = False
) -> List[Dict[str, Any]]:
    """历史行的 ``detail`` 是投递结果文本。

    它在写入时就被拼成了整句（「飞书：已发送；邮件：SMTP 未配置」），这里再兜
    一次翻译：整句能命中译表的（如「已发送」「告警通知已停用，仅记录」）跟着
    界面语言走，命中不了的（含网关返回的动态原因）原样保留 —— 宁可露中文细节，
    也不要吞掉失败原因。

    ``message`` 是当时发出的告警正文，可能很长（自定义模板上限 4000 字）。
    总览接口不带它，只在 :func:`get_history_record` 取单条时下发，避免每轮
    轮询都把几十条正文一起重传。
    """
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = {**row, "detail": i18n.tr(str(row.get("detail") or ""))}
        if not include_message:
            item.pop("message", None)
        out.append(item)
    return out


@router.get("")
async def get_alerts(
    q: str = Query(default="", max_length=128),
    tenant_id: str = Query(
        default="", max_length=64, description="按租户筛选（仅管理员生效）"
    ),
    user: Dict[str, Any] = Depends(ALERT_VIEW),
) -> Dict[str, Any]:
    """告警总览。``q`` 同时匹配对象名称与规则名称（一个搜索框，不必先选字段）。"""
    owners = await security.visible_owners(user)
    scope = owners
    # 管理员选了租户就收窄成该租户成员；空租户 / 不存在的租户得到空集合，
    # alerting 的 _owner_sql 与 ownership.sees 都把空集合当「什么都看不到」
    # （不会退化成不限制）。非管理员传参无效，仍按自身范围。
    tenant_scope = await security.tenant_member_scope(user, tenant_id)
    if tenant_scope is not None:
        scope = frozenset(tenant_scope)
    # 通知通道永远是自己那一份，不做汇总
    feishu = await alerting.load_feishu(_own(user))
    email = await alerting.load_alert_email(_own(user))
    hook = await alerting.load_webhook(_own(user))
    template = await alerting.load_alert_template(_own(user))
    return {
        **_masked_feishu(feishu),
        **_masked_hook(hook),
        # 预设模板与可用占位符随配置一起给前端：让用户「一键填企微/钉钉/Slack」
        # 而不是对着空文本框猜 JSON 怎么写
        "hook_presets": _localized_presets(),
        "hook_placeholders": alerting.WEBHOOK_PLACEHOLDERS,
        "email": email,
        # 邮件要能发出去得先有全局 SMTP；没有就把状态一起回给前端，
        # 界面上直接提示「去设置页配置 SMTP」，而不是让用户猜为什么收不到
        "mail_ready": mailer.is_configured(await mailer.load_mail()),
        "account_email": (await store.get_user(_own(user)) or {}).get("email") or "",
        "template": template,
        "template_placeholders": alerting.ALERT_TEMPLATE_PLACEHOLDERS,
        # 内置文案（双语）：模板页在字段留空时直接预览它，切界面语言也不用重拉
        "template_builtin": alerting.builtin_catalog(),
        "rules": alerting.visible_rules(await alerting.load_rules(), scope),
        "history": _localized_history(await alerting.history(80, scope, q=q)),
        # 此刻还没恢复的告警。与 history 的区别：history 是「发生过什么」，
        # 这里是「还有几件事没解决」—— 首页工作台的待办数量以它为准。
        "active": await alerting.visible_active(scope),
        "metrics": _localized_metrics(),
        # 规则级通知覆盖：总开关（管理员可回滚）、本人级别路由、本人命名模板库。
        # 模板库只返回**自己**那一份：规则引用的是规则所有者的库，管理员查看
        # 别人的规则时也无法解析别人的库名，界面上会显示为「已引用的模板」。
        "rule_overrides_enabled": await alerting.load_rule_overrides(),
        "severity_levels": _localized_severities(),
        "severity_routing": await alerting.load_severity_routing(_own(user)),
        "template_library": await alerting.load_template_library(_own(user)),
        # 规则列表的自定义顺序：只对本人生效，管理员看到的「全部规则」也按
        # 自己的偏好排；前端按 id 应用，缺失的规则保持服务端顺序。
        "rule_order": await alerting.load_rule_order(_own(user)),
        # 推送来源开关是**全局**（跨用户）设置，读取不设门槛 —— 每个能看告警页的
        # 人都该知道「现在这类告警是被关掉的」，否则会误以为系统没告警能力。
        # 改是管理员权限，见 PUT /notify-sources。
        "notify_sources": _localized_notify_sources(),
        "notify_enabled": await alerting.load_notify_sources(),
        "own_username": _own(user),
        # 看「是不是管理员」而不是「范围是否被租户收窄」：管理员按租户筛选后
        # scope 变成集合，但节点下拉、通知开关这些管理能力不该跟着消失。
        "is_admin": owners is None,
        # 能不能改（规则 / 通道 / 模板 / 手动检测）。界面上必须据此决定「配不配
        # 得动」：新建账号的默认角色是 viewer，只有 alert.view。以前前端不看这个
        # 标志，规则编辑器照样可以点、可以加行，但保存时后端 403 —— 用户以为规则
        # 配好了，实际一条都没落库，于是「给新账号配的告警规则不生效」。
        "can_manage": security.has_user_permission(user, "alert.manage"),
    }


@router.put("/notify-sources")
async def save_notify_sources(
    payload: Dict[str, Any],
    request: Request,
    # 面板级的推送策略（走哪些来源），与「系统设置」同一档。
    # 原先用 require_admin()（= users.manage），会把用户管理权限顺带当成面板管理员。
    user: Dict[str, Any] = Depends(security.require_permission("settings.manage")),
) -> Dict[str, Any]:
    """保存「哪些来源允许推送告警」。

    管的是**推送**，不是巡检：关掉之后该来源的巡检照跑，但命中的告警**整条丢弃**
    —— 飞书 / 邮件 / 通用 Webhook / 站内消息不再发出，告警历史与首页工作台待办
    里也不会出现（见 alerting.record 与 alerting.push_enabled）。
    用户关这个开关的动机通常就是「别再用这类告警烦我」，留痕会让待处理条数降不
    下去，看起来像开关没生效。

    刻意要管理员而不是 ``alert.manage``：这几个开关是全局的，一关就是**所有人**
    都收不到该类告警。让持有 alert.manage 的普通用户能一键捂掉管理员的告警，
    等于开了一个「先把告警关掉再干活」的后门。
    """
    saved = await alerting.save_notify_sources(payload)
    await security.audit(
        request,
        user,
        "alert.notify_sources",
        "alerts",
        "success",
        "更新告警推送来源开关："
        + "，".join(
            f"{alerting.NOTIFY_LABELS.get(k, k)}={'开' if v else '关'}"
            for k, v in saved.items()
        ),
    )
    return {
        "notify_sources": _localized_notify_sources(),
        "notify_enabled": saved,
    }


@router.put("/rule-overrides")
async def save_rule_overrides(
    payload: Dict[str, Any],
    request: Request,
    # 规则级覆盖一旦出问题需要**整体回滚**，与全局推送策略同一档权限。
    user: Dict[str, Any] = Depends(security.require_permission("settings.manage")),
) -> Dict[str, Any]:
    """规则级通知覆盖的总开关（回滚用）。

    关掉后所有规则退回升级前的行为：渠道只看账号级开关，模板只看用户模板。
    已存的覆盖配置原样保留，重新打开即恢复 —— 回滚不该毁掉用户的配置。
    """
    enabled = await alerting.save_rule_overrides(payload.get("enabled", True))
    await security.audit(
        request,
        user,
        "alert.rule_overrides",
        "alerts",
        "success",
        "规则级通知覆盖：" + ("启用" if enabled else "停用（回滚）"),
    )
    return {"rule_overrides_enabled": enabled}


@router.put("/severity-routing")
async def save_severity_routing(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存当前用户的「按级别走哪些渠道」。

    路由只能收窄：规则把它设为 ``on`` 时可以绕过路由，但仍受账号级渠道开关
    约束。默认全部放行，所以升级后行为不变。
    """
    saved = await alerting.save_severity_routing(payload, _own(user))
    await security.audit(
        request,
        user,
        "alert.severity_routing",
        "alerts",
        "success",
        {
            "message": "更新告警级别路由（本人）",
            "routing": saved,
        },
    )
    return {"severity_routing": saved}


@router.put("/template-library")
async def save_template_library(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存当前用户的命名模板库（规则可引用其中一项）。"""
    raw = payload.get("templates") if isinstance(payload, dict) else payload
    saved = await alerting.save_template_library(raw, _own(user))
    await security.audit(
        request,
        user,
        "alert.template_library",
        "alerts",
        "success",
        {
            "message": "更新告警模板库（本人）",
            "count": len(saved),
            "names": [entry["name"] for entry in saved[:20]],
        },
    )
    return {"template_library": saved}


@router.post("/rules/preview")
async def preview_rule(
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """用编辑中的规则预览最终文案（不投递、不落库）。

    复用真实投递的模板合并与渲染函数；``rule`` 里可以带还没保存的模板 / 模板库
    引用，方便「改完立刻看效果」。
    """
    raw = payload.get("rule") if isinstance(payload.get("rule"), dict) else payload
    rule = alerting.normalise_rule(raw, _own(user))
    entry = None
    if rule.get("template_id"):
        library = await alerting.load_template_library(_own(user))
        entry = next(
            (item for item in library if item["id"] == rule["template_id"]), None
        )
    return await alerting.preview_rule_template(
        rule,
        _own(user),
        entry,
        level=str(payload.get("level") or "alarm"),
    )


@router.put("/feishu")
async def save_feishu(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    try:
        cfg = await alerting.save_feishu(payload, _own(user))
    except alerting.FeishuConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request, user, "alert.feishu", "alerts", "success", "更新告警通知配置（本人）"
    )
    return _masked_feishu(cfg)


@router.put("/email")
async def save_email(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存当前用户的告警邮件收件人 —— 只影响自己那一份。

    SMTP 服务器是全局配置（管理员在设置页配），这里管的只是「发给谁」。
    """
    try:
        cfg = await alerting.save_alert_email(payload, _own(user))
    except alerting.AlertEmailConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await security.audit(
        request, user, "alert.email", "alerts", "success",
        "更新告警邮件通知（本人）："
        + ("开启" if cfg["enabled"] else "关闭")
        + "，收件人 " + (cfg["recipients"] or "（默认账号邮箱）"),
    )
    return {
        "email": cfg,
        "mail_ready": mailer.is_configured(await mailer.load_mail()),
    }


@router.put("/template")
async def save_template(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存当前用户的邮件 / 飞书文案模板。

    与收件人、飞书机器人同一份归属（按用户存）：「我收到的告警长什么样」是个人
    偏好，不是面板级配置。留空的字段回落内置文案，所以只改邮件正文的人，飞书
    卡片不会被一起改掉。
    """
    cfg = await alerting.save_alert_template(payload, _own(user))
    await security.audit(
        request,
        user,
        "alert.template",
        "alerts",
        "success",
        "更新告警通知模板（本人）：" + ("启用" if cfg["enabled"] else "关闭"),
    )
    return {
        "template": cfg,
        "template_placeholders": alerting.ALERT_TEMPLATE_PLACEHOLDERS,
    }


@router.post("/template/test")
async def test_template(
    payload: Dict[str, Any],
    request: Request,
    dry_run: bool = Query(default=True),
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """用当前编辑中的模板发一条样例通知（邮件 + 飞书各一份）。

    收的是**还没保存**的模板，所以改完立刻能看效果，不用先保存再等真告警。
    通道开关不参与判断；没配置的通道会如实报错。不写历史、不建站内消息。

    ``dry_run`` 默认 True：只渲染返回，不往真实邮箱 / 群里发。前端点「测试」
    时显式传 false，空 body / 误调用不会再造成外部投递（审计项 V-14）。
    """
    ok, detail = await alerting.test_template(payload, _own(user), dry_run=dry_run)
    await security.audit(
        request,
        user,
        "alert.template",
        "alerts",
        "success" if ok else "failed",
        ("演练：" if dry_run else "测试通知模板：") + detail,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    return {"detail": detail, "dry_run": dry_run}


@router.put("/webhook")
async def save_hook(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存当前用户的通用 Webhook —— 地址与签名密钥加密存储。

    与飞书通道同一约定：字段留空 = 不修改，要清除得显式带 ``webhook_clear`` /
    ``secret_clear``。
    """
    try:
        cfg = await alerting.save_webhook(payload, _own(user))
    except alerting.WebhookConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await security.audit(
        request,
        user,
        "alert.webhook",
        "alerts",
        "success",
        "更新通用 Webhook（本人）："
        + ("开启" if cfg["enabled"] else "关闭")
        + ("，已设签名" if cfg["secret"] else "，未设签名"),
    )
    return _masked_hook(cfg)


@router.put("/rules")
async def save_rule_list(
    payload: List[Dict[str, Any]],
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """保存规则：只覆盖自己名下的规则，别人的规则原样保留。"""
    scope = await security.visible_owners(user)
    before = await alerting.load_rules()
    saved = await alerting.save_rules_for(payload, _own(user))
    changes = _rule_override_diff(before, saved, _own(user))
    await security.audit(
        request,
        user,
        "alert.rules",
        "alerts",
        "success",
        {
            "message": "保存告警规则 "
            + str(len(alerting.visible_rules(saved, scope)))
            + " 条",
            # 只记录通知相关的变化；规则的阈值/目标等本就由「保存规则」概括，
            # 这里补的是旧审计缺的那一半：谁关了哪条规则的哪个渠道。
            "notification_changes": changes,
        },
    )
    return {"rules": alerting.visible_rules(saved, scope)}


@router.put("/rules/order")
async def save_rule_order(
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(ALERT_VIEW),
) -> Dict[str, Any]:
    """保存当前用户的规则排序。

    这是**展示偏好**而不是规则内容：不改任何规则，也不需要 alert.manage ——
    只读账号同样可以按自己的习惯排。顺序按用户存，别人（包括管理员的视角）
    不受影响。
    """
    saved = await alerting.save_rule_order(payload.get("order"), _own(user))
    return {"rule_order": saved}


@router.post("/test")
async def test_notify(
    request: Request,
    channel: str = Query(default="feishu", pattern="^(feishu|webhook)$"),
    dry_run: bool = Query(default=True),
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """发一条测试通知。``channel`` 默认飞书，保持既有前端调用不变。

    ``dry_run`` 默认 True：只检查通道配置、不实际推送。真实发送必须显式传
    ``dry_run=false`` —— 这样任何「空 body 顺手打一下」的探测都不会把消息
    发到真实的飞书群 / Webhook（审计项 V-14）。
    """
    owner = _own(user)
    if channel == "webhook":
        if dry_run:
            cfg = await alerting.load_webhook(owner)
            ok = bool(cfg.get("webhook"))
            detail = (
                "演练模式：将向通用 Webhook 推送，未实际发送"
                if ok
                else i18n.tr("未配置通用 Webhook")
            )
        else:
            ok, detail = await alerting.send_webhook(
                i18n.tr("测试通知"),
                i18n.tr("这是一条来自 pvecenter 的测试消息，收到即表示通用 Webhook 配置正确。"),
                {"level": "test", "target": "-", "metric": "-", "value": "-"},
                owner,
            )
    else:
        if dry_run:
            cfg = await alerting.load_feishu(owner)
            ok = bool(cfg.get("webhook"))
            detail = (
                "演练模式：将向飞书推送，未实际发送"
                if ok
                else i18n.tr("未配置飞书机器人 Webhook")
            )
        else:
            ok, detail = await alerting.send_feishu(alerting.build_test_card(), owner)

    await security.audit(
        request,
        user,
        "alert.test",
        "alerts",
        "success" if ok else "failed",
        ("演练：" if dry_run else "") + f"{channel}：{detail}",
    )
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    return {"ok": True, "detail": detail, "channel": channel, "dry_run": dry_run}


@router.post("/check")
async def check_now(
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    """立即检测：普通用户只检测自己的规则，管理员检测全部。"""
    # 执行路径用单值：只评估「自己」的规则。租户共享下拿集合进去，
    # 等于替同租户其他人跑规则并改写他们的告警状态。
    fired = await alerting.evaluate(security.visible_owner(user))
    await security.audit(
        request, user, "alert.check", "alerts", "success", "手动检测命中 " + str(len(fired)) + " 条"
    )
    return {"fired": fired, "count": len(fired)}


@router.get("/history/{record_id}")
async def get_history_record(
    record_id: int,
    user: Dict[str, Any] = Depends(ALERT_VIEW),
) -> Dict[str, Any]:
    """单条历史详情，带当时发出的告警正文。

    正文可能很长，不随总览轮询下发；前端展开某一行时才请求这一条。
    看不到的记录与不存在的记录统一返回 404，不暴露别人的记录 id。
    """
    row = await alerting.history_record(
        record_id, await security.visible_owners(user)
    )
    if row is None:
        raise HTTPException(status_code=404, detail=i18n.tr("告警记录不存在"))
    return _localized_history([row], include_message=True)[0]


@router.delete("/history")
async def clear_history(
    request: Request,
    user: Dict[str, Any] = Depends(ALERT_MANAGE),
) -> Dict[str, Any]:
    # 同上：只清自己的历史，不能连带删掉同租户成员的审计痕迹。
    removed = await alerting.clear_history(security.visible_owner(user))
    await security.audit(
        request, user, "alert.history.clear", "alerts", "success", "清空告警历史 " + str(removed) + " 条"
    )
    return {
        "removed": removed,
        "detail": i18n.pick(
            "已清除 " + str(removed) + " 条告警历史",
            str(removed) + " alert history entries cleared",
        ),
    }
