"""P0-28 越权矩阵：主体 × 资源 × 动作的 HTTP 全链路回归。

为什么单独一个文件
------------------
内核矩阵（``test_tenant_scope.py``）守的是 ``visible_owners`` / ``can_see_guest``
的判定，对象层（``test_object_authz.py``）守的是守卫有没有被接线。两者都不到
HTTP 层，于是三类问题仍可能漏过去：

* **写动作的副作用**：判定写错时接口可能已经先向 PVE 发了请求，光看响应码
  发现不了「关机请求确实打出去了」；
* **旁路**：``/api/export/*``、``?vmid=``、``?owner=``、批量接口常常忘记复用
  列表的过滤；
* **跨租户**：既有用例大多只用默认租户里的 alice / bob，租户 A / B 之间的
  404 语义没有端到端钉住。

本文件的断言口径（与 ``docs/hardening.md`` 一致）：

1. 缺权限点 → 403；有权限点但对象不可见 → **404**（不用 403 承认对象存在）；
2. 列表裁剪、导出与列表同集合；
3. 被拒的写操作**零副作用**：MockPve 收不到请求、归属不变；
4. ``shared`` 租户：同租户成员互相可见（读通过）；写按当前实现放行，见
   ``test_shared_tenant_peer_write_pins_current_contract`` 的说明 —— 这是
   「租户即信任边界」的协作语义，不是资源级 ACL，待产品最终确认。

世界：3 个租户（acme / beta / sharedco）、9 个账号（含租户管理员、区域管理员、
只有 audit.view 的自定义角色）、1 台 VM（100）与 1 个容器（101）；VM 归 alice，
容器归 sam。每个用例一套干净世界（复用 ``api`` 夹具的 ``clean_mysql_db``）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

import test_pve_client as mock_mod  # noqa: E402

from app.config import settings  # noqa: E402
from conftest import connect  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Matrix-Pa55word!"
NODE = "pve1"
VM_ID = 100
VM_NAME = "web-01"
CT_ID = 101
TASK_UPID = mock_mod.TASK["upid"]


# --------------------------------------------------------------------- 世界
def _tenant(api: TestClient, admin: Dict[str, str], tid: str, visibility: str) -> None:
    resp = api.post(
        "/api/tenants",
        json={"id": tid, "name": tid.upper(), "internal_visibility": visibility},
        headers=admin,
    )
    assert resp.status_code in (200, 201), resp.text


def _role(
    api: TestClient, admin: Dict[str, str], role_id: str, permissions: Iterable[str]
) -> None:
    resp = api.post(
        "/api/roles",
        json={"id": role_id, "name": role_id, "permissions": list(permissions)},
        headers=admin,
    )
    assert resp.status_code in (200, 201), resp.text


def _user(
    api: TestClient,
    admin: Dict[str, str],
    username: str,
    role: str = "operator",
    tenant: str = "default",
) -> None:
    resp = api.post(
        "/api/users",
        json={
            "username": username,
            "password": PASSWORD,
            "role": role,
            "tenant_id": tenant,
        },
        headers=admin,
    )
    assert resp.status_code in (200, 201), resp.text


def _login(api: TestClient, username: str) -> Dict[str, str]:
    resp = api.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _assign(
    api: TestClient,
    admin: Dict[str, str],
    kind: str,
    vmid: int,
    username: str,
) -> None:
    """走面板自己的改派接口登记归属（不自己拼 ref，避免抄内部细节）。"""
    segment = "vms" if kind == "vm" else "lxc"
    resp = api.put(
        f"/api/{segment}/{NODE}/{vmid}/owner",
        json={"username": username, "connection_id": ""},
        headers=admin,
    )
    assert resp.status_code == 200, resp.text


@pytest.fixture()
def world(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Dict[str, str]]:
    mock_mod.REQUESTS.clear()
    # /api/lxc 与 /api/vms 都从 cluster/resources 取清单；模拟数据默认只有 qemu，
    # 这里补一台容器（101），否则「共享租户能看见同租户容器」根本无从验证。
    monkeypatch.setitem(
        mock_mod.ROUTES,
        ("GET", "/api2/json/cluster/resources"),
        lambda: [
            mock_mod.VM_RUNNING,
            mock_mod.VM_TEMPLATE,
            {
                "id": f"lxc/{CT_ID}",
                "type": "lxc",
                "node": NODE,
                "vmid": CT_ID,
                "name": "ct-101",
                "status": "running",
                "template": 0,
                "maxcpu": 2,
                "maxmem": 1024**3,
                "cpu": 0.1,
                "mem": 256 * 1024**2,
            },
        ],
    )
    admin = auth_headers(api)

    _tenant(api, admin, "acme", "isolated")
    _tenant(api, admin, "beta", "isolated")
    _tenant(api, admin, "sharedco", "shared")

    # 租户 A：管理员 + 两个普通成员（isolated）
    _user(api, admin, "ta", role="tenant_admin", tenant="acme")
    _user(api, admin, "alice", tenant="acme")
    _user(api, admin, "bob", tenant="acme")
    # 租户 B：只有普通用户，另有一个「有写权限点但不是资源主人」的自定义角色
    _user(api, admin, "eve", tenant="beta")
    _role(
        api,
        admin,
        "matrix-power",
        [
            "vm.view",
            "vm.power",
            "vm.config",
            "vm.delete",
            "vm.console",
            "ct.view",
            "storage.view",
            "storage.manage",
            "task.view",
            "task.manage",
            "alert.view",
            "network.view",
            "node.view",
        ],
    )
    _user(api, admin, "mallory", role="matrix-power", tenant="beta")
    # 共享租户：同一租户内两个成员
    _user(api, admin, "sam", tenant="sharedco")
    _user(api, admin, "sara", tenant="sharedco")
    # 区域管理员：未分区连接不归任何区域管理员（见 app.security.region_in_scope）
    _user(api, admin, "reg", role="region_admin", tenant="acme")
    # 只有 audit.view 的自定义角色：权限层与归属层必须分开
    _role(api, admin, "matrix-audit", ["audit.view"])
    _user(api, admin, "aud", role="matrix-audit", tenant="acme")

    _assign(api, admin, "vm", VM_ID, "alice")
    _assign(api, admin, "ct", CT_ID, "sam")

    return {
        "api": api,
        "admin": admin,
        "ta": _login(api, "ta"),
        "alice": _login(api, "alice"),
        "bob": _login(api, "bob"),
        "eve": _login(api, "eve"),
        "mallory": _login(api, "mallory"),
        "sam": _login(api, "sam"),
        "sara": _login(api, "sara"),
        "reg": _login(api, "reg"),
        "aud": _login(api, "aud"),
    }


def _pve_paths() -> List[str]:
    return [str(item[1]) for item in mock_mod.REQUESTS]


def _vm_ids(response) -> List[int]:
    body = response.json()
    assert isinstance(body, list), body
    return [int(item["vmid"]) for item in body]


# ------------------------------------------------------------------- VM 读
class TestVmRead:
    def test_operator_list_only_contains_owned_guest(self, world) -> None:
        vms = _vm_ids(world["api"].get("/api/vms", headers=world["alice"]))
        assert vms == [VM_ID]

        # 无归属的模板机（9000）对普通用户不可见：严格隔离
        assert 9000 not in vms

    def test_same_tenant_peer_is_isolated(self, world) -> None:
        api = world["api"]
        assert _vm_ids(api.get("/api/vms", headers=world["bob"])) == []

        resp = api.get(f"/api/vms/{NODE}/{VM_ID}", headers=world["bob"])
        assert resp.status_code == 404
        assert "资源不存在" in resp.text
        assert VM_NAME not in resp.text

    def test_tenant_admin_sees_whole_tenant(self, world) -> None:
        vms = _vm_ids(world["api"].get("/api/vms", headers=world["ta"]))
        assert VM_ID in vms

    def test_cross_tenant_read_is_404(self, world) -> None:
        api = world["api"]
        assert _vm_ids(api.get("/api/vms", headers=world["eve"])) == []

        assert api.get(f"/api/vms/{NODE}/{VM_ID}", headers=world["eve"]).status_code == 404
        # 详情之外的单机子资源同样被路由级守卫覆盖
        assert (
            api.get(f"/api/vms/{NODE}/{VM_ID}/rrddata", headers=world["eve"]).status_code
            == 404
        )
        assert (
            api.get(f"/api/vms/{NODE}/{VM_ID}/pending", headers=world["eve"]).status_code
            == 404
        )
        assert (
            api.get(f"/api/vms/{NODE}/{VM_ID}/owner", headers=world["eve"]).status_code
            == 404
        )

    def test_list_filters_cannot_widen_scope(self, world) -> None:
        api = world["api"]
        for query in (
            f"?owner=alice",
            f"?node={NODE}",
            "?type=all",
            f"?owner=alice&node={NODE}&type=all",
        ):
            assert _vm_ids(api.get(f"/api/vms{query}", headers=world["eve"])) == [], query

    def test_region_admin_on_unpartitioned_connection_sees_nothing(self, world) -> None:
        """忘了填区域的连接不归任何区域管理员 —— 这是硬约束，不是漏洞。"""
        api = world["api"]
        assert _vm_ids(api.get("/api/vms", headers=world["reg"])) == []
        assert api.get(f"/api/vms/{NODE}/{VM_ID}", headers=world["reg"]).status_code == 404

    def test_quota_reads_are_per_identity(self, world) -> None:
        api = world["api"]
        alice = api.get("/api/vms/quota", headers=world["alice"]).json()
        eve = api.get("/api/vms/quota", headers=world["eve"]).json()
        assert alice["used"] >= 1
        assert eve["used"] == 0

    def test_missing_and_garbage_tokens_are_401(self, world) -> None:
        api = world["api"]
        # 登录会留下会话 Cookie；这条用例要验的是「完全没凭证」，先清掉。
        api.cookies.clear()
        assert api.get("/api/vms").status_code == 401
        assert (
            api.get("/api/vms", headers={"Authorization": "Bearer nope"}).status_code
            == 401
        )


# ------------------------------------------------------------------- VM 写
class TestVmWrite:
    def test_cross_tenant_power_is_404_without_pve_call(self, world) -> None:
        api = world["api"]
        before = len(_pve_paths())

        resp = api.post(
            f"/api/vms/{NODE}/{VM_ID}/status/start", headers=world["eve"]
        )
        assert resp.status_code == 404

        touched = _pve_paths()[before:]
        assert not [p for p in touched if f"/qemu/{VM_ID}/status/" in p]

    def test_cross_tenant_delete_is_404_without_pve_call(self, world) -> None:
        api = world["api"]
        before = len(_pve_paths())
        assert api.delete(f"/api/vms/{NODE}/{VM_ID}", headers=world["mallory"]).status_code == 404
        touched = _pve_paths()[before:]
        assert not [p for p in touched if f"/qemu/{VM_ID}" in p]

        # 对象还在：管理员仍然能读到
        assert api.get(f"/api/vms/{NODE}/{VM_ID}", headers=world["admin"]).status_code == 200

    def test_cross_tenant_config_is_404(self, world) -> None:
        api = world["api"]
        resp = api.put(
            f"/api/vms/{NODE}/{VM_ID}/config",
            json={"memory": 2048},
            headers=world["eve"],
        )
        assert resp.status_code == 404, resp.text

    def test_same_tenant_peer_cannot_write_in_isolated_tenant(self, world) -> None:
        api = world["api"]
        assert api.post(
            f"/api/vms/{NODE}/{VM_ID}/status/start", headers=world["bob"]
        ).status_code == 404

    def test_tenant_admin_may_write_tenant_guest(self, world) -> None:
        api = world["api"]
        resp = api.post(
            f"/api/vms/{NODE}/{VM_ID}/status/start", headers=world["ta"]
        )
        assert resp.status_code == 200, resp.text
        assert any(f"/qemu/{VM_ID}/status/start" in p for p in _pve_paths())

    def test_cross_tenant_snapshot_is_404(self, world) -> None:
        api = world["api"]
        resp = api.post(
            f"/api/vms/{NODE}/{VM_ID}/snapshot",
            json={"name": "matrix-snap"},
            headers=world["eve"],
        )
        assert resp.status_code == 404, resp.text
        assert not [p for p in _pve_paths() if f"/qemu/{VM_ID}/snapshot" in p]

    def test_bulk_actions_are_checked_per_target(self, world) -> None:
        """批量接口拿不到路径参数，必须逐台复刻同一套归属判定。"""
        api = world["api"]
        # 把模板机（9000）交给同租户的 bob：alice 批量里混进它就应单独失败
        assert api.put(
            f"/api/vms/{NODE}/9000/owner",
            json={"username": "bob", "connection_id": ""},
            headers=world["admin"],
        ).status_code == 200

        resp = api.post(
            "/api/vms/bulk",
            json={
                "action": "start",
                "targets": [
                    {"node": NODE, "vmid": VM_ID, "type": "qemu"},
                    {"node": NODE, "vmid": 9000, "type": "qemu"},
                ],
            },
            headers=world["alice"],
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        by_vmid = {int(item["vmid"]): item for item in body["results"]}
        assert by_vmid[VM_ID]["ok"] is True
        assert by_vmid[9000]["ok"] is False
        assert by_vmid[9000]["error"]
        # 失败的那台不能真的打到 PVE
        assert not [p for p in _pve_paths() if "/qemu/9000/status/" in p]

    def test_owner_reassignment_is_tenant_scoped(self, world) -> None:
        api = world["api"]
        # 普通用户没有 vm.assign：权限层先拒
        assert api.put(
            f"/api/vms/{NODE}/{VM_ID}/owner",
            json={"username": "bob", "connection_id": ""},
            headers=world["alice"],
        ).status_code == 403
        # 跨租户改派：租户管理员只能在本租户内分配
        assert api.put(
            f"/api/vms/{NODE}/{VM_ID}/owner",
            json={"username": "eve", "connection_id": ""},
            headers=world["ta"],
        ).status_code == 403
        # 本租户内改派允许
        assert api.put(
            f"/api/vms/{NODE}/{VM_ID}/owner",
            json={"username": "bob", "connection_id": ""},
            headers=world["ta"],
        ).status_code == 200


# --------------------------------------------------------------- 容器（CT）
class TestContainerScope:
    def test_shared_tenant_peer_can_read(self, world) -> None:
        api = world["api"]
        cts = _vm_ids(api.get("/api/lxc", headers=world["sara"]))
        assert cts == [CT_ID]

    def test_isolated_tenant_peer_cannot_read(self, world) -> None:
        api = world["api"]
        assert _vm_ids(api.get("/api/lxc", headers=world["bob"])) == []
        assert api.get(f"/api/lxc/{NODE}/{CT_ID}", headers=world["eve"]).status_code == 404

    def test_shared_tenant_peer_write_pins_current_contract(
        self, world, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``shared`` 的当前契约：同租户互相可见，并且按同一套归属判定可操作。

        ``tenants.py`` 把 ``shared`` 定义为「同租户成员互相可见」，并没有承诺
        「只读」。实现上 ``guestguard.require_guest_object`` 对读写共用
        ``can_see_guest``，因此 sara 能操作 sam 的容器 —— 这是「租户即信任
        边界」的协作语义。本用例把现状钉住：将来若改成「共享只读」，这里会
        先红，提醒同步改文档与界面文案。
        """
        api = world["api"]
        key = ("POST", f"/api2/json/nodes/{NODE}/lxc/{CT_ID}/status/start")
        monkeypatch.setitem(
            mock_mod.ROUTES,
            key,
            lambda: "UPID:pve1:0000A1B8:00C3D4EB:65F00007:vzstart:101:root@pam:",
        )

        resp = api.post(
            f"/api/lxc/{NODE}/{CT_ID}/status/start", headers=world["sara"]
        )
        assert resp.status_code == 200, resp.text
        assert any(f"/lxc/{CT_ID}/status/start" in p for p in _pve_paths())

    def test_cross_tenant_container_write_is_404(self, world) -> None:
        api = world["api"]
        assert api.post(
            f"/api/lxc/{NODE}/{CT_ID}/status/start", headers=world["eve"]
        ).status_code == 404


# -------------------------------------------------------------- 任务与日志
class TestTaskScope:
    def test_task_list_is_filtered_by_guest_owner(self, world) -> None:
        api = world["api"]
        alice = api.get("/api/tasks", headers=world["alice"]).json()
        bob = api.get("/api/tasks", headers=world["bob"]).json()
        eve = api.get("/api/tasks", headers=world["eve"]).json()

        assert [t["upid"] for t in alice] == [TASK_UPID]
        assert bob == [] and eve == []

    def test_foreign_task_detail_and_log_are_404(self, world) -> None:
        api = world["api"]
        detail = api.get(f"/api/tasks/{TASK_UPID}", headers=world["bob"])
        log = api.get(f"/api/tasks/{TASK_UPID}/log", headers=world["bob"])
        assert detail.status_code == 404
        assert log.status_code == 404
        # 404 的正文不能把 UPID / 节点 / vmid 回显出去（否则可扫号段）
        assert TASK_UPID not in detail.text
        assert NODE not in detail.text
        assert str(VM_ID) not in detail.text

    def test_task_delete_permission_then_ownership(self, world) -> None:
        api = world["api"]
        # 没有 task.manage：权限层 403
        assert api.delete(f"/api/tasks/{TASK_UPID}", headers=world["eve"]).status_code == 403
        # 有 task.manage 但不是资源主人：归属层 404
        assert (
            api.delete(f"/api/tasks/{TASK_UPID}", headers=world["mallory"]).status_code
            == 404
        )

    def test_node_level_task_is_hidden_from_operators(
        self, world, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = world["api"]
        node_task = {
            "upid": "UPID:pve1:0000A1C0:00C3D500:65F00010:aptupdate::root@pam:",
            "node": NODE,
            "type": "aptupdate",
            "status": "stopped",
            "exitstatus": "OK",
            "starttime": 1700000200,
            "endtime": 1700000210,
            "user": "root@pam",
            "id": "",
        }
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", f"/api2/json/nodes/{NODE}/tasks"),
            lambda: [mock_mod.TASK, node_task],
        )

        alice = api.get("/api/tasks", headers=world["alice"]).json()
        admin = api.get("/api/tasks", headers=world["admin"]).json()

        assert [t["upid"] for t in alice] == [TASK_UPID]
        assert node_task["upid"] in {t["upid"] for t in admin}


# ------------------------------------------------------------------ 存储
class TestStorageScope:
    def test_content_is_filtered_by_guest_owner(self, world) -> None:
        api = world["api"]
        query = f"node={NODE}&storage=local-lvm"

        alice = api.get(f"/api/storages/content?{query}", headers=world["alice"]).json()
        # 同租户但非归属人：存储可见，内容仍按机器归属裁剪
        bob = api.get(f"/api/storages/content?{query}", headers=world["bob"]).json()

        assert [i["vmid"] for i in alice] == [VM_ID]
        assert bob == []

    def test_vmid_filter_cannot_reveal_foreign_volume(self, world) -> None:
        api = world["api"]
        resp = api.get(
            f"/api/storages/content?node={NODE}&storage=local-lvm&vmid={VM_ID}",
            headers=world["bob"],
        )
        assert resp.status_code == 200
        assert resp.json() == []

    def test_filter_runs_after_cache(self, world) -> None:
        """A 先请求把全量写进缓存，B 再请求同一 key 必须仍然拿不到 A 的卷。"""
        api = world["api"]
        query = f"node={NODE}&storage=local-lvm"

        assert len(api.get(f"/api/storages/content?{query}", headers=world["alice"]).json()) == 1
        assert api.get(f"/api/storages/content?{query}", headers=world["bob"]).json() == []
        assert len(api.get(f"/api/storages/content?{query}", headers=world["alice"]).json()) == 1

    def test_shared_iso_is_visible_by_design(
        self, world, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ISO / 模板是共享基础设施，不参与归属过滤（明确的例外，不是漏洞）。"""
        api = world["api"]
        content = {
            "local": [
                {
                    "volid": "local:iso/ubuntu-24.04.iso",
                    "format": "iso",
                    "size": 600 * 1024**2,
                    "ctime": 1700000001,
                    "content": "iso",
                }
            ],
            "local-lvm": mock_mod.CONTENT["local-lvm"],
        }
        monkeypatch.setattr(mock_mod, "CONTENT", content)

        resp = api.get(
            f"/api/storages/content?node={NODE}&storage=local&content=iso",
            headers=world["eve"],
        )
        assert resp.status_code == 200, resp.text
        assert [i["volid"] for i in resp.json()] == ["local:iso/ubuntu-24.04.iso"]

    def test_deleting_foreign_volume_is_404_and_keeps_it(self, world) -> None:
        api = world["api"]
        volid = f"local-lvm:vm-{VM_ID}-disk-0"
        resp = api.delete(
            f"/api/storages/content?node={NODE}&storage=local-lvm&volid={volid}",
            headers=world["mallory"],
        )
        assert resp.status_code == 404, resp.text

        still = api.get(
            f"/api/storages/content?node={NODE}&storage=local-lvm",
            headers=world["admin"],
        ).json()
        assert volid in {i["volid"] for i in still}


# ------------------------------------------------------------------ 审计
def _insert_audit(username: str, action: str) -> None:
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO audit_log"
                " (timestamp, username, action, target, result, detail, ip)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (1_700_000_000.0, username, action, "pve1/100", "success", "", "10.0.0.1"),
            )
        conn.commit()
    finally:
        conn.close()


class TestAuditScope:
    def test_audit_requires_the_permission_point(self, world) -> None:
        """普通用户没有 audit.view：权限层直接 403，连自己的记录都读不到。"""
        api = world["api"]
        _insert_audit("bob", "vm.stop")
        assert api.get("/api/audit", headers=world["bob"]).status_code == 403

    def test_auditor_only_sees_own_records(self, world) -> None:
        api = world["api"]
        _insert_audit("alice", "vm.start")
        _insert_audit("bob", "vm.stop")

        body = api.get("/api/audit", headers=world["aud"]).json()
        assert {item["username"] for item in body["items"]} == {"aud"}

    def test_auditor_cannot_ask_for_someone_else(self, world) -> None:
        api = world["api"]
        _insert_audit("alice", "vm.start")
        assert api.get("/api/audit?username=alice", headers=world["aud"]).status_code == 403

    def test_audit_export_has_the_same_scope(self, world) -> None:
        api = world["api"]
        _insert_audit("alice", "vm.start")
        text = api.get("/api/export/audit", headers=world["aud"]).text
        assert "alice" not in text


# ------------------------------------------------------------------ 告警
def _rule(rule_id: str, **extra: Any) -> Dict[str, Any]:
    rule: Dict[str, Any] = {
        "id": rule_id,
        "name": f"rule-{rule_id}",
        "target_type": "vm",
        "target": "*",
        "metric": "cpu",
        "threshold": 10,
        "enabled": True,
    }
    rule.update(extra)
    return rule


class TestAlertScope:
    def test_rules_are_per_user_across_tenants(self, world) -> None:
        api = world["api"]
        assert api.put(
            "/api/alerts/rules", json=[_rule("a1")], headers=world["alice"]
        ).status_code == 200

        eve = api.get("/api/alerts", headers=world["eve"]).json()
        assert eve["rules"] == []
        assert eve["own_username"] == "eve"

        alice = api.get("/api/alerts", headers=world["alice"]).json()
        assert [(r["id"], r["username"]) for r in alice["rules"]] == [("a1", "alice")]

    def test_rule_payload_cannot_target_another_user(self, world) -> None:
        """请求体里写 ``username: alice``：不落库、不改她的规则，静默丢弃。

        ``alerting.normalise_rule`` 会保留请求体自带的 username，随后
        ``save_rules_for`` 只收「归属等于当前用户」的条目 —— 于是冒名的那条
        被直接丢掉。效果是安全的，代价是提交者自己也没存上（属预期）。
        """
        api = world["api"]
        api.put("/api/alerts/rules", json=[_rule("a1")], headers=world["alice"])

        resp = api.put(
            "/api/alerts/rules",
            json=[_rule("e1", username="alice")],
            headers=world["eve"],
        )
        assert resp.status_code == 200, resp.text

        admin_view = api.get("/api/alerts", headers=world["admin"]).json()
        assert "e1" not in {r["id"] for r in admin_view["rules"]}
        alice_rules = [
            r for r in admin_view["rules"] if r["username"] == "alice"
        ]
        assert [r["id"] for r in alice_rules] == ["a1"]
        assert api.get("/api/alerts", headers=world["eve"]).json()["rules"] == []

    def test_alert_history_and_active_are_scoped(self, world) -> None:
        api = world["api"]
        alice = api.get("/api/alerts", headers=world["alice"]).json()
        eve = api.get("/api/alerts", headers=world["eve"]).json()
        assert alice["history"] == [] and alice["active"] == []
        assert eve["history"] == [] and eve["active"] == []

    def test_missing_alert_permission_is_403(self, world) -> None:
        api = world["api"]
        # aud 只有 audit.view，没有 alert.view
        assert api.get("/api/alerts", headers=world["aud"]).status_code == 403
        assert api.put(
            "/api/alerts/rules", json=[_rule("x1")], headers=world["aud"]
        ).status_code == 403


# ------------------------------------------------------------------ 导出
class TestExportScope:
    def test_vm_export_matches_the_list(self, world) -> None:
        api = world["api"]
        alice = api.get("/api/export/vms", headers=world["alice"]).text
        eve = api.get("/api/export/vms", headers=world["eve"]).text

        assert VM_NAME in alice
        assert VM_NAME not in eve

    def test_task_export_matches_the_list(self, world) -> None:
        api = world["api"]
        assert TASK_UPID in api.get("/api/export/tasks", headers=world["alice"]).text
        assert TASK_UPID not in api.get("/api/export/tasks", headers=world["eve"]).text

    def test_alert_export_matches_the_list(self, world) -> None:
        api = world["api"]
        api.put("/api/alerts/rules", json=[_rule("a1")], headers=world["alice"])
        # 告警导出的是**历史**（规则本身不导出）：先手动检测一次落一条
        assert api.post("/api/alerts/check", headers=world["alice"]).status_code == 200

        mine = api.get("/api/export/alerts", headers=world["alice"]).text
        assert "rule-a1" in mine
        assert "rule-a1" not in api.get("/api/export/alerts", headers=world["eve"]).text
