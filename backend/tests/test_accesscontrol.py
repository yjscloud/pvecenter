"""面板准入白名单 / 黑名单的单元测试（``app/accesscontrol.py`` 与中间件）。

重点：
* 未配置时完全放行（升级兼容）；
* 配置白名单后只放行名单内来源，回环例外；
* 支持单个 IP、CIDR 网段与起止 IP 段；
* 黑名单命中即拒绝，优先级高于白名单，白名单未启用时也生效，回环不受限制；
* 写错的条目不会悄悄放开访问（失败关闭）；
* IPv4-mapped IPv6 能正确归类；
* 拒绝时的响应是 444 空响应 + 断开（WebSocket 直接 close），不泄露任何内容。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import accesscontrol, main, security  # noqa: E402
from app.config import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """每个用例前后清掉解析缓存，避免配置串串味。"""
    accesscontrol.reset_cache()
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    yield
    accesscontrol.reset_cache()
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()


def test_disabled_allowlist_allows_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    assert accesscontrol.configured() is False
    assert accesscontrol.is_allowed("198.51.100.7") is True
    assert accesscontrol.is_allowed("") is True


def test_allowlist_allows_configured_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "panel_allow_cidrs", "203.0.113.0/24, 10.0.0.5/24, 192.168.1.9"
    )
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.configured() is True
    assert accesscontrol.is_allowed("203.0.113.9") is True
    # strict=False：10.0.0.5/24 按 10.0.0.0/24 处理
    assert accesscontrol.is_allowed("10.0.0.200") is True
    # 单个 IP 也支持
    assert accesscontrol.is_allowed("192.168.1.9") is True
    assert accesscontrol.is_allowed("192.168.1.10") is False
    assert accesscontrol.is_allowed("198.51.100.1") is False


def test_allowlist_allows_ip_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "panel_allow_cidrs", "10.8.0.10-10.8.0.20,2001:db8::1-2001:db8::5"
    )
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.is_allowed("10.8.0.10") is True
    assert accesscontrol.is_allowed("10.8.0.15") is True
    assert accesscontrol.is_allowed("10.8.0.20") is True
    assert accesscontrol.is_allowed("10.8.0.21") is False
    assert accesscontrol.is_allowed("10.8.0.9") is False
    assert accesscontrol.is_allowed("2001:db8::3") is True
    assert accesscontrol.is_allowed("2001:db8::6") is False


def test_allowlist_always_allows_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    # 反代 / 健康检查从回环来，一刀切会把它们一起挡掉
    assert accesscontrol.is_allowed("127.0.0.1") is True
    assert accesscontrol.is_allowed("127.0.0.2") is True
    assert accesscontrol.is_allowed("::1") is True


def test_ipv4_mapped_ipv6_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.is_allowed("::ffff:203.0.113.9") is True
    assert accesscontrol.is_allowed("::ffff:198.51.100.9") is False


def test_invalid_entries_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "panel_allow_cidrs", "not-an-ip, 192.168.1.0/24"
    )
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.has_invalid_entries() is True
    # 合法项仍生效
    assert accesscontrol.is_allowed("192.168.1.8") is True
    # 非法项不会退化成「允许所有人」
    assert accesscontrol.is_allowed("8.8.8.8") is False


def test_normalize_ip_rejects_garbage() -> None:
    assert accesscontrol.normalize_ip("") == ""
    assert accesscontrol.normalize_ip("not-an-ip") == ""
    assert accesscontrol.normalize_ip("[::1]") == "::1"


# ----------------------------------------------------------- 在线配置解析
def test_snapshot_from_db_enabled_and_disabled() -> None:
    raw = '{"enabled": true, "entries": ["203.0.113.10", "198.51.100.0/24"]}'
    snap = accesscontrol._snapshot_from_raw(raw)
    assert snap["source"] == "db"
    assert snap["enabled"] is True
    assert snap["entries"] == ["203.0.113.10", "198.51.100.0/24"]
    assert accesscontrol.allowed_in_state("203.0.113.10", snap) is True
    assert accesscontrol.allowed_in_state("198.51.100.7", snap) is True
    assert accesscontrol.allowed_in_state("192.0.2.1", snap) is False
    assert accesscontrol.allowed_in_state("127.0.0.1", snap) is True

    # 显式关闭：不再回落到环境变量
    snap_off = accesscontrol._snapshot_from_raw('{"enabled": false, "entries": ["203.0.113.10"]}')
    assert snap_off["source"] == "db"
    assert snap_off["enabled"] is False
    assert accesscontrol.allowed_in_state("192.0.2.1", snap_off) is True


def test_snapshot_from_broken_db_json_fails_closed() -> None:
    snap = accesscontrol._snapshot_from_raw("{not-json")
    assert snap["enabled"] is True
    assert snap["entries"] == []
    assert accesscontrol.allowed_in_state("203.0.113.10", snap) is False
    assert accesscontrol.allowed_in_state("127.0.0.1", snap) is True


def test_normalize_entries_validates_and_dedupes() -> None:
    assert accesscontrol.normalize_entries(
        [" 203.0.113.10 ", "203.0.113.10", "10.0.0.5/24", "10.0.0.10-10.0.0.20", ""]
    ) == ["203.0.113.10", "10.0.0.0/24", "10.0.0.10-10.0.0.20"]
    with pytest.raises(ValueError):
        accesscontrol.normalize_entries(["not-an-ip"])
    with pytest.raises(ValueError):
        accesscontrol.normalize_entries(["10.0.0.20-10.0.0.10"])
    with pytest.raises(ValueError):
        accesscontrol.normalize_entries(["10.0.0.1-::1"])


# --------------------------------------------------------------- 中间件拒绝
def _scope(
    *,
    peer: str = "203.0.113.5",
    path: str = "/",
    scope_type: str = "http",
) -> Dict[str, Any]:
    return {
        "type": scope_type,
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


async def _downstream(scope, receive, send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _call_middleware(scope: Dict[str, Any]) -> List[Dict[str, Any]]:
    sent: List[Dict[str, Any]] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    asyncio.run(
        main.PanelAccessControlMiddleware(_downstream)(scope, receive, send)
    )
    return sent


def test_middleware_denies_with_empty_444(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()

    sent = _call_middleware(_scope(peer="198.51.100.7", path="/"))
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 444
    headers = dict(sent[0]["headers"])
    assert headers[b"connection"] == b"close"
    assert headers[b"content-length"] == b"0"
    assert b"content-type" not in headers
    assert sent[1]["type"] == "http.response.body"
    assert sent[1]["body"] == b""
    # 响应里不出现任何可识别的内容
    assert b"detail" not in b"".join(
        value for _name, value in sent[0]["headers"] if isinstance(value, bytes)
    )


def test_middleware_denies_health_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """白名单没有例外路径：连 /api/health 也不给非白名单来源任何响应。"""
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    sent = _call_middleware(_scope(peer="198.51.100.7", path="/api/health"))
    assert sent[0]["status"] == 444


def test_middleware_allows_listed_and_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    for peer in ("203.0.113.9", "127.0.0.1", "::1"):
        sent = _call_middleware(_scope(peer=peer))
        assert sent[0]["status"] == 200


def test_middleware_allows_everything_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    sent = _call_middleware(_scope(peer="198.51.100.7"))
    assert sent[0]["status"] == 200


def test_middleware_ignores_forged_forwarded_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """不可信对端自己填的 X-Forwarded-For 不换来放行。"""
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    monkeypatch.setattr(settings, "forwarded_allow_ips", "127.0.0.1")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    scope = _scope(peer="198.51.100.7")
    scope["headers"] = [
        (b"host", b"panel.example.com"),
        (b"x-forwarded-for", b"203.0.113.9"),
    ]
    sent = _call_middleware(scope)
    assert sent[0]["status"] == 444


def test_middleware_websocket_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    sent = _call_middleware(_scope(peer="198.51.100.7", scope_type="websocket"))
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_middleware_lifespan_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "203.0.113.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    sent: List[Dict[str, Any]] = []

    async def _lifespan(scope, receive, send):
        await send({"type": "lifespan.startup.complete"})

    async def call():
        await main.PanelAccessControlMiddleware(_lifespan)(
            {"type": "lifespan", "asgi": {"version": "3.0"}},
            lambda: None,
            lambda message: asyncio.sleep(0, result=sent.append(message)),
        )

    asyncio.run(call())
    assert sent == [{"type": "lifespan.startup.complete"}]

# ------------------------------------------------------------------ 黑名单
def test_env_denylist_blocks_without_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    monkeypatch.setattr(settings, "panel_deny_cidrs", "198.51.100.66,192.0.2.0/24")
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.configured() is False
    assert accesscontrol.deny_configured() is True
    assert accesscontrol.is_allowed("198.51.100.66") is False
    assert accesscontrol.is_allowed("192.0.2.7") is False
    # 未命中黑名单的照常放行
    assert accesscontrol.is_allowed("203.0.113.9") is True


def test_denylist_overrides_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "panel_allow_cidrs", "203.0.113.0/24"
    )
    monkeypatch.setattr(settings, "panel_deny_cidrs", "203.0.113.5")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.is_allowed("203.0.113.5") is False
    assert accesscontrol.is_allowed("203.0.113.6") is True
    assert accesscontrol.is_allowed("198.51.100.1") is False


def test_loopback_bypasses_denylist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_deny_cidrs", "127.0.0.0/8,::1/128")
    accesscontrol._compile_env_deny.cache_clear()
    # 反代 / 健康检查从回环来，黑名单也不能把它拦死
    assert accesscontrol.is_allowed("127.0.0.1") is True
    assert accesscontrol.is_allowed("::1") is True
    assert accesscontrol.is_allowed("198.51.100.7") is True


def test_invalid_deny_entries_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "panel_allow_cidrs", ""
    )
    monkeypatch.setattr(settings, "panel_deny_cidrs", "not-an-ip,192.0.2.0/24")
    accesscontrol._compile_env_deny.cache_clear()
    assert accesscontrol.has_invalid_deny_entries() is True
    assert accesscontrol.is_allowed("192.0.2.7") is False
    # 非法项不会把黑名单废掉，其余来源仍放行
    assert accesscontrol.is_allowed("203.0.113.9") is True


def test_db_denylist_snapshot() -> None:
    raw = (
        '{"enabled": false, "entries": [], '
        '"deny_entries": ["198.51.100.66", "192.0.2.0/24"]}'
    )
    snap = accesscontrol._snapshot_from_raw(raw)
    assert snap["source"] == "db"
    assert snap["deny_enabled"] is True
    assert snap["deny_entries"] == ["198.51.100.66", "192.0.2.0/24"]
    assert snap["db_deny_entries"] == ["198.51.100.66", "192.0.2.0/24"]
    # 白名单关闭时黑名单仍生效
    assert accesscontrol.allowed_in_state("198.51.100.66", snap) is False
    assert accesscontrol.allowed_in_state("203.0.113.9", snap) is True
    assert accesscontrol.allowed_in_state("127.0.0.1", snap) is True


def test_middleware_denies_denylisted_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    monkeypatch.setattr(settings, "panel_deny_cidrs", "198.51.100.0/24")
    accesscontrol._compile_env_deny.cache_clear()
    sent = _call_middleware(_scope(peer="198.51.100.7"))
    assert sent[0]["status"] == 444
    # 其它来源照常放行
    sent_ok = _call_middleware(_scope(peer="203.0.113.9"))
    assert sent_ok[0]["status"] == 200

# --------------------------------------------------- 最近被拒绝来源（排查记录）
def test_record_denied_dedupes_and_orders() -> None:
    accesscontrol.clear_recent_denied()
    accesscontrol.record_denied("198.51.100.7", "/", "http", "deny")
    accesscontrol.record_denied("198.51.100.7", "/api/login", "http", "deny")
    accesscontrol.record_denied("203.0.113.9", "/ws", "websocket", "allow")
    items = accesscontrol.recent_denied()
    assert [item["ip"] for item in items] == ["203.0.113.9", "198.51.100.7"]
    by_ip = {item["ip"]: item for item in items}
    assert by_ip["198.51.100.7"]["count"] == 2
    assert by_ip["198.51.100.7"]["path"] == "/api/login"
    assert by_ip["198.51.100.7"]["reason"] == "deny"
    assert by_ip["203.0.113.9"]["scope"] == "websocket"
    assert by_ip["203.0.113.9"]["reason"] == "allow"
    # 非法地址不记录
    accesscontrol.record_denied("not-an-ip", "/", "http", "allow")
    assert len(accesscontrol.recent_denied()) == 2
    accesscontrol.clear_recent_denied()
    assert accesscontrol.recent_denied() == []


def test_recent_denied_caps_at_max() -> None:
    accesscontrol.clear_recent_denied()
    for i in range(accesscontrol.RECENT_DENIED_MAX + 10):
        accesscontrol.record_denied(f"198.51.100.{i}", "/", "http", "allow")
    items = accesscontrol.recent_denied()
    assert len(items) == accesscontrol.RECENT_DENIED_MAX
    assert items[0]["ip"] == f"198.51.100.{accesscontrol.RECENT_DENIED_MAX + 9}"
    accesscontrol.clear_recent_denied()


def test_middleware_records_denied_source(monkeypatch: pytest.MonkeyPatch) -> None:
    accesscontrol.clear_recent_denied()
    monkeypatch.setattr(settings, "panel_allow_cidrs", "")
    monkeypatch.setattr(settings, "panel_deny_cidrs", "198.51.100.0/24")
    accesscontrol._compile_env.cache_clear()
    accesscontrol._compile_env_deny.cache_clear()
    sent = _call_middleware(_scope(peer="198.51.100.7", path="/api/login"))
    assert sent[0]["status"] == 444
    items = accesscontrol.recent_denied()
    assert len(items) == 1
    assert items[0]["ip"] == "198.51.100.7"
    assert items[0]["reason"] == "deny"
    assert items[0]["path"] == "/api/login"
    accesscontrol.clear_recent_denied()
