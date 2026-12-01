"""规格变更（改核数 / 改内存 / 扩系统盘）。

为什么单独一个模块而不是塞进 ``routers/vms.py`` 与 ``routers/lxc.py``：

* **规划是纯函数**。改一台机器要同时回答「配置里该写什么」「盘要不要扩」
  「哪些项需要重启才生效」「哪些操作必须先拦住」——这些判断与 HTTP 无关，
  放在这里可以直接对着 dict 单测，不必把一台 PVE 扯进用例。
* **批量与单台共用同一条执行路径**。批量里的每一台都要先读配置、再预检、
  再改配置、再扩盘；把顺序写两遍迟早有一边漏掉额度或漏掉等任务。

几条硬边界（与产品决策一致）：

* **磁盘只能增不能减**。PVE 不支持缩盘；选的预设规格盘比当前小就**保持原盘**，
  只改核数与内存（界面上会把这句话写在卡片上）。自定义模式直接填一个更小的
  盘则拒绝 —— 那不是「保持」，是用户以为能缩。
* **核数 / 内存的变更对虚拟机要重启才生效**。配置会立刻写进 PVE，但客户机
  里还是旧值；改完给一条 ``reboot_required``，用户勾了「变更后立即重启」才会
  顺手重启（容器不需要，cgroup 热更新）。
* **额度只查一次**。核数、内存、磁盘三项一次 ``enforce_grow`` 一起算，
  先查后改；第 5 步失败没有任何副作用，第 6 步失败则明确告诉用户前半段已生效。

审计动作：``vm.spec.change`` / ``ct.spec.change``，detail 里同时记 from / to 与
每一步的 UPID —— 事后要回答「这台机器为什么变成 4 核」只能靠这一条。
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

from . import quota, security, specs, vmconfig
from .pve import ProxmoxError, task_exit_ok

logger = logging.getLogger(__name__)

#: 配置已写入但运行中的虚拟机还没重启 —— 客户机里仍是旧核数 / 旧内存
WARN_REBOOT = "reboot_required"
#: 系统盘已扩容，客户机内的文件系统还要自己长（``resize2fs`` / 磁盘管理）
WARN_FS_GROW = "fs_grow_in_guest"
#: 内存调小了，客户机内的应用可能被 OOM 杀掉
WARN_MEM_DOWN = "memory_decrease_oom_risk"
#: 原 sockets > 1 且新核数不能被它整除，只能把 sockets 折回 1
WARN_SOCKETS = "sockets_adjusted"
#: 内存降到比气球保留量还小时，气球值被一起压到新内存
WARN_BALLOON = "balloon_clamped"
#: 新核数小于 ``vcpus`` 时，``vcpus`` 被压到新核数（否则 PVE 拒绝）
WARN_VCPUS = "vcpus_clamped"
#: 配置里的系统盘没有写容量，无法判断「是不是在缩容」
WARN_DISK_UNKNOWN = "disk_size_unknown"
#: 找不到系统盘（整台机器没有磁盘），扩容这一步被跳过
WARN_DISK_MISSING = "disk_not_found"

#: 没有 ``bootdisk`` / ``boot`` 时的系统盘猜测顺序（与 PVE 默认总线顺序一致）
SYSTEM_DISK_ORDER = ("scsi0", "virtio0", "sata0", "ide0")


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _warn(code: str, **params: Any) -> Dict[str, Any]:
    return {"code": code, **{k: v for k, v in params.items() if v is not None}}


def _boot_order(config: Dict[str, Any]) -> List[str]:
    """``boot: order=scsi0;ide2`` → ``["scsi0", "ide2"]``（兼容裸设备列表）。"""
    raw = str(config.get("boot") or "").strip()
    if not raw:
        return []
    body = raw
    if "=" in raw:
        for part in raw.split(","):
            if part.strip().startswith("order="):
                body = part.split("=", 1)[1]
                break
        else:
            return []
    return [item.strip() for item in body.split(";") if item.strip()]


def _disk_entry_gb(config: Dict[str, Any], interface: str) -> Optional[float]:
    return vmconfig.disk_value_gb(config.get(interface))


def vm_system_disk(config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """定位虚拟机的系统盘。

    顺序：``bootdisk`` 显式指定 → ``boot: order=`` 里第一块真实磁盘 →
    ``scsi0 / virtio0 / sata0 / ide0`` 里第一块存在的盘 → 磁盘列表第一块。
    光驱 / cloud-init 盘已经由 :func:`vmconfig.parse_config_disks` 剔掉，
    所以 ``ide2`` 这类光驱不会把系统盘挤掉。
    """
    config = config or {}
    disks = vmconfig.parse_config_disks(config)
    if not disks:
        return None
    by_key = {str(item.get("interface")): item for item in disks}

    bootdisk = str(config.get("bootdisk") or "").strip()
    if bootdisk and bootdisk in by_key:
        return {**by_key[bootdisk], "gb": _disk_entry_gb(config, bootdisk)}

    for key in _boot_order(config):
        if key in by_key:
            return {**by_key[key], "gb": _disk_entry_gb(config, key)}

    for key in SYSTEM_DISK_ORDER:
        if key in by_key:
            return {**by_key[key], "gb": _disk_entry_gb(config, key)}

    first = disks[0]
    interface = str(first.get("interface"))
    return {**first, "gb": _disk_entry_gb(config, interface)}


def ct_system_disk(config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """容器的系统盘固定叫 ``rootfs``。"""
    config = config or {}
    if not str(config.get("rootfs") or ""):
        return None
    entry = vmconfig.parse_lxc_rootfs(config)
    return {**entry, "gb": _disk_entry_gb(config, "rootfs")}


def _disk_plan(
    disk: Optional[Dict[str, Any]],
    disk_gb: Optional[int],
    *,
    grow_warns_fs: bool,
) -> tuple[Optional[Dict[str, Any]], Optional[str], List[Dict[str, Any]]]:
    """算磁盘这一步；返回 ``(step, error, warnings)``。

    ``step`` 为 ``None`` 表示不用动盘（没填、盘一样大、或者要缩 —— 缩容由调用
    方先决定是「保持」还是「拒绝」，这里只认「不小于当前」）。
    """
    warnings: List[Dict[str, Any]] = []
    if disk_gb is None:
        return None, None, warnings
    if disk is None:
        warnings.append(_warn(WARN_DISK_MISSING))
        return None, None, warnings

    interface = str(disk.get("interface"))
    current = disk.get("gb")
    if current is None:
        # 拿不到当前容量就没法判断缩容：照用户填的数扩，但要如实说明
        warnings.append(_warn(WARN_DISK_UNKNOWN, disk=interface))
        target = float(disk_gb)
    else:
        if float(disk_gb) < float(current):
            return (
                None,
                f"系统盘当前 {current:g}G，不能缩小到 {disk_gb}G。"
                "PVE 不支持缩盘；如果只是想降 CPU / 内存，请保持磁盘不变。",
                warnings,
            )
        target = float(disk_gb)
        if target == float(current):
            return None, None, warnings

    if grow_warns_fs:
        warnings.append(_warn(WARN_FS_GROW, disk=interface, from_gb=current))
    return (
        {
            "interface": interface,
            "from_gb": current,
            "to_gb": target,
            "size": f"{int(round(target))}G",
        },
        None,
        warnings,
    )


def _cpu_plan(
    *,
    current_cores: int,
    current_sockets: int,
    target_cores: Optional[int],
    has_sockets: bool,
) -> tuple[Dict[str, Any], int, int, List[Dict[str, Any]]]:
    """核数与 sockets 的落位。返回 ``(payload, 目标核数, 目标 sockets, warnings)``。

    PVE 的核数口径是 ``cores × sockets``。能整除就保留原 sockets（只动
    ``cores``）；不能整除时折回 ``sockets=1, cores=目标`` —— 这是唯一能把
    「总核数」精确落成目标值的写法，但总线拓扑会变，必须提示。
    """
    warnings: List[Dict[str, Any]] = []
    payload: Dict[str, Any] = {}
    sockets = max(1, current_sockets)
    target = current_cores if target_cores is None else int(target_cores)
    if target == current_cores:
        return payload, current_cores, sockets, warnings

    if not has_sockets:
        payload["cores"] = target
        return payload, target, 1, warnings

    if target % sockets == 0 and target >= sockets:
        payload["cores"] = target // sockets
        return payload, target, sockets, warnings

    if sockets != 1:
        warnings.append(_warn(WARN_SOCKETS, sockets=sockets, cores=target))
    payload["cores"] = target
    payload["sockets"] = 1
    return payload, target, 1, warnings


def plan_vm_change(
    config: Dict[str, Any],
    cores: Optional[int] = None,
    memory_mb: Optional[int] = None,
    disk_gb: Optional[int] = None,
) -> Dict[str, Any]:
    """规划一次虚拟机规格变更（纯函数，不碰 PVE）。

    返回::

        {
          "payload": {...},          # 直接交给 qemu_set_config 的键
          "cores": 4,                # 变更后的总核数（cores × sockets）
          "sockets": 1,
          "memory_mb": 4096,
          "disk": {...} | None,      # 扩容那一步
          "warnings": [{"code": ...}],
          "errors": ["..."],         # 非空 = 不能执行
          "changed": True,
        }
    """
    config = config or {}
    errors: List[str] = []
    warnings: List[Dict[str, Any]] = []

    sockets = max(1, _int(config.get("sockets"), 1))
    current_cores = max(1, _int(config.get("cores"), 1)) * sockets
    current_memory = _int(config.get("memory"), 0)

    target_cores = current_cores if cores is None else int(cores)
    target_memory = current_memory if memory_mb is None else int(memory_mb)

    if target_cores < 1 or target_cores > specs.MAX_CORES:
        errors.append(f"核数需要在 1 ~ {specs.MAX_CORES} 之间")
    if target_memory < specs.MIN_MEMORY or target_memory > specs.MAX_MEMORY:
        errors.append(
            f"内存需要在 {specs.MIN_MEMORY} MB ~ "
            f"{specs.MAX_MEMORY // 1024} GB 之间"
        )

    payload, next_cores, next_sockets, cpu_warnings = _cpu_plan(
        current_cores=current_cores,
        current_sockets=sockets,
        target_cores=target_cores,
        has_sockets=True,
    )
    warnings.extend(cpu_warnings)

    if target_memory != current_memory:
        payload["memory"] = target_memory
        if target_memory < current_memory:
            warnings.append(
                _warn(WARN_MEM_DOWN, from_mb=current_memory, to_mb=target_memory)
            )
        balloon = _int(config.get("balloon"), 0)
        if balloon and balloon > target_memory:
            payload["balloon"] = target_memory
            warnings.append(
                _warn(WARN_BALLOON, from_mb=balloon, to_mb=target_memory)
            )

    # vcpus 是「启动几个 vCPU」，不能超过 cores，否则 PVE 直接拒绝整次更新
    vcpus = _int(config.get("vcpus"), 0)
    if vcpus and vcpus > next_cores:
        payload["vcpus"] = next_cores
        warnings.append(_warn(WARN_VCPUS, from_count=vcpus, to_count=next_cores))

    disk, disk_error, disk_warnings = _disk_plan(
        vm_system_disk(config), disk_gb, grow_warns_fs=True
    )
    warnings.extend(disk_warnings)
    if disk_error:
        errors.append(disk_error)

    return {
        "payload": payload,
        "cores": next_cores,
        "sockets": next_sockets,
        "memory_mb": target_memory,
        "disk": disk,
        "warnings": warnings,
        "errors": errors,
        "changed": bool(payload) or disk is not None,
    }


def plan_ct_change(
    config: Dict[str, Any],
    cores: Optional[int] = None,
    memory_mb: Optional[int] = None,
    disk_gb: Optional[int] = None,
) -> Dict[str, Any]:
    """规划一次容器规格变更。容器没有 sockets，``cores`` 就是核数本身。"""
    config = config or {}
    errors: List[str] = []
    warnings: List[Dict[str, Any]] = []

    current_cores = max(1, _int(config.get("cores"), 1))
    current_memory = _int(config.get("memory"), 0)

    target_cores = current_cores if cores is None else int(cores)
    target_memory = current_memory if memory_mb is None else int(memory_mb)

    if target_cores < 1 or target_cores > specs.MAX_CORES:
        errors.append(f"核数需要在 1 ~ {specs.MAX_CORES} 之间")
    if target_memory < specs.MIN_MEMORY or target_memory > specs.MAX_MEMORY:
        errors.append(
            f"内存需要在 {specs.MIN_MEMORY} MB ~ "
            f"{specs.MAX_MEMORY // 1024} GB 之间"
        )

    payload: Dict[str, Any] = {}
    if target_cores != current_cores:
        payload["cores"] = target_cores
    if target_memory != current_memory:
        payload["memory"] = target_memory
        if target_memory < current_memory:
            warnings.append(
                _warn(WARN_MEM_DOWN, from_mb=current_memory, to_mb=target_memory)
            )

    disk, disk_error, disk_warnings = _disk_plan(
        ct_system_disk(config), disk_gb, grow_warns_fs=False
    )
    warnings.extend(disk_warnings)
    if disk_error:
        errors.append(disk_error)

    return {
        "payload": payload,
        "cores": target_cores,
        "sockets": 1,
        "memory_mb": target_memory,
        "disk": disk,
        "warnings": warnings,
        "errors": errors,
        "changed": bool(payload) or disk is not None,
    }


def _is_template(config: Dict[str, Any]) -> bool:
    return str((config or {}).get("template") or "0").strip() in ("1", "True", "true")


def _running(status: Dict[str, Any]) -> bool:
    return str((status or {}).get("status") or "") == "running"


def _future(config: Dict[str, Any], kind: str) -> tuple[int, int]:
    """当前总核数 / 内存（虚拟机按 cores × sockets 折算）。"""
    if kind == "vm":
        sockets = max(1, _int(config.get("sockets"), 1))
        return max(1, _int(config.get("cores"), 1)) * sockets, _int(config.get("memory"), 0)
    return max(1, _int(config.get("cores"), 1)), _int(config.get("memory"), 0)


async def describe(
    client: Any,
    kind: str,
    node: str,
    vmid: int,
    config: Optional[Dict[str, Any]] = None,
    status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """规格变更弹窗需要的现状读数。"""
    is_vm = kind == "vm"
    if config is None:
        try:
            config = (
                await client.qemu_config(node, vmid)
                if is_vm
                else await client.lxc_config(node, vmid)
            ) or {}
        except ProxmoxError as exc:
            raise HTTPException(
                status_code=exc.status_code if exc.status_code < 600 else 502,
                detail=exc.message,
            ) from exc
    if status is None:
        try:
            status = (
                await client.qemu_status(node, vmid)
                if is_vm
                else await client.lxc_status(node, vmid)
            ) or {}
        except ProxmoxError:
            # 状态读不到不影响改规格（配置才是判断依据），按「未知」处理
            status = {}

    cores, memory = _future(config, kind)
    disk = vm_system_disk(config) if is_vm else ct_system_disk(config)
    disk_gb = disk.get("gb") if disk else None

    catalog = specs.for_kind(await specs.list_specs(), kind)
    matched = next(
        (
            item["id"]
            for item in catalog
            if int(item["cores"]) == cores
            and int(item["memory"]) == memory
            and (disk_gb is None or abs(float(item["disk"]) - float(disk_gb)) < 0.5)
        ),
        None,
    )

    return {
        "node": node,
        "vmid": int(vmid),
        "type": "qemu" if is_vm else "lxc",
        "current": {
            "cores": cores,
            "sockets": max(1, _int(config.get("sockets"), 1)) if is_vm else 1,
            "memory_mb": memory,
            "disk_gb": disk_gb,
            "disk": (disk or {}).get("interface"),
        },
        "system_disk": (
            {
                "interface": disk.get("interface"),
                "storage": disk.get("storage"),
                "size": disk.get("size") or "",
                "gb": disk_gb,
            }
            if disk
            else None
        ),
        "matched_spec_id": matched,
        "template": _is_template(config),
        "running": _running(status),
        "lock": str((status or {}).get("lock") or "") or None,
    }


def _spec_target(
    spec: Dict[str, Any], current_disk_gb: Optional[float]
) -> tuple[int, int, Optional[int]]:
    """把预设规格翻译成 (核数, 内存, 目标系统盘)。

    预设规格的盘比当前小 → 返回 ``current_disk_gb``（保持原盘，只改核数与内存）；
    否则用预设规格的盘（一样大就是不动，更大就是扩）。
    """
    target_disk = int(spec["disk"])
    if current_disk_gb is not None and float(target_disk) < float(current_disk_gb):
        target_disk = int(math.ceil(float(current_disk_gb)))
    return int(spec["cores"]), int(spec["memory"]), target_disk


async def _wait_step(
    client: Any, upid: Optional[str], node: str, *, what: str, timeout: float = 30.0
) -> None:
    """等一个 PVE 任务；失败 / 超时都翻译成 502。"""
    if not upid:
        return
    try:
        status = await client.wait_for_task(upid, node=node, timeout=timeout)
    except ProxmoxError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{what}任务未在预期时间内完成（{exc.message}），请到任务队列确认结果",
        ) from exc
    exitstatus = (status or {}).get("exitstatus")
    if not task_exit_ok(exitstatus):
        raise HTTPException(
            status_code=502,
            detail=f"{what}失败：{exitstatus or '任务没有返回结果'}",
        )


def _task_of(result: Any) -> Optional[str]:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        value = result.get("task")
        return str(value) if value else None
    return None


async def apply_change(
    client: Any,
    user: Dict[str, Any],
    request: Optional[Request],
    *,
    kind: str,
    node: str,
    vmid: int,
    cores: Optional[int] = None,
    memory_mb: Optional[int] = None,
    disk_gb: Optional[int] = None,
    spec_id: Optional[str] = None,
    restart_after: bool = False,
    record_audit: bool = True,
) -> Dict[str, Any]:
    """执行一次规格变更。

    顺序固定：读配置与状态 → 预检 → 额度（一次）→ 改核数 / 内存 → 扩盘 →
    （可选）重启 → 审计。第 5 步失败没有任何副作用；第 6 步失败时前半段已经
    生效，错误信息会明确说出来，不让用户以为整次都没发生。
    """
    is_vm = kind == "vm"
    prefix = "vm" if is_vm else "ct"
    action = f"{prefix}.spec.change"
    noun = "虚拟机" if is_vm else "容器"

    # 预设规格与自定义值走同一个接口，但「能改配置」不自动等于「能手填规格」。
    # 不带 spec_id、直接给核数 / 内存 / 磁盘时，要求独立的 xxx.config.custom。
    # 放在读 PVE 配置之前：没有权限的人不该触发任何远端请求。
    if not spec_id and any(
        value is not None for value in (cores, memory_mb, disk_gb)
    ):
        security.require_user_permission(user, f"{prefix}.config.custom")

    try:
        config = (
            await client.qemu_config(node, vmid)
            if is_vm
            else await client.lxc_config(node, vmid)
        ) or {}
        status = (
            await client.qemu_status(node, vmid)
            if is_vm
            else await client.lxc_status(node, vmid)
        ) or {}
    except ProxmoxError as exc:
        raise HTTPException(
            status_code=exc.status_code if exc.status_code < 600 else 502,
            detail=exc.message,
        ) from exc

    if _is_template(config):
        raise HTTPException(status_code=400, detail=f"模板不能变更规格，请先克隆成{noun}")
    lock = str((status or {}).get("lock") or "").strip()
    if lock:
        raise HTTPException(
            status_code=409,
            detail=f"{noun}上还有任务在进行（{lock}），请等它结束后再变更规格",
        )

    current_cores, current_memory = _future(config, kind)
    disk = vm_system_disk(config) if is_vm else ct_system_disk(config)
    current_disk_gb = disk.get("gb") if disk else None

    if spec_id:
        spec = await specs.get_spec(str(spec_id))
        if not spec or not specs.for_kind([spec], kind):
            raise HTTPException(
                status_code=400,
                detail=f"所选规格不存在或已不适用于该{noun}，请刷新后重新选择",
            )
        cores, memory_mb, disk_gb = _spec_target(spec, current_disk_gb)
    elif cores is None and memory_mb is None and disk_gb is None:
        raise HTTPException(status_code=400, detail="请提供目标规格或核数 / 内存 / 磁盘")

    plan = (
        plan_vm_change(config, cores, memory_mb, disk_gb)
        if is_vm
        else plan_ct_change(config, cores, memory_mb, disk_gb)
    )
    if plan["errors"]:
        raise HTTPException(status_code=400, detail=plan["errors"][0])
    if not plan["changed"]:
        raise HTTPException(
            status_code=400,
            detail=f"目标规格与当前一致（{plan['cores']} 核 / "
            f"{plan['memory_mb'] // 1024} GB 内存），没有需要变更的项",
        )

    running = _running(status)
    warnings: List[Dict[str, Any]] = list(plan["warnings"])
    if is_vm and plan["payload"] and running and not restart_after:
        warnings.append(_warn(WARN_REBOOT))

    disk_step: Optional[Dict[str, Any]] = plan["disk"]
    add: Dict[str, Any] = {}
    if disk_step and disk_step.get("to_gb") is not None:
        add["disk_gb"] = int(
            round(float(disk_step["to_gb"]) - float(disk_step.get("from_gb") or 0.0))
        )
    await quota.enforce_grow(
        user,
        request,
        prefix,
        action,
        node,
        vmid,
        add=add or None,
        after={"cores": plan["cores"], "memory_mb": plan["memory_mb"]},
    )

    before = {
        "cores": current_cores,
        "memory_mb": current_memory,
        "disk_gb": current_disk_gb,
    }
    after = {
        "cores": plan["cores"],
        "memory_mb": plan["memory_mb"],
        "disk_gb": (
            float(disk_step["to_gb"]) if disk_step else current_disk_gb
        ),
    }
    steps: List[Dict[str, Any]] = []

    # ---- 1. 核数 / 内存 -------------------------------------------------
    if plan["payload"]:
        setter = client.qemu_set_config if is_vm else client.lxc_set_config
        try:
            result = await setter(node, vmid, plan["payload"])
        except ProxmoxError as exc:
            if record_audit:
                await security.audit(
                    request, user, action, target=f"{node}/{vmid}",
                    result="failed",
                    detail={"from": before, "to": after, "config": plan["payload"],
                            "error": exc.message},
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"修改{noun}核数 / 内存失败：{exc.message}"
                    + (
                        "（虚拟机正在运行，PVE 不允许在线改这几项；请先关机后重试）"
                        if is_vm and running
                        else ""
                    )
                    + "（未做任何变更）"
                ),
            ) from exc
        upid = _task_of(result)
        try:
            await _wait_step(client, upid, node, what="修改核数 / 内存")
        except HTTPException as exc:
            if record_audit:
                await security.audit(
                    request, user, action, target=f"{node}/{vmid}",
                    result="failed",
                    detail={"from": before, "to": after, "config": plan["payload"],
                            "error": str(exc.detail)},
                )
            raise HTTPException(
                status_code=exc.status_code,
                detail=f"{exc.detail}（核数 / 内存可能未生效，请到任务队列确认）",
            ) from exc
        steps.append({"kind": "config", "task": upid})

    # ---- 2. 系统盘 -------------------------------------------------------
    last_task = steps[-1]["task"] if steps else None
    if disk_step:
        resize = client.qemu_resize if is_vm else client.lxc_resize
        try:
            result = await resize(
                node, vmid, str(disk_step["interface"]), str(disk_step["size"])
            )
        except ProxmoxError as exc:
            if record_audit:
                await security.audit(
                    request, user, action, target=f"{node}/{vmid}",
                    result="failed",
                    detail={"from": before, "to": after, "steps": steps,
                            "partial": True, "error": exc.message},
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"核数 / 内存已生效（{plan['cores']} 核 / "
                    f"{plan['memory_mb'] // 1024} GB），但系统盘扩容失败：{exc.message}"
                ),
            ) from exc
        upid = _task_of(result)
        try:
            await _wait_step(client, upid, node, what="系统盘扩容", timeout=120.0)
        except HTTPException as exc:
            if record_audit:
                await security.audit(
                    request, user, action, target=f"{node}/{vmid}",
                    result="failed",
                    detail={"from": before, "to": after, "steps": steps,
                            "partial": True, "error": str(exc.detail)},
                )
            raise HTTPException(
                status_code=exc.status_code,
                detail=(
                    f"核数 / 内存已生效（{plan['cores']} 核 / "
                    f"{plan['memory_mb'] // 1024} GB），但{exc.detail}"
                ),
            ) from exc
        steps.append({"kind": "disk", "task": upid})
        last_task = upid or last_task

    # ---- 3. 变更后重启 / 启动 -------------------------------------------
    restarted = False
    if restart_after:
        power = client.qemu_power if is_vm else client.lxc_power
        action_name = "reboot" if running else "start"
        try:
            result = await power(node, vmid, action_name)
        except ProxmoxError as exc:
            if record_audit:
                await security.audit(
                    request, user, action, target=f"{node}/{vmid}",
                    result="failed",
                    detail={"from": before, "to": after, "steps": steps,
                            "partial": True, "error": exc.message},
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"规格已变更，但{noun}{'重启' if running else '启动'}失败："
                    f"{exc.message}"
                ),
            ) from exc
        upid = _task_of(result)
        steps.append({"kind": "power", "action": action_name, "task": upid})
        last_task = upid or last_task
        restarted = True

    if record_audit:
        await security.audit(
            request, user, action, target=f"{node}/{vmid}",
            detail={
                "from": before,
                "to": after,
                "spec_id": spec_id or None,
                "config": plan["payload"] or None,
                "disk": disk_step or None,
                "restart_after": bool(restart_after),
                "steps": steps,
            },
        )

    return {
        "node": node,
        "vmid": int(vmid),
        "type": "qemu" if is_vm else "lxc",
        "task": last_task,
        "steps": steps,
        "applied": after,
        "warnings": warnings,
        "partial": False,
        "restarted": restarted,
    }
