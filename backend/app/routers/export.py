"""数据导出：审计日志 / 任务队列 / 资产清单 / 告警历史导成 CSV 附件。

设计要点
--------
* **服务端流式**：直接吐 ``StreamingResponse``，不受分页限制，覆盖全量数据。
  合规归档要的是「这张表里的全部记录」，前端那 50 条一页的导出没有意义。
* **筛选条件与列表页一致**：每个导出接口都接受和对应列表接口相同的查询参数，
  界面上筛出什么，导出就是什么。逐个接口共用同一份 WHERE 构造（审计用
  ``store.audit_filters``），避免两边慢慢分叉。
* **归属隔离同样生效**：任务 / 资产 / 告警导出沿用各自列表接口的可见范围
  （管理员看全部，普通用户只看自己的），否则导出会成为一个绕过隔离的后门。
* **导出行为本身入审计**：导出等于把一批敏感数据带走，属于必须留痕的读取。
  记 ``*.export`` 动作并带上行数，方便事后回答「谁在什么时候导走了多少条」。
"""
from __future__ import annotations

import time
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, field_validator

from .. import aiaudit, alerting, exporting, guestquery, i18n, ownership, security, store, task_scope
from ..formatters import normalize_task
from ..pve import (
    ProxmoxError,
    collection_targets,
    connection_label,
    get_client,
    requested_connection,
    reset_request_connection,
    set_request_connection,
)
from . import vms as vms_router

router = APIRouter(prefix="/api/export", tags=["export"])

# 导出时每台 PVE 最多取多少条任务。PVE 自己的任务日志也会滚动清理，
# 1000 条通常覆盖最近几天，够复盘；要更长历史得靠面板侧的审计日志。
TASK_LIMIT = 1000

#: 按勾选导出时一次最多带多少个 ref。选择是显式白名单，比筛选精确；但请求体
#: 也不能无限大 —— 超限直接报错让用户缩小范围，而不是悄悄截断（截断就是少导）。
MAX_SELECTED_REFS = 10_000

GUEST_TYPE_LABELS = {"qemu": "虚拟机", "lxc": "容器"}
ALERT_KIND_LABELS = {"alarm": "告警", "recovery": "恢复"}
#: 告警渠道 id → 导出文件里的中文名（取值见 alerting.CHANNEL_IDS）
ALERT_CHANNEL_LABELS = {
    "feishu": "飞书",
    "email": "邮件",
    "webhook": "Webhook",
    "inbox": "站内信",
}


def _alert_channels(raw: Any) -> str:
    """把 ``alert_history.channel`` 的 id 列表翻成中文名（空值留空）。

    未知 id 原样保留：导出是排障材料，宁可露一个没见过的标识，也不要悄悄
    吞掉「这条到底走了哪个渠道」的线索。
    """
    ids = [part.strip() for part in str(raw or "").split(",") if part.strip()]
    return "、".join(ALERT_CHANNEL_LABELS.get(item, item) for item in ids)


def _time_header(base: str = "时间") -> str:
    """时间列名带上服务器时区偏移。

    导出文件会被转发给别人看，而「14:03」在不同时区的人眼里是不同的时刻；
    把偏移写进列名，拿到表的人不用再去问「这是哪个时区的时间」。
    """
    offset = time.strftime("%z")
    if not offset:
        return base
    return f"{base}(UTC{offset[:3]}:{offset[3:]})"


def _ts(value: Any) -> str:
    """Unix 秒 → ``YYYY-MM-DD HH:MM:SS``（服务器本地时间，Excel 直接可排序）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(number))


def _size_mb(value: Any) -> Any:
    """字节 → MB（保留一位小数）。清单类报表用 MB/GB 比裸字节可读得多。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return 0
    return round(number / (1024 * 1024), 1)


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


# ------------------------------------------------------------------ 审计日志
@router.get("/audit")
async def export_audit(
    request: Request,
    username: Optional[str] = None,
    action: Optional[str] = None,
    result: Optional[str] = None,
    start: Optional[float] = None,
    end: Optional[float] = None,
    search: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user: Dict[str, Any] = Depends(security.require_permission("audit.view")),
):
    """导出审计日志（支持与列表页相同的筛选）。

    可见范围与列表页同一口径：管理员导出全量，其他人只能导出自己的记录 ——
    导出等于把一批数据整体带走，比翻页看到的更多，隔离必须同样严格。
    """
    # 审计记录的可见范围：管理员 = 不限（可按用户名 / 租户筛），其他人 = 自己，
    # 租户 ``shared`` / 租户管理员 = 本租户成员集合（SQL 走 IN）。
    username = await security.scoped_usernames_in_tenant(user, username, tenant_id)

    await security.audit_read(
        request,
        user,
        "audit.export",
        target="audit_log",
        detail=(
            f"username={','.join(username) if username else '-'} "
            f"tenant={tenant_id or '-'} "
            f"action={action or '-'} result={result or '-'}"
            f" start={start or '-'} end={end or '-'} search={search or '-'}"
        ),
    )

    async def rows() -> AsyncIterator[Sequence[Any]]:
        async for item in store.stream_audit(
            username=username,
            action=action,
            result=result,
            start=start,
            end=end,
            search=search,
        ):
            yield [
                _ts(item.get("timestamp")),
                item.get("username") or "",
                item.get("action") or "",
                item.get("target") or "",
                item.get("result") or "",
                item.get("ip") or "",
                item.get("detail") or "",
            ]

    return exporting.csv_attachment(
        filename=f"审计日志-{_stamp()}.csv",
        ascii_filename=f"audit-log-{_stamp()}.csv",
        header=[_time_header(), "用户", "动作", "目标", "结果", "来源 IP", "详情"],
        rows=rows(),
    )


# ------------------------------------------------------------------ 任务队列
@router.get("/tasks")
async def export_tasks(
    request: Request,
    node: Optional[str] = None,
    limit: int = Query(default=TASK_LIMIT, ge=1, le=10_000),
    user: Dict[str, Any] = Depends(security.require_permission("task.view")),
):
    """导出任务队列。

    任务列表来自各台 PVE 自己的任务日志（面板不落库），因此这里逐条连接去取，
    单台连不上只跳过它 —— 与 ``/api/tasks`` 的容错口径一致。合并所有连接时
    主机名可能重名，额外输出一列「连接」用于区分。
    """
    await security.audit_read(
        request,
        user,
        "task.export",
        target=node or "all",
        detail=f"node={node or '-'} limit={limit}",
    )

    def targets() -> List[Any]:
        if requested_connection():
            cid = requested_connection()
            profile = next(
                (c for c in store.get_connections() if str(c.get("id")) == cid),
                None,
            )
            return [(profile, get_client())]
        return collection_targets()

    async def rows() -> AsyncIterator[Sequence[Any]]:
        # 与 /api/tasks 同一套归属判定：任务里带着节点、vmid、发起者与时间，
        # 不对普通用户裁剪等于把全平台的任务队列直接导走（本模块开头承诺过
        # 「导出沿用列表的可见范围」，这里补上实现）。管理员为 None，不限制。
        scope = await task_scope.build_scope(user)
        for profile, client in targets():
            label = connection_label(profile) if profile else ""
            # 多连接合并时每条任务属于哪台 PVE 由 profile 决定；连 profile 都没有
            # （未配置连接的兜底客户端）时退回本次请求指定的连接，与 /api/tasks
            # 的 guestguard.call_connection() 口径一致。
            cid = str(profile.get("id") or "") if profile else str(
                requested_connection() or ""
            )
            try:
                tasks = await client.tasks(node=node, limit=limit) or []
            except ProxmoxError:
                # 单台 PVE 不可达不影响其它主机已取到的任务
                continue
            for raw in tasks:
                task = normalize_task(raw)
                if scope is not None and not scope.allows(
                    cid, str(task.get("upid") or "")
                ):
                    continue
                starttime = task.get("starttime")
                endtime = task.get("endtime")
                duration = ""
                if isinstance(starttime, (int, float)) and isinstance(endtime, (int, float)):
                    duration = max(int(endtime - starttime), 0)
                yield [
                    task.get("node") or "",
                    label,
                    task.get("type") or "",
                    str(task.get("id") or ""),
                    task.get("user") or "",
                    "运行中" if task.get("running") else (task.get("status") or ""),
                    task.get("exitstatus") or "",
                    _ts(starttime),
                    _ts(endtime),
                    duration,
                    task.get("upid") or "",
                ]

    return exporting.csv_attachment(
        filename=f"任务队列-{_stamp()}.csv",
        ascii_filename=f"tasks-{_stamp()}.csv",
        header=[
            "节点",
            "连接",
            "任务类型",
            "任务对象",
            "发起用户",
            "状态",
            "退出状态",
            _time_header("开始时间"),
            _time_header("结束时间"),
            "耗时(秒)",
            "UPID",
        ],
        rows=rows(),
    )


# ------------------------------------------------------------------ 资产清单
async def _guest_inventory_csv(
    guests: Sequence[Dict[str, Any]], *, with_ip: bool
) -> Any:
    """把列表行渲染成资产清单 CSV（全量导出与按勾选导出共用）。

    两份导出必须是同一张表：列顺序、归属人回填、``with_ip`` 开关都只在这里
    维护一次，否则「全量导出的表」和「选中导出的表」迟早对不上。
    """
    # 归属是面板侧数据，PVE 里拿不到；一次取全表再按 ref 反查，避免逐台查库。
    # 虚拟机与容器是两套归属，按每台 type 取对应那张表。
    vm_owners = await ownership.owners_map(ownership.KIND_VM)
    ct_owners = await ownership.owners_map_for(ownership.KIND_CT)

    async def rows() -> AsyncIterator[Sequence[Any]]:
        for vm in guests:
            ref = ownership.vm_ref(
                str(vm.get("connection_id") or ""),
                str(vm.get("node") or ""),
                vm.get("vmid"),
            )
            owners = ct_owners if str(vm.get("type") or "qemu") == "lxc" else vm_owners
            yield [
                vm.get("connection_name") or "",
                vm.get("node") or "",
                vm.get("vmid") or "",
                vm.get("name") or "",
                GUEST_TYPE_LABELS.get(str(vm.get("type") or ""), str(vm.get("type") or "")),
                vm.get("status") or "",
                "是" if vm.get("template") else "否",
                vm.get("maxcpu") or 0,
                _size_mb(vm.get("maxmem")),
                _size_mb(vm.get("maxdisk")),
                vm.get("tags") or "",
                owners.get(ref, ""),
                vm.get("ip", "") if with_ip else "",
                # 「网络」列与列表一致：地址所属的 IP 地址池名，with_ip 才解析得到
                vm.get("ip_pool_name", "") if with_ip else "",
            ]

    header = [
        "连接",
        "节点",
        "VMID",
        "名称",
        "类型",
        "状态",
        "模板",
        "vCPU",
        "内存(MB)",
        "磁盘(MB)",
        "标签",
        "归属人",
    ]
    if with_ip:
        header.append("IP 地址")
        header.append("网络")

    return exporting.csv_attachment(
        filename=f"资产清单-{_stamp()}.csv",
        ascii_filename=f"vm-inventory-{_stamp()}.csv",
        header=header,
        rows=rows(),
    )


@router.get("/vms")
async def export_vms(
    request: Request,
    node: Optional[str] = None,
    guest_type: str = Query(default="all", alias="type", pattern="^(qemu|lxc|all)$"),
    with_ip: bool = Query(default=False),
    # 导出链接在新标签页打开，带不了 X-PVE-Connection 请求头，所以连接只能
    # 走查询参数；为空表示合并所有已保存的 PVE（与列表接口的默认一致）。
    # 刻意用普通默认值而不是 Query(...)：这个接口也会被单测直接调用（不经过
    # FastAPI 的依赖解析），Query 对象传进函数体会在下面 .strip() 处炸。
    connection_id: str = "",
    # 以下与 /vms、/lxc 的列表参数同名同义 —— 导出必须和界面筛出来的是同一批
    # 机器（复用 guestquery 的过滤函数，见下）。
    status: str = "",
    tag: str = "",
    q: str = "",
    owner: str = "",
    refs: str = "",
    include_templates: bool = True,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.view", "ct.view")
    ),
):
    """导出虚拟机 / 容器清单。

    走 :func:`routers.vms.collect_vms`，与界面列表共用同一份过滤与归属隔离 ——
    否则「列表里 3 台、导出里 30 台」就是一个现成的越权通道。

    多一列「归属人」（面板侧的归属记录，PVE 里没有）：合规盘点时最常被问的
    就是「这台机器归谁」。``with_ip=true`` 才解析 IP，因为每台机器要多发两次
    PVE 请求，大集群上会明显变慢。
    """
    await security.audit_read(
        request,
        user,
        "vm.export",
        target=node or "all",
        detail=(
            f"type={guest_type} node={node or '-'} conn={connection_id or '-'} "
            f"status={status or '-'} owner={owner or '-'} q={q or '-'} "
            f"refs={'yes' if refs else '-'} with_ip={with_ip}"
        ),
    )

    # 把查询参数里的连接硬绑定到本次请求：collect_vms / 归属 ref 都按
    # requested_connection() 分流。抛异常时也要复位，避免污染同任务里的后续调用。
    token = set_request_connection(connection_id)
    try:
        guests = await vms_router.collect_vms(
            user=user, node=node, with_ip=with_ip, guest_type=guest_type
        )
    finally:
        reset_request_connection(token)

    # 与列表接口同一套筛选：搜索词 / 状态 / 归属 / 标签 / 收藏白名单 / 模板开关。
    # 口径只在这里引用一次（guestquery.filter_rows），不接受「导出少筛一层」。
    guests = guestquery.filter_rows(
        guests,
        status=status,
        tag=tag,
        q=q,
        owner=owner,
        refs=[item for item in refs.split(",") if item.strip()] if refs else None,
        include_templates=include_templates,
    )

    return await _guest_inventory_csv(guests, with_ip=with_ip)


class SelectedExportRequest(BaseModel):
    """按勾选导出：``refs`` 是列表行的 ``连接:节点/VMID``（与前端 rowKey 同拼法）。"""

    refs: List[str]
    # qemu / lxc / all：只按勾选类型去取，少拉一半数据
    type: str = "all"
    with_ip: bool = False

    @field_validator("type")
    @classmethod
    def _type_valid(cls, value: str) -> str:
        cleaned = (value or "all").strip().lower()
        if cleaned not in ("qemu", "lxc", "all"):
            raise ValueError("类型只能是 qemu / lxc / all")
        return cleaned

    @field_validator("refs")
    @classmethod
    def _refs_valid(cls, value: List[str]) -> List[str]:
        cleaned = [str(ref).strip() for ref in value if str(ref).strip()]
        if not cleaned:
            raise ValueError("请至少选择一台机器")
        if len(cleaned) > MAX_SELECTED_REFS:
            raise ValueError(f"单次最多导出 {MAX_SELECTED_REFS} 台，请缩小选择范围")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("导出目标重复")
        return cleaned


@router.post("/vms/selected")
async def export_selected_vms(
    request: Request,
    payload: SelectedExportRequest,
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.view", "ct.view")
    ),
):
    """只导出勾选的虚拟机 / 容器清单。

    用 POST 而不是给 ``/export/vms`` 加一长串 ``refs`` 查询参数：跨页全选可能
    上千台，URL 会被代理 / 浏览器截断，而截断意味着「少导了几台」却不报错。

    ``refs`` 是**白名单**，但先经 :func:`collect_vms` 做归属隔离再匹配 ——
    勾选列表里看不到的机器也导不出来，与全量导出同一口径。
    """
    await security.audit_read(
        request,
        user,
        "vm.export",
        target="selection",
        detail=(
            f"type={payload.type} refs={len(payload.refs)} with_ip={payload.with_ip}"
        ),
    )

    # 选中项可能横跨多台 PVE，因此不绑定单一连接：collect_vms 会合并所有
    # 已保存连接（并按用户归属裁剪），随后再按 ref 白名单收窄。
    guests = await vms_router.collect_vms(
        user=user, node=None, with_ip=payload.with_ip, guest_type=payload.type
    )
    guests = guestquery.filter_rows(guests, refs=payload.refs)

    return await _guest_inventory_csv(guests, with_ip=payload.with_ip)


# ------------------------------------------------------------------ 告警历史
@router.get("/alerts")
async def export_alerts(
    request: Request,
    kind: Optional[str] = Query(default=None, pattern="^(alarm|recovery)$"),
    tenant_id: Optional[str] = None,
    user: Dict[str, Any] = Depends(security.require_permission("alert.view")),
):
    """导出告警历史。``kind`` 留空导出告警与恢复两类。"""
    await security.audit_read(
        request,
        user,
        "alert.export",
        target=kind or "all",
        detail=f"kind={kind or '-'} tenant={tenant_id or '-'}",
    )

    # 与 /api/alerts 同一归属口径：管理员看全部（可按租户筛），普通用户只看自己的
    scope = await security.visible_owners(user)
    tenant_scope = await security.tenant_member_scope(user, tenant_id)
    if tenant_scope is not None:
        scope = frozenset(tenant_scope)

    async def rows() -> AsyncIterator[Sequence[Any]]:
        async for item in alerting.stream_history(owner=scope, kind=kind):
            metric = str(item.get("metric") or "")
            yield [
                _ts(item.get("ts")),
                item.get("username") or "",
                ALERT_KIND_LABELS.get(str(item.get("kind") or ""), item.get("kind") or ""),
                item.get("rule_name") or "",
                alerting.METRIC_LABELS.get(metric, metric),
                item.get("target_type") or "",
                item.get("target") or "",
                item.get("value") if item.get("value") is not None else "",
                item.get("threshold") if item.get("threshold") is not None else "",
                # 渠道按导出文件的语言给出中文名（导出不走 i18n 字典，
                # 与同一份文件里的「归属用户 / 对象类型」等表头一致）
                _alert_channels(item.get("channel")),
                item.get("result") or "",
                item.get("detail") or "",
            ]

    return exporting.csv_attachment(
        filename=f"告警历史-{_stamp()}.csv",
        ascii_filename=f"alert-history-{_stamp()}.csv",
        header=[
            _time_header(),
            "归属用户",
            "类型",
            "规则",
            "指标",
            "对象类型",
            "对象",
            "当前值",
            "阈值",
            "发送渠道",
            "结果",
            "详情",
        ],
        rows=rows(),
    )


# ------------------------------------------------------------------ AI 排查记录
#
# 一行 = 一次工具调用，会话字段（谁、哪台机、哪个模型、耗时）在每行重复。
# 选这个粒度是因为导出的用途是**追责与核对**：「AI 在我机器上到底做了什么」
# 只能一行一条命令地看；而按会话导，工具明细就被压进一个单元格里成了死数据。
#
# 用 LEFT JOIN，所以只解读、没调用工具的那次排查也有一行（工具列为空）——
# 「AI 没动手」本身也是需要留痕的事实。
@router.get("/ai")
async def export_ai(
    request: Request,
    host_id: Optional[str] = None,
    user: Dict[str, Any] = Depends(security.require_permission("baseline.view")),
):
    """导出 AI 排查记录（会话 + 工具调用明细）。普通用户只导得出自己的。"""
    username = (
        "" if str(user.get("role") or "") == "admin" else str(user.get("username") or "")
    )

    await security.audit_read(
        request,
        user,
        "ai.export",
        target="ai_records",
        detail=f"username={username or '*'} host_id={host_id or '*'}",
    )

    # 表头跟着界面语言走：导出文件多半会被转发给同事，英文界面的人拿到一张
    # 中文表头的表会很别扭。（其余四个导出的表头是早年硬编码的中文，尚未统一。）
    mode_labels = {"agent": i18n.tr("工具排查"), "digest": i18n.tr("仅解读")}
    status_labels = {
        "done": i18n.tr("完成"),
        "failed": i18n.tr("失败"),
        "running": i18n.tr("进行中"),
    }

    async def rows() -> AsyncIterator[Sequence[Any]]:
        async for item in aiaudit.stream_records(
            username=username, host_id=host_id or ""
        ):
            ok = item.get("ok")
            yield [
                _ts(item.get("created")),
                item.get("username") or "",
                item.get("host_name") or item.get("host_id") or "",
                mode_labels.get(str(item.get("mode") or ""), item.get("mode") or ""),
                item.get("model") or item.get("provider") or "",
                status_labels.get(
                    str(item.get("status") or ""), item.get("status") or ""
                ),
                item.get("steps") or 0,
                item.get("tool_calls") or 0,
                item.get("call_step") if item.get("call_step") is not None else "",
                item.get("tool") or "",
                item.get("args") or "",
                item.get("command") or "",
                "" if ok is None else (i18n.tr("成功") if ok else i18n.tr("失败")),
                item.get("call_ms") if item.get("call_ms") is not None else "",
                item.get("output") or "",
                item.get("total_tokens") or 0,
                item.get("duration_ms") or 0,
                item.get("error") or "",
            ]

    return exporting.csv_attachment(
        filename=f"{i18n.tr('AI排查记录')}-{_stamp()}.csv",
        ascii_filename=f"ai-inspection-records-{_stamp()}.csv",
        header=[
            _time_header(i18n.tr("时间")),
            i18n.tr("用户"),
            i18n.tr("主机"),
            i18n.tr("模式"),
            i18n.tr("模型"),
            i18n.tr("状态"),
            i18n.tr("轮次"),
            i18n.tr("工具调用数"),
            i18n.tr("步骤"),
            i18n.tr("工具"),
            i18n.tr("参数"),
            i18n.tr("命令"),
            i18n.tr("结果"),
            i18n.tr("耗时(ms)"),
            i18n.tr("输出"),
            i18n.tr("Tokens"),
            i18n.tr("总耗时(ms)"),
            i18n.tr("错误"),
        ],
        rows=rows(),
    )
