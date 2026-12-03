"""对象级鉴权：判断「这条请求能不能对**这一台**客户机做」。

为什么需要单独一层
------------------
权限点（``vm.console`` / ``vm.backup`` / ``vm.reinstall`` …）回答的是「这类操作
允不允许做」，**不回答**「这台机器是不是你的」。两者缺一不可：

* 只有权限点 → 任何拿到该权限的普通用户，把 ``vmid`` 换成别人的号段就能接管
  别人的机器（控制台、重装、整盘导出都是这条路径）；
* 只有归属校验 → 普通用户只要名下有机器，就能做管理员级操作。

以前这套判断长在 ``routers/vms.py`` 的路由级依赖里，于是**只有挂在那个 router
上的端点**享受得到。控制台、导出、重装、备份、模板转换、vm-meta、任务日志都
在别处，实际就漏成了上面第一种情况。现在把它抽到这里，任何入口——HTTP 依赖、
处理函数内部、WebSocket 握手——都调同一个函数，口径不可能再分叉。

拒绝语义
--------
一律 **404「资源不存在」**，不是 403：403 等于承认「这台存在，只是不属于你」，
拿 100~200 号段批量打一遍就能把全平台在用的 VMID 摸出来（安全审计 L-2）。
文案里也不能带 node / vmid，否则等于换个字段继续泄露存在性。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, Request

from . import ownership, security, store
from .pve import ProxmoxError, get_client, requested_connection

#: 拒绝时统一的响应体。存在性泄露的最小化：既不说存在，也不说为什么。
NOT_FOUND_DETAIL = "资源不存在"

#: 会话/WS 场景下的「对象不存在」关闭码（4404 = 自定义，见 console 的握手日志）
WS_NOT_FOUND_CODE = 4404


def call_connection(explicit: Optional[str] = None) -> str:
    """本次操作作用在哪条 PVE 连接上。

    顺序与 ``pve.requested_connection()`` 一致：请求显式指定的优先，其次是中间件/
    绑定依赖放进上下文的连接，最后退回「当前生效连接」。归属 ref 的前缀就是这个
    值，取错了会把「自己名下的机器」判成别人的（或者相反，把别人的判成自己的），
    所以所有入口必须用同一个解析顺序。
    """
    text = str(explicit or "").strip()
    if text:
        return text
    return requested_connection() or str(store.get_active_connection_id() or "")


async def guest_owner(
    kind: str, node: str, vmid: int, connection: Optional[str] = None
) -> Optional[str]:
    """某台客户机的归属人；无记录返回 None（存量机器）。"""
    ref = ownership.vm_ref(call_connection(connection), node, int(vmid))
    return await ownership.get_owner_for(kind, ref)


async def guest_owner_record(
    kind: str, node: str, vmid: int, connection: Optional[str] = None
) -> Tuple[str, str]:
    """某台客户机的 ``(归属人, 归属租户)``；无记录返回 ``("", "")``。

    一次查询同时拿到两列（``resource_owner.tenant_id`` 在 P0-4 已经落库）。
    多取一个租户列是为了让租户判定不额外打库 —— 少了它，「同租户可见」每台机器
    都要再 join 一次 ``users``。
    """
    ref = ownership.vm_ref(call_connection(connection), node, int(vmid))
    try:
        row = await ownership.get_owner_row(kind, ref)
    except Exception:  # noqa: BLE001 - 读不到归属按「无主」处理，由调用方决定放行还是拒绝
        return "", ""
    if not row:
        return "", ""
    return str(row.get("username") or ""), str(row.get("tenant_id") or "")


async def guest_steward(
    kind: str, node: str, vmid: int, connection: Optional[str] = None
) -> str:
    """某台客户机的运维代管人；无记录或读失败返回空串。

    代管是 P2-7 引入的第二个角色：显式指派、**只**给运维权限（电源、改配、
    快照、控制台），不给改派归属的能力。存在性语义与归属一致 —— 读不到就按
    「没有代管」处理，绝不退化成「谁都能碰」。
    """
    try:
        found = await ownership.get_guest_steward(
            kind, call_connection(connection), node, int(vmid)
        )
    except Exception:  # noqa: BLE001 - 读不到代管按「无」处理，与归属同口径
        return ""
    return str(found or "")


async def _steward_allows(
    subject: Dict[str, Any],
    kind: str,
    node: str,
    vmid: int,
    owner_tenant: str,
    connection: Optional[str] = None,
) -> bool:
    """代管人能否对这台机器执行运维。

    **必须是显式代管行**（不是「同租户所以能看」），且代管人必须与机器归属人
    同租户：代管行只是一条授权，不能拿来穿透租户隔离。存量无归属机器
    （``owner_tenant`` 为空）不做租户比对 —— 那种机器的归属本来就由管理员决定。
    """
    username = str(subject.get("username") or "")
    if not username:
        return False
    if await guest_steward(kind, node, vmid, connection) != username:
        return False
    tenant = str(subject.get("tenant_id") or "")
    return not owner_tenant or owner_tenant == tenant


async def ensure_can_transfer_ownership(
    user: Dict[str, Any],
    kind: str,
    connection: str,
    node: str,
    vmid: int,
) -> None:
    """改派归属前的额外边界：代管人不能把机器转走。

    代管只换取运维权限，归属权仍在归属人手里。这里不拦管理员（超管本来就是
    归属争议的最终裁决者），也不拦区域管理员 / 租户管理员 —— 除非他们恰好
    就是这台机器的代管人。
    """
    if security.is_admin(user):
        return
    steward = await guest_steward(kind, node, vmid, connection)
    if steward and steward == str(user.get("username") or ""):
        raise HTTPException(
            status_code=403, detail="代管人不能转移归属，请由归属人或管理员操作"
        )


async def set_guest_steward(
    user: Dict[str, Any],
    request: Optional[Request],
    *,
    kind: str,
    connection: str,
    node: str,
    vmid: int,
    steward: Any,
    owner_tenant: str,
    action_prefix: str,
    reason: Any = "",
    notify: bool = True,
    record_audit: bool = True,
) -> Dict[str, Any]:
    """写入 / 撤销运维代管人（vm 与 lxc 两个改派端点共用）。

    校验口径：
      * 代管人必须是**能登录的现存账号**（写进库里的名字要解析得出来）；
      * 必须与机器归属人同租户 —— 代管行只是授权，不能拿来穿透租户隔离；
        存量无归属机器（``owner_tenant`` 为空）由管理员决定；
      * 租户管理员额外受 :func:`security.ensure_can_assign_in_tenant` 约束。

    审计单独记 ``<vm|ct>.steward`` / ``<vm|ct>.unsteward``，与 ``.assign``
    分开：事后复盘要能区分「换了主人」和「换了个运维的人」。

    ``notify=False`` / ``record_audit=False`` 给批量用：N 台每台都全量作废缓存
    会把读数打成反复冷启动，审计也该由批量写一条带 ``bulk`` 标记的汇总行。
    """
    name = str(steward or "").strip()
    target: Optional[Dict[str, Any]] = None
    if name:
        target = await store.get_user(name)
        if not target:
            raise HTTPException(status_code=404, detail=f"用户 {name} 不存在")
    if security.is_tenant_admin(user) or security.is_region_admin(user):
        # 租户管理员：机器与目标人都要在本租户；区域管理员：可见区域内其它租户
        # 的机器，但代管人同样只能从本租户里选（见 ensure_can_assign_in_tenant）。
        security.ensure_can_assign_in_tenant(user, owner_tenant, target)
    elif target is not None and owner_tenant:
        if security.tenant_of(target) != owner_tenant:
            raise HTTPException(
                status_code=400, detail="代管人必须与机器归属人在同一租户"
            )

    ref = ownership.vm_ref(connection, node, vmid)
    previous = await ownership.set_steward(
        kind, ref, name, created_by=str(user.get("username") or "")
    )
    # 代管人会影响「他能看到哪些机器」的按人缓存（dashboard 等），改完就作废
    if notify:
        await ownership.invalidate_caches()
    if record_audit:
        await security.audit(
            request,
            user,
            f"{action_prefix}.steward" if name else f"{action_prefix}.unsteward",
            target=f"{node}/{vmid}",
            detail={
                "steward": name or None,
                "previous_steward": previous or None,
                "reason": str(reason or "").strip() or None,
            },
        )
    return {"steward": name or None, "previous_steward": previous or None}


async def require_guest_object(
    user: Dict[str, Any],
    node: Optional[str],
    vmid: Optional[int],
    kind: str,
    *,
    connection: Optional[str] = None,
) -> None:
    """要求 ``user`` 对 ``kind`` 类型、``node/vmid`` 这台客户机有合法归属。

    * 管理员：超管视角，直接放行；
    * 区域管理员：只要求连接落在其区域内（区域内**所有**机器都归他管，不逐台
      看归属）；区域外按不存在处理；
    * 租户管理员：本租户的机器全放行，跨租户按不存在处理；
    * 普通用户：归属人是自己，或「与机器的归属租户相同且该租户
      ``internal_visibility=shared``」；
    * 运维代管人：有显式代管行且与归属租户相同 —— 只换取运维权限，不换取
      改派归属的资格（写入口在 ``routers/vms.py`` / ``routers/lxc.py`` 另拦）；
    * **没有归属记录的存量机器同样拒绝** —— 严格隔离，否则「没登记的机器」
      就成了谁都能碰的公共资源。

    ``node`` / ``vmid`` 为空表示这条路径没有单机对象（列表类接口），直接放行。
    """
    if not node or vmid is None:
        return
    subject = security.principal(user)
    if subject["is_admin"]:
        return
    conn = call_connection(connection)
    if subject["is_region_admin"]:
        if security.region_in_scope(user, store.connection_region(conn)):
            return
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    owner, owner_tenant = await guest_owner_record(kind, node, vmid, conn)
    if owner and await security.can_see_guest(subject, owner, owner_tenant):
        return
    # 代管人：可以看、可以运维，但改派归属仍要求归属人本人 / 管理角色
    # （写入口在 owners 路由里另做了拦截）。
    if await _steward_allows(subject, kind, node, int(vmid), owner_tenant, conn):
        return
    raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)


async def require_guest_object_if_owned(
    user: Dict[str, Any],
    node: Optional[str],
    vmid: Optional[int],
    kind: str,
    *,
    connection: Optional[str] = None,
) -> None:
    """只拦「明确属于别人」的情况；没有归属记录时放行。

    给**正在进行中**的作业用：导入在 PVE 侧建好机器、归属还没落库的那段时间里，
    这台机器在归属表里是空的。用严格版会把这个窗口里发起人的轮询打成 404，
    等于把功能做坏。而有归属记录的机器一定是别人已经交付过的，照拦不误。

    **「无归属就放行」这一条不能跟着租户改造一起改掉**：它存在的唯一理由就是
    兼容那个窗口期。若改成「同租户可见」，这个函数就退化成什么都不校验。
    """
    if not node or vmid is None:
        return
    subject = security.principal(user)
    if subject["is_admin"]:
        return
    conn = call_connection(connection)
    if subject["is_region_admin"]:
        if security.region_in_scope(user, store.connection_region(conn)):
            return
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    owner, owner_tenant = await guest_owner_record(kind, node, vmid, conn)
    if not owner:
        # 窗口期内的机器：没有归属记录，放行
        return
    if await security.can_see_guest(subject, owner, owner_tenant):
        return
    # 代管人也能跟踪这台机器上的作业（与严格版同一口径）
    if await _steward_allows(subject, kind, node, int(vmid), owner_tenant, conn):
        return
    raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)


async def require_import_object(
    user: Dict[str, Any],
    storage: str,
    volume: str,
    *,
    connection: Optional[str] = None,
) -> None:
    """导入文件（``import/<name>``）的归属校验。

    导入目录是所有用户共用的一格存储，文件名谁都能猜（OVA 命名很规整）。没有
    这层判断，A 用户可以把 B 刚上传的镜像 inspect 一遍（读到内存/核数/盘清单），
    甚至直接拿它建一台自己的机器 —— 原件仍在 B 名下，等 B 来导就发现被占了。
    """
    if security.is_admin(user):
        return
    ref = ownership.import_ref(call_connection(connection), storage, volume)
    try:
        recorded = await ownership.get_owner(ownership.KIND_IMPORT, ref)
    except Exception:  # noqa: BLE001 - 读不到归属时按「无主」处理，只放行管理员
        recorded = ""
    if recorded != str((user or {}).get("username") or ""):
        raise HTTPException(status_code=404, detail="导入文件不存在，可能已被删除")


async def require_storage_volume(
    user: Dict[str, Any],
    node: str,
    volid: str,
    *,
    connection: Optional[str] = None,
) -> None:
    """要求 ``user`` 有权把存储卷 ``volid`` 当**源**使用（建模板 / 建机 / 导入）。

    存储卷同样是「对象」：``local-lvm:vm-105-disk-0`` 是别人的系统盘，
    ``local:import/x.ova`` 是别人上传的镜像。只校验权限点等于把「读取任意卷」
    借给调用方 —— 把别人的盘填进 ``import-from``，PVE 会原样复制成请求者的新盘，
    一次「从镜像建模板」就把别人的数据带走了。

    ``volid`` 必须能在该存储的 content 列表里**精确命中**；命中不了按不存在处理，
    ``../`` / ``?`` 这类注入形态也在这里自然被挡掉。共享只读类型（iso / vztmpl）
    不查归属，其余按卷的 ``vmid`` / ``import`` 归属判定。
    """
    storage, sep, volume = str(volid or "").partition(":")
    if not sep or not storage or not volume:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    try:
        items = await get_client().storage_content(node, storage) or []
    except ProxmoxError:  # noqa: BLE001 - 存储不存在 / 读不到，一律按不存在处理
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL) from None
    item = next(
        (i for i in items if str(i.get("volid") or "") == str(volid)), None
    )
    if item is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    if security.is_admin(user):
        return

    ctype = str(item.get("content") or "")
    if ctype == "import" or volume.startswith("import/"):
        await require_import_object(user, storage, volume, connection=connection)
    elif item.get("vmid") is not None:
        kind = ownership.KIND_CT if ctype == "rootdir" else ownership.KIND_VM
        await require_guest_object(
            user, node, int(item["vmid"]), kind, connection=connection
        )
    elif ctype == "backup" or "vzdump" in volume:
        # 备份归档不能当镜像源，直接按不存在处理（也免得把别人的备份卷标出来）
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
