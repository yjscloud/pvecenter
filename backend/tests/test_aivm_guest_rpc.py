"""Guest Agent RPC 被客户机策略禁用时的报错。

RHEL / Rocky 系的 ``/etc/sysconfig/qemu-ga`` 默认禁用 ``guest-exec`` 与
``guest-file-*``。这时 agent 明明在运行（``guest-ping`` 正常），面板却把错误翻成
「客户机没有响应 Guest Agent」，用户会去查装没装 agent，方向完全错了。这里锁死：

* 识别到 RPC 被禁用时，提示要指向 ``/etc/sysconfig/qemu-ga``；
* 其他 agent 错误仍然保留「没响应」的原文，不能被误判。

    ../.venv/bin/python -m pytest tests/test_aivm_guest_rpc.py -v
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import aivm, sshremote  # noqa: E402
from app.pve import ProxmoxError  # noqa: E402

LEASE = {
    "id": "lease-1",
    "username": "alice",
    "node": "pve1",
    "vmid": 109,
    "guest_type": "qemu",
    "os_type": "linux",
    "mode": "compat",
    "_mirror_host_id": "",
}


def run(coro):
    return asyncio.run(coro)


class DisabledExecClient:
    async def qemu_agent_exec(self, node, vmid, argv):
        raise ProxmoxError(
            "Agent error: Command guest-exec has been disabled: the command is not allowed",
            500,
        )


class DisabledFileClient:
    async def qemu_agent_file_open(self, node, vmid, path, mode="wb"):
        raise ProxmoxError(
            "Agent error: The command guest-file-open has been disabled for this instance",
            500,
        )


class MissingAgentClient:
    async def qemu_agent_exec(self, node, vmid, argv):
        raise ProxmoxError("No QEMU guest agent configured", 500)


class TestDetect:
    @pytest.mark.parametrize(
        "text",
        [
            "Agent error: Command guest-exec has been disabled: the command is not allowed",
            "The command guest-exec has been disabled for this instance",
            "guest-file-open not allowed",
        ],
    )
    def test_recognises_disabled_rpcs(self, text: str) -> None:
        assert aivm._guest_rpc_denied(ProxmoxError(text, 500))

    @pytest.mark.parametrize(
        "text",
        [
            "No QEMU guest agent configured",
            "Agent error: timeout",
            "guest-exec failed with exit code 1",
        ],
    )
    def test_ignores_other_errors(self, text: str) -> None:
        assert aivm._guest_rpc_denied(ProxmoxError(text, 500)) == ""


class TestMessages:
    def test_exec_disabled_points_at_the_guest_config(self, monkeypatch) -> None:
        async def fake_client(lease):
            return DisabledExecClient()

        monkeypatch.setattr(aivm, "_client_for", fake_client)
        with pytest.raises(aivm.ToolDenied) as exc:
            run(aivm._agent_exec(LEASE, ["sh", "-c", "true"]))
        message = str(exc.value)
        assert "/etc/sysconfig/qemu-ga" in message
        assert "guest-exec" in message
        assert "qemu-guest-agent" in message
        # 不能再误导成「没装 / 没运行」
        assert "没有响应" not in message
        assert "not answering" not in message

    def test_windows_file_rpc_disabled_is_explained(self, monkeypatch) -> None:
        """Linux 已改走 guest-exec；Windows 仍用 QGA 文件接口，错误也要说清楚。"""

        async def fake_client(lease):
            return DisabledFileClient()

        monkeypatch.setattr(aivm, "_client_for", fake_client)
        windows = {**LEASE, "os_type": "windows"}
        with pytest.raises(aivm.ToolDenied) as exc:
            run(aivm._write_remote(windows, r"C:\Temp\test.cfg", "x"))
        message = str(exc.value)
        assert "/etc/sysconfig/qemu-ga" in message
        assert "guest-file-open" in message

    def test_missing_agent_keeps_the_original_wording(self, monkeypatch) -> None:
        async def fake_client(lease):
            return MissingAgentClient()

        monkeypatch.setattr(aivm, "_client_for", fake_client)
        with pytest.raises(aivm.ToolDenied) as exc:
            run(aivm._agent_exec(LEASE, ["sh", "-c", "true"]))
        message = str(exc.value)
        assert "没有响应" in message or "not answering" in message
        assert "No QEMU guest agent configured" in message


class TestExecWrite:
    """Linux 写文件走 guest-exec：PVE 没实现 agent/file-*，不能再依赖它。"""

    def test_writes_base64_chunks_and_restores_direct(self, monkeypatch) -> None:
        commands: list[str] = []

        async def fake_exec(lease, argv, *, timeout=0):
            commands.append(argv[2])
            return {"exitcode": 0, "out": "", "err": ""}

        async def fake_read(lease, path):
            return "配置内容\n"

        monkeypatch.setattr(aivm, "_agent_exec", fake_exec)
        monkeypatch.setattr(aivm, "_read_remote_text", fake_read)
        lease = dict(LEASE)
        run(aivm._write_remote(lease, "/etc/cloud/cloud.cfg.d/x.cfg", "配置内容\n"))

        assert any(cmd.startswith("printf %s ") for cmd in commands)
        assert any("base64 -d" in cmd for cmd in commands)
        assert any("rm -f" in cmd for cmd in commands)
        # 临时文件带随机名，不和其他写入互相踩
        assert any(".pvecenter-write-" in cmd for cmd in commands)
        # 写文件要 root；结束后不能把 _direct 残留在租约里
        assert "_direct" not in lease

    def test_read_back_mismatch_is_an_error(self, monkeypatch) -> None:
        async def fake_exec(lease, argv, *, timeout=0):
            return {"exitcode": 0, "out": "", "err": ""}

        async def fake_read(lease, path):
            return "别的程序改过了\n"

        monkeypatch.setattr(aivm, "_agent_exec", fake_exec)
        monkeypatch.setattr(aivm, "_read_remote_text", fake_read)
        with pytest.raises(aivm.ToolDenied) as exc:
            run(aivm._write_remote(dict(LEASE), "/etc/cloud/cloud.cfg", "配置内容\n"))
        assert "回读" in str(exc.value)


class TestSshFallback:
    """SELinux 下 QGA 写不了 /etc：应切到同一台 VM 的 root SSH 受管主机。"""

    def test_qga_write_ok_keeps_the_agent_channel(self, monkeypatch) -> None:
        async def fake_text(lease, command, *, timeout=0):
            return "ok"

        monkeypatch.setattr(aivm, "_guest_text", fake_text)
        lease = {**LEASE, "access": "ops"}
        assert run(aivm._choose_guest_channel(lease)) == ""
        assert "_ssh_host_row" not in lease

    def test_selinux_block_switches_to_ssh(self, monkeypatch) -> None:
        row = {"id": "h-rocky", "host": "172.16.149.103", "username": "root"}
        commands: list[str] = []

        async def fake_text(lease, command, *, timeout=0):
            return "denied"

        async def fake_host(lease):
            return row

        async def fake_run(host_row, command, timeout=0, on_output=None):
            commands.append(command)
            return True, "0"

        monkeypatch.setattr(aivm, "_guest_text", fake_text)
        monkeypatch.setattr(aivm, "_managed_root_host_for_vm", fake_host)
        monkeypatch.setattr(sshremote, "run_command", fake_run)

        lease = {**LEASE, "access": "ops"}
        note = run(aivm._choose_guest_channel(lease))
        assert "SSH" in note
        assert lease["_ssh_host_row"] == row

        result = run(aivm._agent_exec(lease, ["sh", "-c", "id -u"]))
        assert result == {"exitcode": 0, "out": "0", "err": ""}
        assert "id -u" in commands[-1]

    def test_no_managed_host_is_a_clear_error(self, monkeypatch) -> None:
        async def fake_text(lease, command, *, timeout=0):
            return "denied"

        async def fake_host(lease):
            return None

        monkeypatch.setattr(aivm, "_guest_text", fake_text)
        monkeypatch.setattr(aivm, "_managed_root_host_for_vm", fake_host)
        with pytest.raises(aivm.ToolDenied) as exc:
            run(aivm._choose_guest_channel({**LEASE, "access": "ops"}))
        assert "受管主机" in str(exc.value)



class TestSshEscalation:
    """临时 SSH 通道的提权：sudo -> doas -> 普通用户；sshd 状态兼容 OpenRC。"""

    def test_ssh_exec_falls_back_to_doas(self, monkeypatch) -> None:
        calls: list[str] = []

        async def fake_run(row, command, timeout=0, on_output=None):
            calls.append(command)
            if command.startswith("sudo "):
                return False, "sh: sudo: not found"
            return True, "ok"

        monkeypatch.setattr(sshremote, "run_command", fake_run)
        lease = {
            **LEASE,
            "access": "ops",
            "_ssh_host_row": {"id": "tmp", "host": "1.2.3.4", "username": "alpine", "use_sudo": True},
        }
        result = run(aivm._agent_exec(lease, ["sh", "-c", "id -u"]))
        assert result["exitcode"] == 0
        assert len(calls) == 2
        assert calls[1].startswith("doas -n ")

    def test_sshd_running_accepts_openrc_started(self) -> None:
        assert aivm._sshd_running("status: started") is True
        assert aivm._sshd_running("active") is True
        assert aivm._sshd_running("sshd is running") is True
        assert aivm._sshd_running("inactive") is False
        assert aivm._sshd_running("status: stopped") is False
        assert aivm._sshd_running("") is False


class TestRootSshMainBlock:
    """主配置兜底块不能带 Include：CentOS 7 的 OpenSSH 7.4 不认该指令。"""

    def test_main_block_has_no_include(self) -> None:
        block = aivm.ROOT_SSH_MAIN_BLOCK
        assert "Include" not in block
        assert "PermitRootLogin yes" in block
        assert "PasswordAuthentication yes" in block
        # drop-in 正文同样不含 Include（否则会递归包含自己）
        assert "Include" not in aivm.ROOT_SSH_DROPIN_BODY
