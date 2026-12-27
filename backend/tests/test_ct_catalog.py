"""各系统官方容器模板目录（Linux Containers 镜像索引）解析与文件名规则。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")

from app import ctcatalog  # noqa: E402


def _sample() -> dict:
    return {
        "products": {
            "ubuntu:noble:amd64:default": {
                "arch": "amd64",
                "os": "Ubuntu",
                "release": "noble",
                "variant": "default",
                "aliases": "ubuntu/noble/default,ubuntu/24.04/default,ubuntu/noble,ubuntu/24.04",
                "versions": {
                    "20261225_07:42": {
                        "items": {
                            "root.tar.xz": {
                                "sha256": "abc",
                                "size": 131197932,
                                "path": "images/ubuntu/noble/amd64/default/20261225_07:42/rootfs.tar.xz",
                            }
                        }
                    },
                    "20261220_07:42": {
                        "items": {
                            "root.tar.xz": {
                                "sha256": "old",
                                "size": 1,
                                "path": "images/ubuntu/noble/amd64/default/20261220_07:42/rootfs.tar.xz",
                            }
                        }
                    },
                },
            },
            "ubuntu:noble:amd64:cloud": {
                "arch": "amd64",
                "os": "Ubuntu",
                "release": "noble",
                "variant": "cloud",
                "aliases": "ubuntu/noble/cloud,ubuntu/24.04/cloud",
                "versions": {
                    "20261225_07:42": {
                        "items": {
                            "root.tar.xz": {
                                "sha256": "cloud",
                                "size": 159011488,
                                "path": "images/ubuntu/noble/amd64/cloud/20261225_07:42/rootfs.tar.xz",
                            }
                        }
                    }
                },
            },
            "ubuntu:noble:arm64:default": {
                "arch": "arm64",
                "os": "Ubuntu",
                "release": "noble",
                "variant": "default",
                "versions": {
                    "20261225_07:42": {
                        "items": {
                            "root.tar.xz": {
                                "sha256": "arm",
                                "size": 2,
                                "path": "images/ubuntu/noble/arm64/default/20261225_07:42/rootfs.tar.xz",
                            }
                        }
                    }
                },
            },
            "alpine:3.22:amd64:default": {
                "arch": "amd64",
                "os": "Alpine",
                "release": "3.22",
                "variant": "default",
                "aliases": "alpine/3.22/default,alpine/3.22",
                "versions": {
                    "20261225_13:00": {
                        "items": {
                            # 没有 root.tar.xz 的条目不列
                            "incus.tar.xz": {"path": "x", "size": 1}
                        }
                    }
                },
            },
        }
    }


class TestParseCatalog:
    def test_filters_amd64_and_requires_root_tar(self) -> None:
        rows = ctcatalog.parse_catalog(_sample())
        names = {r["os"] for r in rows}
        assert "Alpine" not in names  # 没有 root.tar.xz
        assert all(r["arch"] == "amd64" for r in rows)
        assert {r["variant"] for r in rows} == {"default", "cloud"}

    def test_uses_latest_version(self) -> None:
        rows = ctcatalog.parse_catalog(_sample())
        default = next(r for r in rows if r["variant"] == "default")
        assert default["updated"] == "20261225_07:42"
        assert default["sha256"] == "abc"
        assert default["url"] == (
            "https://images.linuxcontainers.org/images/ubuntu/noble/amd64/default/"
            "20261225_07:42/rootfs.tar.xz"
        )

    def test_version_label_from_alias(self) -> None:
        rows = ctcatalog.parse_catalog(_sample())
        default = next(r for r in rows if r["variant"] == "default")
        assert default["version_label"] == "24.04"

    def test_default_variant_sorted_first(self) -> None:
        rows = ctcatalog.parse_catalog(_sample())
        ubuntu = [r for r in rows if r["os"] == "Ubuntu"]
        assert ubuntu[0]["variant"] == "default"

    def test_empty_or_bad_input(self) -> None:
        assert ctcatalog.parse_catalog({}) == []
        assert ctcatalog.parse_catalog({"products": []}) == []


class TestBuildFilename:
    def test_safe_chars_and_extension(self) -> None:
        name = ctcatalog.build_filename("Ubuntu", "noble", "default", "20261225_07:42")
        assert name == "ubuntu-noble_20261225_amd64.tar.xz"
        assert ctcatalog._SAFE_RE.search(name) is None

    def test_variant_in_name(self) -> None:
        name = ctcatalog.build_filename("Fedora", "44", "cloud", "20261225_20:33")
        assert name == "fedora-44-cloud_20261225_amd64.tar.xz"

    def test_matches_pve_vztmpl_suffix(self) -> None:
        for variant in ("default", "cloud", "openrc", "systemd"):
            name = ctcatalog.build_filename("Gentoo", "current", variant, "20261225_16:07")
            assert name.endswith((".tar.xz", ".tar.gz", ".tar.zst", ".tgz"))


class TestVztmplFresh:
    """``/api/templates/vztmpl?fresh=1`` 必须一路透传到逐存储缓存。

    否则外层缓存被作废后，任务期间的一次普通轮询会把旧扫描结果重新写回
    逐存储缓存 —— fresh=1 拿到的仍是旧列表（导入的新模板不显示）。
    """

    def test_scan_accepts_fresh_flag(self) -> None:
        import inspect
        from app.routers import templates as templates_router

        sig = inspect.signature(templates_router._scan_vztmpl)
        assert "fresh" in sig.parameters
        assert sig.parameters["fresh"].default is False
        source = inspect.getsource(templates_router._scan_vztmpl)
        assert "fresh=fresh" in source


class TestCatalogCache:
    """目录缓存：落盘快照回种、过期后台刷新、fresh 强制重拉。"""

    def _reset(self, tmp_path, monkeypatch):
        import asyncio

        from app import pvecache, pvecache as cache

        monkeypatch.setattr(ctcatalog, "SNAPSHOT_FILE", tmp_path / "ct-catalog.json")
        cache.invalidate(ctcatalog.CACHE_KEY)
        ctcatalog._refresh_task = None
        return asyncio

    def test_cold_start_without_snapshot_fetches_upstream(self, tmp_path, monkeypatch) -> None:
        from app import ctcatalog as mod

        asyncio = self._reset(tmp_path, monkeypatch)
        calls = {"n": 0}

        async def fake_fetch():
            calls["n"] += 1
            return mod.parse_catalog(_sample())

        monkeypatch.setattr(mod, "_fetch_catalog", fake_fetch)
        rows = asyncio.run(mod.get_catalog())
        assert calls["n"] == 1
        assert rows and mod.SNAPSHOT_FILE.exists()
        # 第二次读取直接命中进程缓存，不再拉上游
        rows2 = asyncio.run(mod.get_catalog())
        assert rows2 == rows
        assert calls["n"] == 1

    def test_new_process_serves_disk_snapshot_immediately(self, tmp_path, monkeypatch) -> None:
        """新进程（缓存为空）有落盘快照时立刻返回，并在后台刷新。"""
        from app import pvecache
        from app import ctcatalog as mod

        asyncio = self._reset(tmp_path, monkeypatch)
        rows = mod.parse_catalog(_sample())
        mod._write_snapshot(rows)
        # 模拟新进程：进程内缓存清空、后台刷新记录调用
        pvecache.invalidate(mod.CACHE_KEY)
        refreshed = []
        monkeypatch.setattr(mod, "_refresh_catalog", lambda **kw: _record(refreshed, kw))
        got = asyncio.run(mod.get_catalog())
        assert got == rows
        assert refreshed, "命中落盘快照后应安排后台刷新"

    def test_expired_cache_returns_stale_and_refreshes_in_background(self, tmp_path, monkeypatch) -> None:
        from app import pvecache
        from app import ctcatalog as mod

        asyncio = self._reset(tmp_path, monkeypatch)
        rows = mod.parse_catalog(_sample())
        # 写入一条年龄超过 TTL 的缓存（模拟刚过期的旧数据）
        asyncio.run(pvecache.put(mod.CACHE_KEY, mod.CACHE_TTL, rows, age=mod.CACHE_TTL + 5))
        scheduled = []
        monkeypatch.setattr(mod, "_schedule_refresh", lambda: scheduled.append(True))
        got = asyncio.run(mod.get_catalog())
        assert got == rows
        assert scheduled, "缓存过期时应返回旧数据并安排后台刷新"

    def test_fresh_bypasses_cache(self, tmp_path, monkeypatch) -> None:
        from app import ctcatalog as mod

        asyncio = self._reset(tmp_path, monkeypatch)
        calls = {"n": 0}
        fresh_rows = [{"id": "new", "os": "Ubuntu", "release": "noble", "version_label": "24.04",
                       "variant": "default", "arch": "amd64", "file": "x.tar.xz", "url": "u",
                       "size": 1, "sha256": "", "updated": ""}]

        async def fake_fetch():
            calls["n"] += 1
            return fresh_rows if calls["n"] > 1 else mod.parse_catalog(_sample())

        monkeypatch.setattr(mod, "_fetch_catalog", fake_fetch)
        first = asyncio.run(mod.get_catalog())
        assert first and first[0].get("id") != "new"
        fresh = asyncio.run(mod.get_catalog(fresh=True))
        assert calls["n"] == 2
        assert fresh == fresh_rows
        # fresh 结果也写回缓存
        assert asyncio.run(mod.get_catalog()) == fresh_rows

    def test_snapshot_ignores_corrupted_or_stale_file(self, tmp_path, monkeypatch) -> None:
        from app import ctcatalog as mod

        self._reset(tmp_path, monkeypatch)
        mod.SNAPSHOT_FILE.write_text("{broken", encoding="utf-8")
        assert mod._read_snapshot() is None
        mod.SNAPSHOT_FILE.write_text(
            '{"fetched_at": 1, "rows": [{"id": "x"}]}', encoding="utf-8"
        )
        assert mod._read_snapshot() is None


async def _record(log, kw):
    log.append(kw)
    return []
