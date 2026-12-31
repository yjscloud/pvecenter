"""LXC container lifecycle endpoints.

与 :mod:`app.routers.vms` 平行的一套接口，覆盖容器的全生命周期。

为什么不直接复用 ``/api/vms/{node}/{vmid}``：

* 两者的配置键几乎不重叠（rootfs / mpN / netN 的语义都不一样），
  塞进一套「按类型分支」的读写逻辑会让每个接口都背上两个分支；
* 电源、快照、迁移、控制台这些**同名操作在 PVE 上是不同的端点**
  （``/nodes/{n}/lxc/{id}/...`` 而不是 ``/qemu/...``）。

**归属**与**权限**都是容器专用的：容器用 ``ownership.KIND_CT`` 记归属（与虚拟机
的 ``KIND_VM`` 分开），用 ``ct.*`` 权限校验（与虚拟机的 ``vm.*`` 分开）。这样
「用户管理 → 指派归属」「审计日志」「配额」三处各自记账，一个只被授予容器权限的
用户既看不到也动不了虚拟机，反之亦然。审计动作也统一用 ``ct.*`` 前缀。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .. import (
    batchcreate,
    defaults,
    diskspec,
    guest_created,
    guestquery,
    guestostype,
    guestip,
    guestname,
    guestnotify,
    guest_osinfo,
    guest_ops,
    guestpasswd,
    guestguard,
    i18n,
    ippool,
    migrateguard,
    ownership,
    pvecache,
    pve_errors,
    prefs,
    quota,
    security,
    spec_change,
    storagecaps,
    store,
    template_visibility,
    vmconfig,
)
from ..formatters import guest_summary_rows, paginate_rows, pve_flag
from ..pve import (
    ProxmoxError,
    connection_label,
    collection_targets,
    get_client,
    parallel,
    requested_connection,
)
from ..schemas import (
    GuestPasswordRequest,
    GuestSpecChangeRequest,
    LxcAddMount,
    LxcAddNetwork,
    LxcBatchCreateRequest,
    LxcCloneRequest,
    LxcConfigUpdate,
    LxcCreateRequest,
    LxcMigrateRequest,
    LxcMoveRequest,
    LxcNetworkSpec,
    LxcResizeRequest,
    PowerRequest,
    SnapshotCreate,
)
from ..vm_scope import bind_vm_connection
from .vm_meta import drop_entry as drop_vm_meta, manual_ip_index, set_template
from .vms import (
    _filter_snapshots,
    _op_connection,
    _purge_managed_vm,
    _raise,
    _raise_guest_read_error,
    _require_snapshot_access,
    _spawn_deploy_notice,
    require_ct_access,
)

# 容器允许增删的硬件键：网卡（netN）与挂载点（mpN）。
# 同样是**白名单** —— 删除接口直接改 PVE 配置项，放开会让一个误传的
# key（memory / rootfs / unprivileged …）把容器改坏。
CT_HARDWARE_KEY_PREFIXES = ("net", "mp")


def _ct_display_name(ct: Dict[str, Any], op: Any) -> str:
    """列表里这一行显示什么名字（与 ``vms._vm_display_name`` 同一口径）。

    PVE 的 ``/cluster/resources`` 在两种时机会给出不可用的 ``name``：

    * **刚建出来**：字段还是空的 —— 实测容器从 ``vzcreate`` 下发到 config
      写出来有好几秒，这段时间列表拿到的是 ``name=""``；
    * **VMID 复用**：新容器还没建好时，它还挂着上一台同号容器的旧名字。

    两种情况 PVE 都会在几秒内自我修正，而用户在这几秒里看到的正是「名字不对」
    （``CT 110``，或者更糟 —— 上一台容器的名字）。面板在创建时已经知道用户填了
    什么 hostname，创建期间就以它为准。

    其余情况一律用 PVE 的：面板之外改的名（PVE 原生界面、pct set）要能如实
    反映出来，不能拿很久以前登记的名字盖住它。
    """
    pve_name = str(ct.get("name") or "").strip()
    # 只有**创建中**才以面板登记的名字为准：那时 PVE 还没有这台容器的名字
    # （或是同号旧容器的残留）。启动 / 重启的对象是已存在的容器，名字早就在
    # PVE 里定下来了，面板外改名必须如实反映。
    if str((op or {}).get("kind") or "") == guest_ops.KIND_CREATING:
        registered = str((op or {}).get("name") or "").strip()
        if registered:
            return registered
    if pve_name:
        return pve_name
    return f"CT {ct.get('vmid')}"


#: 后台 IP 预热任务的强引用（``asyncio`` 只持弱引用，见 vms._BACKGROUND_TASKS）。
_IP_WARM_TASKS: set = set()


def _spawn_ip_warm(client: Any, guest: Dict[str, Any]) -> None:
    """建机 / 开机之后在后台把这个客户机的 IP 解析一次并落库。

    为什么需要：列表内的现场解析对容器是「进容器里执行 ``ip``」，而 PVE 那侧
    要等 init 把网卡配好才有结果 —— 刚起来的容器几乎必然超过
    :data:`guestip.AGENT_TIMEOUT_SECONDS`（1.2 秒）的上限，这一次就算「没有
    地址」，还会被当成结论缓存一档。于是地址要等下一轮周期性预热
    （``guest_ip_warm``，默认 120 秒）才出现，用户看到的就是「IP 回填很慢」。

    这里在任务结束后自己解析一次（用预热那个更宽的容器超时），落库之后列表
    下一轮直接命中，等于把「最长 2 分钟」压到「任务结束后几秒」。

    全程吞异常、不阻塞请求：IP 只是列表里的一列。
    """

    async def _run() -> None:
        try:
            upid = str(guest.get("upid") or "")
            if upid:
                # 等建机 / 开机任务真正结束：任务跑着的时候容器还进不去
                try:
                    await client.wait_for_task(upid, timeout=600)
                except Exception:  # noqa: BLE001 - 超时也照样试一次解析
                    pass
                guest.pop("upid", None)

            # 任务结束 ≠ 网卡已就绪：``vzcreate`` 只负责解包 + 写 config，容器
            # 从「起来了」到「网卡配好、能读到 inet」还有几秒（实测 3~8 秒，
            # 取决于里面的 init）。只试一次的话拿到的总是空，而空值会被
            # ``guestip`` 当成结论缓存 30 秒 —— 那正是「IP 要等半分钟才出现」。
            #
            # 所以这里**重试几次**：每次重新解析并落库，拿到地址就停。
            # 退避到 20 秒为止，总共约 40 秒 —— 比等下一轮周期预热（120 秒）
            # 快得多，又不会对 PVE 造成明显负担（一次只问一台容器）。
            for delay in (2.0, 3.0, 5.0, 8.0, 12.0, 20.0):
                await asyncio.sleep(delay)
                ip = await _warm_once(guest)
                if ip:
                    logger.debug(
                        "客户机 %s/%s 的地址已回填：%s",
                        guest.get("node"), guest.get("vmid"), ip,
                    )
                    return
        except Exception:  # noqa: BLE001 - 附加信息，失败就等周期预热兜底
            logger.debug("后台解析客户机 IP 失败", exc_info=True)

    async def _warm_once(guest_row: Dict[str, Any]) -> str:
        """解析一次并落库，返回拿到的地址（拿不到就是空串）。"""
        # 状态要现读：任务结束 ≠ 已经 running（PVE 的资源视图还有缓存）
        status = ""
        try:
            detail = await client.lxc_status(
                str(guest_row.get("node") or ""), int(guest_row.get("vmid") or 0)
            )
            status = str((detail or {}).get("status") or "")
        except Exception:  # noqa: BLE001
            status = ""
        if status and status != "running":
            # 还没起来（或已经停了）：这一轮不可能有地址，别浪费一次进容器的请求
            return ""
        return await guestip.resolve(
            client,
            {**guest_row, "status": "running"},
            timeout=guestip.CT_IFACE_TIMEOUT_SECONDS,
            ct_iface_timeout=guestip.CT_IFACE_TIMEOUT_SECONDS,
            # 强制现场解析：上一轮留下的「没有地址」正躺在缓存里（运行中的空值
            # 保鲜 30 秒），不跳过的话每次重试都命中它，永远等不到地址。
            refresh=True,
        )

    try:
        task = asyncio.create_task(_run())
    except RuntimeError:  # pragma: no cover - 没有运行中的事件循环（单测直接调用）
        return
    _IP_WARM_TASKS.add(task)
    task.add_done_callback(_IP_WARM_TASKS.discard)


async def _op_entry(
    connection_id: str, node: str, vmid: int
) -> Dict[str, Any]:
    """这台容器上有没有面板登记的操作态（``{kind, started_at}``，没有就空）。

    单机读取路径（详情页）用它把「启停过程中仍是旧值的 status」补成「重启中 /
    关机中」—— 与虚拟机详情页的 ``vms._op_kind_of`` 同一口径。读不到不影响
    读数本身，一律当作「没有操作」。
    """
    try:
        index = await guest_ops.live_index()
    except Exception:  # noqa: BLE001 - 附加信息，失败就当没有操作
        return {}
    return index.get(
        (str(connection_id or ""), str(node or ""), int(vmid or 0))
    ) or {}


def _has_digit_suffix(key: str, prefix: str) -> bool:
    return key.startswith(prefix) and key[len(prefix):].isdigit()


def _is_ct_hardware_key(key: str) -> bool:
    return any(_has_digit_suffix(key, p) for p in CT_HARDWARE_KEY_PREFIXES)


router = APIRouter(
    prefix="/api",
    tags=["lxc"],
    # 与 vms 同一顺序：先绑定连接，再做归属校验（容器用 KIND_CT）
    dependencies=[Depends(bind_vm_connection), Depends(require_ct_access)],
)


#: PVE 对「容器不存在」的典型说法（配置 / 状态接口返回 500 + 这段正文）
_MISSING_MARKERS = (
    "does not exist",
    "not found",
    "no such",
    "unable to find",
)


def _looks_missing(exc: ProxmoxError) -> bool:
    status = getattr(exc, "pve_status", None) or exc.status_code
    if status == 404:
        return True
    text = str(getattr(exc, "message", "") or "").lower()
    return status in (500, 502) and any(marker in text for marker in _MISSING_MARKERS)


def _raise_guest_delete_error(node: str, vmid: int, exc: ProxmoxError) -> None:
    """删除容器的错误出口：不存在 → 404，其余 → 502 + trace，不透传 PVE 原文。

    与 vms 侧同一口径（测试缺陷 D2）：PVE 的报错里带
    ``nodes/<node>/lxc/<vmid>.conf``，原样返回既是错误码也是路径泄露。
    """
    trace = uuid.uuid4().hex[:12]
    logger.warning(
        "删除容器失败 node=%s vmid=%s trace=%s：%s",
        node, vmid, trace, getattr(exc, "message", exc),
    )
    if _looks_missing(exc):
        raise HTTPException(status_code=404, detail=f"容器 {vmid} 不存在")
    # 与 vms 侧一致：保留上游状态码，正文脱敏（不把 PVE 路径回给前端）。
    status = getattr(exc, "pve_status", None) or exc.status_code
    raise HTTPException(
        status_code=status if status < 600 else 500,
        detail=i18n.t("pve.error.requestFailed", trace=trace),
    )


# =============================================================== read paths
async def _resolve_ct_ip(client: Any, ct: Dict[str, Any]) -> str:
    """容器 IP：配置里的静态地址优先，DHCP 的去问运行中的容器。

    实现在 :mod:`app.guestip`（容器与虚拟机的列表共用一份；DHCP 容器要读
    ``/lxc/{vmid}/interfaces`` 才拿得到地址，那部分以前只在虚拟机侧有）。
    """
    return await guestip.resolve(client, ct)


async def _template_name(client: Any, node: str, vmid: int) -> str:
    """来源模板机的名字（容器的名字就是它的 hostname）。

    模板已经被删时返回空串：来源**仍然成立**（VMID 是真的），所以只让名字空着，
    由界面退化成 ``#9000``，不至于把整条来源一起抹掉。
    """
    try:
        cfg = await client.get(f"/nodes/{node}/lxc/{vmid}/config") or {}
    except ProxmoxError:
        return ""
    return str(cfg.get("hostname") or cfg.get("name") or "")


@router.get("/lxc")
async def list_containers(
    response: Response,
    node: Optional[str] = None,
    with_ip: bool = Query(False),
    # 轻量列表（与 /vms?summary=1 同一套字段）：仪表盘只要台数与占用，
    # 不需要 tags / pool / 网络吞吐这些逐台字段。
    summary: bool = Query(False, description="只返回轻量字段，体积约为全量的 1/5"),
    limit: Optional[int] = Query(
        None,
        ge=1,
        description="只返回前 N 条（默认全量）；总数见 X-Total-Count",
    ),
    # 与 /vms 同一理由：普通默认值，便于单测直接调用；范围校验在分页/筛选函数里。
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    status: str = "",
    tag: str = "",
    q: str = "",
    owner: str = "",
    refs: str = "",
    include_templates: bool = True,
    sort: str = "",
    order: str = "asc",
    pins: str = "",
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> List[Dict[str, Any]]:
    """所有容器。与 ``GET /vms`` 的口径保持一致（多连接聚合 + 归属过滤 + 分页/筛选）。"""
    if requested_connection():
        cid = requested_connection()
        profile = next(
            (c for c in store.get_connections() if str(c.get("id")) == cid),
            None,
        )
        targets: List[Any] = [(profile, get_client())]
    else:
        targets = collection_targets()

    # 每条连接一次 cluster_resources：串行时 C 条连接就是 C 个 RTT（4 条连接、
    # 每条 300ms = 1.2 秒，全压在这一个接口上）。并发拉，失败的那条只跳过自己。
    resources_list = await parallel(
        (client.cluster_resources("vm") for _profile, client in targets),
        limit=max(len(targets), 1),
    )

    result: List[Dict[str, Any]] = []
    failure: Optional[ProxmoxError] = None
    # 走一遍 active()（同 /vms）：它会把「任务结束但状态还没到位」的操作继续
    # 留着，并顺手把刚实测到的状态写进权威缓存。少了这一步，容器列表只能读
    # 到上一次写进去的旧值 —— 断线重连 / 多 worker 时尤其明显。
    #
    # 返回值同时当「操作态索引」用：创建期间 PVE 还没有这台容器的名字（或是同号
    # 旧容器的残留），名称与「创建中」都得以面板登记的为准。
    operation_index: Dict[Tuple[str, str, int], Dict[str, Any]] = {
        (str(item.get("connection_id") or ""), str(item.get("node") or ""),
         int(item.get("vmid") or 0)): item
        for item in await guest_ops.active()
    }
    # 手动备注 IP（与 /vms 同口径）：自动解析不到时用它算「网络」归属。
    manual_ips = await manual_ip_index(user) if with_ip else {}

    for (profile, client), resources in zip(targets, resources_list):
        if isinstance(resources, BaseException):
            if isinstance(resources, ProxmoxError):
                failure = failure or resources
            continue

        containers = [r for r in (resources or []) if r.get("type") == "lxc"]
        if node:
            containers = [c for c in containers if c.get("node") == node]

        cid = str(profile.get("id") or "") if profile else str(requested_connection() or "")
        label = connection_label(profile) if profile else ""
        region = str((profile or {}).get("region") or "").strip()
        # 容器的 ostype（`debian` / `ubuntu` / `alpine` …）：列表页 OS 图标靠它，
        # 而 /cluster/resources 不带这个字段。按节点取一次，别为图标逐台读 config。
        ostype_index: Dict[int, str] = {}
        nodes_needed = sorted({str(c.get("node") or "") for c in containers if c.get("node")})
        # 轻量列表（仪表盘轮询）不需要图标，跳过这次额外请求
        if nodes_needed and not summary:
            maps = await parallel(
                (guestostype.index(client, cid, n, "lxc") for n in nodes_needed),
                limit=8,
            )
            for mapping in maps:
                if isinstance(mapping, dict):
                    ostype_index.update(mapping)

        items: List[Dict[str, Any]] = [
            {
                "id": ct.get("id"),
                "node": ct.get("node"),
                "vmid": ct.get("vmid"),
                # 创建期间用面板登记的 hostname：PVE 在 config 写出来之前给不出
                # 名字（或是同号旧容器的残留），直接取就会显示成「CT 110」或者
                # 别人那台的名字。其余情况一律用 PVE 的（面板外改名要如实反映）。
                "name": _ct_display_name(
                    ct,
                    operation_index.get(
                        (cid, str(ct.get("node") or ""), int(ct.get("vmid") or 0))
                    ),
                ),
                # 先用「最近一次实测」覆盖资源视图的缓存值（同 /vms）：容器的
                # ``vzstart`` 任务 1.1 秒就结束，而 /cluster/resources 要 3 秒
                # 后才变 running —— 只信它的话，徽标一收起列表就退回「已关机」，
                # 过两秒再跳成「运行中」。容器没有 qmpstatus，故不走
                # display_status 的挂起纠正。
                "status": guest_ops.authoritative_status(
                    cid, ct.get("node"), ct.get("vmid")
                )
                or ct.get("status", "unknown"),
                "template": pve_flag(ct.get("template", 0)) == 1,
                "cpu": ct.get("cpu"),
                "maxcpu": ct.get("maxcpu"),
                "mem": ct.get("mem"),
                "maxmem": ct.get("maxmem"),
                "disk": ct.get("disk"),
                "maxdisk": ct.get("maxdisk"),
                "uptime": ct.get("uptime"),
                # PVE 记录的创建时间（config 的 meta.ctime）；同 /vms，见
                # app/guest_created.py 里关于「克隆继承」的说明。
                "created": guest_created.cached(cid, ct.get("node"), ct.get("vmid"), "lxc"),
                "tags": ct.get("tags") or ct.get("tag") or "",
                "pool": ct.get("pool"),
                "lock": ct.get("lock"),
                # 容器自己的系统类型（`debian` / `ubuntu` …，PVE 权威）
                "ostype": ostype_index.get(int(ct.get("vmid") or 0), ""),
                "netin": ct.get("netin"),
                "netout": ct.get("netout"),
                "diskread": ct.get("diskread"),
                "diskwrite": ct.get("diskwrite"),
                # 前端靠它区分「该调到 /vms 还是 /lxc」
                "type": "lxc",
                "connection_id": cid,
                "connection_name": label,
                # 内部字段，范围过滤后 pop 掉
                "connection_region": region,
            }
            for ct in containers
        ]

        if with_ip and items:
            resolved = await parallel(
                (_resolve_ct_ip(client, ct) for ct in items), limit=12
            )
            # 与 /vms 同一口径：标出「这个地址不在任何池里」（客户机自己 DHCP
            # 拿了一个 / 被手工改过），避免页面把实际地址误当成池内分配。
            pools = await ippool.load_pools()
            for item, ip in zip(items, resolved):
                value = ip if isinstance(ip, str) else ""
                item["ip"] = value
                # 同 /vms：只看子网（pool_covers），没地址就是「不适用」而不是「池外」
                item["ip_in_pool"] = (
                    None
                    if not pools or not value
                    else any(ippool.pool_covers(pool, value) for pool in pools)
                )
                # 「网络」列：与 /vms 同一口径，池名由后端回填（不额外调
                # GET /ip-pools —— 那个接口按用户裁剪池，普通用户会漏显）。
                # 自动地址解析不到时退而用手动备注地址判网络归属。
                manual_ip = manual_ips.get(
                    (str(cid), int(item.get("vmid") or 0)), ""
                )
                item["manual_ip"] = manual_ip
                item["ip_pool_name"] = ippool.pool_name_for_ip(pools, value or manual_ip)

        # 创建时间：同 /vms，缓存未命中时逐台读一次 config。
        if items:
            await guest_created.fill(client, items)

        result.extend(items)

    if not result and failure is not None:
        _raise(failure)

    # 与 /vms 同一套：``visible_owners`` 返回的是「能看哪些归属人」的集合
    # （``None`` = 不限制），租户 shared / 租户管理员能看到同租户的容器。
    visible = await security.visible_owners(user)
    # 容器同样要在每行回填归属人（见 /vms 的说明），
    # 否则管理员在这一页看不出哪台是「无人认领」的
    owners = await ownership.owners_map_for(ownership.KIND_CT)
    # 「连接 + VMID」索引：迁移过的容器归属行还挂在旧节点下（见 /vms 同一段说明）
    owner_index = ownership.identity_index(owners)
    # 运维代管（P2-7）：与 /vms 同一口径 —— 代管人在列表里也要看到自己代管的容器
    stewards = await ownership.guest_stewards_map()
    steward_index = ownership.identity_index(stewards)

    def _owner_of(item: Dict[str, Any]) -> str:
        conn = str(item.get("connection_id") or "")
        vmid = str(item.get("vmid") or "")
        found = owners.get(ownership.vm_ref(conn, str(item.get("node") or ""), vmid))
        if found:
            return found
        return owner_index.get((conn, vmid)) or owner_index.get(("-", vmid)) or ""

    def _steward_of(item: Dict[str, Any]) -> str:
        conn = str(item.get("connection_id") or "")
        vmid = str(item.get("vmid") or "")
        found = stewards.get(ownership.vm_ref(conn, str(item.get("node") or ""), vmid))
        if found:
            return found
        return steward_index.get((conn, vmid)) or steward_index.get(("-", vmid)) or ""

    region_admin = security.is_region_admin(user)
    me = str(user.get("username") or "")
    if visible is not None:
        if region_admin:
            # 区域管理员看本区域全部容器（与 /vms 同口径）
            result = [
                c
                for c in result
                if security.region_in_scope(user, str(c.get("connection_region") or ""))
            ]
        else:
            # ``sees`` 而不是 ``== visible``：集合永远不等于字符串（见 /vms 同段）
            result = [
                c
                for c in result
                if ownership.sees(visible, _owner_of(c)) or _steward_of(c) == me
            ]
    if visible is None or region_admin or len(visible) > 1:
        # 区域管理员同样要看得到归属人（理由见 /vms 那段）；
        # 能看到同租户别人容器的人（``len(visible) > 1``）同理。
        for item in result:
            item["owner"] = _owner_of(item) or None
    can_see_all_guests = visible is None or region_admin or len(visible) > 1
    for item in result:
        steward = _steward_of(item)
        if steward and (can_see_all_guests or steward == me):
            item["steward"] = steward
    for item in result:
        item.pop("connection_region", None)

    result.sort(key=lambda c: (c.get("node") or "", c.get("vmid") or 0))

    # 来源模板：与 /vms 同一列。容器的来源有两类来路 —— 克隆自某台模板机，或者
    # 直接用系统模板（vztmpl）新建；判定都在 guest_created 里，这里只负责补名字：
    # 模板机的名字取自本页清单（它也在这份 cluster_resources 里，不必再问 PVE），
    # 模板文件名则直接来自建机审计的 detail。
    if result and not summary:
        sources = await guest_created.lxc_sources_for(result)
        if sources:
            names = {
                (
                    str(item.get("connection_id") or ""),
                    str(item.get("node") or ""),
                    int(item.get("vmid") or 0),
                ): str(item.get("name") or "")
                for item in result
            }
            for item in result:
                key = (
                    str(item.get("connection_id") or ""),
                    str(item.get("node") or ""),
                    int(item.get("vmid") or 0),
                )
                source = sources.get(key)
                if not source:
                    continue
                origin_node = str(source.get("node") or "")
                origin_vmid = int(source.get("vmid") or 0)
                item["source_template"] = {
                    "node": origin_node,
                    "vmid": origin_vmid,
                    # 克隆来的取来源机的名字；模板文件来的直接用文件名（此时
                    # origin_vmid 是 0，界面只显示名字）。
                    "name": str(source.get("file") or "")
                    or names.get((key[0], origin_node, origin_vmid), ""),
                }

    result = guestquery.filter_rows(
        result,
        status=status,
        tag=tag,
        q=q,
        owner=owner,
        refs=[item for item in refs.split(",") if item.strip()] if refs else None,
        include_templates=include_templates,
    )
    result = guestquery.sort_rows(
        result,
        sort=sort,
        order=order,
        pins=[item for item in pins.split(",") if item.strip()] if pins else None,
    )
    result = guest_summary_rows(result) if summary else result
    return paginate_rows(result, response, limit, page=page, page_size=page_size)


@router.get("/lxc/templates")
async def list_container_templates(
    node: str = Query(..., description="节点名"),
    include_hidden: bool = Query(
        False,
        description="包含已下线模板（仅 template.manage）；普通用户传了会 403",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("ct.create")),
) -> List[Dict[str, Any]]:
    """节点上可用的容器模板（``vztmpl``），供创建向导选择。

    扫描该节点所有**内容类型含 vztmpl** 的存储；单个存储读失败只跳过它。
    已下线模板对普通用户不返回；管理员传 ``include_hidden`` 后仍能看到，
    条目带 ``hidden=true``。
    """
    # 单测直接调用时默认值还是 FastAPI 的 Query 对象；先收敛成布尔
    include_hidden = include_hidden is True
    if include_hidden and not template_visibility.can_bypass(user):
        raise HTTPException(status_code=403, detail="只有模板管理员可以查看已下线模板")

    client = get_client()
    try:
        storages = await client.storages(node)
    except ProxmoxError as exc:
        _raise(exc)

    cid = requested_connection() or str(store.get_active_connection_id() or "")
    output: List[Dict[str, Any]] = []
    for storage in storages or []:
        name = storage.get("storage")
        if not name:
            continue
        contents = (storage.get("content") or "").split(",")
        if "vztmpl" not in contents:
            continue
        shared = pve_flag(storage.get("shared", 0)) == 1
        try:
            items = await client.storage_content(node, name, content="vztmpl")
        except ProxmoxError:
            continue
        for item in items or []:
            volid = item.get("volid", "")
            output.append(
                {
                    "volid": volid,
                    "storage": name,
                    "name": volid.split("/")[-1] if "/" in volid else volid,
                    "size": item.get("size"),
                    "ctime": item.get("ctime"),
                    # 身份判定需要：共享存储按 volid 通配，本地存储按节点区分
                    "node": node,
                    "shared": shared,
                    "connection_id": cid,
                }
            )

    output.sort(key=lambda i: (i.get("name") or ""))
    return await template_visibility.apply(
        output,
        include_hidden=include_hidden,
        guest_type=template_visibility.KIND_LXC,
    )


@router.get("/lxc/{node}/{vmid}")
async def get_container(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> Dict[str, Any]:
    client = get_client()

    try:
        config, status = await asyncio.gather(
            client.lxc_config(node, vmid),
            client.lxc_status(node, vmid),
        )
    except ProxmoxError as exc:
        await _raise_guest_read_error(client, node, vmid, "lxc", exc)

    config = config or {}
    status = status or {}

    rootfs = vmconfig.parse_lxc_rootfs(config)
    mounts = vmconfig.parse_lxc_mounts(config)
    networks = vmconfig.parse_lxc_networks(config)

    # 来源模板：克隆 / 重装会在审计里留下来源机器；用系统模板新建的容器没有来源
    # 机器，来源就是配置里的 ostemplate（模板**文件**）。两样都没有时留 None ——
    # 那是「确实没有来源」，不是「没查到」。
    source = await guest_created.source_of(_op_connection(), node, vmid, "lxc")
    source_template: Optional[Dict[str, Any]] = None
    if source.get("vmid"):
        origin_node = str(source.get("node") or node)
        source_template = {
            "node": origin_node,
            "vmid": int(source["vmid"]),
            "name": await _template_name(client, origin_node, int(source["vmid"])),
        }
    else:
        file_name = guest_created.template_file_name(config.get("ostemplate"))
        if file_name:
            # vmid 留 0：模板文件不是一台机器，界面据此只显示名字、不拼 ``#0``
            source_template = {"node": "", "vmid": 0, "name": file_name}

    # 面板登记的操作态（与虚拟机详情同一口径，见 vms._op_kind_of）：
    # ``status/current`` 在启停过程中仍是旧值，只有它能证明「正在重启 / 关机」。
    entry = await _op_entry(_op_connection(), node, vmid)
    op_kind = str(entry.get("kind") or "") or None

    return {
        "node": node,
        "vmid": vmid,
        "name": config.get("hostname") or status.get("name") or f"CT {vmid}",
        "hostname": config.get("hostname", ""),
        "type": "lxc",
        "template": pve_flag(config.get("template", 0)) == 1,
        # 容器没有 qmpstatus，故只做「创建 / 启动中的空壳」翻译，不做挂起纠正
        "status": guest_ops.display_status(
            status.get("status", "unknown"), None, op_kind
        ),
        # 操作态与开始时间：详情页据此把徽标换成「重启中 / 关机中」，并能算出
        # 是否「耗时较长」。列表页已有同一份，详情页不接的话点进去徽标会消失。
        "operation": op_kind,
        "operation_started_at": entry.get("started_at") if op_kind else None,
        "uptime": status.get("uptime"),
        # 创建时间：详情本来就已经把 config 取在手里了，这里是零成本
        "created": await guest_created.resolve(
            _op_connection(), node, vmid, "lxc", config
        ),
        "cpu": status.get("cpu"),
        "cpus": config.get("cores"),
        "maxcpu": config.get("cores"),
        "mem": status.get("mem"),
        "maxmem": status.get("maxmem") or config.get("memory"),
        # 与 QEMU 相反：容器的 status.disk / maxdisk 是**真实**用量，可以直接用
        "disk": status.get("disk"),
        "maxdisk": status.get("maxdisk"),
        "swap": status.get("swap"),
        "maxswap": status.get("maxswap") or config.get("swap"),
        "netin": status.get("netin"),
        "netout": status.get("netout"),
        "diskread": status.get("diskread"),
        "diskwrite": status.get("diskwrite"),
        "lock": status.get("lock"),
        "config": config,
        "rootfs": rootfs,
        "mounts": mounts,
        "networks": networks,
        "unprivileged": pve_flag(config.get("unprivileged", 0)) == 1,
        "features": config.get("features", ""),
        "ostemplate": config.get("ostemplate", ""),
        "tags": config.get("tags", ""),
        "description": config.get("description", ""),
        "nameserver": config.get("nameserver", ""),
        "searchdomain": config.get("searchdomain", ""),
        "ssh_keys_set": bool(config.get("ssh-public-keys")),
        # 来源模板；新建（直接用系统模板）时是模板文件名，克隆时是模板机
        "source_template": source_template,
    }


@router.get("/lxc/{node}/{vmid}/pending")
async def get_container_pending(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        return await client.lxc_pending(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


@router.get("/lxc/{node}/{vmid}/rrddata")
async def get_container_rrddata(
    node: str,
    vmid: int,
    timeframe: str = Query(default="hour", pattern="^(hour|day|week|month|year)$"),
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        return await client.lxc_vm_rrddata(node, vmid, timeframe)
    except ProxmoxError as exc:
        _raise(exc)


# ============================================================== create path
def _require_ct_name(raw: Any, vmid: Optional[int] = None) -> str:
    """建容器 / 克隆前按 PVE 的 DNS 名称规则挡住非法主机名。"""
    try:
        return guestname.validate_ct(str(raw or ""), vmid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _ct_name_error(raw: Any, vmid: Optional[int] = None) -> str:
    """本地放行但 PVE 仍因名称拒绝时的兜底文案。"""
    return guestname.ct_name_error(str(raw or ""), vmid)


@router.get("/lxc/quota")
async def get_lxc_quota(
    user: Dict[str, Any] = Depends(security.get_current_user),
) -> Dict[str, Any]:
    """容器下发额度的读数（配额 / 已用 / 可下发 / 我还能不能建）。

    与虚拟机的 ``/vms/quota`` 是**两份独立额度**：容器堆满不会占用虚拟机额度。
    """
    return await quota.usage(user, "lxc")


@router.post("/lxc")
async def create_container(
    payload: LxcCreateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.create")),
) -> Dict[str, Any]:
    client = get_client()
    payload.hostname = _require_ct_name(payload.hostname, payload.vmid)

    # 范围校验：与创建虚拟机同一口径（区域 + 节点可见性），否则换个节点名
    # 就能把容器建到特殊项目节点上
    connection_id = _op_connection()
    security.ensure_region_allowed(user, connection_id)
    await security.ensure_node_allowed(user, connection_id, payload.node)

    # 容器走自己的额度（与虚拟机额度分开记账）
    await quota.enforce_for_create(user, request, "lxc")
    # 资源额度（按所有者分配）：核数 / 内存 / 磁盘（rootfs + 各挂载点）
    await quota.enforce_create(
        user,
        request,
        "ct",
        spec={
            "cores": payload.cores,
            "memory_mb": payload.memory,
            "disk_gb": payload.rootfs + sum(mount.size for mount in payload.mounts),
        },
    )

    return await _create_lxc_core(payload, request, user, client)


def _is_dhcp(value: Any) -> bool:
    """这个 IP 取值是不是「自动获取」。空串按 DHCP 处理（与 format 层一致）。"""
    text = str(value or "").strip().lower()
    return not text or text in ("dhcp", "auto")


async def _assign_dhcp_ips(
    payload: LxcCreateRequest, user: Dict[str, Any], vmid: int
) -> List[ippool.Allocation]:
    """把容器 ``netN`` 里的 ``ip=dhcp`` 换成地址池中的一个空闲静态地址。

    容器没有 cloud-init，IP 直接写在网卡行里 —— 所以分配结果就是最终下发值
    （``ip=<地址>/<掩码>`` 加 ``gw=<网关>``），地址池的占用判定下一轮扫描就能
    从 PVE 配置里读到它（见 :mod:`app.ippool`）。

    没有匹配的池时保持 DHCP（存量环境可能没配池）；有池但满了由
    :class:`ippool.PoolExhausted` 抛给调用方，不静默退回外部 DHCP。
    """
    if not payload.networks:
        # 与 build_lxc_config 的默认行为对齐：没填网卡也至少给一张 net0。
        # 先建出来，自动分配到的地址才有地方落。
        payload.networks = [LxcNetworkSpec()]

    targets = [i for i, net in enumerate(payload.networks) if _is_dhcp(net.ip)]
    if not targets:
        return []

    allocations = await ippool.allocate(
        [
            ippool.PoolScope(
                bridge=str(payload.networks[i].bridge or ""),
                vlan=payload.networks[i].vlan_tag,
                pool_id=payload.networks[i].pool_id,
            )
            for i in targets
        ],
        owner_scope=security.visible_owner(user),  # 写入语义：归属只能记一个人
        node=str(payload.node or ""),
        connection_id=_op_connection(),
        vmid=int(vmid),
        guest_type="lxc",
    )

    assigned: List[ippool.Allocation] = []
    for index, allocation in zip(targets, allocations):
        if allocation is None:
            continue
        net = payload.networks[index]
        net.ip = allocation.cidr
        if allocation.gateway and not str(net.gateway or "").strip():
            net.gateway = allocation.gateway
        assigned.append(allocation)
    if assigned:
        logger.info(
            "容器 %s/%s 的 DHCP 地址来自地址池：%s",
            payload.node,
            vmid,
            ", ".join(item.cidr for item in assigned),
        )
    return assigned


async def _create_lxc_core(
    payload: LxcCreateRequest,
    request: Request,
    user: Dict[str, Any],
    client: Any,
) -> Dict[str, Any]:
    """单台容器创建主体（不含范围 / 额度预检），供单台与批量入口共用。"""
    # 单台入口已在最前面校验过；批量入口逐台走到这里也要过同一道闸。
    payload.hostname = _require_ct_name(payload.hostname, payload.vmid)
    # 已下线模板：普通用户直接调接口也不能用；管理员不受限制。
    if payload.ostemplate and not template_visibility.can_bypass(user):
        if await template_visibility.is_hidden(
            connection_id=_op_connection(),
            node=payload.node,
            volid=payload.ostemplate,
        ):
            raise HTTPException(status_code=403, detail="该模板已下线，暂不可用")
    # 主 IP 地址数额度（每台新容器按一条主地址计）
    await quota.enforce_ip_create(user)
    # 根盘下限：解包系统模板本身就要 1~3G，给到 0 或 1G 时 pct 会在解包阶段
    # 失败，容器建出来也起不来。规格里的最小盘是 20G，这一项只挡手填。
    if int(payload.rootfs) < diskspec.MIN_LXC_ROOTFS_GB:
        raise ProxmoxError(
            f"容器根盘至少需要 {diskspec.MIN_LXC_ROOTFS_GB}G，"
            f"当前填写 {int(payload.rootfs)}G —— 系统模板解包后装不下。",
            status_code=400,
            code="ct_rootfs_too_small",
        )

    # 与虚拟机同口径：没单独填 DNS 就套面板默认 DNS，免得容器起来后
    # 只拿到路由器 RA 下发的「假 IPv6」DNS，域名全解析不了。
    if payload.setup:
        payload.setup.nameserver = await defaults.effective_dns(
            payload.setup.nameserver
        )

    vmid = payload.vmid
    if not vmid:
        try:
            vmid = await client.nextid()
        except ProxmoxError as exc:
            _raise(exc)

    # --- DHCP → 地址池 ------------------------------------------------
    # 容器选 DHCP 时同样由面板从地址池分配静态地址，而不是问外部 DHCP 服务器。
    try:
        await _assign_dhcp_ips(payload, user, vmid)
    except ippool.PoolExhausted as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    config = vmconfig.build_lxc_config(payload, vmid=vmid)

    try:
        result = await client.lxc_create(payload.node, config)
    except ProxmoxError as exc:
        # 建机没成功：释放刚占住的池地址
        await ippool.release_guest(_op_connection(), payload.node, vmid)
        await security.audit(
            request, user, "ct.create", target=f"{payload.node}/{vmid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(exc.message, str(exc)):
            raise HTTPException(
                status_code=400, detail=_ct_name_error(payload.hostname, vmid)
            ) from exc
        _raise(exc)

    upid = result if isinstance(result, str) else (result or {}).get("task", "")

    # 「创建中」：PVE 要先把 config 写出来，容器才会出现在 /cluster/resources 里，
    # 而解包系统模板往往要十几秒。这段空窗里列表根本没有这台机器，用户会以为
    # 下发失败。登记之后列表先插一行「创建中」（名称用面板登记的 hostname），
    # 任务结束或 TTL 到点自动清掉。与虚拟机 create / clone 同一口径。
    if isinstance(upid, str) and upid.startswith("UPID:"):
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id=_op_connection(),
            node=payload.node,
            vmid=vmid,
            name=payload.hostname,
            upid=upid,
            username=str(user.get("username") or ""),
            guest_type="lxc",
        )

    # 口令 / 公钥是敏感值，审计里只记「有没有设」
    await security.audit(
        request, user, "ct.create", target=f"{payload.node}/{vmid}",
        detail={
            "hostname": payload.hostname,
            "ostemplate": payload.ostemplate,
            "rootfs": f"{payload.storage}:{payload.rootfs}",
            "cores": payload.cores,
            "memory": payload.memory,
            "unprivileged": payload.unprivileged,
            "password_set": bool(payload.setup and payload.setup.password),
            "ssh_keys_set": bool(payload.setup and payload.setup.ssh_keys),
        },
    )

    await ownership.claim(
        ownership.KIND_CT,
        ownership.vm_ref(_op_connection(), payload.node, vmid),
        str(user.get("username") or ""),
    )

    # 创建时间：面板自己记一份（PVE 的 meta.ctime 建机瞬间可能还没写好，
    # 见 app/guest_created.py）
    await guest_created.record(
        _op_connection(),
        payload.node,
        vmid,
        "lxc",
        source="create",
        username=str(user.get("username") or ""),
    )

    # 新容器可能复用了回收的 VMID：旧的 IP 记录若还留着（面板外删除、面板重启
    # 之类会留下），会贴到这台新容器上。清一次，让列表从它自己的 netN 重新解析
    # —— 否则「刚建出来的容器显示着别人的地址」。
    await guestip.forget(_op_connection(), payload.node, vmid, "lxc")
    # 系统类型缓存（单台 6 小时）：回收号上的上一台可能是另一种发行版（实测
    # 108 从 ubuntu 换成 centos 后图标仍停在 ubuntu），不清就会画错图标
    guestostype.forget(_op_connection(), payload.node, "lxc", vmid)
    # 同一个号的上一个占用者若是面板外删的，删除接口不会跑；这里兜底清一次置顶
    # 与收藏，保证新容器默认未收藏、未置顶。
    await prefs.forget_guest_refs(_op_connection(), payload.node, vmid)

    # 下发通知：容器没有 cloud-init，root 口令只在这次创建时存在 ——
    # 这条消息（以及它触发的邮件）往往就是用户拿到它的唯一机会。
    #
    # 走虚拟机那条后台通道（``vms._spawn_deploy_notice``）：通知里除了写站内信
    # 还会发 SMTP 邮件，收件服务器慢一点就是几秒到几十秒。挂在请求路径上的话，
    # 创建接口明明早就拿到 UPID 了，界面却还卡在「提交中」—— 用户自然也就看不到
    # 「创建中 → 运行中」那段变化（这正是「没有状态变化」的根因之一）。
    _spawn_deploy_notice(
        user,
        guestnotify.from_lxc_request(
            payload,
            node=payload.node,
            vmid=vmid,
            origin=str(payload.ostemplate or ""),
        ),
    )

    # IP 回填：建机任务跑完再解析一次并落库。
    #
    # 不这么做的话，容器起来之后要等**周期性**预热（``guest_ip_warm``，默认
    # 120 秒一轮）才会有一条可用的落库记录；而列表内的现场解析对容器是
    # 「进容器里执行 ip」，刚起来的容器几乎必然超过 1.2 秒的超时上限 ——
    # 于是用户看到的就是「IP 列空着，要等一两分钟才冒出来」。
    #
    # 同样丢后台：``vzcreate`` 解包系统模板要十几秒，不能让创建响应等它。
    _spawn_ip_warm(
        client,
        {
            "connection_id": _op_connection(),
            "node": payload.node,
            "vmid": vmid,
            "type": "lxc",
            "upid": upid,
        },
    )

    return {
        "task": upid,
        "vmid": vmid,
        "node": payload.node,
        "type": "lxc",
        # 挂载点逐块结果：挂载点随容器创建一起下发，建单成功即全部生效；
        # 仍然按块列出来，前端才能和虚拟机一样给出「每块硬盘」的结果反馈。
        "disk_results": [
            {
                "index": index,
                "storage": mount.storage,
                "size": int(mount.size),
                "key": mount.interface or f"mp{index}",
                "mount": mount.mp,
                "ok": True,
                "error": "",
            }
            for index, mount in enumerate(payload.mounts)
        ],
    }


@router.post("/lxc/batch")
async def create_containers_batch(
    payload: LxcBatchCreateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.create")),
) -> Dict[str, Any]:
    """一次下发多台容器。语义与虚拟机的 ``/vms/batch`` 完全一致。"""
    username = str(user.get("username") or "")
    batch_id = payload.batch_id or batchcreate.new_batch_id()
    cached = batchcreate.cached_batch(username, batch_id)
    if cached is not None:
        return cached

    client = get_client()
    connection_id = _op_connection()
    security.ensure_region_allowed(user, connection_id)
    for item in payload.items:
        await security.ensure_node_allowed(user, connection_id, item.node)

    await quota.enforce_for_create(user, request, "lxc", count=len(payload.items))
    specs = [
        {
            "cores": item.cores,
            "memory_mb": item.memory,
            "disk_gb": item.rootfs + sum(mount.size for mount in item.mounts),
        }
        for item in payload.items
    ]
    await quota.enforce_batch_create(user, request, "ct", specs)

    try:
        await batchcreate.allocate_vmids(client, payload.items)
    except ProxmoxError as exc:
        _raise(exc)

    result = await batchcreate.run_batch(
        batch_id=batch_id,
        kind="lxc",
        items=payload.items,
        create_one=lambda item: _create_lxc_core(item, request, user, client),
        stop_on_error=payload.stop_on_error,
    )
    batchcreate.remember_batch(username, batch_id, result)
    return result


# ============================================================== power paths
@router.post("/lxc/{node}/{vmid}/status/{action}")
async def container_power(
    node: str,
    vmid: int,
    action: str,
    request: Request,
    payload: Optional[PowerRequest] = None,
    user: Dict[str, Any] = Depends(security.require_permission("ct.power")),
) -> Dict[str, Any]:
    # 容器支持与虚拟机同一组动作；没有 qemu 的「hibernate」
    allowed = {"start", "stop", "shutdown", "reboot", "suspend", "resume"}
    if action not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的操作：{action}。可用操作：{', '.join(sorted(allowed))}",
        )

    payload = payload or PowerRequest()
    client = get_client()

    try:
        result = await client.lxc_power(
            node, vmid, action, timeout=payload.timeout, force_stop=payload.force_stop
        )
    except ProxmoxError as exc:
        if exc.status_code == 500 and action in ("stop", "shutdown"):
            detail = exc.message.lower()
            if "not running" in detail or "is not running" in detail:
                return {"task": None, "note": "容器未在运行"}
        await security.audit(
            request, user, f"ct.{action}", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 与虚拟机同一套操作态（见 app/guest_ops）：PVE 的 status 在过程中仍是
    # running（关机要等容器真正退出才变 stopped），reboot 更是连 lock 都不挂。
    # 不登记的话，用户点完容器重启只会看到「运行中」不变。
    #
    # 优雅关机与强制停止分开登记，理由同 vms.py：「关机」是通知容器自己停，
    # 「停止」是直接掐掉，都写成「正在停止」会让人以为系统被强杀了。
    #
    # 挂起 / 恢复**不登记**：PVE 的 vzstart/vzsuspend 走 CRIU checkpoint，实测
    # 这台 PVE 上直接失败（``lxc-checkpoint ... failed``），登记一个注定失败的
    # 中间态只会误导。容器没有 qmpstatus，那套判据也不适用。
    if action == "shutdown":
        op_kind = (
            guest_ops.KIND_STOPPING
            if payload.force_stop
            else guest_ops.KIND_SHUTTING_DOWN
        )
    else:
        op_kind = {
            "start": guest_ops.KIND_STARTING,
            "stop": guest_ops.KIND_STOPPING,
            "reboot": guest_ops.KIND_REBOOTING,
        }.get(action)
    if op_kind and isinstance(task, str) and task.startswith("UPID:"):
        await guest_ops.record(
            op_kind,
            connection_id=_op_connection(),
            node=node,
            vmid=vmid,
            upid=task,
            username=str(user.get("username") or ""),
            guest_type="lxc",
        )
    await security.audit(request, user, f"ct.{action}", target=f"{node}/{vmid}")
    # 开机 / 重启后再确认一次系统信息（同 vms.vm_power：失败只保留上一次快照）
    if action in ("start", "reboot", "resume"):
        await guest_osinfo.capture(
            node,
            vmid,
            kind="lxc",
            conn_id=_op_connection(),
            reason=f"power.{action}",
            actor=str(user.get("username") or ""),
            restore_os=True,
        )
        # 起来之后立刻把地址捡回来：容器停机期间进不去，列表里那一列是空的
        # （或者旧地址）。等周期预热的话要一两分钟，用户会以为没配好。
        _spawn_ip_warm(
            client,
            {
                "connection_id": _op_connection(),
                "node": node,
                "vmid": vmid,
                "type": "lxc",
                "upid": task if isinstance(task, str) else "",
            },
        )
    return {"task": task}


@router.delete("/lxc/{node}/{vmid}")
async def delete_container(
    node: str,
    vmid: int,
    request: Request,
    purge: bool = True,
    force: bool = False,
    user: Dict[str, Any] = Depends(security.require_permission("ct.delete")),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    client = get_client()

    # 与虚拟机同一口径：运行中先拒绝，除非显式 force
    try:
        status = await client.lxc_status(node, vmid)
        if status.get("status") == "running" and not force:
            raise HTTPException(
                status_code=409,
                detail=f"容器 {vmid} 正在运行，请先关机后再删除",
            )
    except ProxmoxError:
        pass  # 探测失败就让删除请求自己决定

    try:
        result = await client.lxc_destroy(node, vmid, purge=purge, force=force)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "ct.delete", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise_guest_delete_error(node, vmid, exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 「删除中」：销毁是异步任务，容器还要过一会儿才从列表里消失。
    # 与虚拟机同一口径（见 vms.py 的删除路径）。
    if isinstance(task, str) and task.startswith("UPID:"):
        await guest_ops.record(
            guest_ops.KIND_DELETING,
            connection_id=_op_connection(),
            node=node,
            vmid=vmid,
            upid=task,
            username=str(user.get("username") or ""),
            guest_type="lxc",
        )
    await security.audit(request, user, "ct.delete", target=f"{node}/{vmid}")
    # 容器同样可能被登记成受管主机（手工添加并绑定了这台容器的场景）：机器已经
    # 没了，它在「SSH 安全 / 登录审计 / 端口进程 / 安全基线」里的数据也一并清掉。
    # 与虚拟机一样紧贴 destroy 之后执行 —— 后面的善后步骤任何一步抛错都不该让
    # 这一步走不到（容器没清理掉的接口以前根本没有这一步）。
    await _purge_managed_vm(vmid, node)
    # 连同创建时间记录一起删：VMID 回收后旧记录会贴到新建的同号容器上
    await guest_created.drop_record(_op_connection(), node, vmid, "lxc")
    # 同虚拟机：IP 缓存一并清掉，免得贴在重建的同号容器上
    await guestip.forget(_op_connection(), node, vmid, "lxc")
    # 系统类型缓存（6 小时）同理：同号重建的容器若换了发行版，图标会一直错
    guestostype.forget(_op_connection(), node, "lxc", vmid)
    # 地址池的分配登记同样释放（见 app.ippool 的「分配登记」一节）
    await ippool.release_guest(_op_connection(), node, vmid)
    # 归属记录不删的话额度不会还给用户（见 ownership.forget_guest 的说明）；
    # 读数缓存也要主动作废，否则删除后几秒内额度读数仍是旧的。
    await ownership.forget_guest(_op_connection(), node, vmid)
    # 置顶 / 收藏也按 vmid 记账：不清掉的话，同号的新容器会继承旧容器的
    # 星标与置顶状态（见 prefs.forget_guest_refs 的说明）
    await prefs.forget_guest_refs(_op_connection(), node, vmid)
    # 面板备注同理（手动 IP / 系统标识）：同号的新容器不该继承旧容器的系统标识
    await drop_vm_meta(_op_connection(), node, vmid)
    # 刚实测到的状态缓存也要丢：VMID 会被回收，否则同号的新容器一出生就
    # 带着上一台的「已关机 / 运行中」（见 guest_ops.authoritative_status）。
    guest_ops.forget_status(_op_connection(), node, vmid)
    quota.invalidate()
    return {"task": task}


# ======================================================= ownership (admin)
@router.get("/lxc/{node}/{vmid}/owner")
async def get_container_owner(
    node: str,
    vmid: int,
    connection_id: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(security.require_permission("ct.assign")),
) -> Dict[str, Any]:
    # 目录里标注了「仅管理员 / 区域管理员」（见 security.PERMISSION_ROLES）：
    # 库里可能还存着授予过普通角色的历史角色，光靠界面置灰挡不住这里
    security.ensure_permission_role(user, "ct.assign")
    conn = connection_id or _op_connection()
    ref = ownership.vm_ref(conn, node, vmid)
    return {
        "node": node,
        "vmid": vmid,
        "owner": await ownership.get_owner_for(ownership.KIND_CT, ref),
        # 代管人不参与归属判定，但界面要能在同一个弹窗里显示 / 撤销他
        "steward": await ownership.get_guest_steward(
            ownership.KIND_CT, conn, node, vmid
        ),
    }


@router.put("/lxc/{node}/{vmid}/owner")
async def set_container_owner(
    node: str,
    vmid: int,
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.assign")),
) -> Dict[str, Any]:
    """把容器指派给某个用户；``username`` 为空表示清除归属。

    ``role=steward`` 时只写运维代管（不改归属），与虚拟机端点同一套语义。
    """
    security.ensure_permission_role(user, "ct.assign")
    role = str(payload.get("role") or "owner").strip().lower()
    if role not in ("owner", "steward"):
        raise HTTPException(status_code=400, detail="role 只能是 owner 或 steward")

    conn_id = payload.get("connection_id") or _op_connection()
    ref = ownership.vm_ref(conn_id, node, vmid)
    current = await ownership.get_owner_row(ownership.KIND_CT, ref)

    if role == "steward":
        result = await guestguard.set_guest_steward(
            user,
            request,
            kind=ownership.KIND_CT,
            connection=conn_id,
            node=node,
            vmid=vmid,
            steward=payload.get("steward"),
            owner_tenant=str((current or {}).get("tenant_id") or ""),
            action_prefix="ct",
            reason=payload.get("reason"),
        )
        return {
            "node": node,
            "vmid": vmid,
            "owner": (current or {}).get("username") or None,
            **result,
        }

    username = str(payload.get("username") or "").strip()
    target: Optional[Dict[str, Any]] = None
    if username:
        target = await store.get_user(username)
        if not target:
            raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")

    # 租户管理员只能在本租户内改派（机器与目标人都要在本租户），
    # 区域管理员同理（可见区域内其它租户的机器，但不能跨租户搬运）；
    # 且必须在 transfer 之前判定 —— 写完再拒绝机器已经换主人了。
    if security.is_tenant_admin(user) or security.is_region_admin(user):
        security.ensure_can_assign_in_tenant(
            user, (current or {}).get("tenant_id"), target
        )
    # 代管人不能自己把机器转走（与 /vms 同一条边界，理由见那里）
    await guestguard.ensure_can_transfer_ownership(
        user, ownership.KIND_CT, conn_id, node, vmid
    )
    # 走归属变更的唯一入口：它同时负责清理升级前记在 KIND_VM 下的「幽灵」旧记录、
    # 清掉这台容器的快照标记、作废按人分档的读缓存（见 ownership.transfer_guest）。
    result = await ownership.transfer_guest(ownership.KIND_CT, ref, username)

    await security.audit(
        request, user, "ct.assign" if username else "ct.unassign",
        target=f"{node}/{vmid}",
        detail={
            "username": username or None,
            "type": "lxc",
            "previous": result.get("previous") or None,
            "snapshots_removed": result.get("snapshots_removed") or 0,
            "active_alerts_moved": result.get("active_alerts_moved") or 0,
            "frp_rules_suspended": result.get("frp_rules_suspended") or 0,
            "reason": str(payload.get("reason") or "").strip() or None,
        },
    )
    return {
        "node": node,
        "vmid": vmid,
        "owner": username or None,
        "previous": result.get("previous") or None,
        # 改派不改代管：把当前代管人一起带回去，界面不用再读一次
        "steward": await ownership.get_guest_steward(
            ownership.KIND_CT, conn_id, node, vmid
        ),
    }


# =========================================================== config / edits
@router.put("/lxc/{node}/{vmid}/config")
async def update_container_config(
    node: str,
    vmid: int,
    payload: LxcConfigUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    client = get_client()
    data = payload.model_dump(exclude_none=True)
    if not data:
        raise HTTPException(status_code=400, detail="没有需要更新的配置项")

    # 容器的主机名就是它的「名字」，PVE 按 DNS 名称校验。先本地挡住并给出可照着
    # 改的提示，别让用户直面 "value does not look like a valid DNS name"。
    raw_hostname = data.get("hostname")
    if isinstance(raw_hostname, str) and raw_hostname.strip():
        try:
            data["hostname"] = guestname.validate(
                raw_hostname,
                label=i18n.pick("容器主机名", "container hostname"),
                fallback=f"ct-{vmid}",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- 改核数 / 内存 / 顺手加个挂载点：同样吃额度 -----------------------
    # 容器没有 sockets，读数里的 ``maxcpu`` 就是核数本身，所以请求里给的绝对值
    # 就是改完之后的值，不必再读一次配置。
    after: Dict[str, Any] = {}
    for key, field in (("cores", "cores"), ("memory", "memory_mb")):
        if key in data:
            try:
                after[field] = int(data[key])
            except (TypeError, ValueError):
                pass

    add: Dict[str, Any] = {}
    new_disk_keys = [
        str(key) for key in data if key == "rootfs" or _has_digit_suffix(str(key), "mp")
    ]
    if new_disk_keys:
        try:
            current_config = await client.lxc_config(node, vmid) or {}
        except ProxmoxError as exc:
            _raise(exc)
        # rootfs 一定已存在（PVE 也不接受从配置改容量），真正会新增的是 mpN
        added_gb = sum(
            vmconfig.disk_value_gb(data[key]) or 0.0
            for key in new_disk_keys
            if key not in current_config
        )
        if added_gb > 0:
            add["disk_gb"] = int(round(added_gb))

    if after or add:
        await quota.enforce_grow(
            user, request, "ct", "ct.config.update", node, vmid, add=add, after=after
        )

    try:
        result = await client.lxc_set_config(node, vmid, data)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "ct.config.update", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        # 兜底：本地校验与 PVE 规则不一致时，同样换成能看懂、能照做的提示。
        if pve_errors.is_invalid_name(exc.message, str(exc)):
            raise HTTPException(
                status_code=400,
                detail=guestname.invalid_message(
                    str(data.get("hostname") or ""),
                    i18n.pick("容器主机名", "container hostname"),
                    fallback=f"ct-{vmid}",
                ),
            ) from exc
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "ct.config.update", target=f"{node}/{vmid}", detail=data
    )
    return {"task": task}


@router.post("/lxc/{node}/{vmid}/config")
async def set_container_config_post(
    node: str,
    vmid: int,
    payload: LxcConfigUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """Alias for clients that send the raw config as a POST body."""
    return await update_container_config(node, vmid, payload, request, user)


# ------------------------------------------------------- 硬件增删（网卡 / 挂载点）
async def _set_hardware(
    client: Any,
    request: Request,
    user: Dict[str, Any],
    node: str,
    vmid: int,
    action: str,
    key: str,
    data: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        result = await client.lxc_set_config(node, vmid, data)
    except ProxmoxError as exc:
        await security.audit(
            request, user, action, target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, action, target=f"{node}/{vmid}", detail=data
    )
    return {"task": task, "key": key, "value": data.get(key)}


@router.post("/lxc/{node}/{vmid}/hardware/network")
async def add_container_network(
    node: str,
    vmid: int,
    payload: LxcAddNetwork,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    client = get_client()
    try:
        config = await client.lxc_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if payload.interface:
        key = payload.interface
        if not _has_digit_suffix(key, "net"):
            raise HTTPException(status_code=400, detail=f"{key} 不是合法的网卡键名")
        if key in config:
            raise HTTPException(status_code=409, detail=f"槽位 {key} 已被占用")
    else:
        try:
            key = vmconfig.next_free_key("net", config, 32)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    index = int(key[3:]) if key[3:].isdigit() else 0
    spec = LxcAddNetwork(**payload.model_dump(exclude_none=True))
    if not spec.name:
        # 容器内的接口名必须唯一，按槽位号顺序分配 eth0 / eth1 …
        spec.name = f"eth{index}"
    value = vmconfig.format_lxc_network_spec(spec, index=index)
    return await _set_hardware(
        client, request, user, node, vmid, "ct.network.add", key, {key: value}
    )


@router.post("/lxc/{node}/{vmid}/hardware/mount")
async def add_container_mount(
    node: str,
    vmid: int,
    payload: LxcAddMount,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """给容器加一个挂载点（``mpN``）。

    挂载点**不能**删掉 rootfs，所以只挑 mpN 的空位；键名与容器内路径都由
    调用方给（路径是业务语义，猜不出来）。
    """
    client = get_client()
    try:
        config = await client.lxc_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if not (payload.mp or "").strip():
        raise HTTPException(status_code=400, detail="请填写容器内的挂载路径")

    # 加挂载点就是把磁盘占用涨上去（增量就是这块盘的大小）
    await quota.enforce_grow(
        user, request, "ct", "ct.disk.add", node, vmid, add={"disk_gb": payload.size}
    )

    if payload.interface:
        key = payload.interface
        if not _has_digit_suffix(key, "mp"):
            raise HTTPException(status_code=400, detail=f"{key} 不是合法的挂载点键名")
        if key in config:
            raise HTTPException(status_code=409, detail=f"槽位 {key} 已被占用")
    else:
        try:
            key = vmconfig.next_free_key("mp", config, 256)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    value = vmconfig.format_lxc_mount_spec(payload)
    return await _set_hardware(
        client, request, user, node, vmid, "ct.mount.add", key, {key: value}
    )


@router.delete("/lxc/{node}/{vmid}/hardware/{key}")
async def remove_container_hardware(
    node: str,
    vmid: int,
    key: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """卸掉一张网卡或一个挂载点。

    与虚拟机同样**只删配置项，不动卷数据**：挂载点的卷会变成无人引用的孤立卷
    留在原存储池，需要回收就上「存储」页删。
    """
    if not _is_ct_hardware_key(key):
        raise HTTPException(
            status_code=400,
            detail=f"{key} 不是可删除的硬件配置项（容器的网卡是 netN、挂载点是 mpN）",
        )

    client = get_client()
    try:
        config = await client.lxc_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if key not in config:
        raise HTTPException(status_code=404, detail=f"该容器没有 {key} 这一项")

    try:
        result = await client.lxc_set_config(node, vmid, {"delete": key})
    except ProxmoxError as exc:
        await security.audit(
            request, user, "ct.hardware.remove", target=f"{node}/{vmid}",
            result="failed", detail=f"{key}: {exc.message}",
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "ct.hardware.remove", target=f"{node}/{vmid}",
        detail={"key": key, "value": config.get(key)},
    )
    return {"task": task, "key": key}


# ---- 重置客户机内用户口令 ----
# 容器没有 Guest Agent，PVE 的 API 也没有「在容器里执行命令」的端点，
# 所以这里只有一条通道：借「SSH → 受管主机」的凭据在宿主机上执行
# pct exec <vmid> -- chpasswd（详见 app.guestpasswd 的模块说明）。
@router.get("/lxc/{node}/{vmid}/password-methods")
async def container_password_methods(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """这个容器现在能不能改口令、走哪条路。"""
    client = get_client()
    try:
        return await guestpasswd.inspect(guestpasswd.CT_KIND, client, node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


@router.post("/lxc/{node}/{vmid}/password")
async def reset_container_password(
    node: str,
    vmid: int,
    payload: GuestPasswordRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """重置容器内某个用户的口令。"""
    client = get_client()
    target = f"{node}/{vmid}/{payload.username}"
    try:
        result = await guestpasswd.reset(
            guestpasswd.CT_KIND,
            client,
            node,
            vmid,
            username=payload.username,
            password=payload.password,
            method=payload.method,
        )
    except HTTPException as exc:
        await security.audit(
            request, user, "ct.password.reset", target=target,
            result="failed", detail=str(exc.detail)[:300],
        )
        raise
    await security.audit(
        request, user, "ct.password.reset", target=target,
        detail={
            "method": result.get("method"),
            "restarted": result.get("restarted"),
        },
    )
    return result


@router.post("/lxc/{node}/{vmid}/resize")
async def resize_container_disk(
    node: str,
    vmid: int,
    payload: LxcResizeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """扩容 rootfs / mpN。容器只支持**增**容，缩小会被 PVE 拒绝。"""
    client = get_client()

    # --- 扩容同样吃额度：先算出这次要加多少 --------------------------------
    # ``size`` 支持增量 ``+10G``（直接可得）与绝对值 ``20G``（得先知道这块盘现在
    # 多大，读一次配置）。读不到就不查这一项 —— 不装作知道。
    delta = quota.disk_grow_delta(payload.size, None)
    target: Optional[Dict[str, Any]] = None
    if delta is None:
        try:
            config = await client.lxc_config(node, vmid) or {}
        except ProxmoxError as exc:
            _raise(exc)
        entries = [vmconfig.parse_lxc_rootfs(config), *vmconfig.parse_lxc_mounts(config)]
        target = next(
            (item for item in entries if item.get("interface") == payload.disk), None
        )
        delta = quota.disk_grow_delta(
            payload.size, vmconfig.disk_size_to_gb((target or {}).get("size") or "")
        )
    if delta:
        await quota.enforce_grow(
            user, request, "ct", "ct.disk.resize", node, vmid, add={"disk_gb": delta}
        )

    try:
        result = await client.lxc_resize(node, vmid, payload.disk, payload.size)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "ct.disk.resize", target=f"{node}/{vmid}/{payload.disk}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "ct.disk.resize", target=f"{node}/{vmid}/{payload.disk}",
        detail={"size": payload.size},
    )
    return {"task": task}


@router.get("/lxc/{node}/{vmid}/spec")
async def get_container_spec(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """容器规格变更弹窗的现状读数（当前核数 / 内存 / rootfs + 命中的预设规格）。"""
    return await spec_change.describe(get_client(), "lxc", node, vmid)


@router.post("/lxc/{node}/{vmid}/spec")
async def change_container_spec(
    node: str,
    vmid: int,
    payload: GuestSpecChangeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    """改容器规格：核数 / 内存 / rootfs。

    容器没有 sockets，也没有内存气球；核数与内存由 PVE 在线热更新，不需要
    重启。磁盘同样只增不减，预设规格的盘比当前小就保持原盘。
    """
    return await spec_change.apply_change(
        get_client(),
        user,
        request,
        kind="lxc",
        node=node,
        vmid=vmid,
        cores=payload.cores,
        memory_mb=payload.memory_mb,
        disk_gb=payload.disk_gb,
        spec_id=payload.spec_id,
        restart_after=payload.restart_after,
    )


@router.post("/lxc/{node}/{vmid}/move")
async def move_container_volume(
    node: str,
    vmid: int,
    payload: LxcMoveRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.config")),
) -> Dict[str, Any]:
    client = get_client()
    try:
        result = await client.lxc_move_volume(
            node, vmid, payload.volume, payload.storage, payload.delete_source
        )
    except ProxmoxError as exc:
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "ct.volume.move", target=f"{node}/{vmid}/{payload.volume}",
        detail={"storage": payload.storage},
    )
    return {"task": task}


async def _migration_storage_issues(
    client: Any, target: str, config: Dict[str, Any]
) -> "tuple[List[str], List[str]]":
    """容器磁盘在目标节点上的可用性。

    返回 ``(目标节点没有的存储, 本地存储)``。两种都会让 PVE 的迁移失败，但报错
    原文很难懂：前者是「不知道往哪写」，后者是 LXC 不会自动搬本地盘（PVE 只回
    一句 ``can't migrate ... local disks``）。在发任务之前先判掉，用户才知道该
    去补存储还是改存储位置。
    """
    wanted: Dict[str, str] = {}
    for key, value in (config or {}).items():
        if key != "rootfs" and not key.startswith("mp"):
            continue
        text = str(value or "").strip()
        # ``none`` / 空挂载点没有实际磁盘，不参与判断
        if not text or text.lower().startswith("none"):
            continue
        storage = text.split(":", 1)[0].strip()
        if storage:
            wanted.setdefault(storage, key)
    if not wanted:
        return [], []

    available = {
        str(item.get("storage") or ""): item
        for item in (await client.storages(target) or [])
    }
    missing = [name for name in wanted if name not in available]
    # shared=0：该存储只属于某一台节点，迁移时数据不会跟着走
    local = [
        name
        for name in wanted
        if name in available and pve_flag(available[name].get("shared")) != 1
    ]
    return missing, local


def _restart_required_detail() -> str:
    """运行中的容器不能用「迁移后保持停机」时的提示。

    LXC 没有在线迁移，PVE 的 ``pct migrate`` 对运行中的容器只接受 ``--restart``
    （``--online`` 至今未实现）：不带就是一句英文
    ``can't migrate running container without --online or --restart``。
    前置校验与错误映射共用这一份文案，避免两处说法不一致。
    """
    return i18n.pick(
        "容器正在运行，不能用「迁移后保持停机」：运行中的容器迁移后必须在目标节点启动。"
        "请勾选「迁移完成后启动」，或先停止容器再迁移",
        "The container is running, so it cannot stay stopped after the move: a "
        "running container must be started on the target node. Enable “start after "
        "migration”, or stop the container first.",
    )


def _lxc_migrate_detail(exc: ProxmoxError) -> Optional[str]:
    """把 LXC 迁移的 PVE 原文翻成可操作的提示；不认识就返回 None（原样抛）。"""
    text = str(exc.message or "").lower()
    if "without --online or --restart" in text:
        # 前置校验漏掉的兜底（状态刚变、或旧脚本直调）
        return _restart_required_detail()
    if "live migration" in text and "not implemented" in text:
        return i18n.pick(
            "Proxmox VE 不支持 LXC 在线迁移。请改用停机迁移 —— 容器会短暂中断，"
            "勾选「迁移完成后启动」可在目标节点自动拉起",
            "Proxmox VE does not support live migration for LXC. Use offline "
            "migration instead — the container stops briefly; enable “start after "
            "migration” to bring it back up on the target node.",
        )
    if "local disk" in text:
        return i18n.pick(
            "容器磁盘在本地存储上，LXC 迁移不会搬运本地盘。请先把磁盘迁到共享存储",
            "Container disks are on local storage, which LXC migration cannot carry. "
            "Move the disks to shared storage first.",
        )
    if "not available on node" in text or "no such storage" in text:
        return i18n.pick(
            "目标节点上没有容器使用的存储，请先在该节点补齐存储配置",
            "The target node is missing a storage used by this container.",
        )
    return None


@router.post("/lxc/{node}/{vmid}/migrate")
async def migrate_container(
    node: str,
    vmid: int,
    payload: LxcMigrateRequest,
    request: Request,
    # 与虚拟机的 vm.migrate 对应（原先共用 ct.config）
    user: Dict[str, Any] = Depends(security.require_permission("ct.migrate")),
) -> Dict[str, Any]:
    client = get_client()
    connection_id = _op_connection()

    # LXC 没有在线迁移。老前端 / 脚本若还传 online=1，明确拒绝：
    # 既不要把 PVE 的英文原文丢给用户，也不要静默降级成停机迁移 ——
    # 后者会让人以为服务没中断，出问题才发现。
    if payload.online is True:
        raise HTTPException(
            status_code=400,
            detail=i18n.pick(
                "Proxmox VE 不支持 LXC 在线迁移。请改用停机迁移（容器会短暂中断），"
                "需要迁移后自动恢复就勾选「迁移完成后启动」",
                "Proxmox VE does not support live migration for LXC. Use offline "
                "migration (brief downtime); enable “start after migration” if the "
                "container should come back up on the target node.",
            ),
        )

    try:
        # 目标节点必须与源节点同属一个 PVE 集群（与虚拟机迁移同一口径）
        target = await migrateguard.ensure_target_node(
            client, node, payload.target_node
        )
        # 节点级可见性：与 /nodes 的下拉口径一致，不能靠构造请求绕过
        await security.ensure_node_allowed(user, connection_id, target)

        # 磁盘先过一遍：目标节点缺存储 / 本地盘都注定失败，别让它等到 PVE 报错
        config = await client.lxc_config(node, vmid) or {}
        missing, local = await _migration_storage_issues(client, target, config)
        if missing or local:
            detail = (
                i18n.pick(
                    f"目标节点 {target} 上没有这些存储：{'、'.join(missing)}。"
                    "请先在目标节点添加同名存储，或把磁盘迁到共享存储",
                    f"Storage not available on target node {target}: "
                    f"{', '.join(missing)}. Add it on that node first, or move the "
                    "disk to shared storage.",
                )
                if missing
                else i18n.pick(
                    f"容器磁盘在本地存储（{'、'.join(local)}）上，LXC 迁移不会搬运本地盘。"
                    "请先把磁盘迁到共享存储，再迁移容器",
                    f"Container disks live on local storage ({', '.join(local)}); LXC "
                    "migration cannot carry them. Move the disks to shared storage "
                    "first, then migrate.",
                )
            )
            await security.audit(
                request, user, "ct.migrate", target=f"{node}/{vmid}",
                result="failed", detail=detail,
            )
            raise HTTPException(status_code=409, detail=detail)

        # restart 只对运行中的容器有意义，但对运行中的容器它是**必需项**：LXC 没有
        # 在线迁移，PVE 的 pct migrate 只接受 --online（未实现）或 --restart，
        # 两者都不给只会回 "can't migrate running container without --online or
        # --restart"。既不静默改成 true（用户明确要求迁完保持停机，偷偷拉起更糟），
        # 也不把英文原文丢给用户 —— 在这里明确拒绝并说清两条出路。
        status = await client.lxc_status(node, vmid) or {}
        running = str(status.get("status") or "") == "running"
        if running and not payload.restart:
            detail = _restart_required_detail()
            await security.audit(
                request, user, "ct.migrate", target=f"{node}/{vmid}",
                result="failed", detail=detail,
            )
            raise HTTPException(status_code=409, detail=detail)
        restart = running
        result = await client.lxc_migrate(node, vmid, target, restart=restart)
    except ProxmoxError as exc:
        mapped = _lxc_migrate_detail(exc)
        await security.audit(
            request, user, "ct.migrate", target=f"{node}/{vmid}",
            result="failed", detail=mapped or exc.message,
        )
        if mapped:
            raise HTTPException(status_code=409, detail=mapped) from exc
        _raise(exc)

    # 归属记录跟着容器走（见 ownership.move_guest）：不搬的话迁移后普通用户在列表
    # 里看不到自己的容器，它名下的快照标记也一起失联。
    moved = await migrateguard.carry_ownership(connection_id, node, target, vmid)
    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 审计里记「模式」而不是已废弃的 online：事后能看出这次迁移有没有自动拉起
    mode = "restart" if restart else "offline"
    await security.audit(
        request, user, "ct.migrate", target=f"{node}/{vmid}",
        detail={"target": target, "mode": mode, "ownership": moved},
    )
    return {"task": task, "mode": mode}


def _running_clone_detail() -> str:
    """运行中的容器不能克隆时的提示（前置校验与错误兜底共用一句）。"""
    return i18n.pick(
        "容器正在运行，无法克隆。请先在详情页关闭容器，再执行克隆",
        "The container is running and cannot be cloned. "
        "Shut it down first, then clone.",
    )


@router.post("/lxc/{node}/{vmid}/clone")
async def clone_container(
    node: str,
    vmid: int,
    payload: LxcCloneRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.clone")),
) -> Dict[str, Any]:
    if not payload.confirm:
        raise HTTPException(
            status_code=400,
            detail=i18n.pick(
                "克隆会创建一个新容器，请显式确认后再提交（confirm=true）",
                "Cloning creates a new container; set confirm=true to proceed",
            ),
        )
    client = get_client()

    # 与虚拟机克隆同样的节点范围校验：源节点 + 落点节点都要在可见范围内
    connection_id = guestguard.call_connection()
    await security.ensure_node_allowed(user, connection_id, node)
    if payload.target_node:
        await security.ensure_node_allowed(user, connection_id, payload.target_node)

    # 运行中的容器不能整机克隆：PVE 只允许「从快照克隆」，直接调用会得到一句
    # `Full clone of a running container is only possible from a snapshot` ——
    # 用户看不出该怎么办。这里提前拦住，并明确告诉他先关机。
    try:
        status = await client.lxc_status(node, vmid) or {}
    except Exception:  # noqa: BLE001 - 读不到状态就跳过预检，交给 PVE 兜底
        status = {}
    if str(status.get("status") or "") == "running":
        detail = _running_clone_detail()
        await security.audit(
            request, user, "ct.clone", target=f"{node}/{vmid}",
            result="failed", detail=detail,
        )
        raise HTTPException(status_code=409, detail=detail)

    # VMID 由系统分配：克隆不需要用户填号（显式传了仍以传入的为准）
    newid = int(payload.newid or await client.nextid())

    # 克隆时留空 hostname = 沿用来源容器名；填了就先按 DNS 名称规则校验。
    if payload.hostname is not None:
        raw_hostname = str(payload.hostname).strip()
        payload.hostname = (
            _require_ct_name(raw_hostname, newid) if raw_hostname else None
        )

    # 克隆会实实在在多出一台机器，配额必须跟着算（算在容器额度上）
    await quota.enforce_for_create(user, request, "lxc")
    # 资源额度：克隆体照抄来源容器，规格从读数里取
    await quota.enforce_create(user, request, "ct", source=(node, vmid))

    try:
        result = await client.lxc_clone(
            node,
            vmid,
            newid=newid,
            hostname=payload.hostname,
            target_storage=payload.target_storage,
            target_node=payload.target_node,
            description=payload.description,
        )
    except ProxmoxError as exc:
        raw_message = exc.message
        # 状态可能在上面的预检之后刚变成 running（有人刚点了开机）：按同一句话
        # 翻译，别把 PVE 的英文原文丢给用户。
        if "running container" in exc.message.lower():
            exc.message = _running_clone_detail()
            exc.status_code = 409
        await security.audit(
            request, user, "ct.clone",
            target=f"{node}/{vmid} -> {payload.target_node or node}/{newid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(raw_message, exc.message):
            raise HTTPException(
                status_code=400, detail=_ct_name_error(payload.hostname, newid)
            ) from exc
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")

    # 等克隆落盘完成再改配置，否则覆盖会被之后的任务冲掉
    if isinstance(task, str) and task.startswith("UPID:"):
        try:
            await client.wait_for_task(task, timeout=600)
        except ProxmoxError:
            pass

    target_node = payload.target_node or node
    await ownership.claim(
        ownership.KIND_CT,
        ownership.vm_ref(_op_connection(), target_node, newid),
        str(user.get("username") or ""),
    )
    # 关联「源克隆机所用的模板」：列表的操作系统列据此显示同一个系统
    # （容器的 ostype 本身已够用，这里主要为了「来源模板」列一致）
    await set_template(
        _op_connection(),
        target_node,
        newid,
        await guest_created.source_template_of(
            client, _op_connection(), node, vmid, "lxc"
        ),
        by=str(user.get("username") or ""),
    )
    await security.audit(
        request, user, "ct.clone",
        # 目标段必须带节点：来源解析按 `节点/VMID` 精确匹配 target_guest，
        # 只写 `-> 113` 时归一化出来是 `113`，这台容器就永远查不到来源，
        # 列表的「来源模板」与操作系统列都会空着（与 vms.py 同一处坑）。
        target=f"{node}/{vmid} -> {target_node}/{newid}",
        detail={"hostname": payload.hostname},
    )
    # 创建时间：克隆会继承来源容器的 meta，必须记面板这一份
    await guest_created.record(
        _op_connection(),
        target_node,
        newid,
        "lxc",
        source="clone",
        username=str(user.get("username") or ""),
    )
    # IP 记录同理：clone 可能落到回收的 VMID，也不能沿用旧机器的地址
    await guestip.forget(_op_connection(), target_node, newid, "lxc")
    # ostype 缓存同理：回收号上的上一台可能是另一种发行版
    guestostype.forget(_op_connection(), target_node, "lxc", newid)
    # 克隆体可能落在回收的 VMID 上：置顶 / 收藏同样不能沿用旧占用者的状态
    await prefs.forget_guest_refs(_op_connection(), target_node, newid)
    return {"task": task, "vmid": newid, "node": target_node}


@router.post("/lxc/{node}/{vmid}/template")
async def convert_container_to_template(
    node: str,
    vmid: int,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """把容器转成模板 —— 与 :func:`app.routers.vms.convert_to_template` 对等。

    PVE 的容器能转模板（``pct template``，见 pct(1)），只是这条端点没出现在
    API 索引里，面板此前据此判定「容器不能转模板」并隐藏了入口 —— 那是错的，
    实测 8.4 / 9.2 上这条端点都在。转换要求容器处于关机状态。
    """
    client = get_client()

    try:
        status = await client.lxc_status(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)

    if status.get("status") == "running":
        raise HTTPException(status_code=409, detail="转换为模板前必须先关闭容器")

    try:
        result = await client.lxc_to_template(node, vmid)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "template.convert", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(request, user, "template.convert", target=f"{node}/{vmid}")
    return {"task": task}


# ================================================================ snapshots
@router.get("/lxc/{node}/{vmid}/snapshot")
async def list_container_snapshots(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        snaps = await client.lxc_snapshots(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)
    # 与虚拟机共用快照归属逻辑：创建者标记优先，缺失时按**容器**归属回落
    return await _filter_snapshots(user, node, vmid, snaps, ownership.KIND_CT)


@router.get("/lxc/{node}/{vmid}/snapshot-capability")
async def container_snapshot_capability(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("ct.view")),
) -> Dict[str, Any]:
    """这台容器的盘能不能快照，以及当前环境里哪些存储可以。

    前端在打开「快照」页签时就问一次：不支持的存储直接在界面上说清楚并把
    「创建快照」置灰，而不是让用户填完对话框再吃一句 PVE 的英文报错。
    读权限与快照列表一致（``ct.view``）—— 它只暴露存储类型，不改任何东西。
    """
    client = get_client()
    try:
        return await storagecaps.snapshot_capability(client, node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


@router.post("/lxc/{node}/{vmid}/snapshot")
async def create_container_snapshot(
    node: str,
    vmid: int,
    payload: SnapshotCreate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.snapshot")),
) -> Dict[str, Any]:
    client = get_client()

    # 先判存储能力，**再**动额度：注定失败的请求不该先占掉一次配额。
    # 前端虽然已经按 /snapshot-capability 置灰了按钮，这里仍要拦一次 —— 界面
    # 打开后磁盘被移到 dir 存储、或用了别的客户端直接打接口，都会走到这条路上。
    # 拒绝时返回 409 + 一段能独立读懂的话（当前存储类型、支持的类型、可用的存储）。
    try:
        capability = await storagecaps.snapshot_capability(client, node, vmid)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "snapshot.create",
            target=f"{node}/{vmid}/{payload.name}",
            result="failed", detail=exc.message,
        )
        _raise(exc)
    if not capability["supported"]:
        reason = storagecaps.blocked_message(capability)
        await security.audit(
            request, user, "snapshot.create",
            target=f"{node}/{vmid}/{payload.name}",
            result="failed", detail=reason,
        )
        raise HTTPException(status_code=409, detail=reason)

    # 快照额度（总数 / 单机上限）：与建机那套分开记账，只看 snapshot 这一组
    await quota.enforce_snapshot(user, request, "snapshot.create", "lxc", node, vmid)

    try:
        result = await client.lxc_snapshot_create(
            node, vmid, payload.name, payload.description
        )
    except ProxmoxError as exc:
        await security.audit(
            request, user, "snapshot.create", target=f"{node}/{vmid}/{payload.name}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await ownership.claim(
        ownership.KIND_SNAPSHOT,
        ownership.snapshot_ref(_op_connection(), node, vmid, payload.name),
        str(user.get("username") or ""),
    )
    await security.audit(
        request, user, "snapshot.create", target=f"{node}/{vmid}/{payload.name}",
        detail={"type": "lxc"},
    )
    # 全局快照汇总缓存 60 秒：变更后立刻作废，避免「刚建完却看不到」
    pvecache.invalidate("snapshots:")
    return {"task": task}


@router.post("/lxc/{node}/{vmid}/snapshot/{name}/rollback")
async def rollback_container_snapshot(
    node: str,
    vmid: int,
    name: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.snapshot")),
) -> Dict[str, Any]:
    await _require_snapshot_access(user, node, vmid, name, ownership.KIND_CT)
    client = get_client()
    try:
        result = await client.lxc_snapshot_rollback(node, vmid, name)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "snapshot.rollback", target=f"{node}/{vmid}/{name}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "snapshot.rollback", target=f"{node}/{vmid}/{name}"
    )
    pvecache.invalidate("snapshots:")
    return {"task": task}


@router.delete("/lxc/{node}/{vmid}/snapshot/{name}")
async def delete_container_snapshot(
    node: str,
    vmid: int,
    name: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("ct.snapshot")),
) -> Dict[str, Any]:
    await _require_snapshot_access(user, node, vmid, name, ownership.KIND_CT)
    client = get_client()
    try:
        result = await client.lxc_snapshot_delete(node, vmid, name)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "snapshot.delete", target=f"{node}/{vmid}/{name}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await ownership.delete_owner(
        ownership.KIND_SNAPSHOT,
        ownership.snapshot_ref(_op_connection(), node, vmid, name),
    )
    await security.audit(
        request, user, "snapshot.delete", target=f"{node}/{vmid}/{name}"
    )
    pvecache.invalidate("snapshots:")
    return {"task": task}
