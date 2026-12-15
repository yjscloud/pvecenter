"""告警通知模板：按用户存储、变量替换、邮件与飞书两条通道的接入。

模板是**给人写文案**用的，所以用例盯两件事：
* 写进去、读出来不变形（含只改一部分时其余字段保持内置）；
* 渲染后的内容确实替换掉了内置文案 —— 否则用户改了模板却什么都没变，
  这种「静默不生效」比报错更难查。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, List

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
    """只建表、不启动 app（模板存在通用 settings 表里，告警历史表顺带建好）。"""
    _run(store.init_db())
    _run(alerting.init_table())
    _run(notifications.init_table())
    yield


def test_template_is_stored_per_user(db) -> None:
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "主题",
                "body": {"mem": "内存正文", "cpu": "CPU正文"},
                "feishu": {"mem": "内存卡片", "cpu": "CPU卡片"},
            },
            "alice",
        )
    )
    loaded = _run(alerting.load_alert_template("alice"))
    assert loaded["enabled"] is True
    assert loaded["subject"] == "主题"
    # 按指标分页签存储；没写的页签是空串（回落内置文案），"*" 兜底页签保留
    assert loaded["body"]["mem"] == "内存正文"
    assert loaded["body"]["cpu"] == "CPU正文"
    assert loaded["body"]["disk"] == ""
    assert loaded["body"]["*"] == ""
    assert loaded["feishu"]["mem"] == "内存卡片"
    # 别人的模板不受影响：文案是个人偏好，不是面板级配置
    assert _run(alerting.load_alert_template("bob"))["enabled"] is False


def test_legacy_string_body_spreads_to_all_metric_tabs(db) -> None:
    """旧格式（整段字符串）读取时平铺到每个页签，再按指标分别改写。"""
    _run(
        alerting.save_alert_template(
            {"enabled": True, "subject": "", "body": "旧正文", "feishu": "旧卡片"},
            "carol",
        )
    )
    loaded = _run(alerting.load_alert_template("carol"))
    assert loaded["body"]["mem"] == "旧正文"
    assert loaded["body"]["cpu"] == "旧正文"
    assert loaded["body"]["disk"] == "旧正文"
    assert loaded["body"]["*"] == "旧正文"


def test_saving_metric_tabs_keeps_fallback_section(db) -> None:
    """前端只传五个指标页签时，"*" 兜底页签沿用库里现值，不被静默清空。"""
    _run(
        alerting.save_alert_template(
            {"enabled": True, "subject": "", "body": "旧正文", "feishu": ""},
            "dave",
        )
    )
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "",
                "body": {"mem": "新内存正文", "cpu": "", "disk": "", "offline": "", "backup": ""},
                "feishu": {},
            },
            "dave",
        )
    )
    loaded = _run(alerting.load_alert_template("dave"))
    assert loaded["body"]["mem"] == "新内存正文"
    # "*" 沿用旧值：端口 / SSH 等来源继续用它
    assert loaded["body"]["*"] == "旧正文"
    assert loaded["body"]["cpu"] == ""


def test_dispatch_picks_template_section_by_metric(db, monkeypatch) -> None:
    """CPU 告警用 CPU 页签的模板渲染，内存告警用内存页签的，互不串台。"""
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "",
                "body": {"cpu": "这是CPU模板 {value}", "mem": "这是内存模板 {value}"},
                "feishu": {"cpu": "CPU卡片 {value}", "mem": "内存卡片 {value}"},
            },
            "admin",
        )
    )
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        # 页签留空回落内置卡片时，首元素是字段 div（没有 text.content）
        sent.append(
            ("feishu", card["elements"][0].get("text", {}).get("content"))
        )
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)
    card = alerting.build_card("warning", "t", "r", [], "note")

    def run_once(metric_key):
        sent.clear()
        _run(
            alerting.dispatch(
                "admin",
                {"enabled": True},
                {"enabled": True},
                "t",
                "内置正文",
                card,
                context={
                    "metric_key": metric_key,
                    "metric": "x",
                    "value": "50.0",
                },
            )
        )

    # dispatch 先发飞书再发邮件，顺序按实现来
    run_once("cpu")
    assert sent == [("feishu", "CPU卡片 50.0"), ("mail", "这是CPU模板 50.0")]
    run_once("mem")
    assert sent == [("feishu", "内存卡片 50.0"), ("mail", "这是内存模板 50.0")]
    # 没写对应页签 → 该指标没有内置文案时回落 "*"；"*" 也空 → 内置卡片
    run_once("disk")
    assert sent == [("feishu", None), ("mail", "内置正文")]


def test_render_keeps_unknown_placeholders() -> None:
    """拼错的变量原样留着，好让人一眼看出问题。"""
    text = "{kind}：{target}，内存 {used}/{total}（{value}%），{typo}"
    out = alerting.render_alert_template(
        text,
        {
            "kind": "虚拟机",
            "target": "web-1",
            "used": "12.3 GB",
            "total": "16.0 GB",
            "value": "88.0",
        },
    )
    assert out == "虚拟机：web-1，内存 12.3 GB/16.0 GB（88.0%），{typo}"


def test_render_blank_for_empty_value() -> None:
    """变量为 None 时整行省略，而不是留下「节点=」这种空心行。"""
    assert alerting.render_alert_template("节点={node}", {"node": None}) == ""


def test_render_drops_lines_whose_variables_are_all_empty() -> None:
    """CPU 告警里照抄内存告警的模板：内存 / 磁盘行整行省略，其余照常渲染。

    这对应自定义模板最常见的翻车现场 —— 通知里出现「内存： /」
    「内存使用率： %（阈值 70.0%）」「状态：」一排空心字段。
    """
    text = (
        "{kind}：{target}（VMID {vmid}）\n"
        "节点：{node}\n"
        "内存：{used} / {total}\n"
        "{metric}：{value}%（阈值 {threshold}%）\n"
        "状态：{status}　IP：{ip}\n"
        "规则：{rule}\n"
        "时间：{time}"
    )
    out = alerting.render_alert_template(
        text,
        {
            "kind": "虚拟机",
            "target": "test",
            "vmid": "121",
            "node": "pve",
            "metric": "CPU 使用率",
            "value": "92.3",
            "threshold": "70",
            "used": "",
            "total": "",
            "status": "",
            "ip": "172.16.149.44",
            "rule": "虚拟机CPU告警",
            "time": "2026-10-25 21:26:53",
        },
    )
    assert out == (
        "虚拟机：test（VMID 121）\n"
        "节点：pve\n"
        "CPU 使用率：92.3%（阈值 70%）\n"
        "状态：　IP：172.16.149.44\n"
        "规则：虚拟机CPU告警\n"
        "时间：2026-10-25 21:26:53"
    )


def test_render_keeps_line_when_only_some_variables_are_empty() -> None:
    """「状态：{status}　IP：{ip}」里 status 空但 ip 有值：行保留，不误伤。"""
    out = alerting.render_alert_template(
        "状态：{status}　IP：{ip}", {"status": "", "ip": "10.0.0.5"}
    )
    assert out == "状态：　IP：10.0.0.5"


def test_metric_capacity_only_for_memory_and_disk() -> None:
    res = {"mem": 12 * 1024 ** 3, "maxmem": 16 * 1024 ** 3}
    assert alerting._metric_capacity(res, "mem") == ("12.0 GB", "16.0 GB")
    # CPU 的「已用」是占比，换算成 GB 只会误导
    assert alerting._metric_capacity({"cpu": 0.8}, "cpu") == ("", "")


def test_dispatch_uses_template_for_mail_and_feishu(db, monkeypatch) -> None:
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "【{kind}】{target} {metric} {value}%",
                "body": "虚拟机：{target}\n内存：{used} / {total}\n使用率：{value}%",
                "feishu": "**{target}** {metric} {value}%（{used}/{total}）",
            },
            "admin",
        )
    )

    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", owner, title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", owner, card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    card = alerting.build_card("warning", "内置标题", "规则", [("a", "b")], "12:00 触发")
    ok, _ = _run(
        alerting.dispatch(
            "admin",
            {"enabled": True},
            {"enabled": True},
            "内置标题",
            "内置正文",
            card,
            context={
                "level": "alarm",
                "kind": "虚拟机",
                "target": "web-1",
                "target_type": "vm",
                "metric": "内存",
                "value": "88.0",
                "threshold": "85",
                "used": "12.3 GB",
                "total": "16.0 GB",
            },
        )
    )
    assert ok

    channel, owner, title, text = next(item for item in sent if item[0] == "mail")
    assert (channel, owner) == ("mail", "admin")
    assert title == "【虚拟机】web-1 内存 88.0%"
    assert "内存：12.3 GB / 16.0 GB" in text
    assert "内置正文" not in text

    out_card = next(item for item in sent if item[0] == "feishu")[2]
    assert out_card["header"] == card["header"], "标题与配色保留内置的"
    assert out_card["elements"][0]["text"]["content"] == "**web-1** 内存 88.0%（12.3 GB/16.0 GB）"
    assert out_card["elements"][-1]["tag"] == "note", "页脚的触发时间不该被模板吃掉"


def test_card_body_divider_splits_elements() -> None:
    """模板里独占一行的 --- 切成卡片分隔线，正文不再糊成一整块。

    只替换正文时整段是一个 div：主数字、事实、建议挤在一起，卡片看着像
    没排版的文字。分段标记让用户能把「结论 / 事实 / 建议」拉开，而且不需要
    懂卡片 JSON。
    """
    card = {"header": {"title": "t"}, "elements": [{"tag": "note", "elements": []}]}
    out = alerting._apply_card_body(
        card,
        "**17.4 MB/s 下行**　代理流量突增\n---\n代理 pve3_http_nas 的流量达到 17.4 MB/s。\n---\n**建议**　确认是预期业务。",
    )
    tags = [item["tag"] for item in out["elements"]]
    assert tags == ["div", "hr", "div", "hr", "div", "note"]
    assert out["elements"][2]["text"]["content"].startswith("代理 pve3_http_nas")
    assert out["elements"][-1]["tag"] == "note", "页脚的触发时间不能被分隔线逻辑吃掉"


def test_card_body_field_lines_become_two_columns() -> None:
    """连续几行「键 :: 值」合并成一块两列 fields，标签灰、值加粗。

    竖排的「服务端：xxx」标签长短不一、冒号对不齐，手机上还要多滑两屏。
    fields 是飞书原生两列布局：宽屏并排、窄屏堆叠，正好覆盖「不同终端都要
    好读」，而且是卡片 1.0 就有的结构，不会像 column_set 那样老客户端整块不渲染。
    """
    card = {"header": {"title": "t"}, "elements": [{"tag": "note", "elements": []}]}
    out = alerting._apply_card_body(
        card,
        "事实一行\n---\n服务端 :: 腾讯云 frps 节点\n告警规则 :: frps 网关与运行状态",
    )
    tags = [item["tag"] for item in out["elements"]]
    assert tags == ["div", "hr", "div", "note"]

    block = out["elements"][2]
    assert len(block["fields"]) == 2
    name_cell = block["fields"][0]["text"]["content"]
    assert "<font color='grey'>服务端</font>" in name_cell
    assert "**腾讯云 frps 节点**" in name_cell
    assert block["fields"][0]["is_short"] is True


def test_card_body_single_colon_is_not_a_field() -> None:
    """只有一个冒号的是普通句子：「服务端：xxx」不能被拆成两列字段块。"""
    card = {"header": {"title": "t"}, "elements": [{"tag": "note", "elements": []}]}
    out = alerting._apply_card_body(card, "服务端：腾讯云 frps 节点")
    assert [item["tag"] for item in out["elements"]] == ["div", "note"]
    assert "fields" not in out["elements"][0]
    assert out["elements"][0]["text"]["content"] == "服务端：腾讯云 frps 节点"


def test_frp_card_header_shows_severity_text() -> None:
    """严重级别要同时给颜色和文字：红 / 橙在截图转灰、色弱场景下分不出来。"""
    from app import frpalerts

    critical = frpalerts.build_frp_card(
        severity="critical", title="t", subtitle="网关离线",
        advice="", now=0, note_hint="h",
    )
    assert critical["header"]["template"] == "red"
    assert "网关离线" in critical["header"]["subtitle"]["content"]

    major = frpalerts.build_frp_card(
        severity="major", title="t", subtitle="代理流量突增",
        advice="", now=0, note_hint="h",
    )
    assert major["header"]["template"] == "orange"
    assert major["header"]["subtitle"]["content"] != critical["header"]["subtitle"]["content"]


def test_card_body_without_divider_stays_one_block() -> None:
    """没写 --- 时行为与升级前一致：仍然是单独一块 div。"""
    card = {"header": {"title": "t"}, "elements": [{"tag": "note", "elements": []}]}
    out = alerting._apply_card_body(card, "第一行\n第二行")
    assert [item["tag"] for item in out["elements"]] == ["div", "note"]
    assert out["elements"][0]["text"]["content"] == "第一行\n第二行"


def test_frp_headline_is_readable_standalone() -> None:
    """frp 首行的主数字要能独立成句，不能只是「3 次」这种离开表格读不懂的值。"""
    from app import frpalerts

    assert frpalerts.headline_for(frpalerts.METRIC_CERT, 9) == "证书还剩 9 天"
    assert frpalerts.headline_for(frpalerts.METRIC_OFFLINE, 3) == "连续 3 次探测失败"
    spike = frpalerts.headline_for(frpalerts.METRIC_SPIKE, 18_200_000, extra="下行")
    assert spike == "17.4 MB/s 下行"


def test_preview_uses_editing_config(db, monkeypatch) -> None:
    """「发送测试」用**编辑中**（还没保存）的模板，变量要换样例值。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    ok, _ = _run(
        alerting.test_template(
            {
                "enabled": True,
                "subject": "【{kind}】{target}",
                "body": "虚拟机：{target}\n内存：{used} / {total}",
                "feishu": "",
            },
            "admin",
        )
    )
    assert ok
    _, title, text = next(item for item in sent if item[0] == "mail")
    assert "web-1" in title and "{target}" not in title
    assert "12.3 GB / 16.0 GB" in text
    # 飞书那格留空 → 卡片保持内置字段样式（只换正文，不动结构）
    card = next(item for item in sent if item[0] == "feishu")[1]
    assert card["elements"][0]["tag"] == "div"


def test_preview_ignores_channel_switches(db, monkeypatch) -> None:
    """通道开关关着也要发：点「测试」就是想看效果，被开关拦下会被当成模板没生效。"""
    calls: List[str] = []

    async def fake_mail(owner, title, text):
        calls.append("mail")
        return True, "已发送"

    async def fake_feishu(card, owner):
        calls.append("feishu")
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    ok, _ = _run(
        alerting.test_template(
            {"enabled": False, "subject": "", "body": "", "feishu": ""}, "admin"
        )
    )
    assert ok
    assert calls == ["feishu", "mail"]


def test_preview_reports_missing_channels(db, monkeypatch) -> None:
    """一个通道都没配时如实报错，而不是假装成功。"""
    ok, detail = _run(
        alerting.test_template(
            {"enabled": True, "subject": "s", "body": "b", "feishu": "f"}, "admin"
        )
    )
    assert ok is False
    assert detail.strip(), "失败必须带原因，否则用户无从下手"


def test_dispatch_without_template_keeps_builtin(db, monkeypatch) -> None:
    """没启用模板时逐字用调用方渲染好的文案，升级后行为不变。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append((title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    _run(
        alerting.dispatch(
            "admin",
            {"enabled": False},
            {"enabled": True},
            "内置标题",
            "内置正文",
            alerting.build_card("warning", "内置标题", "规则", [], "note"),
        )
    )
    assert sent == [("内置标题", "内置正文")]


def test_overview_exposes_builtin_copy(api) -> None:
    """模板页从概览接口拿内置文案：与真实投递同一份，切语言不必重拉。"""
    body = api.get("/api/alerts", headers=auth_headers(api)).json()
    builtin = body["template_builtin"]
    assert set(builtin) == {"zh", "en"}
    assert builtin["zh"]["mem"]["subject"].startswith("【")
    assert "建议" in builtin["zh"]["mem"]["body"]
    assert "has been above its memory threshold" in builtin["en"]["mem"]["body"]
    assert "source_security" in builtin["zh"]


def test_builtin_copy_covers_every_template_section() -> None:
    """每个分类都有内置文案：邮件正文与飞书正文都要能直接用。

    ``source_frp`` 过去飞书留空（靠 ``build_frp_card`` 的结构），现在两栏都有
    内置模板，模板页可以就地改。
    """
    catalog = alerting.builtin_catalog()
    assert set(catalog) == {"zh", "en"}
    expected = {
        *alerting.TEMPLATE_METRICS,
        *alerting.TEMPLATE_DOMAINS,
        *alerting.TEMPLATE_SOURCE_FAMILIES,
        "recovery",
    }
    for lang, sections in catalog.items():
        assert set(sections) == expected, lang
        for name, entry in sections.items():
            assert entry["subject"].strip(), (lang, name)
            assert entry["body"].strip(), (lang, name)
            assert entry["feishu"].strip(), (lang, name)


def test_builtin_copy_does_not_break_on_missing_values() -> None:
    """状态类告警没有百分比：恢复文案里的「当前值」整行省略，不留空心行。"""
    text = alerting.render_alert_template(
        alerting.alertcopy.section_copy("recovery")["body"],
        {
            "kind": "虚拟机",
            "target": "web-1",
            "metric": "离线",
            "value": "",
            "threshold": "",
            "unit": "",
            "node": "pve-1",
            "status": "运行中",
            "rule": "虚拟机离线",
            "time": "2026-06-18 10:24:31",
        },
    )
    assert "当前值" not in text
    assert "恢复指标：离线" in text


def test_dispatch_falls_back_to_builtin_copy_for_resource(db, monkeypatch) -> None:
    """资源告警没写模板时用分类内置文案：主题带级别，正文含建议。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)
    card = alerting.build_card("warning", "内置标题", "规则", [("a", "b")], "note")
    _run(
        alerting.dispatch(
            "admin",
            {"enabled": True},
            {"enabled": True},
            "虚拟机：web-1",
            "调用方正文",
            card,
            source=alerting.SOURCE_RESOURCE_PERFORMANCE,
            context={
                "level": "alarm",
                "kind": "虚拟机",
                "target": "web-1",
                "target_type": "vm",
                "metric": "内存使用率",
                "metric_key": "mem",
                "value": "88.0",
                "threshold": "85",
                "unit": "%",
                "used": "12.3 GB",
                "total": "16.0 GB",
                "node": "pve-1",
                "status": "运行中",
                "ip": "10.0.0.50",
                "severity": "严重",
                "rule": "内存使用率过高",
                "time": "2026-06-18 10:24:31",
            },
        )
    )
    _, title, text = next(item for item in sent if item[0] == "mail")
    assert title.startswith("【严重】") and "内存使用率 88.0%" in title
    assert "建议" in text and "调用方正文" not in text
    assert "12.3 GB / 16.0 GB" in text
    out_card = next(item for item in sent if item[0] == "feishu")[1]
    assert out_card["elements"][0]["text"]["content"].startswith("**当前使用率**")
    assert out_card["elements"][-1]["tag"] == "note", "页脚的触发时间不能被内置文案吃掉"


def test_dispatch_frames_source_family_copy(db, monkeypatch) -> None:
    """来源族只补「标题 + 细节 + 时间」，不重写各模块自己的处置建议。"""
    sent: List[str] = []

    async def fake_mail(owner, title, text):
        sent.append(text)
        return True, "已发送"

    async def fake_feishu(card, owner):
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)
    _run(
        alerting.dispatch(
            "admin",
            {"enabled": False},
            {"enabled": True},
            "端口/进程异常：pve-1（对外开放端口）",
            "pve-1 上有 1 个非预期对外开放端口，建议关闭对应服务。",
            alerting.build_card("warning", "内置标题", "规则", [], "note"),
            source=alerting.SOURCE_PORTGUARD,
        )
    )
    body = sent[0]
    blocks = body.split("\n\n")
    assert blocks[0] == "端口/进程异常：pve-1（对外开放端口）"
    assert "非预期对外开放端口" in blocks[1]
    assert blocks[-1].startswith("触发时间：")


def test_builtin_copy_wins_over_wildcard_section(db, monkeypatch) -> None:
    """用户只写了 "*" 兜底时，配额这类有内置文案的分类仍用内置文案。

    "*" 是所有指标共用的一段话（老模板里常写着「内存使用率」），拿它发配额
    告警会答非所问；页面上标着「内置文案」、预览也是内置文案，发出去就该一致。
    """
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)
    _run(
        alerting.dispatch(
            "admin",
            {"enabled": True},
            {"enabled": True},
            "额度即将用尽：alice",
            "用户 alice 的存储额度已用 92%。",
            alerting.build_card("warning", "内置标题", "规则", [("对象", "alice")], "note"),
            source=alerting.SOURCE_QUOTA,
            template={
                "enabled": True,
                "subject": "",
                "body": {"*": "兜底正文"},
                "feishu": {"*": "**兜底卡片**"},
                "recovery_subject": "",
                "recovery_body": "",
                "recovery_feishu": "",
            },
        )
    )
    _, title, text = next(item for item in sent if item[0] == "mail")
    assert title == "额度即将用尽：alice"
    assert "兜底正文" not in text
    assert "用户 alice 的存储额度已用 92%" in text
    # 来源族也有内置飞书正文：用细节 + 时间，不拿 "*" 卡片改写
    card = next(item for item in sent if item[0] == "feishu")[1]
    content = card["elements"][0]["text"]["content"]
    assert "用户 alice 的存储额度已用 92%" in content
    assert "**时间**" in content
    assert "兜底卡片" not in content
    assert card["elements"][-1]["tag"] == "note"


def test_wildcard_section_still_covers_metrics_without_builtin(
    db, monkeypatch
) -> None:
    """没有内置文案的指标（插件自造等）继续用 "*" 兜底。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(text)
        return True, "已发送"

    async def fake_feishu(card, owner):
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)
    _run(
        alerting.dispatch(
            "admin",
            {"enabled": False},
            {"enabled": True},
            "t",
            "调用方正文",
            alerting.build_card("warning", "内置标题", "规则", [], "note"),
            source=alerting.SOURCE_RESOURCE_PERFORMANCE,
            context={"metric_key": "iops_custom", "metric": "IOPS"},
            template={
                "enabled": True,
                "subject": "",
                "body": {"*": "兜底正文"},
                "feishu": {"*": "**兜底卡片**"},
                "recovery_subject": "",
                "recovery_body": "",
                "recovery_feishu": "",
            },
        )
    )
    assert sent[0] == "兜底正文"


def test_preview_rule_template_uses_builtin_copy(db) -> None:
    """规则页预览在没有自定义模板时也展示内置文案，而不是一句话摘要。"""
    rule = {
        "name": "内存规则",
        "metric": "mem",
        "target_type": "vm",
        "threshold": 80,
        "enabled": True,
    }
    out = _run(alerting.preview_rule_template(rule, "admin"))
    assert "内存使用率" in out["subject"]
    assert "建议" in out["text"]
    assert out["feishu"].startswith("**当前使用率**")


def test_template_section_resolution_order() -> None:
    """指标例外 → 资源域 → 来源族 → ``*``；空页签继续往下一层找。"""
    sections = {
        "cpu": "CPU 例外",
        "domain_performance": "性能域",
        "source_security": "安全族",
        "*": "兜底",
    }
    # 具体指标优先于所属域
    assert alerting._template_section(sections, "cpu") == "CPU 例外"
    # 没有指标例外时用域（swap 属于性能域）
    assert alerting._template_section(sections, "swap") == "性能域"
    # 没有指标上下文时按来源族（端口 / SSH）
    assert alerting._template_section(sections, "", "sshguard") == "安全族"
    # 全都没写才落到 "*" —— 仅对资源告警成立
    assert (
        alerting._template_section({"*": "兜底"}, "unknown", alerting.SOURCE_RESOURCE)
        == "兜底"
    )
    # 非资源来源不再落 "*"：库里的 "*" 往往写死了「内存 / 磁盘」措辞，
    # 套到 frps / 端口告警上就是「内存 18125559%」那种错行。
    assert alerting._template_section({"*": "兜底"}, "unknown", alerting.SOURCE_FRP) == ""
    assert alerting._template_section({"*": "兜底"}, "unknown", "nope") == ""
    # 域页签留空时继续往下，而不是把空串当成命中
    assert (
        alerting._template_section(
            {"domain_performance": "", "source_security": "安全族", "*": "兜底"},
            "swap",
            "sshguard",
        )
        == "安全族"
    )
    # 资源来源仍保留兜底：域写空了要能落到 "*"
    assert (
        alerting._template_section(
            {"domain_performance": "", "*": "兜底"}, "swap", alerting.SOURCE_RESOURCE
        )
        == "兜底"
    )


def test_dispatch_recovery_template_prefers_recovery_fields(db, monkeypatch) -> None:
    """恢复通知优先用 recovery_*；留空才回落告警页签。"""
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "告警主题",
                "body": {"cpu": "告警正文 {value}"},
                "feishu": {"cpu": "告警卡片 {value}"},
                "recovery_subject": "恢复主题",
                "recovery_body": "恢复正文 {value}",
                "recovery_feishu": "恢复卡片 {value}",
            },
            "admin",
        )
    )
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    def run_once(level: str) -> None:
        sent.clear()
        _run(
            alerting.dispatch(
                "admin",
                {"enabled": True},
                {"enabled": True},
                "内置标题",
                "内置正文",
                alerting.build_card("success", "内置标题", "规则", [], "note"),
                context={"level": level, "metric_key": "cpu", "value": "50.0"},
            )
        )

    run_once("recovery")
    _, title, text = next(item for item in sent if item[0] == "mail")
    assert title == "恢复主题"
    assert text == "恢复正文 50.0"
    card = next(item for item in sent if item[0] == "feishu")[1]
    assert card["elements"][0]["text"]["content"] == "恢复卡片 50.0"

    # 清空恢复字段 → 回落告警页签，而不是变成内置文案
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "告警主题",
                "body": {"cpu": "告警正文 {value}"},
                "feishu": {"cpu": "告警卡片 {value}"},
                "recovery_subject": "",
                "recovery_body": "",
                "recovery_feishu": "",
            },
            "admin",
        )
    )
    run_once("recovery")
    _, title, text = next(item for item in sent if item[0] == "mail")
    assert title == "告警主题"
    assert text == "告警正文 50.0"


def test_preview_rule_template_recovery_level(db) -> None:
    """预览传 level=recovery 时用恢复措辞，与真实投递同一套判断。"""
    _run(
        alerting.save_alert_template(
            {
                "enabled": True,
                "subject": "告警：{target}",
                "body": {"cpu": "告警正文"},
                "feishu": {"cpu": "告警卡片"},
                "recovery_subject": "恢复：{target}",
                "recovery_body": "已恢复：{target}",
                "recovery_feishu": "恢复卡片：{target}",
            },
            "admin",
        )
    )
    rule = {
        "name": "CPU 规则",
        "metric": "cpu",
        "target_type": "vm",
        "threshold": 80,
        "enabled": True,
    }
    recovery = _run(
        alerting.preview_rule_template(rule, "admin", level="recovery")
    )
    assert recovery["subject"] == "恢复：web-1"
    assert recovery["text"] == "已恢复：web-1"
    assert recovery["feishu"] == "恢复卡片：web-1"

    alarm = _run(alerting.preview_rule_template(rule, "admin"))
    assert alarm["subject"] == "告警：web-1"
    assert alarm["text"] == "告警正文"


def test_preview_domain_section_hits_domain_tab(db, monkeypatch) -> None:
    """「发送测试」停在域页签时，用该域的内容渲染，不会误命中指标例外。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    ok, _ = _run(
        alerting.test_template(
            {
                "enabled": True,
                "subject": "",
                "body": {
                    "cpu": "CPU 例外正文",
                    "domain_capacity": "容量域正文 {value}",
                    "*": "兜底正文",
                },
                "feishu": {},
                "section": "domain_capacity",
            },
            "admin",
            dry_run=False,
        )
    )
    assert ok
    _, _, text = next(item for item in sent if item[0] == "mail")
    assert text == "容量域正文 45.0"
    assert "CPU 例外正文" not in text


def test_preview_source_section_uses_source_sample(db, monkeypatch) -> None:
    """来源族页签的测试消息要用该族的样例，且不塞指标百分比。"""
    sent: List[Any] = []

    async def fake_mail(owner, title, text):
        sent.append(("mail", title, text))
        return True, "已发送"

    async def fake_feishu(card, owner):
        sent.append(("feishu", card))
        return True, "已发送"

    monkeypatch.setattr(alerting, "send_alert_email", fake_mail)
    monkeypatch.setattr(alerting, "send_feishu", fake_feishu)

    ok, _ = _run(
        alerting.test_template(
            {
                "enabled": True,
                "subject": "",
                "body": {"source_security": "{title}|{text}|{metric}"},
                "feishu": "",
                "section": "source_security",
            },
            "admin",
            dry_run=False,
        )
    )
    assert ok
    _, _, text = next(item for item in sent if item[0] == "mail")
    assert "端口 22" in text
    assert "离线" not in text
    # 来源族没有指标上下文：{metric} 为空，行里其它变量有值不会把整行丢掉
    assert text.endswith("|")
    card = next(item for item in sent if item[0] == "feishu")[1]
    assert card["header"]["template"] == "orange", "安全告警仍是 warning 配色"


def test_library_scopes_are_normalised(db) -> None:
    """适用域只接受注册表里的 id；未知值丢弃、重复值去重。"""
    entry = alerting._normalise_library_entry(
        {
            "id": "tpl-1",
            "name": "容量模板",
            "variants": {"zh-CN": {"body": {"domain_capacity": "容量正文"}}},
            "scopes": [
                "domain_capacity",
                "domain_capacity",
                "not-a-domain",
                "recovery",
            ],
        }
    )
    assert entry is not None
    assert entry["scopes"] == ["domain_capacity", "recovery"]
    # 注册表覆盖所有页签（域 + 来源族 + 恢复 + 通用）
    assert set(alerting.TEMPLATE_LIBRARY_SCOPES) == {
        "all",
        *alerting.TEMPLATE_DOMAINS,
        *alerting.TEMPLATE_SOURCE_FAMILIES,
        "recovery",
    }


def test_library_enabled_flag_keeps_disabled_references_working(db) -> None:
    """旧条目默认启用；显式停用只影响可选清单，已引用的模板照常渲染。"""
    legacy = alerting._normalise_library_entry(
        {
            "id": "tpl-legacy",
            "name": "旧模板",
            "variants": {"zh-CN": {"body": {"cpu": "旧正文"}}},
        }
    )
    assert legacy is not None
    assert legacy["enabled"] is True
    disabled = alerting._normalise_library_entry(
        {
            "id": "tpl-off",
            "name": "停用模板",
            "enabled": False,
            "variants": {"zh-CN": {"body": {"cpu": "停用正文"}}},
        }
    )
    assert disabled is not None
    assert disabled["enabled"] is False
    variant = alerting.library_variant(disabled, "zh-CN")
    assert variant is not None
    assert variant["body"]["cpu"] == "停用正文"


def test_library_keeps_recovery_only_variant(db) -> None:
    """只写了恢复措辞的库模板也是有效模板，不能因为告警正文为空被丢掉。"""
    saved = _run(
        alerting.save_template_library(
            [
                {
                    "id": "tpl-recovery",
                    "name": "恢复专用",
                    "variants": {
                        "zh-CN": {
                            "recovery_subject": "恢复了",
                            "recovery_body": "已恢复：{target}",
                        }
                    },
                }
            ],
            "admin",
        )
    )
    assert len(saved) == 1
    assert saved[0]["variants"]["zh-CN"]["recovery_body"] == "已恢复：{target}"
    loaded = _run(alerting.load_template_library("admin"))
    assert loaded[0]["id"] == "tpl-recovery"

