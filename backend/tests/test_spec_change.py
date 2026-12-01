"""规格变更的规划与执行。

纯函数那部分守的是「数字怎么落位」：sockets 整除 / 不整除、气球与 vcpus 的
夹取、磁盘只增不减。执行那部分守的是顺序与失败语义：额度只查一次、先改配置
再扩盘、扩盘失败时明确说「核数 / 内存已生效」。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException

from app import spec_change
from app.pve import ProxmoxError


# --------------------------------------------------------------------- 纯函数
def _vm_config(**over: Any) -> Dict[str, Any]:
    config = {
        "cores": 1,
        "sockets": 1,
        "memory": 2048,
        "scsi0": "local-lvm:vm-100-disk-0,size=20G",
        "boot": "order=scsi0",
    }
    config.update(over)
    return config


class TestPlanVm:
    def test_no_change_is_not_changed(self) -> None:
        plan = spec_change.plan_vm_change(_vm_config(), 1, 2048, 20)
        assert plan["changed"] is False
        assert plan["payload"] == {}
        assert plan["disk"] is None
        assert plan["errors"] == []

    def test_upgrade_sets_cores_memory_and_grows_disk(self) -> None:
        plan = spec_change.plan_vm_change(_vm_config(), 2, 4096, 100)
        assert plan["payload"] == {"cores": 2, "memory": 4096}
        assert plan["disk"]["interface"] == "scsi0"
        assert plan["disk"]["from_gb"] == 20
        assert plan["disk"]["to_gb"] == 100
        assert plan["disk"]["size"] == "100G"
        assert spec_change.WARN_FS_GROW in {w["code"] for w in plan["warnings"]}
        assert plan["errors"] == []

    def test_downgrade_allows_smaller_cpu_and_memory(self) -> None:
        plan = spec_change.plan_vm_change(_vm_config(cores=4, memory=8192), 2, 4096)
        assert plan["payload"] == {"cores": 2, "memory": 4096}
        assert plan["disk"] is None
        assert spec_change.WARN_MEM_DOWN in {w["code"] for w in plan["warnings"]}

    def test_disk_shrink_is_rejected(self) -> None:
        plan = spec_change.plan_vm_change(_vm_config(), 1, 2048, 10)
        assert any("不能缩小" in item for item in plan["errors"])
        assert plan["changed"] is False

    def test_sockets_kept_when_divisible(self) -> None:
        config = _vm_config(cores=4, sockets=2)  # 当前 8 核
        plan = spec_change.plan_vm_change(config, 4)
        assert plan["payload"] == {"cores": 2}
        assert plan["sockets"] == 2
        assert plan["cores"] == 4
        assert spec_change.WARN_SOCKETS not in {w["code"] for w in plan["warnings"]}

    def test_sockets_reset_when_not_divisible(self) -> None:
        config = _vm_config(cores=4, sockets=2)  # 当前 8 核
        plan = spec_change.plan_vm_change(config, 3)
        assert plan["payload"] == {"cores": 3, "sockets": 1}
        assert plan["sockets"] == 1
        assert spec_change.WARN_SOCKETS in {w["code"] for w in plan["warnings"]}

    def test_balloon_and_vcpus_are_clamped(self) -> None:
        config = _vm_config(memory=8192, balloon=8192, vcpus=4)
        plan = spec_change.plan_vm_change(config, 2, 2048)
        assert plan["payload"]["balloon"] == 2048
        assert plan["payload"]["vcpus"] == 2
        codes = {w["code"] for w in plan["warnings"]}
        assert spec_change.WARN_BALLOON in codes
        assert spec_change.WARN_VCPUS in codes

    def test_out_of_range_is_rejected(self) -> None:
        plan = spec_change.plan_vm_change(_vm_config(), 0, 64)
        assert plan["errors"], plan

    def test_bootdisk_wins_over_interface_order(self) -> None:
        config = _vm_config(
            boot="order=scsi0",
            bootdisk="sata1",
            sata1="local-lvm:vm-100-disk-1,size=80G",
        )
        disk = spec_change.vm_system_disk(config)
        assert disk and disk["interface"] == "sata1"
        assert disk["gb"] == 80

    def test_boot_order_picks_first_real_disk(self) -> None:
        config = _vm_config(
            boot="order=ide2;virtio0",
            ide2="none,media=cdrom",
            virtio0="local-lvm:vm-100-disk-1,size=40G",
        )
        disk = spec_change.vm_system_disk(config)
        assert disk and disk["interface"] == "virtio0"


class TestPlanCt:
    def test_no_sockets_and_no_reboot_warning(self) -> None:
        config = {"cores": 1, "memory": 1024, "rootfs": "local-lvm:vm-200-disk-0,size=8G"}
        plan = spec_change.plan_ct_change(config, 2, 2048, 20)
        assert plan["payload"] == {"cores": 2, "memory": 2048}
        assert plan["sockets"] == 1
        assert plan["disk"]["size"] == "20G"
        assert spec_change.WARN_REBOOT not in {w["code"] for w in plan["warnings"]}
        assert spec_change.WARN_FS_GROW not in {w["code"] for w in plan["warnings"]}

    def test_rootfs_shrink_is_rejected(self) -> None:
        config = {"cores": 1, "memory": 1024, "rootfs": "local-lvm:vm-200-disk-0,size=8G"}
        plan = spec_change.plan_ct_change(config, 1, 1024, 4)
        assert any("不能缩小" in item for item in plan["errors"])


# ---------------------------------------------------------------------- 执行器
class FakeClient:
    def __init__(self, config: Dict[str, Any], status: Optional[Dict[str, Any]] = None):
        self.config = config
        self.status = status or {"status": "stopped"}
        self.calls: List[Any] = []
        self.fail_resize = False

    async def qemu_config(self, node: str, vmid: int) -> Dict[str, Any]:
        return dict(self.config)

    async def lxc_config(self, node: str, vmid: int) -> Dict[str, Any]:
        return dict(self.config)

    async def qemu_status(self, node: str, vmid: int) -> Dict[str, Any]:
        return dict(self.status)

    async def lxc_status(self, node: str, vmid: int) -> Dict[str, Any]:
        return dict(self.status)

    async def qemu_set_config(self, node: str, vmid: int, data: Dict[str, Any]) -> str:
        self.calls.append(("qemu_set_config", data))
        return "UPID:pve1:0001:0002:0003:qmconfig:100:root@pam:"

    async def lxc_set_config(self, node: str, vmid: int, data: Dict[str, Any]) -> None:
        self.calls.append(("lxc_set_config", data))
        return None

    async def qemu_resize(self, node: str, vmid: int, disk: str, size: str) -> str:
        if self.fail_resize:
            raise ProxmoxError("storage is full", 500)
        self.calls.append(("qemu_resize", disk, size))
        return "UPID:pve1:0002:0002:0003:qmresize:100:root@pam:"

    async def lxc_resize(self, node: str, vmid: int, disk: str, size: str) -> str:
        self.calls.append(("lxc_resize", disk, size))
        return "UPID:pve1:0002:0002:0003:resize:200:root@pam:"

    async def qemu_power(self, node: str, vmid: int, action: str) -> str:
        self.calls.append(("qemu_power", action))
        return "UPID:pve1:0003:0002:0003:qmreboot:100:root@pam:"

    async def lxc_power(self, node: str, vmid: int, action: str) -> str:
        self.calls.append(("lxc_power", action))
        return "UPID:pve1:0003:0002:0003:reboot:200:root@pam:"

    async def wait_for_task(self, upid: str, node: str = "", timeout: float = 0) -> Dict[str, Any]:
        self.calls.append(("wait_for_task", upid))
        return {"status": "stopped", "exitstatus": "OK"}


ADMIN = {"username": "root", "role": "admin"}

# 默认普通用户：operator 有 vm.config / ct.config，但没有自定义规格权限
OPERATOR = {"username": "alice", "role": "operator"}


@pytest.fixture()
def quiet(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """把额度与审计换成记账本（执行器不碰数据库）。"""
    log: Dict[str, Any] = {"quota": [], "audit": []}

    async def enforce_grow(user, request, group, action, node, vmid, add=None, after=None):
        log["quota"].append({"group": group, "action": action, "add": add, "after": after})

    async def audit(request, user, action, target=None, result="ok", detail=None):
        log["audit"].append({"action": action, "target": target, "result": result, "detail": detail})

    monkeypatch.setattr(spec_change.quota, "enforce_grow", enforce_grow)
    monkeypatch.setattr(spec_change.security, "audit", audit)
    return log


def test_custom_change_requires_dedicated_permission(quiet: Dict[str, Any]) -> None:
    """手填核数 / 内存 / 磁盘多要一道 xxx.config.custom；没权限不读 PVE。"""
    vm = FakeClient(_vm_config())
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                vm, OPERATOR, None, kind="vm", node="pve1", vmid=100, cores=2,
            )
        )
    assert caught.value.status_code == 403
    assert vm.calls == []

    ct = FakeClient(
        {"cores": 1, "memory": 1024, "rootfs": "local-lvm:vm-200-disk-0,size=8G"}
    )
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                ct, OPERATOR, None, kind="lxc", node="pve1", vmid=200, cores=2,
            )
        )
    assert caught.value.status_code == 403
    assert ct.calls == []

    granted = {
        **OPERATOR,
        "permissions_override": [
            "vm.config",
            "ct.config",
            "vm.config.custom",
            "ct.config.custom",
        ],
    }
    result = asyncio.run(
        spec_change.apply_change(
            vm, granted, None, kind="vm", node="pve1", vmid=100, cores=2,
        )
    )
    assert result["applied"]["cores"] == 2


def test_preset_change_does_not_require_custom_permission(
    quiet: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """套用预设规格只需要「修改配置」，不该被自定义权限挡住。"""

    async def get_spec(spec_id: str) -> Dict[str, Any]:
        return {"id": spec_id, "name": "入门 1C2G", "kind": "both",
                "cores": 1, "memory": 2048, "disk": 20}

    monkeypatch.setattr(spec_change.specs, "get_spec", get_spec)
    client = FakeClient(_vm_config(cores=2, memory=4096))
    result = asyncio.run(
        spec_change.apply_change(
            client, OPERATOR, None, kind="vm", node="pve1", vmid=100,
            spec_id="spec-1c2g",
        )
    )
    assert result["applied"]["cores"] == 1
    assert result["applied"]["memory_mb"] == 2048


def test_apply_vm_changes_config_then_resizes(quiet: Dict[str, Any]) -> None:
    client = FakeClient(_vm_config())
    result = asyncio.run(
        spec_change.apply_change(
            client, ADMIN, None, kind="vm", node="pve1", vmid=100,
            cores=2, memory_mb=4096, disk_gb=50,
        )
    )
    kinds = [call[0] for call in client.calls]
    assert kinds[:2] == ["qemu_set_config", "wait_for_task"]
    assert ("qemu_resize", "scsi0", "50G") in client.calls
    assert result["applied"] == {"cores": 2, "memory_mb": 4096, "disk_gb": 50}
    assert result["partial"] is False
    # 额度只查一次，且三维一起交代
    assert len(quiet["quota"]) == 1
    assert quiet["quota"][0]["add"] == {"disk_gb": 30}
    assert quiet["quota"][0]["after"] == {"cores": 2, "memory_mb": 4096}
    assert quiet["audit"][-1]["action"] == "vm.spec.change"


def test_apply_vm_reboot_warning_only_when_running(quiet: Dict[str, Any]) -> None:
    stopped = FakeClient(_vm_config(), {"status": "stopped"})
    result = asyncio.run(
        spec_change.apply_change(
            stopped, ADMIN, None, kind="vm", node="pve1", vmid=100, cores=2,
        )
    )
    assert spec_change.WARN_REBOOT not in {w["code"] for w in result["warnings"]}

    running = FakeClient(_vm_config(), {"status": "running"})
    result = asyncio.run(
        spec_change.apply_change(
            running, ADMIN, None, kind="vm", node="pve1", vmid=100, cores=2,
        )
    )
    assert spec_change.WARN_REBOOT in {w["code"] for w in result["warnings"]}


def test_apply_vm_can_restart_after_change(quiet: Dict[str, Any]) -> None:
    client = FakeClient(_vm_config(), {"status": "running"})
    result = asyncio.run(
        spec_change.apply_change(
            client, ADMIN, None, kind="vm", node="pve1", vmid=100,
            cores=2, restart_after=True,
        )
    )
    assert ("qemu_power", "reboot") in client.calls
    assert result["restarted"] is True
    assert result["steps"][-1]["kind"] == "power"


def test_apply_vm_resize_failure_reports_partial(quiet: Dict[str, Any]) -> None:
    client = FakeClient(_vm_config())
    client.fail_resize = True
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                client, ADMIN, None, kind="vm", node="pve1", vmid=100,
                cores=2, disk_gb=50,
            )
        )
    assert caught.value.status_code == 502
    assert "已生效" in str(caught.value.detail)
    assert quiet["audit"][-1]["result"] == "failed"
    assert quiet["audit"][-1]["detail"]["partial"] is True


def test_apply_rejects_template_and_lock(quiet: Dict[str, Any]) -> None:
    template = FakeClient(_vm_config(template=1))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                template, ADMIN, None, kind="vm", node="pve1", vmid=100, cores=2,
            )
        )
    assert caught.value.status_code == 400

    locked = FakeClient(_vm_config(), {"status": "running", "lock": "backup"})
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                locked, ADMIN, None, kind="vm", node="pve1", vmid=100, cores=2,
            )
        )
    assert caught.value.status_code == 409


def test_apply_rejects_no_change(quiet: Dict[str, Any]) -> None:
    client = FakeClient(_vm_config())
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            spec_change.apply_change(
                client, ADMIN, None, kind="vm", node="pve1", vmid=100,
                cores=1, memory_mb=2048,
            )
        )
    assert caught.value.status_code == 400
    assert client.calls == []


def test_apply_spec_keeps_larger_current_disk(
    quiet: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def get_spec(spec_id: str) -> Dict[str, Any]:
        return {"id": spec_id, "name": "入门 1C2G", "kind": "both",
                "cores": 1, "memory": 2048, "disk": 20}

    monkeypatch.setattr(spec_change.specs, "get_spec", get_spec)
    client = FakeClient(_vm_config(cores=2, memory=4096, scsi0="local-lvm:vm-100-disk-0,size=100G"))
    result = asyncio.run(
        spec_change.apply_change(
            client, ADMIN, None, kind="vm", node="pve1", vmid=100, spec_id="spec-1c2g",
        )
    )
    assert not any(call[0] == "qemu_resize" for call in client.calls)
    assert result["applied"]["disk_gb"] == 100
    assert result["applied"]["cores"] == 1


def test_apply_ct_has_no_reboot_and_no_task_wait(quiet: Dict[str, Any]) -> None:
    client = FakeClient(
        {"cores": 1, "memory": 1024, "rootfs": "local-lvm:vm-200-disk-0,size=8G"},
        {"status": "running"},
    )
    result = asyncio.run(
        spec_change.apply_change(
            client, ADMIN, None, kind="lxc", node="pve1", vmid=200, cores=2,
        )
    )
    assert ("lxc_set_config", {"cores": 2}) in client.calls
    assert "wait_for_task" not in [call[0] for call in client.calls]
    assert spec_change.WARN_REBOOT not in {w["code"] for w in result["warnings"]}
    assert quiet["audit"][-1]["action"] == "ct.spec.change"


def test_describe_reports_current_and_matched_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def list_specs() -> List[Dict[str, Any]]:
        return [
            {"id": "spec-2c4g", "name": "通用 2C4G", "kind": "both",
             "cores": 2, "memory": 4096, "disk": 100},
            {"id": "spec-1c2g", "name": "入门 1C2G", "kind": "both",
             "cores": 1, "memory": 2048, "disk": 20},
        ]

    monkeypatch.setattr(spec_change.specs, "list_specs", list_specs)
    client = FakeClient(
        _vm_config(cores=2, memory=4096, scsi0="local-lvm:vm-100-disk-0,size=100G"),
        {"status": "running"},
    )
    info = asyncio.run(spec_change.describe(client, "vm", "pve1", 100))
    assert info["current"] == {
        "cores": 2, "sockets": 1, "memory_mb": 4096,
        "disk_gb": 100, "disk": "scsi0",
    }
    assert info["system_disk"]["interface"] == "scsi0"
    assert info["matched_spec_id"] == "spec-2c4g"
    assert info["running"] is True
    assert info["template"] is False

