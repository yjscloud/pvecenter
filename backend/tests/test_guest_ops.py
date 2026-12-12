"""面板发起的虚拟机操作态：登记、过期清理、任务结束清理、接口可见性。

模块层（``app.guest_ops``）用 ``asyncio.run`` 直接调；接口层用 ``api`` 夹具的
TestClient —— 两者不能混在同一个事件循环里，所以接口用例的操作行用同步
pymysql 直插（与 ``tests/test_metrics.py`` 同一套路）。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

import pytest

from app import database, guest_ops
from app.config import settings
from conftest import connect
from test_api_routes import api, auth_headers, user_with_permissions  # noqa: F401


async def _shutdown_pool(coro):
    try:
        return await coro
    finally:
        await database.close_pool()


def _run(coro):
    return asyncio.run(_shutdown_pool(coro))


def _exec(sql: str, params: Optional[tuple] = None) -> None:
    """同步执行一条 SQL（conftest 的 connect 是 autocommit）。

    接口用例不能借异步池：池绑在 TestClient 自己的事件循环上。
    """
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params or ())
    finally:
        conn.close()


def _insert_operation(
    *,
    vmid: int,
    kind: str = guest_ops.KIND_REBOOTING,
    connection_id: str = "",
    node: str = "pve1",
    name: str = "",
    username: str = "admin",
    started_at: Optional[float] = None,
) -> None:
    now = time.time() if started_at is None else started_at
    _exec(
        "INSERT INTO guest_operation "
        "(conn_id, node, vmid, kind, name, upid, username, started_at, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, '', %s, %s, %s)",
        (
            connection_id,
            node,
            vmid,
            kind,
            name,
            username,
            now,
            now + guest_ops.TTL_SECONDS[kind] + guest_ops.GRACE_SECONDS,
        ),
    )


@pytest.fixture()
def ops_table(clean_mysql_db):  # noqa: ARG001 - 夹具只为清库
    _run(guest_ops.init_table())
    yield


def test_record_and_clear(ops_table):  # noqa: ARG001
    async def flow():
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id="c1",
            node="pve1",
            vmid=101,
            name="web",
            upid="",
            username="alice",
        )
        items = await guest_ops.active()
        assert len(items) == 1
        assert items[0]["kind"] == "creating"
        assert items[0]["vmid"] == 101
        assert items[0]["name"] == "web"
        assert items[0]["connection_id"] == "c1"

        await guest_ops.clear("c1", "pve1", 101)
        assert await guest_ops.active() == []

    _run(flow())


def test_concurrent_records_do_not_lose_rows(ops_table):  # noqa: ARG001
    """批量并发登记一台都不许丢。

    回归（用户报的「批量关机部分设备状态不一致」）：每次登记先删「同号、别的
    节点」的旧行，再写本行。并发时两条语句的范围锁重叠，MySQL 抛
    ``1213 Deadlock``，异常被 ``except`` 吞掉 —— 一次 30 台的批量关机可能只有
    几台登记上，其余机器列表上仍是「运行中」，过一会儿才一起跳到「已关机」。

    这里用 ``bulk.CONCURRENCY`` 的并发度压一批，断言每一台都有登记行。
    """

    async def flow():
        async def one(vmid: int) -> None:
            await guest_ops.record(
                guest_ops.KIND_SHUTTING_DOWN,
                connection_id="c1",
                node="pve1",
                vmid=vmid,
                username="alice",
            )

        semaphore = asyncio.Semaphore(6)

        async def limited(vmid: int) -> None:
            async with semaphore:
                await one(vmid)

        vmid_list = [700 + index for index in range(30)]
        await asyncio.gather(*(limited(vmid) for vmid in vmid_list))

        items = await guest_ops.active()
        registered = {item["vmid"] for item in items}
        assert registered == set(vmid_list), (
            f"丢了 {sorted(set(vmid_list) - registered)} 台的操作态"
        )
        assert all(item["kind"] == guest_ops.KIND_SHUTTING_DOWN for item in items)

    _run(flow())


def test_expired_row_is_dropped(ops_table):  # noqa: ARG001
    async def flow():
        await guest_ops.record(
            guest_ops.KIND_REBOOTING,
            connection_id="c1",
            node="pve1",
            vmid=102,
            username="alice",
        )
        # 把过期时间拨到过去：active() 读取时应顺手删掉
        async with database.connect() as db:
            await db.execute(
                "UPDATE guest_operation SET expires_at = ? WHERE vmid = ?",
                (time.time() - 1, 102),
            )
            await db.commit()
        assert await guest_ops.active() == []

    _run(flow())


def test_finished_task_is_dropped(ops_table, monkeypatch):  # noqa: ARG001
    """任务成功结束 **且** 机器状态到位，才收起徽标。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=103,
            upid="UPID:pve1:0001:0001:0001:qmstart:103:root@pam:",
            username="alice",
        )
        assert await guest_ops.active() == []

    _run(flow())


def test_task_done_but_state_not_yet_keeps_row(ops_table, monkeypatch):  # noqa: ARG001
    """任务结束了、但机器还没变成 stopped：**不能**收起「关机中」。

    这是用户实际看到的乱跳：「关机中 → 运行中 → 已关机」。PVE 的
    ``/cluster/resources`` 有缓存延迟（实测十几秒），任务却几秒就结束；
    若按任务状态收起徽标，中间那段就显示成「运行中」。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 任务已结束，但机器还在 running（PVE 缓存没刷新）
            return {"status": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=105,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:105:root@pam:",
            username="alice",
        )
        items = await guest_ops.active()
        assert len(items) == 1
        assert items[0]["kind"] == "stopping"

    _run(flow())


def test_failed_task_drops_row(ops_table, monkeypatch):  # noqa: ARG001
    """任务失败结束（exitstatus 非 OK）：收起徽标，别让失败一直转圈。

    实测 ``qmshutdown`` 超时会以 stopped 结束并带
    ``VM quit/powerdown failed - got timeout``，此时机器根本没关掉。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {
                "status": "stopped",
                "exitstatus": "VM quit/powerdown failed - got timeout",
            }

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=106,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:106:root@pam:",
            username="alice",
        )
        assert await guest_ops.active() == []

    _run(flow())


def test_unknown_task_error_keeps_row(ops_table, monkeypatch):  # noqa: ARG001
    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            raise guest_ops.ProxmoxError("temporarily unavailable", 503)

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=104,
            upid="UPID:pve1:0001:0001:0001:qmstart:104:root@pam:",
            username="alice",
        )
        items = await guest_ops.active()
        assert len(items) == 1
        assert items[0]["kind"] == "starting"

    _run(flow())


# ------------------------------------------------------------------ 接口层
def test_operations_endpoint_requires_vm_view(api) -> None:  # noqa: F811
    headers = user_with_permissions(api, ["node.view"], "ops-noperm")
    resp = api.get("/api/vms/operations", headers=headers)
    assert resp.status_code == 403


def test_operations_endpoint_lists_rows(api) -> None:  # noqa: F811
    _insert_operation(vmid=201, name="web-1")
    headers = auth_headers(api)
    resp = api.get("/api/vms/operations", headers=headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["vmid"] == 201
    assert items[0]["kind"] == "rebooting"
    assert items[0]["name"] == "web-1"
    # 开始时间要带回去：前端据此判断是否「耗时较长」
    assert items[0]["started_at"] > 0


def test_operations_endpoint_hides_expired_rows(api) -> None:  # noqa: F811
    _insert_operation(vmid=202, started_at=time.time() - 10 * 3600)
    headers = auth_headers(api)
    resp = api.get("/api/vms/operations", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []


def test_operations_endpoint_keeps_slow_row_visible(api) -> None:  # noqa: F811
    """超过展示阈值、但还在缓冲期内的行必须留着。

    否则「重启中」到 5 分钟就整行消失，前端根本没机会显示「重启耗时较长」。
    """
    _insert_operation(
        vmid=204,
        started_at=time.time() - (guest_ops.TTL_SECONDS[guest_ops.KIND_REBOOTING] + 60),
    )
    headers = auth_headers(api)
    resp = api.get("/api/vms/operations", headers=headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [item["vmid"] for item in items] == [204]


def test_operations_endpoint_hides_other_users_rows(api) -> None:  # noqa: F811
    _insert_operation(vmid=203, username="someone-else")
    headers = user_with_permissions(api, ["vm.view"], "ops-viewer")
    resp = api.get("/api/vms/operations", headers=headers)
    assert resp.status_code == 200, resp.text
    # 别人的创建 / 重启不该出现在我的列表里
    assert resp.json()["items"] == []


# ------------------------------------------------------------------ QMP 运行态
def test_qmp_index_reads_node_list(monkeypatch) -> None:
    """``?full=1`` 的节点级列表 → ``{vmid: qmpstatus}``，且只做一次请求。"""
    from app import guest_qmp

    calls: List[str] = []

    class _FakeClient:
        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            calls.append(path)
            assert params == {"full": 1}
            return [
                {"vmid": 100, "qmpstatus": "io-error"},
                {"vmid": 101, "qmpstatus": "running"},
                {"vmid": 102},
            ]

    guest_qmp.clear()

    async def flow():
        mapping = await guest_qmp.node_index(_FakeClient(), "pve1", connection_id="c1")
        assert mapping == {100: "io-error", 101: "running"}
        # 第二次走缓存：同一节点 15 秒内不再打 PVE
        await guest_qmp.node_index(_FakeClient(), "pve1", connection_id="c1")
        assert len(calls) == 1

    _run(flow())


def test_qmp_index_isolated_per_connection() -> None:
    """同名节点 + 同号机器在两条连接上必须分开缓存。"""
    from app import guest_qmp

    class _Client:
        def __init__(self, state: str) -> None:
            self.state = state

        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            return [{"vmid": 100, "qmpstatus": self.state}]

    guest_qmp.clear()

    async def flow():
        a = await guest_qmp.node_index(_Client("io-error"), "pve1", connection_id="c1")
        b = await guest_qmp.node_index(_Client("running"), "pve1", connection_id="c2")
        assert a == {100: "io-error"}
        assert b == {100: "running"}

    _run(flow())


def test_qmp_index_survives_node_failure() -> None:
    """节点离线时返回空字典，不把异常抛给列表。"""
    from app import guest_qmp

    class _BrokenClient:
        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            raise guest_qmp.ProxmoxError("node offline", 503)

    guest_qmp.clear()

    async def flow():
        assert await guest_qmp.node_index(_BrokenClient(), "pve1") == {}

    _run(flow())


def test_qmp_abnormal_classification() -> None:
    from app import guest_qmp

    assert guest_qmp.is_abnormal("io-error")
    assert guest_qmp.is_abnormal("guest-panicked")
    assert not guest_qmp.is_abnormal("running")
    assert not guest_qmp.is_abnormal("prelaunch")
    assert not guest_qmp.is_abnormal(None)


def test_list_vms_returns_abnormal_qmpstatus(api) -> None:  # noqa: F811
    """列表只把**异常**的 QMP 态透出来，正常态留空。"""
    headers = auth_headers(api)
    resp = api.get("/api/vms", headers=headers)
    assert resp.status_code == 200, resp.text
    by_vmid = {row["vmid"]: row for row in resp.json()}
    # 100 正常、9000 是 shutdown（机器已停），都不该被标成异常
    assert by_vmid[100].get("qmpstatus") is None
    assert by_vmid[9000].get("qmpstatus") is None


def test_list_vms_surfaces_abnormal_qmpstatus(api) -> None:  # noqa: F811
    """运行中 + 异常态才透出；已关机的机器不透出。

    上一条只证明「正常态不报」，而它在上游根本没取到值时同样成立 ——
    这条把 100 改成 io-error，才真正钉住「异常态会被透出来」。
    """
    import test_pve_client as mock_mod
    from app import guest_qmp

    original = dict(mock_mod.QMP_STATES)
    mock_mod.QMP_STATES[100] = ("web-01", "io-error")  # 100 是运行中的机器
    guest_qmp.clear()
    try:
        rows = {
            row["vmid"]: row
            for row in api.get("/api/vms", headers=auth_headers(api)).json()
        }
        assert rows[100]["qmpstatus"] == "io-error"
        # 9000 已关机：qmpstatus 本来就是 shutdown，不该被当成异常
        assert rows[9000]["qmpstatus"] is None
    finally:
        mock_mod.QMP_STATES.clear()
        mock_mod.QMP_STATES.update(original)
        guest_qmp.clear()


# ------------------------------------------------------------------ 名称回退
#: 刚出现在 ``/cluster/resources`` 里的机器：PVE 的 ``name`` 还是空的。
VM_RUNNING_NO_NAME: Dict[str, Any] = {
    "type": "qemu",
    "node": "pve1",
    "status": "running",
    "template": 0,
    "maxcpu": 2,
    "maxmem": 2 * 1024**3,
}


def test_list_vms_uses_operation_name_before_vmid_placeholder(api) -> None:  # noqa: F811
    """PVE 还没填 name 时，列表要用面板登记的名字，别显示 ``VM 120``。

    回归（用户实见）：新建的机器先显示成 ``VM 120``，十几秒后才变成用户起的
    名字。实测 ``/cluster/resources`` 在机器刚出现时 ``name`` 是空的，而面板
    在创建时明明已经把名字登记进操作态了。
    """
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    try:
        # 模拟「机器刚出现、PVE 还没填 name」
        mock_mod.ROUTES[route] = lambda: [
            {**VM_RUNNING_NO_NAME, "vmid": 120, "id": "qemu/120"}
        ]
        _insert_operation(
            vmid=120,
            kind=guest_ops.KIND_CREATING,
            node="pve1",
            name="web-prod-01",
        )
        rows = api.get("/api/vms", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 120)
        assert row["name"] == "web-prod-01"
    finally:
        mock_mod.ROUTES[route] = original
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (120,))


def test_list_vms_prefers_registered_name_while_creating(api) -> None:  # noqa: F811
    """创建期间面板登记的名字优先于 PVE 的旧名（VMID 复用）。

    回归（真机实测）：新建 ``myname-test`` 的第一帧显示成 ``test`` —— 那是
    同一个 VMID 上一台机器的残留名字。PVE 要几秒才换成新名字，而用户在这几秒
    里看到的是「别人那台（或已删那台）的名字」。
    """
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    try:
        mock_mod.ROUTES[route] = lambda: [
            # 旧名字还挂着
            {**VM_RUNNING_NO_NAME, "vmid": 120, "id": "qemu/120", "name": "old-vm"}
        ]
        _insert_operation(
            vmid=120,
            kind=guest_ops.KIND_CREATING,
            node="pve1",
            name="web-prod-01",
        )
        rows = api.get("/api/vms", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 120)
        assert row["name"] == "web-prod-01"
    finally:
        mock_mod.ROUTES[route] = original
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (120,))


def test_list_vms_keeps_pve_name_outside_creating(api) -> None:  # noqa: F811
    """创建之外一律用 PVE 的名字 —— 面板外改的名要能如实反映。"""
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    try:
        mock_mod.ROUTES[route] = lambda: [
            {**VM_RUNNING_NO_NAME, "vmid": 120, "id": "qemu/120", "name": "renamed-in-pve"}
        ]
        _insert_operation(
            vmid=120,
            kind=guest_ops.KIND_STARTING,
            node="pve1",
            name="web-prod-01",
        )
        rows = api.get("/api/vms", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 120)
        assert row["name"] == "renamed-in-pve"
    finally:
        mock_mod.ROUTES[route] = original
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (120,))


# ------------------------------------------------------------------ 关机 / 停止
def _op_kind(vmid: int) -> Optional[str]:
    rows = _rows(vmid=vmid)
    return rows[0]["kind"] if rows else None


def test_shutdown_and_stop_are_distinguished(api) -> None:  # noqa: F811
    """「关机」登记为 shutting_down，「强制停止」登记为 stopping。

    回归（用户要求）：两种动作对用户的含义完全不同 —— 关机是通知客户机自己停
    （可能被忽略、也会超时），停止是直接掐掉 QEMU。两者都写成「正在停止」会
    让人以为系统被强杀了。
    """
    headers = auth_headers(api)
    try:
        resp = api.post("/api/vms/pve1/100/status/shutdown", headers=headers)
        assert resp.status_code == 200, resp.text
        assert _op_kind(100) == guest_ops.KIND_SHUTTING_DOWN

        resp = api.post("/api/vms/pve1/100/status/stop", headers=headers)
        assert resp.status_code == 200, resp.text
        assert _op_kind(100) == guest_ops.KIND_STOPPING
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (100,))


def test_shutdown_with_force_is_registered_as_stopping(api) -> None:  # noqa: F811
    """带 ``forceStop`` 的 shutdown 是强杀，按「停止」登记。"""
    headers = auth_headers(api)
    try:
        resp = api.post(
            "/api/vms/pve1/100/status/shutdown",
            json={"force_stop": True, "timeout": 10},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert _op_kind(100) == guest_ops.KIND_STOPPING
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (100,))


# ------------------------------------------------------------------ 删除中
def _rows(**where: Any) -> List[Dict[str, Any]]:
    """同步读操作表（接口用例共用）。"""
    sql = "SELECT vmid, kind, upid, guest_type FROM guest_operation"
    if where:
        sql += " WHERE " + " AND ".join(f"{key} = %s" for key in where)
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, tuple(where.values()))
            return [
                {
                    "vmid": row[0],
                    "kind": row[1],
                    "upid": row[2],
                    "guest_type": row[3],
                }
                for row in cursor.fetchall()
            ]
    finally:
        conn.close()


def test_delete_vm_records_deleting_operation(api) -> None:  # noqa: F811
    """点删除后，销毁任务跑完之前列表里要有「删除中」。

    destroy 是异步任务：机器在 /cluster/resources 里还要待一会儿才消失。
    不登记的话用户点完删除看不到任何变化，会以为没删掉又点一次。
    """
    import test_pve_client as mock_mod

    upid = "UPID:pve1:0000A1B8:00C3D4EB:65F00007:qmdestroy:300:root@pam:"
    mock_mod.ROUTES[
        ("GET", "/api2/json/nodes/pve1/qemu/300/status/current")
    ] = lambda: {"status": "stopped", "vmid": 300}
    mock_mod.ROUTES[("DELETE", "/api2/json/nodes/pve1/qemu/300")] = lambda: upid
    try:
        resp = api.delete("/api/vms/pve1/300", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        assert resp.json()["task"] == upid
    finally:
        mock_mod.ROUTES.pop(
            ("GET", "/api2/json/nodes/pve1/qemu/300/status/current"), None
        )
        mock_mod.ROUTES.pop(("DELETE", "/api2/json/nodes/pve1/qemu/300"), None)

    rows = _rows(vmid=300)
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "deleting"
    assert rows[0]["upid"] == upid


# ------------------------------------------------------ 容器（方案 A）
def _lxc_power_route(
    monkeypatch: Any, action: str, upid: str, vmid: int = 101
) -> None:
    """给容器的某个电源动作装一条 PVE 路由（返回 UPID）。"""
    import test_pve_client as mock_mod

    monkeypatch.setitem(
        mock_mod.ROUTES,
        ("POST", f"/api2/json/nodes/pve1/lxc/{vmid}/status/{action}"),
        lambda: upid,
    )


def test_container_shutdown_and_stop_are_distinguished(api, monkeypatch) -> None:  # noqa: F811
    """容器也按「关机 / 强制停止」分开登记，并且标明 guest_type=lxc。

    回归（方案 A）：容器此前完全不登记操作态，用户点完关机只能等列表自己
    跳变；两个动作还必须区分，否则「关机」被画成强杀。
    """
    _lxc_power_route(
        monkeypatch,
        "shutdown",
        "UPID:pve1:0000A1C1:00C3D4EF:65F00011:vzshutdown:101:root@pam:",
    )
    _lxc_power_route(
        monkeypatch,
        "stop",
        "UPID:pve1:0000A1C2:00C3D4F0:65F00012:vzstop:101:root@pam:",
    )
    headers = auth_headers(api)
    try:
        resp = api.post("/api/lxc/pve1/101/status/shutdown", headers=headers)
        assert resp.status_code == 200, resp.text
        rows = _rows(vmid=101)
        assert [r["kind"] for r in rows] == [guest_ops.KIND_SHUTTING_DOWN]
        # 探状态要调 lxc_status：没有这个字段就只能按 qemu 探，必然探不到
        assert rows[0]["guest_type"] == "lxc"

        resp = api.post("/api/lxc/pve1/101/status/stop", headers=headers)
        assert resp.status_code == 200, resp.text
        assert _op_kind(101) == guest_ops.KIND_STOPPING
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (101,))


def test_container_forced_shutdown_is_registered_as_stopping(
    api, monkeypatch
) -> None:  # noqa: F811
    """容器的带 ``forceStop`` 关机同样是强杀，按「停止」登记。"""
    _lxc_power_route(
        monkeypatch,
        "shutdown",
        "UPID:pve1:0000A1C3:00C3D4F1:65F00013:vzshutdown:101:root@pam:",
    )
    try:
        resp = api.post(
            "/api/lxc/pve1/101/status/shutdown",
            json={"force_stop": True, "timeout": 10},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        assert _op_kind(101) == guest_ops.KIND_STOPPING
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (101,))


def test_container_start_and_reboot_are_registered(api, monkeypatch) -> None:  # noqa: F811
    _lxc_power_route(
        monkeypatch,
        "start",
        "UPID:pve1:0000A1C4:00C3D4F2:65F00014:vzstart:101:root@pam:",
    )
    _lxc_power_route(
        monkeypatch,
        "reboot",
        "UPID:pve1:0000A1C5:00C3D4F3:65F00015:vzreboot:101:root@pam:",
    )
    headers = auth_headers(api)
    try:
        assert api.post("/api/lxc/pve1/101/status/start", headers=headers).status_code == 200
        assert _op_kind(101) == guest_ops.KIND_STARTING
        assert api.post("/api/lxc/pve1/101/status/reboot", headers=headers).status_code == 200
        assert _op_kind(101) == guest_ops.KIND_REBOOTING
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (101,))


def test_container_suspend_registers_nothing(api, monkeypatch) -> None:  # noqa: F811
    """挂起 / 恢复不登记：PVE 的 vzsuspend 走 CRIU，实测直接失败。

    登记一个注定失败的中间态会把界面卡在「挂起中」直到 TTL，比不显示更糟。
    """
    _lxc_power_route(
        monkeypatch,
        "suspend",
        "UPID:pve1:0000A1C6:00C3D4F4:65F00016:vzsuspend:101:root@pam:",
    )
    try:
        resp = api.post("/api/lxc/pve1/101/status/suspend", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        assert _rows(vmid=101) == []
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (101,))


def test_container_delete_records_deleting_operation(api, monkeypatch) -> None:  # noqa: F811
    """容器删除同样要出「删除中」，并标 guest_type=lxc。"""
    upid = "UPID:pve1:0000A1C7:00C3D4F5:65F00017:vzdestroy:301:root@pam:"
    import test_pve_client as mock_mod

    monkeypatch.setitem(
        mock_mod.ROUTES,
        ("GET", "/api2/json/nodes/pve1/lxc/301/status/current"),
        lambda: {"status": "stopped", "vmid": 301},
    )
    monkeypatch.setitem(
        mock_mod.ROUTES,
        ("DELETE", "/api2/json/nodes/pve1/lxc/301"),
        lambda: upid,
    )
    try:
        resp = api.delete("/api/lxc/pve1/301", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        assert resp.json()["task"] == upid
        rows = _rows(vmid=301)
    finally:
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (301,))

    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "deleting"
    assert rows[0]["upid"] == upid
    assert rows[0]["guest_type"] == "lxc"


def test_container_warnings_exitstatus_is_not_failure(ops_table, monkeypatch):  # noqa: ARG001
    """``WARNINGS: 1`` 是成功结束，不能把容器的「启动中」当场清掉。

    实测容器 ``vzstart`` 就返回 ``WARNINGS: 1``，机器正常起来了。按失败处理会
    让徽标在操作真正完成的瞬间消失，看起来像没执行。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "WARNINGS: 1"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            raise AssertionError("容器不该走 qemu_status")

        async def lxc_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 任务结束了但容器还没起来：判据没到位，行必须留着
            return {"status": "stopped"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=1401,
            upid="UPID:pve1:0001:0001:0001:vzstart:1401:root@pam:",
            username="alice",
            guest_type="lxc",
        )
        # ``WARNINGS: 1`` 不是失败：行不能被判失败清掉
        items = await guest_ops.active()
        assert [item["kind"] for item in items] == [guest_ops.KIND_STARTING]
        assert items[0]["guest_type"] == "lxc"

    _run(flow())


def test_container_settles_by_lxc_status(ops_table, monkeypatch):  # noqa: ARG001
    """容器到位判据走 ``lxc_status``，且用同一个 stopping 期望值。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            raise AssertionError("容器不该走 qemu_status")

        async def lxc_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "stopped"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("c1", "pve1", 1402)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_SHUTTING_DOWN,
            connection_id="c1",
            node="pve1",
            vmid=1402,
            upid="UPID:pve1:0001:0001:0001:vzshutdown:1402:root@pam:",
            username="alice",
            guest_type="lxc",
        )
        assert await guest_ops.active() == []
        assert guest_ops.authoritative_status("c1", "pve1", 1402) == "stopped"

    _run(flow())


def test_container_guest_type_survives_reload(ops_table):  # noqa: ARG001
    """``guest_type`` 要落库并读得回来（旧行默认 qemu）。"""

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=1403,
            username="alice",
            guest_type="lxc",
        )
        rows = await guest_ops._load()
        mine = [r for r in rows if r["vmid"] == 1403]
        assert mine[0]["guest_type"] == "lxc"

    _run(flow())
    assert _rows(vmid=1403)[0]["guest_type"] == "lxc"


def test_container_list_uses_authoritative_status(api) -> None:  # noqa: F811
    """容器列表也要用「最近一次实测」覆盖 /cluster/resources 的缓存值。

    实测：容器 ``vzstart`` 的任务 1.1 秒结束，而资源视图 3.2 秒后才变
    running。只信资源视图的话，「启动中」徽标一收起，列表先退回「已关机」
    再跳成「运行中」—— 与虚拟机此前修掉的那次倒挂是同一个毛病。
    """
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    stopped = {
        "type": "lxc",
        "node": "pve1",
        "vmid": 1404,
        "name": "ct-1404",
        "status": "stopped",
        "template": 0,
    }
    try:
        mock_mod.ROUTES[route] = lambda: [stopped]
        # 资源视图还报 stopped，但刚实测到 running（徽标已收起的那一刻）
        guest_ops._remember_status("", "pve1", 1404, "running")
        rows = api.get("/api/lxc", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 1404)
        assert row["status"] == "running"
    finally:
        mock_mod.ROUTES[route] = original
        guest_ops.forget_status("", "pve1", 1404)


# ------------------------------------------------------- 实时帧（P0 / P2）
def test_live_index_while_task_running(ops_table, monkeypatch):  # noqa: ARG001
    """任务还在跑：直接显示，不额外探机器状态（省一次往返）。"""
    calls: List[str] = []

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "running"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            calls.append("qemu_status")
            return {"status": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_REBOOTING,
            connection_id="c1",
            node="pve1",
            vmid=301,
            upid="UPID:pve1:0001:0001:0001:qmreboot:301:root@pam:",
            username="alice",
        )
        index = await guest_ops.live_index()
        assert index[("c1", "pve1", 301)]["kind"] == "rebooting"
        # 任务在跑时不必再探机器状态
        assert calls == []

    _run(flow())


def test_live_index_keeps_row_until_state_settles(ops_table, monkeypatch):  # noqa: ARG001
    """任务结束但状态没到位：实时帧仍要带操作态，否则徽标会提前消失。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running"}  # 关机任务结束了，机器还没关

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=302,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:302:root@pam:",
            username="alice",
        )
        index = await guest_ops.live_index()
        assert index[("c1", "pve1", 302)]["kind"] == "stopping"

    _run(flow())


def test_live_index_drops_row_once_settled(ops_table, monkeypatch):  # noqa: ARG001
    """状态到位后不再显示操作徽标，但实测状态要留在缓存里供帧覆盖。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "stopped"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=303,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:303:root@pam:",
            username="alice",
        )
        assert await guest_ops.live_index() == {}
        # 徽标没了，但权威状态留在缓存里：帧用它覆盖 /cluster/resources 的旧值
        assert guest_ops.authoritative_status("c1", "pve1", 303) == "stopped"

    _run(flow())


def test_live_index_drops_expired_rows(ops_table):  # noqa: ARG001
    """过期的行不该再进实时帧，否则徽标会一直挂着。"""

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=302,
            username="alice",
        )
        async with database.connect() as db:
            await db.execute(
                "UPDATE guest_operation SET expires_at = ? WHERE vmid = ?",
                (time.time() - 1, 302),
            )
            await db.commit()
        assert await guest_ops.live_index() == {}

    _run(flow())


def test_metrics_frame_carries_operation_and_qmp(ops_table, monkeypatch):  # noqa: ARG001
    """实时帧必须带操作态与异常 QMP 态 —— 这是页面能实时看到「重启中」的唯一途径。

    ``qmreboot`` 这类任务实测只活 3–5 秒，而 HTTP 轮询默认 30 秒，抓不到。
    """
    from app import guest_qmp
    from app.routers import tasks as tasks_mod

    class _FakeClient:
        """只回答采集用到的两个调用：资源清单 + 节点 QMP 列表。"""

        async def cluster_resources(self, rtype: Any = None) -> List[Dict[str, Any]]:
            return [
                {"type": "node", "node": "pve1", "status": "online", "maxcpu": 8},
                {
                    "type": "qemu", "node": "pve1", "vmid": 100,
                    "name": "web-01", "status": "running",
                },
                {
                    "type": "qemu", "node": "pve1", "vmid": 9000,
                    "name": "tpl", "status": "stopped",
                },
            ]

        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            assert params == {"full": 1}
            return [
                {"vmid": 100, "qmpstatus": "io-error"},
                # 已关机机器的 qmpstatus 本来就是 shutdown：不该被当成异常
                {"vmid": 9000, "qmpstatus": "shutdown"},
            ]

    monkeypatch.setattr(tasks_mod, "get_client", lambda: _FakeClient())
    guest_qmp.clear()

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_REBOOTING,
            connection_id="",
            node="pve1",
            vmid=100,
            name="web-01",
            username="alice",
        )
        return await tasks_mod._MetricsHub._sample()

    frame = _run(flow())

    assert frame["type"] == "metrics"
    by_vmid = {int(g["vmid"]): g for g in frame["guests"]}
    assert by_vmid[100]["operation"] == "rebooting"
    assert by_vmid[100]["operation_started_at"]
    # 异常 QMP 态只对运行中的机器透出
    assert by_vmid[100]["qmpstatus"] == "io-error"
    # 9000 已关机：既没有操作，也不该被标成异常
    assert by_vmid[9000]["operation"] is None
    assert by_vmid[9000]["qmpstatus"] is None


def test_frame_uses_authoritative_status_while_settling(ops_table, monkeypatch):  # noqa: ARG001
    """任务结束但资源视图还报旧状态时，帧要用实测状态覆盖。

    回归（用户实见）：「关机中 → 运行中 → 已关机」。`/cluster/resources`
    有十几秒缓存，任务几秒就结束；若只信它，中间那段会显示成「运行中」。
    """
    from app.routers import tasks as tasks_mod

    class _FakeClient:
        async def cluster_resources(self, rtype: Any = None) -> List[Dict[str, Any]]:
            return [
                {"type": "node", "node": "pve1", "status": "online"},
                # 资源视图仍报 running（缓存没刷新）
                {"type": "qemu", "node": "pve1", "vmid": 107,
                 "name": "vm107", "status": "running"},
            ]

        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            return []

        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 实测：已经关掉了
            return {"status": "stopped"}

    monkeypatch.setattr(tasks_mod, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="",
            node="pve1",
            vmid=107,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:107:root@pam:",
            username="alice",
        )
        return await tasks_mod._MetricsHub._sample()

    frame = _run(flow())
    guest = next(g for g in frame["guests"] if int(g["vmid"]) == 107)
    # 任务结束、状态已到位：不再显示操作态，但状态必须是实测的 stopped
    assert guest["operation"] is None
    assert guest["status"] == "stopped", guest


def test_live_index_drops_failed_task(ops_table, monkeypatch):  # noqa: ARG001
    """任务失败结束：实时帧也必须收起徽标。

    实测 ``qmshutdown`` 超时会以 stopped 结束且 exitstatus 非 OK，机器仍
    running。若实时帧继续显示「关机中」，用户会一直等一个永远不会完成的动作。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {
                "status": "stopped",
                "exitstatus": "VM quit/powerdown failed - got timeout",
            }

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STOPPING,
            connection_id="c1",
            node="pve1",
            vmid=308,
            upid="UPID:pve1:0001:0001:0001:qmshutdown:308:root@pam:",
            username="alice",
        )
        assert await guest_ops.live_index() == {}

    _run(flow())


def test_frame_status_survives_row_cleanup(ops_table, monkeypatch):  # noqa: ARG001
    """行被 active() 清掉之后，帧仍要用实测状态覆盖陈旧的资源视图。

    回归（用户实见）：「启动中 → 已关机 → 运行中」。实测时序：

        t+1.1s  任务=stopped  status/current=running  resources=stopped

    机器已经起来了，但 /cluster/resources 还报 stopped；此时 active() 已判定
    操作完成并把行删掉，帧若只信 resources 就会显示「已关机」。
    """
    from app.routers import tasks as tasks_mod

    class _FakeClient:
        async def cluster_resources(self, rtype: Any = None) -> List[Dict[str, Any]]:
            return [
                {"type": "node", "node": "pve1", "status": "online"},
                # 资源视图仍报 stopped（缓存没刷新）
                {"type": "qemu", "node": "pve1", "vmid": 109,
                 "name": "vm109", "status": "stopped"},
            ]

        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            return []

        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running"}  # 实际已经起来了

    monkeypatch.setattr(tasks_mod, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("", "pve1", 109)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="",
            node="pve1",
            vmid=109,
            upid="UPID:pve1:0001:0001:0001:qmstart:109:root@pam:",
            username="alice",
        )
        # 第一次读取：判定完成，把行删掉，同时记下实测状态
        assert await guest_ops.active() == []
        # 行已经没了，帧仍要拿到 running
        return await tasks_mod._MetricsHub._sample()

    frame = _run(flow())
    guest = next(g for g in frame["guests"] if int(g["vmid"]) == 109)
    assert guest["status"] == "running", guest
    assert guest["operation"] is None


def test_suspend_settles_on_qmpstatus_not_status(ops_table, monkeypatch):  # noqa: ARG001
    """挂起是否到位看 ``qmpstatus``，不看 ``status``。

    真实 PVE（8.x）实测：``POST .../status/suspend`` 下发的是 ``qmpause``，
    任务 1.1 秒以 ``OK`` 结束，之后

        status/current    : status=running  qmpstatus=paused  lock=None
        ?full=1           : status=running  qmpstatus=paused
        /cluster/resources: 约 5 秒后才变 paused

    ``status`` 从头到尾都是 ``running``，``lock`` 也从不挂 ``suspend``。
    按 ``status`` 判的话「挂起中」会一直挂到 TTL 然后凭空消失。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 关键是 status 仍报 running
            return {"status": "running", "qmpstatus": "paused"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("c1", "pve1", 1201)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_SUSPENDING,
            connection_id="c1",
            node="pve1",
            vmid=1201,
            upid="UPID:pve1:0001:0001:0001:qmpause:1201:root@pam:",
            username="alice",
        )
        assert await guest_ops.active() == []
        # 徽标收起了，但状态要按 qmpstatus 记成 paused：照抄 status 的话
        # 帧会把资源视图里刚变对的 paused 又按回「运行中」。
        assert guest_ops.authoritative_status("c1", "pve1", 1201) == "paused"

    _run(flow())


def test_suspend_keeps_badge_until_qmp_pauses(ops_table, monkeypatch):  # noqa: ARG001
    """任务结束了但 QEMU 还没真正暂停：继续显示「挂起中」。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running", "qmpstatus": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_SUSPENDING,
            connection_id="c1",
            node="pve1",
            vmid=1202,
            upid="UPID:pve1:0001:0001:0001:qmpause:1202:root@pam:",
            username="alice",
        )
        index = await guest_ops.live_index()
        assert index[("c1", "pve1", 1202)]["kind"] == "suspending"

    _run(flow())


def test_resume_settles_when_qmp_running(ops_table, monkeypatch):  # noqa: ARG001
    """恢复看 ``qmpstatus`` 回到 running —— 恢复前后 ``status`` 都是 running。"""

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running", "qmpstatus": "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("c1", "pve1", 1203)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_RESUMING,
            connection_id="c1",
            node="pve1",
            vmid=1203,
            upid="UPID:pve1:0001:0001:0001:qmresume:1203:root@pam:",
            username="alice",
        )
        assert await guest_ops.active() == []
        assert guest_ops.authoritative_status("c1", "pve1", 1203) == "running"

    _run(flow())


def test_frame_shows_paused_after_suspend(ops_table, monkeypatch):  # noqa: ARG001
    """挂起完成后帧要显示「已挂起」，不能被 ``status=running`` 按回「运行中」。

    回归：``active()`` 判定到位 → 行删掉；帧这边若用 ``status/current`` 的
    ``running`` 覆盖，界面就会出现「挂起中 → 运行中 → 已挂起」。
    """
    from app import guest_qmp
    from app.routers import tasks as tasks_mod

    class _FakeClient:
        async def cluster_resources(self, rtype: Any = None) -> List[Dict[str, Any]]:
            return [
                {"type": "node", "node": "pve1", "status": "online"},
                # 资源视图还停在 running（缓存没刷新）
                {"type": "qemu", "node": "pve1", "vmid": 1204,
                 "name": "vm1204", "status": "running"},
            ]

        async def get(self, path: str, params: Any = None) -> List[Dict[str, Any]]:
            return [{"vmid": 1204, "qmpstatus": "paused"}]

        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "running", "qmpstatus": "paused"}

    monkeypatch.setattr(tasks_mod, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("", "pve1", 1204)
    guest_qmp.clear()

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_SUSPENDING,
            connection_id="",
            node="pve1",
            vmid=1204,
            upid="UPID:pve1:0001:0001:0001:qmpause:1204:root@pam:",
            username="alice",
        )
        assert await guest_ops.active() == []
        return await tasks_mod._MetricsHub._sample()

    frame = _run(flow())
    guest = next(g for g in frame["guests"] if int(g["vmid"]) == 1204)
    assert guest["status"] == "paused", guest
    assert guest["operation"] is None


def test_qmp_display_status_only_rewrites_paused_running() -> None:
    """``qmpstatus`` 只在「暂停 + status=running」时改写状态。

    其它 QMP 态（shutdown / io-error …）不是挂起：拿去改 ``status`` 会把
    「已关机」写成 ``shutdown`` 这种前端认不出的值，或者把 I/O 出错的机器
    直接判成「已挂起」。
    """
    assert guest_ops.qmp_display_status("running", "paused") == "paused"
    assert guest_ops.qmp_display_status("running", "PAUSED") == "paused"
    assert guest_ops.qmp_display_status("running", "suspended") == "suspended"
    # 已是 stopped 的机器不受影响（关机后 qmpstatus 本来就是 stopped/shutdown）
    assert guest_ops.qmp_display_status("stopped", "paused") == "stopped"
    assert guest_ops.qmp_display_status("stopped", "shutdown") == "stopped"
    # 正常与异常态都不改 status
    assert guest_ops.qmp_display_status("running", "running") == "running"
    assert guest_ops.qmp_display_status("running", "io-error") == "running"
    assert guest_ops.qmp_display_status("running", None) == "running"
    assert guest_ops.qmp_display_status(None, None) == "unknown"


def test_display_status_turns_creating_shell_into_starting() -> None:
    """创建中的 ``status=unknown`` 要翻成「创建中」，不能原样显示「未知」。

    回归（用户实见）：新建虚拟机先显示「未知」，过几秒才变「运行中」。
    实测 PVE 在建机早期给 ``/cluster/resources`` 的正是这种空壳：

        t+1.5s  status=unknown  lock=None     <- 用户看到的「未知」
        t+7.7s  status=running                <- 然后突然变「运行中」

    只在**确实在创建 / 启动**时翻译：别的场景读不到状态（节点失联、机器在
    面板外被删）就该如实说「未知」，不能编一个「创建中」。
    """
    assert (
        guest_ops.display_status("unknown", None, guest_ops.KIND_CREATING)
        == "starting"
    )
    # 克隆完成后会自动开机，操作态转成 starting，这段空窗同样要翻译
    assert (
        guest_ops.display_status("unknown", None, guest_ops.KIND_STARTING)
        == "starting"
    )
    # 没有相关操作时保持原样
    assert guest_ops.display_status("unknown", None, None) == "unknown"
    assert (
        guest_ops.display_status("unknown", None, guest_ops.KIND_STOPPING)
        == "unknown"
    )
    # 已有确定状态时不受影响
    assert (
        guest_ops.display_status("running", None, guest_ops.KIND_CREATING)
        == "running"
    )
    # 挂起纠正仍然生效
    assert guest_ops.display_status("running", "paused", None) == "paused"


def test_creating_keeps_badge_through_unknown_shell(ops_table, monkeypatch):  # noqa: ARG001
    """建机任务结束后、机器仍报 unknown 时，「创建中」不能收起。

    实测：``qmclone`` 任务 0.1–0.8 秒就结束，而资源视图还会给几秒
    ``status=unknown``。按「任务结束就收」的话徽标会提前消失，列表露出
    「未知」—— 然后几秒后突然变「运行中」。
    """
    now = time.time()

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 任务结束了，但机器还没准备好
            return {"status": "unknown"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id="c1",
            node="pve1",
            vmid=1301,
            upid="UPID:pve1:0001:0001:0001:qmclone:1301:root@pam:",
            username="alice",
        )
        index = await guest_ops.live_index()
        assert index[("c1", "pve1", 1301)]["kind"] == "creating"
        # 也不该把 unknown 写进权威状态缓存（否则帧会把「未知」贴到界面上）
        assert guest_ops.authoritative_status("c1", "pve1", 1301) in (None, "")

    _run(flow())
    assert now  # 保持导入被使用


def test_creating_settles_once_machine_is_ready(ops_table, monkeypatch):  # noqa: ARG001
    """机器真的就绪（stopped / running）且过了抖动期，才收起「创建中」。"""
    now = time.time()

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "stopped"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("c1", "pve1", 1302)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id="c1",
            node="pve1",
            vmid=1302,
            upid="UPID:pve1:0001:0001:0001:qmclone:1302:root@pam:",
            username="alice",
        )
        # 抖动期内（刚登记）仍然显示「创建中」
        assert (await guest_ops.live_index()).get(("c1", "pve1", 1302))
        # 把开始时间提前到抖动期之外
        async with database.connect() as db:
            await db.execute(
                "UPDATE guest_operation SET started_at = ? WHERE vmid = ?",
                (now - 60, 1302),
            )
            await db.commit()
        assert await guest_ops.active() == []
        assert guest_ops.authoritative_status("c1", "pve1", 1302) == "stopped"

    _run(flow())


def test_starting_keeps_badge_while_status_is_unknown(ops_table, monkeypatch):  # noqa: ARG001
    """启动途中 PVE 报 ``unknown`` 时，「启动中」不能收起。

    回归（真机实测）：克隆建机在任务结束后自动开机，此时操作态已从
    ``creating`` 换成 ``starting``，而资源视图还会抖几秒 ``unknown``。
    若把它判成「未到位」直接删行，界面就露出「未知」，然后突然变「运行中」。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            return {"status": "unknown"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())
    guest_ops.forget_status("c1", "pve1", 1303)

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=1303,
            upid="UPID:pve1:0001:0001:0001:qmstart:1303:root@pam:",
            username="alice",
        )
        index = await guest_ops.live_index()
        assert index[("c1", "pve1", 1303)]["kind"] == "starting"
        # unknown 不该被当成权威状态贴出去
        assert guest_ops.authoritative_status("c1", "pve1", 1303) in (None, "")

    _run(flow())


def test_record_keep_does_not_override_creating(ops_table):  # noqa: ARG001
    """克隆后的自动开机不能把「创建中」盖成「启动中」。

    自动开机是创建流程的一步（此时还在覆盖配置 / 扩盘），盖掉之后用户几乎
    看不到「创建中」，机器看起来像「建好就直接在启动」。
    """

    async def flow():
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id="c1",
            node="pve1",
            vmid=1304,
            upid="UPID:pve1:0001:0001:0001:qmclone:1304:root@pam:",
            username="alice",
        )
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=1304,
            upid="UPID:pve1:0001:0001:0001:qmstart:1304:root@pam:",
            username="alice",
            keep=(guest_ops.KIND_CREATING,),
        )
        rows = await guest_ops._load()
        mine = [r for r in rows if r["vmid"] == 1304]
        assert len(mine) == 1
        assert mine[0]["kind"] == "creating"
        # 不带 keep 时照常覆盖（普通电源操作依赖这个）
        await guest_ops.record(
            guest_ops.KIND_STARTING,
            connection_id="c1",
            node="pve1",
            vmid=1304,
            upid="UPID:pve1:0001:0001:0001:qmstart:1304:root@pam:",
            username="alice",
        )
        rows = await guest_ops._load()
        mine = [r for r in rows if r["vmid"] == 1304]
        assert mine[0]["kind"] == "starting"

    _run(flow())


# ---------------------------------------------------- 容器创建（名称 / 占位）
def test_container_create_registers_creating_with_hostname(api) -> None:  # noqa: F811
    """容器创建要登记「创建中」，并记住用户填的 hostname。

    回归（用户实见）：新建容器时列表显示 ``CT 110`` 而不是用户指定的名字，
    且看不到「创建中 → 运行中」。两个现象同一个根因 —— 容器创建**没有登记
    操作态**，于是既没有占位行，也没有 name 的来源。
    """
    payload = {
        "node": "pve1",
        "ostemplate": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
        "storage": "local-lvm",
        "rootfs": 8,
        "memory": 512,
        "cores": 1,
        "hostname": "ct-created",
    }
    try:
        resp = api.post("/api/lxc", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        vmid = resp.json()["vmid"]
        rows = _rows(vmid=vmid)
        assert len(rows) == 1, rows
        assert rows[0]["kind"] == guest_ops.KIND_CREATING
        assert rows[0]["guest_type"] == "lxc"
        assert rows[0]["upid"].startswith("UPID:")
        # 名称要落库：列表在 PVE 写出 config 之前只能靠它
        names = {
            item["vmid"]: item["name"] for item in _run(guest_ops.active())
        }
        assert names.get(vmid) == "ct-created"
    finally:
        _exec("DELETE FROM guest_operation WHERE node = %s", ("pve1",))


def test_container_list_uses_registered_name_while_creating(api) -> None:  # noqa: F811
    """创建期间列表用面板登记的名字，而不是 ``CT <vmid>``。

    实测：``vzcreate`` 下发后 config 要几秒才写出来，这段时间
    ``/cluster/resources`` 给的 ``name`` 是空串（或者同号旧容器的残留）。
    """
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    try:
        mock_mod.ROUTES[route] = lambda: [
            {
                "type": "lxc",
                "node": "pve1",
                "vmid": 1405,
                "name": "",  # config 还没写出来
                "status": "stopped",
                "template": 0,
            }
        ]
        _insert_operation(
            vmid=1405, kind=guest_ops.KIND_CREATING, node="pve1", name="my-ct"
        )
        rows = api.get("/api/lxc", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 1405)
        assert row["name"] == "my-ct"
    finally:
        mock_mod.ROUTES[route] = original
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (1405,))


def test_container_list_keeps_pve_name_outside_creating(api) -> None:  # noqa: F811
    """创建之外一律用 PVE 的名字 —— 面板外改的名要能如实反映。"""
    import test_pve_client as mock_mod

    route = ("GET", "/api2/json/cluster/resources")
    original = mock_mod.ROUTES[route]
    try:
        mock_mod.ROUTES[route] = lambda: [
            {
                "type": "lxc",
                "node": "pve1",
                "vmid": 1406,
                "name": "renamed-in-pve",
                "status": "running",
                "template": 0,
            }
        ]
        _insert_operation(
            vmid=1406, kind=guest_ops.KIND_STARTING, node="pve1", name="stale-name"
        )
        rows = api.get("/api/lxc", headers=auth_headers(api)).json()
        row = next(r for r in rows if int(r["vmid"]) == 1406)
        assert row["name"] == "renamed-in-pve"
    finally:
        mock_mod.ROUTES[route] = original
        _exec("DELETE FROM guest_operation WHERE vmid = %s", (1406,))


def test_active_settles_many_rows_concurrently(ops_table, monkeypatch):  # noqa: ARG001
    """一批机器的到位判定要能并发跑，且各自结论互不影响。

    回归背景：``active()`` / ``live_index()`` 原来逐行串行探 PVE，批量关机
    30 台时就是 30~60 次往返排成一队 —— 各台机器的「关机中」会一台接一台
    才收起，看起来仍是「状态不一致」。改成有界并发后结论必须完全不变：
    已到位的收起、没到位的留着。
    """

    class _FakeClient:
        async def task_status(self, upid: str, node: str | None = None) -> Dict[str, Any]:
            return {"status": "stopped", "exitstatus": "OK"}

        async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
            # 偶数号的机器已经关掉了，奇数号的 PVE 还报 running（缓存没刷新）
            return {"status": "stopped" if vmid % 2 == 0 else "running"}

    monkeypatch.setattr(guest_ops, "client_for_connection", lambda _cid: _FakeClient())

    async def flow():
        vmid_list = [800 + index for index in range(12)]
        for vmid in vmid_list:
            await guest_ops.record(
                guest_ops.KIND_STOPPING,
                connection_id="c1",
                node="pve1",
                vmid=vmid,
                upid=f"UPID:pve1:0001:0001:0001:qmshutdown:{vmid}:root@pam:",
                username="alice",
            )
        alive = await guest_ops.active()
        # 只剩奇数号：偶数号已到位，应收起
        assert sorted(item["vmid"] for item in alive) == [
            vmid for vmid in vmid_list if vmid % 2
        ]

    _run(flow())
