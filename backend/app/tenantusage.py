"""租户用量看板（P2-5）：总量 → 组 → 人三级下钻。

**数据源不另算一套**：每人一行直接复用 ``quota.overview()`` —— 它已经按归属把
PVE 读数分桶、并按「用户 → 组 → 租户 → 角色」合成生效额度。这里只做两件事：

1. 按租户 / 组把同一份读数**加总**（一台机器只有一个归属人，所以按人相加不会
   重复计数）；
2. 把主 IP 数从 ``guest_ip`` 快照里按人分桶（``quota.ip_usage_by_owner``）。

额度页与用量页必须给出同一个数字，否则「谁说的对」会变成新问题。唯一的例外是
**组用量**：一个人在多个组里时，他的机器会同时算进每个组 —— 组是「共享上限」
的视角，不是互斥分桶，界面文案要写清这一点。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List

from . import mailer, quota, tenants, usergroups

#: 看板上的数量维度（与额度页的读数同名同单位）。
NUMERIC_FIELDS = (
    "guests",
    "vms",
    "cts",
    "cores",
    "memory_mb",
    "disk_gb",
    "ip",
)


def _blank() -> Dict[str, int]:
    return {field: 0 for field in NUMERIC_FIELDS}


def _add(bucket: Dict[str, int], row: Dict[str, int]) -> Dict[str, int]:
    for field in NUMERIC_FIELDS:
        bucket[field] = int(bucket.get(field) or 0) + int(row.get(field) or 0)
    return bucket


def _user_usage(entry: Dict[str, Any], ip_count: int) -> Dict[str, int]:
    """把 ``quota.overview()`` 的一行摊成看板的一行。"""
    usage = entry.get("usage") or {}
    vm = usage.get("vm") or {}
    ct = usage.get("ct") or {}
    vms = int(vm.get("count") or 0)
    cts = int(ct.get("count") or 0)
    return {
        "guests": vms + cts,
        "vms": vms,
        "cts": cts,
        "cores": int(vm.get("cores") or 0) + int(ct.get("cores") or 0),
        "memory_mb": int(vm.get("memory_mb") or 0) + int(ct.get("memory_mb") or 0),
        "disk_gb": int(vm.get("disk_gb") or 0) + int(ct.get("disk_gb") or 0),
        "ip": int(ip_count or 0),
    }


async def dashboard(tenant_id: str, group_id: str = "") -> Dict[str, Any]:
    """租户用量（可选只看某个组）。

    ``group_id`` 非空时只统计该组成员；返回值里的 ``groups`` / ``users`` 仍然
    是完整的，方便界面切换时不用重新拉一遍。租户不存在由调用方先校验。
    """
    tid = tenants.normalise_id(tenant_id)
    name = ""
    status = ""
    row = await tenants.get_tenant(tid)
    if row is not None:
        name = str(row.get("name") or "")
        status = str(row.get("status") or "")

    overview = await quota.overview()
    ip_by_user = await quota.ip_usage_by_owner()
    all_groups = await usergroups.list_groups(tid)
    groups_by_id = {str(item.get("id") or ""): item for item in all_groups}
    memberships = await usergroups.all_memberships()

    users: List[Dict[str, Any]] = []
    for entry in overview.get("users") or []:
        if str(entry.get("tenant") or "") != tid:
            continue
        username = str(entry.get("username") or "")
        group_ids = memberships.get(username) or []
        users.append(
            {
                "username": username,
                "role": entry.get("role") or "",
                "user_groups": group_ids,
                "group_names": [
                    str(groups_by_id[gid].get("name") or gid)
                    for gid in group_ids
                    if gid in groups_by_id
                ],
                "usage": _user_usage(entry, ip_by_user.get(username, 0)),
                "limits": entry.get("limits") or {},
                "remaining": entry.get("remaining") or {},
            }
        )

    # 组用量：按成员相加。一人多组会重复计入，这是「共享上限」视角的固有语义。
    groups: List[Dict[str, Any]] = []
    for item in all_groups:
        gid = str(item.get("id") or "")
        bucket = _blank()
        count = 0
        for user in users:
            if gid in (user["user_groups"] or []):
                _add(bucket, user["usage"])
                count += 1
        groups.append(
            {
                "id": gid,
                "name": str(item.get("name") or gid),
                "member_count": count,
                "usage": bucket,
            }
        )

    selected = users
    if group_id:
        selected = [user for user in users if group_id in (user["user_groups"] or [])]

    totals = _blank()
    for user in selected:
        _add(totals, user["usage"])

    return {
        "tenant": {"id": tid, "name": name, "status": status},
        "group": group_id or "",
        "totals": totals,
        "groups": groups,
        "users": selected,
        "error": str(overview.get("error") or ""),
        "generated_at": int(time.time()),
    }


def render_report(
    data: Dict[str, Any], period: str, limit_users: int = 10
) -> Dict[str, str]:
    """把看板数据渲染成一份可邮件投递的报表（subject / body / html）。

    只放**总量 + 组汇总 + 用量最高的若干人**：报表是「一眼看趋势」的，完整
    明细在面板里看；把 300 个用户全塞进邮件正文只会让它进垃圾箱。
    """
    tenant = data.get("tenant") or {}
    label = str(tenant.get("name") or tenant.get("id") or "")
    scope = str(data.get("group") or "")
    period_label = "周报" if period == "weekly" else "月报"
    stamp = time.strftime("%Y-%m-%d", time.localtime(int(data.get("generated_at") or time.time())))
    subject = f"[pvecenter] {label} 租户用量{period_label}（{stamp}）"
    if scope:
        subject += f" · 组 {scope}"

    totals = data.get("totals") or {}
    lines: List[str] = [
        f"统计范围：{label}" + (f" / 组 {scope}" if scope else " / 全部成员"),
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(int(data.get('generated_at') or time.time())))}",
        "",
        "总量：",
        f"  客户机 {int(totals.get('guests') or 0)} 台（虚拟机 {int(totals.get('vms') or 0)} / 容器 {int(totals.get('cts') or 0)}）",
        f"  CPU {int(totals.get('cores') or 0)} 核 · 内存 {int(totals.get('memory_mb') or 0)} MB · 磁盘 {int(totals.get('disk_gb') or 0)} GB · 主 IP {int(totals.get('ip') or 0)} 个",
    ]

    groups = data.get("groups") or []
    if groups:
        lines.extend(["", "按组："])
        for item in groups:
            usage = item.get("usage") or {}
            lines.append(
                f"  {item.get('name')}（{int(item.get('member_count') or 0)} 人）："
                f"{int(usage.get('guests') or 0)} 台 / "
                f"{int(usage.get('cores') or 0)} 核 / "
                f"{int(usage.get('memory_mb') or 0)} MB / "
                f"{int(usage.get('disk_gb') or 0)} GB"
            )

    users = sorted(
        data.get("users") or [],
        key=lambda item: (-int((item.get("usage") or {}).get("guests") or 0), str(item.get("username") or "")),
    )
    top = users[:limit_users]
    if top:
        lines.extend(["", f"用量最高的 {len(top)} 人："])
        for item in top:
            usage = item.get("usage") or {}
            lines.append(
                f"  {item.get('username')}：{int(usage.get('guests') or 0)} 台 / "
                f"{int(usage.get('cores') or 0)} 核 / "
                f"{int(usage.get('memory_mb') or 0)} MB / "
                f"{int(usage.get('disk_gb') or 0)} GB / "
                f"IP {int(usage.get('ip') or 0)}"
            )

    if data.get("error"):
        lines.extend(
            [
                "",
                f"注意：本轮读数不完整（{data.get('error')}），用量可能偏小。",
            ]
        )
    lines.extend(["", "—— 这是一封自动发送的周期报表，可在面板「租户 → 用量」里退订。"])

    body = "\n".join(lines)
    # HTML 用同一份行；wrap_html 会把空行渲染成段间距，手机端也能读
    html = mailer.wrap_html(
        subject,
        lines,
        "由 pvecenter 自动发送；可在「租户 → 用量 → 报表订阅」里退订。",
    )
    return {"subject": subject, "body": body, "html": html}
