"""规格磁盘与模板系统盘的容量守卫。

三个必须卡住的点：

* 模板系统盘 100G、规格 20G —— 建之前就要拒，不能建出「配置写 20G、卷是 100G」
  的机器；
* 规格比模板大、却用链接克隆 —— 共享底层卷不能安全扩容，要求完整克隆；
* 扩容后必须读回确认 —— PVE 的 resize 是任务，接口成功不等于卷真的长大了。

不依赖 MySQL：store 用内存打桩，PVE 用假 client。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import diskspec, vmconfig  # noqa: E402
from app.pve import ProxmoxError  # noqa: E402
from app.schemas import CloneSpec, VmCreateRequest  # noqa: E402


class TestRootDisk:
    def test_reads_size_from_config(self) -> None:
        assert diskspec.root_disk_gb({"scsi0": "local-lvm:vm-9000-disk-0,size=100G"}) == 100

    def test_boot_order_wins(self) -> None:
        config = {
            "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            "scsi1": "local-lvm:vm-9000-disk-1,size=100G",
            "boot": "order=scsi1",
        }
        assert diskspec.root_disk_gb(config) == 100

    def test_cloudinit_volume_is_not_a_disk(self) -> None:
        config = {
            "ide2": "local-lvm:vm-9000-cloudinit,media=cdrom",
            "scsi0": "local-lvm:vm-9000-disk-0,size=40G",
        }
        assert diskspec.root_disk_gb(config) == 40

    def test_falls_back_to_maxdisk_bytes(self) -> None:
        assert diskspec.root_disk_gb({}, 100 * 1024**3) == 100

    def test_unknown_is_none_not_zero(self) -> None:
        """读不到必须是 None：0 会被下游当成「任何规格都放得下」。"""
        assert diskspec.root_disk_gb({}) is None
        assert diskspec.root_disk_gb({}, 0) is None


class TestCheckCloneDisk:
    def test_smaller_is_rejected(self) -> None:
        problem = diskspec.check_clone_disk(20, 100)
        assert problem is not None
        assert problem["code"] == "spec_disk_too_small"
        assert problem["required_gb"] == 100

    def test_equal_is_fine(self) -> None:
        assert diskspec.check_clone_disk(100, 100) is None

    def test_larger_is_fine_regardless_of_clone_mode(self) -> None:
        """链接克隆 / 完整克隆由用户决定，判定只看装不装得下。"""
        assert diskspec.check_clone_disk(200, 100) is None

    def test_unknown_template_or_missing_spec_passes(self) -> None:
        assert diskspec.check_clone_disk(20, None) is None
        assert diskspec.check_clone_disk(None, 100) is None


class TestEstimateRootfs:
    def test_small_template_keeps_the_floor(self) -> None:
        assert diskspec.estimate_rootfs_gb(200 * 1024**2) == diskspec.MIN_LXC_ROOTFS_GB

    def test_large_template_scales_up(self) -> None:
        assert diskspec.estimate_rootfs_gb(2 * 1024**3) == 7

    def test_unknown_size_keeps_the_floor(self) -> None:
        assert diskspec.estimate_rootfs_gb(None) == diskspec.MIN_LXC_ROOTFS_GB


class TestGuardSwitch:
    @pytest.fixture(autouse=True)
    def _reset_cache(self):
        diskspec._guard_cache = None
        yield
        diskspec._guard_cache = None

    def _fake_store(self, monkeypatch, value: str) -> None:
        async def get_setting(key: str, default: Any = None) -> Any:
            return value

        monkeypatch.setattr(diskspec.store, "get_setting", get_setting)

    def test_defaults_to_on(self, monkeypatch) -> None:
        self._fake_store(monkeypatch, "")
        assert asyncio.run(diskspec.guard_enabled()) is True

    def test_explicit_off(self, monkeypatch) -> None:
        self._fake_store(monkeypatch, "off")
        assert asyncio.run(diskspec.guard_enabled()) is False


class _FakeCloneClient:
    """只实现克隆系统盘扩容用到的那两个方法。"""

    def __init__(self, size_gb: int, grow: bool = True) -> None:
        self.size_gb = size_gb
        self.grow = grow
        self.resized: list = []

    def _config(self) -> Dict[str, str]:
        return {
            "boot": "order=scsi0",
            "scsi0": f"local-lvm:vm-110-disk-0,size={self.size_gb}G",
        }

    async def qemu_config(self, node: str, vmid: int) -> Dict[str, str]:
        return self._config()

    async def qemu_resize(self, node: str, vmid: int, key: str, size: str) -> str:
        self.resized.append((key, size))
        if self.grow:
            self.size_gb = int(str(size).rstrip("G"))
        return "UPID:test"


class TestResizeClonedRootfs:
    def test_grows_and_reads_back(self) -> None:
        from app.routers import vms

        client = _FakeCloneClient(20)
        note, ok = asyncio.run(
            vms._resize_cloned_rootfs(client, "pve", 110, 100)
        )
        assert ok is True
        assert "20G" in note and "100G" in note
        assert client.resized == [("scsi0", "100G")]

    def test_resize_task_without_effect_is_reported(self) -> None:
        from app.routers import vms

        client = _FakeCloneClient(20, grow=False)
        note, ok = asyncio.run(
            vms._resize_cloned_rootfs(client, "pve", 110, 100)
        )
        assert ok is False
        assert "仍为" in note

    def test_linked_clone_failure_points_at_full_clone(self) -> None:
        """链接克隆扩不动时，说明里要给出可行的补救方向，而不是只说失败。"""
        from app.routers import vms

        client = _FakeCloneClient(20, grow=False)
        note, ok = asyncio.run(
            vms._resize_cloned_rootfs(
                client, "pve", 110, 100, linked_clone=True
            )
        )
        assert ok is False
        assert "完整克隆" in note

    def test_never_shrinks(self) -> None:
        from app.routers import vms

        client = _FakeCloneClient(100)
        note, ok = asyncio.run(
            vms._resize_cloned_rootfs(client, "pve", 110, 20)
        )
        assert ok is False, "规格小于模板：必须报未达成，不能静默当成功"
        assert client.resized == []
        assert "无法启动" in note

    def test_equal_size_is_noop(self) -> None:
        from app.routers import vms

        client = _FakeCloneClient(100)
        note, ok = asyncio.run(
            vms._resize_cloned_rootfs(client, "pve", 110, 100)
        )
        assert ok is True
        assert client.resized == []


class TestEnsureSpecDiskFits:
    def _payload(self, disk_size: int, full: bool = False) -> VmCreateRequest:
        return VmCreateRequest(
            node="pve",
            name="demo",
            clone_from=CloneSpec(
                node="pve", vmid=9000, full=full, disk_size=disk_size
            ),
        )

    def _patch(self, monkeypatch, enabled: bool, required: int) -> None:
        from app.routers import vms

        async def guard_enabled() -> bool:
            return enabled

        async def template_rootfs_gb(client: Any, node: str, vmid: int) -> int:
            return required

        monkeypatch.setattr(vms.diskspec, "guard_enabled", guard_enabled)
        monkeypatch.setattr(vms, "_template_rootfs_gb", template_rootfs_gb)

    def test_rejects_too_small_before_any_pve_write(self, monkeypatch) -> None:
        from app.routers import vms

        self._patch(monkeypatch, True, 100)
        with pytest.raises(ProxmoxError) as exc:
            asyncio.run(vms._ensure_spec_disk_fits(self._payload(20), object()))
        assert exc.value.code == "spec_disk_too_small"
        assert exc.value.status_code == 400

    def test_growth_is_allowed_with_linked_clone(self, monkeypatch) -> None:
        """链接克隆 + 规格大于模板：不拦，扩不扩得动由存储决定并如实回报。"""
        from app.routers import vms

        self._patch(monkeypatch, True, 100)
        asyncio.run(vms._ensure_spec_disk_fits(self._payload(200), object()))

    def test_growth_is_allowed_with_full_clone(self, monkeypatch) -> None:
        from app.routers import vms

        self._patch(monkeypatch, True, 100)
        asyncio.run(vms._ensure_spec_disk_fits(self._payload(200, full=True), object()))

    def test_switch_off_skips_the_guard(self, monkeypatch) -> None:
        from app.routers import vms

        self._patch(monkeypatch, False, 100)
        asyncio.run(vms._ensure_spec_disk_fits(self._payload(20), object()))


class TestSystemDiskDetection:
    """系统盘识别：不能让**数据盘**冒充系统盘。

    线上投诉「模板实际 20G，下发时显示 200G」的两个来源都在这里：
    数据盘的盘位别名排在 ``scsi0`` 之前、以及 ``size=`` 的裸数字被当成 GB。
    """

    def test_sata_data_disk_does_not_win_without_boot_order(self) -> None:
        """20G 的 scsi0 系统盘 + 200G 的 sata0 数据盘，且 config 没写 boot。"""
        config = {
            "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            "sata0": "local-lvm:vm-9000-disk-1,size=200G",
        }
        assert diskspec.root_disk_gb(config) == 20
        assert diskspec.boot_disk_entry(config)["interface"] == "scsi0"

    def test_ide_data_disk_does_not_win_without_boot_order(self) -> None:
        config = {
            "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            "ide0": "local-lvm:vm-9000-disk-1,size=200G",
        }
        assert diskspec.root_disk_gb(config) == 20

    def test_scsi_index_is_compared_numerically(self) -> None:
        """``scsi2`` 必须排在 ``scsi10`` 前面（字符串排序会反过来）。"""
        config = {
            "scsi2": "local-lvm:vm-9000-disk-2,size=20G",
            "scsi10": "local-lvm:vm-9000-disk-10,size=200G",
        }
        assert diskspec.root_disk_gb(config) == 20

    def test_bootdisk_field_wins(self) -> None:
        """PVE 8 的 ``bootdisk`` 明确指了盘位时以它为准（哪怕它排在后面）。"""
        config = {
            "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            "sata0": "local-lvm:vm-9000-disk-1,size=200G",
            "bootdisk": "sata0",
        }
        assert diskspec.root_disk_gb(config) == 200

    def test_boot_order_still_wins(self) -> None:
        config = {
            "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            "sata0": "local-lvm:vm-9000-disk-1,size=200G",
            "boot": "order=sata0",
        }
        assert diskspec.root_disk_gb(config) == 200


class TestConfigSizeUnits:
    """``size=`` 的裸数字是**字节**（PVE 约定），不是 GB。"""

    def test_bare_size_is_bytes(self) -> None:
        # 21474836480 B = 20 GiB；按 GB 解释会得到 21474836480G
        config = {"scsi0": "local-lvm:vm-9000-disk-0,size=21474836480"}
        assert diskspec.root_disk_gb(config) == 20

    def test_bare_bytes_round_up(self) -> None:
        """线上真实配置：``sata0 … size=1141145088``（PVE 自己报 maxdisk = 1G）。"""
        config = {"sata0": "local:101/vm-101-disk-0.raw,size=1141145088"}
        assert diskspec.root_disk_gb(config) == 2

    def test_unit_suffixes_are_untouched(self) -> None:
        assert diskspec.root_disk_gb({"scsi0": "local-lvm:vm-9000-disk-0,size=20G"}) == 20
        assert diskspec.root_disk_gb({"scsi0": "local-lvm:vm-9000-disk-0,size=20480M"}) == 20

    def test_parsed_disk_marks_the_unit(self) -> None:
        disks = vmconfig.parse_config_disks({"scsi0": "local-lvm:vm-9000-disk-0,size=21474836480"})
        assert disks[0]["size"] == "21474836480B"

    def test_storage_shorthand_is_still_gb(self) -> None:
        """``local-lvm:50`` 这种「存储:GB」简写里的数字仍然是 GB。"""
        assert vmconfig.disk_value_gb("local-lvm:50") == 50

    def test_disk_value_gb_reads_bare_size_as_bytes(self) -> None:
        assert (
            vmconfig.disk_value_gb("local-lvm:vm-9000-disk-0,size=1141145088") == 1.06
        )
