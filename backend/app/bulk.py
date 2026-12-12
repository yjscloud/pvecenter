"""虚拟机 / 容器的批量操作编排。

为什么单独一个模块，而不是在 ``routers/vms.py`` 里加个循环：

* **逐台独立成败**。批量操作最怕「第 3 台失败了，前 2 台已改、后 17 台没动，
  前端只看到一个 500」。这里每台都独立捕获异常，最终一次返回完整的
  ``results`` —— 与防火墙模板下发（``FirewallApplyResult``）同一套回报形状，
  前端能直接照着渲染。
* **每台机器的连接可能不同**。面板支持多台 PVE，一次批量完全可能横跨两台主机。
  所以连接是**按目标解析**的（``vm_scope.resolve_vm_connection``），不是整个
  请求绑一条；并发下也不能用 ContextVar 切换（见 ``pve.client_for_connection``）。
* **权限与归属逐台校验**。批量接口拿不到路径参数，路由级依赖（``require_vm_access``）
  在这里不生效，因此显式复刻一遍同样的判定，避免「批量 = 绕过归属隔离」。

一个刻意的设计：**不整批回滚**。已经关掉的机器不会因为第 N 台失败就再开机 ——
电源 / 标签这类操作幂等或易改，回滚反而更危险（把刚关的机器又拉起来）。
删除是唯一不可逆的，靠「运行中拒绝」+ 二次确认兜底。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from . import (
    frp,
    guest_ops,
    guestguard,
    guestostype,
    i18n,
    ippool,
    migrateguard,
    ownership,
    prefs,
    pvecache,
    quarantine_store,
    quota,
    security,
    spec_change,
    storagecaps,
    store,
    vm_scope,
)
from .pve import (
    ProxmoxError,
    client_for_connection,
    parallel,
    requested_connection,
)
from .schemas import BulkParams, BulkRequest, BulkTarget

logger = logging.getLogger(__name__)

# 一次批量最多并发多少台。太大会把 PVE 的任务队列打满（它自己的 worker 有限），
# 表现为后面的请求超时；太小则 100 台要等很久。6 是与只读聚合一致的取值。
CONCURRENCY = 6

POWER_ACTIONS = ("start", "stop", "shutdown", "reboot", "suspend", "resume")

#: 电源动作 -> 面板操作态（见 app.guest_ops）。批量接口与单机接口必须登记
#: 同一套值，否则「我点重启看不到重启中」会一边好一边坏。
#: 容器不在其中：按既定范围，操作态只做虚拟机。
_POWER_OP_KINDS = {
    "start": guest_ops.KIND_STARTING,
    "stop": guest_ops.KIND_STOPPING,
    # 优雅关机。「shutdown」带 forceStop 时改登记为 STOPPING，见调用点。
    "shutdown": guest_ops.KIND_SHUTTING_DOWN,
    "reboot": guest_ops.KIND_REBOOTING,
    "suspend": guest_ops.KIND_SUSPENDING,
    "resume": guest_ops.KIND_RESUMING,
}

#: 容器不支持的操作态。PVE 的 vzstart/vzsuspend 走 CRIU checkpoint，
#: 实测这台 PVE 上直接失败（``lxc-checkpoint ... failed``）；登记一个注定
#: 失败的中间态只会误导用户。容器也没有 qmpstatus，那套判据不适用。
_LXC_UNSUPPORTED = frozenset(
    {guest_ops.KIND_SUSPENDING, guest_ops.KIND_RESUMING}
)

# action -> 需要的权限（**虚拟机**侧）。容器侧见 ACTION_PERMISSION_CT。
ACTION_PERMISSION: Dict[str, str] = {
    **{action: "vm.power" for action in POWER_ACTIONS},
    "delete": "vm.delete",
    "tag": "vm.config",
    "migrate": "vm.migrate",
    "balloon": "vm.config",
    "snapshot": "vm.snapshot",
    "snapshot_restore": "vm.snapshot",
    "assign": "vm.assign",
    "spec_change": "vm.config",
}

# action -> 需要的权限（**容器**侧）。与上面逐项对应：容器是独立的一套权限，
# 一台容器上的「开机」「删除」不能靠虚拟机的 vm.* 权限放行。
ACTION_PERMISSION_CT: Dict[str, str] = {
    **{action: "ct.power" for action in POWER_ACTIONS},
    "delete": "ct.delete",
    "tag": "ct.config",
    "migrate": "ct.migrate",
    "balloon": "ct.config",  # 容器不支持气球，会逐台报错；权限点仍需占位
    "snapshot": "ct.snapshot",
    "snapshot_restore": "ct.snapshot",
    "assign": "ct.assign",
    "spec_change": "ct.config",
}


def permission_for(action: str, guest_type: str) -> str:
    """该动作作用在指定类型的机器上时需要哪个权限。"""
    mapping = ACTION_PERMISSION_CT if guest_type == "lxc" else ACTION_PERMISSION
    return mapping.get(action) or ACTION_PERMISSION.get(action, "")

# 需要二次确认（重输密码）的动作 —— 只放不可逆 / 高影响的
STEP_UP_ACTIONS = frozenset({"delete"})

ACTION_LABELS: Dict[str, str] = {
    "start": "开机",
    "stop": "停止",
    "shutdown": "关机",
    "reboot": "重启",
    "suspend": "挂起",
    "resume": "恢复",
    "delete": "删除",
    "tag": "打标签",
    "migrate": "迁移",
    "balloon": "设置内存气球",
    "snapshot": "创建快照",
    "snapshot_restore": "还原快照",
    "assign": "指派归属 / 设置代管",
    "spec_change": "变更规格",
}


def assign_role(params: BulkParams) -> str:
    """``assign`` 写的是哪个角色：``owner``（改归属）还是 ``steward``（运维代管）。

    认不出来的值按 ``owner`` 处理会悄悄改归属 —— 所以 :func:`validate_action`
    先把非法值拦掉，这里只负责归一化。
    """
    return str(params.role or "owner").strip().lower()


def _audit_action(action: str, prefix: str, params: BulkParams) -> str:
    """审计里的动作名：指派 / 收回 / 设代管 / 撤代管分开记。

    与单机接口的 ``vm.assign``/``vm.unassign``/``vm.steward``/``vm.unsteward``
    对齐，事后能按同一关键词把单台与批量一起捞出来。
    """
    if action == "assign":
        if assign_role(params) == "steward":
            verb = "steward" if (params.steward or "").strip() else "unsteward"
        else:
            verb = "assign" if (params.username or "").strip() else "unassign"
        return f"{prefix}.{verb}"
    # 还原快照与单机接口共用 ``snapshot.rollback`` 这个名字，审计里能按同一
    # 关键词把「单台回滚」和「批量回滚」一起捞出来
    if action == "snapshot_restore":
        return "snapshot.rollback"
    return f"{prefix}.{action}"


def assign_target_error(params: BulkParams) -> str:
    """批量指派 / 代管的目标用户校验；返回空串表示通过。

    * ``owner`` 模式下空用户名在归属语义里是**收回**（删除 ``resource_owner``
      那一行），批量收回一次会抹掉 N 台机器的归属、且没有撤销；
    * ``steward`` 模式下空代管人是**撤销代管**，同样一次影响 N 台。

    界面上的按钮已经禁用了空值，但接口是公开的（脚本 / 第三方调用），服务端
    必须自己拦住，否则「不支持批量清除」只是一句写在文档里的话。
    """
    if assign_role(params) == "steward":
        if (params.steward or "").strip():
            return ""
        return "批量设置代管必须指定用户；撤销代管请在单台操作里做"
    if (params.username or "").strip():
        return ""
    return "批量指派必须指定用户；收回归属请在单台操作里做"


def _op_connection() -> str:
    """同 ``routers.vms._op_connection``：显式指定优先，否则当前连接。"""
    from . import store

    return requested_connection() or str(store.get_active_connection_id() or "")


def _task_of(result: Any) -> Optional[str]:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        value = result.get("task")
        return str(value) if value else None
    return None


def _split_tags(raw: Optional[str]) -> List[str]:
    """与前端 ``parseTags`` 同一口径：分号或逗号分隔。"""
    if not raw:
        return []
    return [t.strip() for t in raw.replace(",", ";").split(";") if t.strip()]


def _merge_tags(current: Optional[str], incoming: List[str], mode: str) -> str:
    if mode == "append":
        merged = _split_tags(current)
        for tag in incoming:
            if tag not in merged:
                merged.append(tag)
    else:
        merged = incoming
    return ";".join(merged)


def validate_action(action: str, params: BulkParams) -> None:
    """动作合法性 + 该动作必填参数。"""
    if action not in ACTION_PERMISSION:
        raise HTTPException(
            status_code=400,
            detail=(
                f"不支持的批量操作：{action}。"
                f"可用操作：{', '.join(sorted(ACTION_PERMISSION))}"
            ),
        )

    if action == "migrate" and not (params.target_node or "").strip():
        raise HTTPException(status_code=400, detail="批量迁移需要指定目标节点")

    # 认不出来的角色不能按 owner 兜底：那会在「以为只是加个代管人」的时候
    # 把 N 台机器的归属一起改掉。
    if action == "assign" and assign_role(params) not in ("owner", "steward"):
        raise HTTPException(status_code=400, detail="role 只能是 owner 或 steward")

    if action == "snapshot":
        name = (params.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="批量创建快照需要指定快照名称")
        # 与单机新建快照同一套校验，避免造出 PVE 不认的名字
        from .schemas import SnapshotCreate

        SnapshotCreate(name=name, description=params.description)

    if action == "snapshot_restore":
        name = (params.name or "").strip()
        if not name:
            raise HTTPException(
                status_code=400, detail="批量还原快照需要指定要还原到的快照名称"
            )
        # 「current」是 PVE 快照清单里的伪条目，不是可回滚的目标
        if name.lower() == "current":
            raise HTTPException(
                status_code=400, detail="「current」不是可还原的快照，请选择具体快照"
            )

    if action == "tag" and params.tags is None:
        raise HTTPException(status_code=400, detail="批量打标签需要填写标签内容")

    if action == "tag" and params.tag_mode not in ("replace", "append"):
        raise HTTPException(status_code=400, detail="标签写入方式只能是 replace 或 append")

    if action == "balloon":
        if params.balloon is None:
            raise HTTPException(status_code=400, detail="批量设置内存气球需要填写保留量（MB）")
        # 0 是有效值（关掉气球驱动）;负数 PVE 会拒，早点拦下来给一条清楚的话
        if params.balloon < 0:
            raise HTTPException(status_code=400, detail="内存气球不能小于 0")
        if params.balloon > 0 and params.balloon < 128:
            raise HTTPException(
                status_code=400, detail="内存气球至少 128 MB，或填 0 关闭气球驱动"
            )

    if action == "spec_change":
        if (
            not params.spec_id
            and params.cores is None
            and params.memory_mb is None
            and params.disk_gb is None
        ):
            raise HTTPException(
                status_code=400,
                detail="批量变更规格需要选择一个预设规格，或至少填一项核数 / 内存 / 磁盘",
            )


async def _resolve(conn_id_hint: str, node: str, vmid: int, owner: Optional[str]) -> str:
    """目标机器所在的连接 id。显式指定（请求头）优先，其次按归属表 / 探测。"""
    if conn_id_hint:
        return conn_id_hint
    resolved = await vm_scope.resolve_vm_connection(node, vmid, owner)
    return resolved or _op_connection()


async def _ensure_access(
    user: Dict[str, Any], node: str, vmid: int, conn_id: str, kind: str
) -> None:
    """复刻 ``routers.vms._require_guest_access``：没有路径参数，只能显式判定。

    ``kind`` 是归属类别（虚拟机 ``KIND_VM`` / 容器 ``KIND_CT``），由目标类型决定。
    """
    # 区域管理员：本区域内全部机器都可操作，与单台接口 / 列表口径一致。
    # 不能退回 visible_owners（它只返回本人），否则区域管理员在批量页会对
    # 区域内所有非本人机器报「不属于当前用户」——单台能关、批量关不了。
    if security.is_region_admin(user):
        if security.region_in_scope(user, store.connection_region(conn_id)):
            return
        raise PermissionError("该机器不在你负责的区域内，无权操作")

    owner = await security.visible_owners(user)
    if owner is None:
        return
    ref = ownership.vm_ref(conn_id, node, vmid)
    if not ownership.sees(owner, await ownership.get_owner_for(kind, ref)):
        noun = "容器" if kind == ownership.KIND_CT else "虚拟机"
        raise PermissionError(f"{noun} {node}/{vmid} 不属于当前用户，无权操作")


async def _detect_type(client: Any, node: str, vmid: int) -> str:
    """目标没带 type 时探测一次；VMID 在集群内唯一，两条路径只会命中一条。"""
    for family in ("qemu", "lxc"):
        try:
            await client.get(f"/nodes/{node}/{family}/{vmid}/status/current")
            return family
        except ProxmoxError:
            continue
    raise ProxmoxError(f"在节点 {node} 上找不到 {vmid}（虚拟机和容器都没有）", 404)


async def _run_one(
    request: Request,
    user: Dict[str, Any],
    action: str,
    target: BulkTarget,
    params: BulkParams,
) -> Dict[str, Any]:
    """单台执行。永远返回结果字典，不向外抛（外层还有 parallel 兜底）。"""
    node, vmid = target.node, int(target.vmid)
    item: Dict[str, Any] = {
        "node": node,
        "vmid": vmid,
        "name": target.name or "",
        "type": target.type or "",
        "ok": False,
        "task": None,
        "error": None,
    }
    # 审计动作前缀随类型走（vm.* / ct.*）。先按已知类型取初值，探测出真实类型后
    # 再覆盖 —— 让异常分支（含权限拒绝）也能用到它。
    action_prefix = "ct" if target.type == "lxc" else "vm"
    audit_name = _audit_action(action, action_prefix, params)

    try:
        owner = await security.visible_owners(user)
        conn_id = await _resolve(requested_connection(), node, vmid, owner)
        client = client_for_connection(conn_id)

        # 先定类型：权限（vm.* / ct.*）与归属（KIND_VM / KIND_CT）都随类型走
        gtype = target.type if target.type in ("qemu", "lxc") else await _detect_type(
            client, node, vmid
        )
        item["type"] = gtype
        action_prefix = "ct" if gtype == "lxc" else "vm"
        audit_name = _audit_action(action, action_prefix, params)

        permission = permission_for(action, gtype)
        if permission and not security.has_user_permission(user, permission):
            raise PermissionError(
                f"没有执行「{ACTION_LABELS.get(action, action)}」的权限（需要 {permission}）"
            )

        # 指派不做「这台是不是你的」判定：它的语义就是改一笔归属账，能改谁由
        # vm.assign / ct.assign 这个角色门槛决定（与单机接口一致）。其余动作仍然
        # 逐台判归属，批量不等于绕过隔离。
        if action != "assign":
            await _ensure_access(user, node, vmid, conn_id, ownership.kind_for_type(gtype))

        # 目标存在性：PVE 的电源 / 快照接口对不存在的 VMID 也会先受理成任务，
        # 返回 200 后才在任务结果里失败。批量结果必须当场报 404，不能让调用方
        # 把「已提交」当成成功。
        status_getter = client.qemu_status if gtype == "qemu" else client.lxc_status
        try:
            await status_getter(node, vmid)
        except ProxmoxError as exc:
            noun = "容器" if gtype == "lxc" else "虚拟机"
            raise ProxmoxError(f"{noun} {node}/{vmid} 不存在", 404) from exc

        result: Any = None
        if action in POWER_ACTIONS:
            power = client.qemu_power if gtype == "qemu" else client.lxc_power
            result = await power(
                node,
                vmid,
                action,
                timeout=params.timeout,
                force_stop=params.force_stop,
            )
            # 批量电源同样要登记操作态：PVE 的 status 在过程中仍是 running，
            # 而 reboot 根本不挂 lock。不登记的话，用户一次勾 30 台点重启，
            # 列表上 30 行全都毫无变化 —— 这也正是「批量操作看不到状态」的根因
            # （批量走的是本函数，单机接口那条登记路径根本不经过）。
            op_kind = _POWER_OP_KINDS.get(action)
            # 带 forceStop 的 shutdown 实际上是强杀：与「关机」区别登记，
            # 否则批量里用户看到「正在关闭」却等不到系统优雅退出。
            if action == "shutdown" and params.force_stop:
                op_kind = guest_ops.KIND_STOPPING
            # 容器同样登记（方案 A）：启停 / 重启两边一致，界面才不会
            # 「虚拟机有中间态、容器没有」。挂起 / 恢复只对虚拟机 ——
            # 容器的 vzsuspend 依赖 CRIU，实测直接失败，不登记。
            #
            # 只在拿到 UPID 时登记，与单机接口同一口径（见 vms.vm_power）：
            # 没有任务号就无从判断「到位了没」，这条行会一直挂到 TTL 用完，
            # 界面上的「关机中」要等十几分钟才消失 —— 比不登记更糟。
            task_upid = result if isinstance(result, str) else ""
            if (
                op_kind
                and task_upid.startswith("UPID:")
                and (gtype == "qemu" or op_kind not in _LXC_UNSUPPORTED)
            ):
                await guest_ops.record(
                    op_kind,
                    connection_id=conn_id,
                    node=node,
                    vmid=vmid,
                    upid=task_upid,
                    username=str(user.get("username") or ""),
                    guest_type="lxc" if gtype == "lxc" else "qemu",
                )

        elif action == "delete":
            # 隔离中的机器就是证据：与单机删除同一口径，先拦下来并告诉他去哪儿
            # 解除（批量里逐台给结果，这一台报错不会影响其它机器）
            if await quarantine_store.get(conn_id, node, vmid):
                raise ProxmoxError(
                    i18n.t("isolation.deleteBlocked", vmid=vmid), 409
                )
            status_getter = client.qemu_status if gtype == "qemu" else client.lxc_status
            try:
                status = await status_getter(node, vmid)
            except ProxmoxError:
                status = {}  # 探测失败就让删除自己决定，别替 PVE 报错
            if status.get("status") == "running":
                raise ProxmoxError(f"{vmid} 正在运行，请先关机后再删除", 409)
            destroy = client.qemu_destroy if gtype == "qemu" else client.lxc_destroy
            result = await destroy(node, vmid, purge=params.purge)
            # 「删除中」：销毁是异步任务，机器还要过一会儿才从列表里消失。
            # 批量删 20 台时若不出这个状态，用户会以为没删掉又点一次。
            # 容器同样登记（方案 A）。
            await guest_ops.record(
                guest_ops.KIND_DELETING,
                connection_id=conn_id,
                node=node,
                vmid=vmid,
                upid=result if isinstance(result, str) else "",
                username=str(user.get("username") or ""),
                guest_type="lxc" if gtype == "lxc" else "qemu",
            )
            # 面板登记 / 显式绑定到这台的受管主机要**立刻**清掉：它就是「端口进程」
            # 页里的那台服务器。以前这里只处理 qemu，容器（docker 常跑在 LXC 里）
            # 被批量删除后，主机行和四套安全数据会一直留着，界面上就是一台永远
            # 连不上的服务器。批量删除曾经漏了这一步，只能等 host_sync 兜底 ——
            # 而兜底只认 (连接, VMID)，PVE 又是「最小空闲号」复用，同号的新机器
            # 一出现，残留就再也认不出来。
            # 延迟导入：sshremote 会反向牵到告警 / 巡检，顶层导入容易绕成环。
            from . import sshremote

            try:
                removed = await sshremote.purge_vm_hosts(vmid, conn_id, node=node)
                if removed:
                    logger.info(
                        "批量删除：%s %s 的受管主机登记一并移除：%s",
                        "虚拟机" if gtype == "qemu" else "容器",
                        vmid,
                        ", ".join(removed),
                    )
            except Exception:  # noqa: BLE001 - 机器已经删了，不能让这一台报失败
                # 不往上抛：抛了会让这一台显示「删除失败」，运维会重试并得到
                # 「不存在」，反而更难查。留一条补偿项，由 host_sync 重试。
                logger.warning(
                    "批量删除：清理 %s 的受管主机登记失败", vmid, exc_info=True
                )
                await sshremote.enqueue_cleanup(vmid, conn_id, node)
            # 与单机删除同一口径：归属记录要清，否则额度不会还给用户
            # （PVE 会回收空闲 VMID，旧记录会撞上重建的同号机器）。
            # 这里不吞异常 —— 批量操作本来就要逐台给出结果，清理失败同样该让
            # 这一台报出来，而不是默默留着一条会错伤别人的记录。
            await ownership.forget_guest(conn_id, node, vmid)
            # 隔离登记随机器一起清（VMID 会被回收，别让同号新机器带上隔离标签）
            await quarantine_store.drop(conn_id, node, vmid)
            # 从地址池分配出去的地址同样立即释放（与单机删除同一口径）
            await ippool.release_guest(conn_id, node, vmid)
            # 置顶 / 收藏同样按 vmid 记账：回收时清掉，同号的新机器才不会
            # 一出生就带着上一台的星标与置顶（这个函数自己吞掉异常并记日志）
            await prefs.forget_guest_refs(conn_id, node, vmid)
            # 面板备注（手动 IP / 系统标识）也是按 vmid 记账：批量删除与单机删除
            # 必须同一口径，否则同号的新机器会继承上一台的操作系统徽标。
            # 延迟导入：vm_meta 是路由模块，顶层导入会让 bulk ↔ routers 绕成环。
            from .routers.vm_meta import drop_entry as drop_vm_meta

            await drop_vm_meta(conn_id, node, vmid)
            # 系统类型缓存同理：同号重建的机器若换了发行版，图标会一直错
            # （单台 6 小时，节点汇总还要再叠 2 分钟）
            guestostype.forget(conn_id, node, gtype, vmid)

        elif action == "tag":
            config_getter = client.qemu_config if gtype == "qemu" else client.lxc_config
            setter = client.qemu_set_config if gtype == "qemu" else client.lxc_set_config
            current = await config_getter(node, vmid)
            merged = _merge_tags(
                str(current.get("tags") or ""), _split_tags(params.tags), params.tag_mode
            )
            result = await setter(node, vmid, {"tags": merged})

        elif action == "balloon":
            # 容器没有内存气球（LXC 的内存是硬上限，PVE 也没有 balloon 这个键）。
            # 逐台报错而不是静默跳过 —— 用户打了勾的机器必须有个交代。
            if gtype != "qemu":
                raise ProxmoxError(f"{vmid} 是容器，容器不支持内存气球", 400)
            result = await client.qemu_set_config(node, vmid, {"balloon": params.balloon})

        elif action == "spec_change":
            # 与单台接口共用同一条执行路径：读配置 → 预检 → 额度 → 改配置 →
            # 扩盘 →（可选）重启。批量里额度与审计都由本函数逐台记录，
            # executor 那边不再写第二份审计（否则一次批量 N 台就是 2N 条）。
            changed = await spec_change.apply_change(
                client,
                user,
                request,
                kind="vm" if gtype == "qemu" else "lxc",
                node=node,
                vmid=vmid,
                cores=params.cores,
                memory_mb=params.memory_mb,
                disk_gb=params.disk_gb,
                spec_id=params.spec_id,
                restart_after=params.restart_after,
                record_audit=False,
            )
            result = changed
            item["warnings"] = changed.get("warnings") or []
            item["applied"] = changed.get("applied")

        elif action == "migrate":
            # 目标节点必须与这台机器同属一个 PVE 集群：批量选择可能横跨多条连接，
            # 用户在下拉里选的节点对某些机器并不在同一个集群里 —— 逐台判、逐台报错，
            # 而不是让 PVE 回一句看不懂的英文（见 migrateguard）。
            target_node = await migrateguard.ensure_target_node(
                client, node, (params.target_node or "").strip()
            )
            # 节点级可见性：与单机迁移 / 界面下拉同一口径
            await security.ensure_node_allowed(user, conn_id, target_node)
            if gtype == "qemu":
                # 与单机端点同一道拦截：运行中的虚拟机不能停机迁移。批量里更要
                # 逐台说清楚，否则结果清单里全是 PVE 那句
                # "can't migrate running VM without --online"。
                if not params.online:
                    status = await client.qemu_status(node, vmid) or {}
                    if str(status.get("status") or "") != "stopped":
                        raise ProxmoxError(
                            migrateguard.offline_blocked_detail(vmid), 409
                        )
                try:
                    result = await client.qemu_migrate(
                        node, vmid, target_node, online=params.online
                    )
                except ProxmoxError as exc:
                    # 兜底：本地盘 / 目标缺存储等 PVE 英文原文翻成可操作提示
                    mapped = migrateguard.qemu_migrate_detail(exc, vmid)
                    if mapped:
                        raise ProxmoxError(mapped, 409) from exc
                    raise
            else:
                # LXC 没有在线迁移：把「在线」意图翻译成「迁完自动启动」，
                # 否则 PVE 会回 "lxc live migration is currently not implemented"
                result = await client.lxc_migrate(
                    node, vmid, target_node, restart=bool(params.online)
                )
            # 归属跟着机器走（缓存整批末尾统一作废一次，见 run_bulk）
            item["ownership"] = await migrateguard.carry_ownership(
                conn_id, node, target_node, vmid, notify=False
            )

        elif action == "snapshot":
            name = (params.name or "").strip()
            # 容器先判存储能力：批量里只要有一台在 dir / NFS 这类存储上，PVE 就会
            # 抛一句英文插件错误，整批结果页里看不出该改什么。这里逐台给出
            # 「哪块存储、什么类型、能用什么」的说明（与单机接口同一份实现）。
            if gtype != "qemu":
                capability = await storagecaps.snapshot_capability(client, node, vmid)
                if not capability["supported"]:
                    raise ProxmoxError(storagecaps.blocked_message(capability), 409)
            # 快照额度：批量建快照同样要按台判（逐台一次，超了只拒这一台）
            await quota.enforce_snapshot(
                user, request, "snapshot.create", gtype, node, vmid
            )
            if gtype == "qemu":
                result = await client.qemu_snapshot_create(
                    node, vmid, name, params.description, vmstate=params.vmstate
                )
            else:
                # 容器快照没有内存状态，vmstate 直接忽略
                result = await client.lxc_snapshot_create(
                    node, vmid, name, params.description
                )

        elif action == "snapshot_restore":
            name = (params.name or "").strip()
            # 批量还原要求「每台机器上都有同名快照」。先在本地清单里核对一遍：
            # 直接打 rollback 的话，缺快照的那台会回一句 PVE 的英文错误，整批
            # 结果里看不出到底是哪台没有、该改什么。这里点名到具体机器。
            list_snaps = (
                client.qemu_snapshots if gtype == "qemu" else client.lxc_snapshots
            )
            snaps = await list_snaps(node, vmid)
            if not any(str(s.get("name") or "") == name for s in snaps):
                raise ProxmoxError(
                    f"{vmid} 上没有名为「{name}」的快照，无法还原", 404
                )
            rollback = (
                client.qemu_snapshot_rollback
                if gtype == "qemu"
                else client.lxc_snapshot_rollback
            )
            result = await rollback(node, vmid, name)

        elif action == "assign":
            kind = ownership.kind_for_type(gtype)
            ref = ownership.vm_ref(conn_id, node, vmid)
            if assign_role(params) == "steward":
                # 代管只换运维的人、不动归属：与单机端点共用同一个写入入口
                # （同租户 / 租户管理员边界都在里面）。缓存作废与审计留给批量
                # 末尾和本函数的统一审计，否则 N 台就是 N 次冷启动 + 双份审计。
                current = await ownership.get_owner_row(kind, ref)
                set_result = await guestguard.set_guest_steward(
                    user,
                    request,
                    kind=kind,
                    connection=conn_id,
                    node=node,
                    vmid=vmid,
                    steward=params.steward,
                    owner_tenant=str((current or {}).get("tenant_id") or ""),
                    action_prefix=action_prefix,
                    reason=params.reason,
                    notify=False,
                    record_audit=False,
                )
                item["steward"] = set_result.get("steward") or ""
                item["previous_steward"] = set_result.get("previous_steward") or ""
            else:
                # 归属变更走唯一入口：连带清快照标记、搬活动告警、复核穿透规则。
                # notify/restart 交给 run_bulk 在整批末尾统一做一次 —— 200 台如果每台
                # 都全量失效缓存、重启一次 frpc，代价是 200 个隧道空窗（见 ownership）。
                moved = await ownership.transfer_guest(
                    kind,
                    ref,
                    str(params.username or ""),
                    notify=False,
                    restart=False,
                )
                item["previous"] = moved.get("previous") or ""
                item["snapshots_removed"] = int(moved.get("snapshots_removed") or 0)
                item["active_alerts_moved"] = int(moved.get("active_alerts_moved") or 0)
                item["frp_rules_suspended"] = int(moved.get("frp_rules_suspended") or 0)

        item["task"] = _task_of(result)
        item["ok"] = True
        await security.audit(
            request, user, audit_name, target=f"{node}/{vmid}",
            detail={
                "bulk": True,
                "type": gtype,
                # 快照类动作记下具体快照名：出问题时能直接定位到是哪一份
                **({"snapshot": (params.name or "").strip() or None}
                   if action in ("snapshot", "snapshot_restore") else {}),
                # 指派/收回：把「从谁到什么」和变更理由记下来
                **({"role": "owner",
                    "username": (params.username or "").strip() or None,
                    "previous": item.get("previous") or None,
                    "reason": (params.reason or "").strip() or None}
                   if action == "assign" and assign_role(params) == "owner" else {}),
                # 代管/撤销代管：记代管人与前任；归属没动，所以不写 username
                **({"role": "steward",
                    "steward": item.get("steward") or None,
                    "previous_steward": item.get("previous_steward") or None,
                    "reason": (params.reason or "").strip() or None}
                   if action == "assign" and assign_role(params) == "steward" else {}),
                # 批量改规格：记下目标（预设规格或自定义值）与逐台警告
                **({"spec_id": params.spec_id or None,
                    "cores": params.cores,
                    "memory_mb": params.memory_mb,
                    "disk_gb": params.disk_gb,
                    "restart_after": bool(params.restart_after),
                    "applied": item.get("applied"),
                    "warnings": item.get("warnings") or None}
                   if action == "spec_change" else {}),
            },
        )

    except ProxmoxError as exc:
        item["error"] = exc.message
        await security.audit(
            request, user, audit_name, target=f"{node}/{vmid}",
            result="failed", detail={"bulk": True, "error": exc.message},
        )
    except HTTPException as exc:
        # 额度拒绝（快照总数 / 单机快照数…）：detail 本来就是给人看的一句话，
        # 原样带出去；掉到下面那个通用分支里会变成「403: …」这种没人读的东西。
        item["error"] = str(exc.detail)
        await security.audit(
            request, user, audit_name, target=f"{node}/{vmid}",
            result="denied", detail={"bulk": True, "error": str(exc.detail)},
        )
    except PermissionError as exc:
        item["error"] = str(exc)
        await security.audit(
            request, user, audit_name, target=f"{node}/{vmid}",
            result="denied", detail={"bulk": True, "error": str(exc)},
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 单台异常不能拖垮整批
        logger.warning("批量操作 %s 在 %s/%s 失败", action, node, vmid, exc_info=True)
        item["error"] = str(exc) or exc.__class__.__name__
        await security.audit(
            request, user, audit_name, target=f"{node}/{vmid}",
            result="failed", detail={"bulk": True, "error": item["error"]},
        )

    return item


async def run_bulk(
    request: Request,
    user: Dict[str, Any],
    payload: BulkRequest,
) -> Dict[str, Any]:
    """对一批机器执行同一动作，逐台回报结果。

    返回 ``{action, total, ok, failed, results[]}``。HTTP 200 只代表请求合法，
    具体成败看 ``results[i].ok`` —— 前端据此渲染「成功 N 台，失败 M 台」的清单。
    """
    action = payload.action.strip()
    validate_action(action, payload.params)

    # 一次批量可能同时包含虚拟机与容器，两台机器的权限各不相同，没法在这里定死
    # 一个权限点。这里只要求「至少拥有其中一类」的权限作为整批门槛，逐台的真实
    # 权限在 _run_one 里按目标类型各判一次（缺哪台就只判那台 failed/denied）。
    candidates = {ACTION_PERMISSION[action], ACTION_PERMISSION_CT[action]}
    if not any(security.has_user_permission(user, perm) for perm in candidates):
        raise HTTPException(
            status_code=403,
            detail=f"没有执行「{ACTION_LABELS.get(action, action)}」的权限",
        )

    # 自定义规格（不带预设）多要一道独立权限。两类权限都没有就整批提前拒，
    # 免得 N 台各自跑一遍再逐条 403；只有一类时由执行器按目标类型逐台判。
    if (
        action == "spec_change"
        and not payload.params.spec_id
        and any(
            value is not None
            for value in (
                payload.params.cores,
                payload.params.memory_mb,
                payload.params.disk_gb,
            )
        )
        and not any(
            security.has_user_permission(user, perm)
            for perm in ("vm.config.custom", "ct.config.custom")
        )
    ):
        raise HTTPException(status_code=403, detail="没有自定义变更规格的权限")

    # 指派 / 代管：与单机接口同一道门槛。vm.assign / ct.assign 在权限目录里只发给
    # 管理员 / 区域管理员，但库里可能留着「授予过普通角色」的历史角色，光靠界面挡不住。
    if action == "assign":
        for perm in candidates:
            if security.has_user_permission(user, perm):
                security.ensure_permission_role(user, perm)
        target_error = assign_target_error(payload.params)
        if target_error:
            raise HTTPException(status_code=400, detail=target_error)
        # 代管模式校验的是 steward，归属模式才是 username（空值都是「清除」，
        # 上面已经拦掉了批量清除）
        target_user = str(
            payload.params.steward
            if assign_role(payload.params) == "steward"
            else payload.params.username
        ).strip()
        if not await store.get_user(target_user):
            raise HTTPException(status_code=404, detail=f"用户 {target_user} 不存在")

    # 不可逆动作整批要求一次二次确认，而不是每台弹一次
    if action in STEP_UP_ACTIONS:
        security.check_step_up(request, user)

    raw = await parallel(
        [
            _run_one(request, user, action, target, payload.params)
            for target in payload.targets
        ],
        limit=CONCURRENCY,
    )

    results: List[Dict[str, Any]] = []
    for target, item in zip(payload.targets, raw):
        if isinstance(item, BaseException):
            # parallel 的兜底：理论上到不了这里（_run_one 自己吞异常）
            results.append(
                {
                    "node": target.node,
                    "vmid": int(target.vmid),
                    "name": target.name or "",
                    "type": target.type or "",
                    "ok": False,
                    "task": None,
                    "error": str(item),
                }
            )
            continue
        results.append(item)

    ok_count = sum(1 for r in results if r["ok"])

    # 快照类动作会改变快照清单：整批成功至少一台就把 /snapshots 的缓存作废。
    # 批量创建原先漏了这一步，前端「快照」页要等缓存过期才看得到新数据。
    if action in ("snapshot", "snapshot_restore") and ok_count:
        pvecache.invalidate("snapshots:")

    if action == "assign" and ok_count:
        # 整批只做一次：逐台作废缓存会把同一份缓存反复打成冷启动，逐台重启 frpc
        # 则会制造 N 个 1.5 秒的隧道空窗（见 ownership.transfer_guest 的 notify/restart）。
        await ownership.invalidate_caches()
        if any(item.get("frp_rules_suspended") for item in results):
            await frp.restart_if_running()

    if action == "migrate" and ok_count:
        # 迁移把归属记录从旧节点搬到了新节点（见 ownership.move_guest）：按「人」
        # 分档的读数（仪表盘 / 额度 / 搜索）里，旧位置那批已经不该再算了。
        await ownership.invalidate_caches()

    return {
        "action": action,
        "total": len(results),
        "ok": ok_count,
        "failed": len(results) - ok_count,
        "results": results,
    }
