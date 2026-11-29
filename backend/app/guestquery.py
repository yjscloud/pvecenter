"""客户机列表的服务端筛选与排序（``/api/vms`` 与 ``/api/lxc`` 共用）。

为什么单独一个模块：两个列表接口各自把行拼出来之后，**口径必须完全一致** ——
同一个搜索词、同一个状态筛选，在虚拟机页与容器页得到的结果规则不能两样，否则
「我的机器在哪」这类问题会变成猜谜。这里只做纯函数，不碰数据库、不碰 PVE。

筛选顺序与前端原有语义保持一致：

* ``status``：``running`` / ``stopped`` / ``paused`` / ``template``，逗号分隔多选；
  ``stopped`` 同时接受 ``unknown``（PVE 刚重启、读不到状态时的历史口径）。
* ``include_templates``：默认 true；列表页传 false 时隐藏模板（模板有单独入口）。
* ``tag``：逗号分隔，全部命中才算匹配；大小写不敏感。
* ``q``：空格分词、按「与」处理；匹配名称 / VMID / 节点 / IP / 标签 / 来源 PVE /
  池 / 归属人 / 来源模板名 / 系统类型。与前端搜索框的语义一致。
* ``owner``：用户名精确匹配；``unowned`` 表示没有归属行（管理员才看得到这个维度）。
* ``refs``：``连接:节点/VMID`` 的集合，用于「只看收藏」等按行的白名单。

排序键固定映射到一组可比较的值，且**永远追加 ``(连接, 节点, VMID)`` 作为次级键**：
分页要求同一个请求序列每次切出来的顺序完全一致，否则会出现「第 2 页重复第 1 页
最后一行」这种难查的错位。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

#: 排序键 -> 取值函数。取不到的值用「最小」占位，避免 None 与数字比较时报错。
_SORT_KEYS = {
    "name": lambda row: str(row.get("name") or "").lower(),
    "vmid": lambda row: int(row.get("vmid") or 0),
    "node": lambda row: str(row.get("node") or ""),
    "status": lambda row: str(row.get("status") or ""),
    "cpu": lambda row: float(row.get("cpu") or 0.0),
    "mem": lambda row: int(row.get("mem") or 0),
    "uptime": lambda row: int(row.get("uptime") or 0),
    "created": lambda row: int(row.get("created") or 0),
    "connection": lambda row: str(row.get("connection_name") or row.get("connection_id") or ""),
    "ip": lambda row: str(row.get("ip") or ""),
    "disk": lambda row: int(row.get("maxdisk") or row.get("disk") or 0),
    "owner": lambda row: str(row.get("owner") or ""),
    "network": lambda row: str(row.get("ip_pool_name") or ""),
    "source": lambda row: str((row.get("source_template") or {}).get("name") or ""),
}


def row_key(row: Dict[str, Any]) -> str:
    """列表行的稳定标识：``连接:节点/VMID``（与前端 rowKeyOf 同一拼法）。"""
    return (
        f"{row.get('connection_id') or ''}:"
        f"{row.get('node') or ''}/{row.get('vmid') or ''}"
    )


def _status_matches(row: Dict[str, Any], wanted: str) -> bool:
    if wanted == "template":
        return bool(row.get("template"))
    status = str(row.get("status") or "").lower()
    if wanted == "stopped":
        # unknown = 读不到状态（PVE 刚重启 / 节点离线）。前端一直把它算作
        # 「已停止」，服务端筛选不能在这里改口径，否则同一个筛选两边结果不同。
        return status in ("stopped", "unknown")
    return status == wanted


def _haystack(row: Dict[str, Any]) -> str:
    source = row.get("source_template") or {}
    parts: List[Any] = [
        row.get("name"),
        row.get("vmid"),
        row.get("node"),
        row.get("ip"),
        row.get("manual_ip"),
        row.get("tags"),
        row.get("connection_name"),
        row.get("pool"),
        row.get("ip_pool_name"),
        row.get("owner"),
        row.get("ostype"),
        source.get("name") if isinstance(source, dict) else "",
    ]
    return " ".join(str(part) for part in parts if part).lower()


def filter_rows(
    rows: Iterable[Dict[str, Any]],
    *,
    status: str = "",
    tag: str = "",
    q: str = "",
    owner: str = "",
    refs: Optional[Sequence[str]] = None,
    include_templates: bool = True,
) -> List[Dict[str, Any]]:
    """按查询参数裁剪行；所有条件之间是「与」关系。"""
    statuses = [item.strip().lower() for item in (status or "").split(",") if item.strip()]
    tags = [item.strip().lower() for item in (tag or "").split(",") if item.strip()]
    tokens = [item for item in (q or "").strip().lower().split() if item]
    owner_wanted = (owner or "").strip()
    wanted_refs: Optional[Set[str]] = (
        {str(ref) for ref in refs} if refs is not None else None
    )

    out: List[Dict[str, Any]] = []
    for row in rows:
        if not include_templates and row.get("template") and "template" not in statuses:
            continue
        if statuses and not any(_status_matches(row, item) for item in statuses):
            continue
        if tags:
            row_tags = {
                part.strip().lower()
                for part in str(row.get("tags") or "").split(",")
                if part.strip()
            }
            if not all(item in row_tags for item in tags):
                continue
        if owner_wanted:
            if owner_wanted.lower() == "unowned":
                if row.get("owner"):
                    continue
            elif str(row.get("owner") or "").lower() != owner_wanted.lower():
                continue
        if wanted_refs is not None and row_key(row) not in wanted_refs:
            continue
        if tokens and not all(token in _haystack(row) for token in tokens):
            continue
        out.append(row)
    return out


def sort_rows(
    rows: List[Dict[str, Any]],
    *,
    sort: str = "",
    order: str = "asc",
    pins: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """排序；``pins`` 里的行按给定顺序置顶，其余按主键排序。

    置顶与「点表头」是两回事：置顶顺序由用户建立的先后决定，不能被排序方向
    打散。这也是前端原来的行为，服务端分页后必须原样保留，否则收藏的机器
    翻页就消失了。
    """
    key_name = (sort or "").strip().lower()
    getter = _SORT_KEYS.get(key_name)
    descending = (order or "asc").strip().lower() == "desc"

    def tiebreak(row: Dict[str, Any]) -> tuple:
        return (
            str(row.get("connection_id") or ""),
            str(row.get("node") or ""),
            int(row.get("vmid") or 0),
        )

    def ordered(values: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # 先按稳定键排一次，再按主键做**稳定**排序：反向时不把次级键一起倒过来，
        # 否则同一名称的两台机器在第 2 页会与第 1 页顺序不同。
        prepared = sorted(values, key=tiebreak)
        if getter is None:
            return prepared
        return sorted(prepared, key=getter, reverse=descending)

    if not pins:
        return ordered(rows)

    by_key = {row_key(row): row for row in rows}
    pinned: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for ref in pins:
        hit = by_key.get(str(ref))
        if hit is not None and str(ref) not in seen:
            pinned.append(hit)
            seen.add(str(ref))
    if not pinned:
        return ordered(rows)
    rest = [row for row in rows if row_key(row) not in seen]
    return pinned + ordered(rest)
