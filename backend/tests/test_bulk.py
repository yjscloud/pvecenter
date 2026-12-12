"""Unit tests for the bulk (batch) guest operations.

批量接口最容易出的不是「功能不对」，而是**分派错**和**越权**：

* 容器被当成虚拟机 → 打到 ``/qemu/{vmid}`` 上，PVE 返回 500；
* 批量端点里没有路径参数，路由级归属守卫不生效 → 一不留神就绕过了用户隔离；
* 一台失败把整批拖成 500 → 前端不知道到底动了几台。

这三件事在真机上都不好复现（要么要容器、要么要多用户、要么要造失败），
所以在这里用假客户端锁死。

    ../.venv/bin/python -m pytest tests/test_bulk.py -v
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from fastapi import HTTPException  # noqa: E402

from app import bulk, ownership, security, vm_scope  # noqa: E402
from app.pve import ProxmoxError  # noqa: E402
from app.schemas import BulkParams, BulkRequest, BulkTarget  # noqa: E402


def run(coro):
    """同步跑协程 —— 与 test_mailer / test_sshremote 同一套路，不引入额外插件。"""
    return asyncio.run(coro)


# ------------------------------------------------------------------- helpers
class FakeClient:
    """记录调用的假 PVE 客户端；只实现批量用到的那几个方法。"""

    def __init__(self, kind: str = "qemu", status: str = "stopped", tags: str = "") -> None:
        self.kind = kind
        self.status = status
        self.tags = tags
        self.calls: list = []

    async def nodes(self):
        """节点清单：迁移目标校验要用（见 app.migrateguard）。

        与单机迁移一致的取舍：pve 是当前节点，pve2 是同一个集群里的另一台。
        """
        self.calls.append(("nodes",))
        return [{"node": "pve", "status": "online"}, {"node": "pve2", "status": "online"}]

    async def get(self, path: str, **kwargs):
        self.calls.append(("GET", path))
        # 只有自己那种 guest 的路径命中，用来支撑 _detect_type
        if f"/{self.kind}/" in path:
            return {"status": self.status, "tags": self.tags}
        raise ProxmoxError("not found", 404)

    async def qemu_status(self, node, vmid):
        self.calls.append(("qemu_status", node, vmid))
        return {"status": self.status}

    async def lxc_status(self, node, vmid):
        self.calls.append(("lxc_status", node, vmid))
        return {"status": self.status}

    async def qemu_power(self, node, vmid, action, timeout=None, force_stop=False):
        self.calls.append(("qemu_power", node, vmid, action, timeout, force_stop))
        return "UPID:pve:1:1:1::start:"

    async def lxc_power(self, node, vmid, action, timeout=None, force_stop=False):
        self.calls.append(("lxc_power", node, vmid, action, timeout, force_stop))
        return "UPID:pve:1:1:1::start:"

    async def qemu_destroy(self, node, vmid, purge=True):
        self.calls.append(("qemu_destroy", node, vmid, purge))
        return "UPID:pve:2:2:2::destroy:"

    async def lxc_destroy(self, node, vmid, purge=True, force=False):
        self.calls.append(("lxc_destroy", node, vmid, purge))
        return "UPID:pve:2:2:2::destroy:"

    async def qemu_config(self, node, vmid):
        self.calls.append(("qemu_config", node, vmid))
        return {"tags": self.tags}

    async def lxc_config(self, node, vmid):
        self.calls.append(("lxc_config", node, vmid))
        return {"tags": self.tags}

    async def qemu_set_config(self, node, vmid, config):
        self.calls.append(("qemu_set_config", node, vmid, config))
        return None

    async def lxc_set_config(self, node, vmid, config):
        self.calls.append(("lxc_set_config", node, vmid, config))
        return None

    async def qemu_migrate(self, node, vmid, target_node, online=True):
        self.calls.append(("qemu_migrate", node, vmid, target_node, online))
        return "UPID:pve:3:3:3::migrate:"

    async def lxc_migrate(self, node, vmid, target_node, online=True, restart=False):
        self.calls.append(("lxc_migrate", node, vmid, target_node, online))
        return "UPID:pve:3:3:3::migrate:"

    async def qemu_snapshot_create(self, node, vmid, name, description="", vmstate=False):
        self.calls.append(("qemu_snapshot_create", node, vmid, name, vmstate))
        return "UPID:pve:4:4:4::snapshot:"

    async def lxc_snapshot_create(self, node, vmid, name, description=""):
        self.calls.append(("lxc_snapshot_create", node, vmid, name))
        return "UPID:pve:4:4:4::snapshot:"

    async def qemu_snapshots(self, node, vmid):
        self.calls.append(("qemu_snapshots", node, vmid))
        return [{"name": "current"}, {"name": "snap1"}]

    async def lxc_snapshots(self, node, vmid):
        self.calls.append(("lxc_snapshots", node, vmid))
        return [{"name": "current"}, {"name": "snap1"}]

    async def qemu_snapshot_rollback(self, node, vmid, name):
        self.calls.append(("qemu_snapshot_rollback", node, vmid, name))
        return "UPID:pve:5:5:5::rollback:"

    async def lxc_snapshot_rollback(self, node, vmid, name):
        self.calls.append(("lxc_snapshot_rollback", node, vmid, name))
        return "UPID:pve:5:5:5::rollback:"

    async def storages(self, node):
        """快照前的存储能力校验会读节点存储清单。

        这里返回空清单 = 类型未知：能力判定按「放行 + 标记未知」处理，
        批量测试关心的仍然只有「容器快照不传 vmstate」这件事。
        """
        self.calls.append(("storages", node))
        return []


#: 批量删除时「清理受管主机」的调用记录（桩在 :func:`_patch` 里装）
_PURGES: list = []
#: 清理失败后的补偿项（应该为空 —— 桩不失败）
_ENQUEUED: list = []


def _request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(session={"elevated_until": 0}))


def _user(role: str = "admin", username: str = "alice") -> dict:
    return {"username": username, "role": role, "permissions_override": None}


@pytest.fixture(autouse=True)
def _patch(monkeypatch) -> None:
    """隔离外部依赖：不连 PVE、不连数据库、不做连接探测。"""
    monkeypatch.setattr(bulk, "_op_connection", lambda: "conn-1")
    monkeypatch.setattr(bulk, "requested_connection", lambda: "")

    async def _resolve(node, vmid, owner):
        return "conn-1"

    monkeypatch.setattr(vm_scope, "resolve_vm_connection", _resolve)

    async def _get_owner(kind, ref):
        return "alice"

    monkeypatch.setattr(ownership, "get_owner", _get_owner)

    async def _audit(*args, **kwargs):
        return None

    monkeypatch.setattr(security, "audit", _audit)
    monkeypatch.setattr(security, "check_step_up", lambda request, user: None)
    # step_up 在测试环境可能为真，这里统一关掉，单独用例再开
    monkeypatch.setattr(security.settings, "step_up_required", False)

    # 删除会连带清受管主机（走 sshremote 的库）：换成记录桩，用例一律不碰库
    from app import sshremote

    _PURGES.clear()
    _ENQUEUED.clear()

    async def _purge(vmid, conn_id="", *, node="", name=""):
        _PURGES.append((int(vmid), conn_id, node))
        return []

    async def _enqueue(vmid, conn_id="", node=""):
        _ENQUEUED.append((int(vmid), conn_id, node))

    monkeypatch.setattr(sshremote, "purge_vm_hosts", _purge)
    monkeypatch.setattr(sshremote, "enqueue_cleanup", _enqueue)


def _install(monkeypatch, client: FakeClient) -> None:
    monkeypatch.setattr(bulk, "client_for_connection", lambda conn_id: client)


def _req(action: str, targets=None, **params) -> BulkRequest:
    return BulkRequest(
        action=action,
        targets=targets or [BulkTarget(node="pve", vmid=100, type="qemu", name="web")],
        params=BulkParams(**params),
    )


# ------------------------------------------------------------- action 校验
class TestValidateAction:
    def test_unknown_action_rejected(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("teleport", BulkParams())
        assert exc.value.status_code == 400

    def test_migrate_requires_target_node(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("migrate", BulkParams())
        assert "目标节点" in exc.value.detail

    def test_snapshot_requires_name(self) -> None:
        with pytest.raises(HTTPException):
            bulk.validate_action("snapshot", BulkParams())

    def test_snapshot_name_reuses_vm_rules(self) -> None:
        """Regression: 批量不能造出单机接口会拒绝的快照名。"""
        with pytest.raises(Exception):
            bulk.validate_action("snapshot", BulkParams(name="bad name!"))

    def test_snapshot_restore_requires_name(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("snapshot_restore", BulkParams())
        assert "快照名称" in exc.value.detail

    def test_snapshot_restore_rejects_current_pseudo_entry(self) -> None:
        """``current`` 是快照清单里的伪条目，不是可回滚目标。"""
        with pytest.raises(HTTPException):
            bulk.validate_action("snapshot_restore", BulkParams(name="current"))

    def test_tag_requires_tags(self) -> None:
        with pytest.raises(HTTPException):
            bulk.validate_action("tag", BulkParams())

    def test_tag_mode_whitelist(self) -> None:
        with pytest.raises(HTTPException):
            bulk.validate_action("tag", BulkParams(tags="x", tag_mode="merge"))

    def test_spec_change_requires_a_target(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("spec_change", BulkParams())
        assert "预设规格" in exc.value.detail
        bulk.validate_action("spec_change", BulkParams(spec_id="spec-1c2g"))
        bulk.validate_action("spec_change", BulkParams(cores=2))


# --------------------------------------------------------------- 权限映射
class TestPermissionMapping:
    """容器与虚拟机各有各的动作权限（拆分后不再共用 vm.*）。"""

    def test_container_actions_use_ct_permissions(self) -> None:
        assert bulk.permission_for("start", "qemu") == "vm.power"
        assert bulk.permission_for("start", "lxc") == "ct.power"
        assert bulk.permission_for("delete", "lxc") == "ct.delete"
        assert bulk.permission_for("snapshot", "lxc") == "ct.snapshot"
        assert bulk.permission_for("snapshot_restore", "qemu") == "vm.snapshot"
        assert bulk.permission_for("snapshot_restore", "lxc") == "ct.snapshot"
        assert bulk.permission_for("tag", "qemu") == "vm.config"
        assert bulk.permission_for("tag", "lxc") == "ct.config"
        assert bulk.permission_for("spec_change", "qemu") == "vm.config"
        assert bulk.permission_for("spec_change", "lxc") == "ct.config"
        # 迁移是独立权限点（与「修改配置」分开）
        assert bulk.permission_for("migrate", "qemu") == "vm.migrate"
        assert bulk.permission_for("migrate", "lxc") == "ct.migrate"

    def test_every_action_has_both_sides(self) -> None:
        for action in bulk.ACTION_PERMISSION:
            assert action in bulk.ACTION_PERMISSION_CT


# --------------------------------------------------------------- 请求模型
class TestBulkRequest:
    def test_empty_targets_rejected(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            BulkRequest(action="start", targets=[])

    def test_duplicate_targets_rejected(self) -> None:
        """Regression: 同一台被点两次会导致重复开机 / 重复删除。"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            BulkRequest(
                action="start",
                targets=[BulkTarget(node="pve", vmid=100), BulkTarget(node="pve", vmid=100)],
            )

    def test_params_default_to_empty(self) -> None:
        req = BulkRequest(action="start", targets=[BulkTarget(node="pve", vmid=100)])
        assert req.params.purge is True
        assert req.params.tag_mode == "replace"


# --------------------------------------------------------------- 标签合并
class TestTagMerge:
    def test_split_accepts_both_separators(self) -> None:
        assert bulk._split_tags("a;b, c") == ["a", "b", "c"]

    def test_append_keeps_existing_and_dedupes(self) -> None:
        assert bulk._merge_tags("prod;web", ["web", "db"], "append") == "prod;web;db"

    def test_replace_discards_existing(self) -> None:
        assert bulk._merge_tags("prod;web", ["db"], "replace") == "db"

    def test_empty_result_clears_tags(self) -> None:
        assert bulk._merge_tags("prod", [], "replace") == ""


# ------------------------------------------------------------- 类型分派
class TestDispatch:
    def test_container_uses_lxc_endpoint(self, monkeypatch) -> None:
        client = FakeClient(kind="lxc")
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "start",
                BulkTarget(node="pve", vmid=100, type="lxc"),
                BulkParams(),
            )
        )
        assert item["ok"] is True
        assert any(call[0] == "lxc_power" for call in client.calls)
        assert not any(call[0] == "qemu_power" for call in client.calls)

    def test_type_is_probed_when_absent(self, monkeypatch) -> None:
        client = FakeClient(kind="lxc")
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(), _user(), "start", BulkTarget(node="pve", vmid=100), BulkParams()
            )
        )
        assert item["type"] == "lxc"
        assert any(call[0] == "lxc_power" for call in client.calls)

    def test_unknown_vmid_reports_error_not_raise(self, monkeypatch) -> None:
        """单台失败必须变成结果里的一项，不能把整批炸掉。"""

        class Missing(FakeClient):
            async def get(self, path, **kwargs):
                raise ProxmoxError("not found", 404)

        _install(monkeypatch, Missing())
        item = run(
            bulk._run_one(
                _request(), _user(), "start", BulkTarget(node="pve", vmid=999), BulkParams()
            )
        )
        assert item["ok"] is False
        assert item["error"]


# --------------------------------------------------------------- 内存气球
class TestBalloon:
    """批量改内存气球：值必须真的落到配置里，容器要逐台说清楚为什么不行。"""

    def test_requires_a_value(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("balloon", BulkParams())
        assert "保留量" in exc.value.detail

    def test_rejects_negative_and_tiny_values(self) -> None:
        """0 是有效值（显式关掉气球驱动），负数和 128 以下则没有意义。"""
        with pytest.raises(HTTPException):
            bulk.validate_action("balloon", BulkParams(balloon=-1))
        with pytest.raises(HTTPException):
            bulk.validate_action("balloon", BulkParams(balloon=64))
        bulk.validate_action("balloon", BulkParams(balloon=0))
        bulk.validate_action("balloon", BulkParams(balloon=1024))

    def test_sets_balloon_on_a_vm(self, monkeypatch) -> None:
        client = FakeClient(kind="qemu")
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "balloon",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(balloon=1024),
            )
        )
        assert item["ok"] is True
        assert ("qemu_set_config", "pve", 100, {"balloon": 1024}) in client.calls

    def test_container_is_refused_per_item(self, monkeypatch) -> None:
        """容器没有气球（LXC 内存是硬上限）：逐台失败并说明原因，不静默跳过。"""
        client = FakeClient(kind="lxc")
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "balloon",
                BulkTarget(node="pve", vmid=101, type="lxc"),
                BulkParams(balloon=1024),
            )
        )
        assert item["ok"] is False
        assert "容器" in item["error"]
        assert not any(call[0] == "lxc_set_config" for call in client.calls)


# --------------------------------------------------------------- 删除守卫
class TestDelete:
    def test_running_guest_is_refused(self, monkeypatch) -> None:
        client = FakeClient(kind="qemu", status="running")
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is False
        assert "正在运行" in item["error"]
        assert not any(call[0] == "qemu_destroy" for call in client.calls)

    def test_stopped_guest_is_destroyed(self, monkeypatch) -> None:
        client = FakeClient(kind="qemu", status="stopped")
        _install(monkeypatch, client)
        cleaned: list[tuple[str, str, int]] = []

        async def _forget(conn_id, node, vmid):
            cleaned.append((conn_id, node, vmid))
            return 1

        async def _noop(*args, **kwargs):
            return None

        # 本条用例只关心「销毁后有没有连带清理」，其余落库的收尾动作不参与断言
        monkeypatch.setattr(bulk.ownership, "forget_guest", _noop)
        monkeypatch.setattr(bulk.ippool, "release_guest", _noop)
        # 置顶 / 收藏的清理属于「与销毁同一笔账」，必须跟着删除一起发生
        monkeypatch.setattr(bulk.prefs, "forget_guest_refs", _forget)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(purge=False),
            )
        )
        assert item["ok"] is True
        assert ("qemu_destroy", "pve", 100, False) in client.calls
        assert [(node, vmid) for _, node, vmid in cleaned] == [("pve", 100)]

    def test_delete_purges_the_managed_host(self, monkeypatch) -> None:
        """回归：批量删除也要清受管主机（就是端口页里的那台服务器）。

        曾经漏了这一步：只能等 ``host_sync`` 兜底，而兜底只认 ``(连接, VMID)``，
        PVE 又是「最小空闲号」复用 —— 同号的新机器一出现，残留就永远认不出来，
        界面上就是一台永远连不上的服务器。
        """
        client = FakeClient(kind="qemu", status="stopped")
        _install(monkeypatch, client)

        async def _noop(*args, **kwargs):
            return None

        monkeypatch.setattr(bulk.ownership, "forget_guest", _noop)
        monkeypatch.setattr(bulk.ippool, "release_guest", _noop)
        monkeypatch.setattr(bulk.prefs, "forget_guest_refs", _noop)

        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(purge=False),
            )
        )

        assert item["ok"] is True
        assert _PURGES == [(100, "conn-1", "pve")]
        assert _ENQUEUED == []

    def test_container_delete_also_purges_the_managed_host(self, monkeypatch) -> None:
        """容器也要清：docker 常跑在 LXC 里，手工绑定的服务器行同样会变幽灵。"""
        client = FakeClient(kind="lxc", status="stopped")
        _install(monkeypatch, client)

        async def _noop(*args, **kwargs):
            return None

        monkeypatch.setattr(bulk.ownership, "forget_guest", _noop)
        monkeypatch.setattr(bulk.ippool, "release_guest", _noop)
        monkeypatch.setattr(bulk.prefs, "forget_guest_refs", _noop)

        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=101, type="lxc"),
                BulkParams(purge=False),
            )
        )

        assert item["ok"] is True
        assert _PURGES == [(101, "conn-1", "pve")]


# --------------------------------------------------------------- 归属隔离
class TestOwnership:
    def test_other_users_guest_is_denied(self, monkeypatch) -> None:
        """Regression: 批量端点没有路径参数，路由级守卫不生效，必须自己判。"""

        async def _other_owner(kind, ref):
            return "bob"

        monkeypatch.setattr(ownership, "get_owner", _other_owner)
        client = FakeClient()
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(role="operator"),
                "start",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is False
        assert "无权" in item["error"]
        assert client.calls == []

    def test_admin_bypasses_ownership(self, monkeypatch) -> None:
        async def _no_owner(kind, ref):
            return None

        monkeypatch.setattr(ownership, "get_owner", _no_owner)
        client = FakeClient()
        _install(monkeypatch, client)
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "start",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is True


# --------------------------------------------------------------- run_bulk
class TestRunBulk:
    def test_partial_failure_keeps_going(self, monkeypatch) -> None:
        """第 2 台失败，第 1、3 台照样处理完 —— 这是批量接口存在的意义。"""
        seen = []

        class Flaky(FakeClient):
            async def qemu_power(self, node, vmid, action, timeout=None, force_stop=False):
                seen.append(vmid)
                if vmid == 101:
                    raise ProxmoxError("VM is locked", 500)
                return "UPID:x"

        _install(monkeypatch, Flaky())
        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                _req(
                    "start",
                    [
                        BulkTarget(node="pve", vmid=100, type="qemu"),
                        BulkTarget(node="pve", vmid=101, type="qemu"),
                        BulkTarget(node="pve", vmid=102, type="qemu"),
                    ],
                ),
            )
        )
        assert result["total"] == 3
        assert result["ok"] == 2
        assert result["failed"] == 1
        assert sorted(seen) == [100, 101, 102]
        by_vmid = {r["vmid"]: r for r in result["results"]}
        assert by_vmid[101]["ok"] is False
        assert by_vmid[101]["error"] == "VM is locked"
        assert by_vmid[100]["ok"] is True

    def test_permission_is_checked_per_action(self, monkeypatch) -> None:
        with pytest.raises(HTTPException) as exc:
            run(bulk.run_bulk(_request(), _user(role="viewer"), _req("start")))
        assert exc.value.status_code == 403

    def test_delete_requires_step_up(self, monkeypatch) -> None:
        def _deny(request, user):
            raise HTTPException(status_code=403, detail="需要二次确认")

        monkeypatch.setattr(security, "check_step_up", _deny)
        with pytest.raises(HTTPException) as exc:
            run(bulk.run_bulk(_request(), _user(), _req("delete")))
        assert exc.value.status_code == 403

    def test_tag_applies_to_each_guest(self, monkeypatch) -> None:
        client = FakeClient(tags="prod")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(_request(), _user(), _req("tag", tags="web", tag_mode="append"))
        )
        assert result["ok"] == 1
        assert ("qemu_set_config", "pve", 100, {"tags": "prod;web"}) in client.calls

    def test_snapshot_skips_vmstate_for_containers(self, monkeypatch) -> None:
        client = FakeClient(kind="lxc")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                BulkRequest(
                    action="snapshot",
                    targets=[BulkTarget(node="pve", vmid=100, type="lxc")],
                    params=BulkParams(name="snap1", vmstate=True),
                ),
            )
        )
        assert result["ok"] == 1
        assert ("lxc_snapshot_create", "pve", 100, "snap1") in client.calls

    def test_snapshot_restore_rolls_back_a_vm(self, monkeypatch) -> None:
        client = FakeClient(kind="qemu")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                BulkRequest(
                    action="snapshot_restore",
                    targets=[BulkTarget(node="pve", vmid=100, type="qemu")],
                    params=BulkParams(name="snap1"),
                ),
            )
        )
        assert result["ok"] == 1
        assert ("qemu_snapshot_rollback", "pve", 100, "snap1") in client.calls

    def test_snapshot_restore_rolls_back_a_container(self, monkeypatch) -> None:
        """容器走 lxc 的 rollback，不能误打到 qemu 路径。"""
        client = FakeClient(kind="lxc")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                BulkRequest(
                    action="snapshot_restore",
                    targets=[BulkTarget(node="pve", vmid=101, type="lxc")],
                    params=BulkParams(name="snap1"),
                ),
            )
        )
        assert result["ok"] == 1
        assert ("lxc_snapshot_rollback", "pve", 101, "snap1") in client.calls
        assert not any(c[0] == "qemu_snapshot_rollback" for c in client.calls)

    def test_snapshot_restore_missing_snapshot_fails_per_item(self, monkeypatch) -> None:
        """没有同名快照的那台要单独报错，且绝不调用 rollback。"""
        client = FakeClient(kind="qemu")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                BulkRequest(
                    action="snapshot_restore",
                    targets=[BulkTarget(node="pve", vmid=100, type="qemu")],
                    params=BulkParams(name="nope"),
                ),
            )
        )
        assert result["ok"] == 0
        assert result["failed"] == 1
        assert "没有名为" in result["results"][0]["error"]
        assert not any(c[0] == "qemu_snapshot_rollback" for c in client.calls)

    def test_migrate_uses_target_node_and_online(self, monkeypatch) -> None:
        client = FakeClient()
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(), _user(), _req("migrate", target_node="pve2", online=False)
            )
        )
        assert result["ok"] == 1
        assert ("qemu_migrate", "pve", 100, "pve2", False) in client.calls

    def test_running_vm_offline_migrate_fails_with_actionable_reason(
        self, monkeypatch
    ) -> None:
        """运行中的虚拟机 + 停机迁移：逐台给中文原因，别把 PVE 英文原文丢进清单。"""
        client = FakeClient(status="running")
        _install(monkeypatch, client)
        result = run(
            bulk.run_bulk(
                _request(), _user(), _req("migrate", target_node="pve2", online=False)
            )
        )
        assert result["ok"] == 0
        error = result["results"][0]["error"]
        assert "运行" in error
        assert "在线迁移" in error
        assert "without --online" not in error
        # 一次注定失败的迁移不该发到 PVE
        assert not any(c[0] == "qemu_migrate" for c in client.calls)


class TestBulkSteward:
    """批量代管（P2-7）：只写代管行，不动归属，整批只作废一次缓存。"""

    def test_steward_role_requires_a_user(self) -> None:
        assert bulk.assign_target_error(BulkParams(role="steward", steward="bob")) == ""
        assert "撤销代管请在单台" in bulk.assign_target_error(
            BulkParams(role="steward")
        )

    def test_owner_role_still_requires_a_user(self) -> None:
        assert bulk.assign_target_error(BulkParams(username="bob")) == ""
        assert "收回归属请在单台" in bulk.assign_target_error(BulkParams())

    def test_unknown_role_is_rejected(self) -> None:
        with pytest.raises(HTTPException) as exc:
            bulk.validate_action("assign", BulkParams(role="operate", steward="bob"))
        assert exc.value.status_code == 400
        assert "owner 或 steward" in exc.value.detail

    def test_audit_name_marks_steward(self) -> None:
        params = BulkParams(role="steward", steward="bob")
        assert bulk._audit_action("assign", "vm", params) == "vm.steward"
        params = BulkParams(role="steward", steward="")
        assert bulk._audit_action("assign", "ct", params) == "ct.unsteward"

    def test_bulk_sets_steward_without_transferring_ownership(self, monkeypatch) -> None:
        seen: list = []

        async def _set(user, request, **kwargs):
            seen.append(kwargs)
            return {"steward": "bob", "previous_steward": None}

        async def _row(kind, ref):
            return {"username": "alice", "tenant_id": "acme"}

        async def _user_row(name):
            return {"username": name, "tenant_id": "acme"}

        async def _transfer(*args, **kwargs):
            raise AssertionError("批量代管不应调用 transfer_guest")

        audits: list = []

        async def _audit(*args, **kwargs):
            audits.append((args, kwargs))

        monkeypatch.setattr(bulk.guestguard, "set_guest_steward", _set)
        monkeypatch.setattr(ownership, "get_owner_row", _row)
        monkeypatch.setattr(ownership, "transfer_guest", _transfer)
        monkeypatch.setattr(bulk.store, "get_user", _user_row)
        monkeypatch.setattr(security, "audit", _audit)

        async def _invalidate():
            return None

        # 整批末尾的代际号自增要连库；这里只验证「调用了一次」
        monkeypatch.setattr(ownership, "invalidate_caches", _invalidate)
        _install(monkeypatch, FakeClient())

        result = run(
            bulk.run_bulk(
                _request(),
                _user(),
                _req("assign", role="steward", steward="bob", reason="oncall"),
            )
        )
        assert result["ok"] == 1, result
        assert result["results"][0]["steward"] == "bob"
        assert len(seen) == 1
        call = seen[0]
        assert call["steward"] == "bob"
        # 归属租户从库里那一行取，代管写入要据此做同租户校验
        assert call["owner_tenant"] == "acme"
        # 缓存与审计都留给批量末尾 / 统一审计，否则 N 台就是 N 次冷启动
        assert call["notify"] is False
        assert call["record_audit"] is False
        assert audits and audits[0][0][2] == "vm.steward"
        assert audits[0][1]["detail"]["role"] == "steward"

    def test_owner_role_dispatches_to_transfer(self, monkeypatch) -> None:
        seen: list = []

        async def _transfer(kind, ref, username, **kwargs):
            seen.append((kind, ref, username, kwargs))
            return {"previous": "alice", "snapshots_removed": 1}

        async def _user_row(name):
            return {"username": name, "tenant_id": "default"}

        monkeypatch.setattr(ownership, "transfer_guest", _transfer)
        monkeypatch.setattr(bulk.store, "get_user", _user_row)

        async def _invalidate():
            return None

        monkeypatch.setattr(ownership, "invalidate_caches", _invalidate)
        _install(monkeypatch, FakeClient())

        result = run(
            bulk.run_bulk(_request(), _user(), _req("assign", username="bob"))
        )
        assert result["ok"] == 1, result
        assert seen == [(ownership.KIND_VM, "conn-1:pve:100", "bob",
                         {"notify": False, "restart": False})]


# ------------------------------------------------- 操作态（批量也必须登记）
class TestOperationRegistration:
    """批量电源 / 删除要登记「重启中 / 删除中」。

    回归：批量走的是 ``bulk._run_one``，与单机接口是两条独立路径。此前
    只给单机接口加了登记，于是用户**一次勾几台点重启**（前端正是这么走批量）
    时列表上毫无变化 —— 「我点了重启却看不到重启中」的根因就在这里。
    """

    def _record_spy(self, monkeypatch) -> list:
        seen: list = []

        async def _record(kind, **kwargs):
            seen.append((kind, kwargs.get("vmid"), kwargs.get("connection_id")))

        monkeypatch.setattr(bulk.guest_ops, "record", _record)
        return seen

    def test_bulk_reboot_registers_rebooting(self, monkeypatch) -> None:
        seen = self._record_spy(monkeypatch)
        _install(monkeypatch, FakeClient())
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "reboot",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is True, item
        assert seen == [("rebooting", 100, "conn-1")], seen

    def test_bulk_delete_registers_deleting(self, monkeypatch) -> None:
        seen = self._record_spy(monkeypatch)
        _install(monkeypatch, FakeClient())
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is True, item
        assert seen == [("deleting", 100, "conn-1")], seen

    def test_bulk_container_power_is_registered(self, monkeypatch) -> None:
        """方案 A：容器的启停 / 重启同样登记（与单机接口一致）。

        以前这里断言「容器不登记」，结果是容器页勾几台点重启时列表毫无变化，
        而单台点重启却有徽标 —— 同一个动作两条路径两种表现。
        """
        seen = self._record_spy(monkeypatch)
        _install(monkeypatch, FakeClient(kind="lxc"))
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "reboot",
                BulkTarget(node="pve", vmid=100, type="lxc"),
                BulkParams(),
            )
        )
        assert item["ok"] is True, item
        assert seen == [("rebooting", 100, "conn-1")], seen

    def test_bulk_container_suspend_is_not_registered(self, monkeypatch) -> None:
        """挂起 / 恢复不登记：容器的 vzsuspend 依赖 CRIU，实测直接失败。"""
        seen = self._record_spy(monkeypatch)
        _install(monkeypatch, FakeClient(kind="lxc"))
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "suspend",
                BulkTarget(node="pve", vmid=100, type="lxc"),
                BulkParams(),
            )
        )
        assert item["ok"] is True, item
        assert seen == []

    def test_bulk_container_delete_registers_deleting(self, monkeypatch) -> None:
        """容器删除同样出「删除中」：销毁是异步任务，列表要留个交代。"""
        seen = self._record_spy(monkeypatch)
        client = FakeClient(kind="lxc", status="stopped")
        _install(monkeypatch, client)

        async def _noop(*args, **kwargs):
            return None

        monkeypatch.setattr(bulk.ownership, "forget_guest", _noop)
        monkeypatch.setattr(bulk.ippool, "release_guest", _noop)
        monkeypatch.setattr(bulk.prefs, "forget_guest_refs", _noop)

        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "delete",
                BulkTarget(node="pve", vmid=101, type="lxc"),
                BulkParams(purge=False),
            )
        )
        assert item["ok"] is True, item
        assert seen == [("deleting", 101, "conn-1")], seen

    def test_bulk_power_without_upid_does_not_register(self, monkeypatch) -> None:
        """PVE 没回 UPID（200 + 空 data）时不要登记操作态。

        没有任务号就无从判断「到位了没」，这条行会一直挂到 TTL 用完 ——
        界面上的「关机中」要等十几分钟才消失，比不登记更糟。
        与单机接口同一口径（见 vms.vm_power 的 ``task.startswith("UPID:")``）。
        """
        seen = self._record_spy(monkeypatch)

        class _NoUpidClient(FakeClient):
            async def qemu_power(self, node, vmid, action, timeout=None, force_stop=False):
                self.calls.append(("qemu_power", node, vmid, action, timeout, force_stop))
                return None

        _install(monkeypatch, _NoUpidClient())
        item = run(
            bulk._run_one(
                _request(),
                _user(),
                "shutdown",
                BulkTarget(node="pve", vmid=100, type="qemu"),
                BulkParams(),
            )
        )
        assert item["ok"] is True, item
        assert seen == [], seen
