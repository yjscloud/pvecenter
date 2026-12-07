"""快速部署默认镜像（面板侧配置）。

「快速部署」首屏只该摆管理员挑过的镜像，而不是拿全部模板按规则临时截几张。
这份配置就放在面板 settings KV 里，和 PVE 的模板本体分开：

* 虚拟机模板：``quick_deploy_templates:qemu``，身份是 ``connection_id + node + vmid``；
* 容器系统模板（vztmpl 文件）：``quick_deploy_templates:lxc``，身份是
  ``connection_id + node + volid``（文件没有 VMID）。

两者分开存：同名模板在 PVE 里本来就是两种东西，混在一张表里会让勾选互串。
值都是 ``{"templates": [条目, ...]}``。

每个条目的 ``key`` 就是**具体副本的身份键**：``connection_id + node +
vmid/volid``。旧配置把「家族 + 归一化名称」写进 key，会让两张同名但 VMID
不同的模板互相点亮；读取与保存时统一迁移成身份键，名称不再参与匹配。

``name`` / ``rootfs_gb`` / ``size`` 只是保存时的快照，仍用于模板页显示与
「名称 / 容量已变化」提示；**排序永远用接口返回的实时容量**，不用快照。

配置只决定「显示哪些镜像」，不决定顺序 —— 顺序由快速部署按容量升序算，
所以这里没有 order 字段。模板被删除、节点临时离线时条目不会被自动清掉：
一次网络抖动就清空管理员推荐是不可接受的，失效项由模板页显式清理。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from . import store

logger = logging.getLogger(__name__)

KIND_QEMU = "qemu"
KIND_LXC = "lxc"
KINDS = (KIND_QEMU, KIND_LXC)

KEY_BY_KIND = {
    KIND_QEMU: "quick_deploy_templates:qemu",
    KIND_LXC: "quick_deploy_templates:lxc",
}

#: 兼容旧调用方（默认按虚拟机模板读）与旧单测。
QUICK_TEMPLATES_KEY = KEY_BY_KIND[KIND_QEMU]

#: 保护上限：不是产品限制（快速部署显示几张由屏幕宽度决定），只防止误操作
#: 把整份模板库一次性写进 settings。settings.value 是 MySQL TEXT（64KB），
#: 80 条 × 截断后的字段仍留有余量；真正需要展示的张数由前端按屏幕宽度决定。
MAX_ENTRIES = 80

_MAX_NAME = 64
_MAX_TEXT = 256


def _key_for(kind: str) -> str:
    return KEY_BY_KIND.get(kind, QUICK_TEMPLATES_KEY)


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _positive_int(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _normalise(items: Any, kind: str = KIND_QEMU) -> List[Dict[str, Any]]:
    """把客户端提交的条目归一成可保存的形状。

    坏条目逐条丢弃而不是整份拒绝：模板刚被删除 / 节点离线时，管理员保存的
    其他条目仍然有意义。去重按「连接 + 节点 + 身份」—— 同一份副本在列表里
    只该出现一次；容器模板的 volid 在本地存储上可以跨节点重名，所以节点必须
    参与身份。
    """
    if not isinstance(items, list):
        return []
    result: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in items:
        # 路由层传进来的是 Pydantic 模型；单测 / 存量配置里是 dict。两者都收，
        # 否则一个 isinstance(dict) 就能让整份保存变成空列表。
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        elif hasattr(raw, "dict"):
            raw = raw.dict()
        if not isinstance(raw, dict):
            continue

        node = _text(raw.get("node"), _MAX_TEXT)
        connection_id = _text(raw.get("connection_id"), _MAX_TEXT)
        vmid = _positive_int(raw.get("vmid")) if kind == KIND_QEMU else None
        volid = _text(raw.get("volid"), _MAX_TEXT) if kind == KIND_LXC else ""
        if kind == KIND_QEMU and (not node or not vmid):
            continue
        if kind == KIND_LXC and not volid:
            continue
        # 共享存储上的 vztmpl 只从某一个节点登记；node 可以为空，身份退化为
        # 连接 + volid（后端按卷去重，本来也只有一条）。
        marker = str(vmid or "") if kind == KIND_QEMU else volid
        identity = (connection_id, node, marker)
        if identity in seen:
            continue
        seen.add(identity)

        entry: Dict[str, Any] = {
            "connection_id": connection_id,
            "node": node,
            "name": _text(raw.get("name"), _MAX_NAME),
            # 不照搬提交/存量配置里的 key：旧名称键会让同名模板互相点亮。
            # 统一由身份生成，读取旧配置时也顺手完成迁移。
            "key": "|".join(identity),
        }
        if kind == KIND_QEMU:
            entry["vmid"] = vmid
            entry["rootfs_gb"] = _positive_int(raw.get("rootfs_gb"))
        else:
            entry["volid"] = volid
            entry["size"] = _positive_int(raw.get("size"))
        result.append(entry)
        if len(result) >= MAX_ENTRIES:
            break
    return result


async def get_featured(kind: str = KIND_QEMU) -> List[Dict[str, Any]]:
    """读取默认镜像；未配置或配置损坏时返回空列表（= 快速部署回退现状）。"""
    raw = await store.get_setting(_key_for(kind))
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("快速部署默认镜像配置损坏，已忽略：%r", raw)
        return []
    if isinstance(data, dict):
        data = data.get("templates")
    return _normalise(data, kind)


async def save_featured(items: Any, kind: str = KIND_QEMU) -> List[Dict[str, Any]]:
    """整份替换并返回真正落库的条目。"""
    saved = _normalise(items, kind)
    await store.set_setting(
        _key_for(kind),
        json.dumps({"templates": saved}, ensure_ascii=False),
    )
    return saved
