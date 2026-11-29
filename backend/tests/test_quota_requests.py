"""额度申请—审批（P2-2）。"""
from __future__ import annotations

from test_api_routes import api, auth_headers  # noqa: E402,F401

PASSWORD = "Unit-Test-Pa55word"


def _tenant(api, admin, tid: str) -> None:
    assert api.post(
        "/api/tenants", json={"id": tid, "name": tid}, headers=admin
    ).status_code == 200


def _user(api, admin, name: str, role: str, tenant: str) -> None:
    assert api.post(
        "/api/users",
        json={"username": name, "password": PASSWORD, "role": role, "tenant_id": tenant},
        headers=admin,
    ).status_code == 200


def _login(api, name: str) -> dict:
    resp = api.post("/api/auth/login", json={"username": name, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": "Bearer " + resp.json()["access_token"]}


def test_quota_request_flow(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _tenant(api, admin, "beta")
    _user(api, admin, "ta", "tenant_admin", "acme")
    _user(api, admin, "tb", "tenant_admin", "beta")
    _user(api, admin, "op", "operator", "acme")
    ta, tb, op = _login(api, "ta"), _login(api, "tb"), _login(api, "op")

    created = api.post(
        "/api/quota/requests",
        json={
            "quota": {"vm": {"count": 3, "cores": 6, "memory_mb": 8192}},
            "reason": "需要多建两台",
        },
        headers=op,
    )
    assert created.status_code == 200, created.text
    req_id = created.json()["id"]
    assert created.json()["tenant_id"] == "acme"

    # 本租户管理员能看到；别租户看不到 / 不能批
    pending = api.get("/api/quota/requests?status=pending", headers=ta)
    assert pending.status_code == 200
    assert req_id in {item["id"] for item in pending.json()["items"]}
    # 列表要带租户中文名：界面上不再直接暴露 internal_user 这类 slug
    row = next(item for item in pending.json()["items"] if item["id"] == req_id)
    assert row["tenant_name"] == "acme"
    assert api.get("/api/quota/requests", headers=tb).json()["items"] == []
    assert api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": True},
        headers=tb,
    ).status_code == 404

    # 通过后立即生效；重复审批 409
    decided = api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": True, "note": "ok"},
        headers=ta,
    )
    assert decided.status_code == 200, decided.text
    quota = api.get("/api/users/op/quota", headers=admin)
    assert quota.json()["quota"]["vm"]["count"] == 3
    # 不只是台数：CPU / 内存也必须一起落库，否则「批了但额度没涨」正是这种半截写入
    assert quota.json()["quota"]["vm"]["cores"] == 6
    assert quota.json()["quota"]["vm"]["memory_mb"] == 8192
    # 本人读到的生效额度也必须同步（页面上的额度胶囊走这一份）
    mine = api.get("/api/quota/me", headers=op)
    assert mine.status_code == 200, mine.text
    assert mine.json()["groups"]["vm"]["limits"]["cores"] == 6
    assert mine.json()["groups"]["vm"]["limits"]["memory_mb"] == 8192

    # 审批结果必须回到申请人的消息中心：正文带生效额度，点开能核对
    inbox = api.get("/api/notifications", headers=op).json()["items"]
    decision = [item for item in inbox if item["kind"] == "quota_decision"]
    assert decision, "申请人必须收到审批结果站内消息"
    assert "已通过" in decision[0]["title"]
    assert "6" in decision[0]["body"]
    assert api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": True},
        headers=ta,
    ).status_code == 409


def test_quota_request_requires_manager(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _user(api, admin, "op2", "operator", "acme")
    op = _login(api, "op2")
    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 1}}},
        headers=op,
    )
    assert created.status_code == 200
    assert api.post(
        f"/api/quota/requests/{created.json()['id']}/decide",
        json={"approve": True},
        headers=op,
    ).status_code == 403


#: 审计 detail 是 JSON 文本（见 store.add_audit）；只断言关键字，不解析整个对象，
#: 免得测试跟着字段顺序一起坏。
def _latest_decide_detail(api, admin) -> str:
    resp = api.get("/api/audit?action=quota.request.decide", headers=admin)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert items, "审批动作必须留下审计"
    return str(items[0].get("detail") or "")


def test_cannot_approve_own_request(api) -> None:
    """四眼原则：租户管理员不能批自己的申请；超管可兜底但审计要标出来。"""
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _user(api, admin, "ta-self", "tenant_admin", "acme")
    ta = _login(api, "ta-self")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 2}}, "reason": "自己提的"},
        headers=ta,
    )
    assert created.status_code == 200, created.text
    req_id = created.json()["id"]

    denied = api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": True},
        headers=ta,
    )
    assert denied.status_code == 403, denied.text
    assert "自己的" in denied.text

    # 超管自批自己的申请：允许，但审计里必须能看出这是自批
    own = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 2}}, "reason": "超管自测"},
        headers=admin,
    )
    assert own.status_code == 200, own.text
    assert api.post(
        f"/api/quota/requests/{own.json()['id']}/decide",
        json={"approve": True, "note": "超管兜底"},
        headers=admin,
    ).status_code == 200
    detail = _latest_decide_detail(api, admin)
    assert '"self_approval": true' in detail


def test_reject_requires_reason(api) -> None:
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _user(api, admin, "ta-r", "tenant_admin", "acme")
    _user(api, admin, "op-r", "operator", "acme")
    ta, op = _login(api, "ta-r"), _login(api, "op-r")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 1}}},
        headers=op,
    )
    req_id = created.json()["id"]

    blank = api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": False},
        headers=ta,
    )
    assert blank.status_code == 400, blank.text
    assert "理由" in blank.text

    rejected = api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": False, "note": "本租户额度已满"},
        headers=ta,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["note"] == "本租户额度已满"

    # 拒绝结果也要通知申请人，并且理由要进正文
    inbox = api.get("/api/notifications", headers=op).json()["items"]
    decision = [item for item in inbox if item["kind"] == "quota_decision"]
    assert decision, "拒绝申请后必须通知申请人"
    assert "未通过" in decision[0]["title"]
    assert "本租户额度已满" in decision[0]["body"]


def test_request_notifies_approvers(api) -> None:
    """提交申请后，本租户审批人的铃铛里必须出现一条待办。

    这条链路此前只有审计、没有通知：审批人不进租户界面就永远发现不了申请
    （页面通知与邮件都没有）。通知写在后台任务里，所以顺带验证「响应返回后
    确实落库了」。
    """
    admin = auth_headers(api)
    _tenant(api, admin, "acme")
    _user(api, admin, "ta-n", "tenant_admin", "acme")
    _user(api, admin, "op-n", "operator", "acme")
    ta, op = _login(api, "ta-n"), _login(api, "op-n")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 2, "memory_mb": 4096}}, "reason": "扩容"},
        headers=op,
    )
    assert created.status_code == 200, created.text

    items = api.get("/api/notifications", headers=ta).json()["items"]
    hits = [item for item in items if item["kind"] == "quota_request"]
    assert hits, "租户管理员必须收到额度申请通知"
    assert hits[0]["link"] == "/dashboard"
    assert "op-n" in hits[0]["body"]
    assert "内存 4 GB" in hits[0]["body"]

    # 申请人自己不该收到「催自己审批」的待办，但要有一条「已提交」回执
    own = api.get("/api/notifications", headers=op).json()["items"]
    assert not [item for item in own if item["kind"] == "quota_request"]
    receipts = [item for item in own if item["kind"] == "quota_request_sent"]
    assert receipts, "申请人必须在消息中心看到提交回执"
    assert "已提交" in receipts[0]["title"]
    assert "2" in receipts[0]["body"]


def test_request_notifies_platform_admin_even_with_tenant_approver(api) -> None:
    """本租户有审批人时，平台超管也必须收到待办。

    超管的 decide 不校验租户：任何一张 pending 单他都批得了，工作台的待办列表
    也一直有它。此前只在「本租户没有审批人」时才把超管加进收件人，于是内部租户
    提交申请、租户管理员收到消息，而真正在用的平台超管铃铛里一条都没有 ——
    表现为「有权限审批的人收不到提醒」。
    """
    admin = auth_headers(api)
    _tenant(api, admin, "acme-bold")
    _user(api, admin, "ta-bold", "tenant_admin", "acme-bold")
    _user(api, admin, "op-bold", "operator", "acme-bold")
    ta, op = _login(api, "ta-bold"), _login(api, "op-bold")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 1}}, "reason": "扩容"},
        headers=op,
    )
    assert created.status_code == 200, created.text

    # 租户管理员照旧收到
    tenant_hits = [
        item
        for item in api.get("/api/notifications", headers=ta).json()["items"]
        if item["kind"] == "quota_request"
    ]
    assert tenant_hits, "本租户管理员必须收到申请通知"

    # 平台超管（在 default 租户）也要收到，且只有一条（去重后不重复）
    admin_hits = [
        item
        for item in api.get("/api/notifications", headers=admin).json()["items"]
        if item["kind"] == "quota_request"
    ]
    assert admin_hits, "平台超管能批这张单，就必须收到待办提醒"
    assert len(admin_hits) == 1
    assert "op-bold" in admin_hits[0]["body"]


def test_request_falls_back_to_admin_when_tenant_has_no_approver(api) -> None:
    """租户里没有可用的审批人时，通知回落给超管 —— 与兜底审批同一口径。"""
    admin = auth_headers(api)
    _tenant(api, admin, "solo")
    _user(api, admin, "op-solo-n", "operator", "solo")
    op = _login(api, "op-solo-n")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 1}}},
        headers=op,
    )
    assert created.status_code == 200, created.text

    items = api.get("/api/notifications", headers=admin).json()["items"]
    assert [item for item in items if item["kind"] == "quota_request"]


def test_decision_emails_applicant(api, monkeypatch) -> None:
    """审批结果要发到申请人邮箱（SMTP 已配置时）。"""
    admin = auth_headers(api)
    _tenant(api, admin, "mailco")
    assert api.post(
        "/api/users",
        json={
            "username": "op-mail",
            "password": PASSWORD,
            "role": "operator",
            "tenant_id": "mailco",
            "email": "op@example.com",
        },
        headers=admin,
    ).status_code == 200
    op = _login(api, "op-mail")
    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 2, "cores": 4}}, "reason": "扩容"},
        headers=op,
    )
    assert created.status_code == 200, created.text

    sent = []

    async def fake_send(to, subject, body, **kwargs):
        sent.append({"to": to, "subject": subject, "body": body})
        return True, "ok"

    async def fake_load():
        return {
            "enabled": True,
            "host": "smtp.test",
            "port": 587,
            "tls": "none",
            "username": "",
            "password": "",
            "sender": "panel@test",
            "sender_name": "pvecenter",
            "verify_ssl": False,
            "admin_recipients": "",
        }

    monkeypatch.setattr("app.mailer.load_mail", fake_load)
    monkeypatch.setattr("app.mailer.send_mail", fake_send)

    decided = api.post(
        f"/api/quota/requests/{created.json()['id']}/decide",
        json={"approve": True, "note": "ok"},
        headers=admin,
    )
    assert decided.status_code == 200, decided.text
    assert sent, "审批通过后必须给申请人发邮件"
    assert sent[0]["to"] == "op@example.com"
    assert "已通过" in sent[0]["subject"]
    assert "4" in sent[0]["body"]


def test_admin_approval_is_marked_as_fallback_without_tenant_admin(api) -> None:
    """租户没有可用的租户管理员时，超管代批要在审计里标 fallback。"""
    admin = auth_headers(api)
    _tenant(api, admin, "solo")
    _user(api, admin, "op-solo", "operator", "solo")
    op = _login(api, "op-solo")

    created = api.post(
        "/api/quota/requests",
        json={"quota": {"vm": {"count": 1}}},
        headers=op,
    )
    req_id = created.json()["id"]
    assert api.post(
        f"/api/quota/requests/{req_id}/decide",
        json={"approve": True, "note": "租户无人审批，超管代批"},
        headers=admin,
    ).status_code == 200

    detail = _latest_decide_detail(api, admin)
    assert '"fallback": true' in detail


def test_delta_request_adds_to_current_quota(api) -> None:
    """增量申请：填「再加 2 台」，审批通过后是在当前值上叠加，不是整份替换。"""
    admin = auth_headers(api)
    _tenant(api, admin, "delta")
    _user(api, admin, "ta-d", "tenant_admin", "delta")
    _user(api, admin, "op-d", "operator", "delta")
    ta, op = _login(api, "ta-d"), _login(api, "op-d")

    base = api.put(
        "/api/users/op-d/quota",
        json={
            "quota": {
                "vm": {"count": 3, "cores": 6, "memory_mb": 8192},
                "ct": {"count": 2},
            }
        },
        headers=admin,
    )
    assert base.status_code == 200, base.text

    created = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 2, "cores": 4}}, "reason": "多建两台"},
        headers=op,
    )
    assert created.status_code == 200, created.text
    row = created.json()
    assert row["mode"] == "delta"
    assert row["delta"]["vm"]["count"] == 2
    assert row["base"]["vm"]["count"] == 3
    # 预览目标 = 提交时的生效额度 + 增量
    assert row["quota"]["vm"]["count"] == 5
    assert row["quota"]["vm"]["cores"] == 10

    # 审批人看到的是增量与差值，而不是一整份绝对值
    pending = api.get("/api/quota/requests?status=pending", headers=ta).json()["items"]
    mine = next(item for item in pending if item["id"] == row["id"])
    assert mine["mode"] == "delta"
    assert mine["delta"]["vm"]["count"] == 2

    decided = api.post(
        f"/api/quota/requests/{row['id']}/decide",
        json={"approve": True, "note": "ok"},
        headers=ta,
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["result"]["vm"]["count"] == 5

    quota = api.get("/api/users/op-d/quota", headers=admin).json()["quota"]
    assert quota["vm"]["count"] == 5
    assert quota["vm"]["cores"] == 10
    # 没申请的项保持原值，不能被增量顺手改掉
    assert quota["vm"]["memory_mb"] == 8192
    assert quota["ct"]["count"] == 2

    # 再申请一次：基准已经是 5，再加 1 台应当到 6，而不是回到 4 或停在 5
    again = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 1}}},
        headers=op,
    )
    assert again.status_code == 200, again.text
    assert api.post(
        f"/api/quota/requests/{again.json()['id']}/decide",
        json={"approve": True},
        headers=ta,
    ).status_code == 200
    quota = api.get("/api/users/op-d/quota", headers=admin).json()["quota"]
    assert quota["vm"]["count"] == 6


def test_delta_request_uses_quota_at_approval_time(api) -> None:
    """提交后管理员调过额度：审批要按最新值叠加，不能拿旧快照覆盖回去。"""
    admin = auth_headers(api)
    _tenant(api, admin, "delta2")
    _user(api, admin, "ta-d2", "tenant_admin", "delta2")
    _user(api, admin, "op-d2", "operator", "delta2")
    ta, op = _login(api, "ta-d2"), _login(api, "op-d2")

    assert api.put(
        "/api/users/op-d2/quota",
        json={"quota": {"vm": {"count": 3}}},
        headers=admin,
    ).status_code == 200

    created = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 2}}},
        headers=op,
    )
    assert created.status_code == 200, created.text
    assert created.json()["quota"]["vm"]["count"] == 5

    # 提交之后、审批之前，管理员把上限改成了 4
    assert api.put(
        "/api/users/op-d2/quota",
        json={"quota": {"vm": {"count": 4}}},
        headers=admin,
    ).status_code == 200

    decided = api.post(
        f"/api/quota/requests/{created.json()['id']}/decide",
        json={"approve": True},
        headers=ta,
    )
    assert decided.status_code == 200, decided.text
    # 4 + 2 = 6；如果是按提交时的预览（5）落库，会悄悄抹掉中间那次调整
    assert decided.json()["result"]["vm"]["count"] == 6
    assert decided.json()["base"]["vm"]["count"] == 4
    quota = api.get("/api/users/op-d2/quota", headers=admin).json()["quota"]
    assert quota["vm"]["count"] == 6


def test_delta_rejects_unlimited_or_empty_items(api) -> None:
    """已经不受限的项不能「再加」；一项都没填的申请也不该落库。"""
    admin = auth_headers(api)
    _tenant(api, admin, "delta3")
    _user(api, admin, "ta-d3", "tenant_admin", "delta3")
    _user(api, admin, "op-d3", "operator", "delta3")
    op = _login(api, "op-d3")

    # vm 台数不限、核数有限：只申请台数没有意义
    assert api.put(
        "/api/users/op-d3/quota",
        json={"quota": {"vm": {"cores": 8}}},
        headers=admin,
    ).status_code == 200

    unlimited = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 2}}},
        headers=op,
    )
    assert unlimited.status_code == 400, unlimited.text
    assert "不受限制" in unlimited.text

    mixed = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 2, "cores": 4}}},
        headers=op,
    )
    assert mixed.status_code == 400, mixed.text

    empty = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 0}}},
        headers=op,
    )
    assert empty.status_code == 400, empty.text

    # 合法的增量仍然能提交
    ok = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"cores": 4}}},
        headers=op,
    )
    assert ok.status_code == 200, ok.text


def test_delta_notifications_show_increase(api) -> None:
    """审批人通知与申请人结果都要写清「+N（当前 → 结果）」。"""
    admin = auth_headers(api)
    _tenant(api, admin, "delta4")
    _user(api, admin, "ta-d4", "tenant_admin", "delta4")
    _user(api, admin, "op-d4", "operator", "delta4")
    ta, op = _login(api, "ta-d4"), _login(api, "op-d4")

    assert api.put(
        "/api/users/op-d4/quota",
        json={"quota": {"vm": {"count": 3}}},
        headers=admin,
    ).status_code == 200
    created = api.post(
        "/api/quota/requests",
        json={"delta": {"vm": {"count": 2}}, "reason": "扩容"},
        headers=op,
    )
    assert created.status_code == 200, created.text

    inbox = api.get("/api/notifications", headers=ta).json()["items"]
    request_note = next(item for item in inbox if item["kind"] == "quota_request")
    assert "+2" in request_note["body"]
    assert "3" in request_note["body"]
    assert "5" in request_note["body"]

    assert api.post(
        f"/api/quota/requests/{created.json()['id']}/decide",
        json={"approve": True},
        headers=ta,
    ).status_code == 200

    inbox = api.get("/api/notifications", headers=op).json()["items"]
    decision = next(item for item in inbox if item["kind"] == "quota_decision")
    assert "已通过" in decision["title"]
    assert "5" in decision["body"]
