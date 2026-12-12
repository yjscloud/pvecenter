"""虚拟机 QMP 运行态（``io-error`` / ``guest-panicked`` …）。

## 为什么不读 ``/cluster/resources``

``/cluster/resources`` 只给 ``running`` / ``stopped``。一台 I/O 出错被 QEMU
挂起、或者客户机内核 panic 的机器，在那份数据里仍然是 ``running`` —— 界面上
一切正常，实际上它已经不干活了。腾讯云 / 阿里云都有独立的一档（「故障」、
「已锁定」），面板目前只能落到 ``unknown``。

``/nodes/{node}/qemu?full=1`` 才带 ``qmpstatus``，所以这里是**每节点一次**
请求，不是每台一次。节点上的机器数量不改变往返次数。

## 缓存

``qmpstatus`` 只对「正在跑」的机器有意义，而它变化不快（出错是个事件）。给一个
短 TTL：列表默认 10–30 秒轮询一次，没有缓存的话每轮每个节点都多一次请求。

按 ``连接|节点`` 分档：多台 PVE 上同名节点很常见（实测 pve-master 与 pve9 都
有 vmid=100），少一段就会把这台的错误状态贴到那台上。

## 未知值不翻译

认不出来的状态原样返回，由前端决定怎么显示 —— PVE 加新状态时宁可露出英文，
也不要静默当成正常。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from .pve import ProxmoxError

logger = logging.getLogger(__name__)

#: 缓存时长（秒）。列表轮询间隔通常 10–30 秒，这里比它短一点，
#: 保证「出错」这件事最多晚一个轮询周期出现。
CACHE_TTL = 15.0

#: 正常的 QMP 态：这些不该被当成异常
HEALTHY = frozenset({"running"})

#: 会被当成「异常」的 QMP 态（与 QEMU RunState 对齐，见 qapi/run-state.json）
ABNORMAL = frozenset(
    {
        "io-error",         # 最后一次 I/O 失败，QEMU 按策略暂停了客户机
        "guest-panicked",   # 客户机内核 panic
        "internal-error",   # QEMU 内部错误，客户机无法继续执行
        "watchdog",         # 看门狗触发并暂停了客户机
        "shutdown",         # 客户机已关机但 QEMU 还活着（-no-shutdown）
    }
)

#: 过渡态：属于正常流程中途，不该报异常
TRANSIENT = frozenset(
    {
        "prelaunch",
        "inmigrate",
        "postmigrate",
        "finish-migrate",
        "restore-vm",
        "save-vm",
        "debug",
        "colo",
        "paused",
        "suspended",
    }
)

#: ``(连接, 节点) -> (写入时刻, {vmid: qmpstatus})``
_cache: Dict[str, tuple[float, Dict[int, str]]] = {}


def clear(connection_id: Optional[str] = None) -> None:
    """清缓存。``None`` 表示全清（测试与归属变更时用）。"""
    if connection_id is None:
        _cache.clear()
        return
    prefix = f"{connection_id}|"
    for key in [k for k in _cache if k.startswith(prefix)]:
        _cache.pop(key, None)


def _key(connection_id: Any, node: Any) -> str:
    return f"{connection_id or ''}|{node or ''}"


async def node_index(
    client: Any, node: str, *, connection_id: Optional[str] = None
) -> Dict[int, str]:
    """该节点上每台虚拟机的 ``qmpstatus``（``{vmid: state}``）。

    拿不到就返回空字典：这是列表的附加字段，任何失败都不该让整页报错。
    """
    key = _key(connection_id, node)
    hit = _cache.get(key)
    if hit is not None and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    try:
        # full=1 才带 qmpstatus / lock / pid 这些运行期字段
        rows = await client.get(f"/nodes/{node}/qemu", params={"full": 1}) or []
    except ProxmoxError as exc:
        # 节点离线时这里必然失败：留空即可，列表本身会把节点标成离线
        logger.debug("读取节点 %s 的 QMP 状态失败：%s", node, exc.message)
        return {}
    except Exception:  # noqa: BLE001 - 附加字段，任何异常都退化成「没有」
        logger.debug("读取节点 %s 的 QMP 状态异常", node, exc_info=True)
        return {}

    mapping: Dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        state = str(row.get("qmpstatus") or "").strip()
        if not state:
            continue
        try:
            vmid = int(row.get("vmid") or 0)
        except (TypeError, ValueError):
            continue
        if vmid:
            mapping[vmid] = state

    _cache[key] = (time.time(), mapping)
    return mapping


def is_abnormal(state: Optional[str]) -> bool:
    """这个 QMP 态算不算「需要用户处理」。"""
    return str(state or "").strip().lower() in ABNORMAL