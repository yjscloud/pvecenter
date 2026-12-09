"""模板上下架（面板侧可见性）。

「下线」是**面板侧的黑名单**，不写回 PVE，也不删除模板：

* 没有记录 = 上线，所有用户都能看到、都能用；
* 有一条 ``hidden=1`` 的记录 = 普通用户在创建向导 / 快速部署里看不到，
  直接调创建 / 克隆接口也会被拒绝；
* 拥有 ``template.manage`` 的管理员不受限制：列表里仍能看到（带 ``hidden``
  标记），创建时仍能选择。

身份键与 ``quick_templates`` 保持同一口径：

* 模板机（qemu / lxc 的 ``vmid``）：``connection_id + node + vmid``；
* 容器系统模板文件（vztmpl 的 ``volid``）：``connection_id + node + volid``。
  ``node`` 为空表示共享存储 —— 同一份文件在集群任意节点都算同一张，匹配时
  按通配处理，避免每个节点各下线一次。

名称不参与匹配：同名但 VMID 不同的模板是两张不同的镜像，不能互相点亮。
``name`` / ``ostype`` 只是保存时的快照，用于模板页展示和「VMID 被回收后
疑似换了一张模板」的提示。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import database, security

logger = logging.getLogger(__name__)

KIND_QEMU = "qemu"
KIND_LXC = "lxc"
KINDS = (KIND_QEMU, KIND_LXC)

_MAX_TEXT = 255
_MAX_REASON = 255

#: 保存时最多接受多少条（模板页一次批量上下线足够用；防止误操作把整库写进来）。
MAX_ENTRIES = 500


def _text(value: Any, limit: int = _MAX_TEXT) -> str:
    return str(value or "").strip()[:limit]


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def normalise_kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in KINDS else KIND_QEMU


def normalise_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """把客户端提交的一条记录归一成可落库的形状；坏条目返回 None。

    ``shared`` 为真时把 ``node`` 清空：共享存储上的同一个 volid 从哪个节点看
    都是同一份，按节点各存一行会让「在 A 节点下线、B 节点仍能看到」。
    """
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    elif hasattr(raw, "dict"):
        raw = raw.dict()
    if not isinstance(raw, dict):
        return None

    kind = normalise_kind(raw.get("guest_type"))
    connection_id = _text(raw.get("connection_id"))
    node = _text(raw.get("node"))
    vmid = _positive_int(raw.get("vmid"))
    volid = _text(raw.get("volid"))
    if kind == KIND_QEMU and not vmid:
        return None
    if kind == KIND_LXC and not vmid and not volid:
        return None
    if kind == KIND_LXC and volid and bool(raw.get("shared")):
        node = ""

    return {
        "connection_id": connection_id,
        "guest_type": kind,
        "node": node,
        "vmid": vmid,
        "volid": volid,
        "name": _text(raw.get("name")),
        "ostype": _text(raw.get("ostype")),
        "hidden": bool(raw.get("hidden", True)),
    }


def entry_identity(entry: Dict[str, Any]) -> Tuple[str, str, int, str]:
    return (
        str(entry.get("connection_id") or ""),
        str(entry.get("node") or ""),
        _positive_int(entry.get("vmid")),
        str(entry.get("volid") or ""),
    )


class HiddenIndex:
    """一次请求内的下线集合。

    ``machines`` 按 ``connection_id + node + vmid`` 精确匹配；
    ``files`` 按 ``connection_id + volid`` 匹配，节点为空表示共享存储通配。
    """

    __slots__ = ("machines", "files")

    def __init__(self) -> None:
        self.machines: Set[Tuple[str, str, int]] = set()
        #: (connection_id, volid) -> {node, ...}；空字符串表示通配
        self.files: Dict[Tuple[str, str], Set[str]] = {}

    def add_machine(self, connection_id: str, node: str, vmid: int) -> None:
        if vmid:
            self.machines.add((connection_id, node, vmid))

    def add_file(self, connection_id: str, node: str, volid: str) -> None:
        if not volid:
            return
        self.files.setdefault((connection_id, volid), set()).add(node)

    def machine_hidden(self, connection_id: str, node: str, vmid: int) -> bool:
        return bool(vmid) and (connection_id, node, vmid) in self.machines

    def file_hidden(self, connection_id: str, node: str, volid: str) -> bool:
        nodes = self.files.get((connection_id, volid))
        if not nodes:
            return False
        return "" in nodes or node in nodes

    def item_hidden(self, item: Dict[str, Any]) -> bool:
        """按条目自身字段判断：有 vmid 走模板机身份，否则走文件身份。"""
        connection_id = str(item.get("connection_id") or "")
        node = str(item.get("node") or "")
        vmid = _positive_int(item.get("vmid"))
        if vmid:
            return self.machine_hidden(connection_id, node, vmid)
        volid = str(item.get("volid") or "")
        return self.file_hidden(connection_id, node, volid)

    def __bool__(self) -> bool:
        return bool(self.machines or self.files)


def _row_to_entry(row: database.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"] or 0),
        "connection_id": str(row["connection_id"] or ""),
        "guest_type": str(row["guest_type"] or KIND_QEMU),
        "node": str(row["node"] or ""),
        "vmid": int(row["vmid"] or 0),
        "volid": str(row["volid"] or ""),
        "name": str(row["name"] or ""),
        "ostype": str(row["ostype"] or ""),
        "hidden": bool(row["hidden"]),
        "reason": str(row["reason"] or ""),
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": float(row["updated_at"] or 0),
    }


async def list_entries(
    guest_type: Optional[str] = None,
    *,
    connection_ids: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """列出已下线记录（供模板页标记与失效清理）。"""
    sql = (
        "SELECT id, connection_id, guest_type, node, vmid, volid, name, ostype,"
        " hidden, reason, updated_by, updated_at FROM template_visibility"
        " WHERE hidden = 1"
    )
    params: List[Any] = []
    if guest_type in KINDS:
        sql += " AND guest_type = ?"
        params.append(guest_type)
    if connection_ids:
        marks = ", ".join("?" for _ in connection_ids)
        sql += f" AND connection_id IN ({marks})"
        params.extend(str(item or "") for item in connection_ids)
    sql += " ORDER BY updated_at DESC, id DESC"

    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [_row_to_entry(row) for row in rows]


async def load_index(
    guest_type: Optional[str] = None,
    *,
    connection_ids: Optional[Sequence[str]] = None,
) -> HiddenIndex:
    """读取下线集合并构建匹配索引。

    读路径对数据库故障**失败开放**：模板页 / 创建向导不能因为可见性表读不到
    就整页报错；这时按「没有下线记录」处理，行为退回升级前。写路径
    （:func:`set_entries`）不吞异常 —— 管理员点了下线却没落库必须让他知道。
    """
    index = HiddenIndex()
    try:
        entries = await list_entries(guest_type, connection_ids=connection_ids)
    except Exception:  # noqa: BLE001 - 读路径失败开放，见 docstring
        logger.warning("读取模板下线记录失败，本次按全部可见处理", exc_info=True)
        return index
    for entry in entries:
        if entry["vmid"]:
            index.add_machine(entry["connection_id"], entry["node"], entry["vmid"])
        else:
            index.add_file(entry["connection_id"], entry["node"], entry["volid"])
    return index


async def annotate(rows: Iterable[Dict[str, Any]], index: HiddenIndex) -> List[Dict[str, Any]]:
    """给每条记录补 ``hidden`` 字段（原地修改并返回同一批对象）。"""
    result: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row["hidden"] = index.item_hidden(row)
        result.append(row)
    return result


def visible(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [row for row in rows if not row.get("hidden")]


async def apply(
    rows: Iterable[Dict[str, Any]],
    *,
    include_hidden: bool,
    guest_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """补 ``hidden`` 标记并过滤。

    默认请求只过滤、不改变响应形状：已下线项被移除，其余行不带 ``hidden``
    字段。管理员显式请求全量时才补 ``hidden``，前端据此显示提示。
    """
    index = await load_index(guest_type)
    annotated = await annotate(rows, index)
    if include_hidden:
        return annotated
    return [
        {key: value for key, value in row.items() if key != "hidden"}
        for row in annotated
        if not row.get("hidden")
    ]


async def is_hidden(
    *,
    connection_id: str,
    node: str = "",
    vmid: int = 0,
    volid: str = "",
) -> bool:
    """单条判定（创建 / 克隆入口用）。

    读不到下线记录时按「未下线」放行：真正的鉴权 / 额度 / PVE 调用都在后面，
    不会因为这张表暂时读不到就把所有创建都挡死。
    """
    try:
        index = await load_index()
    except Exception:  # noqa: BLE001 - load_index 已处理；这里再兜一层
        logger.warning("读取模板下线记录失败，本次按未下线处理", exc_info=True)
        return False
    if vmid:
        return index.machine_hidden(str(connection_id or ""), str(node or ""), int(vmid))
    return index.file_hidden(str(connection_id or ""), str(node or ""), str(volid or ""))


async def set_entries(
    entries: Iterable[Any],
    *,
    reason: str = "",
    updated_by: str = "",
) -> List[Dict[str, Any]]:
    """逐条上线 / 下线，返回真正落库的已下线条目。

    ``hidden=False`` 不是写一行 ``hidden=0``，而是**删掉记录**：表里只保留
    「已下线」，没有记录就是上线，查询路径上少一个条件。
    """
    now = time.time()
    saved: List[Dict[str, Any]] = []
    normalised = [
        item for item in (normalise_entry(raw) for raw in entries) if item is not None
    ][:MAX_ENTRIES]
    if not normalised:
        return saved

    async with database.connect() as db:
        for entry in normalised:
            identity = entry_identity(entry)
            if entry["hidden"]:
                await db.execute(
                    database.upsert_sql(
                        "template_visibility",
                        [
                            "connection_id",
                            "guest_type",
                            "node",
                            "vmid",
                            "volid",
                            "name",
                            "ostype",
                            "hidden",
                            "reason",
                            "updated_by",
                            "updated_at",
                        ],
                        ["connection_id", "node", "vmid", "volid"],
                        [
                            "guest_type",
                            "name",
                            "ostype",
                            "hidden",
                            "reason",
                            "updated_by",
                            "updated_at",
                        ],
                    ),
                    (
                        entry["connection_id"],
                        entry["guest_type"],
                        entry["node"],
                        entry["vmid"],
                        entry["volid"],
                        entry["name"],
                        entry["ostype"],
                        1,
                        _text(reason, _MAX_REASON),
                        _text(updated_by, 64),
                        now,
                    ),
                )
                saved.append({**entry, "hidden": True})
            else:
                await db.execute(
                    "DELETE FROM template_visibility WHERE connection_id = ?"
                    " AND node = ? AND vmid = ? AND volid = ?",
                    identity,
                )
        await db.commit()
    return saved


def can_bypass(user: Optional[Dict[str, Any]]) -> bool:
    """管理员判据：拥有模板管理权限即可越过「已下线」限制。"""
    return bool(user) and security.has_user_permission(user, "template.manage")
