"""多机 SSH 安全：主机 CRUD、远程命令构造、回传解析与多机聚合。

不连真机器：把 ``sshremote.run_command`` 换成桩，直接验证「发的是什么命令、
回来的东西怎么解析」。真 SSH 只差一个 paramiko 连接，逻辑都被这里覆盖。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import types
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import guestip, pve, reportcache, sshguard, sshremote, store  # noqa: E402
from test_api_routes import api, auth_headers, user_with_permissions  # noqa: E402,F401

NOW = time.time()


def run(coro):
    """项目没装 pytest-asyncio，这里显式跑一次事件循环。"""
    return asyncio.run(coro)


def line_iso(ts: float, message: str, pid: int = 1000) -> str:
    stamp = datetime.fromtimestamp(ts).astimezone().isoformat()
    return f"{stamp} pve-node sshd[{pid}]: {message}"


@pytest.fixture()
def no_db(monkeypatch):
    """这些用例不需要库：policy 直接给默认值。

    关键：TestCase 的数据库连接池绑在 TestClient 那个事件循环上，而这里用
    ``asyncio.run`` 另起一个循环，再去碰连接池就会报 "Event loop is closed"。
    """
    async def fake_policy() -> Dict[str, Any]:
        return dict(sshguard.DEFAULT_POLICY)

    monkeypatch.setattr(sshguard, "load_policy", fake_policy)


@pytest.fixture()
def stub_remote(monkeypatch):
    """把远程执行换成可控的桩：记录命令、返回预设输出。"""
    calls: List[str] = []
    outputs: Dict[str, str] = {"*": ""}

    async def fake_run(row: Dict[str, Any], command: str, timeout: float = 15.0):
        calls.append(command)
        for key, value in outputs.items():
            if key != "*" and key in command:
                return True, value
        return True, outputs["*"]

    monkeypatch.setattr(sshremote, "run_command", fake_run)
    return {"calls": calls, "outputs": outputs}


# ------------------------------------------------------------------- 主机模型
@pytest.fixture(autouse=True)
def _import_local_host(request):
    """本机管控默认是关的（容器里读不到宿主机日志，也不该默认打开）。

    这四个模块的接口用例测的都是「已把面板本机纳入管控」之后的行为，
    所以只要用例用了 ``api``（真正的 TestClient），就先把开关打开。
    """
    if "api" not in request.fixturenames:
        return
    api = request.getfixturevalue("api")
    resp = api.post("/api/ssh/local", headers=auth_headers(api))
    assert resp.status_code == 200, resp.text
    # 登录会顺手种下会话 cookie；后面的用例可能要断言「未登录」被拒，
    # 所以这里把 cookie 清掉，认证只走各用例自己带的 Authorization 头。
    api.cookies.clear()


class TestHostModel:
    def test_requires_host(self) -> None:
        with pytest.raises(ValueError):
            sshremote.normalise_host({"host": ""})

    def test_rejects_shell_metacharacters(self) -> None:
        with pytest.raises(ValueError):
            sshremote.normalise_host({"host": "1.2.3.4; rm -rf /"})

    def test_port_and_enum_normalised(self) -> None:
        row = sshremote.normalise_host(
            {"host": "10.0.0.5", "port": 2222, "auth_type": "password", "log_source": "secure"}
        )
        assert row["port"] == 2222
        assert row["auth_type"] == "password"
        assert row["log_source"] == "secure"

    def test_empty_secret_keeps_old_value(self) -> None:
        first = sshremote.normalise_host({"host": "10.0.0.6", "secret": "key-a"})
        second = sshremote.normalise_host({"host": "10.0.0.6", "secret": ""}, first)
        assert second["secret"] == first["secret"]

    def test_secret_is_encrypted_at_rest(self) -> None:
        row = sshremote.normalise_host({"host": "10.0.0.7", "secret": "super-secret"})
        assert "super-secret" not in row["secret"]
        assert sshremote.decrypt_secret(row) == "super-secret"

    def test_public_view_never_leaks_secret(self) -> None:
        row = sshremote.normalise_host({"host": "10.0.0.8", "secret": "abc"})
        public = sshremote.public_host(row)
        assert "abc" not in str(public)
        assert public["secret_set"] is True


class TestConnectCredentials:
    """凭据缺失 / 解不开时要给出可操作的错误，而不是 paramiko 的
    ``No authentication methods available``。"""

    def test_missing_private_key_is_explained(self) -> None:
        row = {
            "host": "127.0.0.1",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            "secret": "",
        }
        with pytest.raises(ValueError, match="没有保存私钥"):
            sshremote._connect(row)

    def test_missing_password_is_explained(self) -> None:
        row = {
            "host": "127.0.0.1",
            "port": 22,
            "username": "root",
            "auth_type": "password",
            "secret": "",
        }
        with pytest.raises(ValueError, match="没有保存口令"):
            sshremote._connect(row)

    def test_undecryptable_secret_is_explained(self) -> None:
        row = {
            "host": "127.0.0.1",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            # 有密文但解不开：模拟 SECRET_KEY 变更或更早的加密上下文
            "secret": "enc:v1:AAAA",
        }
        with pytest.raises(ValueError, match="无法解密"):
            sshremote._connect(row)

    def test_private_key_saved_under_password_auth_is_explained(self) -> None:
        """把「密钥」主机改成「口令」但没换凭据：以前只会得到 Authentication failed。"""
        row = {
            "host": "127.0.0.1",
            "port": 22,
            "username": "root",
            "auth_type": "password",
            "secret": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
        }
        with pytest.raises(ValueError, match="保存的内容是私钥"):
            sshremote._connect(row)

    def test_password_saved_under_key_auth_is_explained(self) -> None:
        row = {
            "host": "127.0.0.1",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            "secret": "p@ssw0rd",
        }
        with pytest.raises(ValueError, match="不是私钥"):
            sshremote._connect(row)


class TestCommands:
    @pytest.mark.parametrize(
        "log_source,expected",
        [
            ("auto", "journalctl -u ssh -u sshd"),
            ("journalctl", "journalctl -u ssh -u sshd"),
            ("secure", "/var/log/secure"),
            ("auth.log", "/var/log/auth.log"),
        ],
    )
    def test_log_command_per_source(self, log_source: str, expected: str) -> None:
        row = {"log_source": log_source, "use_sudo": 0}
        assert expected in sshremote.log_command(row, NOW - 3600)

    def test_sudo_prefix_when_needed(self) -> None:
        row = {"log_source": "journalctl", "use_sudo": 1}
        assert sshremote.log_command(row, NOW - 3600).startswith("sudo -n ")
        assert sshremote._fail2ban_cmd({"use_sudo": 1}, "status") == "sudo -n fail2ban-client status"
        assert sshremote._fail2ban_cmd({"use_sudo": 0}, "status") == "fail2ban-client status"


# ------------------------------------------------------------------- 远程采集
class TestRemoteReport:
    def _host(self, **kwargs: Any) -> Dict[str, Any]:
        row = sshremote.normalise_host(
            {
                "host": "10.0.0.9",
                "name": "pve-1",
                "username": "root",
                "secret": "key",
                **kwargs,
            }
        )
        return row

    def test_parses_remote_log_like_local(self, no_db) -> None:
        """远程日志与本机走同一套解析：pam + Failed password 去重、噪声不算。"""
        output = "\n".join(
            [
                line_iso(NOW - 60, "Failed password for root from 1.2.3.4 port 22 ssh2", 1),
                line_iso(NOW - 50, "Failed password for admin from 1.2.3.4 port 23 ssh2", 2),
                line_iso(NOW - 40, "Connection closed by 5.5.5.5 port 5000 [preauth]", 3),
                line_iso(NOW - 30, "Accepted password for root from 10.9.9.9 port 24 ssh2", 4),
            ]
        )

        async def fake(row, command, timeout=15.0):
            return True, output

        original = sshremote.run_command
        sshremote.run_command = fake
        try:
            report = run(sshremote.remote_report(self._host(), hours=24))
        finally:
            sshremote.run_command = original

        assert report["ok"] is True
        assert report["name"] == "pve-1"
        assert report["summary"]["failures"] == 2  # 噪声行不算
        assert report["summary"]["distinct_ips"] == 1
        assert report["summary"]["logins"] == 1
        assert report["top_ips"][0]["ip"] == "1.2.3.4"
        assert report["source"]["host"] == "pve-1"

    def test_failure_is_reported_not_swallowed(self, no_db) -> None:
        async def fake(row, command, timeout=15.0):
            return False, "Permission denied (publickey)."

        original = sshremote.run_command
        sshremote.run_command = fake
        try:
            report = run(sshremote.remote_report(self._host(), hours=24))
        finally:
            sshremote.run_command = original
        assert report["ok"] is False
        assert "Permission denied" in report["error"]
        assert report["source"]["available"] is False


class TestRemoteFail2ban:
    def test_status_parses_jails(self, no_db) -> None:
        async def fake(row, command, timeout=15.0):
            if command.endswith("status"):
                return True, "Status\n|- Jail list:\tsshd, nginx-http-auth"
            if command.endswith("status sshd"):
                return True, (
                    "Status for the jail: sshd\n|- Currently banned:\t2\n"
                    "`- Banned IP list:\t1.2.3.4 5.6.7.8\n"
                )
            return True, ""

        row = sshremote.normalise_host({"host": "10.0.0.10", "name": "pve-2"})
        original = sshremote.run_command
        sshremote.run_command = fake
        try:
            status = run(sshremote.remote_fail2ban_status(row))
        finally:
            sshremote.run_command = original
        assert status["installed"] is True
        assert status["jails"] == ["sshd", "nginx-http-auth"]
        assert status["preferred"] == "sshd"
        assert status["details"][0]["banned_ips"] == ["1.2.3.4", "5.6.7.8"]

    def test_ban_command_shape_and_validation(self) -> None:
        calls: List[str] = []

        async def fake(row, command, timeout=15.0):
            calls.append(command)
            return True, "1"

        row = sshremote.normalise_host({"host": "10.0.0.11", "use_sudo": True, "secret": "k"})
        original = sshremote.run_command
        sshremote.run_command = fake
        try:
            run(sshremote.remote_fail2ban_action(row, "ban", "sshd", "1.2.3.4"))
            run(sshremote.remote_fail2ban_action(row, "unban", "sshd", "1.2.3.4"))
            with pytest.raises(ValueError):
                run(sshremote.remote_fail2ban_action(row, "ban", "sshd;rm", "1.2.3.4"))
            with pytest.raises(ValueError):
                run(sshremote.remote_fail2ban_action(row, "ban", "sshd", "1.2.3.4; id"))
        finally:
            sshremote.run_command = original
        assert calls[0] == "sudo -n fail2ban-client set sshd banip 1.2.3.4"
        assert calls[1] == "sudo -n fail2ban-client set sshd unbanip 1.2.3.4"
        assert len(calls) == 2  # 非法输入根本没发出去

    def test_runtime_error_surfaces_output(self) -> None:
        async def fake(row, command, timeout=15.0):
            return False, "Failed to access socket path"

        row = sshremote.normalise_host({"host": "10.0.0.12"})
        original = sshremote.run_command
        sshremote.run_command = fake
        try:
            with pytest.raises(RuntimeError):
                run(sshremote.remote_fail2ban_action(row, "reload"))
        finally:
            sshremote.run_command = original


# ------------------------------------------------------------------- 接口
class TestFleetApi:
    def _create_host(self, client, headers, **overrides) -> Dict[str, Any]:
        payload = {
            "name": "pve-1",
            "host": "10.0.0.20",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            "secret": "-----BEGIN OPENSSH PRIVATE KEY-----\nxxx\n-----END OPENSSH PRIVATE KEY-----",
            "use_sudo": False,
            "log_source": "auto",
            "enabled": True,
        }
        payload.update(overrides)
        resp = client.post("/api/ssh/hosts", headers=headers, json=payload)
        assert resp.status_code == 200, resp.text
        return resp.json()["host"]

    def test_host_crud_and_secret_masking(self, api) -> None:
        headers = auth_headers(api)
        host = self._create_host(api, headers)
        assert host["secret_set"] is True
        assert "secret" not in host

        listed = api.get("/api/ssh/hosts", headers=headers).json()
        assert any(item["id"] == host["id"] for item in listed)
        assert all("secret" not in item for item in listed)

        updated = api.put(
            f"/api/ssh/hosts/{host['id']}",
            headers=headers,
            json={"name": "pve-1-new", "host": host["host"], "secret": ""},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["host"]["name"] == "pve-1-new"
        # 留空 = 沿用旧凭据
        assert updated.json()["host"]["secret_set"] is True

        assert api.delete(f"/api/ssh/hosts/{host['id']}", headers=headers).status_code == 200
        assert not any(item["id"] == host["id"] for item in api.get("/api/ssh/hosts", headers=headers).json())

    def test_invalid_host_rejected(self, api) -> None:
        headers = auth_headers(api)
        bad = api.post(
            "/api/ssh/hosts",
            headers=headers,
            json={"host": "10.0.0.21; rm -rf /", "username": "root", "secret": "x"},
        )
        assert bad.status_code == 400
        assert "不合法" in bad.json()["detail"]

    def test_viewer_cannot_manage_hosts(self, api) -> None:
        # 受管主机列表属于主机级数据，默认只给管理员；用自定义角色授予「读」
        viewer = user_with_permissions(api, ["ssh.view"], "sshview2")
        assert api.get("/api/ssh/hosts", headers=viewer).status_code == 200
        assert (
            api.post(
                "/api/ssh/hosts",
                headers=viewer,
                json={"host": "10.0.0.22", "username": "root", "secret": "x"},
            ).status_code
            == 403
        )

    def test_fleet_overview_includes_local_and_remote(self, api, stub_remote) -> None:
        """汇总里有本机，也有受管主机；远程失败会单独标出来而不是整页 500。"""
        headers = auth_headers(api)
        self._create_host(api, headers, name="pve-x", host="10.0.0.23")
        stub_remote["outputs"]["journalctl"] = "\n".join(
            [
                line_iso(NOW - 30, "Failed password for root from 9.9.9.9 port 22 ssh2", 1),
                line_iso(NOW - 20, "Failed password for root from 9.9.9.9 port 23 ssh2", 2),
            ]
        )
        overview = api.get("/api/ssh/fleet", headers=headers)
        assert overview.status_code == 200, overview.text
        data = overview.json()
        ids = {item["id"] for item in data["hosts"]}
        assert "local" in ids
        assert len(ids) == 2  # 本机 + 这台
        remote = next(item for item in data["hosts"] if item["id"] != "local")
        assert remote["ok"] is True
        assert remote["summary"]["failures"] == 2
        assert remote["top_ips"][0]["ip"] == "9.9.9.9"
        assert data["totals"]["hosts"] == 2

    def test_fleet_failures_endpoint(self, api, stub_remote) -> None:
        headers = auth_headers(api)
        host = self._create_host(api, headers, name="pve-y", host="10.0.0.24")
        stub_remote["outputs"]["journalctl"] = line_iso(
            NOW - 30, "Failed password for root from 8.8.8.8 port 22 ssh2", 1
        )
        resp = api.get(f"/api/ssh/fleet/{host['id']}/failures?hours=24", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["failures"][0]["ip"] == "8.8.8.8"

        assert api.get("/api/ssh/fleet/nope/failures", headers=headers).status_code == 404

    def test_fleet_ban_uses_remote_command(self, api, stub_remote) -> None:
        headers = auth_headers(api)
        host = self._create_host(api, headers, name="pve-z", host="10.0.0.25")
        stub_remote["outputs"]["fail2ban-client status"] = "Status\n|- Jail list:\tsshd"
        resp = api.post(
            f"/api/ssh/fleet/{host['id']}/fail2ban/ban",
            headers=headers,
            json={"jail": "sshd", "ip": "1.2.3.4"},
        )
        assert resp.status_code == 200, resp.text
        assert "fail2ban-client set sshd banip 1.2.3.4" in stub_remote["calls"]

    def test_managed_host_login_activity_and_known_ips_are_host_scoped(
        self, api, stub_remote
    ) -> None:
        """普通用户能看自己名下受管主机的「登录活动 / 已知 IP」，且看不到别人的。

        面板本机恒为管理员专属；受管主机的登录历史与已知 IP 按 host_id 落库，
        接口走 hostscope.require_host_access，前端按当前作用域调用。
        """
        admin = auth_headers(api)
        host = self._create_host(api, admin, name="pve-u", host="10.0.0.26")
        viewer = user_with_permissions(api, ["ssh.view", "ssh.manage"], "sshowner")
        other = user_with_permissions(api, ["ssh.view", "ssh.manage"], "sshother")

        # 管理员添加的主机默认不归普通用户：受管主机接口都是 403
        assert (
            api.get(f"/api/ssh/hosts/{host['id']}/logins", headers=viewer).status_code
            == 403
        )
        assert (
            api.get(
                f"/api/ssh/hosts/{host['id']}/known-ips", headers=viewer
            ).status_code
            == 403
        )
        assert api.get("/api/ssh/hosts/local/logins", headers=viewer).status_code == 403

        # 指派给 viewer 之后，它采集该主机的 SSH 登录并落库
        assigned = api.put(
            f"/api/ssh/hosts/{host['id']}/owner",
            headers=admin,
            json={"username": "sshowner"},
        )
        assert assigned.status_code == 200, assigned.text

        stub_remote["outputs"]["journalctl"] = line_iso(
            NOW - 30, "Accepted password for root from 10.9.9.9 port 24 ssh2", 4
        )
        fleet = api.get("/api/ssh/fleet?refresh=1", headers=viewer)
        assert fleet.status_code == 200, fleet.text
        assert any(item["id"] == host["id"] for item in fleet.json()["hosts"])

        logins = api.get(f"/api/ssh/hosts/{host['id']}/logins", headers=viewer)
        assert logins.status_code == 200, logins.text
        rows = logins.json()["logins"]
        assert rows and rows[0]["ip"] == "10.9.9.9"
        assert rows[0]["new_ip"] == 1

        # 标记已知 → 取消已知，只影响这台主机；另一台主机不受影响
        trusted = api.post(
            f"/api/ssh/hosts/{host['id']}/known-ips",
            headers=viewer,
            json={"ip": "10.9.9.9", "note": "跳板机"},
        )
        assert trusted.status_code == 200, trusted.text
        known = api.get(f"/api/ssh/hosts/{host['id']}/known-ips", headers=viewer)
        assert known.status_code == 200
        assert [row["ip"] for row in known.json()] == ["10.9.9.9"]
        forgotten = api.delete(
            f"/api/ssh/hosts/{host['id']}/known-ips/10.9.9.9", headers=viewer
        )
        assert forgotten.status_code == 200, forgotten.text
        assert forgotten.json()["removed"] == 1

        # 别人的主机（owner=admin）对 viewer 不可见，反之亦然
        assert (
            api.get(
                f"/api/ssh/hosts/{host['id']}/logins", headers=other
            ).status_code
            == 403
        )

        # 面板本机数据仍只对管理员开放
        assert api.get("/api/ssh/logins", headers=viewer).status_code == 403
        assert api.get("/api/ssh/known-ips", headers=viewer).status_code == 403


# ------------------------------------------------------------------- 指纹采集
class TestFingerprintCapture:
    """指纹必须能从连接本身取到。

    曾经的 bug：只依赖 paramiko 的 ``MissingHostKeyPolicy`` 回调取指纹。paramiko
    只在「主机密钥不在已知列表里」时才回调它 —— 目标主机只要出现在面板本机的
    ``~/.ssh/known_hosts`` 里，回调就不会触发、指纹是空串，于是「确认并信任」会
    返回成功却把空指纹存进库，界面上的「未确认」永远消不掉（表现为点了没反应）。
    """

    class _Transport:
        def __init__(self, key: Any) -> None:
            self._key = key

        def get_remote_server_key(self) -> Any:
            return self._key

    class _Client:
        def __init__(self, transport: Any) -> None:
            self._transport = transport

        def get_transport(self) -> Any:
            return self._transport

        def close(self) -> None:
            pass

    def test_fingerprint_comes_from_transport(self) -> None:
        key = types.SimpleNamespace(asbytes=lambda: b"host-key-bytes")
        fingerprint = sshremote.server_key_fingerprint(
            self._Client(self._Transport(key))
        )
        assert fingerprint.startswith("SHA256:")
        assert fingerprint == sshremote._fingerprint(key)

    def test_no_transport_returns_empty(self) -> None:
        assert sshremote.server_key_fingerprint(self._Client(None)) == ""

    def test_broken_client_does_not_raise(self) -> None:
        class _Broken:
            def get_transport(self) -> Any:
                raise RuntimeError("transport 已经关了")

        assert sshremote.server_key_fingerprint(_Broken()) == ""

    def test_trust_refuses_to_save_empty_fingerprint(self, monkeypatch) -> None:
        saved: Dict[str, Any] = {}

        def _fake_connect(row: Dict[str, Any], trust_first: bool = False) -> Any:
            return self._Client(None), ""

        async def _fake_save(raw: Dict[str, Any], username: str = "") -> Any:
            saved.update(raw)
            return raw

        monkeypatch.setattr(sshremote, "_connect", _fake_connect)
        monkeypatch.setattr(sshremote, "save_host", _fake_save)

        result = run(sshremote.trust_fingerprint({"id": "h1", "host": "10.0.0.9"}))

        assert result["ok"] is False
        assert "指纹" in result["detail"]
        # 关键：不能「报成功但什么都没写进去」
        assert saved == {}

    def test_trust_saves_the_real_fingerprint(self, monkeypatch) -> None:
        saved: Dict[str, Any] = {}

        def _fake_connect(row: Dict[str, Any], trust_first: bool = False) -> Any:
            return self._Client(None), "SHA256:abcdef"

        async def _fake_save(raw: Dict[str, Any], username: str = "") -> Any:
            saved.update(raw)
            return raw

        monkeypatch.setattr(sshremote, "_connect", _fake_connect)
        monkeypatch.setattr(sshremote, "save_host", _fake_save)

        result = run(sshremote.trust_fingerprint({"id": "h1", "host": "10.0.0.9"}))

        assert result["ok"] is True
        assert result["fingerprint"] == "SHA256:abcdef"
        assert saved["known_host"] == "SHA256:abcdef"


# --------------------------------------------- 移除主机：连带清掉四套安全数据
class TestManagedHostPurge:
    """虚拟机删除之后（或它在 PVE 上被直接删掉之后），受管主机登记的清理规则。

    用例不碰数据库：``list_hosts`` / ``purge_host`` 换成桩，验证的是「哪些行
    该被清」这个判断 —— 判错了才是真正的风险：漏清理会让界面一直挂着一台
    连不上的机器，误清理会把用户手工添加的主机也一起删掉。
    """

    def _row(self, **kwargs: Any) -> Dict[str, Any]:
        row = {
            "id": "h1",
            "name": "web1（pve/100）",
            "host": "10.0.0.1",
            "origin": sshremote.ORIGIN_PANEL,
            "node": "pve",
            "vmid": 100,
            "conn_id": "c1",
        }
        row.update(kwargs)
        return row

    @pytest.fixture()
    def purged(self, monkeypatch) -> List[str]:
        """把真正的清理换成记录：断言「清了哪几台」即可。"""
        seen: List[str] = []

        async def fake_purge(host_id: str) -> int:
            seen.append(host_id)
            return 1

        monkeypatch.setattr(sshremote, "purge_host", fake_purge)
        return seen

    @pytest.fixture(autouse=True)
    def settings_store(self, monkeypatch) -> Dict[str, str]:
        """用例不碰库：settings 换成内存字典（墓碑 / 待登记队列 / 补偿队列都在里面）。"""
        data: Dict[str, str] = {}

        async def _get(key: str, default: Any = None) -> Any:
            return data.get(key, default)

        async def _set(key: str, value: str) -> None:
            data[key] = value

        monkeypatch.setattr(sshremote.store, "get_setting", _get)
        monkeypatch.setattr(sshremote.store, "set_setting", _set)
        return data

    def _stub_hosts(self, monkeypatch, rows: List[Dict[str, Any]]) -> None:
        async def fake_list(include_disabled: bool = True) -> List[Dict[str, Any]]:
            return rows

        monkeypatch.setattr(sshremote, "list_hosts", fake_list)

    # ---- 匹配规则
    def test_matches_by_vmid_not_by_node(self) -> None:
        assert sshremote._is_vm_host(self._row(), 100, "c1")
        # 迁移之后节点名就过时了：按节点匹配会把迁移过的机器当成「已删除」
        assert sshremote._is_vm_host(self._row(node="pve-2"), 100, "c1")

    def test_ignores_other_vmid_and_other_connection(self) -> None:
        assert not sshremote._is_vm_host(self._row(), 101, "c1")
        assert not sshremote._is_vm_host(self._row(), 100, "c2")

    def test_unbound_manual_hosts_are_never_touched(self) -> None:
        """没绑定虚拟机的手工主机与虚拟机的生命周期无关。"""
        assert not sshremote._is_vm_host(
            self._row(origin="manual", vmid=None, conn_id=""), 100, "c1"
        )

    def test_bound_manual_host_follows_its_vm(self) -> None:
        """手工添加但显式绑定了虚拟机的行，删除虚拟机时要一起清掉。

        回归：用户手工把 docker 服务器加进「SSH 安全」并绑定了那台虚拟机，
        删除虚拟机后它仍留在四页里；原先只认 origin=panel，这类行永远不清理。
        """
        assert sshremote._is_vm_host(self._row(origin="manual"), 100, "c1")
        # 绑定不完整（缺连接 id）时不猜，避免误删用户的手工主机
        assert not sshremote._is_vm_host(
            self._row(origin="manual", conn_id=""), 100, "c1"
        )
        # 存的是历史连接 id（连接删除重建后留下的 default / 旧 id）：不匹配
        assert not sshremote._is_vm_host(
            self._row(origin="manual", conn_id="default"), 100, "c1"
        )

    def test_empty_connection_id_on_either_side_still_matches(self) -> None:
        """老数据 / 未指定连接时不能因为连接 id 是空串就把该清的主机漏掉。"""
        assert sshremote._is_vm_host(self._row(conn_id=""), 100, "c1")
        assert sshremote._is_vm_host(self._row(conn_id="c1"), 100, "")

    def test_edit_keeps_the_vm_link(self) -> None:
        """编辑主机（改端口）不能把来源虚拟机弄丢，否则那台机器再也清不掉。"""
        first = sshremote.normalise_host(
            {
                "host": "10.0.0.1",
                "origin": sshremote.ORIGIN_PANEL,
                "node": "pve",
                "vmid": 100,
                "conn_id": "c1",
            }
        )
        second = sshremote.normalise_host({"host": "10.0.0.1", "port": 2222}, first)
        assert (second["node"], second["vmid"], second["conn_id"]) == ("pve", 100, "c1")
        assert sshremote.public_host(second)["vmid"] == 100

    def test_vmid_is_normalised(self) -> None:
        assert sshremote.normalise_host({"host": "10.0.0.1", "vmid": ""})["vmid"] is None
        assert sshremote.normalise_host({"host": "10.0.0.1", "vmid": "100"})["vmid"] == 100

    # ---- 删机器时清理
    def test_purge_vm_hosts_only_drops_that_vm(self, monkeypatch, purged) -> None:
        self._stub_hosts(
            monkeypatch,
            [
                self._row(),
                self._row(id="h2", vmid=101),
                self._row(id="h3", origin="manual", vmid=None, conn_id=""),
                self._row(id="h4", conn_id="c2"),
            ],
        )
        assert run(sshremote.purge_vm_hosts(100, "c1")) == ["h1"]
        assert purged == ["h1"]

    def test_purge_records_a_tombstone(self, monkeypatch, purged) -> None:
        """删除时先落墓碑：VMID 被新机器复用之后，对账才认得出这是残留。"""
        self._stub_hosts(monkeypatch, [self._row()])

        run(sshremote.purge_vm_hosts(100, "c1", node="pve"))

        assert run(sshremote.is_reclaimed("c1", 100)) is True
        # 墓碑按连接分键：别的集群里的同号机器不受影响
        assert run(sshremote.is_reclaimed("c2", 100)) is False

    def test_purge_clears_the_pending_registration(self, monkeypatch, purged) -> None:
        """待登记队列也要清：否则 VMID 被复用后会给新机器凭空登记一台服务器。"""
        self._stub_hosts(monkeypatch, [self._row()])
        run(
            sshremote.remember_pending_registration(
                {"conn_id": "c1", "node": "pve", "vmid": 100, "name": "web1"}
            )
        )
        assert run(sshremote._load_pending())

        run(sshremote.purge_vm_hosts(100, "c1", node="pve"))

        assert run(sshremote._load_pending()) == {}

    def test_registering_a_rebuilt_vm_claims_the_vmid_back(self, monkeypatch) -> None:
        """删完重建（同号）：登记时必须撤掉墓碑。

        否则对账下一轮会把刚接入的主机当成「回收后复用」的残留清掉 —— 运维看到
        的是「刚纳管的服务器过几分钟自己消失了」。
        """
        from app import panelkey

        async def _save(raw: Dict[str, Any], username: str = "") -> Dict[str, Any]:
            return {**raw, "id": "h-new"}

        async def _key() -> str:
            return "PRIVATE KEY"

        monkeypatch.setattr(sshremote, "save_host", _save)
        monkeypatch.setattr(panelkey, "private_key", _key)
        # 指纹采纳是后台任务：这里直接丢掉协程，别在 asyncio.run 收尾时留下悬挂任务
        monkeypatch.setattr(
            sshremote.asyncio, "create_task", lambda coro: coro.close()
        )
        run(sshremote.remember_reclaimed("c1", 100))
        assert run(sshremote.is_reclaimed("c1", 100)) is True

        run(
            sshremote.register_managed_host(
                name="web1", host="10.0.0.5", conn_id="c1", node="pve", vmid=100
            )
        )

        assert run(sshremote.is_reclaimed("c1", 100)) is False

    def test_failed_purge_is_retried_by_the_job(self, monkeypatch) -> None:
        """清理失败要落补偿项并由作业重试 —— 只记一条 warning 等于放弃。"""
        attempts: List[int] = []

        async def flaky(vmid, conn_id="", *, node="", name=""):
            attempts.append(int(vmid))
            if len(attempts) == 1:
                raise RuntimeError("库抖动")
            return []

        monkeypatch.setattr(sshremote, "purge_vm_hosts", flaky)
        run(sshremote.enqueue_cleanup(100, "c1", "pve"))

        first = run(sshremote.process_pending_cleanup())
        assert (first["checked"], first["pending"]) == (1, 1)
        assert run(sshremote._load_cleanup())

        second = run(sshremote.process_pending_cleanup())
        assert (second["checked"], second["pending"]) == (1, 0)
        assert run(sshremote._load_cleanup()) == {}
        assert attempts == [100, 100]

    # ---- 周期核对（虚拟机在 PVE 上被直接删掉）
    def test_reconcile_drops_hosts_whose_vm_is_gone(self, monkeypatch, purged) -> None:
        self._stub_hosts(monkeypatch, [self._row(), self._row(id="h2", vmid=101)])

        class FakeClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                return [{"node": "pve", "vmid": 100}]  # 101 已经不存在了

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, FakeClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 1
        assert purged == ["h2"]

    def test_reconcile_never_drops_manual_hosts(self, monkeypatch, purged) -> None:
        """回归：自动对账不能删手工主机 —— 哪怕它绑了 VMID、连接 id 还是旧值。

        线上真实事故：三台手工主机里有两条存着 ``conn_id='default'``（连接删除
        重建后留下的历史值），对账把它们判成「所属连接已删除」直接清掉。手工
        主机归用户所有，后台作业只核对 ``origin=panel`` 的行。
        """
        self._stub_hosts(
            monkeypatch,
            [
                self._row(id="h1", origin="manual", name="Hermes-100", conn_id="default"),
                self._row(id="h2", origin="manual", vmid=None, conn_id="", name="物理机"),
            ],
        )

        class FakeClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                return []  # 虚拟机在面板外被删掉了

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, FakeClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 0
        assert purged == []

    def test_reconcile_drops_hosts_even_if_the_vmid_was_reused(
        self, monkeypatch, purged
    ) -> None:
        """回归：VMID 被新机器占用后，残留不能被当成「虚拟机还在」。

        PVE 分配 VMID 用的是「最小的空闲号」：机器一回收，这个号往往马上被新机器
        占走。只按「vmid 在不在」核对的话，残留会永久留在端口页里 —— 这就是
        「资源回收后服务器未自动移除」的根因。
        """
        self._stub_hosts(monkeypatch, [self._row()])

        class FakeClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                return [{"node": "pve", "vmid": 100}]  # 同号的新机器

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, FakeClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])
        run(sshremote.remember_reclaimed("c1", 100, node="pve"))

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 1
        assert result["tombstoned"] == 1
        assert purged == ["h1"]

    def test_reconcile_keeps_a_host_without_a_tombstone(
        self, monkeypatch, purged
    ) -> None:
        """没有墓碑就不动：别把「正常在用的机器」当成复用后的残留。"""
        self._stub_hosts(monkeypatch, [self._row()])

        class FakeClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                return [{"node": "pve", "vmid": 100}]

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, FakeClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 0
        assert purged == []

    def test_reconcile_reports_hosts_it_cannot_judge(
        self, monkeypatch, purged
    ) -> None:
        """缺 VMID 关联的面板主机无从核对：不猜、不删，但要如实报出来。"""
        self._stub_hosts(monkeypatch, [self._row(vmid=None)])
        monkeypatch.setattr(pve, "all_connection_clients", lambda: [])
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 0
        assert result["unresolved"] == ["h1"]
        assert purged == []

    def test_reconcile_keeps_hosts_when_inventory_unavailable(
        self, monkeypatch, purged
    ) -> None:
        """PVE 读不到清单（挂了 / 网络抖动）时一台都不能删。"""
        self._stub_hosts(monkeypatch, [self._row()])

        class BrokenClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                raise RuntimeError("PVE 不可达")

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, BrokenClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        assert run(sshremote.reconcile_panel_hosts())["removed"] == 0
        assert purged == []

    def test_reconcile_drops_hosts_of_a_deleted_connection(
        self, monkeypatch, purged
    ) -> None:
        """PVE 连接被删掉后，它名下登记的主机再也连不上，一并清掉。"""
        self._stub_hosts(monkeypatch, [self._row()])
        monkeypatch.setattr(pve, "all_connection_clients", lambda: [])
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c2"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["removed"] == 1
        assert purged == ["h1"]

    def test_reconcile_without_any_connection_touches_nothing(
        self, monkeypatch, purged
    ) -> None:
        self._stub_hosts(monkeypatch, [self._row()])
        monkeypatch.setattr(pve, "all_connection_clients", lambda: [])
        monkeypatch.setattr(store, "get_connections", lambda: [])

        assert run(sshremote.reconcile_panel_hosts())["removed"] == 0
        assert purged == []

    def test_reconcile_skips_hosts_without_a_connection_id(
        self, monkeypatch, purged
    ) -> None:
        """没记连接 id 的老数据不猜：宁可留着，也不要凭 VMID 猜错集群。"""
        self._stub_hosts(monkeypatch, [self._row(conn_id="")])
        monkeypatch.setattr(pve, "all_connection_clients", lambda: [])
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        assert run(sshremote.reconcile_panel_hosts())["removed"] == 0
        assert purged == []


# ------------------------------------------- 改名同步：虚拟机名跟着受管主机走
class TestManagedHostRename:
    """虚拟机改名后，受管主机的显示名要跟着改。

    「SSH 安全 / 端口进程 / 安全基线」三页展示的都是 ``ssh_hosts.name``，它由
    创建虚拟机时复制而来。改名只改 PVE 配置、不同步这张表的话，那三页会一直
    显示旧名字 —— 用户看到的就是「改了名但安全数据还挂在原来那台机器上」。
    """

    def _row(self, **kwargs: Any) -> Dict[str, Any]:
        row = {
            "id": "h1",
            "name": "web1（pve/100）",
            "host": "10.0.0.1",
            "origin": sshremote.ORIGIN_PANEL,
            "node": "pve",
            "vmid": 100,
            "conn_id": "c1",
        }
        row.update(kwargs)
        return row

    @pytest.fixture(autouse=True)
    def settings_store(self, monkeypatch) -> Dict[str, str]:
        data: Dict[str, str] = {}

        async def _get(key: str, default: Any = None) -> Any:
            return data.get(key, default)

        async def _set(key: str, value: str) -> None:
            data[key] = value

        monkeypatch.setattr(sshremote.store, "get_setting", _get)
        monkeypatch.setattr(sshremote.store, "set_setting", _set)
        return data

    @pytest.fixture()
    def sql_writes(self, monkeypatch):
        """库换成记录桩：断言改的是哪一行、写成什么名字；快照改名也换成记录。"""
        writes: List[tuple] = []
        invalidated: List[tuple] = []

        class _Cursor:
            rowcount = 1

        class _DB:
            async def execute(self, sql: str, params: Any = None) -> _Cursor:
                writes.append((sql, params))
                return _Cursor()

            async def commit(self) -> None:
                return None

        class _Connect:
            async def __aenter__(self) -> _DB:
                return _DB()

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        async def fake_rename(host_id: str, name: str) -> None:
            invalidated.append((host_id, name))

        monkeypatch.setattr(sshremote.database, "connect", lambda: _Connect())
        monkeypatch.setattr(sshremote, "_rename_report_cache", fake_rename)
        return writes, invalidated

    def _stub_hosts(self, monkeypatch, rows: List[Dict[str, Any]]) -> None:
        async def fake_list(include_disabled: bool = True) -> List[Dict[str, Any]]:
            return rows

        monkeypatch.setattr(sshremote, "list_hosts", fake_list)

    def test_rename_updates_the_panel_host_of_that_vm(self, monkeypatch, sql_writes) -> None:
        writes, invalidated = sql_writes
        self._stub_hosts(
            monkeypatch,
            [
                self._row(),
                self._row(id="h2", vmid=101, name="db（pve/101）"),
                self._row(id="h3", origin="manual", name="手工主机"),
            ],
        )

        changed = run(sshremote.rename_vm_hosts(100, "c1", node="pve", name="prod-web"))

        assert changed == 1
        assert len(writes) == 1
        sql, params = writes[0]
        assert "UPDATE ssh_hosts" in sql and "WHERE id = ?" in sql
        assert params[0] == "prod-web（pve/100）"
        assert params[-1] == "h1"
        # 快照/内存缓存里的名字要原地改掉；删除快照会让这两页暂时少一台
        assert invalidated == [("h1", "prod-web（pve/100）")]

    def test_manual_host_names_are_not_overwritten(self, monkeypatch, sql_writes) -> None:
        """用户手工改过名的受管主机保持原样：那是用户自己的命名。"""
        writes, _ = sql_writes
        self._stub_hosts(monkeypatch, [self._row(name="生产库")])

        assert run(sshremote.rename_vm_hosts(100, "c1", node="pve", name="prod-web")) == 0
        assert writes == []

    def test_pending_registration_is_renamed_too(self, monkeypatch, sql_writes) -> None:
        """DHCP 机器还没登记时改了名：队列里的名字也要改，否则登记时又用回旧名。"""
        self._stub_hosts(monkeypatch, [])
        run(
            sshremote.remember_pending_registration(
                {
                    "conn_id": "c1",
                    "node": "pve",
                    "vmid": 107,
                    "name": "web1（pve/107）",
                }
            )
        )

        assert run(sshremote.rename_vm_hosts(107, "c1", node="pve", name="prod-web")) == 1
        pending = run(sshremote._load_pending())
        assert pending["c1|pve|107"]["name"] == "prod-web（pve/107）"

    def test_reconcile_backfills_names_changed_outside_the_panel(
        self, monkeypatch, sql_writes
    ) -> None:
        """存量数据 / PVE 界面改的名：对账作业每 5 分钟补齐一次。"""
        writes, _ = sql_writes
        self._stub_hosts(monkeypatch, [self._row(name="web1（pve/100）")])

        class FakeClient:
            async def cluster_resources(self, rtype=None):  # noqa: ANN001
                return [{"node": "pve9", "vmid": 100, "name": "prod-web"}]

        monkeypatch.setattr(
            pve, "all_connection_clients", lambda: [({"id": "c1"}, FakeClient())]
        )
        monkeypatch.setattr(store, "get_connections", lambda: [{"id": "c1"}])

        result = run(sshremote.reconcile_panel_hosts())

        assert result["renamed"] == ["h1"]
        assert result["removed"] == 0
        assert writes[0][1][0] == "prod-web（pve9/100）"


class TestPendingRegistration:
    """DHCP 下发的机器：登记要等它自己报出地址。

    创建那一刻地址并不存在（cloud-init 里只有 ``ip=dhcp``），所以先记进待登记
    队列（``sshremote.remember_pending_registration``），再由后台任务与周期作业
    ``host_sync`` 拿这份队列去解析地址。这里验证队列这一层的编排：解析到就登记
    并出队，没解析到就留着，脏数据与超期项会被丢掉。
    """

    ITEM = {
        "conn_id": "c1",
        "node": "pve",
        "vmid": 107,
        "name": "test（pve/107）",
        "ssh_username": "root",
        "owner": "admin",
    }

    @pytest.fixture()
    def settings(self, monkeypatch) -> Dict[str, str]:
        """把 settings 换成内存里的一个 dict。"""
        box: Dict[str, str] = {}

        async def get(key: str, default: Any = None) -> Any:
            return box.get(key, default)

        async def set(key: str, value: str) -> None:
            box[key] = str(value)

        monkeypatch.setattr(store, "get_setting", get)
        monkeypatch.setattr(store, "set_setting", set)
        return box

    def _stub_pve(self, monkeypatch, ip: str) -> None:
        async def fake_resolve(client: Any, guest: Dict[str, Any]) -> str:
            return ip

        monkeypatch.setattr(guestip, "resolve", fake_resolve)
        monkeypatch.setattr(pve, "client_for_connection", lambda cid: object())

    def test_registers_once_the_machine_reports_an_address(self, settings, monkeypatch) -> None:
        run(sshremote.remember_pending_registration(dict(self.ITEM)))
        assert "c1|pve|107" in run(sshremote._load_pending())

        registered: List[Dict[str, Any]] = []

        async def fake_register(**kwargs: Any) -> Dict[str, Any]:
            registered.append(kwargs)
            return {"id": "h1"}

        monkeypatch.setattr(sshremote, "register_managed_host", fake_register)
        self._stub_pve(monkeypatch, "172.16.149.20")

        result = run(sshremote.process_pending_registrations())

        assert result["registered"] == 1
        assert registered[0]["host"] == "172.16.149.20"
        assert registered[0]["name"] == "test（pve/107）"
        assert registered[0]["node"] == "pve" and registered[0]["vmid"] == 107
        # 出队：下一轮不该再登记同一台（否则每 5 分钟多一台重复主机）
        assert run(sshremote._load_pending()) == {}

    def test_keeps_waiting_while_there_is_no_address(self, settings, monkeypatch) -> None:
        """没装 Guest Agent 的镜像会在队列里待到超期，而不是被反复重试登记。"""
        run(sshremote.remember_pending_registration(dict(self.ITEM)))
        self._stub_pve(monkeypatch, "")

        result = run(sshremote.process_pending_registrations())

        assert result == {"checked": 1, "registered": 0, "pending": 1}
        assert "c1|pve|107" in run(sshremote._load_pending())

    def test_forget_removes_the_item(self, settings) -> None:
        run(sshremote.remember_pending_registration(dict(self.ITEM)))
        run(sshremote.forget_pending_registration("c1", "pve", 107))
        assert run(sshremote._load_pending()) == {}

    def test_stale_items_are_dropped(self, settings) -> None:
        """超过保鲜期就丢：那台机器多半已被删除，或永远报不出地址。"""
        settings[sshremote.PENDING_KEY] = json.dumps(
            {
                "c1|pve|107": {
                    **self.ITEM,
                    "since": int(time.time()) - sshremote.PENDING_TTL - 60,
                }
            }
        )
        assert run(sshremote._load_pending()) == {}

    def test_malformed_items_are_dropped(self, settings, monkeypatch) -> None:
        settings[sshremote.PENDING_KEY] = json.dumps({"junk": {"since": int(time.time())}})
        self._stub_pve(monkeypatch, "")
        assert run(sshremote.process_pending_registrations()) == {
            "checked": 1,
            "registered": 0,
            "pending": 0,
        }

    def test_empty_queue_is_a_noop(self) -> None:
        assert run(sshremote.process_pending_registrations()) == {
            "checked": 0,
            "registered": 0,
            "pending": 0,
        }


class TestReportCacheInvalidation:
    """受管主机集合变了，就要让「端口进程 / 安全基线」的总览缓存作废。

    缓存的 key 只有「功能名 + 可见主机集合 + 语言」，**不含主机数量** ——
    不清的话，刚登记（或刚接入）的机器会命中那份还不含它的旧报告，最长 2 分钟
    不出现在全平台总览里，看着正像「面板下发的虚拟机没被纳管」。
    """

    def test_saving_a_host_drops_cached_reports(self) -> None:
        key = reportcache.scope_key("ports", None)
        reportcache.store(key, {"sentinel": True})
        assert reportcache.peek(key) is not None

        run(sshremote._invalidate_report_cache())

        assert reportcache.peek(key) is None

    def test_removing_one_host_only_purges_that_host(self, monkeypatch) -> None:
        """只影响一台机器时别把全站快照一起清掉。

        原先一律 ``reportcache.clear()``：改一台主机的端口，全站报告页下一轮都要
        重扫 SSH；而真正该清的那台（删除时）又可能清不干净，留下幽灵卡片。
        """
        from app import inspection

        purged: List[str] = []

        async def _purge(host_id: str, namespace: Any = None) -> int:
            purged.append(host_id)
            return 1

        async def _boom() -> None:
            raise AssertionError("不该全量清快照")

        monkeypatch.setattr(inspection, "purge_host", _purge)
        monkeypatch.setattr(reportcache, "clear", _boom)

        key = reportcache.scope_key("ports", None)
        reportcache.store(key, {"sentinel": True})

        run(sshremote._invalidate_report_cache("h1"))

        assert purged == ["h1"]
        # 内存缓存照旧整片丢：key 里带可见主机集合，没法按主机剔
        assert reportcache.peek(key) is None


class TestWriteFile:
    """远程写文件必须真的在线程里执行，并返回 ``(成功?, 错误)`` 二元组。

    回归：``write_file_sync`` 曾被误写成 ``async def``，``asyncio.to_thread``
    只拿回一个未 await 的协程对象，基线与远程策略写入都在解包处炸成
    ``TypeError: cannot unpack non-iterable coroutine object``（``fix-all`` 表现为
    全部加固失败，``fix`` 直接 500）。
    """

    def test_returns_tuple_after_writing_via_sftp(self, monkeypatch) -> None:
        written: Dict[str, str] = {}

        class FakeFile:
            def __init__(self, path: str) -> None:
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                return None

            def write(self, content: str) -> None:
                written[self.path] = content

        class FakeSftp:
            def open(self, path: str, mode: str) -> FakeFile:
                return FakeFile(path)

            def close(self) -> None:
                return None

        class FakeClient:
            def open_sftp(self) -> FakeSftp:
                return FakeSftp()

            def close(self) -> None:
                return None

        monkeypatch.setattr(
            sshremote, "_connect", lambda row, trust_first=False: (FakeClient(), "fp")
        )

        path = "/etc/ssh/sshd_config.d/99-panel-baseline.conf"
        content = "PermitRootLogin prohibit-password\n"
        result = run(sshremote.write_file({"host": "10.0.0.30"}, path, content))

        assert result == (True, "")
        assert written == {path: content}

    def test_sftp_failure_falls_back_to_tee(self, monkeypatch) -> None:
        sent: Dict[str, Any] = {}

        class FakeStream:
            def __init__(self) -> None:
                self.channel = FakeChannel()

        class FakeChannel:
            def __init__(self) -> None:
                self.payload = b""

            def send(self, data: bytes) -> None:
                self.payload += data

            def shutdown_write(self) -> None:
                return None

            def recv_exit_status(self) -> int:
                return 0

        class FakeStdout:
            def __init__(self) -> None:
                self.channel = FakeChannel()

        class FailingSftp:
            def open(self, path: str, mode: str):
                raise PermissionError("denied")

            def close(self) -> None:
                return None

        class FakeClient:
            def open_sftp(self) -> FailingSftp:
                return FailingSftp()

            def exec_command(self, command: str, timeout: float = 20):
                sent["command"] = command
                stdout = FakeStdout()
                sent["stdout"] = stdout
                return None, stdout, types.SimpleNamespace(read=lambda: b"")

            def close(self) -> None:
                return None

        monkeypatch.setattr(
            sshremote, "_connect", lambda row, trust_first=False: (FakeClient(), "fp")
        )

        result = run(
            sshremote.write_file(
                {"host": "10.0.0.30", "use_sudo": True}, "/etc/ssh/sshd_config", "x\n"
            )
        )

        assert result == (True, "")
        assert sent["command"].startswith("sudo -n tee ")
        assert sent["stdout"].channel.payload == b"x\n"

    def test_tee_failure_returns_error_tuple(self, monkeypatch) -> None:
        class FailingSftp:
            def open(self, path: str, mode: str):
                raise PermissionError("denied")

            def close(self) -> None:
                return None

        class FakeChannel:
            def send(self, data: bytes) -> None:
                return None

            def shutdown_write(self) -> None:
                return None

            def recv_exit_status(self) -> int:
                return 1

        class FakeStdout:
            def __init__(self) -> None:
                self.channel = FakeChannel()

        class FakeClient:
            def open_sftp(self) -> FailingSftp:
                return FailingSftp()

            def exec_command(self, command: str, timeout: float = 20):
                return None, FakeStdout(), types.SimpleNamespace(read=lambda: b"denied")

            def close(self) -> None:
                return None

        monkeypatch.setattr(
            sshremote, "_connect", lambda row, trust_first=False: (FakeClient(), "fp")
        )

        ok, error = run(sshremote.write_file({"host": "10.0.0.30"}, "/etc/x", "x\n"))

        assert ok is False
        assert "SFTP 写入失败" in error and "tee 也失败" in error


# ------------------------------------------ 连接池：不打搅正在跑命令的连接
class TestPoolRetireActive:
    """长命令（装 Guest Agent、等 cloud-init）跑几分钟很常见，超过 180s 空闲 TTL
    不代表连接不用了。清理 / 凭据刷新只应退役连接，等命令结束再关 —— 否则命令
    被半路截断，现场只剩一句「无输出」。"""

    class _Transport:
        def __init__(self, active: bool = True) -> None:
            self._active = active

        def is_active(self) -> bool:
            return self._active

    class _Client:
        def __init__(self) -> None:
            self.closed = 0
            self._transport = TestPoolRetireActive._Transport()

        def get_transport(self) -> Any:
            return self._transport

        def close(self) -> None:
            self.closed += 1

    def _entry(self, monkeypatch):
        monkeypatch.setattr(sshremote, "_pool", {})
        client = self._Client()
        entry = sshremote._PooledConnection(client)
        sshremote._pool["h1"] = entry
        return entry, client

    def test_sweep_keeps_busy_connection(self, monkeypatch):
        entry, client = self._entry(monkeypatch)
        entry.active = 1
        entry.last_used = time.time() - 10_000
        sshremote._sweep_pool()
        assert sshremote._pool.get("h1") is entry
        assert client.closed == 0

    def test_sweep_drops_idle_stale_connection(self, monkeypatch):
        entry, client = self._entry(monkeypatch)
        entry.last_used = time.time() - 10_000
        sshremote._sweep_pool()
        assert "h1" not in sshremote._pool
        assert client.closed == 1

    def test_forget_retires_busy_connection_until_command_ends(self, monkeypatch):
        entry, client = self._entry(monkeypatch)
        entry.active = 1
        sshremote.forget_connection("h1")
        assert "h1" not in sshremote._pool
        # 命令还在跑：连接先不关
        assert client.closed == 0
        sshremote._release_entry(entry)
        assert client.closed == 1

    def test_max_pool_only_evicts_idle_entries(self, monkeypatch):
        monkeypatch.setattr(sshremote, "_pool", {})
        busy = sshremote._PooledConnection(self._Client())
        busy.active = 1
        busy.last_used = time.time() - 10_000
        idle = sshremote._PooledConnection(self._Client())
        idle.last_used = time.time() - 1
        sshremote._pool["busy"] = busy
        sshremote._pool["idle"] = idle
        monkeypatch.setattr(sshremote, "POOL_MAX", 1)
        sshremote._sweep_pool()
        # 上限 1：只淘汰空闲的，忙的那条必须留着
        assert "busy" in sshremote._pool
        assert "idle" not in sshremote._pool
