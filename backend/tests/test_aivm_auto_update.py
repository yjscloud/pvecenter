"""云模板准备时「关闭自动升级」的行为。

用户下载的云镜像开机后会自动装软件（cloud-init 的 ``package_upgrade`` 与各发行版
的升级定时器）。这部分改动直接写客户机的配置文件并 ``systemctl disable``，真机上
很难逐条复现，所以在这里用假的 Guest Agent 锁死：

* 三个 drop-in 的内容与路径；
* dnf 的 ``/etc/dnf/automatic.conf`` 是原地改，必须保留其他键与注释；
* 定时器「停完仍在 enabled 或仍在跑」才算失败，static 单元停不掉不算失败。

    ../.venv/bin/python -m pytest tests/test_aivm_auto_update.py -v
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import aivm  # noqa: E402

LEASE = {"id": "lease-1", "node": "pve1", "vmid": 100, "os_type": "linux"}


def run(coro):
    return asyncio.run(coro)


class FakeGuest:
    """只记录文件写入与命令，不连 PVE。"""

    def __init__(self, *, dnf: bool = True, systemd: bool = True, units: str = "") -> None:
        self.files: dict = {}
        self.commands: list = []
        self.dnf = dnf
        self.systemd = systemd
        self.units = units

    async def read(self, lease, path):
        return self.files.get(path, "")

    async def write(self, lease, path, content):
        self.files[path] = content

    async def exec(self, lease, argv, *, timeout=0):
        self.commands.append(argv)
        return {"exitcode": 0, "out": "", "err": ""}

    async def text(self, lease, command, *, timeout=0):
        self.commands.append(["sh", "-c", command])
        if "command -v dnf" in command:
            return "yes" if self.dnf else "no"
        if "command -v systemctl" in command:
            return "yes" if self.systemd else "no"
        if command.startswith("for u in"):
            return self.units
        return ""


@pytest.fixture
def guest(monkeypatch):
    fake = FakeGuest()

    def bind() -> None:
        monkeypatch.setattr(aivm, "_check_ops_path", lambda lease, path, write: path)
        monkeypatch.setattr(aivm, "_read_remote_text", fake.read)
        monkeypatch.setattr(aivm, "_write_remote", fake.write)
        monkeypatch.setattr(aivm, "_agent_exec", fake.exec)
        monkeypatch.setattr(aivm, "_guest_text", fake.text)

    bind()
    return fake


class TestDnfRewrite:
    def test_only_touches_the_two_switches(self) -> None:
        before = (
            "# keep this comment\n"
            "[commands]\n"
            "upgrade_type = security\n"
            "apply_updates = yes\n"
            "download_updates = yes\n"
            "\n"
            "[emitters]\n"
            "emit_via = stdio\n"
        )
        after = aivm._dnf_automatic_disabled(before)
        assert "apply_updates = no" in after
        assert "download_updates = no" in after
        # 其他配置不能被顺手删掉
        assert "upgrade_type = security" in after
        assert "# keep this comment" in after
        assert "emit_via = stdio" in after
        # 再跑一次应该完全一样（幂等）
        assert aivm._dnf_automatic_disabled(after) == after

    def test_missing_switches_are_added_under_commands(self) -> None:
        after = aivm._dnf_automatic_disabled("[commands]\nupgrade_type = default\n")
        assert after.index("apply_updates = no") < after.index("upgrade_type")


class TestDisableAutoUpdates:
    def test_writes_cloud_apt_and_dnf(self, guest) -> None:
        result = run(aivm._disable_auto_updates(LEASE))

        assert guest.files[aivm.CLOUD_NO_UPDATE_DROPIN] == aivm.CLOUD_NO_UPDATE_BODY
        assert guest.files[aivm.APT_NO_UPDATE_DROPIN] == aivm.APT_NO_UPDATE_BODY
        dnf = guest.files[aivm.DNF_AUTOMATIC_CONF]
        assert "apply_updates = no" in dnf
        assert "download_updates = no" in dnf
        assert result["dnf_changed"] is True
        assert result["failed"] == []
        # 新文件也要进 diff，用户才能在「执行过程」里看到改了什么
        assert result["diff"].count("+++ b/") == 3

    def test_existing_dnf_config_is_edited_not_replaced(self, guest) -> None:
        guest.files[aivm.DNF_AUTOMATIC_CONF] = (
            "# local tuning\n[commands]\napply_updates = yes\n"
        )
        run(aivm._disable_auto_updates(LEASE))
        dnf = guest.files[aivm.DNF_AUTOMATIC_CONF]
        assert "# local tuning" in dnf
        assert "apply_updates = no" in dnf

    def test_without_dnf_nothing_is_written_for_it(self, guest, monkeypatch) -> None:
        guest.dnf = False
        result = run(aivm._disable_auto_updates(LEASE))
        assert aivm.DNF_AUTOMATIC_CONF not in guest.files
        assert result["dnf_changed"] is False

    def test_units_still_enabled_are_reported_as_failed(self, guest) -> None:
        guest.units = "disabled apt-daily.timer\nfailed apt-daily-upgrade.timer\n"
        result = run(aivm._disable_auto_updates(LEASE))
        assert result["disabled"] == ["apt-daily.timer"]
        assert result["failed"] == ["apt-daily-upgrade.timer"]

    def test_no_systemd_only_writes_config(self, guest) -> None:
        guest.systemd = False
        result = run(aivm._disable_auto_updates(LEASE))
        assert result["has_systemd"] is False
        assert not any(
            command[2].startswith("for u in")
            for command in guest.commands
            if len(command) >= 3 and command[0] == "sh"
        )
        assert aivm.CLOUD_NO_UPDATE_DROPIN in guest.files
