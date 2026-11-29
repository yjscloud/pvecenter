"""P0-17：各域跨租户可见性回归（端到端，走真实 HTTP + 真实 MySQL）。

为什么这些用例不能省
--------------------
``visible_owners`` 的单测只能证明「集合算对了」，证明不了「每个域的列表真的用上了
它」。这里按域各来两三例，锚定的是**用户能看到什么**：

* 租户 ``isolated``（默认）—— 同租户成员之间也互相看不见；
* 租户 ``shared`` —— 同租户成员互相可见，且列表回填归属人；
* 租户管理员 —— 能看到全租户，但手伸不到别的租户；
* 跨租户 —— 任何情况下都看不见，连「按用户名显式索取」也要 403。

两个容易踩的坑（这个文件本身就是踩过之后写的）：

1. 租户与成员关系直接写库（``app.tenants`` / ``store.update_user``）—— 这些用例
   要造的是「成员关系」而非「租户接口」的返回值，直接写库更短；接口本身由
   ``tests/test_tenants_api.py`` 端到端覆盖；
2. **改完租户必须重新登录**：token 里带着 ``tenant_id``，不换票的话请求仍按旧租户
   计算可见范围，用例会得到「明明改了库却什么都没变」的假象。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from app import database, ownership, store, tenants

# 复用 API 夹具：同一个 MockPveServer + TestClient + 空库
from test_api_routes import api  # noqa: F401  (pytest fixture 需要这个名字在模块里)
from test_api_routes import auth_headers

PASSWORD = "Tenant-Domain-Pa55word"


def _run(coro):
    """在独立事件循环里跑一段造数据的协程。

    连接池是绑循环的：TestClient 是常驻 portal 循环，这里再 ``asyncio.run`` 一个
    新循环，必须先丢掉 portal 建好的池，跑完再关掉自己这份 —— 否则 aiomysql 的
    连接会在「已关闭的循环」上被回收，整条用例报 ``Event loop is closed``。
    """

    async def main():
        database._mysql_pool = None
        try:
            return await coro
        finally:
            await database.close_pool()
            database._mysql_pool = None

    return asyncio.run(main())


def _make_tenant(tenant_id: str, visibility: str = tenants.VISIBILITY_ISOLATED) -> None:
    _run(
        tenants.create_tenant(
            tenant_id,
            name=tenant_id.upper(),
            internal_visibility=visibility,
        )
    )


def _set_visibility(tenant_id: str, visibility: str) -> None:
    _run(tenants.update_tenant(tenant_id, internal_visibility=visibility))


def _join(username: str, tenant_id: str) -> None:
    _run(store.update_user(username, tenant_id=tenant_id, tenant_provided=True))

    async def _verify() -> None:
        found = await store.get_user(username)
        assert found is not None and found.get("tenant_id") == tenant_id, (
            f"{username} 没能加入租户 {tenant_id}：{found and found.get('tenant_id')}"
        )

    _run(_verify())


def _create_user(client, username: str, admin: Dict[str, str], role: str = "operator"):
    created = client.post(
        "/api/users",
        json={"username": username, "password": PASSWORD, "role": role},
        headers=admin,
    )
    assert created.status_code == 200, created.text


def _login(client, username: str) -> Dict[str, str]:
    """登录并返回 Bearer 头。**换租户 / 换角色之后必须重登**（见模块注释）。"""
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def _assign_vm(client, admin: Dict[str, str], vmid: int, username: str) -> None:
    resp = client.put(
        f"/api/vms/pve1/{vmid}/owner",
        json={"username": username},
        headers=admin,
    )
    assert resp.status_code == 200, resp.text


def _vm_ids(client, headers: Dict[str, str]) -> List[int]:
    resp = client.get("/api/vms", headers=headers)
    assert resp.status_code == 200, resp.text
    return [int(item["vmid"]) for item in resp.json()]


def _vm_owner(client, headers: Dict[str, str], vmid: int) -> Any:
    for item in client.get("/api/vms", headers=headers).json():
        if int(item["vmid"]) == vmid:
            return item.get("owner")
    return "<不可见>"


@pytest.fixture()
def members(api):
    """acme 租户里的 alice / bob，外加一台已经指派给 bob 的存量虚拟机。"""
    admin = auth_headers(api)
    _make_tenant("acme", tenants.VISIBILITY_ISOLATED)
    _create_user(api, "alice", admin)
    _create_user(api, "bob", admin)
    _join("alice", "acme")
    _join("bob", "acme")
    _assign_vm(api, admin, 100, "bob")
    return {
        "admin": admin,
        "alice": _login(api, "alice"),
        "bob": _login(api, "bob"),
    }


# ----------------------------------------------------------------- 虚拟机列表
def test_isolated_tenant_hides_same_tenant_member_vm(api, members) -> None:
    # isolated 是默认值：同租户也不行
    assert 100 not in _vm_ids(api, members["alice"])
    # 归属人自己当然看得见，且不需要回填（列表里只有自己一条）
    assert 100 in _vm_ids(api, members["bob"])
    assert _vm_owner(api, members["bob"], 100) is None


def test_shared_tenant_shows_member_vm_and_backfills_owner(api, members) -> None:
    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    assert 100 in _vm_ids(api, members["alice"])
    # 能看到同租户别人的机器，就必须知道归谁，否则列表全是不认识的名字
    assert _vm_owner(api, members["alice"], 100) == "bob"


def test_tenant_admin_sees_whole_tenant(api, members) -> None:
    # 租户管理员在 isolated 租户里也能看全租户（这正是这个角色的用途）
    _run(store.update_user("alice", role="tenant_admin"))
    headers = _login(api, "alice")
    assert 100 in _vm_ids(api, headers)


def test_other_tenant_sees_nothing(api, members) -> None:
    _make_tenant("other", tenants.VISIBILITY_SHARED)
    _create_user(api, "carol", members["admin"])
    _join("carol", "other")
    carol = _login(api, "carol")
    # 对方租户即使开着 shared，也只能在自己租户里共享
    assert 100 not in _vm_ids(api, carol)
    assert _vm_owner(api, carol, 100) == "<不可见>"


# ----------------------------------------------------------------------- 快照
def test_shared_tenant_snapshot_visibility(api, members) -> None:
    created = api.post(
        "/api/vms/pve1/100/snapshot",
        json={"name": "bob-snap", "description": "bob 建的"},
        headers=members["bob"],
    )
    assert created.status_code == 200, created.text

    # isolated：alice 连所属机器都看不见
    _create_user(api, "dave", members["admin"])
    _join("dave", "acme")
    dave = _login(api, "dave")
    # isolated：连机器都看不见 —— 按「资源不存在」处理（404 比 403 更严格，
    # 连「这台机器存在」都不暴露）
    denied = api.get("/api/vms/pve1/100/snapshot", headers=dave)
    assert denied.status_code == 404, denied.text

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    names = {s["name"] for s in api.get("/api/vms/pve1/100/snapshot", headers=dave).json()}
    # shared：同租户成员的快照可见（current 指针永远可见，代表「当前状态」）
    assert {"current", "bob-snap"} <= names


# ------------------------------------------------------------------- 审计记录
def test_shared_tenant_audit_covers_members(api, members) -> None:
    # operator 默认没有 audit.view（审计日志是敏感读取），这里显式授予
    _run(
        store.update_user(
            "alice", permissions=["audit.view"], permissions_provided=True
        )
    )
    entries = api.get("/api/audit", headers=members["alice"]).json()["items"]
    assert entries, "至少要有 alice 自己的登录审计"
    # isolated：只看到自己的
    assert {e["username"] for e in entries} == {"alice"}

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    entries = api.get("/api/audit", headers=members["alice"]).json()["items"]
    names = {e["username"] for e in entries}
    assert "bob" in names, "shared 租户里同租户成员的审计记录应当可见"

    # 显式索取本租户之外的用户，一律 403（不能悄悄换成自己 —— 审计场景更糟）
    resp = api.get("/api/audit?username=admin", headers=members["alice"])
    assert resp.status_code == 403, resp.text


# ------------------------------------------------------------------- 告警规则
def test_shared_tenant_alert_rules_are_visible(api, members) -> None:
    rule = {
        "id": "bob-cpu",
        "name": "bob 的 CPU 规则",
        "enabled": True,
        "target": {"kind": "guest", "ref": "pve1:100"},
        "metric": "cpu",
        "op": ">",
        "threshold": 90,
        "duration": 60,
        "severity": "warning",
    }
    saved = api.put("/api/alerts/rules", json=[rule], headers=members["bob"])
    assert saved.status_code == 200, saved.text

    ids = {r["id"] for r in api.get("/api/alerts", headers=members["alice"]).json()["rules"]}
    assert "bob-cpu" not in ids

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    body = api.get("/api/alerts", headers=members["alice"]).json()
    assert "bob-cpu" in {r["id"] for r in body["rules"]}, (
        "shared 租户里同租户成员的告警规则应当可见"
    )


# --------------------------------------------------------------------- IP 池
def test_shared_tenant_ip_pools_are_visible(api, members) -> None:
    pools = [
        {
            "id": "bob-pool",
            "name": "bob 的池",
            "cidr": "10.9.0.0/24",
            "gateway": "10.9.0.1",
            "bridge": "vmbr0",
            "owners": ["bob"],
        }
    ]
    resp = api.put("/api/ip-pools", json=pools, headers=members["admin"])
    assert resp.status_code == 200, resp.text

    ids = {
        item["id"]
        for item in api.get("/api/ip-pools", headers=members["alice"]).json()["pools"]
    }
    assert "bob-pool" not in ids

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    ids = {
        item["id"]
        for item in api.get("/api/ip-pools", headers=members["alice"]).json()["pools"]
    }
    assert "bob-pool" in ids


# --------------------------------------------------------- 租户管理员越权边界
def test_tenant_admin_cannot_manage_other_tenant(api, members) -> None:
    _make_tenant("other", tenants.VISIBILITY_ISOLATED)
    _create_user(api, "carol", members["admin"])
    _join("carol", "other")

    _run(store.update_user("alice", role="tenant_admin"))
    alice = _login(api, "alice")

    # 列表里只有本租户成员
    names = {item["username"] for item in api.get("/api/users", headers=alice).json()}
    assert {"alice", "bob"} <= names
    assert "carol" not in names

    # 改别的租户的人：404（连存在性都不暴露）
    resp = api.put("/api/users/carol", json={"enabled": False}, headers=alice)
    assert resp.status_code == 404, resp.text

    # 给本租户成员换租户：只有管理员能做
    resp = api.put(
        "/api/users/bob",
        json={"tenant_id": "other", "set_tenant": True},
        headers=alice,
    )
    assert resp.status_code == 403, resp.text


# ------------------------------------------------------------------ 容器列表
def test_shared_tenant_lxc_visibility(api, members, monkeypatch) -> None:
    """容器列表与虚拟机同构：归属集合过滤 + shared 下同租户可见。

    MockPveServer 的 ``/cluster/resources`` 里没有 lxc 条目（容器的
    ``/nodes/pve1/lxc`` 只给了一台，且列表走的是 cluster_resources），所以这里
    直接换掉资源清单，把两台容器塞进去 —— 要验的是归属过滤，不是 mock 的规模。
    """
    from app.pve import ProxmoxClient

    async def fake_resources(_self, kind: str = "vm"):
        return [
            {"vmid": 200, "name": "ct-200", "type": "lxc", "node": "pve1", "status": "running"},
            {"vmid": 201, "name": "ct-201", "type": "lxc", "node": "pve1", "status": "running"},
        ]

    monkeypatch.setattr(ProxmoxClient, "cluster_resources", fake_resources, raising=False)
    # 归属 ref 是「连接:节点:vmid」——连接 id 不是节点名，硬写 pve1:200 会永远对不上
    conn = store.get_active_connection_id()
    _run(ownership.set_owner(ownership.KIND_CT, ownership.vm_ref(conn, "pve1", 200), "bob"))
    _run(ownership.set_owner(ownership.KIND_CT, ownership.vm_ref(conn, "pve1", 201), "alice"))

    def seen(headers):
        resp = api.get("/api/lxc", headers=headers)
        assert resp.status_code == 200, resp.text
        return {int(item["vmid"]) for item in resp.json()}

    assert seen(members["alice"]) == {201}
    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    assert {200, 201} <= seen(members["alice"])


# --------------------------------------------------------------- 证书站点（certs）
def test_cert_sites_follow_tenant_visibility(api, members) -> None:
    # upload 渠道 + 不自动续期：不触发签发队列，用例只验可见性
    created = api.post(
        "/api/certs/sites",
        headers=members["bob"],
        json={
            "name": "bob-site",
            "domain": "bob.example.com",
            "deploy_method": "local",
            "deploy_dir": "/etc/nginx/ssl",
            "ca": "upload",
            "auto_renew": False,
        },
    )
    assert created.status_code == 200, created.text

    def domains(headers) -> set:
        resp = api.get("/api/certs", headers=headers)
        assert resp.status_code == 200, resp.text
        return {site["domain"] for site in resp.json()["sites"]}

    # isolated：同租户的 alice 也看不到 bob 的站点
    assert "bob.example.com" not in domains(members["alice"])
    assert "bob.example.com" in domains(members["bob"])

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    assert "bob.example.com" in domains(members["alice"])

    # 集合形态的 owner 不能直接当 SQL 绑定参数：运行历史与清空日志都要走
    # ``username IN (...)``（曾把 frozenset 塞进 ``username = ?`` 直接 500）
    assert api.get("/api/certs/runs", headers=members["alice"]).status_code == 200
    assert api.delete("/api/certs/logs", headers=members["alice"]).status_code == 200

    # 另一租户即使 shared 也看不到
    _make_tenant("other", tenants.VISIBILITY_SHARED)
    _create_user(api, "carol", members["admin"])
    _join("carol", "other")
    assert "bob.example.com" not in domains(_login(api, "carol"))


# --------------------------------------------------------- 控制台文件（console）
def test_console_upload_requires_guest_visibility(api, members) -> None:
    def upload(headers):
        # 每次重新构造 files/data：UploadFile 只能被消费一次
        return api.post(
            "/api/console/files",
            headers=headers,
            files={"file": ("note.txt", b"hello", "text/plain")},
            data={"guest_type": "qemu", "node": "pve1", "vmid": "100"},
        )

    # isolated：alice 拿不到 bob 的机器 → 与「资源不存在」同一语义
    denied = upload(members["alice"])
    assert denied.status_code == 404, denied.text

    # 归属人可以上传（目标机存在性由 mock 的 qemu_status 回答）
    assert upload(members["bob"]).status_code == 200

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    assert upload(members["alice"]).status_code == 200


# ------------------------------------------------------------- 存储内容（storages）
def test_storage_content_is_scoped_to_visible_guest(api, members) -> None:
    def content(headers, storage: str, kind: str) -> set:
        resp = api.get(
            f"/api/storages/content?node=pve1&storage={storage}&content={kind}",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        return {item["volid"] for item in resp.json()}

    # local-lvm 里只有 vmid=100（bob 名下）的磁盘
    assert content(members["alice"], "local-lvm", "images") == set()
    assert content(members["bob"], "local-lvm", "images") == {
        "local-lvm:vm-100-disk-0"
    }

    _set_visibility("acme", tenants.VISIBILITY_SHARED)
    assert content(members["alice"], "local-lvm", "images") == {
        "local-lvm:vm-100-disk-0"
    }

    # ISO 是共享资源：与租户可见性无关，isolated 下仍可见
    _create_user(api, "dave", members["admin"])
    _join("dave", "acme")
    isos = content(_login(api, "dave"), "local", "iso")
    assert "local:iso/debian-12-netinst.iso" in isos


# --------------------------------------------------------------- 模板（templates）
def test_templates_are_shared_but_conversion_is_object_scoped(api, members) -> None:
    # 模板对有权建机的人全局可见（设计如此），不按租户裁剪
    templates = api.get("/api/templates", headers=members["alice"]).json()
    assert 9000 in {int(item["vmid"]) for item in templates}

    # 「把机器转成模板」是对象级操作：alice 对 bob 的机器按不存在处理
    _run(
        store.update_user(
            "alice",
            permissions=["template.manage", "vm.power"],
            permissions_provided=True,
        )
    )
    alice = _login(api, "alice")
    resp = api.post(
        "/api/templates/from-vm",
        headers=alice,
        json={"node": "pve1", "vmid": 100, "shutdown": True},
    )
    assert resp.status_code == 404, resp.text


# ------------------------------------------------------- 内网穿透（frp 目标校验）
def test_frp_rule_cannot_target_other_tenant_guest(api, members, monkeypatch) -> None:
    """按地址放行（FRP_ALLOW_LOCAL_CIDRS）不能替代按归属放行。

    目标 IP 由 mock 解析成固定值，``_visible_guests`` 只给一台机器：先用它验
    「别的租户的机器 → 403」，改派回本租户后再建同一条规则 → 200。
    """
    from app import frpguard, guestip
    from app.config import settings

    conn = store.get_active_connection_id()
    row = {
        "connection_id": conn,
        "node": "pve1",
        "vmid": 100,
        "name": "web-01",
        "type": "qemu",
        "status": "running",
        "_client": None,
    }

    async def fake_visible():
        return [row], {("pve1", 100): 1}

    async def fake_resolve(_client, _guest):
        return "10.0.0.50"

    monkeypatch.setattr(frpguard, "_visible_guests", fake_visible)
    monkeypatch.setattr(guestip, "resolve", fake_resolve)
    monkeypatch.setattr(frpguard, "panel_networks", lambda: [])
    monkeypatch.setattr(frpguard, "local_addresses", lambda: set())
    monkeypatch.setattr(settings, "frp_allow_local_cidrs", "10.0.0.0/24")

    other = {
        "name": "to-other-tenant",
        "type": "tcp",
        "local_ip": "10.0.0.50",
        "local_port": 8080,
        "remote_port": 41000,
    }

    # 100 归 other 租户的 carol → 拒绝（即使地址在放行网段里）
    _make_tenant("other", tenants.VISIBILITY_ISOLATED)
    _create_user(api, "carol", members["admin"])
    _join("carol", "other")
    _assign_vm(api, members["admin"], 100, "carol")

    denied = api.post("/api/frp/rules", headers=members["alice"], json=other)
    assert denied.status_code == 403, denied.text
    assert "其它租户" in denied.json()["detail"]

    # 改派回同一租户的 bob → 同一地址不再跨租户，规则可以建
    _assign_vm(api, members["admin"], 100, "bob")
    allowed = api.post("/api/frp/rules", headers=members["alice"], json=other)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["local_ip"] == "10.0.0.50"
    # 规则归属仍是当前用户，不会被 target 的归属影响
    assert allowed.json()["username"] == "alice"

    # 收尾：确认规则确实落库（而不是「请求成功但没保存」）
    rules = api.get("/api/frp/rules", headers=members["alice"]).json()["rules"]
    assert any(r["name"] == "to-other-tenant" for r in rules)

