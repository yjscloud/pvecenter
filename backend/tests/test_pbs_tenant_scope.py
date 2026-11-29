"""P2-6：PBS 按租户裁剪。

三条边界：

* ``/api/pbs/overview``：管理员全量；租户只读账号拿到 ``scope='tenant'`` 的
  裁剪版 —— 仓库容量、主机负载 / 磁盘健康、任务列表全部清空（任务条目不含
  vmid，无法归属，按「未归属 = 管理员」处理）；
* ``/api/pbs/task-log``：只有管理员能看（同上）；
* ``/api/storages/pbs-summary``：归档数 / 最近备份 / 最近 vmid 只统计当前账号
  可见的归档（机器归属优先，``[owner:x]`` 标记回落）；
* ``/api/backups?vmid=``：跨租户 vmid 直接 404，不再用「200 + 空列表」泄露
  这台机器是否存在。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app.config import settings  # noqa: E402
from conftest import connect  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _make_tenant(api, tenant_id: str) -> None:
    admin = auth_headers(api)
    resp = api.post(
        "/api/tenants", json={"id": tenant_id, "name": tenant_id.upper()}, headers=admin
    )
    assert resp.status_code == 200, resp.text


def _make_role(api, role_id: str, permissions: list[str], tenant_id: str) -> None:
    admin = auth_headers(api)
    resp = api.post(
        "/api/roles",
        headers=admin,
        json={
            "id": role_id,
            "name": role_id,
            "permissions": list(permissions),
            "tenant_id": tenant_id,
        },
    )
    assert resp.status_code in (200, 201), resp.text


def _make_user(api, username: str, tenant_id: str, role: str) -> None:
    admin = auth_headers(api)
    resp = api.post(
        "/api/users",
        headers=admin,
        json={
            "username": username,
            "password": PASSWORD,
            "role": role,
            "tenant_id": tenant_id,
        },
    )
    assert resp.status_code in (200, 201), resp.text


def _login(api, username: str) -> dict:
    resp = api.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _seed_owner(kind: str, ref: str, username: str) -> None:
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO resource_owner (kind, ref, username, created)"
                " VALUES (%s, %s, %s, %s)",
                (kind, ref, username, int(time.time())),
            )
    finally:
        conn.close()


def _setup_tenant_user(api, permissions: list[str]) -> dict:
    _make_tenant(api, "acme")
    _make_role(api, "acme-reader", permissions, "acme")
    _make_user(api, "alice", "acme", "acme-reader")
    return _login(api, "alice")


def _fake_overview() -> dict:
    return {
        "configured": True,
        "thresholds": {"warn": 85, "crit": 95},
        "generated_at": 1_700_000_000,
        "connections": [
            {
                "id": "c1",
                "name": "pbs1",
                "configured": True,
                "paused": False,
                "online": True,
                "version": "3.2",
                "error": None,
                "node": {"name": "pbs1", "mem_total": 1024, "disks": [{"dev": "sda"}]},
                "datastores": [{"store": "backup", "used": 10, "total": 100}],
                "tasks": [{"upid": "UPID:1", "type": "backup"}],
            }
        ],
    }


class TestPbsOverviewScope:
    def test_admin_gets_full_payload(self, api, monkeypatch) -> None:
        from app.routers import pbs as pbs_router

        async def fake_overview(force: bool = False) -> dict:
            return _fake_overview()

        monkeypatch.setattr(pbs_router.pbs, "collect_overview", fake_overview)
        _make_tenant(api, "acme")

        body = api.get("/api/pbs/overview", headers=auth_headers(api)).json()

        assert body["scope"] == "all"
        conn = body["connections"][0]
        assert conn["datastores"] and conn["tasks"]
        assert conn["node"]["mem_total"] == 1024

    def test_tenant_view_strips_capacity_and_tasks(self, api, monkeypatch) -> None:
        from app.routers import pbs as pbs_router

        async def fake_overview(force: bool = False) -> dict:
            return _fake_overview()

        monkeypatch.setattr(pbs_router.pbs, "collect_overview", fake_overview)
        alice = _setup_tenant_user(api, ["pbs.view"])

        body = api.get("/api/pbs/overview", headers=alice).json()

        assert body["scope"] == "tenant"
        conn = body["connections"][0]
        # 接入与在线状态保留（前端据此显示「已接入 / 在线」）
        assert conn["online"] is True and conn["version"] == "3.2"
        # 平台侧明细一律不出现
        assert conn["datastores"] == []
        assert conn["tasks"] == []
        assert conn["node"] is None

    def test_tenant_cannot_read_task_log(self, api) -> None:
        alice = _setup_tenant_user(api, ["pbs.view"])

        resp = api.get("/api/pbs/task-log?upid=UPID:1", headers=alice)

        assert resp.status_code == 404, resp.text


class TestArchiveOwnership:
    def test_machine_owner_wins_over_marker(self) -> None:
        from app.routers.storages import _backup_archive_owner

        owners = {"c1:pve1:100": "alice", "c1:pve1:101": "bob"}
        # 机器已改派给 alice，标记还写着 bob：按机器归属
        assert (
            _backup_archive_owner(
                {"vmid": 100, "notes": "[owner:bob]"}, owners, "pve1", "c1"
            )
            == "alice"
        )
        # 机器已删除：标记是唯一线索
        assert (
            _backup_archive_owner(
                {"vmid": 999, "notes": "[owner:carol]"}, owners, "pve1", "c1"
            )
            == "carol"
        )
        # 既无归属也无标记：未归属 → 只对管理员可见
        assert _backup_archive_owner({"vmid": 999, "notes": ""}, owners, "pve1", "c1") is None

    def test_vmid_visibility_helper(self) -> None:
        from app.routers.backups import _vmid_visible

        owners = {"c1:pve1:100": "alice", "c1:pve1:200": "bob"}
        assert _vmid_visible(frozenset({"alice"}), owners, 100)
        assert not _vmid_visible(frozenset({"alice"}), owners, 200)
        assert not _vmid_visible(frozenset({"alice"}), owners, 999)


class TestBackupsVmidScope:
    def test_foreign_vmid_is_404(self, api) -> None:
        alice = _setup_tenant_user(api, ["vm.backup"])
        _seed_owner("vm", "c1:pve1:100", "alice")
        _seed_owner("vm", "c1:pve1:200", "bob")

        resp = api.get("/api/backups?vmid=200", headers=alice)

        # 在访问 PVE 之前就拒绝：跨租户 vmid 不确认存在
        assert resp.status_code == 404, resp.text
