"""客户机列表的服务端筛选 / 排序 / 分页（P2-1）。

纯函数测试：不连库、不碰 PVE。接口层的兼容性由既有列表用例覆盖，这里把
「同一个搜索词两边口径一致」钉死 —— 这套规则同时服务 /api/vms 与 /api/lxc。
"""
from __future__ import annotations

from app import guestquery
from app.formatters import MAX_PAGE_SIZE, paginate_rows


def _row(**kwargs):
    row = {
        "connection_id": "pve-a",
        "connection_name": "A",
        "node": "pve1",
        "vmid": 100,
        "name": "web-01",
        "status": "running",
        "template": False,
        "cpu": 0.1,
        "mem": 1024,
        "uptime": 100,
        "tags": "prod,web",
        "owner": "alice",
        "ip": "10.0.0.5",
        "created": 1000,
    }
    row.update(kwargs)
    return row


class _Resp:
    def __init__(self):
        self.headers = {}


def test_status_stopped_includes_unknown() -> None:
    rows = [
        _row(vmid=1, status="stopped"),
        _row(vmid=2, status="unknown"),
        _row(vmid=3, status="running"),
    ]
    out = guestquery.filter_rows(rows, status="stopped")
    assert [row["vmid"] for row in out] == [1, 2]


def test_status_template_and_include_templates() -> None:
    rows = [
        _row(vmid=1, template=True, status="stopped"),
        _row(vmid=2, template=False, status="stopped"),
    ]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, status="template")] == [1]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, include_templates=False)] == [2]


def test_tag_requires_all_and_ignores_case() -> None:
    rows = [
        _row(vmid=1, tags="Prod,Web"),
        _row(vmid=2, tags="prod"),
        _row(vmid=3, tags=""),
    ]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, tag="prod,web")] == [1]


def test_q_matches_ip_source_and_owner() -> None:
    rows = [
        _row(vmid=1, ip="10.0.0.5"),
        _row(
            vmid=2,
            ip="10.0.0.6",
            source_template={"node": "pve1", "vmid": 900, "name": "ubuntu-base"},
        ),
    ]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, q="10.0.0.5")] == [1]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, q="ubuntu")] == [2]
    # 多词按「与」：只命中一个词的机器不返回
    assert guestquery.filter_rows(rows, q="ubuntu 10.0.0.5") == []


def test_owner_unowned_and_refs() -> None:
    rows = [_row(vmid=1, owner="alice"), _row(vmid=2, owner=None)]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, owner="unowned")] == [2]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, owner="ALICE")] == [1]
    refs = ["pve-a:pve1/2"]
    assert [r["vmid"] for r in guestquery.filter_rows(rows, refs=refs)] == [2]


def test_sort_is_stable_with_tiebreak() -> None:
    rows = [
        _row(vmid=3, name="b", cpu=0.2),
        _row(vmid=2, name="a", cpu=0.2),
        _row(vmid=1, name="a", cpu=0.9),
    ]
    asc = guestquery.sort_rows(rows, sort="name")
    assert [(r["name"], r["vmid"]) for r in asc] == [("a", 1), ("a", 2), ("b", 3)]
    desc = guestquery.sort_rows(rows, sort="cpu", order="desc")
    assert [r["vmid"] for r in desc] == [1, 2, 3]
    default = guestquery.sort_rows(rows)
    assert [r["vmid"] for r in default] == [1, 2, 3]


def test_pins_keep_user_order_before_sort() -> None:
    rows = [_row(vmid=1), _row(vmid=2), _row(vmid=3)]
    out = guestquery.sort_rows(
        rows,
        sort="vmid",
        pins=["pve-a:pve1/3", "pve-a:pve1/1"],
    )
    assert [r["vmid"] for r in out] == [3, 1, 2]


def test_paginate_rows_modes_and_headers() -> None:
    rows = [{"vmid": i} for i in range(1, 601)]
    resp = _Resp()

    full = paginate_rows(rows, resp)
    assert len(full) == 600 and resp.headers["X-Total-Count"] == "600"
    assert "X-Page" not in resp.headers

    limited = paginate_rows(rows, resp, limit=5)
    assert [r["vmid"] for r in limited] == [1, 2, 3, 4, 5]

    page = paginate_rows(rows, resp, page=2, page_size=10)
    assert [r["vmid"] for r in page] == list(range(11, 21))
    assert resp.headers["X-Page"] == "2"
    assert resp.headers["X-Page-Size"] == "10"

    # 页码越界返回空，而不是回到第一页 —— 否则前端会误以为「还有数据」
    assert paginate_rows(rows, resp, page=99, page_size=10) == []
    # 单页上限夹住，防止一次响应重新变成 MB 级
    capped = paginate_rows(rows, resp, page=1, page_size=9999)
    assert len(capped) == MAX_PAGE_SIZE
    assert resp.headers["X-Page-Size"] == str(MAX_PAGE_SIZE)

