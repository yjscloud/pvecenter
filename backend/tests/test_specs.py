"""资源规格的规整逻辑。

规格是管理员手填的一份列表，最怕的是「一行填错、整份保存失败」——所以这里
定的是**逐条丢弃**：名字为空的那条不要，其余照收；越界或非数字的字段回落到
默认值，而不是把这条也扔掉（管理员改了核数却忘了填磁盘时，他想要的是磁盘取
默认，不是这条消失）。

不依赖 MySQL：``store`` 用内存打桩。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import specs  # noqa: E402


class _FakeStore:
    def __init__(self) -> None:
        self.values: Dict[str, str] = {}

    async def get_setting(self, key: str, default=None) -> Optional[str]:
        return self.values.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self.values[key] = value


@pytest.fixture(autouse=True)
def fake_store(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(specs.store, "get_setting", store.get_setting)
    monkeypatch.setattr(specs.store, "set_setting", store.set_setting)
    return store


class TestNormalise:
    def test_keeps_the_good_and_drops_the_nameless(self) -> None:
        out = specs.normalise(
            [
                {"name": "标准型", "cores": 2, "memory": 4096, "disk": 100},
                {"name": "   ", "cores": 2, "memory": 4096, "disk": 100},  # 名字为空
                "不是字典",
                {"cores": 4, "memory": 8192, "disk": 100},  # 连名字都没有
            ]
        )
        assert [s["name"] for s in out] == ["标准型"]

    def test_out_of_range_fields_fall_back_to_defaults(self) -> None:
        (item,) = specs.normalise(
            [{"name": "怪数字", "cores": 0, "memory": 10, "disk": -5}]
        )
        assert (item["cores"], item["memory"], item["disk"]) == (1, 2048, 100)

    def test_unknown_kind_becomes_both(self) -> None:
        (item,) = specs.normalise([{"name": "x", "kind": "gpu"}])
        assert item["kind"] == "both"

    def test_ids_are_stable_and_unique(self) -> None:
        out = specs.normalise(
            [
                {"id": "spec-a", "name": "A"},
                {"id": "spec-a", "name": "B"},  # 重复 id：后一条要换一个
                {"name": "C"},  # 没给 id：自动生成
            ]
        )
        ids = [s["id"] for s in out]
        assert ids[0] == "spec-a"
        assert len(set(ids)) == 3, "id 必须唯一，前端拿它当 key 与表单值"
        assert all(ids)

    def test_id_is_scrubbed(self) -> None:
        """id 会进 URL / 当 React key，只留安全字符。"""
        (item,) = specs.normalise([{"id": "a/b c#d", "name": "x"}])
        assert item["id"] == "abcd"

    def test_caps_the_count(self) -> None:
        out = specs.normalise([{"name": f"规格 {i}"} for i in range(specs.MAX_SPECS + 20)])
        assert len(out) == specs.MAX_SPECS

    def test_accepts_garbage(self) -> None:
        assert specs.normalise(None) == []
        assert specs.normalise("nope") == []
        assert specs.normalise({"a": 1}) == []


class TestBuiltinCatalog:
    """内置那组常用规格的约束。

    这组数据是「开箱即用」的样例，也是一份可以直接照抄的选型表 —— 一旦出现
    「两张一模一样的 2C4G」或「1C1G 配 2T 盘」，用户第一眼就会觉得这份清单
    没被认真对待。用测试卡住这几条，比写在注释里靠谱。
    """

    def test_names_and_ids_are_unique(self) -> None:
        names = [s["name"] for s in specs.DEFAULT_SPECS]
        ids = [s["id"] for s in specs.DEFAULT_SPECS]
        assert len(set(names)) == len(names), "名字重复，下拉里分不清谁是谁"
        assert len(set(ids)) == len(ids), "id 重复，前端 key 会撞"

    def test_core_memory_disk_combinations_are_distinct(self) -> None:
        combos = [
            (s["cores"], s["memory"], s["disk"]) for s in specs.DEFAULT_SPECS
        ]
        assert len(set(combos)) == len(combos), "有两条规格的核/内存/盘完全一样"

    def test_sorted_and_monotonic(self) -> None:
        keys = [(s["cores"], s["memory"]) for s in specs.DEFAULT_SPECS]
        assert keys == sorted(keys), "按核数、内存升序排列，界面上才是一条阶梯"

    def test_every_entry_survives_normalise(self) -> None:
        """内置条目必须是**合法**的：名字非空、字段在取值范围内。

        不合法的话首访展示的和保存回去的不是同一份，改一下别的字段就会悄悄丢条目。
        """
        cleaned = specs.normalise(specs.DEFAULT_SPECS)
        assert cleaned == specs.DEFAULT_SPECS

    def test_covers_the_four_tiers(self) -> None:
        """四档都要有：入门（≤2 核小盘）、通用（2~4 核中盘）、进阶（8~16 核大盘）、
        高配（32 核起）。少一档，下单页的筛选条就少一个可点的分类。

        但**不预置 64 核 / 1T 以上的旗舰档**：公有云里那是按需定制的宿主级规格，
        1T 盘也走另挂的按量数据盘；塞进「常用规格」只会诱导过度配置（调研口径
        见 :mod:`app.specs` 的 ``DEFAULT_SPECS`` 注释）。
        """
        by_cores = {s["cores"] for s in specs.DEFAULT_SPECS}
        assert {1, 2, 4, 8, 16, 32} <= by_cores
        disks = {s["cores"]: s["disk"] for s in specs.DEFAULT_SPECS}
        assert min(disks.values()) <= 20, "入门档要有一个小盘"
        assert max(disks.values()) >= 500, "高配档要能放下一套业务 + 日志"

    def test_disk_grows_with_tier(self) -> None:
        """同一档位里核内存越大、盘不该反而更小；跨档更不能倒挂。"""
        prev = 0
        for item in sorted(specs.DEFAULT_SPECS, key=lambda s: (s["cores"], s["memory"])):
            assert item["disk"] >= prev, f"{item['name']} 的盘比更低的档还小"
            prev = item["disk"]

    def test_presets_are_copies(self) -> None:
        """返回副本：调用方改到的是自己的那份，不会污染模块级常量。"""
        got = specs.presets()
        assert got == specs.DEFAULT_SPECS
        got[0]["name"] = "改坏了"
        assert specs.DEFAULT_SPECS[0]["name"] != "改坏了"


class TestPersistence:
    def test_defaults_when_never_saved(self) -> None:
        got = asyncio.run(specs.list_specs())
        assert [s["name"] for s in got] == [s["name"] for s in specs.DEFAULT_SPECS]

    def test_saved_round_trip(self) -> None:
        asyncio.run(
            specs.save_specs([{"name": "迷你", "cores": 1, "memory": 512, "disk": 20}])
        )
        got = asyncio.run(specs.list_specs())
        assert len(got) == 1 and got[0]["name"] == "迷你"

    def test_broken_json_falls_back_to_defaults(self, fake_store) -> None:
        fake_store.values[specs.SPECS_KEY] = "{不是 JSON"
        got = asyncio.run(specs.list_specs())
        assert len(got) == len(specs.DEFAULT_SPECS)

    def test_defaults_are_not_persisted(self, fake_store) -> None:
        """只看不改：读到默认值不该把它写进库，管理员也就不会被一次误访问固化配置。"""
        asyncio.run(specs.list_specs())
        assert specs.SPECS_KEY not in fake_store.values

    def test_get_spec_and_for_kind(self) -> None:
        asyncio.run(
            specs.save_specs(
                [
                    {"id": "v1", "name": "只有虚拟机", "kind": "vm"},
                    {"id": "l1", "name": "只有容器", "kind": "lxc"},
                    {"id": "b1", "name": "通用", "kind": "both"},
                ]
            )
        )
        all_specs = asyncio.run(specs.list_specs())
        assert asyncio.run(specs.get_spec("b1"))["name"] == "通用"
        assert asyncio.run(specs.get_spec("nope")) is None

        vm_names = [s["name"] for s in specs.for_kind(all_specs, "vm")]
        lxc_names = [s["name"] for s in specs.for_kind(all_specs, "lxc")]
        assert vm_names == ["只有虚拟机", "通用"]
        assert lxc_names == ["只有容器", "通用"]

    def test_saved_json_is_readable(self, fake_store) -> None:
        asyncio.run(specs.save_specs([{"name": "中文名", "kind": "vm"}]))
        raw = json.loads(fake_store.values[specs.SPECS_KEY])
        assert raw["version"] == 2
        assert raw["specs"][0]["name"] == "中文名"
        assert raw["tiers"] == specs.DEFAULT_TIERS


def _legacy_tier(cores: int, memory: int) -> str:
    """升级前前端 ``tierOf`` 的逐字复刻，用来卡住「默认档位不改变分组」。"""
    if cores <= 2 and memory / 1024 <= 2:
        return "basic"
    if cores <= 4:
        return "standard"
    if cores <= 16:
        return "performance"
    return "ultra"


def _assign_tier(cores: int, memory: int, tiers, disk: int = 0) -> str:
    """与前后端一致的上限级联：命中第一个都不超上限的档位。"""
    for tier in tiers:
        if tier["max_cores"] is not None and cores > tier["max_cores"]:
            continue
        if tier["max_memory"] is not None and memory > tier["max_memory"]:
            continue
        if tier.get("max_disk") is not None and disk > tier["max_disk"]:
            continue
        return tier["id"]
    return tiers[-1]["id"]


class TestTiers:
    def test_defaults_reproduce_legacy_grouping(self) -> None:
        """默认档位必须与升级前的写死逻辑给出完全相同的分组。"""
        for item in specs.DEFAULT_SPECS:
            assert _assign_tier(
                item["cores"], item["memory"], specs.DEFAULT_TIERS
            ) == _legacy_tier(item["cores"], item["memory"]), item["name"]

    def test_known_boundary_cases(self) -> None:
        assert _assign_tier(16, 65536, specs.DEFAULT_TIERS) == "performance"
        assert _assign_tier(32, 65536, specs.DEFAULT_TIERS) == "ultra"
        assert _assign_tier(1, 4096, specs.DEFAULT_TIERS) == "standard"

    def test_rejects_empty_and_garbage(self) -> None:
        for raw in (None, [], "nope", {"a": 1}):
            with pytest.raises(specs.TierConfigError):
                specs.normalise_tiers(raw)

    def test_rejects_non_increasing_caps(self) -> None:
        with pytest.raises(specs.TierConfigError):
            specs.normalise_tiers(
                [
                    {"id": "a", "max_cores": 4},
                    {"id": "b", "max_cores": 4},
                    {"id": "c"},
                ]
            )

    def test_requires_caps_except_last(self) -> None:
        with pytest.raises(specs.TierConfigError):
            specs.normalise_tiers([{"id": "a", "max_cores": None}, {"id": "b"}])

    def test_rejects_duplicate_and_bad_ids(self) -> None:
        with pytest.raises(specs.TierConfigError):
            specs.normalise_tiers(
                [{"id": "a", "max_cores": 2}, {"id": "a", "max_cores": 4}, {"id": "b"}]
            )
        with pytest.raises(specs.TierConfigError):
            specs.normalise_tiers(
                [{"id": "A B", "max_cores": 2}, {"id": "b"}]
            )

    def test_last_tier_is_forced_to_catch_all(self) -> None:
        tiers = specs.normalise_tiers(
            [
                {"id": "a", "max_cores": 2, "max_disk": 40},
                {
                    "id": "b",
                    "max_cores": 4,
                    "max_memory": 8192,
                    "max_disk": 200,
                },
            ]
        )
        assert tiers[-1]["max_cores"] is None
        assert tiers[-1]["max_memory"] is None
        assert tiers[-1]["max_disk"] is None

    def test_disk_cap_is_optional_and_parsed(self) -> None:
        tiers = specs.normalise_tiers(
            [
                {"id": "a", "max_cores": 2, "max_disk": 40},
                {"id": "b"},
            ]
        )
        assert tiers[0]["max_disk"] == 40
        assert tiers[1]["max_disk"] is None

    def test_rejects_bad_disk_cap(self) -> None:
        for value in ("abc", 0.5, specs.MAX_DISK + 1):
            with pytest.raises(specs.TierConfigError):
                specs.normalise_tiers(
                    [{"id": "a", "max_cores": 2, "max_disk": value}, {"id": "b"}]
                )

    def test_disk_cap_changes_grouping(self) -> None:
        tiers = specs.normalise_tiers(
            [
                {"id": "small", "max_cores": 2, "max_memory": 2048, "max_disk": 40},
                {"id": "rest"},
            ]
        )
        assert _assign_tier(2, 2048, tiers, disk=40) == "small"
        assert _assign_tier(2, 2048, tiers, disk=500) == "rest"

    def test_unknown_palette_and_icon_fall_back(self) -> None:
        tiers = specs.normalise_tiers(
            [
                {"id": "a", "max_cores": 2, "palette": "neon", "icon": "rocket"},
                {"id": "b"},
            ]
        )
        assert tiers[0]["palette"] in specs.TIER_PALETTES
        assert tiers[0]["icon"] in specs.TIER_ICONS

    def test_caps_the_count(self) -> None:
        raw = [{"id": f"t{i}", "max_cores": i + 1} for i in range(specs.MAX_TIERS + 3)]
        with pytest.raises(specs.TierConfigError):
            specs.normalise_tiers(raw)

    def test_optional_label(self) -> None:
        tiers = specs.normalise_tiers([{"id": "a", "label": "  ", "max_cores": 2}, {"id": "b"}])
        assert tiers[0]["label"] == ""


class TestTierPersistence:
    def test_legacy_array_gets_default_tiers(self, fake_store) -> None:
        fake_store.values[specs.SPECS_KEY] = json.dumps(
            [{"id": "x", "name": "旧格式", "cores": 2, "memory": 2048, "disk": 20}]
        )
        cfg = asyncio.run(specs.load_config())
        assert [s["name"] for s in cfg["specs"]] == ["旧格式"]
        assert cfg["tiers"] == specs.DEFAULT_TIERS

    def test_broken_tiers_fall_back_but_keep_specs(self, fake_store) -> None:
        fake_store.values[specs.SPECS_KEY] = json.dumps(
            {
                "version": 2,
                "specs": [{"id": "x", "name": "还在", "cores": 2,
                           "memory": 2048, "disk": 20}],
                "tiers": [],
            }
        )
        cfg = asyncio.run(specs.load_config())
        assert [s["name"] for s in cfg["specs"]] == ["还在"]
        assert cfg["tiers"] == specs.DEFAULT_TIERS

    def test_round_trip_with_custom_tiers(self) -> None:
        tiers = [
            {"id": "small", "label": "小", "max_cores": 2, "max_memory": None},
            {"id": "big", "label": "大"},
        ]
        asyncio.run(
            specs.save_config(
                [{"name": "迷你", "cores": 1, "memory": 512, "disk": 20}], tiers
            )
        )
        cfg = asyncio.run(specs.load_config())
        assert cfg["specs"][0]["name"] == "迷你"
        assert [t["id"] for t in cfg["tiers"]] == ["small", "big"]
        assert cfg["tiers"][0]["palette"] in specs.TIER_PALETTES

    def test_saving_specs_alone_keeps_tiers(self) -> None:
        tiers = [
            {"id": "small", "label": "小", "max_cores": 2},
            {"id": "big", "label": "大"},
        ]
        asyncio.run(specs.save_config([{"name": "A"}], tiers))
        asyncio.run(specs.save_specs([{"name": "B"}]))
        cfg = asyncio.run(specs.load_config())
        assert cfg["specs"][0]["name"] == "B"
        assert [t["id"] for t in cfg["tiers"]] == ["small", "big"]

    def test_empty_specs_are_respected(self) -> None:
        asyncio.run(specs.save_config([], None))
        assert asyncio.run(specs.load_config())["specs"] == []
