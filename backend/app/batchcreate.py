"""批量下发的编排层：VMID 分配、逐台执行、幂等缓存、统一结果形状。

批量创建不复制单台创建的业务逻辑 —— 每个 item 仍走 ``vms._create_vm_core`` /
``lxc._create_lxc_core``，归属、审计、通知、创建时间全部与单台一致。这个模块
只负责三件「单台没有」的事：

* 一次把 N 个 VMID 分好，避免并发/循环里各自 ``nextid`` 撞号；
* 单台失败不整批抛错，逐台记 ``ok / error / task``；
* ``batch_id`` 幂等：同一账号重复提交同一个键，直接返回上次的结果。

幂等缓存是**进程内**的（TTL 10 分钟）。面板通常单进程；多 worker 部署时最坏
情况是重试落到另一个 worker，退化成「没有幂等」，不会比不实现更差。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException

from .config import settings

logger = logging.getLogger(__name__)

#: 幂等结果保留时长（秒）。批量结果本身不落库，超过这个时间重提会重新执行。
BATCH_CACHE_TTL = 600.0
_BATCH_CACHE: Dict[tuple, tuple] = {}


def _prune_cache(now: float) -> None:
    if len(_BATCH_CACHE) < 256:
        return
    for key, (deadline, _result) in list(_BATCH_CACHE.items()):
        if deadline <= now:
            _BATCH_CACHE.pop(key, None)


def cached_batch(username: str, batch_id: str) -> Optional[Dict[str, Any]]:
    """同一个账号 + 同一个 batch_id 的已受理结果。"""
    if not batch_id:
        return None
    item = _BATCH_CACHE.get((username, batch_id))
    if not item:
        return None
    deadline, result = item
    if deadline <= time.time():
        _BATCH_CACHE.pop((username, batch_id), None)
        return None
    return result


def remember_batch(username: str, batch_id: str, result: Dict[str, Any]) -> None:
    if not batch_id:
        return
    now = time.time()
    _prune_cache(now)
    _BATCH_CACHE[(username, batch_id)] = (now + BATCH_CACHE_TTL, result)


def new_batch_id() -> str:
    return uuid.uuid4().hex


async def allocate_vmids(client: Any, items: List[Any]) -> None:
    """给没有指定 ``vmid`` 的 item 分配唯一 ID（就地写回 item）。

    不能对 ``nextid`` 连调 N 次：PVE 的 ``cluster/nextid`` 返回的是「当前最小的
    空闲号」，在真正建出机器之前它不会前进，连调只会拿到同一个值。这里改成
    「取一次起点，然后跳过集群里已占用的号」。一次拉 ``cluster/resources``
    既能把已占用的 ID 收全，也能提前把用户显式填的冲突 ID 挡在创建之前。
    """
    explicit: set = set()
    for item in items:
        raw = getattr(item, "vmid", None)
        if not raw:
            continue
        try:
            vmid = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="VMID 必须是整数")
        if vmid in explicit:
            raise HTTPException(status_code=400, detail=f"VMID {vmid} 在本批中重复")
        explicit.add(vmid)

    try:
        resources = await client.cluster_resources()
    except Exception as exc:  # noqa: BLE001 - 拿不到占用表就不能安全分号
        raise HTTPException(
            status_code=503,
            detail="暂时读不到集群 VMID 占用情况，已拒绝本次批量下发；请稍后重试",
        ) from exc

    occupied: set = set(explicit)
    for row in resources or []:
        try:
            occupied.add(int(row.get("vmid")))
        except (TypeError, ValueError):
            continue

    for vmid in explicit:
        if any(
            int(row.get("vmid") or 0) == vmid
            for row in (resources or [])
            if row.get("vmid") is not None
        ):
            raise HTTPException(
                status_code=400, detail=f"VMID {vmid} 已被集群占用，请换一个"
            )

    pending = [item for item in items if not getattr(item, "vmid", None)]
    if not pending:
        return

    try:
        candidate = int(await client.nextid())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503, detail="暂时取不到可用 VMID，请稍后重试"
        ) from exc

    for item in pending:
        while candidate in occupied:
            candidate += 1
        item.vmid = candidate
        occupied.add(candidate)
        candidate += 1


def _item_name(item: Any) -> str:
    return str(getattr(item, "name", None) or getattr(item, "hostname", "") or "")


def _error_text(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, (dict, list)):
            return str(detail)[:500]
        return str(detail)[:500]
    return str(exc)[:500] or exc.__class__.__name__


def _row_base(index: int, item: Any, kind: str) -> Dict[str, Any]:
    return {
        "index": index,
        "node": str(getattr(item, "node", "") or ""),
        "vmid": int(getattr(item, "vmid", 0) or 0),
        "name": _item_name(item),
        "type": "qemu" if kind == "vm" else "lxc",
    }


async def run_batch(
    *,
    batch_id: str,
    kind: str,
    items: List[Any],
    create_one: Callable[[Any], Any],
    stop_on_error: bool = True,
    concurrency: Optional[int] = None,
) -> Dict[str, Any]:
    """逐台执行 ``create_one``，返回与 ``BulkResponse`` 兼容的逐台清单。

    ``kind`` 是 ``vm`` / ``lxc``，结果里的 ``type`` 用 PVE 叫法（qemu / lxc）。

    注意这里的 ``ok`` 只表示**创建请求已被受理**，不代表 PVE 任务已经跑完 ——
    建机是异步任务，真正的终态由前端按每台的 ``task`` 轮询得出（``stopped``
    之后的 ``exitstatus`` 才是结果，``WARNINGS: n`` 属于「完成但有警告」）。
    ``skipped`` 单独计数并写进逐台明细，避免把「前序失败后没执行」混进失败数。

    **并发**：``create_one`` 在克隆 / 导入路径里会阻塞等 PVE 任务结束，串行执行时
    整批耗时是各台的**和**（10 台 × 8 秒 = 80 秒）。``concurrency``（默认
    ``settings.batch_concurrency``，3）路并发把等待重叠起来，总耗时接近「最慢的
    那一台 × ceil(N/并发度)」。``stop_on_error=true`` 时**强制串行** —— 「前序失败
    就跳过后面」只有在顺序执行下才有确定语义。结果始终按提交顺序返回。
    """
    limit = settings.batch_concurrency if concurrency is None else int(concurrency)
    limit = max(1, min(int(limit or 1), len(items)))

    async def _run_one(index: int, item: Any) -> Dict[str, Any]:
        base = _row_base(index, item, kind)
        try:
            created = await create_one(item)
        except HTTPException as exc:
            logger.warning(
                "批量下发 %s 第 %d 台失败：%s", batch_id, index, exc.detail
            )
            return {
                **base,
                "ok": False,
                "skipped": False,
                "task": None,
                "error": _error_text(exc),
            }
        except Exception as exc:  # noqa: BLE001 - 单台失败不能拖垮整批
            logger.warning(
                "批量下发 %s 第 %d 台异常", batch_id, index, exc_info=True
            )
            return {
                **base,
                "ok": False,
                "skipped": False,
                "task": None,
                "error": _error_text(exc),
            }

        created = created or {}
        return {
            **base,
            "node": str(created.get("node") or base["node"]),
            "vmid": int(created.get("vmid") or base["vmid"] or 0),
            "ok": True,
            "skipped": False,
            "task": created.get("task") or None,
            "error": None,
            "post_steps": created.get("post_steps") or [],
            "disk_note": created.get("disk_note") or "",
            # 规格容量是否真的达成：批量结果页与单台用同一套判定。
            "disk_ok": bool(created.get("disk_ok", True)),
            "disk_gb": int(created.get("disk_gb") or 0),
            # 额外数据盘 / 挂载点逐块结果（与单台创建同一个字段）
            "disk_results": created.get("disk_results") or [],
            "template": bool(created.get("template")),
        }

    def _skipped(index: int, item: Any) -> Dict[str, Any]:
        return {
            **_row_base(index, item, kind),
            "ok": False,
            "skipped": True,
            "task": None,
            "error": "已跳过：前序任务失败（stop_on_error=true）",
        }

    rows: List[Dict[str, Any]] = []
    if stop_on_error or limit <= 1:
        stopped = False
        for index, item in enumerate(items):
            if stopped:
                rows.append(_skipped(index, item))
                continue
            row = await _run_one(index, item)
            if not row["ok"]:
                stopped = bool(stop_on_error)
            rows.append(row)
    else:
        sem = asyncio.Semaphore(limit)

        async def _guarded(index: int, item: Any) -> Dict[str, Any]:
            async with sem:
                return await _run_one(index, item)

        # gather 保序：结果的下标与 items 一一对应，前端不需要重新排序
        rows = list(
            await asyncio.gather(
                *(_guarded(index, item) for index, item in enumerate(items))
            )
        )

    result: Dict[str, Any] = {
        "action": "create",
        "batch_id": batch_id,
        "kind": kind,
        "total": len(items),
        "ok": 0,
        "failed": 0,
        "skipped": 0,
        "results": rows,
    }
    for row in rows:
        if row.get("skipped"):
            result["failed"] += 1
            result["skipped"] += 1
        elif row.get("ok"):
            result["ok"] += 1
        else:
            result["failed"] += 1
    return result
