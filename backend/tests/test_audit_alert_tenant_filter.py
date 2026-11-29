"""审计 / 告警的「管理员按租户筛选」与跨租户可见策略（P2-8）。

规则：

* 管理员默认看全平台，可以再用 ``tenant_id`` 收窄到某个租户的成员；
  ``username`` 与 ``tenant_id`` 取交集（问一个不在该租户里的人 → 空，不是放开）；
* 租户管理员 / 普通成员传 ``tenant_id`` 不生效（既不能扩大也不能缩小自己
  已有的范围），越权索取别人的用户名仍走原来的 403；
* 不存在的租户 id 返回空结果而不是全量 —— 漏掉这一支就等于用一个拼错的
  筛选值换来了整张表。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app.config import settings  # noqa: E402
from conftest import connect  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"
TS = 1_700_000_000.0


def _exec(sql: str, params: tuple) -> None:
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
    finally:
        conn.close()


def _insert_audit(username: str, action: str) -> None:
    _exec(
        "INSERT INTO audit_log"
        " (timestamp, username, action, target, result, detail, ip)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (TS, username, action, "pve1/100", "success", "", "10.0.0.1"),
    )


def _insert_alert(username: str, rule_name: str) -> None:
    _exec(
        "INSERT INTO alert_history"
        " (username, rule_id, rule_name, target_type, target, metric, value,"
        "  threshold, result, detail, kind, ts)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            username,
            "r1",
            rule_name,
            "node",
            "pve1",
            "cpu",
            95.0,
            90.0,
            "fired",
            "CPU 95% 超过阈值 90%",
            "alarm",
            int(TS),
        ),
    )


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


def _setup_two_tenants(api) -> None:
    _make_tenant(api, "acme")
    _make_tenant(api, "beta")
    for tenant_id, username in (("acme", "alice"), ("beta", "bob")):
        _make_role(api, f"{username}-reader", ["audit.view", "alert.view"], tenant_id)
        _make_user(api, username, tenant_id, f"{username}-reader")


class TestAuditTenantFilter:
    def test_admin_narrows_audit_to_one_tenant(self, api) -> None:
        _setup_two_tenants(api)
        _insert_audit("alice", "vm.start")
        _insert_audit("bob", "vm.stop")

        body = api.get("/api/audit?tenant_id=acme", headers=auth_headers(api)).json()

        assert body["scope"] == "all", body
        assert body["items"], body
        assert {item["username"] for item in body["items"]} == {"alice"}

    def test_tenant_and_username_are_intersected(self, api) -> None:
        _setup_two_tenants(api)
        _insert_audit("alice", "vm.start")
        _insert_audit("bob", "vm.stop")
        admin = auth_headers(api)

        # alice 在 acme：正常命中
        ok = api.get("/api/audit?tenant_id=acme&username=alice", headers=admin)
        assert ok.status_code == 200, ok.text
        assert {item["username"] for item in ok.json()["items"]} == {"alice"}

        # bob 不在 acme：交集为空，不能因为「指定了用户名」就绕过租户条件
        empty = api.get("/api/audit?tenant_id=acme&username=bob", headers=admin)
        assert empty.status_code == 200, empty.text
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0

    def test_unknown_tenant_returns_empty_not_everything(self, api) -> None:
        _setup_two_tenants(api)
        _insert_audit("alice", "vm.start")

        body = api.get(
            "/api/audit?tenant_id=does-not-exist", headers=auth_headers(api)
        ).json()

        assert body["items"] == []
        assert body["total"] == 0

    def test_tenant_admin_cannot_widen_scope_with_tenant_param(self, api) -> None:
        _setup_two_tenants(api)
        _insert_audit("alice", "vm.start")
        _insert_audit("bob", "vm.stop")
        alice = _login(api, "alice")

        body = api.get("/api/audit?tenant_id=beta", headers=alice).json()

        assert body["scope"] == "own", body
        assert {item["username"] for item in body["items"]} == {"alice"}
        assert "vm.stop" not in {item["action"] for item in body["items"]}

    def test_actions_and_export_follow_the_same_filter(self, api) -> None:
        _setup_two_tenants(api)
        _insert_audit("alice", "vm.start")
        _insert_audit("bob", "vm.stop")
        admin = auth_headers(api)

        facets = api.get("/api/audit/actions?tenant_id=acme", headers=admin).json()
        assert facets["users"] == ["alice"]
        assert "vm.start" in facets["actions"]
        assert "vm.stop" not in facets["actions"]

        exported = api.get("/api/export/audit?tenant_id=acme", headers=admin)
        assert exported.status_code == 200, exported.text
        assert "alice,vm.start" in exported.text
        assert "vm.stop" not in exported.text
        assert ",bob," not in exported.text


class TestAlertTenantFilter:
    def test_admin_narrows_history_but_keeps_admin_flag(self, api) -> None:
        _setup_two_tenants(api)
        _insert_alert("alice", "抢修：alice 的 CPU")
        _insert_alert("bob", "抢修：bob 的 CPU")

        body = api.get("/api/alerts?tenant_id=acme", headers=auth_headers(api)).json()

        assert body["is_admin"] is True, body
        assert body["history"], body
        assert {row["username"] for row in body["history"]} == {"alice"}

    def test_tenant_admin_cannot_filter_to_another_tenant(self, api) -> None:
        _setup_two_tenants(api)
        _insert_alert("alice", "抢修：alice 的 CPU")
        _insert_alert("bob", "抢修：bob 的 CPU")
        alice = _login(api, "alice")

        body = api.get("/api/alerts?tenant_id=beta", headers=alice).json()

        assert body["is_admin"] is False, body
        assert {row["username"] for row in body["history"]} == {"alice"}
