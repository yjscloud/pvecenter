"""P2-5：租户用量看板与周期报表订阅。

看板的数字必须与额度页同源：这里直接替换 ``quota.guest_rows``（额度页读的也是
它），验证「总量 = 各成员之和」、租户之间不串、组视图按成员聚合。

报表只验证投递时机与边界：到期的发、没到期的不发、停用租户跳过、退订后不再发。
SMTP 用假的 ``send_mail``，不碰真实网络。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import quota, usage_reports  # noqa: E402
from app.config import settings  # noqa: E402
from conftest import connect  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"
GB = 1024**3


def _make_tenant(api, tenant_id: str) -> None:
    admin = auth_headers(api)
    resp = api.post(
        "/api/tenants", json={"id": tenant_id, "name": tenant_id.upper()}, headers=admin
    )
    assert resp.status_code == 200, resp.text


def _make_user(api, username: str, tenant_id: str, role: str = "operator") -> None:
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


def _exec(sql: str, params: tuple) -> None:
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
    finally:
        conn.close()


def _seed_owner(kind: str, ref: str, username: str) -> None:
    _exec(
        "INSERT INTO resource_owner (kind, ref, username, created)"
        " VALUES (%s, %s, %s, %s)",
        (kind, ref, username, int(time.time())),
    )


def _seed_ip(node: str, vmid: int, ip: str) -> None:
    _exec(
        "INSERT INTO guest_ip (connection_id, node, vmid, ip, resolved_at)"
        " VALUES (%s, %s, %s, %s, %s)",
        ("", node, vmid, ip, int(time.time())),
    )


def _run_tick(api):
    """在**测试客户端自己的事件循环**里跑一轮报表作业。

    不能用 ``asyncio.run``：连接池与若干模块级 ``asyncio.Lock`` 都绑在
    TestClient 的 portal 循环上，换一个循环会抛
    ``bound to a different event loop``。``portal.call`` 直接复用那个循环。
    """
    return api.portal.call(usage_reports.run_tick)


def _setup(api) -> None:
    _make_tenant(api, "acme")
    _make_tenant(api, "beta")
    _make_user(api, "alice", "acme")
    _make_user(api, "bob", "beta")
    # 归属：alice = 1 vm + 1 ct；bob = 1 vm（beta，不应出现在 acme 的看板里）
    _seed_owner("vm", "-:pve1:100", "alice")
    _seed_owner("ct", "-:pve1:101", "alice")
    _seed_owner("vm", "-:pve1:200", "bob")
    _seed_ip("pve1", 100, "10.0.0.10")
    _seed_ip("pve1", 200, "10.0.0.20")


def _fake_guest_rows():
    rows = [
        {
            "connection_id": "",
            "node": "pve1",
            "vmid": 100,
            "type": "qemu",
            "cores": 2,
            "memory_bytes": 2 * GB,
            "disk_bytes": 20 * GB,
        },
        {
            "connection_id": "",
            "node": "pve1",
            "vmid": 101,
            "type": "lxc",
            "cores": 1,
            "memory_bytes": 1 * GB,
            "disk_bytes": 10 * GB,
        },
        {
            "connection_id": "",
            "node": "pve1",
            "vmid": 200,
            "type": "qemu",
            "cores": 4,
            "memory_bytes": 4 * GB,
            "disk_bytes": 40 * GB,
        },
    ]

    async def loader():
        return rows, ""

    return loader


class TestTenantUsageDashboard:
    def test_totals_and_users_do_not_leak_across_tenants(self, api, monkeypatch) -> None:
        monkeypatch.setattr(quota, "guest_rows", _fake_guest_rows())
        _setup(api)

        body = api.get("/api/tenants/acme/usage", headers=auth_headers(api)).json()

        assert body["totals"] == {
            "guests": 2,
            "vms": 1,
            "cts": 1,
            "cores": 3,
            "memory_mb": 3 * 1024,
            "disk_gb": 30,
            "ip": 1,
        }
        assert [user["username"] for user in body["users"]] == ["alice"]
        assert body["group"] == ""

    def test_group_view_and_filter(self, api, monkeypatch) -> None:
        monkeypatch.setattr(quota, "guest_rows", _fake_guest_rows())
        _setup(api)
        admin = auth_headers(api)
        created = api.post(
            "/api/user-groups",
            headers=admin,
            json={"name": "研发", "tenant_id": "acme"},
        )
        assert created.status_code in (200, 201), created.text
        group_id = created.json()["id"]
        added = api.post(
            f"/api/user-groups/{group_id}/members",
            headers=admin,
            json={"username": "alice"},
        )
        assert added.status_code in (200, 201), added.text

        body = api.get("/api/tenants/acme/usage", headers=admin).json()
        group = next(item for item in body["groups"] if item["id"] == group_id)
        assert group["member_count"] == 1
        assert group["usage"]["guests"] == 2

        filtered = api.get(
            f"/api/tenants/acme/usage?group_id={group_id}", headers=admin
        ).json()
        assert filtered["group"] == group_id
        assert filtered["totals"]["guests"] == 2

        # 组不属于该租户：404，不确认别的租户的组是否存在
        other = api.post(
            "/api/user-groups",
            headers=admin,
            json={"name": "beta-group", "tenant_id": "beta"},
        ).json()
        resp = api.get(
            f"/api/tenants/acme/usage?group_id={other['id']}", headers=admin
        )
        assert resp.status_code == 404, resp.text

    def test_tenant_admin_cannot_read_other_tenant(self, api) -> None:
        _setup(api)
        _make_user(api, "carol", "acme", role="tenant_admin")
        carol = _login(api, "carol")

        resp = api.get("/api/tenants/beta/usage", headers=carol)

        assert resp.status_code == 404, resp.text


class TestUsageReportSubscriptions:
    def test_crud_and_dry_run(self, api) -> None:
        _setup(api)
        admin = auth_headers(api)
        created = api.post(
            "/api/tenants/acme/usage/reports",
            headers=admin,
            json={
                "period": "weekly",
                "recipients": "ops@example.com",
                "enabled": True,
            },
        )
        assert created.status_code == 200, created.text
        report = created.json()
        assert report["period"] == "weekly"
        assert report["recipients"] == ["ops@example.com"]
        assert report["next_due"] > int(time.time())

        listed = api.get("/api/tenants/acme/usage/reports", headers=admin).json()
        assert [item["id"] for item in listed] == [report["id"]]

        dry = api.post(
            f"/api/tenants/acme/usage/reports/{report['id']}/run", headers=admin
        )
        assert dry.status_code == 200, dry.text
        assert dry.json()["dry_run"] is True

        removed = api.delete(
            f"/api/tenants/acme/usage/reports/{report['id']}", headers=admin
        )
        assert removed.status_code == 200, removed.text
        assert api.get("/api/tenants/acme/usage/reports", headers=admin).json() == []

    def test_tick_sends_due_report_only_once(self, api, monkeypatch) -> None:
        _setup(api)
        admin = auth_headers(api)
        report = api.post(
            "/api/tenants/acme/usage/reports",
            headers=admin,
            json={"period": "weekly", "recipients": "ops@example.com"},
        ).json()
        # 把「上次发送」拨回到期之前，模拟一个已经等满一周的订阅
        _exec(
            "UPDATE usage_reports SET last_sent = 0 WHERE id = %s", (report["id"],)
        )

        calls = []

        async def fake_send(to, subject, body, **kwargs):
            calls.append((to, subject))
            return True, "已发送"

        monkeypatch.setattr(usage_reports.mailer, "send_mail", fake_send)

        first = _run_tick(api)
        assert first["sent"] == 1, first
        assert calls and calls[0][0] == ["ops@example.com"]

        # 刚发完的订阅不再进入下一轮
        second = _run_tick(api)
        assert second["sent"] == 0

    def test_disabled_tenant_is_skipped(self, api, monkeypatch) -> None:
        _setup(api)
        admin = auth_headers(api)
        report = api.post(
            "/api/tenants/acme/usage/reports",
            headers=admin,
            json={"period": "monthly", "recipients": "ops@example.com"},
        ).json()
        _exec(
            "UPDATE usage_reports SET last_sent = 0 WHERE id = %s", (report["id"],)
        )
        assert api.put(
            "/api/tenants/acme", headers=admin, json={"status": "disabled"}
        ).status_code == 200

        sent = []

        async def fake_send(to, subject, body, **kwargs):
            sent.append(to)
            return True, "已发送"

        monkeypatch.setattr(usage_reports.mailer, "send_mail", fake_send)

        result = _run_tick(api)

        assert result["sent"] == 0
        assert result["skipped"] >= 1
        assert sent == []
