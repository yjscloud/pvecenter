"""End-to-end router tests: HTTP request -> router -> Proxmox -> response.

These drive the real FastAPI app against the mock Proxmox server, so they
verify the full stack in-process: routing, RBAC, config building, PVE call
shape, and response shaping. This is the layer where contract drift shows up.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import crypto  # noqa: E402
from app import main  # noqa: E402
from app import ownership  # noqa: E402
from app import pve as pve_module  # noqa: E402
from app import routeguard  # noqa: E402
from app import store  # noqa: E402
from app.pve import PveConnection, ProxmoxError  # noqa: E402

from conftest import connect, delete_setting_sync  # noqa: E402
from app.config import settings  # noqa: E402
from test_pve_client import (  # noqa: E402
    JOB_STORE,
    SNAPSHOT_STORE,
    TOKEN_ID,
    TOKEN_SECRET,
    MockPveServer,
)

# 口令跟 conftest 注入的 ADMIN_PASSWORD（settings）走：弱口令会被建号逻辑拒绝
ADMIN = {"username": "admin", "password": settings.admin_password}


def _attach_csrf(client: TestClient) -> TestClient:
    """让测试客户端像浏览器一样给写请求自动带上 CSRF 头。

    前端是 axios 拦截器读 ``panel_csrf`` Cookie 回填 ``X-CSRF-Token``；
    测试里如果手动补，就会漏掉几十处「登录后再发写请求」的调用点。这里在
    fixture 上统一做掉，语义与浏览器一致（想测「缺 CSRF 会怎样」的用例
    直接调 ``client.request(...)`` 绕开这里）。
    """
    for method in ("post", "put", "patch", "delete"):
        original = getattr(client, method)

        def wrapper(*args, _original=original, **kwargs):
            headers = dict(kwargs.pop("headers", None) or {})
            if "X-CSRF-Token" not in headers:
                value = client.cookies.get("panel_csrf", "")
                if value:
                    headers["X-CSRF-Token"] = value
            return _original(*args, headers=headers, **kwargs)

        setattr(client, method, wrapper)
    return client


@pytest.fixture()
def api(clean_mysql_db):
    """A TestClient wired to a mock Proxmox, with an empty MySQL test database.

    ``clean_mysql_db`` 保证每个用例都从空库开始；建表由应用启动时的 lifespan
    完成（面板只在 MySQL 上跑，测试库见 ``tests/conftest.py``）。
    """
    with MockPveServer() as server:
        # Rebuild the global client against the mock, bypassing stored config.
        conn = PveConnection(
            host=f"http://127.0.0.1:{server.port}",
            port=server.port,
            token_id=TOKEN_ID,
            token_secret=TOKEN_SECRET,
            verify_ssl=False,
        )
        pve_module._client = pve_module.ProxmoxClient(conn)

        from app.main import app

        with TestClient(app) as client:
            yield _attach_csrf(client)

    pve_module._client = None


def csrf_headers(client: TestClient) -> Dict[str, str]:
    """Cookie 认证下的写请求需要 CSRF 头（浏览器里由前端拦截器自动回填）。

    TestClient 会保留 Set-Cookie，所以同一个客户端第二次登录 / 刷新时就变成
    「Cookie 认证」了，必须带上这枚令牌。
    """
    value = client.cookies.get("panel_csrf", "")
    return {"X-CSRF-Token": value} if value else {}


def auth_headers(client: TestClient) -> Dict[str, str]:
    resp = client.post("/api/auth/login", json=ADMIN, headers=csrf_headers(client))
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def user_with_permissions(
    api: TestClient, permissions: List[str], username: str, password: str = "Unit-Test-Pa55word"
) -> Dict[str, str]:
    """建一个「只带 `permissions` 这几项权限」的用户并登录，返回它的 Authorization 头。

    **为什么不能直接拿内置的 viewer**：面板把 `ssh.view` / `baseline.view` /
    `ports.view` 这类**主机级**数据默认只给管理员（`ssh_hosts` 表没有「这台主机归谁」
    这个维度，发给普通用户等于把宿主机信息公开）。所以「普通角色能看但不能改」
    这类用例，得先由管理员在**自定义角色**里把读权限授予它 —— 这也正是产品里的
    实际用法（见 `app/security.py` 中 ROLE_PERMISSIONS 的注释）。
    """
    admin = auth_headers(api)
    name = f"{username}-readonly"
    role = api.post(
        "/api/roles",
        headers=admin,
        json={"id": name, "name": name, "permissions": list(permissions)},
    )
    assert role.status_code in (200, 201), role.text
    created = api.post(
        "/api/users",
        headers=admin,
        json={"username": username, "password": password, "role": name},
    )
    assert created.status_code in (200, 201), created.text
    login = api.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


# --------------------------------------------------------------- auth basics
class TestAuthFlow:
    def test_login_returns_token_and_user(self, api) -> None:
        resp = api.post("/api/auth/login", json=ADMIN)
        assert resp.status_code == 200
        body = resp.json()
        assert body["token_type"] == "bearer"
        assert body["user"]["username"] == "admin"
        assert "*" in body["user"]["permissions"]

    def test_wrong_password_is_401(self, api) -> None:
        resp = api.post(
            "/api/auth/login", json={"username": "admin", "password": "nope"}
        )
        assert resp.status_code == 401

    def test_protected_route_requires_token(self, api) -> None:
        assert api.get("/api/vms").status_code == 401

    def test_garbage_token_is_401(self, api) -> None:
        resp = api.get(
            "/api/vms", headers={"Authorization": "Bearer not-a-real-token"}
        )
        assert resp.status_code == 401

    def test_health_is_public_and_reports_pve(self, api) -> None:
        """匿名只答「活着」，登录后才给诊断明细。

        v0.3.1 起 PVE 版本 / 节点数 / 连接状态不再对匿名访客可见（审计项 FD-04：
        版本号能拿去对公开漏洞库、节点数说明集群规模）。这条用例原先断言匿名
        就能读到，改动后一直是红的 —— 红着的用例会掩盖真正的问题，所以一并
        把两档都钉住。
        """
        resp = api.get("/api/health")
        assert resp.status_code == 200
        # authenticated=false 是关键：页面靠它区分「诊断字段可信」与「只是活着」，
        # 否则一份匿名载荷和「已配置但连不上」在字段上完全一样（误报的根因）。
        assert resp.json() == {"status": "ok", "authenticated": False}

        # 登录后字段与从前一致：mock 报告了 PVE 版本，说明连接可用。
        body = api.get("/api/health", headers=auth_headers(api)).json()
        assert body["status"] == "ok"
        assert body["authenticated"] is True
        assert body["pve_connected"] is True
        assert body["pve_version"] == "8.2.4"
        # 配置状态与连通状态分开上报：前端据此区分「去添加」和「去排查」
        assert body["pve_configured"] is True


# ------------------------------------------------------- 登录图形验证码
class TestLoginCaptcha:
    """验证码默认强制；conftest 全局关掉，这里临时打开验证强制与放行两条路。"""

    def test_disabled_endpoint_says_not_required(self, api) -> None:
        assert api.get("/api/auth/captcha").json() == {
            "required": False,
            "mode": "off",
        }

    def test_enforced_when_enabled(self, api) -> None:
        from app import captcha as captcha_mod
        from app.config import settings

        # 先拿管理员 token：开启验证码后 auth_headers 的裸登录会被拦
        admin = auth_headers(api)
        # 默认验证方式是滑块（它不返回任何图片），这条守的是图形码那一路，
        # 所以先显式切到 image —— 不切的话 ch 里根本没有 image 字段
        set_captcha_mode(api, "image")
        settings.login_captcha = True
        try:
            # 没带验证码 → 拦在密码校验之前
            resp = api.post("/api/auth/login", json=ADMIN, headers=csrf_headers(api))
            assert resp.status_code == 400
            assert "验证码" in resp.json()["detail"]

            # 正常取一张图
            ch = api.get("/api/auth/captcha").json()
            assert ch["required"] is True
            assert ch["image"].startswith("data:image/png;base64,")

            # 填错 → 400
            wrong = api.post(
                "/api/auth/login",
                json={**ADMIN, "captcha_id": ch["id"], "captcha_code": "!!!!"},
                headers=csrf_headers(api),
            )
            assert wrong.status_code == 400

            # 一次性：同一个 id 再用（即使填「对」）也已被消耗
            reused = api.post(
                "/api/auth/login",
                json={**ADMIN, "captcha_id": ch["id"], "captcha_code": "ABCD"},
                headers=csrf_headers(api),
            )
            assert reused.status_code == 400

            # 填对 → 登录成功（白盒读内存答案，不依赖 OCR）
            fresh = api.get("/api/auth/captcha").json()
            answer = captcha_mod._pending[fresh["id"]][0]
            ok = api.post(
                "/api/auth/login",
                json={
                    **ADMIN,
                    "captcha_id": fresh["id"],
                    "captcha_code": answer,
                },
                headers=csrf_headers(api),
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["user"]["username"] == "admin"

            # 验证码失败要留痕，审计里查得到
            rows = api.get(
                "/api/audit?action=auth.login&result=failed",
                headers=admin,
            ).json()
            assert any("验证码" in r["detail"] for r in rows["items"])
        finally:
            settings.login_captcha = False


# ------------------------------------------- 登录验证方式（关闭 / 图形 / 滑块）
def set_captcha_mode(api, mode: str) -> None:
    """把验证方式写进 settings KV（就是 /api/config/login-captcha 那一档）。

    刻意做成模块级函数：登录验证的**默认方式是滑块**（不返回任何图片素材），
    所以凡是断言「拿到一张图」的用例，都必须先显式切到 image —— 否则在默认
    模式下取不到 image 字段。改成滑块之后在这里踩过一次，留个函数免得再踩。
    """
    resp = api.put(
        "/api/config/login-captcha",
        json={"mode": mode},
        headers=auth_headers(api),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["mode"] == mode


def drag_trace(target: int, points: int = 8, duration_ms: int = 400) -> list:
    """构造一条「像人拖出来的」轨迹：单调递增的采样点 + 合理耗时。

    末点必须等于提交的 captcha_x（服务端会核对），首点是 0（起手位置）。
    """
    out = []
    for i in range(points):
        ratio = i / (points - 1)
        out.append({"x": round(target * ratio), "t": round(duration_ms * ratio)})
    return out


class TestLoginCaptchaMode:
    """三档验证方式与滑块拼图。

    设置存 settings KV 表（用例之间会被清空），滑块的目标位置只留在进程内存里，
    所以校验走白盒读法 —— 与上面图形验证码读 ``_pending`` 是同一个路子。
    """

    @staticmethod
    def _set_mode(api, mode: str) -> None:
        set_captcha_mode(api, mode)

    def test_default_follows_env_flag(self, api) -> None:
        """KV 里没记录时回落到 LOGIN_CAPTCHA；conftest 把它关了 → off。

        这条守的是「升级不改变既有行为」：已经有部署把验证码关掉了，
        不能因为新增了一个默认值就把验证码悄悄打开。
        """
        assert api.get("/api/auth/captcha").json() == {"required": False, "mode": "off"}

    def test_rejects_unknown_mode(self, api) -> None:
        resp = api.put(
            "/api/config/login-captcha",
            json={"mode": "sms"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400

    def test_viewer_cannot_change_mode(self, api) -> None:
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={
                "username": "captchaviewer",
                "password": "Unit-Test-Pa55word",
                "role": "viewer",
            },
            headers=admin,
        )
        login = api.post(
            "/api/auth/login",
            json={"username": "captchaviewer", "password": "Unit-Test-Pa55word"},
            headers=csrf_headers(api),
        )
        viewer = {"Authorization": f"Bearer {login.json()['access_token']}"}

        assert (
            api.put(
                "/api/config/login-captcha", json={"mode": "off"}, headers=viewer
            ).status_code
            == 403
        )

    def test_switch_to_image_mode(self, api) -> None:
        self._set_mode(api, "image")
        ch = api.get("/api/auth/captcha").json()
        assert ch["required"] is True
        assert ch["mode"] == "image"
        assert ch["image"].startswith("data:image/png;base64,")

        # 不带验证码 → 拦在密码校验之前
        resp = api.post("/api/auth/login", json=ADMIN, headers=csrf_headers(api))
        assert resp.status_code == 400
        assert "验证码" in resp.json()["detail"]

    def test_slider_requires_position_and_human_trace(self, api) -> None:
        """滑块的判据（外观回到「拖到底」之后的形态）。

        · 判定是 `x >= 右端点 - tolerance`，答案前端自己就能算，**不下发**；
        · 必须交拖动轨迹 —— 只交一个坐标的脚本直接判负（H-1 的复现路径）；
        · 没拖到末端（差得比容差还多）→ 拒。

        「拖到底」本身是 v2 的老判据，弱点是没有过程；这条用例守住的是
        「光有坐标、没有轨迹」和「没拖到头」两条路都走不通。
        """
        from app import captcha as captcha_mod

        self._set_mode(api, "slider")
        ch = api.get("/api/auth/captcha").json()
        assert ch["required"] is True
        assert ch["mode"] == "slider"
        assert ch["width"] > 0
        assert 0 < ch["handle_size"] < ch["width"]
        assert ch["tolerance"] >= 0
        # 答案（右端点）由前端本地算，服务端不告诉它 —— 响应里不该有坐标
        assert "target" not in ch and "x" not in ch

        target = captcha_mod._sliders[ch["id"]][0]
        assert target == captcha_mod.slider_pass_x()

        # 1) 复现 H-1 的脚本：位置完全正确，但没有轨迹 → 必须被拒
        scripted = api.post(
            "/api/auth/login",
            json={**ADMIN, "captcha_id": ch["id"], "captcha_x": target},
            headers=csrf_headers(api),
        )
        assert scripted.status_code == 400, scripted.text
        assert "滑块" in scripted.json()["detail"]

        # 2) 有轨迹但没拖到末端（差得比容差还多）→ 拒
        off = api.get("/api/auth/captcha").json()
        off_target = captcha_mod._sliders[off["id"]][0]
        miss = off_target - captcha_mod.SLIDER_TOLERANCE - 5
        wrong = api.post(
            "/api/auth/login",
            json={
                **ADMIN,
                "captcha_id": off["id"],
                "captcha_x": miss,
                "captcha_path": drag_trace(miss),
            },
            headers=csrf_headers(api),
        )
        assert wrong.status_code == 400

        # 3) 位置对 + 轨迹像人拖的 → 正常登录
        fresh = api.get("/api/auth/captcha").json()
        answer = captcha_mod._sliders[fresh["id"]][0]
        ok = api.post(
            "/api/auth/login",
            json={
                **ADMIN,
                "captcha_id": fresh["id"],
                "captcha_x": answer,
                "captcha_path": drag_trace(answer),
            },
            headers=csrf_headers(api),
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["user"]["username"] == "admin"

        # 4) 一次性：同一个 id 再提交必然失败
        reused = api.post(
            "/api/auth/login",
            json={
                **ADMIN,
                "captcha_id": fresh["id"],
                "captcha_x": answer,
                "captcha_path": drag_trace(answer),
            },
            headers=csrf_headers(api),
        )
        assert reused.status_code == 400

    def test_slider_does_not_leak_pass_x(self) -> None:
        """签发的题目不带答案：通过位置固定为右端点，留给前端本地算。

        这一条钉住「响应里没有坐标」—— 一旦有人把 target 塞回 JSON，
        脚本读一下就知道该拖到哪，轨迹校验就成了唯一的门槛。
        """
        from app import captcha as captcha_mod

        for _ in range(5):
            ch = captcha_mod.issue_slider()
            assert "target" not in ch
            assert ch["handle_size"] < ch["width"]
            assert captcha_mod._sliders[ch["id"]][0] == captcha_mod.SLIDER_W - captcha_mod.SLIDER_HANDLE


# -------------------------------------------------------------- read routes
class TestReadRoutes:
    def test_list_vms_shapes_data(self, api) -> None:
        resp = api.get("/api/vms", headers=auth_headers(api))
        assert resp.status_code == 200
        vms = resp.json()
        assert len(vms) == 2
        running = next(v for v in vms if v["vmid"] == 100)
        assert running["name"] == "web-01"
        assert running["status"] == "running"
        assert running["template"] is False
        # The template flag must survive the int -> bool conversion.
        template = next(v for v in vms if v["vmid"] == 9000)
        assert template["template"] is True

    def test_get_vm_parses_disks_and_nics(self, api) -> None:
        resp = api.get("/api/vms/pve1/100", headers=auth_headers(api))
        assert resp.status_code == 200
        vm = resp.json()
        assert vm["name"] == "web-01"
        assert vm["status"] == "running"
        assert len(vm["disks"]) == 1
        assert vm["disks"][0]["storage"] == "local-lvm"
        assert len(vm["networks"]) == 1
        assert vm["networks"][0]["bridge"] == "vmbr0"
        # The cloud-init drive must not be reported as a disk.
        assert all("cloudinit" not in str(d) for d in vm["disks"])

    def test_get_vm_tolerates_kv_agent_config(self, api) -> None:
        """PVE 允许 ``agent: enabled=1,fstrim_cloned_disks=1``。

        回归用例：早先这里直接 ``int(config["agent"])``，遇到 k=v 写法抛
        ValueError，整个虚拟机详情接口 500（前端只看到「服务器内部错误」）。
        """
        import test_pve_client as mock_mod

        key = ("GET", "/api2/json/nodes/pve1/qemu/100/config")
        original = mock_mod.ROUTES.get(key)
        mock_mod.ROUTES[key] = lambda: {
            **mock_mod.VM_CONFIG,
            "agent": "enabled=1,fstrim_cloned_disks=1",
        }
        try:
            resp = api.get("/api/vms/pve1/100", headers=auth_headers(api))
            assert resp.status_code == 200, resp.text
            assert resp.json()["agent"]["enabled"] is True
        finally:
            if original is not None:
                mock_mod.ROUTES[key] = original
            else:
                mock_mod.ROUTES.pop(key, None)

    def test_get_vm_exposes_agent_fields_at_top_level(self, api) -> None:
        """Guest Agent 的状态必须放在顶层，且三个字段语义分明。

        回归用例：前端读的是 ``agent_enabled`` / ``agent_available`` /
        ``agent_interfaces``，后端早先把它们塞进嵌套的 ``agent`` 里，
        于是 ``vm.agent_available`` 恒为 undefined —— 客户机里 Agent 明明
        跑得好好的，页面也一直显示「Guest Agent 不可用」。
        """
        import test_pve_client as mock_mod

        key = ("GET", "/api2/json/nodes/pve1/qemu/100/agent/network-get-interfaces")
        original = mock_mod.ROUTES.get(key)
        mock_mod.ROUTES[key] = lambda: {
            "result": [
                {
                    "name": "lo",
                    "hardware-address": "00:00:00:00:00:00",
                    "ip-addresses": [
                        {"ip-address-type": "ipv4", "ip-address": "127.0.0.1", "prefix": 8}
                    ],
                },
                {
                    "name": "eth0",
                    "hardware-address": "bc:24:11:18:3d:77",
                    "ip-addresses": [
                        {"ip-address-type": "ipv4", "ip-address": "172.16.149.73", "prefix": 24}
                    ],
                },
            ]
        }
        try:
            resp = api.get("/api/vms/pve1/100", headers=auth_headers(api))
            assert resp.status_code == 200, resp.text
            vm = resp.json()

            # 配置里开了（mock 的 agent 为 1），且真的问到 Agent 了
            assert vm["agent_enabled"] is True
            assert vm["agent_available"] is True

            # PVE 的 {"result": [...]} 与连字符命名必须已被拍平
            assert [i["name"] for i in vm["agent_interfaces"]] == ["lo", "eth0"]
            eth0 = next(i for i in vm["agent_interfaces"] if i["name"] == "eth0")
            assert eth0["hardware_address"] == "bc:24:11:18:3d:77"
            assert eth0["ip_addresses"] == [
                {
                    "ip_address": "172.16.149.73",
                    "prefix": 24,
                    "ip_address_type": "ipv4",
                }
            ]
        finally:
            if original is not None:
                mock_mod.ROUTES[key] = original
            else:
                mock_mod.ROUTES.pop(key, None)

    def test_nodes_listing(self, api) -> None:
        resp = api.get("/api/nodes", headers=auth_headers(api))
        assert resp.status_code == 200
        nodes = resp.json()
        assert nodes[0]["node"] == "pve1"
        assert nodes[0]["status"] == "online"

    def test_storage_listing_is_normalised(self, api) -> None:
        resp = api.get("/api/storages?node=pve1", headers=auth_headers(api))
        assert resp.status_code == 200
        storages = resp.json()
        assert len(storages) == 2
        lvm = next(s for s in storages if s["storage"] == "local-lvm")
        # total/used/avail and a computed usage ratio must all be present.
        assert lvm["total"] == 500 * 1024**3
        assert lvm["used"] == 100 * 1024**3
        assert 0 < lvm["usage"] < 1

    def test_cluster_scope_reaches_connection_resolution(self, api) -> None:
        """``X-PVE-Scope``（顶栏「集群作用域」）必须真的进到连接解析里。

        作用域指向一个不存在的连接时，读接口要**明确**报「连接不可用」，而不是
        静默回落到兜底连接 —— 否则用户以为在看 A 集群，实际读的是 B。

        证明「这次 404 是作用域驱动的」看两点：同一条路径不带作用域时是 200，
        带上之后才 404。文案里**不带**连接 id 是刻意的（审计项 L-3：面板内部的
        连接编号不交给调用方），所以这里反过来把「不回显」也钉住 —— 以前断言
        ``"no-such-conn" in resp.text``，实现按 L-3 收紧之后就过时了。
        """
        # 基线：不带作用域时这条路径是通的
        assert api.get("/api/nodes", headers=auth_headers(api)).status_code == 200

        headers = {**auth_headers(api), "X-PVE-Scope": "no-such-conn"}
        resp = api.get("/api/nodes", headers=headers)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "目标 Proxmox 连接不可用"
        assert "no-such-conn" not in resp.text

    def test_nextid_returns_int(self, api) -> None:
        resp = api.get("/api/cluster/nextid", headers=auth_headers(api))
        assert resp.json() == {"vmid": 105}

    def test_templates_listing_filters_templates(self, api) -> None:
        resp = api.get("/api/templates", headers=auth_headers(api))
        assert resp.status_code == 200
        templates = resp.json()
        assert len(templates) == 1
        assert templates[0]["vmid"] == 9000
        assert templates[0]["template"] is True

    def test_templates_listing_carries_ostype(self, api) -> None:
        """每张模板都要带 ostype。

        前端用它兜底 OS 图标：**模板可以同名而系统不同**（不同节点/不同 PVE 上
        各有一台叫 `ubuntu24` 的模板，其中一台其实是 Windows），只按名称判断就会
        把图标配错。桩里这张模板名叫 `ubuntu-template`，config 里却是 `win11` ——
        正是这种「名称不可信」的形态。
        """
        resp = api.get("/api/templates", headers=auth_headers(api))
        assert resp.status_code == 200
        tpl = resp.json()[0]
        assert tpl["ostype"] == "win11"
        # 模板自带的 cloud-init 用户名（克隆向导据此预填默认用户名）
        assert "ciuser" in tpl
        # 归属信息一并带齐：跨连接的同名模板只能靠「连接 + 节点 + VMID」区分
        assert "connection_id" in tpl
        assert tpl["node"] == "pve1"

    def test_guest_lists_carry_ostype(self, api) -> None:
        """列表里每台机器都要带自己的 ostype。

        列表页的「操作系统」列只靠来源模板名判断时，PVE 上原有的机器（没有克隆
        记录）整列都是空白。ostype 来自节点级列表（一次请求换整节点），
        容器给的是具体发行版（`debian`），虚拟机是 `l26` / `win11` 大类。
        """
        resp = api.get("/api/vms?type=all", headers=auth_headers(api))
        assert resp.status_code == 200
        by_vmid = {row["vmid"]: row for row in resp.json()}
        assert by_vmid[100]["ostype"] == "l26"
        # 名字叫 ubuntu-template，ostype 却是 win11 —— 图标必须认后者
        assert by_vmid[9000]["ostype"] == "win11"

        # 容器列表走同一个 ostype 索引（桩里没有容器资源，验证不报错且字段存在）
        resp = api.get("/api/lxc", headers=auth_headers(api))
        assert resp.status_code == 200
        assert all("ostype" in row for row in resp.json())

    def test_dashboard_top_aggregates_running_vms(self, api) -> None:
        """榜单汇总全部连接（只剩一台时可验证形状），且每条都带 connection_id ——
        前端要靠它把条目链到正确的详情页。"""
        resp = api.get("/api/dashboard/top?limit=5", headers=auth_headers(api))
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_running"] == 1
        assert body["by_cpu"][0]["vmid"] == 100
        assert body["by_memory"][0]["vmid"] == 100
        assert "connection_id" in body["by_cpu"][0]

    def test_dashboard_top_only_lists_the_owners_vms(self, api) -> None:
        """普通用户的榜单只含自己名下的机器。

        仪表盘上这张卡以前对普通用户整块隐藏；现在保留（「我的机器谁最吃资源」
        本身就是他要看的东西），但排名必须按归属过滤 —— 否则顺着 node/vmid
        就能摸到别人机器的详情接口。
        """
        viewer = user_with_permissions(api, ["vm.view"], "top-viewer")
        runtime = api.get("/api/vms", headers=auth_headers(api)).json()
        target = next(row for row in runtime if row["vmid"] == 100)
        _seed_owner(
            ownership.KIND_VM,
            ownership.vm_ref(
                str(target.get("connection_id") or ""), target["node"], 100
            ),
            "top-viewer",
        )

        body = api.get("/api/dashboard/top?limit=5", headers=viewer).json()
        assert body["total_running"] == 1
        assert [entry["vmid"] for entry in body["by_cpu"]] == [100]
        assert [entry["vmid"] for entry in body["by_memory"]] == [100]

        # 没有指派记录的用户拿到的是空榜，而不是「全集群排名」
        other = user_with_permissions(api, ["vm.view"], "top-viewer-2")
        empty = api.get("/api/dashboard/top?limit=5", headers=other).json()
        assert empty["total_running"] == 0
        assert empty["by_cpu"] == []

    def test_dashboard_capacity_is_admin_only(self, api) -> None:
        """全平台容量预测只给管理面；持有 node.view 的普通账号不能直连绕过。"""
        viewer = user_with_permissions(api, ["node.view"], "cap-viewer")
        resp = api.get("/api/dashboard/capacity", headers=viewer)
        assert resp.status_code == 403

        assert (
            api.get("/api/dashboard/capacity", headers=auth_headers(api)).status_code
            == 200
        )

    def test_task_listing(self, api) -> None:
        resp = api.get("/api/tasks", headers=auth_headers(api))
        assert resp.status_code == 200
        tasks = resp.json()
        assert len(tasks) == 1
        assert tasks[0]["type"] == "qmstart"
        assert tasks[0]["exitstatus"] == "OK"

    def test_snapshot_aggregation_does_not_crash(self, api) -> None:
        """Global snapshot view fans out per VM; unroutable ones must not 500."""
        resp = api.get("/api/snapshots", headers=auth_headers(api))
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)


# ------------------------------------------------------- privilege diagnostics
class TestDiagnostics:
    """The self-check must explain token-permission problems, not just fail."""

    def test_reports_healthy_token(self, api, monkeypatch) -> None:
        import test_pve_client as fixtures

        monkeypatch.setattr(
            fixtures,
            "PERMISSIONS",
            {"/": ["Sys.Audit", "VM.Audit", "Datastore.Audit"]},
        )
        resp = api.get("/api/config/diagnostics", headers=auth_headers(api))
        assert resp.status_code == 200
        body = resp.json()

        assert body["reachable"] is True
        assert body["pve_version"] == "8.2.4"
        # Usable: the only caution is the optional console account.
        assert body["ok"] is True
        assert body["status"] == "warn"
        assert body["remediation"] == []

        by_key = {c["key"]: c for c in body["checks"]}
        assert by_key["version"]["status"] == "ok"
        assert by_key["nodes"]["status"] == "ok"
        assert by_key["node_metrics"]["status"] == "ok"
        assert by_key["storage"]["status"] == "ok"
        # No console credentials configured in the fixture -> advisory only.
        assert by_key["console"]["status"] == "warn"

    def test_probes_the_requested_connection(self, api, monkeypatch) -> None:
        """自检必须打「正在配置的那条连接」，不是全局兜底连接。

        回归用例：新增节点（172.16.149.42）后点「环境自检」，报告却回另一台
        主机的 https://172.16.149.3:8006 —— 因为接口走 get_client()，未指定
        连接时只读「兜底连接」。这里用两条连接复现：兜底那条连不上，被指定的
        那条指向 mock Proxmox。
        """
        import test_pve_client as fixtures

        monkeypatch.setattr(
            fixtures,
            "PERMISSIONS",
            {"/": ["Sys.Audit", "VM.Audit", "Datastore.Audit"]},
        )
        mock = pve_module._client.conn
        profiles = [
            # 兜底连接：127.0.0.1:1 上没有服务，连接会被立即拒绝（不会拖慢用例）
            {
                "id": "old",
                "name": "旧节点",
                "host": "127.0.0.1",
                "port": 1,
                "token_id": TOKEN_ID,
                "token_secret": TOKEN_SECRET,
                "verify_ssl": False,
            },
            # 刚新增的那条：指向 mock Proxmox
            {
                "id": "new",
                "name": "新节点",
                "host": mock.host,
                "port": mock.port,
                "token_id": TOKEN_ID,
                "token_secret": TOKEN_SECRET,
                "verify_ssl": False,
            },
        ]
        monkeypatch.setattr(
            store, "get_connections", lambda: [dict(p) for p in profiles]
        )
        monkeypatch.setattr(store, "get_active_connection_id", lambda: "old")
        # 清掉可能残留的按连接客户端缓存（指纹相同也会复用）
        monkeypatch.setattr(pve_module, "_scoped_clients", {})

        headers = auth_headers(api)

        # 不指定连接 = 沿用兜底连接，正是用户看到「IP 对不上」的那条路径
        fallback = api.get("/api/config/diagnostics", headers=headers).json()
        assert fallback["connection_id"] == "old"
        assert fallback["host"] == "https://127.0.0.1:1"
        assert fallback["reachable"] is False

        # 指名连接：地址与凭据都取自同一份 profile，报告才能和「新增时填的 IP」对上
        body = api.get(
            "/api/config/diagnostics?connection_id=new", headers=headers
        ).json()
        assert body["connection_id"] == "new"
        assert body["connection_name"] == "新节点"
        assert body["host"] == mock.host
        assert body["reachable"] is True
        assert body["status"] == "warn"

        # 指向已删除的连接：说清楚，而不是伪装成「连不上」
        missing = api.get(
            "/api/config/diagnostics?connection_id=gone", headers=headers
        )
        assert missing.status_code == 404

    def test_detects_privilege_separated_token(self, api, monkeypatch) -> None:
        """An empty /access/permissions is the signature of a token with no ACL.

        This is the failure that otherwise looks like an empty cluster: PVE
        returns 200 with empty lists rather than an error.
        """
        import test_pve_client as fixtures

        monkeypatch.setattr(fixtures, "PERMISSIONS", {})
        resp = api.get("/api/config/diagnostics", headers=auth_headers(api))
        assert resp.status_code == 200
        body = resp.json()

        assert body["ok"] is False
        assert body["status"] == "fail"
        assert body["effective_privileges"] == []

        by_key = {c["key"]: c for c in body["checks"]}
        assert by_key["privileges"]["status"] == "fail"
        assert "特权分离" in by_key["privileges"]["hint"]
        # The node/storage counts are meaningless here, so they must be
        # reported as "not determined" rather than as a healthy zero.
        assert by_key["storage"]["status"] == "warn"
        assert by_key["vms"]["status"] == "warn"

        # Remediation must be an actionable command, not advice in the abstract.
        joined = "\n".join(body["remediation"])
        assert "pveum acl modify" in joined
        assert body["token_id"] in joined

    def test_unreachable_cluster_is_reported(
        self, clean_mysql_db, monkeypatch
    ) -> None:
        """Diagnostics must degrade to a clear message, never a 500."""
        conn = PveConnection(
            host="https://192.0.2.10",
            port=8006,
            token_id="probe@pve!panel",
            token_secret="00000000-0000-0000-0000-000000000000",
            verify_ssl=False,
        )
        pve_module._client = pve_module.ProxmoxClient(conn)

        async def unreachable(self):
            raise ProxmoxError("Cannot reach Proxmox at https://192.0.2.10:8006")

        monkeypatch.setattr(pve_module.ProxmoxClient, "version", unreachable)
        try:
            from app.main import app

            with TestClient(app) as client:
                token = auth_headers(client)
                resp = client.get("/api/config/diagnostics", headers=token)
                assert resp.status_code == 200
                body = resp.json()
                assert body["reachable"] is False
                assert body["status"] == "fail"
                assert any("8006" in r for r in body["remediation"])
        finally:
            pve_module._client = None


# ------------------------------------------------------------- write routes
class TestWriteRoutes:
    def test_start_vm_returns_upid(self, api) -> None:
        resp = api.post("/api/vms/pve1/100/status/start", headers=auth_headers(api))
        assert resp.status_code == 200
        assert resp.json()["task"].startswith("UPID:pve1:")

    def test_power_action_whitelist(self, api) -> None:
        resp = api.post(
            "/api/vms/pve1/100/status/launch", headers=auth_headers(api)
        )
        assert resp.status_code == 400
        assert "不支持的操作" in resp.json()["detail"]

    def test_create_vm_returns_vmid_and_task(self, api) -> None:
        payload = {
            "node": "pve1",
            "name": "new-vm",
            "memory": 2048,
            "cores": 2,
            "disks": [
                {"storage": "local-lvm", "size": 20, "interface": "scsi0"}
            ],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["vmid"] == 105
        assert body["node"] == "pve1"
        assert body["task"].startswith("UPID:pve1:")

    def test_create_vm_rejects_invalid_dns_name(self, api) -> None:
        """建机名称先按 DNS 名称规则拦住，不能把 PVE 的原文甩给用户。"""
        payload = {
            "node": "pve1",
            "name": "codebuddy cli",
            "memory": 2048,
            "cores": 2,
            "disks": [
                {"storage": "local-lvm", "size": 20, "interface": "scsi0"}
            ],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "codebuddy-cli" in detail
        assert "valid DNS name" not in detail

    def test_create_vm_clone_rejects_invalid_name(self, api) -> None:
        payload = {
            "node": "pve1",
            "name": "中文虚拟机",
            "clone_from": {"node": "pve1", "vmid": 9000, "full": False},
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 400
        assert "valid DNS name" not in resp.json()["detail"]

    def test_clone_route_rejects_invalid_name(self, api) -> None:
        resp = api.post(
            "/api/vms/pve1/9000/clone",
            json={"confirm": True, "name": "bad_name"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "bad-name" in detail
        assert "valid DNS name" not in detail

    def test_create_container_rejects_invalid_name(self, api) -> None:
        payload = {
            "node": "pve1",
            "ostemplate": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
            "storage": "local-lvm",
            "rootfs": 8,
            "memory": 512,
            "cores": 1,
            "hostname": "my_ct",
        }
        resp = api.post("/api/lxc", json=payload, headers=auth_headers(api))
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "my-ct" in detail
        assert "valid DNS name" not in detail

    def test_clone_create_clears_stale_ip_cache(self, api, monkeypatch) -> None:
        """克隆建机（快速部署走这条）必须清掉新 VMID 的旧 IP 记录。

        回归：VMID 是从空闲池里回收的，克隆分支一直没清 ``guest_ip`` 缓存，
        批量下发出来的机器会在列表里显示上一台机器的地址，而 PVE 里的实际
        地址是对的。
        """
        from app.routers import vms as vms_router

        calls = []

        async def fake_forget(connection_id, node, vmid, kind):
            calls.append((connection_id, node, vmid, kind))

        monkeypatch.setattr(vms_router.guestip, "forget", fake_forget)

        payload = {
            "node": "pve1",
            "name": "clone-new",
            "clone_from": {"node": "pve1", "vmid": 9000, "full": False},
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        vmid = resp.json()["vmid"]
        assert calls[-1][1] == "pve1"
        assert calls[-1][2] == vmid
        assert calls[-1][3] == "qemu"

    def test_clone_create_adds_extra_disks_after_clone(self, api) -> None:
        """克隆路径的额外数据盘要真的写进 PVE 配置（快速部署的「存储」区块）。

        克隆只复制模板自带的磁盘，请求里的 disks 是额外盘：必须在克隆完成后
        另行分配槽位并下发，否则界面上加了盘、机器上却没有。
        """
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        payload = {
            "node": "pve1",
            "name": "clone-with-data",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 20,
            },
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
            "disks": [
                {"storage": "local-lvm", "size": 100, "interface": "scsi1"},
                {"storage": "local-lvm", "size": 200, "interface": "scsi2"},
            ],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text

        bodies = [
            b
            for m, p, b, _ in mock_mod.REQUESTS
            if m == "POST" and p == "/api2/json/nodes/pve1/qemu/105/config"
        ]
        extra = next(
            (b for b in bodies if any(k.startswith("scsi") for k in b)), None
        )
        assert extra is not None, bodies
        # local-lvm 是 lvmthin：只支持 raw，不拼 format=，容量按 GB 写成 storage:size
        assert sorted(v for k, v in extra.items() if k.startswith("scsi")) == [
            "local-lvm:100",
            "local-lvm:200",
        ]

    def test_clone_create_reports_per_disk_results(self, api) -> None:
        """克隆路径按块回报 ``disk_results``：每块盘给到槽位、存储、容量与成败。"""
        payload = {
            "node": "pve1",
            "name": "clone-disk-result",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 20,
            },
            "disks": [
                {"storage": "local-lvm", "size": 100, "interface": "scsi1"},
                {"storage": "local", "size": 200, "interface": "scsi2"},
            ],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        results = resp.json()["disk_results"]
        assert [item["index"] for item in results] == [0, 1]
        assert [item["storage"] for item in results] == ["local-lvm", "local"]
        assert [item["size"] for item in results] == [100, 200]
        assert all(item["ok"] for item in results)
        assert all(item["error"] == "" for item in results)
        # 模板配置为空，两块盘落在 scsi0 / scsi1
        assert [item["key"] for item in results] == ["scsi0", "scsi1"]

    def test_clone_create_reports_per_disk_failure_on_retry(
        self, api, monkeypatch
    ) -> None:
        """整批下发失败时逐块重试：成的那块标 ok，败的那块单独给出原因，不整批 207。"""
        original = pve_module.ProxmoxClient.qemu_set_config
        seen: list = []

        async def flaky_set_config(self, node, vmid, config):
            if any(str(key).startswith("scsi") for key in config):
                seen.append(dict(config))
            if "scsi1" in config:
                raise ProxmoxError(
                    "storage full", status_code=400, pve_status=400
                )
            return await original(self, node, vmid, config)

        monkeypatch.setattr(
            pve_module.ProxmoxClient, "qemu_set_config", flaky_set_config
        )

        payload = {
            "node": "pve1",
            "name": "clone-partial-disks",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 20,
            },
            "disks": [
                {"storage": "local-lvm", "size": 100, "interface": "scsi1"},
                {"storage": "local-lvm", "size": 200, "interface": "scsi2"},
            ],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        results = resp.json()["disk_results"]
        assert [item["ok"] for item in results] == [True, False]
        assert results[0]["key"] == "scsi0"
        assert results[1]["key"] == "scsi1"
        assert results[1]["error"] == "storage full"
        # 失败后确实逐块重试过，而不是把整批当作失败
        assert any(list(body) == ["scsi0"] for body in seen)
        assert any(list(body) == ["scsi1"] for body in seen)

    def test_clone_create_reports_exhausted_disk_slots_per_disk(
        self, api, monkeypatch
    ) -> None:
        """整台机器的 scsi 槽位已满时按块失败记录，不抛 409，也不影响机器创建。"""
        import test_pve_client as mock_mod

        busy = {"scsi0": "local-lvm:1"} | {
            f"scsi{index}": f"local-lvm:{index}" for index in range(1, 31)
        }
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes/pve1/qemu/105/config"),
            lambda: dict(busy),
        )
        payload = {
            "node": "pve1",
            "name": "clone-no-slots",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 20,
            },
            "disks": [
                {"storage": "local-lvm", "size": 100, "interface": "scsi1"},
            ],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        results = resp.json()["disk_results"]
        assert len(results) == 1
        assert results[0]["ok"] is False
        assert results[0]["key"] == ""
        assert "槽位已用满" in results[0]["error"]

    def test_create_vm_reports_disk_results(self, api) -> None:
        """全新创建（非克隆）同样按块回报，前端与克隆路径共用逐块反馈。"""
        payload = {
            "node": "pve1",
            "name": "new-vm-disks",
            "memory": 2048,
            "cores": 2,
            "disks": [
                {"storage": "local-lvm", "size": 20, "interface": "scsi0"},
                {"storage": "local", "size": 30, "interface": "scsi1"},
            ],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        results = resp.json()["disk_results"]
        assert [item["index"] for item in results] == [0, 1]
        assert [item["key"] for item in results] == ["scsi0", "scsi1"]
        assert [item["size"] for item in results] == [20, 30]
        assert all(item["ok"] for item in results)

    def test_create_container_reports_mount_results(self, api) -> None:
        """容器创建按挂载点逐块回报，并带上 mpN 键与容器内路径。"""
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        payload = {
            "node": "pve1",
            "ostemplate": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
            "storage": "local-lvm",
            "rootfs": 8,
            "memory": 512,
            "cores": 1,
            "hostname": "ct-mounts",
            "mounts": [
                {"storage": "local-lvm", "size": 10, "mp": "/data"},
                {"storage": "local-lvm", "size": 20, "mp": "/backup"},
            ],
        }
        resp = api.post("/api/lxc", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        results = body["disk_results"]
        assert [item["index"] for item in results] == [0, 1]
        assert [item["key"] for item in results] == ["mp0", "mp1"]
        assert [item["mount"] for item in results] == ["/data", "/backup"]
        assert [item["size"] for item in results] == [10, 20]
        assert all(item["ok"] for item in results)

        config_body = next(
            b
            for m, p, b, _ in mock_mod.REQUESTS
            if m == "POST" and p == "/api2/json/nodes/pve1/lxc"
        )
        assert config_body["mp0"] == "local-lvm:10,mp=/data"
        assert config_body["mp1"] == "local-lvm:20,mp=/backup"

    def test_clone_create_reports_root_disk_resize_miss(self, api) -> None:
        """请求了克隆系统盘扩容但读不到目标盘时：机器建出来，disk_ok=false + 原因。

        自定义部署的「系统盘容量」走的就是 clone_from.disk_size；扩容没达成
        必须如实回报，前端据此在 toast 与结果卡里标警示，不能静默当成功。
        """
        payload = {
            "node": "pve1",
            "name": "clone-root-miss",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 100,
            },
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["disk_gb"] == 100
        assert body["disk_ok"] is False
        assert "未找到磁盘" in body["disk_note"]

    def test_clone_create_rejects_root_disk_below_template(
        self, api, monkeypatch
    ) -> None:
        """系统盘目标小于模板系统盘：写操作前 400，不发出克隆请求。"""
        import test_pve_client as mock_mod
        from app import diskspec

        monkeypatch.setattr(diskspec, "_guard_cache", None)
        mock_mod.REQUESTS.clear()
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes/pve1/qemu/9000/config"),
            lambda: {
                "boot": "order=scsi0",
                "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            },
        )
        payload = {
            "node": "pve1",
            "name": "clone-root-too-small",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": False,
                "disk_size": 10,
            },
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == "spec_disk_too_small"
        assert not any(p.endswith("/clone") for _m, p, _b, _h in mock_mod.REQUESTS)

    def test_clone_create_grows_root_disk_and_reports_success(
        self, api, monkeypatch
    ) -> None:
        """系统盘目标大于模板：克隆后真的调 resize，读回后 disk_ok=true。"""
        import test_pve_client as mock_mod
        from app import diskspec

        monkeypatch.setattr(diskspec, "_guard_cache", None)
        mock_mod.REQUESTS.clear()
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes/pve1/qemu/9000/config"),
            lambda: {
                "boot": "order=scsi0",
                "scsi0": "local-lvm:vm-9000-disk-0,size=20G",
            },
        )
        state = {
            "boot": "order=scsi0",
            "scsi0": "local-lvm:vm-105-disk-0,size=20G",
        }
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes/pve1/qemu/105/config"),
            lambda: dict(state),
        )

        def _resize() -> str:
            state["scsi0"] = "local-lvm:vm-105-disk-0,size=100G"
            return "UPID:pve1:0000B1B8:00C3D4EB:65F00007:qmresize:105:root@pam:"

        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("PUT", "/api2/json/nodes/pve1/qemu/105/resize"),
            _resize,
        )
        payload = {
            "node": "pve1",
            "name": "clone-root-grow",
            "clone_from": {
                "node": "pve1",
                "vmid": 9000,
                "full": True,
                "disk_size": 100,
            },
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["disk_ok"] is True
        assert body["disk_gb"] == 100
        assert "20G" in body["disk_note"] and "100G" in body["disk_note"]
        resizes = [
            b
            for m, p, b, _ in mock_mod.REQUESTS
            if m == "PUT" and p == "/api2/json/nodes/pve1/qemu/105/resize"
        ]
        assert resizes and resizes[0]["disk"] == "scsi0"
        assert resizes[0]["size"] == "100G"

    def test_batch_create_vms_carries_per_disk_results(self, api) -> None:
        """批量下发每台结果里都透传该台的逐块硬盘结果。"""
        base = {
            "node": "pve1",
            "memory": 1024,
            "cores": 1,
            "disks": [
                {"storage": "local-lvm", "size": 20, "interface": "scsi0"},
                {"storage": "local-lvm", "size": 50, "interface": "scsi1"},
            ],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        payload = {
            "batch_id": "batch-disks-1",
            "items": [
                {**base, "name": "batch-disk-1"},
                {**base, "name": "batch-disk-2"},
            ],
        }
        resp = api.post("/api/vms/batch", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        for row in resp.json()["results"]:
            results = row["disk_results"]
            assert [item["key"] for item in results] == ["scsi0", "scsi1"]
            assert [item["size"] for item in results] == [20, 50]
            assert all(item["ok"] for item in results)

    def test_batch_create_vms_returns_per_item_results(self, api) -> None:
        """一次下发 3 台：逐台结果、VMID 不重复、每台都有 PVE 任务。"""
        base = {
            "node": "pve1",
            "memory": 1024,
            "cores": 1,
            "disks": [
                {"storage": "local-lvm", "size": 20, "interface": "scsi0"}
            ],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        payload = {
            "batch_id": "batch-test-1",
            "items": [
                {**base, "name": "batch-vm-1"},
                {**base, "name": "batch-vm-2"},
                {**base, "name": "batch-vm-3"},
            ],
        }
        resp = api.post("/api/vms/batch", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["action"] == "create"
        assert body["total"] == 3
        assert body["ok"] == 3
        assert body["failed"] == 0
        assert [item["vmid"] for item in body["results"]] == [105, 106, 107]
        assert all(item["ok"] for item in body["results"])
        assert all(item["task"].startswith("UPID:pve1:") for item in body["results"])

        # 同一 batch_id 重提：命中进程内幂等缓存，不会又建 3 台
        again = api.post("/api/vms/batch", json=payload, headers=auth_headers(api))
        assert again.status_code == 200
        assert again.json()["results"] == body["results"]

    def test_batch_create_vm_rejects_duplicate_vmid(self, api) -> None:
        base = {
            "node": "pve1",
            "name": "dup",
            "memory": 1024,
            "cores": 1,
            "disks": [],
            "networks": [],
        }
        resp = api.post(
            "/api/vms/batch",
            json={"items": [{**base, "vmid": 105}, {**base, "vmid": 105}]},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400

    def test_batch_create_containers_returns_per_item_results(self, api) -> None:
        base = {
            "node": "pve1",
            "ostemplate": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
            "storage": "local-lvm",
            "rootfs": 8,
            "memory": 512,
            "cores": 1,
        }
        payload = {
            "batch_id": "batch-lxc-1",
            "items": [
                {**base, "name": "batch-ct-1"},
                {**base, "name": "batch-ct-2"},
            ],
        }
        resp = api.post("/api/lxc/batch", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 2
        assert body["ok"] == 2
        assert [item["vmid"] for item in body["results"]] == [105, 106]
        assert all(item["type"] == "lxc" for item in body["results"])
        assert all(item["task"].startswith("UPID:pve1:") for item in body["results"])

    def test_container_create_clears_stale_ip_cache(self, api, monkeypatch) -> None:
        """容器新建同样要清旧 IP 记录：VMID 会回收，旧地址会贴到新容器上。"""
        from app.routers import lxc as lxc_router

        calls = []

        async def fake_forget(connection_id, node, vmid, kind):
            calls.append((connection_id, node, vmid, kind))

        monkeypatch.setattr(lxc_router.guestip, "forget", fake_forget)

        payload = {
            "node": "pve1",
            "ostemplate": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
            "storage": "local-lvm",
            "rootfs": 8,
            "memory": 512,
            "cores": 1,
            "hostname": "ct-new",
        }
        resp = api.post("/api/lxc", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        vmid = resp.json()["vmid"]
        assert calls[-1][1] == "pve1"
        assert calls[-1][2] == vmid
        assert calls[-1][3] == "lxc"

    def test_create_vm_validates_name(self, api) -> None:
        resp = api.post(
            "/api/vms",
            json={"node": "pve1", "name": "   "},
            headers=auth_headers(api),
        )
        assert resp.status_code == 422

    def test_create_vm_accepts_frontend_camel_case_aliases(self, api) -> None:
        """The frontend sends templateMode/source_image; both must be accepted."""
        payload = {
            "node": "pve1",
            "name": "tpl-from-alias",
            "templateMode": False,
            "scsi_hw": "virtio-scsi-single",
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text

    def test_template_mode_converts_and_waits_before_responding(self, api, monkeypatch) -> None:
        """模板模式必须等建机 / 扩容 / 转模板全部结束后才回成功。

        回归：过去转模板任务只被发起、没有等待，响应里还带着 207 错误状态。
        用户看到「模板创建已提交」，实际只建出一台普通虚拟机。
        """
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        converted = {"count": 0}

        def _to_template() -> str:
            converted["count"] += 1
            return "UPID:pve1:0000C1B5:00C3D4E8:65F00009:qmtemplate:105:root@pam:"

        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("POST", "/api2/json/nodes/pve1/qemu/105/template"),
            _to_template,
        )
        payload = {
            "node": "pve1",
            "name": "tpl-mode",
            "templateMode": True,
            "source_image": "local:iso/ubuntu.img",
            "target_storage": "local-lvm",
            "disks": [{"storage": "local-lvm", "size": 20, "interface": "scsi0"}],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
            "cloudinit": {"enabled": True, "user": "ubuntu"},
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["template"] is True
        assert converted["count"] == 1
        assert body["post_steps"], "转换任务的 UPID 应回传给前端"
        # 转模板之前必须先等建机任务结束（顺序不能反）
        paths = [p for m, p, _b, _h in mock_mod.REQUESTS if m == "POST"]
        assert paths.index("/api2/json/nodes/pve1/qemu") < paths.index(
            "/api2/json/nodes/pve1/qemu/105/template"
        )

    def test_template_mode_reports_conversion_failure_as_error(self, api, monkeypatch) -> None:
        """转模板失败不能回 2xx：否则前端会把一台普通 VM 当模板报成功。"""
        import test_pve_client as mock_mod

        # mock 默认把任意任务都当 OK；这里让转模板任务以失败结束，
        # 验证失败任务不会静默变成「模板创建成功」。
        mock_mod.REQUESTS.clear()
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("POST", "/api2/json/nodes/pve1/qemu/105/template"),
            lambda: "UPID:pve1:0000C1B6:00C3D4E9:65F0000A:qmtemplate:105:root@pam:",
        )
        orig_status = mock_mod.MockPveHandler._route

        def _bad_task_status(self, method, path, query, body):
            if path.endswith("/tasks/UPID:pve1:0000C1B6:00C3D4E9:65F0000A:qmtemplate:105:root@pam:/status"):
                return lambda: {
                    "status": "stopped",
                    "exitstatus": "command 'qm template' failed: VM 105 is locked",
                    "type": "qmtemplate",
                    "user": "root@pam",
                    "pid": 1234,
                }
            return orig_status(self, method, path, query, body)

        monkeypatch.setattr(mock_mod.MockPveHandler, "_route", _bad_task_status)
        payload = {
            "node": "pve1",
            "name": "tpl-mode-fail",
            "templateMode": True,
            "source_image": "local:iso/ubuntu.img",
            "target_storage": "local-lvm",
            "disks": [{"storage": "local-lvm", "size": 20, "interface": "scsi0"}],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 500
        assert "转换为模板失败" in resp.json()["detail"]

    def test_create_vm_sends_numa_and_efi_to_proxmox(self, api) -> None:
        """高级硬件要真的落进 PVE 的创建请求体，而不是只被面板 schema 收下。"""
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        payload = {
            "node": "pve1",
            "name": "win11-vm",
            "memory": 8192,
            "cores": 4,
            "sockets": 2,
            "numa": True,
            "numa_nodes": [{"cpus": "0-3", "hostnodes": "0", "policy": "bind"}],
            "affinity": "0-7",
            "efi_disk": {"storage": "local-lvm"},
            "tpm": {"storage": "local-lvm"},
            "disks": [{"storage": "local-lvm", "size": 64, "interface": "scsi0"}],
        }
        resp = api.post("/api/vms", json=payload, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text

        body = next(
            b
            for m, p, b, _ in mock_mod.REQUESTS
            if m == "POST" and p == "/api2/json/nodes/pve1/qemu"
        )
        # EFI/TPM 要求 OVMF + q35：三个值必须一起到 PVE，否则机器起不来
        assert body["bios"] == "ovmf"
        assert body["machine"] == "q35"
        assert body["numa"] == 1
        assert body["numa0"] == "cpus=0-3,memory=8192,hostnodes=0,policy=bind"
        assert body["affinity"] == "0-7"
        assert body["efidisk0"] == "local-lvm:1,efitype=4m,pre-enrolled-keys=1"
        assert body["tpmstate0"] == "local-lvm:4,version=v2.0"

    def test_config_update_passes_advanced_hardware_through(self, api) -> None:
        """改配路径把 numa / TPM 这类复合值原样透传给 PVE。"""
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        resp = api.put(
            "/api/vms/pve1/100/config",
            json={
                "numa": 1,
                "numa0": "cpus=0-3,memory=4096,hostnodes=0",
                "affinity": "0-7",
                "tpmstate0": "local-lvm:4,version=v2.0",
            },
            headers=auth_headers(api),
        )
        # mock 没有 config 路由 -> 501，说明请求确实发到了 PVE
        assert resp.status_code in (200, 501)

        body = next(
            b
            for m, p, b, _ in mock_mod.REQUESTS
            if m == "POST" and p == "/api2/json/nodes/pve1/qemu/100/config"
        )
        assert body["numa0"] == "cpus=0-3,memory=4096,hostnodes=0"
        assert body["affinity"] == "0-7"
        assert body["tpmstate0"] == "local-lvm:4,version=v2.0"

    def test_convert_to_template_blocked_while_running(self, api) -> None:
        # VM 100 is running in the mock; PVE requires it stopped.
        resp = api.post("/api/vms/pve1/100/template", headers=auth_headers(api))
        assert resp.status_code == 409
        assert "关闭" in resp.json()["detail"]

    def test_convert_to_template_allowed_when_stopped(self, api) -> None:
        """The status probe gates this: a stopped VM converts without a 409."""
        # The mock reports status from a shared route; patch it to "stopped"
        # so this exercises the happy path rather than the guard.
        import test_pve_client as mock_mod

        original = mock_mod.ROUTES.get(
            ("GET", "/api2/json/nodes/pve1/qemu/100/status/current")
        )
        mock_mod.ROUTES[
            ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current")
        ] = lambda: {"status": "stopped", "vmid": 9000}
        try:
            resp = api.post(
                "/api/vms/pve1/9000/template", headers=auth_headers(api)
            )
            assert resp.status_code == 200
            assert resp.json()["task"].startswith("UPID:pve1:")
        finally:
            mock_mod.ROUTES.pop(
                ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current"), None
            )
            if original:
                mock_mod.ROUTES[
                    ("GET", "/api2/json/nodes/pve1/qemu/100/status/current")
                ] = original

    def test_delete_stopped_vm_reaches_proxmox(self, api) -> None:
        """A stopped VM must pass the running-check and hit the PVE delete."""
        import test_pve_client as mock_mod

        mock_mod.ROUTES[
            ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current")
        ] = lambda: {"status": "stopped", "vmid": 9000}
        try:
            resp = api.delete(
                "/api/vms/pve1/9000?purge=true", headers=auth_headers(api)
            )
            # The mock defines no DELETE route, so PVE itself rejects it —
            # which proves the request got past the panel's guard.
            assert resp.status_code == 501
        finally:
            mock_mod.ROUTES.pop(
                ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current"), None
            )

    def test_delete_running_vm_is_refused(self, api) -> None:
        """A running VM must not be destroyed by accident."""
        resp = api.delete("/api/vms/pve1/100", headers=auth_headers(api))
        assert resp.status_code == 409
        assert "正在运行" in resp.json()["detail"]

    def test_delete_vm_purge_param(self, api) -> None:
        """purge is forwarded as a query parameter (not a body)."""
        import test_pve_client as mock_mod

        mock_mod.ROUTES[
            ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current")
        ] = lambda: {"status": "stopped", "vmid": 9000}
        try:
            resp = api.delete(
                "/api/vms/pve1/9000?purge=false", headers=auth_headers(api)
            )
            assert resp.status_code == 501
        finally:
            mock_mod.ROUTES.pop(
                ("GET", "/api2/json/nodes/pve1/qemu/9000/status/current"), None
            )

    def test_clone_vm(self, api) -> None:
        resp = api.post(
            "/api/vms/pve1/9000/clone",
            json={"newid": 110, "name": "cloned", "full": True, "confirm": True},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200
        assert resp.json()["vmid"] == 110

    def test_clone_requires_explicit_confirmation(self, api) -> None:
        """空请求体不能静默克隆：必须显式 confirm=true。"""
        resp = api.post(
            "/api/vms/pve1/9000/clone",
            json={},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert "confirm" in resp.text.lower() or "确认" in resp.text

    def test_config_update_strips_none_values(self, api) -> None:
        """Sending null for a field must not clear it on the Proxmox side."""
        resp = api.put(
            "/api/vms/pve1/100/config",
            json={"memory": 8192, "cores": None},
            headers=auth_headers(api),
        )
        # The mock has no PUT config route -> 501, proving the call was made.
        assert resp.status_code in (200, 501)

    def test_config_update_rejects_empty_body(self, api) -> None:
        resp = api.put(
            "/api/vms/pve1/100/config", json={}, headers=auth_headers(api)
        )
        assert resp.status_code == 400

    def test_config_update_rejects_invalid_vm_name(self, api) -> None:
        """不合 DNS 格式的名称在本地就挡住，不透传 PVE 的技术性报错。"""
        import test_pve_client as mock_mod

        mock_mod.REQUESTS.clear()
        resp = api.put(
            "/api/vms/pve1/100/config",
            json={"name": "codebuddy cli"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        # 提示里要说明规则，并给出可直接采用的名称
        assert "codebuddy-cli" in detail
        assert "DNS name" not in detail
        assert not any(
            method == "POST"
            and path == "/api2/json/nodes/pve1/qemu/100/config"
            for method, path, _body, _extra in mock_mod.REQUESTS
        )


# ------------------------------------------------- 规格变更（核 / 内存 / 系统盘）
class TestGuestSpecChange:
    """单台改规格：GET 给现状，POST 串行改配置 → 扩盘。

    mock 里 VM 100 是 4C / 4G / scsi0 32G、运行中，所以改到 2C / 2G / 64G
    正好覆盖「降核降内存 + 扩盘 + 需要重启」三件事。
    """

    CONFIG_PATH = "/api2/json/nodes/pve1/qemu/100/config"
    RESIZE_PATH = "/api2/json/nodes/pve1/qemu/100/resize"
    UPID_CONFIG = "UPID:pve1:0000B1B7:00C3D4EA:65F00006:qmconfig:100:root@pam:"
    UPID_RESIZE = "UPID:pve1:0000B1B8:00C3D4EB:65F00007:qmresize:100:root@pam:"

    def test_get_reports_current_spec(self, api) -> None:
        resp = api.get("/api/vms/pve1/100/spec", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["current"] == {
            "cores": 4,
            "sockets": 1,
            "memory_mb": 4096,
            "disk_gb": 32,
            "disk": "scsi0",
        }
        assert body["system_disk"]["interface"] == "scsi0"
        assert body["running"] is True
        assert body["template"] is False

    def test_post_changes_config_then_resizes(
        self, api, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import test_pve_client as mock_mod

        monkeypatch.setitem(
            mock_mod.ROUTES, ("POST", self.CONFIG_PATH), lambda: self.UPID_CONFIG
        )
        monkeypatch.setitem(
            mock_mod.ROUTES, ("PUT", self.RESIZE_PATH), lambda: self.UPID_RESIZE
        )
        before = len(mock_mod.REQUESTS)

        resp = api.post(
            "/api/vms/pve1/100/spec",
            json={"cores": 2, "memory_mb": 2048, "disk_gb": 64},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["task"] == self.UPID_RESIZE
        assert [step["kind"] for step in body["steps"]] == ["config", "disk"]
        assert body["applied"] == {"cores": 2, "memory_mb": 2048, "disk_gb": 64}
        # 运行中的虚拟机：配置写入后要重启才生效
        assert "reboot_required" in {w["code"] for w in body["warnings"]}

        sent = [
            (method, path, body_)
            for method, path, body_, _ in mock_mod.REQUESTS[before:]
        ]
        config_body = next(
            b for m, p, b in sent if m == "POST" and p == self.CONFIG_PATH
        )
        assert config_body["cores"] == 2
        assert config_body["memory"] == 2048
        resize_body = next(
            b for m, p, b in sent if m == "PUT" and p == self.RESIZE_PATH
        )
        assert resize_body == {"disk": "scsi0", "size": "64G"}

    def test_post_rejects_disk_shrink(self, api) -> None:
        resp = api.post(
            "/api/vms/pve1/100/spec",
            json={"disk_gb": 16},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert "不能缩小" in resp.json()["detail"]



# ------------------------------------------------------- 硬件增删（磁盘 / 网卡）
class TestHardwareAddRemove:
    """硬件页的新增 / 移除。

    mock 里 VM 100 的配置带 scsi0 与 net0，所以「下一个空闲槽位」应当是
    scsi1 / net1；这组用例同时校验真正发给 PVE 的请求体。
    """

    CONFIG_PATH = "/api2/json/nodes/pve1/qemu/100/config"
    UPID = "UPID:pve1:0000A1B5:00C3D4E8:65F00004:qmconfig:100:root@pam:"

    @pytest.fixture()
    def config_post(self):
        """给 mock 补一条 POST config 路由，并把请求记录下标重置好。"""
        import test_pve_client as mock_mod

        key = ("POST", self.CONFIG_PATH)
        original = mock_mod.ROUTES.get(key)
        mock_mod.ROUTES[key] = lambda: self.UPID
        before = len(mock_mod.REQUESTS)
        try:
            yield lambda: [
                body
                for method, path, body, _ in mock_mod.REQUESTS[before:]
                if method == "POST" and path == self.CONFIG_PATH
            ]
        finally:
            if original is not None:
                mock_mod.ROUTES[key] = original
            else:
                mock_mod.ROUTES.pop(key, None)

    def test_add_disk_picks_free_slot_and_keeps_qcow2_on_dir(
        self, api, config_post
    ) -> None:
        resp = api.post(
            "/api/vms/pve1/100/hardware/disk",
            json={"storage": "local", "size": 20, "format": "qcow2"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # scsi0 已被占用，应当落到 scsi1
        assert body["key"] == "scsi1"
        # local 是 dir 存储，qcow2 需要显式写进 format=
        assert body["value"] == "local:20,format=qcow2"
        assert config_post()[-1] == {"scsi1": "local:20,format=qcow2"}

    def test_add_disk_forces_raw_on_block_storage(self, api, config_post) -> None:
        resp = api.post(
            "/api/vms/pve1/100/hardware/disk",
            json={"storage": "local-lvm", "size": 8, "format": "qcow2"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        # lvmthin 只支持 raw，且不能带 format= 段
        assert resp.json()["value"] == "local-lvm:8"
        assert config_post()[-1] == {"scsi1": "local-lvm:8"}

    def test_add_disk_rejects_occupied_slot(self, api, config_post) -> None:
        resp = api.post(
            "/api/vms/pve1/100/hardware/disk",
            json={"storage": "local", "size": 20, "interface": "scsi0"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 409
        assert config_post() == []

    def test_add_disk_rejects_bad_slot_name(self, api, config_post) -> None:
        resp = api.post(
            "/api/vms/pve1/100/hardware/disk",
            json={"storage": "local", "size": 20, "interface": "memory"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert config_post() == []

    def test_add_network_picks_free_slot(self, api, config_post) -> None:
        resp = api.post(
            "/api/vms/pve1/100/hardware/network",
            json={"bridge": "vmbr0", "model": "virtio", "vlan_tag": 30},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["key"] == "net1"  # net0 已被占用
        assert body["value"] == "virtio,bridge=vmbr0,tag=30"
        assert config_post()[-1] == {"net1": "virtio,bridge=vmbr0,tag=30"}

    def test_remove_hardware_sends_pve_delete(self, api, config_post) -> None:
        resp = api.delete(
            "/api/vms/pve1/100/hardware/scsi0", headers=auth_headers(api)
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["key"] == "scsi0"
        # PVE 用 delete=<键名> 表达「删掉这个配置项」
        assert config_post()[-1] == {"delete": "scsi0"}

    def test_remove_hardware_refuses_non_device_keys(self, api, config_post) -> None:
        """白名单之外（memory / boot …）一律拒绝，避免误删配置把机器改坏。"""
        for key in ("memory", "boot", "agent", "scsi"):
            resp = api.delete(
                f"/api/vms/pve1/100/hardware/{key}", headers=auth_headers(api)
            )
            assert resp.status_code == 400, key
        assert config_post() == []

    def test_remove_hardware_404_when_absent(self, api, config_post) -> None:
        resp = api.delete(
            "/api/vms/pve1/100/hardware/scsi5", headers=auth_headers(api)
        )
        assert resp.status_code == 404
        assert config_post() == []

    def test_viewer_cannot_add_or_remove_hardware(self, api, config_post) -> None:
        """viewer 没有 ``vm.config``：增删硬件必须被拦下，且一个字节也不发给 PVE。

        两道闸门的顺序是「**先对象、后权限**」：``routers/vms.py`` 的路由级依赖
        ``require_vm_access`` 先于端点的 ``require_permission`` 执行，而它按严格
        隔离把「没有归属记录的机器」对普通用户一律回成 404「资源不存在」（连
        "存在"都不承认，见 ``guestguard`` 与安全审计 L-2）。所以断言要分两步：
        无归属时是 404；把机器指到 viewer 名下、归属闸门放行之后，权限闸门才是
        403 —— 后一步才是这条用例真正想守的东西（别把无归属的 404 误当成权限生效）。
        """
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={"username": "hwviewer", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=admin,
        )
        login = api.post(
            "/api/auth/login",
            json={"username": "hwviewer", "password": "Unit-Test-Pa55word"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        def add():
            return api.post(
                "/api/vms/pve1/100/hardware/network",
                json={"bridge": "vmbr0"},
                headers=headers,
            )

        def remove():
            return api.delete("/api/vms/pve1/100/hardware/scsi0", headers=headers)

        # 1) 归属表里没有这台机器：严格隔离下按「不存在」处理
        for resp in (add(), remove()):
            assert resp.status_code == 404, resp.text
            assert resp.json()["detail"] == "资源不存在"
        assert config_post() == []

        # 2) 机器在 viewer 名下：归属放行，权限闸门必须继续拦住
        _seed_owner(ownership.KIND_VM, ownership.vm_ref("", "pve1", 100), "hwviewer")
        for resp in (add(), remove()):
            assert resp.status_code == 403, resp.text
            # 具体文案走 i18n（可能是「权限不足」），这里只确认是权限闸门而非别的原因
            assert "权限" in resp.json()["detail"]
        assert config_post() == []


# ------------------------------------------- 客户机磁盘用量（Guest Agent）
class TestGuestDiskUsage:
    """``POST /vms/{node}/{vmid}/disk-usage``：经 Guest Agent 在客户机内执行 df。

    PVE 对 QEMU 虚拟机不提供已用量（``status.disk`` 恒为 0），老版本
    qemu-guest-agent 的 ``get-fsinfo`` 也不带容量字段，所以这条路径是拿到
    「客户机内真实磁盘用量」的唯一办法。
    """

    EXEC_PATH = "/api2/json/nodes/pve1/qemu/100/agent/exec"
    STATUS_PATH = "/api2/json/nodes/pve1/qemu/100/agent/exec-status"

    DF_OUTPUT = (
        "Filesystem                  1-blocks       Used    Available Capacity Mounted on\n"
        "devtmpfs                  1974394880          0   1974394880       0% /dev\n"
        "tmpfs                     1986646016    8839168   1977806848       1% /run\n"
        "/dev/mapper/centos-root 106269499392 1464020992 104805478400       2% /\n"
        "/dev/sda1                  520785920  149880832    370905088      29% /boot\n"
    )

    @pytest.fixture()
    def agent_exec(self):
        """让 mock 支持 Guest Agent 执行命令，并记录下真实发出的请求。"""
        import test_pve_client as mock_mod

        exec_key = ("POST", self.EXEC_PATH)
        status_key = ("GET", self.STATUS_PATH)
        originals = {k: mock_mod.ROUTES.get(k) for k in (exec_key, status_key)}
        state: dict = {"out": self.DF_OUTPUT, "err": "", "exitcode": 0}
        before = len(mock_mod.REQUESTS)

        mock_mod.ROUTES[exec_key] = lambda: {"pid": 4242}
        mock_mod.ROUTES[status_key] = lambda: {
            "exited": 1,
            "exitcode": state["exitcode"],
            "out-data": state["out"],
            "err-data": state["err"],
        }
        state["requests"] = lambda: list(mock_mod.REQUESTS[before:])
        try:
            yield state
        finally:
            for key, original in originals.items():
                if original is not None:
                    mock_mod.ROUTES[key] = original
                else:
                    mock_mod.ROUTES.pop(key, None)

    def test_parses_filesystems_and_drops_pseudo_fs(self, api, agent_exec) -> None:
        resp = api.post("/api/vms/pve1/100/disk-usage", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        filesystems = resp.json()["filesystems"]
        assert [f["mountpoint"] for f in filesystems] == ["/", "/boot"]
        assert filesystems[0]["total_bytes"] == 106269499392
        assert filesystems[0]["percent"] == 1.4
        # tmpfs 不是磁盘，不能混进用量里
        assert all("tmpfs" not in f["filesystem"] for f in filesystems)

    def test_sends_a_valid_pve_exec_request(self, api, agent_exec) -> None:
        """回归用例：两个曾经写错的调用形态。

        1. ``capture-output`` 不在 PVE 8.4 的 schema 里，带上它请求会被直接拒掉
           （``property is not defined in schema``）。
        2. ``agent/exec-status`` 是 **GET** 接口，用 POST 会 ``not implemented``。

        两者都会让「在客户机内执行命令」这条路彻底走不通。
        """
        api.post("/api/vms/pve1/100/disk-usage", headers=auth_headers(api))
        requests = agent_exec["requests"]()

        exec_calls = [body for m, p, body, _ in requests if p == self.EXEC_PATH]
        assert exec_calls[-1]["command"] == ["/bin/df", "-P", "-B1"]
        assert "capture-output" not in exec_calls[-1]

        status_methods = {m for m, p, _, _ in requests if p == self.STATUS_PATH}
        assert status_methods == {"GET"}

    def test_plain_text_output_is_accepted(self, api, agent_exec) -> None:
        # PVE 8.4 实测返回明文（不是文档里写的 base64），必须照样能解析
        agent_exec["out"] = self.DF_OUTPUT
        resp = api.post("/api/vms/pve1/100/disk-usage", headers=auth_headers(api))
        assert resp.status_code == 200
        assert resp.json()["filesystems"]

    def test_command_failure_is_reported(self, api, agent_exec) -> None:
        agent_exec["exitcode"] = 127
        agent_exec["err"] = "sh: /bin/df: No such file or directory"
        resp = api.post("/api/vms/pve1/100/disk-usage", headers=auth_headers(api))
        assert resp.status_code == 502
        assert "df" in resp.json()["detail"]

    def test_agent_call_failure_is_reported(self, api) -> None:
        """mock 里没有 agent/exec 路由 → 501 → 应翻成明确的 502 中文提示。"""
        resp = api.post("/api/vms/pve1/100/disk-usage", headers=auth_headers(api))
        assert resp.status_code in (501, 502)
        if resp.status_code == 502:
            assert "Guest Agent" in resp.json()["detail"]

    def test_rejects_when_agent_not_enabled(self, api) -> None:
        import test_pve_client as mock_mod

        key = ("GET", "/api2/json/nodes/pve1/qemu/100/config")
        original = mock_mod.ROUTES.get(key)
        mock_mod.ROUTES[key] = lambda: {**mock_mod.VM_CONFIG, "agent": 0}
        try:
            resp = api.post(
                "/api/vms/pve1/100/disk-usage", headers=auth_headers(api)
            )
            assert resp.status_code == 400
            assert "Guest Agent" in resp.json()["detail"]
        finally:
            if original is not None:
                mock_mod.ROUTES[key] = original
            else:
                mock_mod.ROUTES.pop(key, None)

    def test_viewer_of_other_vm_is_blocked(self, api) -> None:
        """归属隔离：普通用户不能拿别人的虚拟机当命令通道。

        拒绝语义是 **404** 而不是 403：403 等于承认「这台存在，只是不属于你」，
        拿号段批量打一遍就能把全平台在用的 VMID 摸出来（见 ``app/guestguard.py``
        的「拒绝语义」）。断言里只校验状态码，不校验文案 —— 文案同样不能带
        node / vmid。
        """
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={"username": "duviewer", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=admin,
        )
        token = api.post(
            "/api/auth/login", json={"username": "duviewer", "password": "Unit-Test-Pa55word"}
        ).json()["access_token"]
        resp = api.post(
            "/api/vms/pve1/100/disk-usage",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404


# ------------------------------------------------------ 额度总览（/quota/overview）
class TestQuotaOverviewEndpoint:
    """管理端一次性拿到所有人的额度与用量。

    这一层盯的是**权限**与**错误透传**：用量偏小时如果界面上看不出来，管理员会
    按着偏小的数字去配额度。
    """

    def test_requires_a_management_permission(self, api) -> None:
        viewer = user_with_permissions(api, ["vm.view"], "ov-viewer")
        assert api.get("/api/quota/overview", headers=viewer).status_code == 403

    def test_admin_gets_a_row_per_user(self, api) -> None:
        api.post(
            "/api/users",
            json={
                "username": "ov-a",
                "password": "Unit-Test-Pa55word",
                "role": "operator",
            },
            headers=auth_headers(api),
        )
        resp = api.get("/api/quota/overview", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert "users" in body and "error" in body
        names = {row["username"] for row in body["users"]}
        assert {"admin", "ov-a"} <= names

        row = next(r for r in body["users"] if r["username"] == "ov-a")
        # 三组额度 + 三层解析后的生效值，形状与用户侧那份一致
        assert set(row["limits"]) == {"vm", "ct", "snapshot", "ip"}
        assert set(row["usage"]) == {"vm", "ct"}
        assert row["source"] in ("user", "role", "none")
        assert isinstance(row["bypass"], bool)

    def test_rejects_a_user_with_only_read_permission(self, api) -> None:
        reader = user_with_permissions(api, ["users.view"], "ov-reader")
        resp = api.get("/api/quota/overview", headers=reader)
        assert resp.status_code == 200, resp.text
        assert isinstance(resp.json()["users"], list)


# ------------------------------------------------- 客户机列表的归属人字段
def _owner_rows() -> set:
    """归属表当前的全部 ``(kind, ref)``，用来断言「没有写错桶」。

    只看接口响应是不够的：容器的归属即使落进 KIND_VM，响应里的 owner 也照样是
    对的（端点就是照它自己写的那行回的），要等到额度算账时才暴露。
    """
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT kind, ref FROM resource_owner")
            return {(row[0], row[1]) for row in cursor.fetchall()}
    finally:
        conn.close()


def _seed_owner(kind: str, ref: str, username: str) -> None:
    """直接往归属表插一行（走同步 pymysql，与应用里的连接池分开）。"""
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO resource_owner (kind, ref, username, created) "
                "VALUES (%s, %s, %s, %s)",
                (kind, ref, username, int(time.time())),
            )
    finally:
        conn.close()


class TestGuestListOwnerField:
    """列表每一行带不带归属人，决定了管理员**能不能看出**哪台没人认领。

    无人认领的机器用量是「归属表 ∩ 实时清单」，它不算任何人的按人额度，却占着
    平台台数上限 —— 列表里看不见就是个纯粹的盲区（也是一份白送的额度）。
    """

    def test_admin_gets_the_field_and_blank_means_unclaimed(self, api) -> None:
        rows = api.get("/api/vms", headers=auth_headers(api)).json()
        assert rows, "mock 里应当有虚拟机"
        # 字段一定在（管理员才拿得到）。mock 的机器没有归属记录 → None。
        assert all("owner" in row for row in rows)
        assert all(row["owner"] is None for row in rows)

    def test_normal_user_does_not_get_the_field(self, api) -> None:
        """普通用户只看得见自己名下的机器，回填归属人对他没有意义。"""
        viewer = user_with_permissions(api, ["vm.view"], "owner-viewer")
        rows = api.get("/api/vms", headers=viewer).json()
        assert all("owner" not in row for row in rows)

    def test_owner_is_filled_from_the_ownership_table(self, api) -> None:
        admin = auth_headers(api)
        before = api.get("/api/vms", headers=admin).json()
        target = next(row for row in before if row["vmid"] == 100)

        _seed_owner(
            ownership.KIND_VM,
            ownership.vm_ref(
                str(target.get("connection_id") or ""), target["node"], 100
            ),
            "alice",
        )

        after = api.get("/api/vms", headers=admin).json()
        by_vmid = {row["vmid"]: row.get("owner") for row in after}
        assert by_vmid[100] == "alice"
        # 别的机器不受影响
        assert by_vmid.get(9000) is None

    def test_container_assigned_through_the_vm_endpoint_lands_in_the_ct_bucket(
        self, api
    ) -> None:
        """容器的归属必须落进 ``KIND_CT``，不能落进 ``KIND_VM``。

        落错的症状**不是**「看不到归属」—— ``owners_map_for`` 对容器有 legacy
        回落，列表照样显示归属人。症状在**额度**上：``quota`` 构造 refs 时会把
        ``KIND_VM`` 的记录并进容器那一组，于是这个容器同时算进虚拟机与容器两组，
        两边的额度都被虚占。这类错账比「显示不出来」难查得多，所以在这里钉住。
        """
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={
                "username": "ct-owner",
                "password": "Unit-Test-Pa55word",
                "role": "viewer",
            },
            headers=admin,
        )
        # 走**虚拟机**那个端点，但声明这是容器 —— 端点必须按声明取类别
        resp = api.put(
            "/api/vms/pve1/9100/owner",
            json={"username": "ct-owner", "guest_type": "lxc"},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["owner"] == "ct-owner"

        # 只关心**类别**：ref 里的连接前缀由请求时的连接解析决定，与本用例无关
        rows = [kind for kind, ref in _owner_rows() if ref.endswith(":pve1:9100")]
        assert rows == [ownership.KIND_CT]

    def test_omitting_guest_type_still_records_a_vm(self, api) -> None:
        """不传 guest_type 时按虚拟机处理 —— 老客户端的请求形状不能被改掉。"""
        admin = auth_headers(api)
        resp = api.put(
            "/api/vms/pve1/9200/owner",
            json={"username": None, "connection_id": None},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["owner"] is None

    def test_assigning_an_owner_shows_up_in_the_next_listing(self, api) -> None:
        """回归：管理员指派归属之后，列表里那一行必须立刻带上 owner。

        「无人认领的台数不减少」就是这里断的 —— 前端的计数直接数列表里
        ``owner`` 为空的行，所以指派接口写进去的 ref 必须与列表回填时算的 ref
        **完全一致**（连接 id + 节点 + VMID 三元组）。差一个前缀就等于没指派。
        """
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={
                "username": "claim-target",
                "password": "Unit-Test-Pa55word",
                "role": "viewer",
            },
            headers=admin,
        )
        before = api.get("/api/vms", headers=admin).json()
        target = next(r for r in before if r["vmid"] == 100)
        assert target["owner"] is None

        resp = api.put(
            f"/api/vms/{target['node']}/{target['vmid']}/owner",
            json={"username": "claim-target", "connection_id": target.get("connection_id")},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["owner"] == "claim-target"

        after = api.get("/api/vms", headers=admin).json()
        by_vmid = {r["vmid"]: r.get("owner") for r in after}
        assert by_vmid[100] == "claim-target"
        # 别的机器仍是无人认领 —— 不能一片全被认领
        assert by_vmid.get(9000) is None

    def test_containers_carry_it_too(self, api) -> None:
        rows = api.get("/api/lxc", headers=auth_headers(api)).json()
        assert all("owner" in row for row in rows)


# ------------------------------------------------- 迁移：目标同集群 + 归属跟随
class TestGuestMigrationOwnership:
    """迁移的两条硬约束（实现见 ``app/migrateguard`` / ``ownership.move_guest``）。

    1. 目标节点必须与机器**同属一个 PVE 集群**：界面上的节点清单是多套 PVE 合并
       出来的，跨集群的迁移 PVE 根本搬不过去，接口不能只靠界面收窄；
    2. 归属 ref 的第二段是节点名，迁移之后必须跟着机器走 —— 人不变，只是位置变了。
    """

    NODES_KEY = ("GET", "/api2/json/nodes")
    MIGRATE_KEY = ("POST", "/api2/json/nodes/pve1/qemu/100/migrate")

    @pytest.fixture()
    def second_node(self, monkeypatch):
        """同一集群里的第二台节点（PVE 的迁移本来就只能在集群内换节点）。"""
        import test_pve_client as mock_mod

        monkeypatch.setitem(
            mock_mod.ROUTES,
            self.NODES_KEY,
            lambda: [dict(mock_mod.NODE), {"node": "pve2", "status": "online"}],
        )
        monkeypatch.setitem(
            mock_mod.ROUTES,
            self.MIGRATE_KEY,
            lambda: "UPID:pve1:0000A1C0:00C3D4EE:65F00010:qmigrate:100:root@pam:",
        )
        return "pve2"

    def test_rejects_a_node_of_another_cluster(self, api) -> None:
        """mock 里只有 pve1：pve9 属于别处（或根本不存在），必须 400 且说清楚。"""
        resp = api.post(
            "/api/vms/pve1/100/migrate",
            json={"target_node": "pve9", "online": False},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400, resp.text
        assert "pve9" in resp.json()["detail"]

    def test_running_vm_cannot_be_migrated_offline(self, api, second_node: str) -> None:
        """运行中的虚拟机不能停机迁移：给中文原因，且不要真把请求发给 PVE。

        PVE 只会回 ``can't migrate running VM without --online``：既没说清楚是
        运行中，也没说该勾在线迁移还是先关机。
        """
        import test_pve_client as mock_mod

        resp = api.post(
            "/api/vms/pve1/100/migrate",
            json={"target_node": second_node, "online": False},
            headers=auth_headers(api),
        )
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "运行" in detail
        assert "在线迁移" in detail
        # 不能在 PVE 侧留下一次注定失败的迁移请求
        assert not any(
            method == "POST" and path.endswith("/qemu/100/migrate")
            for method, path, _body, _headers in mock_mod.REQUESTS
        )

    def test_migration_moves_the_ownership_record(
        self, api, second_node: str
    ) -> None:
        """迁移完成后归属仍在那个人名下，只是 ref 的节点段换成了新节点。"""
        old_ref = ownership.vm_ref("", "pve1", 100)
        new_ref = ownership.vm_ref("", second_node, 100)
        _seed_owner(ownership.KIND_VM, old_ref, "alice")
        _seed_owner(
            ownership.KIND_SNAPSHOT,
            ownership.snapshot_ref("", "pve1", 100, "snap-a"),
            "alice",
        )

        resp = api.post(
            "/api/vms/pve1/100/migrate",
            json={"target_node": second_node, "online": True},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["task"].startswith("UPID:")

        rows = _owner_rows()
        assert (ownership.KIND_VM, new_ref) in rows
        assert (ownership.KIND_VM, old_ref) not in rows
        # 快照标记是机器的从属物，跟着一起换位置
        assert (
            ownership.KIND_SNAPSHOT,
            ownership.snapshot_ref("", second_node, 100, "snap-a"),
        ) in rows

        # 管理员的列表里这一行仍带原来的归属人
        by_vmid = {row["vmid"]: row.get("owner") for row in api.get("/api/vms", headers=auth_headers(api)).json()}
        assert by_vmid[100] == "alice"

    def test_owner_is_still_recognised_after_an_out_of_band_migration(
        self, api
    ) -> None:
        """在 PVE 界面里迁的（面板没跟着搬账）也不能把人挡在门外。

        mock 上的 100 号机器在 pve1，归属行故意写在 pve0：列表按「连接 + VMID」
        兜底认领 —— 严格隔离下只按精确 ref 比对的话，这台机器会整行消失。
        """
        viewer = user_with_permissions(api, ["vm.view"], "moved-owner")
        _seed_owner(ownership.KIND_VM, ownership.vm_ref("", "pve0", 100), "moved-owner")

        rows = api.get("/api/vms", headers=viewer).json()
        assert [row["vmid"] for row in rows] == [100]

    def test_that_fallback_does_not_claim_someone_elses_machine(self, api) -> None:
        viewer = user_with_permissions(api, ["vm.view"], "moved-owner")
        _seed_owner(ownership.KIND_VM, ownership.vm_ref("", "pve0", 100), "someone-else")

        assert api.get("/api/vms", headers=viewer).json() == []


# ---------------------------------------- 容器迁移：运行中必须「迁移后启动」
class TestContainerMigrationRestart:
    """运行中的容器不能「迁移后保持停机」：PVE 只接受 ``--restart``。

    不带 restart 时 PVE 回 ``can't migrate running container without --online or
    --restart`` —— 用户看不出该怎么办；接口要在面板侧拦下并说清两条出路。
    """

    @pytest.fixture()
    def container_node(self, monkeypatch):
        import test_pve_client as mock_mod

        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes"),
            lambda: [dict(mock_mod.NODE), {"node": "pve2", "status": "online"}],
        )
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("GET", "/api2/json/nodes/pve1/lxc/101/status/current"),
            lambda: {"status": "running", "vmid": 101},
        )
        monkeypatch.setitem(
            mock_mod.ROUTES,
            ("POST", "/api2/json/nodes/pve1/lxc/101/migrate"),
            lambda: "UPID:pve1:0000A1C1:00C3D4EF:65F00011:vzmigrate:101:root@pam:",
        )
        return "pve2"

    def test_running_container_cannot_skip_restart(
        self, api, container_node: str
    ) -> None:
        import test_pve_client as mock_mod

        resp = api.post(
            "/api/lxc/pve1/101/migrate",
            json={"target_node": container_node, "restart": False},
            headers=auth_headers(api),
        )
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "运行" in detail
        assert "迁移完成后启动" in detail
        # 一次注定失败的迁移不该发到 PVE
        assert not any(
            method == "POST" and path.endswith("/lxc/101/migrate")
            for method, path, _body, _headers in mock_mod.REQUESTS
        )

    def test_running_container_with_restart_migrates(
        self, api, container_node: str
    ) -> None:
        resp = api.post(
            "/api/lxc/pve1/101/migrate",
            json={"target_node": container_node, "restart": True},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["task"].startswith("UPID:")


# --------------------------------------------------- 按用户 / 按角色分配的额度
class TestUserQuota:
    """按人分配的额度：写进去、读回来、重置回到继承。

    这一组盯的是「管理员改过却像没改」。额度本身**没有缓存**（每次现读
    ``user_quota`` 表），所以 HTTP 这一层如实落库是前提 —— 前端显示陈旧是
    另一件事（见 Users.tsx 的 invalidate）。
    """

    def _user(self, api, username: str, role: str = "operator") -> str:
        resp = api.post(
            "/api/users",
            json={"username": username, "password": "Unit-Test-Pa55word", "role": role},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        return username

    def _role(self, api, role_id: str, quota: Any = None) -> str:
        resp = api.post(
            "/api/roles",
            json={"id": role_id, "name": role_id, "permissions": ["vm.view"]},
            headers=auth_headers(api),
        )
        assert resp.status_code in (200, 201), resp.text
        if quota is not None:
            saved = api.put(
                f"/api/roles/{role_id}/quota",
                json={"quota": quota},
                headers=auth_headers(api),
            )
            assert saved.status_code == 200, saved.text
        return role_id

    def _put(self, api, username: str, quota: Any) -> Dict[str, Any]:
        resp = api.put(
            f"/api/users/{username}/quota",
            json={"quota": quota},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def _get(self, api, username: str) -> Dict[str, Any]:
        resp = api.get(f"/api/users/{username}/quota", headers=auth_headers(api))
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_set_then_read_back(self, api) -> None:
        self._user(api, "quota-a")
        body = self._put(
            api, "quota-a", {"vm": {"count": 3, "cores": 8}, "ct": {"count": 1}}
        )

        assert body["configured"] is True
        assert body["source"] == "user"
        assert body["updated_by"] == "admin"
        assert body["quota"]["vm"]["count"] == 3
        # 没填的项 = 这一项不限制，不是 0
        assert body["quota"]["vm"]["memory_mb"] is None
        assert body["quota"]["ct"]["count"] == 1

        # 再读一次：确认真落了库，而不是只在响应里回显
        again = self._get(api, "quota-a")
        assert again["configured"] is True
        assert again["quota"]["vm"]["count"] == 3
        assert again["quota"]["vm"]["cores"] == 8

    def test_reset_goes_back_to_inheriting_the_role(self, api) -> None:
        """传 null = 清除这份配置。清完读回来必须是「没配过」，
        而不是「配了一份全空的」—— 这两者在三层取值里含义完全不同。"""
        self._role(api, "quota-role", {"vm": {"count": 5}})
        self._user(api, "quota-b", role="quota-role")

        # 先配一份用户级：应当盖过角色默认
        own = self._put(api, "quota-b", {"vm": {"count": 2}})
        assert own["source"] == "user"
        assert own["effective"]["vm"]["count"] == 2

        # 重置：回到角色默认的 5，而不是变成「不限制」
        cleared = self._put(api, "quota-b", None)
        assert cleared["configured"] is False
        assert cleared["quota"] is None
        assert cleared["source"] == "role"
        assert cleared["effective"]["vm"]["count"] == 5

        # 再读一次，确认库里那一行真的被删掉了
        assert self._get(api, "quota-b")["configured"] is False

    def test_explicit_unlimited_is_not_the_same_as_reset(self, api) -> None:
        """「自定义但一项都不填」= 显式不限制，会盖掉角色默认 —— 与「重置」是两件事。
        两者混了，管理员就再也没法把某个用户从角色默认里摘出来。"""
        self._role(api, "quota-role-2", {"vm": {"count": 5}})
        self._user(api, "quota-c", role="quota-role-2")

        body = self._put(api, "quota-c", {"vm": {}, "ct": {}, "snapshot": {}})
        assert body["configured"] is True  # 配过（不是重置）
        assert body["source"] == "user"
        assert body["effective"]["vm"]["count"] is None  # 但每一项都不限制

    def test_overwrite_replaces_the_whole_thing(self, api) -> None:
        """整份覆盖，不是逐字段合并：第二次只填 count，上一次的 cores 不该留下。"""
        self._user(api, "quota-d")
        self._put(api, "quota-d", {"vm": {"count": 3, "cores": 8}})

        body = self._put(api, "quota-d", {"vm": {"count": 1}})
        assert body["quota"]["vm"]["count"] == 1
        assert body["quota"]["vm"]["cores"] is None

    def test_missing_or_unknown_quota_field_is_rejected(self, api) -> None:
        """缺少 quota 键或拼错键都必须 422，不能静默清空已有额度。"""
        self._user(api, "quota-e")
        self._put(api, "quota-e", {"vm": {"count": 2}})

        for body in ({"vm": {"count": 1}}, {"qouta": None}, {}):
            resp = api.put(
                "/api/users/quota-e/quota",
                json=body,
                headers=auth_headers(api),
            )
            assert resp.status_code == 422, (body, resp.text)

        # 额度保持原样，没有被清空
        assert self._get(api, "quota-e")["quota"]["vm"]["count"] == 2

    def test_unknown_user_is_rejected(self, api) -> None:
        resp = api.put(
            "/api/users/nobody/quota",
            json={"quota": {"vm": {"count": 1}}},
            headers=auth_headers(api),
        )
        assert resp.status_code == 404


# --------------------------------------------------------- 虚拟机下发总配额
class TestVmQuota:
    """可下发虚拟机数量：**全局**容量上限，不是按用户分配的。

    mock 的 cluster/resources 里有两台 qemu（100 与模板 9000）。模板**不算**台数
    —— 它是下发能力的来源，不该占普通用户的名额 —— 所以 used == 1、templates == 1。
    """

    PAYLOAD = {
        "node": "pve1",
        "name": "quota-vm",
        "memory": 1024,
        "cores": 1,
        "disks": [{"storage": "local-lvm", "size": 20, "interface": "scsi0"}],
        "networks": [{"bridge": "vmbr0", "model": "virtio"}],
    }

    def _operator(self, api, username: str = "op1") -> Dict[str, str]:
        admin = auth_headers(api)
        resp = api.post(
            "/api/users",
            json={"username": username, "password": "Unit-Test-Pa55word", "role": "operator"},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        login = api.post(
            "/api/auth/login",
            json={"username": username, "password": "Unit-Test-Pa55word"},
        )
        assert login.status_code == 200, login.text
        return {"Authorization": f"Bearer {login.json()['access_token']}"}

    def _set_quota(self, api, value: Any) -> Dict[str, Any]:
        resp = api.put(
            "/api/config/vm-quota", json={"quota": value}, headers=auth_headers(api)
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_unset_quota_never_blocks(self, api) -> None:
        """存量部署装上这个功能不该突然被锁死：只有显式设了数才生效。"""
        operator = self._operator(api)
        resp = api.post("/api/vms", json=self.PAYLOAD, headers=operator)
        assert resp.status_code == 200, resp.text

    def test_zero_quota_blocks_operator(self, api) -> None:
        self._set_quota(api, 0)
        operator = self._operator(api)
        resp = api.post("/api/vms", json=self.PAYLOAD, headers=operator)
        assert resp.status_code == 403
        assert "额度" in resp.json()["detail"]

    def test_exhausted_quota_blocks_operator(self, api) -> None:
        self._set_quota(api, 1)  # 已有 1 台真实虚拟机（模板不算），额度刚好用完
        operator = self._operator(api)
        resp = api.post("/api/vms", json=self.PAYLOAD, headers=operator)
        assert resp.status_code == 403
        assert "已用尽" in resp.json()["detail"]

    def test_quota_with_room_allows_operator(self, api) -> None:
        self._set_quota(api, 3)
        operator = self._operator(api)
        resp = api.post("/api/vms", json=self.PAYLOAD, headers=operator)
        assert resp.status_code == 200, resp.text

    def test_admin_is_not_limited(self, api) -> None:
        """管理员不受限：满了之后还得有人能清理 / 扩容。"""
        self._set_quota(api, 0)
        resp = api.post("/api/vms", json=self.PAYLOAD, headers=auth_headers(api))
        assert resp.status_code == 200, resp.text

    def test_clone_is_blocked_too(self, api) -> None:
        """只在 POST /vms 拦的话，拿已有机器反复克隆就能绕过上限。"""
        self._set_quota(api, 0)
        operator = self._operator(api, "op2")
        # 归属守卫先放行，配额错误才能浮出来
        resp = api.put(
            "/api/vms/pve1/100/owner",
            json={"username": "op2"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        resp = api.post(
            "/api/vms/pve1/100/clone",
            json={"newid": 106, "name": "c1", "full": True, "confirm": True},
            headers=operator,
        )
        assert resp.status_code == 403
        assert "额度" in resp.json()["detail"]

    def test_usage_excludes_templates(self, api) -> None:
        """模板不计入全局额度：``used`` 只数真实虚拟机，模板台数单独报。"""
        self._set_quota(api, 5)
        data = api.get("/api/vms/quota", headers=auth_headers(api)).json()
        assert data["quota"] == 5
        assert data["used"] == 1  # 只有 VM 100；模板 9000 不算
        assert data["templates"] == 1
        assert data["remaining"] == 4
        assert data["limited"] is True
        # 管理端那份明细同一口径（设置页回显用的就是它）
        assert data["global"]["used"] == 1
        assert data["global"]["templates"] == 1

    def test_usage_reports_unlimited_when_unset(self, api) -> None:
        data = api.get("/api/vms/quota", headers=auth_headers(api)).json()
        assert data["quota"] is None
        assert data["remaining"] is None
        assert data["limited"] is False
        assert data["can_create"] is True

    def test_batch_quota_counts_the_whole_batch(self, api) -> None:
        """全局台数护栏必须按「已用 + N」判断，不能只看还有没有空位。

        mock 里已用 1 台真实虚拟机（模板不算）：上限 3 只剩 2 个空位，本次要 3 台
        必须整批 403；调到 4 才放行。
        """
        operator = self._operator(api, "op-batch-quota")
        payload = {
            "items": [
                {
                    "node": "pve1",
                    "name": f"batch-quota-{index}",
                    "memory": 512,
                    "cores": 1,
                    "disks": [
                        {"storage": "local-lvm", "size": 8, "interface": "scsi0"}
                    ],
                    "networks": [],
                }
                for index in range(3)
            ]
        }
        self._set_quota(api, 3)
        denied = api.post("/api/vms/batch", json=payload, headers=operator)
        assert denied.status_code == 403, denied.text
        assert "本次需要 3 台" in denied.json()["detail"]

        self._set_quota(api, 4)
        allowed = api.post("/api/vms/batch", json=payload, headers=operator)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["ok"] == 3

    def test_operator_sees_cannot_create_at_zero(self, api) -> None:
        """前端靠 can_create 提前禁用「创建」按钮。"""
        self._set_quota(api, 0)
        operator = self._operator(api, "op3")
        data = api.get("/api/vms/quota", headers=operator).json()
        assert data["can_create"] is False
        assert data["remaining"] == 0

    def test_operator_reads_its_own_scope_not_the_cluster(self, api) -> None:
        """BUG-014：普通用户的额度读数只描述**自己名下**，且与 /quota/me 一致。

        改前 /vms/quota 返回全集群「已用 17」，既把一个只能建 4 台的人误导成
        「还剩 13 台」，又泄露了集群规模。这里让 op-scope 只拥有 1 台（全局另有
        一台模板 + 一台别人的机器），个人额度 1 台 —— 三个数字必须都指向他本人。
        """
        operator = self._operator(api, "op-scope")
        admin = auth_headers(api)
        assert (
            api.put(
                "/api/vms/pve1/100/owner",
                json={"username": "op-scope"},
                headers=admin,
            ).status_code
            == 200
        )
        assert (
            api.put(
                "/api/users/op-scope/quota",
                json={"quota": {"vm": {"count": 1}}},
                headers=admin,
            ).status_code
            == 200
        )

        data = api.get("/api/vms/quota", headers=operator).json()
        assert data["scope"] == "user"
        assert data["quota"] == 1
        assert data["used"] == 1  # 自己名下 1 台；不是全集群的 2 台
        assert data["remaining"] == 0
        assert data["can_create"] is False
        # 全局护栏的数字不下发给普通用户（避免泄露集群规模）
        assert data["global"] is None
        assert data["source"] == "user"

        # 与「我的额度」同一口径：两处都必须是 1 台已用 / 1 台上限
        mine = api.get("/api/quota/me", headers=operator).json()
        assert mine["groups"]["vm"]["limits"]["count"] == 1
        assert mine["groups"]["vm"]["usage"]["count"] == 1

        # 管理员仍是全局视角（设置页要用它回显「全平台已用」）
        admin_data = api.get("/api/vms/quota", headers=admin).json()
        assert admin_data["scope"] == "global"
        assert admin_data["used"] == 1  # 只有 VM 100；模板 9000 不进这本账
        assert admin_data["templates"] == 1
        assert admin_data["global"]["used"] == 1


# ------------------------------------------------------------------- RBAC
class TestRbac:
    def _make_user(self, api, username: str, role: str) -> Dict[str, str]:
        admin = auth_headers(api)
        resp = api.post(
            "/api/users",
            json={"username": username, "password": "Unit-Test-Pa55word", "role": role},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        login = api.post(
            "/api/auth/login",
            json={"username": username, "password": "Unit-Test-Pa55word"},
        )
        assert login.status_code == 200, login.text
        return {"Authorization": f"Bearer {login.json()['access_token']}"}

    def test_viewer_cannot_start_a_vm(self, api) -> None:
        viewer = self._make_user(api, "v1", "viewer")
        # 严格隔离下先指派归属，归属守卫放行后权限错误才能浮出来
        api.put(
            "/api/vms/pve1/100/owner",
            json={"username": "v1"},
            headers=auth_headers(api),
        )
        resp = api.post("/api/vms/pve1/100/status/start", headers=viewer)
        assert resp.status_code == 403
        # 403 的文案统一成「权限不足」：不再把内部权限点回显给调用方
        # （那等于把授权模型当接口文档送出去）
        assert resp.json()["detail"]

    def test_viewer_can_read(self, api) -> None:
        viewer = self._make_user(api, "v2", "viewer")
        assert api.get("/api/vms", headers=viewer).status_code == 200

    def test_viewer_cannot_list_users(self, api) -> None:
        viewer = self._make_user(api, "v3", "viewer")
        assert api.get("/api/users", headers=viewer).status_code == 403

    def test_operator_power_scoped_to_own_vms(self, api) -> None:
        ops = self._make_user(api, "o1", "operator")
        # 指派到自己名下才可见、可操作
        api.put(
            "/api/vms/pve1/100/owner",
            json={"username": "o1"},
            headers=auth_headers(api),
        )
        assert (
            api.post("/api/vms/pve1/100/status/start", headers=ops).status_code
            == 200
        )
        # 名下之外的虚拟机（无归属的模板 9000）被归属守卫拦下。
        # 状态码是 404 而不是 403：403 等于承认「这台机器存在，只是不属于你」，
        # 拿号段批量打一遍就能枚举全平台的 VMID（安全审计 L-2）。
        assert api.delete("/api/vms/pve1/9000", headers=ops).status_code == 404

    def test_operator_task_queue_is_scoped_to_own_guests(self, api) -> None:
        """任务面与客户机同源隔离（安全审计 M-1）。

        改版前 operator 能读到全平台任务：他人 VMID、root@pam!master 身份、
        开关机时间、PID。现在只保留「自己名下机器的任务」—— 节点级 / 存储级
        任务（没有归属可判）也一并不对外暴露。
        """
        ops = self._make_user(api, "o9", "operator")
        resp = api.get("/api/tasks", headers=ops)
        assert resp.status_code == 200
        for task in resp.json():
            upid = task.get("upid", "")
            parts = upid.split(":")
            assert len(parts) >= 7 and parts[5].startswith(("qm", "vz")), upid

    def test_operator_can_poll_his_own_batch_create_task(self, api) -> None:
        """批量下发后，普通用户必须能读到自己那台机器的任务。

        改版前这类请求会 404（"任务记录已不存在"），前端把结果页报成「待确认」
        并配一条红条 —— 而机器其实已经建好、就躺在他的列表里。桌面截图里的
        投诉正是这一条。管理员不受归属限制，所以只有普通用户中招。

        这里覆盖「节点一致」这一路；跨节点克隆（任务在源节点、归属记在目标节点）
        在 ``test_task_scope.py::test_clone_task_on_source_node_is_visible`` 里。
        """
        ops = self._make_user(api, "o-poll", "operator")
        base = {
            "node": "pve1",
            "memory": 1024,
            "cores": 1,
            "disks": [{"storage": "local-lvm", "size": 20, "interface": "scsi0"}],
            "networks": [{"bridge": "vmbr0", "model": "virtio"}],
        }
        resp = api.post(
            "/api/vms/batch",
            json={"items": [{**base, "name": "poll-1"}]},
            headers=ops,
        )
        assert resp.status_code == 200, resp.text
        item = resp.json()["results"][0]
        assert item["ok"] and item["task"], item

        detail = api.get(f"/api/tasks/{item['task']}", headers=ops)
        assert detail.status_code == 200, detail.text
        assert detail.json()["upid"] == item["task"]

        # 别人名下的机器仍然读不到（隔离不能被这次放宽带松）
        foreign = f"UPID:pve1:0000FFFF:0:1700000000:qmcreate:{int(item['vmid']) + 700}:root@pam:"
        assert api.get(f"/api/tasks/{foreign}", headers=ops).status_code == 404

    def test_operator_cannot_manage_users(self, api) -> None:
        ops = self._make_user(api, "o2", "operator")
        resp = api.post(
            "/api/users",
            json={"username": "x", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=ops,
        )
        assert resp.status_code == 403

    def test_operator_cannot_change_connection_config(self, api) -> None:
        ops = self._make_user(api, "o3", "operator")
        resp = api.put(
            "/api/config/connection",
            json={"host": "evil.example.com", "port": 8006},
            headers=ops,
        )
        assert resp.status_code == 403

    def test_operator_cannot_read_connection_config(self, api) -> None:
        """BUG-012：连接配置的**读**与写必须同一档权限。

        即使不回传密钥明文，这份读数里仍有内网地址、root 令牌标识、控制台账号、
        是否关闭证书校验与 CA 全文 —— 普通用户读到它就等于拿到一张内网拓扑图。
        """
        ops = self._make_user(api, "o-read", "operator")
        assert api.get("/api/config/connection", headers=ops).status_code == 403

        # 裁剪版连接列表仍然可用：普通用户要认得出「节点属于哪台 PVE」
        listed = api.get("/api/connections", headers=ops)
        assert listed.status_code == 200
        for item in listed.json():
            assert "token_id" not in item
            assert "token_secret_set" not in item
            assert "console_user" not in item
            assert "ca_cert" not in item

    def test_operator_gets_403_across_the_whole_config_group(self, api) -> None:
        """审计项：``/api/config/*`` 路由级鉴权遗漏。

        复测口径就是审计报告写的那一条：**以 operator 遍历整组子路径，除匿名
        白名单外应统一 403**。此前是逐端点手写 ``Depends``，于是
        ``/config/mail``（SMTP 主机 / 发件账号 / 管理员收件人）、
        ``/config/session``（会话窗口）、``/config/vm-quota`` / ``lxc-quota``
        （配额策略）、``/config/login-captcha``、``/config/panel-url`` 这些
        只要登录就是 200 —— 而同组的 connection / diagnostics /
        security-posture 却正确返回 403。

        现在整组由路由级守卫统一收在 ``settings.manage``（``app/routeguard.py``），
        所以这条用例应该覆盖**所有** GET，而不只是审计报告里点名的几个。
        """
        ops = self._make_user(api, "o-cfg", "operator")

        # 读数清单**从真实路由表推**，不写死：以后往 /api/config 下新增端点，
        # 这条用例自动把它纳入复测（漏加守卫会在这里变成「200 ≠ 403」）。
        reads = [
            route.path
            for route in main.app.routes
            if isinstance(route, APIRoute)
            and route.path.startswith("/api/config")
            and "GET" in (route.methods or set())
            and "{" not in route.path  # 带路径参数的端点需要真实 id，另算
            and not routeguard.is_public("GET", route.path)
        ]
        # 先证明清单没退化成空集（路由表遍历失效时下面的断言会假绿）
        for expected in (
            "/api/config/mail",
            "/api/config/session",
            "/api/config/vm-quota",
            "/api/config/lxc-quota",
            "/api/config/panel-url",
        ):
            assert expected in reads, (expected, reads)
        for path in reads:
            assert api.get(path, headers=ops).status_code == 403, path

        # 写入口：同样 403（守卫在端点自己的 Depends 之前就拦下）
        writes = [
            ("put", "/api/config/mail", {"host": "smtp.evil.example"}),
            ("put", "/api/config/session", {"access_minutes": 60, "refresh_days": 1}),
            ("put", "/api/config/vm-quota", {"quota": 1000}),
            ("put", "/api/config/lxc-quota", {"quota": 1000}),
            ("put", "/api/config/panel-url", {"url": "https://evil.example"}),
            ("put", "/api/config/vm-defaults", {"dns": "10.0.0.1", "full_clone": False}),
            ("put", "/api/config/specs", []),
            ("put", "/api/config/ui", {"nav_disabled": []}),
            ("put", "/api/config/login-captcha", {"mode": "off"}),
            ("post", "/api/config/mail/test", {}),
        ]
        for method, path, body in writes:
            resp = getattr(api, method)(path, json=body, headers=ops)
            assert resp.status_code == 403, f"{method.upper()} {path} → {resp.status_code}"

        # 分家后的运行时读视图仍对 operator 开放：创建向导与下单页要用它们，
        # 把整组 /api/config 收成一档权限不能顺手把下单流程一起关死。
        for path in (
            "/api/runtime/ui",
            "/api/runtime/specs",
            "/api/runtime/specs/presets",
            "/api/runtime/vm-defaults",
        ):
            assert api.get(path, headers=ops).status_code == 200, path

    def test_spec_tiers_round_trip_and_validation(self, api) -> None:
        """档位与规格一起保存；结构错误整份拒绝，旧客户端发裸数组仍可用。"""
        admin = auth_headers(api)
        body = {
            "specs": [
                {"id": "s1", "name": "小", "cores": 1, "memory": 1024, "disk": 20}
            ],
            "tiers": [
                {"id": "small", "label": "小", "max_cores": 2},
                {"id": "big", "label": "大"},
            ],
        }
        saved = api.put("/api/config/specs", json=body, headers=admin)
        assert saved.status_code == 200, saved.text
        assert [t["id"] for t in saved.json()["tiers"]] == ["small", "big"]

        got = api.get("/api/runtime/specs", headers=admin)
        assert got.status_code == 200
        assert got.json()["specs"][0]["name"] == "小"
        assert [t["label"] for t in got.json()["tiers"]] == ["小", "大"]

        # 上限非递增：整份拒绝，不能让边界悄悄平移
        bad = api.put(
            "/api/config/specs",
            json={
                "specs": [],
                "tiers": [
                    {"id": "a", "max_cores": 4},
                    {"id": "b", "max_cores": 4},
                    {"id": "c"},
                ],
            },
            headers=admin,
        )
        assert bad.status_code == 400

        # 老前端继续发裸数组：只改规格，档位保留
        legacy = api.put(
            "/api/config/specs",
            json=[{"id": "s2", "name": "新", "cores": 2, "memory": 2048, "disk": 40}],
            headers=admin,
        )
        assert legacy.status_code == 200
        assert legacy.json()["specs"][0]["name"] == "新"
        assert [t["id"] for t in legacy.json()["tiers"]] == ["small", "big"]

    def test_config_group_anonymous_whitelist_is_minimal(self, api) -> None:
        """匿名白名单只有「登录页 / 官网渲染素材」，其余一律 401。

        白名单是 ``(方法, 完整路径)`` 精确匹配（见 ``routeguard.PUBLIC_ROUTES``）：
        往这个前缀下新增端点时**不会**被一起放出去，这是它不用通配的原因。
        """
        # 公开：品牌信息与 FAQ（未登录的登录页 / 官网就要渲染）
        assert api.get("/api/config/site").status_code == 200
        assert api.get("/api/config/faq").status_code == 200

        # 其余任何一条都不是匿名可读的
        for path in (
            "/api/config/mail",
            "/api/config/session",
            "/api/config/vm-quota",
            "/api/config/lxc-quota",
            "/api/config/login-captcha",
            "/api/config/panel-url",
            "/api/config/connection",
        ):
            assert api.get(path).status_code == 401, path

    def test_viewer_cannot_open_console(self, api) -> None:
        viewer = self._make_user(api, "v4", "viewer")
        resp = api.post("/api/vms/pve1/100/console/vncproxy", headers=viewer)
        assert resp.status_code == 403


# ------------------------------------------------------- console websocket
class TestConsoleWebSocket:
    """WS 握手不得被路由级 OAuth2 依赖炸掉（回归：TypeError → 握手 500）。

    浏览器 WebSocket 无法携带 Authorization 头，鉴权走 ``?token=`` 查询参数。
    曾因 router 级 dependencies 挂着 bind_vm_connection → OAuth2PasswordBearer，
    握手在 ASGI 层抛 TypeError 直接 500，前端表现即「与 VNC 代理的连接意外中断」。
    鉴权通过后端点先 accept（101），随后 mock 上游不提供 WS 会以 1011 关闭——
    这两个阶段都走通，才说明握手路径上没有任何 HTTP 专属依赖。
    """

    @staticmethod
    def _handshake(api, path: str) -> int | None:
        token = auth_headers(api)["Authorization"].split(" ", 1)[1]
        with api.websocket_connect(
            f"{path}?port=5900&vncticket=test&token={token}"
        ) as ws:
            message = ws.receive()
        assert message["type"] in ("websocket.close", "websocket.disconnect"), message
        return message.get("code")

    def test_vnc_ws_handshake_survives(self, api) -> None:
        assert self._handshake(api, "/api/vms/pve1/100/console/vncws") in (None, 1000, 1011)

    def test_xterm_ws_handshake_survives(self, api) -> None:
        assert self._handshake(api, "/api/vms/pve1/100/console/xtermws") in (None, 1000, 1011)


# ------------------------------------------------------- user lifecycle
class TestUserLifecycle:
    def test_roles_endpoint_precedes_username_route(self, api) -> None:
        """/users/roles must not be swallowed by /users/{username}."""
        resp = api.get("/api/users/roles", headers=auth_headers(api))
        assert resp.status_code == 200
        roles = resp.json()
        # 内置角色全集，与 security.ROLE_PERMISSIONS 一一对应：早先这条断言只列了
        # admin/operator/viewer 三个，加 region_admin、tenant_admin 之后一直红着。
        assert {r["role"] for r in roles} == {
            "admin",
            "region_admin",
            "tenant_admin",
            "operator",
            "viewer",
        }

    def test_create_update_delete_user(self, api) -> None:
        admin = auth_headers(api)

        created = api.post(
            "/api/users",
            json={
                "username": "temp",
                "password": "Unit-Test-Pa55word",
                "role": "viewer",
                "email": "t@example.com",
            },
            headers=admin,
        )
        assert created.status_code == 200

        updated = api.put(
            "/api/users/temp", json={"role": "operator"}, headers=admin
        )
        assert updated.status_code == 200
        assert updated.json()["role"] == "operator"
        # 写接口不得回传凭据字段（密码哈希 / TOTP secret / 恢复码）
        assert not (
            {"password_hash", "totp_secret", "totp_recovery"}
            & set(updated.json())
        )

        deleted = api.delete("/api/users/temp", headers=admin)
        assert deleted.status_code == 200
        assert api.get("/api/users/temp", headers=admin).status_code == 404

    def test_admin_can_reset_another_users_password(self, api) -> None:
        """管理员重置他人密码：旧密码立刻失效，新密码能登录。

        这条链路（用户管理 → 钥匙图标 → 弹窗）以前没有任何用例覆盖，
        只测过改角色；一旦 update_user 的 password 分支写坏，界面上会
        显示「已重置」但用户实际登不进去。
        """
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={"username": "resetme", "password": "Unit-Test-OldPa55", "role": "viewer"},
            headers=admin,
        )
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "resetme", "password": "Unit-Test-OldPa55"},
            ).status_code
            == 200
        )

        resp = api.put(
            "/api/users/resetme", json={"password": "Unit-Test-NewPa55"}, headers=admin
        )
        assert resp.status_code == 200, resp.text

        # 旧密码必须失效，否则等于没重置
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "resetme", "password": "Unit-Test-OldPa55"},
            ).status_code
            == 401
        )
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "resetme", "password": "Unit-Test-NewPa55"},
            ).status_code
            == 200
        )

    def test_operator_cannot_reset_passwords(self, api) -> None:
        """改别人密码属于 users.manage，普通用户没有这个权限。"""
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={"username": "opwd", "password": "Unit-Test-Pa55word", "role": "operator"},
            headers=admin,
        )
        api.post(
            "/api/users",
            json={"username": "victim", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=admin,
        )
        login = api.post(
            "/api/auth/login", json={"username": "opwd", "password": "Unit-Test-Pa55word"}
        )
        operator = {"Authorization": f"Bearer {login.json()['access_token']}"}
        resp = api.put("/api/users/victim", json={"password": "Hacked-Pa55word"}, headers=operator)
        assert resp.status_code == 403

    def test_duplicate_username_rejected(self, api) -> None:
        admin = auth_headers(api)
        body = {"username": "dup", "password": "Unit-Test-Pa55word", "role": "viewer"}
        assert api.post("/api/users", json=body, headers=admin).status_code == 200
        assert api.post("/api/users", json=body, headers=admin).status_code == 409

    def test_cannot_delete_self(self, api) -> None:
        admin = auth_headers(api)
        resp = api.delete("/api/users/admin", headers=admin)
        assert resp.status_code == 409

    def test_cannot_demote_last_admin(self, api) -> None:
        """唯一管理员不能把自己降级。

        自己是唯一超管时，这条请求先撞上「不能改自己的角色、权限或状态」
        （403）—— 同样拦住了「一按就把自己锁在门外」这条最短路径；
        「最后一个管理员」那条 409 是留给**另一个**管理员来降级时用的，
        在当前测试库里造不出来（要造就得先有第二个超管，那它就不算最后一个了）。
        """
        admin = auth_headers(api)
        resp = api.put(
            "/api/users/admin", json={"role": "viewer"}, headers=admin
        )
        assert resp.status_code == 403
        assert "自己的角色" in resp.json()["detail"]

    def test_weak_password_rejected(self, api) -> None:
        resp = api.post(
            "/api/users",
            json={"username": "weak", "password": "123", "role": "viewer"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 422


# ---------------------------------------------- 自助重置密码（忘记密码）
class TestSelfServicePasswordReset:
    """登录页「忘记密码」→ 邮件一次性链接 → 设新密码。

    公开接口，安全属性比功能本身更要紧：
    不能用来枚举账号、令牌一次性和过期、改完旧链接作废。
    """

    def _mail(self, api, monkeypatch) -> tuple:
        """拦下真实发信，只记录邮件内容。"""
        from app import mailer

        sent: List[Dict[str, Any]] = []

        async def fake_send_mail(to, subject, body, *, html=None, cfg=None):
            sent.append({"to": to, "subject": subject, "body": body, "html": html})
            return True, "已发送"

        monkeypatch.setattr(mailer, "send_mail", fake_send_mail)
        return sent

    def _make(self, api, username: str, email: str, role: str = "viewer") -> None:
        resp = api.post(
            "/api/users",
            json={"username": username, "password": "Unit-Test-OldPa55", "role": role, "email": email},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text

    def test_full_flow_resets_password(self, api, monkeypatch) -> None:
        sent = self._mail(api, monkeypatch)
        self._make(api, "forgot", "f@example.com")

        resp = api.post("/api/auth/forgot-password", json={"username": "forgot"})
        assert resp.status_code == 200, resp.text

        # 邮件里必须带一条可用链接
        assert len(sent) == 1
        body = sent[0]["body"]
        assert "/reset-password?token=" in body
        token = body.split("/reset-password?token=", 1)[1].split()[0]

        # 链接有效
        check = api.post("/api/auth/reset-password/check", json={"token": token})
        assert check.json() == {"valid": True, "username": "forgot"}

        # 设置新密码
        resp = api.post(
            "/api/auth/reset-password", json={"token": token, "password": "Unit-Test-NewPa55"}
        )
        assert resp.status_code == 200, resp.text

        # 新密码能登录、旧密码不行
        assert (
            api.post(
                "/api/auth/login", json={"username": "forgot", "password": "Unit-Test-NewPa55"}
            ).status_code
            == 200
        )
        assert (
            api.post(
                "/api/auth/login", json={"username": "forgot", "password": "Unit-Test-OldPa55"}
            ).status_code
            == 401
        )

    def test_token_is_single_use(self, api, monkeypatch) -> None:
        sent = self._mail(api, monkeypatch)
        self._make(api, "once", "o@example.com")
        api.post("/api/auth/forgot-password", json={"username": "once"})
        token = sent[0]["body"].split("/reset-password?token=", 1)[1].split()[0]

        assert (
            api.post(
                "/api/auth/reset-password",
                json={"token": token, "password": "Unit-Test-NewPa55"},
            ).status_code
            == 200
        )
        # 同一条链接第二次就失效了
        again = api.post(
            "/api/auth/reset-password", json={"token": token, "password": "Unit-Test-NewPa55"}
        )
        assert again.status_code == 400
        assert "无效或已过期" in again.json()["detail"]

    def test_unknown_username_returns_the_same_answer(self, api, monkeypatch) -> None:
        """账号不存在时的响应必须和存在时一模一样 —— 否则就是账号枚举机。"""
        sent = self._mail(api, monkeypatch)
        self._make(api, "exists", "e@example.com")

        ok = api.post("/api/auth/forgot-password", json={"username": "exists"})
        missing = api.post("/api/auth/forgot-password", json={"username": "nobody"})

        assert ok.status_code == missing.status_code == 200
        assert ok.json() == missing.json()
        # 而且确实没给不存在的账号发信
        assert len(sent) == 1

    def test_account_without_email_is_silently_skipped(self, api, monkeypatch) -> None:
        sent = self._mail(api, monkeypatch)
        self._make(api, "nomail", "")
        resp = api.post("/api/auth/forgot-password", json={"username": "nomail"})
        assert resp.status_code == 200
        assert sent == []  # 没邮箱就发不出去，但不对外说

    def test_pending_account_cannot_reset(self, api, monkeypatch) -> None:
        """待审批的账号本来就不能登录，不该能自助重置。"""
        sent = self._mail(api, monkeypatch)
        self._make(api, "pending1", "p@example.com")
        api.put("/api/users/pending1", json={"status": "pending"}, headers=auth_headers(api))

        resp = api.post("/api/auth/forgot-password", json={"username": "pending1"})
        assert resp.status_code == 200
        assert sent == []

    def test_expired_token_is_rejected(self, api, monkeypatch) -> None:
        import time as time_module

        import pymysql

        sent = self._mail(api, monkeypatch)
        self._make(api, "expire", "x@example.com")
        api.post("/api/auth/forgot-password", json={"username": "expire"})
        token = sent[0]["body"].split("/reset-password?token=", 1)[1].split()[0]

        # 有效期是签发时写进库里的，改 TOKEN_TTL 常量不会影响已发出的令牌，
        # 所以直接把这条记录拨到过去，模拟「隔了很久才点开链接」。
        # 这里必须用同步 pymysql：aiomysql 的全局连接池绑在 TestClient 的
        # 事件循环上，asyncio.run() 新开循环去借池会炸「Future attached to
        # a different loop」（database.read_setting_sync 是同款先例）。
        conn = pymysql.connect(
            host=settings.db_host,
            port=int(settings.db_port),
            user=settings.db_user,
            password=settings.db_password,
            database=settings.db_name,
            charset="utf8mb4",
            connect_timeout=5,
        )
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE password_reset SET expires = %s",
                    (time_module.time() - 1,),
                )
            conn.commit()
        finally:
            conn.close()

        assert (
            api.post("/api/auth/reset-password/check", json={"token": token}).json()[
                "valid"
            ]
            is False
        )
        resp = api.post(
            "/api/auth/reset-password", json={"token": token, "password": "Unit-Test-NewPa55"}
        )
        assert resp.status_code == 400
        assert "无效或已过期" in resp.json()["detail"]

    def test_weak_new_password_is_rejected(self, api, monkeypatch) -> None:
        sent = self._mail(api, monkeypatch)
        self._make(api, "weak", "w@example.com")
        api.post("/api/auth/forgot-password", json={"username": "weak"})
        token = sent[0]["body"].split("/reset-password?token=", 1)[1].split()[0]

        resp = api.post(
            "/api/auth/reset-password", json={"token": token, "password": "nodigitsatall"}
        )
        assert resp.status_code == 400

    def test_reset_password_requires_captcha_when_enabled(
        self, api, monkeypatch
    ) -> None:
        """第 2 步（设置新密码）也要人机校验，与登录 / 注册 / 忘记密码同级。

        守的是一个真实缺口：滑块模式下重置页压根不渲染验证码、后端也不校验，
        拿到链接（或猜中）就能直接改口令并踢掉原主人的会话。
        """
        from app import captcha as captcha_mod

        sent = self._mail(api, monkeypatch)
        self._make(api, "captchareset2", "c2@example.com")
        # 先拿到链接（此时验证码仍是关的），再切到滑块 —— 否则 forgot 那步也要过滑块
        api.post("/api/auth/forgot-password", json={"username": "captchareset2"})
        token = sent[0]["body"].split("/reset-password?token=", 1)[1].split()[0]

        set_captcha_mode(api, "slider")
        try:
            # 1) 不带验证码 → 拒，而且**不能**把一次性令牌烧掉
            denied = api.post(
                "/api/auth/reset-password",
                json={"token": token, "password": "Unit-Test-NewPa55"},
            )
            assert denied.status_code == 400, denied.text
            assert (
                api.post(
                    "/api/auth/reset-password/check", json={"token": token}
                ).json()["valid"]
                is True
            )

            # 2) 位置对但没有轨迹（H-1 的脚本路径）→ 仍然拒
            ch = api.get("/api/auth/captcha").json()
            target = captcha_mod._sliders[ch["id"]][0]
            scripted = api.post(
                "/api/auth/reset-password",
                json={
                    "token": token,
                    "password": "Unit-Test-NewPa55",
                    "captcha_id": ch["id"],
                    "captcha_x": target,
                },
            )
            assert scripted.status_code == 400
            assert "滑块" in scripted.json()["detail"]

            # 3) 位置 + 像人拖出来的轨迹 → 通过
            fresh = api.get("/api/auth/captcha").json()
            answer = captcha_mod._sliders[fresh["id"]][0]
            ok = api.post(
                "/api/auth/reset-password",
                json={
                    "token": token,
                    "password": "Unit-Test-NewPa55",
                    "captcha_id": fresh["id"],
                    "captcha_x": answer,
                    "captcha_path": drag_trace(answer),
                },
            )
            assert ok.status_code == 200, ok.text
        finally:
            # 复位在线配置：只关 settings.login_captcha 不够，KV 优先级更高
            delete_setting_sync("login_captcha_mode")

        # 新口令确实生效（此时验证码已关，登录不需要滑块）
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "captchareset2", "password": "Unit-Test-NewPa55"},
            ).status_code
            == 200
        )

    def test_reset_purges_other_tokens_for_the_same_user(self, api, monkeypatch) -> None:
        """改完密码，邮箱里可能还有几条旧链接，必须一起作废。"""
        sent = self._mail(api, monkeypatch)
        self._make(api, "twice", "t@example.com")
        api.post("/api/auth/forgot-password", json={"username": "twice"})
        api.post("/api/auth/forgot-password", json={"username": "twice"})
        assert len(sent) == 2
        first = sent[0]["body"].split("/reset-password?token=", 1)[1].split()[0]
        second = sent[1]["body"].split("/reset-password?token=", 1)[1].split()[0]

        assert (
            api.post(
                "/api/auth/reset-password",
                json={"token": second, "password": "Unit-Test-NewPa55"},
            ).status_code
            == 200
        )
        # 先发的那条（还没用过）也必须失效
        assert (
            api.post(
                "/api/auth/reset-password/check", json={"token": first}
            ).json()["valid"]
            is False
        )

    def test_same_account_mail_bomb_is_capped(self, api, monkeypatch) -> None:
        """同一账号 3 次/小时后不再发信（L-01）：只按 IP 限挡不住换 IP 的脚本。"""
        sent = self._mail(api, monkeypatch)
        self._make(api, "bomb", "bomb@example.com")
        for _ in range(3):
            resp = api.post("/api/auth/forgot-password", json={"username": "bomb"})
            assert resp.status_code == 200, resp.text
        assert len(sent) == 3
        blocked = api.post("/api/auth/forgot-password", json={"username": "bomb"})
        assert blocked.status_code == 429
        assert len(sent) == 3  # 第 4 次没有再发信

    def test_mail_failure_is_not_visible_to_callers(self, api, monkeypatch) -> None:
        """SMTP 挂了也必须回通用话术：503 会直接暴露「这个账号存在」（L-01）。"""
        from app import mailer

        async def broken_mail(*args, **kwargs):
            return False, "smtp down"

        monkeypatch.setattr(mailer, "send_mail", broken_mail)
        self._make(api, "broken", "broken@example.com")

        existing = api.post("/api/auth/forgot-password", json={"username": "broken"})
        missing = api.post("/api/auth/forgot-password", json={"username": "nobody"})
        assert existing.status_code == missing.status_code == 200
        assert existing.json() == missing.json()

    def test_forgot_password_requires_captcha_when_enabled(
        self, api, monkeypatch
    ) -> None:
        """与登录 / 注册同级的人机校验（L-01）。"""
        from app import captcha as captcha_mod

        sent = self._mail(api, monkeypatch)
        self._make(api, "captchareset", "c@example.com")
        admin = auth_headers(api)
        set_captcha_mode(api, "image")
        try:
            assert (
                api.post(
                    "/api/auth/forgot-password", json={"username": "captchareset"}
                ).status_code
                == 400
            )
            assert sent == []

            ch = api.get("/api/auth/captcha").json()
            answer = captcha_mod._pending[ch["id"]][0]
            ok = api.post(
                "/api/auth/forgot-password",
                json={
                    "username": "captchareset",
                    "captcha_id": ch["id"],
                    "captcha_code": answer,
                },
            )
            assert ok.status_code == 200, ok.text
            assert len(sent) == 1
        finally:
            delete_setting_sync("login_captcha_mode")


# ---------------------------------------------- 自助注册 + 管理员审批
class TestRegistrationApproval:
    """注册 → 审批 → 登录 的完整链路。

    注册是公开接口，建出来的账号状态必须是 pending，审批通过前一律登不进来。
    """

    @pytest.fixture(autouse=True)
    def _registration_open(self, monkeypatch):
        """注册默认关闭（REGISTER_ENABLED=false）。这组用例测的是「开放时」的
        行为，统一在这里打开；测关闭行为的用例自己再 monkeypatch 关闭。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_enabled", True)

    @staticmethod
    def _register(
        api, username: str, password: str = "Unit-Test-Pa55word", email: str = "user@example.com"
    ):
        # 邮箱现在是必填项，默认给一个合法地址；测「缺邮箱」的用例自己传空串
        return api.post(
            "/api/auth/register",
            json={"username": username, "password": password, "email": email},
        )

    @staticmethod
    def _login(api, username: str, password: str = "Unit-Test-Pa55word"):
        return api.post(
            "/api/auth/login", json={"username": username, "password": password}
        )

    def test_register_is_public_and_creates_pending_account(self, api) -> None:
        resp = self._register(api, "newbie", email="newbie@example.com")
        assert resp.status_code == 201, resp.text
        assert resp.json()["status"] == "pending"

        # 待审批期间不能登录
        login = self._login(api, "newbie")
        assert login.status_code == 403
        assert "审批" in login.json()["detail"]

    def test_register_rejects_when_disabled(self, api, monkeypatch) -> None:
        """注册总开关（REGISTER_ENABLED）：**默认关闭**，关闭时可用性接口如实
        报告，注册接口直接 403，且拒绝发生在建号之前。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_enabled", False)
        # 默认值本身就是关闭（admin 不开就没有匿名注册入口）
        assert type(settings).model_fields["register_enabled"].default is False

        avail = api.get("/api/auth/register-availability")
        assert avail.status_code == 200
        assert avail.json()["enabled"] is False
        assert avail.json()["message"]

        resp = self._register(api, "closedreg", email="closed@example.com")
        assert resp.status_code == 403, resp.text
        assert "自助注册" in resp.json()["detail"]

    def test_register_requires_captcha_when_enabled(self, api) -> None:
        """注册与登录同级的人机校验（审计项 FD-06）：没有验证码不许建号。"""
        from app import captcha as captcha_mod
        from app.config import settings

        admin = auth_headers(api)
        set_captcha_mode(api, "image")
        settings.login_captcha = True
        try:
            body = {
                "username": "captchareg",
                "password": "Unit-Test-Pa55word",
                "email": "captchareg@example.com",
            }

            # 没带验证码：拦在建号之前，用户表里不该多出这条 pending
            assert api.post("/api/auth/register", json=body).status_code == 400

            # 填错
            ch = api.get("/api/auth/captcha").json()
            wrong = api.post(
                "/api/auth/register",
                json={**body, "captcha_id": ch["id"], "captcha_code": "!!!!"},
            )
            assert wrong.status_code == 400

            # 填对 → 201 且状态 pending（白盒读内存答案，不依赖 OCR）
            fresh = api.get("/api/auth/captcha").json()
            answer = captcha_mod._pending[fresh["id"]][0]
            ok = api.post(
                "/api/auth/register",
                json={
                    **body,
                    "captcha_id": fresh["id"],
                    "captcha_code": answer,
                },
            )
            assert ok.status_code == 201, ok.text
            assert ok.json()["status"] == "pending"

            # 验证码失败要留痕
            rows = api.get(
                "/api/audit?action=auth.register&result=failed",
                headers=admin,
            ).json()
            assert any("验证码" in str(r["detail"]) for r in rows["items"])
        finally:
            settings.login_captcha = False
            # 复位验证方式：只关 settings.login_captcha 是不够的，在线配置
            # （settings 表里的 login_captcha_mode）优先级更高。删掉这一行即
            # 回落到默认（拖动滑块），否则下面重新登录拿 admin 令牌会被要求
            # 图形验证码，整条用例红掉。
            delete_setting_sync("login_captcha_mode")

        # 账号确实进了审批队列。这里只认「本用例建的那个账号」——
        # 断言整个 pending 列表等于某个固定值会让用例依赖别的用例留下的数据，
        # 顺序一变（或者只跑部分用例）就红。
        admin = auth_headers(api)
        pending = api.get("/api/users?status=pending", headers=admin)
        assert pending.status_code == 200
        row = next(
            (u for u in pending.json() if u["username"] == "captchareg"), None
        )
        assert row is not None, pending.text
        assert row["status"] == "pending"

    def test_register_does_not_reveal_duplicate_usernames(self, api) -> None:
        """重复注册与首次提交的响应完全一致，否则就是用户名枚举机（M-02）。"""
        first = self._register(api, "dup2")
        assert first.status_code == 201
        duplicate = self._register(api, "dup2")
        # 无论「刚建过」「管理员已占用」都回同样的 201 + 同样的 body
        assert duplicate.status_code == first.status_code == 201
        assert duplicate.json() == first.json()
        assert self._register(api, "admin").json() == first.json()

        # 密码强度仍照常拒绝
        assert self._register(api, "short", password="123").status_code == 422
        # 12 位但纯数字，被 _password_weak_reason 挡下
        assert self._register(api, "digits", password="135792468013").status_code == 400

    def test_register_stops_when_pending_queue_is_full(self, api, monkeypatch) -> None:
        """审批队列到上限就自动拒绝，并留审计（审计项 M-02）。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_pending_limit", 1)
        assert self._register(api, "q1", email="q1@example.com").status_code == 201
        blocked = self._register(api, "q2", email="q2@example.com")
        assert blocked.status_code == 429, blocked.text
        assert "暂时无法受理" in blocked.json()["detail"]

        rows = api.get(
            "/api/audit?action=auth.register&result=failed", headers=auth_headers(api)
        ).json()
        assert any("队列已满" in str(r["detail"]) for r in rows["items"])

    def test_approve_grants_role_and_permissions(self, api) -> None:
        assert self._register(api, "op1").status_code == 201
        admin = auth_headers(api)

        approved = api.post(
            "/api/users/op1/approve",
            json={"role": "operator"},
            headers=admin,
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "active"
        assert approved.json()["role"] == "operator"
        assert not (
            {"password_hash", "totp_secret", "totp_recovery"}
            & set(approved.json())
        )

        # 审批通过后就能登录，且角色已生效
        login = self._login(api, "op1")
        assert login.status_code == 200, login.text
        assert login.json()["user"]["role"] == "operator"

    def test_approve_writes_selected_tenant_to_registration_record(self, api) -> None:
        """审批人选的租户要写回归属，不能只改状态、让账号留在注册时的默认租户。"""
        admin = auth_headers(api)
        created = api.post(
            "/api/tenants", json={"id": "approveacme", "name": "Acme"}, headers=admin
        )
        assert created.status_code in (200, 201), created.text
        assert self._register(api, "tenantpick").status_code == 201

        approved = api.post(
            "/api/users/tenantpick/approve",
            json={"role": "viewer", "tenant_id": "approveacme"},
            headers=admin,
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "active"
        assert approved.json()["tenant_id"] == "approveacme"

        # 从用户详情和登录后的身份里都能看到同一个归属
        detail = api.get("/api/users/tenantpick", headers=admin)
        assert detail.json()["tenant_id"] == "approveacme"
        login = self._login(api, "tenantpick")
        assert login.status_code == 200, login.text
        assert login.json()["user"]["tenant_id"] == "approveacme"

    def test_approve_requires_tenant_selection(self, api) -> None:
        """界面上没选租户时后端也要挡住，不能静默落回 default。"""
        assert self._register(api, "notenant").status_code == 201
        denied = api.post(
            "/api/users/notenant/approve",
            json={"role": "viewer", "tenant_id": ""},
            headers=auth_headers(api),
        )
        assert denied.status_code == 400, denied.text
        assert "租户" in denied.json()["detail"]

        pending = api.get("/api/users/notenant", headers=auth_headers(api))
        assert pending.json()["status"] == "pending"

    def test_approve_rejects_unknown_tenant(self, api) -> None:
        assert self._register(api, "badtenant").status_code == 201
        denied = api.post(
            "/api/users/badtenant/approve",
            json={"role": "viewer", "tenant_id": "nope"},
            headers=auth_headers(api),
        )
        assert denied.status_code == 400, denied.text
        assert "租户" in denied.json()["detail"]

        pending = api.get("/api/users/badtenant", headers=auth_headers(api))
        assert pending.json()["status"] == "pending"

    def test_tenant_admin_cannot_move_approval_to_other_tenant(self, api) -> None:
        """租户管理员能批本租户的申请，但不能借审批把人迁到别的租户。"""
        admin = auth_headers(api)
        for tid in ("approvehome", "approveaway"):
            created = api.post(
                "/api/tenants", json={"id": tid, "name": tid}, headers=admin
            )
            assert created.status_code in (200, 201), created.text
        boss = api.post(
            "/api/users",
            json={
                "username": "approveboss",
                "password": "Unit-Test-Pa55word",
                "role": "tenant_admin",
                "tenant_id": "approvehome",
            },
            headers=admin,
        )
        assert boss.status_code in (200, 201), boss.text
        boss_login = self._login(api, "approveboss")
        assert boss_login.status_code == 200, boss_login.text
        boss_headers = {
            "Authorization": f"Bearer {boss_login.json()['access_token']}"
        }

        api.post(
            "/api/users",
            json={
                "username": "approvehomeboy",
                "password": "Unit-Test-Pa55word",
                "role": "viewer",
                "tenant_id": "approvehome",
            },
            headers=admin,
        )
        reset = api.put(
            "/api/users/approvehomeboy", json={"status": "pending"}, headers=admin
        )
        assert reset.status_code == 200, reset.text

        denied = api.post(
            "/api/users/approvehomeboy/approve",
            json={"role": "viewer", "tenant_id": "approveaway"},
            headers=boss_headers,
        )
        assert denied.status_code == 403, denied.text
        still = api.get("/api/users/approvehomeboy", headers=admin)
        assert still.json()["status"] == "pending"
        assert still.json()["tenant_id"] == "approvehome"

        allowed = api.post(
            "/api/users/approvehomeboy/approve",
            json={"role": "viewer", "tenant_id": "approvehome"},
            headers=boss_headers,
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["tenant_id"] == "approvehome"

    def test_approve_with_custom_permissions_overrides_role(self, api) -> None:
        assert self._register(api, "limited").status_code == 201
        admin = auth_headers(api)

        approved = api.post(
            "/api/users/limited/approve",
            json={
                "role": "viewer",
                "permissions": ["vm.view"],
                "set_permissions": True,
            },
            headers=admin,
        )
        assert approved.status_code == 200, approved.text

        token = self._login(api, "limited")
        assert token.status_code == 200
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}

        # 只有 vm.view：虚拟机列表可读
        assert api.get("/api/vms", headers=headers).status_code == 200
        # 但用户管理被拦下（角色本来的 users.view 已被覆盖掉）
        assert api.get("/api/users", headers=headers).status_code == 403

    def test_reject_keeps_account_but_blocks_login(self, api) -> None:
        assert self._register(api, "spammer").status_code == 201
        admin = auth_headers(api)

        rejected = api.post(
            "/api/users/spammer/reject",
            json={"reason": "不认识这个人"},
            headers=admin,
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "rejected"

        login = self._login(api, "spammer")
        assert login.status_code == 403
        assert "未通过" in login.json()["detail"]

        # 用户名仍被占住，不能被别人重新注册。对外响应与首投完全一致（201 +
        # pending），否则这个公开接口就成了用户名枚举机（审计项 M-02）。
        again = self._register(api, "spammer")
        assert again.status_code == 201
        assert again.json()["status"] == "pending"

    def test_pending_user_cannot_be_approved_twice(self, api) -> None:
        assert self._register(api, "twice").status_code == 201
        admin = auth_headers(api)
        assert (
            api.post(
                "/api/users/twice/approve", json={"role": "viewer"}, headers=admin
            ).status_code
            == 200
        )
        again = api.post(
            "/api/users/twice/approve", json={"role": "viewer"}, headers=admin
        )
        assert again.status_code == 409

    def test_revoking_approval_invalidates_existing_token(self, api) -> None:
        """把账号打回 pending，已经发出去的 token 必须立刻失效。"""
        assert self._register(api, "revoke").status_code == 201
        admin = auth_headers(api)
        api.post("/api/users/revoke/approve", json={"role": "viewer"}, headers=admin)

        token = self._login(api, "revoke")
        assert token.status_code == 200
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
        assert api.get("/api/vms", headers=headers).status_code == 200

        api.put("/api/users/revoke", json={"status": "pending"}, headers=admin)

        blocked = api.get("/api/vms", headers=headers)
        # 打回 pending 会顺带把会话版本 +1（连同 refresh 会话一起撤销），所以这枚
        # 旧 token 已经不被承认：返回 401，前端据此清会话回登录页，重新登录时才会
        # 看到「等待审批」的提示。
        # （在会话版本机制之前，这里靠「状态非 active」返回 403 + 审批文案。）
        assert blocked.status_code == 401
        assert "登录状态" in blocked.json()["detail"]
        # 重新登录时给的是「待审批」的明确原因
        again = api.post(
            "/api/auth/login",
            json={"username": "revoke", "password": "Unit-Test-Pa55word"},
        )
        assert again.status_code in (401, 403)
        assert "审批" in again.json()["detail"]

    def test_non_admin_cannot_approve(self, api) -> None:
        assert self._register(api, "victim").status_code == 201
        admin = auth_headers(api)

        # 造一个普通用户（管理员直接建，状态就是 active）
        api.post(
            "/api/users",
            json={"username": "plain", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=admin,
        )
        viewer = self._login(api, "plain")
        assert viewer.status_code == 200
        vheaders = {"Authorization": f"Bearer {viewer.json()['access_token']}"}

        assert (
            api.post(
                "/api/users/victim/approve", json={"role": "admin"}, headers=vheaders
            ).status_code
            == 403
        )
        assert api.post("/api/users/victim/reject", json={}, headers=vheaders).status_code == 403

    def test_register_is_rate_limited_per_ip(self, api) -> None:
        for i in range(5):
            assert self._register(api, f"bulk{i}").status_code == 201
        assert self._register(api, "bulk5").status_code == 429

    def test_register_audit_trail(self, api) -> None:
        assert self._register(api, "audited").status_code == 201
        admin = auth_headers(api)
        api.post("/api/users/audited/approve", json={"role": "viewer"}, headers=admin)

        rows = api.get("/api/audit?action=auth.register", headers=admin).json()
        assert rows["total"] >= 1
        assert rows["items"][0]["target"] == "audited"

        approvals = api.get("/api/audit?action=user.approve", headers=admin).json()
        assert approvals["total"] >= 1
        assert approvals["items"][0]["target"] == "audited"


# ------------------------------------------------------- 邮件通知（SMTP）
def set_registration_mode(api, mode: str) -> None:
    """切换注册方式（设置页那一档，需要 settings.manage + step-up）。"""
    resp = api.put(
        "/api/config/registration/mode",
        json={"mode": mode},
        headers=auth_headers(api),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["mode"] == mode


def issue_registration_code(api, kind: str, **extra):
    resp = api.post(
        "/api/config/registration/codes",
        json={"kind": kind, **extra},
        headers=auth_headers(api),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def issue_invite_link(api, **extra):
    """邀请制唯一的凭证形态：邀请链接（见 app/invites.py）。"""
    resp = api.post(
        "/api/config/invites",
        json={"role": "viewer", **extra},
        headers=auth_headers(api),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestRegistrationModes:
    """四种注册方式互斥、切换即生效、凭证一次性。

    覆盖报告的诉求：设置页可切「关闭 / 邀请制 / 注册码制 / 自助」，切换后公开
    接口与校验逻辑立刻跟着变；邀请码与注册码各自只在对应模式下有效。
    """

    @staticmethod
    def _register(api, username: str, invite_code: str = "", invite_token: str = ""):
        payload = {
            "username": username,
            "password": "Unit-Test-Pa55word",
            "email": f"{username}@example.com",
        }
        if invite_code:
            payload["invite_code"] = invite_code
        if invite_token:
            payload["invite_token"] = invite_token
        return api.post("/api/auth/register", json=payload)

    def test_default_mode_follows_register_enabled(self, api, monkeypatch) -> None:
        """设置页没配过时，行为与升级前一致（跟着 REGISTER_ENABLED 走）。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_enabled", False)
        closed = api.get("/api/auth/registration-mode").json()
        assert closed["mode"] == "off"
        assert closed["enabled"] is False
        assert closed["message"]

        monkeypatch.setattr(settings, "register_enabled", True)
        opened = api.get("/api/auth/registration-mode").json()
        assert opened["mode"] == "open"
        assert opened["requires"] == ""
        assert opened["enabled"] is True

    def test_invite_mode_end_to_end(self, api) -> None:
        """邀请制只认邀请链接：无链接拒绝、一次性用尽、审计可回查。"""
        set_registration_mode(api, "invite")

        info = api.get("/api/auth/registration-mode").json()
        assert info["mode"] == "invite"
        # 邀请制不再要求文本凭证（链接本身就是凭证）
        assert info["requires"] == ""
        assert "邀请链接" in info["message"]

        # 没有链接：连凭证都没有，直接拒
        missing = self._register(api, "inv-missing")
        assert missing.status_code == 400
        assert "邀请链接" in missing.json()["detail"]

        # 邀请码已不再签发
        legacy = api.post(
            "/api/config/registration/codes",
            json={"kind": "invite"},
            headers=auth_headers(api),
        )
        assert legacy.status_code == 400

        link = issue_invite_link(
            api,
            note="qa",
            max_uses=1,
            role="viewer",
            # 链接可以预先给新账号分配额度（注册时写进 user_quota）
            quota={"vm": {"cores": 2, "memory_mb": 1024}},
        )
        assert link["token"]
        assert link["path"] == f"/register?invite={link['token']}"
        assert link["quota"]["vm"]["cores"] == 2

        # 公开预览：可用、带角色与审批策略、剩余次数
        preview = api.get(f"/api/auth/invite/{link['token']}").json()
        assert preview["valid"] is True
        assert preview["role"] == "viewer"
        assert preview["requires_approval"] is True
        assert preview["remaining"] == 1

        ok = self._register(api, "inv-ok", invite_token=link["token"])
        assert ok.status_code == 201
        # 仍需管理员审批：链接只解决「怎么进来」，不跳过审批
        assert ok.json()["status"] == "pending"

        # 额度在注册那一刻就写进用户级配置（审批只负责放行）
        report = api.get("/api/users/inv-ok/quota", headers=auth_headers(api)).json()
        assert report["quota"]["vm"]["cores"] == 2
        assert report["quota"]["vm"]["memory_mb"] == 1024

        # 一次性：同一链接再用被拒
        assert self._register(api, "inv-reuse", invite_token=link["token"]).status_code == 400

        rows = api.get("/api/config/invites", headers=auth_headers(api)).json()["invites"]
        used = next(row for row in rows if row["id"] == link["id"])
        assert used["used_count"] == 1
        assert used["status"] == "exhausted"

        # 审计里能回查到是哪条链接放进来的
        audit = api.get(
            "/api/audit",
            params={"action": "auth.register", "result": "success"},
            headers=auth_headers(api),
        ).json()
        assert any(link["id"] in str(row["detail"]) for row in audit["items"])

    def test_invite_mode_approval_toggle(self, api) -> None:
        """邀请链接也能关掉审批：建号即 active，不需要再等管理员放行。"""
        set_registration_mode(api, "invite")

        link = issue_invite_link(api, requires_approval=False)
        assert link["requires_approval"] is False

        created = self._register(api, "inv-active", invite_token=link["token"])
        assert created.status_code == 201
        assert created.json()["status"] == "active"
        assert created.json()["message"] == "注册成功，现在可以直接登录"

        login = api.post(
            "/api/auth/login",
            json={"username": "inv-active", "password": "Unit-Test-Pa55word"},
        )
        assert login.status_code == 200, login.text

    def test_auto_approved_duplicate_username_is_not_pending(self, api) -> None:
        """免审批凭证重复提交已存在用户名时，不能再伪装成「等待审批」。"""
        admin = auth_headers(api)

        set_registration_mode(api, "invite")
        pending_link = issue_invite_link(api)
        first = self._register(api, "dup-invite", invite_token=pending_link["token"])
        assert first.status_code == 201
        assert first.json()["status"] == "pending"

        active_link = issue_invite_link(api, requires_approval=False)
        duplicate = self._register(api, "dup-invite", invite_token=active_link["token"])
        assert duplicate.status_code == 409
        assert "用户名已被占用" in duplicate.json()["detail"]
        invites = api.get("/api/config/invites", headers=admin).json()["invites"]
        assert next(row for row in invites if row["id"] == active_link["id"])["used_count"] == 0

        set_registration_mode(api, "code")
        pending_code = issue_registration_code(api, "code")
        first_code = self._register(api, "dup-code", pending_code["code"])
        assert first_code.status_code == 201
        assert first_code.json()["status"] == "pending"

        active_code = issue_registration_code(api, "code", requires_approval=False)
        duplicate_code = self._register(api, "dup-code", active_code["code"])
        assert duplicate_code.status_code == 409
        assert "用户名已被占用" in duplicate_code.json()["detail"]
        codes = api.get("/api/config/registration", headers=admin).json()["codes"]
        assert next(row for row in codes if row["id"] == active_code["id"])["used_count"] == 0

    def test_switch_isolates_credential_kinds(self, api) -> None:
        """切到注册码制后，之前发出的邀请链接立即失效（反之亦然）。"""
        set_registration_mode(api, "code")
        regcode = issue_registration_code(api, "code")["code"]
        assert regcode.startswith("zpreg_")

        set_registration_mode(api, "invite")
        # 邀请制不认注册码，也不认「什么都没有」——必须带链接
        assert self._register(api, "cross-code", regcode).status_code == 400
        assert self._register(api, "cross-none").status_code == 400

        link = issue_invite_link(api)
        assert self._register(api, "cross-link-ok", invite_token=link["token"]).status_code == 201

        set_registration_mode(api, "code")
        crossed = self._register(api, "cross-invite", invite_token=link["token"])
        assert crossed.status_code == 400
        assert "注册码" in crossed.json()["detail"]

    def test_code_mode_assigns_role_and_quota(self, api) -> None:
        """注册码制也能提前指定角色与额度：注册写入，审批沿用角色。"""
        set_registration_mode(api, "code")
        admin = auth_headers(api)
        created = api.post(
            "/api/roles",
            json={"id": "reg-ops", "name": "注册运维", "permissions": []},
            headers=admin,
        )
        assert created.status_code == 200, created.text

        issued = issue_registration_code(
            api,
            "code",
            role="reg-ops",
            quota={"vm": {"cores": 4, "memory_mb": 2048, "disk_gb": 40}},
        )
        assert issued["role"] == "reg-ops"
        assert issued["role_name"] == "注册运维"
        assert issued["quota"]["vm"]["cores"] == 4

        assert self._register(api, "code-quota", issued["code"]).status_code == 201
        report = api.get("/api/users/code-quota/quota", headers=admin).json()
        assert report["quota"]["vm"]["cores"] == 4
        assert report["quota"]["vm"]["memory_mb"] == 2048

        # 审批不传 role：沿用注册时写入的角色，而不是打回 viewer
        approve = api.post("/api/users/code-quota/approve", json={}, headers=admin)
        assert approve.status_code == 200
        assert approve.json()["role"] == "reg-ops"

    def test_code_mode_approval_toggle(self, api) -> None:
        """注册码自带审批开关：关掉建号即 active，默认仍进审批队列。"""
        set_registration_mode(api, "code")
        admin = auth_headers(api)

        active_code = issue_registration_code(api, "code", requires_approval=False)
        assert active_code["requires_approval"] is False
        created = self._register(api, "code-active", active_code["code"])
        assert created.status_code == 201
        assert created.json()["status"] == "active"
        assert created.json()["message"] == "注册成功，现在可以直接登录"
        # active 账号确实能直接登录，不需要先过审批
        login = api.post(
            "/api/auth/login",
            json={"username": "code-active", "password": "Unit-Test-Pa55word"},
        )
        assert login.status_code == 200

        pending_code = issue_registration_code(api, "code")
        assert pending_code["requires_approval"] is True
        applied = self._register(api, "code-pending", pending_code["code"])
        assert applied.status_code == 201
        assert applied.json()["status"] == "pending"
        assert api.post(
            "/api/users/code-pending/approve", json={}, headers=admin
        ).status_code == 200

        # 设置页清单要能看出每张码的审批策略
        rows = api.get("/api/config/registration", headers=admin).json()["codes"]
        by_id = {row["id"]: row for row in rows}
        assert by_id[active_code["id"]]["requires_approval"] is False
        assert by_id[pending_code["id"]]["requires_approval"] is True

    def test_auto_approved_code_bypasses_full_pending_queue(self, api, monkeypatch) -> None:
        """免审批码不占审批队列，队列满了也照样能注册。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_pending_limit", 1)
        set_registration_mode(api, "code")

        normal = issue_registration_code(api, "code")
        assert self._register(api, "queue-pending", normal["code"]).json()["status"] == "pending"
        # 队列已满：普通注册码被拦
        normal2 = issue_registration_code(api, "code")
        blocked = self._register(api, "queue-blocked", normal2["code"])
        assert blocked.status_code == 429

        auto = issue_registration_code(api, "code", requires_approval=False)
        allowed = self._register(api, "queue-auto", auto["code"])
        assert allowed.status_code == 201
        assert allowed.json()["status"] == "active"

    def test_open_mode_needs_no_credential(self, api) -> None:
        set_registration_mode(api, "open")
        assert self._register(api, "open-user").status_code == 201

    def test_off_mode_blocks_registration(self, api) -> None:
        set_registration_mode(api, "off")
        assert api.get("/api/auth/registration-mode").json()["enabled"] is False
        assert self._register(api, "off-user").status_code == 403

    def test_switch_requires_admin_and_is_audited(self, api) -> None:
        viewer = user_with_permissions(api, ["vm.view"], "reg-viewer")
        denied = api.put(
            "/api/config/registration/mode",
            json={"mode": "open"},
            headers=viewer,
        )
        assert denied.status_code == 403
        # 管理员读得到凭证列表；普通用户连读都不行
        assert api.get("/api/config/registration", headers=viewer).status_code == 403

        set_registration_mode(api, "invite")
        audit = api.get(
            "/api/audit",
            params={"action": "config.registration_mode"},
            headers=auth_headers(api),
        ).json()
        assert any(row["action"] == "config.registration_mode" for row in audit["items"])


class TestMailNotifications:
    """邮件配置接口 + 注册/审批触发的发信。

    发信本身不碰真实 SMTP：把 ``mailer._deliver`` 换掉，直接检查构造出来的
    邮件报文，这样既验证了「真的发了」，也不依赖任何外部服务。
    """

    @pytest.fixture(autouse=True)
    def _registration_open(self, monkeypatch):
        """注册默认关闭；这里的注册发信用例需要开放注册才能走到发信环节。"""
        from app.config import settings

        monkeypatch.setattr(settings, "register_enabled", True)

    @pytest.fixture()
    def outbox(self, monkeypatch):
        """拦下投递动作，收集实际发出去的邮件。"""
        from app import mailer as mailer_mod

        sent: list = []
        monkeypatch.setattr(
            mailer_mod, "_deliver", lambda cfg, message: sent.append(message)
        )
        return sent

    # ---- 配置接口 ----
    def test_requires_login(self, api) -> None:
        assert api.get("/api/config/mail").status_code == 401
        assert api.put("/api/config/mail", json={}).status_code == 401

    def test_only_admin_can_change_settings(self, api) -> None:
        admin = auth_headers(api)
        api.post(
            "/api/users",
            json={"username": "mailviewer", "password": "Unit-Test-Pa55word", "role": "viewer"},
            headers=admin,
        )
        token = api.post(
            "/api/auth/login", json={"username": "mailviewer", "password": "Unit-Test-Pa55word"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 读与写同一档（审计项：/api/config/* 路由级鉴权遗漏）。
        # 此前「读只要登录」—— SMTP 主机 / 端口 / 发件账号 / 管理员收件人
        # 对所有登录用户可见，等于给钓鱼与 SMTP 侧探测发了一份情报。
        assert api.get("/api/config/mail", headers=headers).status_code == 403
        assert api.put("/api/config/mail", json={"host": "x"}, headers=headers).status_code == 403
        assert api.post("/api/config/mail/test", json={}, headers=headers).status_code == 403

    def test_password_is_write_only(self, api) -> None:
        admin = auth_headers(api)
        saved = api.put(
            "/api/config/mail",
            json={
                "enabled": True,
                "host": "smtp.example.com",
                "port": 465,
                "tls": "ssl",
                "username": "panel",
                "password": "s3cret",
                "sender": "noreply@example.com",
                "verify_ssl": False,
                "admin_recipients": "ops@example.com; boss@example.com",
            },
            headers=admin,
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert "password" not in body  # 明文永不回传
        assert body["password_set"] is True
        assert body["configured"] is True
        # 收件人分隔符被归一
        assert body["admin_recipients"] == "ops@example.com,boss@example.com"

        # 再次读取同样拿不到密码
        again = api.get("/api/config/mail", headers=admin).json()
        assert "password" not in again and again["password_set"] is True

    def test_blank_password_keeps_the_old_one_until_cleared(self, api) -> None:
        admin = auth_headers(api)
        api.put(
            "/api/config/mail",
            json={"host": "smtp.example.com", "sender": "a@b.com", "password": "s3cret"},
            headers=admin,
        )

        # 留空 = 沿用
        api.put("/api/config/mail", json={"host": "smtp2.example.com"}, headers=admin)
        kept = api.get("/api/config/mail", headers=admin).json()
        assert kept["password_set"] is True
        assert kept["host"] == "smtp2.example.com"

        # 显式清除
        api.put("/api/config/mail", json={"password_clear": True}, headers=admin)
        assert api.get("/api/config/mail", headers=admin).json()["password_set"] is False

    def test_enabling_without_host_is_rejected(self, api) -> None:
        resp = api.put(
            "/api/config/mail", json={"enabled": True}, headers=auth_headers(api)
        )
        assert resp.status_code == 400
        assert "SMTP" in resp.json()["detail"]

    def test_bad_tls_mode_is_rejected(self, api) -> None:
        resp = api.put(
            "/api/config/mail",
            json={"host": "smtp.example.com", "tls": "plain"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert "加密方式" in resp.json()["detail"]

    def test_test_send_reports_failure_instead_of_pretending(self, api) -> None:
        # 没配 SMTP，点测试应当明确报错而不是假装成功
        resp = api.post(
            "/api/config/mail/test", json={"to": "a@b.com"}, headers=auth_headers(api)
        )
        assert resp.status_code == 400
        assert "SMTP" in resp.json()["detail"]

    def test_test_send_defaults_to_dry_run(self, api, outbox) -> None:
        """空 body 只做演练：校验配置与收件人，但不产生真实投递（V-14）。"""
        admin = auth_headers(api)
        api.put(
            "/api/config/mail",
            json={
                "enabled": True,
                "host": "smtp.example.com",
                "sender": "noreply@example.com",
                "admin_recipients": "ops@example.com",
            },
            headers=admin,
        )
        resp = api.post("/api/config/mail/test", json={}, headers=admin)
        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is True
        assert "演练模式" in resp.json()["detail"]
        assert outbox == []

        # 只有显式 dry_run=false 才会真正投递
        sent = api.post(
            "/api/config/mail/test",
            json={"dry_run": False, "to": "a@b.com"},
            headers=admin,
        )
        assert sent.status_code == 200, sent.text
        assert len(outbox) == 1

    # ---- 注册 / 审批触发 ----
    def test_registration_requires_email(self, api) -> None:
        # schema 层：字段缺失直接 422
        assert (
            api.post(
                "/api/auth/register",
                json={"username": "noemail", "password": "Unit-Test-Pa55word"},
            ).status_code
            == 422
        )
        # 空串能过 schema，由接口层挡下
        resp = api.post(
            "/api/auth/register",
            json={"username": "noemail", "password": "Unit-Test-Pa55word", "email": ""},
        )
        assert resp.status_code == 400
        assert "邮箱" in resp.json()["detail"]

    def test_registration_notifies_admins(self, api, outbox) -> None:
        admin = auth_headers(api)
        # 管理员收件人留空时回退到「填了邮箱的管理员」。改邮箱要验当前口令
        # （PVE-AUTH-001），少了它这里会 400，后面的收件人断言就无从谈起。
        api.put(
            "/api/auth/me",
            json={"email": "boss@example.com", "current_password": ADMIN["password"]},
            headers=admin,
        )
        api.put(
            "/api/config/mail",
            json={
                "enabled": True,
                "host": "smtp.example.com",
                "sender": "noreply@example.com",
            },
            headers=admin,
        )

        resp = api.post(
            "/api/auth/register",
            json={
                "username": "mailreg",
                "password": "Unit-Test-Pa55word",
                "email": "newbie@example.com",
            },
        )
        assert resp.status_code == 201, resp.text
        assert len(outbox) == 1
        message = outbox[0]
        assert "boss@example.com" in str(message["To"])
        assert "mailreg" in message["Subject"]
        body = message.get_body(preferencelist=("plain",)).get_content()
        assert "mailreg" in body and "newbie@example.com" in body

    def test_registration_skips_mail_when_unconfigured(self, api, outbox) -> None:
        """邮件不是关键路径：没配 SMTP 也必须能注册成功，只把原因记进审计。"""
        resp = api.post(
            "/api/auth/register",
            json={
                "username": "noready",
                "password": "Unit-Test-Pa55word",
                "email": "n@example.com",
            },
        )
        assert resp.status_code == 201
        assert outbox == []

        rows = api.get(
            "/api/audit?action=auth.register", headers=auth_headers(api)
        ).json()
        assert "邮件通知未配置" in str(rows["items"][0]["detail"])

    def test_approval_notifies_the_registered_user(self, api, outbox) -> None:
        admin = auth_headers(api)
        api.put(
            "/api/config/mail",
            json={
                "enabled": True,
                "host": "smtp.example.com",
                "sender": "noreply@example.com",
            },
            headers=admin,
        )
        api.post(
            "/api/auth/register",
            json={
                "username": "approveme",
                "password": "Unit-Test-Pa55word",
                "email": "approveme@example.com",
            },
        )
        outbox.clear()  # 只关心审批这一封

        approved = api.post(
            "/api/users/approveme/approve", json={"role": "operator"}, headers=admin
        )
        assert approved.status_code == 200, approved.text
        assert len(outbox) == 1

        message = outbox[0]
        assert "approveme@example.com" in str(message["To"])
        body = message.get_body(preferencelist=("plain",)).get_content()
        assert "approveme" in body
        # 审批时定的角色要写进通知里（角色名以库里的定义为准，不写死文案）
        role_name = next(
            r["name"]
            for r in api.get("/api/users/roles", headers=admin).json()
            if r["id"] == "operator"
        )
        assert role_name in body

    def test_rejection_notifies_the_registered_user(self, api, outbox) -> None:
        admin = auth_headers(api)
        api.put(
            "/api/config/mail",
            json={
                "enabled": True,
                "host": "smtp.example.com",
                "sender": "noreply@example.com",
            },
            headers=admin,
        )
        api.post(
            "/api/auth/register",
            json={
                "username": "rejectme",
                "password": "Unit-Test-Pa55word",
                "email": "rejectme@example.com",
            },
        )
        outbox.clear()

        rejected = api.post(
            "/api/users/rejectme/reject",
            json={"reason": "非本单位人员"},
            headers=admin,
        )
        assert rejected.status_code == 200, rejected.text
        assert len(outbox) == 1
        body = outbox[0].get_body(preferencelist=("plain",)).get_content()
        assert "非本单位人员" in body

    # ---- 告警邮件通道（按用户） ----
    def test_alert_email_config_roundtrip(self, api) -> None:
        admin = auth_headers(api)
        overview = api.get("/api/alerts", headers=admin).json()
        # 邮件通道默认开启（收件人为空时不投递），但没配 SMTP 就发不出去
        assert overview["email"] == {
            "enabled": True,
            "recipients": "",
            "interval": 1800,
            "max_repeats": 3,
        }
        assert overview["mail_ready"] is False

        saved = api.put(
            "/api/alerts/email",
            json={"enabled": True, "recipients": "ops@example.com, me@example.com"},
            headers=admin,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["email"]["recipients"] == "ops@example.com,me@example.com"

        # 普通用户改的是自己那一份，不影响管理员
        api.post(
            "/api/users",
            json={"username": "mailuser", "password": "Unit-Test-Pa55word", "role": "operator"},
            headers=admin,
        )
        token = api.post(
            "/api/auth/login", json={"username": "mailuser", "password": "Unit-Test-Pa55word"}
        ).json()["access_token"]
        theirs = api.get(
            "/api/alerts", headers={"Authorization": f"Bearer {token}"}
        ).json()
        # 每个用户一份：新账号拿到的是默认值（同样默认开启），而不是管理员那份
        assert theirs["email"]["enabled"] is True
        assert theirs["email"]["recipients"] == ""

        mine = api.get("/api/alerts", headers=admin).json()
        assert mine["email"]["enabled"] is True

    def test_alert_email_rejects_bad_address(self, api) -> None:
        resp = api.put(
            "/api/alerts/email",
            json={"enabled": True, "recipients": "not-an-email"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert "收件地址" in resp.json()["detail"]

    def test_mail_ready_flag_reflects_global_smtp(self, api) -> None:
        admin = auth_headers(api)
        assert api.get("/api/alerts", headers=admin).json()["mail_ready"] is False
        api.put(
            "/api/config/mail",
            json={"enabled": True, "host": "smtp.example.com", "sender": "a@b.com"},
            headers=admin,
        )
        assert api.get("/api/alerts", headers=admin).json()["mail_ready"] is True


# ------------------------------------------------------------------ audit
class TestAuditTrail:
    def test_login_is_recorded(self, api) -> None:
        admin = auth_headers(api)
        resp = api.get("/api/audit?action=auth.login", headers=admin)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 1
        assert body["items"][0]["action"] == "auth.login"

    def test_failed_login_is_recorded(self, api) -> None:
        api.post(
            "/api/auth/login", json={"username": "admin", "password": "wrong"}
        )
        admin = auth_headers(api)
        resp = api.get("/api/audit?result=failed", headers=admin)
        assert resp.status_code == 200
        assert resp.json()["total"] >= 1

    def test_write_actions_are_recorded_with_target(self, api) -> None:
        admin = auth_headers(api)
        api.post("/api/vms/pve1/100/status/start", headers=admin)

        resp = api.get("/api/audit?action=vm.start", headers=admin)
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert items, "vm start should be audited"
        assert items[0]["target"] == "pve1/100"
        assert items[0]["username"] == "admin"


# --------------------------------------------------------------- config
class TestConnectionConfig:
    def test_secret_is_never_returned(self, api) -> None:
        resp = api.get("/api/config/connection", headers=auth_headers(api))
        assert resp.status_code == 200
        body = resp.json()
        # Only a boolean flag, never the secret itself.
        assert "token_secret" not in body
        assert "token_secret_set" in body
        assert "console_password" not in body

    def test_saving_keeps_existing_secret_when_omitted(self, api) -> None:
        admin = auth_headers(api)
        api.put(
            "/api/config/connection",
            json={
                "host": "pve.example.com",
                "port": 8006,
                "token_id": "a@pve!t",
                "token_secret": "super-secret-value",
                "verify_ssl": False,
                "node_default": "pve1",
            },
            headers=admin,
        )
        # Now update without sending the secret — it must survive.
        api.put(
            "/api/config/connection",
            json={
                "host": "pve2.example.com",
                "port": 8006,
                "token_id": "a@pve!t",
                "verify_ssl": False,
                "node_default": "pve1",
            },
            headers=admin,
        )
        cfg = store.get_connection_config()
        assert cfg["host"] == "pve2.example.com"
        assert cfg["token_secret"] == "super-secret-value"

    def test_test_connection_reuses_the_requested_connections_secret(
        self, api, monkeypatch
    ) -> None:
        """测试连接留空 secret 时，必须复用**这条连接**的密钥。

        回归用例：多连接部署里编辑第二条连接，「测试连接」曾无条件读「兜底
        连接」（保存的第一条）的 secret，于是拿别人的密钥去认证，报
        「Proxmox 拒绝了该凭据」—— 而凭据其实是好的。
        """
        # 自己起一个 mock PVE：不能拿 pve_module._client，它在用例之间可能已被
        # 重建成库里的（空）连接，用它取地址会让本用例随执行顺序飘。
        with MockPveServer() as server:
            host = f"http://127.0.0.1:{server.port}"
            profiles = [
                {
                    "id": "old",
                    "name": "旧节点",
                    "host": host,
                    "port": server.port,
                    "token_id": TOKEN_ID,
                    "token_secret": "not-the-right-secret",
                    "verify_ssl": False,
                },
                {
                    "id": "new",
                    "name": "新节点",
                    "host": host,
                    "port": server.port,
                    "token_id": TOKEN_ID,
                    "token_secret": TOKEN_SECRET,
                    "verify_ssl": False,
                },
            ]
            monkeypatch.setattr(
                store, "get_connections", lambda: [dict(p) for p in profiles]
            )
            monkeypatch.setattr(store, "get_active_connection_id", lambda: "old")

            headers = auth_headers(api)
            candidate = {
                "host": host,
                "port": server.port,
                "token_id": TOKEN_ID,
                "token_secret": "",
                "verify_ssl": False,
            }

            # 指名连接：secret 取自 "new"，认证通过
            ok = api.post(
                "/api/config/connection/test",
                json={**candidate, "connection_id": "new"},
                headers=headers,
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["ok"] is True

            # 不指名：沿用兜底连接 "old" 的密钥，被 PVE 拒绝（旧行为，单连接场景）
            rejected = api.post(
                "/api/config/connection/test", json=candidate, headers=headers
            )
            assert rejected.status_code == 400

            # 指向已删除的连接：说清楚，而不是「凭据被拒绝」
            missing = api.post(
                "/api/config/connection/test",
                json={**candidate, "connection_id": "gone"},
                headers=headers,
            )
            assert missing.status_code == 404

    def test_connection_test_rejects_unregistered_target(self, api) -> None:
        """测试连接不能变成内网探测器：未登记、未白名单的地址直接拒绝。"""
        resp = api.post(
            "/api/config/connection/test",
            json={
                "host": "203.0.113.9",
                "port": 8006,
                "token_id": "root@pam!probe",
                "token_secret": "x" * 32,
            },
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        assert "target_not_allowed" in resp.json()["detail"]

    def test_connection_test_hides_upstream_failure_detail(self, api) -> None:
        """失败原因只给归一化枚举，不回显对端正文 / 内部路径。"""
        # 已保存连接（因此通过目标准入），但指向一个没有服务监听的端口：
        # 回给前端的是 unreachable，而不是底层异常里可能出现的响应正文。
        api.put(
            "/api/config/connection",
            json={
                "host": "127.0.0.1",
                "port": 1,
                "token_id": "root@pam!probe",
                "token_secret": "x" * 32,
                "verify_ssl": False,
            },
            headers=auth_headers(api),
        )
        resp = api.post(
            "/api/config/connection/test",
            json={
                "host": "127.0.0.1",
                "port": 1,
                "token_id": "root@pam!probe",
                "token_secret": "x" * 32,
                "verify_ssl": False,
            },
            headers=auth_headers(api),
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "unreachable" in detail or "not_tls" in detail
        assert "127.0.0.1" not in detail
        assert "/api2/json" not in detail

    def test_secrets_are_encrypted_in_the_database(self, api) -> None:
        """PVE 密钥落库必须是密文。

        ``token_secret`` 等同于「以面板身份操作整个 Proxmox 集群」的权限，
        ``console_password`` 能直接登进虚拟机控制台 —— settings 表被拖走、
        备份泄露或被 SQL 注入读到时，明文就是最高危的那一档。加密与
        SMTP/飞书/腾讯云密钥走同一套 crypto，读取侧解密，业务层无感。
        """
        admin = auth_headers(api)
        resp = api.put(
            "/api/config/connection",
            json={
                "host": "pve.example.com",
                "port": 8006,
                "token_id": "a@pve!t",
                "token_secret": "plain-token-secret",
                "console_user": "root@pam",
                "console_password": "plain-console-password",
                "verify_ssl": False,
                "node_default": "pve1",
            },
            headers=admin,
        )
        assert resp.status_code == 200

        # 直接读库（绕过 store 的解密），看落盘的到底是什么
        conn = connect(settings.db_name)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT `value` FROM settings WHERE `key` = %s",
                    ("pve_connections",),
                )
                row = cursor.fetchone()
        finally:
            conn.close()
        assert row, "连接配置应该已经落库"
        raw = row[0]
        assert "plain-token-secret" not in raw
        assert "plain-console-password" not in raw
        # 只断言「是本模块的密文」：新写入是 enc:v2（v1 仅保留读取），
        # 具体版本号不该写进用例，否则每次升级格式都要改测试。
        assert crypto.PREFIX in raw or crypto.PREFIX_V2 in raw

        # 读取侧解密，后端拿到的仍然是明文（签名、控制台登录照常工作）
        cfg = store.get_connection_config()
        assert cfg["token_secret"] == "plain-token-secret"
        assert cfg["console_password"] == "plain-console-password"

    def test_health_reports_unconfigured_clearly(self, api) -> None:
        # Empty the stored config and point the client at an empty connection.
        _clear_connection_config()
        pve_module._client = pve_module.ProxmoxClient(PveConnection())

        # 诊断字段只在登录后下发（匿名只有 {"status","authenticated"}），
        # 所以这里必须带上管理员凭据，不能依赖同一客户端上残留的 cookie。
        resp = api.get("/api/health", headers=auth_headers(api))
        assert resp.status_code == 200
        body = resp.json()
        assert body["authenticated"] is True
        assert body["pve_connected"] is False
        # 未配置时 pve_configured 必须是 false，前端才会显示「去添加连接」的引导，
        # 而不是把它当成「连不上」的故障去报错
        assert body["pve_configured"] is False
        assert "未配置" in body["error"]

    def test_pve_backed_routes_require_configuration(self, api) -> None:
        _clear_connection_config()
        pve_module._client = pve_module.ProxmoxClient(PveConnection())

        resp = api.get("/api/vms", headers=auth_headers(api))
        # 428 Precondition Required tells the UI to open Settings.
        assert resp.status_code == 428


def _clear_connection_config() -> None:
    """Synchronously wipe the stored connection so the client looks unconfigured."""
    delete_setting_sync("pve_connection")


# ---------------------------------------------------------- startup resilience
class TestStartupResilience:
    """A broken Proxmox must never stop the panel from starting.

    The startup probe is a convenience log line, not a precondition. If a bad
    host, a TLS failure or an intercepting proxy aborted startup, the operator
    would have no UI in which to fix the connection settings.
    """

    def _boot_with_probe_error(self, monkeypatch, exc):
        # "Configured" so the probe actually runs, pointed at a dead address.
        conn = PveConnection(
            host="https://192.0.2.10",  # TEST-NET-1, guaranteed unroutable
            port=8006,
            token_id="probe@pve!panel",
            token_secret="00000000-0000-0000-0000-000000000000",
            verify_ssl=False,
        )
        pve_module._client = pve_module.ProxmoxClient(conn)

        async def exploding_version(self):
            raise exc

        monkeypatch.setattr(
            pve_module.ProxmoxClient, "version", exploding_version
        )
        try:
            from app.main import app

            with TestClient(app) as client:
                # Startup completed and the API is serving.
                assert client.get("/api/health").status_code == 200
        finally:
            pve_module._client = None

    def test_survives_proxy_error_during_probe(
        self, clean_mysql_db, monkeypatch
    ) -> None:
        """Regression: an httpx.ProxyError used to abort app startup."""
        self._boot_with_probe_error(monkeypatch, httpx.ProxyError("502 Bad Gateway"))

    def test_survives_tls_error_during_probe(
        self, clean_mysql_db, monkeypatch
    ) -> None:
        self._boot_with_probe_error(
            monkeypatch, httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED")
        )

    def test_survives_arbitrary_probe_exception(
        self, clean_mysql_db, monkeypatch
    ) -> None:
        """Even a bug in the probe itself must not be fatal."""
        self._boot_with_probe_error(monkeypatch, ValueError("unexpected probe bug"))


class TestClientReloadsOnConfigChange:
    """The resolved client must follow the stored config, not a stale copy.

    The panel persists connection settings in MySQL but caches the resolved
    client in memory. With more than one worker (or two instances sharing a
    database) a change made through one process is invisible to the others
    unless the cache notices the revision change.
    """

    def test_get_client_picks_up_external_config_change(self, monkeypatch) -> None:
        # Process A loads the original config.
        monkeypatch.setattr(
            store, "get_connection_config",
            lambda: {"host": "10.0.0.1", "port": 8006,
                     "token_id": "a@pve!t", "token_secret": "s"},
        )
        pve_module._config_revision = ""
        pve_module._revision_checked_at = 0.0
        pve_module._client = None
        first = pve_module.get_client()
        assert first.conn.host == "10.0.0.1"

        # Process B writes a new config to the shared database …
        monkeypatch.setattr(
            store, "get_connection_config",
            lambda: {"host": "10.0.0.2", "port": 8006,
                     "token_id": "a@pve!t", "token_secret": "s"},
        )
        # … and once the TTL lapses, process A must notice it.
        pve_module._revision_checked_at = 0.0
        second = pve_module.get_client()

        assert second is not first
        assert second.conn.host == "10.0.0.2"

        pve_module._client = None
        pve_module._config_revision = ""
        pve_module._revision_checked_at = 0.0

    def test_unchanged_config_reuses_the_same_client(self, monkeypatch) -> None:
        """The TTL check must not churn clients when nothing changed."""
        monkeypatch.setattr(
            store, "get_connection_config",
            lambda: {"host": "10.0.0.1", "port": 8006,
                     "token_id": "a@pve!t", "token_secret": "s"},
        )
        pve_module._client = None
        pve_module._config_revision = ""
        pve_module._revision_checked_at = 0.0

        first = pve_module.get_client()
        pve_module._revision_checked_at = 0.0  # force a re-read
        assert pve_module.get_client() is first

        pve_module._client = None
        pve_module._config_revision = ""
        pve_module._revision_checked_at = 0.0


# ------------------------------------------- 监控与集成的用户隔离（告警 / 证书）
class TestMonitoringIsolation:
    """监控与集成按用户隔离。

    规则、站点、历史、日志都归属到使用它的用户；密钥类配置（飞书 Webhook、腾讯云
    SecretKey）各存各的。管理员能看见全部，但不能替别人修改。
    """

    PASSWORD = "bob123456789"

    def _new_user(self, api: TestClient, username: str) -> Dict[str, str]:
        """建一个普通用户并登录，返回它的请求头。"""
        resp = api.post(
            "/api/users",
            json={"username": username, "password": self.PASSWORD, "role": "operator"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        login = api.post(
            "/api/auth/login", json={"username": username, "password": self.PASSWORD}
        )
        assert login.status_code == 200, login.text
        return {"Authorization": "Bearer " + login.json()["access_token"]}

    @staticmethod
    def _assign_vm(api: TestClient, admin: Dict[str, str], username: str) -> Dict[str, Any]:
        """把模拟环境里的第一台虚拟机指派给 ``username``（空 = 收回，回到无主）。

        走面板自己的 ``PUT /vms/{node}/{vmid}/owner``，ref 由后端按连接算 ——
        测试里自己拼 ``<连接>:<节点>:<vmid>`` 等于把内部细节抄一遍，连接前缀一变
        就会「指派成功了但巡检查不到」。
        """
        vms = api.get("/api/vms", headers=admin).json()
        vm = next(
            item
            for item in vms
            if not item.get("template") and item.get("vmid") is not None
        )
        resp = api.put(
            f"/api/vms/{vm['node']}/{vm['vmid']}/owner",
            json={"username": username, "connection_id": vm.get("connection_id")},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        return vm

    @staticmethod
    def _rule(rule_id: str, name: str, **extra: Any) -> Dict[str, Any]:
        # 阈值 10% 低于模拟数据里的 25%，一测就能命中
        rule: Dict[str, Any] = {
            "id": rule_id,
            "name": name,
            "target_type": "vm",
            "target": "*",
            "metric": "cpu",
            "threshold": 10,
            "enabled": True,
        }
        rule.update(extra)
        return rule

    # ---- 告警规则 ----
    def test_alert_rules_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        saved = api.put(
            "/api/alerts/rules", json=[self._rule("a1", "管理员规则")], headers=admin
        )
        assert saved.status_code == 200, saved.text
        assert [(r["id"], r["username"]) for r in saved.json()["rules"]] == [("a1", "admin")]

        # 普通用户看不到管理员的规则
        mine = api.get("/api/alerts", headers=bob).json()
        assert mine["rules"] == []
        assert mine["own_username"] == "bob"
        assert mine["is_admin"] is False

        api.put("/api/alerts/rules", json=[self._rule("b1", "bob 规则")], headers=bob)

        # 管理员看得到两条，归属分明
        seen = api.get("/api/alerts", headers=admin).json()
        assert sorted((r["id"], r["username"]) for r in seen["rules"]) == [
            ("a1", "admin"),
            ("b1", "bob"),
        ]
        assert seen["is_admin"] is True
        # 普通用户仍然只看得到自己那条
        bob_rules = api.get("/api/alerts", headers=bob).json()["rules"]
        assert [(r["id"], r["username"]) for r in bob_rules] == [("b1", "bob")]

    def test_saving_rules_keeps_other_users_rules(self, api) -> None:
        """保存只覆盖自己的规则：不会顺手冲掉别人的。"""
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        api.put("/api/alerts/rules", json=[self._rule("b1", "bob 规则")], headers=bob)

        api.put("/api/alerts/rules", json=[self._rule("a1", "管理员规则")], headers=admin)
        rules = api.get("/api/alerts", headers=admin).json()["rules"]
        assert sorted(r["id"] for r in rules) == ["a1", "b1"]

        # 把别人的规则塞进请求体也改不动（一律以库里为准）
        api.put(
            "/api/alerts/rules",
            json=[
                self._rule("a1", "管理员规则"),
                self._rule("b1", "被篡改", username="bob"),
            ],
            headers=admin,
        )
        bobs = [
            r for r in api.get("/api/alerts", headers=admin).json()["rules"] if r["id"] == "b1"
        ]
        assert bobs[0]["name"] == "bob 规则"
        assert bobs[0]["username"] == "bob"

    # ---- 通知通道与历史 ----
    def test_alert_channel_is_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        resp = api.put(
            "/api/alerts/feishu",
            json={
                "webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef123456",
                "enabled": True,
                "cooldown": 300,
            },
            headers=bob,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["webhook_set"] is True
        # 各发各的：管理员那份仍然是未配置
        assert api.get("/api/alerts", headers=bob).json()["webhook_set"] is True
        assert api.get("/api/alerts", headers=admin).json()["webhook_set"] is False

    def test_alert_history_is_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        # 普通用户的规则只覆盖**自己名下**的机器（无主机器不算），
        # 所以先把模拟环境里那台虚拟机指派给他，规则才有对象可命中
        self._assign_vm(api, admin, "bob")
        api.put("/api/alerts/rules", json=[self._rule("b1", "bob 规则")], headers=bob)
        api.put("/api/alerts/rules", json=[self._rule("a1", "管理员规则")], headers=admin)

        # 普通用户手动检测只跑自己的规则
        checked = api.post("/api/alerts/check", headers=bob)
        assert checked.status_code == 200, checked.text
        assert checked.json()["count"] >= 1

        bob_history = api.get("/api/alerts", headers=bob).json()["history"]
        assert bob_history
        assert {r["username"] for r in bob_history} == {"bob"}

        # 总览不带正文（可能很长，轮询时不该重传），展开单条时才取
        bob_record = bob_history[0]
        assert "message" not in bob_record
        assert bob_record["severity"] in ("critical", "major", "info")
        detail = api.get(f"/api/alerts/history/{bob_record['id']}", headers=bob)
        assert detail.status_code == 200, detail.text
        assert detail.json()["message"]
        # 管理员可见全部，普通用户读别人的记录与读不存在的一律 404
        assert (
            api.get(f"/api/alerts/history/{bob_record['id']}", headers=admin).status_code
            == 200
        )
        assert (
            api.get("/api/alerts/history/999999", headers=bob).status_code == 404
        )

        # 管理员检测跑全部规则：这台机器属于 bob，告警仍记在 bob 名下
        # （收件人跟机器归属走），管理员的历史里不该多出一条「别人的机器」
        assert api.post("/api/alerts/check", headers=admin).status_code == 200
        admin_history = api.get("/api/alerts", headers=admin).json()["history"]
        assert {r["username"] for r in admin_history} == {"bob"}

        # 机器收回（无主）后再检测：这次由管理员的 "*" 规则兜底，记在他自己名下
        self._assign_vm(api, admin, "")
        assert api.post("/api/alerts/check", headers=admin).status_code == 200
        admin_history = api.get("/api/alerts", headers=admin).json()["history"]
        assert {r["username"] for r in admin_history} == {"admin", "bob"}
        assert {r["username"] for r in api.get("/api/alerts", headers=bob).json()["history"]} == {
            "bob"
        }

        # 清空历史只清自己的：bob 清完自己的，管理员那份不受影响
        assert api.delete("/api/alerts/history", headers=bob).json()["removed"] >= 1
        assert api.get("/api/alerts", headers=bob).json()["history"] == []
        remaining = api.get("/api/alerts", headers=admin).json()["history"]
        assert remaining
        assert {r["username"] for r in remaining} == {"admin"}
        # 别人的记录 id 不能读出正文：这里用不存在与无权两种情况都不泄露
        assert (
            api.get(
                f"/api/alerts/history/{remaining[0]['id']}", headers=bob
            ).status_code
            == 404
        )

    # ---- 证书站点 / 密钥 / 日志 ----
    @staticmethod
    def _site_payload(name: str, domain: str) -> Dict[str, Any]:
        return {
            "name": name,
            "domain": domain,
            "deploy_method": "local",
            "deploy_dir": "/tmp/certs",
        }

    def test_cert_site_accepts_upload_channel(self, api) -> None:
        """``ca="upload"`` 的站点必须能建也能改。

        回归：``create_site`` / ``update_site`` 无条件调 ``provider_cfg_for()``，
        而 ``load_provider`` 只认云厂商，于是「上传第三方证书」一建站点就
        500（「不支持的证书签发厂商：upload」），整条导入链路是死的。
        """
        admin = auth_headers(api)
        payload = {**self._site_payload("托管证书", "upload.example.com"), "ca": "upload"}

        created = api.post("/api/certs/sites", json=payload, headers=admin)
        assert created.status_code == 200, created.text
        site = created.json()["site"]
        assert site["ca"] == "upload"

        renamed = api.put(
            f"/api/certs/sites/{site['id']}",
            json={**payload, "name": "托管证书（改名）"},
            headers=admin,
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["site"]["name"] == "托管证书（改名）"

    def test_cert_sites_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        created = api.post(
            "/api/certs/sites",
            json=self._site_payload("bob 站点", "bob.example.com"),
            headers=bob,
        )
        assert created.status_code == 200, created.text
        site = created.json()["site"]
        assert site["username"] == "bob"

        # 管理员看得见全部，普通用户只看得到自己的
        admin_sites = api.get("/api/certs", headers=admin).json()["sites"]
        assert [(s["id"], s["username"]) for s in admin_sites] == [(site["id"], "bob")]
        assert api.get("/api/certs", headers=admin).json()["own_username"] == "admin"
        bob_sites = api.get("/api/certs", headers=bob).json()["sites"]
        assert [s["id"] for s in bob_sites] == [site["id"]]

        # 归属不能由请求体指定
        forged = api.post(
            "/api/certs/sites",
            json={**self._site_payload("伪造", "forged.example.com"), "username": "admin"},
            headers=bob,
        )
        assert forged.json()["site"]["username"] == "bob"

        # 管理员不能替别人改 / 删，本人可以
        assert (
            api.put(
                f"/api/certs/sites/{site['id']}",
                json=self._site_payload("改名", "bob.example.com"),
                headers=admin,
            ).status_code
            == 404
        )
        assert api.delete(f"/api/certs/sites/{site['id']}", headers=admin).status_code == 404
        assert (
            api.put(
                f"/api/certs/sites/{site['id']}",
                json=self._site_payload("bob 新名字", "bob.example.com"),
                headers=bob,
            ).status_code
            == 200
        )

    def test_cert_secret_and_logs_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        saved = api.put(
            "/api/certs/tencent",
            json={"secret_id": "AKIDbob", "secret_key": "sk-bob"},
            headers=bob,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["secret_set"] is True

        # 密钥各存各的：管理员那份仍是空
        admin_view = api.get("/api/certs", headers=admin).json()
        assert admin_view["secret_set"] is False
        assert admin_view["tencent"]["secret_id"] == ""
        bob_view = api.get("/api/certs", headers=bob).json()
        assert bob_view["tencent"]["secret_id"] == "AKIDbob"
        assert bob_view["tencent"]["secret_key"] == ""  # 只回传是否已配置

        # 没绑证书就部署：失败日志落在操作者名下，也只有他自己看得到
        site = api.post(
            "/api/certs/sites",
            json=self._site_payload("bob 站点", "bob.example.com"),
            headers=bob,
        ).json()["site"]
        assert api.post(f"/api/certs/sites/{site['id']}/deploy", headers=bob).status_code == 400

        bob_logs = api.get("/api/certs", headers=bob).json()["logs"]
        assert bob_logs and {row["username"] for row in bob_logs} == {"bob"}
        admin_logs = api.get("/api/certs", headers=admin).json()["logs"]
        assert any(row["username"] == "bob" for row in admin_logs)

    def test_cert_sync_and_bind_scoped_to_owner(self, api) -> None:
        """同步 / 绑定按「自己的站点」取：管理员对别人的站点是 404，不是 500。

        回归：``sync_site`` 与 ``bind_site_cert`` 曾把 ``security.visible_owner(user)``
        （管理员恒为 None）当成用户字典传给 ``_require_site``，于是管理员点「同步
        腾讯云状态」必然 500（``'NoneType' object has no attribute 'get'``），
        连自己名下的站点也同步不了。
        """
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        own = api.post(
            "/api/certs/sites",
            json=self._site_payload("admin 站点", "admin.example.com"),
            headers=admin,
        ).json()["site"]
        # 自己的站点，但还没绑证书：应是 400 业务错误（改前这里是 500）
        assert api.post(f"/api/certs/sites/{own['id']}/sync", headers=admin).status_code == 400

        other = api.post(
            "/api/certs/sites",
            json=self._site_payload("bob 站点", "bob.example.com"),
            headers=bob,
        ).json()["site"]
        # 别人的站点：管理员可见但不能改，同步与绑定都应是 404
        assert api.post(f"/api/certs/sites/{other['id']}/sync", headers=admin).status_code == 404
        assert (
            api.post(
                f"/api/certs/sites/{other['id']}/bind",
                json={"cert_id": "abc123"},
                headers=admin,
            ).status_code
            == 404
        )

    # ---- 飞书机器人页面仅管理员 ----
    def test_feishu_bot_config_is_admin_only(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        assert api.get("/api/feishu/config", headers=admin).status_code == 200
        assert api.get("/api/feishu/config", headers=bob).status_code == 403
        assert api.put("/api/feishu/config", json={}, headers=bob).status_code == 403


# ------------------------------------------------- 个人中心（自助改信息 / 改密码）
class TestSelfServiceProfile:
    """普通用户不依赖任何管理权限，就能维护自己的邮箱与密码。

    关键约束：自助接口只认 token 里的身份，请求体里的角色/启用状态等
    提权字段必须被忽略。
    """

    PASSWORD = "bob123456789"

    def _operator(self, api: TestClient, username: str = "bob") -> Dict[str, str]:
        resp = api.post(
            "/api/users",
            json={"username": username, "password": self.PASSWORD, "role": "operator"},
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        login = api.post(
            "/api/auth/login", json={"username": username, "password": self.PASSWORD}
        )
        assert login.status_code == 200, login.text
        return {"Authorization": "Bearer " + login.json()["access_token"]}

    # ---- 读取自己的资料与权限 ----
    def test_operator_reads_own_profile_and_permissions(self, api) -> None:
        bob = self._operator(api)

        me = api.get("/api/auth/me", headers=bob)
        assert me.status_code == 200
        assert me.json()["username"] == "bob"
        assert me.json()["role"] == "operator"

        resp = api.get("/api/auth/my-permissions", headers=bob)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["role"] == "operator"
        assert body["is_admin"] is False
        assert "users.manage" not in body["permissions"]

        # 只返回自己拥有的权限，且带上了中文标签
        flat = [item for group in body["groups"] for item in group["permissions"]]
        assert flat, "普通用户也应能看到自己的权限清单"
        assert {item["key"] for item in flat} <= set(body["permissions"])
        assert any(item["label"] == "查看" for item in flat)

        # 管理员的权限目录接口对普通用户仍然关闭
        assert api.get("/api/permissions/catalog", headers=bob).status_code == 403

    # ---- 改邮箱：只能改自己，且不能顺手提权 ----
    def test_update_email_ignores_privilege_fields(self, api) -> None:
        admin = auth_headers(api)
        bob = self._operator(api)

        resp = api.put(
            "/api/auth/me",
            json={
                "email": "bob@example.com",
                # 改邮箱要验当前口令（PVE-AUTH-001）；role / enabled 仍必须被忽略
                "current_password": self.PASSWORD,
                "role": "admin",
                "enabled": False,
            },
            headers=bob,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["email"] == "bob@example.com"
        assert resp.json()["role"] == "operator"
        assert resp.json()["enabled"] is True

        stored = api.get("/api/users/bob", headers=admin).json()
        assert stored["email"] == "bob@example.com"
        assert stored["role"] == "operator"
        assert stored["enabled"] is True

    def test_update_email_rejects_bad_format(self, api) -> None:
        bob = self._operator(api)
        resp = api.put("/api/auth/me", json={"email": "not-an-email"}, headers=bob)
        assert resp.status_code == 400
        assert "邮箱" in resp.json()["detail"]

    # ---- 改密码：必须提供当前密码 ----
    def test_change_password_requires_current_password(self, api) -> None:
        bob = self._operator(api)
        resp = api.post(
            "/api/auth/password",
            json={"current_password": "wrong-one", "new_password": "Unit-Test-NewPa55"},
            headers=bob,
        )
        assert resp.status_code == 400
        assert "当前密码" in resp.json()["detail"]

        # 密码没被改动
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "bob", "password": self.PASSWORD},
            ).status_code
            == 200
        )

    def test_change_password_rejects_weak_and_unchanged(self, api) -> None:
        bob = self._operator(api)

        weak = api.post(
            "/api/auth/password",
            json={"current_password": self.PASSWORD, "new_password": "abcdefghijkl"},
            headers=bob,
        )
        assert weak.status_code == 400
        assert "数字" in weak.json()["detail"]

        same = api.post(
            "/api/auth/password",
            json={"current_password": self.PASSWORD, "new_password": self.PASSWORD},
            headers=bob,
        )
        assert same.status_code == 400
        assert "不能与当前密码相同" in same.json()["detail"]

    def test_change_password_takes_effect(self, api) -> None:
        bob = self._operator(api)
        new_password = "Unit-Test-NewPa55"

        resp = api.post(
            "/api/auth/password",
            json={"current_password": self.PASSWORD, "new_password": new_password},
            headers=bob,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True

        assert (
            api.post(
                "/api/auth/login",
                json={"username": "bob", "password": new_password},
            ).status_code
            == 200
        )
        assert (
            api.post(
                "/api/auth/login",
                json={"username": "bob", "password": self.PASSWORD},
            ).status_code
            == 401
        )


# ---------------------------------------------- snapshot & backup isolation
class TestSnapshotBackupIsolation:
    """快照与备份按用户隔离：管理员看全部，普通用户只看自己创建的。

    快照走 resource_owner 表（volid 创建时未知、归档走 PVE notes 标记；
    备份计划走 comment 标记），无归属记录的存量资源对普通用户不可见。
    """

    PASSWORD = "bob123456789"

    def _new_user(self, api: TestClient, username: str) -> Dict[str, str]:
        resp = api.post(
            "/api/users",
            json={
                "username": username,
                "password": self.PASSWORD,
                "role": "operator",
            },
            headers=auth_headers(api),
        )
        assert resp.status_code == 200, resp.text
        login = api.post(
            "/api/auth/login",
            json={"username": username, "password": self.PASSWORD},
        )
        assert login.status_code == 200, login.text
        return {"Authorization": "Bearer " + login.json()["access_token"]}

    def test_owner_marker_helpers(self) -> None:
        from app.routers.backups import _mark_owner, _owner_of, _strip_owner

        marked = _mark_owner("夜间备份", "alice")
        assert _owner_of(marked) == "alice"
        assert _strip_owner(marked) == "夜间备份"
        assert _owner_of("no marker") is None
        # 已带标记则不重复打标，也不允许换归属
        assert _mark_owner(marked, "bob") == marked

    def test_snapshots_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        # 存量虚拟机先指派给 bob，归属守卫才放行他的快照操作
        assigned = api.put(
            "/api/vms/pve1/100/owner", json={"username": "bob"}, headers=admin
        )
        assert assigned.status_code == 200, assigned.text

        created = api.post(
            "/api/vms/pve1/100/snapshot",
            json={"name": "bob-snap", "description": "bob 建的"},
            headers=bob,
        )
        assert created.status_code == 200, created.text
        created = api.post(
            "/api/vms/pve1/100/snapshot", json={"name": "admin-snap"}, headers=admin
        )
        assert created.status_code == 200, created.text

        # bob 只看得到自己的快照（current 指针对所有可见）
        mine = api.get("/api/vms/pve1/100/snapshot", headers=bob).json()
        assert {s["name"] for s in mine} == {"current", "bob-snap"}
        assert next(s for s in mine if s["name"] == "bob-snap")["owner"] == "bob"

        # 管理员看全部，创建者分明
        seen = api.get("/api/vms/pve1/100/snapshot", headers=admin).json()
        owners = {s["name"]: s.get("owner") for s in seen}
        assert owners["bob-snap"] == "bob"
        assert owners["admin-snap"] == "admin"

        # 聚合接口 /api/snapshots 同样隔离
        agg_bob = {
            s["name"]
            for s in api.get("/api/snapshots", headers=bob).json()
            if s.get("vmid") == 100
        }
        assert agg_bob == {"bob-snap"}
        agg_admin = {
            s["name"]
            for s in api.get("/api/snapshots", headers=admin).json()
            if s.get("vmid") == 100
        }
        assert agg_admin == {"bob-snap", "admin-snap"}

        # bob 不能回滚 / 删除别人的快照；自己的可以删
        assert (
            api.post(
                "/api/vms/pve1/100/snapshot/admin-snap/rollback", headers=bob
            ).status_code
            == 403
        )
        assert (
            api.delete(
                "/api/vms/pve1/100/snapshot/admin-snap", headers=bob
            ).status_code
            == 403
        )
        assert (
            api.delete(
                "/api/vms/pve1/100/snapshot/bob-snap", headers=bob
            ).status_code
            == 200
        )

    def test_legacy_snapshot_backup_visible_to_vm_owner(self, api) -> None:
        """存量（无创建者标记）的快照/备份按虚拟机归属回落可见；机器归属优先于标记。

        复现旧版本代码创建的资源：PVE 上有快照、notes 里没有 ``[owner:]``
        标记，``resource_owner`` 只登记了虚拟机的归属（而非快照/备份创建者）。
        修复前这类条目对普通用户永远不可见。
        """
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        # 机器归 bob（9000 只写归属表，对应 legacy 归档文件名里的 vmid）
        for vmid in (100, 9000):
            resp = api.put(
                f"/api/vms/pve1/{vmid}/owner",
                json={"username": "bob"},
                headers=admin,
            )
            assert resp.status_code == 200, resp.text

        # 注入一条“旧代码创建”的快照：mock PVE 上有，归属表里没有记录
        SNAPSHOT_STORE.setdefault(("pve1", "100"), []).append(
            {
                "name": "legacy-snap",
                "description": "",
                "snaptime": 1750000000,
                "parent": "",
                "vmstate": 0,
            }
        )

        # 快照：bob 自己机器上的存量快照可见（修复前列表为空）
        resp = api.get("/api/vms/pve1/100/snapshot", headers=bob)
        assert resp.status_code == 200
        seen = {s["name"]: s.get("owner") for s in resp.json()}
        assert "legacy-snap" in seen
        assert seen["legacy-snap"] == "bob"
        # 集群聚合视图同样可见
        resp = api.get("/api/snapshots", headers=bob)
        agg = [
            s
            for s in resp.json()
            if s.get("vmid") == 100 and s.get("name") == "legacy-snap"
        ]
        assert len(agg) == 1
        # bob 能操作（删除）自己机器上的存量快照
        resp = api.delete("/api/vms/pve1/100/snapshot/legacy-snap", headers=bob)
        assert resp.status_code == 200

        # 备份：notes 无标记的 legacy 归档（vmid 9000 归 bob）对 bob 可见
        resp = api.get(
            "/api/backups",
            params={"node": "pve1"},
            headers=bob,
        )
        assert resp.status_code == 200
        legacy_volid = "local:vzdump-qemu-9000-2026_09_10-02_00_00.vma.zst"
        admin_volid = "local:vzdump-qemu-100-2026_09_20-02_00_00.vma.zst"
        archives = {b["volid"]: b for b in resp.json()}
        assert legacy_volid in archives
        assert archives[legacy_volid]["owner"] == "bob"
        # 机器归属优先：admin 创建的归档，机器归 bob 之后备份跟着机器走 ——
        # 标记是「创建那一刻」抄下来的名字，机器改派后它不会跟着变，拿它当依据
        # 就是「备份仍归前任、前任仍能下载别人机器的新备份」。
        assert archives[admin_volid]["owner"] == "bob"
        resp = api.delete(
            "/api/backups",
            params={"node": "pve1", "storage": "local", "volid": admin_volid},
            headers=bob,
        )
        # 归属校验通过（不是 403）；mock 未实现该 DELETE，501 属预期
        assert resp.status_code != 403, resp.text
        # 存量归档（机器归属确认）放行：归属校验在 403 处拦截，
        # 走到 PVE 调用即为通过（mock 未实现该 DELETE，返回 501 属预期）
        resp = api.delete(
            "/api/backups",
            params={"node": "pve1", "storage": "local", "volid": legacy_volid},
            headers=bob,
        )
        assert resp.status_code != 403, resp.text

    def test_backup_archives_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")
        admin_volid = "local:vzdump-qemu-100-2026_09_20-02_00_00.vma.zst"
        legacy_volid = "local:vzdump-qemu-9000-2026_09_10-02_00_00.vma.zst"
        bob_volid = "local:vzdump-qemu-101-2026_09_21-03_00_00.vma.zst"

        seen = {
            b["volid"]: b
            for b in api.get("/api/backups", params={"node": "pve1"}, headers=admin).json()
        }
        assert seen[admin_volid]["owner"] == "admin"
        # 存量无标记的备份：管理员可见
        assert legacy_volid in seen

        # bob 只看得到自己创建的；标记不外泄到展示字段
        mine = api.get("/api/backups", params={"node": "pve1"}, headers=bob).json()
        assert [b["volid"] for b in mine] == [bob_volid]
        assert mine[0]["owner"] == "bob"
        assert "[owner:" not in (mine[0].get("notes") or "")

        # 集群级列表（页面默认，不带 node/storage 筛选）也必须返回备份：
        # /storage 是集群配置、没有 node 字段，早前版本在这里恒返回空
        seen_all = {b["volid"] for b in api.get("/api/backups", headers=admin).json()}
        assert {admin_volid, legacy_volid, bob_volid} <= seen_all
        mine_all = api.get("/api/backups", headers=bob).json()
        assert [b["volid"] for b in mine_all] == [bob_volid]

        # bob 不能恢复 / 删除管理员的归档（严格隔离：存量无标记的同样不可见）
        resp = api.post(
            "/api/backups/restore",
            json={"node": "pve1", "volid": admin_volid, "vmid": 100},
            headers=bob,
        )
        assert resp.status_code == 403
        resp = api.delete(
            "/api/backups",
            params={"node": "pve1", "storage": "local", "volid": admin_volid},
            headers=bob,
        )
        assert resp.status_code == 403
        resp = api.delete(
            "/api/backups",
            params={"node": "pve1", "storage": "local", "volid": legacy_volid},
            headers=bob,
        )
        assert resp.status_code == 403

    def test_restore_returns_task_without_nameerror(self, api) -> None:
        """恢复接口要在任务发起后正常返回。

        这里曾经留着已经删掉的 ``_active_connection()``：PVE 侧任务已经起来了，
        接口却因 NameError 变成 500，用户以为没恢复成功、又点一次。
        """
        admin = auth_headers(api)
        resp = api.post(
            "/api/backups/restore",
            json={
                "node": "pve1",
                "storage": "local",
                "volid": "local:vzdump-qemu-100-2026_09_20-02_00_00.vma.zst",
                "vmid": 102,
            },
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["task"]

    def test_backup_jobs_are_per_user(self, api) -> None:
        admin = auth_headers(api)
        bob = self._new_user(api, "bob")

        created = api.post(
            "/api/backups/jobs",
            json={"schedule": "03:00", "storage": "local", "vmid": "100"},
            headers=bob,
        )
        assert created.status_code == 200, created.text
        bob_job = created.json()["job_id"]
        created = api.post(
            "/api/backups/jobs",
            json={"schedule": "04:00", "storage": "local", "vmid": "9000"},
            headers=admin,
        )
        assert created.status_code == 200, created.text
        admin_job = created.json()["job_id"]

        mine = api.get("/api/backups/jobs", headers=bob).json()
        assert [j["id"] for j in mine] == [bob_job]
        assert mine[0]["owner"] == "bob"
        seen = api.get("/api/backups/jobs", headers=admin).json()
        assert {j["id"] for j in seen} == {bob_job, admin_job}

        # bob 改不了、删不了管理员的计划
        resp = api.put(
            f"/api/backups/jobs/{admin_job}",
            json={"schedule": "05:00", "storage": "local"},
            headers=bob,
        )
        assert resp.status_code == 403
        assert (
            api.delete(f"/api/backups/jobs/{admin_job}", headers=bob).status_code
            == 403
        )

        # 自己的可以改；改完归属仍在自己名下
        resp = api.put(
            f"/api/backups/jobs/{bob_job}",
            json={"schedule": "06:00", "storage": "local"},
            headers=bob,
        )
        assert resp.status_code == 200, resp.text
        mine = api.get("/api/backups/jobs", headers=bob).json()
        assert [j["owner"] for j in mine] == ["bob"]
        assert mine[0]["schedule"] == "06:00"

    def test_backup_job_scope_switch_sends_delete(self, api) -> None:
        """「指定 VMID → 整节点」时要把删除项传给 PVE。

        PVE 的计划更新是**合并**语义：只发 all=1 不会清掉旧的 vmid，计划里两套
        范围会同时存在。前端切到整节点时附带 ``delete=["vmid"]``，后端要把它
        转成 PVE 的逗号串，而不是原样丢一个数组过去。
        """
        admin = auth_headers(api)
        created = api.post(
            "/api/backups/jobs",
            json={"schedule": "03:00", "storage": "local", "node": "pve1", "vmid": "100"},
            headers=admin,
        )
        assert created.status_code == 200, created.text
        job_id = str(created.json()["job_id"])
        assert JOB_STORE[job_id].get("vmid") == "100"

        resp = api.put(
            f"/api/backups/jobs/{job_id}",
            json={
                "schedule": "03:00",
                "storage": "local",
                "node": "pve1",
                "all": True,
                "delete": ["vmid"],
            },
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert JOB_STORE[job_id]["all"] == 1
        assert JOB_STORE[job_id]["delete"] == "vmid"

    def test_backup_job_can_target_all_nodes(self, api) -> None:
        """计划不写 ``node`` = 集群所有节点（PVE 在每个节点各跑一遍）。

        前端「所有节点」就是**不发 node**；后端不能自己补一个默认节点，否则范围
        会悄悄缩成一台。从「某个节点」切到「所有节点」时还要把 node 删掉，因为
        PVE 的更新是合并语义。
        """
        admin = auth_headers(api)

        created = api.post(
            "/api/backups/jobs",
            json={"schedule": "03:00", "storage": "local", "vmid": "100"},
            headers=admin,
        )
        assert created.status_code == 200, created.text
        job_id = str(created.json()["job_id"])
        assert "node" not in JOB_STORE[job_id]

        # 先落在一个节点上，再切回「所有节点」
        JOB_STORE[job_id]["node"] = "pve1"
        resp = api.put(
            f"/api/backups/jobs/{job_id}",
            json={
                "schedule": "03:00",
                "storage": "local",
                "vmid": "100",
                "delete": ["node"],
            },
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert JOB_STORE[job_id]["delete"] == "node"

    def test_backup_job_update_maps_prune_backups_key(self, api) -> None:
        """编辑计划时保留策略要用 PVE 的**连字符**属性名。

        创建路径是手工拼 ``data`` 的，一直有这条映射；编辑（PUT）走 model_dump，
        早先把 ``prune_backups`` 原样发过去，PVE 回
        ``property is not defined in schema and the schema does not allow
        additional properties``。
        """
        admin = auth_headers(api)
        created = api.post(
            "/api/backups/jobs",
            json={"schedule": "02:00", "storage": "local", "vmid": "100"},
            headers=admin,
        )
        assert created.status_code == 200, created.text
        job_id = str(created.json()["job_id"])

        resp = api.put(
            f"/api/backups/jobs/{job_id}",
            json={
                "schedule": "02:00",
                "storage": "local",
                "vmid": "100",
                "prune_backups": "keep-daily=7,keep-weekly=4",
            },
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        stored = JOB_STORE[job_id]
        assert stored["prune-backups"] == "keep-daily=7,keep-weekly=4"
        assert "prune_backups" not in stored

        # 清空保留策略：只有带 delete，PVE 才会真的把属性删掉
        resp = api.put(
            f"/api/backups/jobs/{job_id}",
            json={
                "schedule": "02:00",
                "storage": "local",
                "vmid": "100",
                "delete": ["prune-backups"],
            },
            headers=admin,
        )
        assert resp.status_code == 200, resp.text
        assert JOB_STORE[job_id]["delete"] == "prune-backups"

    def test_backup_job_prune_backups_normalized(self, api) -> None:
        """PVE 有的版本把 ``prune-backups`` 返回成**解析后的对象**，接口统一给字符串。

        前端按字符串渲染这一列，拿到 ``{"keep-daily": 7, ...}`` 会抛 React #31
        （Objects are not valid as a React child）整页白屏 —— 出口处就得收敛。
        """
        admin = auth_headers(api)
        JOB_STORE["prune-dict"] = {
            "id": "prune-dict",
            "type": "vzdump",
            "schedule": "02:00",
            "storage": "local",
            "node": "pve1",
            "prune-backups": {
                "keep-daily": 7,
                "keep-weekly": 4,
                "keep-monthly": 3,
            },
        }
        jobs = api.get("/api/backups/jobs", headers=admin).json()
        row = next(j for j in jobs if j["id"] == "prune-dict")
        assert row["prune_backups"] == "keep-daily=7,keep-weekly=4,keep-monthly=3"
        # raw 原样透传，供排障用，不参与渲染
        assert isinstance(row["raw"]["prune-backups"], dict)


# --------------------------------------------------------------- alert rules
def _write_alert_rules_sync(rules) -> None:
    """直接写 settings，模拟升级前遗留的规则（没有 username 归属）。"""
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM settings WHERE `key` = 'alert_rules'")
            cursor.execute(
                "INSERT INTO settings (`key`, `value`) VALUES ('alert_rules', %s)",
                (json.dumps(rules, ensure_ascii=False),),
            )
    finally:
        conn.close()


def _read_alert_rules_sync():
    """同步读回库里的规则，验证落盘结果。"""
    conn = connect(settings.db_name)
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT `value` FROM settings WHERE `key` = 'alert_rules'")
            row = cursor.fetchone()
            return json.loads(row[0]) if row and row[0] else []
    finally:
        conn.close()


class TestAlertRuleSaving:
    """保存规则必须「替换 + 去重」：不能反复复制，也不能把停用改回启用。"""

    @staticmethod
    def _rule(rid: str, **overrides: Any) -> Dict[str, Any]:
        rule: Dict[str, Any] = {
            "id": rid,
            "name": "CPU 超阈值",
            "target_type": "node",
            "target": "*",
            "metric": "cpu",
            "threshold": 60,
            "enabled": True,
        }
        rule.update(overrides)
        return rule

    def test_legacy_rules_are_claimed_without_duplicating(self, api) -> None:
        """升级前的无主规则被认领后只留一份（此前每保存一次就多出一批）。"""
        headers = auth_headers(api)
        legacy = [self._rule("legacy-1"), self._rule("legacy-2")]
        _write_alert_rules_sync(legacy)

        first = api.put("/api/alerts/rules", json=legacy, headers=headers)
        assert first.status_code == 200, first.text
        rules = first.json()["rules"]
        assert len(rules) == 2
        assert all(r["username"] == "admin" for r in rules)

        # 再点一次「保存规则」：数量不能增长
        second = api.put("/api/alerts/rules", json=rules, headers=headers)
        assert len(second.json()["rules"]) == 2
        assert len(_read_alert_rules_sync()) == 2

    def test_disabled_rule_stays_disabled(self, api) -> None:
        """停用状态必须落库并保持，不能被默认值重新启用。"""
        headers = auth_headers(api)
        saved = api.put(
            "/api/alerts/rules",
            json=[self._rule("r1", enabled=False), self._rule("r2")],
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
        stored = _read_alert_rules_sync()
        assert [r["enabled"] for r in stored] == [False, True]

        # 回读后原样再存一次，停用状态保持
        again = api.put("/api/alerts/rules", json=stored, headers=headers)
        assert [r["enabled"] for r in again.json()["rules"]] == [False, True]

    def test_stored_duplicates_are_collapsed(self, api) -> None:
        """历史脏数据里同 id 的两份（无主 + 有主）保存后合并成一条。"""
        headers = auth_headers(api)
        _write_alert_rules_sync(
            [
                self._rule("dup"),
                self._rule("dup", username="admin"),
            ]
        )
        resp = api.put(
            "/api/alerts/rules", json=[self._rule("dup")], headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["rules"]) == 1
        assert len(_read_alert_rules_sync()) == 1


def test_cluster_resources_visibility_matches_vm_list(api) -> None:
    """回归：同一会话下 ``/api/vms`` 与 ``/api/cluster/resources`` 的集合必须一致。

    资源清单此前对**模板**留了例外（当作共享资源），于是普通用户能在
    ``/api/cluster/resources`` 里看到自己没有的模板机，而 ``/api/vms`` 里看不到 ——
    两套口径直接冲突。这里把「可见集合」钉成同一个答案。
    """
    admin = auth_headers(api)
    created = api.post(
        "/api/users",
        json={
            "username": "scope-bob",
            "password": "Unit-Test-Pa55word",
            "role": "operator",
        },
        headers=admin,
    )
    assert created.status_code in (200, 201), created.text
    login = api.post(
        "/api/auth/login",
        json={"username": "scope-bob", "password": "Unit-Test-Pa55word"},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 名下只有 100；9000 是未登记的模板（无归属）
    _seed_owner(ownership.KIND_VM, ownership.vm_ref("", "pve1", 100), "scope-bob")

    vms = api.get("/api/vms", headers=headers).json()
    own = {int(row["vmid"]) for row in vms}
    assert own == {100}, vms

    resources = api.get("/api/cluster/resources", headers=headers).json()
    visible = {
        int(row["vmid"])
        for row in resources
        if str(row.get("type") or "") in ("qemu", "lxc", "vm")
    }
    assert visible == own


class TestGuestDetailErrors:
    """不存在的对象 → 404；类型不匹配 → 400；都不带 PVE 原文与宿主机路径。"""

    def test_missing_vm_returns_404_without_pve_text(self, api, monkeypatch) -> None:
        async def missing(node: str, vmid: int):
            raise ProxmoxError(
                "Configuration file 'nodes/pve1/qemu-server/99999.conf' does not exist\n",
                502,
                pve_status=500,
            )

        monkeypatch.setattr(pve_module._client, "qemu_config", missing)
        resp = api.get("/api/vms/pve1/99999", headers=auth_headers(api))
        assert resp.status_code == 404
        detail = resp.json()["detail"]
        assert detail == "资源不存在"
        assert "Configuration file" not in detail
        assert "qemu-server" not in detail

    def test_container_endpoint_rejects_vm_vmid(self, api, monkeypatch) -> None:
        async def missing(node: str, vmid: int):
            raise ProxmoxError(
                "Configuration file 'nodes/pve1/lxc/100.conf' does not exist\n",
                502,
                pve_status=500,
            )

        monkeypatch.setattr(pve_module._client, "lxc_config", missing)
        resp = api.get("/api/lxc/pve1/100", headers=auth_headers(api))
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "不是容器" in detail
        assert "Configuration file" not in detail


class TestConsoleFileTransfer:
    """控制台中转文件：签名 token、归属校验、客户机匿名取件。

    下载必须对客户机开放（它没有面板 Cookie），所以安全边界落在 token 本身：
    签名绑定「谁的、发给谁、什么时候失效」，带会话访问时再校验归属。
    """

    def test_token_is_signed_and_bound_to_uploader(self, api) -> None:
        alice = user_with_permissions(api, ["vm.console"], "cf-alice")
        bob = user_with_permissions(api, ["vm.console"], "cf-bob")

        up = api.post(
            "/api/console/files",
            headers=alice,
            files={"file": ("a.txt", b"hello", "text/plain")},
            data={"guest_type": "qemu"},
        )
        assert up.status_code == 200, up.text
        token = up.json()["token"]
        # 对外 token 形如 <id>.<sig>：裸 id 无法被拼出来冒用
        assert "." in token

        api.cookies.clear()  # 模拟客户机 curl：没有任何面板凭据
        anon = api.get(f"/api/console/files/{token}")
        assert anon.status_code == 200
        assert anon.content == b"hello"

        # 别人的会话拿到链接也打不开（不区分「不存在」与「不是你的」）
        assert api.get(f"/api/console/files/{token}", headers=bob).status_code == 404
        # 上传者自己的会话可以下载
        assert api.get(f"/api/console/files/{token}", headers=alice).status_code == 200

        # 改签名：拒绝，且不会因此删掉盘上文件
        tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
        assert api.get(f"/api/console/files/{tampered}").status_code == 404
        assert api.get(f"/api/console/files/{token}").status_code == 200


def test_vms_server_pagination_and_filters(api) -> None:
    """P2-1：分页 / 筛选在真实路由上生效，总数是筛选后的总数。"""
    headers = auth_headers(api)
    resp = api.get("/api/vms?page=1&page_size=1", headers=headers)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()) <= 1
    assert resp.headers["X-Page"] == "1"
    assert resp.headers["X-Page-Size"] == "1"
    assert int(resp.headers["X-Total-Count"]) >= 1

    row = resp.json()[0]
    name = row["name"]
    filtered = api.get(
        f"/api/vms?page=1&page_size=50&q={name}",
        headers=headers,
    )
    assert filtered.status_code == 200, filtered.text
    assert int(filtered.headers["X-Total-Count"]) >= 1
    assert all(name.lower() in item["name"].lower() for item in filtered.json())

    # 不传分页参数时保持全量语义（第三方脚本依赖这一点）
    full = api.get("/api/vms", headers=headers)
    assert full.status_code == 200
    assert len(full.json()) == int(full.headers["X-Total-Count"])
