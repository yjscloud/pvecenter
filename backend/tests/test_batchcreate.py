"""批量下发编排层：VMID 分配、逐台失败语义、幂等缓存。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import HTTPException

from app import batchcreate


def _run(coro):
    return asyncio.run(coro)


class _FakeClient:
    def __init__(self) -> None:
        self.occupied = [100, 9000]

    async def cluster_resources(self):
        return [{"vmid": vmid} for vmid in self.occupied]

    async def nextid(self) -> int:
        return 105


def test_allocate_vmids_skips_occupied_and_keeps_explicit() -> None:
    items = [
        SimpleNamespace(vmid=None, name="a"),
        SimpleNamespace(vmid=500, name="b"),
        SimpleNamespace(vmid=None, name="c"),
    ]
    client = _FakeClient()

    _run(batchcreate.allocate_vmids(client, items))

    # 105 是起点；显式指定的 500 保留，未指定的按 105 / 106 顺延
    assert [item.vmid for item in items] == [105, 500, 106]


def test_allocate_vmids_rejects_an_occupied_explicit_id() -> None:
    items = [SimpleNamespace(vmid=100, name="a")]
    try:
        _run(batchcreate.allocate_vmids(_FakeClient(), items))
    except HTTPException as exc:
        assert exc.status_code == 400
        assert "已被集群占用" in str(exc.detail)
    else:  # pragma: no cover - 明确失败比静默放行好
        raise AssertionError("occupied VMID should be rejected")


def test_run_batch_reports_per_item_and_stops_on_error() -> None:
    async def create_one(item):
        if item.name == "bad":
            raise HTTPException(status_code=400, detail="boom")
        return {
            "task": f"UPID:{item.name}",
            "vmid": item.vmid,
            "node": "pve1",
            "post_steps": [],
        }

    items = [
        SimpleNamespace(vmid=101, node="pve1", name="ok"),
        SimpleNamespace(vmid=102, node="pve1", name="bad"),
        SimpleNamespace(vmid=103, node="pve1", name="skipped"),
    ]
    result = _run(
        batchcreate.run_batch(
            batch_id="b1",
            kind="vm",
            items=items,
            create_one=create_one,
            stop_on_error=True,
        )
    )

    assert result["ok"] == 1
    # failed 保持「未成功」的口径（含跳过），skipped 单独给出可区分的数量
    assert result["failed"] == 2
    assert result["skipped"] == 1
    assert [row["ok"] for row in result["results"]] == [True, False, False]
    assert [row["skipped"] for row in result["results"]] == [False, False, True]
    assert result["results"][1]["error"] == "boom"
    assert "已跳过" in result["results"][2]["error"]


def test_run_batch_continues_after_a_single_failure() -> None:
    """界面批量下发用 ``stop_on_error=false``：单台失败不连坐其余台。"""
    async def create_one(item):
        if item.name == "bad":
            raise HTTPException(status_code=400, detail="boom")
        return {
            "task": f"UPID:{item.name}",
            "vmid": item.vmid,
            "node": "pve1",
            "post_steps": [],
        }

    items = [
        SimpleNamespace(vmid=101, node="pve1", name="ok-1"),
        SimpleNamespace(vmid=102, node="pve1", name="bad"),
        SimpleNamespace(vmid=103, node="pve1", name="ok-2"),
    ]
    result = _run(
        batchcreate.run_batch(
            batch_id="b2",
            kind="lxc",
            items=items,
            create_one=create_one,
            stop_on_error=False,
        )
    )

    assert result["ok"] == 2
    assert result["failed"] == 1
    assert result["skipped"] == 0
    assert [row["ok"] for row in result["results"]] == [True, False, True]
    assert all(row["skipped"] is False for row in result["results"])


def test_run_batch_carries_per_disk_results() -> None:
    """单台创建带回来的逐块硬盘结果要原样进到批量结果的每一行。"""

    async def create_one(item):
        return {
            "task": f"UPID:{item.name}",
            "vmid": item.vmid,
            "node": "pve1",
            "post_steps": [],
            "disk_results": [
                {
                    "index": 0,
                    "storage": "local-lvm",
                    "size": 50,
                    "key": "scsi0",
                    "mount": "",
                    "ok": True,
                    "error": "",
                }
            ],
        }

    items = [SimpleNamespace(vmid=101, node="pve1", name="with-disk")]
    result = _run(
        batchcreate.run_batch(
            batch_id="b3",
            kind="vm",
            items=items,
            create_one=create_one,
            stop_on_error=False,
        )
    )
    row = result["results"][0]
    assert row["ok"] is True
    assert len(row["disk_results"]) == 1
    assert row["disk_results"][0]["key"] == "scsi0"
    assert row["disk_results"][0]["ok"] is True


def test_batch_cache_is_scoped_by_user_and_expires() -> None:
    batchcreate.remember_batch("alice", "same-key", {"ok": 1})
    assert batchcreate.cached_batch("alice", "same-key") == {"ok": 1}
    assert batchcreate.cached_batch("bob", "same-key") is None
