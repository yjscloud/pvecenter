"""Template management: build from cloud images, convert VMs, clone out.

The cloud-image pipeline is the interesting part. Creating a usable template
from an ``.img`` requires several ordered Proxmox operations, and each must
complete before the next begins:

1. ``POST /nodes/{node}/qemu``            create an empty shell VM
2. ``POST .../qemu``（带 import-from=）  the cloud image becomes the system disk
   —— 早先这里写的是 ``POST .../qemu/{vmid}/importdisk``，但该端点在 PVE 9.2
   已被移除（实测 501），现已改为在创建 VM 的配置里直接指定 import-from
3. ``POST .../qemu/{vmid}/config``        attach the volume as scsi0, set boot
4. ``POST .../qemu/{vmid}/resize``        grow the disk to the requested size
5. ``POST .../qemu/{vmid}/config``        attach the cloud-init drive + serial
6. ``POST .../qemu/{vmid}/template``      freeze it as a template

We wait on each returned UPID before proceeding, because issuing step N+1 too
early is the single most common cause of a half-built template.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .. import (
    cloneguard,
    defaults,
    diskspec,
    guest_created,
    guestostype,
    guestguard,
    guestname,
    i18n,
    ownership,
    pvecache,
    pve_errors,
    quick_templates,
    quota,
    security,
    store,
    template_visibility,
    templatebuild,
    vmconfig,
)
from ..formatters import pve_flag
from ..vm_scope import bind_node_connection
from .vm_meta import set_template
from ..pve import (
    ProxmoxError,
    connection_label,
    explain_clone_error,
    collection_targets,
    get_client,
    parallel,
    requested_connection,
    set_request_connection,
    task_exit_ok,
)
from ..vm_scope import resolve_vm_connection
from ..schemas import (
    FeaturedTemplatesIn,
    TemplateAutoBuild,
    TemplateClone,
    TemplateFromImage,
    TemplateFromVm,
    TemplateVisibilityUpdate,
)

router = APIRouter(prefix="/api", tags=["templates"])

#: 能当 cloud-init 镜像用的扩展名。
#:
#: ``.iso`` 是安装盘、``.ova`` 是整包（描述文件加多块盘），都不是「一块磁盘
#: 镜像」，不能直接当模板的系统盘来源。
CLOUD_IMAGE_EXT = (".img", ".qcow2", ".raw")

#: PVE 会去解析容器的扩展名。名字不在这张表里，PVE 就按裸盘整块复制 ——
#: Ubuntu 官方的 ``*-cloudimg-amd64.img`` 正是一只 qcow2 套着 ``.img`` 外壳，
#: 那样复制出来的系统盘第一扇区没有引导签名，开机停在
#: ``Boot failed: not a bootable disk``。判断只有一份，见 ``vmconfig.PVE_IMAGE_EXT``。
CLOUD_IMAGE_SAFE_EXT = vmconfig.PVE_IMAGE_EXT

#: cloud-init 镜像可能落在哪几种存储内容里。
#:
#: 两处都扫不是冗余：PVE 把存储内容按类型隔开，同一批扩展名在两边待遇不同 ——
#:   · ``import`` 目录：PVE 明确接受 ova / qcow2 / raw / vmdk，上传与列举
#:     都正常（「导入虚拟机」用的就是它）；
#:   · ``iso`` 目录：只认 PVE 认定的 ISO 那几种，``.qcow2`` 放进去既传不上去、
#:     也列不出来。
#: 早先这里只扫 iso，于是界面一边提示「未找到 .img / .qcow2 镜像，请先上传」，
#: 一边只认得 .img —— 手里是 .qcow2 的用户两头都撞墙：存储页上传被拒，
#: 这里又永远看不到。现在 import 目录一并扫，.qcow2 / .raw 有了正经落点。
CLOUD_IMAGE_CONTENTS = ("import", "iso")


def _raise(exc: ProxmoxError) -> None:
    raise HTTPException(
        status_code=exc.status_code if exc.status_code < 600 else 500,
        detail=exc.message,
    )


def _require_template_name(raw: Any, vmid: Optional[int] = None) -> str:
    """模板建机 / 克隆的虚拟机名也按 PVE 的 DNS 名称规则校验。"""
    try:
        return guestname.validate_vm(str(raw or ""), vmid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _check_include_hidden(user: Dict[str, Any], include_hidden: bool) -> bool:
    """``include_hidden`` 只有模板管理员能用；普通用户传了就 403。

    单测会直接调用路由函数，这时默认值还是 FastAPI 的 ``Query`` 对象而不是
    ``bool``；先收敛成布尔，避免把「默认参数」误当成「显式请求全量」。
    """
    include_hidden = include_hidden is True
    if include_hidden and not template_visibility.can_bypass(user):
        raise HTTPException(
            status_code=403,
            detail="只有模板管理员可以查看已下线模板",
        )
    return include_hidden


async def _apply_visibility(
    rows: List[Dict[str, Any]],
    user: Dict[str, Any],
    include_hidden: bool,
    guest_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """补 ``hidden`` 标记并按权限过滤。

    默认请求（``include_hidden=False``）只过滤、不改变响应形状：已下线项被
    移除，其余行不带 ``hidden`` 字段。管理员显式请求全量时才补 ``hidden``，
    前端据此显示「已下线」提示。

    调用方负责先复制缓存里的行（``dict(item)``）：这个函数会原地写 ``hidden``，
    直接改缓存对象会把上一个请求的可见性结果带给下一个请求。
    """
    return await template_visibility.apply(
        rows, include_hidden=include_hidden, guest_type=guest_type
    )


async def _bind_source_connection(user: Dict[str, Any], node: str, vmid: Any) -> None:
    """未显式指定连接时，按源虚拟机/模板所在位置定位主机。

    这类接口的路径里没有 node/vmid，挂不上路由级依赖，只能手工解析。不解析的话
    克隆请求会被发到「当前连接」上：PVE 拿到别的节点名只会回一句
    ``hostname lookup 'xxx' failed``，很难看出其实是选错了主机。
    """
    if requested_connection() or not node or vmid is None:
        return
    conn_id = await resolve_vm_connection(node, vmid, await security.visible_owners(user))
    if conn_id:
        set_request_connection(conn_id)


def _op_connection() -> str:
    """本次请求作用的连接 id（记录虚拟机归属时用）。"""
    return requested_connection() or str(store.get_active_connection_id() or "")


async def _await(client: Any, result: Any, timeout: float = 600.0) -> str:
    """Wait for a PVE task to finish; return the UPID.

    A failure here is intentionally surfaced: a broken pipeline step would
    otherwise produce a silently unusable template.
    """
    upid = result if isinstance(result, str) else (result or {}).get("task", "")
    if isinstance(upid, str) and upid.startswith("UPID:"):
        status = await client.wait_for_task(upid, timeout=timeout)
        exit_status = status.get("exitstatus")
        # WARNINGS 也代表任务完成（模板可能已经建好），不能当失败拦下后续步骤
        if not task_exit_ok(exit_status):
            raise ProxmoxError(
                f"任务执行失败（{exit_status or '未知'}），详见任务日志 {upid}",
                status_code=500,
            )
    return upid if isinstance(upid, str) else ""


# ------------------------------------------------------------------ listing
#: 模板元信息（ostype + 磁盘所在存储）的缓存时长。
#:
#: 模板重建（同一 VMID 换系统）是低频操作，5 分钟足够；换来的是每次打开模板页 /
#: 创建向导都不必再逐台读 config。
TEMPLATE_META_TTL = 300.0

#: 读不到 config 时用的空值。``storages`` 必须是空列表而不是 None：前端拿它做
#: 「能不能跨节点克隆」的判定，None 会被当成「未知」而误判成可以。
#: ``rootfs_gb`` 用 None 表示「不知道」（详见 diskspec.root_disk_gb）。
_EMPTY_TEMPLATE_META: Dict[str, Any] = {
    "ostype": "",
    "storages": [],
    "rootfs_gb": None,
    # 模板自带 cloud-init 用户名（如自动制作模板后的 root）：克隆向导的「默认用户名」
    # 据此预填，避免无论什么系统都写死 ubuntu。
    "ciuser": "",
}


def _forget_template_caches() -> None:
    """作废「模板元信息」与「克隆前系统盘容量」两份缓存。

    两份都按 ``(连接, 节点, VMID)`` 记账，而 VMID 是会被回收的：模板重建、
    同号新模板、系统盘扩容之后，旧值若还留着，界面就会按**上一块盘**的容量
    显示（「20G 的模板显示 200G」正是这类陈旧值的典型表现）。模板变更是低频
    操作，整段作废的代价可以忽略。
    """
    pvecache.invalidate("templates:meta:")
    pvecache.invalidate("vms:template-rootfs:")


async def _template_meta(
    client: Any, kind: str, node: str, vmid: int, cid: str
) -> Dict[str, Any]:
    """模板的 ``ostype`` 与**磁盘所在存储**，一次 config 读取。

    为什么要 ostype：不同节点上的模板可以同名而系统不同（两台 PVE 上各有一台
    叫 ``ubuntu24`` 的模板，其中一台其实是 Windows），图标只能靠 PVE 自己认的
    类型兜底。

    为什么要 storages：跨节点克隆的前提是「模板的盘在共享存储上，且目标节点挂
    得到这块存储」。不把存储名带出去，前端就只能把候选锁死在同节点 —— 共享存储
    上的模板因此永远跨不过去（这正是「模板明明在共享存储上，却提示目标节点没有
    模板」的由来）。判定见 :mod:`app.cloneguard`。
    """
    if not node or not vmid:
        return dict(_EMPTY_TEMPLATE_META)

    async def _load() -> Dict[str, Any]:
        cfg = await client.get(f"/nodes/{node}/{kind}/{vmid}/config")
        return {
            "ostype": str((cfg or {}).get("ostype") or ""),
            "storages": cloneguard.config_volume_storages(cfg or {}, kind),
            "ciuser": str((cfg or {}).get("ciuser") or ""),
            # 系统盘容量（GB）：选规格时据此判断「装不装得下」。容器模板是
            # tar 文件、没有系统盘，这里留 None（容器走 min_rootfs_gb）。
            "rootfs_gb": diskspec.root_disk_gb(cfg or {}) if kind == "qemu" else None,
        }

    try:
        value = await pvecache.cached(
            f"templates:meta:{cid}:{kind}:{node}:{vmid}",
            TEMPLATE_META_TTL,
            _load,
        )
    except ProxmoxError:
        # 模板刚好被删 / 节点离线：图标退化成按名称判断，不该让整份列表失败
        return dict(_EMPTY_TEMPLATE_META)
    if not isinstance(value, dict):
        return dict(_EMPTY_TEMPLATE_META)
    storages = value.get("storages")
    rootfs = value.get("rootfs_gb")
    return {
        "ostype": str(value.get("ostype") or ""),
        "storages": [str(s) for s in storages] if isinstance(storages, list) else [],
        "rootfs_gb": int(rootfs) if isinstance(rootfs, int) and rootfs > 0 else None,
        "ciuser": str(value.get("ciuser") or ""),
    }


@router.get("/templates")
async def list_templates(
    guest_type: Optional[str] = Query(
        default=None, pattern="^(qemu|lxc)$",
        description="只列某一类模板：qemu（虚拟机）或 lxc（容器）；不传则两类都返回",
    ),
    include_hidden: bool = Query(
        False,
        description="包含已下线模板（仅 template.manage）；普通用户传了会 403",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> List[Dict[str, Any]]:
    """Cluster-wide templates (VMs and containers), aggregated across every saved PVE host.

    面板支持保存多台 PVE。未显式指定 ``X-PVE-Connection`` 时合并所有连接
    （与 ``/api/vms`` 行为一致），单台 PVE 读取失败只跳过它自己，不让整个
    列表报错；指定了连接就只返回那一台。

    每项都带 ``connection_id`` / ``connection_name``：不同 PVE 上可能有
    相同的节点名与 VMID（例如两边都有 100），前端必须靠它区分归属。
    ``guest_type`` 用来按类型收窄：**虚拟机克隆只该看到虚拟机模板**（容器模板
    克隆出来的是容器，放进虚拟机的克隆源里选了必然失败），模板页则两类都要。
    """
    include_hidden = _check_include_hidden(user, include_hidden)
    requested = requested_connection()
    if requested:
        # 指定了连接：只查那一台，但仍要带上它的名称/ID，前端据此区分归属
        profile = next(
            (p for p in store.get_connections() if str(p.get("id") or "") == requested),
            None,
        )
        targets: List[Any] = [(profile, get_client())]
    else:
        targets = collection_targets()

    # 与 /lxc 同一取舍：连接之间彼此无关，串行等 C 个 RTT 没有意义。
    resources_list = await parallel(
        (client.cluster_resources("vm") for _profile, client in targets),
        limit=max(len(targets), 1),
    )

    output: List[Dict[str, Any]] = []
    failure: Optional[ProxmoxError] = None
    # 待补 ostype 的条目：(行, client, kind, node, vmid, connection_id)
    lookups: List[Tuple[Dict[str, Any], Any, str, str, int, str]] = []

    for (profile, client), resources in zip(targets, resources_list):
        if isinstance(resources, BaseException):
            if isinstance(resources, ProxmoxError):
                failure = failure or resources
            continue

        # profile 缺失时退回本次请求指定的连接 id，与记录归属用的 ref 前缀保持一致
        cid = str(profile.get("id") or "") if profile else str(requested_connection() or "")
        label = connection_label(profile) if profile else ""
        for vm in resources or []:
            # 模板有两种：虚拟机模板（qemu）与容器模板（lxc）。PVE 的
            # /cluster/resources 对两者都给 ``template=1``，但这里原本只放行
            # qemu —— 实测本机 110 / 111 两台容器都是模板，界面上却看不到。
            kind = vm.get("type")
            if kind not in ("qemu", "lxc"):
                continue
            if guest_type and kind != guest_type:
                continue
            if pve_flag(vm.get("template", 0)) != 1:
                continue
            row = {
                "node": vm.get("node"),
                "vmid": vm.get("vmid"),
                "name": vm.get("name") or f"Template {vm.get('vmid')}",
                "status": vm.get("status", "stopped"),
                "template": True,
                # 前端据此区分克隆 / 删除该走哪套接口（qemu 与 lxc 的参数不同）。
                # 必须是这台机器自己的类型 kind，不是上面那个查询参数 ——
                # 写成 guest_type 的话，不传参数时整份列表的类型都会是 None。
                "guest_type": kind,
                "maxcpu": vm.get("maxcpu"),
                "maxmem": vm.get("maxmem"),
                "maxdisk": vm.get("maxdisk"),
                "disk": vm.get("disk"),
                "tags": vm.get("tags") or "",
                "uptime": vm.get("uptime"),
                "pool": vm.get("pool"),
                "connection_id": cid,
                "connection_name": label,
                # 下面并发读 config 补齐；读不到就是空串 / 空列表。
                # storages 是模板磁盘所在的存储名：前端据此判断「目标节点挂得到
                # 这块共享存储吗」，决定要不要放进跨节点克隆的候选。
                "ostype": "",
                "storages": [],
                "ciuser": "",
                # 系统盘容量（GB）：前端选规格时用它判断装不装得下；
                # 下面读 config 时补准，读不到就按 maxdisk（字节）兜底。
                "rootfs_gb": None,
            }
            output.append(row)
            lookups.append(
                (
                    row,
                    client,
                    kind,
                    str(vm.get("node") or ""),
                    int(vm.get("vmid") or 0),
                    cid,
                )
            )

    if lookups:
        # 模板数量通常是几张到几十张，逐个串行读 config 会让模板页多等几百毫秒；
        # parallel 限流 8，失败的那一项返回异常对象（下面当空值处理）。
        metas = await parallel(
            (
                _template_meta(client, kind, node, vmid, cid)
                for _row, client, kind, node, vmid, cid in lookups
            ),
            limit=8,
        )
        for (row, *_rest), value in zip(lookups, metas):
            if not isinstance(value, dict):
                continue
            row["ostype"] = str(value.get("ostype") or "")
            row["ciuser"] = str(value.get("ciuser") or "")
            storages = value.get("storages")
            row["storages"] = (
                [str(s) for s in storages] if isinstance(storages, list) else []
            )
            # config 里没有 size= 的存储（如部分 LVM）退回 maxdisk；
            # 两处都读不到就保持 None —— 前端按「未知」处理，不做拦截。
            row["rootfs_gb"] = value.get("rootfs_gb") or diskspec.root_disk_gb(
                {}, row.get("maxdisk")
            )

    if not output and failure is not None:
        _raise(failure)

    output.sort(key=lambda t: (str(t.get("connection_name") or ""), t.get("vmid") or 0))
    return await _apply_visibility(output, user, include_hidden)


# --------------------------------------------------- 快速部署默认镜像（面板侧）
@router.get("/templates/featured")
async def list_featured_templates(
    kind: str = Query(
        default=quick_templates.KIND_QEMU,
        pattern="^(qemu|lxc)$",
        description="qemu = 虚拟机模板；lxc = 容器系统模板（vztmpl 文件）",
    ),
    include_hidden: bool = Query(
        False,
        description="包含已下线模板（仅 template.manage）；普通用户传了会 403",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> Dict[str, Any]:
    """快速部署首屏要显示的镜像集合。

    与 ``/templates`` 的差别：那边是 PVE 里的全部模板，这边只是管理员在
    系统模板页勾选的子集。配置为空 = 没配过，前端按现有规则自动显示；
    不要把它理解成「一个都不显示」。

    已下线模板不再出现在普通用户的推荐里；管理员传 ``include_hidden`` 后
    仍能拿到，条目上带 ``hidden=true``，供前端显示「已下线」提示。

    返回条目里的 ``key`` 是镜像聚合键；身份是 ``connection_id + node + vmid``
    （qemu）或 ``connection_id + node + volid``（lxc）。读取只需要
    ``template.view``：普通用户本来就能看到模板。
    """
    include_hidden = _check_include_hidden(user, include_hidden)
    entries = await quick_templates.get_featured(kind)
    return {
        "templates": await _apply_visibility(entries, user, include_hidden, kind)
    }


@router.put("/templates/featured")
async def put_featured_templates(
    payload: FeaturedTemplatesIn,
    request: Request,
    kind: str = Query(
        default=quick_templates.KIND_QEMU,
        pattern="^(qemu|lxc)$",
        description="qemu = 虚拟机模板；lxc = 容器系统模板（vztmpl 文件）",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """整份替换快速部署默认镜像。

    用整份替换而不是逐条开关：模板页一次勾选会同时影响同一镜像的多个节点副本，
    逐条请求很容易出现「只加上了本节点那一份」的半套状态。坏条目逐条丢弃，
    模板暂时不可用不会让整次保存失败 —— 否则一次 PVE 抖动就保存不了。

    只影响「快速部署显示哪些卡」，不改变模板本身的任何属性，也不写回 PVE。
    qemu 与 lxc 各存一份，互不覆盖；默认 kind=qemu 兼容旧调用方。
    """
    saved = await quick_templates.save_featured(payload.templates, kind)
    await security.audit(
        request,
        user,
        "template.featured",
        f"quick-deploy:{kind}",
        "success",
        {
            "kind": kind,
            "count": len(saved),
            "names": [item.get("name") for item in saved[:8]],
        },
    )
    return {"templates": saved}


# ------------------------------------------------------ 模板上下架（可见性）
@router.get("/templates/visibility")
async def list_template_visibility(
    guest_type: Optional[str] = Query(
        default=None, pattern="^(qemu|lxc)$",
        description="只看某一类；不传则两类都返回",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """已下线模板清单（含 PVE 里已删除的失效条目）。

    模板页用它标记「已下线」并做失效清理；普通用户没有 ``template.manage``，
    看不到这份清单。
    """
    entries = await template_visibility.list_entries(guest_type)
    return {"templates": entries}


@router.put("/templates/visibility")
async def put_template_visibility(
    payload: TemplateVisibilityUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """批量上线 / 下线模板。

    只改面板侧的可见性：不删除 PVE 模板、不改模板配置、不影响已创建的机器。
    ``hidden=false`` 是「上线」，实现上是删除记录；表里只保留已下线条目。
    """
    saved = await template_visibility.set_entries(
        payload.templates,
        reason=payload.reason,
        updated_by=str(user.get("username") or ""),
    )
    offline = [item for item in payload.templates if item.hidden]
    online = [item for item in payload.templates if not item.hidden]
    await security.audit(
        request,
        user,
        "template.visibility",
        target="template-visibility",
        result="success",
        detail={
            "offline": len(offline),
            "online": len(online),
            "names": [item.name for item in offline[:8]],
            "reason": payload.reason,
        },
    )
    return {"templates": saved}


#: 容器系统模板的缓存时长（秒）。模板文件是人工上传的低频对象，60 秒足够；
#: 换来的是「重复打开新建容器向导」不再每次扫盘。
VZTMPL_TTL = 60.0

#: 镜像（iso / import）列表的缓存时长。与 vztmpl 同一取舍，但镜像在「新建虚拟机
#: 向导」的每次打开时都要扫，30 秒足够；上传路径会主动作废（见 storages.upload）。
IMAGES_TTL = 30.0


@router.get("/templates/vztmpl")
async def list_ct_system_templates(
    fresh: bool = Query(False, description="绕过 60 秒缓存，立刻重新扫描存储"),
    include_hidden: bool = Query(
        False,
        description="包含已下线模板（仅 template.manage）；普通用户传了会 403",
    ),
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> List[Dict[str, Any]]:
    """所有节点上可用的**容器系统模板**（``vztmpl``），跨连接聚合。

    必须和 ``/templates`` 分清 —— PVE 里「模板」这个词指两种完全不同的东西，
    混在一起就正是模板页「容器模板」显示 0 的原因：

    * ``/templates``        —— **被转成模板的机器**（``pct template`` / ``template=1``）。
      有 VMID、能开机、能克隆，是「一台预配好的机器」。
    * ``/templates/vztmpl`` —— **存储里的系统模板文件**（``*.tar.zst``）。
      没有 VMID，只是一个文件，用来**新建**容器时选操作系统。

    两者在界面上都该叫「容器模板」，但一个用来克隆、一个用来新建。页面此前只统计
    前者，于是「我明明有 2 个容器模板」看到的是 0 —— 那 2 个是文件，不是机器。

    单台连接读失败只跳过它自己（与 ``/templates`` 一致）；单个存储读失败同样跳过，
    因为一个存储上的模板读不到不该让整页空掉。

    **同一个卷只出一条**。共享存储（CephFS / NFS 这类）从每个节点看都是同一份内容，
    逐个节点列出来就是同一个模板重复 N 遍、只有节点名不同（cephfs 上的 centos-9
    因此在界面上出现了 3 次）。节点本地存储则相反：``local`` 上同名的两个文件是
    **两份不同的文件**，必须都保留 —— 所以「卷的标识里要不要带节点」取决于这个
    存储是不是共享的，这也是这里必须读 ``shared`` 字段的原因。
    """
    include_hidden = _check_include_hidden(user, include_hidden)
    targets: List[Any] = collection_targets()
    # 结果只按连接集合分档（这个接口不按用户 / 作用域过滤，口径是「全平台」），
    # 连接增删会直接改变 key，不会拿旧连接的模板糊弄人。
    ids = ",".join(
        sorted(str((profile or {}).get("id") or "-") for profile, _client in targets)
    )

    async def _factory() -> List[Dict[str, Any]]:
        # targets 直接传下去：再调一次 all_connection_clients() 会多打一次
        # 同步 DB 读（连接配置），而它本来就是这次请求已经算好的东西。
        return await _scan_vztmpl(targets, fresh=fresh is True)

    cached = await pvecache.cached(
        f"templates:vztmpl:{ids or '-'}", VZTMPL_TTL, _factory, fresh=fresh
    )
    # 缓存对象被所有用户共享：必须逐条复制再写 hidden，否则管理员看到的
    # 标记会留在缓存里，被下一个普通用户的请求读到。
    rows = [dict(item) for item in cached]
    return await _apply_visibility(rows, user, include_hidden, quick_templates.KIND_LXC)


async def _scan_vztmpl(
    targets: List[Any], *, fresh: bool = False
) -> List[Dict[str, Any]]:
    """真正扫描 ``vztmpl`` 的那一段（进缓存的是它的返回值）。

    并发结构（原先是「连接 → 节点 → 存储」三层串行，1–5 秒很常见）：

    1. 各连接的节点清单并发；
    2. 各节点（连接, 节点）的存储清单并发；
    3. 各 ``vztmpl`` 存储的内容扫描并发，上限 6 —— 目录扫描是重 IO，
       压太满会把「慢」换成 PVE 侧的 429 / 超时。

    共享存储只扫一个节点：其余节点登记为**备选**，首选节点读失败再依次试，
    「读失败不登记已扫过」的语义因此保留。
    """
    # 1) 节点清单
    node_lists = await parallel(
        [client.nodes() for _profile, client in targets],
        limit=max(1, len(targets)),
    )
    entries: List[Tuple[str, str, Any, str]] = []
    for (profile, client), nodes in zip(targets, node_lists):
        if isinstance(nodes, BaseException):
            continue
        # 与 /templates 同一套取值：profile 缺失时退回本次请求指定的连接 id
        cid = str(profile.get("id") or "") if profile else str(requested_connection() or "")
        label = connection_label(profile) if profile else ""
        for entry in nodes or []:
            node = str(entry.get("node") or "")
            if not node:
                continue
            entries.append((cid, label, client, node))

    # 2) 存储清单
    storage_lists = await parallel(
        [client.storages(node) for _cid, _label, client, node in entries],
        limit=8,
    )

    # 3) 候选扫描项：``(连接, 展示名, 客户端, 存储名, 是否共享, [候选节点...])``
    scans: List[List[Any]] = []
    index: Dict[Tuple[str, str], int] = {}
    for (cid, label, client, node), storages in zip(entries, storage_lists):
        if isinstance(storages, BaseException):
            continue
        for storage in storages or []:
            name = str(storage.get("storage") or "")
            # 只扫**内容类型含 vztmpl** 的存储：别的存储上不可能有容器模板，
            # 逐个去问一次纯属浪费（一个节点上通常只有一两个这样的池）
            if not name or "vztmpl" not in str(storage.get("content") or "").split(","):
                continue
            shared = pve_flag(storage.get("shared", 0)) == 1
            if shared:
                found = index.get((cid, name))
                if found is not None:
                    scans[found][5].append(node)
                    continue
                index[(cid, name)] = len(scans)
            scans.append([cid, label, client, name, shared, [node]])

    async def _one(scan: List[Any]) -> Any:
        cid, _label, client, name, _shared, nodes_to_try = scan
        for node in nodes_to_try:
            key = f"templates:vztmpl:{cid}:{node}:{name}"

            async def _load(_client: Any = client, _node: str = node, _name: str = name) -> Any:
                return await _client.storage_content(_node, _name, content="vztmpl")

            try:
                # 逐存储缓存：同一池在 60 秒内只扫一次，且失败不写缓存。
                # ``fresh`` 必须一路透传到这里：外层缓存作废后，下载/上传任务
                # 期间的一次普通轮询会把旧的逐存储结果重新写回缓存，
                # 只跳过外层的话 fresh=1 拿到的仍是旧列表（新模板不显示）。
                return (
                    node,
                    await pvecache.cached(key, VZTMPL_TTL, _load, fresh=fresh),
                )
            except ProxmoxError:
                # 读失败换下一个节点（共享存储的备选节点）
                continue
        return None

    results = await parallel([_one(scan) for scan in scans], limit=6)

    output: List[Dict[str, Any]] = []
    #: 已经列过的卷。键的形状随存储是否共享而变，见下面 shared 那段注释。
    seen: set = set()
    for scan, result in zip(scans, results):
        cid, label, _client, name, shared, _nodes = scan
        if isinstance(result, BaseException):
            raise result
        if result is None:
            continue
        node, items = result
        for item in items or []:
            volid = str(item.get("volid") or "")
            # 共享存储：同一个 volid 从哪个节点看都是同一份，按 volid 去重
            # 本地存储：volid 相同也只是「同名」，是两份文件，键里带上节点
            key = (cid, volid) if shared else (cid, node, volid)
            if key in seen:
                continue
            seen.add(key)
            output.append(
                {
                    "node": node,
                    "storage": name,
                    "volid": volid,
                    "name": volid.split("/")[-1] if "/" in volid else volid,
                    "size": item.get("size"),
                    # 解包后大约要多大根盘（估算）：前端据此提示「该模板建议
                    # 至少 N G」，避免把 rootfs 填到解包都装不下。
                    "min_rootfs_gb": diskspec.estimate_rootfs_gb(item.get("size")),
                    "ctime": item.get("ctime"),
                    # 共享存储上的模板在集群任何节点都能用，界面据此
                    # 显示「共享」而不是其中一个节点名（见前端卡片）
                    "shared": shared,
                    "connection_id": cid,
                    "connection_name": label,
                }
            )

    output.sort(
        key=lambda i: (str(i.get("connection_name") or ""), str(i.get("name") or ""))
    )
    return output


@router.get("/templates/images", dependencies=[Depends(bind_node_connection)])
async def list_cloud_images(
    node: str,
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> List[Dict[str, Any]]:
    """Cloud images (.img/.qcow2/.raw) available on a node's storages.

    Scans both the ``import`` and the ``iso`` content of each storage, because
    the same extension is treated differently in each: ``import`` is where
    Proxmox actually accepts disk images, while ``iso`` only lists what
    Proxmox counts as an ISO.
    """
    client = get_client()
    try:
        storages = await client.storages(node)
    except ProxmoxError as exc:
        _raise(exc)

    # 待扫描项：每个 (存储, 内容类型) 一次 ``storage_content``。串行时
    # 3 个存储 × 2 种内容 = 6 个往返，而这是「新建虚拟机向导」的必经一步。
    plans: List[Tuple[str, str]] = []
    for storage in storages or []:
        name = str(storage.get("storage") or "")
        if not name:
            continue
        supported = {
            part.strip() for part in str(storage.get("content") or "").split(",")
        }
        for content in CLOUD_IMAGE_CONTENTS:
            if content in supported:
                plans.append((name, content))

    cid = requested_connection() or "default"

    async def _scan(name: str, content: str) -> Any:
        async def _load() -> Any:
            return await client.storage_content(node, name, content=content)

        try:
            # 逐存储缓存：镜像文件是人工上传的低频对象，30 秒里重复扫盘没有意义
            return await pvecache.cached(
                f"templates:images:{cid}:{node}:{name}:{content}",
                IMAGES_TTL,
                _load,
            )
        except ProxmoxError:
            # 单个存储读不到（未挂载 / 权限不足）就跳过它：让整份列表变空
            # 会显示成「未找到镜像」，比直接报错更难查。
            return None

    results = await parallel(
        [_scan(name, content) for name, content in plans], limit=6
    )

    images: List[Dict[str, Any]] = []
    # 导入目录是所有人共用的一格：不清洗就相当于把别人上传的文件名（以及「这台
    # 面板上有谁在传什么镜像」）列给每个用户看。真正的写入口由
    # ``guestguard.require_storage_volume`` 挡住，这里只是不再列出别人的文件。
    scope = await security.visible_owners(user)
    import_owners: Optional[Dict[str, str]] = None
    for (name, content), items in zip(plans, results):
        if isinstance(items, BaseException) or items is None:
            continue
        for item in items or []:
            volid = str(item.get("volid") or "")
            if not volid.lower().endswith(CLOUD_IMAGE_EXT):
                continue
            volume = volid.split(":", 1)[-1] if ":" in volid else volid
            if (
                scope is not None
                and not security.is_region_admin(user)
                and (content == "import" or volume.startswith("import/"))
            ):
                if import_owners is None:
                    import_owners = await ownership.owners_map(ownership.KIND_IMPORT)
                ref = ownership.import_ref(
                    guestguard.call_connection(), name, volume
                )
                if not ownership.sees(scope, import_owners.get(ref)):
                    continue
            images.append(
                {
                    "volid": volid,
                    "storage": name,
                    "name": volid.rsplit("/", 1)[-1],
                    "size": item.get("size"),
                    "format": item.get("format", ""),
                    # 标出来源目录：import 与 iso 是两回事，出了问题能一眼
                    # 看出该去哪个目录找这个文件。
                    "content": content,
                    # 扩展名不在 PVE 的解析清单里（典型：Ubuntu 官方的 *.img，
                    # 实际是 qcow2）。这样的文件导入后盘可能是坏的，界面据此
                    # 在选中时给一句提示，别等开不了机再回来查。
                    "import_risk": vmconfig.image_format_may_be_misread(volid),
                }
            )
    return images


# -------------------------------------------------- pipeline: auto build job
@router.post("/templates/auto-build")
async def start_template_auto_build(
    payload: TemplateAutoBuild,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """提交自动制作模板作业，立即返回作业（后台执行）。"""
    payload.name = _require_template_name(payload.name, payload.vmid)
    if not payload.url.strip() and not payload.image.strip():
        raise HTTPException(status_code=400, detail="请选择已有镜像文件，或填写镜像下载地址")
    if payload.url.strip() and not payload.image.strip():
        security.require_user_permission(user, "storage.manage")
    await bind_node_connection(payload.node)
    connection_id = _op_connection()
    security.ensure_region_allowed(user, connection_id)
    # 已有镜像卷必须是他有权当源使用的（别人的磁盘卷 / import 镜像不行）
    if payload.image.strip():
        await guestguard.require_storage_volume(user, payload.node, payload.image.strip())
    # 规格与台数额度：模板同样是一台新机器
    await quota.enforce_for_create(user, request, "vm")
    await quota.enforce_create(
        user,
        request,
        "vm",
        spec={"cores": payload.cores, "memory_mb": payload.memory, "disk_gb": payload.disk_size},
    )
    try:
        job = await templatebuild.start_build(
            owner=str(user.get("username") or ""),
            connection=connection_id,
            node=payload.node,
            name=payload.name,
            storage=payload.storage,
            image_storage=payload.image_storage,
            image_url=payload.url,
            image=payload.image,
            vmid=payload.vmid,
            vmid_auto=payload.vmid_auto,
            disk_size=payload.disk_size,
            cores=payload.cores,
            memory=payload.memory,
            ostype=payload.ostype,
            cpu_type=payload.cpu_type,
            balloon=payload.balloon,
            bridge=payload.bridge,
            ci_user=payload.ci_user,
            ssh_keys=payload.ssh_keys,
            tags=payload.tags,
            description=payload.description,
            delete_image=payload.delete_image,
            owner_scope=security.visible_owner(user),
        )
    except templatebuild.TemplateBuildError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await security.audit(
        request,
        user,
        "template.build",
        target=f"{payload.node}/{payload.name}",
        detail=(
            f"已提交后台作业 {job.id}：{payload.image or payload.url} → "
            f"{payload.storage}（镜像存储 {payload.image_storage or payload.storage}）"
        ),
    )
    return {"job": job.public()}


@router.get("/templates/auto-build-jobs")
async def list_template_auto_build_jobs(
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> Dict[str, Any]:
    """自动制作模板作业列表：管理员看全部，其他人只看自己提交的。"""
    is_admin = security.is_admin(user)
    username = str(user.get("username") or "")
    return {
        "jobs": [
            job.public()
            for job in templatebuild.list_jobs()
            if is_admin or job.owner == username
        ]
    }


@router.get("/templates/auto-build-jobs/{job_id}")
async def get_template_auto_build_job(
    job_id: str,
    user: Dict[str, Any] = Depends(security.require_permission("template.view")),
) -> Dict[str, Any]:
    """单个作业详情。"""
    job = templatebuild.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    is_admin = security.is_admin(user)
    username = str(user.get("username") or "")
    if not is_admin and job.owner != username:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    return {"job": job.public()}


@router.post("/templates/auto-build-jobs/{job_id}/cancel")
async def cancel_template_auto_build_job(
    job_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """停止正在制作的模板作业，并清理临时虚拟机 / 下载的镜像。"""
    job = templatebuild.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    is_admin = security.is_admin(user)
    username = str(user.get("username") or "")
    if not is_admin and job.owner != username:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    if job.status != "running":
        raise HTTPException(status_code=409, detail="作业已结束")
    await templatebuild.cancel_build(job_id)
    await security.audit(
        request,
        user,
        "template.build.stop",
        target=f"{job.node}/{job.vmid or job.name}",
        detail=f"已请求停止模板制作作业 {job.id}",
    )
    return {"job": job.public(), "stopping": True}


# ------------------------------------------------------ pipeline: from image
@router.post("/templates/from-image")
async def build_template_from_image(
    payload: TemplateFromImage,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
) -> Dict[str, Any]:
    """Build a cloud-init template from a cloud image, step by step."""
    payload.name = _require_template_name(payload.name, payload.vmid)
    # ``node`` 在请求体里，路由级依赖看不到它：不补这一次，请求会固定落到
    # 「当前连接」，在另一套集群的节点上建模板就变成 hostname lookup 失败。
    await bind_node_connection(payload.node)
    # 源镜像是「别人的数据」：``image`` 是请求体里的卷 ID，PVE 会按 ``import-from``
    # 把它整块复制成新盘。只校验 ``template.manage`` 的话，任何普通用户都能把别人的
    # 磁盘卷（或别人上传的 import 镜像）做成自己的模板，再克隆出来读内容。
    await guestguard.require_storage_volume(user, payload.node, payload.image)
    # 建模板也是一台新机器（模板同样计入用量），走同一套额度校验。
    # ``disk_size`` 可能为空 —— 那样磁盘由镜像自身决定，这一项就不查。
    await quota.enforce_create(
        user,
        request,
        "vm",
        spec={
            "cores": payload.cores,
            "memory_mb": payload.memory,
            "disk_gb": payload.disk_size,
        },
    )
    client = get_client()

    # --- reserve a VMID ------------------------------------------------
    vmid = payload.vmid
    if not vmid:
        try:
            vmid = await client.nextid()
        except ProxmoxError as exc:
            _raise(exc)

    steps: List[Dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        steps.append({"step": name, "ok": ok, "detail": detail})

    # --- 0. 镜像格式预检 -----------------------------------------------
    # 不阻断（真有 raw 的 .img），但必须在结果里留一条：这条流水线在格式判错时
    # 整条都是「成功」的，故障要等有人开机才暴露，届时已经找不到原因了。
    if vmconfig.image_format_may_be_misread(payload.image):
        record(
            "镜像格式预检",
            False,
            f"{payload.image} 的扩展名不在 PVE 会解析的清单内"
            f"（{'/'.join(CLOUD_IMAGE_SAFE_EXT)}），PVE 会按裸盘整块复制。"
            "若这个文件实际是 qcow2（Ubuntu 官方 *.img 就是），建出来的模板"
            "开机只会停在 “Boot failed: not a bootable disk”。"
            f"请先转成裸盘再导入：qemu-img convert -O raw 源文件 目标.raw 。",
        )

    # --- 1. create the VM: import + boot order + cloud-init in one shot ----
    # 固件与机型要配套算一遍：OVMF 在 i440fx 上不可用（那样建出来的模板直接引导
    # 失败），而默认机型**不写进配置** —— PVE 8 的 API 认 pc、PVE 9 只认 i440fx，
    # 写死哪个都会在另一个版本上被驳回；模板的值还会被每个克隆体继承下去。
    bios, machine = vmconfig.resolve_firmware(
        payload.bios, payload.machine, needs_efi=payload.bios == "ovmf"
    )
    # DNS 先算出来：cloud-init 参数下面随建机请求一起下发，不再单独发一次 config。
    dns = await defaults.effective_dns(payload.nameserver)
    create_config: Dict[str, Any] = {
        "vmid": vmid,
        "name": payload.name,
        "memory": payload.memory,
        "cores": payload.cores,
        # 模板上的气球最低保留量会被每一个克隆继承：不设（或不填）就等于
        # 「整份内存不回收」，克隆出来的机器也就没有可回收的余量。
        **({"balloon": payload.balloon} if payload.balloon is not None else {}),
        "cpu": vmconfig.normalize_cpu_type(payload.cpu_type),
        "ostype": vmconfig.normalize_ostype(payload.ostype),
        "scsihw": vmconfig.normalize_scsihw(payload.scsihw),
        "bios": bios,
        "net0": f"{vmconfig.normalize_net_model(payload.net_model)},bridge={payload.bridge}",
        "agent": 1,
        # 只挂串口，不改 vga：vga=serial0 会让虚拟机失去图形控制台，VNC（面板的
        # 控制台）里就只剩客户机往 ttyS0 写的内容 —— 镜像 cmdline 没有
        # console=ttyS0 时 GRUB 之后就全黑。保留默认图形控制台才能拿到 tty1 登录提示。
        "serial0": "socket",
        "onboot": 1 if payload.start_on_boot else 0,
        "description": payload.description or "由 pvecenter 从 cloud 镜像构建的模板",
        "tags": payload.tags,
        # 磁盘由 PVE 在**配置阶段**直接从 cloud 镜像导入（import-from），
        # 不再走「先建壳机 → qm importdisk」—— 那个端点已被 PVE 9.2 移除
        # （实测 501），继续用它这条流水线会在第二步直接失败。
        "scsi0": f"{payload.storage}:0,import-from={payload.image},discard=on",
        # ---- 启动顺序与 cloud-init：与建机合并成一次请求 ----
        # 早先这几项是建完机再发一次 ``PUT .../config`` 补的：多一次往返、多一个
        # PVE 任务要等（固定 2 秒轮询时最多白等 2 秒），而它们本来就是
        # ``POST /nodes/{node}/qemu`` 接受的参数。合并后模板流水线少一整步。
        "boot": "order=scsi0",
        # cloud-init 盘要带存储前缀（``<存储>:cloudinit``）：它是一块小 qcow2，
        # 只写 ``cloudinit`` 会被 PVE 判为非法卷 ID 而拒绝。落在系统盘同一个存储上。
        "ide2": f"{payload.storage}:cloudinit",
        "ciuser": payload.ci_user or templatebuild.guess_ci_user(payload.image, payload.name),
        "ipconfig0": "ip=dhcp",
    }
    if payload.ci_password:
        create_config["cipassword"] = payload.ci_password
    if payload.ssh_keys:
        create_config["sshkeys"] = vmconfig._encode_ssh_keys(payload.ssh_keys)
    # 未单独填写时套用面板默认 DNS，避免新模板的虚拟机只剩 RA 下发的 DNS
    if dns:
        create_config["nameserver"] = dns
    # 只在显式要 q35 时才写机型（默认机型由 PVE 自己决定，见上面的说明）
    if machine:
        create_config["machine"] = machine

    try:
        # 创建这一步现在包含「把云镜像搬成系统盘」，几十 GB 的镜像可能跑十几分钟，
        # 等待窗口按 30 分钟给（_await 默认 10 分钟会在中途放弃）
        upid = await _await(
            client,
            await client.qemu_create(payload.node, create_config),
            timeout=1800,
        )
        record("创建虚拟机并导入镜像", True, f"VMID {vmid} ← {payload.image}")
        # 保留这一条：cloud-init 与启动顺序确实配置过了，只是随建机一并下发。
        record("配置 cloud-init", True, "随建机请求一并下发")
    except ProxmoxError as exc:
        invalid_name = pve_errors.is_invalid_name(exc.message, str(exc))
        message = (
            guestname.vm_name_error(payload.name, vmid)
            if invalid_name
            else exc.message
        )
        await security.audit(
            request, user, "template.build", target=f"{payload.node}/{vmid}",
            result="failed", detail=f"create: {exc.message}",
        )
        raise HTTPException(
            status_code=400
            if invalid_name
            else (exc.status_code if exc.status_code < 600 else 500),
            detail=f"步骤 1/3 创建虚拟机失败：{message}",
        ) from exc

    # --- 2. grow the disk if requested --------------------------------
    if payload.disk_size:
        try:
            await _await(
                client,
                await client.qemu_resize(
                    payload.node, vmid, "scsi0", f"{payload.disk_size}G"
                ),
            )
            record("扩容磁盘", True, f"{payload.disk_size}G")
        except ProxmoxError as exc:
            # Resizing can legitimately fail when the image is already larger;
            # that is not fatal for the template.
            record("扩容磁盘", False, exc.message)

    # --- 3. freeze as a template --------------------------------------
    try:
        await _await(client, await client.qemu_to_template(payload.node, vmid))
        record("转换为模板", True)
    except ProxmoxError as exc:
        await security.audit(
            request, user, "template.build", target=f"{payload.node}/{vmid}",
            result="failed", detail=f"template: {exc.message}",
        )
        raise HTTPException(
            status_code=500,
            detail=f"步骤 3/3 转换为模板失败：{exc.message}（虚拟机 {vmid} 已保留，可手动处理）",
        ) from exc

    await security.audit(
        request, user, "template.build", target=f"{payload.node}/{vmid}",
        detail={"image": payload.image, "name": payload.name},
    )
    # 新模板的 ostype / 存储 / 系统盘容量都是刚读过的旧值（同号重建时尤其明显）：
    # 不清这份缓存，界面会在 5 分钟内继续按上一块盘的容量显示。
    _forget_template_caches()

    return {
        "vmid": vmid,
        "node": payload.node,
        "name": payload.name,
        "success": True,
        "steps": steps,
    }


# --------------------------------------------------------- convert existing
@router.post("/templates/from-vm")
async def convert_vm_to_template(
    payload: TemplateFromVm,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.manage")),
    # 这条路径会强制关机（payload.shutdown）：除了「能管模板」，还要「能关机」。
    _power: Dict[str, Any] = Depends(security.require_permission("vm.power")),
) -> Dict[str, Any]:
    """Convert an existing VM into a template, optionally shutting it down."""
    await _bind_source_connection(user, payload.node, payload.vmid)
    # 对象级鉴权：源必须是自己的机器，且**必须是严格判定**。宽松版
    # （require_guest_object_if_owned）对「无归属」的存量机放行，等于把面板外创建 /
    # 历史遗留的机器全部变成可关机、可转模板的公共资源。
    await guestguard.require_guest_object(
        user, payload.node, payload.vmid, ownership.KIND_VM
    )
    client = get_client()

    try:
        status = await client.qemu_status(payload.node, payload.vmid)
    except ProxmoxError as exc:
        _raise(exc)

    steps: List[Dict[str, Any]] = []

    if status.get("status") == "running":
        if not payload.shutdown:
            raise HTTPException(
                status_code=409,
                detail="虚拟机正在运行，请先关机或启用自动关机选项",
            )
        try:
            upid = await _await(
                client,
                await client.qemu_power(
                    payload.node, payload.vmid, "shutdown",
                    timeout=payload.shutdown_timeout,
                ),
                timeout=payload.shutdown_timeout + 30,
            )
            steps.append({"step": "关闭虚拟机", "ok": True, "detail": upid})
        except ProxmoxError as exc:
            # Fall back to a hard stop so the conversion can proceed.
            try:
                await _await(
                    client,
                    await client.qemu_power(payload.node, payload.vmid, "stop"),
                )
                steps.append(
                    {"step": "关闭虚拟机", "ok": True, "detail": "优雅关机超时，已强制停止"}
                )
            except ProxmoxError as stop_exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"无法关闭虚拟机：{stop_exc.message}",
                ) from stop_exc

    try:
        upid = await _await(client, await client.qemu_to_template(payload.node, payload.vmid))
        steps.append({"step": "转换为模板", "ok": True, "detail": upid})
    except ProxmoxError as exc:
        await security.audit(
            request, user, "template.convert", target=f"{payload.node}/{payload.vmid}",
            result="failed", detail=exc.message,
        )
        raise HTTPException(status_code=500, detail=f"转换失败：{exc.message}") from exc

    await security.audit(
        request, user, "template.convert", target=f"{payload.node}/{payload.vmid}"
    )
    # 转换前这台机器不是模板，元信息缓存里可能还是一份空值 / 旧盘容量
    _forget_template_caches()

    return {
        "vmid": payload.vmid,
        "node": payload.node,
        "success": True,
        "steps": steps,
        "task": upid,
    }


# ------------------------------------------------------------------ cloning
@router.post("/templates/clone")
async def clone_template(
    payload: TemplateClone,
    request: Request,
    user: Dict[str, Any] = Depends(security.require_permission("template.clone")),
) -> Dict[str, Any]:
    """Deploy a new VM from a template with cloud-init personalisation."""
    payload.name = _require_template_name(payload.name, payload.newid)
    await _bind_source_connection(user, payload.source_node, payload.source_vmid)
    # 已下线模板：普通用户直接调接口也不能克隆；管理员不受限制。
    if not template_visibility.can_bypass(user) and await template_visibility.is_hidden(
        connection_id=_op_connection(),
        node=payload.source_node,
        vmid=payload.source_vmid,
    ):
        raise HTTPException(status_code=403, detail="该模板已下线，暂不可用")
    # 源标识来自请求体，路由级依赖帮不上忙。模板是共享资源（多数没有归属记录），
    # 所以只拦「明确属于别人的源」—— 否则普通用户部署公共模板会被打成 404。
    await guestguard.require_guest_object_if_owned(
        user, payload.source_node, payload.source_vmid, ownership.KIND_VM
    )
    # 从模板部署同样是「新增一台虚拟机」，额度必须跟着算。
    # 规格照抄模板，模板本身在读数里（模板计入用量，这里取的是它的分配值）。
    await quota.enforce_create(
        user,
        request,
        "vm",
        spec={"cores": payload.cores, "memory_mb": payload.memory},
        source=(payload.source_node, payload.source_vmid),
    )
    client = get_client()

    newid = payload.newid
    if not newid:
        try:
            newid = await client.nextid()
        except ProxmoxError as exc:
            _raise(exc)

    target_node = payload.target_node or payload.source_node

    # 跨节点克隆的前提是「模板盘在共享存储上、且目标节点挂得到」。不先查这一步，
    # PVE 会在后台任务里失败，用户只能看到一句 clone failed（见 cloneguard）。
    try:
        await cloneguard.ensure_cross_node_clone(
            client,
            kind="qemu",
            source_node=payload.source_node,
            vmid=payload.source_vmid,
            target_node=payload.target_node,
            connection_id=guestguard.call_connection(),
        )
    except ProxmoxError as exc:
        _raise(exc)

    try:
        upid = await _await(
            client,
            await client.qemu_clone(
                payload.source_node,
                payload.source_vmid,
                newid=newid,
                name=payload.name,
                full=payload.full,
                target_storage=payload.storage,
                target_node=payload.target_node,
                description=payload.description,
            ),
            timeout=1800,
        )
    except ProxmoxError as exc:
        # VMID 冲突要单独说明（每台 PVE 的 VMID 独立），其余情况才提链接克隆
        raw_message = exc.message
        exc.message = explain_clone_error(exc.message, payload.full)
        await security.audit(
            request, user, "template.clone",
            target=f"{payload.source_node}/{payload.source_vmid} -> {newid}",
            result="failed", detail=exc.message,
        )
        if pve_errors.is_invalid_name(raw_message, exc.message):
            raise HTTPException(
                status_code=400,
                detail=guestname.vm_name_error(payload.name, newid),
            ) from exc
        _raise(exc)

    # Apply per-instance settings after the clone has settled.
    overrides: Dict[str, Any] = {}
    if payload.memory:
        overrides["memory"] = payload.memory
    if payload.cores:
        overrides["cores"] = payload.cores
    # 内存气球：模板自带的值（或 PVE 默认的「整份内存」）不该绑死克隆体。
    # 只跳过 None —— 0 是有效值（显式关掉气球驱动）。
    if payload.balloon is not None:
        overrides["balloon"] = payload.balloon
    # 机型：模板带的是**默认机型的旧写法**（面板早期写成 pc）时删掉它 —— 模板上的
    # 值会被每一个克隆体继承，而 PVE 8 与 PVE 9 对默认机型的叫法不同（pc /
    # i440fx），留着它新机器就带着一个目标 PVE 不认的机型。模板自带 q35（Win11
    # 模板）时不动。判断与其它克隆入口共用，见 vmconfig.clone_machine_overrides。
    try:
        source_config = await client.qemu_config(target_node, newid) or {}
    except ProxmoxError:
        source_config = {}
    overrides.update(vmconfig.clone_machine_overrides(source_config))
    overrides.update(
        vmconfig.build_cloudinit_for_clone(
            ci_user=payload.ci_user,
            ci_password=payload.ci_password,
            ssh_keys=payload.ssh_keys,
            ip_config=payload.ip_config,
            # 未单独填写时套用面板默认 DNS：模板机走 DHCP，客户机很容易只剩
            # 路由器 RA 下发的 DNS，一旦不可达就彻底解析不了域名。
            nameserver=await defaults.effective_dns(payload.nameserver),
        )
    )

    if overrides:
        try:
            await client.qemu_set_config(target_node, newid, overrides)
        except ProxmoxError as exc:
            raise HTTPException(
                status_code=207,
                detail=(
                    f"虚拟机 {newid} 已从模板克隆，但应用 cloud-init 配置失败：{exc.message}"
                ),
            ) from exc

    # 改完 cloud-init 配置要重新生成 config drive，否则克隆体开机读到的仍是模板
    # 留下的旧 IP / 旧口令（PVE 的 PUT config 不会顺手刷新那块 U 盘）。
    if vmconfig.has_cloudinit_drive(source_config):
        await vmconfig.regen_cloudinit_drive(client, target_node, newid)

    start_task = ""
    if payload.start:
        try:
            result = await client.qemu_power(target_node, newid, "start")
            start_task = result if isinstance(result, str) else (result or {}).get("task", "")
        except ProxmoxError as exc:
            raise HTTPException(
                status_code=207,
                detail=f"虚拟机 {newid} 已创建，但开机失败：{exc.message}",
            ) from exc

    await security.audit(
        request, user, "template.clone",
        target=f"{payload.source_node}/{payload.source_vmid} -> {target_node}/{newid}",
        detail={"name": payload.name},
    )

    # 记录归属：虚拟机列表对普通用户按归属过滤，漏记会让「自己刚建好的机器」
    # 在列表里查无此机。
    await ownership.claim(
        ownership.KIND_VM,
        ownership.vm_ref(_op_connection(), target_node, newid),
        str(user.get("username") or ""),
    )

    # 回收号上的旧 ostype 缓存要清：同号新机器的系统可能完全不同
    guestostype.forget(_op_connection(), target_node, "qemu", newid)

    # 关联来源模板：模板克隆的来源就是这张模板本身，列表据此显示它的系统
    await set_template(
        _op_connection(),
        target_node,
        newid,
        await guest_created.source_template_of(
            client, _op_connection(), payload.source_node, payload.source_vmid, "qemu"
        ),
        by=str(user.get("username") or ""),
    )

    return {
        "vmid": newid,
        "node": target_node,
        "task": upid,
        "start_task": start_task,
        "name": payload.name,
        "success": True,
    }
