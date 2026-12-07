"""快速部署默认镜像配置的回归。

这份配置决定「快速部署首屏显示哪些镜像」，但它只存在面板 settings KV 里，
不碰 PVE。测试重点不是 PVE 交互，而是三件容易做坏的事：

* 坏配置 / 坏条目不能把整个接口带崩；
* 同一份副本（连接 + 节点 + VMID）不能重复保存；
* 同名但 VMID 不同的模板必须是两个独立默认镜像（旧配置读取时迁移身份键）；
* 模板暂时不可用时不能把所有条目丢掉 —— 那会让管理员一次保存就清空推荐。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import quick_templates, store  # noqa: E402
from app.schemas import FeaturedTemplateIn  # noqa: E402


def _fake_store(monkeypatch):
    state = {}

    async def get_setting(key, default=None):
        return state.get(key, default)

    async def set_setting(key, value):
        state[key] = value

    monkeypatch.setattr(store, "get_setting", get_setting)
    monkeypatch.setattr(store, "set_setting", set_setting)
    return state


def _entry(**overrides):
    item = {
        "connection_id": "conn-1",
        "node": "pve1",
        "vmid": 9000,
        "name": "ubuntu-24.04",
        "rootfs_gb": 8,
        "key": "ubuntu|ubuntu-24.04",
    }
    item.update(overrides)
    return item


class TestRead:
    def test_unconfigured_returns_empty(self, monkeypatch) -> None:
        _fake_store(monkeypatch)
        assert asyncio.run(quick_templates.get_featured()) == []

    def test_broken_json_is_ignored(self, monkeypatch) -> None:
        state = _fake_store(monkeypatch)
        state[quick_templates.QUICK_TEMPLATES_KEY] = "{not-json"
        assert asyncio.run(quick_templates.get_featured()) == []

    def test_accepts_legacy_bare_list(self, monkeypatch) -> None:
        state = _fake_store(monkeypatch)
        state[quick_templates.QUICK_TEMPLATES_KEY] = json.dumps([_entry()])
        saved = asyncio.run(quick_templates.get_featured())
        assert [item["vmid"] for item in saved] == [9000]

    def test_accepts_wrapped_shape(self, monkeypatch) -> None:
        state = _fake_store(monkeypatch)
        state[quick_templates.QUICK_TEMPLATES_KEY] = json.dumps(
            {"templates": [_entry()]}
        )
        saved = asyncio.run(quick_templates.get_featured())
        assert saved[0]["key"] == "conn-1|pve1|9000"

    def test_legacy_name_keys_are_split_on_read(self, monkeypatch) -> None:
        """旧配置里两张同名模板共用一个名称键；读取时必须各归各的身份。"""
        state = _fake_store(monkeypatch)
        state[quick_templates.QUICK_TEMPLATES_KEY] = json.dumps(
            {
                "templates": [
                    _entry(vmid=9000, key="ubuntu|ubuntu-24.04"),
                    _entry(vmid=9001, key="ubuntu|ubuntu-24.04"),
                ]
            }
        )
        saved = asyncio.run(quick_templates.get_featured())
        assert [item["vmid"] for item in saved] == [9000, 9001]
        assert [item["key"] for item in saved] == [
            "conn-1|pve1|9000",
            "conn-1|pve1|9001",
        ]


class TestNormalise:
    def test_invalid_entries_are_dropped(self, monkeypatch) -> None:
        # 没有节点 / 没有 VMID 的条目无法定位副本，保存了也匹配不上
        saved = asyncio.run(
            quick_templates.save_featured(
                [
                    _entry(),
                    _entry(node="", vmid=9001),
                    _entry(vmid=0),
                    "not-a-dict",
                ]
            )
        )
        assert [item["vmid"] for item in saved] == [9000]

    def test_duplicate_copy_is_saved_once(self, monkeypatch) -> None:
        saved = asyncio.run(
            quick_templates.save_featured([_entry(), _entry(name="改过名")])
        )
        assert len(saved) == 1

    def test_same_name_different_vmid_is_kept(self, monkeypatch) -> None:
        saved = asyncio.run(
            quick_templates.save_featured([_entry(), _entry(vmid=9001)])
        )
        assert [item["vmid"] for item in saved] == [9000, 9001]
        assert [item["key"] for item in saved] == [
            "conn-1|pve1|9000",
            "conn-1|pve1|9001",
        ]

    def test_same_vmid_on_two_connections_is_kept(self, monkeypatch) -> None:
        saved = asyncio.run(
            quick_templates.save_featured(
                [_entry(), _entry(connection_id="conn-2")]
            )
        )
        assert len(saved) == 2

    def test_non_positive_disk_is_treated_as_unknown(self, monkeypatch) -> None:
        saved = asyncio.run(
            quick_templates.save_featured([_entry(rootfs_gb=0), _entry(vmid=9001, rootfs_gb=-1)])
        )
        assert [item["rootfs_gb"] for item in saved] == [None, None]

    def test_cap_is_a_safety_limit_not_a_display_limit(self, monkeypatch) -> None:
        items = [_entry(vmid=9000 + index) for index in range(quick_templates.MAX_ENTRIES + 10)]
        saved = asyncio.run(quick_templates.save_featured(items))
        assert len(saved) == quick_templates.MAX_ENTRIES

    def test_roundtrip_preserves_order(self, monkeypatch) -> None:
        state = _fake_store(monkeypatch)
        asyncio.run(
            quick_templates.save_featured(
                [_entry(vmid=9002), _entry(vmid=9000), _entry(vmid=9001)]
            )
        )
        saved = asyncio.run(quick_templates.get_featured())
        assert [item["vmid"] for item in saved] == [9002, 9000, 9001]
        assert quick_templates.QUICK_TEMPLATES_KEY in state

    def test_pydantic_payload_is_accepted(self, monkeypatch) -> None:
        """路由层传进来的是模型对象，不是 dict —— 不能因此把整份配置丢掉。"""
        _fake_store(monkeypatch)
        saved = asyncio.run(
            quick_templates.save_featured([FeaturedTemplateIn(**_entry())])
        )
        assert [item["vmid"] for item in saved] == [9000]


class TestLxcKind:
    """容器系统模板（vztmpl）是文件：用 volid 定位，与 qemu 分开存。"""

    def test_volid_is_required_and_vmid_is_ignored(self, monkeypatch) -> None:
        saved = asyncio.run(
            quick_templates.save_featured(
                [
                    {
                        "connection_id": "conn-1",
                        "node": "pve1",
                        "volid": "local:vztmpl/debian-12.tar.zst",
                        "name": "debian-12.tar.zst",
                        "size": 200_000_000,
                        "key": "debian|debian-12",
                    },
                    {"connection_id": "conn-1", "node": "pve1", "vmid": 9000},
                ],
                quick_templates.KIND_LXC,
            )
        )
        assert len(saved) == 1
        assert saved[0]["volid"] == "local:vztmpl/debian-12.tar.zst"
        assert saved[0]["size"] == 200_000_000
        assert "vmid" not in saved[0]

    def test_same_volid_on_different_nodes_is_kept(self, monkeypatch) -> None:
        item = {
            "connection_id": "conn-1",
            "volid": "local:vztmpl/debian-12.tar.zst",
            "name": "debian-12.tar.zst",
            "key": "debian|debian-12",
        }
        saved = asyncio.run(
            quick_templates.save_featured(
                [dict(item, node="pve1"), dict(item, node="pve2"), dict(item, node="")],
                quick_templates.KIND_LXC,
            )
        )
        assert [entry["node"] for entry in saved] == ["pve1", "pve2", ""]

    def test_qemu_and_lxc_do_not_overwrite_each_other(self, monkeypatch) -> None:
        state = _fake_store(monkeypatch)
        asyncio.run(quick_templates.save_featured([_entry()], quick_templates.KIND_QEMU))
        asyncio.run(
            quick_templates.save_featured(
                [
                    {
                        "connection_id": "conn-1",
                        "node": "pve1",
                        "volid": "local:vztmpl/debian-12.tar.zst",
                        "name": "debian-12.tar.zst",
                        "key": "debian|debian-12",
                    }
                ],
                quick_templates.KIND_LXC,
            )
        )
        assert [item["vmid"] for item in asyncio.run(quick_templates.get_featured())] == [9000]
        lxc = asyncio.run(quick_templates.get_featured(quick_templates.KIND_LXC))
        assert [item["volid"] for item in lxc] == ["local:vztmpl/debian-12.tar.zst"]
        assert quick_templates.QUICK_TEMPLATES_KEY in state
        assert quick_templates.KEY_BY_KIND[quick_templates.KIND_LXC] in state
