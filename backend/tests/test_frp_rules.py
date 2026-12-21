"""frp 穿透规则的写入防线（V2-01）。

被修的漏洞：任何 ``frp.manage`` 用户都能建一条指向**任意内网目标**的规则
（``local_ip`` 想填什么填什么），改完立即重启 frpc 生效，且增删改都不需要
二次确认 —— 面板因此成了现成的内网端口转发器。现在三道闸都在
:mod:`app.frpguard` 里，这里覆盖它们的判定边界：

* 目标：回环 / 未指定 / 链路本地 / 组播 / 保留地址、面板自身地址、别人的机器
  与未放行网段一律拒绝；自己名下的机器与管理员放行的网段放行；
* 端口：只能落在管理员设定的区间内（默认 40000–50000）、关键端口不可占用、
  不可与其它规则撞车；
* 请求体：``{}`` / 缺字段不再被默认值填成一条 ``127.0.0.1:80 -> 10000``。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import frp, frpguard, guestip, ownership, pve  # noqa: E402
from app.config import settings  # noqa: E402
from app.schemas import FrpRuleIn, FrpRuleUpdateIn  # noqa: E402
from test_api_routes import (  # noqa: E402,F401
    api,
    auth_headers,
    user_with_permissions,
)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    """每条用例都从「没有白名单 / 阻止面板网段」的干净配置出发。"""
    monkeypatch.setattr(settings, "frp_allow_local_cidrs", "", raising=False)
    monkeypatch.setattr(settings, "frp_block_panel_subnet", True, raising=False)
    yield


def _check_target(value, *, username="alice", is_admin=False):
    return asyncio.run(
        frpguard.check_target(value, username=username, is_admin=is_admin)
    )


# ------------------------------------------------------------------ 端口策略
def test_port_outside_range_is_rejected() -> None:
    for port in (39999, 50001, 22, 0, -1, 8080):
        with pytest.raises(frpguard.PolicyError) as err:
            frpguard.check_remote_port(port, [])
        assert err.value.status_code == 400


def test_critical_ports_are_named_explicitly() -> None:
    """区间已覆盖这些端口，但仍要有专门的一句（区间被调整时不会误放）。"""
    for port in (22, 80, 443, 7001, 8006):
        assert port in frpguard.FORBIDDEN_REMOTE_PORTS
    with pytest.raises(frpguard.PolicyError):
        frpguard.check_remote_port(22, [])


def test_port_conflict_is_rejected_but_self_is_excluded() -> None:
    rules = [
        {"id": "r1", "name": "tunnel-1", "username": "bob", "remote_port": 40001},
    ]
    with pytest.raises(frpguard.PolicyError) as err:
        frpguard.check_remote_port(40001, rules)
    assert err.value.status_code == 409
    # 改自己那条规则时，原端口不算冲突
    assert frpguard.check_remote_port(40001, rules, exclude_id="r1") == 40001
    assert frpguard.check_remote_port(40002, rules) == 40002


def test_first_free_port_skips_used_ones() -> None:
    rules = [{"remote_port": frpguard.REMOTE_PORT_MIN}]
    assert frpguard.first_free_port(rules) == frpguard.REMOTE_PORT_MIN + 1
    assert frpguard.used_remote_ports(rules) == [frpguard.REMOTE_PORT_MIN]


def test_port_range_defaults_follow_environment(monkeypatch) -> None:
    monkeypatch.setattr(settings, "frp_remote_port_min", 20000, raising=False)
    monkeypatch.setattr(settings, "frp_remote_port_max", 20100, raising=False)
    assert frpguard.default_port_range() == (20000, 20100)
    # 自定义区间同样要过黑名单
    with pytest.raises(frpguard.PolicyError):
        frpguard.check_remote_port(40000, [])
    assert frpguard.check_remote_port(20000, []) == 20000
    assert frpguard.first_free_port([]) == 20000

    # 环境配置写反了：回落内置默认值，不让所有规则写入直接 500
    monkeypatch.setattr(settings, "frp_remote_port_min", 30000, raising=False)
    monkeypatch.setattr(settings, "frp_remote_port_max", 20000, raising=False)
    assert frpguard.default_port_range() == (
        frpguard.REMOTE_PORT_MIN,
        frpguard.REMOTE_PORT_MAX,
    )


def test_port_range_validation() -> None:
    assert frpguard.normalise_port_range(40000, 50000) == (40000, 50000)
    assert frpguard.normalise_port_range("1024", "65535") == (1024, 65535)
    for bad in ((50000, 40000), (0, 100), (1, 70000), ("x", 100)):
        with pytest.raises(frpguard.PolicyError):
            frpguard.normalise_port_range(*bad)
    # 整段都是关键端口：谁也建不出规则，保存时就要拒绝
    with pytest.raises(frpguard.PolicyError):
        frpguard.normalise_port_range(22, 22)


def test_check_remote_port_accepts_explicit_range() -> None:
    assert frpguard.check_remote_port(20000, [], port_range=(20000, 20100)) == 20000
    with pytest.raises(frpguard.PolicyError):
        frpguard.check_remote_port(40000, [], port_range=(20000, 20100))


# ------------------------------------------------------------------ 目标地址
def test_invalid_addresses_are_rejected() -> None:
    for value in ("", "   ", "localhost", "10.0.0.256", "1.2.3", "http://10.0.0.1"):
        with pytest.raises(frpguard.PolicyError):
            frpguard.parse_ip(value)


def test_ipv6_brackets_are_tolerated() -> None:
    assert frpguard.parse_ip("[fd00::5]") == frpguard.parse_ip("fd00::5")


def test_loopback_and_link_local_are_rejected_for_users(monkeypatch) -> None:
    async def _none(_username: str) -> set:
        return set()

    monkeypatch.setattr(frpguard, "own_guest_ips", _none)
    for value in ("127.0.0.1", "::1", "169.254.10.10", "fe80::1", "224.0.0.1", "::ffff:10.0.0.1"):
        with pytest.raises(frpguard.PolicyError):
            _check_target(value)


def test_unspecified_address_is_rejected_even_for_admin() -> None:
    with pytest.raises(frpguard.PolicyError):
        _check_target("0.0.0.0", is_admin=True)
    with pytest.raises(frpguard.PolicyError):
        _check_target("::", is_admin=True)


def test_admin_bypasses_whitelist(monkeypatch) -> None:
    async def _none(_username: str) -> set:
        return set()

    monkeypatch.setattr(frpguard, "own_guest_ips", _none)
    assert _check_target("127.0.0.1", is_admin=True) == "127.0.0.1"
    assert _check_target("10.9.9.9", is_admin=True) == "10.9.9.9"


def test_panel_own_address_is_rejected_even_when_allowlisted(monkeypatch) -> None:
    monkeypatch.setattr(frpguard, "local_addresses", lambda: {"192.0.2.10"})
    monkeypatch.setattr(settings, "frp_allow_local_cidrs", "192.0.2.0/24")

    async def _none(_username: str) -> set:
        return set()

    monkeypatch.setattr(frpguard, "own_guest_ips", _none)
    with pytest.raises(frpguard.PolicyError) as err:
        _check_target("192.0.2.10")
    assert err.value.status_code == 403


def test_allowlisted_cidr_is_accepted(monkeypatch) -> None:
    monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
    monkeypatch.setattr(frpguard, "panel_networks", lambda: [])
    monkeypatch.setattr(settings, "frp_allow_local_cidrs", "10.20.0.0/16")

    async def _none(_username: str) -> set:
        return set()

    monkeypatch.setattr(frpguard, "own_guest_ips", _none)
    assert _check_target("10.20.7.8") == "10.20.7.8"


def test_panel_subnet_blocks_allowlisted_target(monkeypatch) -> None:
    import ipaddress

    monkeypatch.setattr(frpguard, "local_addresses", lambda: {"10.0.0.2"})
    monkeypatch.setattr(
        frpguard, "panel_networks", lambda: [ipaddress.ip_network("10.0.0.0/24")]
    )
    monkeypatch.setattr(settings, "frp_allow_local_cidrs", "10.0.0.0/24")

    async def _none(_username: str) -> set:
        return set()

    monkeypatch.setattr(frpguard, "own_guest_ips", _none)
    with pytest.raises(frpguard.PolicyError):
        _check_target("10.0.0.9")

    # 关掉这个开关后允许（面板自身地址仍然由上面的 local_addresses 拦）
    monkeypatch.setattr(settings, "frp_block_panel_subnet", False, raising=False)
    assert _check_target("10.0.0.9") == "10.0.0.9"


def test_block_panel_subnet_follows_saved_setting(monkeypatch) -> None:
    """页面上的开关落在 settings 表后，以保存值为准（优先于环境配置）。"""

    async def _saved_off(key, default=None):
        assert key == frpguard.BLOCK_PANEL_SUBNET_KEY
        return "0"

    monkeypatch.setattr(settings, "frp_block_panel_subnet", True, raising=False)
    monkeypatch.setattr(frpguard.store, "get_setting", _saved_off)
    assert asyncio.run(frpguard.block_panel_subnet_enabled()) is False

    async def _saved_on(key, default=None):
        return "1"

    monkeypatch.setattr(frpguard.store, "get_setting", _saved_on)
    assert asyncio.run(frpguard.block_panel_subnet_enabled()) is True


def test_block_panel_subnet_falls_back_to_env(monkeypatch) -> None:
    """没保存过 / 读不到（比如库暂不可用）时回落环境配置，不能挂掉校验。"""

    async def _missing(key, default=None):
        return default  # None = 没写过这个键

    monkeypatch.setattr(settings, "frp_block_panel_subnet", True, raising=False)
    monkeypatch.setattr(frpguard.store, "get_setting", _missing)
    assert asyncio.run(frpguard.block_panel_subnet_enabled()) is True

    async def _broken(key, default=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(frpguard.store, "get_setting", _broken)
    monkeypatch.setattr(settings, "frp_block_panel_subnet", False, raising=False)
    assert asyncio.run(frpguard.block_panel_subnet_enabled()) is False


def test_own_guest_ip_is_accepted(monkeypatch) -> None:
    monkeypatch.setattr(frpguard, "local_addresses", lambda: {"10.0.0.2"})
    monkeypatch.setattr(frpguard, "panel_networks", lambda: [])

    async def _own(_username: str) -> set:
        return {"10.0.0.25"}

    monkeypatch.setattr(frpguard, "own_guest_ips", _own)
    assert _check_target("10.0.0.25") == "10.0.0.25"


def test_other_peoples_machine_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
    monkeypatch.setattr(frpguard, "panel_networks", lambda: [])

    async def _own(_username: str) -> set:
        return {"10.0.0.25"}

    monkeypatch.setattr(frpguard, "own_guest_ips", _own)
    with pytest.raises(frpguard.PolicyError) as err:
        _check_target("10.0.0.26")
    assert err.value.status_code == 403


def test_own_guest_targets_carry_display_fields(monkeypatch) -> None:
    """下拉要用的那条数据：IP + 名字 + VMID + 类型，且只含自己名下的机器。"""

    async def _owned(_username: str) -> set:
        return {"c1:pve:105", "c1:pve:106"}

    class _Pve:
        async def cluster_resources(self, kind: str):
            return [
                {"type": "qemu", "node": "pve", "vmid": 105, "name": "web-01", "status": "running"},
                {"type": "lxc", "node": "pve", "vmid": 106, "name": "cache", "status": "running"},
                {"type": "qemu", "node": "pve", "vmid": 107, "name": "not-mine", "status": "running"},
            ]

    async def _resolve(_client, guest):
        return {105: "10.0.0.25", 106: "10.0.0.26"}.get(int(guest["vmid"]), "")

    monkeypatch.setattr(ownership, "list_owned_guests", _owned)
    monkeypatch.setattr(pve, "all_connection_clients", lambda: [({"id": "c1"}, _Pve())])
    monkeypatch.setattr(guestip, "resolve", _resolve)

    out = asyncio.run(frpguard.own_guest_targets("alice"))
    assert [item["ip"] for item in out] == ["10.0.0.25", "10.0.0.26"]
    assert out[0] == {
        "ip": "10.0.0.25",
        "name": "web-01",
        "vmid": 105,
        "node": "pve",
        "type": "qemu",
    }
    assert out[1]["type"] == "lxc"
    # check_target 用的投影与下拉同源
    assert asyncio.run(frpguard.own_guest_ips("alice")) == {"10.0.0.25", "10.0.0.26"}


def test_failure_to_resolve_ownership_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(frpguard, "local_addresses", lambda: set())

    async def _boom(_username: str) -> set:
        raise RuntimeError("PVE 挂了")

    monkeypatch.setattr(frpguard, "own_guest_ips", _boom)
    with pytest.raises(frpguard.PolicyError):
        _check_target("10.0.0.25")


# ------------------------------------------------------------------ 请求体
def test_empty_body_is_not_filled_with_defaults() -> None:
    """``{}`` 不再被填成 127.0.0.1:80 -> 10000：缺字段直接校验失败。"""
    with pytest.raises(ValidationError):
        FrpRuleIn.model_validate({})
    with pytest.raises(ValidationError):
        FrpRuleUpdateIn.model_validate({})
    with pytest.raises(ValidationError):
        FrpRuleIn.model_validate({"name": "tunnel-1"})


def test_rule_payload_is_strictly_validated() -> None:
    ok = FrpRuleIn(
        name="tunnel-1",
        local_ip="10.0.0.25",
        local_port=8080,
        remote_port=40000,
    )
    assert ok.type == "tcp"

    for bad in (
        {"name": "bad name", "local_ip": "10.0.0.25", "local_port": 8080, "remote_port": 40000},
        {"name": "-x", "local_ip": "10.0.0.25", "local_port": 8080, "remote_port": 40000},
        {"name": "t", "local_ip": "not-an-ip", "local_port": 8080, "remote_port": 40000},
        {"name": "t", "local_ip": "0.0.0.0", "local_port": 8080, "remote_port": 40000},
        {"name": "t", "local_ip": "10.0.0.25", "local_port": 0, "remote_port": 40000},
        {"name": "t", "local_ip": "10.0.0.25", "local_port": 8080, "remote_port": 70000},
    ):
        with pytest.raises(ValidationError):
            FrpRuleIn.model_validate(bad)


# ------------------------------------------------------------- 接口层（end-to-end）
RULE = {
    "name": "tunnel-1",
    "type": "tcp",
    "local_ip": "10.0.0.5",
    "local_port": 8080,
    "remote_port": 40000,
}


class TestFrpRuleApi:
    """真实路由验证：参数校验、白名单、端口冲突、二次确认。

    目标白名单只对普通用户生效，所以「不许指向任意内网主机」那条必须用一个
    只带 ``frp.view`` / ``frp.manage`` 的账号来打。
    """

    def test_empty_body_is_rejected(self, api) -> None:
        headers = auth_headers(api)
        resp = api.post("/api/frp/rules", headers=headers, json={})
        assert resp.status_code == 422

    def test_update_requires_all_fields(self, api) -> None:
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]

        # 只传名字 → 422（不再「沿用旧值」）
        resp = api.put(f"/api/frp/rules/{rule_id}", headers=headers, json={"name": "renamed"})
        assert resp.status_code == 422

    def test_created_at_is_stamped_once_and_kept_on_update(self, api) -> None:
        """创建时间新建时写下，之后改名 / 改地址都不会把它抹掉。

        界面上它是只读列，取不到就是「—」；如果保存时被清成 0，用户会以为
        这条隧道是「刚刚建的」或者干脆没有记录。
        """
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 200, created.text
        stamped = created.json()["created_at"]
        assert stamped > 0
        rule_id = created.json()["id"]

        resp = api.put(
            f"/api/frp/rules/{rule_id}", headers=headers, json={**RULE, "name": "renamed"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created_at"] == stamped

        rules = api.get("/api/frp/rules", headers=headers).json()["rules"]
        assert next(r for r in rules if r["id"] == rule_id)["created_at"] == stamped

    def test_port_outside_tcp_range_is_rejected_at_the_edge(self, api) -> None:
        """超出 1–65535 由 Pydantic 直接 422。"""
        headers = auth_headers(api)
        resp = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "remote_port": 70000}
        )
        assert resp.status_code == 422

    def test_port_outside_policy_range_is_rejected(self, api) -> None:
        """8080 是合法端口但不在默认区间里：由策略层给出中文原因（400）。"""
        headers = auth_headers(api)
        resp = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "remote_port": 8080}
        )
        assert resp.status_code == 400
        assert "40000" in resp.json()["detail"]

    def test_port_conflict_is_rejected(self, api) -> None:
        headers = auth_headers(api)
        assert api.post("/api/frp/rules", headers=headers, json=RULE).status_code == 200
        dup = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "name": "tunnel-2"},
        )
        assert dup.status_code == 409

    def test_user_cannot_target_arbitrary_internal_host(self, api, monkeypatch) -> None:
        # 固定「面板自身网段」与「本机地址」，免得断言依赖跑测试的机器
        monkeypatch.setattr(frpguard, "panel_networks", lambda: [])
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        headers = user_with_permissions(
            api, ["frp.view", "frp.manage"], "frp-user"
        )
        resp = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "local_ip": "203.0.113.9"},
        )
        assert resp.status_code == 403
        assert "允许范围" in resp.json()["detail"]

    def test_user_cannot_target_loopback(self, api, monkeypatch) -> None:
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        headers = user_with_permissions(
            api, ["frp.view", "frp.manage"], "frp-user2"
        )
        resp = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "local_ip": "127.0.0.1"},
        )
        assert resp.status_code == 403

    def test_rule_writes_need_step_up(self, api, monkeypatch) -> None:
        monkeypatch.setattr(settings, "step_up_required", True, raising=False)
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 403
        assert created.headers.get("X-Step-Up") == "required"

    def test_policy_reports_limits_and_used_ports(self, api) -> None:
        headers = auth_headers(api)
        assert api.post("/api/frp/rules", headers=headers, json=RULE).status_code == 200

        body = api.get("/api/frp/policy", headers=headers).json()
        assert body["remote_port_min"] == frpguard.REMOTE_PORT_MIN
        assert body["remote_port_max"] == frpguard.REMOTE_PORT_MAX
        assert body["restricted"] is False  # admin
        assert RULE["remote_port"] in body["used_remote_ports"]
        assert body["default_remote_port"] == frpguard.REMOTE_PORT_MIN + 1

    def test_admin_can_change_port_range(self, api) -> None:
        """区间可调：改完立刻影响新规则，老区间不再放行。"""
        headers = auth_headers(api)
        resp = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 20000, "remote_port_max": 20100},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["remote_port_min"] == 20000

        body = api.get("/api/frp/policy", headers=headers).json()
        assert (body["remote_port_min"], body["remote_port_max"]) == (20000, 20100)
        assert body["default_remote_port"] == 20000

        inside = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "remote_port": 20000}
        )
        assert inside.status_code == 200, inside.text

        outside = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "name": "tunnel-2", "remote_port": 40000},
        )
        assert outside.status_code == 400
        assert "20000" in outside.json()["detail"]

    def test_narrowing_port_range_keeps_existing_rules(self, api) -> None:
        headers = auth_headers(api)
        assert api.post("/api/frp/rules", headers=headers, json=RULE).status_code == 200

        resp = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 20000, "remote_port_max": 20100},
        )
        assert resp.status_code == 200, resp.text
        # 已有规则仍然在列表里（不会因为区间收窄被删），但要提示管理员
        assert RULE["remote_port"] in resp.json()["out_of_range_ports"]
        rules = api.get("/api/frp/rules", headers=headers).json()["rules"]
        assert [r["remote_port"] for r in rules] == [RULE["remote_port"]]

    def test_invalid_port_range_is_rejected(self, api) -> None:
        headers = auth_headers(api)
        reversed_range = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 50000, "remote_port_max": 40000},
        )
        assert reversed_range.status_code == 400

        all_forbidden = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 22, "remote_port_max": 22},
        )
        assert all_forbidden.status_code == 400

        zero = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 0, "remote_port_max": 100},
        )
        assert zero.status_code == 422

    def test_only_admin_can_change_port_range(self, api) -> None:
        headers = user_with_permissions(api, ["frp.view", "frp.manage"], "frp-user3")
        resp = api.put(
            "/api/frp/policy/port-range",
            headers=headers,
            json={"remote_port_min": 20000, "remote_port_max": 20100},
        )
        assert resp.status_code == 403

    def test_owned_target_can_be_used_and_others_cannot(self, api, monkeypatch) -> None:
        """下拉里的那一个能建，别的地址一律 403 —— 两条路走同一份判定。"""
        target = {
            "ip": "10.0.0.25",
            "name": "web-01",
            "vmid": 105,
            "node": "pve",
            "type": "qemu",
        }

        async def _targets(_username: str):
            return [target]

        async def _ips(_username: str) -> set:
            return {target["ip"]}

        monkeypatch.setattr(frpguard, "own_guest_targets", _targets)
        monkeypatch.setattr(frpguard, "own_guest_ips", _ips)
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        monkeypatch.setattr(frpguard, "panel_networks", lambda: [])

        headers = user_with_permissions(
            api, ["frp.view", "frp.manage"], "frp-owner"
        )
        policy = api.get("/api/frp/policy", headers=headers).json()
        assert policy["targets"] == [target]
        assert policy["own_ips"] == ["10.0.0.25"]

        ok = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "local_ip": "10.0.0.25"},
        )
        assert ok.status_code == 200, ok.text

        denied = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "name": "tunnel-2", "local_ip": "10.0.0.26"},
        )
        assert denied.status_code == 403

    def test_policy_is_restricted_for_ordinary_users(self, api) -> None:
        headers = user_with_permissions(
            api, ["frp.view", "frp.manage"], "frp-user3"
        )
        body = api.get("/api/frp/policy", headers=headers).json()
        assert body["restricted"] is True
        assert body["targets"] == []  # 名下没有归属机器 → 下拉无选项
        assert body["granted"] == []
        assert body["own_ips"] == []
        assert body["used_remote_ports"] == []

    def test_batch_delete_is_all_or_nothing(self, api) -> None:
        headers = auth_headers(api)
        first = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert first.status_code == 200, first.text
        second = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "name": "tunnel-2", "remote_port": 40001},
        )
        assert second.status_code == 200, second.text
        ids = [first.json()["id"], second.json()["id"]]

        # 空列表直接 422
        empty = api.post(
            "/api/frp/rules/batch-delete", headers=headers, json={"ids": []}
        )
        assert empty.status_code == 422

        # 混入不存在的 id：整批拒绝，已存在的两条也不能被删
        missing = api.post(
            "/api/frp/rules/batch-delete",
            headers=headers,
            json={"ids": ids + ["does-not-exist"]},
        )
        assert missing.status_code == 404
        still = api.get("/api/frp/rules", headers=headers).json()["rules"]
        assert {r["id"] for r in still} >= set(ids)

        # 正常批量删除：一次删掉两条并返回计数
        deleted = api.post(
            "/api/frp/rules/batch-delete", headers=headers, json={"ids": ids}
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"deleted": ids, "count": 2}
        left = api.get("/api/frp/rules", headers=headers).json()["rules"]
        assert not any(r["id"] in ids for r in left)

        # 写入审计，便于追溯是谁批量删了哪些规则
        audit = api.get(
            "/api/audit?action=frp.rule.batch_delete", headers=headers
        ).json()["items"]
        assert audit and audit[0]["target"] == "frp/rules"


# ---------------------------------------------------------------- 用户授权
class TestFrpGrants:
    """管理员按人放行目标 IP：授权立即进对方的下拉，撤销后立刻失效。"""

    def _no_own_machines(self, monkeypatch) -> None:
        async def _none(_username: str):
            return []

        async def _no_ips(_username: str) -> set:
            return set()

        monkeypatch.setattr(frpguard, "own_guest_targets", _none)
        monkeypatch.setattr(frpguard, "own_guest_ips", _no_ips)
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        monkeypatch.setattr(frpguard, "panel_networks", lambda: [])

    def test_grant_then_revoke(self, api, monkeypatch) -> None:
        self._no_own_machines(monkeypatch)
        admin = auth_headers(api)
        user = user_with_permissions(api, ["frp.view", "frp.manage"], "alice")
        payload = {**RULE, "local_ip": "203.0.113.7"}

        # 授权前：策略里没有 granted，建规则 403
        assert api.get("/api/frp/policy", headers=user).json()["granted"] == []
        assert api.post("/api/frp/rules", headers=user, json=payload).status_code == 403

        added = api.post(
            "/api/frp/grants",
            headers=admin,
            json={"username": "alice", "value": "203.0.113.7"},
        )
        assert added.status_code == 200, added.text
        assert added.json()["entries"] == ["203.0.113.7"]

        listed = api.get("/api/frp/grants", headers=admin).json()
        assert {"username": "alice", "value": "203.0.113.7", "kind": "ip"} in listed["items"]
        assert "alice" in listed["users"]

        # 授权后：下拉拿得到，规则建得成
        assert api.get("/api/frp/policy", headers=user).json()["granted"] == [
            "203.0.113.7"
        ]
        ok = api.post("/api/frp/rules", headers=user, json=payload)
        assert ok.status_code == 200, ok.text

        # 撤销后：存量规则还在，但不能再拿这个地址建新规则
        removed = api.delete(
            "/api/frp/grants",
            headers=admin,
            params={"username": "alice", "value": "203.0.113.7"},
        )
        assert removed.status_code == 200
        assert removed.json()["entries"] == []
        again = api.post(
            "/api/frp/rules",
            headers=user,
            json={**payload, "name": "tunnel-2"},
        )
        assert again.status_code == 403

    def test_grant_accepts_a_network(self, api, monkeypatch) -> None:
        self._no_own_machines(monkeypatch)
        admin = auth_headers(api)
        user = user_with_permissions(api, ["frp.view", "frp.manage"], "bob")
        added = api.post(
            "/api/frp/grants",
            headers=admin,
            json={"username": "bob", "value": "203.0.113.0/24"},
        )
        assert added.status_code == 200, added.text
        assert added.json()["entries"] == ["203.0.113.0/24"]
        ok = api.post(
            "/api/frp/rules",
            headers=user,
            json={**RULE, "local_ip": "203.0.113.42"},
        )
        assert ok.status_code == 200, ok.text

    def test_dangerous_targets_cannot_be_granted(self, api) -> None:
        admin = auth_headers(api)
        for bad in ("127.0.0.1", "0.0.0.0", "169.254.1.1", "10.0.0.0/0", "not-an-ip"):
            resp = api.post(
                "/api/frp/grants",
                headers=admin,
                json={"username": "admin", "value": bad},
            )
            assert resp.status_code == 400, (bad, resp.text)

    def test_grants_are_admin_only(self, api) -> None:
        user = user_with_permissions(api, ["frp.view", "frp.manage"], "carol")
        assert api.get("/api/frp/grants", headers=user).status_code == 403
        assert (
            api.post(
                "/api/frp/grants",
                headers=user,
                json={"username": "carol", "value": "203.0.113.9"},
            ).status_code
            == 403
        )

    def test_grant_needs_an_existing_user(self, api) -> None:
        admin = auth_headers(api)
        resp = api.post(
            "/api/frp/grants",
            headers=admin,
            json={"username": "nobody-here", "value": "203.0.113.9"},
        )
        assert resp.status_code == 404


class TestFrpMultiServerApi:
    """多台 frps 服务端 + 规则选择服务端。"""

    @staticmethod
    def _server(name: str, addr: str, port: int = 7000) -> Dict[str, Any]:
        return {
            "name": name,
            "server_addr": addr,
            "server_port": port,
            "public_addr": f"public-{name}.example.com",
            "token": "t0ken",
        }

    def test_crud_and_rule_binding(self, api) -> None:
        headers = auth_headers(api)

        a = api.post("/api/frp/servers", headers=headers, json=self._server("A", "a.example.com"))
        assert a.status_code == 200, a.text
        b = api.post("/api/frp/servers", headers=headers, json=self._server("B", "b.example.com", 7001))
        assert b.status_code == 200, b.text
        a_id, b_id = a.json()["id"], b.json()["id"]
        assert a_id != b_id
        assert a.json()["token_set"] is True and "token" not in a.json()
        # 添加日期由服务端写入；列表也要带上，供界面展示
        assert a.json()["created_at"] > 0

        listed = api.get("/api/frp/servers", headers=headers).json()["servers"]
        assert [s["id"] for s in listed] == [a_id, b_id]
        assert all(s["running"] is False for s in listed)
        assert all(s["created_at"] > 0 for s in listed)

        # 同一公网端口在两台服务端上不冲突
        first = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "server_id": a_id, "remote_port": 40001},
        )
        assert first.status_code == 200, first.text
        assert first.json()["server_id"] == a_id
        assert first.json()["server_name"] == "A"
        assert first.json()["public_host"] == "public-A.example.com"

        second = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "server_id": b_id, "remote_port": 40001},
        )
        assert second.status_code == 200, second.text

        # 规则列表 / 合并视图都按服务端分组
        rules = api.get("/api/frp/rules", headers=headers).json()
        assert {r["server_id"] for r in rules["rules"]} == {a_id, b_id}
        groups = api.get("/api/frp/effective", headers=headers).json()["servers"]
        assert len(groups) == 2
        assert {g["id"]: len(g["config"]["proxies"]) for g in groups} == {
            a_id: 1,
            b_id: 1,
        }

        # 端口占用：单台口径按选中的那台算，全局口径按台累加。
        # 两台都占 40000 —— 并集只会得到 1 个端口，那就是运行概况读数偏小的 bug。
        policy = api.get("/api/frp/policy", headers=headers).json()
        assert policy["used_remote_ports"] == [40001]
        assert policy["port_usage"]["servers"] == 2
        assert policy["port_usage"]["used"] == 2
        span = policy["remote_port_max"] - policy["remote_port_min"] + 1
        assert policy["port_usage"]["capacity"] == span * 2
        scoped = api.get(
            f"/api/frp/policy?server_id={b_id}", headers=headers
        ).json()
        assert scoped["used_remote_ports"] == [40001]

        # 名下还有规则时不能删服务端
        denied = api.delete(f"/api/frp/servers/{a_id}", headers=headers)
        assert denied.status_code == 400

        # 编辑服务端：token 不回显，未传则保持原值
        edited = api.put(
            f"/api/frp/servers/{a_id}",
            headers=headers,
            json={"name": "A2", "server_addr": "a2.example.com", "server_port": 7050},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["token_set"] is True
        # 改配置不能把「添加日期」刷新成今天
        assert edited.json()["created_at"] == a.json()["created_at"]

        # 迁走 / 删掉规则后即可删除服务端
        api.delete(f"/api/frp/rules/{first.json()['id']}", headers=headers)
        deleted = api.delete(f"/api/frp/servers/{a_id}", headers=headers)
        assert deleted.status_code == 200, deleted.text
        assert len(api.get("/api/frp/servers", headers=headers).json()["servers"]) == 1

    def test_unknown_server_is_rejected(self, api) -> None:
        resp = api.post(
            "/api/frp/rules",
            headers=auth_headers(api),
            json={**RULE, "server_id": "not-there"},
        )
        assert resp.status_code == 404

    def test_server_rows_carry_per_server_port_usage(self, api) -> None:
        """列表每行带「这台」的端口占用与区间：不同 frps 的端口空间互不干扰。

        卡片上那一格是「已占 / 区间容量」，所以必须按台算；两台各占一个端口
        时，两行各自都只应是 1 个，而不是把这台的端口算到那台头上。
        """
        headers = auth_headers(api)
        a = api.post(
            "/api/frp/servers", headers=headers, json=self._server("A", "a.example.com")
        )
        b = api.post(
            "/api/frp/servers", headers=headers, json=self._server("B", "b.example.com", 7001)
        )
        a_id, b_id = a.json()["id"], b.json()["id"]
        for sid, port in ((a_id, 40001), (b_id, 40002)):
            created = api.post(
                "/api/frp/rules",
                headers=headers,
                json={**RULE, "name": f"t-{sid}", "server_id": sid, "remote_port": port},
            )
            assert created.status_code == 200, created.text

        rows = {
            row["id"]: row
            for row in api.get("/api/frp/servers", headers=headers).json()["servers"]
        }
        assert rows[a_id]["used_ports"] == [40001]
        assert rows[b_id]["used_ports"] == [40002]
        # 区间全平台一份，每行都带着，前端据此算容量
        for row in rows.values():
            assert (row["port_min"], row["port_max"]) == (
                frpguard.REMOTE_PORT_MIN,
                frpguard.REMOTE_PORT_MAX,
            )
            # 没在跑时运行时长为空，界面显示「—」而不是 0
            assert row["uptime_seconds"] is None
            # 日志摘要只给管理员（此用例用管理员令牌，字段应当在）
            assert "restarts_today" in row

    def test_server_rows_hide_log_summary_from_users(self, api) -> None:
        """普通用户拿不到日志摘要：那里有连不上 frps 的真实原因，与 /logs 同门。"""
        admin = auth_headers(api)
        alice = user_with_permissions(
            api, ["frp.view", "frp.manage"], "row-alice"
        )
        created = api.post(
            "/api/frp/servers",
            headers=admin,
            json={**self._server("open", "o.example.com"), "open_to_all": True},
        )
        assert created.status_code == 200, created.text
        rows = api.get("/api/frp/servers", headers=alice).json()["servers"]
        assert rows, "普通用户应能看到对其开放的节点"
        unset = {"restarts_today", "last_error"} & set(rows[0])
        assert not unset, f"日志摘要不应下发给普通用户：{unset}"
        # 端口占用是公开读数，普通用户仍然看得到
        assert "used_ports" in rows[0]

    def test_server_access_can_be_limited_to_users(self, api) -> None:
        """节点开放名单：普通用户只看得到被授权的节点，规则也会随之暂停。"""
        admin = auth_headers(api)
        alice = user_with_permissions(api, ["frp.view", "frp.manage"], "acl-alice")
        bob = user_with_permissions(api, ["frp.view", "frp.manage"], "acl-bob")

        created = api.post(
            "/api/frp/servers",
            headers=admin,
            json={
                **self._server("restricted", "r.example.com"),
                "open_to_all": False,
                "allowed_users": ["acl-alice"],
            },
        )
        assert created.status_code == 200, created.text
        sid = created.json()["id"]

        # 管理员看得到全部节点与名单；未授权的用户看不到这台
        admin_rows = api.get("/api/frp/servers", headers=admin).json()
        row = next(s for s in admin_rows["servers"] if s["id"] == sid)
        assert row["open_to_all"] is False
        assert row["allowed_users"] == ["acl-alice"]
        assert "acl-alice" in admin_rows["users"]
        assert sid in {
            s["id"] for s in api.get("/api/frp/servers", headers=alice).json()["servers"]
        }
        assert sid not in {
            s["id"] for s in api.get("/api/frp/servers", headers=bob).json()["servers"]
        }

        # 未授权用户在写入阶段就被挡住（不是建完再默默失效）
        denied = api.post(
            "/api/frp/rules", headers=bob, json={**RULE, "server_id": sid}
        )
        assert denied.status_code == 403
        assert "未对用户 acl-bob 开放" in denied.json()["detail"]

        # 授权用户（由管理员代建）的规则正常创建
        allowed = api.post(
            "/api/frp/rules",
            headers=admin,
            json={**RULE, "username": "acl-alice", "server_id": sid, "remote_port": 40001},
        )
        assert allowed.status_code == 200, allowed.text
        rule_id = allowed.json()["id"]

        # 收回授权：规则保留但标记为 access 失效，且不再进入合并配置
        tightened = api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"open_to_all": False, "allowed_users": []},
        )
        assert tightened.status_code == 200, tightened.text
        rules = api.get("/api/frp/rules", headers=admin).json()["rules"]
        target = next(r for r in rules if r["id"] == rule_id)
        assert target["stale"] is True
        assert target["stale_kind"] == "access"
        groups = api.get("/api/frp/effective", headers=admin).json()["servers"]
        group = next(g for g in groups if g["id"] == sid)
        assert group["config"]["proxies"] == []

        # 重新开放后自动恢复，不需要重建规则
        reopened = api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"open_to_all": True},
        )
        assert reopened.status_code == 200, reopened.text
        target = next(
            r
            for r in api.get("/api/frp/rules", headers=admin).json()["rules"]
            if r["id"] == rule_id
        )
        assert target["stale"] is False
        groups = api.get("/api/frp/effective", headers=admin).json()["servers"]
        group = next(g for g in groups if g["id"] == sid)
        assert [p["name"] for p in group["config"]["proxies"]] == ["acl-alice_tunnel-1"]

    def test_server_access_can_be_limited_to_tenants(self, api) -> None:
        """节点按租户开放：同租户成员可用，跨租户成员看不到节点也建不了规则。"""
        admin = auth_headers(api)
        for tenant_id, name in (("acl-t1", "ACL 租户一"), ("acl-t2", "ACL 租户二")):
            resp = api.post(
                "/api/tenants",
                headers=admin,
                json={"id": tenant_id, "name": name},
            )
            assert resp.status_code in (200, 201), resp.text

        def tenant_user(tenant_id: str, username: str) -> dict:
            role = f"{username}-role"
            created_role = api.post(
                "/api/roles",
                headers=admin,
                json={
                    "id": role,
                    "name": role,
                    "permissions": ["frp.view", "frp.manage"],
                },
            )
            assert created_role.status_code in (200, 201), created_role.text
            created = api.post(
                "/api/users",
                headers=admin,
                json={
                    "username": username,
                    "password": "Unit-Test-Pa55word",
                    "role": role,
                    "tenant_id": tenant_id,
                },
            )
            assert created.status_code in (200, 201), created.text
            login = api.post(
                "/api/auth/login",
                json={"username": username, "password": "Unit-Test-Pa55word"},
            )
            assert login.status_code == 200, login.text
            return {"Authorization": f"Bearer {login.json()['access_token']}"}

        alice = tenant_user("acl-t1", "acl-t-alice")
        bob = tenant_user("acl-t2", "acl-t-bob")

        created = api.post(
            "/api/frp/servers",
            headers=admin,
            json={
                **self._server("tenant", "t.example.com"),
                "open_to_all": False,
                "allowed_tenants": ["acl-t1"],
            },
        )
        assert created.status_code == 200, created.text
        sid = created.json()["id"]

        # 管理员回填租户名单，并能从列表里拿到租户候选（含名称）
        admin_rows = api.get("/api/frp/servers", headers=admin).json()
        row = next(s for s in admin_rows["servers"] if s["id"] == sid)
        assert row["allowed_tenants"] == ["acl-t1"]
        tenant_names = {t["id"]: t["name"] for t in admin_rows["tenants"]}
        assert tenant_names["acl-t1"] == "ACL 租户一"
        # 普通用户拿不到租户候选清单
        assert api.get("/api/frp/servers", headers=alice).json()["tenants"] == []

        # 同租户成员看得到节点，跨租户成员看不到
        assert sid in {
            s["id"] for s in api.get("/api/frp/servers", headers=alice).json()["servers"]
        }
        assert sid not in {
            s["id"] for s in api.get("/api/frp/servers", headers=bob).json()["servers"]
        }

        denied = api.post(
            "/api/frp/rules", headers=bob, json={**RULE, "server_id": sid}
        )
        assert denied.status_code == 403

        allowed = api.post(
            "/api/frp/rules",
            headers=admin,
            json={**RULE, "username": "acl-t-alice", "server_id": sid, "remote_port": 40001},
        )
        assert allowed.status_code == 200, allowed.text
        rule_id = allowed.json()["id"]

        # 收回租户授权：规则保留但暂停，合并配置里没有它
        tightened = api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"open_to_all": False, "allowed_tenants": []},
        )
        assert tightened.status_code == 200, tightened.text
        target = next(
            r
            for r in api.get("/api/frp/rules", headers=admin).json()["rules"]
            if r["id"] == rule_id
        )
        assert target["stale"] is True
        assert target["stale_kind"] == "access"
        group = next(
            g
            for g in api.get("/api/frp/effective", headers=admin).json()["servers"]
            if g["id"] == sid
        )
        assert group["config"]["proxies"] == []

        # 重新开放租户后自动恢复
        reopened = api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"open_to_all": False, "allowed_tenants": ["acl-t1"]},
        )
        assert reopened.status_code == 200, reopened.text
        group = next(
            g
            for g in api.get("/api/frp/effective", headers=admin).json()["servers"]
            if g["id"] == sid
        )
        assert [p["name"] for p in group["config"]["proxies"]] == [
            "acl-t-alice_tunnel-1"
        ]

        # 用户名单与租户名单是并集：改成只列 bob 本人后，bob 也能用（alice 被挡）
        switched = api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"open_to_all": False, "allowed_tenants": [], "allowed_users": ["acl-t-bob"]},
        )
        assert switched.status_code == 200, switched.text
        assert sid in {
            s["id"] for s in api.get("/api/frp/servers", headers=bob).json()["servers"]
        }
        assert sid in {
            s["id"] for s in api.get("/api/frp/rules", headers=bob).json()["servers"]
        }
        assert sid not in {
            s["id"] for s in api.get("/api/frp/servers", headers=alice).json()["servers"]
        }
        group = next(
            g
            for g in api.get("/api/frp/effective", headers=admin).json()["servers"]
            if g["id"] == sid
        )
        assert group["config"]["proxies"] == []


class TestFrpRulePause:
    """暂停 / 恢复：只改 ``enabled``，与 ``stale``（系统判定）正交。

    暂停的规则留在列表里、继续占用公网端口，但不进 frpc 配置；恢复后重新渲染，
    且只重启它所属的那台服务端。
    """

    @staticmethod
    def _set_enabled(api, headers, rule_id: str, enabled: bool):
        return api.put(
            f"/api/frp/rules/{rule_id}/enabled",
            headers=headers,
            json={"enabled": enabled},
        )

    def test_pause_hides_rule_from_effective_and_resume_restores(self, api) -> None:
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        assert created.json()["enabled"] is True

        paused = self._set_enabled(api, headers, rule_id, False)
        assert paused.status_code == 200, paused.text
        body = paused.json()
        assert body["enabled"] is False
        assert body["paused_at"] > 0
        assert body["paused_by"] == "admin"

        # 规则仍在列表里，只是标记为暂停（不是删除）
        listed = api.get("/api/frp/rules", headers=headers).json()["rules"]
        target = next(r for r in listed if r["id"] == rule_id)
        assert target["enabled"] is False
        assert target["stale"] is False

        # 不进入 frpc 渲染配置
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert effective["config"]["proxies"] == []

        resumed = self._set_enabled(api, headers, rule_id, True)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["enabled"] is True
        assert resumed.json()["paused_at"] == 0
        assert resumed.json()["paused_by"] == ""
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert len(effective["config"]["proxies"]) == 1
        assert effective["config"]["proxies"][0]["remote_port"] == RULE["remote_port"]

    def test_paused_rule_keeps_its_public_port(self, api) -> None:
        """暂停只是不渲染，端口仍被占着：恢复时不会撞上后来者。"""
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        assert self._set_enabled(api, headers, rule_id, False).status_code == 200

        dup = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "name": "tunnel-2"}
        )
        assert dup.status_code == 409

        policy = api.get("/api/frp/policy", headers=headers).json()
        assert RULE["remote_port"] in policy["used_remote_ports"]

    def test_editing_a_paused_rule_keeps_it_paused(self, api) -> None:
        """行内保存不该把暂停状态顺手恢复（normalise_rule 必须保留 enabled）。"""
        headers = auth_headers(api)
        created = api.post("/api/frp/rules", headers=headers, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        paused = self._set_enabled(api, headers, rule_id, False)
        paused_at = paused.json()["paused_at"]

        edited = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={**RULE, "name": "renamed"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["enabled"] is False
        assert edited.json()["paused_at"] == paused_at
        assert edited.json()["paused_by"] == "admin"
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert effective["config"]["proxies"] == []

    def test_pause_restarts_only_the_rules_own_server(self, api, monkeypatch) -> None:
        headers = auth_headers(api)
        a = api.post(
            "/api/frp/servers",
            headers=headers,
            json={
                "name": "A",
                "server_addr": "a.example.com",
                "server_port": 7000,
                "token": "t0ken",
            },
        )
        b = api.post(
            "/api/frp/servers",
            headers=headers,
            json={
                "name": "B",
                "server_addr": "b.example.com",
                "server_port": 7001,
                "token": "t0ken",
            },
        )
        a_id, b_id = a.json()["id"], b.json()["id"]
        rule_a = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "server_id": a_id}
        )
        rule_b = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "name": "tunnel-b", "server_id": b_id},
        )
        assert rule_a.status_code == 200 and rule_b.status_code == 200

        started: list = []
        monkeypatch.setattr(frp, "is_running", lambda *_a, **_k: True)
        monkeypatch.setattr(
            frp, "start", lambda cfg, sid="default", **_kw: started.append(sid)
        )

        # 页头代理数按渲染结果算：暂停前 2 条，暂停 A 后只剩 B
        assert api.get("/api/frp/status", headers=headers).json()["proxy_count"] == 2

        assert (
            self._set_enabled(api, headers, rule_a.json()["id"], False).status_code
            == 200
        )
        # 只重启 A：其它节点上的隧道不该因为这条规则被抖一下
        assert started == [a_id]
        assert api.get("/api/frp/status", headers=headers).json()["proxy_count"] == 1

        # 幂等：再暂停一次不产生新的重启
        assert (
            self._set_enabled(api, headers, rule_a.json()["id"], False).status_code
            == 200
        )
        assert started == [a_id]

        # 恢复也只重启 A
        assert (
            self._set_enabled(api, headers, rule_a.json()["id"], True).status_code
            == 200
        )
        assert started == [a_id, a_id]

    def test_only_owner_or_admin_can_pause(self, api) -> None:
        admin = auth_headers(api)
        created = api.post("/api/frp/rules", headers=admin, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]

        other = user_with_permissions(
            api, ["frp.view", "frp.manage"], "pause-other"
        )
        denied = self._set_enabled(api, other, rule_id, False)
        assert denied.status_code == 403

        missing = self._set_enabled(api, admin, "not-there", False)
        assert missing.status_code == 404

        bad = api.put(
            f"/api/frp/rules/{rule_id}/enabled", headers=admin, json={}
        )
        assert bad.status_code == 422

    def test_pausing_the_last_rule_reloads_frpc_with_an_empty_config(
        self, api, monkeypatch
    ) -> None:
        """最后一条规则被暂停后仍要重写配置并重启。

        否则 ``start`` 的「请至少添加一条规则」校验会直接失败，旧 frpc 带着旧
        配置继续跑 —— 用户看到的就是「点了暂停但隧道还通」。
        """
        headers = auth_headers(api)
        created_server = api.post(
            "/api/frp/servers",
            headers=headers,
            json={
                "name": "only",
                "server_addr": "only.example.com",
                "server_port": 7000,
                "token": "t0ken",
            },
        )
        assert created_server.status_code == 200, created_server.text
        sid = created_server.json()["id"]
        created = api.post(
            "/api/frp/rules", headers=headers, json={**RULE, "server_id": sid}
        )
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]

        reloads: list = []
        monkeypatch.setattr(frp, "is_running", lambda *_a, **_k: True)
        monkeypatch.setattr(
            frp,
            "start",
            lambda cfg, sid="default", *, allow_empty=False: reloads.append(
                (sid, allow_empty, [p["remote_port"] for p in cfg.get("proxies", [])])
            ),
        )

        paused = self._set_enabled(api, headers, rule_id, False)
        assert paused.status_code == 200, paused.text
        assert paused.json()["restart_error"] == ""
        # 空配置也要重载：allow_empty=True，proxies 为空
        assert reloads == [(sid, True, [])]

    def test_pause_and_resume_are_audited(self, api) -> None:
        admin = auth_headers(api)
        created = api.post("/api/frp/rules", headers=admin, json=RULE)
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]

        assert self._set_enabled(api, admin, rule_id, False).status_code == 200
        paused = api.get(
            "/api/audit?action=frp.rule.pause", headers=admin
        ).json()["items"]
        assert any(row["target"] == f"frp/rule/{rule_id}" for row in paused)

        assert self._set_enabled(api, admin, rule_id, True).status_code == 200
        resumed = api.get(
            "/api/audit?action=frp.rule.resume", headers=admin
        ).json()["items"]
        assert any(row["target"] == f"frp/rule/{rule_id}" for row in resumed)



class TestFrpRuleModes:
    """接管（takeover）与仅登记（record）两种登记方式。

    仅登记规则只用来把 frps 上已有的代理标记成「面板已登记」，不进入 frpc
    配置、不占用公网端口、也不触发进程重载；接管规则保持原有全部校验。
    """

    def test_record_rule_skips_rendering_and_port_usage(self, api) -> None:
        headers = auth_headers(api)
        created = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "record",
                "name": "legacy-web",
                "type": "http",
                "local_ip": "",
                "local_port": None,
                "remote_port": 40000,
                "source_proxy": "legacy-web",
            },
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["mode"] == "record"
        assert body["type"] == "http"
        assert body["source_proxy"] == "legacy-web"
        assert body["proxy_name"] == "legacy-web"
        assert body["enabled"] is True

        # 仅登记不进合并配置，但规则列表里仍在，且不算失效
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert effective["config"]["proxies"] == []
        listed = api.get("/api/frp/rules", headers=headers).json()["rules"]
        target = next(r for r in listed if r["id"] == body["id"])
        assert target["mode"] == "record"
        assert target["stale"] is False

        # 不占公网端口：同端口还能建一条接管规则，默认空闲端口也跳过它
        takeover = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "remote_port": 40000},
        )
        assert takeover.status_code == 200, takeover.text
        policy = api.get("/api/frp/policy", headers=headers).json()
        assert 40000 in policy["used_remote_ports"]

    def test_record_rule_does_not_restart_frpc(self, api, monkeypatch) -> None:
        headers = auth_headers(api)
        restarted: list = []
        monkeypatch.setattr(frp, "is_running", lambda *_a, **_k: True)
        monkeypatch.setattr(
            frp,
            "start",
            lambda cfg, sid="default", **_kw: restarted.append(sid),
        )
        created = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "record",
                "name": "record-only",
                "type": "https",
                "source_proxy": "alice_record-only",
            },
        )
        assert created.status_code == 200, created.text
        assert restarted == []

        rule_id = created.json()["id"]
        # 暂停 / 恢复 / 删除仅登记规则都不应重载
        for enabled in (False, True):
            changed = api.put(
                f"/api/frp/rules/{rule_id}/enabled",
                headers=headers,
                json={"enabled": enabled},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["restart_error"] == ""
        deleted = api.delete(f"/api/frp/rules/{rule_id}", headers=headers)
        assert deleted.status_code == 200
        assert restarted == []

    def test_record_rule_can_be_switched_to_takeover(self, api) -> None:
        headers = auth_headers(api)
        created = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "record",
                "name": "legacy",
                "type": "http",
                "source_proxy": "legacy",
            },
        )
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]

        # 只改名字：mode 沿用 record，其余字段保持原值
        renamed = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={"name": "legacy-renamed"},
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["mode"] == "record"
        assert renamed.json()["type"] == "http"
        assert renamed.json()["source_proxy"] == "legacy"

        # 显式留空可清空仅登记的可选字段（不能因为空串就悄悄沿用旧值）
        cleared = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "record",
                "name": "legacy-renamed",
                "type": "http",
                "source_proxy": "",
                "local_ip": "",
                "local_port": None,
                "remote_port": None,
            },
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["source_proxy"] == ""
        assert cleared.json()["local_ip"] == ""
        assert cleared.json()["local_port"] == 0
        assert cleared.json()["remote_port"] == 0

        # 切到接管但没补目标 / 端口 → 422
        missing = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={"mode": "takeover", "name": "legacy-renamed"},
        )
        assert missing.status_code == 422

        takeover = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "legacy-renamed",
                "type": "tcp",
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": 40010,
            },
        )
        assert takeover.status_code == 200, takeover.text
        body = takeover.json()
        assert body["mode"] == "takeover"
        assert body["type"] == "tcp"
        assert body["source_proxy"] == ""
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert [p["remote_port"] for p in effective["config"]["proxies"]] == [40010]

    def test_takeover_rule_validates_type_and_domains(self, api) -> None:
        headers = auth_headers(api)
        unsupported = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "type": "udp"},
        )
        assert unsupported.status_code == 422
        # HTTP / HTTPS 接管必须填写子域名或自定义域名
        missing_domain = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**RULE, "type": "http"},
        )
        assert missing_domain.status_code == 422

    def test_duplicate_record_proxy_is_rejected(self, api) -> None:
        headers = auth_headers(api)
        payload = {
            "mode": "record",
            "name": "legacy",
            "type": "tcp",
            "source_proxy": "legacy-proxy",
        }
        assert api.post("/api/frp/rules", headers=headers, json=payload).status_code == 200
        dup = api.post(
            "/api/frp/rules",
            headers=headers,
            json={**payload, "name": "legacy-2"},
        )
        assert dup.status_code == 400
        assert "legacy-proxy" in dup.json()["detail"]


class TestFrpHttpRules:
    """HTTP / HTTPS 接管：域名二选一、管理员自定义域名、按 (类型, 域名) 唯一。"""

    @staticmethod
    def _server(api, headers, **extra):
        payload = {
            "name": "web",
            "server_addr": "frp.example.com",
            "server_port": 7000,
            "public_addr": "frp.example.com",
            "subdomain_host": "frp.example.com",
            "vhost_http_port": 8080,
            "vhost_https_port": 8443,
            **extra,
        }
        resp = api.post("/api/frp/servers", headers=headers, json=payload)
        assert resp.status_code == 200, resp.text
        return resp.json()["id"]

    @staticmethod
    def _http_rule(server_id: str, **extra):
        return {
            "name": "web-rule",
            "mode": "takeover",
            "type": "http",
            "server_id": server_id,
            "local_ip": "10.0.0.5",
            "local_port": 8080,
            "subdomain": "app",
            **extra,
        }

    def test_server_accepts_and_validates_vhost_fields(self, api) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        row = next(
            s
            for s in api.get("/api/frp/servers", headers=headers).json()["servers"]
            if s["id"] == sid
        )
        assert row["subdomain_host"] == "frp.example.com"
        assert row["vhost_http_port"] == 8080
        assert row["vhost_https_port"] == 8443

        bad_host = api.post(
            "/api/frp/servers",
            headers=headers,
            json={
                "name": "bad",
                "server_addr": "bad.example.com",
                "server_port": 7000,
                "subdomain_host": "https://frp.example.com/path",
            },
        )
        assert bad_host.status_code == 400
        bad_port = api.post(
            "/api/frp/servers",
            headers=headers,
            json={
                "name": "bad2",
                "server_addr": "bad2.example.com",
                "server_port": 7000,
                "vhost_http_port": 70000,
            },
        )
        assert bad_port.status_code == 400

    def test_http_rule_renders_domain_and_public_url(self, api) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        created = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid),
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["type"] == "http"
        assert body["subdomain"] == "app"
        assert body["domains"] == ["app.frp.example.com"]
        assert body["remote_port"] == 0
        assert body["public_url"] == "http://app.frp.example.com:8080"

        effective = api.get("/api/frp/effective", headers=headers).json()
        proxy = effective["config"]["proxies"][0]
        assert proxy["type"] == "http"
        assert proxy["subdomain"] == "app"
        assert proxy["remote_port"] == 0
        toml = frp.render_toml(effective["config"])
        assert 'subdomain = "app"' in toml
        assert 'type = "http"' in toml
        assert "remotePort" not in toml

    def test_domain_uniqueness_is_per_type_and_includes_paused(self, api) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        http = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="http-1"),
        )
        assert http.status_code == 200, http.text
        # HTTPS 可以与 HTTP 共用同一域名
        https = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="https-1", type="https"),
        )
        assert https.status_code == 200, https.text
        assert https.json()["public_url"] == "https://app.frp.example.com:8443"
        # 同类型同域名冲突
        dup = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="http-2"),
        )
        assert dup.status_code == 409
        assert "app.frp.example.com" in dup.json()["detail"]
        # 暂停的接管规则仍然占着域名
        paused = api.put(
            f"/api/frp/rules/{http.json()['id']}/enabled",
            headers=headers,
            json={"enabled": False},
        )
        assert paused.status_code == 200, paused.text
        still_dup = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="http-3"),
        )
        assert still_dup.status_code == 409

    def test_admin_custom_domains_and_subdomain_conflict(self, api) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        custom = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(
                sid,
                name="custom",
                subdomain=None,
                custom_domains=["App.Example.COM.", "app.example.com"],
            ),
        )
        assert custom.status_code == 200, custom.text
        assert custom.json()["custom_domains"] == ["app.example.com"]
        assert custom.json()["subdomain"] == ""
        assert custom.json()["domains"] == ["app.example.com"]
        assert custom.json()["public_url"] == "http://app.example.com:8080"
        # 把 subdomain_host 设为 example.com 时，子域名 app 展开后与自定义域名冲突
        api.put(
            f"/api/frp/servers/{sid}",
            headers=headers,
            json={"subdomain_host": "example.com"},
        )
        conflict = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="sub", subdomain="app"),
        )
        assert conflict.status_code == 409
        assert "app.example.com" in conflict.json()["detail"]
        # 换一种类型就不冲突
        https = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(sid, name="sub-https", type="https", subdomain="app"),
        )
        assert https.status_code == 200, https.text
        toml_proxy = {
            "name": "x",
            "type": "http",
            "local_ip": "10.0.0.5",
            "local_port": 80,
            "remote_port": 0,
            "custom_domains": ["app.example.com"],
            "subdomain": "",
        }
        rendered = frp.render_toml(
            {"server_addr": "a", "server_port": 7000, "token": "", "proxies": [toml_proxy]}
        )
        assert 'customDomains = ["app.example.com"]' in rendered

    def test_domain_syntax_is_validated(self, api) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        for extra in (
            {"subdomain": "https://app"},
            {"subdomain": "a.b"},
            {"subdomain": "-bad"},
            {"subdomain": None, "custom_domains": ["* .example.com"]},
            {"subdomain": None, "custom_domains": ["http://app.example.com"]},
            {"subdomain": None, "custom_domains": ["10.0.0.1"]},
            {"subdomain": "app", "custom_domains": ["app.example.com"]},
            {"type": "tcp", "remote_port": 40000, "subdomain": "app"},
        ):
            payload = {**self._http_rule(sid, name="bad"), **extra}
            resp = api.post("/api/frp/rules", headers=headers, json=payload)
            assert resp.status_code == 422, (extra, resp.text)

    def test_user_subdomain_only_and_requires_host(self, api, monkeypatch) -> None:
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        monkeypatch.setattr(frpguard, "panel_networks", lambda: set())

        async def _own(_username: str) -> set:
            return {"10.0.0.5"}

        monkeypatch.setattr(frpguard, "own_guest_ips", _own)
        admin = auth_headers(api)
        sid = self._server(api, admin)
        alice = user_with_permissions(
            api, ["frp.view", "frp.manage"], "http-alice"
        )
        # 普通用户可以用子域名
        allowed = api.post(
            "/api/frp/rules",
            headers=alice,
            json=self._http_rule(sid, name="alice-sub", subdomain="alice"),
        )
        assert allowed.status_code == 200, allowed.text
        # 普通用户不能用自定义域名
        denied = api.post(
            "/api/frp/rules",
            headers=alice,
            json=self._http_rule(
                sid,
                name="alice-custom",
                subdomain=None,
                custom_domains=["alice.example.com"],
            ),
        )
        assert denied.status_code == 403
        assert "自定义域名" in denied.json()["detail"]

        # 服务端未配置 subdomain_host 时，普通用户建不了子域名规则
        api.put(
            f"/api/frp/servers/{sid}",
            headers=admin,
            json={"subdomain_host": ""},
        )
        no_host = api.post(
            "/api/frp/rules",
            headers=alice,
            json=self._http_rule(sid, name="alice-no-host", subdomain="alice"),
        )
        assert no_host.status_code == 400

    def test_user_cannot_change_admin_custom_domains_but_can_keep_them(
        self, api, monkeypatch
    ) -> None:
        monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
        monkeypatch.setattr(frpguard, "panel_networks", lambda: set())

        async def _own(_username: str) -> set:
            return {"10.0.0.5"}

        monkeypatch.setattr(frpguard, "own_guest_ips", _own)
        admin = auth_headers(api)
        sid = self._server(api, admin)
        alice = user_with_permissions(
            api, ["frp.view", "frp.manage"], "http-bob"
        )
        created = api.post(
            "/api/frp/rules",
            headers=admin,
            json=self._http_rule(
                sid,
                name="bob-custom",
                username="http-bob",
                subdomain=None,
                custom_domains=["bob.example.com"],
            ),
        )
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        base = {
            "mode": "takeover",
            "name": "bob-custom",
            "type": "http",
            "server_id": sid,
            "local_ip": "10.0.0.5",
            "local_port": 8080,
        }
        # 管理员设的域名不变：普通用户可保存其它字段
        kept = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=alice,
            json={**base, "subdomain": None, "custom_domains": ["bob.example.com"]},
        )
        assert kept.status_code == 200, kept.text
        # 改动自定义域名：拒绝
        changed = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=alice,
            json={**base, "subdomain": None, "custom_domains": ["evil.example.com"]},
        )
        assert changed.status_code == 403
        assert "自定义域名" in changed.json()["detail"]

    def test_record_rule_does_not_occupy_domain_and_can_switch_to_http(
        self, api
    ) -> None:
        headers = auth_headers(api)
        sid = self._server(api, headers)
        record = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "record",
                "name": "observed",
                "type": "http",
                "server_id": sid,
                "custom_domains": ["observed.example.com"],
                "subdomain": "observed",
            },
        )
        assert record.status_code == 200, record.text
        assert record.json()["custom_domains"] == ["observed.example.com"]
        assert record.json()["subdomain"] == "observed"
        assert record.json()["domains"] == ["observed.example.com"]
        # 仅登记不占域名
        takeover = api.post(
            "/api/frp/rules",
            headers=headers,
            json=self._http_rule(
                sid,
                name="real",
                subdomain=None,
                custom_domains=["observed.example.com"],
            ),
        )
        assert takeover.status_code == 200, takeover.text
        # 仅登记切到接管（HTTP）必须补齐域名并重新校验
        rule_id = record.json()["id"]
        base = {
            "mode": "takeover",
            "name": "observed",
            "type": "http",
            "server_id": sid,
            "local_ip": "10.0.0.5",
            "local_port": 8080,
        }
        missing = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json=base,
        )
        assert missing.status_code == 422
        switched = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={**base, "subdomain": "observed"},
        )
        assert switched.status_code == 200, switched.text
        assert switched.json()["mode"] == "takeover"
        assert switched.json()["domains"] == ["observed.frp.example.com"]

    def test_takeover_rule_can_change_type_between_tcp_and_http_https(
        self, api
    ) -> None:
        """编辑弹窗里把 TCP 改成 HTTP / HTTPS（反向也成立），并重新渲染配置。"""
        headers = auth_headers(api)
        sid = self._server(api, headers)
        tcp = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "mixed",
                "type": "tcp",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": 40000,
            },
        )
        assert tcp.status_code == 200, tcp.text
        rule_id = tcp.json()["id"]

        # TCP → HTTP：填子域名即可，公网端口清空
        to_http = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "mixed",
                "type": "http",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": None,
                "subdomain": "mixed",
            },
        )
        assert to_http.status_code == 200, to_http.text
        assert to_http.json()["type"] == "http"
        assert to_http.json()["remote_port"] == 0
        assert to_http.json()["domains"] == ["mixed.frp.example.com"]
        assert to_http.json()["public_url"] == "http://mixed.frp.example.com:8080"
        effective = api.get("/api/frp/effective", headers=headers).json()
        proxy = effective["config"]["proxies"][0]
        assert proxy["type"] == "http"
        assert proxy["subdomain"] == "mixed"
        toml = frp.render_toml(effective["config"])
        assert 'type = "http"' in toml
        assert 'subdomain = "mixed"' in toml
        assert "remotePort" not in toml

        # HTTP → HTTPS：同一域名可以同时用于两种类型，这里直接原地改类型
        to_https = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "mixed",
                "type": "https",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": None,
                "subdomain": "mixed",
            },
        )
        assert to_https.status_code == 200, to_https.text
        assert to_https.json()["type"] == "https"
        assert to_https.json()["public_url"] == "https://mixed.frp.example.com:8443"
        effective = api.get("/api/frp/effective", headers=headers).json()
        assert effective["config"]["proxies"][0]["type"] == "https"

        # HTTPS → TCP：必须重新填公网端口，且配置里回到 remotePort
        missing_port = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "mixed",
                "type": "tcp",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": None,
                "subdomain": None,
                "custom_domains": [],
            },
        )
        assert missing_port.status_code == 422
        back_to_tcp = api.put(
            f"/api/frp/rules/{rule_id}",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "mixed",
                "type": "tcp",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": 40001,
                "subdomain": None,
                "custom_domains": [],
            },
        )
        assert back_to_tcp.status_code == 200, back_to_tcp.text
        assert back_to_tcp.json()["type"] == "tcp"
        assert back_to_tcp.json()["remote_port"] == 40001
        assert back_to_tcp.json()["domains"] == []
        effective = api.get("/api/frp/effective", headers=headers).json()
        proxy = effective["config"]["proxies"][0]
        assert proxy["type"] == "tcp"
        assert proxy["remote_port"] == 40001
        toml = frp.render_toml(effective["config"])
        assert 'type = "tcp"' in toml
        assert "remotePort = 40001" in toml
        assert "subdomain" not in toml

    def test_policy_can_exclude_rule_itself_when_editing(self, api) -> None:
        """编辑旧规则时排除自身端口：否则弹窗会把自己的端口判成占用。"""
        headers = auth_headers(api)
        sid = self._server(api, headers)
        created = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "self-port",
                "type": "tcp",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": 40000,
            },
        )
        assert created.status_code == 200, created.text
        rule_id = created.json()["id"]
        other = api.post(
            "/api/frp/rules",
            headers=headers,
            json={
                "mode": "takeover",
                "name": "other-port",
                "type": "tcp",
                "server_id": sid,
                "local_ip": "10.0.0.5",
                "local_port": 8080,
                "remote_port": 40001,
            },
        )
        assert other.status_code == 200, other.text

        loaded = api.get(
            "/api/frp/policy",
            headers=headers,
            params={"server_id": sid, "exclude_rule_id": rule_id},
        ).json()
        assert 40000 not in loaded["used_remote_ports"]
        assert 40001 in loaded["used_remote_ports"]
        # 不传排除参数时口径不变
        plain = api.get(
            "/api/frp/policy", headers=headers, params={"server_id": sid}
        ).json()
        assert 40000 in plain["used_remote_ports"]
        # 排除自身后 40000 变成可用，默认空闲端口是它；不排除时顺延到 40002
        assert loaded["default_remote_port"] == 40000
        assert plain["default_remote_port"] == 40002

    def test_rule_matches_proxy_checks_type_and_target(self) -> None:
        server = {"subdomain_host": "frp.example.com"}
        http_rule = {
            "mode": "takeover",
            "type": "http",
            "remote_port": 0,
            "subdomain": "app",
            "custom_domains": [],
        }
        assert frp.rule_matches_proxy(
            http_rule, server, {"type": "http", "target": "app"}
        )
        assert not frp.rule_matches_proxy(
            http_rule, server, {"type": "https", "target": "app"}
        )
        assert not frp.rule_matches_proxy(
            http_rule, server, {"type": "http", "target": "other"}
        )
        tcp_rule = {"mode": "takeover", "type": "tcp", "remote_port": 40000}
        assert frp.rule_matches_proxy(
            tcp_rule, server, {"type": "tcp", "target": "40000"}
        )
        assert not frp.rule_matches_proxy(
            tcp_rule, server, {"type": "tcp", "target": "40001"}
        )
        # 旧形态（没有 type/target）仍按名字匹配
        assert frp.rule_matches_proxy(tcp_rule, server, {})
