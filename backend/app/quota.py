"""额度（quota）—— 两层，最终放行取两层里最严的那个。

**第一层：全局容量护栏**（本文件上半部分，配置键 ``vm_quota`` / ``lxc_quota``）

一份全局的**台数**上限，不区分用户：它回答的是「整个集群最多还能存在多少台机器」。
按 guest 类型各记一份，两份额度互相独立：

* ``vm``  —— 虚拟机额度（沿用旧键，升级后读数不变）
* ``lxc`` —— 容器额度

为什么要拆：原先只有一份总额度，且**把容器也数进去**。于是「想限制虚拟机
台数」会连带把容器一起锁死 —— 管理员填了 20，用户建了 20 个容器后连虚拟机
都建不出来，而界面上没人说得清这 20 是被谁吃掉的。拆开之后每一类各自记账，
列表页也就能各自显示「我这类还能建几台」。

它同时是运维的**一键关闸**：填 0 即立刻禁止所有普通用户下发。

**第二层：资源额度（resource pool）**（本文件下半部分，见 :data:`LIMIT_GROUPS`）

按**主体**分配的额度，维度从「台数」扩到核数 / 内存 / 磁盘 / 快照，并支持
「单台封顶」。取值分四层，整份覆盖（每层要么整份生效，要么继续往下继承）：

    用户级  ──▶  用户组（多组取最宽松）  ──▶  租户  ──▶  角色默认  ──▶  不限制

组的引入是为了「一群人共用一个上限」：人员变动只改成员表，不必逐人重配。

两层的关系是**叠加**而不是替代：全局那一层是集群护栏，这一层是分配。

其余的取舍沿用原实现：

* **未设置 = 不限制**。存量部署装上这个功能不该突然被锁死，管理员显式填数才生效。
* **管理员不受限**。配额是给「下发」行为兜底的；真到上限时把管理员一起锁住，
  只会让谁都动不了手（清理、扩容都需要管理员）。
* **全局台数护栏不含模板**。模板在 PVE 里确实占 VMID 与存储，但它是**下发能力的
  来源**，不是「谁在用名额」：把它算进上限，模板一多就会把额度吃光 ——「上限 20、
  已有 20 个模板」时一台机器都建不出来，而实际没有任何人占用名额。所以
  :func:`count_guests` / :func:`usage` / :func:`enforce_for_create` 统计的都是
  **非模板**的虚拟机和容器（判定见 :func:`is_template`）。
  注意：本文件下半部分「按人分配」那一层仍把模板计入核数 / 内存 / 磁盘 ——
  那里记的是预分配容量，模板同样占着盘，口径不同是有意的。
* **计数失败时拒绝并如实上报**（**仅第二层**）。这一点与第一层的旧行为（放行 +
  提示）**不同**，是有意分开的：额度既然按用户分配，就允许把它当作**硬边界**
  用（多租户场景），统计不准时放行等于把边界开在最不该开的地方。代价是 PVE
  抖动会暂时挡住下发，提示里会写清原因。第一层维持原样，因为它只是集群护栏，
  且它锁住的是**所有人**（含正常运维），放行更稳妥。
  两边唯一的共同例外是 ``0``：无论如何都拦。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, Request

from . import database, ownership, pvecache, security, store, tenants, usergroups
from .pve import (
    ProxmoxError,
    collection_targets,
    client_for_connection,
    get_client,
    parallel,
    requested_connection,
)
from .vmconfig import disk_size_to_gb

logger = logging.getLogger(__name__)

# 两类 guest：虚拟机与容器，各有一份额度与计数口径
GUEST_KINDS: Tuple[str, ...] = ("vm", "lxc")
QUOTA_KEYS: Dict[str, str] = {"vm": "vm_quota", "lxc": "lxc_quota"}
KIND_LABEL: Dict[str, str] = {"vm": "虚拟机", "lxc": "容器"}
# cluster/resources 里对应的 type（两者都算「一台机器」，但这里分账统计）
RESOURCE_TYPES: Dict[str, Tuple[str, ...]] = {"vm": ("qemu",), "lxc": ("lxc",)}

#: PVE 的「这是一台模板」标记。``cluster/resources`` 对 qemu 与 lxc 都给
#: ``template: 1``（容器模板也一样），所以判定只看这一个字段。
TEMPLATE_FLAG = "template"


def _flag(row: Dict[str, Any], key: str) -> bool:
    """读 PVE 的布尔标记：它可能是 ``1`` / ``0`` / ``True`` / ``"1"`` / ``None``。"""
    value = row.get(key)
    if isinstance(value, bool):
        return value
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def is_template(row: Dict[str, Any]) -> bool:
    """这一行读数是不是模板。

    全局台数护栏（:func:`count_guests`、:func:`usage`、:func:`enforce_for_create`）
    一律跳过模板：模板是管理员维护的下发来源，不是普通用户占用名额的机器。
    面板的模板页、列表接口照常显示它们，不受这里影响。
    """
    return _flag(row, TEMPLATE_FLAG)


def normalise_kind(kind: Optional[str]) -> str:
    """把外部传入的 kind 收进已知取值；不认识的一律当虚拟机。

    宁可当成虚拟机（旧行为）也不要抛 400：这个参数是从 URL 上来的，
    一个拼错的 kind 不该让配额读数整体报错。
    """
    text = str(kind or "").strip().lower()
    return text if text in QUOTA_KEYS else "vm"


def _key(kind: str) -> str:
    return QUOTA_KEYS[normalise_kind(kind)]


def label(kind: str) -> str:
    return KIND_LABEL[normalise_kind(kind)]


async def get_quota(kind: str = "vm") -> Optional[int]:
    """该类 guest 的总配额；``None`` 表示不限制（**默认值**）。

    读口径（三段，写入侧见 :func:`validate_quota`）：

    * 配置不存在 / 空串 —— 默认值「不限制」（``None``）。存量部署装上这个功能
      不该突然被锁死，管理员显式填数才生效；
    * 坏值（非整数）—— 按不限制处理并记一条 warning：一个坏配置不该把创建流程
      卡死，但也不能静默；
    * 负数 —— 按 ``0`` 处理（0 = 明确关闸，比负数更有意义）。
    """
    raw = await store.get_setting(_key(kind))
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except (TypeError, ValueError):
        logger.warning("%s 配置损坏，已按「不限制」处理：%r", _key(kind), raw)
        return None
    return value if value >= 0 else 0


def validate_quota(value: Optional[int]) -> Optional[int]:
    """上限值的校验规则 —— 写入口径只此一处，读口径见 :func:`get_quota`。

    * ``None`` = 不限制（删掉这条配置，回到默认值）；
    * ``0`` = 明确关闸：普通用户一台都不给建；
    * 负数直接拒绝 ——「负的上限」没有意义，放进去只会让后面的 ``used < quota``
      永远不成立，表现成「建不了但界面上限是 -1」。
    """
    if value is None:
        return None
    number = int(value)
    if number < 0:
        raise ValueError("配额不能为负数")
    return number


async def set_quota(kind: str, value: Optional[int]) -> Optional[int]:
    """设置该类配额；传 ``None`` 表示「不限制」（删掉这条配置）。"""
    checked = validate_quota(value)
    if checked is None:
        await store.delete_setting(_key(kind))
        return None
    await store.set_setting(_key(kind), str(checked))
    return checked


async def count_guests(kind: str = "vm") -> Tuple[int, Optional[str]]:
    """统计现有该类 guest 的台数（**不含模板**）。返回 ``(台数, 错误信息)``。

    口径与 ``GET /vms?type=all`` 一致（都用 ``cluster/resources``），唯一的差别
    就是模板：列表里照常显示，但这本账不算（见模块说明与 :func:`is_template`）。

    **与「按人分配」那一层共用同一份读数**（:func:`guest_rows`）：两者本来就是
    同一件事的两个视角（全平台 / 某个人），各拉一次 ``cluster_resources`` 既浪费，
    又可能因为两次拉取之间隔了几秒而给出**互相矛盾**的两个数字。

    顺带白拿 :data:`STATS_TTL` 的缓存：客户机列表页在轮询这个读数，原先每次都是
    「每个连接一次真实请求」。变更类接口会主动作废（见 :func:`invalidate`），
    所以缓存不会让刚建出来的机器看不见。
    """
    wanted = RESOURCE_TYPES[normalise_kind(kind)]
    rows, error = await guest_rows()
    return (
        sum(1 for row in rows if row.get("type") in wanted and not is_template(row)),
        error,
    )


async def usage(user: Dict[str, Any], kind: str = "vm") -> Dict[str, Any]:
    """给前端的读数：配额 / 已用 / 可下发 / 当前用户能不能建。

    **口径按当前用户作用域**（BUG-014）：普通用户看到的 ``used`` 是**自己名下**的
    台数，``quota`` / ``remaining`` 是**按人分配**给他的那份；集群全局护栏
    （``get_quota``）只用来判定 ``can_create``，不把全集群已用台数暴露给他 ——
    否则「剩余 13 台」既是假数（他名下只剩 4 台），又泄露了集群规模。

    能管理面板设置的人（``settings.manage``，含管理员）看到的仍是全局读数：
    设置页要用它回显「全平台已用 / 上限」。此时响应带 ``scope="global"``，并把
    同一份数字放进 ``global`` 子对象，前端据此明确标注「平台」而不是混作个人额度。

    ``can_create`` 永远是**两层取最严**：全局护栏满了或者个人额度用尽都返回
    ``false`` —— 这是创建按钮唯一的判据，不能因为展示口径变了而放宽。

    **全局 ``used`` 不含模板**（与 :func:`count_guests` 同一个口径）：设置页那句
    「当前已用 N 台」就是它，把模板数进去会让管理员按一个偏大的数字去调上限。
    模板台数单独放在 ``templates`` 里给管理端提示，不参与 ``remaining`` 计算。
    """
    name = normalise_kind(kind)
    group = KIND_GROUP[name]
    quota = await get_quota(name)

    # 一次读数同时供「全局」与「按人」两个视角使用：两次分别拉 cluster_resources
    # 既浪费，又可能在两次之间隔了几秒而给出互相矛盾的数字。
    rows, error = await guest_rows()
    wanted = RESOURCE_TYPES[name]
    # 全局护栏只数「能跑东西的机器」：模板不进这本账（见模块说明）。
    # 读数是共用的，所以在这里分开数，别去改行里的模板标记。
    global_used = 0
    template_count = 0
    for row in rows:
        if row.get("type") not in wanted:
            continue
        if is_template(row):
            template_count += 1
        else:
            global_used += 1
    global_remaining = None if quota is None else max(0, quota - global_used)
    global_room = quota is None or global_used < quota

    is_admin = security.is_admin(user)
    can_manage = security.has_user_permission(user, "settings.manage")
    username = str(user.get("username") or "")
    role = str(user.get("role") or "")

    # 名下用量与按人额度：管理员不受限，但仍要把读数算出来给 can_create 用
    if is_admin:
        personal_count: Optional[int] = None
        personal_used = global_used
        personal_room = True
        limits_source = SOURCE_NONE
    else:
        refs = await owned_refs_for(username)
        personal_used = int(summarise_usage(rows, refs)[group].get("count") or 0)
        limits, limits_source = await effective_limits(
            username, role, user.get("tenant_id")
        )
        personal_count = limits[group].get("count")
        personal_room = personal_count is None or personal_used < int(personal_count)

    can_create = (is_admin or global_room) and personal_room

    if can_manage:
        # 管理视角：顶层就是平台读数（设置页 / 管理员浮层直接使用）
        return {
            "kind": name,
            "label": label(name),
            "scope": "global",
            "quota": quota,
            "used": global_used,
            # 模板台数：不进上限，只用来在设置页把「已用」的统计范围说清楚
            "templates": template_count,
            "remaining": global_remaining,
            "limited": quota is not None,
            "can_create": can_create,
            "count_error": error,
            # 显式标注作用域：即便顶层已经是全局，前端也不必靠「当前登录人是不是
            # 管理员」去猜这个数字是谁的
            "global": {
                "quota": quota,
                "used": global_used,
                "templates": template_count,
                "remaining": global_remaining,
                "limited": quota is not None,
            },
        }

    # 普通用户：只回自己名下那一份。个人额度没配 = 这一层不限制（None），
    # 但全局护栏仍然通过 can_create 生效，并且不把护栏的数字带出去。
    personal_remaining = (
        None
        if personal_count is None
        else max(0, int(personal_count) - personal_used)
    )
    if not global_room:
        # 全局已经满了：即便个人额度不限，此刻也建不出来。给 0 而不是 None，
        # 让「还能建几台」给出一个明确的 0（不泄露集群总数）。
        personal_remaining = 0
    return {
        "kind": name,
        "label": label(name),
        "scope": "user",
        "quota": None if personal_count is None else int(personal_count),
        "used": personal_used,
        "remaining": personal_remaining,
        "limited": personal_count is not None or quota is not None,
        "can_create": can_create,
        "count_error": error,
        # 全局护栏单独标注，但只对能管理它的人展示数字；普通用户这里是 null
        "global": None,
        # 额度的来源（user / group / tenant / role / none），便于前端解释
        # 「这个 4 台是哪来的」
        "source": limits_source,
    }


async def enforce_for_create(
    user: Dict[str, Any],
    request: Request,
    kind: str = "vm",
    count: int = 1,
) -> None:
    """创建该类 guest 前调用；普通用户超限时抛 403。

    ``count`` 是本次要新增的台数：单台入口默认 1，批量入口传 N。全局台数护栏
    必须按「已用 + N」判断 —— 单台口径下 ``quota - used > 0`` 会让一批 50 台
    在只剩 1 个空位时整体放行（BUG 之外的批量超卖点）。

    「已用」来自 :func:`count_guests`，**不含模板** —— 与设置页回显的读数同一
    口径。否则管理员看到「已用 3 / 上限 20」却因为 17 个模板被拒，怎么都对不上。
    """
    name = normalise_kind(kind)
    need = max(1, int(count or 1))
    if security.is_admin(user):
        return

    quota = await get_quota(name)
    if quota is None:
        return

    used, _ = await count_guests(name)
    if quota - used >= need:
        return

    noun = label(name)
    await security.audit(
        request,
        user,
        f"{'lxc' if name == 'lxc' else 'vm'}.create",
        result="denied",
        detail={
            "reason": "quota",
            "kind": name,
            "quota": quota,
            "used": used,
            "requested": need,
        },
    )
    if quota <= 0:
        raise HTTPException(
            status_code=403, detail=f"管理员当前没有开放{noun}下发额度"
        )
    if need > 1:
        raise HTTPException(
            status_code=403,
            detail=(
                f"可下发{noun}数量不足：上限 {quota} 台，当前 {used} 台，"
                f"本次需要 {need} 台，请联系管理员"
            ),
        )
    raise HTTPException(
        status_code=403,
        detail=f"可下发{noun}数量已用尽（上限 {quota} 台，当前 {used} 台），请联系管理员",
    )


# ==========================================================================
# 资源额度（resource pool）：按主体分配的多维度额度
#
# 语义（改动前请先读一遍）：
#
# 1. **四层、整份覆盖**：用户级 → 组（多组取最宽松）→ 租户 → 角色默认 → 不限制。
#    注意是「整份覆盖」而不是逐字段合并 —— 某一层一旦配置，就整份生效，其中没填
#    的字段表示「这一项不限制」。否则「给某个用户解除角色设的核数上限」根本没法
#    表达：逐字段继承时 ``null`` 只能解释成「继续继承」，用户只能填一个大得离谱
#    的数字来绕过。多组是唯一的例外：组与组之间没有上下级，只能逐字段取最宽松
#    （见 :func:`merge_limits`）。
# 2. **配置存在 ≠ 字段有值**：整份配置存在 = 该用户不走继承；字段 ``null`` =
#    这一项不限制；``0`` = 明确禁止。只有「清除配置」才是回到继承上一层。
# 3. 本节只管**数据与读数**：存储、解析、分层取值、名下用量统计。拦截（把这些
#    数字变成 403）在后续步骤里接，接缝是 :func:`resource_report` 与
#    :func:`effective_limits`。
# ==========================================================================

#: 一类 guest 的额度字段。前四个是「名下总量」（累加），后三个是「单台封顶」。
_GUEST_LIMIT_FIELDS: Tuple[str, ...] = (
    "count",
    "cores",
    "memory_mb",
    "disk_gb",
    "max_cores",
    "max_memory_mb",
    "max_disk_gb",
)

#: 额度分组 → 字段清单。分组名与 :class:`app.schemas.QuotaLimitsIn` 一一对应。
LIMIT_GROUPS: Dict[str, Tuple[str, ...]] = {
    "vm": _GUEST_LIMIT_FIELDS,
    "ct": _GUEST_LIMIT_FIELDS,
    "snapshot": ("count", "per_guest"),
    # 主 IP 地址数：当前只统计 guest_ip 快照里的**主地址**（一台机器一条）。
    # 多网卡 / 多地址不在这一维度的口径内，见 docs 多租户计划。
    "ip": ("count",),
}

#: 额度分组 → 上半部分（也是 PVE）用的 guest 类型。
#: 上半部分沿用历史叫法 ``lxc``，归属 / 权限那一侧叫 ``ct``，换算只此一处 ——
#: 别在调用点各自硬编码，否则迟早有人把 ``ct`` 传进 :func:`get_quota`。
GROUP_GUEST_KIND: Dict[str, str] = {"vm": "vm", "ct": "lxc"}

#: 反向换算：上半部分的 guest 类型（``vm`` / ``lxc``）→ 额度分组（``vm`` / ``ct``）。
#:
#: :func:`usage` 的入参是前者，而 :func:`summarise_usage` / :func:`effective_limits`
#: 的键是后者。**不能**直接拿 ``"lxc"`` 去索引 :data:`GROUP_GUEST_KIND` —— 那张表的
#: 键是 ``vm`` / ``ct``，``GROUP_GUEST_KIND["lxc"]`` 会抛 ``KeyError: 'lxc'``，
#: 表现为「保存容器额度时服务器内部错误：'lxc'」（``/config/lxc-quota``、
#: ``/lxc/quota`` 两条路都会踩到）。
KIND_GROUP: Dict[str, str] = {kind: group for group, kind in GROUP_GUEST_KIND.items()}

#: 额度来源：给前端解释「这个数字是哪一层给的」
SOURCE_USER = "user"
SOURCE_GROUP = "group"
SOURCE_TENANT = "tenant"
SOURCE_ROLE = "role"
SOURCE_NONE = "none"

#: 额度可以挂在哪些主体上（``scope_quota.scope_type``）。
#:
#: ``role`` 刻意**不在**其中：角色默认额度一直存在 ``roles.quota`` 列里，那是
#: 升级前就有的唯一写入口；搬进本表只会多出一份要同步的账。继承链里的角色这一
#: 层仍由 :func:`get_role_limits` 读。
SCOPE_USER = "user"
SCOPE_GROUP = "group"
SCOPE_TENANT = "tenant"
SCOPE_TYPES: Tuple[str, ...] = (SCOPE_USER, SCOPE_GROUP, SCOPE_TENANT)

SCHEMA = """
CREATE TABLE IF NOT EXISTS scope_quota (
    -- 主体类型：user / group / tenant（见 SCOPE_TYPES）
    scope_type VARCHAR(16) NOT NULL,
    -- 主体 id：用户名 / 组 id / 租户 id。三者各自全局唯一，不需要再加前缀列
    scope_id   VARCHAR(64) NOT NULL,
    quota      TEXT        NOT NULL,
    updated    BIGINT      NOT NULL,
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_type, scope_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 升级前唯一的额度表。新代码只写不读（读一律走 scope_quota），保留它是因为
-- 滚动升级期间老进程、外部脚本仍可能读这张表；双写让两边始终一致。
CREATE TABLE IF NOT EXISTS user_quota (
    username   VARCHAR(64) NOT NULL,
    quota      TEXT        NOT NULL,
    updated    BIGINT      NOT NULL,
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    PRIMARY KEY (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    """建额度表，并把存量 ``user_quota`` 一次性搬进 ``scope_quota``。

    ``INSERT IGNORE`` 让迁移可以重复执行：已经搬过的行不会被旧值覆盖，管理员
    升级后在 ``scope_quota`` 里改过的配置也不会被下一次启动冲掉。

    ``roles.quota`` 列**不**在这里补：roles 是面板核心表，补列统一收在
    :func:`app.store.init_db`（它先于本函数执行）。
    """
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.execute(
            "INSERT IGNORE INTO scope_quota"
            " (scope_type, scope_id, quota, updated, updated_by)"
            " SELECT ?, username, quota, updated, updated_by FROM user_quota",
            (SCOPE_USER,),
        )
        await db.commit()


def empty_limits() -> Dict[str, Dict[str, Optional[int]]]:
    """一份「全都不限制」的额度（每个字段都是 ``None``）。"""
    return {
        group: {field: None for field in fields} for group, fields in LIMIT_GROUPS.items()
    }


def normalise_limits(raw: Any) -> Dict[str, Dict[str, Optional[int]]]:
    """把任意输入收成规范的额度结构。

    取舍与 :func:`get_quota` 一致：**坏值当没配**，不抛错 —— 这份数据可能来自
    库里被手工改过的 JSON，一个坏字段不该让整个额度体系报错。负数按 0 处理
    （0 = 明确禁止，比负数更有意义）。
    """
    out = empty_limits()
    if not isinstance(raw, dict):
        return out
    for group, fields in LIMIT_GROUPS.items():
        section = raw.get(group)
        if not isinstance(section, dict):
            continue
        for field in fields:
            value = section.get(field)
            if value is None or value == "":
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            out[group][field] = max(0, number)
    return out


def add_delta(
    base: Any, delta: Any
) -> Tuple[Dict[str, Dict[str, Optional[int]]], List[Tuple[str, str]], List[Tuple[str, str]]]:
    """把一份「增量」加到基准额度上。

    返回 ``(目标额度, 生效的项, 被忽略的项)``：

    * 增量为 ``None`` / ``0`` 的项不参与（这一项不变）；
    * 基准为 ``None``（该项不限制）时忽略增量 —— 「不限制再加 2」仍然是
      「不限制」，把它当成有限值反而会凭空收窄申请人的额度；
    * 基准为 0 时增量从 0 起算（例如「从禁止放行到 2 台」）。

    目标额度一定是一份完整的、已规范化的额度：审批通过后整份写入用户层。
    """
    target = normalise_limits(base)
    applied: List[Tuple[str, str]] = []
    ignored: List[Tuple[str, str]] = []
    if not isinstance(delta, dict):
        return target, applied, ignored
    for group, fields in LIMIT_GROUPS.items():
        section = delta.get(group)
        if not isinstance(section, dict):
            continue
        for field in fields:
            raw = section.get(field)
            if raw is None or raw == "":
                continue
            try:
                increment = int(raw)
            except (TypeError, ValueError):
                continue
            if increment <= 0:
                continue
            current = target[group].get(field)
            if current is None:
                ignored.append((group, field))
                continue
            target[group][field] = int(current) + increment
            applied.append((group, field))
    return target, applied, ignored


def provided_limits(raw: Any) -> Optional[Dict[str, Dict[str, Optional[int]]]]:
    """把请求里的额度收成「一份结构」或 ``None``。

    全部字段都没填 == 没设置（``None``），注册出来的账号继续继承角色额度；
    只要有一格填了（含 0），就整份落库 —— 与 :func:`set_user_limits` 的语义
    一致：空对象是「显式全不限制」，会盖掉角色默认，不能拿它当「没填」。
    """
    if raw is None:
        return None
    data = raw.model_dump() if hasattr(raw, "model_dump") else raw
    limits = normalise_limits(data)
    if not any(
        value is not None for group in limits.values() for value in group.values()
    ):
        return None
    return limits


def _decode_limits(text: Any) -> Dict[str, Dict[str, Optional[int]]]:
    try:
        raw = json.loads(text or "{}")
    except (TypeError, ValueError):
        logger.warning("额度配置损坏，已按「全都不限制」处理：%r", text)
        raw = {}
    return normalise_limits(raw)


def _configured_limits(raw: Any) -> Optional[Dict[str, Dict[str, Optional[int]]]]:
    """把库里的一格额度解析成额度；``NULL`` / 空串 = **没有这份配置**。

    与「存了一份空 JSON（``{}``）」的区别是整套分层取值的地基：前者表示本层不
    生效、继续往下继承，后者表示本层生效且就是不限制。这两者要是混了，
    「清除配置」和「显式不限制」就再也分不开了。
    """
    if raw is None or raw == "":
        return None
    return _decode_limits(raw)


def _limits_result(
    raw: Any = None,
    updated: Any = None,
    updated_by: Any = "",
) -> Dict[str, Any]:
    """额度行 → 统一返回结构。``raw`` 为 NULL / 空 = 这一层没配过。"""
    parsed = _configured_limits(raw)
    if parsed is None:
        return {"configured": False, "quota": None, "updated": None, "updated_by": ""}
    return {
        "configured": True,
        "quota": parsed,
        "updated": float(updated or 0) if updated is not None else None,
        "updated_by": str(updated_by or ""),
    }


def _clean_scope(scope_type: Any, scope_id: Any) -> Tuple[str, str]:
    """把主体类型 / id 收成 ``(type, id)``；不认识的一律当「没配」。

    租户 id 统一小写，与 :func:`app.tenants.normalise_id` 一致 —— 否则同一租户
    写成 ``T1`` 与 ``t1`` 会变成两份互不相认的额度。用户名与组 id 保持原样：
    前者大小写敏感，后者自带 ``g-`` 前缀且生成时已是小写。
    """
    kind = str(scope_type or "").strip().lower()
    ident = str(scope_id or "").strip()
    if kind not in SCOPE_TYPES or not ident:
        return "", ""
    if kind == SCOPE_TENANT:
        ident = ident.lower()
    return kind, ident


async def get_scope_limits(scope_type: str, scope_id: str) -> Dict[str, Any]:
    """读某个主体（用户 / 组 / 租户）自己的额度。没配过 → ``configured=False``。"""
    kind, ident = _clean_scope(scope_type, scope_id)
    if not ident:
        return _limits_result()
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT quota, updated, updated_by FROM scope_quota"
            " WHERE scope_type = ? AND scope_id = ?",
            (kind, ident),
        )
        row = await cursor.fetchone()
    if row is None:
        return _limits_result()
    return _limits_result(row["quota"], row["updated"], row["updated_by"])


async def set_scope_limits(
    scope_type: str, scope_id: str, limits: Optional[Dict[str, Any]], actor: str = ""
) -> Dict[str, Any]:
    """写 / 清除某个主体的额度。

    ``limits=None`` = 删掉这一层的配置，让主体回到继承下一层 —— 与「写一份字段
    全空的额度」（显式不限制，会盖掉下一层）**不同**。这条区分是整个继承链的
    地基，别把两者混成一件事。
    """
    kind, ident = _clean_scope(scope_type, scope_id)
    if not ident:
        raise ValueError(f"不认识的主体：{scope_type}/{scope_id}")
    if limits is None:
        async with database.connect() as db:
            await db.execute(
                "DELETE FROM scope_quota WHERE scope_type = ? AND scope_id = ?",
                (kind, ident),
            )
            if kind == SCOPE_USER:
                # 双写旧表：清理时两边一起删，下一次启动的 INSERT IGNORE 才
                # 不会把刚清掉的配置从 user_quota 复活
                await db.execute(
                    "DELETE FROM user_quota WHERE username = ?", (ident,)
                )
            await db.commit()
        return await get_scope_limits(kind, ident)

    payload = json.dumps(normalise_limits(limits), ensure_ascii=False)
    now = int(time.time())
    async with database.connect() as db:
        await db.execute(
            database.upsert_sql(
                "scope_quota",
                ["scope_type", "scope_id", "quota", "updated", "updated_by"],
                ["scope_type", "scope_id"],
                ["quota", "updated", "updated_by"],
            ),
            (kind, ident, payload, now, str(actor or "")),
        )
        if kind == SCOPE_USER:
            # 新代码只读 scope_quota；旧表同步是为了滚动升级期间老进程与外部
            # 脚本仍能读到同一份配置。只写不读，两边不会互相覆盖。
            await db.execute(
                database.upsert_sql(
                    "user_quota",
                    ["username", "quota", "updated", "updated_by"],
                    ["username"],
                    ["quota", "updated", "updated_by"],
                ),
                (ident, payload, now, str(actor or "")),
            )
        await db.commit()
    return await get_scope_limits(kind, ident)


async def all_scope_limits(
    scope_type: str,
) -> Dict[str, Optional[Dict[str, Dict[str, Optional[int]]]]]:
    """某一类主体的额度一次读完，返回 ``{主体 id: 额度 或 None}``。

    给额度总览与告警巡检用：逐人查库是 N 次往返，而这里只要一次。
    """
    kind = str(scope_type or "").strip().lower()
    if kind not in SCOPE_TYPES:
        return {}
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT scope_id, quota FROM scope_quota WHERE scope_type = ?", (kind,)
        )
        rows = await cursor.fetchall()
    return {str(row["scope_id"]): _configured_limits(row["quota"]) for row in rows}


async def _scope_limits_map(
    scope_type: str, ids: List[str]
) -> Dict[str, Optional[Dict[str, Dict[str, Optional[int]]]]]:
    """给定一批主体 id，一次读出其中**有配置**的那些。"""
    kind = str(scope_type or "").strip().lower()
    wanted = [str(item).strip() for item in ids if str(item or "").strip()]
    if kind not in SCOPE_TYPES or not wanted:
        return {}
    marks = ", ".join("?" for _ in wanted)
    async with database.connect() as db:
        cursor = await db.execute(
            f"SELECT scope_id, quota FROM scope_quota"
            f" WHERE scope_type = ? AND scope_id IN ({marks})",
            (kind, *wanted),
        )
        rows = await cursor.fetchall()
    return {str(row["scope_id"]): _configured_limits(row["quota"]) for row in rows}


async def get_user_limits(username: str) -> Dict[str, Any]:
    """读某个用户的用户级额度（兼容旧名，数据在 ``scope_quota`` 里）。"""
    return await get_scope_limits(SCOPE_USER, username)


async def set_user_limits(
    username: str, limits: Optional[Dict[str, Any]], actor: str = ""
) -> Dict[str, Any]:
    """写 / 清除某个用户的额度。

    ``limits=None`` = 删掉这份配置，该用户回到继承下一层 —— 这与「写一份字段
    全空的额度」**不同**：后者是「显式不限制」，会盖掉下一层。

    **双写 ``user_quota``**：新代码只读 ``scope_quota``，但滚动升级时老进程与
    外部脚本仍可能读旧表。同步逻辑收在 :func:`set_scope_limits`（只对 ``user``
    这一类生效），这里只保留旧函数名，免得两处各写一份迟早漂掉。
    """
    return await set_scope_limits(SCOPE_USER, username, limits, actor)


async def get_role_limits(role_id: Optional[str]) -> Dict[str, Any]:
    """读角色默认额度。角色不存在 / 该角色没配过 → ``configured=False``。"""
    if not role_id:
        # 注意是「没有这一层」，不是 `_limits_result(False)`：后者会被
        # `_configured_limits` 当成一份「显式不限制」的空配置，于是没有角色的人
        # 也会被标成 source=role。
        return _limits_result()
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT quota FROM roles WHERE id = ?", (str(role_id),)
        )
        row = await cursor.fetchone()
    if row is None:
        return _limits_result()
    return _limits_result(row["quota"])


async def set_role_limits(role_id: str, limits: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """写角色默认额度。``limits=None`` = 该角色没有默认额度。

    只更新 ``quota`` 一列：角色名 / 权限归 :func:`app.store.save_role` 管，
    它的 upsert 也不含 ``quota``，两边不会互相冲掉。
    """
    payload = (
        None if limits is None else json.dumps(normalise_limits(limits), ensure_ascii=False)
    )
    async with database.connect() as db:
        await db.execute(
            "UPDATE roles SET quota = ? WHERE id = ?", (payload, str(role_id))
        )
        await db.commit()
    return await get_role_limits(role_id)


def merge_limits(
    configured: List[Optional[Dict[str, Any]]],
) -> Dict[str, Dict[str, Optional[int]]]:
    """多组额度合成一份：**每个字段取最宽松的那一组**。

    这是 :mod:`app.usergroups` 里「一人多组取最宽松」约定在额度维度的落地
    （可见性是 OR，额度是取最大）。两条容易写错的边界：

    * ``None`` = 这一项不限制，它恒胜过任何数字 —— 只要有一个组没限制，合成
      结果就是没限制。把 ``None`` 当成「没配、跳过」会让「组 A 不限、组 B 限
      10 核」的人被莫名其妙地限到 10 核；
    * **只把有配置的组放进来**（调用方负责过滤 ``None``）。没配额的组不参与
      合成，否则每个组的缺省都会变成一次「不限」投票，等于把多组规则废掉。
    """
    pool = [normalise_limits(item) for item in configured if item is not None]
    merged = empty_limits()
    if not pool:
        return merged
    for group, fields in LIMIT_GROUPS.items():
        for field in fields:
            values = [item[group][field] for item in pool]
            if any(value is None for value in values):
                merged[group][field] = None
            else:
                merged[group][field] = max(
                    int(value) for value in values if value is not None
                )
    return merged


def resolve_inherited(
    user_limits: Optional[Dict[str, Any]],
    group_limits: Optional[List[Optional[Dict[str, Any]]]],
    tenant_limits: Optional[Dict[str, Any]],
    role_limits: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Optional[int]]], str]:
    """四层继承：用户 → 组（多组取最宽松）→ 租户 → 角色 → 不限制。

    返回 ``(生效额度, 来源)``，来源 ∈ ``user`` / ``group`` / ``tenant`` / ``role``
    / ``none``。每层都是**整份覆盖**：这一层有配置就整份生效，其中没填的字段
    表示「这一项不限制」；只有这一层没有配置才继续往下继承。

    ``group_limits`` 只该放**有配置**的组额度 —— 没配的组不参与投票（理由见
    :func:`merge_limits`）。
    """
    if user_limits is not None:
        return normalise_limits(user_limits), SOURCE_USER
    pool = [item for item in (group_limits or []) if item is not None]
    if pool:
        return merge_limits(pool), SOURCE_GROUP
    if tenant_limits is not None:
        return normalise_limits(tenant_limits), SOURCE_TENANT
    if role_limits is not None:
        return normalise_limits(role_limits), SOURCE_ROLE
    return empty_limits(), SOURCE_NONE


def resolve_limits(
    user_limits: Optional[Dict[str, Any]],
    role_limits: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Optional[int]]], str]:
    """旧的两层入口，保留给已有的测试与只认识「用户 / 角色」的调用方。

    新代码请用 :func:`resolve_inherited` 或 :func:`effective_limits` —— 它们还
    认识组与租户。这里刻意等价于「组、租户都没配」的四层解析，不另写一套规则。
    """
    return resolve_inherited(user_limits, [], None, role_limits)


async def _tenant_of(username: str, tenant: Optional[str] = None) -> str:
    """用户的租户 id；调用方给了就直接用（省一次查库）。"""
    text = str(tenant or "").strip().lower()
    if text:
        return text
    if not str(username or "").strip():
        return ""
    user = await store.get_user(username)
    return str((user or {}).get("tenant_id") or tenants.DEFAULT_TENANT_ID)


async def group_limits_of_user(
    username: str, tenant: Optional[str] = None
) -> List[Optional[Dict[str, Dict[str, Optional[int]]]]]:
    """该用户所在各组里**已配置**的额度（没配的组不参与继承）。

    ``tenant`` 目前不参与筛选：``user_group_members`` 的写入路径已经保证成员
    与组同租户（见 :func:`app.usergroups.add_member`），再加一道过滤只会掩盖
    数据问题。参数留着是为了与其它读取函数同形。
    """
    ids = await usergroups.group_ids_of_user(username)
    if not ids:
        return []
    rows = await _scope_limits_map(SCOPE_GROUP, ids)
    return [value for value in rows.values() if value is not None]


async def group_quota_details(username: str) -> List[Dict[str, Any]]:
    """该用户所在各组及其额度配置，给读数接口展示用。

    与 :func:`group_limits_of_user` 的区别只有一个：这里带组名与「配没配」，
    那边只要参与合成的额度。两者用同一个 :func:`_scope_limits_map` 读库，
    不会出现「生效值来自 A、界面显示 B」的分叉。
    """
    groups = await usergroups.groups_of_user(username)
    if not groups:
        return []
    quotas = await _scope_limits_map(SCOPE_GROUP, [str(g["id"]) for g in groups])
    out: List[Dict[str, Any]] = []
    for group in groups:
        parsed = quotas.get(str(group["id"]))
        out.append(
            {
                "id": str(group["id"]),
                "name": str(group.get("name") or ""),
                "tenant_id": str(group.get("tenant_id") or ""),
                "configured": parsed is not None,
                "quota": parsed,
            }
        )
    return out


async def resolve_detail(
    username: str, role: Optional[str] = None, tenant: Optional[str] = None
) -> Dict[str, Any]:
    """把一条继承链上的**每一层**都读出来，供读数接口解释来源。

    返回 ``limits`` / ``source`` 之外，还带上用户级行、角色行、租户行与所在组，
    界面据此画「这一层的配置 / 这一层没配」。拦截路径不要用它 —— 那里只需要
    最终的 ``(limits, source)``，多读组名与元数据纯属浪费。
    """
    user_row = await get_user_limits(username)
    groups = await group_quota_details(username)
    tenant_id = await _tenant_of(username, tenant)
    tenant_row = await get_scope_limits(SCOPE_TENANT, tenant_id)
    role_row = await get_role_limits(role)
    limits, source = resolve_inherited(
        user_row["quota"],
        [item["quota"] for item in groups if item["configured"]],
        tenant_row["quota"],
        role_row["quota"],
    )
    return {
        "limits": limits,
        "source": source,
        "user": user_row,
        "role": role_row,
        "tenant_id": tenant_id,
        "tenant": tenant_row,
        "groups": groups,
    }


async def effective_limits(
    username: str, role: Optional[str] = None, tenant: Optional[str] = None
) -> Tuple[Dict[str, Dict[str, Optional[int]]], str]:
    """某个用户最终生效的额度与来源。

    这是资源额度这一层对外的**唯一读口** —— 用量统计与拦截都从这里取额度，
    免得每个调用点自己拼四层。它**不含**第一层的全局护栏：那是另一个维度
    （全集群台数），由调用方另行取最严。

    ``tenant`` 是可选的省查库参数：调用方手里已经有用户行时（``user["tenant_id"]``）
    直接传进来，免得为了一个字段再查一次 ``users``。
    """
    user_row = await get_user_limits(username)
    if user_row["configured"]:
        # 热路径早退：用户级一配，下面三层根本不用读
        return normalise_limits(user_row["quota"]), SOURCE_USER
    group_pool = await group_limits_of_user(username, tenant)
    tenant_row = await get_scope_limits(SCOPE_TENANT, await _tenant_of(username, tenant))
    role_row = await get_role_limits(role)
    return resolve_inherited(
        None, group_pool, tenant_row["quota"], role_row["quota"]
    )


async def alert_recipients(username: str, tenant: Optional[str] = None) -> List[str]:
    """额度告警除本人之外还应通知谁：**组负责人 + 租户管理员**。

    额度不是只有用户自己关心：组额度 / 租户额度把人卡住时，能改配置的是组负责人
    与租户管理员。通知他们，额度告警才闭环；否则只有用户自己被拦在门外，而能
    动手的人一无所知。

    「组负责人」暂取组的 ``created_by``（建组人）—— ``user_groups`` 目前没有独立
    的负责人字段，创建者是最接近「这个组归谁管」的既有事实。以后组表加了 owner
    列，只改这一处。

    返回**不含本人**、去重、顺序稳定（组负责人在前，租户管理员在后）。用户不存在
    或没有租户时返回空表 —— 附加收件人本身不该成为告警的前置条件。
    """
    text = str(username or "").strip()
    if not text:
        return []
    out: List[str] = []
    for group in await usergroups.groups_of_user(text):
        owner = str(group.get("created_by") or "").strip()
        if owner and owner != text and owner not in out:
            out.append(owner)

    tenant_id = await _tenant_of(text, tenant)
    if tenant_id:
        for member in await store.list_users(tenant_id=tenant_id):
            name = str(member.get("username") or "").strip()
            if not name or name == text or name in out:
                continue
            if member.get("role") != security.TENANT_ADMIN_ROLE:
                continue
            if not member.get("enabled", True):
                continue
            out.append(name)
    return out



# ==========================================================================
# 用量统计：把「名下的机器」按额度维度累加起来
#
# 口径（与用户能看到 / 能操作的范围严格一致）：
#
# * **只数名下的**：归属表里没有记录的机器不计入（存量机器对普通用户本来就
#   不可见，见 ownership 的严格隔离）。管理员也一样按自己名下算 —— 他绕过额度，
#   读数只是参考。
# * **预分配而不是实际占用**：核数 / 内存 / 磁盘都取 PVE ``cluster/resources``
#   的 ``maxcpu`` / ``maxmem`` / ``maxdisk``（配置了多大），不是实际用了多少。
# * **含模板**：模板同样占核数、内存与磁盘 —— 这一层记的是预分配容量，模板一样
#   占着盘。它与上面「全局台数护栏不含模板」**有意不同**：那边问的是「还能跑几台
#   机器」，这边问的是「这个人占了多少容量」。
# ==========================================================================

#: 有「名下总量」用量的字段。其余字段（``max_*``）是单台封顶，没有累加值。
TOTAL_FIELDS: Tuple[str, ...] = ("count", "cores", "memory_mb", "disk_gb")

#: PVE 的客户机类型（``qemu`` / ``lxc``）→ 额度分组（``vm`` / ``ct``）。
#: 从上面既有的两张表派生，不另写一份映射 —— 命名有三套（PVE 的 ``qemu``、
#: 上半部分的 ``vm``、归属与权限的 ``ct``），多写一处就多一个出错的地方。
_KIND_TO_GROUP: Dict[str, str] = {
    pve_type: group
    for group, legacy_kind in GROUP_GUEST_KIND.items()
    for pve_type in RESOURCE_TYPES[legacy_kind]
}

#: 分配读数的缓存时长。创建之后紧接着再创建会落在同一个 TTL 内，所以**变更类接口
#: 必须调 :func:`invalidate`**（否则连续两次创建都能过额度校验）。
STATS_TTL = 5.0
_STATS_KEY = "quota:guest-rows"


def _int_field(row: Dict[str, Any], key: str) -> int:
    """取一个整数字段；缺 / 坏值按 0（PVE 各版本对可选字段的处理不一致）。"""
    try:
        return max(0, int(row.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _to_units(total_bytes: int, unit: int) -> int:
    """字节 → MB / GB，**四舍五入**。

    刻意不用向上取整：PVE 的卷常比申请的略大（LVM 按 4MiB 对齐），向上取整会把
    「申请 32G」的机器显示成 33G，用户按额度一算就莫名其妙超了。四舍五入保证
    「申请的整数就是看到的整数」，误差不超过半个单位。
    """
    return (int(total_bytes) + unit // 2) // unit


def bytes_to_gb(total_bytes: Any) -> int:
    """字节 → GB。用用量统计同一套取整规则 —— 校验和读数必须一个尺子。"""
    try:
        value = max(0, int(total_bytes or 0))
    except (TypeError, ValueError):
        value = 0
    return _to_units(value, 1024**3)


async def _build_guest_rows() -> Tuple[List[Dict[str, Any]], str]:
    """取所有连接上「一台机器一行」的分配读数。

    返回 ``(行, 错误)``：某条连接失败时把它记下来、跳过该连接，行只含成功的那些。
    **调用方必须看错误** —— 少了半边的用量会偏小，直接放行等于把额度开在最不该
    开的地方（见模块说明里的 fail-closed）。
    """
    targets = collection_targets()
    rows: List[Dict[str, Any]] = []
    error = ""

    for profile, client in targets:
        cid = str((profile or {}).get("id") or "")
        try:
            resources = await client.cluster_resources("vm")
        except ProxmoxError as exc:
            error = error or str(exc.message)
            continue
        for item in resources or []:
            kind = str(item.get("type") or "")
            if kind not in _KIND_TO_GROUP:
                continue
            rows.append(
                {
                    "connection_id": cid,
                    "node": str(item.get("node") or ""),
                    "vmid": _int_field(item, "vmid"),
                    "type": kind,
                    # 模板标记必须在这里落下来：全局台数护栏靠它把模板排除在外，
                    # 而 PVE 只在 cluster/resources 里给这一位（qemu / lxc 同一套）
                    TEMPLATE_FLAG: _flag(item, TEMPLATE_FLAG),
                    "cores": _int_field(item, "maxcpu"),
                    "memory_bytes": _int_field(item, "maxmem"),
                    "disk_bytes": _int_field(item, "maxdisk"),
                }
            )
    return rows, error


async def guest_rows() -> Tuple[List[Dict[str, Any]], str]:
    """上面那份读数的短 TTL 缓存版。

    列表页、创建向导、每个创建请求都会要它，而一次拉取是「每条连接一次
    ``cluster_resources``」—— 不缓存等于把 PVE 当数据库用。
    """
    return await pvecache.cached(_STATS_KEY, STATS_TTL, _build_guest_rows)


def invalidate() -> None:
    """作废分配读数缓存。**所有会改变名下资源的接口都要调它**。

    缓存只有几秒，但「创建 → 紧接着再创建」正好落在一个 TTL 里：不主动作废的话
    两次都能通过额度校验，额度就成了摆设。
    """
    pvecache.invalidate(_STATS_KEY)


async def owned_refs_for(username: str) -> Dict[str, Any]:
    """某个用户名下的归属 ref，按额度分组给好。

    容器那组带上 ``KIND_VM`` 里的 ref：与 :func:`ownership.get_owner_for` 的回落
    规则一致 —— 否则「看得见但不计数」会让用户莫名其妙地超额。
    """
    vm_refs = set(await ownership.list_owned(ownership.KIND_VM, username))
    ct_refs = set(await ownership.list_owned(ownership.KIND_CT, username))
    return {"vm": vm_refs, "ct": ct_refs | vm_refs}


def _legacy_refs(rows: List[Dict[str, Any]]) -> Dict[Tuple[Any, Any], Optional[str]]:
    """``(节点, VMID) → 无连接前缀的 ref``（歧义时给 ``None``）。

    面板早期只有单连接，归属记录里 ref 的前缀是 ``-``，而现在读数里的行带的是真实
    连接 id —— 两者永远对不上。这类记录若按严格匹配处理，会变成「用户看得见却不
    计数」：少算额度，正是 fail-closed 下最危险的方向，所以要按 node/vmid 兜一次。

    只在 (节点, VMID) **唯一**时才认：两台 PVE 上完全可能有同名节点 + 相同 VMID，
    那正是 ref 里要带连接 id 的原因。指向已删除连接的记录不在此列 —— 那种机器用户
    本来也访问不到（访问时算出的 ref 同样对不上）。
    """
    legacy: Dict[Tuple[Any, Any], Optional[str]] = {}
    for row in rows:
        key = (row.get("node"), row.get("vmid"))
        legacy[key] = (
            None  # 歧义：同样的节点 + VMID 出现在多条连接上，不猜
            if key in legacy
            else ownership.vm_ref("", row.get("node"), row.get("vmid"))
        )
    return legacy


def owned_refs_in_rows(
    rows: List[Dict[str, Any]],
    refs: Any,
) -> set:
    """把「归属表里的 ref」映射成「读数里的 ref」。

    两种 ref 可能对不上（见 :func:`_legacy_refs`）。凡是要「按读数逐台去做点什么」
    的地方都得先过这一道 —— 统计用量的 :func:`summarise_usage` 是内联的同一套
    判定，快照枚举那条路径（逐台向 PVE 查）则直接用它挑机器。
    """
    wanted = set(refs or ())
    legacy = _legacy_refs(rows)
    owned: set = set()
    for row in rows:
        ref = ownership.vm_ref(row.get("connection_id"), row.get("node"), row.get("vmid"))
        if ref in wanted or legacy.get((row.get("node"), row.get("vmid"))) in wanted:
            owned.add(ref)
    return owned


def summarise_usage(
    rows: List[Dict[str, Any]],
    refs: Dict[str, Any],
) -> Dict[str, Dict[str, int]]:
    """按归属汇总用量，返回 ``{"vm": {...}, "ct": {...}}``。

    ``rows`` 来自 :func:`_build_guest_rows`，``refs`` 来自 :func:`owned_refs_for`，
    两者都只认 ``(连接, 节点, VMID)`` 三元组（ref 的拼法由 ownership 统一提供）。
    """
    totals: Dict[str, Dict[str, int]] = {
        group: {"count": 0, "cores": 0, "memory_bytes": 0, "disk_bytes": 0}
        for group in GROUP_GUEST_KIND
    }

    legacy_ref = _legacy_refs(rows)

    for row in rows:
        group = _KIND_TO_GROUP.get(str(row.get("type") or ""))
        if group is None:
            continue
        known = refs.get(group) or set()
        ref = ownership.vm_ref(row.get("connection_id"), row.get("node"), row.get("vmid"))
        if ref not in known:
            fallback = legacy_ref.get((row.get("node"), row.get("vmid")))
            if not fallback or fallback not in known:
                continue
        totals[group]["count"] += 1
        totals[group]["cores"] += _int_field(row, "cores")
        totals[group]["memory_bytes"] += _int_field(row, "memory_bytes")
        totals[group]["disk_bytes"] += _int_field(row, "disk_bytes")

    # 字节只用来累加，对外的单位统一成 MB / GB（与额度的单位一致）
    for total in totals.values():
        total["memory_mb"] = _to_units(total.pop("memory_bytes"), 1024**2)
        total["disk_gb"] = _to_units(total.pop("disk_bytes"), 1024**3)
    return totals


def remaining_for(
    limits_group: Optional[Dict[str, Any]],
    usage_group: Optional[Dict[str, Any]],
) -> Dict[str, Optional[int]]:
    """每组额度的「还能用多少」。

    ``None`` = 这一项没配（不限制）。**可以是负数** —— 管理员下调额度之后，已经
    建出来的机器就会超过新额度，那是事实，不该被截断成 0 藏起来。
    """
    limits_group = limits_group or {}
    usage_group = usage_group or {}
    out: Dict[str, Optional[int]] = {}
    for field in TOTAL_FIELDS:
        limit = limits_group.get(field)
        out[field] = None if limit is None else int(limit) - int(usage_group.get(field) or 0)
    return out


async def ip_usage_by_owner() -> Dict[str, int]:
    """按归属人统计主地址数（一次扫 ``guest_ip`` 快照，供租户用量看板分桶）。

    口径与 :func:`ip_usage_for` 完全一致：一台机器最多一条主地址；归属按
    ``resource_owner`` 现算（含连接 / 存量 ``-`` 前缀的兜底）。拆成「按人分桶」
    是因为看板要同时算出租户总量、组用量与每人用量 —— 逐人调一遍
    :func:`ip_usage_for` 会把同一张表扫 N 次。
    """
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT connection_id, node, vmid FROM guest_ip WHERE ip <> ?", ("",)
        )
        rows = await cursor.fetchall()
    owners = await ownership.guest_owners_map()
    index = ownership.identity_index(owners)
    counts: Dict[str, int] = {}
    for row in rows:
        cid = str(row["connection_id"] or "")
        vmid = str(row["vmid"] or "")
        owner = (
            owners.get(ownership.vm_ref(cid, str(row["node"] or ""), vmid))
            or index.get((cid, vmid))
            or index.get(("-", vmid))
            or ""
        )
        if owner:
            counts[owner] = counts.get(owner, 0) + 1
    return counts


async def ip_usage_for(username: str, tenant: Optional[str] = None) -> int:
    """统计主 IP 地址数（只认 guest_ip 快照，一台机器最多一条）。"""
    text = str(username or "").strip()
    tenant_id = str(tenant or "").strip().lower()
    if not text and not tenant_id:
        return 0
    members = (
        {text} if text else set(await store.usernames_in_tenant(tenant_id))
    )
    if tenant_id and not members:
        return 0
    counts = await ip_usage_by_owner()
    return sum(int(counts.get(name) or 0) for name in members)


async def enforce_ip_create(user: Dict[str, Any]) -> None:
    """新建客户机前校验主 IP 额度；每台新机器按一条主地址计。"""
    username = str(user.get("username") or "")
    limits, _source = await effective_limits(
        username, str(user.get("role") or ""), user.get("tenant_id")
    )
    limit = limits.get("ip", {}).get("count")
    if limit is None:
        return
    used = await ip_usage_for(username)
    if used + 1 > int(limit):
        raise HTTPException(
            status_code=403,
            detail=f"主 IP 地址额度已用尽（{used} / {limit}）",
            headers={"X-Error-Code": "quota_exceeded"},
        )


async def resource_report(user: Dict[str, Any]) -> Dict[str, Any]:
    """额度 + 用量读数。用户侧接口（``GET /api/quota/me``）与校验共用这一份。

    快照那组与另两组不同：它的用量要逐台向 PVE 枚举（一台一次请求），所以**只在
    真的配了快照额度时才去查** —— 没配就是不限制，用量没人看，白花 N 次请求。
    """
    username = str(user.get("username") or "")
    role = str(user.get("role") or "")
    detail = await resolve_detail(username, role, user.get("tenant_id"))
    limits, source = detail["limits"], detail["source"]
    rows, error = await guest_rows()
    refs = await owned_refs_for(username)
    usage = summarise_usage(rows, refs)

    groups: Dict[str, Any] = {}
    for group in GROUP_GUEST_KIND:
        groups[group] = {
            "limits": limits[group],
            "usage": usage[group],
            "remaining": remaining_for(limits[group], usage[group]),
            # 非空 = 统计不全（有连接没取到），调用方必须拒绝而不是当成 0
            "error": error,
        }
    ip_count = await ip_usage_for(username)
    groups["ip"] = {
        "limits": limits["ip"],
        "usage": {"count": ip_count},
        "remaining": remaining_for(limits["ip"], {"count": ip_count}),
        "error": None,
    }

    snap_limits = limits["snapshot"]
    snap_usage: Optional[Dict[str, Any]] = None
    snap_remaining: Optional[Dict[str, Any]] = None
    snap_error = ""
    if any(value is not None for value in snap_limits.values()):
        # 归属 ref → 读数 ref（存量数据的连接前缀可能对不上，见 owned_refs_in_rows）
        wanted = owned_refs_in_rows(rows, set(refs["vm"]) | set(refs["ct"]))
        counts, snap_error = await snapshot_counts(rows, wanted)
        total = sum(int(counts.get(ref) or 0) for ref in wanted)
        snap_usage = {"count": total}
        snap_remaining = remaining_for(snap_limits, snap_usage)
    groups["snapshot"] = {
        "limits": snap_limits,
        "usage": snap_usage,
        "remaining": snap_remaining,
        "error": snap_error,
    }

    tenant_row = detail["tenant"]
    return {
        "username": username,
        "role": role,
        # ``source`` ∈ user / group / tenant / role / none，前端据此标注「这份
        # 上限是谁给的」。下面两块是同一件事的展开：各层原始配置，供界面解释。
        "source": source,
        "tenant": {
            "id": detail["tenant_id"],
            "configured": tenant_row["configured"],
            "quota": tenant_row["quota"],
        },
        "user_groups": [
            {
                "id": item["id"],
                "name": item["name"],
                "configured": item["configured"],
                "quota": item["quota"],
            }
            for item in detail["groups"]
        ],
        "bypass": "*" in security.effective_permissions(user),
        "groups": groups,
    }


# ==========================================================================
# 拦截：新增一台客户机之前的预检
#
# 所有「会多出一台机器」的入口都必须调 :func:`enforce_create`，否则额度只是
# 个摆设：克隆 / 从模板部署 / 导入 / 恢复备份 / 建模板都算新增。
# ==========================================================================

#: 额度的展示名（报错文案用），与 :data:`TOTAL_FIELDS` 一一对应。
_FIELD_TEXT: Dict[str, str] = {
    "count": "数量",
    "cores": "CPU 核数",
    "memory_mb": "内存",
    "disk_gb": "磁盘容量",
}

#: 总量字段 → 对应的「单台封顶」字段。``count`` 没有单台上限。
_PER_GUEST_CAP: Dict[str, str] = {
    "cores": "max_cores",
    "memory_mb": "max_memory_mb",
    "disk_gb": "max_disk_gb",
}

#: 单台封顶字段的展示名。``_FIELD_TEXT`` 只覆盖「名下总量」那四个维度，这三个是
#: 「单台上限」，文案上必须区分开 —— 「内存」与「单台内存上限」混用会让人以为
#: 看错了是哪一层的限制（额度预警文案就靠这个区分，见 app.quotaalert）。
_CAP_FIELD_TEXT: Dict[str, str] = {
    "max_cores": "单台 CPU 核数",
    "max_memory_mb": "单台内存",
    "max_disk_gb": "单台磁盘容量",
}


def field_label(field: str) -> str:
    """额度的展示名。虚拟机 / 容器分组由调用方自己拼上去（见 :func:`group_label`）。"""
    return _FIELD_TEXT.get(field) or _CAP_FIELD_TEXT.get(field) or str(field)

#: 能靠「改已有机器」长大的维度。``count`` 不在其中 —— 一台机器变不成两台。
_GROWABLE_FIELDS: Tuple[str, ...] = ("cores", "memory_mb", "disk_gb")


def group_label(group: str) -> str:
    """额度分组的中文名（虚拟机 / 容器）。"""
    return KIND_LABEL[GROUP_GUEST_KIND[group]]


def _fmt_units(field: str, value: Any) -> str:
    """把数字写成人看的样子：内存换算成 GB，其余带单位。"""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    if field == "memory_mb":
        text = f"{number / 1024:.1f}".rstrip("0").rstrip(".")
        return f"{text} GB"
    if field == "count":
        return f"{int(number)} 台"
    return f"{int(number)} {'核' if field == 'cores' else 'GB'}"


def _current_connection() -> str:
    """本次请求作用于哪条连接。

    与 ``vms._op_connection`` / 导入侧拼归属 ref 用的是同一套解析：先看请求头
    指定的那条，再退到「当前活跃」的那条 —— 不这样对齐，从读数里反查来源机器
    就会因为 ref 前缀对不上而查不到。
    """
    return requested_connection() or str(store.get_active_connection_id() or "")


def _row_for(
    rows: List[Dict[str, Any]],
    node: Any,
    vmid: Any,
    connection_id: str = "",
) -> Optional[Dict[str, Any]]:
    """按「连接 + 节点 + VMID」从读数里找一台机器。

    优先精确匹配（连接 id 必须一致 —— 两台 PVE 上完全可能有同名节点 + 相同
    VMID）；请求没带连接上下文（单连接部署的常态）时，若 (节点, VMID) 唯一就认它。
    """
    want = ownership.vm_ref(connection_id, node, vmid)
    candidates = [
        row for row in rows if row.get("node") == node and str(row.get("vmid")) == str(vmid)
    ]
    chosen = next(
        (
            row
            for row in candidates
            if ownership.vm_ref(row.get("connection_id"), node, vmid) == want
        ),
        None,
    )
    if chosen is None and len(candidates) == 1:
        chosen = candidates[0]
    return chosen


def spec_from_source(
    rows: List[Dict[str, Any]],
    node: Any,
    vmid: Any,
    connection_id: str = "",
) -> Dict[str, int]:
    """从读数里取一台**已有机器**的规格。

    克隆 / 从模板部署这类操作，请求体里根本没有规格（它就是「照抄来源机器」），
    只能从既有读数里取。取不到就返回空 —— 调用方会跳过没拿到的那几项，而不是
    当成 0 放过去。
    """
    chosen = _row_for(rows, node, vmid, connection_id)
    if chosen is None:
        return {}
    return {
        "cores": _int_field(chosen, "cores"),
        "memory_mb": _to_units(_int_field(chosen, "memory_bytes"), 1024**2),
        "disk_gb": _to_units(_int_field(chosen, "disk_bytes"), 1024**3),
    }


def _cap_message(group: str, field: str, cap: Any, value: Any) -> str:
    """单台封顶的报错：只看这一台要多少，与已用量无关。"""
    return (
        f"单台{group_label(group)}{_FIELD_TEXT[field]}超过上限："
        f"上限 {_fmt_units(field, cap)}，本次需要 {_fmt_units(field, value)}"
    )


def _total_message(group: str, field: str, total: Any, used: Any, need: Any) -> str:
    """名下总量的报错：已用 + 本次。"""
    return (
        f"{group_label(group)}{_FIELD_TEXT[field]}额度不足："
        f"上限 {_fmt_units(field, total)}，已用 {_fmt_units(field, used)}，"
        f"本次需要 {_fmt_units(field, need)}"
    )


def check_limits(
    group: str,
    limits: Optional[Dict[str, Any]],
    usage: Optional[Dict[str, Any]],
    spec: Dict[str, Any],
) -> Optional[str]:
    """校验「本次要新增的这一台」是否越界；返回人话说明，``None`` = 通过。

    ``spec`` 只放**已知**的维度：拿不到的值不检查（例如恢复备份前的磁盘大小、
    导入 OVA 时由 OVF 决定的规格）。这不是「按 0 放行」，而是「不知道就不装作
    知道」—— 当成 0 会把「不清楚」变成「肯定够」，那才是真漏。
    """
    limits = limits or {}
    usage = usage or {}

    for field in TOTAL_FIELDS:
        need = spec.get(field)
        if need is None:
            continue
        try:
            need = int(need)
        except (TypeError, ValueError):
            continue

        # ① 单台封顶：与已用量无关，只看这一台要多少
        cap_field = _PER_GUEST_CAP.get(field)
        cap = limits.get(cap_field) if cap_field else None
        if cap is not None and need > int(cap):
            return _cap_message(group, field, cap, need)

        # ② 名下总量：已用 + 本次
        total = limits.get(field)
        if total is None:
            continue
        used = int(usage.get(field) or 0)
        if used + need > int(total):
            return _total_message(group, field, total, used, need)
    return None


def check_growth(
    group: str,
    limits: Optional[Dict[str, Any]],
    usage: Optional[Dict[str, Any]],
    current: Optional[Dict[str, Any]],
    final: Optional[Dict[str, Any]],
) -> Optional[str]:
    """校验「把已有的一台机器改大」是否越界；``None`` = 通过。

    与 :func:`check_limits`（新增一台）的区别在于**口径**：

    * 只有**变大**的维度才受约束（``final > current``）。缩容永远放行 —— 它是
      在往好的方向走，拿额度去拦只会让人改不动（比如想从 50 GB 缩到 20 GB，
      却因为「20 也超过单台上限 10」被挡在门外）。
    * 单台封顶看的是**改完之后**的整机值（``final``）；
    * 名下总量只看**增量**（``final - current``）—— 已用量里本来就含这台机器，
      再按整机值算会把它算两遍，用户会莫名其妙「额度不够」。
    """
    limits = limits or {}
    usage = usage or {}
    current = current or {}
    final = final or {}

    for field in _GROWABLE_FIELDS:
        new = final.get(field)
        if new is None:
            continue
        delta = int(new) - int(current.get(field) or 0)
        if delta <= 0:
            continue

        cap_field = _PER_GUEST_CAP.get(field)
        cap = limits.get(cap_field) if cap_field else None
        if cap is not None and int(new) > int(cap):
            return _cap_message(group, field, cap, new)

        total = limits.get(field)
        if total is None:
            continue
        used = int(usage.get(field) or 0)
        if used + delta > int(total):
            return _total_message(group, field, total, used, delta)
    return None


def disk_grow_delta(size: Any, current_gb: Optional[float]) -> Optional[float]:
    """把一次扩容请求的 ``size`` 换算成「要增加多少 GB」。

    PVE 的扩容接口收两种写法：

    * 增量 ``+10G`` —— 直接就是增量，不需要知道现状；
    * 绝对值 ``80G`` —— 得先知道这块盘现在多大（``current_gb``，由调用方读一次
      客户机配置解析出来）。拿不到就返回 ``None``，让调用方**跳过**这一项，
      而不是当成 0（那等于给「不知道」发通行证）。
    """
    text = str(size or "").strip()
    if not text:
        return None
    if text.startswith("+"):
        return disk_size_to_gb(text[1:])
    target = disk_size_to_gb(text)
    if target is None or current_gb is None:
        return None
    return max(0.0, float(target) - float(current_gb))


async def enforce_create(
    user: Dict[str, Any],
    request: Optional[Request],
    group: str,
    spec: Optional[Dict[str, Any]] = None,
    source: Optional[Tuple[Any, Any]] = None,
) -> None:
    """新增一台客户机之前的额度预检。越界抛 403，统计不了抛 503。

    * ``spec``：本次请求**已知**的规格（``cores`` / ``memory_mb`` / ``disk_gb``）。
    * ``source``：``(节点, VMID)`` —— 克隆 / 从模板部署这类「照抄来源机器」的
      操作，规格从既有读数里取；请求体里给了的值优先。

    三处刻意的取舍：

    1. **fail-closed**：统计拿不全（某条 PVE 连不上）时直接拒绝，而不是拿着
       残缺的数字放行 —— 那等于把额度开在最不该开的地方。用 503 而不是 403，
       好让调用方看得出「这次不是额度不够，是查不到」。
    2. **检查前先作废读数缓存**：否则「创建 → 紧接着再创建」会拿着几秒前的旧
       读数过校验（缓存本是为列表页那些高频读准备的，这里必须新鲜）。PVE 侧
       登记新机器与用量之间仍有秒级窗口，那是 PVE 任务异步造成的已知边界。
    3. **没配任何额度就提前返回**：绝大多数部署这一组全是 ``None``，不该为了
       一次创建去打扰 PVE。
    """
    if security.is_admin(user):
        return

    username = str(user.get("username") or "")
    role = str(user.get("role") or "")
    limits, _source = await effective_limits(username, role, user.get("tenant_id"))
    group_limits = limits[group]
    if all(value is None for value in group_limits.values()):
        return

    invalidate()
    rows, error = await guest_rows()
    action = "vm" if group == "vm" else "ct"
    if error:
        await security.audit(
            request,
            user,
            f"{action}.create",
            result="denied",
            detail={"reason": "quota_stats", "group": group, "error": error},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到资源用量（{error}），已按额度策略拒绝本次下发；"
                "请稍后重试，或联系管理员。"
            ),
        )

    # 已知的按请求体为准；请求体没给的（克隆 / 恢复）从来源机器补。
    # 显式传 ``None`` 不算「知道」，所以先滤掉再合并，免得把来源的值冲掉。
    effective: Dict[str, Any] = {}
    if source is not None:
        effective.update(
            spec_from_source(rows, source[0], source[1], _current_connection())
        )
    effective.update({k: v for k, v in (spec or {}).items() if v is not None})
    effective.setdefault("count", 1)

    refs = await owned_refs_for(username)
    usage = summarise_usage(rows, refs)[group]
    problem = check_limits(group, group_limits, usage, effective)
    if not problem:
        return

    await security.audit(
        request,
        user,
        f"{action}.create",
        result="denied",
        detail={
            "reason": "quota",
            "group": group,
            "spec": effective,
            "usage": usage,
            "limits": group_limits,
        },
    )
    raise HTTPException(status_code=403, detail=problem)


def check_batch_limits(
    group: str,
    limits: Optional[Dict[str, Any]],
    usage: Optional[Dict[str, Any]],
    specs: List[Dict[str, Any]],
) -> Optional[str]:
    """校验「本批新增的 N 台」是否越界；返回人话说明，``None`` = 通过。

    与 :func:`check_limits` 的差别只有两处：

    * **单台封顶**逐台看（``max_cores`` 是「每台不能超过」，不是 N 台之和）；
    * **名下总量**看整批之和（``count`` = N，核数 / 内存 / 磁盘累加）。

    某一项在任意一台里「不知道」（例如克隆时来源规格还没读到）时，这一项的
    总量检查整体跳过 —— 只累加已知的几台会低估需求，比不检查更危险。
    """
    limits = limits or {}
    usage = usage or {}
    total_need: Dict[str, int] = {"count": len(specs)}
    all_known: Dict[str, bool] = {field: True for field in TOTAL_FIELDS}

    for spec in specs:
        for field in TOTAL_FIELDS:
            if field == "count":
                continue
            value = spec.get(field)
            if value is None:
                all_known[field] = False
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                all_known[field] = False
                continue

            # ① 单台封顶：逐台判断，与整批数量无关
            cap_field = _PER_GUEST_CAP.get(field)
            cap = limits.get(cap_field) if cap_field else None
            if cap is not None and number > int(cap):
                return _cap_message(group, field, cap, number)

            total_need[field] = total_need.get(field, 0) + number

    # ② 名下总量：已用 + 整批之和
    for field in TOTAL_FIELDS:
        total = limits.get(field)
        if total is None:
            continue
        if field != "count" and not all_known.get(field):
            continue
        need = total_need.get(field)
        if need is None:
            continue
        used = int(usage.get(field) or 0)
        if used + int(need) > int(total):
            return _total_message(group, field, total, used, need)
    return None


async def enforce_batch_create(
    user: Dict[str, Any],
    request: Optional[Request],
    group: str,
    specs: List[Dict[str, Any]],
    sources: Optional[List[Optional[Tuple[Any, Any]]]] = None,
) -> None:
    """批量新增客户机之前的**总量**预检。越界抛 403，统计不了抛 503。

    逐台调用 :func:`enforce_create` 会做 N 次全量扫描，而且在「只剩 1 个额度」
    时可能让后面的台数蒙混过关。这里只扫一次，把 N 台的规格求和后统一判断。
    """
    if not specs:
        return
    if security.is_admin(user):
        return

    username = str(user.get("username") or "")
    role = str(user.get("role") or "")
    limits, _source = await effective_limits(username, role, user.get("tenant_id"))
    group_limits = limits[group]
    if all(value is None for value in group_limits.values()):
        return

    invalidate()
    rows, error = await guest_rows()
    action = "vm" if group == "vm" else "ct"
    if error:
        await security.audit(
            request,
            user,
            f"{action}.create",
            result="denied",
            detail={"reason": "quota_stats", "group": group, "error": error},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到资源用量（{error}），已按额度策略拒绝本次下发；"
                "请稍后重试，或联系管理员。"
            ),
        )

    effective_specs: List[Dict[str, Any]] = []
    for index, spec in enumerate(specs):
        effective: Dict[str, Any] = {}
        source = sources[index] if sources and index < len(sources) else None
        if source is not None:
            effective.update(
                spec_from_source(rows, source[0], source[1], _current_connection())
            )
        effective.update(
            {
                key: value
                for key, value in (spec or {}).items()
                if value is not None and key != "source"
            }
        )
        effective_specs.append(effective)

    refs = await owned_refs_for(username)
    usage = summarise_usage(rows, refs)[group]
    problem = check_batch_limits(group, group_limits, usage, effective_specs)
    if not problem:
        return

    await security.audit(
        request,
        user,
        f"{action}.create",
        result="denied",
        detail={
            "reason": "quota",
            "group": group,
            "batch": len(effective_specs),
            "spec": effective_specs,
            "usage": usage,
            "limits": group_limits,
        },
    )
    raise HTTPException(status_code=403, detail=problem)


async def enforce_grow(
    user: Dict[str, Any],
    request: Optional[Request],
    group: str,
    action: str,
    node: str,
    vmid: Any,
    add: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
) -> None:
    """把**已有的一台机器改大**之前的额度预检（扩容 / 加盘 / 改核数与内存）。

    调用方只需要交代自己这次改了哪几项，两种形态任选：

    * ``add``：本次**增加**多少（如加一块 50G 的盘 → ``{"disk_gb": 50}``）；
    * ``after``：改完**之后**这一项是多少（如把核数改成 8 → ``{"cores": 8}``）。

    没交代的维度一律以读数里这台机器**当前**的规格为准（``spec_from_source``），
    所以调用方不用自己去查「这台机器现在多大」。

    不新增机器却能把资源涨上去的入口**必须**调它，否则 Step 3 建的那些额度
    只是拦住了「进门」，进门之后照样能把盘和核数涨到任意大。
    """
    if security.is_admin(user):
        return

    username = str(user.get("username") or "")
    role = str(user.get("role") or "")
    limits, _source = await effective_limits(username, role, user.get("tenant_id"))
    group_limits = limits[group]
    if all(value is None for value in group_limits.values()):
        return

    invalidate()
    rows, error = await guest_rows()
    if error:
        await security.audit(
            request,
            user,
            action,
            result="denied",
            detail={"reason": "quota_stats", "group": group, "error": error},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到资源用量（{error}），已按额度策略拒绝本次变更；"
                "请稍后重试，或联系管理员。"
            ),
        )

    current = spec_from_source(rows, node, vmid, _current_connection())
    final: Dict[str, Any] = dict(current)
    for field, delta in (add or {}).items():
        if delta is None:
            continue
        final[field] = int(current.get(field) or 0) + int(delta)
    for field, value in (after or {}).items():
        if value is None:
            continue
        final[field] = int(value)

    # 没变大就没什么好查的（改小 / 只改了名字标签这类）：缩容是往好的方向走
    grows = {
        field: final[field]
        for field in _GROWABLE_FIELDS
        if field in final and int(final[field]) > int(current.get(field) or 0)
    }
    if not grows:
        return

    refs = await owned_refs_for(username)
    usage = summarise_usage(rows, refs)[group]
    problem = check_growth(group, group_limits, usage, current, final)
    if not problem:
        return

    await security.audit(
        request,
        user,
        action,
        result="denied",
        detail={
            "reason": "quota_grow",
            "group": group,
            "current": current,
            "final": final,
            "add": add or {},
            "usage": usage,
            "limits": group_limits,
        },
    )
    raise HTTPException(status_code=403, detail=problem)


# ==========================================================================
# 快照维度：逐台向 PVE 枚举，不用归属表里那份记账
#
# 为什么不用 ``resource_owner`` 里 ``kind='snapshot'`` 的记录计数：那份记账只在
# **面板发起的**创建 / 删除时维护 —— PVE 侧直接建或删的快照根本不在账上，删虚拟
# 机时它的快照行还会残留（见 ownership.py 里 delete_owner 的说明）。额度是
# 「这个人能占多少」的承诺，必须跟着 PVE 的事实走；代价是每台一次 PVE 请求，
# 用短缓存与后台对账把开销摊掉。
# ==========================================================================

#: 单台机器的快照数缓存时长。比集群读数（5 秒）长：快照不像建机那样连着来，而
#: 枚举是「一台一次请求」。变更类接口会主动作废（:func:`invalidate_snapshots`），
#: 后台还有对账作业定时保鲜（:func:`reconcile_snapshots`）。
SNAPSHOT_TTL = 60.0
_SNAPSHOT_PREFIX = "quota:snapshots:"


def _snapshot_key(ref: str) -> str:
    return f"{_SNAPSHOT_PREFIX}{ref}"


def invalidate_snapshots(ref: str = "") -> None:
    """作废快照计数缓存：给了 ``ref`` 只清这一台，否则全清。"""
    pvecache.invalidate(_snapshot_key(ref) if ref else _SNAPSHOT_PREFIX)


async def _fetch_snapshot_count(client: Any, kind: str, node: Any, vmid: Any) -> int:
    """数一台机器的快照。

    PVE 的列表里第一个是代表「当前状态」的伪条目 ``current``，它不是快照 ——
    忘掉这件事就会让每台机器凭空多出一张，额度跟着虚高一格。
    """
    fetch = client.lxc_snapshots if kind == "lxc" else client.qemu_snapshots
    snaps = await fetch(node, vmid) or []
    return sum(
        1
        for snap in snaps
        if str((snap or {}).get("name") or "").strip() not in ("", "current")
    )


async def _guest_snapshot_count(
    ref: str, kind: str, connection_id: str, node: Any, vmid: Any
) -> int:
    """一台机器的快照数（带缓存）。取不到时抛出底层异常，由调用方决定怎么办。"""

    async def build() -> int:
        client = client_for_connection(connection_id)
        return await _fetch_snapshot_count(client, kind, node, vmid)

    return await pvecache.cached(_snapshot_key(ref), SNAPSHOT_TTL, build)


async def snapshot_counts(
    rows: List[Dict[str, Any]],
    refs: Optional[Any] = None,
) -> Tuple[Dict[str, int], str]:
    """逐台机器的快照数：``({ref: 数量}, 错误)``。

    ``rows`` 来自 :func:`guest_rows` —— 快照列表接口 qemu 与 lxc 是两条，而 ref
    里没有类型，得靠行里的 ``type``；``refs`` 只统计这些 ref（``None`` = 全部）。

    任何一台查不到都会记进 ``错误`` 里，**由调用方决定是否放行**：额度层是
    fail-closed，读数残缺时宁可拒绝，也不要按偏小的数字放过去。
    """
    targets = [
        row
        for row in rows
        if refs is None
        or ownership.vm_ref(row.get("connection_id"), row.get("node"), row.get("vmid"))
        in refs
    ]

    async def one(row: Dict[str, Any]) -> int:
        return await _guest_snapshot_count(
            ownership.vm_ref(row.get("connection_id"), row.get("node"), row.get("vmid")),
            str(row.get("type") or ""),
            str(row.get("connection_id") or ""),
            row.get("node"),
            row.get("vmid"),
        )

    # 逐台并发但有上限：一台一次请求，集群大了串行会慢到不能用
    results = await parallel([one(row) for row in targets], limit=6)

    counts: Dict[str, int] = {}
    error = ""
    for row, result in zip(targets, results):
        ref = ownership.vm_ref(row.get("connection_id"), row.get("node"), row.get("vmid"))
        if isinstance(result, Exception):
            error = error or str(result)
            continue
        counts[ref] = int(result)
    return counts, error


def check_snapshot_limits(
    limits: Optional[Dict[str, Any]],
    guest_count: int,
    total_count: int,
) -> Optional[str]:
    """校验「再建一张快照」是否越界；``None`` = 通过。

    两项都是**新增一张**的口径（已用 + 1），与 :func:`check_limits` 一致。
    """
    limits = limits or {}
    per_guest = limits.get("per_guest")
    if per_guest is not None and int(guest_count) + 1 > int(per_guest):
        return (
            f"单台机器的快照数已达上限：上限 {int(per_guest)} 个，"
            f"这台已有 {int(guest_count)} 个"
        )
    total = limits.get("count")
    if total is not None and int(total_count) + 1 > int(total):
        return (
            f"快照总数额度不足：上限 {int(total)} 个，已用 {int(total_count)} 个，"
            "本次需要 1 个"
        )
    return None


async def enforce_snapshot(
    user: Dict[str, Any],
    request: Optional[Request],
    action: str,
    kind: str,
    node: Any,
    vmid: Any,
) -> None:
    """新建快照之前的额度预检。越界 403，读数拿不全 503（fail-closed）。

    ``kind`` 是 PVE 的类型（``qemu`` / ``lxc``）—— 调用方本来就知道自己是哪一类
    （vms.py / lxc.py / bulk.py 各一处），比反查读数更可靠。

    与建机那套的差别：快照**不计入**核数 / 内存 / 磁盘。那三项记的是预分配容量，
    快照不改配置；它另有自己的一组额度（``snapshot``）。
    """
    if security.is_admin(user):
        return

    username = str(user.get("username") or "")
    role = str(user.get("role") or "")
    limits, _source = await effective_limits(username, role, user.get("tenant_id"))
    snap_limits = limits["snapshot"]
    if all(value is None for value in snap_limits.values()):
        return

    connection_id = _current_connection()
    target_ref = ownership.vm_ref(connection_id, node, vmid)
    # 这台刚建过快照的话，缓存里的旧数字会让下一张也过关 —— 先作废再读
    invalidate_snapshots(target_ref)

    rows, error = await guest_rows()
    if error:
        await security.audit(
            request,
            user,
            action,
            result="denied",
            detail={"reason": "quota_stats", "group": "snapshot", "error": error},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到资源用量（{error}），已按额度策略拒绝本次操作；"
                "请稍后重试，或联系管理员。"
            ),
        )

    row = _row_for(rows, node, vmid, connection_id)
    if row is not None:
        # 读数里这台挂的是真实连接 id，与请求上下文可能不同（存量数据的情形）
        target_ref = ownership.vm_ref(row.get("connection_id"), node, vmid)
        invalidate_snapshots(target_ref)

    refs = await owned_refs_for(username)
    # 归属 ref → 读数 ref：存量数据的连接前缀可能对不上，直接用归属 ref 去筛行会
    # 把名下的机器漏掉，总数就少算了
    wanted = owned_refs_in_rows(rows, set(refs["vm"]) | set(refs["ct"])) | {target_ref}
    counts, snap_error = await snapshot_counts(rows, wanted)
    if snap_error:
        await security.audit(
            request,
            user,
            action,
            result="denied",
            detail={"reason": "quota_stats", "group": "snapshot", "error": snap_error},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到快照数量（{snap_error}），已按额度策略拒绝本次操作；"
                "请稍后重试，或联系管理员。"
            ),
        )

    # 目标这台单独保证一次：它可能刚建出来还没进读数（cluster/resources 有延迟），
    # 也可能是本次请求的连接上下文与读数里的 ref 不一致。
    try:
        counts[target_ref] = await _guest_snapshot_count(
            target_ref, kind, connection_id, node, vmid
        )
    except Exception as exc:  # noqa: BLE001 - 拿不到就不放行（fail-closed）
        await security.audit(
            request,
            user,
            action,
            result="denied",
            detail={"reason": "quota_stats", "group": "snapshot", "error": str(exc)},
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时统计不到这台机器的快照数量（{exc}），已按额度策略拒绝本次操作；"
                "请稍后重试，或联系管理员。"
            ),
        ) from exc

    guest_count = int(counts.get(target_ref) or 0)
    total_count = sum(int(counts.get(ref) or 0) for ref in wanted)
    problem = check_snapshot_limits(snap_limits, guest_count, total_count)
    if not problem:
        return

    await security.audit(
        request,
        user,
        action,
        result="denied",
        detail={
            "reason": "quota_snapshot",
            "group": "snapshot",
            "guest": target_ref,
            "guest_count": guest_count,
            "total_count": total_count,
            "limits": snap_limits,
        },
    )
    raise HTTPException(status_code=403, detail=problem)


async def _users_with_snapshot_limits() -> List[Tuple[str, str, str]]:
    """配了快照额度的 ``(用户名, 角色, 租户)``。只有这些人需要对账。

    额度可能来自任意一层（用户 / 组 / 租户 / 角色），所以必须走完整的
    :func:`effective_limits`；只看用户级会漏掉后面三层发的额度。
    """
    targets: List[Tuple[str, str, str]] = []
    for user in await store.list_users():
        username = str(user.get("username") or "")
        if not username:
            continue
        role = str(user.get("role") or "")
        tenant = str(user.get("tenant_id") or "")
        limits, _source = await effective_limits(username, role, tenant)
        if any(value is not None for value in limits["snapshot"].values()):
            targets.append((username, role, tenant))
    return targets


async def all_user_limits() -> Dict[str, Optional[Dict[str, Dict[str, Optional[int]]]]]:
    """整张用户级额度表一次读完，返回 ``{用户名: 额度 或 None}``。

    只给额度总览用：那个页面要一次算出**所有人**的额度，逐个查库就是 N 次往返。
    没配过的用户不会出现在结果里（调用方 ``.get()`` 拿到 ``None``，正是
    「继续往下继承」）。
    """
    return await all_scope_limits(SCOPE_USER)


async def all_role_limits() -> Dict[str, Optional[Dict[str, Dict[str, Optional[int]]]]]:
    """整张 ``roles`` 表的默认额度一次读完。理由同 :func:`all_user_limits`。"""
    async with database.connect() as db:
        cursor = await db.execute("SELECT id, quota FROM roles")
        rows = await cursor.fetchall()
    return {str(row["id"]): _configured_limits(row["quota"]) for row in rows}


async def overview() -> Dict[str, Any]:
    """一次算出**所有用户**的额度与用量，给管理端的额度总览用。

    **为什么要有这个接口**：管理端此前只能逐个打开用户编辑器看额度 ——
    「谁快满了」这件事要点开每一个人。而每人各算一次就是每人一次
    ``cluster_resources``。这里把读数取一次、按归属分桶，代价是 O(用户数 + 机器数)。

    口径与用户侧那份（:func:`resource_report`）**完全共用**：同一个
    :func:`guest_rows`、同一个 :func:`summarise_usage`、同一个
    :func:`resolve_inherited`。管理端看到的数字和用户自己看到的必须一致，否则
    「谁说的对」会变成新问题。

    四层的配置都**一次读全**（用户 / 组 / 租户 / 角色），再在内存里按人合成：
    逐人查库会退化成 O(用户数 × 4) 次往返。

    ``error`` 非空表示读数不全 —— 那种情况下用量会偏小，调用方**必须**把它显示
    出来，不能当成「大家都还没用」。
    """
    rows, error = await guest_rows()
    entries = await ownership.all_refs()
    user_limits = await all_user_limits()
    group_limits = await all_scope_limits(SCOPE_GROUP)
    tenant_limits = await all_scope_limits(SCOPE_TENANT)
    role_limits = await all_role_limits()
    memberships = await usergroups.all_memberships()

    # 归属按人分桶。快照的 ref 是挂在客户机后面的，总览只看客户机本身。
    by_user: Dict[str, Dict[str, set]] = {}
    for kind, ref, username in entries:
        if not ref or kind not in ownership.GUEST_KINDS:
            continue
        bucket = by_user.setdefault(username, {"vm": set(), "ct": set()})
        bucket["vm" if kind == ownership.KIND_VM else "ct"].add(ref)

    out: List[Dict[str, Any]] = []
    for user in await store.list_users():
        username = str(user.get("username") or "")
        role = str(user.get("role") or "")
        tenant = str(user.get("tenant_id") or tenants.DEFAULT_TENANT_ID)
        bucket = by_user.get(username) or {"vm": set(), "ct": set()}
        # 与 owned_refs_for 同一套：容器那组带上 vm 的 ref（见那边的说明）
        refs = {
            "vm": set(bucket["vm"]),
            "ct": set(bucket["ct"]) | set(bucket["vm"]),
        }
        usage = summarise_usage(rows, refs)
        group_ids = memberships.get(username) or []
        pool = [
            group_limits[gid]
            for gid in group_ids
            if group_limits.get(gid) is not None
        ]
        effective, source = resolve_inherited(
            user_limits.get(username),
            pool,
            tenant_limits.get(tenant),
            role_limits.get(role),
        )
        out.append(
            {
                "username": username,
                "role": role,
                "tenant": tenant,
                # 所在的组 id 全给出来（含没配额的）：界面要能说「他在哪些组，
                # 但额度不是组给的」
                "user_groups": group_ids,
                "source": source,
                "limits": effective,
                "usage": usage,
                "remaining": {
                    group: remaining_for(effective[group], usage[group])
                    for group in GROUP_GUEST_KIND
                },
                "bypass": "*" in security.effective_permissions(user),
            }
        )

    return {"users": out, "error": error}


async def reconcile_owners() -> Dict[str, Any]:
    """归属对账：把面板那本归属账和 PVE 的实际清单对齐。

    **为什么需要它。** 用量是「归属表 ∩ PVE 实时清单」的交集，而归属表是面板
    自己在维护的第二份账，它只在一部分写入路径上被更新。于是会漂：

      * 机器在 **PVE 侧**直接删掉 → 归属行残留。危害不是「多算」，而是 PVE 会回收
        最小的空闲 VMID，旧记录撞上重建的同号机器，那台**新**机器就被算到旧用户
        头上（见 :func:`ownership.forget_guest`）。
      * 机器在 **PVE 侧**直接建 → 没有归属行。这台机器在按人分配的这层里**不算
        任何人**的额度，而全局台数上限（:func:`count_guests`）是数全集群的 ——
        两份口径在这里是分开的，等于漏了一份免费额度。
      * 快照行在机器删除后残留（代码里早就承认过这一点）。

    面板删除的那几条路径已经逐条修过，但**逐个端点补不是办法**：任何新入口
    （回收站、批量清理、以后新增的删除方式）都会再漏一次。这里做成一个周期作业，
    和 :func:`reconcile_snapshots`、``sshremote.reconcile_panel_hosts`` 同一个思路。

    **安全第一**：任何一条连接读失败就整轮跳过。拿半份清单去对账会把好端端的
    归属记录删掉（那台机器在没读到的那条连接上），用户凭空多出额度 —— 比晚一轮
    发现脏数据严重得多。

    只动「当前已配置的连接」名下的记录：指向已删除连接的记录一律留着，管理员把
    那台 PVE 接回来时还要用。

    返回 ``{"removed", "orphans", "orphan_pct", "refused"}``；``orphans`` 是
    「机器在、没人认领」的台数 —— **只报告，不自动指派**：该给谁是人来决定的。
    """
    targets = collection_targets()
    live: set = set()
    scopes: set = set()
    rows: List[Dict[str, Any]] = []
    failed: List[str] = []

    for profile, client in targets:
        cid = str((profile or {}).get("id") or "")
        try:
            resources = await client.cluster_resources("vm")
        except ProxmoxError as exc:
            failed.append(str(exc.message))
            continue
        # 这条连接读到了：它名下的 ref 前缀才算「可以确认」
        scopes.add(f"{cid or '-'}:")
        for item in resources or []:
            kind = str(item.get("type") or "")
            if kind not in _KIND_TO_GROUP:
                continue
            node = str(item.get("node") or "")
            if not node:
                continue
            vmid = _int_field(item, "vmid")
            rows.append({"connection_id": cid, "node": node, "vmid": vmid})
            live.add(ownership.vm_ref(cid, node, vmid))

    if failed:
        logger.warning("归属对账：集群读数不完整（%s），本轮跳过", "；".join(failed))
        return {"removed": 0, "orphans": 0, "refused": "；".join(failed)}

    # 存量 "-" 前缀的记录：只在 (节点, VMID) 唯一时认，与 _legacy_refs 同一规则。
    # 歧义（两台 PVE 上同名节点 + 同 VMID）的不认，也不动它们 —— 见下面 scopes 的用法。
    live |= {ref for ref in _legacy_refs(rows).values() if ref}
    scopes.add("-:")

    entries = await ownership.all_refs()

    # 1) 清掉「机器已经不在了」的记录
    doomed: List[Tuple[str, str]] = []
    for kind, ref, _owner in entries:
        if not ref or kind not in (*ownership.GUEST_KINDS, ownership.KIND_SNAPSHOT):
            continue
        # 快照的归属是挂在**客户机 ref 后面**的（`<guest>/<快照名>`），所以「机器
        # 还在不在」要看前半段 —— 直接拿整条 ref 去比会把活机器的快照行全删掉。
        guest_ref = ref.split("/", 1)[0] if kind == ownership.KIND_SNAPSHOT else ref
        if guest_ref in live:
            continue
        if not any(guest_ref.startswith(prefix) for prefix in scopes):
            continue  # 归属的那条连接现在没配上：留着，接回来还要用
        doomed.append((kind, ref))

    removed = await ownership.forget_refs(doomed)
    for kind, ref in doomed:
        logger.info("归属对账：%s %s 已不存在，清掉归属记录", kind, ref)

    # 2) 报告「机器在、没人认领」。用与算用量**同一套**映射（owned_refs_in_rows），
    #    否则这里数出来的人和额度算出来的人会对不上 —— 又是一处口径分叉。
    owner_refs = {
        (ref.split("/", 1)[0] if kind == ownership.KIND_SNAPSHOT else ref)
        for kind, ref, _owner in entries
        if ref and kind in (*ownership.GUEST_KINDS, ownership.KIND_SNAPSHOT)
    }
    canonical = {
        ownership.vm_ref(row["connection_id"], row["node"], row["vmid"]) for row in rows
    }
    orphans = sorted(canonical - owned_refs_in_rows(rows, owner_refs))

    return {
        "removed": removed,
        "orphans": len(orphans),
        # 只留个线索，别把上千条 ref 全塞进日志/接口
        "orphan_refs": orphans[:20],
        "refused": "",
    }


async def prune_deleted_owners() -> Dict[str, Any]:
    """清掉「归属指向已不存在的账号」的记录，返回 ``{"removed", "users", "refused"}``。

    与 :func:`reconcile_owners` 补的是**两种不同的漂**，别混为一谈：

      * 那个比的是「归属账 vs PVE 实际清单」—— 机器没了，记录该删；
      * 这个比的是「归属账 vs 账号表」—— 人没了，记录也该删。

    删号的写点已经会清（``routers/users.delete_user`` → ``ownership.forget_user``），
    这里兜的是那一步失败、以及历史上根本没有那段逻辑的存量数据。

    为什么值得清：归属行指向一个不存在的账号时，各处的兜底并不一致 —— 多数路径
    把「归属查不到」当「没人认领」（严格隔离，仅管理员可见），告警投递则专门回落
    到规则主人。一条永远没人认领的记录留在账上，既让「无人认领机器」的统计虚高，
    也会在 PVE 回收 VMID 之后把新机器算到那个已删除的名字头上。

    **读不到账号表就整轮跳过**：拿一份空清单去删，等于把全站归属清空。
    """
    try:
        rows = await store.list_users()
    except Exception as exc:  # noqa: BLE001 - 读不到账号表宁可不做
        logger.warning("删号归属清理：读取账号表失败，本轮跳过：%s", exc)
        return {"removed": 0, "users": 0, "refused": str(exc)}

    usernames = {str(item.get("username") or "") for item in rows or []}
    usernames.discard("")
    entries = await ownership.all_refs()
    doomed = [
        (kind, ref)
        for kind, ref, owner in entries
        if ref and str(owner or "") not in usernames
    ]
    removed = await ownership.forget_refs(doomed)
    if removed:
        # 缓存里还挂着这些人的读数：不清的话「删掉的账号仍在用量榜上」会留一会儿
        await ownership.invalidate_caches()
        logger.info("删号归属清理：清掉 %d 条指向已删除账号的归属记录", removed)
    return {"removed": removed, "users": len(usernames), "refused": ""}


async def reconcile_snapshots() -> Dict[str, Any]:
    """额度对账：把「配了快照额度」的用户名下的快照计数重新枚举一遍。

    读数本身就来自 PVE 枚举（没有第二份账），所以对账做的是**保鲜**：PVE 侧被手工
    增删过快照之后，缓存里可能还留着旧数字，而额度判定正是建立在这个数字上。
    定时刷一遍把这个窗口压到对账周期内，顺带把下次创建要付的枚举开销挪到后台。

    返回 ``{"users": n, "refreshed": n, "over": [...]}``；``over`` 是被调低额度后
    已经超出的用户 —— 只落日志提示，**不去改任何东西**：账实不符是既成事实，
    该由管理员决定是放宽额度还是清理资源。
    """
    targets = await _users_with_snapshot_limits()
    if not targets:
        return {"users": 0, "refreshed": 0, "over": []}

    rows, error = await guest_rows()
    if error:
        logger.warning("额度对账：集群读数不完整（%s），本轮跳过", error)
        return {"users": len(targets), "refreshed": 0, "over": [], "error": error}

    refreshed = 0
    over: List[Dict[str, Any]] = []
    for username, role, tenant in targets:
        refs = await owned_refs_for(username)
        # 归属 ref → 读数 ref：存量数据的连接前缀可能对不上（见 owned_refs_in_rows）
        wanted = owned_refs_in_rows(rows, set(refs["vm"]) | set(refs["ct"]))
        if not wanted:
            continue
        for ref in wanted:
            invalidate_snapshots(ref)
        counts, snap_error = await snapshot_counts(rows, wanted)
        if snap_error:
            logger.warning("额度对账：%s 的快照数取不全（%s），跳过", username, snap_error)
            continue
        refreshed += len(counts)

        limits, _source = await effective_limits(username, role, tenant)
        snap_limits = limits["snapshot"]
        total = sum(int(value) for value in counts.values())
        reasons: List[str] = []
        total_limit = snap_limits.get("count")
        if total_limit is not None and total > int(total_limit):
            reasons.append(f"快照总数 {total} 超过上限 {int(total_limit)}")
        per_guest = snap_limits.get("per_guest")
        if per_guest is not None:
            hotspots = [
                ref for ref, value in counts.items() if int(value) > int(per_guest)
            ]
            if hotspots:
                reasons.append(
                    f"{len(hotspots)} 台机器的快照数超过单机上限 {int(per_guest)}"
                )
        if reasons:
            over.append({"username": username, "detail": "；".join(reasons)})
            logger.warning("额度对账：%s 已超出快照额度 —— %s", username, "；".join(reasons))

    return {"users": len(targets), "refreshed": refreshed, "over": over}
