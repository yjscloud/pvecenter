"""新增告警指标：取值、量纲、状态判定与对象身份。

这批指标的数据源彼此不同（节点状态、备份任务、历史速率、容量曲线、SMART、
agent 探测），但对外必须是一套一致的行为：

* 阈值按各自量纲保存（备份 168 小时不能被夹成 100）；
* 状态型指标不比较阈值；
* 存储池 / 连接是新的对象类型，ref 必须能与告警状态行互相还原；
* 「连接不可达」在资源清单为空时也要能报（那正是它该报的时候）。

纯函数部分不碰库；最后几个用例走 :func:`alerting.evaluate`，与
test_alert_rule_scope 用同一套 asyncio + db 夹具。
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app import alertmetrics, alerting, database, notifications, ownership, store  # noqa: E402


# ---------------------------------------------------------------- 纯函数
def test_threshold_keeps_its_own_scale() -> None:
    """阈值量纲跟着指标走：小时 / 天 / 倍率都不能被夹进 1..100。"""
    assert alerting.normalise_rule(
        {"target_type": "vm", "metric": "backup_age", "threshold": 168}
    )["threshold"] == 168
    assert alerting.normalise_rule({"metric": "forecast", "threshold": 30})[
        "threshold"
    ] == 30
    assert alerting.normalise_rule({"metric": "load", "threshold": 3.5})[
        "threshold"
    ] == pytest.approx(3.5)
    # 百分比仍夹在 1..100
    assert alerting.normalise_rule({"metric": "cpu", "threshold": 120})["threshold"] == 100
    assert alerting.normalise_rule({"metric": "cpu", "threshold": 0})["threshold"] == 1


def test_metric_and_target_type_must_match() -> None:
    """配错组合时退回该对象类型的默认指标，而不是留一条永远匹配不到的规则。"""
    storage = alerting.normalise_rule(
        {"target_type": "storage", "metric": "cpu", "threshold": 85}
    )
    assert storage["metric"] == "storage"
    conn = alerting.normalise_rule({"target_type": "connection", "metric": "mem"})
    assert conn["metric"] == "pve_link"
    # 反过来：存储池指标不能落在虚拟机上
    vm = alerting.normalise_rule({"target_type": "vm", "metric": "storage"})
    assert vm["metric"] == "cpu"


def test_format_uses_metric_units() -> None:
    assert alertmetrics.format_value("cpu", 88.04) == "88.0%"
    assert alertmetrics.format_value("load", 2.126) == "2.13×"
    assert alertmetrics.format_value("backup_age", 36.5) == "36.5 小时"
    assert alertmetrics.format_value("net", 12.34) == "12.3 MB/s"
    assert alertmetrics.format_value("forecast", 6) == "6.0 天"
    assert alertmetrics.format_threshold("backup_age", 168) == "168 小时"
    assert alertmetrics.threshold_number("backup_age", 168) == "168"
    assert alertmetrics.unit_suffix("net") == " MB/s"


def test_forecast_direction_is_inverted() -> None:
    """容量预测是「剩得少才告警」，与其余指标方向相反。"""
    assert alertmetrics.exceeds("forecast", 3, 7) is True
    assert alertmetrics.exceeds("forecast", 30, 7) is False
    assert alertmetrics.exceeds("cpu", 90, 80) is True
    assert alertmetrics.exceeds("cpu", 70, 80) is False


def test_measure_node_status_metrics() -> None:
    ctx = alertmetrics.MetricsContext(
        node_status={
            ("a", "pve"): {
                "swap": {"total": 1000, "used": 600},
                "rootfs": {"total": 100, "used": 91},
                "loadavg": ["8.0", "4.0", "2.0"],
                "cpuinfo": {"cpus": 4},
            }
        }
    )
    node = {"type": "node", "node": "pve", "connection_id": "a"}
    assert alertmetrics.measure("swap", node, ctx) == pytest.approx(60.0)
    assert alertmetrics.measure("rootfs", node, ctx) == pytest.approx(91.0)
    assert alertmetrics.measure("load", node, ctx) == pytest.approx(2.0)
    # 没配置 swap 的机器 total=0：没有数据，不能当成 0%
    ctx.node_status[("a", "pve")]["swap"] = {"total": 0, "used": 0}
    assert alertmetrics.measure("swap", node, ctx) is None


def test_measure_storage_and_rates(monkeypatch) -> None:
    # 真实 recent_rates 的键是**整数** vmid，资源里的 vmid 又常是字符串：
    # 采集时归一化，取值时才能命中（否则 net/io 规则永远「没数据」）。
    async def fake_rates(since):
        return {("a", "pve", 103): {"net": 2 * 1024 * 1024, "io": 1024 * 1024}}

    monkeypatch.setattr(alertmetrics.metrics, "recent_rates", fake_rates)
    ctx = alertmetrics.MetricsContext()
    _run(alertmetrics._prefetch_rates({"a": _Client()}, [], ctx))
    pool = {"type": "storage", "storage": "local-lvm", "node": "pve", "connection_id": "a",
            "disk": 900, "maxdisk": 1000}
    assert alertmetrics.measure("storage", pool, ctx) == pytest.approx(90.0)
    vm = {"type": "qemu", "vmid": 103, "node": "pve", "connection_id": "a"}
    assert alertmetrics.measure("net", vm, ctx) == pytest.approx(2.0)
    assert alertmetrics.measure("io", vm, ctx) == pytest.approx(1.0)
    # 资源里的 vmid 是字符串（API 反序列化后很常见）时也要命中同一条速率
    assert alertmetrics.measure("net", {**vm, "vmid": "103"}, ctx) == pytest.approx(2.0)
    # 没采到速率就是「本轮没数据」，不能变成 0 MB/s
    assert alertmetrics.measure("net", {**vm, "vmid": 999}, ctx) is None


def test_node_net_comes_from_rrddata(monkeypatch) -> None:
    """节点没有 netin/netout 计数器，只能取 RRD 里 PVE 算好的每秒速率。"""

    async def fake_rates(since):
        return {}

    monkeypatch.setattr(alertmetrics.metrics, "recent_rates", fake_rates)
    node = {"type": "node", "node": "pve", "connection_id": "a", "status": "online"}
    client = _Client(
        [node],
        rrd=[
            {"time": 1, "netin": 100.0, "netout": 200.0},
            {"time": 2, "netin": 1024.0 * 1024.0, "netout": 2 * 1024.0 * 1024.0},
            {"time": 3, "netin": None, "netout": None},
        ],
    )
    ctx = alertmetrics.MetricsContext()
    _run(alertmetrics._prefetch_rates({"a": client}, [node], ctx))
    assert alertmetrics.measure("net", node, ctx) == pytest.approx(3.0)
    # 节点层面 PVE 不提供磁盘吞吐：要按「没数据」处理，而不是 0 MB/s
    assert alertmetrics.measure("io", node, ctx) is None


def test_io_metric_is_guest_only() -> None:
    """节点没有磁盘 IO 数据源，规则编辑器里也不该把 io 挂在节点上。"""
    assert alertmetrics.METRIC_SPECS["io"].targets == ("vm",)
    rule = alerting.normalise_rule(
        {"target_type": "node", "metric": "io", "threshold": 50}
    )
    assert rule["metric"] == "cpu"


def test_measure_backup_age() -> None:
    now = time.time()
    ctx = alertmetrics.MetricsContext(
        backup_tasks={
            ("a", "pve", "103"): (now - 10 * 3600, now - 10 * 3600, False),
            ("a", "pve", "104"): (None, None, False),
        }
    )
    vm = {"type": "qemu", "vmid": 103, "node": "pve", "connection_id": "a"}
    assert alertmetrics.measure("backup_age", vm, ctx) == pytest.approx(10.0, abs=0.1)
    # 一周内一次成功都没有：按「从未备份」报，而不是静默
    never = {**vm, "vmid": 104}
    assert (alertmetrics.measure("backup_age", never, ctx) or 0) > 8760


def test_backup_tasks_beyond_a_week_still_count() -> None:
    """9 天前备份过的机器必须能算出 216 小时，而不是「未测到」。"""
    now = time.time()
    node = {"type": "node", "node": "pve", "connection_id": "a", "status": "online"}
    tasks = [
        {"id": "103", "type": "vzdump", "status": "OK", "starttime": now - 9 * 86400},
        {"id": "104", "type": "vzdump", "status": "OK", "starttime": now - 8 * 86400},
        # 还在跑的任务（没有 status）：不能被当成「最近一次失败」
        {"id": "105", "type": "vzdump", "status": None, "starttime": now - 60},
        # 更早的失败已经过期，不该继续挂着
        {"id": "106", "type": "vzdump", "status": "job errors", "starttime": now - 30 * 86400},
    ]
    client = _Client([node], tasks=tasks)
    ctx = alertmetrics.MetricsContext()
    _run(alertmetrics._prefetch_backup_tasks({"a": client}, [node], ctx))

    old = {"type": "qemu", "vmid": 103, "node": "pve", "connection_id": "a"}
    assert alertmetrics.measure("backup_age", old, ctx) == pytest.approx(216.0, abs=0.1)
    assert alertmetrics.state_ok("backup", old, ctx)[0] is True
    running = {**old, "vmid": 105}
    assert alertmetrics.state_ok("backup", running, ctx)[0] is True
    stale_failure = {**old, "vmid": 106}
    assert alertmetrics.state_ok("backup", stale_failure, ctx)[0] is True


def test_forecast_days_from_history() -> None:
    hour = 3600
    # 每小时多 1 GiB，已用 4 GiB / 共 48 GiB -> 还剩 44 小时，约 1.83 天
    GiB = 1024 ** 3
    points = [(i * hour, i * GiB, 48 * GiB) for i in range(5)]
    assert alertmetrics._forecast_days(points) == pytest.approx(44 / 24, abs=0.05)
    # 没在涨：给一个极大值（确定不会被写满），而不是「没测到」
    flat = [(i * hour, 10 * GiB, 48 * GiB) for i in range(5)]
    assert alertmetrics._forecast_days(flat) == pytest.approx(9999.0)
    assert alertmetrics._forecast_days(points[:2]) is None


def test_state_metrics() -> None:
    ctx = alertmetrics.MetricsContext(
        disk_problem={("a", "pve"): "磁盘状态异常：/dev/sda"},
        agent_down={("a", "pve", "103"): True},
        link_ok={"a": False},
        backup_tasks={("a", "pve", "105"): (time.time(), time.time(), True)},
    )
    node = {"type": "node", "node": "pve", "connection_id": "a", "status": "online"}
    assert alertmetrics.state_ok("offline", node, ctx)[0] is True
    ok, detail = alertmetrics.state_ok("disk_health", node, ctx)
    assert ok is False and "/dev/sda" in detail
    vm = {"type": "qemu", "vmid": 103, "node": "pve", "connection_id": "a",
          "status": "running"}
    assert alertmetrics.state_ok("agent", vm, ctx)[0] is False
    link = {"type": "connection", "connection_id": "a", "status": "online"}
    assert alertmetrics.state_ok("pve_link", link, ctx)[0] is False
    failed = {**vm, "vmid": 105}
    assert alertmetrics.state_ok("backup", failed, ctx)[0] is False
    # 没探测到的对象不当成异常（例如超出 agent 探测上限）
    assert alertmetrics.state_ok("agent", {**vm, "vmid": 999}, ctx)[0] is True


def test_storage_and_connection_refs_roundtrip() -> None:
    shared = {"type": "storage", "storage": "nfs", "node": "pve1",
              "connection_id": "a", "shared": True}
    local = {"type": "storage", "storage": "local", "node": "pve2",
             "connection_id": "a", "shared": False}
    assert alerting.target_ref_of(shared, "storage") == "a:storage:nfs"
    assert alerting.target_ref_of(local, "storage") == "a:storage:local@pve2"
    row = {
        "target_type": "storage",
        "target": alerting._label(local, "storage"),
        "connection_id": "a",
        "node": "pve2",
    }
    assert alerting.alarm_subject_of_row(row) == alerting.target_ref_of(local, "storage")

    conn = {"type": "connection", "connection_id": "a", "name": "a"}
    assert alerting.target_ref_of(conn, "connection") == "a:connection"
    assert alerting.alarm_subject_of_row(
        {"target_type": "connection", "target": "a", "connection_id": "a"}
    ) == "a:connection"


# ---------------------------------------------------------------- 走评估循环
PASSWORD = "Unit-Test-Pa55word"


async def _shutdown_pool(coro):
    try:
        return await coro
    finally:
        await database.close_pool()


def _run(coro):
    return asyncio.run(_shutdown_pool(coro))


@pytest.fixture()
def db(clean_mysql_db):
    _run(store.init_db())
    _run(ownership.init_table())
    _run(alerting.init_table())
    _run(notifications.init_table())
    yield


class _FakeConn:
    configured = True
    host = "10.0.0.1"


class _Client:
    """只有本组用例用到的那几个方法；没实现的调用一律抛错（暴露误用）。"""

    def __init__(self, resources=None, *, fail_resources=False, status=None,
                 tasks=None, ping_ok=True, link=True, rrd=None):
        self.conn = _FakeConn()
        self._resources = resources or []
        self._fail = fail_resources
        self._status = status or {}
        self._tasks = tasks or []
        self._ping_ok = ping_ok
        self._link = link
        self._rrd = rrd or []

    async def cluster_resources(self):
        if self._fail:
            raise RuntimeError("connection refused")
        return list(self._resources)

    async def node_status(self, node):
        return self._status

    async def node_rrddata(self, node, timeframe="hour"):
        return list(self._rrd)

    async def get(self, path, params=None, **kwargs):
        if path.endswith("/tasks"):
            return list(self._tasks)
        if path.endswith("/disks/list"):
            return []
        if path.endswith("/disks/zfs"):
            return []
        raise AssertionError(f"unexpected GET {path}")

    async def qemu_agent_ping(self, node, vmid):
        if not self._ping_ok:
            raise RuntimeError("agent not running")
        return {}

    async def version(self):
        if not self._link:
            raise RuntimeError("unreachable")
        return {"version": "8.2"}


async def _as_list(rules):
    return rules


def _wire(monkeypatch, client, rules, sent: List[str]) -> None:
    monkeypatch.setattr(
        alerting, "all_connection_clients",
        lambda: [({"id": "a"}, client)],
    )
    monkeypatch.setattr(alerting, "requested_connection", lambda: "")
    monkeypatch.setattr(alerting, "_default_connection_id", lambda: "a")
    monkeypatch.setattr(alerting, "load_rules", lambda: _as_list(rules))

    async def fake_dispatch(owner, feishu, email_cfg, title, text, card,
                            webhook=None, context=None, source=""):
        sent.append(title)
        return True, "已发送"

    async def fake_ip(client, node, vmid):
        return ""

    monkeypatch.setattr(alerting, "dispatch", fake_dispatch)
    monkeypatch.setattr(alerting, "resolve_vm_ip", fake_ip)


def _rule(**over: Any) -> Dict[str, Any]:
    rule = {
        "id": "m1",
        "username": "admin",
        "name": "指标规则",
        "target_type": "node",
        "target": "*",
        "metric": "cpu",
        "threshold": 80,
        "enabled": True,
    }
    rule.update(over)
    return rule


def test_swap_alert_fires_from_node_status(db, monkeypatch) -> None:
    """Swap 用量只在 /nodes/{node}/status 里：规则要能从那里取到数。"""
    sent: List[str] = []
    node = {"type": "node", "node": "pve", "status": "online"}
    client = _Client(
        [node],
        status={"swap": {"total": 4096, "used": 3072}, "cpuinfo": {"cpus": 8}},
    )
    _wire(monkeypatch, client, [_rule(metric="swap", threshold=50)], sent)

    fired = _run(alerting.evaluate())

    assert len(fired) == 1
    assert fired[0]["metric"] == "swap"
    assert fired[0]["value"] == pytest.approx(75.0)


def test_storage_alert_fires_and_shared_pool_reports_once(db, monkeypatch) -> None:
    """共享存储在每个节点各一行，但它是同一个池：只能报一条。"""
    sent: List[str] = []
    resources = [
        {"type": "storage", "storage": "nfs", "node": "pve1", "shared": True,
         "active": True, "disk": 950, "maxdisk": 1000},
        {"type": "storage", "storage": "nfs", "node": "pve2", "shared": True,
         "active": True, "disk": 950, "maxdisk": 1000},
    ]
    _wire(monkeypatch, _Client(resources),
          [_rule(target_type="storage", metric="storage", threshold=85)], sent)

    fired = _run(alerting.evaluate())

    assert len(fired) == 1
    assert fired[0]["target"] == "nfs"


def test_connection_alert_fires_even_when_resources_are_empty(db, monkeypatch) -> None:
    """PVE 全掉线时资源清单是空的 —— 但「连接不可达」恰恰要在这时报出来。"""
    sent: List[str] = []
    client = _Client(fail_resources=True, link=False)
    _wire(monkeypatch, client,
          [_rule(target_type="connection", metric="pve_link", threshold=0)], sent)

    fired = _run(alerting.evaluate())

    assert len(fired) == 1
    assert fired[0]["target_type"] == "connection"
    assert fired[0]["target"] == "a"


def test_agent_down_alert(db, monkeypatch) -> None:
    sent: List[str] = []
    vm = {"type": "qemu", "vmid": 103, "node": "pve", "name": "web-1",
          "status": "running", "disk": 0, "maxdisk": 100}
    client = _Client([vm], ping_ok=False)
    _wire(monkeypatch, client,
          [_rule(target_type="vm", metric="agent", threshold=0)], sent)

    fired = _run(alerting.evaluate())

    assert len(fired) == 1
    assert fired[0]["metric"] == "agent"


def test_recovery_reports_current_value_not_the_alarm_snapshot(
    db, monkeypatch
) -> None:
    """恢复通知的「当前值」必须是回落后的实测值，不能是告警当时那份。

    历史缺陷：本轮实测值只在**超阈值**时才写进 ``measured``（评估循环里
    ``if not exceeds(...): continue``），恢复时那里永远查不到该对象，于是回落成
    ``alert_active.value`` —— 卡片上出现「当前值 18.2 MB/s（阈值 10.0 MB/s）
    已恢复」，看起来像告警根本没解除。
    """
    contexts: List[Dict[str, Any]] = []

    def _node(pct: float) -> Dict[str, Any]:
        return {
            "type": "node",
            "node": "pve",
            "status": "online",
            "cpu": pct / 100.0,
        }

    client = _Client([_node(92)])
    _wire(monkeypatch, client, [_rule(threshold=80)], [])
    # _wire 的假 dispatch 只记标题，这里换成连 context 一起记的版本
    async def fake_dispatch(owner, feishu, email_cfg, title, text, card,
                            webhook=None, context=None, source=""):
        contexts.append(dict(context or {}))
        return True, "已发送"

    monkeypatch.setattr(alerting, "dispatch", fake_dispatch)

    fired = _run(alerting.evaluate())
    assert fired and fired[0]["value"] == pytest.approx(92.0)

    # 指标回落到 20%，连续三轮正常后发恢复
    client._resources = [_node(20)]
    for _ in range(alerting.RECOVERY_CONFIRM_CYCLES):
        _run(alerting.evaluate())

    recovery = [ctx for ctx in contexts if ctx.get("level") == "recovery"]
    assert recovery, "连续确认正常后应发出恢复通知"
    assert recovery[-1]["value"] == "20.0", "恢复通知要展示回落后的实测值"

    # 历史记录里也不该再是 0（取不到值时写进去的那个占位）
    rows = _run(alerting.history(limit=10))
    recorded = [row for row in rows if row.get("kind") == "recovery"]
    assert recorded and recorded[0]["value"] == pytest.approx(20.0)


def test_recovery_uses_the_threshold_in_force_now(db, monkeypatch) -> None:
    """告警期间把阈值调高后恢复，恢复卡片上的阈值也要跟着变。

    否则 92% 的读数会和旧阈值 80% 一起印在「已恢复」卡片上，还是「当前值高于
    阈值却没在告警」的自相矛盾 —— 与恢复值取到旧快照是同一类问题。
    """
    contexts: List[Dict[str, Any]] = []

    def _node(pct: float) -> Dict[str, Any]:
        return {
            "type": "node",
            "node": "pve",
            "status": "online",
            "cpu": pct / 100.0,
        }

    rule = _rule(threshold=80)
    client = _Client([_node(92)])
    _wire(monkeypatch, client, [rule], [])

    async def fake_dispatch(owner, feishu, email_cfg, title, text, card,
                            webhook=None, context=None, source=""):
        contexts.append(dict(context or {}))
        return True, "已发送"

    monkeypatch.setattr(alerting, "dispatch", fake_dispatch)

    assert _run(alerting.evaluate())

    # 告警还挂着的时候把阈值上调到 95：92% 不再算超限，恢复通知里的阈值
    # 必须是 95，不能是告警行里那会儿记下的 80。
    rule["threshold"] = 95
    for _ in range(alerting.RECOVERY_CONFIRM_CYCLES):
        _run(alerting.evaluate())

    recovery = [ctx for ctx in contexts if ctx.get("level") == "recovery"]
    assert recovery, "阈值上调后应发出恢复通知"
    assert recovery[-1]["value"] == "92.0"
    assert recovery[-1]["threshold"] == "95", "阈值要是这一轮生效的那个"


def test_resource_pass_keeps_other_sources_active_alerts(db) -> None:
    """资源巡检不许清掉别的来源的告警状态。

    历史缺陷：恢复分支拿的是 ``load_active()`` 全表，凡是 ``alarm_subject_of_row``
    还原不出预期 key 的行都当成「升级前遗留」静默删除。frp / 端口 / PBS 的 key
    尾段由各自模块自造（frp 是 ``sid:spike:proxy``），永远对不上，于是每分钟被
    清一次 —— 30 分钟冷却是摆设，同一条告警每轮都按首次发出去，收件箱里是
    「14:39 → 16:16 连发 8 条流量突增」。
    """
    now = int(time.time())
    frp_key = alerting.alarm_key("admin", "frp-gateway", "s1:spike:pve3_http_nas")
    res_key = alerting.alarm_key("admin", "stale-rule", "a:pve:100")

    def _state(rule_id: str, source: str, target: str) -> Dict[str, Any]:
        return {
            "username": "admin",
            "rule_id": rule_id,
            "rule_name": "x",
            "target_type": "host",
            "target": target,
            "metric": "frp_traffic_spike" if source == "frp" else "cpu",
            "value": 1.0,
            "threshold": 1.0,
            "node": "",
            "ip": "",
            "vmid": None,
            "ts": now,
            "notify_source": source,
        }

    async def _run_all():
        await alerting.mark_active(frp_key, _state("frp-gateway", "frp", "s1/spike"))
        # 资源来源的旧规则状态：规则已不存在 → 这才是该被清掉的那种行
        await alerting.mark_active(res_key, _state("stale-rule", "resource", "a:pve:100"))
        return await alerting.evaluate()

    # 没有任何规则时走「规则全停用」分支；再走一次有规则的分支
    _run(_run_all())
    active = _run(alerting.load_active())
    assert frp_key in active, "frp 的活动告警不能被资源巡检清掉"
    assert res_key not in active, "资源来源的孤儿状态照旧要清理"
