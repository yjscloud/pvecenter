"""接口表面收敛：限流、404/401 语义、内部计数头与静态软 404。

对应 BUG-002 / BUG-003 / BUG-004 / BUG-005 / BUG-006：

* 验证码签发按 IP 限流（匿名 CPU 放大入口）；
* 未登录枚举 API 时，存在与不存在的路径都回 401；
* 已登录访问不存在的路径回**通用** 404，不泄露路径 / 版本 / 运维动作；
* ``X-PVE-Calls`` / ``X-DB-Queries`` 只在 DEBUG 下出现；
* ``/favicon.ico`` 这类静态后缀不被 SPA 兜底成 200 首页（``/robots.txt``
  已有真实路由，见 ``test_security_headers``）。
"""
from __future__ import annotations

from test_api_routes import (  # noqa: E402,F401  fixture 复用
    api,
    auth_headers,
    user_with_permissions,
)

from app.config import settings  # noqa: E402


# --------------------------------------------------------------- BUG-002 限流
def test_captcha_is_rate_limited_per_ip(api) -> None:
    statuses = [api.get("/api/auth/captcha").status_code for _ in range(8)]

    # 默认 6 次/分钟：前 6 次正常，第 7、8 次必须被拒。
    assert statuses[:6] == [200] * 6
    assert statuses[6:] == [429, 429]
    limited = api.get("/api/auth/captcha")
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After")


# ----------------------------------------------------- BUG-003 / BUG-005 404
def test_unknown_api_path_requires_login(api) -> None:
    """未登录时「存在的接口」与「不存在的接口」都回 401，无法据此枚举路由。"""
    assert api.get("/api/vms").status_code == 401
    assert api.get("/api/definitely-not-a-real-endpoint").status_code == 401


def test_unknown_api_path_is_generic_404_when_logged_in(api) -> None:
    headers = auth_headers(api)
    response = api.get("/api/definitely-not-a-real-endpoint", headers=headers)

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "not_found"
    # 不回显路径，也不提「旧版本 / 重启」这类运维动作
    assert "definitely-not-a-real-endpoint" not in response.text
    assert "旧版本" not in response.text
    assert "重启" not in response.text
    assert "older build" not in response.text


# --------------------------------------------------------- BUG-004 内部头
def test_internal_metrics_headers_hidden_by_default(api, monkeypatch) -> None:
    monkeypatch.setattr(settings, "debug", False)
    response = api.get("/api/health")
    assert "x-pve-calls" not in response.headers
    assert "x-db-queries" not in response.headers


def test_internal_metrics_headers_visible_in_debug(api, monkeypatch) -> None:
    monkeypatch.setattr(settings, "debug", True)
    response = api.get("/api/health")
    assert response.headers["x-pve-calls"] == "0"
    assert response.headers["x-db-queries"] == "0"


# ------------------------------------------------------------- BUG-006 软 404
def test_static_like_paths_are_not_spa_fallbacks(api) -> None:
    for path in ("/favicon.ico", "/.env"):
        response = api.get(path)
        assert response.status_code == 404, path
        # 不能把首页 HTML 伪装成这些资源
        assert "text/html" not in response.headers.get("content-type", ""), path

    # robots.txt 现在有真实路由（禁全站索引），但同样不能被 SPA 兜底成首页：
    # 必须是 text/plain，且不能出现 <html>。这一条守的仍是「不软 404」。
    robots = api.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.headers["content-type"].startswith("text/plain")
    assert "Disallow: /" in robots.text
    assert "<html" not in robots.text.lower()


def test_security_txt_is_served(api) -> None:
    """漏洞报告渠道要真实存在（审计项 V-16），而不是被 SPA 兜底成首页。"""
    response = api.get("/.well-known/security.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "Contact:" in body
    assert "Expires:" in body
    assert "Canonical:" in body


# ------------------------------------------------------- BUG-008 CSP 来源
def test_csp_does_not_allow_arbitrary_websocket_hosts(api) -> None:
    csp = api.get("/api/health").headers["content-security-policy"]
    connect = next(part for part in csp.split(";") if part.strip().startswith("connect-src"))
    assert connect.strip() == "connect-src 'self'"
    assert "ws:" not in csp
    assert "wss:" not in csp


# ------------------------------------- BUG-009 / CWE-209 422 不回显输入与契约
def test_validation_error_does_not_echo_the_body(api) -> None:
    secret = "super-secret-body-value"
    response = api.post(
        "/api/auth/login",
        json={"username": "admin", "password": [secret]},
    )
    assert response.status_code == 422
    assert secret not in response.text
    body = response.json()
    # 不再回 loc / msg / type：那会确认框架、字段名与阈值
    assert isinstance(body["detail"], str)
    assert body["code"] == "validation_error"
    assert body.get("trace_id")
    assert "input" not in response.text
    assert "ctx" not in response.text
    assert response.headers.get("x-trace-id") == body["trace_id"]


# --------------------------------------- BUG-010 / V-09 405 不再泄露接口存在性
def test_wrong_method_is_401_for_anonymous(api) -> None:
    """匿名时「路径存在但方法不对」与「路径不存在」必须同样是 401。"""
    assert api.post("/api/health").status_code == 401


def test_wrong_method_returns_405_without_allow(api) -> None:
    """已登录才看得到 405；响应不再带 Allow（那等于接口清单）。"""
    response = api.post("/api/health", headers=auth_headers(api))
    assert response.status_code == 405
    assert "allow" not in {name.lower() for name in response.headers}
    assert response.json()["code"] == "method_not_allowed"


# ------------------------------------------- 版本 / 上游错误指纹（CWE-497/209）
def test_version_is_admin_only_and_hides_runtime(api) -> None:
    operator = user_with_permissions(api, ["node.view"], "ver-ops")
    assert api.get("/api/version", headers=operator).status_code == 403

    body = api.get("/api/version", headers=auth_headers(api)).json()
    assert body["version"]
    # 运行时解释器版本只在启动日志里，不再随接口下发
    assert "python" not in body


def test_pve_error_body_has_no_internal_fields() -> None:
    """上游状态码与内部 endpoint 只进日志，不回响应（CWE-209）。

    直接调异常处理器：TestClient 默认会把 ProxmoxError 重新抛给测试进程，
    换 ``raise_server_exceptions=False`` 又会另起事件循环、撞上测试库连接池。
    """
    import asyncio
    import json

    from starlette.requests import Request

    from app.main import proxmox_error_handler
    from app.pve import ProxmoxError

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/vms",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
        }
    )
    response = asyncio.run(
        proxmox_error_handler(
            request,
            ProxmoxError(
                "目标 PVE 连接不存在或已被删除（id=../..）",
                404,
                endpoint="get_client",
                pve_status=404,
            ),
        )
    )
    body = json.loads(response.body)
    assert "pve_status" not in body
    assert "endpoint" not in body
    assert body.get("trace_id")
    assert response.headers.get("x-trace-id") == body["trace_id"]


# --------------------------------------------------- PVE-01 连接清单收敛
_SAMPLE_CONNECTION = {
    "id": "c1",
    "name": "广州机房",
    "region": "gz",
    "host": "10.0.0.5",
    "port": 8006,
    "token_id": "root@pam!panel",
    "token_secret": "secret",
    "console_user": "root@pam",
    "console_password": "console-secret",
    "paused": True,
}


def _patch_connections(monkeypatch) -> None:
    from app import store as store_mod

    monkeypatch.setattr(store_mod, "get_connections", lambda: [dict(_SAMPLE_CONNECTION)])
    monkeypatch.setattr(store_mod, "get_active_connection", lambda: {"id": "c1"})


def test_connections_list_is_minimal_for_operator(api, monkeypatch) -> None:
    """普通用户只拿 id / 展示名 / 区域：地址、凭据、状态与兜底标记都不下发。

    区域是节点 / 存储 / 网络三页的分组标签，缺了它普通用户只能看到「未分区」；
    它不是地址也不是凭据，与区域管理员的范围判定无关。
    """
    _patch_connections(monkeypatch)
    operator = user_with_permissions(api, ["node.view"], "conn-operator")
    resp = api.get("/api/connections", headers=operator)
    assert resp.status_code == 200, resp.text
    assert resp.json() == [{"id": "c1", "name": "广州机房", "region": "gz"}]


def test_connections_list_full_view_is_admin_only(api, monkeypatch) -> None:
    _patch_connections(monkeypatch)
    body = api.get("/api/connections", headers=auth_headers(api)).json()
    assert body[0]["host"] == "10.0.0.5"
    assert body[0]["region"] == "gz"
    assert body[0]["paused"] is True
    assert body[0]["active"] is True


def test_connections_list_needs_a_resource_permission(api) -> None:
    """只拿到 alert.view 的账号没有任何理由读连接清单。"""
    alert_only = user_with_permissions(api, ["alert.view"], "conn-alert-only")
    assert api.get("/api/connections", headers=alert_only).status_code == 403


def test_connection_status_probe_is_admin_only(api) -> None:
    """逐台真实探活 + 回报地址 / 节点数，只能给管理员（PVE-01）。"""
    operator = user_with_permissions(api, ["node.view"], "conn-status-ops")
    assert api.get("/api/connections/status", headers=operator).status_code == 403


# --------------------------------------- 节点概况对建机账号可见（选宿主机用）
def test_creator_without_node_view_still_gets_placement_metrics(api) -> None:
    """只有 vm.create、没有 node.view 的账号也要拿到 CPU / 内存 / 磁盘。

    建机向导的「部署位置」卡片刻度就靠这三条：缺了它们，节点下拉只能显示
    0%，看起来像一台空闲机器。列表只放概况；更细的节点详情仍然 403。
    """
    creator = user_with_permissions(api, ["vm.create"], "node-creator")
    response = api.get("/api/nodes", headers=creator)
    assert response.status_code == 200
    nodes = response.json()
    assert nodes and nodes[0]["node"] == "pve1"
    assert nodes[0]["status"] == "online"
    assert nodes[0]["cpu"] == 0.15
    assert nodes[0]["maxcpu"] == 16
    assert nodes[0]["maxmem"] == 64 * 1024**3
    assert nodes[0]["maxdisk"] == 500 * 1024**3
    # 更细的读数仍只对 node.view 开放：列表与详情不再强行同一口径
    assert api.get("/api/nodes/pve1/status", headers=creator).status_code == 403
