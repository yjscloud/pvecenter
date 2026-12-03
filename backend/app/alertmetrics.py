"""告警指标目录，以及「不在 cluster/resources 里现成有」的指标采集。

为什么单独一个模块
------------------
:mod:`app.alerting` 的评估循环只处理 cluster/resources 里直接带着的百分比
（cpu / mem / disk）。而运维真正需要的那批信号，数据源分散在别处：

* ``swap`` / ``load`` / ``rootfs`` —— 每个节点一次 ``/nodes/{node}/status``；
* ``storage`` —— cluster/resources 的 storage 条目（要按共享/本地去重）；
* ``backup_age`` —— ``/nodes/{node}/tasks`` 里最近的 vzdump 任务；
* ``net`` / ``io`` —— 虚拟机走 metrics_history 里计数器的相邻两点差；节点没有
  计数器可差（``cluster/resources`` 与 ``node/status`` 都不再返回 netin/netout），
  只能取 ``rrddata`` 里 PVE 自己算好的每秒速率，磁盘 IO 在节点层面没有数据源；
* ``forecast`` —— metrics_history 里根分区曲线的斜率外推；
* ``disk_health`` —— ``/disks/list`` 与 ``/disks/zfs``；
* ``agent`` —— 每台虚拟机的 ``agent/ping``；
* ``pve_link`` —— 每条 PVE 连接的 ``version`` 探测。

把这些都塞进评估循环，那个函数会变成十几个 if；而且「取数」与「判定」混在
一起，没法单独测。这里只负责**取数与格式化**，判定仍由 alerting.evaluate 做。

本模块**不 import alerting**（alerting 反过来 import 它），避免循环依赖。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import i18n, metrics
from .pve import vm_id_from_upid

logger = logging.getLogger(__name__)

#: 并发压在这些数以内：巡检是后台任务，不能把 PVE 的 agent / status 通道占满
_PREFETCH_CONCURRENCY = 6
#: 一轮最多探测多少台虚拟机的 guest agent —— 规则写 ``*`` 时可能是上百台，
#: 全量 ping 会让单轮巡检从几十毫秒涨到十几秒。
_AGENT_PROBE_LIMIT = 200
#: 「最近一次备份失败」只认这么久以内的失败（秒）：更早的失败属于历史，
#: 不该让告警一直挂着。成功的**时间戳**不受这个窗口限制（备份过期要看多久没成功）
_BACKUP_WINDOW = 7 * 86_400


@dataclass(frozen=True)
class MetricSpec:
    """一个指标的全部静态属性。

    ``kind`` 决定取值方式与界面呈现：
      * ``pct`` 百分比，进度条有意义；
      * ``num`` 带单位的数值（小时 / MB/s / 天 / 倍），**不能**画 0-100 的条；
      * ``state`` 状态型，没有阈值输入。

    ``internal`` 为真表示只由面板内部的巡检器（额度 / PBS / 证书）写状态，
    不进规则下拉：它们没有阈值语义，混进去只会让用户配出一条永远不生效的规则。
    """

    label: str
    kind: str
    targets: Tuple[str, ...]
    unit: str = "pct"
    default: float = 80.0
    lo: float = 1.0
    hi: float = 100.0
    direction: str = "above"
    decimals: int = 1
    internal: bool = False


#: 指标目录。key 同时是 API / 规则里存的 metric 值，改 key 等于改数据格式，
#: 只能加不能改（历史记录里已经写了旧值）。
METRIC_SPECS: Dict[str, MetricSpec] = {
    "cpu": MetricSpec("CPU 使用率", "pct", ("vm", "node")),
    "mem": MetricSpec("内存使用率", "pct", ("vm", "node"), default=85.0),
    "disk": MetricSpec("磁盘使用率", "pct", ("vm", "node")),
    # ---- 节点健康：都来自 /nodes/{node}/status ----
    "swap": MetricSpec("Swap 使用率", "pct", ("node",), default=50.0),
    "load": MetricSpec(
        "节点负载",
        "num",
        ("node",),
        unit="ratio",
        default=2.0,
        lo=0.1,
        hi=64.0,
        decimals=2,
    ),
    "rootfs": MetricSpec("节点根分区使用率", "pct", ("node",), default=85.0),
    # ---- 存储 ----
    "storage": MetricSpec("存储池使用率", "pct", ("storage",), default=85.0),
    # ---- 备份 ----
    "backup_age": MetricSpec(
        "备份过期",
        "num",
        ("vm",),
        unit="hours",
        default=168.0,
        lo=1.0,
        hi=8760.0,
        decimals=1,
    ),
    # ---- 吞吐：来自 metrics_history 的计数器差值 ----
    "net": MetricSpec(
        "网络吞吐",
        "num",
        ("vm", "node"),
        unit="mbps",
        default=10.0,
        lo=0.1,
        hi=10000.0,
    ),
    "io": MetricSpec(
        "磁盘 IO",
        "num",
        # 节点层面 PVE 不提供磁盘吞吐（rrddata 只有 netin/netout 与 io 压力），
        # 只有 cluster/resources 的虚拟机条目带 diskread/diskwrite 计数器
        ("vm",),
        unit="mbps",
        default=50.0,
        lo=0.1,
        hi=10000.0,
    ),
    "forecast": MetricSpec(
        "容量预测",
        "num",
        ("node",),
        unit="days",
        default=7.0,
        lo=1.0,
        hi=365.0,
        direction="below",
        decimals=1,
    ),
    # ---- 状态型：没有阈值 ----
    "offline": MetricSpec("离线", "state", ("vm", "node")),
    "backup": MetricSpec("备份失败", "state", ("vm",)),
    "disk_health": MetricSpec("磁盘健康", "state", ("node",)),
    "agent": MetricSpec("Guest Agent", "state", ("vm",)),
    "pve_link": MetricSpec("连接不可达", "state", ("connection",)),
    # ---- 面板内部巡检器写的状态：只用于历史/卡片翻成人话，不进规则下拉 ----
    "quota": MetricSpec("额度", "state", ("vm",), internal=True),
    "backup_verify": MetricSpec("备份校验", "state", ("vm",), internal=True),
    "pbs_health": MetricSpec("PBS 运行", "state", ("node",), internal=True),
    "pbs_capacity": MetricSpec("备份盘容量", "pct", ("node",), internal=True),
    "certificate": MetricSpec("证书", "state", ("node",), internal=True),
}

#: 状态型指标：不比较阈值，只看「是否偏离期望」
STATE_METRICS = frozenset(k for k, v in METRIC_SPECS.items() if v.kind == "state")


def configurable() -> Dict[str, "MetricSpec"]:
    """能出现在规则编辑器里的指标（去掉内部巡检器专用的那几个）。"""
    return {k: v for k, v in METRIC_SPECS.items() if not v.internal}


def spec(metric: Any) -> Optional[MetricSpec]:
    return METRIC_SPECS.get(str(metric or ""))


def is_state(metric: Any) -> bool:
    return str(metric or "") in STATE_METRICS


def targets_for(metric: Any) -> Tuple[str, ...]:
    item = spec(metric)
    return item.targets if item else ()


def default_threshold(metric: Any) -> float:
    item = spec(metric)
    return item.default if item else 80.0


def clamp_threshold(metric: Any, value: Any) -> float:
    """把阈值夹进该指标自己的量纲里。

    统一按 1..100 夹是不行的：备份过期按小时（168 是常态），容量预测按天，
    节点负载是倍率（2.0）。夹错范围会让保存后的规则悄悄变成另一个数字。
    """
    item = spec(metric)
    if item is None:
        return 80.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = item.default
    if number != number or number in (float("inf"), float("-inf")):  # NaN / inf
        number = item.default
    return max(item.lo, min(item.hi, number))


# ---------------------------------------------------------------- 数值格式化
_UNITS = {
    # (中文, 英文)
    "pct": ("%", "%"),
    "ratio": ("×", "×"),
    "hours": (" 小时", " h"),
    "mbps": (" MB/s", " MB/s"),
    "days": (" 天", " d"),
}


def _unit_text(unit: str) -> str:
    zh, en = _UNITS.get(unit, ("", ""))
    return en if i18n.is_english() else zh


def format_value(metric: Any, value: Any) -> str:
    """带单位的取值文本。历史、卡片、通知正文共用同一套口径。

    不能继续一律 ``format(v, ".1f") + "%"``：负载 2.13 倍、备份 36.5 小时、
    预测 6.0 天都会变成「2.1%」「36.5%」「6.0%」。
    """
    item = spec(metric)
    if item is None or not isinstance(value, (int, float)):
        return "" if value is None else str(value)
    return f"{float(value):.{item.decimals}f}" + _unit_text(item.unit)


def format_threshold(metric: Any, threshold: Any) -> str:
    item = spec(metric)
    if item is None or not isinstance(threshold, (int, float)):
        return "" if threshold is None else str(threshold)
    decimals = 0 if item.unit in ("pct", "hours", "days") else item.decimals
    return f"{float(threshold):.{decimals}f}" + _unit_text(item.unit)


def unit_suffix(metric: Any) -> str:
    """单位本身（模板的 ``{unit}`` 占位符用）。"""
    item = spec(metric)
    return _unit_text(item.unit) if item else "%"


def threshold_number(metric: Any, threshold: Any) -> str:
    """阈值只取数字，单位交给 ``{unit}``：模板里写 ``{threshold}{unit}``。"""
    item = spec(metric)
    if item is None or not isinstance(threshold, (int, float)):
        return "" if threshold is None else str(threshold)
    decimals = 0 if item.unit in ("pct", "hours", "days") else item.decimals
    return f"{float(threshold):.{decimals}f}"


def exceeds(metric: Any, value: float, threshold: float) -> bool:
    """是否触发。容量预测是「剩余天数低于阈值」，方向与其余指标相反。"""
    item = spec(metric)
    if item is None:
        return value >= threshold
    if item.direction == "below":
        return value <= threshold
    return value >= threshold


# ---------------------------------------------------------------- 采集上下文
@dataclass
class MetricsContext:
    """一轮巡检里各指标共用的原始数据（按需填写，没启用的指标是空字典）。"""

    #: (连接, 节点) -> /nodes/{node}/status 原始返回
    node_status: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)
    #: (连接, 节点, VMID) -> (最近一次成功备份的 starttime, 最近一次备份的 starttime, 最近一次备份是否失败)
    backup_tasks: Dict[Tuple[str, str, str], Tuple[Optional[float], Optional[float], bool]] = (
        field(default_factory=dict)
    )
    #: (连接, 节点, VMID) -> {"net": B/s, "io": B/s}
    rates: Dict[Tuple[str, str, str], Dict[str, float]] = field(default_factory=dict)
    #: (连接, 节点) -> 预计写满天数
    forecast: Dict[Tuple[str, str], float] = field(default_factory=dict)
    #: (连接, 节点) -> 磁盘 / 池的问题描述（正常时不存在这个键）
    disk_problem: Dict[Tuple[str, str], str] = field(default_factory=dict)
    #: (连接, 节点, VMID) -> agent 是否不可达
    agent_down: Dict[Tuple[str, str, str], bool] = field(default_factory=dict)
    #: 连接 id -> 是否可达
    link_ok: Dict[str, bool] = field(default_factory=dict)
    #: 本轮实际取过数据的对象：用来区分「测到正常」和「没测」
    measured: set = field(default_factory=set)


def res_key(res: Dict[str, Any]) -> Tuple[str, str, str]:
    """资源键，与 alerting.res_key 同一口径（连接 + 节点 + VMID）。"""
    return (
        str(res.get("connection_id") or ""),
        str(res.get("node") or ""),
        str(res.get("vmid") or ""),
    )


async def _gather(items: Iterable[Any], coro_factory, limit: int = _PREFETCH_CONCURRENCY):
    items = list(items)
    if not items:
        return []
    sem = asyncio.Semaphore(max(1, limit))

    async def one(item):
        async with sem:
            try:
                return await coro_factory(item)
            except Exception as exc:  # noqa: BLE001 - 单点失败不能影响整轮
                logger.info("告警指标采集失败（%s）：%s", item, exc)
                return None

    return await asyncio.gather(*(one(item) for item in items))


# ---------------------------------------------------------------- 各类采集
def _node_pairs(resources: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """本轮要取 node status 的 (连接, 节点)，去重且顺序稳定。"""
    seen: List[Tuple[str, str]] = []
    for res in resources:
        if str(res.get("type")) != "node":
            continue
        key = (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        if key[1] and key not in seen:
            seen.append(key)
    return seen


async def _prefetch_node_status(
    clients: Dict[str, Any], resources: List[Dict[str, Any]], ctx: MetricsContext
) -> None:
    pairs = _node_pairs(resources)

    async def one(pair: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        client = clients.get(pair[0])
        if client is None:
            return None
        return await client.node_status(pair[1])

    for pair, data in zip(pairs, await _gather(pairs, one)):
        if isinstance(data, dict):
            ctx.node_status[pair] = data


async def _prefetch_backup_tasks(
    clients: Dict[str, Any], resources: List[Dict[str, Any]], ctx: MetricsContext
) -> None:
    """每个节点拉一次 vzdump 任务，折叠成「每台机器最近一次成功 / 失败」。"""
    pairs = _node_pairs(resources)
    now = time.time()

    async def one(pair: Tuple[str, str]) -> List[Dict[str, Any]]:
        client = clients.get(pair[0])
        if client is None:
            return []
        return await client.get(
            f"/nodes/{pair[1]}/tasks",
            params={"limit": 400, "typefilter": "vzdump"},
        ) or []

    for pair, tasks in zip(pairs, await _gather(pairs, one)):
        for task in tasks or []:
            if not isinstance(task, dict):
                continue
            if str(task.get("type") or "") and str(task.get("type")) != "vzdump":
                continue
            vmid = task.get("id")
            if vmid in (None, ""):
                vmid = vm_id_from_upid(str(task.get("upid") or ""))
            if vmid in (None, ""):
                continue
            started = task.get("starttime")
            try:
                started = float(started)
            except (TypeError, ValueError):
                continue
            status = str(task.get("status") or "")
            ok = status.upper() == "OK"
            # 还在跑的任务没有 status：不能当成「失败」，否则每次备份期间都会
            # 报一次「最近一次备份任务失败」，备份完成后又自己恢复。
            failed = bool(status.strip()) and not ok
            key = (pair[0], pair[1], str(vmid))
            last_ts, last_ok_ts, last_failed = ctx.backup_tasks.get(
                key, (None, None, False)
            )
            if last_ts is None or started >= last_ts:
                # 失败只在「最近一周内」算数：更早的失败早该被后续成功覆盖，
                # 一直挂着就成了一条永远不会恢复的告警。成功时间戳则**不限窗口**
                # —— 备份过期说的正是「很久没成功」本身，只看一周会让 9 天前
                # 备份过的机器变成「未测到」，规则永远不会响。
                last_ts = started
                last_failed = failed and (now - started <= _BACKUP_WINDOW)
            if ok and (last_ok_ts is None or started > last_ok_ts):
                last_ok_ts = started
            ctx.backup_tasks[key] = (last_ok_ts, last_ts, last_failed)


def rate_key(res: Dict[str, Any]) -> Tuple[str, str, str]:
    """速率表的键。

    ``metrics_history`` 里的 vmid 是整数（节点行固定为 0），而资源条目里的 vmid
    是整数、取值时又常被转成字符串。两边不归一，``net`` / ``io`` 会永远「查不到」
    —— 规则看着配好了，却一次都不触发。这里统一成 ``str(int(vmid or 0))``：
    节点行（vmid 0）与虚拟机行落在同一口径上。
    """
    try:
        vmid = str(int(res.get("vmid") or 0))
    except (TypeError, ValueError):
        vmid = "0"
    return (
        str(res.get("connection_id") or ""),
        str(res.get("node") or ""),
        vmid,
    )


async def _prefetch_rates(
    clients: Dict[str, Any], resources: List[Dict[str, Any]], ctx: MetricsContext
) -> None:
    # 取 15 分钟：采样间隔默认 60 秒，够覆盖两次以上采样，又不至于把
    # 一整天的历史读进来（这条查询按 ts 走索引，长区间会明显变慢）
    raw = await metrics.recent_rates(int(time.time()) - 900)
    for (cid, node, vmid), value in raw.items():
        ctx.rates[(str(cid), str(node), str(int(vmid or 0)))] = value

    # 节点网络：PVE 的 cluster/resources 条目与 node/status 都不再返回 netin/
    # netout（实测 8.x 都是 None），只有 rrddata 里有每秒速率。这是「谁查谁取」
    # 的即时数据，不进 metrics_history —— 否则每分钟每节点都要多采一次。
    pairs = _node_pairs(resources)

    async def one(pair: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        client = clients.get(pair[0])
        if client is None:
            return None
        points = await client.node_rrddata(pair[1], "hour")
        usable = [
            point
            for point in points or []
            if isinstance(point, dict)
            and isinstance(point.get("netin"), (int, float))
            and isinstance(point.get("netout"), (int, float))
        ]
        return usable[-1] if usable else None

    for pair, point in zip(pairs, await _gather(pairs, one)):
        if not point:
            continue
        ctx.rates[(pair[0], pair[1], "0")] = {
            "net": float(point["netin"]) + float(point["netout"])
        }


def _forecast_days(points: List[Tuple[int, float, float]]) -> Optional[float]:
    """最小二乘外推「几天写满」。返回 None 表示数据不足。

    斜率 <= 0（没在涨 / 在降）时返回一个极大值而不是 None：那代表「不会被写满」，
    是确定的好消息，不应该被当成「没测到」而让告警状态悬着。
    """
    if len(points) < 3:
        return None
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    var = sum((p[0] - mean_x) ** 2 for p in points)
    if var <= 0:
        return None
    slope = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / var
    total = points[-1][2]
    used = points[-1][1]
    if slope <= 0:
        return 9999.0
    remaining = max(0.0, total - used)
    return remaining / slope / 86_400


async def _prefetch_forecast(ctx: MetricsContext) -> None:
    window = int(time.time()) - 7 * 86_400
    series = await metrics.node_disk_points(window)
    for key, points in series.items():
        days = _forecast_days(points)
        if days is not None:
            ctx.forecast[key] = days


def _disk_problem(disks: List[Dict[str, Any]], pools: List[Dict[str, Any]]) -> str:
    bad_disks = [
        str(d.get("devpath") or d.get("dev") or "?")
        for d in disks or []
        if isinstance(d, dict)
        and str(d.get("health") or "").lower() in ("failed", "warning", "fail", "bad")
    ]
    bad_pools = [
        f"{p.get('name')}（{p.get('state')}）"
        for p in pools or []
        if isinstance(p, dict)
        and str(p.get("state") or "").upper() not in ("ONLINE", "")
    ]
    parts: List[str] = []
    if bad_disks:
        parts.append(i18n.tr("磁盘状态异常：") + "、".join(bad_disks))
    if bad_pools:
        parts.append(i18n.tr("ZFS 池降级：") + "、".join(bad_pools))
    return "；".join(parts)


async def _prefetch_disk_health(
    clients: Dict[str, Any], resources: List[Dict[str, Any]], ctx: MetricsContext
) -> None:
    pairs = _node_pairs(resources)

    async def one(pair: Tuple[str, str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        client = clients.get(pair[0])
        if client is None:
            return [], []
        disks = await client.get(f"/nodes/{pair[1]}/disks/list")
        try:
            pools = await client.get(f"/nodes/{pair[1]}/disks/zfs")
        except Exception:  # noqa: BLE001 - 没装 ZFS 的节点返回错误，属正常
            pools = []
        return disks or [], pools or []

    for pair, data in zip(pairs, await _gather(pairs, one)):
        if not data:
            continue
        problem = _disk_problem(data[0], data[1])
        if problem:
            ctx.disk_problem[pair] = problem


async def _prefetch_agent(
    clients: Dict[str, Any], resources: List[Dict[str, Any]], ctx: MetricsContext
) -> None:
    """探测 guest agent。只探运行中的 qemu：停机的机器 agent 本来就不可用。"""
    targets = [
        res
        for res in resources
        if str(res.get("type")) == "qemu"
        and str(res.get("status")) == "running"
        and not res.get("template")
    ][:_AGENT_PROBE_LIMIT]

    async def one(res: Dict[str, Any]) -> bool:
        client = clients.get(str(res.get("connection_id") or ""))
        if client is None:
            return False
        try:
            await client.qemu_agent_ping(str(res.get("node") or ""), int(res.get("vmid")))
            return False
        except Exception:  # noqa: BLE001 - 超时 / 未启用 / 未运行都算不可达
            return True

    for res, down in zip(targets, await _gather(targets, one)):
        ctx.agent_down[res_key(res)] = bool(down)


async def _prefetch_links(clients: Dict[str, Any], ctx: MetricsContext) -> None:
    cids = list(clients)

    async def one(cid: str) -> Tuple[str, bool]:
        client = clients.get(cid)
        if client is None:
            return cid, False
        try:
            await client.version()
            return cid, True
        except Exception:  # noqa: BLE001 - 连不上就是这条告警要说的事
            return cid, False

    for item in await _gather(cids, one):
        if item:
            ctx.link_ok[item[0]] = item[1]


async def build_context(
    clients: Dict[str, Any],
    wanted: Iterable[str],
    resources: List[Dict[str, Any]],
) -> MetricsContext:
    """按「本轮启用的规则用到了哪些指标」按需采集，一个多余的请求都不发。"""
    ctx = MetricsContext()
    need = set(wanted)
    if not need:
        return ctx
    if need & {"swap", "load", "rootfs"}:
        await _prefetch_node_status(clients, resources, ctx)
    if "backup_age" in need or "backup" in need:
        await _prefetch_backup_tasks(clients, resources, ctx)
    if need & {"net", "io"}:
        await _prefetch_rates(clients, resources, ctx)
    if "forecast" in need:
        await _prefetch_forecast(ctx)
    if "disk_health" in need:
        await _prefetch_disk_health(clients, resources, ctx)
    if "agent" in need:
        await _prefetch_agent(clients, resources, ctx)
    if "pve_link" in need:
        await _prefetch_links(clients, ctx)
    return ctx


# ---------------------------------------------------------------- 取值
def _pct(used: Any, total: Any) -> Optional[float]:
    try:
        used = float(used)
        total = float(total)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return max(0.0, min(100.0, used / total * 100))


def measure(metric: str, res: Dict[str, Any], ctx: MetricsContext) -> Optional[float]:
    """取一个对象的指标值。返回 None 表示「本轮没有数据」，由调用方按未测处理。

    cpu / mem / disk 走的是资源条目自带字段，留在 alerting.usage() 里（那边还要
    处理虚拟机磁盘必须问 guest agent 的特例）；这里补的是需要额外采集的那些。
    """
    if metric == "storage":
        return _pct(res.get("disk"), res.get("maxdisk"))
    if metric in ("swap", "rootfs"):
        status = ctx.node_status.get(
            (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        )
        if not status:
            return None
        section = status.get(metric)
        if not isinstance(section, dict):
            return None
        return _pct(section.get("used"), section.get("total"))
    if metric == "load":
        status = ctx.node_status.get(
            (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        )
        if not status:
            return None
        loads = status.get("loadavg") or []
        cpuinfo = status.get("cpuinfo") or {}
        cores = cpuinfo.get("cpus") if isinstance(cpuinfo, dict) else None
        try:
            load1 = float(loads[0])
            cores = float(cores)
        except (TypeError, ValueError, IndexError):
            return None
        if cores <= 0:
            return None
        return load1 / cores
    if metric == "backup_age":
        info = ctx.backup_tasks.get(res_key(res))
        if not info:
            return None
        last_ok = info[0]
        if last_ok is None:
            # 最近一周里一次成功备份都没有：按「从未备份」报，而不是静默
            return 99999.0
        return max(0.0, (time.time() - last_ok) / 3600.0)
    if metric in ("net", "io"):
        rate = ctx.rates.get(rate_key(res))
        if not rate:
            return None
        # 节点只有 net（RRD 没有磁盘吞吐），这里必须按「没数据」返回
        value = rate.get(metric)
        if value is None:
            return None
        return value / (1024.0 * 1024.0)
    if metric == "forecast":
        return ctx.forecast.get(
            (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        )
    return None


def state_ok(metric: str, res: Dict[str, Any], ctx: MetricsContext) -> Tuple[bool, str]:
    """状态型指标：``(是否正常, 异常说明)``。

    异常说明只在告警时用得上，正常时返回空串；文案由调用方按收件人语言渲染。
    """
    if metric == "offline":
        expected = "online" if str(res.get("type")) == "node" else "running"
        actual = str(res.get("status") or "-")
        ok = actual == expected
        return ok, "" if ok else i18n.tr("期望 ") + expected + i18n.tr("，实际 ") + actual
    if metric == "backup":
        info = ctx.backup_tasks.get(res_key(res))
        if not info or info[1] is None:
            return True, ""
        failed = info[2]
        return (not failed), "" if not failed else i18n.tr("最近一次备份任务失败")
    if metric == "disk_health":
        problem = ctx.disk_problem.get(
            (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        )
        return (not problem), problem or ""
    if metric == "agent":
        down = ctx.agent_down.get(res_key(res))
        if down is None:
            # 没探测到（非 qemu / 停机 / 超出探测上限）：不当成异常
            return True, ""
        return (not down), "" if not down else i18n.tr("guest agent 无响应")
    if metric == "pve_link":
        cid = str(res.get("connection_id") or "")
        ok = ctx.link_ok.get(cid)
        if ok is None:
            return True, ""
        return ok, "" if ok else i18n.tr("无法连接该 PVE")
    return True, ""
