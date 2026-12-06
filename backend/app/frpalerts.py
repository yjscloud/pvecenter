"""frps 运行告警：网关离线、客户端骤降、配置漂移、流量突增、证书临期。

## 为什么不并进资源告警规则

资源告警比的是「某台机器 / 某个连接的使用率」，判据是阈值 × 指标；这里比的是
**拓扑关系**（面板登记的规则在 frps 上还在不在）、**相对基线**（和昨天同一时段
相比）和**生命周期**（证书还剩几天）。放进规则表要么表达不了，要么得给每条
规则再加三个字段，反而更难解释。

## 只报会让人动手的事

* 网关连续 3 个采样点连不上 —— 面板已经瞎了，但隧道可能还在跑；
* 客户端数半小时内掉到峰值 60% 以下 —— 大概率某台 frpc 挂了；
* 面板有规则、frps 上没有（或已离线）—— 配置漂移，最容易出现「看着正常但不通」；
* 单条代理流量是昨天同时段的 3 倍以上 —— 跑路 / 被刷 / 限速失效；
* 网关证书 14 天内到期 —— 到期后监控直接断，早换早省事。

不报的东西（有意）：frps 版本落后（面板不联网查 GitHub，误报成本高）、
单点抖动（离线恢复成对刷屏）、frps 自身的 QPS（运维看不出来该做什么）。

## 告警口径

与 :mod:`app.pbsguard` 一致：发给第一个管理员，走他自己的飞书 / 邮件 / Webhook；
``alert_active`` 做冷却与恢复判定，``alert_history`` 留痕。所有事件共用
``SOURCE_FRP``，用户可以在「通知来源」里一键停掉这一类。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Set

from . import alerting, frp, frpmon, i18n, store

logger = logging.getLogger(__name__)

RULE_GATEWAY = "frp-gateway"
RULE_NAME = "frps 网关与运行状态"
RULE_CONFIG = "frp-config"
RULE_CONFIG_NAME = "frps 配置一致性"

METRIC_OFFLINE = "frp_offline"
METRIC_CLIENTS = "frp_clients"
METRIC_SPIKE = "frp_traffic_spike"
METRIC_DRIFT = "frp_config_drift"
METRIC_CERT = "frp_cert_expiry"

#: 各类事件的冷却时间（秒）。抖动类短一点，生命周期类长一点。
COOLDOWNS = {
    METRIC_OFFLINE: 15 * 60,
    METRIC_CLIENTS: 30 * 60,
    METRIC_SPIKE: 30 * 60,
    METRIC_DRIFT: 6 * 3_600,
    METRIC_CERT: 24 * 3_600,
}

#: 恢复通知里给人看的指标名：直接写 ``frp_cert_expiry`` 没人看得懂。
METRIC_LABELS = {
    METRIC_OFFLINE: ("网关离线", "gateway unreachable"),
    METRIC_CLIENTS: ("客户端骤降", "clients dropped"),
    METRIC_SPIKE: ("代理流量突增", "proxy traffic spike"),
    METRIC_DRIFT: ("配置漂移", "configuration drift"),
    METRIC_CERT: ("网关证书临期", "gateway certificate expiring"),
}

#: 连续多少个采样点连不上才算离线：单点失败多半是网络抖动。
OFFLINE_STREAK = 3
#: 证书剩余天数低于这个值就提醒。
CERT_DAYS = 14


def _gb(value: float) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def _rate(value: float) -> str:
    return _gb(value) + "/s"


def _label(server: Dict[str, Any]) -> str:
    name = str(server.get("name") or "").strip()
    addr = str(server.get("server_addr") or "").strip()
    return name or addr or str(server.get("id") or "")


def _rule_for(metric: str) -> tuple:
    if metric == METRIC_DRIFT:
        return RULE_CONFIG, RULE_CONFIG_NAME
    return RULE_GATEWAY, RULE_NAME


async def evaluate(owner: Optional[str] = None) -> List[Dict[str, Any]]:
    """跑一轮 frps 告警；返回本轮真正发出去的事件（供调度器摘要）。"""
    target_owner = owner or await store.first_admin_username() or ""
    if not target_owner:
        return []

    servers = [
        server
        for server in await frp.load_servers()
        if server.get("gateway_url") and server.get("gateway_token")
    ]
    if not servers:
        return []

    i18n.pin_language(await alerting.resolve_language(target_owner))
    feishu = await alerting.load_feishu(target_owner)
    email_cfg = await alerting.load_alert_email(target_owner)
    webhook_cfg = await alerting.load_webhook(target_owner)
    channels = alerting.channel_ids(feishu, email_cfg, webhook_cfg)

    rules = await frp.load_rules()
    names = frp.proxy_names(rules)
    probes = await frpmon.probe_many(servers)
    drops = {item["server_id"]: item for item in await frpmon.client_drops()}

    spikes: Dict[str, List[Dict[str, Any]]] = {}
    for item in await frpmon.proxy_spikes():
        spikes.setdefault(str(item.get("server_id") or ""), []).append(item)

    now = time.time()
    active = {
        key: row
        for key, row in (await alerting.load_active()).items()
        if str(row.get("rule_id")) in (RULE_GATEWAY, RULE_CONFIG)
    }
    still: Set[str] = set()
    fired: List[Dict[str, Any]] = []

    async def raise_alert(
        *,
        key: str,
        metric: str,
        target: str,
        value: float,
        threshold: float,
        title: str,
        text: str,
        card: Dict[str, Any],
        severity: str,
        fields: Dict[str, Any],
    ) -> None:
        still.add(key)
        prev = active.get(key) or {}
        cooldown = COOLDOWNS.get(metric, 30 * 60)
        if prev and now - int(prev.get("ts") or 0) < cooldown:
            return
        rule_id, rule_name = _rule_for(metric)
        state = {
            "username": target_owner,
            "rule_id": rule_id,
            "rule_name": rule_name,
            "target_type": "host",
            "target": target,
            "metric": metric,
            "value": value,
            "threshold": threshold,
            "node": "",
            "ip": fields.get("addr") or "",
            "vmid": None,
            "ts": int(now),
            "notify_source": alerting.SOURCE_FRP,
        }
        ok, detail = await alerting.dispatch(
            target_owner,
            feishu,
            email_cfg,
            title,
            text,
            card,
            source=alerting.SOURCE_FRP,
            webhook=webhook_cfg,
            context={
                "level": "critical" if severity == "critical" else "alarm",
                "title": title,
                "text": text,
                "target": target,
                "target_type": "host",
                "metric": metric,
                "value": f"{value:.0f}",
                "threshold": f"{threshold:.0f}",
                "node": "",
                "vmid": "",
                "status": i18n.pick("异常", "Firing"),
                "ip": fields.get("addr") or "",
                "time": alerting._now_text(now),
            },
        )
        entry = {
            **state,
            "result": "sent" if ok else "failed",
            "detail": detail,
            "kind": "alarm",
            "severity": severity,
            "message": text,
        }
        await alerting.mark_active(key, state)
        active[key] = dict(state, alarm_key=key)
        await alerting.record(
            entry, source=alerting.SOURCE_FRP, repeat=bool(prev), channels=channels
        )
        fired.append(dict(entry, text=text))

    for server in servers:
        sid = str(server.get("id") or "")
        name = _label(server)
        addr = str(server.get("server_addr") or "")
        probe = probes.get(sid) or {}

        # ---- 网关离线 ----
        if not probe.get("connected"):
            streak = await frpmon.disconnect_streak(sid, OFFLINE_STREAK)
            if streak >= OFFLINE_STREAK:
                error = str(probe.get("error") or i18n.pick("未知原因", "unknown"))
                await raise_alert(
                    key=alerting.alarm_key(target_owner, RULE_GATEWAY, f"{sid}:offline"),
                    metric=METRIC_OFFLINE,
                    target=name,
                    value=0,
                    threshold=0,
                    title=i18n.tr("frps 网关离线：") + name,
                    text=i18n.pick(
                        f"面板已连续 {streak} 个采样点无法连接 frps 网关 {name}（{addr}）。\n"
                        f"最近错误：{error}\n"
                        "隧道本身可能仍在工作，但面板已经看不到它的状态与流量。",
                        f"The panel has failed to reach the frps gateway {name} ({addr}) "
                        f"for {streak} consecutive samples.\n"
                        f"Last error: {error}\n"
                        "Tunnels may still be working, but the panel is blind to them.",
                    ),
                    card=alerting.build_card(
                        "critical",
                        "🔴 " + i18n.tr("pvecenter frps 告警"),
                        i18n.pick("网关离线", "Gateway unreachable"),
                        [
                            (i18n.tr("服务端"), name),
                            (i18n.tr("地址"), addr or "-"),
                            (i18n.pick("连续失败", "Consecutive failures"), f"{streak} 次"),
                            (i18n.pick("最近错误", "Last error"), error),
                        ],
                        i18n.pick(
                            f"触发时间 {alerting._now_text(now)} · 请检查网关服务与 9443 端口",
                            f"Triggered at {alerting._now_text(now)} · check the gateway "
                            "service and port 9443",
                        ),
                    ),
                    severity="critical",
                    fields={"addr": addr},
                )

        # ---- 客户端骤降 ----
        drop = drops.get(sid)
        if drop and probe.get("connected"):
            await raise_alert(
                key=alerting.alarm_key(target_owner, RULE_GATEWAY, f"{sid}:clients"),
                metric=METRIC_CLIENTS,
                target=name,
                value=float(drop["clients"]),
                threshold=float(drop["peak"]),
                title=i18n.tr("frps 客户端骤降：") + name,
                text=i18n.pick(
                    f"{name} 的在线客户端从近 30 分钟的峰值 {drop['peak']} 降到 "
                    f"{drop['clients']}。\n"
                    "通常是某台 frpc 掉线或重启；对应规则会一起消失。",
                    f"Online clients on {name} dropped from a 30-minute peak of "
                    f"{drop['peak']} to {drop['clients']}.\n"
                    "Usually an frpc went offline or restarted; its proxies disappear "
                    "with it.",
                ),
                card=alerting.build_card(
                    "warning",
                    "🟠 " + i18n.tr("pvecenter frps 告警"),
                    i18n.pick("客户端数骤降", "Clients dropped"),
                    [
                        (i18n.tr("服务端"), name),
                        (i18n.pick("当前 / 峰值", "Current / peak"), f"{drop['clients']} / {drop['peak']}"),
                    ],
                    i18n.pick(
                        f"触发时间 {alerting._now_text(now)} · 请检查对应 frpc 是否在线",
                        f"Triggered at {alerting._now_text(now)} · check whether the "
                        "frpc is still running",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
            )

        # ---- 流量突增 ----
        for item in spikes.get(sid, []):
            direction = item["direction"]
            await raise_alert(
                key=alerting.alarm_key(
                    target_owner, RULE_GATEWAY, f"{sid}:spike:{item['proxy']}:{direction}"
                ),
                metric=METRIC_SPIKE,
                target=f"{name} / {item['proxy']}",
                value=float(item["rate"]),
                threshold=float(item["baseline"]),
                title=i18n.tr("frps 流量突增：") + name,
                text=i18n.pick(
                    f"代理 {item['proxy']} 的{'下行' if direction == 'in' else '上行'}流量达到 "
                    f"{_rate(item['rate'])}，是昨日同时段的 {item['ratio']} 倍"
                    f"（{_rate(item['baseline'])}）。\n"
                    "请确认是否是预期业务，否则检查源站是否被刷或限速是否失效。",
                    f"Proxy {item['proxy']} is transferring {_rate(item['rate'])} "
                    f"{'down' if direction == 'in' else 'up'}, {item['ratio']}× the same "
                    f"window yesterday ({_rate(item['baseline'])}).\n"
                    "Confirm this is expected, otherwise check for abuse or a broken "
                    "bandwidth limit.",
                ),
                card=alerting.build_card(
                    "warning",
                    "🟠 " + i18n.tr("pvecenter frps 告警"),
                    i18n.pick("代理流量突增", "Proxy traffic spike"),
                    [
                        (i18n.tr("服务端"), name),
                        (i18n.pick("代理", "Proxy"), item["proxy"]),
                        (i18n.pick("当前速率", "Current"), _rate(item["rate"])),
                        (i18n.pick("昨日同时段", "Yesterday"), _rate(item["baseline"])),
                    ],
                    i18n.pick(
                        f"触发时间 {alerting._now_text(now)} · 按 15 分钟窗口对比",
                        f"Triggered at {alerting._now_text(now)} · compared over a "
                        "15-minute window",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
            )

        # ---- 配置漂移 / 证书：需要明细 ----
        if not probe.get("connected"):
            continue
        data = await frpmon.detail(server)
        if not data.get("connected"):
            continue

        expected = {
            names[str(rule.get("id") or "")]
            for rule in frp.rules_for_server(rules, sid)
            if str(rule.get("id") or "") in names
        }
        if expected:
            actual = {
                str(proxy.get("name") or "")
                for proxy in data.get("proxies") or []
                if proxy.get("online")
            }
            missing = sorted(expected - actual)
            # 只报「面板有、frps 没有」：frps 上还可能有别人直连的 frpc，
            # 反过来报「多出来的代理」会天天误报。
            if missing and (len(missing) >= 3 or len(missing) * 4 >= len(expected)):
                preview = "、".join(missing[:5])
                await raise_alert(
                    key=alerting.alarm_key(target_owner, RULE_CONFIG, f"{sid}:drift"),
                    metric=METRIC_DRIFT,
                    target=name,
                    value=float(len(missing)),
                    threshold=float(len(expected)),
                    title=i18n.tr("frps 配置漂移：") + name,
                    text=i18n.pick(
                        f"{name} 上有 {len(missing)}/{len(expected)} 条面板登记的规则"
                        f"没有在 frps 上生效。\n示例：{preview}\n"
                        "常见原因：frpc 没有运行、配置未重载、或规则被手工改过。",
                        f"{len(missing)} of {len(expected)} panel rules are not active on "
                        f"{name}.\nExamples: {preview}\n"
                        "Typical causes: frpc not running, config not reloaded, or a rule "
                        "changed by hand.",
                    ),
                    card=alerting.build_card(
                        "warning",
                        "🟠 " + i18n.tr("pvecenter frps 告警"),
                        i18n.pick("配置漂移", "Configuration drift"),
                        [
                            (i18n.tr("服务端"), name),
                            (
                                i18n.pick("缺失 / 登记", "Missing / registered"),
                                f"{len(missing)} / {len(expected)}",
                            ),
                            (i18n.pick("示例", "Examples"), preview),
                        ],
                        i18n.pick(
                            f"触发时间 {alerting._now_text(now)} · 面板规则与实际代理不一致",
                            f"Triggered at {alerting._now_text(now)} · panel rules and "
                            "live proxies disagree",
                        ),
                    ),
                    severity="major",
                    fields={"addr": addr},
                )

        gateway = data.get("gateway") or {}
        days = gateway.get("days")
        if days is not None and int(days) <= CERT_DAYS:
            await raise_alert(
                key=alerting.alarm_key(target_owner, RULE_GATEWAY, f"{sid}:cert"),
                metric=METRIC_CERT,
                target=name,
                value=float(days),
                threshold=float(CERT_DAYS),
                title=i18n.tr("frps 网关证书临期：") + name,
                text=i18n.pick(
                    f"网关证书还有 {days} 天到期"
                    f"（{gateway.get('subject') or addr}）。\n"
                    "到期后 HTTPS 校验失败，面板会直接失去这台 frps 的监控；"
                    "重装网关会重新签发证书。",
                    f"The gateway certificate expires in {days} days "
                    f"({gateway.get('subject') or addr}).\n"
                    "Once it expires the panel loses HTTPS verification and monitoring; "
                    "reinstalling the gateway re-issues the certificate.",
                ),
                card=alerting.build_card(
                    "warning",
                    "🟠 " + i18n.tr("pvecenter frps 告警"),
                    i18n.pick("网关证书临期", "Gateway certificate expiring"),
                    [
                        (i18n.tr("服务端"), name),
                        (i18n.pick("剩余天数", "Days left"), str(days)),
                        (i18n.pick("证书主体", "Subject"), gateway.get("subject") or "-"),
                    ],
                    i18n.pick(
                        f"触发时间 {alerting._now_text(now)} · 重装网关即可换新证书",
                        f"Triggered at {alerting._now_text(now)} · reinstall the gateway "
                        "to rotate the certificate",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
            )

    # ---- 恢复 ----
    for key, row in list(active.items()):
        if key in still:
            continue
        if not await alerting.recovery_confirmed(key, row):
            continue
        target = str(row.get("target") or "")
        label_zh, label_en = METRIC_LABELS.get(
            str(row.get("metric") or ""), ("", "")
        )
        label = i18n.pick(label_zh, label_en) or str(row.get("metric") or "")
        title = i18n.tr("恢复通知：") + target
        text = i18n.pick(
            f"{target} 已恢复正常（{label}）。",
            f"{target} has recovered ({label}).",
        )
        card = alerting.build_recovery_card(row, None, at=now)
        ok, detail = await alerting.dispatch(
            target_owner,
            feishu,
            email_cfg,
            title,
            text,
            card,
            source=alerting.SOURCE_FRP,
            webhook=webhook_cfg,
        )
        await alerting.record(
            {
                "username": row.get("username") or target_owner,
                "rule_id": row.get("rule_id"),
                "rule_name": row.get("rule_name"),
                "target_type": row.get("target_type") or "host",
                "target": target,
                "metric": row.get("metric"),
                "value": row.get("value", 0),
                "threshold": row.get("threshold", 0),
                "kind": "recovery",
                "result": "sent" if ok else "failed",
                "detail": detail,
                "severity": row.get("severity") or "major",
                "message": text,
                "ts": int(now),
            },
            source=alerting.SOURCE_FRP,
            channels=channels,
        )
        await alerting.clear_active(key)
        fired.append({"target": target, "metric": row.get("metric"), "text": text})

    return fired
