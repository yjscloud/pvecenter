"""规则级通知覆盖：渠道三态、静默 / 维护、模板覆盖、模板库与级别路由。

这组用例盯四件事：
* 有效渠道只能收窄，且 ``on`` 只绕过级别路由、不能绕开账号级渠道开关；
* 旧客户端整表保存时，没带的新字段沿用库里的值（不能被静默抹掉）；
* 模板合并是**字段级**的，规则只改一段时其余仍用用户模板；
* 模板库按语言取变体，缺失语言时回落另一种，而不是直接退回内置文案。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import alerting, database, notifications, store  # noqa: E402
from test_api_routes import api, auth_headers  # noqa: E402,F401


async def _shutdown_pool(coro):
    try:
        return await coro
    finally:
        await database.close_pool()


def _run(coro):
    return asyncio.run(_shutdown_pool(coro))


@pytest.fixture()
def db(clean_mysql_db):
    _run(store.init_db())
    _run(alerting.init_table())
    _run(notifications.init_table())
    yield


ALL_ON = {"enabled": True}
ALL_OFF = {"enabled": False}


# ============================================================ 纯函数：渠道解析
class TestEffectiveChannels:
    def test_defaults_are_all_inherit(self) -> None:
        rule = alerting.normalise_rule({"metric": "cpu", "threshold": 80})
        assert rule["channels"] == {
            "feishu": "inherit",
            "email": "inherit",
            "webhook": "inherit",
        }
        plan = alerting.effective_channels(rule, ALL_ON, ALL_ON, ALL_ON)
        assert plan["channels"] == {"feishu": True, "email": True, "webhook": True}

    def test_invalid_state_falls_back_to_inherit(self) -> None:
        assert alerting.normalise_rule_channels(
            {"feishu": "OFF", "email": "bogus", "webhook": None}
        ) == {"feishu": "off", "email": "inherit", "webhook": "inherit"}

    def test_rule_off_and_severity_routing_narrow(self) -> None:
        rule = {
            "metric": "cpu",
            "threshold": 95,
            "severity": "info",
            "channels": {"feishu": "off", "email": "inherit", "webhook": "on"},
        }
        routing = {
            "info": {"feishu": True, "email": False, "webhook": False},
            "major": {"feishu": True, "email": True, "webhook": True},
            "critical": {"feishu": True, "email": True, "webhook": True},
        }
        plan = alerting.effective_channels(
            rule, ALL_ON, ALL_ON, ALL_ON, routing=routing
        )
        assert plan["channels"] == {
            "feishu": False,
            "email": False,
            "webhook": True,
        }
        assert plan["reasons"]["feishu"] == "rule_off"
        assert plan["reasons"]["email"] == "severity_routing"

    def test_on_cannot_override_account_channel_switch(self) -> None:
        rule = {
            "metric": "cpu",
            "threshold": 80,
            "channels": {"feishu": "on", "email": "on", "webhook": "on"},
        }
        plan = alerting.effective_channels(rule, ALL_OFF, ALL_ON, ALL_OFF)
        assert plan["channels"] == {
            "feishu": False,
            "email": True,
            "webhook": False,
        }
        assert plan["reasons"]["feishu"] == "channel_disabled"

    def test_rollback_switch_ignores_rule_and_routing(self) -> None:
        rule = {
            "metric": "cpu",
            "threshold": 80,
            "channels": {"feishu": "off", "email": "off", "webhook": "off"},
        }
        plan = alerting.effective_channels(
            rule,
            ALL_ON,
            ALL_ON,
            ALL_ON,
            routing={"info": {"feishu": False, "email": False, "webhook": False}},
            overrides_enabled=False,
        )
        assert plan["channels"] == {"feishu": True, "email": True, "webhook": True}

    def test_plan_channel_ids_matches_effective_set(self) -> None:
        rule = {"channels": {"feishu": "off", "email": "inherit", "webhook": "on"}}
        plan = alerting.effective_channels(rule, ALL_ON, ALL_ON, ALL_ON)
        # CHANNEL_IDS 的固定顺序；inbox 不在规则可关的渠道里
        assert alerting.plan_channel_ids(plan) == ["email", "webhook"]


class TestSeverityAndWindows:
    def test_explicit_severity_wins(self) -> None:
        assert (
            alerting.rule_severity({"metric": "cpu", "threshold": 50, "severity": "critical"})
            == "critical"
        )

    def test_state_metric_is_critical(self) -> None:
        assert alerting.rule_severity({"metric": "offline"}) == "critical"

    def test_threshold_derivation(self) -> None:
        assert alerting.rule_severity({"metric": "cpu", "threshold": 95}) == "critical"
        assert alerting.rule_severity({"metric": "cpu", "threshold": 80}) == "major"
        assert alerting.rule_severity({"metric": "cpu", "threshold": 50}) == "info"

    def test_silence_ttl_and_maintenance_window(self) -> None:
        now = time.time()
        assert alerting.rule_silenced({"silence_until": int(now) + 60}, now) is True
        assert alerting.rule_silenced({"silence_until": int(now) - 1}, now) is False
        window = {"start": int(now) - 10, "end": int(now) + 10}
        assert alerting.rule_silenced({"maintenance": window}, now) is True


# ============================================================ 纯函数：模板合并
class TestTemplateComposition:
    def test_field_level_fallback(self) -> None:
        user = {
            "enabled": True,
            "subject": "用户主题",
            "body": {"mem": "用户内存", "cpu": "用户CPU"},
            "feishu": {"mem": "用户卡片"},
        }
        rule = alerting.normalise_rule(
            {
                "metric": "cpu",
                "threshold": 80,
                "template": {
                    "enabled": True,
                    "subject": "",
                    "body": {"cpu": "规则CPU"},
                    "feishu": {},
                },
            }
        )
        merged = alerting.compose_rule_template(rule, user)
        assert merged["subject"] == "用户主题"
        assert merged["body"]["cpu"] == "规则CPU"
        # 规则没写的页签继续用用户模板
        assert merged["body"]["mem"] == "用户内存"
        assert merged["feishu"]["mem"] == "用户卡片"

    def test_inline_beats_library(self) -> None:
        library = {
            "id": "t1",
            "name": "库模板",
            "variants": {
                "zh-CN": {
                    "subject": "库主题",
                    "body": alerting._template_sections({"cpu": "库CPU"}),
                    "feishu": alerting._template_sections({}),
                },
                "en": {
                    "subject": "Library",
                    "body": alerting._template_sections({"cpu": "lib cpu"}),
                    "feishu": alerting._template_sections({}),
                },
            },
        }
        rule = alerting.normalise_rule(
            {
                "metric": "cpu",
                "threshold": 80,
                "template_id": "t1",
                "template": {"enabled": True, "body": {"cpu": "内联CPU"}},
            }
        )
        merged = alerting.compose_rule_template(rule, None, library, "zh-CN")
        assert merged["subject"] == "库主题"
        assert merged["body"]["cpu"] == "内联CPU"

    def test_library_language_falls_back_to_other_variant(self) -> None:
        entry = {
            "variants": {
                "zh-CN": {"subject": "只有中文", "body": {}, "feishu": {}},
                "en": {"subject": "", "body": {}, "feishu": {}},
            }
        }
        assert alerting.library_variant(entry, "en")["subject"] == "只有中文"


# ============================================================ 落库：保存兼容性
class TestRulePersistence:
    def test_old_client_save_preserves_new_fields(self, db) -> None:
        _run(
            alerting.save_rules_for(
                [
                    {
                        "id": "r1",
                        "name": "磁盘",
                        "metric": "disk",
                        "threshold": 85,
                        "channels": {"feishu": "off", "email": "inherit", "webhook": "on"},
                        "silence_until": int(time.time()) + 3600,
                        "template_id": "tpl1",
                        "template": {"enabled": True, "body": {"disk": "规则磁盘"}},
                    }
                ],
                "alice",
            )
        )
        # 模拟旧前端：只带旧字段，整表保存
        _run(
            alerting.save_rules_for(
                [{"id": "r1", "name": "磁盘", "metric": "disk", "threshold": 90}],
                "alice",
            )
        )
        saved = _run(alerting.load_rules())[0]
        assert saved["channels"]["feishu"] == "off"
        assert saved["silence_until"] > 0
        assert saved["template_id"] == "tpl1"
        assert saved["template"]["body"]["disk"] == "规则磁盘"

        # 显式传默认值 = 重置（不是「没带」）
        _run(
            alerting.save_rules_for(
                [
                    {
                        "id": "r1",
                        "name": "磁盘",
                        "metric": "disk",
                        "threshold": 90,
                        "channels": {
                            "feishu": "inherit",
                            "email": "inherit",
                            "webhook": "inherit",
                        },
                        "template_id": "",
                        "template": {"enabled": False},
                    }
                ],
                "alice",
            )
        )
        reset = _run(alerting.load_rules())[0]
        assert reset["channels"]["feishu"] == "inherit"
        assert reset["template_id"] == ""
        assert reset["template"]["enabled"] is False

    def test_duplicate_rule_off_wins(self) -> None:
        merged = alerting._dedupe_by_id(
            [
                {
                    "id": "r1",
                    "username": "alice",
                    "channels": {"feishu": "inherit", "email": "on", "webhook": "off"},
                },
                {
                    "id": "r1",
                    "username": "alice",
                    "channels": {"feishu": "off", "email": "inherit", "webhook": "on"},
                },
            ]
        )
        assert merged[0]["channels"] == {
            "feishu": "off",
            "email": "on",
            "webhook": "off",
        }

    def test_severity_routing_roundtrip(self, db) -> None:
        default = _run(alerting.load_severity_routing("alice"))
        assert default["critical"] == {"feishu": True, "email": True, "webhook": True}
        saved = _run(
            alerting.save_severity_routing(
                {"critical": {"email": False}}, "alice"
            )
        )
        assert saved["critical"]["email"] is False
        # 没传的级别 / 渠道保持默认
        assert saved["info"]["email"] is True
        assert _run(alerting.load_severity_routing("bob"))["critical"]["email"] is True

    def test_rule_order_roundtrip_and_sanitised(self, db) -> None:
        assert _run(alerting.load_rule_order("alice")) == []
        saved = _run(
            alerting.save_rule_order(["b", "a", "b", "", None], "alice")
        )
        # 去重、丢弃空值；顺序按用户隔离
        assert saved == ["b", "a"]
        assert _run(alerting.load_rule_order("alice")) == ["b", "a"]
        assert _run(alerting.load_rule_order("bob")) == []

    def test_template_library_is_per_user_and_keeps_languages(self, db) -> None:
        saved = _run(
            alerting.save_template_library(
                [
                    {
                        "id": "t1",
                        "name": "生产告警",
                        "variants": {
                            "zh-CN": {"subject": "中文", "body": {"cpu": "中文CPU"}},
                            "en": {"subject": "English", "body": {"cpu": "EN CPU"}},
                        },
                    }
                ],
                "alice",
            )
        )
        assert saved[0]["variants"]["zh-CN"]["body"]["cpu"] == "中文CPU"
        assert saved[0]["variants"]["en"]["subject"] == "English"
        assert _run(alerting.load_template_library("bob")) == []

    def test_rule_overrides_default_on_and_rollback(self, db) -> None:
        assert _run(alerting.load_rule_overrides()) is True
        assert _run(alerting.save_rule_overrides(False)) is False
        assert _run(alerting.load_rule_overrides()) is False
        _run(alerting.save_rule_overrides(True))


# ============================================================ dispatch 使用显式渠道
class _Recorder:
    def __init__(self, monkeypatch) -> None:
        self.calls: Dict[str, int] = {
            alerting.CHANNEL_FEISHU: 0,
            alerting.CHANNEL_EMAIL: 0,
            alerting.CHANNEL_WEBHOOK: 0,
            alerting.CHANNEL_INBOX: 0,
        }

        async def send_feishu(card, owner=""):
            self.calls[alerting.CHANNEL_FEISHU] += 1
            return True, "已发送"

        async def send_email(owner, title, text):
            self.calls[alerting.CHANNEL_EMAIL] += 1
            return True, "已发送"

        async def send_webhook(*args, **kwargs):
            self.calls[alerting.CHANNEL_WEBHOOK] += 1
            return True, "已发送"

        monkeypatch.setattr(alerting, "send_feishu", send_feishu)
        monkeypatch.setattr(alerting, "send_alert_email", send_email)
        monkeypatch.setattr(alerting, "send_webhook", send_webhook)


def test_dispatch_only_sends_channels_in_plan(db, monkeypatch) -> None:
    rec = _Recorder(monkeypatch)
    plan = {
        "channels": {"feishu": False, "email": True, "webhook": False},
        "reasons": {},
        "severity": "major",
        "states": {},
    }
    ok, _ = _run(
        alerting.dispatch(
            "alice",
            ALL_ON,
            ALL_ON,
            "t",
            "b",
            {},
            webhook=ALL_ON,
            channels=plan,
        )
    )
    assert ok is True
    assert rec.calls == {
        alerting.CHANNEL_FEISHU: 0,
        alerting.CHANNEL_EMAIL: 1,
        alerting.CHANNEL_WEBHOOK: 0,
        alerting.CHANNEL_INBOX: 0,
    }


# ============================================================ 端到端：评估链路
class _EvalClient:
    class conn:  # noqa: N801 - 只要有个对象给日志用
        configured = True
        host = "10.0.0.1"

    async def cluster_resources(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "qemu",
                "node": "pve",
                "vmid": 100,
                "name": "vm-a",
                "status": "running",
                "cpu": 0.95,
                "maxcpu": 4,
                "mem": 1,
                "maxmem": 2,
                "disk": 0,
                "maxdisk": 100,
            }
        ]


def _wire_evaluate(monkeypatch, rules: List[Dict[str, Any]], calls: List[Dict[str, Any]]):
    async def fake_rules():
        return rules

    async def fake_dispatch(
        owner,
        feishu,
        email_cfg,
        title,
        text,
        card,
        webhook=None,
        context=None,
        source="",
        **kwargs,
    ):
        calls.append({"owner": owner, "context": context, **kwargs})
        return True, "已发送"

    async def fake_ip(client, node, vmid):
        return ""

    monkeypatch.setattr(alerting, "get_client", lambda: _EvalClient())
    monkeypatch.setattr(alerting, "load_rules", fake_rules)
    monkeypatch.setattr(alerting, "dispatch", fake_dispatch)
    monkeypatch.setattr(alerting, "resolve_vm_ip", fake_ip)


def _eval_rule(**extra: Any) -> Dict[str, Any]:
    return {
        "id": "r1",
        "username": "alice",
        "name": "CPU 高负载",
        "target_type": "vm",
        "target": "*",
        "metric": "cpu",
        "threshold": 95,
        "enabled": True,
        **extra,
    }


def test_evaluate_narrows_channels_and_passes_rule_template(db, monkeypatch) -> None:
    """规则级关掉的渠道既不投递，也不进历史；规则模板真的传到了 dispatch。"""
    calls: List[Dict[str, Any]] = []
    _wire_evaluate(
        monkeypatch,
        [
            _eval_rule(
                channels={"feishu": "off", "email": "inherit", "webhook": "off"},
                template={
                    "enabled": True,
                    "subject": "",
                    "body": {"cpu": "规则模板 {value}"},
                    "feishu": {},
                },
            )
        ],
        calls,
    )
    _run(
        alerting.save_webhook(
            {"enabled": True, "webhook": "https://example.invalid/hook"}, owner="alice"
        )
    )

    _run(alerting.evaluate())

    row = _run(alerting.history(10))[0]
    # 飞书与 Webhook 被规则关掉，只剩邮件 + record 补的站内信
    assert row["channel"] == "email,inbox"
    assert calls, "dispatch 应该被调用"
    assert calls[0]["template"]["body"]["cpu"] == "规则模板 {value}"
    assert calls[0]["context"]["severity"] == "严重"


def test_evaluate_silence_suppresses_notifications_and_history(db, monkeypatch) -> None:
    """静默 TTL 内：巡检照跑，但不发通知、不记历史。"""
    calls: List[Dict[str, Any]] = []
    _wire_evaluate(
        monkeypatch,
        [_eval_rule(silence_until=int(time.time()) + 3600)],
        calls,
    )

    _run(alerting.evaluate())

    assert calls == []
    assert _run(alerting.history(10)) == []


# ============================================================ 接口
class TestRuleOverrideApi:
    def test_overview_exposes_policy_defaults(self, api) -> None:
        body = api.get("/api/alerts", headers=auth_headers(api)).json()
        assert body["rule_overrides_enabled"] is True
        assert body["severity_routing"]["critical"]["email"] is True
        assert body["severity_levels"][0]["id"] == "critical"
        assert body["template_library"] == []

    def test_rollback_switch_roundtrip(self, api) -> None:
        headers = auth_headers(api)
        resp = api.put(
            "/api/alerts/rule-overrides", json={"enabled": False}, headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rule_overrides_enabled"] is False
        assert (
            api.get("/api/alerts", headers=headers).json()["rule_overrides_enabled"]
            is False
        )
        api.put("/api/alerts/rule-overrides", json={"enabled": True}, headers=headers)

    def test_severity_routing_is_saved_per_user(self, api) -> None:
        headers = auth_headers(api)
        resp = api.put(
            "/api/alerts/severity-routing",
            json={"critical": {"email": False}},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["severity_routing"]["critical"]["email"] is False
        # 没传的级别保持默认
        assert resp.json()["severity_routing"]["info"]["email"] is True

    def test_rule_order_is_saved_for_current_user(self, api) -> None:
        headers = auth_headers(api)
        resp = api.put(
            "/api/alerts/rules/order",
            json={"order": ["r2", "r1", "r2", ""]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rule_order"] == ["r2", "r1"]
        body = api.get("/api/alerts", headers=headers).json()
        assert body["rule_order"] == ["r2", "r1"]

    def test_template_library_and_rule_preview(self, api) -> None:
        headers = auth_headers(api)
        resp = api.put(
            "/api/alerts/template-library",
            json={
                "templates": [
                    {
                        "id": "tpl-1",
                        "name": "生产",
                        "variants": {
                            "zh-CN": {"subject": "库主题", "body": {"cpu": "库正文"}},
                            "en": {"subject": "Library", "body": {"cpu": "lib body"}},
                        },
                    }
                ]
            },
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["template_library"][0]["name"] == "生产"

        preview = api.post(
            "/api/alerts/rules/preview",
            json={
                "rule": {
                    "metric": "cpu",
                    "threshold": 90,
                    "template": {
                        "enabled": True,
                        "subject": "",
                        "body": {"cpu": "级别 {severity} / {target}"},
                    },
                }
            },
            headers=headers,
        )
        assert preview.status_code == 200, preview.text
        assert "严重" in preview.json()["text"]
        assert "web-1" in preview.json()["text"]
