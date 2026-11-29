"""租户用量周期报表（P2-5）。

订阅按「租户 + 可选组」配置：每周 / 每月把一份用量快照发到指定邮箱。
投递走**既有邮件通道**（全局 SMTP，与告警邮件同一套配置），不新增凭据。

几条刻意保守的规则：

* 建订阅时把 ``last_sent`` 设成「现在」—— 周期报表现配现发一封「刚刚开始」
  的报表没有意义，第一封应该在一个周期之后；
* 停用 / 已删除的租户**不生成**：报表里的数字来自 PVE 读数，一个已经停用的
  租户还在发信只会让收件人以为它正常；
* 发送失败不推进 ``last_sent``，下一轮作业会重试（作业一小时一轮，SMTP 配错
  时最多每小时尝试一次，不会变成风暴）。
"""
from __future__ import annotations

import secrets
import time
from typing import Any, Dict, List, Optional

from . import database, mailer, tenantusage, tenants

PERIOD_WEEKLY = "weekly"
PERIOD_MONTHLY = "monthly"
PERIODS = (PERIOD_WEEKLY, PERIOD_MONTHLY)

#: 一个周期多少秒。月报按 30 天算：按自然月会让「1 月 31 日建、2 月 28 日发」
#: 这类边界变得不可预测，而报表的用途是「定期看一眼」，差一两天无所谓。
PERIOD_SECONDS = {PERIOD_WEEKLY: 7 * 86_400, PERIOD_MONTHLY: 30 * 86_400}

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_reports (
    id         VARCHAR(32) NOT NULL,
    tenant_id  VARCHAR(32) NOT NULL,
    group_id   VARCHAR(64) NOT NULL DEFAULT '',
    period     VARCHAR(16) NOT NULL DEFAULT 'weekly',
    recipients TEXT        NOT NULL,
    enabled    TINYINT     NOT NULL DEFAULT 1,
    last_sent  BIGINT      NOT NULL DEFAULT 0,
    updated    BIGINT      NOT NULL DEFAULT 0,
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    KEY idx_usage_reports_tenant (tenant_id, enabled)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.commit()


def _row(row: Any) -> Dict[str, Any]:
    data = dict(row)
    data["enabled"] = bool(int(data.get("enabled") or 0))
    data["recipients"] = mailer.recipients_of(data.get("recipients") or "")
    data["last_sent"] = int(data.get("last_sent") or 0)
    data["updated"] = int(data.get("updated") or 0)
    data["next_due"] = data["last_sent"] + PERIOD_SECONDS.get(
        str(data.get("period") or ""), PERIOD_SECONDS[PERIOD_WEEKLY]
    )
    return data


def clean_recipients(value: Any) -> List[str]:
    """收件人规范化 + 形状校验；空串返回空列表（由调用方决定是否允许）。"""
    items = mailer.recipients_of(value)
    out: List[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        # 只做「看起来像邮箱」的粗校验：真正的合法性由 SMTP 决定，这里拦的是
        # 把用户名 / 组 id 误填进收件人的情况。
        if "@" not in text or text.startswith("@") or text.endswith("@"):
            raise ValueError(f"不是有效的邮箱地址：{text}")
        out.append(text)
    return out


async def list_reports(
    tenant_id: str, *, enabled_only: bool = False
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM usage_reports WHERE tenant_id = ?"
    params: List[Any] = [str(tenant_id or "").strip().lower()]
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY updated DESC"
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [_row(row) for row in rows]


async def get_report(report_id: str) -> Optional[Dict[str, Any]]:
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT * FROM usage_reports WHERE id = ?", (str(report_id or ""),)
        )
        row = await cursor.fetchone()
    return _row(row) if row else None


async def save_report(
    tenant_id: str,
    *,
    report_id: str = "",
    group_id: str = "",
    period: str = PERIOD_WEEKLY,
    recipients: Any,
    enabled: bool = True,
    updated_by: str = "",
) -> Dict[str, Any]:
    tid = tenants.normalise_id(tenant_id)
    if period not in PERIODS:
        raise ValueError("报表周期只能是 weekly / monthly")
    cleaned = clean_recipients(recipients)
    if enabled and not cleaned:
        raise ValueError("启用报表至少要填一个收件邮箱")
    group = str(group_id or "").strip()
    if group:
        # 组必须属于该租户：否则「A 租户的订阅」能把 B 租户的组用量发出去
        from . import usergroups

        found = await usergroups.get_group(group)
        if found is None or str(found.get("tenant_id") or "") != tid:
            raise ValueError(f"组 {group} 不属于租户 {tid}")
    now = int(time.time())
    rid = str(report_id or "").strip() or secrets.token_hex(8)
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT id, tenant_id FROM usage_reports WHERE id = ?", (rid,)
        )
        existing = await cursor.fetchone()
        if existing is not None:
            if str(existing["tenant_id"] or "") != tid:
                # 跨租户改别人的订阅：与其它租户资源一致，不确认存在
                raise ValueError("报表订阅不存在")
            await db.execute(
                "UPDATE usage_reports SET group_id = ?, period = ?, recipients = ?,"
                " enabled = ?, updated = ?, updated_by = ? WHERE id = ?",
                (
                    group,
                    period,
                    ",".join(cleaned),
                    1 if enabled else 0,
                    now,
                    str(updated_by or "")[:64],
                    rid,
                ),
            )
        else:
            await db.execute(
                "INSERT INTO usage_reports"
                " (id, tenant_id, group_id, period, recipients, enabled,"
                "  last_sent, updated, updated_by)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    tid,
                    group,
                    period,
                    ",".join(cleaned),
                    1 if enabled else 0,
                    # 新建时从现在起算：第一封在一个周期之后，而不是保存完立刻发
                    now,
                    now,
                    str(updated_by or "")[:64],
                ),
            )
        await db.commit()
    saved = await get_report(rid)
    return saved or {}


async def delete_report(tenant_id: str, report_id: str) -> bool:
    async with database.connect() as db:
        cursor = await db.execute(
            "DELETE FROM usage_reports WHERE id = ? AND tenant_id = ?",
            (str(report_id or ""), str(tenant_id or "").strip().lower()),
        )
        await db.commit()
        return int(cursor.rowcount or 0) > 0


async def deliver(report: Dict[str, Any]) -> Dict[str, Any]:
    """生成并投递一份报表（不检查周期，调用方决定是否该发）。"""
    tid = str(report.get("tenant_id") or "")
    period = str(report.get("period") or PERIOD_WEEKLY)
    data = await tenantusage.dashboard(tid, str(report.get("group_id") or ""))
    content = tenantusage.render_report(data, period)
    ok, detail = await mailer.send_mail(
        report.get("recipients") or [],
        content["subject"],
        content["body"],
        html=content["html"] or None,
    )
    if ok:
        async with database.connect() as db:
            await db.execute(
                "UPDATE usage_reports SET last_sent = ? WHERE id = ?",
                (int(time.time()), str(report.get("id") or "")),
            )
            await db.commit()
    return {
        "id": str(report.get("id") or ""),
        "ok": ok,
        "detail": detail,
        "subject": content["subject"],
    }


async def run_tick() -> Dict[str, Any]:
    """调度作业入口：把到期的启用订阅发出去。

    返回 ``{"sent", "failed", "skipped", "details"}``，供调度器摘要使用。
    """
    now = int(time.time())
    sent = 0
    failed = 0
    skipped = 0
    details: List[Dict[str, Any]] = []
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT * FROM usage_reports WHERE enabled = 1 ORDER BY tenant_id"
        )
        rows = await cursor.fetchall()
    for raw in rows:
        report = _row(raw)
        tid = str(report.get("tenant_id") or "")
        if await tenants.status_of(tid) != tenants.STATUS_ACTIVE:
            # 停用 / 已删除的租户不生成报表（见模块说明）
            skipped += 1
            continue
        if int(report.get("next_due") or 0) > now:
            continue
        result = await deliver(report)
        details.append(result)
        if result["ok"]:
            sent += 1
        else:
            failed += 1
    return {"sent": sent, "failed": failed, "skipped": skipped, "details": details}
