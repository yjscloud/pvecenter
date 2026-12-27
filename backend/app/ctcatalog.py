"""各发行版官方容器模板目录（Linux Containers images 索引）。

PVE 自带的 ``aplinfo`` 只收录 Proxmox 自己构建的二十来个容器模板；用户往往还想
直接用各发行版官方构建的根文件系统（Ubuntu、Debian、Alpine、Rocky、AlmaLinux、
CentOS Stream、Fedora、Arch、openSUSE、Gentoo…）。

Linux Containers 官方镜像站（LXD / Incus 的默认镜像源）把各发行版官方源构建的
容器根文件系统统一发布为**扁平的** ``root.tar.xz``，并带 sha256 与元数据索引：
``https://images.linuxcontainers.org/streams/v1/images.json``。这里只负责把这份
索引折成前端能直接列出来的条目（固定 amd64、取每个产品的最新构建、只保留有
``root.tar.xz`` 的条目），下载本身仍走 PVE 的 ``download-url``（由 PVE 直连下载，
不经过面板转发字节）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from . import pvecache
from .config import DATA_DIR

logger = logging.getLogger(__name__)

#: 官方镜像索引（含全部发行版 / 架构 / 变体，约 1.2MB）
INDEX_URL = "https://images.linuxcontainers.org/streams/v1/images.json"

#: 索引里的相对路径拼到它后面得到实际下载直链
CDN_BASE = "https://images.linuxcontainers.org"

#: 缓存 key 与时长：索引更新频率约每天一次，10 分钟足够
CACHE_KEY = "ct-catalog:lxc"
CACHE_TTL = 600.0

#: 落盘快照：进程重启 / 多 worker 切换后不必再同步拉一遍上游索引。
#: 文件写在 DATA_DIR 下（与其它面板持久数据同一处），格式 {fetched_at, rows}。
SNAPSHOT_FILE = DATA_DIR / "ct-catalog.json"
#: 落盘快照最长可用多久（秒）。超过后视为不可用，回到正常的在线拉取。
SNAPSHOT_MAX_AGE = 7 * 24 * 3600.0
#: 后台预热 / 过期重拉的首次延迟与周期（秒）
WARM_DELAY = 3.0
REFRESH_INTERVAL = CACHE_TTL

#: 进程内后台刷新任务的强引用（asyncio 只持弱引用，不存会被 GC 回收）
_refresh_task: Optional[asyncio.Task] = None
_refresh_lock = asyncio.Lock()

#: 只列 amd64：与 PVE 官方容器模板（aplinfo 只给 amd64）的口径一致
ARCH = "amd64"

_SAFE_RE = re.compile(r"[^a-z0-9._-]+")


def _slug(value: Any, fallback: str = "x") -> str:
    text = _SAFE_RE.sub("-", str(value or "").strip().lower()).strip("-._")
    return text or fallback


def _version_label(release: str, aliases: str) -> str:
    """从别名里取可读版本号（如 ``ubuntu/noble`` 的别名带 ``24.04``）。"""
    for alias in str(aliases or "").split(","):
        for part in alias.strip().split("/"):
            if re.fullmatch(r"\d+(?:\.\d+)*", part):
                return part
    return str(release or "")


def build_filename(
    os_name: str, release: str, variant: str, version_key: str, arch: str = ARCH
) -> str:
    """给 PVE 的 vztmpl 生成可读文件名（仅安全字符、.tar.xz 后缀）。

    PVE 的 ``normalize_content_filename`` 只保留 ``[A-Za-z0-9_.-]``，且 vztmpl
    扩展名只认 ``.tar.gz/.tar.xz/.tar.zst/.tgz``。default 变体不加后缀，其余
    变体（cloud / openrc / systemd…）拼进名字里以免互相覆盖。
    """
    os_part = _slug(os_name, "linux")
    rel_part = _slug(release, "latest")
    var_part = _slug(variant, "default")
    date = _slug(str(version_key or "").split("_")[0], "latest")
    stem = f"{os_part}-{rel_part}"
    if var_part and var_part != "default":
        stem += f"-{var_part}"
    return f"{stem}_{date}_{_slug(arch, 'amd64')}.tar.xz"


def parse_catalog(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把 images.json 折成前端条目列表（纯函数，便于单测）。"""
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, dict):
        return []
    rows: List[Dict[str, Any]] = []
    for product_key, product in products.items():
        if not isinstance(product, dict):
            continue
        if str(product.get("arch") or "") != ARCH:
            continue
        versions = product.get("versions")
        if not isinstance(versions, dict) or not versions:
            continue
        # 版本 key 是「日期_时间」格式（20261225_07:42），字典序即时间序
        latest_key = max(versions)
        entry_data = versions.get(latest_key)
        items = entry_data.get("items") if isinstance(entry_data, dict) else None
        if not isinstance(items, dict):
            continue
        root = items.get("root.tar.xz")
        if not isinstance(root, dict):
            # 兼容键名差异：凡是 root.tar.* 都收
            root = next(
                (
                    value
                    for key, value in items.items()
                    if key.startswith("root.tar") and isinstance(value, dict)
                ),
                None,
            )
        if not root or not root.get("path"):
            continue
        os_name = str(product.get("os") or "").strip() or "Linux"
        release = str(product.get("release") or "").strip()
        variant = str(product.get("variant") or "default").strip() or "default"
        path = str(root.get("path") or "").lstrip("/")
        url = path if path.startswith("http") else f"{CDN_BASE}/{path}"
        rows.append(
            {
                "id": str(product_key),
                "os": os_name,
                "release": release,
                "version_label": _version_label(
                    release, str(product.get("aliases") or "")
                ),
                "variant": variant,
                "arch": ARCH,
                "file": build_filename(
                    os_name, release, variant, str(latest_key), ARCH
                ),
                "url": url,
                "size": int(root.get("size") or 0),
                "sha256": str(root.get("sha256") or ""),
                "updated": str(latest_key),
            }
        )
    # default 变体优先，其次按系统名 / 版本 / 变体排序
    rows.sort(
        key=lambda r: (
            r["os"].lower(),
            r["release"],
            0 if r["variant"] == "default" else 1,
            r["variant"],
        )
    )
    return rows


async def _fetch_catalog() -> List[Dict[str, Any]]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=10.0)) as client:
        resp = await client.get(INDEX_URL, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
    return parse_catalog(data)


# ---------------------------------------------------------------- 落盘快照
def _read_snapshot() -> Optional[tuple]:
    """读落盘快照，返回 ``(rows, fetched_at)``；文件缺失 / 损坏 / 过期返回 None。"""
    try:
        raw = SNAPSHOT_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    rows = data.get("rows")
    fetched_at = data.get("fetched_at")
    if not isinstance(rows, list) or not isinstance(fetched_at, (int, float)):
        return None
    if time.time() - float(fetched_at) > SNAPSHOT_MAX_AGE:
        return None
    return rows, float(fetched_at)


def _write_snapshot(rows: List[Dict[str, Any]]) -> None:
    """原子写落盘快照：写临时文件再 rename，避免读方看到半截 JSON。"""
    try:
        SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SNAPSHOT_FILE.with_name(f"{SNAPSHOT_FILE.name}.tmp")
        tmp.write_text(
            json.dumps(
                {"fetched_at": time.time(), "rows": rows},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        tmp.replace(SNAPSHOT_FILE)
    except OSError:
        logger.warning("写入各系统官方模板目录快照失败", exc_info=True)


async def _seed_from_snapshot() -> Optional[List[Dict[str, Any]]]:
    """把落盘快照灌回进程缓存（若缓存里还没有）。有数据时返回它。

    灌入时带上快照的实际年龄，让下一次读取立刻把它当成过期并触发后台刷新
    —— 旧快照只用来「先让界面有内容」，不该被误当新鲜数据钉住一个 TTL。
    """
    if pvecache.peek(CACHE_KEY) is not None:
        return pvecache.peek(CACHE_KEY)
    snapshot = _read_snapshot()
    if snapshot is None:
        return None
    rows, fetched_at = snapshot
    await pvecache.put(CACHE_KEY, CACHE_TTL, rows, age=time.time() - fetched_at)
    return rows


async def _refresh_catalog(*, force: bool = False) -> List[Dict[str, Any]]:
    """真正拉一次上游并同时写进程缓存与落盘快照（单飞，避免并发重复拉）。"""
    async with _refresh_lock:
        if not force:
            cached = pvecache.peek(CACHE_KEY)
            age = pvecache.age(CACHE_KEY)
            if cached is not None and age is not None and age < CACHE_TTL:
                return cached
        rows = await _fetch_catalog()
        await pvecache.put(CACHE_KEY, CACHE_TTL, rows)
        _write_snapshot(rows)
        return rows


async def _background_refresh() -> None:
    try:
        await _refresh_catalog(force=True)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 后台刷新失败不影响已有快照
        logger.warning("后台刷新各系统官方模板目录失败，保留旧快照", exc_info=True)


def _schedule_refresh() -> None:
    """安排一次后台刷新（已有任务在跑就不重复起）。"""
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _refresh_task = loop.create_task(_background_refresh())


async def get_catalog(*, fresh: bool = False) -> List[Dict[str, Any]]:
    """目录读取：优先返回可用快照，过期时先返回旧数据并后台刷新。

    * 进程缓存新鲜（``CACHE_TTL`` 内）→ 直接返回，零网络；
    * 缓存已过期 → 先返回旧数据，同时后台刷新（stale-while-revalidate）；
    * 进程缓存没有（刚启动 / 多 worker）→ 先读落盘快照，有则立即返回，
      同时后台刷新；没有落盘快照才同步拉上游（仅首次部署的冷启动）；
    * ``fresh=True``（用户点「刷新目录」）→ 绕过缓存同步重拉并更新快照。
    """
    if not fresh:
        cached = pvecache.peek(CACHE_KEY)
        if cached is not None:
            age = pvecache.age(CACHE_KEY)
            if age is None or age >= CACHE_TTL:
                _schedule_refresh()
            return cached
        seeded = await _seed_from_snapshot()
        if seeded is not None:
            _schedule_refresh()
            return seeded
    return await _refresh_catalog(force=fresh)


def start_warmup() -> None:
    """启动预热：后台把目录索引拉进缓存并落盘，打开导入弹窗时不必等网络。"""
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _refresh_task = loop.create_task(_background_refresh())


async def warm_once() -> List[Dict[str, Any]]:
    """后台作业入口：确保目录已刷新到缓存并落盘，返回当前条目列表。"""
    try:
        cached = pvecache.peek(CACHE_KEY)
        age = pvecache.age(CACHE_KEY)
        if cached is not None and age is not None and age < CACHE_TTL:
            return cached
        return await _refresh_catalog(force=False)
    except Exception:  # noqa: BLE001 - 预热失败不告警，保留旧快照 / 下次重试
        logger.warning("预热各系统官方模板目录失败，稍后重试", exc_info=True)
        return pvecache.peek(CACHE_KEY) or []


def clear_cache() -> None:
    """丢掉进程内缓存（测试 / 手动排障用；不动落盘快照）。"""
    pvecache.invalidate(CACHE_KEY)


async def stop() -> None:
    """取消后台刷新任务（进程退出时调用）。"""
    global _refresh_task
    task = _refresh_task
    if task is not None and not task.done():
        task.cancel()
    if task is not None:
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _refresh_task = None
