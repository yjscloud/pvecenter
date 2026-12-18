"""frps 配置漂移告警的判定口径。

只有真正会进入 frpc 配置的规则（启用 且 未失效）才该算作「面板登记的规则」：

* 暂停的规则（``enabled = False``）本就不在 frps 上，不算漂移；
* 目标机器已删除 / 已改派导致失效（``stale``）的规则同样不进配置，列表里
  已有专门的失效提示，也不该再触发配置漂移告警。

这里按模块层写法（``asyncio.run`` + ``db``）驱动 ``frpalerts.evaluate``，与
test_alert_owner_routing 一致。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app import (  # noqa: E402
    alerting,
    database,
    frp,
    frpalerts,
    frpmon,
    notifications,
    ownership,
    prefs,
    store,
)

NODE, VMID = "pve", 404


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
    _run(frpmon.init_table())
    _run(prefs.init_table())
    yield


def _wire(monkeypatch, *, online: List[str]) -> List[str]:
    """换掉网关读数与投递，返回本轮触发过的指标名。"""
    fired_metrics: List[str] = []

    async def fake_probe_many(servers, *, timeout=4.0):
        return {
            str(s.get("id") or ""): {"configured": True, "connected": True}
            for s in servers
        }

    async def fake_detail(server, *, timeout=6.0, force=False):
        return {
            "configured": True,
            "connected": True,
            "proxies": [{"name": n, "online": True, "phase": "online"} for n in online],
            "gateway": {},
        }

    async def no_drops(*args, **kwargs):
        return []

    async def no_spikes(*args, **kwargs):
        return []

    async def fake_dispatch(*args, **kwargs):
        return True, "已发送"

    async def fake_record(entry, **kwargs):
        fired_metrics.append(str(entry.get("metric") or ""))

    monkeypatch.setattr(frpmon, "probe_many", fake_probe_many)
    monkeypatch.setattr(frpmon, "detail", fake_detail)
    monkeypatch.setattr(frpmon, "client_drops", no_drops)
    monkeypatch.setattr(frpmon, "proxy_spikes", no_spikes)
    monkeypatch.setattr(alerting, "dispatch", fake_dispatch)
    monkeypatch.setattr(alerting, "record", fake_record)
    return fired_metrics


def _server() -> Dict[str, Any]:
    return {
        "id": "srv-drift",
        "name": "drift-gw",
        "server_addr": "203.0.113.20",
        "server_port": 7000,
        "gateway_url": "https://203.0.113.20:9443",
        "gateway_token": "token",
    }


def test_stale_rule_on_deleted_guest_does_not_trigger_drift_alert(db, monkeypatch) -> None:
    """目标机器已被删除（归属表里已无记录）→ 规则失效，不触发配置漂移告警。"""
    fired: List[str] = []
    _run(frp.save_servers([_server()]))
    ref = ownership.vm_ref("c1", NODE, VMID)
    _run(
        frp.save_rules(
            [
                {
                    "username": "alice",
                    "name": "web",
                    "local_ip": "10.0.0.5",
                    "local_port": 80,
                    "remote_port": 40001,
                    "guest_ref": ref,
                    "server_id": "srv-drift",
                }
            ]
        )
    )
    fired = _wire(monkeypatch, online=[])

    events = _run(frpalerts.evaluate("admin"))

    assert not any(e.get("metric") == frpalerts.METRIC_DRIFT for e in events)
    assert frpalerts.METRIC_DRIFT not in fired


def test_paused_rule_does_not_trigger_drift_alert(db, monkeypatch) -> None:
    fired = _wire(monkeypatch, online=[])
    _run(frp.save_servers([_server()]))
    _run(
        frp.save_rules(
            [
                {
                    "username": "alice",
                    "name": "web",
                    "local_ip": "10.0.0.5",
                    "local_port": 80,
                    "remote_port": 40001,
                    "enabled": False,
                    "server_id": "srv-drift",
                }
            ]
        )
    )

    events = _run(frpalerts.evaluate("admin"))

    assert not any(e.get("metric") == frpalerts.METRIC_DRIFT for e in events)
    assert frpalerts.METRIC_DRIFT not in fired


def test_enabled_rule_missing_on_frps_still_triggers_drift_alert(db, monkeypatch) -> None:
    """对照：启用且未失效的规则在 frps 上确实缺失时，仍要报配置漂移。"""
    fired = _wire(monkeypatch, online=[])
    _run(frp.save_servers([_server()]))
    _run(
        frp.save_rules(
            [
                {
                    "username": "alice",
                    "name": "web",
                    "local_ip": "10.0.0.5",
                    "local_port": 80,
                    "remote_port": 40001,
                    "guest_ref": "",
                    "server_id": "srv-drift",
                }
            ]
        )
    )

    events = _run(frpalerts.evaluate("admin"))

    assert any(e.get("metric") == frpalerts.METRIC_DRIFT for e in events)
    assert frpalerts.METRIC_DRIFT in fired
