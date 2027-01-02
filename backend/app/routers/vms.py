"""Virtual machine lifecycle endpoints."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .. import (
    batchcreate,
    bulk,
    cloneguard,
    defaults,
    diskspec,
    guest_created,
    guest_ops,
    guest_qmp,
    guestquery,
    guestostype,
    guestguard,
    guestip,
    guestname,
    guestnotify,
    guestpasswd,
    guest_osinfo,
    i18n,
    ippool,
    migrateguard,
    ownership,
    panelkey,
    quarantine_store,
    pvecache,
    pve_errors,
    prefs,
    quota,
    security,
    sshremote,
    spec_change,
    store,
    template_visibility,
    vmconfig,
)
from ..config import settings
from ..formatters import (
    decode_agent_output,
    guest_summary_rows,
    normalize_agent_interfaces,
    paginate_rows,
    parse_df_output,
    pve_flag,
)
from ..vm_scope import bind_vm_connection
from .vm_meta import drop_entry as drop_vm_meta, manual_ip_index, set_template
from ..pve import (
    ProxmoxError,
    client_for_connection,
    connection_label,
    explain_clone_error,
    collection_targets,
    get_client,
    node_from_upid,
    parallel,
    requested_connection,
    task_exit_ok,
)
from ..schemas import (
    BulkRequest,
    CloneRequest,
    CloudInitSpec,
    DiskSpec,
    GuestPasswordRequest,
    GuestSpecChangeRequest,
    IpConfigRequest,
    MigrateRequest,
    MoveDiskRequest,
    PowerRequest,
    ResizeRequest,
    SnapshotBulkDelete,
    SnapshotBulkRestore,
    SnapshotCreate,
    VmAddDisk,
    VmAddNetwork,
    VmBatchCreateRequest,
    VmConfigUpdate,
    VmCreateRequest,
    VmOwnerIn,
)

# 硬件页允许增删的配置键前缀。**刻意用白名单**：删除接口直接删 PVE 配置项，
# 放开成「任意键」的话，一个误传的 key（memory / boot / agent …）就能把机器改坏。
DISK_KEY_PREFIXES = ("scsi", "virtio", "sata")
# serial0..serial3 同样是「带编号的设备键」：终端控制台（termproxy）就挂在
# serial0 上，加错了要能删掉，否则只能去 PVE 里手改配置。
HARDWARE_KEY_PREFIXES = DISK_KEY_PREFIXES + ("ide", "net", "serial")


def _has_digit_suffix(key: str, prefix: str) -> bool:
    return key.startswith(prefix) and key[len(prefix) :].isdigit()


def _is_hardware_key(key: str) -> bool:
    """磁盘 / 网卡 / 光驱这类「带编号的设备键」。"""
    return any(_has_digit_suffix(key, p) for p in HARDWARE_KEY_PREFIXES)


def _is_disk_key(key: str) -> bool:
    return any(_has_digit_suffix(key, p) for p in DISK_KEY_PREFIXES)


def _op_connection() -> str:
    """本次操作作用在哪条连接上（与 get_client() 的解析保持一致）。"""
    return requested_connection() or str(store.get_active_connection_id() or "")


def _vm_display_name(vm: Dict[str, Any], cid: str, op: Any) -> str:
    """列表里这一行显示什么名字。

    PVE 的 ``/cluster/resources`` 在两种时机会给出不可用的 ``name``：

    * **刚建出来**：字段还是空的（实测克隆约 10 秒后才填上）；
    * **VMID 复用**：新机器还没建好时，它还挂着上一台同号机器的旧名字
      （实测新建 ``myname-test`` 的第一帧显示成上一台的 ``test``）。

    两种情况 PVE 都会在几秒内自我修正，而用户在这几秒里看到的正是「名字不对」
    （`VM 121`，或者更糟 —— 别人那台机器的名字）。面板在创建时已经知道用户填了
    什么，创建期间就以它为准。

    其余情况一律用 PVE 的：面板之外改的名（PVE 原生界面、qm set）要能如实
    反映出来，不能拿很久以前登记的名字盖住它。
    """
    pve_name = str(vm.get("name") or "").strip()
    # 只有**创建中**才以面板登记的名字为准：那时 PVE 还没有这台机器的名字
    # （或是同号旧机器的残留）。启动 / 重启的对象是已存在的机器，名字早就在
    # PVE 里定下来了，面板外的改名必须如实反映，不能被旧登记盖住。
    if str((op or {}).get("kind") or "") == guest_ops.KIND_CREATING:
        registered = str((op or {}).get("name") or "").strip()
        if registered:
            return registered
    if pve_name:
        return pve_name
    return (
        f"CT {vm.get('vmid')}" if vm.get("type") == "lxc" else f"VM {vm.get('vmid')}"
    )


async def _op_kind_of(connection_id: str, node: str, vmid: int) -> Optional[str]:
    """这台机器上有没有面板登记的操作态（只取 kind，没有就 ``None``）。

    单机读取路径（详情页）用它把「创建中的空壳」翻成「创建中」—— 见
    :func:`guest_ops.display_status`。读不到操作态不影响读数本身。
    """
    try:
        index = await guest_ops.live_index()
    except Exception:  # noqa: BLE001 - 附加信息，失败就当没有操作
        return None
    entry = index.get((str(connection_id or ""), str(node or ""), int(vmid or 0)))
    return str((entry or {}).get("kind") or "") or None


def _managed_conn_id() -> str:
    """受管主机归属的连接 id（登记与清理都用它，两边必须是同一个值）。

    与 :func:`_op_connection` 完全同源即可：``store.get_active_connection_id()``
    已经保证返回真实存在的连接（老库没写过 ``ACTIVE_ID_KEY`` 时退回第一条），
    这里不必再补一层「退回生效连接」的兜底。
    """
    return _op_connection()


async def _require_guest_access(
    user: Dict[str, Any], node: Optional[str], vmid: Optional[int], kind: str
) -> None:
    """按归属校验单台客户机（虚拟机 / 容器）的访问权限；列表接口自行过滤。

    实现已收敛到 :func:`guestguard.require_guest_object` —— 路由级依赖只是它
    的一个调用点，控制台 / 导出 / 重装 / 备份 / vm-meta 等「不在这个 router
    上」的端点也调同一个函数（以前它们完全没有这道判断）。
    """
    await guestguard.require_guest_object(user, node, vmid, kind)


async def require_vm_access(
    user: Dict[str, Any] = Depends(security.get_current_user),
    node: Optional[str] = None,
    vmid: Optional[int] = None,
) -> None:
    """按归属校验单台**虚拟机**的访问权限（容器见 :func:`require_ct_access`）。

    挂在 vms 路由上作为路由级依赖：FastAPI 会把路径里的 ``{node}/{vmid}`` 注入
    进来，因此单台虚拟机的全部操作（详情、电源、改配、删除、快照、克隆…）都被
    统一覆盖；没有这两个路径参数的接口取到 None，直接放行。
    """
    await _require_guest_access(user, node, vmid, ownership.KIND_VM)


async def require_ct_access(
    user: Dict[str, Any] = Depends(security.get_current_user),
    node: Optional[str] = None,
    vmid: Optional[int] = None,
) -> None:
    """按归属校验单台**容器**的访问权限；挂在 lxc 路由上（同一套路）。"""
    await _require_guest_access(user, node, vmid, ownership.KIND_CT)


router = APIRouter(
    prefix="/api",
    tags=["vms"],
    # 顺序有意义：先把请求绑定到该虚拟机所在的 PVE 连接，再做归属校验
    # （校验用的 ref 前缀就是连接 id，绑错了普通用户会被误判 403）
    dependencies=[Depends(bind_vm_connection), Depends(require_vm_access)],
)


def _raise(exc: ProxmoxError) -> None:
    raise HTTPException(
        status_code=exc.status_code if exc.status_code < 600 else 500,
        detail=exc.message,
    )


def _require_vm_name(raw: Any, vmid: Optional[int] = None) -> str:
    """建机 / 克隆 / 导入前按 PVE 的 DNS 名称规则挡住非法名称。

    PVE 的报错（``name: invalid format - value does not look like a valid DNS
    name``）既看不懂也给不出改法，这里提前换成带规则与示例的中文提示。
    """
    try:
        return guestname.validate_vm(str(raw or ""), vmid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _vm_name_error(raw: Any, vmid: Optional[int] = None) -> str:
    """本地校验放行、PVE 仍因名称拒绝时的兜底文案（例如两边的规则有出入）。"""
    return guestname.vm_name_error(str(raw or ""), vmid)


#: PVE 对「对象不存在」的典型说法（配置 / 状态接口会返回 500 + 这段正文）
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


def _same_vmid(value: Any, vmid: int) -> bool:
    try:
        return int(value) == int(vmid)
    except (TypeError, ValueError):
        return False


def _raise_guest_delete_error(
    node: str, vmid: int, kind: str, exc: ProxmoxError
) -> None:
    """删除接口的错误出口：不存在 → 404，其余 → 502 + trace，绝不透传 PVE 原文。

    与 :func:`_raise_guest_read_error` 同一口径。PVE 的 destroy 报错里带着
    ``nodes/<node>/qemu-server/<vmid>.conf`` 这类宿主机路径，原样回给前端
    既是错误的语义码（500），也是一次目录结构泄露（测试缺陷 D2）。
    """
    trace = uuid.uuid4().hex[:12]
    logger.warning(
        "删除客户机失败 kind=%s node=%s vmid=%s trace=%s：%s",
        kind, node, vmid, trace, getattr(exc, "message", exc),
    )
    if _looks_missing(exc):
        label = "虚拟机" if kind == "qemu" else "容器"
        raise HTTPException(status_code=404, detail=f"{label} {vmid} 不存在")
    # 其余错误保留 PVE 的状态码（既有调用方/测试依赖 4xx/501 的语义），
    # 但正文换成固定文案 + trace：原始报错可能带宿主机路径。
    status = getattr(exc, "pve_status", None) or exc.status_code
    raise HTTPException(
        status_code=status if status < 600 else 500,
        detail=i18n.t("pve.error.requestFailed", trace=trace),
    )


async def _raise_guest_read_error(
    client: Any, node: str, vmid: int, kind: str, exc: ProxmoxError
) -> None:
    """详情接口的错误出口：语义码 + 固定文案，不把 PVE 原文扔给前端。

    * 对象不存在 → 404；
    * vmid 属于另一种客户机类型 → 400（「该 vmid 不是容器」）；
    * 其余失败 → 502 + trace id，原始异常只进服务端日志。

    PVE 的 stat 报错里带宿主机路径（``nodes/pve/qemu-server/114.conf``、
    ``/var/lib/vz/...``），原样透传就是目录结构泄露。
    """
    trace = uuid.uuid4().hex[:12]
    logger.warning(
        "读取客户机失败 kind=%s node=%s vmid=%s trace=%s：%s",
        kind, node, vmid, trace, getattr(exc, "message", exc),
    )

    if _looks_missing(exc):
        actual = ""
        try:
            resources = await client.cluster_resources("vm") or []
        except ProxmoxError:
            resources = []
        matches = [item for item in resources if _same_vmid(item.get("vmid"), vmid)]
        if matches:
            on_node = [
                item for item in matches if str(item.get("node") or "") == node
            ]
            actual = str((on_node or matches)[0].get("type") or "")
        expected = "qemu" if kind == "qemu" else "lxc"
        if actual and actual != expected:
            expected_label = "虚拟机" if expected == "qemu" else "容器"
            actual_label = "容器" if actual == "lxc" else "虚拟机"
            raise HTTPException(
                status_code=400,
                detail=f"该 vmid 不是{expected_label}（实际为{actual_label}）",
            )
        raise HTTPException(status_code=404, detail="资源不存在")

    raise HTTPException(
        status_code=502,
        detail=f"读取资源失败，请稍后重试（trace: {trace}）",
    )


#: 存储清单（名 → 类型）的缓存时长。建机只是拿它决定 ``format=`` 怎么拼，
#: 存储的增删是低频操作，30 秒的陈旧度无害；而每建一台机器都打一次
#: ``/nodes/{node}/storage``，批量下发 N 台就是 N 次多余的往返。
STORAGE_TYPES_TTL = 30.0


async def _storage_type_map(node: str) -> Dict[str, str]:
    """Map storage name -> PVE type, used to normalise disk formats."""

    async def _load() -> Dict[str, str]:
        storages = await get_client().storages(node)
        return {
            s.get("storage", ""): s.get("type", "")
            for s in storages
            if s.get("storage")
        }

    # 连接也要进 key：不同 PVE 上同名节点的存储类型可以完全不同。
    try:
        return await pvecache.cached(
            f"vms:storage-types:{_op_connection()}:{node}",
            STORAGE_TYPES_TTL,
            _load,
        )
    except ProxmoxError:
        # 读不到就按「不认识这些存储」处理（与原实现的空表语义一致），且**不写
        # 缓存** —— 否则 PVE 抖一下，接下来 30 秒内的建机都会把 qcow2 拼成 raw。
        return {}


# =============================================================== read paths
# 列表里的「IP 地址」一列统一由 app.guestip 解析（虚拟机的 Guest Agent、容器的
# PVE 网卡接口、配置里的静态地址三条来源按序尝试），这里不再各留一份实现。


async def collect_vms(
    *,
    user: Dict[str, Any],
    node: Optional[str] = None,
    with_ip: bool = False,
    guest_type: str = "qemu",
    lightweight: bool = False,
) -> List[Dict[str, Any]]:
    """汇总（可跨多条连接）的 guest 清单，并按归属过滤。

    ``/vms`` 列表与 ``/api/export/vms`` 共用这一份实现：导出必须和界面看到的
    是同一批机器 —— 两边各写一份过滤逻辑，迟早会出现「列表里只有 3 台、
    导出里 30 台」这种越权。

    ``with_ip=true`` 会逐台解析主 IP（虚拟机先问 Guest Agent、退回静态
    cloud-init 地址；容器读 ``netN`` 里的静态地址），代价是每台两次 PVE 请求，
    所以默认关闭。

    ``lightweight=true`` 跳过「创建时间回填」这类列表页才需要、且会逐台读
    config 的补充（见 :func:`app.guest_created.fill`），给仪表盘那种只数台数的
    调用方用：它不需要 created，却会被这份回填拖慢冷启动。
    """
    # 未显式指定 X-PVE-Connection 时，合并所有已保存 PVE 的虚拟机；单台失败
    # 只跳过它自己，不让整个列表报错。
    if requested_connection():
        # 指定了连接也要带上它的 profile：每条机器都会回填 connection_id，
        # 而「按归属过滤」正是靠 connection_id 拼 ref 的 —— 留空会让普通用户在
        # 单连接请求里看不到自己的机器（跨主机的 ref 对不上）。
        cid = requested_connection()
        # 区域管理员越区指定连接：必须在**取数之前**拒绝。只在结果上过滤的话，
        # 面板会先向区域外的 PVE 发请求，再把上游错误（503）原样透给前端，
        # 与 /nodes 的 403 口径不一致。
        security.ensure_region_allowed(user, cid)
        profile = next(
            (c for c in store.get_connections() if str(c.get("id")) == cid),
            None,
        )
        targets: List[Any] = [(profile, get_client())]
    else:
        targets = collection_targets()

    result: List[Dict[str, Any]] = []
    failure: Optional[ProxmoxError] = None
    # 整页（所有节点 / 所有连接）的 VMID -> 名称。来源模板可能不在当前 node
    # 过滤条件里（克隆到另一节点时），所以不能只从 result 里找名字。
    guest_names: Dict[Tuple[str, str, int], str] = {}

    # 多套 PVE 连接并发取列表：它们彼此独立、互不依赖，串行时总耗时是各连接的
    # **和**（早先为了「单套失败只跳过它自己」写成 for + try，顺带把并发也丢了）。
    # parallel 把异常原样返回，这里再逐个判断，失败语义与原来一致。
    resources_list = await parallel(
        (client.cluster_resources("vm") for _profile, client in targets),
        limit=max(1, len(targets)),
    )

    # 地址池范围只读一次：下面每行都要判断「这个 IP 是不是来自平台地址池」。
    pools = await ippool.load_pools()
    # 手动备注的 IP（面板侧补充）：自动解析不到地址时用它算「网络」归属。
    # 可见性与 GET /vm-meta 一致 —— 普通用户只看自己填的，不会拿别人的手动
    # 地址当自己的数据去推池名。
    manual_ips = await manual_ip_index(user) if with_ip else {}

    # 隔离登记：一次取全（表很小），下面逐行打 isolated 标记。PVE 的
    # /cluster/resources 不带 protection，也不展开 netX，逐台读 config 是 N 次
    # 请求 —— 这是列表能便宜地显示「隔离」标签的唯一办法。
    #
    # 键是「连接 + VMID」而不是「连接 + 节点 + VMID」：机器迁移之后登记行里仍是
    # 旧节点，按节点匹配会让隔离标签凭空消失（而那台机器其实还 protected）。
    isolation_index = await quarantine_store.index()

    # 面板正在进行的操作（创建中 / 启动中 …）：列表要把「创建中的空壳」
    # 翻成「创建中」，否则 PVE 给的 status=unknown 会原样显示成「未知」。
    # 一次取全，下面逐行按 (连接, 节点, vmid) 查。
    operation_index: Dict[Tuple[str, str, int], Dict[str, Any]] = {
        (str(item.get("connection_id") or ""), str(item.get("node") or ""),
         int(item.get("vmid") or 0)): item
        for item in await guest_ops.active()
    }

    for (profile, client), resources in zip(targets, resources_list):
        if isinstance(resources, BaseException):
            if isinstance(resources, ProxmoxError):
                failure = failure or resources
                continue
            # 非 PVE 异常（配置缺失、鉴权失败之类）保持原来的向上冒泡行为
            raise resources

        wanted = ("qemu", "lxc") if guest_type == "all" else (guest_type,)
        vms = [r for r in (resources or []) if r.get("type") in wanted]
        if node:
            vms = [v for v in vms if v.get("node") == node]

        # profile 缺失时退回「本次请求指定的连接 id」，保证 connection_id 与
        # 记录归属时用的 ref 前缀一致
        cid = str(profile.get("id") or "") if profile else str(requested_connection() or "")
        label = connection_label(profile) if profile else ""
        region = str((profile or {}).get("region") or "").strip()
        for resource in resources or []:
            guest_names[
                (
                    cid,
                    str(resource.get("node") or ""),
                    int(resource.get("vmid") or 0),
                )
            ] = str(resource.get("name") or "")
        # 每台机器的系统类型：按节点取一次（含缓存），不阻塞列表主体
        ostype_index: Dict[Tuple[str, int], str] = {}
        node_kinds = sorted(
            {
                (str(v.get("node") or ""), str(v.get("type") or "qemu"))
                for v in vms
                if v.get("node")
            }
        )
        # 轻量列表（仪表盘轮询）不需要图标，跳过这次额外请求
        if node_kinds and not lightweight:
            ostype_maps = await parallel(
                (guestostype.index(client, cid, n, k) for n, k in node_kinds),
                limit=8,
            )
            for (_n, _kind), mapping in zip(node_kinds, ostype_maps):
                if isinstance(mapping, dict):
                    for vmid, ostype in mapping.items():
                        ostype_index[(_n, vmid)] = ostype

        # QMP 运行态（io-error / guest-panicked …）：``/cluster/resources`` 不带
        # 这个字段，而它是「机器在跑但已经出错」的唯一信号 —— 只看到 running，
        # 用户会以为一切正常。按节点取一次（``?full=1`` 才带），不逐台问。
        # 轻量列表跳过：仪表盘只数台数，不值得为它多打一轮。
        qmp_index: Dict[Tuple[str, int], str] = {}
        # 全量 QMP 态（含 paused）：只用于把 ``/cluster/resources`` 的
        # ``running`` 纠正成真实的「已挂起」。资源视图刷新有几秒延迟，挂起刚生效
        # 时它仍报 running，列表就会说「运行中」而徽标已经收起了 —— 恰好是
        # 用户最容易看到的那一帧。
        qmp_all: Dict[Tuple[str, int], str] = {}
        if not lightweight:
            qemu_nodes = sorted(
                {
                    str(v.get("node") or "")
                    for v in vms
                    if (v.get("type") or "qemu") == "qemu" and v.get("node")
                }
            )
            if qemu_nodes:
                qmp_maps = await parallel(
                    (
                        guest_qmp.node_index(client, n, connection_id=cid)
                        for n in qemu_nodes
                    ),
                    limit=8,
                )
                for n, mapping in zip(qemu_nodes, qmp_maps):
                    if not isinstance(mapping, dict):
                        continue
                    for qmp_vmid, state in mapping.items():
                        qmp_all[(n, qmp_vmid)] = state
                        # 只留异常态：正常与过渡态不进索引，下面按 key 取用的地方
                        # 自然拿到 None，不必在字面量里再判一次
                        if guest_qmp.is_abnormal(state):
                            qmp_index[(n, qmp_vmid)] = state

        items: List[Dict[str, Any]] = [
            {
                "id": vm.get("id"),
                "node": vm.get("node"),
                "vmid": vm.get("vmid"),
                # 前端靠它决定跳 /vms/:id 还是 /lxc/:id、调哪套接口
                "type": vm.get("type") or "qemu",
                "name": _vm_display_name(
                    vm,
                    cid,
                    operation_index.get(
                        (cid, str(vm.get("node") or ""), int(vm.get("vmid") or 0))
                    ),
                ),
                # 挂起后资源视图与 status/current 的口径不一致（前者几秒后变
                # paused，后者始终 running）：统一按 qmpstatus 纠正，列表与
                # 详情页才不会一个说「已挂起」一个说「运行中」。
                # 创建中的空壳（status=unknown）也在这里翻成「创建中」，否则
                # 用户看到的是「未知」。
                #
                # 容器走同一条路（方案 A）：它没有 qmpstatus（``qmp_all`` 里
                # 本来就没有它的条目），但「权威状态覆盖」对它一样必要 ——
                # 实测容器 start 的任务 1.1 秒就结束、而 /cluster/resources
                # 要 3 秒后才变 running，不覆盖的话徽标一收起，列表就先回到
                # 「已关机」再跳到「运行中」。
                "status": guest_ops.display_status(
                    # 先用「最近一次实测」覆盖资源视图的缓存值：刚建完 / 刚开机的
                    # 机器在 /cluster/resources 里会抖（实测 stopped → running →
                    # stopped → running），只信它会让列表来回倒挂。
                    guest_ops.authoritative_status(
                        cid, str(vm.get("node") or ""), int(vm.get("vmid") or 0)
                    )
                    or vm.get("status", "unknown"),
                    qmp_all.get(
                        (str(vm.get("node") or ""), int(vm.get("vmid") or 0))
                    ),
                    (operation_index.get((cid, str(vm.get("node") or ""),
                                          int(vm.get("vmid") or 0))) or {}).get("kind"),
                ),
                "template": pve_flag(vm.get("template", 0)) == 1,
                "cpu": vm.get("cpu"),
                "maxcpu": vm.get("maxcpu"),
                "mem": vm.get("mem"),
                "maxmem": vm.get("maxmem"),
                "disk": vm.get("disk"),
                "maxdisk": vm.get("maxdisk"),
                "uptime": vm.get("uptime"),
                # PVE 记录的创建时间（config 的 meta.ctime）。列表接口本身不带
                # 这个值，命中缓存时这里直接填好，否则由下面的 fill() 补；
                # 克隆 / 恢复出来的机器会继承来源机器的时间，见 app/guest_created.py。
                "created": guest_created.cached(
                    cid, vm.get("node"), vm.get("vmid"), vm.get("type") or "qemu"
                ),
                "tags": vm.get("tags") or vm.get("tag") or "",
                "pool": vm.get("pool"),
                "lock": vm.get("lock"),
                # 面板登记过的隔离动作（见 app.quarantine_store）：列表据此打
                # 「隔离」标签，删除入口也能先提示「请先解除隔离」。
                "isolated": (cid, int(vm.get("vmid") or 0)) in isolation_index,
                # 客户机自己的系统类型（`l26` / `win11` / `debian` …，PVE 权威）：
                # 列表页的 OS 图标优先用它，其次才回落到来源模板名
                "ostype": ostype_index.get(
                    (str(vm.get("node") or ""), int(vm.get("vmid") or 0)), ""
                ),
                "netin": vm.get("netin"),
                "netout": vm.get("netout"),
                "diskread": vm.get("diskread"),
                "diskwrite": vm.get("diskwrite"),
                # QMP 运行态（io-error / guest-panicked …）：索引里只有异常态，
                # 正常与过渡态取不到值即 None —— 前端据此渲染「异常」徽标。
                # 再叠一道 ``status == running``：PVE 里**已关机**的机器
                # ``qmpstatus`` 同样是 ``shutdown``（QEMU 进程退出后的终态），
                # 只看 qmpstatus 会把每台关机的机器和模板都标成红灯。
                "qmpstatus": qmp_index.get(
                    (str(vm.get("node") or ""), int(vm.get("vmid") or 0))
                )
                if str(vm.get("status") or "") == "running"
                else None,
                "connection_id": cid,
                "connection_name": label,
                # 内部字段：区域管理员按它判断「这台在不在我负责的区域」，
                # 过滤完会 pop 掉，不进接口响应。
                "connection_region": region,
            }
            for vm in vms
        ]

        if with_ip and items:
            # 批量解析：先读落库的 IP 快照（后台作业预热，见 app.inspection），
            # 缺失的才现场问 PVE 并写回 —— 列表不再为一台没装 Agent 的机器等满超时。
            resolved = await guestip.resolve_batch(client, items, limit=12)
            for item, ip in zip(items, resolved):
                item["ip"] = ip
                # 这个地址归不归平台地址池管：页面据此把「不在池里的地址」标出来。
                # 它同时覆盖两种偏离 —— 客户机没吃到 cloud-init、自己从外部 DHCP
                # 拿了地址；以及有人在客户机里手工改过 IP。页面照实显示实际地址，
                # 但不加区分地显示会让人以为「这台机器用的是池里的地址」。
                # 判定用 pool_covers（只看子网）：手工在池的子网里挑一个区间外的
                # 固定地址是正常运维做法，按可分配区间判会把它误标成「池外」。
                # 环境里一个池都没配、或这台机器没解析到地址，都给 None（不适用）——
                # False 的含义是「有一个地址，但它不在池里」，别让空值冒充它。
                item["ip_in_pool"] = (
                    None
                    if not pools or not ip
                    else any(ippool.pool_covers(pool, ip) for pool in pools)
                )
                # 「网络」列：把「池内」细化成具体池名。同一个 pool_covers 口径，
                # 所以上面为 true 时这里一定有值，不会出现互相打架的两列。
                # 自动地址解析不到时，退而用手动备注的地址判网络归属 —— 用户手动
                # 填的那份也想知道它在哪张网里。但 ip_in_pool（池外徽标）仍只描述
                # 自动识别到的地址，两者别混。
                # 键不含节点：机器迁移后条目还挂在旧节点下（见 manual_ip_index）
                manual_ip = manual_ips.get(
                    (
                        str(item.get("connection_id") or ""),
                        int(item.get("vmid") or 0),
                    ),
                    "",
                )
                effective = ip or manual_ip
                # 手动备注的地址也带上（搜索要能按它命中，见 app/guestquery.py）
                item["manual_ip"] = manual_ip
                item["ip_pool_name"] = ippool.pool_name_for_ip(pools, effective)

        # 创建时间：缓存里没有的逐台读一次 config（每台一次请求 + 进程内缓存，
        # 一轮有预算上限），取不到就留空 —— 它不比 IP 重要，不值得拖慢列表。
        # 仪表盘只要台数，不值得为它打这么多 config 请求（lightweight）。
        if items and not lightweight:
            await guest_created.fill(client, items)

        result.extend(items)

    if not result and failure is not None:
        _raise(failure)

    # 来源模板：列表页的「来源模板」列只需要名字，不展示节点 / VMID / 路径。
    # 一次审计查询解析整页来源，再在**本页已取到的清单**里找名字 —— 模板也在
    # cluster_resources 里，所以不需要为每一行再问一次 PVE。
    # 轻量列表（仪表盘只数台数）跳过，别为一个附加列多打一次库。
    if result and not lightweight:
        sources = await guest_created.sources_for(result)
        if sources:
            for item in result:
                key = (
                    str(item.get("connection_id") or ""),
                    str(item.get("node") or ""),
                    int(item.get("vmid") or 0),
                )
                source = sources.get(key)
                if not source:
                    continue
                item["source_template"] = {
                    "node": source["node"],
                    "vmid": source["vmid"],
                    "name": guest_names.get(
                        (
                            key[0],
                            str(source["node"]),
                            int(source["vmid"]),
                        ),
                        "",
                    ),
                }

    # 可见性：``visible_owners`` 返回「能看哪些归属人」的集合，
    # ``None`` = 不限制（管理员）。三种身份各自的结果见 security.visible_owners：
    # 默认租户 / 普通用户 → 只有自己；``shared`` 租户的成员与租户管理员 → 全租户；
    # 区域管理员 → 只有自己（区域在下面按 connection_region 另外收窄）。
    # 没有归属记录的存量机器对谁都不可见（严格隔离），管理员不受限制。
    # 虚拟机与容器是两套归属（KIND_VM / KIND_CT），按每台的 type 取对应那张表。
    visible = await security.visible_owners(user)
    # 两类归属都取：普通用户那侧只用来**过滤**，能看全量的人那侧还要用来
    # **回填**每一行的归属人 —— 列表里得看得到「这台归谁」，才筛得出「无人认领」
    # 的机器（那种机器在按人分配的那层额度里不算任何人，是一份白送的额度）。
    vm_owners = await ownership.owners_map(ownership.KIND_VM)
    ct_owners = await ownership.owners_map_for(ownership.KIND_CT)
    # 「连接 + VMID」索引：迁移过的机器归属行还挂在旧节点下，精确 ref 取不到时
    # 用它认领（VMID 在连接内唯一，见 ownership.identity_index）。
    vm_owner_index = ownership.identity_index(vm_owners)
    ct_owner_index = ownership.identity_index(ct_owners)
    # 运维代管（P2-7）：代管人在列表里也应当看到自己代管的机器，否则「能运维」
    # 只体现在直接拼 URL 上，列表反而找不到。两类客户机共用一张合并表 ——
    # 代管行的 ref 与归属同格式，容器也可能留有记在 KIND_VM 下的历史行。
    stewards = await ownership.guest_stewards_map()
    steward_index = ownership.identity_index(stewards)

    def _owner_of(item: Dict[str, Any]) -> str:
        is_ct = str(item.get("type") or "qemu") == "lxc"
        owners, index = (ct_owners, ct_owner_index) if is_ct else (vm_owners, vm_owner_index)
        conn = str(item.get("connection_id") or "")
        vmid = str(item.get("vmid") or "")
        found = owners.get(
            ownership.vm_ref(conn, str(item.get("node") or ""), vmid)
        )
        if found:
            return found
        # 旧版本记录的连接前缀是 "-"（当时用的是「当前连接」）
        return index.get((conn, vmid)) or index.get(("-", vmid)) or ""

    def _steward_of(item: Dict[str, Any]) -> str:
        conn = str(item.get("connection_id") or "")
        vmid = str(item.get("vmid") or "")
        found = stewards.get(
            ownership.vm_ref(conn, str(item.get("node") or ""), vmid)
        )
        if found:
            return found
        return steward_index.get((conn, vmid)) or steward_index.get(("-", vmid)) or ""

    region_admin = security.is_region_admin(user)
    me = str(user.get("username") or "")
    if visible is not None:
        if region_admin:
            # 区域管理员：本区域内的机器全部可见（不看归属），区域外一条不给
            result = [
                v
                for v in result
                if security.region_in_scope(user, str(v.get("connection_region") or ""))
            ]
        else:
            # ``sees`` 而不是 ``== visible``：集合永远不等于字符串，旧写法在
            # 租户共享打开后会静默返回空列表。代管行是显式授权，可以越过
            # 「只看得见自己」这一层（租户边界仍由写入侧保证同租户）。
            result = [
                v
                for v in result
                if ownership.sees(visible, _owner_of(v)) or _steward_of(v) == me
            ]
    if visible is None or region_admin or len(visible) > 1:
        # 只看得见自己机器的人不需要这个字段（回填也只是把他自己重复一遍），
        # 所以只给能看全量的人 —— 少一处「哪台归谁」的暴露面。
        # 区域管理员也算「能看全量」：他进这一页就是为了改派归属，列表里没有
        # 归属人只能凭记忆操作；单台的 /owner 接口本来就允许他读，可见范围也已
        # 按区域收窄，回填不算额外的信息面。
        # 租户 ``shared`` / 租户管理员（``len(visible) > 1``）同理：能看到同租户
        # 别人的机器，就必须知道每台归谁，否则列表里全是不认识的名字。
        for item in result:
            item["owner"] = _owner_of(item) or None
    # 代管人：能看全量的人（管理员 / 区域 / 同租户共享）看得到谁在代管；
    # 只有代管人自己那一份必须回填 —— 否则界面上的「代管」标记无从判断。
    can_see_all_guests = visible is None or region_admin or len(visible) > 1
    for item in result:
        steward = _steward_of(item)
        if steward and (can_see_all_guests or steward == me):
            item["steward"] = steward
    # connection_region 只用于上面的范围判定，不返回给前端
    for item in result:
        item.pop("connection_region", None)

    result.sort(key=lambda v: (v.get("node") or "", v.get("vmid") or 0))
    return result


@router.get("/vms")
async def list_vms(
    response: Response,
    node: Optional[str] = None,
    with_ip: bool = Query(False),
    # qemu（默认，保持既有行为）| lxc | all
    # ``all`` 给「虚拟机」列表页用：容器和虚拟机混排展示，靠返回里的
    # ``type`` 字段区分该调哪套接口。存量调用方不带这个参数，不受影响。
    guest_type: str = Query(default="qemu", alias="type", pattern="^(qemu|lxc|all)$"),
    # 轻量列表：只回台数 / 占用算得出来的字段（见 guest_summary_rows）。
    # 列表页仍用全量，第三方脚本的既有用法也保持不动。
    summary: bool = Query(False, description="只返回轻量字段，体积约为全量的 1/5"),
    limit: Optional[int] = Query(
        None,
        ge=1,
        description="只返回前 N 条（默认全量，保持既有语义）；实际总数见 X-Total-Count",
    ),
    # 分页 / 筛选参数刻意用**普通默认值**而不是 ``Query(...)``：这些接口会被
    # 单测与脚本直接调用（不经过 FastAPI 的依赖解析），``Query`` 对象传进函数体
    # 会在 ``split`` 处炸。范围校验放在 paginate_rows / guestquery 里做。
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
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> List[Dict[str, Any]]:
    """All VMs (and, with ``type=all``, containers), enriched where cheap.

    过滤与归属隔离都在 :func:`collect_vms` 里，导出接口共用同一份实现。

    返回有三种模式，按调用方给什么走什么：不给分页参数 = 全量（第三方脚本的既有
    语义）；只给 ``limit`` = 前 N 条；给 ``page`` = 服务端分页。``X-Total-Count``
    永远是**筛选后**的总数，前端据此算页数。

    筛选/排序在归属过滤之后做（``collect_vms`` 已经保证可见范围），所以任何
    参数组合都不会把不可见的机器捞回来。
    """
    rows = await collect_vms(
        user=user,
        node=node,
        with_ip=with_ip,
        guest_type=guest_type,
        lightweight=summary,
    )
    rows = guestquery.filter_rows(
        rows,
        status=status,
        tag=tag,
        q=q,
        owner=owner,
        refs=[item for item in refs.split(",") if item.strip()] if refs else None,
        include_templates=include_templates,
    )
    rows = guestquery.sort_rows(
        rows,
        sort=sort,
        order=order,
        pins=[item for item in pins.split(",") if item.strip()] if pins else None,
    )
    rows = guest_summary_rows(rows) if summary else rows
    return paginate_rows(rows, response, limit, page=page, page_size=page_size)


@router.get("/vms/{node}/{vmid}")
async def get_vm(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> Dict[str, Any]:
    client = get_client()

    try:
        config, status = await asyncio.gather(
            client.qemu_config(node, vmid),
            client.qemu_status(node, vmid),
        )
    except ProxmoxError as exc:
        await _raise_guest_read_error(client, node, vmid, "qemu", exc)

    config = config or {}
    status = status or {}

    # Enrich disk sizes from storage content, which the config alone lacks.
    disks = vmconfig.parse_config_disks(config)
    await _fill_disk_sizes(node, vmid, disks)

    networks = vmconfig.parse_config_networks(config)

    # The guest agent is optional; probe it but never fail the whole request.
    # agent 有两种合法写法：`1` 和 `enabled=1,fstrim_cloned_disks=1`（后者直接
    # int() 会 ValueError，整个详情接口 500），统一走 pve_flag 解析。
    agent_info: Optional[List[Dict[str, Any]]] = None
    agent_error: Optional[str] = None
    agent_enabled = pve_flag(config.get("agent", 0)) == 1
    if agent_enabled and status.get("status") == "running":
        try:
            agent_info = await asyncio.wait_for(
                client.qemu_agent_network(node, vmid), timeout=6.0
            )
        except (ProxmoxError, asyncio.TimeoutError) as exc:
            agent_error = getattr(exc, "message", None) or "guest agent 无响应"
    agent_interfaces = normalize_agent_interfaces(agent_info)

    # 来源模板：克隆一定会留审计（target 里带来源 VMID），链接克隆还能从磁盘的
    # base 卷名反推。拿到 VMID 后再问一次 PVE 要名字 —— PVE 自己是不记克隆来源的。
    source = await guest_created.source_of(_op_connection(), node, vmid, "qemu")
    if not source:
        source = guest_created.config_source(config, node)
    source_template = None
    if source.get("vmid"):
        origin_node = str(source.get("node") or node)
        source_template = {
            "node": origin_node,
            "vmid": int(source["vmid"]),
            "name": await _guest_name(client, origin_node, int(source["vmid"]), "qemu"),
        }

    return {
        "node": node,
        "vmid": vmid,
        "name": config.get("name") or status.get("name") or f"VM {vmid}",
        "template": pve_flag(config.get("template", 0)) == 1,
        # 挂起后 ``status/current`` 仍报 running（只有 qmpstatus=paused），
        # 而列表侧的资源视图会变成 paused。不纠正的话，同一台机器在列表里
        # 是「已挂起」、点进详情却是「运行中」，还给出关机 / 重启 / 挂起按钮。
        # 创建中的空壳（status=unknown）同样翻成「创建中」。
        "status": guest_ops.display_status(
            status.get("status", "unknown"),
            status.get("qmpstatus"),
            _op_kind_of(_op_connection(), node, vmid),
        ),
        "uptime": status.get("uptime"),
        # 创建时间：详情本来就已经把 config 取在手里了，这里是零成本
        "created": await guest_created.resolve(
            _op_connection(), node, vmid, "qemu", config
        ),
        "cpu": status.get("cpu"),
        "cpus": status.get("cpus"),
        "mem": status.get("mem"),
        "maxmem": status.get("maxmem"),
        "disk": status.get("disk"),
        "maxdisk": status.get("maxdisk"),
        "netin": status.get("netin"),
        "netout": status.get("netout"),
        "diskread": status.get("diskread"),
        "diskwrite": status.get("diskwrite"),
        "qmpstatus": status.get("qmpstatus"),
        "lock": status.get("lock"),
        "pid": status.get("pid"),
        "config": config,
        "disks": disks,
        "networks": networks,
        "tags": config.get("tags", ""),
        "description": config.get("description", ""),
        # 前端读的是顶层的 agent_enabled / agent_available / agent_interfaces
        # （见 src/api/types.ts 的 VmDetail）。三者语义不同，别混用：
        #   agent_enabled    —— 配置里开没开（agent: 1 / enabled=1）
        #   agent_available  —— 真的问过 Guest Agent 且它回话了
        #   agent_interfaces —— 客户机内网卡，已拍平成前端的命名
        # 嵌套的 agent 块保留给已有调用方，字段与上面保持一致。
        "agent_enabled": agent_enabled,
        "agent_available": agent_info is not None,
        "agent_interfaces": agent_interfaces,
        "agent": {
            "enabled": agent_enabled,
            "available": agent_info is not None,
            "error": agent_error,
            "interfaces": agent_interfaces,
        },
        "cloudinit": {
            "user": config.get("ciuser"),
            "nameserver": config.get("nameserver"),
            "sshkeys_set": bool(config.get("sshkeys")),
            "ipconfig": {
                k: v for k, v in config.items() if k.startswith("ipconfig")
            },
        },
        # 来源模板；没有（新建 / 导入 / ISO 安装）时为 null
        "source_template": source_template,
    }


async def _guest_name(client: Any, node: str, vmid: int, guest_type: str) -> str:
    """取一台机器的名字。

    模板已经被删时返回空串：来源仍然成立（VMID 是真的），所以这里只让名字空着，
    不至于把整条来源一起抹掉 —— 界面会退化成显示 ``#9000``。
    """
    family = "lxc" if guest_type == "lxc" else "qemu"
    try:
        cfg = await client.get(f"/nodes/{node}/{family}/{vmid}/config") or {}
    except ProxmoxError:
        return ""
    return str(cfg.get("name") or "")


async def _fill_disk_sizes(node: str, vmid: int, disks: List[Dict[str, Any]]) -> None:
    """Populate ``size`` (e.g. ``32G``) on disks parsed from the config.

    The size lives in the storage content listing, not the VM config, so we
    look it up per storage and match by volume id.
    """
    client = get_client()
    storages = {d.get("storage") for d in disks if d.get("storage")}
    if not storages:
        return

    size_map: Dict[str, str] = {}
    for storage in storages:
        try:
            content = await client.storage_content(node, storage or "", content="images")
        except ProxmoxError:
            continue
        for item in content or []:
            if item.get("vmid") == vmid and item.get("volid"):
                size_map[item["volid"]] = item.get("size")

    for disk in disks:
        raw_size = size_map.get(disk.get("volid", ""))
        if raw_size:
            gb = vmconfig.disk_size_to_gb(_format_bytes_to_size(raw_size))
            disk["size"] = f"{gb:g}G" if gb else ""
            disk["size_bytes"] = raw_size


def _format_bytes_to_size(value: Any) -> str:
    """Convert a byte count into a PVE-style size string (``32G``)."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    for unit, factor in (("T", 1024**4), ("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if num >= factor:
            return f"{num / factor:.2f}{unit}"
    return f"{num:.0f}"


@router.get("/vms/{node}/{vmid}/pending")
async def get_vm_pending(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        return await client.qemu_pending(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


@router.get("/vms/{node}/{vmid}/rrddata")
async def get_vm_rrddata(
    node: str,
    vmid: int,
    timeframe: str = Query(default="hour", pattern="^(hour|day|week|month|year)$"),
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        return await client.qemu_vm_rrddata(node, vmid, timeframe)
    except ProxmoxError as exc:
        _raise(exc)


@router.get("/vms/{node}/{vmid}/agent/network")
async def get_agent_network(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        return await client.qemu_agent_network(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


# ---- 重置客户机内用户口令 ----
# 具体通道（Guest Agent / cloud-init / 宿主机 SSH）与适用条件见 app.guestpasswd。
# 这两个接口要求 vm.config：改客户机口令等于拿到那台机器的最高权限，
# 和「改配置」是一个量级；执行那一侧还有二次确认（require_step_up）。
@router.get("/vms/{node}/{vmid}/password-methods")
async def vm_password_methods(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """这台虚拟机现在能走哪几条改口令的路（前端据此渲染方式单选组）。"""
    client = get_client()
    try:
        return await guestpasswd.inspect(guestpasswd.VM_KIND, client, node, vmid)
    except ProxmoxError as exc:
        _raise(exc)


@router.post("/vms/{node}/{vmid}/password")
async def reset_vm_password(
    node: str,
    vmid: int,
    payload: GuestPasswordRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    """重置虚拟机内某个用户的口令。"""
    client = get_client()
    target = f"{node}/{vmid}/{payload.username}"
    try:
        result = await guestpasswd.reset(
            guestpasswd.VM_KIND,
            client,
            node,
            vmid,
            username=payload.username,
            password=payload.password,
            method=payload.method,
        )
    except HTTPException as exc:
        # 审计里只记「谁给哪台哪个人改口令、为什么没成」，永不记口令本身
        await security.audit(
            request, user, "vm.password.reset", target=target,
            result="failed", detail=str(exc.detail)[:300],
        )
        raise
    await security.audit(
        request, user, "vm.password.reset", target=target,
        detail={
            "method": result.get("method"),
            "restarted": result.get("restarted"),
        },
    )
    return result


# ---- 在客户机内执行命令（Guest Agent）----
# 轮询节奏：最多约 12 秒。df 这类命令是毫秒级的，给足冗余只为应对卡住的客户机。
_AGENT_POLL_INTERVAL = 0.25
_AGENT_POLL_ATTEMPTS = 48

# df 可能的安装路径。绝大多数发行版 /bin 已是 /usr/bin 的软链，两条都试一遍最稳。
_DF_PROGRAMS = ("/bin/df", "/usr/bin/df")


async def _agent_run(client: Any, node: str, vmid: int, argv: List[str]) -> str:
    """在客户机内执行命令并取回 stdout。

    这条链路跨了「面板 → PVE → 客户机」三层，所以每一层失败都给明确的中文
    提示，否则用户只会看到一句笼统的错误，不知道该去查哪儿。
    """
    try:
        result = await client.qemu_agent_exec(node, vmid, argv)
    except ProxmoxError as exc:
        raise HTTPException(
            status_code=502,
            detail="Guest Agent 调用失败：" + str(exc.message)
            + "（请确认客户机内已安装并运行 qemu-guest-agent）",
        ) from exc

    pid = (result or {}).get("pid")
    if not pid:
        raise HTTPException(status_code=502, detail="Guest Agent 未返回执行句柄")

    for _ in range(_AGENT_POLL_ATTEMPTS):
        try:
            status = await client.qemu_agent_exec_status(node, vmid, pid)
        except ProxmoxError as exc:
            raise HTTPException(
                status_code=502,
                detail="读取客户机命令输出失败：" + str(exc.message),
            ) from exc

        if status.get("exited"):
            code = int(status.get("exitcode") or 0)
            out = decode_agent_output(status.get("out-data"))
            err = decode_agent_output(status.get("err-data"))
            if code != 0:
                raise HTTPException(
                    status_code=502,
                    detail="客户机内命令执行失败（" + " ".join(argv) + "）："
                    + ((err or out).strip()[-200:] or "退出码 " + str(code)),
                )
            return out
        await asyncio.sleep(_AGENT_POLL_INTERVAL)

    raise HTTPException(status_code=504, detail="客户机内命令执行超时")


@router.post("/vms/{node}/{vmid}/disk-usage")
async def get_vm_disk_usage(
    node: str,
    vmid: int,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> Dict[str, Any]:
    """读取**客户机内**各文件系统的真实用量。

    为什么非得进客户机里跑 ``df``：

    * PVE 对 QEMU 虚拟机的 ``status.disk`` / rrddata 的 ``disk`` **恒为 0**
      （那是容器的字段），``maxdisk`` 只是磁盘的分配总量，
      所以 ``disk / maxdisk`` 永远算出 0%。
    * Guest Agent 的 ``guest-get-fsinfo`` 本可以给出 ``total-bytes`` /
      ``used-bytes``，但那是较新版本（QEMU GA ≥ 5.2）才有的**可选**字段 ——
      实测这台 CentOS 7 自带 2.12，返回里连字段名都没有。

    所以这是当前唯一能拿到客户机真实磁盘用量的途径。用 POST 而不是 GET：
    它会在客户机里真起一个进程，语义上不是「读一份缓存」。
    注意只支持有 POSIX 工具的客户机（Windows 客户机没有 df，会明确报错）。
    """
    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if pve_flag(config.get("agent", 0)) != 1:
        raise HTTPException(
            status_code=400,
            detail="该虚拟机未启用 Guest Agent，无法读取客户机磁盘用量",
        )

    output = ""
    last_error: Optional[HTTPException] = None
    for program in _DF_PROGRAMS:
        try:
            # -P：POSIX 单行格式；-B1：以字节为单位，免得再猜块大小
            output = await _agent_run(client, node, vmid, [program, "-P", "-B1"])
            break
        except HTTPException as exc:
            last_error = exc
    else:
        raise last_error or HTTPException(
            status_code=502, detail="无法在客户机内执行 df"
        )

    filesystems = parse_df_output(output)
    await security.audit(
        request, user, "vm.disk_usage", target=f"{node}/{vmid}",
        detail={"filesystems": len(filesystems)},
    )
    return {
        "filesystems": filesystems,
        # 解析不出内容时把原始输出带回去，方便排查少见的 df 实现
        "raw": "" if filesystems else output.strip()[:500],
    }


@router.post("/vms/{node}/{vmid}/console/serial-login")
async def enable_serial_login(
    node: str,
    vmid: int,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.console")),
) -> Dict[str, Any]:
    """让客户机在 serial0 上跑一个 getty —— 这是「终端」能看到登录提示的前提。

    面板的终端只是把 PVE 的 serial0 pty 接到浏览器上：客户机里没有进程在这个
    tty 上等待输入时，画面就永远停在 ``starting serial terminal on interface
    serial0`` 这一行（PVE 自带的 xterm 也一样）。Linux 客户机只要
    ``systemctl enable --now serial-getty@ttyS0`` 就会立刻出现 login 提示，
    不需要重启 —— 但绝大多数发行版默认没启这个单元。

    这属于**改客户机**，不是改 PVE 配置，所以走 Guest Agent，并要求客户机里
    已经装了 qemu-guest-agent；非 systemd（Alpine 的 inittab / OpenWrt）与
    Windows（EMS 重定向）都做不了，直接给出明确说明而不是抛一句 systemctl 的
    原始报错。
    """
    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if not any(str(key).startswith("serial") for key in config):
        raise HTTPException(
            status_code=400,
            detail="该虚拟机还没有串口：请先在「硬件」里添加 serial0，再回到终端",
        )

    if str(config.get("ostype") or "").startswith("win"):
        raise HTTPException(
            status_code=400,
            detail="Windows 需要在客户机里开启 EMS 串口重定向（bcdedit /emssettings），"
            "面板无法代劳",
        )

    if pve_flag(config.get("agent", 0)) != 1:
        raise HTTPException(
            status_code=400,
            detail="该虚拟机未启用 QEMU Guest Agent，无法在客户机内启用串口登录",
        )

    command = "systemctl enable --now serial-getty@ttyS0"
    try:
        output = await _agent_run(client, node, vmid, ["/bin/sh", "-c", command])
    except HTTPException as exc:
        await security.audit(
            request, user, "vm.console.serial_login", target=f"{node}/{vmid}",
            result="failed", detail=str(exc.detail)[:300],
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail="启用串口登录失败：" + str(exc.detail)
            + "（非 systemd 的客户机需要手工把 getty 接到 ttyS0）",
        ) from exc

    await security.audit(
        request, user, "vm.console.serial_login", target=f"{node}/{vmid}",
        detail={"command": command},
    )
    return {"ok": True, "output": output}


# ============================================================== create path
@router.get("/vms/operations")
async def list_vm_operations(
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> Dict[str, Any]:
    """面板正在对哪些虚拟机做什么（创建中 / 启动中 / 关机中 / 重启中）。

    只登记面板自己发起的操作（见 :mod:`app.guest_ops`）。列表页拿它做两件事：

    * 给已经在列表里的机器挂「启动中 / 重启中」徽标；
    * 给**还没出现在 PVE 列表里**的创建操作生成占位行 —— 用户点完下发不必
      盯着空列表猜是不是失败了。

    可见性：管理员看全部；其余账号按 ``visible_owners``（自己 / 同租户 /
    区域管理员只有自己）过滤。创建中的机器还没有归属记录，所以这里按
    「谁发起的」判，而不是按 guest ref。
    """
    items = await guest_ops.active()

    # 顶栏聚焦某条连接时只回那一套（与列表的 scoped 请求一致）
    conn = requested_connection()
    if conn:
        items = [item for item in items if item["connection_id"] == conn]

    owners = await security.visible_owners(user)
    if owners is not None:
        items = [item for item in items if item["username"] in owners]

    # 区域管理员还要按区域收窄：上面那层只回答「谁发起的」，而列表本身是按
    # 连接所属区域过滤的（见 collect_vms）。区域被改派之后，旧操作不该越区可见。
    if security.is_region_admin(user):
        items = [
            item
            for item in items
            if security.region_in_scope(
                user, store.connection_region(item["connection_id"])
            )
        ]

    if items:
        labels = {
            str(c.get("id") or ""): connection_label(c)
            for c in store.get_connections()
        }
        for item in items:
            item["connection_name"] = labels.get(item["connection_id"], "")

    return {"items": items}


@router.get("/vms/quota")
async def get_vm_quota(
    user: Dict[str, Any] = Depends(security.get_current_user),
) -> Dict[str, Any]:
    """当前的下发配额读数（配额 / 已用 / 可下发 / 我还能不能建）。

    任何登录用户都能读：创建向导要靠它在提交前就把「还能建几台」摆在明面上，
    而不是等提交后被 403 打回来。
    """
    return await quota.usage(user, "vm")


#: 勾了「接入安全管控」的 DHCP 机器：等它自报地址的节奏。机器从创建到 Guest
#: Agent 能应答通常要 1-3 分钟，给足 10 分钟；超过就放弃（见 _await_managed_registration）
MANAGED_IP_TRIES = 30
MANAGED_IP_DELAY = 20.0


def _managed_ip(payload: VmCreateRequest) -> str:
    """「接入安全管控」可以直接用的静态地址；DHCP 或没配时返回空串。

    只取第一个非 DHCP 的地址：有静态地址就当场登记（地址是确定的），
    多网卡时按网卡顺序取第一个静态的 —— 与 cloud-init 里 ``ipconfig0`` 的
    优先顺序一致。返回空串表示这台机器是 DHCP、要等它自己报地址。
    """
    ci = payload.cloudinit
    if not ci:
        return ""
    for item in ci.ip_configs or []:
        raw = str(getattr(item, "ip", "") or "").strip()
        if raw and raw.lower() != "dhcp":
            return raw.split("/")[0]
    return ""


def _managed_ssh_user(payload: VmCreateRequest) -> str:
    return str((payload.cloudinit.user if payload.cloudinit else "") or "root")


def _managed_host_name(payload: VmCreateRequest, vmid: int) -> str:
    """受管主机的显示名，形如 ``web01（pve/107）``。

    创建时与「等地址」时（后台任务 / 周期兜底）都要用到，所以抽出来 ——
    两处拼得不一样的话，界面上同一台机器会换个名字出现。改名同步
    （:func:`sshremote.rename_vm_hosts`）也按同一格式重拼，避免出现两种写法。
    """
    return sshremote.managed_host_name(payload.name, payload.node, vmid)


async def _register_managed(
    payload: VmCreateRequest, vmid: int, user: Dict[str, Any], ip: str
) -> None:
    """把刚下发的机器登记成受管主机（凭据 = 面板统一密钥对）。

    失败**不影响**创建结果：机器已经建好了，登记失败只是少一台被管控的机器，
    记 warning 让用户能从日志里查到。指纹留空 —— 机器这时还在 cloud-init 阶段，
    等后台巡检连上后由 ``sshremote.adopt_panel_hosts`` 自动采纳。
    """
    try:
        await sshremote.register_managed_host(
            name=_managed_host_name(payload, vmid),
            host=ip,
            ssh_username=_managed_ssh_user(payload),
            conn_id=_managed_conn_id(),
            node=str(payload.node or ""),
            vmid=int(vmid),
            owner=str(user.get("username") or ""),
        )
    except Exception:  # noqa: BLE001 - 登记失败不该让创建接口报错
        logger.exception("登记面板下发主机失败：%s（%s/%s）", ip, payload.node, vmid)


async def _await_managed_registration(
    payload: VmCreateRequest, vmid: int, user: Dict[str, Any]
) -> None:
    """DHCP 机器：等它自己报出地址，再登记成受管主机（后台任务）。

    为什么必须等：DHCP 的地址在创建那一刻并不存在（cloud-init 里只有 ``ip=dhcp``），
    面板唯一的来源是**客户机自报** —— 虚拟机走 Guest Agent（见 :mod:`app.guestip`），
    所以**镜像里得有 qemu-guest-agent**。等不到就记一条 warning 并且不登记：
    宁可这台机器不进受管主机列表，也不要留一条永远连不上的记录。

    这个任务只覆盖创建后的这十分钟。面板若在这期间重启，它会丢 —— 所以创建时
    已经把意图写进 sshremote 的待登记队列，由周期作业 ``host_sync`` 兜底。
    """
    node = str(payload.node or "")
    conn_id = _managed_conn_id()
    for _ in range(MANAGED_IP_TRIES):
        ip = ""
        try:
            client = client_for_connection(conn_id)
            ip = await guestip.resolve(
                client,
                {"node": node, "vmid": int(vmid), "type": "qemu", "status": "running"},
            )
        except Exception:  # noqa: BLE001 - 机器还没起来 / 连接抖动都很正常
            ip = ""
        if ip:
            try:
                await _register_managed(payload, vmid, user, ip)
                await sshremote.forget_pending_registration(conn_id, node, vmid)
                logger.info("机器 %s/%s 已自报地址 %s，登记为受管主机", node, vmid, ip)
            except Exception:  # noqa: BLE001
                logger.warning("登记 DHCP 机器 %s/%s 失败", node, vmid, exc_info=True)
            return
        await asyncio.sleep(MANAGED_IP_DELAY)
    logger.warning(
        "机器 %s/%s 在 %d 秒内没有自报地址（镜像里没有 qemu-guest-agent？），"
        "未登记为受管主机 —— 可在「SSH 安全 → 受管主机」里手工添加",
        node,
        vmid,
        int(MANAGED_IP_TRIES * MANAGED_IP_DELAY),
    )


async def _enqueue_managed_registration(
    payload: VmCreateRequest, vmid: int, user: Dict[str, Any]
) -> None:
    """勾了「接入安全管控」的机器：地址已定就立刻登记，DHCP 则排队等地址。"""
    if not (payload.cloudinit and payload.cloudinit.enabled):
        # 没有 cloud-init 就没有注入公钥的入口，面板拿不到登录凭据 —— 这类机器
        # 等下去也不会有结果（最多等到队列超期），不如当场说清
        logger.warning(
            "接入安全管控需要 cloud-init（面板公钥要写进去），%s/%s 未登记为受管主机",
            payload.node,
            vmid,
        )
        return
    ip = _managed_ip(payload)
    if ip:
        # 静态地址确定，立刻登记（机器还没起来也没关系，指纹由巡检逐轮采纳）
        await _register_managed(payload, vmid, user, ip)
        return
    # DHCP：先把意图记进队列（面板中途重启也不会忘），再起个后台任务盯紧这十分钟
    conn_id = _managed_conn_id()
    await sshremote.remember_pending_registration(
        {
            "conn_id": conn_id,
            "node": str(payload.node or ""),
            "vmid": int(vmid),
            "name": _managed_host_name(payload, vmid),
            "ssh_username": _managed_ssh_user(payload),
            "owner": str(user.get("username") or ""),
        }
    )
    asyncio.create_task(_await_managed_registration(payload, vmid, user))


#: 模板系统盘容量的缓存时长（秒）。模板改盘是低频操作，60 秒足够；换来的是
#: 批量下发 N 台只读一次模板 config。
TEMPLATE_ROOTFS_TTL = 60.0


async def _template_rootfs_gb(client: Any, node: str, vmid: int) -> Optional[int]:
    """模板系统盘容量（GB）；读不到返回 None（按「未知」处理，不拦建机）。"""
    if not node or not vmid:
        return None

    async def _load() -> Optional[int]:
        # 不吞异常：失败若返回 None，pvecache 会把「读不到」缓存 60 秒，
        # 之后的建机就都跳过校验了。让异常传出去，外层返回 None 且不写缓存。
        config = await client.qemu_config(node, int(vmid))
        return diskspec.root_disk_gb(config or {})

    try:
        return await pvecache.cached(
            f"vms:template-rootfs:{_op_connection()}:{node}:{vmid}",
            TEMPLATE_ROOTFS_TTL,
            _load,
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败一律放行，见函数注释
        logger.warning(
            "读不到模板 %s/%s 的系统盘容量，跳过容量校验：%s", node, vmid, exc
        )
        return None


async def _ensure_spec_disk_fits(payload: VmCreateRequest, client: Any) -> None:
    """规格盘与模板系统盘的容量守卫（单台 / 批量共用）。

    必须在任何 PVE 写操作之前：规格小于模板时直接 400，不产出半成品。规格大于
    模板时照常创建 —— 用链接克隆还是完整克隆是用户的选择，能不能扩得动由存储
    决定，扩不动会在 ``disk_note`` / ``disk_ok`` 里如实回报。开关关闭或模板容量
    读不到时放行 —— 「不知道」不能变成「不让建」。
    """
    clone = payload.clone_from
    if not clone or not clone.disk_size:
        return
    if not await diskspec.guard_enabled():
        return
    required = await _template_rootfs_gb(client, clone.node, clone.vmid)
    problem = diskspec.check_clone_disk(int(clone.disk_size), required)
    if problem:
        raise ProxmoxError(
            str(problem["message"]),
            status_code=400,
            code=str(problem["code"]),
        )


@router.post("/vms")
async def create_vm(
    payload: VmCreateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.create")),
) -> Dict[str, Any]:
    """Create a VM, either blank, from a cloud image, or as a clone."""
    client = get_client()
    payload.name = _require_vm_name(payload.name, payload.vmid)

    # --- 范围校验：节点必须对该用户开放，连接必须在其区域内 ---
    # 这道校验以前完全没有：前端把节点下拉隐藏了，但接口直接收 payload.node，
    # 换一条连接 + 任意节点名就能把机器建到不该去的地方（特殊项目节点尤其）。
    connection_id = _op_connection()
    security.ensure_region_allowed(user, connection_id)
    await security.ensure_node_allowed(user, connection_id, payload.node)
    if payload.clone_from:
        # 源节点（模板所在）与落点节点（跨节点克隆时的 target_node）都要校验：
        # 只挡前者的话，把 target_node 写成一台受限节点就能把机器建过去。
        for clone_node in (payload.clone_from.node, payload.clone_from.target_node):
            if clone_node:
                await security.ensure_node_allowed(user, connection_id, clone_node)

    # --- 规格盘 vs 模板系统盘：装不下就别建 ---
    # 放在额度之前：额度是按容量算的，先报「磁盘不够」比先报「额度超了」更准确，
    # 也不会出现「额度检查通过、克隆却建出起不来的机器」。
    await _ensure_spec_disk_fits(payload, client)

    # --- 虚拟机额度：可下发为 0（或已用达到上限）时普通用户不能再建 ---
    # 放在最前面，别等做完 DNS / VMID / 存储探测才告诉人家不行。
    await quota.enforce_for_create(user, request, "vm")
    # --- 资源额度（按所有者分配）：核数 / 内存 / 磁盘 ---
    # 克隆时磁盘随来源机器，磁盘总量要把「系统盘目标容量 + 额外数据盘」一起算，
    # 只算一边会漏掉整块盘（见 _requested_disk_gb）。
    await quota.enforce_create(
        user,
        request,
        "vm",
        spec={
            "cores": payload.cores * payload.sockets,
            "memory_mb": payload.memory,
            "disk_gb": _requested_disk_gb(payload),
        },
        source=(payload.clone_from.node, payload.clone_from.vmid)
        if payload.clone_from
        else None,
    )

    return await _create_vm_core(payload, request, user, client)


def _is_dhcp(value: Any) -> bool:
    """这个 IP 取值是不是「自动获取」。空串按 DHCP 处理（与 ``format_ipconfig`` 一致）。"""
    text = str(value or "").strip().lower()
    return not text or text in ("dhcp", "auto")


def _vlan_of(value: Any) -> Optional[int]:
    try:
        tag = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return tag if 1 <= tag <= 4094 else None


async def _assign_dhcp_ips(
    payload: VmCreateRequest,
    client: Any,
    user: Dict[str, Any],
    vmid: int,
) -> List[ippool.Allocation]:
    """把 cloud-init 里的 ``ip=dhcp`` 换成地址池中的一个空闲静态地址。

    为什么在**创建时**做而不是等客户机起来：DHCP 的语义在这里被改成「由面板从
    地址池自动分配」，地址必须在写 PVE 配置之前就定下来，否则机器仍会去找外部
    DHCP 服务器。分配结果直接写进 ``ipconfigN``（``ip=<地址>/<掩码>,gw=<网关>``），
    后续的占用判定就能从配置里扫到它（见 :mod:`app.ippool`）。

    没有匹配的池时保持 ``ip=dhcp`` —— 存量环境可能根本没配池，那种情况下外部
    DHCP 仍是唯一选择。**有池但满了**则由 :class:`ippool.PoolExhausted` 抛给调用方，
    不会悄悄退回外部 DHCP。

    返回本次真正分配出去的地址，供调用方在创建失败时释放。
    """
    if payload.template_mode:
        return []

    # 克隆体会**整体继承**模板的 ``ipconfigN``。模板里若写的是静态地址，每一个
    # 克隆体都会拿到同一个 IP —— 下发出来立刻撞地址，而列表上还显示得好好的
    # （配置里确实是这个地址）。所以哪怕调用方没启用 cloud-init 覆盖，只要源机器
    # 带静态地址，也必须重新分配。
    source_cfg: Dict[str, Any] = {}
    if payload.clone_from:
        try:
            source_cfg = await client.qemu_config(
                payload.clone_from.node, int(payload.clone_from.vmid)
            ) or {}
        except Exception:  # noqa: BLE001 - 读不到就按「没有继承地址」处理
            source_cfg = {}

    ci = payload.cloudinit
    if ci is None or not ci.enabled:
        inherited = ippool.config_ips(source_cfg)
        if not inherited:
            return []
        logger.info(
            "克隆源 %s/%s 带静态地址 %s：为 %s/%s 重新分配，避免克隆体撞地址",
            payload.clone_from.node,
            payload.clone_from.vmid,
            ",".join(inherited),
            payload.node,
            vmid,
        )
        ci = CloudInitSpec(enabled=True)
        payload.cloudinit = ci

    networks = list(payload.networks or [])
    entries = list(ci.ip_configs or [])
    count = max(len(networks), len(entries), 1)

    scopes: List[ippool.PoolScope] = []
    for index in range(count):
        if index < len(networks):
            net = networks[index]
            scopes.append(
                ippool.PoolScope(
                    bridge=str(net.bridge or ""),
                    vlan=net.vlan_tag,
                    pool_id=net.pool_id,
                )
            )
        else:
            # 克隆模式下请求体里没有 networks：克隆体会继承模板的网卡，按源机
            # 配置取网桥 / VLAN，否则会把别的二层网络的地址填进来。
            scopes.append(ippool.PoolScope())

    if not networks and payload.clone_from:
        parsed = vmconfig.parse_config_networks(source_cfg)
        for index in range(min(count, len(parsed))):
            item = parsed[index]
            scopes[index] = ippool.PoolScope(
                bridge=str(item.get("bridge") or ""),
                vlan=_vlan_of(item.get("tag")),
                # 克隆体沿用模板网卡：用户在「IP 列表」里选的网段只能从
                # ip_configs 带进来。丢了它就会按网桥猜一个池 —— 多池共用同一
                # 网桥时，用户选的「测试网」永远轮不到。
                pool_id=(
                    entries[index].pool_id if index < len(entries) else None
                ),
            )

    targets = [
        index
        for index in range(count)
        if index >= len(entries) or _is_dhcp(entries[index].ip)
    ]
    if not targets:
        return []

    allocations = await ippool.allocate(
        [scopes[index] for index in targets],
        owner_scope=security.visible_owner(user),  # 写入语义：归属只能记一个人
        node=str(payload.node or ""),
        connection_id=_op_connection(),
        vmid=int(vmid),
        guest_type="qemu",
    )

    # 补齐到 count：``build_cloudinit_config`` 会按 max(网卡数, 条目数, 1) 写
    # ipconfigN，缺的条目本来就是 ip=dhcp；这里显式建出来才能把地址填进去。
    while len(ci.ip_configs) < count:
        ci.ip_configs.append(IpConfig())

    assigned: List[ippool.Allocation] = []
    for index, allocation in zip(targets, allocations):
        if allocation is None:
            continue
        entry = ci.ip_configs[index]
        entry.ip = allocation.cidr
        if allocation.gateway and not str(entry.gateway or "").strip():
            entry.gateway = allocation.gateway
        assigned.append(allocation)
    if assigned:
        logger.info(
            "虚拟机 %s/%s 的 DHCP 地址来自地址池：%s",
            payload.node,
            vmid,
            ", ".join(item.cidr for item in assigned),
        )
    return assigned


#: 后台通知任务的强引用集合。``asyncio`` 只持弱引用，未完成的 task 在事件循环
#: 里有 GC 机会时可能被回收（官方文档明确要求调用方保存引用）。
_BACKGROUND_TASKS: set = set()


def _spawn_deploy_notice(user: Dict[str, Any], info: Any) -> None:
    """把「建好了，这是连接信息」的通知丢到后台执行。

    为什么不在请求里等：``notify_deployed`` 除了写站内信，还会走**同步 SMTP**
    发邮件（用户开了邮箱提醒时），最慢能到几秒 —— 那是创建响应里最不该出现的
    阻塞点。通知是「尽力而为」：投递失败不影响机器本身，也不该让创建变慢。
    """
    try:
        task = asyncio.create_task(guestnotify.notify_deployed(user, info))
    except RuntimeError:  # pragma: no cover - 没有运行中的事件循环（如单测直接调用）
        return
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def _create_vm_core(
    payload: VmCreateRequest,
    request: Request,
    user: Dict[str, Any],
    client: Any,
) -> Dict[str, Any]:
    """单台创建主体（不含范围 / 额度预检）。

    批量入口先做一次总量预检，再逐台调用这里；单台入口在两个预检之后调用这里。
    归属、审计、通知、创建时间、克隆覆盖全部留在这条路径上，避免批量版本成为
    第二套实现而慢慢长歪。
    """
    # 单台入口已在最前面校验过；批量入口逐台走到这里也要过同一道闸，
    # 确保批量里的非法名称只让那一台失败并给出能照着改的提示。
    payload.name = _require_vm_name(payload.name, payload.vmid)
    # 已下线模板：普通用户直接调接口也不能克隆；管理员不受限制。
    if payload.clone_from and not template_visibility.can_bypass(user):
        if await template_visibility.is_hidden(
            connection_id=_op_connection(),
            node=payload.clone_from.node,
            vmid=payload.clone_from.vmid,
        ):
            raise HTTPException(status_code=403, detail="该模板已下线，暂不可用")
    # 批量入口的额度是「总量预检」，逐台的容量冲突只有到这里才知道；单台入口
    # 在前面已查过一次，这里走 60 秒缓存，不会多打一次 PVE。
    await _ensure_spec_disk_fits(payload, client)

    # 主 IP 地址数额度：每台新机器按一条主地址计（口径见 app.quota.ip_usage_for）
    await quota.enforce_ip_create(user)

    # --- 未单独指定 DNS 时套用面板默认 DNS -------------------------------
    # 模板机多为 DHCP，客户机的 NetworkManager 常被路由器 RA 下发的 DNS 带跑；
    # 局域网是"假 IPv6"时那组 DNS 不可达，虚拟机就会完全解析不了域名。
    # 只在本次确实要用 cloud-init 时注入，避免给不用 cloud-init 的机器写无用键。
    if payload.cloudinit and payload.cloudinit.enabled:
        payload.cloudinit.nameserver = await defaults.effective_dns(
            payload.cloudinit.nameserver
        )
        # 「接入安全管控」要先把面板公钥写进 cloud-init，机器起来后面板才连得上它
        # 做采集。前提是地址确定：DHCP 的机器面板无从得知 IP，登记了也是一台永远
        # 连不上的空主机，所以这里当场拦住，别等用户以后发现它一直「未确认」。
        # 公钥注入不依赖地址（cloud-init 里写好，机器起来就生效），所以静态与
        # DHCP 都一样注入。地址哪来的见 _enqueue_managed_registration 的说明 ——
        # DHCP 的机器等它自己报出地址才登记。
        if payload.manage:
            payload.cloudinit.ssh_keys = await panelkey.with_public_key(
                payload.cloudinit.ssh_keys
            )

    # --- resolve VMID -------------------------------------------------
    vmid = payload.vmid
    if not vmid:
        try:
            vmid = await client.nextid()
        except ProxmoxError as exc:
            _raise(exc)

    # --- DHCP → 地址池 ------------------------------------------------
    # 用户选 DHCP 时，面板从 IP 地址池里挑一个空闲地址写成静态下发，而不是让
    # 客户机去问外部 DHCP 服务器。没有匹配的池时保持 DHCP（存量环境兼容）；
    # 池满则直接报错，不静默退回外部 DHCP。
    try:
        await _assign_dhcp_ips(payload, client, user, vmid)
    except ippool.PoolExhausted as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # --- clone path ---------------------------------------------------
    if payload.clone_from:
        try:
            result = await _create_from_clone(payload, vmid, request, user)
        except Exception:
            # 克隆失败（或配置覆盖失败）：把刚占住的地址还回池里
            await ippool.release_guest(_op_connection(), payload.node, vmid)
            raise
        # 克隆也要登记 —— 快速部署走的正是这条路（链接克隆模板）。公钥在上面
        # 的 cloud-init 块里已经注入过了（那块在克隆委派之前），这里只差把主机
        # 记下来。少了这一步，勾了「接入安全管控」的快速部署会静默失效。
        if payload.manage:
            await _enqueue_managed_registration(payload, vmid, user)
        # 克隆体同样可能落在回收的 VMID 上：旧的 IP 记录若还留着（面板外删除、
        # 面板重启之类会留下），列表会把上一台机器的地址贴到这台新机器上。
        # 非克隆分支在建机末尾已经清过一次，这条路一直漏着 —— 而快速部署走的
        # 正是克隆。克隆可以落到 target_node，缓存键带节点，必须按实际落点清。
        clone_node = payload.clone_from.target_node or payload.clone_from.node
        await guestip.forget(_op_connection(), clone_node, vmid, "qemu")
        # 系统类型缓存同理：VMID 回收后同号新机器可能是另一种系统（实测 108
        # 从 ubuntu 换成 centos，图标最长 6 小时仍停在 ubuntu —— 节点汇总缓存
        # 只看「vmid 还在不在」，同号重建不会让它失效）。
        guestostype.forget(_op_connection(), clone_node, "qemu", vmid)
        # 置顶 / 收藏与 IP 缓存同理：都是按 vmid 记账。上一台同号机器若是面板外
        # 删掉的就走不到删除接口，这里兜底清一次，新克隆体从默认状态开始。
        await prefs.forget_guest_refs(_op_connection(), clone_node, vmid)
        return result

    # --- build config -------------------------------------------------
    storage_types = await _storage_type_map(payload.node)
    import_disk = bool(payload.cloud_image)
    try:
        config = vmconfig.build_vm_config(
            payload, vmid=vmid, storage_types=storage_types, import_disk=import_disk
        )
    except ValueError as exc:
        # 参数本身就不合法（如启动顺序写成旧版的 cdn）：当场说清楚，
        # 别等 PVE 回一句看不懂的格式错误。
        await ippool.release_guest(_op_connection(), payload.node, vmid)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        result = await client.qemu_create(payload.node, config)
    except ProxmoxError as exc:
        # 建机没成功：把刚占住的池地址还回去（等保鲜期太慢，池会白少一个地址）
        await ippool.release_guest(_op_connection(), payload.node, vmid)
        await security.audit(
            request, user, "vm.create", target=f"{payload.node}/{vmid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(exc.message, str(exc)):
            raise HTTPException(
                status_code=400, detail=_vm_name_error(payload.name, vmid)
            ) from exc
        _raise(exc)

    upid = result if isinstance(result, str) else (result or {}).get("task", "")

    # 创建中的占位状态：PVE 要先把 config 写出来，这台机器才会出现在
    # /cluster/resources 里。这段时间列表里没有它，用户会以为下发失败。
    # 记下 vmid / 名称，列表页据此先插一行「创建中」。
    # 转模板的机器不进列表（模板统一在模板页管理），不登记占位。
    if not payload.template_mode and isinstance(upid, str) and upid.startswith("UPID:"):
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id=_op_connection(),
            node=payload.node,
            vmid=vmid,
            name=payload.name,
            upid=upid,
            username=str(user.get("username") or ""),
        )

    # 审计与「创建时间」互不依赖，并发写掉：串行时是两次数据库往返，批量下发
    # N 台就是 2N 次，而这段本来就在建机请求的关键路径上。
    # 创建时间这份记录是必需的：PVE 的 meta.ctime 在建机瞬间可能还没写好（列表
    # 轮询先读到就会显示「没有创建时间」），克隆 / 恢复时又会被继承 —— 见
    # app/guest_created.py。这里记的是准确的建机时刻。
    await asyncio.gather(
        security.audit(
            request, user, "vm.create", target=f"{payload.node}/{vmid}",
            detail=_audit_detail(config),
        ),
        guest_created.record(
            _op_connection(),
            payload.node,
            vmid,
            "qemu",
            source="import" if import_disk else "create",
            username=str(user.get("username") or ""),
        ),
    )

    # --- post-create steps that must finish before the VM is usable ----
    post_steps: List[str] = []
    if import_disk:
        try:
            await _import_cloud_image(
                client, payload, vmid, upid, post_steps
            )
        except ProxmoxError as exc:
            # 建机请求已经成功、机器也已存在，但镜像导入失败或未完成。
            # 不能用 2xx（207）返回：前端按 2xx 当成功，会把一台开不了机的
            # 空壳当模板建好。500 才会被统一错误处理拦下来并显示原因。
            raise HTTPException(
                status_code=500,
                detail=(
                    f"虚拟机 {vmid} 已创建，但导入 cloud 镜像失败：{exc.message}。"
                    "请检查镜像路径与存储类型。"
                ),
            ) from exc

    if payload.template_mode:
        try:
            # 未导入镜像时建机任务本身可能还在跑（VM 带 lock），直接转模板会被
            # PVE 以「VM is locked」拒绝，结果就是只留下一台虚拟机。
            if not import_disk and isinstance(upid, str) and upid.startswith("UPID:"):
                status = await client.wait_for_task(upid, timeout=1800)
                if not task_exit_ok(status.get("exitstatus")):
                    raise ProxmoxError(
                        f"任务执行失败（{status.get('exitstatus') or '未知'}），"
                        f"详见任务日志 {upid}",
                        status_code=500,
                    )
            tpl_result = await client.qemu_to_template(payload.node, vmid)
            tpl_upid = (
                tpl_result
                if isinstance(tpl_result, str)
                else (tpl_result or {}).get("task", "")
            )
            if isinstance(tpl_upid, str) and tpl_upid.startswith("UPID:"):
                status = await client.wait_for_task(tpl_upid, timeout=600)
                if not task_exit_ok(status.get("exitstatus")):
                    raise ProxmoxError(
                        f"任务执行失败（{status.get('exitstatus') or '未知'}），"
                        f"详见任务日志 {tpl_upid}",
                        status_code=500,
                    )
                post_steps.append(tpl_upid)
        except ProxmoxError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"虚拟机 {vmid} 已创建，但转换为模板失败：{exc.message}",
            ) from exc
        # 模板刚建好：模板元信息与克隆前系统盘容量都按 (连接, 节点, VMID)
        # 缓存，不清的话界面在 5 分钟内还会显示同号旧盘 / 旧系统的数据。
        pvecache.invalidate("templates:meta:")
        pvecache.invalidate("vms:template-rootfs:")

    # 记录归属（普通用户只能看到自己创建的虚拟机）+ 勾了「接入安全管控」时的
    # 受管主机登记：两者互不依赖，并发写。后者此刻只写一条记录、指纹留空 ——
    # 机器还在 cloud-init 阶段，等后台巡检连上后自动采纳（见 adopt_panel_hosts）。
    tail: List[Any] = [
        ownership.claim(
            ownership.KIND_VM,
            ownership.vm_ref(_op_connection(), payload.node, vmid),
            str(user.get("username") or ""),
        )
    ]
    if payload.manage:
        tail.append(_enqueue_managed_registration(payload, vmid, user))
    await asyncio.gather(*tail)

    # 新机器可能复用了回收的 VMID：旧的 IP 记录若还留着（面板外删除、面板重启
    # 之类会留下），会贴到这台新机器上。清一次，让列表从这台机器自己的配置 /
    # Agent 重新解析 —— 否则「刚建出来的机器显示着别人的地址」。
    await guestip.forget(_op_connection(), payload.node, vmid, "qemu")
    # 系统类型缓存（6 小时）：同号上一台可能是另一种系统，不清就会画错图标
    guestostype.forget(_op_connection(), payload.node, "qemu", vmid)
    # 置顶 / 收藏同样是按 vmid 记账的：上一台同号机器可能是在面板外回收的，
    # 走不到删除接口，这里兜底清掉，保证新机器默认未收藏、未置顶。
    await prefs.forget_guest_refs(_op_connection(), payload.node, vmid)

    # 下发通知：把「怎么连上它」告诉创建者（站内消息 + 他开了邮箱提醒就发邮件）。
    # **丢到后台**：邮件走同步 SMTP，最慢能拖上几秒，而它原来串在创建响应里 ——
    # 用户点完「创建」要等邮件发完才看到结果。站内信仍然立刻可见（同一事件循环
    # 里几十毫秒就写完），投递失败也不影响这次创建（notify_deployed 自己吞异常）。
    _spawn_deploy_notice(
        user,
        guestnotify.from_vm_request(
            payload,
            node=payload.node,
            vmid=vmid,
            origin=str(payload.cloud_image or ""),
        ),
    )

    # 镜像扩展名不在 PVE 的解析清单里时，PVE 会把 qcow2 容器按裸盘整块复制：
    # 建机任务全绿、机器也在，但系统盘第一扇区没有引导签名，开机就是
    # 「Boot failed: not a bootable disk」（见 vmconfig.PVE_IMAGE_EXT）。
    # 不拦 —— 真 raw 的 .img 是正常用法 —— 但必须回一条警告，别让它在开机那一刻
    # 才暴露：那时 PVE 侧没有任何失败记录可查。
    warnings: List[str] = []
    if import_disk and vmconfig.image_format_may_be_misread(payload.cloud_image):
        warnings.append(
            f"{payload.cloud_image} 的扩展名不在 PVE 会解析的容器清单内"
            f"（{'/'.join(vmconfig.PVE_IMAGE_EXT)}），PVE 会按裸盘整块复制。"
            "若这个文件实际是 qcow2（Ubuntu 官方的 *.img 就是），"
            "这台机器的系统盘不可引导，开机会停在 “Boot failed: not a bootable disk”；"
            f"请先转成裸盘再导入：qemu-img convert -O raw 源文件 目标.raw 。"
        )

    return {
        "task": upid,
        "vmid": vmid,
        "node": payload.node,
        "post_steps": post_steps,
        "template": payload.template_mode,
        "warnings": warnings,
        # 非克隆路径的磁盘随建机请求一并下发，建机受理即全部生效；
        # 仍按块列出，前端与克隆路径共用同一套逐块反馈。
        "disk_results": [
            {
                "index": index,
                "storage": disk.storage,
                "size": int(disk.size),
                "key": disk.interface or f"scsi{index}",
                "mount": "",
                "ok": True,
                "error": "",
            }
            for index, disk in enumerate(payload.disks)
        ],
    }


@router.post("/vms/batch")
async def create_vms_batch(
    payload: VmBatchCreateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.create")),
) -> Dict[str, Any]:
    """一次下发多台虚拟机（逐台结果，单台失败不整批报错）。

    只做三件单台没有的事：全局限额按 N 台预检、一次分好 N 个 VMID、逐台调用
    ``_create_vm_core`` 并把成功/失败摊平成 ``results[]``。批量结果不落库，
    前端用每台的 ``task``（UPID）继续轮询进度（方案 A）。
    """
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
        if item.clone_from and item.clone_from.node:
            await security.ensure_node_allowed(
                user, connection_id, item.clone_from.node
            )

    # 全局限额按「已用 + N」判断；资源额度把 N 台规格求和后只扫一次 PVE。
    await quota.enforce_for_create(user, request, "vm", count=len(payload.items))
    specs = [
        {
            "cores": item.cores * item.sockets,
            "memory_mb": item.memory,
            "disk_gb": _requested_disk_gb(item),
        }
        for item in payload.items
    ]
    sources = [
        (item.clone_from.node, item.clone_from.vmid) if item.clone_from else None
        for item in payload.items
    ]
    await quota.enforce_batch_create(user, request, "vm", specs, sources)

    try:
        await batchcreate.allocate_vmids(client, payload.items)
    except ProxmoxError as exc:
        _raise(exc)

    result = await batchcreate.run_batch(
        batch_id=batch_id,
        kind="vm",
        items=payload.items,
        create_one=lambda item: _create_vm_core(item, request, user, client),
        stop_on_error=payload.stop_on_error,
    )
    batchcreate.remember_batch(username, batch_id, result)
    return result


def _audit_detail(fields: Dict[str, Any]) -> str:
    """拼审计明细：口令一律写成 ***。

    审计日志是长期留存、管理员可读的地方，而客户机口令是一次性凭据。这里以前把
    整份 config 直接拼进去，``cipassword`` 是明文 —— 与容器创建那边的口径
    （只记「有没有设」）也不一致。
    """
    return ", ".join(
        f"{key}={'***' if 'password' in str(key).lower() else value}"
        for key, value in fields.items()
    )


def _requested_disk_gb(payload: VmCreateRequest) -> Optional[int]:
    """本次创建实际会占用的磁盘总量（GB），供额度预检使用。

    克隆时模板自带系统盘，``clone.disk_size`` 是要求扩到多少；``disks`` 里的是
    **额外数据盘**（克隆完成后另行分配）。只算其中一边，额度就会少算一整块盘：
    只算 ``disks`` 会漏掉系统盘，只算 ``disk_size`` 会漏掉数据盘。
    非克隆路径的 ``disks`` 就是全部磁盘，沿用求和。
    """
    extra = sum(int(disk.size or 0) for disk in payload.disks)
    if payload.clone_from:
        return (int(payload.clone_from.disk_size or 0) + extra) or None
    return extra or None


async def _resize_cloned_rootfs(
    client: Any,
    node: str,
    vmid: int,
    target_gb: int,
    linked_clone: bool = False,
) -> Tuple[str, bool]:
    """克隆完成后把系统盘扩到 ``target_gb``（只增不减），返回 (说明, 是否达成)。

    为什么必须有这一步：模板磁盘是**模板自己**的尺寸，而「资源规格」里的磁盘
    是给新机器用的。少了它，规格里的 100G 只是界面上一个数字 —— 下发出来的
    机器仍是模板的 20G。

    四条边界：

    * **只增不减**：PVE 拒绝把卷缩小；目标比模板还小时说明前置守卫失守，
      如实标成「未达成」，别让用户以为规格生效了；
    * **失败不抛**：机器已经建好了，为一次扩容回滚整个创建更糟 —— 把原因
      如实回给调用方（前端提示），机器仍可用；
    * **挑系统盘**：按 boot order / 盘位判定（见
      :func:`diskspec.boot_disk_entry`），不假定第一块就是系统盘；
    * **读回校验**：resize 在 PVE 侧是任务，接口返回成功不等于卷已长大；
      不读回就无法区分「扩了」与「看起来扩了」。
    """
    if target_gb <= 0:
        return "", True
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        return f"系统盘未扩容：读不到配置（{exc.message}）", False

    disks = vmconfig.parse_config_disks(config)
    if not disks:
        return "系统盘未扩容：未找到磁盘", False
    disk = diskspec.boot_disk_entry(config) or disks[0]
    current = vmconfig.disk_size_to_gb(str(disk.get("size") or ""))
    if current is not None and current > target_gb:
        logger.warning(
            "克隆体 %s/%s 的系统盘 %sG 大于规格 %sG：PVE 不支持缩盘，保持原样",
            node,
            vmid,
            current,
            target_gb,
        )
        return (
            f"模板磁盘 {current:g}G 大于规格 {target_gb}G，保持模板容量"
            "（缩盘会把分区表截断，机器将无法启动）",
            False,
        )
    if current is not None and current == target_gb:
        return f"模板磁盘 {current:g}G 与规格一致，无需扩容", True
    try:
        await client.qemu_resize(node, vmid, str(disk["interface"]), f"{target_gb}G")
    except ProxmoxError as exc:
        return f"系统盘扩容失败：{exc.message}", False

    actual: Optional[float] = None
    try:
        after = await client.qemu_config(node, vmid) or {}
        chosen = diskspec.boot_disk_entry(after) or {}
        actual = vmconfig.disk_size_to_gb(str(chosen.get("size") or ""))
    except ProxmoxError:
        actual = None
    if actual is not None and actual + 0.01 < target_gb:
        # 链接克隆能否扩容取决于存储实现（qcow2 backing / LVM-thin 差异）。
        # 失败时把可行的补救方向一起说了，用户自己决定要不要改完整克隆。
        hint = (
            "；链接克隆的系统盘与模板共享底层卷，部分存储不支持扩容，"
            "可改用完整克隆后重建"
            if linked_clone
            else "，请检查存储剩余容量与卷状态"
        )
        return (
            f"系统盘扩容后仍为 {actual:g}G（目标 {target_gb}G）{hint}",
            False,
        )
    if current is not None:
        return f"系统盘已从 {current:g}G 扩到 {target_gb}G", True
    return f"系统盘已扩到 {target_gb}G", True


async def _create_from_clone(
    payload: VmCreateRequest,
    vmid: int,
    request: Request,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Clone a template, then apply per-instance overrides."""
    client = get_client()
    clone = payload.clone_from
    assert clone is not None

    # 克隆体落哪台节点：优先用请求里显式的 target_node；没有再比对「用户选的目标
    # 节点」与「模板所在节点」—— 两者不同就意味着跨节点克隆。原先这里直接拿
    # clone.node，于是「选 node03、模板在 node01」时机器会静默建到 node01 上。
    target_node = clone.target_node or clone.node
    if not clone.target_node and payload.node and payload.node != clone.node:
        target_node = payload.node
    cross_node = target_node != clone.node

    if cross_node:
        # 跨节点的前提：模板盘全在共享存储上、且目标节点挂得到（见 cloneguard）。
        # 不先查，PVE 会在后台任务里失败，前端只看到一句 clone failed。
        try:
            await cloneguard.ensure_cross_node_clone(
                client,
                kind="qemu",
                source_node=clone.node,
                vmid=clone.vmid,
                target_node=target_node,
                connection_id=guestguard.call_connection(),
            )
        except ProxmoxError as exc:
            await security.audit(
                request,
                user,
                "vm.clone",
                target=f"{clone.node}/{clone.vmid} -> {vmid}",
                result="failed",
                detail=exc.message,
            )
            _raise(exc)

    try:
        result = await client.qemu_clone(
            clone.node,
            clone.vmid,
            newid=vmid,
            name=payload.name,
            full=clone.full,
            target_storage=clone.target_storage,
            target_node=target_node if cross_node else clone.target_node,
        )
    except ProxmoxError as exc:
        raw_message = exc.message
        exc.message = explain_clone_error(exc.message, clone.full)
        await security.audit(
            request, user, "vm.clone", target=f"{clone.node}/{clone.vmid} -> {vmid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(raw_message, exc.message):
            raise HTTPException(
                status_code=400, detail=_vm_name_error(payload.name, vmid)
            ) from exc
        _raise(exc)

    upid = result if isinstance(result, str) else (result or {}).get("task", "")

    # 克隆可能跑几分钟（完整克隆更久），这期间目标机器还没出现在列表里。
    # 先登记「创建中」，列表页就能给用户一行占位；任务结束或 TTL 到点自动清掉。
    # 转模板的克隆不进列表，不登记占位。
    if not payload.template_mode and isinstance(upid, str) and upid.startswith("UPID:"):
        await guest_ops.record(
            guest_ops.KIND_CREATING,
            connection_id=_op_connection(),
            node=target_node,
            vmid=vmid,
            name=payload.name,
            upid=upid,
            username=str(user.get("username") or ""),
        )

    # A full clone can take a while; overrides applied too early are lost.
    if isinstance(upid, str) and upid.startswith("UPID:"):
        try:
            await client.wait_for_task(upid, timeout=600)
        except ProxmoxError:
            # Non-fatal: the clone may still be finishing. Report the task so
            # the UI can keep tracking it.
            pass

    overrides: Dict[str, Any] = {}
    if payload.memory:
        overrides["memory"] = payload.memory
    if payload.cores:
        overrides["cores"] = payload.cores
    # 内存气球：模板自带的值（或 PVE 默认的「整份内存」）不该绑死克隆出来的机器。
    # 只跳过 None —— 0 是有效值（显式关掉气球驱动）。
    if payload.balloon is not None:
        overrides["balloon"] = payload.balloon
    if payload.tags:
        overrides["tags"] = payload.tags
    if payload.description:
        overrides["description"] = payload.description
    # 克隆体继承了模板的整套配置，所以先读一次模板配置：机型纠正与网卡覆盖都要它。
    # 读不到就两件事都跳过 —— 宁可少改，也不要凭猜改配置。
    try:
        current_config = await client.qemu_config(target_node, vmid) or {}
    except ProxmoxError:
        current_config = {}

    # 机型：显式指定了就写（q35）；模板带的是默认机型的旧写法就删掉它（判断与
    # 其它克隆入口共用，见 vmconfig.clone_machine_overrides）。
    overrides.update(
        vmconfig.clone_machine_overrides(current_config, payload.machine)
    )

    # 网卡：模板自带的 netN 是**模板自己**的桥接与型号，而克隆出来的机器常常要落
    # 到另一个网桥（不同环境不同桥），快速部署还要能在网卡上设速率。给了 networks
    # 就整体覆盖 netN —— 模板里多出来的先删掉（PVE 用空串删配置项）。
    # 不这么做的话，快速部署里选的网桥、速率都只是界面上的摆设。
    if payload.networks:
        extra_nics = vmconfig.parse_config_networks(current_config)[
            len(payload.networks) :
        ]
        for nic in extra_nics:
            overrides[str(nic["interface"])] = ""
        for index, net in enumerate(payload.networks):
            overrides[f"net{index}"] = vmconfig.format_network_spec(net)
    elif payload.bridge_override:
        # 只换「接入哪个二层网络」：克隆体继承模板的 MAC / VLAN / 速率，仅替换
        # bridge= 那一段。经典场景是把模板克隆到另一套网络里，DHCP 与静态地址
        # 都要选桥，而整行重写会把 MAC 换掉（租约、端口安全全跟着失效）。
        overrides.update(
            vmconfig.override_bridge(current_config, payload.bridge_override)
        )
    # NUMA 绑定与 CPU 亲和性是纯配置项，克隆出来的实例落在哪台宿主机上并不确定，
    # 必须能按实例重新指定。efidisk0 / tpmstate0 不在这里下发：它们会在目标存储上
    # 真的开卷，而 Win11 模板本身就该自带这两件套，克隆时已随模板继承。
    overrides.update(vmconfig.build_numa_config(payload))
    if payload.cloudinit and payload.cloudinit.enabled:
        overrides.update(
            vmconfig.build_cloudinit_config(
                payload.cloudinit, network_count=max(len(payload.networks), 1)
            )
        )
    else:
        # 未启用 cloud-init 覆盖时仍写入默认 DNS：模板自带 cloud-init 盘，
        # 只写 nameserver 不会动到模板既有的 IP 配置；不写则克隆机会只剩
        # 路由器 RA 下发的 DNS，局域网"假 IPv6"时直接解析全挂。
        dns = await defaults.effective_dns(None)
        if dns:
            overrides["nameserver"] = dns
    # 模板上可能没带 ciupgrade（PVE 缺省是开启）：不显式关掉的话克隆体首启会跑
    # 全量软件包升级、开机慢几分钟。无论是否启用 cloud-init 覆盖都写上 0。
    overrides.setdefault("ciupgrade", vmconfig.CLOUDINIT_UPGRADE_OFF)

    if overrides:
        try:
            await client.qemu_set_config(target_node, vmid, overrides)
        except ProxmoxError as exc:
            await security.audit(
                request, user, "vm.clone",
                # 机器已经建出来了，来源信息照写：这条记录是列表徽标唯一的依据
                target=f"{clone.node}/{clone.vmid} -> {target_node}/{vmid}",
                result="partial", detail=f"克隆成功但应用配置失败: {exc.message}",
            )
            raise HTTPException(
                status_code=207,
                detail=f"虚拟机 {vmid} 已克隆，但应用自定义配置失败：{exc.message}",
            ) from exc

    # 克隆体继承了模板的 cloud-init 盘，但改完 ipconfigN / 口令之后不会自动写进
    # 盘里：不重新生成的话，开机读到的还是模板留下的旧网络配置（ip=dhcp 等）。
    if vmconfig.has_cloudinit_drive(current_config):
        await vmconfig.regen_cloudinit_drive(client, target_node, vmid)

    # 按「资源规格」里的磁盘大小扩容系统盘（只增不减）。放在覆盖配置之后：
    # 两者互不影响，而扩容会改 config，放最后能保证最终 config 就是我们要的。
    disk_note = ""
    disk_ok = True
    disk_gb = 0
    if clone.disk_size:
        # 系统盘按 boot order / 盘位判定（见 _resize_cloned_rootfs）。克隆路径里
        # payload.disks 是额外数据盘，不能拿它当系统盘，否则扩容会打到数据盘上。
        disk_note, disk_ok = await _resize_cloned_rootfs(
            client,
            target_node,
            vmid,
            int(clone.disk_size),
            linked_clone=not bool(clone.full),
        )
        disk_gb = int(clone.disk_size)

    # ---- 额外数据盘 ----
    # 克隆只复制模板自带的磁盘；请求里的 disks 是用户在「存储」区块加的额外盘，
    # 克隆完成后按存储类型逐个分配。槽位由后端挑第一个空闲的 scsiN —— 模板可能
    # 已经占了 scsi0 / scsi1，前端硬编码槽号会撞键。
    #
    # 每块盘的结果都记进 ``disk_results``（逐块 ok / error），前端据此在创建完成
    # 后逐块反馈；某一块失败不连坐其余盘，机器本身已经建好，不再整批抛 207。
    disk_results: List[Dict[str, Any]] = []
    if payload.disks:
        storage_types = await _storage_type_map(target_node)
        try:
            layout = await client.qemu_config(target_node, vmid) or {}
        except ProxmoxError:
            layout = dict(current_config)

        pending: List[Tuple[int, DiskSpec, str, str]] = []
        allocation: Dict[str, str] = {}
        for index, disk in enumerate(payload.disks):
            try:
                key = vmconfig.next_free_key(
                    "scsi", {**layout, **allocation}, 31
                )
                value = vmconfig.format_disk_config(
                    disk, storage_types.get(disk.storage, "")
                )
            except ValueError as exc:
                disk_results.append(
                    {
                        "index": index,
                        "storage": disk.storage,
                        "size": int(disk.size),
                        "key": "",
                        "mount": "",
                        "ok": False,
                        "error": str(exc),
                    }
                )
                continue
            allocation[key] = value
            pending.append((index, disk, key, value))

        if pending:
            results_by_index: Dict[int, Dict[str, Any]] = {}
            try:
                await client.qemu_set_config(target_node, vmid, allocation)
            except ProxmoxError as exc:
                # 整批下发失败时逐块重试，把「哪块成了、哪块没成」分开报
                await security.audit(
                    request,
                    user,
                    "vm.disk.add",
                    target=f"{target_node}/{vmid}",
                    result="failed",
                    detail=exc.message,
                )
                for index, disk, key, value in pending:
                    try:
                        await client.qemu_set_config(
                            target_node, vmid, {key: value}
                        )
                    except ProxmoxError as block_exc:
                        results_by_index[index] = {
                            "index": index,
                            "storage": disk.storage,
                            "size": int(disk.size),
                            "key": key,
                            "mount": "",
                            "ok": False,
                            "error": block_exc.message,
                        }
                    else:
                        results_by_index[index] = {
                            "index": index,
                            "storage": disk.storage,
                            "size": int(disk.size),
                            "key": key,
                            "mount": "",
                            "ok": True,
                            "error": "",
                        }
            else:
                for index, disk, key, _value in pending:
                    results_by_index[index] = {
                        "index": index,
                        "storage": disk.storage,
                        "size": int(disk.size),
                        "key": key,
                        "mount": "",
                        "ok": True,
                        "error": "",
                    }
            disk_results.extend(results_by_index.values())
        disk_results.sort(key=lambda item: int(item.get("index", 0)))

    # 克隆完成、覆盖配置已应用后按需自动开机（best-effort，失败不影响克隆结果）。
    # 开机同样是「用户发起的一次操作」，必须登记操作态 —— 但**不能盖掉**
    # 「创建中」：自动开机是创建流程的一部分，此时机器还在收尾。盖成「启动中」
    # 会让用户几乎看不到「创建中」，机器看起来像「建好就跳过去了」。
    started = False
    if clone.start:
        try:
            start_upid = await client.qemu_power(target_node, vmid, "start")
        except ProxmoxError:
            started = False
        else:
            started = True
            if isinstance(start_upid, str) and start_upid.startswith("UPID:"):
                await guest_ops.record(
                    guest_ops.KIND_STARTING,
                    connection_id=_op_connection(),
                    node=target_node,
                    vmid=vmid,
                    name=payload.name,
                    upid=start_upid,
                    username=str(user.get("username") or ""),
                    keep=(guest_ops.KIND_CREATING,),
                )

    # 审计 / 创建时间 / 归属三者互不依赖，并发写（串行时是三次数据库往返）。
    # 创建时间：**必须记面板这一份** —— PVE 克隆是整体复制模板的 config，
    # meta.ctime 也带过来了（实测克隆出来的机器显示的是模板的时间）。
    await asyncio.gather(
        security.audit(
            request, user, "vm.clone",
            target=f"{clone.node}/{clone.vmid} -> {target_node}/{vmid}",
            detail=_audit_detail({**overrides, "started": started}),
        ),
        guest_created.record(
            _op_connection(),
            target_node,
            vmid,
            "qemu",
            source="clone",
            username=str(user.get("username") or ""),
        ),
        ownership.claim(
            ownership.KIND_VM,
            ownership.vm_ref(_op_connection(), target_node, vmid),
            str(user.get("username") or ""),
        ),
    )
    # 回收号上的旧 ostype 缓存要清：同号新机器的系统可能完全不同
    guestostype.forget(_op_connection(), target_node, "qemu", vmid)

    # 下发通知：快速部署走的正是这条路（链接克隆），通知里必须带上连接信息。
    # 与全新创建那条路径一致，丢到后台（同步 SMTP 不该挡住创建响应）。
    _spawn_deploy_notice(
        user,
        guestnotify.from_vm_request(
            payload,
            node=target_node,
            vmid=vmid,
            origin=guestnotify.template_label(clone.vmid),
        ),
    )

    return {
        "task": upid,
        "vmid": vmid,
        "node": target_node,
        "cloned_from": clone.vmid,
        "started": started,
        "post_steps": [],
        # 系统盘扩容的结果（未请求扩容时为空串）：前端据此提示「已扩到 100G」
        # 或「扩容失败：…」，而不是让人以为规格默默生效了。
        # disk_ok 是「规格容量是否真的达成」，前端据此决定成功还是警示态。
        "disk_note": disk_note,
        "disk_ok": disk_ok,
        "disk_gb": disk_gb,
        # 额外数据盘逐块结果：未加盘时为空列表，前端据此在完成后逐块反馈
        "disk_results": disk_results,
        "template": False,
    }


async def _import_cloud_image(
    client: Any,
    payload: VmCreateRequest,
    vmid: int,
    upid: str,
    post_steps: List[str],
) -> None:
    """云镜像建机的收尾：等 PVE 把镜像搬完，再按需扩容（并等扩容结束）。

    磁盘本身已经在 ``POST /qemu`` 的配置里用 ``import-from=`` 交代清楚了
    （见 :func:`vmconfig.build_vm_config`），所以这里没有 importdisk 那一步 ——
    那个端点在 PVE 9.2 已被移除，早先的实现会让整条路径直接 501。

    为什么每一步都要等：导入是创建任务的一部分，任务没结束就 resize，PVE 会回
    「卷还没建好」；resize 也是异步任务，没结束就转模板，PVE 会因 VM 被锁
    直接拒绝 —— 这正是「模板模式只建出虚拟机、没转成模板」的原因之一。
    """
    node = payload.node
    if isinstance(upid, str) and upid.startswith("UPID:"):
        # 几十 GB 的镜像搬起来要几分钟到十几分钟，窗口给足
        status = await client.wait_for_task(upid, timeout=1800)
        if not task_exit_ok(status.get("exitstatus")):
            raise ProxmoxError(
                f"任务执行失败（{status.get('exitstatus') or '未知'}），"
                f"详见任务日志 {upid}",
                status_code=500,
            )

    disk_key = (payload.disks[0].interface if payload.disks else None) or "scsi0"
    if payload.cloudinit and payload.disks and payload.disks[0].size:
        try:
            resized = await client.qemu_resize(
                node, vmid, disk_key, f"{payload.disks[0].size}G"
            )
        except ProxmoxError:
            # 扩容是 best-effort：镜像本身可能已经比要求的大
            resized = None
        resize_upid = (
            resized
            if isinstance(resized, str)
            else (resized or {}).get("task", "")
        )
        if isinstance(resize_upid, str) and resize_upid.startswith("UPID:"):
            try:
                await client.wait_for_task(resize_upid, timeout=600)
            except ProxmoxError:
                # 等不到 / 失败都不阻断：后续步骤（转模板）自己会因锁或容量
                # 状态报出明确错误；镜像已比目标大时 resize 失败本就是常态。
                pass


# ============================================================== power paths
@router.post("/vms/{node}/{vmid}/status/{action}")
async def vm_power(
    node: str,
    vmid: int,
    action: str,
    request: Request,
    payload: Optional[PowerRequest] = None,
    user: Dict[str, Any] = Depends(security.require_permission("vm.power")),
) -> Dict[str, Any]:
    allowed = {"start", "stop", "shutdown", "reboot", "suspend", "resume"}
    if action not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的操作：{action}。可用操作：{', '.join(sorted(allowed))}",
        )

    payload = payload or PowerRequest()
    client = get_client()

    # PVE 对不存在的 VMID 也会先受理 qmstop 成任务，HTTP 200 之后才在任务里
    # 报「配置不存在」。先探一次状态，把这种情况统一成 404。
    try:
        await client.qemu_status(node, vmid)
    except ProxmoxError as exc:
        if _looks_missing(exc):
            raise HTTPException(status_code=404, detail="资源不存在") from exc
        _raise(exc)

    try:
        result = await client.qemu_power(
            node, vmid, action, timeout=payload.timeout, force_stop=payload.force_stop
        )
    except ProxmoxError as exc:
        # Shutting down an already-stopped VM is a no-op, not an error.
        if exc.status_code == 500 and action in ("stop", "shutdown"):
            detail = exc.message.lower()
            if "not running" in detail or "is not running" in detail:
                return {"task": None, "note": "虚拟机未在运行"}
        await security.audit(
            request, user, f"vm.{action}", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 启停 / 重启的过渡态：PVE 的 status 在过程中仍是 running（关机要等 QEMU
    # 真正退出才变 stopped），reboot 更是连 lock 都不挂。面板自己发起的操作
    # 在这里登记一行，列表侧就能显示「启动中 / 关闭中 / 停止中 / 重启中」。
    #
    # 优雅关机与强制停止分开登记：两者对用户的含义完全不同 —— 「关机」是通知
    # 客户机自己停（可能被忽略、也会超时），「停止」是直接掐掉 QEMU。都写成
    # 「正在停止」会让用户以为系统被强杀了。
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
            # 挂起 / 恢复：``lock=suspend`` 只覆盖挂起前半段，恢复完全没有信号
            "suspend": guest_ops.KIND_SUSPENDING,
            "resume": guest_ops.KIND_RESUMING,
        }.get(action)
    if op_kind and isinstance(task, str) and task.startswith("UPID:"):
        await guest_ops.record(
            op_kind,
            connection_id=_op_connection(),
            node=node,
            vmid=vmid,
            upid=task,
            username=str(user.get("username") or ""),
        )
    await security.audit(
        request, user, f"vm.{action}", target=f"{node}/{vmid}"
    )
    # 开机 / 重启后再确认一次系统信息：清空 / 重装之后系统的真实状态要看 config，
    # 采集失败只保留上一次快照，绝不把已有信息当成「已清除」（见 app.guest_osinfo）
    if action in ("start", "reboot", "resume"):
        await guest_osinfo.capture(
            node,
            vmid,
            conn_id=_op_connection(),
            reason=f"power.{action}",
            actor=str(user.get("username") or ""),
            restore_os=True,
        )
    return {"task": task}


async def _best_effort(label: str, action: Any) -> None:
    """执行删除后的善后步骤，失败只记日志。

    机器已经删掉了：任何一步善后失败都不该把接口变成 500（调用方会以为没删掉、
    重试一次又报「不存在」），更不该连累后面的步骤 —— 尤其是受管主机清理。
    """
    try:
        await action
    except Exception:  # noqa: BLE001 - 善后失败不影响「删除已经成功」这个事实
        logger.warning("删除虚拟机后清理%s失败", label, exc_info=True)


async def _purge_managed_vm(vmid: int, node: str = "") -> None:
    """删机后清掉面板为它登记的受管主机及其安全数据（失败落补偿队列）。

    这是「资源回收 → 端口进程里的服务器」之间唯一的实时同步点，所以：

    * 失败不能让删除接口报错（机器已经没了），但也**不能只记日志** —— 只记日志
      等于悄悄留一台僵尸主机，界面上那台服务器会一直连不上。失败时落一条补偿
      项，由 ``host_sync`` 作业重试（见 ``sshremote.enqueue_cleanup``）。
    * 无论删行是否成功，``purge_vm_hosts`` 都会先落「已回收」墓碑：即使 VMID
      随后被新机器占用，对账也不会再把这条残留当成「虚拟机还在」。
    """
    conn_id = _managed_conn_id()
    try:
        removed = await sshremote.purge_vm_hosts(vmid, conn_id, node=node)
    except Exception:  # noqa: BLE001 - 清理失败不影响删除结果，但要留补偿项
        logger.warning("清理虚拟机 %s 的受管主机登记失败", vmid, exc_info=True)
        await sshremote.enqueue_cleanup(vmid, conn_id, node)
        return
    if removed:
        logger.info("虚拟机 %s 已删除，其受管主机登记一并移除：%s", vmid, ", ".join(removed))


@router.delete("/vms/{node}/{vmid}")
async def delete_vm(
    node: str,
    vmid: int,
    request: Request,
    purge: bool = True,
    user: Dict[str, Any] = Depends(security.require_permission("vm.delete")),
    # 删除不可逆：先让调用方重输密码（+ 动态码）确认身份
    _step_up: Dict[str, Any] = Depends(security.require_step_up()),
) -> Dict[str, Any]:
    client = get_client()

    # 隔离中的虚拟机不能删：那台机器就是证据（取证快照 + 断网状态）。PVE 侧
    # protection=1 也会拒，但抛出来的是一句英文原文，用户不知道下一步该做什么 ——
    # 这里直接告诉他「先去应急响应页解除隔离」。
    if await quarantine_store.get(_op_connection(), node, vmid):
        raise HTTPException(
            status_code=409,
            detail=i18n.t("isolation.deleteBlocked", vmid=vmid),
        )

    # Refuse to destroy a running VM — PVE would error anyway, but a clear
    # message is friendlier than the raw failure.
    try:
        status = await client.qemu_status(node, vmid)
        if status.get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail=f"虚拟机 {vmid} 正在运行，请先关机后再删除",
            )
    except ProxmoxError:
        pass  # if the status probe fails, let the delete attempt decide

    try:
        result = await client.qemu_destroy(node, vmid, purge=purge)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "vm.delete", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        _raise_guest_delete_error(node, vmid, "qemu", exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 「删除中」：destroy 是异步任务，机器在列表里要过一会儿才消失。不登记的话
    # 用户点完删除看不到任何变化，会以为没删掉又点一次。
    if isinstance(task, str) and task.startswith("UPID:"):
        await guest_ops.record(
            guest_ops.KIND_DELETING,
            connection_id=_op_connection(),
            node=node,
            vmid=vmid,
            username=str(user.get("username") or ""),
            upid=task,
        )
    await security.audit(request, user, "vm.delete", target=f"{node}/{vmid}")
    # 受管主机（勾了「接入安全管控」才会有）**紧贴 destroy 之后**清掉，连同它在
    # 「SSH 安全 / 登录审计 / 端口进程 / 安全基线」里的数据 —— 机器都没了，再
    # 留着只会每轮巡检白拨一条 SSH。放在善后链的最后一行是错的：前面任何一步抛
    # 错（库抖动、超时），这一步就永远走不到，而机器已经被销毁了。
    await _purge_managed_vm(vmid, node)
    # 其余善后逐个隔离：机器已经删了，某一步失败不该让接口变成 500
    conn_id = _op_connection()
    # 连同创建时间记录一起删掉：VMID 会被回收，旧记录贴到重建的同号机器上
    # 比「显示 —」更难发现。
    await _best_effort(
        "创建时间记录", guest_created.drop_record(conn_id, node, vmid, "qemu")
    )
    # 「删除中」这行由销毁任务自己收尾（任务一结束 guest_ops.active 就会清掉），
    # 这里不能立刻删：任务还在跑时删掉，列表里那行会在消失前突然变回「运行中」。
    # 机器已经不存在了，若任务很快结束、行被清掉，占位也随之消失 —— 这正是要的。
    # IP 缓存同样要清：VMID 回收后，旧地址会贴着同号的新机器显示一分钟
    await _best_effort("IP 缓存", guestip.forget(conn_id, node, vmid, "qemu"))
    # 系统类型缓存（单台 6 小时 + 节点汇总 2 分钟）：不清的话，同号重建的机器
    # 会继续按上一台的系统画图标（实测：centos 容器顶着 ubuntu 徽标）
    guestostype.forget(conn_id, node, "qemu", vmid)
    # 隔离登记也要清：VMID 会被回收，同号的新机器不该一出生就带「隔离」标签
    # （正常情况下隔离中的机器走不到这里，见上面的 409 —— 这行是给「先解除隔离
    # 再删除」以及历史残留兜底的）
    await _best_effort("隔离记录", quarantine_store.drop(conn_id, node, vmid))
    # 从地址池分配出去的地址也一并释放：配置已经没了，登记行若还留着会白占
    # 一个地址（扫描结果接管后本来就该由删除来回收，这里只是立刻生效）
    await _best_effort("地址池登记", ippool.release_guest(conn_id, node, vmid))
    # 归属记录不删的话额度不会还给用户：用量是「归属表 ∩ PVE 实时清单」，
    # PVE 又把最小的空闲 VMID 分给新机器 —— 旧记录撞上同号的新机器，那台机器
    # 就被算到旧用户名下（见 ownership.forget_guest 的说明）。
    await _best_effort("归属记录", ownership.forget_guest(conn_id, node, vmid))
    # 置顶与收藏记的同样是 VMID（<连接>:<节点>/<vmid>），也会被同号的新机器命中。
    # 回收时一并清掉所有用户这两项，新机器才能从「未收藏、未置顶」开始。
    await _best_effort("置顶与收藏", prefs.forget_guest_refs(conn_id, node, vmid))
    # 面板备注（手动 IP / 系统标识）同样是按 vmid 记账的：不清的话，同号的新机器
    # 会显示上一台的系统 logo（例如刚下发的 TencentOS 顶着 Windows 的图标）。
    await _best_effort("面板备注", drop_vm_meta(conn_id, node, vmid))
    # 刚实测到的状态缓存也要丢：VMID 会被回收，否则同号的新机器一出生就
    # 带着上一台的「已关机 / 运行中」（见 guest_ops.authoritative_status）。
    guest_ops.forget_status(conn_id, node, vmid)
    # 读数缓存里还留着这台机器，主动作废掉 —— 否则删除后的几秒内
    # 「我的额度」仍旧显示旧用量，看起来就像额度没恢复。
    quota.invalidate()
    # 模板元信息（系统盘容量 / 磁盘所在存储）按 vmid 缓存 5 分钟：模板被删掉后
    # 同号重建（PVE 会把最小空闲 VMID 分给新机器），旧值会贴到新模板上 —— 那时
    # 界面上就会出现「20G 的模板显示 200G」。这里顺手清掉，代价只是下一次列表
    # 多读几次 config。
    pvecache.invalidate("templates:meta:")
    pvecache.invalidate("vms:template-rootfs:")
    return {"task": task}


# ======================================================= ownership (admin)
@router.get("/vms/{node}/{vmid}/owner")
async def get_vm_owner(
    node: str,
    vmid: int,
    connection_id: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(security.require_permission("vm.assign")),
) -> Dict[str, Any]:
    """查看某台虚拟机的归属（None 表示无归属，普通用户不可见）。"""
    # 目录里标注了「仅管理员 / 区域管理员」（见 security.PERMISSION_ROLES）：
    # 库里可能还存着授予过普通角色的历史角色，光靠界面置灰挡不住这里
    security.ensure_permission_role(user, "vm.assign")
    conn = connection_id or _op_connection()
    ref = ownership.vm_ref(conn, node, vmid)
    return {
        "node": node,
        "vmid": vmid,
        "owner": await ownership.get_owner(ownership.KIND_VM, ref),
        # 代管人不参与归属判定，但界面要能在同一个弹窗里显示 / 撤销他
        "steward": await ownership.get_guest_steward(
            ownership.KIND_VM, conn, node, vmid
        ),
    }


@router.put("/vms/{node}/{vmid}/owner")
async def set_vm_owner(
    node: str,
    vmid: int,
    payload: VmOwnerIn,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.assign")),
) -> Dict[str, Any]:
    """把虚拟机指派给某个用户；username 为空表示清除归属。

    用途：存量虚拟机在创建时没有记录归属，严格隔离下普通用户看不到它们，
    管理员可以用这个操作把某台机器交给某个用户。

    ``role=steward`` 时只写运维代管（不改归属），用于「这台机器归 A，但日常
    由 B 运维」的双角色场景。
    """
    security.ensure_permission_role(user, "vm.assign")
    role = str(payload.role or "owner").strip().lower()
    if role not in ("owner", "steward"):
        raise HTTPException(status_code=400, detail="role 只能是 owner 或 steward")
    conn_id = payload.connection_id or _op_connection()
    ref = ownership.vm_ref(conn_id, node, vmid)
    # 按类型取类别而不是写死 vm：容器被记进 KIND_VM 时额度会同时算进两组
    # （见 VmOwnerIn.guest_type 的说明）。正常路径上前端按类型分派到 /lxc 那个
    # 端点，这里只作兜底。
    kind = ownership.kind_for_type(payload.guest_type)
    current = await ownership.get_owner_row(kind, ref)

    if role == "steward":
        result = await guestguard.set_guest_steward(
            user,
            request,
            kind=kind,
            connection=conn_id,
            node=node,
            vmid=vmid,
            steward=payload.steward,
            owner_tenant=str((current or {}).get("tenant_id") or ""),
            action_prefix="vm",
            reason=payload.reason,
        )
        return {
            "node": node,
            "vmid": vmid,
            "owner": (current or {}).get("username") or None,
            **result,
        }

    username = (payload.username or "").strip()
    target: Optional[Dict[str, Any]] = None
    if username:
        target = await store.get_user(username)
        if not target:
            raise HTTPException(status_code=404, detail=f"用户 {username} 不存在")

    # 租户管理员只能在本租户内改派（机器与目标人都要在本租户）。
    # 区域管理员可见区域内全部租户的机器，但改派同样限制在本租户内，避免
    # 变成跨租户搬运资源的通道（测试风险 R1）。
    # 放在写入之前：一旦 transfer_guest 跑完，机器已经换主人了再拒绝就晚了。
    if security.is_tenant_admin(user) or security.is_region_admin(user):
        security.ensure_can_assign_in_tenant(
            user, (current or {}).get("tenant_id"), target
        )
    # 代管人不能自己把机器转走：代管只换运维权，不换归属权（P2-7 的边界）。
    # 管理角色本身就能改派，这里只拦「以代管身份」的那条路径。
    await guestguard.ensure_can_transfer_ownership(user, kind, conn_id, node, vmid)
    # 走归属变更的唯一入口：除了改这一行，它还要清这台机器的快照标记并作废
    # 按人分档的读缓存（见 ownership.transfer_guest 的说明）。
    result = await ownership.transfer_guest(kind, ref, username)

    await security.audit(
        request, user, "vm.assign" if username else "vm.unassign",
        target=f"{node}/{vmid}",
        detail={
            "username": username or None,
            # 改派前的归属：覆盖式 upsert 之后，这里是唯一能回答「原来是谁」的地方
            "previous": result.get("previous") or None,
            "snapshots_removed": result.get("snapshots_removed") or 0,
            "active_alerts_moved": result.get("active_alerts_moved") or 0,
            "frp_rules_suspended": result.get("frp_rules_suspended") or 0,
            # 改派理由 / 工单号：覆盖式写入之后，「为什么改」只能靠这一条
            "reason": (payload.reason or "").strip() or None,
        },
    )
    return {
        "node": node,
        "vmid": vmid,
        "owner": username or None,
        "previous": result.get("previous") or None,
        # 改派不改代管：把当前代管人一起带回去，界面不用再读一次
        "steward": await ownership.get_guest_steward(kind, conn_id, node, vmid),
    }


# =========================================================== config / edits
@router.put("/vms/{node}/{vmid}/config")
async def update_vm_config(
    node: str,
    vmid: int,
    payload: VmConfigUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    client = get_client()
    # ``extra: allow`` lets the frontend send arbitrary PVE keys (net0, scsi1,
    # cpuunits, ...) without the schema having to enumerate them all.
    data = payload.model_dump(exclude_none=True)

    if not data:
        raise HTTPException(status_code=400, detail="没有需要更新的配置项")

    # 启动顺序同样要归一：界面上可以直接改 config 的 boot，用户照着旧习惯写
    # ``scsi0`` 时，PVE 9 会把它当 legacy 值而拒绝整个更新。
    # 空串是「清掉这一项、回到 PVE 默认」，不能拦，原样放行。
    if data.get("boot"):
        try:
            data["boot"] = vmconfig.normalize_boot_order(str(data["boot"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 名称（PVE 的 ``name``）按 DNS 名称校验。先在这里挡住并给出可照着改的提示，
    # 别等 PVE 回一句 "invalid format - value does not look like a valid DNS name"。
    # 空串是「清除名称」，保持原行为放行。
    raw_name = data.get("name")
    if isinstance(raw_name, str) and raw_name.strip():
        try:
            data["name"] = guestname.validate(
                raw_name,
                label=i18n.pick("虚拟机名称", "VM name"),
                fallback=f"vm-{vmid}",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- 改核数 / 内存 / 顺手挂块盘：同样吃额度 ---------------------------
    # 这几项能从 ``extra: allow`` 进来：只有「改配置」权限并不意味着可以把资源
    # 无限涨上去。要读一次当前配置，因为请求里往往只给了一半（只改 cores 时，
    # 实际核数是 cores × 当前 sockets）。
    touches_cpu = any(key in data for key in ("cores", "sockets", "memory"))
    new_disk_keys = [key for key in data if _is_disk_key(str(key))]
    if touches_cpu or new_disk_keys:
        try:
            current_config = await client.qemu_config(node, vmid) or {}
        except ProxmoxError as exc:
            _raise(exc)

        after: Dict[str, Any] = {}
        if touches_cpu:
            cores = data.get("cores", current_config.get("cores"))
            sockets = data.get("sockets", current_config.get("sockets"))
            try:
                after["cores"] = int(cores or 0) * int(sockets or 1)
            except (TypeError, ValueError):
                pass
            if "memory" in data:
                try:
                    after["memory_mb"] = int(data["memory"])
                except (TypeError, ValueError):
                    pass

        add: Dict[str, Any] = {}
        # 已有的盘改不了容量（PVE 会拒绝），所以只算**新出现的**磁盘键
        added_gb = sum(
            vmconfig.disk_value_gb(data[key]) or 0.0
            for key in new_disk_keys
            if key not in current_config
        )
        if added_gb > 0:
            add["disk_gb"] = int(round(added_gb))

        if after or add:
            await quota.enforce_grow(
                user, request, "vm", "vm.config.update", node, vmid, add=add, after=after
            )

    try:
        result = await client.qemu_set_config(node, vmid, data)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "vm.config.update", target=f"{node}/{vmid}",
            result="failed", detail=exc.message,
        )
        # 兜底：本地校验若与 PVE 有出入，也不能把技术性报错原样甩给用户。
        if pve_errors.is_invalid_name(exc.message, str(exc)):
            raise HTTPException(
                status_code=400,
                detail=guestname.invalid_message(
                    str(data.get("name") or ""),
                    i18n.pick("虚拟机名称", "VM name"),
                    fallback=f"vm-{vmid}",
                ),
            ) from exc
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    # 改了 cloud-init 相关配置（ipconfigN / 口令 / 公钥 / 主机名）必须重新生成
    # config drive：PVE 不会因为 PUT config 自动刷新那小块 U 盘，不刷新的话客户机
    # 重启仍按旧地址 / 旧口令起来（列表里显示的是配置值，机器里却是另一个地址）。
    if vmconfig.touches_cloudinit(data):
        await vmconfig.regen_cloudinit_drive(client, node, vmid)
        if any(str(key).startswith("ipconfig") for key in data):
            await guestip.forget(_op_connection(), node, vmid, "qemu")
    # 改名同样要落到受管主机上：SSH 安全 / 端口进程 / 安全基线三页展示的都是
    # ``ssh_hosts.name``，不同步的话那边会一直挂着旧名字。失败只记日志，
    # 不影响改名本身（PVE 已经接受了这次配置）。
    new_name = data.get("name")
    if isinstance(new_name, str) and new_name.strip():
        await sshremote.rename_vm_hosts(
            vmid,
            _managed_conn_id(),
            node=node,
            name=new_name,
            actor=str(user.get("username") or ""),
        )
    await security.audit(
        request, user, "vm.config.update", target=f"{node}/{vmid}", detail=data
    )
    return {"task": task}


@router.post("/vms/{node}/{vmid}/config")
async def set_vm_config_post(
    node: str,
    vmid: int,
    payload: VmConfigUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """Alias for clients that send the raw config as a POST body."""
    return await update_vm_config(node, vmid, payload, request, user)


# ------------------------------------------------------- 硬件增删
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
    """下发一次硬件配置改动并记审计（新增磁盘 / 网卡共用）。"""
    try:
        result = await client.qemu_set_config(node, vmid, data)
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


@router.post("/vms/{node}/{vmid}/hardware/disk")
async def add_vm_disk(
    node: str,
    vmid: int,
    payload: VmAddDisk,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """给已有虚拟机挂一块新磁盘。

    槽位默认取第一个空闲的 ``scsiN``；按存储类型补 ``format=``，
    与创建虚拟机走同一份拼装逻辑（``vmconfig.format_disk_config``）。
    """
    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    # 加一块盘就是把磁盘占用涨上去，额度必须跟着算（增量就是这块盘的大小）
    await quota.enforce_grow(
        user, request, "vm", "vm.disk.add", node, vmid, add={"disk_gb": payload.size}
    )
    if payload.interface:
        key = payload.interface
        if not _is_disk_key(key):
            raise HTTPException(status_code=400, detail=f"{key} 不是合法的磁盘键名")
        if key in config:
            raise HTTPException(status_code=409, detail=f"槽位 {key} 已被占用")
    else:
        try:
            key = vmconfig.next_free_key("scsi", config, 31)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    storage_type = (await _storage_type_map(node)).get(payload.storage, "")
    value = vmconfig.format_disk_config(payload, storage_type)
    return await _set_hardware(
        client, request, user, node, vmid, "vm.disk.add", key, {key: value}
    )


@router.post("/vms/{node}/{vmid}/hardware/network")
async def add_vm_network(
    node: str,
    vmid: int,
    payload: VmAddNetwork,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """给已有虚拟机加一张网卡，键名默认取第一个空闲的 ``netN``。"""
    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if payload.interface:
        key = payload.interface
        if not _has_digit_suffix(key, "net"):
            raise HTTPException(status_code=400, detail=f"{key} 不是合法的网卡键名")
        if key in config:
            raise HTTPException(status_code=409, detail=f"{key} 已被占用")
    else:
        try:
            key = vmconfig.next_free_key("net", config, 32)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    value = vmconfig.format_network_spec(payload)
    return await _set_hardware(
        client, request, user, node, vmid, "vm.network.add", key, {key: value}
    )


@router.delete("/vms/{node}/{vmid}/hardware/{key}")
async def remove_vm_hardware(
    node: str,
    vmid: int,
    key: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """卸掉一件硬件（磁盘 / 网卡 / 光驱）。

    **只删 PVE 配置项，不动卷数据**：磁盘卷会变成无人引用的孤立卷留在原存储池，
    需要回收就上「存储」页删。没有顺手删数据有两个原因 ——
    一是不可恢复，二是删卷属于 ``storage.manage`` 权限，
    不该被 ``vm.config`` 顺带带过去。

    PVE 用 ``delete=<键名>`` 表示删除配置项（逗号分隔可删多个）。
    """
    if not _is_hardware_key(key):
        raise HTTPException(status_code=400, detail=f"{key} 不是可删除的硬件配置项")

    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError as exc:
        _raise(exc)

    if key not in config:
        raise HTTPException(status_code=404, detail=f"该虚拟机没有 {key} 这一项")

    try:
        result = await client.qemu_set_config(node, vmid, {"delete": key})
    except ProxmoxError as exc:
        await security.audit(
            request, user, "vm.hardware.remove", target=f"{node}/{vmid}",
            result="failed", detail=f"{key}: {exc.message}",
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "vm.hardware.remove", target=f"{node}/{vmid}",
        detail={"key": key, "value": config.get(key)},
    )
    return {"task": task, "key": key}


@router.post("/vms/{node}/{vmid}/ipconfig")
async def set_ipconfig(
    node: str,
    vmid: int,
    payload: IpConfigRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """Update cloud-init networking and credentials on an existing VM."""
    client = get_client()
    data = payload.model_dump(exclude_none=True)

    if "sshkeys" in data and data["sshkeys"]:
        data["sshkeys"] = vmconfig._encode_ssh_keys(data["sshkeys"])
        await security.audit(
            request, user, "vm.ipconfig", target=f"{node}/{vmid}",
            detail={**{k: v for k, v in data.items() if k != "sshkeys"}, "sshkeys": "***"},
        )
    else:
        await security.audit(
            request, user, "vm.ipconfig", target=f"{node}/{vmid}", detail=data
        )

    if not data:
        raise HTTPException(status_code=400, detail="没有需要更新的网络配置")

    try:
        result = await client.qemu_set_config(node, vmid, data)
    except ProxmoxError as exc:
        _raise(exc)

    # 重新生成 config drive，否则客户机重启后读到的还是旧 ipconfig（地址不生效）。
    await vmconfig.regen_cloudinit_drive(client, node, vmid)

    # 改了地址就把这台机器解析出来的 IP 作废：内存缓存 60 秒、落库 15 分钟，
    # 不清的话列表会继续显示改之前的地址，用户会以为「改了没生效」。
    if any(str(key).startswith("ipconfig") for key in data):
        await guestip.forget(_op_connection(), node, vmid, "qemu")

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    return {"task": task}


@router.post("/vms/{node}/{vmid}/resize")
async def resize_disk(
    node: str,
    vmid: int,
    payload: ResizeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    client = get_client()

    # --- 扩容同样吃额度：先算出这次要加多少 --------------------------------
    # ``size`` 有两种写法：增量 ``+10G`` 直接可得；绝对值 ``80G`` 得先知道这块盘
    # 现在多大（读一次配置）。读不到就不查这一项 —— 不装作知道。
    delta = quota.disk_grow_delta(payload.size, None)
    disk: Optional[Dict[str, Any]] = None
    if delta is None:
        try:
            config = await client.qemu_config(node, vmid) or {}
        except ProxmoxError as exc:
            _raise(exc)
        disk = next(
            (
                item
                for item in vmconfig.parse_config_disks(config)
                if item.get("interface") == payload.disk
            ),
            None,
        )
        delta = quota.disk_grow_delta(
            payload.size, vmconfig.disk_size_to_gb((disk or {}).get("size") or "")
        )
    if delta:
        await quota.enforce_grow(
            user, request, "vm", "vm.disk.resize", node, vmid, add={"disk_gb": delta}
        )

    try:
        result = await client.qemu_resize(node, vmid, payload.disk, payload.size)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "vm.disk.resize", target=f"{node}/{vmid}/{payload.disk}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "vm.disk.resize", target=f"{node}/{vmid}/{payload.disk}",
        detail={"size": payload.size},
    )
    # 扩容会改变系统盘容量：模板元信息与克隆前容量校验都是按 vmid 缓存的，
    # 不清就会继续用扩容前的数字（模板页 / 下发摘要显示的容量对不上）。
    pvecache.invalidate("templates:meta:")
    pvecache.invalidate("vms:template-rootfs:")
    return {"task": task}


@router.get("/vms/{node}/{vmid}/spec")
async def get_vm_spec(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """规格变更弹窗的现状读数（当前核数 / 内存 / 系统盘 + 命中的预设规格）。

    只给「能改配置」的人看：它暴露系统盘容量与是否模板，属于改配的输入，
    不是只读视角需要的东西。
    """
    return await spec_change.describe(get_client(), "vm", node, vmid)


@router.post("/vms/{node}/{vmid}/spec")
async def change_vm_spec(
    node: str,
    vmid: int,
    payload: GuestSpecChangeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    """改虚拟机规格：核数 / 内存 / 系统盘，一次额度预检、串行执行。

    磁盘只增不减；预设规格的盘比当前小就保持原盘（只改核数与内存）。返回最后一个
    任务的 UPID，前面几步的 UPID 在 ``steps`` 里 —— 任务队列里能逐条核对。
    """
    return await spec_change.apply_change(
        get_client(),
        user,
        request,
        kind="vm",
        node=node,
        vmid=vmid,
        cores=payload.cores,
        memory_mb=payload.memory_mb,
        disk_gb=payload.disk_gb,
        spec_id=payload.spec_id,
        restart_after=payload.restart_after,
    )


@router.post("/vms/{node}/{vmid}/move")
async def move_disk(
    node: str,
    vmid: int,
    payload: MoveDiskRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.config")),
) -> Dict[str, Any]:
    client = get_client()
    try:
        config = await client.qemu_config(node, vmid) or {}
    except ProxmoxError:
        config = {}
    moved = next(
        (
            item
            for item in vmconfig.parse_config_disks(config)
            if item.get("interface") == payload.disk
        ),
        None,
    )
    try:
        result = await client.qemu_move_disk(
            node, vmid, payload.disk, payload.storage, payload.delete_source
        )
    except ProxmoxError as exc:
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "vm.disk.move", target=f"{node}/{vmid}/{payload.disk}",
        detail={"storage": payload.storage},
    )
    return {"task": task}


@router.post("/vms/{node}/{vmid}/migrate")
async def migrate_vm(
    node: str,
    vmid: int,
    payload: MigrateRequest,
    request: Request,
    # 迁移单独一个权限点（原先与「修改配置」共用 vm.config：矩阵上写着仅管理员，
    # 实际有 config 就能迁）
    user: Dict[str, Any] = Depends(security.require_permission("vm.migrate")),
) -> Dict[str, Any]:
    client = get_client()
    connection_id = _op_connection()
    try:
        # 目标节点必须与源节点同属一个 PVE 集群：多套 PVE 合并的节点清单里有别的
        # 集群的节点名，选中之后 PVE 只会回一句看不懂的错误（见 migrateguard）。
        target = await migrateguard.ensure_target_node(
            client, node, payload.target_node
        )
        # 节点级可见性：界面上这些节点本来就不出现在下拉里，接口必须同一口径
        await security.ensure_node_allowed(user, connection_id, target)

        # 关机的虚拟机才能用停机方式迁移。PVE 对运行中的虚拟机会回英文原文
        # "can't migrate running VM without --online"，用户只看到一句「迁移失败」。
        # 这里先读状态拦下来（paused 也算运行中：它一样带着内存状态，PVE 同样拒），
        # 明确告诉用户该勾在线迁移还是先关机。
        if not payload.online:
            status = await client.qemu_status(node, vmid) or {}
            if str(status.get("status") or "") != "stopped":
                detail = migrateguard.offline_blocked_detail(vmid)
                await security.audit(
                    request, user, "vm.migrate", target=f"{node}/{vmid}",
                    result="failed", detail=detail,
                )
                raise HTTPException(status_code=409, detail=detail)

        result = await client.qemu_migrate(node, vmid, target, payload.online)
    except ProxmoxError as exc:
        # 兜底：前置校验没覆盖到的 PVE 英文原文（本地盘、目标缺存储、
        # 状态在探测之后又变了…）在这里翻成可操作的中文
        mapped = migrateguard.qemu_migrate_detail(exc, vmid)
        await security.audit(
            request, user, "vm.migrate", target=f"{node}/{vmid}",
            result="failed", detail=mapped or exc.message,
        )
        if mapped:
            raise HTTPException(status_code=409, detail=mapped) from exc
        _raise(exc)

    # 归属记录跟着机器走：ref 的第二段是节点名，不搬的话迁移一完成这台机器在普通
    # 用户的列表里就"消失"了（人没变，只是位置变了）。迁移任务还在跑，不能等它。
    #
    # 这里刻意**不**做额度预检：迁移不新增机器，名下总量与归属都不变，配额那本账
    # 一点也不该动。拿迁移当「新增」拦一次，只会在宿主机维护时挡住合理排障 ——
    # 而真正会改变总量的克隆 / 新建 / 扩容 / 快照都已在各自入口拦过。
    moved = await migrateguard.carry_ownership(connection_id, node, target, vmid)
    task = result if isinstance(result, str) else (result or {}).get("task", "")
    await security.audit(
        request, user, "vm.migrate", target=f"{node}/{vmid}",
        detail={"target": target, "online": payload.online, "ownership": moved},
    )
    return {"task": task}


@router.post("/vms/{node}/{vmid}/clone")
async def clone_vm(
    node: str,
    vmid: int,
    payload: CloneRequest,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.clone")),
) -> Dict[str, Any]:
    if not payload.confirm:
        raise HTTPException(
            status_code=400,
            detail=i18n.pick(
                "克隆会创建一台新虚拟机，请显式确认后再提交（confirm=true）",
                "Cloning creates a new VM; set confirm=true to proceed",
            ),
        )
    client = get_client()

    # VMID 由系统分配：克隆不需要用户填号。PVE 的 nextid 会跳过已被占用的号，
    # 客户端仍可显式指定（脚本 / 迁移工具），传了就用传的。
    newid = int(payload.newid or await client.nextid())

    # 克隆时的 name 留空 = 沿用来源机器名；填了就先按 DNS 名称规则校验。
    if payload.name is not None:
        raw_name = str(payload.name).strip()
        payload.name = _require_vm_name(raw_name, newid) if raw_name else None

    # 节点可见范围：源节点在路径里、落点节点在请求体里，两个都要校验。
    # 少了落点这一条，受限账号可以把机器「克隆到」自己看不见的节点上 ——
    # 资源已落地、界面里却没有，运维很难发现（PVE-AUTHZ-006）。
    connection_id = guestguard.call_connection()
    await security.ensure_node_allowed(user, connection_id, node)
    if payload.target_node:
        await security.ensure_node_allowed(user, connection_id, payload.target_node)

    # 克隆同样会实实在在多出一台虚拟机，配额必须跟着算 ——
    # 只在 POST /vms 拦的话，拿一台已有机器反复克隆就能绕过上限。
    await quota.enforce_for_create(user, request, "vm")
    # 资源额度：克隆体照抄来源机器，规格从读数里取（请求体里没有这些数字）
    await quota.enforce_create(user, request, "vm", source=(node, vmid))

    # 跨节点克隆（target_node）要求模板盘在共享存储上、且目标节点挂得到：
    # 不先查的话 PVE 会在后台任务里失败，返回的只有一句 clone failed。
    try:
        await cloneguard.ensure_cross_node_clone(
            client,
            kind="qemu",
            source_node=node,
            vmid=vmid,
            target_node=payload.target_node,
            connection_id=guestguard.call_connection(),
        )
    except ProxmoxError as exc:
        await security.audit(
            request, user, "vm.clone", target=f"{node}/{vmid} -> {newid}",
            result="failed", detail=exc.message,
        )
        _raise(exc)

    # 链接克隆只支持「源磁盘是完整盘」。源机器自己若是链接克隆（磁盘形如
    # `base-100-disk-0.qcow2/109/vm-109-disk-0.qcow2`），PVE 会回一句
    # `Linked clone feature is not supported ...` —— 提前拦下，并直接告诉用户
    # 改「完整克隆」，不必等 PVE 报错、也不必看到那条存储路径。
    if not payload.full:
        try:
            source_config = await client.qemu_config(node, vmid) or {}
        except ProxmoxError:
            source_config = {}
        linked_from = int(
            guest_created.config_source(source_config, node).get("vmid") or 0
        )
        if linked_from:
            detail = (
                f"源虚拟机 {vmid} 本身是链接克隆（基于模板 {linked_from}），"
                "不能再做链接克隆。请勾选「完整克隆」后重试"
            )
            await security.audit(
                request, user, "vm.clone", target=f"{node}/{vmid}",
                result="failed", detail=detail,
            )
            raise HTTPException(status_code=400, detail=detail)

    try:
        result = await client.qemu_clone(
            node,
            vmid,
            newid=newid,
            name=payload.name,
            full=payload.full,
            target_storage=payload.target_storage,
            target_node=payload.target_node,
            description=payload.description,
        )
    except ProxmoxError as exc:
        raw_message = exc.message
        exc.message = explain_clone_error(exc.message, payload.full)
        await security.audit(
            request, user, "vm.clone", target=f"{node}/{vmid} -> {newid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(raw_message, exc.message):
            raise HTTPException(
                status_code=400, detail=_vm_name_error(payload.name, newid)
            ) from exc
        _raise(exc)

    task = result if isinstance(result, str) else (result or {}).get("task", "")

    # 新号可能是回收来的：置顶 / 收藏都按 vmid 记账，先清掉上一个占用者留下的
    # 状态，克隆体才不会带着别人的星标出现（放在这里，下面两条返回路径都覆盖到）。
    await prefs.forget_guest_refs(
        _op_connection(), payload.target_node or node, newid
    )
    # 回收号上可能还留着上一台机器的 ostype 缓存：不清的话克隆体会顶着别人的
    # 系统图标（单台缓存 6 小时，节点汇总缓存还要再叠 2 分钟）
    guestostype.forget(
        _op_connection(), payload.target_node or node, "qemu", newid
    )

    # 克隆体继承母机的机型，而母机上可能是「默认机型的旧写法」（面板早期写成 pc）
    # —— 那个名字在另一版本的 PVE 上不存在，新机器就带着一个不认的机型。
    # 要改机型就得等克隆落定（克隆是异步任务，早改的配置会被覆盖），所以这里等
    # 一次；超时不算失败，只是这一轮不纠它，机器本身已经建好了。
    target_node = payload.target_node or node
    if isinstance(task, str) and task.startswith("UPID:"):
        try:
            await client.wait_for_task(task, timeout=600)
        except ProxmoxError:
            pass

    # 归属：克隆体一出场就得记上。没记录的机器在面板里是「无主」—— 既不计入
    # 任何人的配额（反复克隆即可绕过上限），又能被任何持 template.clone 的用户
    # 整机克隆走。容器克隆一直有这一步（lxc.py 的 clone_container），虚拟机侧漏了。
    await ownership.claim(
        ownership.KIND_VM,
        ownership.vm_ref(_op_connection(), target_node, newid),
        str(user.get("username") or ""),
    )

    # 关联「源克隆机所用的模板」：PVE 把 Linux 一律记成 l26，具体发行版只能靠
    # 模板名（TencentOS4 / ubuntu-2204）认。克隆 109 这台普通机器时，沿审计再取
    # 一层拿到它当初的模板，列表的操作系统列据此显示同一个系统。
    await set_template(
        _op_connection(),
        target_node,
        newid,
        await guest_created.source_template_of(
            client, _op_connection(), node, vmid, "qemu"
        ),
        by=str(user.get("username") or ""),
    )

    try:
        source_config = await client.qemu_config(target_node, newid) or {}
    except ProxmoxError:
        source_config = {}
    machine_overrides = vmconfig.clone_machine_overrides(source_config)
    if machine_overrides:
        try:
            await client.qemu_set_config(
                target_node, newid, machine_overrides
            )
        except ProxmoxError as exc:
            # 机器已经建好了，机型没纠成不该让整个请求失败 —— 如实带出来即可
            await security.audit(
                request, user, "vm.clone",
                # 同上：配置没纠成不代表来源不成立
                target=f"{node}/{vmid} -> {target_node}/{newid}",
                result="partial", detail=f"克隆成功但机型纠正失败: {exc.message}",
            )
            return {"task": task, "vmid": newid, "warning": exc.message}

    await security.audit(
        request, user, "vm.clone",
        # 目标段必须带节点：来源解析按 `节点/VMID` 精确匹配 target_guest，
        # 只写 `-> 104` 时归一化出来是 `104`，这台机器就永远查不到来源，列表徽标是「—」。
        target=f"{node}/{vmid} -> {target_node}/{newid}",
        detail={"name": payload.name, "full": payload.full},
    )
    return {"task": task, "vmid": newid}


@router.post("/vms/{node}/{vmid}/template")
async def convert_to_template(
    node: str,
    vmid: int,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """Convert a VM into a template. PVE requires the VM to be stopped."""
    client = get_client()

    try:
        status = await client.qemu_status(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)

    if status.get("status") == "running":
        raise HTTPException(
            status_code=409,
            detail="转换为模板前必须先关闭虚拟机",
        )

    try:
        result = await client.qemu_to_template(node, vmid)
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
async def _require_snapshot_access(
    user: Dict[str, Any],
    node: str,
    vmid: int,
    name: str,
    kind: str = ownership.KIND_VM,
    connection_id: str = "",
) -> None:
    """快照级隔离：普通用户只能操作「自己创建的」或「自己名下机器上（旧版本
    创建、无归属记录）的」快照；既非创建者也非归属机器的拒绝。

    ``kind`` 决定回落判定看哪类机器的归属：虚拟机是 ``KIND_VM``，容器是
    ``KIND_CT``（见 :func:`app.routers.lxc.rollback_container_snapshot`）。

    ``connection_id`` 是这台机器所在的连接：批量端点没有路径参数，路由级绑定
    不生效，必须由调用方逐条传入，否则同号 VMID 会拿另一套集群的归属来判。
    """
    scope = await security.visible_owners(user)
    if scope is None:
        return
    conn = connection_id or _op_connection()
    # 区域管理员：本区域机器上的快照同样归他管（路由级 require_vm_access 已按
    # 区域放行，这里若继续按「快照创建者」判定，会出现「进得了详情、点不开快照」）
    if security.is_region_admin(user) and security.region_in_scope(
        user, store.connection_region(conn)
    ):
        return
    ref = ownership.snapshot_ref(conn, node, vmid, name)
    owner = await ownership.get_owner(ownership.KIND_SNAPSHOT, ref)
    if owner is None:
        # 旧版本创建的快照没有归属记录：回落到所属机器的归属判定
        owners = await ownership.owners_map_for(kind)
        owner = ownership.vm_owner_from(owners, node, vmid, conn)
    if not ownership.sees(scope, owner):
        raise HTTPException(
            status_code=403,
            detail=f"快照 {node}/{vmid}/{name} 不属于当前用户，无权访问",
        )


async def _ensure_snapshot_exists(
    client: Any, node: str, vmid: int, name: str, is_lxc: bool = False
) -> None:
    """快照不存在时统一 404。

    PVE 的删除 / 回滚对不存在的快照名同样会先受理成任务，200 之后才失败；
    不预检的话，批量结果会把「不存在」报成 ok=true。
    """
    # 测试替身 / 极简客户端可能没有快照列表方法；生产 ProxmoxClient 一定有。
    # 缺失时跳过预检，交给删除接口自身报错，不把「无法预检」变成失败。
    list_snaps = getattr(
        client, "lxc_snapshots" if is_lxc else "qemu_snapshots", None
    )
    if list_snaps is None:
        return
    try:
        snaps = await list_snaps(node, vmid)
    except ProxmoxError as exc:
        if _looks_missing(exc):
            raise HTTPException(status_code=404, detail="资源不存在") from exc
        _raise(exc)
    if not any(str(item.get("name") or "") == name for item in snaps or []):
        raise HTTPException(status_code=404, detail="快照不存在")


async def _filter_snapshots(
    user: Dict[str, Any],
    node: str,
    vmid: int,
    snaps: List[Dict[str, Any]],
    kind: str = ownership.KIND_VM,
) -> List[Dict[str, Any]]:
    """给快照列表附加创建者；普通用户保留「自己创建的」+「自己名下机器上
    的存量快照（创建者标记缺失时按所属机器归属回落）」，``current`` 指针除外。

    ``kind`` 同 :func:`_require_snapshot_access`：决定回落判定用哪类归属表。
    """
    owners = await ownership.owners_map(ownership.KIND_SNAPSHOT)
    vm_owners = await ownership.owners_map_for(kind)
    scope = await security.visible_owners(user)
    # 区域管理员看本区域机器上的全部快照（与单条访问判定同口径）
    if security.is_region_admin(user) and security.region_in_scope(
        user, store.connection_region(_op_connection())
    ):
        scope = None
    vm_owner = ownership.vm_owner_from(vm_owners, node, vmid, _op_connection())
    output: List[Dict[str, Any]] = []
    for snap in snaps or []:
        name = str(snap.get("name") or "")
        # 创建者标记优先；无标记（旧版本创建）时才按虚拟机归属回落
        owner = owners.get(
            ownership.snapshot_ref(_op_connection(), node, vmid, name)
        ) or vm_owner
        if name != "current" and not ownership.sees(scope, owner):
            continue
        item = dict(snap)
        item["owner"] = owner
        output.append(item)
    return output


@router.get("/vms/{node}/{vmid}/snapshot")
async def list_snapshots(
    node: str,
    vmid: int,
    user: Dict[str, Any] = Depends(security.require_permission("vm.view")),
) -> List[Dict[str, Any]]:
    client = get_client()
    try:
        snaps = await client.qemu_snapshots(node, vmid)
    except ProxmoxError as exc:
        _raise(exc)
    return await _filter_snapshots(user, node, vmid, snaps)


@router.post("/vms/{node}/{vmid}/snapshot")
async def create_snapshot(
    node: str,
    vmid: int,
    payload: SnapshotCreate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.snapshot")),
) -> Dict[str, Any]:
    client = get_client()

    # 先确认虚拟机存在：PVE 对不存在的 VMID 创建快照会返回 500 + 配置不存在，
    # 直接透传会变成「服务器错误」，与其它接口的 404 口径不一致。
    try:
        await client.qemu_status(node, vmid)
    except ProxmoxError as exc:
        if _looks_missing(exc):
            raise HTTPException(status_code=404, detail="资源不存在") from exc
        _raise(exc)

    # 快照额度（总数 / 单机上限）：与建机那套分开记账，只看 snapshot 这一组
    await quota.enforce_snapshot(user, request, "snapshot.create", "qemu", node, vmid)

    try:
        result = await client.qemu_snapshot_create(
            node, vmid, payload.name, payload.description, payload.vmstate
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
        request, user, "snapshot.create", target=f"{node}/{vmid}/{payload.name}"
    )
    # 全局快照汇总缓存 60 秒：不主动作废的话，用户刚建完快照去汇总页会看不到它。
    # 变更路径通通作废（/snapshots 的缓存前缀），宁可多扫一次，也不能「看起来没生效」。
    pvecache.invalidate("snapshots:")
    return {"task": task}


@router.post("/vms/{node}/{vmid}/snapshot/{name}/rollback")
async def rollback_snapshot(
    node: str,
    vmid: int,
    name: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.snapshot")),
) -> Dict[str, Any]:
    await _require_snapshot_access(user, node, vmid, name)
    client = get_client()
    await _ensure_snapshot_exists(client, node, vmid, name)
    try:
        result = await client.qemu_snapshot_rollback(node, vmid, name)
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


def _invalidate_snapshots_after_task(task: str) -> None:
    """等 PVE 的快照删除任务真正结束，再作废一次快照缓存。

    只在提交时 ``invalidate`` 是不够的：任务受理的那一刻前端就会刷一次列表，
    而 PVE 还没删完 —— 这次刷新会把「删除前」的列表重新写进 60 秒缓存。等任务
    结束再刷新时命中的正是这份旧缓存，用户看到的就是「删了还在，得再点一次」，
    要等缓存过期（最长一分钟）才自己消失。
    """
    if not task:
        return

    async def _wait() -> None:
        client = get_client()
        deadline = time.monotonic() + 300.0
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                try:
                    status = await client.task_status(task)
                except Exception:  # noqa: BLE001 - 任务查不到就别再耗着
                    return
                if str(status.get("status") or "") != "running":
                    return
        finally:
            # 无论任务成功、失败还是超时都清一次：真实状态该由 PVE 说了算，
            # 而不是让我们替它记住一个可能已经过期的列表。
            pvecache.invalidate("snapshots:")

    try:
        asyncio.create_task(_wait())
    except RuntimeError:  # pragma: no cover - 没有事件循环时退回同步清理
        pvecache.invalidate("snapshots:")


@router.delete("/vms/{node}/{vmid}/snapshot/{name}")
async def delete_snapshot(
    node: str,
    vmid: int,
    name: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("vm.snapshot")),
) -> Dict[str, Any]:
    await _require_snapshot_access(user, node, vmid, name)
    client = get_client()
    await _ensure_snapshot_exists(client, node, vmid, name)
    try:
        result = await client.qemu_snapshot_delete(node, vmid, name)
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
    # 任务结束后再清一次：否则「任务受理时那次刷新」会把删除前的列表写回缓存
    _invalidate_snapshots_after_task(str(task or ""))
    return {"task": task}


def _invalidate_snapshots_after_tasks(tasks: List[str]) -> None:
    """等**一批**快照删除任务结束后再统一作废一次快照缓存。

    口径与 :func:`_invalidate_snapshots_after_task` 相同（原因见那里），区别只在
    这里是批量：逐条起一个后台等待任务的话，200 条就是 200 个协程各自每秒打一次
    PVE。改成一条协程、每轮按并发 4 轮询，全部结束（或超时）后作废一次。
    """
    pending = list(dict.fromkeys(str(task) for task in tasks if task))
    if not pending:
        return

    async def _wait() -> None:
        deadline = time.monotonic() + 300.0
        remaining = pending
        try:
            client = get_client()
            while remaining and time.monotonic() < deadline:
                await asyncio.sleep(2.0)

                async def _running(task: str) -> bool:
                    try:
                        status = await client.task_status(task)
                    except Exception:  # noqa: BLE001 - 任务被清理 / 查不到就别再等
                        return False
                    return str(status.get("status") or "") == "running"

                flags = await parallel([_running(task) for task in remaining], limit=4)
                remaining = [task for task, alive in zip(remaining, flags) if alive is True]
        finally:
            # 无论成功、失败还是超时都清一次：真实状态该由 PVE 说了算
            pvecache.invalidate("snapshots:")

    try:
        asyncio.create_task(_wait())
    except RuntimeError:  # pragma: no cover - 没有事件循环时退回同步清理
        pvecache.invalidate("snapshots:")


@router.post("/snapshots/bulk-delete")
async def bulk_delete_snapshots(
    payload: SnapshotBulkDelete,
    request: Request,
    # 整批门槛：虚拟机 / 容器任一快照权限；逐条的真实权限与快照级隔离在下面各判一次
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.snapshot", "ct.snapshot")
    ),
) -> Dict[str, Any]:
    """批量删除快照：逐条执行、逐条回报（HTTP 200 只表示请求合法）。

    「快照记录」页勾选多条后走这里，而不是前端循环发 N 个单条删除：

    * 快照级用户隔离只能在服务端判（前端既拿不到、也不该拿到归属表）；
    * N 次往返在客户端很容易撞上每 IP 每分钟 300 次的限流，中途失败也说不清
      到底删掉了几条；
    * 逐条结果里带回 UPID，进度交给任务队列，前端不必为每一条等一次任务。

    返回形状与 ``/vms/bulk`` 一致（``{action,total,ok,failed,results[]}``），
    前端「批量结果」组件可以直接复用。
    """

    async def _one(item: Any) -> Dict[str, Any]:
        node, vmid, name = item.node, int(item.vmid), item.name
        conn_id = str(getattr(item, "connection_id", "") or "")
        is_lxc = item.type == "lxc"
        record: Dict[str, Any] = {
            "node": node,
            "vmid": vmid,
            # 这里的 name 是**快照名**（批量结果显示里的「名称」列就是它）
            "name": name,
            "type": "lxc" if is_lxc else "qemu",
            "ok": False,
            "task": None,
            "error": None,
        }
        permission = "ct.snapshot" if is_lxc else "vm.snapshot"
        target = f"{node}/{vmid}/{name}"

        if not security.has_user_permission(user, permission):
            record["error"] = f"没有删除快照的权限（需要 {permission}）"
            await security.audit(
                request, user, "snapshot.delete", target=target,
                result="denied", detail={"bulk": True, "error": record["error"]},
            )
            return record

        try:
            client = client_for_connection(conn_id) if conn_id else get_client()
            # 快照级隔离：普通用户只能删自己的 / 自己名下机器上的快照
            await _require_snapshot_access(
                user,
                node,
                vmid,
                name,
                ownership.KIND_CT if is_lxc else ownership.KIND_VM,
                conn_id,
            )
            await _ensure_snapshot_exists(client, node, vmid, name, is_lxc=is_lxc)
            delete = (
                client.lxc_snapshot_delete if is_lxc else client.qemu_snapshot_delete
            )
            result = await delete(node, vmid, name)
            task = result if isinstance(result, str) else (result or {}).get("task", "")
            await ownership.delete_owner(
                ownership.KIND_SNAPSHOT,
                ownership.snapshot_ref(conn_id or _op_connection(), node, vmid, name),
            )
            await security.audit(
                request, user, "snapshot.delete", target=target,
                detail={"bulk": True},
            )
            record.update(ok=True, task=task or None)
        except HTTPException as exc:
            # 越权 / 快照不存在（_require_snapshot_access 抛的是 403）
            record["error"] = str(exc.detail)
            await security.audit(
                request, user, "snapshot.delete", target=target,
                result="denied", detail={"bulk": True, "error": record["error"]},
            )
        except ProxmoxError as exc:
            record["error"] = exc.message
            await security.audit(
                request, user, "snapshot.delete", target=target,
                result="failed", detail={"bulk": True, "error": exc.message},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单条异常不能拖垮整批
            logger.warning("批量删除快照 %s 失败", target, exc_info=True)
            record["error"] = str(exc) or exc.__class__.__name__
            await security.audit(
                request, user, "snapshot.delete", target=target,
                result="failed", detail={"bulk": True, "error": record["error"]},
            )
        return record

    results = await parallel(
        [_one(item) for item in payload.items], limit=bulk.CONCURRENCY
    )
    # parallel 会把异常当值返回；_one 自己吞异常，理论上到不了这里，兜个底
    cleaned: List[Dict[str, Any]] = []
    for item, result in zip(payload.items, results):
        if isinstance(result, dict):
            cleaned.append(result)
        else:
            cleaned.append(
                {
                    "node": item.node,
                    "vmid": int(item.vmid),
                    "name": item.name,
                    "type": item.type,
                    "ok": False,
                    "task": None,
                    "error": str(result),
                }
            )

    ok_count = sum(1 for row in cleaned if row["ok"])
    if ok_count:
        pvecache.invalidate("snapshots:")
        # 任务结束后再清一次：否则「任务受理时那次刷新」会把删除前的列表写回缓存
        _invalidate_snapshots_after_tasks(
            [str(row["task"] or "") for row in cleaned if row["ok"]]
        )

    return {
        "action": "snapshot_delete",
        "total": len(cleaned),
        "ok": ok_count,
        "failed": len(cleaned) - ok_count,
        "results": cleaned,
    }


def _discarded_snapshot_names(
    snaps: List[Dict[str, Any]], target: str
) -> List[str]:
    """还原到 ``target`` 之后会被 PVE 丢掉的快照名（目标的全部后代）。

    PVE 的「还原」不是轻量动作：目标快照**之后**的那些快照会被删除（快照链被截断）。
    因此两件事都要做：

    * 界面上必须提示「更晚的快照会一起消失」—— 否则用户以为只是回到过去，
      其实还顺手删了几份快照；
    * 服务端要把这些快照的归属记录清掉。留着的话，下次同名再建一份，归属仍记在
      上一个创建者名下，会把新快照判成「别人的」而拒之门外。

    快照清单是扁平结构 + ``parent`` 指针，沿 parent 上溯，能走到目标的就是它的后代。
    """
    parent_of: Dict[str, str] = {}
    for snap in snaps or []:
        name = str(snap.get("name") or "")
        if name:
            parent_of[name] = str(snap.get("parent") or "")

    discarded: List[str] = []
    for candidate in parent_of:
        # 「current」是伪条目（表示现在），不是真快照
        if candidate == target or candidate == "current":
            continue
        cursor = candidate
        seen = set()
        while cursor and cursor not in seen:
            seen.add(cursor)
            parent = parent_of.get(cursor, "")
            if parent == target:
                discarded.append(candidate)
                break
            cursor = parent
    return discarded


@router.post("/snapshots/bulk-restore")
async def bulk_restore_snapshots(
    payload: SnapshotBulkRestore,
    request: Request,
    # 整批门槛：虚拟机 / 容器任一快照权限；逐条的真实权限与快照级隔离在下面各判一次
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.snapshot", "ct.snapshot")
    ),
) -> Dict[str, Any]:
    """批量还原快照：**每台机器回到各自指定的那一份快照**。

    与 ``/vms/bulk`` 的 ``snapshot_restore`` 的区别：那边全批共用一个快照名
    （``params.name``），只适合「同一套流程在所有机器上建了同名快照」的场景；
    真实运维里 A 机器的 ``before-upgrade`` 与 B 机器的 ``daily-1103`` 是两条完全
    独立的链，甚至某台根本没有目标快照 —— 所以这里逐条带 ``name``。

    与批量删除快照同一口径：

    * **不抛整批失败**：逐条执行、逐条回报，HTTP 200 只表示请求合法；
    * 逐条判权限（``vm.snapshot`` / ``ct.snapshot``）与**快照级隔离**，批量端点
      没有路径参数，路由级归属守卫不生效，漏判就等于开了个后门；
    * 执行前先在本地清单里核对快照是否真的存在，缺了的那条点名到具体机器，
      而不是把 PVE 的英文错误原样丢给用户。

    还原前不强制关机（PVE 允许对运行中的机器还原，但**当前内存与磁盘状态会丢失**），
    界面负责把这件事说清楚，服务端只保证「按用户点的那份快照执行」。
    """
    async def _one(item: Any) -> Dict[str, Any]:
        node, vmid, name = item.node, int(item.vmid), item.name
        conn_id = str(getattr(item, "connection_id", "") or "")
        is_lxc = item.type == "lxc"
        record: Dict[str, Any] = {
            "node": node,
            "vmid": vmid,
            # 这里的 name 是**目标快照名**：结果表里「哪台机器 → 回到了哪份快照」
            # 一目了然，与批量删除的结果形状一致，前端组件可以直接复用。
            "name": name,
            "type": "lxc" if is_lxc else "qemu",
            "ok": False,
            "task": None,
            "error": None,
        }
        permission = "ct.snapshot" if is_lxc else "vm.snapshot"
        target = f"{node}/{vmid}/{name}"

        if not security.has_user_permission(user, permission):
            record["error"] = f"没有还原快照的权限（需要 {permission}）"
            await security.audit(
                request,
                user,
                "snapshot.rollback",
                target=target,
                result="denied",
                detail={"bulk": True, "snapshot": name, "error": record["error"]},
            )
            return record

        try:
            client = client_for_connection(conn_id) if conn_id else get_client()
            await _require_snapshot_access(
                user,
                node,
                vmid,
                name,
                ownership.KIND_CT if is_lxc else ownership.KIND_VM,
                conn_id,
            )
            list_snaps = (
                client.lxc_snapshots if is_lxc else client.qemu_snapshots
            )
            snaps = await list_snaps(node, vmid)
            if not any(str(s.get("name") or "") == name for s in snaps):
                raise ProxmoxError(
                    f"{node}/{vmid} 上已没有名为「{name}」的快照"
                    "（可能已被删除，或上次还原把它后面的快照丢弃了），请刷新后重选",
                    404,
                )
            rollback = (
                client.lxc_snapshot_rollback
                if is_lxc
                else client.qemu_snapshot_rollback
            )
            result = await rollback(node, vmid, name)
            task = result if isinstance(result, str) else (result or {}).get("task", "")

            # 还原会截断快照链：把被丢弃那些快照的归属记录一并清掉
            for gone in _discarded_snapshot_names(snaps, name):
                await ownership.delete_owner(
                    ownership.KIND_SNAPSHOT,
                    ownership.snapshot_ref(
                        conn_id or _op_connection(), node, vmid, gone
                    ),
                )

            await security.audit(
                request,
                user,
                "snapshot.rollback",
                target=target,
                detail={"bulk": True, "snapshot": name},
            )
            record.update(ok=True, task=task or None)
        except HTTPException as exc:
            # 越权 / 快照不属于当前用户（_require_snapshot_access 抛 403）
            record["error"] = str(exc.detail)
            await security.audit(
                request,
                user,
                "snapshot.rollback",
                target=target,
                result="denied",
                detail={"bulk": True, "snapshot": name, "error": record["error"]},
            )
        except ProxmoxError as exc:
            record["error"] = exc.message
            await security.audit(
                request,
                user,
                "snapshot.rollback",
                target=target,
                result="failed",
                detail={"bulk": True, "snapshot": name, "error": exc.message},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单条异常不能拖垮整批
            logger.warning("批量还原快照 %s 失败", target, exc_info=True)
            record["error"] = str(exc) or exc.__class__.__name__
            await security.audit(
                request,
                user,
                "snapshot.rollback",
                target=target,
                result="failed",
                detail={"bulk": True, "snapshot": name, "error": record["error"]},
            )
        return record

    results = await parallel(
        [_one(item) for item in payload.items], limit=bulk.CONCURRENCY
    )
    cleaned: List[Dict[str, Any]] = []
    for item, result in zip(payload.items, results):
        if isinstance(result, dict):
            cleaned.append(result)
        else:
            cleaned.append(
                {
                    "node": item.node,
                    "vmid": int(item.vmid),
                    "name": item.name,
                    "type": item.type,
                    "ok": False,
                    "task": None,
                    "error": str(result),
                }
            )

    ok_count = sum(1 for row in cleaned if row["ok"])
    if ok_count:
        pvecache.invalidate("snapshots:")
        # 还原会删掉目标之后的快照：等任务结束再清一次，否则「受理时那一刷」
        # 会把还原前的清单写回缓存，用户看到「更晚的快照还在」。
        _invalidate_snapshots_after_tasks(
            [str(row["task"] or "") for row in cleaned if row["ok"]]
        )

    return {
        "action": "snapshot_restore",
        "total": len(cleaned),
        "ok": ok_count,
        "failed": len(cleaned) - ok_count,
        "results": cleaned,
    }


# ============================================================== bulk
@router.post("/vms/bulk")
async def bulk_vm_action(
    payload: BulkRequest,
    request: Request,
    # 这里只做「已登录且能看机器」的基线校验（虚拟机或容器任一即可）；具体动作
    # （电源 / 删除 / 迁移…）的权限在 bulk.run_bulk 里按 action **与目标类型**判定
    # —— 一个端点承载多种动作、且目标可能是 qemu 也可能是 lxc，没法写成单个
    # require_permission。
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.view", "ct.view")
    ),
) -> Dict[str, Any]:
    """对一批虚拟机 / 容器执行同一个操作，逐台回报结果。

    与单机接口不同，这里**不因单台失败而整批报错**：HTTP 200 表示请求合法，
    成败看 ``results[]`` 里每一项的 ``ok``。前端据此渲染
    「成功 N 台，失败 M 台」的逐台清单（与防火墙模板下发同一套回报形状）。
    """
    return await bulk.run_bulk(request, user, payload)


# ============================================================== scan
#: 全量快照汇总的缓存时长（秒）。快照是低频事件（创建 / 删除都要人点），
#: 60 秒窗口换来的是「同一份列表只拉一轮」：200 台机器就是 200 次 PVE 请求。
SNAPSHOTS_TTL = 60.0


@router.get("/snapshots")
async def all_snapshots(
    response: Response,
    fresh: bool = Query(False, description="绕过 60 秒缓存，立刻重新拉取"),
    limit: Optional[int] = Query(
        None, ge=1, description="只返回前 N 条（默认全量）；总数见 X-Total-Count"
    ),
    # 汇总页同时覆盖虚拟机与容器：只认一侧会让另一侧的用户整页打不开
    user: Dict[str, Any] = Depends(
        security.require_any_permission("vm.view", "ct.view")
    ),
) -> List[Dict[str, Any]]:
    """Every snapshot across the cluster, for the global snapshot page.

    性能：每台客户机一次 PVE 请求（``G`` 次），并发上限取
    ``settings.pve_snapshot_concurrency``（默认 16，原先写死 6 —— 200 台要跑
    34 轮）；结果按「连接 + 可见范围」缓存 60 秒。归属三张表（快照 / 虚拟机 /
    容器）合并成一条 ``IN`` 查询，原先是一次请求 3–4 次独立往返。
    """
    # 快照级用户隔离：创建者标记优先；无标记（旧版本创建）时按所属机器归属回落。
    # 虚拟机看 KIND_VM、容器看 KIND_CT，逐台按 type 选表。
    scope = await security.visible_owners(user)
    # 区域管理员：当前连接属于他的区域就放开快照过滤（越区直接拒绝）；这页对他们
    # 仍只读一条连接 —— fan-out 会跨区域，边界先保持原样。
    regional = security.is_region_admin(user)
    if regional:
        security.ensure_region_allowed(user, _op_connection())
        scope = None

    connection = _op_connection()
    # 分档指纹必须含租户：账号换租户后用户名不变，只按用户名分档会继续命中
    # 旧租户的快照汇总（缓存里存的是过滤后的全量行）。
    key = f"snapshots:{connection or '-'}:{security.scope_key(user)}"

    async def _collect() -> List[Dict[str, Any]]:
        # 目标连接：硬指定了就只读那一条（顶栏选中的集群）；否则**合并全部**。
        # 只读一条的话，页头写着「全局」却只显示一套集群的快照，另一套的机器
        # 就像根本没有快照 —— 与 /nodes、/vms 的「同级合并」口径不一致。
        targets = (
            [(None, get_client())]
            if (connection or regional)
            else collection_targets()
        )

        # 三张归属表一次取回：快照标记 / 虚拟机 / 容器读的是同一张表，
        # 分成三次调用只是三次独立的 DB 往返。
        maps = await ownership.owners_maps(
            [ownership.KIND_SNAPSHOT, ownership.KIND_VM, ownership.KIND_CT]
        )
        snap_owners = maps.get(ownership.KIND_SNAPSHOT, {})
        vm_owners = maps.get(ownership.KIND_VM, {})
        # 容器归属：升级前的记录记在 KIND_VM 下，合并时以 KIND_CT 为准
        # （与 owners_map_for(KIND_CT) 同一语义）
        ct_owners = {**vm_owners, **maps.get(ownership.KIND_CT, {})}

        limit = max(1, int(settings.pve_snapshot_concurrency))
        output: List[Dict[str, Any]] = []
        for profile, client in targets:
            conn_id = str((profile or {}).get("id") or "")
            try:
                resources = await client.cluster_resources("vm")
            except ProxmoxError as exc:
                if len(targets) == 1:
                    _raise(exc)
                # 单条连接不可达只跳过它自己：不能让一套集群掉线把整页清空
                logger.warning("汇总快照：连接 %s 读取失败：%s", conn_id, exc.message)
                continue

            # 容器同样有快照（只是没有 vmstate），一并汇总进来
            vms = [r for r in (resources or []) if r.get("type") in ("qemu", "lxc")]

            def _snapshots_of(vm: Dict[str, Any], _client: Any = client) -> Any:
                node, vmid = vm["node"], vm["vmid"]
                if vm.get("type") == "lxc":
                    return _client.lxc_snapshots(node, vmid)
                return _client.qemu_snapshots(node, vmid)

            coros = [
                _snapshots_of(vm)
                for vm in vms
                if vm.get("node") and vm.get("vmid")
            ]
            results = await parallel(coros, limit=limit)

            for vm, snaps in zip(vms, results):
                if isinstance(snaps, Exception):
                    continue
                vm_node = str(vm.get("node") or "")
                owners = ct_owners if vm.get("type") == "lxc" else vm_owners
                # 归属按**这台机器所在的连接**算：两套集群有同名节点 + 同号 VMID 时，
                # 用「当前连接」去拼 ref 会把另一台机器的快照算到这个用户名下。
                vm_owner = ownership.vm_owner_from(
                    owners, vm_node, vm.get("vmid"), conn_id
                )
                for snap in snaps or []:
                    name = snap.get("name")
                    if not name or name == "current":
                        continue
                    owner = snap_owners.get(
                        ownership.snapshot_ref(conn_id, vm_node, vm.get("vmid"), name)
                    ) or vm_owner
                    if not ownership.sees(scope, owner):
                        continue
                    output.append(
                        {
                            # 这一行属于哪套集群：前端跳详情页 / 批量操作要带上它，
                            # 否则同名节点会落到另一台主机。
                            "connection_id": conn_id,
                            "node": vm.get("node"),
                            "vmid": vm.get("vmid"),
                            "vm_name": vm.get("name") or f"VM {vm.get('vmid')}",
                            # 前端据此跳到虚拟机页还是容器页
                            "vm_type": vm.get("type") or "qemu",
                            "vm_status": vm.get("status"),
                            "name": name,
                            "description": snap.get("description", ""),
                            "snaptime": snap.get("snaptime"),
                            "parent": snap.get("parent"),
                            "vmstate": pve_flag(snap.get("vmstate", 0)) == 1,
                            "owner": owner,
                        }
                    )

        output.sort(key=lambda s: s.get("snaptime") or 0, reverse=True)
        return output

    rows = await pvecache.cached(key, SNAPSHOTS_TTL, _collect, fresh=fresh)
    # 缓存里存的是**全量**：截断只影响本次响应，命中缓存时 X-Total-Count 仍是真实总数
    return paginate_rows(rows, response, limit)
