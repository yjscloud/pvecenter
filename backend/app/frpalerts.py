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


def advice_for(metric: str) -> str:
    """每条告警的处置建议。

    抽成函数供两处共用：``build_frp_card`` 的「💡」行与内置文案模板的
    ``{advice}``。分开写会出现「卡片改了建议、邮件还是旧的那句」。
    """
    return {
        METRIC_OFFLINE: i18n.pick(
            "检查网关进程与 9443 端口是否可达；frps 恢复后本轮告警会自动解除。",
            "Check the gateway process and that port 9443 is reachable; the alert "
            "clears itself once frps is back.",
        ),
        METRIC_CLIENTS: i18n.pick(
            "确认对应的 frpc 是否掉线或重启 —— 它上面的规则会一起消失。",
            "Check whether the matching frpc went offline or restarted — its proxies "
            "disappear with it.",
        ),
        METRIC_SPIKE: i18n.pick(
            "确认是否是预期业务；否则检查源站是否被刷、限速是否失效。",
            "Confirm this is expected; otherwise check the origin for abuse or a "
            "broken bandwidth limit.",
        ),
        METRIC_DRIFT: i18n.pick(
            "常见原因：frpc 没有运行、配置未重载，或规则被手工改过。",
            "Typical causes: frpc not running, config not reloaded, or a rule changed "
            "by hand.",
        ),
        METRIC_CERT: i18n.pick(
            "重装网关会重新签发证书，建议在到期前处理。",
            "Reinstalling the gateway re-issues the certificate — do it before it "
            "expires.",
        ),
    }.get(metric, "")


def _gb(value: float) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def _rate(value: float) -> str:
    return _gb(value) + "/s"


#: 每个指标在通知模板里的量纲。数量型（台 / 条 / 天）与速率型写法不同，
#: 一律按「数值 + 单位」给，模板里不再自己补「%」。
#:
#: 这些值要和各类告警写进 ``alert_active`` / ``alert_history`` 的 ``value``
#: 含义一致（见 ``raise_alert`` 的调用点）：模板里的 ``{value}{unit}``
#: 在五类事件下都得读得通，否则内置文案又会变成一句错话。
#:
#: 单位必须分语言：英文收件人收到「3 次」「5 条」会以为界面坏了。
METRIC_UNITS = {
    METRIC_OFFLINE: (" 次", " probes"),   # value = 连续失败次数
    METRIC_CLIENTS: (" 台", ""),          # value = 当前在线客户端数
    METRIC_SPIKE: ("/s", "/s"),           # value = 当前速率
    METRIC_DRIFT: (" 条", ""),            # value = 未生效的规则条数
    METRIC_CERT: (" 天", " days"),        # value = 证书剩余天数
}


def _metric_unit(metric: str) -> str:
    zh, en = METRIC_UNITS.get(metric, ("", ""))
    return i18n.pick(zh, en)


def _metric_label(metric: str) -> str:
    zh, en = METRIC_LABELS.get(metric, ("", ""))
    return i18n.pick(zh, en) or metric


def _fmt_value(value: float, metric: str) -> str:
    """模板里的 ``{value}`` / ``{threshold}``。

    速率型按 KB / MB 换算（``{unit}`` 再补 ``/s``），与告警正文里的写法一致；
    其余按整数给 —— 否则「客户端骤降」会写成「3.0 台」、「证书临期」会写成
    「13.0 天」这种不会念的数。
    """
    if metric == METRIC_SPIKE:
        return _gb(value)
    return f"{float(value):.0f}"


def headline_for(metric: str, value: float, *, extra: str = "") -> str:
    """卡片首行的主数字短语：一个能独立成句的短句。

    模板里的 ``{value}{unit}`` 单独拿出来不好念 ——「3 次」是什么的 3 次？
    模板页又没法按指标分支，所以由这里给出整句，模板首行只写 ``{headline}``。
    ``extra`` 用来补上下文（突增的方向、漂移的分母）。
    """
    raw = float(value or 0)
    if metric == METRIC_SPIKE:
        head = _rate(raw)
        return f"{head} {extra}".strip() if extra else head
    if metric == METRIC_OFFLINE:
        return i18n.pick(f"连续 {int(raw)} 次探测失败", f"{int(raw)} failed probes in a row")
    if metric == METRIC_CLIENTS:
        return i18n.pick(f"在线客户端 {int(raw)} 台", f"{int(raw)} clients online")
    if metric == METRIC_DRIFT:
        return i18n.pick(f"{int(raw)} 条规则未生效", f"{int(raw)} rules not active")
    if metric == METRIC_CERT:
        return i18n.pick(f"证书还剩 {int(raw)} 天", f"{int(raw)} days until expiry")
    return f"{raw:g}"


def _merge_spikes(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """把同一代理的上行 / 下行合并成一条（取严重的那个方向）。

    ``rate`` / ``baseline`` 取两个方向里速率更高的那条：一条代理通常只有一侧
    是真的在跑（下行缓存回源、上行备份推送），另一侧的倍数再大也没有处置价值。
    合并后的项带上 ``directions``，正文与卡片据此说明「上行 + 下行」。
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for item in items:
        proxy = str(item.get("proxy") or "")
        if not proxy:
            continue
        prev = merged.get(proxy)
        if prev is None:
            merged[proxy] = dict(item, directions=[item["direction"]])
            continue
        prev["directions"].append(item["direction"])
        if float(item.get("rate") or 0) > float(prev.get("rate") or 0):
            prev.update(item, directions=prev["directions"])
    return merged


def _directions(entry: Dict[str, Any]) -> List[str]:
    return list(entry.get("directions") or [entry.get("direction") or "in"])


def _direction_text(entry: Dict[str, Any]) -> str:
    dirs = _directions(entry)
    both = "in" in dirs and "out" in dirs
    zh = "上行 + 下行" if both else ("下行" if dirs[0] == "in" else "上行")
    en = "up + down" if both else ("down" if dirs[0] == "in" else "up")
    return i18n.pick(zh, en)


def _ratio_text(entry: Dict[str, Any]) -> str:
    """倍数展示：超过封顶就写「≥100×」，不把 17024 这种数字当结论。"""
    if entry.get("ratio_overflow"):
        return "≥100×"
    return f"{entry.get('ratio_capped') or entry.get('ratio') or 0}×"


# --------------------------------------------------------------- 飞书卡片
#
# frps 卡片的**正文**由模板决定（``source_frp`` 页签，内置文案见
# :mod:`app.alertcopy`）：用户能在模板页改的，必须是真正发出去的那段，否则
# 「改完没反应」比不能改更糟。
#
# 因此这里只拼外壳 —— 严重度色 + 标题 / 副标题 + 页脚。``dispatch`` 的
# ``_apply_card_body`` 会把除 ``note`` 外的元素整段换成渲染后的模板正文，
# 所以「主数字 / 统计条 / 定位行」这类结构化元素即使拼出来也会被丢掉：留着
# 只会让人以为改参数就能生效。想强调数字就写在模板首行 —— 飞书 ``lark_md``
# 不支持改字号，``**加粗**`` 独立成行是唯一可用的强调手段。

def _card_note(now: float, hint: str) -> Dict[str, Any]:
    return {
        "tag": "note",
        "elements": [
            {
                "tag": "plain_text",
                "content": i18n.pick(
                    f"触发时间 {alerting._now_text(now)} · {hint}",
                    f"Triggered at {alerting._now_text(now)} · {hint}",
                ),
            }
        ],
    }


def build_frp_card(
    *,
    severity: str,
    title: str,
    subtitle: str,
    advice: str,
    now: float,
    note_hint: str,
) -> Dict[str, Any]:
    """frps 告警卡片外壳：严重度色 + 标题 / 副标题 → 建议 → 时间。

    正文不在这里 —— 见上面那段说明：``dispatch`` 用 ``source_frp`` 的模板正文
    替换正文区，这里拼什么都没用。``advice`` 仍留一份：模板被整段删空（用户
    故意清掉 ``feishu`` 页签）时，至少还有一句处置建议，不至于只剩一个卡头。

    严重级别同时用**颜色 + 文字**表达，不只靠颜色：色弱用户与截图转灰的场景
    下，红 / 橙几乎分不出来；副标题里带一个「严重 / 重要」的徽标才读得出。
    ``critical`` → 红，``major`` → 橙，``info`` → 蓝（与资源告警同一套）。
    """
    level = "critical" if severity == "critical" else severity or "major"
    template = alerting.CARD_TEMPLATES.get(level, "orange")
    # 级别文案直接用 pick：SEVERITY_LABELS 里是中文，而 i18n.ZH_EN 没有登记
    # 「严重 / 重要 / 提示」，英文收件人会收到「严重 · Gateway unreachable」。
    badge = {
        "critical": i18n.pick("严重", "Critical"),
        "major": i18n.pick("重要", "Major"),
        "info": i18n.pick("提示", "Info"),
    }.get(level, "")
    elements: List[Dict[str, Any]] = []
    if advice:
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": f"💡 {advice}"}}
        )
    elements.append(_card_note(now, note_hint))
    head = f"{badge} · {subtitle}" if badge and subtitle else (badge or subtitle)
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": head},
        },
        "elements": elements,
    }


def _spike_text_zh(proxy: str, entry: Dict[str, Any]) -> str:
    """突增正文：绝对值优先，倍数只用来佐证「确实反常」。"""
    rate = _rate(entry["rate"])
    baseline = _rate(entry["baseline"])
    delta = _rate(float(entry.get("delta") or 0))
    dirs = _directions(entry)
    both = "in" in dirs and "out" in dirs
    head = (
        f"代理 {proxy} 的上下行流量同时突增，峰值 {rate}。\n"
        if both
        else f"代理 {proxy} 的{_direction_text(entry)}流量达到 {rate}。\n"
    )
    # 倍数封顶时才解释一句：基线本来就不小的话，这句话是多余的。
    # 行尾不加换行 —— caveat 自带前缀，没有 caveat 时正文就以句号收尾。
    caveat = (
        "\n基线接近 0 时倍数的参考价值有限，请以绝对速率为准。"
        if entry.get("ratio_overflow")
        else ""
    )
    return (
        head
        + f"昨日同时段为 {baseline}，本次高出 {delta}（{_ratio_text(entry)}）。"
        + caveat
    )


def _spike_text_en(proxy: str, entry: Dict[str, Any]) -> str:
    rate = _rate(entry["rate"])
    baseline = _rate(entry["baseline"])
    delta = _rate(float(entry.get("delta") or 0))
    dirs = _directions(entry)
    both = "in" in dirs and "out" in dirs
    head = (
        f"Proxy {proxy} is spiking in both directions, peaking at {rate}.\n"
        if both
        else f"Proxy {proxy} is transferring {rate} {_direction_text(entry)}.\n"
    )
    caveat = (
        "\nWhen the baseline is near zero the ratio says little — trust the absolute rate."
        if entry.get("ratio_overflow")
        else ""
    )
    return (
        head
        + f"The same window yesterday was {baseline}: +{delta} ({_ratio_text(entry)})."
        + caveat
    )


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

    rules = await frp.annotate_rules(await frp.load_rules())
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
        node: str = "",
        headline: str = "",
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
            "node": node,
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
                # 用户模板里常写「{kind} {target} {metric} 告警」：不给 kind 就会
                # 渲染成两个连续空格（资源告警那边是「虚拟机 / 存储」）。
                "kind": i18n.pick("网关", "Gateway"),
                "metric": _metric_label(metric),
                # 模板页签的选择依据：frp 有自己的一族（source_frp），
                # 不给这个键就会一路回落到「*」兜底页，套上资源告警的措辞。
                "metric_key": metric,
                "value": _fmt_value(value, metric),
                "threshold": _fmt_value(threshold, metric),
                "unit": _metric_unit(metric),
                # 内置模板里要写「严重 / 重要」，与资源告警同一套措辞
                "severity": i18n.tr(alerting.SEVERITY_LABELS.get(severity, severity)),
                "rule": RULE_CONFIG_NAME if metric == METRIC_DRIFT else RULE_NAME,
                # 卡片首行为什么单独给一句：模板里 {value}{unit} 拼出来的
                # 「3 次」离开上下文读不通，由 headline_for 给成可读的短句。
                "headline": headline or headline_for(metric, value),
                # 处置建议与卡片上的「💡」同一份（见 advice_for）
                "advice": advice_for(metric),
                "node": node,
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
                    # value / threshold 与 METRIC_UNITS[" 次"] 对齐：模板里写
                    # 「连续失败 {value}{unit}」要能读通，写 0 就成了「0 次」。
                    value=float(streak),
                    threshold=float(OFFLINE_STREAK),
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
                    card=build_frp_card(
                        severity="critical",
                        title=i18n.tr("pvecenter frps 告警"),
                        subtitle=i18n.pick("网关离线", "Gateway unreachable"),
                        advice=advice_for(METRIC_OFFLINE),
                        now=now,
                        note_hint=i18n.pick(
                            "连续 3 个采样点失败才会告警",
                            "reported after 3 consecutive failed probes",
                        ),
                    ),
                    severity="critical",
                    fields={"addr": addr},
                    node=name,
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
                card=build_frp_card(
                    severity="major",
                    title=i18n.tr("pvecenter frps 告警"),
                    subtitle=i18n.pick("客户端数骤降", "Clients dropped"),
                    advice=advice_for(METRIC_CLIENTS),
                    now=now,
                    note_hint=i18n.pick(
                        "客户端数掉到峰值 60% 以下才会告警",
                        "reported when clients drop below 60% of the peak",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
                node=name,
            )

        # ---- 流量突增 ----
        # 同一条代理的上行 / 下行合并成一条告警：两个方向同源同处置，
        # 拆开只会在同一次触发里连发两条几乎一样的卡片（冷却也各自独立，
        # 于是「一条突增」在收件箱里变成两条噪音）。
        for proxy, entry in _merge_spikes(spikes.get(sid, [])).items():
            await raise_alert(
                # key 不带方向：方向是这次突增的属性，不是告警的对象身份。
                # 带上方向会让「先下行、后上行」判成两件不相干的事，冷却失效。
                key=alerting.alarm_key(target_owner, RULE_GATEWAY, f"{sid}:spike:{proxy}"),
                metric=METRIC_SPIKE,
                target=f"{name} / {proxy}",
                value=float(entry["rate"]),
                threshold=float(entry["baseline"]),
                title=i18n.tr("frps 流量突增：") + name,
                # 卡头已经写了「代理流量突增」，正文不再重复一行标题，
                # 直接给「哪条代理、多大、比昨天多多少」。
                text=i18n.pick(
                    _spike_text_zh(proxy, entry),
                    _spike_text_en(proxy, entry),
                ),
                card=build_frp_card(
                    severity="major",
                    title=i18n.tr("pvecenter frps 告警"),
                    subtitle=i18n.pick("代理流量突增", "Proxy traffic spike"),
                    advice=advice_for(METRIC_SPIKE),
                    now=now,
                    note_hint=i18n.pick(
                        "按 15 分钟窗口与昨日同时段对比",
                        "compared over a 15-minute window against the same window yesterday",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
                node=name,
                headline=headline_for(
                    METRIC_SPIKE, entry["rate"], extra=_direction_text(entry)
                ),
            )

        # ---- 配置漂移 / 证书：需要明细 ----
        if not probe.get("connected"):
            continue
        data = await frpmon.detail(server)
        if not data.get("connected"):
            continue

        eligible_drift = [
            rule
            for rule in frp.rules_for_server(rules, sid)
            if str(rule.get("id") or "") in names
            # 只有真正会进 frpc 配置的规则才算「应有」（见 frp.rule_renders）：
            #   * 用户暂停（enabled=False）的规则本来就不该出现在 frps 上；
            #   * stale（目标机器改派 / 已删除 / 节点未开放）的规则同样不进配置，
            #     列表里已单独提示，不该再触发配置漂移告警。
            and frp.rule_renders(rule)
        ]
        if eligible_drift:
            proxies = data.get("proxies") or []
            expected_names = [
                names[str(rule.get("id") or "")] for rule in eligible_drift
            ]
            expected_total = len(expected_names)
            missing: List[str] = []
            for rule, proxy_name in zip(eligible_drift, expected_names):
                candidates = [
                    proxy
                    for proxy in proxies
                    if str(proxy.get("name") or "") == proxy_name
                ]
                # 同名代理还要对得上类型与目标（TCP 端口 / HTTP(S) 域名）
                if any(
                    proxy.get("online")
                    and frp.rule_matches_proxy(rule, server, proxy)
                    for proxy in candidates
                ):
                    continue
                missing.append(proxy_name)
            missing.sort()
            # 只报「面板有、frps 没有」：frps 上还可能有别人直连的 frpc，
            # 反过来报「多出来的代理」会天天误报。
            if missing and (
                len(missing) >= 3 or len(missing) * 4 >= expected_total
            ):
                preview = i18n.pick("、", ", ").join(missing[:3])
                if len(missing) > 3:
                    preview += i18n.pick(
                        f" 等 {len(missing)} 条", f" and {len(missing) - 3} more"
                    )
                await raise_alert(
                    key=alerting.alarm_key(target_owner, RULE_CONFIG, f"{sid}:drift"),
                    metric=METRIC_DRIFT,
                    target=name,
                    value=float(len(missing)),
                    threshold=float(expected_total),
                    title=i18n.tr("frps 配置漂移：") + name,
                    # 正文只陈述事实：原因那句由模板的 {advice} 承担，
                    # 两边都写会变成「常见原因：…／建议：常见原因：…」。
                    # 示例另起一行：代理名可能很长，跟在句尾会把整段挤成一坨。
                    text=i18n.pick(
                        f"{name} 上有 {len(missing)}/{expected_total} 条面板登记的规则"
                        f"没有在 frps 上生效。\n示例：{preview}",
                        f"{len(missing)} of {expected_total} panel rules are not active on "
                        f"{name}.\nExamples: {preview}",
                    ),
                    card=build_frp_card(
                        severity="major",
                        title=i18n.tr("pvecenter frps 告警"),
                        subtitle=i18n.pick("配置漂移", "Configuration drift"),
                        advice=advice_for(METRIC_DRIFT),
                        now=now,
                        note_hint=i18n.pick(
                            "面板规则与实际代理不一致",
                            "panel rules and live proxies disagree",
                        ),
                    ),
                    severity="major",
                    fields={"addr": addr},
                    node=name,
                    # 单说「3 条」没意义，要带上分母：3/12 才看得出严重程度。
                    headline=i18n.pick(
                        f"{len(missing)}/{expected_total} 条规则未生效",
                        f"{len(missing)}/{expected_total} rules not active",
                    ),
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
                # 末尾不再写「重装网关会重新签发证书」：那是 {advice} 的内容，
                # 两边都写会在卡片上出现两遍。
                text=i18n.pick(
                    f"网关证书还有 {days} 天到期"
                    f"（{gateway.get('subject') or addr}）。\n"
                    "到期后 HTTPS 校验失败，面板会直接失去这台 frps 的监控。",
                    f"The gateway certificate expires in {days} days "
                    f"({gateway.get('subject') or addr}).\n"
                    "Once it expires the panel loses HTTPS verification and monitoring.",
                ),
                card=build_frp_card(
                    severity="major",
                    title=i18n.tr("pvecenter frps 告警"),
                    subtitle=i18n.pick("网关证书临期", "Gateway certificate expiring"),
                    advice=advice_for(METRIC_CERT),
                    now=now,
                    note_hint=i18n.pick(
                        f"剩余不足 {CERT_DAYS} 天才会告警",
                        f"reported when fewer than {CERT_DAYS} days remain",
                    ),
                ),
                severity="major",
                fields={"addr": addr},
                node=name,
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
