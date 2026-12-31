"""IP 访问白名单 / 黑名单接口（``/api/panel/allowlist``）的集成用例。

重点：
* 只有超级管理员可读可写（operator / 普通用户 403）；
* 保存后立即生效，非白名单来源的 HTTP 请求拿到 444 空响应；
* 保存时拒绝把当前管理员自己锁在门外的配置；
* 支持单个 IP / CIDR / 起止 IP 段，非法条目直接 400；
* 「恢复到配置文件」删除在线配置，回落到 PANEL_ALLOW_CIDRS；
* 不设 step-up 时（conftest 默认）也能校验其他行为，写入口本身的 step-up 由
  通用机制覆盖（见 test_hardening.py）。
"""
from __future__ import annotations

from typing import Dict

import pytest
from fastapi.testclient import TestClient

from app import accesscontrol  # noqa: E402
from app.config import settings  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401  fixture 复用


def _put(client: TestClient, body: Dict, headers: Dict[str, str]):
    return client.put("/api/panel/allowlist", json=body, headers=headers)


def _scope(peer: str = "203.0.113.5", path: str = "/api/health") -> Dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": [(b"host", b"panel.example.com")],
        "client": (peer, 40000),
        "server": ("panel.example.com", settings.port),
    }


def test_default_state_is_disabled(api: TestClient) -> None:
    admin = auth_headers(api)
    body = api.get("/api/panel/allowlist", headers=admin).json()
    assert body["enabled"] is False
    assert body["source"] == "none"
    assert body["entries"] == []
    assert body["has_db"] is False
    assert body["env_entries"] == []


def test_only_super_admin_can_access(api: TestClient) -> None:
    admin = auth_headers(api)
    # 普通用户（operator，无 settings.manage / 非 admin）读也 403
    created = api.post(
        "/api/users",
        headers=admin,
        json={"username": "al-user", "password": "Unit-Test-Pa55word", "role": "operator"},
    )
    assert created.status_code in (200, 201), created.text
    login = api.post(
        "/api/auth/login",
        json={"username": "al-user", "password": "Unit-Test-Pa55word"},
    )
    assert login.status_code == 200, login.text
    user_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert api.get("/api/panel/allowlist", headers=user_headers).status_code == 403
    assert _put(api, {"enabled": True, "entries": ["203.0.113.10"]}, user_headers).status_code == 403
    # 未登录更不行
    assert api.get("/api/panel/allowlist").status_code == 401


def test_admin_saves_and_it_takes_effect(api: TestClient) -> None:
    admin = auth_headers(api)
    body = _put(
        api,
        {
            "enabled": True,
            "entries": ["203.0.113.10", "198.51.100.0/24", "10.8.0.10-10.8.0.20"],
        },
        admin,
    )
    assert body.status_code == 200, body.text
    saved = body.json()
    assert saved["enabled"] is True
    assert saved["source"] == "db"
    assert saved["entries"] == [
        "203.0.113.10",
        "198.51.100.0/24",
        "10.8.0.10-10.8.0.20",
    ]

    # 生效：非名单来源访问被 444 拒绝，且响应为空
    import asyncio

    from app import main as main_module

    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    async def downstream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    asyncio.run(
        main_module.PanelAccessControlMiddleware(downstream)(
            _scope(peer="192.0.2.9"), receive, send
        )
    )
    statuses = [m.get("status") for m in sent if m["type"] == "http.response.start"]
    assert statuses == [444], sent
    # 名单内来源照常放行
    sent.clear()
    asyncio.run(
        main_module.PanelAccessControlMiddleware(downstream)(
            _scope(peer="10.8.0.15"), receive, send
        )
    )
    statuses = [m.get("status") for m in sent if m["type"] == "http.response.start"]
    assert statuses == [200], sent


def test_save_rejects_self_lock(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """保存后当前管理员自己不在名单内 → 400，配置不落库。"""
    admin = auth_headers(api)
    monkeypatch.setattr("app.routers.panel._current_ip", lambda _req: "203.0.113.5")
    resp = _put(api, {"enabled": True, "entries": ["203.0.113.10"]}, admin)
    assert resp.status_code == 400, resp.text
    assert "当前来源 IP" in resp.json()["detail"]

    # 未落库：仍是默认的未启用
    state = api.get("/api/panel/allowlist", headers=admin).json()
    assert state["has_db"] is False
    assert state["enabled"] is False


def test_save_allows_when_self_is_inside(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = auth_headers(api)
    monkeypatch.setattr("app.routers.panel._current_ip", lambda _req: "203.0.113.5")
    resp = _put(
        api,
        {"enabled": True, "entries": ["203.0.113.0/24", "198.51.100.10"]},
        admin,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is True


def test_save_rejects_invalid_entries(api: TestClient) -> None:
    admin = auth_headers(api)
    # 当前来源不是合法 IP，先关掉 enabled 才能走到「非法条目」那一步
    resp = _put(api, {"enabled": False, "entries": ["not-an-ip"]}, admin)
    assert resp.status_code == 400
    assert "不是合法的 IP" in resp.json()["detail"]


def test_reset_to_env_falls_back(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    admin = auth_headers(api)

    # 保存一份在线配置（关闭态，避免自锁）
    assert _put(api, {"enabled": False, "entries": ["10.0.0.1"]}, admin).status_code == 200
    cur = api.get("/api/panel/allowlist", headers=admin).json()
    assert cur["source"] == "db"
    assert cur["env_entries"] == ["203.0.113.0/24"]

    # 恢复到配置文件
    resp = _put(api, {"enabled": False, "entries": [], "reset_to_env": True}, admin)
    assert resp.status_code == 200, resp.text
    after = resp.json()
    assert after["has_db"] is False
    assert after["source"] == "env"
    assert after["enabled"] is True
    assert after["entries"] == ["203.0.113.0/24"]

def test_admin_saves_denylist_and_it_takes_effect(api: TestClient) -> None:
    admin = auth_headers(api)
    body = _put(
        api,
        {
            "enabled": False,
            "entries": [],
            "deny_entries": ["198.51.100.66", "192.0.2.0/24"],
        },
        admin,
    )
    assert body.status_code == 200, body.text
    saved = body.json()
    assert saved["enabled"] is False
    assert saved["source"] == "db"
    assert saved["deny_enabled"] is True
    assert saved["deny_entries"] == ["198.51.100.66", "192.0.2.0/24"]


def test_save_rejects_self_lock_by_denylist(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """保存后当前来源命中黑名单 → 400，配置不落库。"""
    admin = auth_headers(api)
    monkeypatch.setattr("app.routers.panel._current_ip", lambda _req: "198.51.100.66")
    resp = _put(
        api,
        {"enabled": False, "entries": [], "deny_entries": ["198.51.100.66"]},
        admin,
    )
    assert resp.status_code == 400, resp.text
    assert "当前来源 IP" in resp.json()["detail"]

    state = api.get("/api/panel/allowlist", headers=admin).json()
    assert state["has_db"] is False
    assert state["deny_entries"] == []


def test_save_rejects_invalid_deny_entries(api: TestClient) -> None:
    admin = auth_headers(api)
    resp = _put(
        api,
        {"enabled": False, "entries": [], "deny_entries": ["not-an-ip"]},
        admin,
    )
    assert resp.status_code == 400
    assert "不是合法的 IP" in resp.json()["detail"]


def test_reset_to_env_restores_deny_list(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    monkeypatch.setattr(settings, "panel_deny_cidrs", "198.51.100.66")
    accesscontrol._compile_env_deny.cache_clear()
    admin = auth_headers(api)

    assert _put(
        api,
        {"enabled": False, "entries": [], "deny_entries": ["192.0.2.1"]},
        admin,
    ).status_code == 200
    cur = api.get("/api/panel/allowlist", headers=admin).json()
    assert cur["source"] == "db"
    assert cur["env_deny_entries"] == ["198.51.100.66"]

    resp = _put(api, {"enabled": False, "entries": [], "deny_entries": [], "reset_to_env": True}, admin)
    assert resp.status_code == 200, resp.text
    after = resp.json()
    assert after["has_db"] is False
    assert after["source"] == "env"
    assert after["deny_enabled"] is True
    assert after["deny_entries"] == ["198.51.100.66"]

def test_recent_denied_visible_and_clearable(api: TestClient) -> None:
    accesscontrol.clear_recent_denied()
    accesscontrol.record_denied("198.51.100.7", "/", "http", "deny")
    admin = auth_headers(api)
    body = api.get("/api/panel/allowlist", headers=admin).json()
    assert [item["ip"] for item in body["recent_denied"]] == ["198.51.100.7"]

    resp = api.post("/api/panel/allowlist/recent-denied/clear", headers=admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["recent_denied"] == []
    # 未登录不行
    assert api.post("/api/panel/allowlist/recent-denied/clear").status_code == 401
