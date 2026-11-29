"""租户额度申请（P2-2）。

用户提申请 → 租户管理员审批 → 通过后写 `scope_quota`；超管始终可审批
（租户管理员停用 / 离职时，申请不会卡死）。整条链路进审计。
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

from . import database, quota, store

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED)

#: 申请的两种表达方式。``delta`` 是普通用户界面默认的「再加多少」；``absolute``
#: 是旧接口的「整份目标值」，保留给兼容路径与历史数据。
MODE_DELTA = "delta"
MODE_ABSOLUTE = "absolute"
MODES = (MODE_DELTA, MODE_ABSOLUTE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_requests (
    id          VARCHAR(32)  NOT NULL,
    username    VARCHAR(64)  NOT NULL,
    tenant_id   VARCHAR(32)  NOT NULL DEFAULT 'default',
    quota       TEXT         NOT NULL,
    reason      VARCHAR(500) NOT NULL DEFAULT '',
    status      VARCHAR(16)  NOT NULL DEFAULT 'pending',
    created     BIGINT       NOT NULL DEFAULT 0,
    decided     BIGINT       NOT NULL DEFAULT 0,
    decided_by  VARCHAR(64)  NOT NULL DEFAULT '',
    note        VARCHAR(500) NOT NULL DEFAULT '',
    mode        VARCHAR(16)  NOT NULL DEFAULT 'absolute',
    delta       TEXT         NULL,
    base        TEXT         NULL,
    result      TEXT         NULL,
    PRIMARY KEY (id),
    KEY idx_quota_req_tenant (tenant_id, status, created)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        # 老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加列。
        await database.add_columns(
            db,
            "quota_requests",
            (
                (
                    "mode",
                    "ALTER TABLE quota_requests ADD COLUMN `mode`"
                    " VARCHAR(16) NOT NULL DEFAULT 'absolute'",
                ),
                (
                    "delta",
                    "ALTER TABLE quota_requests ADD COLUMN `delta` TEXT NULL",
                ),
                (
                    "base",
                    "ALTER TABLE quota_requests ADD COLUMN `base` TEXT NULL",
                ),
                (
                    "result",
                    "ALTER TABLE quota_requests ADD COLUMN `result` TEXT NULL",
                ),
            ),
        )
        await db.commit()


def _json_or_none(raw: Any) -> Any:
    """把库里的一列 JSON 文本读回对象；坏值当没有，不让一条脏数据打挂列表。"""
    if raw is None or raw == "":
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _row(row: Any) -> Dict[str, Any]:
    data = dict(row)
    try:
        data["quota"] = json.loads(data.get("quota") or "{}")
    except (TypeError, ValueError):
        data["quota"] = {}
    data["mode"] = str(data.get("mode") or MODE_ABSOLUTE)
    for key in ("delta", "base", "result"):
        data[key] = _json_or_none(data.get(key))
    return data


async def create(
    username: str,
    tenant_id: str,
    limits: Dict[str, Any],
    reason: str = "",
    *,
    mode: str = MODE_ABSOLUTE,
    delta: Optional[Dict[str, Any]] = None,
    base: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """落一条申请。

    ``limits`` 永远是「审批通过后会写进去的那份目标额度」：增量申请的预览目标
    也放在这里，旧读者（列表、通知、跳转）不需要理解 ``delta`` 也不会看到空白。
    ``delta`` / ``base`` 只在增量模式下有值，用来在审批时按最新额度重算。
    """
    now = int(time.time())
    req_id = secrets.token_hex(8)
    async with database.connect() as db:
        await db.execute(
            "INSERT INTO quota_requests"
            " (id, username, tenant_id, quota, reason, status, created,"
            "  mode, delta, base)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                req_id,
                str(username),
                str(tenant_id or "default"),
                json.dumps(limits, ensure_ascii=False),
                str(reason or "")[:500],
                STATUS_PENDING,
                now,
                mode if mode in MODES else MODE_ABSOLUTE,
                (
                    json.dumps(delta, ensure_ascii=False)
                    if delta is not None
                    else None
                ),
                json.dumps(base, ensure_ascii=False) if base is not None else None,
            ),
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT * FROM quota_requests WHERE id = ?", (req_id,)
        )
        row = await cursor.fetchone()
    return _row(row) if row else {}


async def list_requests(
    *,
    tenant_id: Optional[str] = None,
    username: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    where: List[str] = []
    params: List[Any] = []
    if tenant_id:
        where.append("tenant_id = ?")
        params.append(str(tenant_id))
    if username:
        where.append("username = ?")
        params.append(str(username))
    if status in STATUSES:
        where.append("status = ?")
        params.append(status)
    sql = "SELECT * FROM quota_requests"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created DESC LIMIT ?"
    params.append(max(1, min(200, int(limit or 100))))
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [_row(row) for row in rows]


async def get(req_id: str) -> Optional[Dict[str, Any]]:
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT * FROM quota_requests WHERE id = ?", (str(req_id),)
        )
        row = await cursor.fetchone()
    return _row(row) if row else None


async def _target_limits(
    row: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """审批通过时要写入的那份绝对值，以及实际采用的基准。

    * 绝对值申请：申请里写的就是目标，原样整份覆盖（历史行为），基准为空。
    * 增量申请：以**审批这一刻**的生效额度为基准再叠加。不能在提交时就把预览
      目标写死 —— 提交到审批之间管理员可能刚调过租户 / 组额度，按旧基准覆盖
      会把中间那次调整悄悄抹掉。基准一并返回，审批时覆盖掉提交时的快照，
      这样历史里的「5 → 7」永远是那次审批真实依据的那条线。
    """
    if row.get("mode") != MODE_DELTA:
        raw = row.get("quota") or None
        return (quota.normalise_limits(raw) if raw is not None else None), None

    username = str(row.get("username") or "")
    account = await store.get_user(username) or {}
    base, _source = await quota.effective_limits(
        username,
        str(account.get("role") or ""),
        str(row.get("tenant_id") or ""),
    )
    target, applied, ignored = quota.add_delta(base, row.get("delta") or {})
    if ignored:
        logger.info(
            "额度申请 %s 的部分增量项在审批时已不受限，按「仍不受限」处理：%s",
            row.get("id"),
            ignored,
        )
    if not applied:
        logger.warning(
            "额度申请 %s 审批时没有任何可叠加的增量项（基准已全部不受限？）",
            row.get("id"),
        )
    return target, base


async def decide(
    req_id: str,
    *,
    approver: str,
    approve: bool,
    note: str = "",
) -> Optional[Dict[str, Any]]:
    """把 pending 改成终态；已处理过返回 ``None``（幂等，不重复应用额度）。

    **额度和状态必须同生共死**：先把状态改成 approved、再去写 ``scope_quota``，
    中间任何一步失败都会留下「审批已通过、额度没生效」的死单 —— 申请人重提会被
    当成重复，审批人再批会撞 409，只能手工改库。所以写额度抛错时把状态退回
    pending，让这次审批失败、可以原样重试；额度写入本身是幂等的（整份覆盖），
    重试不会叠加。

    增量申请在改状态之前先按当前生效额度算出目标，并把最终目标写进 ``result``：
    审批人看到的预览与真正生效的值可能因为中间有人调额度而不同，``result`` 是
    唯一可信的「批完到底是多少」。
    """
    row = await get(req_id)
    if row is None or row.get("status") != STATUS_PENDING:
        return None

    target: Optional[Dict[str, Any]] = None
    decided_base: Optional[Dict[str, Any]] = None
    if approve:
        target, decided_base = await _target_limits(row)

    now = int(time.time())
    status = STATUS_APPROVED if approve else STATUS_REJECTED
    async with database.connect() as db:
        cursor = await db.execute(
            "UPDATE quota_requests SET status = ?, decided = ?, decided_by = ?,"
            " note = ?, `result` = ?, `base` = COALESCE(?, `base`)"
            " WHERE id = ? AND status = ?",
            (
                status,
                now,
                str(approver),
                str(note or "")[:500],
                json.dumps(target, ensure_ascii=False) if target is not None else None,
                (
                    json.dumps(decided_base, ensure_ascii=False)
                    if decided_base is not None
                    else None
                ),
                str(req_id),
                STATUS_PENDING,
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            await db.commit()
            return None
        await db.commit()
    row = await get(req_id)
    if row and approve and target is not None:
        try:
            await quota.set_user_limits(
                str(row.get("username") or ""),
                target,
                actor=f"quota-request:{approver}",
            )
        except Exception:
            logger.exception(
                "额度申请 %s 已标记通过但写入额度失败，状态退回 pending", req_id
            )
            await _revert_to_pending(req_id, status)
            raise
    return row


async def _revert_to_pending(req_id: str, current_status: str) -> None:
    """审批失败时把申请退回 pending，保证还能重试。"""
    try:
        async with database.connect() as db:
            await db.execute(
                "UPDATE quota_requests SET status = ?, decided = 0,"
                " decided_by = '', note = '', `result` = NULL"
                " WHERE id = ? AND status = ?",
                (STATUS_PENDING, str(req_id), str(current_status)),
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - 回滚失败只能记日志，别再盖掉原始异常
        logger.exception("额度申请 %s 回滚 pending 失败，需要人工处理", req_id)
