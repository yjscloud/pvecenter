"""多机 SSH 安全：用 SSH 凭据去远程主机上读日志、管 fail2ban。

面板本机看的是自己（见 :mod:`app.sshguard`），其它宿主机靠这里：存 SSH 凭据、
连上去执行**固定几条命令**，把输出交给 sshguard 的解析器，得到与本机一致的
结构，再统一展示与告警。

三条底线：

1. **只跑我们拼好的命令**：IP、jail 名这类外部输入先过白名单正则，命令里
   不会出现用户可控的原文，也不用 `shell=True`。
2. **主机指纹要验**：第一次连接时记住指纹（需管理员显式确认），之后指纹变了
   一律拒绝 —— 中间人比暴力破解更隐蔽。
3. **口令与私钥加密落库**，接口只回 `secret_set`，明文永不回传前端。

paramiko 是阻塞库，所有调用都用 ``asyncio.to_thread`` 丢到线程里跑，
不堵住事件循环。
"""
from __future__ import annotations

import asyncio
import codecs
import io
import json
import logging
import os
import re
import shlex
import socket
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import paramiko

from . import alerting, crypto, database, i18n, localhost, sshguard, store, taskpool

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ssh_hosts (
    id          VARCHAR(64) NOT NULL,
    name        VARCHAR(128) NOT NULL,
    host        VARCHAR(128) NOT NULL,
    port        INT DEFAULT 22,
    username    VARCHAR(64) NOT NULL DEFAULT 'root',
    auth_type   VARCHAR(16) DEFAULT 'key',
    secret      TEXT,
    use_sudo    TINYINT DEFAULT 0,
    log_source  VARCHAR(16) DEFAULT 'auto',
    enabled     TINYINT DEFAULT 1,
    known_host  VARCHAR(128) DEFAULT '',
    updated     BIGINT,
    updated_by  VARCHAR(64) DEFAULT '',
    origin      VARCHAR(16) NOT NULL DEFAULT 'manual',
    -- 「面板下发」时记下来源虚拟机：机器被删时靠它把四套安全数据一起清掉
    -- （见 purge_vm_hosts / reconcile_panel_hosts）。手工添加的主机留空。
    node        VARCHAR(64) NOT NULL DEFAULT '',
    vmid        INT DEFAULT NULL,
    conn_id     VARCHAR(64) NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    KEY idx_ssh_hosts_host (host)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

#: 用户手工添加（唯一的老路径）
ORIGIN_MANUAL = "manual"
#: 面板下发虚拟机时自动登记 —— 这类主机：
#:   * 凭据用的是面板统一的密钥对（见 :mod:`app.panelkey`）；
#:   * 首次连接**自动信任**指纹（是我们自己刚建的机器，没有中间人的机会）；
#:   * 界面上标注来源，避免用户把它当成自己加的那台。
ORIGIN_PANEL = "panel"

#: 「勾了接入安全管控、但地址要等机器自己报」的机器的待登记队列（settings 里的 JSON）。
#: DHCP 下发的机器属于这一类：地址要等 Guest Agent 应答才知道。
PENDING_KEY = "managed_host_pending"
#: 队列项的保鲜期：超期就丢（机器被删了，或者镜像里没有 agent、永远报不出地址）
PENDING_TTL = 24 * 3600
#: 队列长度上限：防脏数据无限膨胀
PENDING_MAX = 200

#: 「已回收」墓碑：虚拟机被删时按 ``(连接, VMID)`` 记一笔。
#:
#: 为什么非要有它：受管主机与虚拟机的关联只有 ``(conn_id, vmid)``，而 PVE 分配
#: VMID 用的是「最小的空闲号」—— 机器一回收，这个号往往马上被新机器占用。对账
#: 作业若只看「这个 vmid 还在不在」，残留的受管主机就会被永久误判成「虚拟机还
#: 在」，再也不会被清掉（界面上就是一台永远连不上的服务器）。墓碑优先于清单：
#: 这台机器被面板删过，后来者占用同号也不会让旧记录复活。
TOMBSTONE_KEY = "managed_host_tombstones"
#: 墓碑保鲜期：与巡检快照的保留期（7 天）一致 —— 过了这段时间，快照行本身也早被
#: 保留清理删掉，留墓碑没有意义
TOMBSTONE_TTL = 7 * 86_400
#: 墓碑条数上限：这是一份「最近删过哪些机器」的短名单，不该无限膨胀
TOMBSTONE_MAX = 500

#: 删除时没清干净的受管主机补偿队列（由 ``host_sync`` 作业重试）。
#:
#: 删除接口里的清理是尽力而为的：数据库抖动、PVE 抖动都可能让它失败。失败时
#: 只记一条 warning 等于「悄悄留下僵尸主机」，所以这里落一条待重试项。
CLEANUP_KEY = "managed_host_cleanup"
#: 补偿项保鲜期：超过就丢（正常的库抖动不会持续一天）
CLEANUP_TTL = 24 * 3600
#: 重试次数上限：连续失败说明不是抖动，留着也没用，报出来给人看
CLEANUP_MAX_TRIES = 12
#: 队列长度上限
CLEANUP_MAX = 200

# 远程命令的超时：日志可能很大，但也不该拖死面板
DEFAULT_TIMEOUT = 20
LOG_TIMEOUT = 30

# 日志读取：优先 journalctl（systemd 通用），拿不到再 tail 日志文件
READ_LOG_CMD = (
    "journalctl -u ssh -u sshd --since @{since} -o short-iso --no-pager -n 20000"
    " || tail -n 20000 /var/log/secure 2>/dev/null || tail -n 20000 /var/log/auth.log 2>/dev/null"
)


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        # 旧库补列。origin 标记这台主机的来源，DEFAULT 'manual' 让存量主机都算
        # 「用户手工添加」—— 这也正是事实：面板此前没有自动登记这条路径。
        columns = await database.table_columns(db, "ssh_hosts")
        if "origin" not in columns:
            await db.execute(
                "ALTER TABLE ssh_hosts ADD COLUMN origin VARCHAR(16)"
                " NOT NULL DEFAULT 'manual'"
            )
        # 来源虚拟机（连接 + VMID）：存量行留空 —— 它们对应的机器早就建完了，
        # 面板无从回填，而留空只会让这台主机**不会**被自动清理（保守方向）。
        if "node" not in columns:
            await db.execute(
                "ALTER TABLE ssh_hosts ADD COLUMN node VARCHAR(64) NOT NULL DEFAULT ''"
            )
        if "vmid" not in columns:
            await db.execute("ALTER TABLE ssh_hosts ADD COLUMN vmid INT DEFAULT NULL")
        if "conn_id" not in columns:
            await db.execute(
                "ALTER TABLE ssh_hosts ADD COLUMN conn_id VARCHAR(64) NOT NULL DEFAULT ''"
            )
        await db.commit()


# ------------------------------------------------------------------ 主机 CRUD

def _as_vmid(value: Any) -> Optional[int]:
    """把库里的 vmid 归一成 int；空值 / 脏值一律当「没有」。"""
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def public_host(row: Dict[str, Any]) -> Dict[str, Any]:
    """对外只暴露「是否设置了凭据」，私钥 / 口令永不回传。"""
    secret = str(row.get("secret") or "")
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "host": str(row.get("host") or ""),
        "port": int(row.get("port") or 22),
        "username": str(row.get("username") or ""),
        "auth_type": "password" if str(row.get("auth_type")) == "password" else "key",
        "use_sudo": bool(row.get("use_sudo")),
        "log_source": str(row.get("log_source") or "auto"),
        "enabled": bool(row.get("enabled", True)),
        "known_host": str(row.get("known_host") or ""),
        "origin": str(row.get("origin") or ORIGIN_MANUAL),
        # 来源虚拟机：界面可以据此显示「pve/100」，虚拟机被删时也是靠它定位
        "node": str(row.get("node") or ""),
        "vmid": _as_vmid(row.get("vmid")),
        "conn_id": str(row.get("conn_id") or ""),
        "secret_set": bool(secret),
        "updated": int(row.get("updated") or 0),
        "updated_by": str(row.get("updated_by") or ""),
    }


def normalise_host(raw: Dict[str, Any], base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    item = raw or {}
    current = base or {}
    host = str(item.get("host") or current.get("host") or "").strip()
    if not host:
        raise ValueError("主机地址不能为空")
    if not re.match(r"^[A-Za-z0-9._-]{1,128}$", host):
        raise ValueError("主机地址不合法（只允许域名、IP、点、横线、下划线）")
    try:
        port = int(item.get("port") or current.get("port") or 22)
    except (TypeError, ValueError):
        port = 22
    auth_type = str(item.get("auth_type") or current.get("auth_type") or "key").strip().lower()
    if auth_type not in ("key", "password"):
        auth_type = "key"
    log_source = str(item.get("log_source") or current.get("log_source") or "auto").strip().lower()
    if log_source not in ("auto", "journalctl", "secure", "auth.log"):
        log_source = "auto"
    secret = item.get("secret")
    # secret 留空表示沿用旧值
    stored = str(current.get("secret") or "")
    if secret in (None, "", "__UNCHANGED__"):
        new_secret = stored
    else:
        new_secret = crypto.encrypt(str(secret))

    # 「这台受管主机对应集群里的哪台虚拟机」。
    #
    # 面板下发的机器，这个关联由面板自己维护（见 routers/vms._register_managed），
    # **接口传什么都不采纳** —— 否则一次编辑就能把「虚拟机被删时自动清理这台主机
    # 及其安全数据」的关联摘掉，留下一台永远不会被清理的僵尸记录。
    # 手工添加的主机则相反：接口层可以填，认机器就不用再靠地址猜。
    is_panel = (
        str(item.get("origin") or current.get("origin") or ORIGIN_MANUAL) == ORIGIN_PANEL
    )
    if is_panel:
        # 新建时库里还没有这条记录（current 为空），关联只在 item 里；
        # 已存在则以库里的为准 —— 这正是「接口改不动」的意思。
        src = current if current.get("id") else item
        guest_ref = {
            "node": str(src.get("node") or "").strip()[:64],
            "vmid": _as_vmid(src.get("vmid")),
            "conn_id": str(src.get("conn_id") or "").strip()[:64],
        }
    else:
        # **键在不在**决定是「解绑」还是「不传」：vmid 传 null、node 传空串都算
        # 显式解绑；字段压根没传（老前端、内部调用）才保持原值。
        # 用 `or` 兜底是分不清这两种情况的 —— 那会让「解绑」永远解不掉。
        guest_ref = {
            "node": str(
                item["node"] if "node" in item else current.get("node") or ""
            ).strip()[:64],
            "vmid": _as_vmid(item["vmid"] if "vmid" in item else current.get("vmid")),
            "conn_id": str(
                item["conn_id"] if "conn_id" in item else current.get("conn_id") or ""
            ).strip()[:64],
        }

    return {
        "id": str(item.get("id") or current.get("id") or ("h" + uuid.uuid4().hex[:10])),
        "name": str(item.get("name") or current.get("name") or host).strip()[:128],
        "host": host,
        "port": max(1, min(65535, port)),
        "username": str(item.get("username") or current.get("username") or "root").strip()[:64],
        "auth_type": auth_type,
        "secret": new_secret,
        "use_sudo": 1 if bool(item.get("use_sudo", current.get("use_sudo", False))) else 0,
        "log_source": log_source,
        "enabled": 1 if bool(item.get("enabled", current.get("enabled", True))) else 0,
        "known_host": str(item.get("known_host") or current.get("known_host") or "").strip()[:128],
        # origin 只有「面板自己下发」这条代码路径会传（见 routers/vms._register_managed）。
        # 接口层传不进来：SshHostIn 里没有这个字段，pydantic 默认忽略多余键 —— 也就
        # 是说用户无法自封「面板下发」来绕过首次指纹确认。
        "origin": (
            ORIGIN_PANEL
            if str(item.get("origin") or current.get("origin") or ORIGIN_MANUAL)
            == ORIGIN_PANEL
            else ORIGIN_MANUAL
        ),
        # 来源虚拟机：面板下发的机器由面板维护（接口改不动，见上面的 guest_ref），
        # 手工添加的机器由用户在表单里选。编辑时留空即保持原值。
        **guest_ref,
        "updated": int(time.time()),
        "updated_by": str(item.get("updated_by") or current.get("updated_by") or "").strip()[:64],
    }


async def list_hosts(include_disabled: bool = True) -> List[Dict[str, Any]]:
    await init_table()
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT * FROM ssh_hosts" + ("" if include_disabled else " WHERE enabled = 1")
            + " ORDER BY name"
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_host(host_id: str) -> Optional[Dict[str, Any]]:
    await init_table()
    async with database.connect() as db:
        cursor = await db.execute("SELECT * FROM ssh_hosts WHERE id = ?", (host_id,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def find_by_address(address: str) -> Optional[Dict[str, Any]]:
    for row in await list_hosts():
        if row.get("host") == address:
            return row
    return None


async def _invalidate_report_cache(host_id: str = "") -> None:
    """受管主机集合变了 → 「端口进程 / 安全基线 / SSH 安全」的总览缓存作废。

    那几页的总览是**现场采集**的结果，带 2 分钟 TTL（见 :mod:`app.reportcache`）。
    缓存的 key 只有「功能名 + 可见主机集合 + 语言」，**不含主机数量** —— 新登记
    或刚接入一台机器时 key 完全没变，于是它会命中那份「还不含这台机器」的旧报告，
    最长 2 分钟不出现在总览里，看起来正像「面板下发的虚拟机没被纳管」。

    只影响一台机器时（新增 / 编辑 / 移除）走**精确**清理：内存整片丢（key 没法按
    主机剔），落库快照只删这台的行。原先一律 ``reportcache.clear()`` 会把**所有**
    机器的快照一起清掉 —— 改一台主机的端口，全站报告页下一轮都要重扫 SSH；而
    清不掉时又会把这台机器的幽灵卡片留在清单里。
    清缓存失败不该影响登记本身，所以这里只记日志。
    """
    try:
        from . import inspection, reportcache
    except Exception:  # noqa: BLE001
        logger.debug("加载巡检报告缓存模块失败", exc_info=True)
        return
    try:
        if host_id:
            reportcache.clear_memory()
            await inspection.purge_host(host_id)
        else:
            await reportcache.clear()
    except Exception:  # noqa: BLE001
        logger.debug("清理巡检报告缓存失败", exc_info=True)


async def save_host(raw: Dict[str, Any], username: str = "") -> Dict[str, Any]:
    await init_table()
    current = await get_host(str(raw.get("id") or "")) if raw.get("id") else None
    item = normalise_host({**raw, "updated_by": username}, current)
    async with database.connect() as db:
        await db.execute(
            database.upsert_sql(
                "ssh_hosts",
                list(item.keys()),
                ["id"],
                [key for key in item.keys() if key != "id"],
            ),
            tuple(item.values()),
        )
        await db.commit()

    # 归属只在**新建**时写入：编辑一台别人的主机不该把归属改成编辑者
    # （归属改由管理员的「指派」接口负责）。
    if current is None and username:
        from . import ownership

        await ownership.set_owner(
            ownership.KIND_SSH_HOST, str(item.get("id") or ""), username
        )
    # 绑定到虚拟机就等于认领了这个 VMID：撤掉「已回收」墓碑。少了这一步，
    # 手工添加并绑定的主机一旦撞上删除容器（或删了再建）留下的墓碑，会被对账
    # 当成「回收后复用」的残留清掉 —— 刚接入的服务器过几分钟自己消失。
    if _has_guest_binding(item):
        await forget_reclaimed(str(item.get("conn_id") or ""), item.get("vmid"))
    # 新建 / 编辑（含「刚接入、指纹已采纳」）之后，总览缓存里的机器清单已经过时
    await _invalidate_report_cache(str(item.get("id") or ""))
    # 地址 / 凭据可能变了：把池里的旧连接丢掉，下次用新配置重连
    forget_connection(str(item.get("id") or ""))
    return item


async def delete_host(host_id: str) -> int:
    from . import ownership

    await init_table()
    async with database.connect() as db:
        cursor = await db.execute("DELETE FROM ssh_hosts WHERE id = ?", (host_id,))
        removed = cursor.rowcount or 0
        await db.commit()
    # 归属记录一并清掉：留着会让「同一个 id 又被创建出来」时继承到旧归属
    if removed:
        await ownership.delete_owner(ownership.KIND_SSH_HOST, host_id)
        # 池里的连接也一并丢掉：主机都没了，留着只是占着一条 SSH
        forget_connection(host_id)
        # 汇总缓存里还挂着这台机器：不清的话它会在列表上再留 2 分钟，
        # 而且每轮都显示成「连不上」
        await _invalidate_report_cache(host_id)
    return removed


# ------------------------------------------ 移除主机：连带清掉四套安全数据
#
# 一台受管主机（``host_id``）同时是四套安全数据的宿主：
#   * SSH 安全     —— ``ssh_hosts`` 本身（主机的定义就在这张表里）；
#   * 登录审计     —— ``host_audit_cursor`` 的导入进度游标；
#   * 端口进程   —— ``port_guard_dispositions`` 里按 host_id 分键的人工处置；
#   * 安全基线     —— 与端口共用 :mod:`app.reportcache` 的巡检报告缓存。
# 主机一没（手工移除，或它的虚拟机被删掉），这些数据就都失去了意义：
# 留着只会让界面上还挂着一台连不上的机器，每轮巡检白拨一条 SSH。


async def _drop_host_data(row: Dict[str, Any]) -> None:
    """清掉一台受管主机在四套安全数据里留下的全部痕迹。

    每步都单独兜异常：清理是「删机器」的附带动作，不该因为它失败而让主机
    留在库里（那样用户再删一次还是删不掉）。
    """
    # 函数内导入：hostaudit / portguard 都依赖本模块（见各自模块说明），
    # 顶层导入会成环；reportcache 也只被用到这一次。
    from . import hostaudit, portguard, reportcache

    host_id = str(row.get("id") or "")
    name = str(row.get("name") or row.get("host") or "")
    if host_id:
        try:
            await hostaudit.forget_host(host_id)
        except Exception:  # noqa: BLE001 - 清理失败不该影响移除动作
            logger.warning("清理主机 %s 的登录审计游标失败", host_id, exc_info=True)
        try:
            await sshguard.forget_host(host_id)
        except Exception:  # noqa: BLE001
            logger.warning("清理主机 %s 的 SSH 登录历史失败", host_id, exc_info=True)
        try:
            await portguard.forget_host(host_id)
        except Exception:  # noqa: BLE001
            logger.warning("清理主机 %s 的端口处置记录失败", host_id, exc_info=True)
    if name:
        # 还挂着的活动告警要清掉：机器没了，巡检再也不会跑到它，那些告警
        # 永远等不到「恢复」那一轮，会一直留在告警页的「当前告警」里。
        try:
            await alerting.forget_host(
                name, (alerting.SOURCE_SSHREMOTE, alerting.SOURCE_PORTGUARD)
            )
        except Exception:  # noqa: BLE001
            logger.warning("清理主机 %s 的活动告警失败", name, exc_info=True)
    # 落库快照按 host 精确删：原先用全量 clear()，会把**别的机器**的报告一起清掉
    # （下一次打开那几页都要重扫一轮 SSH），而清不掉时又会留下这台机器的幽灵卡片
    # —— 端口页的「服务器」清单读的就是这份快照（见 inspection.load_reports）。
    try:
        from . import inspection

        await inspection.purge_host(host_id)
    except Exception:  # noqa: BLE001
        logger.warning("清理主机 %s 的巡检快照失败", host_id, exc_info=True)
    # 内存缓存的 key 是「功能名 + 可见主机集合 + 语言」，没法按主机精确剔除；
    # 只清内存（不碰别的机器的落库快照），代价只是下一次打开总览多跑一轮巡检
    # （TTL 只有 2 分钟）。
    try:
        reportcache.clear_memory()
    except Exception:  # noqa: BLE001
        logger.warning("清理主机 %s 的巡检报告内存缓存失败", host_id, exc_info=True)


async def purge_host(host_id: str) -> int:
    """移除一台受管主机（含四套安全数据），返回删掉的行数。

    「SSH 安全」页里的删除按钮与「虚拟机被删除」两条路径都走这里：
    主机从哪来不重要，既然不再受管，就不该在任何一页上留下痕迹。
    """
    row = await get_host(host_id)
    if row is None:
        return 0
    removed = await delete_host(host_id)
    if removed:
        await _drop_host_data(row)
        logger.info(
            "受管主机 %s 已移除，安全数据（SSH / 审计 / 端口 / 基线）一并清理",
            row.get("name") or host_id,
        )
    return removed


def _has_guest_binding(row: Dict[str, Any]) -> bool:
    """这台主机是否被**显式绑定**到某台虚拟机（连接 + VMID 都齐全）。

    与 ``origin=panel`` 分开看：手工添加的主机也可以在表单里选「对应的虚拟机」，
    那时它就不再是「一台与虚拟机无关的机器」—— 虚拟机被删掉后，这条记录只会
    变成每轮巡检都白拨 SSH 的幽灵。只绑了一半（缺连接 id 或缺 VMID）的不算：
    那种记录无法可靠地认定属于哪台机器，猜错会误删用户手工添加的主机。
    """
    return (
        _as_vmid(row.get("vmid")) is not None
        and bool(str(row.get("conn_id") or "").strip())
    )


def _is_vm_host(row: Dict[str, Any], vmid: int, conn_id: str = "") -> bool:
    """这一行是不是「登记在某台虚拟机上」的主机（且是那一台）。

    认两种行：``origin=panel``（面板下发时自动登记），以及显式绑定了
    ``(conn_id, vmid)`` 的手工主机（见 :func:`_has_guest_binding`）。

    **手工主机必须连接 id 完全一致**才认：库里存量的手工主机有不少
    ``conn_id='default'`` 这类历史值（连接删除重建后留下的），拿它去和当前连接
    比对只会得出「不属于这台机器」的结论。宁可漏清理一条，也不能把用户的
    手工记录当成别的机器的残留删掉。面板下发的行保持原来的宽松口径（任一侧
    为空就只比 VMID），因为它的关联由面板自己维护。

    匹配**只看连接 + VMID，不看节点名**：PVE 的 VMID 在集群内唯一，而节点名
    会在迁移之后变得过时 —— 按 ``node`` 匹配的话，机器一迁移，它上面登记的
    受管主机就会被当成「虚拟机已不存在」误删。
    """
    panel = is_panel_managed(row)
    if not panel:
        if not _has_guest_binding(row):
            return False
        # 手工主机只在「删除请求明确指向同一条连接」时才跟着清理；缺连接 id
        # （老数据 / 未指定）一律不猜 —— 多套 PVE 里 VMID 会重复。
        asked = str(conn_id or "").strip()
        if not asked or str(row.get("conn_id") or "").strip() != asked:
            return False
    if _as_vmid(row.get("vmid")) != int(vmid):
        return False
    stored = str(row.get("conn_id") or "")
    asked = str(conn_id or "")
    # 两边都有连接 id 时以它为准；任一侧为空（老路径 / 未指定连接）就不比。
    return not (stored and asked) or stored == asked


async def purge_vm_hosts(
    vmid: int, conn_id: str = "", *, node: str = "", name: str = ""
) -> List[str]:
    """虚拟机被删除后，清掉登记/绑定在它上面的受管主机，返回已清理的 host_id。

    由虚拟机 / 容器的单机删除与批量删除调用（``app.routers.vms``、
    ``app.routers.lxc``、``app.bulk``）。VMID 在面板之外被删掉的情况走
    :func:`reconcile_panel_hosts` 兜底。

    三件事的顺序是有讲究的：

    1. **先落墓碑**。它是「这台机器确实被面板回收过」的唯一持久事实：清理本身
       失败、或者 VMID 随后被新机器占用，都不会让残留复活（见 ``TOMBSTONE_KEY``）。
       先写墓碑再删行，最坏情况是「墓碑在、行没删」，对账下一轮会清掉；反过来
       则可能永远留一条没人认得出来的残留。
    2. 再删主机行（连带四套安全数据）。
    3. 最后清掉「等地址」的待登记项 —— 否则 VMID 被复用后，那份队列会给一台
       没人勾过安全管控的新机器凭空登记出一台服务器。
    """
    host_rows = [row for row in await list_hosts() if _is_vm_host(row, vmid, conn_id)]
    stored_node = str(node or (host_rows[0].get("node") if host_rows else "") or "")
    stored_host = str(host_rows[0].get("host") if host_rows else "")
    await remember_reclaimed(
        conn_id,
        vmid,
        node=stored_node,
        host=stored_host,
        name=str(name or (host_rows[0].get("name") if host_rows else "") or ""),
    )

    removed: List[str] = []
    for row in host_rows:
        host_id = str(row.get("id") or "")
        if host_id and await purge_host(host_id):
            removed.append(host_id)

    await forget_pending_registration(conn_id, stored_node, vmid)
    return removed


# --------------------------------------------------------------- 虚拟机改名同步
#: 面板下发主机的显示名格式：``web01（pve/107）``。创建时按虚拟机名拼出来，
#: 改名时也要按同一格式重拼 —— 否则同一台机器在界面上会换一种写法出现。
_AUTO_HOST_NAME_RE = re.compile(r"（[^（）]*/(?P<vmid>\d+)）$")


def managed_host_name(vm_name: str, node: Any, vmid: Any) -> str:
    """面板下发主机的显示名：``<虚拟机名>（<节点>/<VMID>）``。"""
    return f"{str(vm_name or '').strip()}（{str(node or '').strip()}/{vmid}）"


def _is_auto_host_name(name: Any, vmid: Any) -> bool:
    """这个显示名是不是登记时按「虚拟机名（节点/VMID）」自动拼出来的。

    只有自动命名的行才跟着虚拟机改名：用户手工改过的名字（不含 VMID 后缀、
    或后缀对不上）是用户自己的命名，不该被面板覆盖。
    """
    match = _AUTO_HOST_NAME_RE.search(str(name or ""))
    return bool(match) and _as_vmid(match.group("vmid")) == _as_vmid(vmid)


async def _rename_report_cache(host_id: str, name: str) -> None:
    """主机改名后同步巡检快照里的名字（不删快照、不清缓存）。

    以前这里调 :func:`_invalidate_report_cache`：它按「主机已变」的语义删掉
    落库快照并清空内存缓存。改名并没有换主机，删快照只会让「端口进程 / 安全
    基线」的总览少这一台，等后台重扫或强制刷新才回来 —— 正是用户看到的
    「改名后服务器列表暂时消失」。原地改名字即可。
    """
    try:
        from . import inspection, reportcache
    except Exception:  # noqa: BLE001
        logger.debug("加载巡检报告缓存模块失败", exc_info=True)
        return
    try:
        await inspection.rename_host(host_id, name)
    except Exception:  # noqa: BLE001 - 改名已经成功，快照同步失败只影响显示
        logger.warning("同步主机 %s 的巡检快照名称失败", host_id, exc_info=True)
    try:
        reportcache.rename_host(host_id, name)
    except Exception:  # noqa: BLE001
        logger.debug("同步主机 %s 的内存报告名称失败", host_id, exc_info=True)


async def _set_managed_host_name(host_id: str, name: str, actor: str = "") -> bool:
    """更新一台受管主机的显示名，并同步巡检快照里的名字。失败只记日志。"""
    if not host_id or not name:
        return False
    try:
        async with database.connect() as db:
            await db.execute(
                "UPDATE ssh_hosts SET name = ?, updated = ?, updated_by = ? WHERE id = ?",
                (name, int(time.time()), str(actor or "")[:64], host_id),
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - 改名本身已经成功，同步失败不该让接口报错
        logger.warning("同步受管主机 %s 的名称失败", host_id, exc_info=True)
        return False
    # 「SSH 安全 / 端口进程 / 安全基线」里的旧名字一并换掉：只改快照内容，
    # 不删快照，避免改名瞬间列表少一台（见 _rename_report_cache）。
    await _rename_report_cache(host_id, name)
    return True


async def _rename_pending_host(conn_id: str, vmid: int, name: str, node: str = "") -> int:
    """待登记队列里的机器还没落主机行，把队列里的名字也一起改掉。

    否则 DHCP 机器在「改名前已入队、改名后才自报地址」这条路径上，登记时又会
    用回旧名字 —— 看起来就像本次同步没生效。
    """
    data = await _load_pending()
    if not data:
        return 0
    changed = 0
    for item in data.values():
        if _as_vmid(item.get("vmid")) != vmid:
            continue
        stored_conn = str(item.get("conn_id") or "")
        asked_conn = str(conn_id or "")
        if stored_conn and asked_conn and stored_conn != asked_conn:
            continue
        target = managed_host_name(name, node or item.get("node") or "", vmid)
        if str(item.get("name") or "") == target:
            continue
        item["name"] = target
        changed += 1
    if changed:
        try:
            await store.set_setting(PENDING_KEY, json.dumps(data, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            logger.warning("同步待登记主机名称失败（%s/%s）", conn_id, vmid, exc_info=True)
            return 0
    return changed


async def rename_vm_hosts(
    vmid: Any, conn_id: str = "", *, node: str = "", name: str = "", actor: str = ""
) -> int:
    """虚拟机改名后，把面板为它登记的受管主机名一起改掉。

    「SSH 安全 / 端口进程 / 安全基线」三页展示的都是 ``ssh_hosts.name``，而它是
    创建虚拟机时复制过来的。改名只改 PVE 配置的话，那三页会一直显示旧名字，
    看起来像另一台机器。这里按 ``(连接, VMID)`` 找到同一台机器的登记行同步过去。

    只改 ``origin=panel`` 且名字还是自动格式的行：手工添加的主机、以及用户手工
    改过名字的主机保持原样。返回实际更新的登记数（含「等地址」队列项）；
    失败只记日志。
    """
    vmid_value = _as_vmid(vmid)
    target = str(name or "").strip()
    if vmid_value is None or not target:
        return 0
    try:
        rows = await list_hosts()
    except Exception:  # noqa: BLE001 - 同步失败不影响改名结果
        logger.warning("读取受管主机失败，跳过名称同步（%s/%s）", conn_id, vmid_value, exc_info=True)
        return 0

    changed = 0
    for row in rows:
        # 只有面板下发的行跟着虚拟机改名：手工添加的主机即便绑定了这台机器，
        # 名字也是用户自己起的（清理时仍按绑定关系处理，见 _is_vm_host）。
        if not is_panel_managed(row) or not _is_vm_host(row, vmid_value, conn_id):
            continue
        current = str(row.get("name") or "")
        if not _is_auto_host_name(current, vmid_value):
            continue  # 用户手工命名的行不覆盖
        new_name = managed_host_name(target, node or row.get("node") or "", vmid_value)
        if new_name == current:
            continue
        if await _set_managed_host_name(str(row.get("id") or ""), new_name, actor):
            changed += 1

    changed += await _rename_pending_host(conn_id, vmid_value, target, node)
    if changed:
        logger.info(
            "虚拟机 %s/%s 已改名为 %s，%d 台受管主机名称同步完成",
            node or "-",
            vmid_value,
            target,
            changed,
        )
    return changed


# ------------------------------------------------- 「已回收」墓碑与补偿队列
#
# 两个都是「删除事实」的持久化，分别解决两类残留：
#   * 墓碑：VMID 被复用之后，对账作业凭什么还认得出这是残留；
#   * 补偿队列：删除接口里的清理失败之后，谁来重试（只记 warning 等于放弃）。


def _tomb_key(conn_id: Any, vmid: Any) -> str:
    return f"{str(conn_id or '')}|{_as_vmid(vmid)}"


async def load_tombstones() -> Dict[str, Dict[str, Any]]:
    """读墓碑表（顺手丢掉过期的）。读不到就当空的 —— 只是少一层保护。"""
    try:
        raw = await store.get_setting(TOMBSTONE_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 - 读不出来不该让对账停下来
        logger.warning("读取受管主机墓碑失败", exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    deadline = time.time() - TOMBSTONE_TTL
    return {
        str(key): value
        for key, value in data.items()
        if isinstance(value, dict) and float(value.get("ts") or 0) >= deadline
    }


async def remember_reclaimed(
    conn_id: Any = "",
    vmid: Any = None,
    *,
    node: str = "",
    host: str = "",
    name: str = "",
) -> bool:
    """记下「这台虚拟机已被回收」。返回是否写入成功（失败只记日志）。"""
    vmid_value = _as_vmid(vmid)
    if vmid_value is None:
        return False
    key = _tomb_key(conn_id, vmid_value)
    data = await load_tombstones()
    data[key] = {
        "conn_id": str(conn_id or ""),
        "vmid": vmid_value,
        "node": str(node or "")[:64],
        "host": str(host or "")[:128],
        "name": str(name or "")[:128],
        "ts": int(time.time()),
    }
    if len(data) > TOMBSTONE_MAX:
        # 丢最旧的：这是一份短名单，不该无限膨胀
        for stale in sorted(data, key=lambda k: data[k].get("ts") or 0)[
            : len(data) - TOMBSTONE_MAX
        ]:
            data.pop(stale, None)
    try:
        await store.set_setting(TOMBSTONE_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 落不进去只影响「VMID 复用后能否认出来」
        logger.warning(
            "记录已回收虚拟机墓碑失败（%s/%s）", conn_id, vmid_value, exc_info=True
        )
        return False
    return True


async def is_reclaimed(conn_id: Any, vmid: Any) -> bool:
    """这台虚拟机是否已被面板回收过（用于判断 VMID 是否被复用）。"""
    vmid_value = _as_vmid(vmid)
    if vmid_value is None:
        return False
    return _tomb_key(conn_id, vmid_value) in await load_tombstones()


async def forget_reclaimed(conn_id: Any = "", vmid: Any = None) -> bool:
    """新机器接管了这个 VMID：撤掉墓碑。

    删除之后又重建（或重装）一台同号机器时，登记动作必须把这个号「认领」回来
    —— 否则对账作业会把它当成「回收后复用」的残留清掉，刚接入的服务器会莫名
    消失。墓碑的含义是「这个号目前无人认领」，不是「这个号永远作废」。
    """
    vmid_value = _as_vmid(vmid)
    if vmid_value is None:
        return False
    key = _tomb_key(conn_id, vmid_value)
    data = await load_tombstones()
    if key not in data:
        return False
    data.pop(key, None)
    try:
        await store.set_setting(TOMBSTONE_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.warning(
            "撤销已回收虚拟机墓碑失败（%s/%s）", conn_id, vmid_value, exc_info=True
        )
        return False
    return True


async def enqueue_cleanup(vmid: Any, conn_id: Any = "", node: str = "") -> None:
    """记一次「删除时没清干净」的受管主机，交给 ``host_sync`` 重试。

    清理失败不能只写日志：机器已经删了，面板里只剩这条记录能提醒还有活要干。
    队列本身写不进去时同样只记日志 —— 它已经是最后一道兜底了。
    """
    vmid_value = _as_vmid(vmid)
    if vmid_value is None:
        return
    key = _tomb_key(conn_id, vmid_value)
    data = await _load_cleanup()
    entry = data.get(key) or {}
    data[key] = {
        "conn_id": str(conn_id or ""),
        "vmid": vmid_value,
        "node": str(node or entry.get("node") or "")[:64],
        "tries": int(entry.get("tries") or 0),
        "since": int(entry.get("since") or time.time()),
    }
    if len(data) > CLEANUP_MAX:
        for stale in sorted(data, key=lambda k: data[k].get("since") or 0)[
            : len(data) - CLEANUP_MAX
        ]:
            data.pop(stale, None)
    try:
        await store.set_setting(CLEANUP_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.warning(
            "记录受管主机清理补偿项失败（%s/%s）", conn_id, vmid_value, exc_info=True
        )


async def _load_cleanup() -> Dict[str, Dict[str, Any]]:
    """读补偿队列；顺手丢掉超期 / 试太多次的项。"""
    try:
        raw = await store.get_setting(CLEANUP_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 - 读不出来就当没有待重试项
        logger.warning("读取受管主机清理补偿队列失败", exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    deadline = time.time() - CLEANUP_TTL
    kept: Dict[str, Dict[str, Any]] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        if float(value.get("since") or 0) < deadline:
            continue
        if int(value.get("tries") or 0) >= CLEANUP_MAX_TRIES:
            logger.warning(
                "受管主机清理补偿放弃（%s/%s）：已重试 %d 次",
                value.get("conn_id"),
                value.get("vmid"),
                int(value.get("tries") or 0),
            )
            continue
        kept[str(key)] = value
    return kept


async def process_pending_cleanup() -> Dict[str, Any]:
    """重试删除时没清干净的受管主机（``host_sync`` 作业调用）。"""
    data = await _load_cleanup()
    if not data:
        return {"checked": 0, "removed": 0, "pending": 0}
    removed: List[str] = []
    kept: Dict[str, Dict[str, Any]] = {}
    for key, item in data.items():
        try:
            removed.extend(
                await purge_vm_hosts(
                    int(item.get("vmid") or 0),
                    str(item.get("conn_id") or ""),
                    node=str(item.get("node") or ""),
                )
            )
        except Exception:  # noqa: BLE001 - 留到下一轮再试
            item = {**item, "tries": int(item.get("tries") or 0) + 1}
            kept[key] = item
            logger.warning(
                "重试清理受管主机失败（%s/%s，第 %d 次）",
                item.get("conn_id"),
                item.get("vmid"),
                item.get("tries"),
                exc_info=True,
            )
    if kept != data:
        try:
            await store.set_setting(CLEANUP_KEY, json.dumps(kept, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            logger.warning("回写受管主机清理补偿队列失败", exc_info=True)
    return {"checked": len(data), "removed": len(removed), "pending": len(kept)}


# ------------------------------------------------ 面板下发主机的自动登记
#
# 「接入安全管控」勾上之后要登记一台受管主机，凭据用的是面板统一密钥对。
# 两类机器的登记时机不同：
#   * **静态 IP**：创建时地址就定了，立刻登记（指纹留空，等巡检连上后采纳）；
#   * **DHCP**：创建那一刻地址并不存在（cloud-init 里只有 ip=dhcp），只能等机器
#     起来后由 Guest Agent 自报 —— 见 :func:`remember_pending_registration`。


def _pending_key(conn_id: str, node: str, vmid: Any) -> str:
    return f"{conn_id or ''}|{node or ''}|{vmid}"


async def remember_pending_registration(item: Dict[str, Any]) -> None:
    """记下「等地址才登记」的机器（DHCP 下发的那类）。

    为什么要落库而不是只靠内存里的后台任务：地址要等机器起来（通常 1-3 分钟，
    最长给到 10 分钟），而面板在这期间可能重启（部署 / 升级）—— 只放内存的话
    那台机器就永远不会被登记。周期作业 ``host_sync`` 拿这份队列兜底，见
    :func:`process_pending_registrations`。

    ``item`` 需要带上 ``conn_id`` / ``node`` / ``vmid`` / ``name`` /
    ``ssh_username`` / ``owner``，就是登记时要用的那几项。
    """
    data = await _load_pending()
    key = _pending_key(
        str(item.get("conn_id") or ""), str(item.get("node") or ""), item.get("vmid")
    )
    data[key] = {**item, "since": int(time.time())}
    if len(data) > PENDING_MAX:
        # 丢最旧的：这是一份「还没来得及登记」的短名单，不该无限膨胀
        for stale in sorted(data, key=lambda k: data[k].get("since") or 0)[
            : len(data) - PENDING_MAX
        ]:
            data.pop(stale, None)
    try:
        await store.set_setting(PENDING_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 记不进去只影响「重启后能否续上」
        logger.warning(
            "记录待登记受管主机失败（%s/%s）", item.get("node"), item.get("vmid"),
            exc_info=True,
        )


async def forget_pending_registration(conn_id: str, node: str, vmid: Any) -> None:
    """把一台机器移出待登记队列（已经登记好了 / 机器已经被删了）。

    ``node`` 可以为空：调用方只知道连接与 VMID 时（例如删除虚拟机时手头没有
    节点名），按队列项里的 ``conn_id`` / ``vmid`` 逐项比对，一样能清干净。
    删除路径必须调用它 —— 否则 VMID 被复用之后，这份队列会给一台没人勾过
    安全管控的新机器凭空登记出一台「服务器」。
    """
    data = await _load_pending()
    target_vmid = _as_vmid(vmid)
    if not data or target_vmid is None:
        return
    if node:
        doomed = [_pending_key(conn_id, node, target_vmid)]
    else:
        doomed = [
            key
            for key, item in data.items()
            if _as_vmid(item.get("vmid")) == target_vmid
            and str(item.get("conn_id") or "") == str(conn_id or "")
        ]
    removed = [key for key in doomed if key in data]
    if not removed:
        return
    for key in removed:
        data.pop(key, None)
    try:
        await store.set_setting(PENDING_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.warning("清理待登记项失败（%s/%s）", node, vmid, exc_info=True)


async def _load_pending() -> Dict[str, Dict[str, Any]]:
    """读待登记队列；顺手丢掉超期的（那台机器多半早已删除或永远报不出地址）。"""
    try:
        raw = await store.get_setting(PENDING_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 - 读不到就当队列是空的
        logger.warning("读取待登记受管主机队列失败", exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {
        str(key): value
        for key, value in data.items()
        if isinstance(value, dict) and now - float(value.get("since") or 0) <= PENDING_TTL
    }


async def register_managed_host(
    *,
    name: str,
    host: str,
    ssh_username: str = "",
    conn_id: str = "",
    node: str = "",
    vmid: Any = None,
    owner: str = "",
) -> Optional[Dict[str, Any]]:
    """登记一台「面板下发」的受管主机（凭据 = 面板统一密钥对）。

    写入 ``ssh_hosts``（归属由 :func:`save_host` 在新建时一并记下），并就近重试
    采纳指纹（见 :func:`adopt_new_host`）—— 机器这时刚起来，指纹还没确认。

    静态 IP 的机器创建时就调这里；DHCP 的要等它自报地址，由
    :func:`process_pending_registrations` 或创建时起的后台任务调进来。
    """
    from . import panelkey

    if not host:
        return None
    row = await save_host(
        {
            "name": name,
            "host": host,
            "port": 22,
            "username": ssh_username or "root",
            "auth_type": "key",
            "secret": await panelkey.private_key(),
            # 读 /var/log/auth.log 与 last/lastb 基本都要提权；云镜像的默认用户
            # 有免密 sudo，所以这里默认开。
            "use_sudo": True,
            "origin": ORIGIN_PANEL,
            # 来源虚拟机：机器被删时靠它把四套安全数据一起清掉
            "node": node,
            "vmid": _as_vmid(vmid),
            "conn_id": conn_id,
            "updated_by": owner,
        },
        owner,
    )
    if row:
        # 新机器合法接管了这个 VMID：撤掉「已回收」墓碑，否则对账下一轮会把刚
        # 登记好的主机当成「回收后复用」的残留清掉（删完重建 / 重装都会撞上）。
        await forget_reclaimed(conn_id, vmid)
        # 机器可能刚起来，指纹还没采纳：就近重试一轮（用独立任务，不阻塞调用方）
        asyncio.create_task(adopt_new_host(str(row.get("id") or "")))
    return row


async def process_pending_registrations() -> Dict[str, Any]:
    """给「等地址」的机器再试一轮（周期作业 ``host_sync`` 调用）。

    正常路径是创建时起的后台轮询（见 ``routers/vms._await_managed_registration``）；
    这里兜底两种它管不到的情况：**面板在那十分钟里重启过**、或机器起得特别慢。
    拿到地址就登记，拿不到就一直留着，直到保鲜期结束被丢掉 —— 镜像里没有
    qemu-guest-agent 的机器属于后者（PVE 侧无从得知它的地址）。
    """
    from . import guestip
    from .pve import client_for_connection

    data = await _load_pending()
    if not data:
        return {"checked": 0, "registered": 0, "pending": 0}

    registered: List[str] = []
    kept: Dict[str, Any] = {}
    for key, item in data.items():
        node = str(item.get("node") or "")
        vmid = _as_vmid(item.get("vmid"))
        conn_id = str(item.get("conn_id") or "")
        if not node or vmid is None:
            continue  # 脏数据：丢掉
        try:
            client = client_for_connection(conn_id)
            # 按「运行中」去问：Guest Agent 是唯一能给出 DHCP 地址的地方，
            # 机器还没起来时它会失败，那就留到下一轮
            ip = await guestip.resolve(
                client, {"node": node, "vmid": vmid, "type": "qemu", "status": "running"}
            )
        except Exception as exc:  # noqa: BLE001 - 拿不到就留到下一轮
            logger.info("待登记主机 %s/%s 暂不可用：%s", node, vmid, exc)
            kept[key] = item
            continue
        if not ip:
            kept[key] = item
            continue
        try:
            row = await register_managed_host(
                name=str(item.get("name") or f"{node}/{vmid}"),
                host=ip,
                ssh_username=str(item.get("ssh_username") or "root"),
                conn_id=conn_id,
                node=node,
                vmid=vmid,
                owner=str(item.get("owner") or ""),
            )
        except Exception:  # noqa: BLE001 - 登记失败留到下一轮再试
            logger.warning("登记待纳管主机 %s/%s 失败", node, vmid, exc_info=True)
            kept[key] = item
            continue
        if row:
            registered.append(str(row.get("id") or ""))
            logger.info(
                "DHCP 机器 %s/%s 已自报地址 %s，登记为受管主机", node, vmid, ip
            )

    if kept != data:
        try:
            await store.set_setting(PENDING_KEY, json.dumps(kept, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            logger.warning("回写待登记队列失败", exc_info=True)
    return {"checked": len(data), "registered": len(registered), "pending": len(kept)}


async def reconcile_panel_hosts() -> Dict[str, Any]:
    """核对「面板下发」的受管主机与 PVE 上的虚拟机是否一致，清掉多余的（周期作业）。

    为什么非要它：虚拟机可能在 PVE 界面 / API 上被直接删掉，这时
    :func:`purge_vm_hosts` 根本没机会执行 —— 没有这一步，那台机器会永远留在
    四套安全数据里，每轮巡检都往一个不存在的地址拨 SSH。

    **只核对 ``origin=panel``。** 手工添加（即便绑定了虚拟机）的主机归用户所有，
    后台作业不做删除：库里有大量 ``conn_id='default'`` 这类连接删除重建后留下
    的历史值，拿它去对账会被判成「所属连接已删除」，一觉醒来少几台机器。
    手工主机只在用户**显式删除虚拟机**时按当前连接精确匹配清理（见
    :func:`_is_vm_host`）。

    三条判定（按优先级），避免一次网络抖动变成批量误删：

    1. **墓碑优先**：``(连接, VMID)`` 出现在墓碑里，说明面板删过这台机器 ——
       后来者占用了同一个号也不算数，一律清掉（见 ``TOMBSTONE_KEY``）。少了这
       一条，VMID 被复用之后残留就永远清不掉了。
    2. 某条 PVE 连接的虚拟机清单读不到（PVE 挂了 / 网络不通 / 连接暂停）时，
       **它名下的主机本轮一律不动**，但会记进 ``skipped`` 如实报出来。
    3. 主机没记连接 id、或 vmid 为空（老数据）时不猜，记进 ``unresolved``。

    逐台 try/except：一台清理失败不该让后面几台这一轮全都做不成（``list_hosts``
    是 ``ORDER BY name``，同一台失败会永远排在最前面，等于整轮永久卡死）。

    清单取自 ``cluster_resources('vm')`` —— 与「虚拟机」列表页同一份数据。
    """
    from .pve import all_connection_clients
    from .store import get_connections

    # 先处理「等地址」的待登记机器（DHCP 下发的那类）。放在这里而不是函数末尾：
    # 「一台受管主机都还没有」正是这个场景的常态，而函数在中途就会提前返回。
    try:
        pending = await process_pending_registrations()
    except Exception:  # noqa: BLE001 - 兜底失败不该影响本轮核对
        logger.warning("处理待登记受管主机失败", exc_info=True)
        pending = {"checked": 0, "registered": 0, "pending": 0}
    # 再重试「删除时没清干净」的补偿项：它们同样是残留，只是来得更早
    try:
        retried = await process_pending_cleanup()
    except Exception:  # noqa: BLE001
        logger.warning("重试受管主机清理补偿队列失败", exc_info=True)
        retried = {"checked": 0, "removed": 0, "pending": 0}

    rows = await list_hosts()
    # 只核对面板下发的行：手工主机归用户所有，后台作业不替用户删（见函数说明）。
    hosts = [
        row
        for row in rows
        if is_panel_managed(row) and _as_vmid(row.get("vmid")) is not None
    ]
    # 关联信息不全的面板主机：无从核对，不猜也不删，但要如实报出来（否则永远隐身）
    unresolved = [
        str(row.get("id") or "")
        for row in rows
        if is_panel_managed(row) and _as_vmid(row.get("vmid")) is None
    ]

    tombs = await load_tombstones()
    if not hosts:
        return {
            "checked": 0,
            "removed": 0,
            "hosts": [],
            "renamed": [],
            "pending": pending,
            "retried": retried,
            "tombstoned": 0,
            "skipped": [],
            "failed": [],
            "unresolved": unresolved,
        }

    known_conns = {str(item.get("id") or "") for item in get_connections()}
    if not known_conns:
        # 一条 PVE 连接都没有：无从核对，什么都不动
        return {
            "checked": 0,
            "removed": 0,
            "hosts": [],
            "renamed": [],
            "pending": pending,
            "retried": retried,
            "tombstoned": 0,
            "skipped": [],
            "failed": [],
            "unresolved": unresolved,
        }

    inventory: Dict[str, Dict[int, Dict[str, str]]] = {}
    for profile, client in all_connection_clients():
        cid = str(profile.get("id") or "")
        try:
            resources = await client.cluster_resources("vm")
        except Exception as exc:  # noqa: BLE001 - 单条连接读不到清单，跳过它的主机
            logger.info(
                "读取 PVE 连接 %s 的虚拟机清单失败，本轮跳过其受管主机：%s", cid, exc
            )
            continue
        # 只留 vmid + 名称 / 节点：见 _is_vm_host 里「为什么不比节点名」的说明。
        # 名称用来顺手修掉「虚拟机在面板外改过名」的受管主机显示名。
        inventory[cid] = {
            int(vm["vmid"]): {
                "name": str(vm.get("name") or ""),
                "node": str(vm.get("node") or ""),
            }
            for vm in (resources or [])
            if vm.get("vmid") is not None
        }

    removed: List[str] = []
    renamed: List[str] = []
    skipped: List[str] = []
    failed: List[str] = []
    tombstoned = 0
    for row in hosts:
        host_id = str(row.get("id") or "")
        cid = str(row.get("conn_id") or "")
        vmid = _as_vmid(row.get("vmid"))
        if not cid:
            skipped.append(host_id)
            continue  # 不知道属于哪条连接，没有证据
        try:
            # 墓碑优先于清单：VMID 被新机器复用后，清单里当然「还在」
            if _tomb_key(cid, vmid) in tombs:
                reason = "虚拟机已被回收（VMID 已被复用）"
                tombstoned += 1
            elif cid not in known_conns:
                reason = "所属 PVE 连接已被删除"
            elif cid in inventory:
                seen = inventory[cid].get(vmid)
                if seen is not None:
                    # 虚拟机改名（面板外改的 / 面板重启期间改的）也在这里补齐：
                    # 只同步自动命名的行，用户手工起的名字保持原样。
                    current = str(row.get("name") or "")
                    if (
                        is_panel_managed(row)
                        and seen["name"]
                        and _is_auto_host_name(current, vmid)
                    ):
                        target = managed_host_name(
                            seen["name"], seen["node"] or row.get("node") or "", vmid
                        )
                        if target != current and await _set_managed_host_name(
                            host_id, target
                        ):
                            renamed.append(host_id)
                    continue
                reason = "虚拟机已不存在"
            else:
                skipped.append(host_id)  # 本轮没拿到这条连接的清单，不删
                continue
            if host_id and await purge_host(host_id):
                removed.append(host_id)
                logger.info(
                    "受管主机 %s 已自动移除（%s）", row.get("name") or host_id, reason
                )
        except Exception as exc:  # noqa: BLE001 - 单台失败不能拖垮整轮
            failed.append(host_id)
            logger.warning(
                "自动移除受管主机 %s 失败（本轮跳过，下一轮再试）：%s",
                row.get("name") or host_id,
                exc,
                exc_info=True,
            )

    if skipped:
        logger.info(
            "受管主机核对：%d 台本轮无法判定（连接未记 / 清单读不到），保持不动：%s",
            len(skipped),
            ", ".join(skipped[:10]),
        )
    if unresolved:
        logger.info(
            "受管主机核对：%d 台面板下发主机缺少 VMID 关联，无法自动清理：%s",
            len(unresolved),
            ", ".join(unresolved[:10]),
        )
    if renamed:
        logger.info(
            "受管主机核对：%d 台的显示名已跟随虚拟机改名：%s",
            len(renamed),
            ", ".join(renamed[:10]),
        )
    return {
        "checked": len(hosts),
        "removed": len(removed),
        "hosts": removed,
        "renamed": renamed,
        "pending": pending,
        "retried": retried,
        "tombstoned": tombstoned,
        "skipped": skipped,
        "failed": failed,
        "unresolved": unresolved,
    }


def decrypt_secret(row: Dict[str, Any]) -> str:
    raw = str(row.get("secret") or "")
    if not raw:
        return ""
    if crypto.is_encrypted(raw):
        return crypto.decrypt(raw)
    return raw  # 历史明文（不应出现）


# ------------------------------------------------------------------ SSH 连接

class FingerprintMismatch(RuntimeError):
    """主机指纹与库里记录的不一致 —— 可能是中间人。"""

    def __init__(self, message: str, expected: str = "", actual: str = "") -> None:
        super().__init__(message)
        # 结构化带上两个指纹：自检接口要把「记录值 / 实际值」原样交给界面，
        # 让用户对着这两串字自己判断，而不是去解析异常消息里的文本
        #（消息随时可能改措辞或被翻译，解析它等于把界面绑死在文案上）。
        self.expected = expected
        self.actual = actual


class _CapturePolicy(paramiko.MissingHostKeyPolicy):
    """记录对端指纹：库里有就比对，没有就先记下来让调用方决定。"""

    def __init__(self, expected: str = "") -> None:
        self.expected = expected
        self.seen = ""

    def missing_host_key(self, client, hostname, key) -> None:  # noqa: ANN001
        fingerprint = _fingerprint(key)
        self.seen = fingerprint
        if self.expected and self.expected != fingerprint:
            raise FingerprintMismatch(
                i18n.t(
                    "ssh.fingerprintMismatch",
                    expected=self.expected,
                    actual=fingerprint,
                ),
                expected=self.expected,
                actual=fingerprint,
            )


def _fingerprint(key: Any) -> str:
    import base64
    import hashlib

    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _load_key(text: str) -> Any:
    """逐个尝试常见密钥类型。

    用 ``getattr`` 取类：paramiko 各版本的类名并不一致（5.x 已经没有 DSSKey），
    直接写 ``paramiko.DSSKey`` 会在构造候选列表时就抛 AttributeError。
    """
    loaders = [
        cls
        for cls in (
            getattr(paramiko, name, None)
            for name in ("Ed25519Key", "RSAKey", "ECDSAKey", "DSSKey")
        )
        if cls is not None
    ]
    for loader in loaders:
        try:
            return loader.from_private_key(io.StringIO(text))
        except Exception:  # noqa: BLE001 - 逐个尝试各种密钥类型
            continue
    raise ValueError(
        "私钥无法解析：仅支持无口令的 Ed25519 / RSA / ECDSA 私钥（PEM 或 OpenSSH 格式）"
    )


def server_key_fingerprint(client: paramiko.SSHClient) -> str:
    """直接问已建立的连接要对端主机密钥指纹。

    **不能只依赖 ``_CapturePolicy`` 的回调**：paramiko 只在「密钥不在已知列表里」
    时才回调它。只要目标主机出现在面板本机的 ``~/.ssh/known_hosts`` 中，回调就不会
    触发、``policy.seen`` 是空串，于是「确认并信任」会返回成功却什么也没记下来
    （指纹字段留空、界面上的「未确认」永远消不掉）。所以指纹一律以 transport 为准。
    """
    try:
        transport = client.get_transport()
        key = transport.get_remote_server_key() if transport is not None else None
    except Exception:  # noqa: BLE001 - 取不到指纹不该让连接本身失败
        return ""
    return _fingerprint(key) if key is not None else ""


def is_panel_managed(row: Dict[str, Any]) -> bool:
    """这台主机是不是「面板下发虚拟机时自动登记」的（见 ``ORIGIN_PANEL``）。

    这类主机的首次信任由面板自己完成，不需要用户在界面上点确认 —— 面板刚刚
    才把公钥写进那台机器的 cloud-init，没有第三方插手的窗口。手工添加的主机
    不享受这个待遇：面板无法证明那把主机密钥是它自己部署的。
    """
    return str(row.get("origin") or ORIGIN_MANUAL) == ORIGIN_PANEL


def _probe_fingerprint(row: Dict[str, Any]) -> str:
    """连一次只为拿指纹（阻塞，调用方负责 to_thread）。"""
    client, fingerprint = _connect({**row, "known_host": ""}, trust_first=True)
    try:
        return fingerprint
    finally:
        client.close()


async def adopt_panel_hosts() -> int:
    """给「面板下发」的主机补上首见指纹，返回本次补了几台。

    为什么非要有这一步：:func:`_connect` 对面板下发的主机放行「首次连接免确认」，
    但**指纹不记下来就等于每次连接都重新 TOFU** —— 对端日后换了主机密钥也发现
    不了。这里在周期任务里补记，把那个窗口收窄成「首启到第一次巡检」。

    机器刚建好还没起来、或 cloud-init 还没落盘公钥时连不上，都是**正常**的：
    记一条 info 等下一轮，不算错误。
    """
    try:
        rows = await list_hosts(include_disabled=False)
    except Exception:  # noqa: BLE001 - 读不到主机列表不该让后台任务炸掉
        logger.exception("读取受管主机失败，跳过面板主机指纹采纳")
        return 0
    adopted = 0
    for row in rows:
        if not is_panel_managed(row) or str(row.get("known_host") or ""):
            continue
        try:
            fingerprint = await asyncio.to_thread(_probe_fingerprint, dict(row))
        except Exception as exc:  # noqa: BLE001 - 没起来 / 不可达都很正常
            logger.info("面板下发主机 %s 暂不可达，稍后再试：%s", row.get("host"), exc)
            continue
        if not fingerprint:
            continue
        await save_host({**row, "known_host": fingerprint}, row.get("updated_by") or "")
        adopted += 1
        logger.info("已采纳面板下发主机 %s 的指纹 %s", row.get("host"), fingerprint)
    return adopted


async def adopt_new_host(host_id: str, tries: int = 15, delay: float = 20.0) -> None:
    """为**刚下发**的机器就近重试采纳指纹（后台任务，不阻塞创建请求）。

    VM 起来、cloud-init 把公钥落盘都不是瞬时的，所以按固定间隔重试一段时间，
    成功即停。为什么要专门做这件事：只靠周期巡检（``evaluate_fleet`` →
    ``adopt_panel_hosts``）的话，用户勾完「接入安全管控」建完机器，界面上会先
    显示「未确认」，得等下一轮巡检才消失 —— 给人「还要我去点一下」的错觉。
    这里把常见情况（机器几分钟内起来）提前到「建完基本就已就绪」。

    一直连不上也不算错：周期巡检仍会兜底。
    """
    for _ in range(max(1, tries)):
        try:
            rows = await list_hosts(include_disabled=False)
            row = next((r for r in rows if str(r.get("id")) == host_id), None)
            if row is None:
                return  # 机器已被删，不用再试
            if str(row.get("known_host") or ""):
                return  # 已经采纳过了
            fingerprint = await asyncio.to_thread(_probe_fingerprint, dict(row))
            if fingerprint:
                await save_host(
                    {**row, "known_host": fingerprint}, row.get("updated_by") or ""
                )
                logger.info(
                    "面板下发主机 %s 已自动接入（指纹 %s）", row.get("host"), fingerprint
                )
                return
        except Exception as exc:  # noqa: BLE001 - 机器没起来 / 不可达都很正常
            logger.debug("面板下发主机 %s 尚未就绪：%s", host_id, exc)
        await asyncio.sleep(delay)


def _connect(row: Dict[str, Any], trust_first: bool = False) -> Tuple[paramiko.SSHClient, str]:
    """建立 SSH 连接（阻塞，调用方负责 to_thread）。

    刻意**不**调用 ``load_system_host_keys()``：面板只信自己库里的那份指纹（TOFU）。
    引入系统 known_hosts 会有两个副作用 —— 命中条目时绕过策略回调（指纹取不到，
    见 :func:`server_key_fingerprint`），以及密钥轮换后由 paramiko 直接抛
    ``BadHostKeyException``，让界面上的「重新信任」失灵。信任来源必须唯一。
    """
    client = paramiko.SSHClient()
    policy = _CapturePolicy(str(row.get("known_host") or ""))
    client.set_missing_host_key_policy(policy)
    kwargs: Dict[str, Any] = {
        "hostname": str(row.get("host") or ""),
        "port": int(row.get("port") or 22),
        "username": str(row.get("username") or "root"),
        "timeout": DEFAULT_TIMEOUT,
        "banner_timeout": DEFAULT_TIMEOUT,
        "auth_timeout": DEFAULT_TIMEOUT,
        "allow_agent": False,
        "look_for_keys": False,
    }
    secret = decrypt_secret(row)
    has_stored_secret = bool(str(row.get("secret") or ""))
    if has_stored_secret and not secret:
        # 密文在，但解不开（SECRET_KEY 变更 / 更早的加密上下文）。不要把它
        # 当成「没配置」直接去连 —— paramiko 只会抛
        # ``No authentication methods available``，用户完全看不出该改什么。
        raise ValueError(
            "该主机保存的 SSH 凭据无法解密（SECRET_KEY 变更过？），"
            "请到「受管主机」重新填写私钥或口令"
        )
    auth_type = str(row.get("auth_type") or "key").strip().lower()
    looks_like_key = "PRIVATE KEY" in secret
    if auth_type == "password":
        if not secret:
            raise ValueError(
                "该主机使用口令登录，但没有保存口令；请到「受管主机」重新填写"
            )
        if looks_like_key:
            # 很常见的误配：先按密钥建的主机改成「口令」，私钥没换就直接测连接。
            # 直接把私钥当口令发出去，服务端只会回一句 Authentication failed。
            raise ValueError(
                "该主机的登录方式被设为「口令」，但保存的内容是私钥；"
                "请重新填写登录口令，或把登录方式改回「密钥」"
            )
        kwargs["password"] = secret
    else:
        if not secret:
            raise ValueError(
                "该主机使用密钥登录，但没有保存私钥；请到「受管主机」重新填写"
            )
        if not looks_like_key:
            raise ValueError(
                "该主机的登录方式被设为「密钥」，但保存的内容不是私钥；"
                "请粘贴以 -----BEGIN ... PRIVATE KEY----- 开头的私钥，"
                "或把登录方式改为「口令」"
            )
        kwargs["pkey"] = _load_key(secret)
    try:
        client.connect(**kwargs)
    except FingerprintMismatch:
        client.close()
        raise
    except paramiko.AuthenticationException as exc:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        # paramiko 只会给一句英文 “Authentication failed.”，用户完全不知道该改
        # 什么。把最常见的四种原因摆出来（审计/使用反馈：终端只显示这一句时，
        # 用户会误以为是面板故障）。
        raise RuntimeError(
            i18n.pick(
                "SSH 认证失败：目标机拒绝了用户名 / 口令或私钥。请依次核对："
                "①「受管主机」里的用户名是否正确；"
                "② 登录口令是否改过；"
                "③ 服务器是否禁用了口令登录（sshd 的 PasswordAuthentication no）；"
                "④ 面板下发的虚拟机是否还信任当前面板公钥"
                "（轮换过面板密钥的需要重新下发公钥）。",
                "SSH authentication failed: the target rejected the username, "
                "password, or key. Check: (1) the username saved for this managed "
                "host; (2) whether the password changed; (3) whether the server "
                "disables password auth (PasswordAuthentication no); (4) whether a "
                "panel-provisioned VM still trusts the current panel public key "
                "(re-deploy the key after rotating it).",
            )
        ) from exc
    except Exception as exc:  # noqa: BLE001
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"SSH 连接失败：{exc}") from exc
    fingerprint = (
        server_key_fingerprint(client)
        or policy.seen
        or str(row.get("known_host") or "")
    )
    if not row.get("known_host") and not trust_first and not is_panel_managed(row):
        # 第一次连接：没有指纹记录且未授权信任 → 断开，把指纹交给调用方确认
        client.close()
        raise RuntimeError(
            "首次连接该主机，需要先确认指纹 " + fingerprint
            + "（在主机管理里点「确认并信任」）"
        )
    # 池化复用的连接会长时间挂着：开 keepalive，免得空闲一会儿就被对端悄悄断开
    try:
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(30)
    except Exception:  # noqa: BLE001 - 设置失败不影响本次连接
        logger.debug("设置 SSH keepalive 失败", exc_info=True)
    return client, fingerprint


def verify_auth(row: Dict[str, Any]) -> Tuple[bool, str]:
    """完整做一次 SSH 建连（认证 + 指纹策略），成功返回 ``(True, 指纹)``。

    给终端预检用：只探 TCP 端口会得出「网络通」，但真正打开终端时才在
    ``Authentication failed`` 上失败 —— 用户看到的是 WebSocket 一句笼统的错误，
    根本不知道是用户名、口令、私钥还是 sshd 配置的问题。这里复用与终端**完全
    相同**的 :func:`_connect`，把原因在普通 HTTP 响应里说清楚。
    """
    client: Optional[paramiko.SSHClient] = None
    try:
        client, fingerprint = _connect(row)
        return True, fingerprint
    except Exception as exc:  # noqa: BLE001 - 预检就是把异常翻译成可读原因
        return False, str(exc)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def _sudo_prefix(row: Dict[str, Any]) -> str:
    return "sudo -n " if row.get("use_sudo") else ""


# ------------------------------------------------------------------ 连接复用
# 每台主机每次 run_command 都新建一条 SSH：握手 + 认证要几百毫秒到几秒。巡检一轮
# 对同一台主机只跑一条命令，但「告警 / 端口 / 基线 / 登录审计」几套作业会反复连
# 同一批主机 —— 每条命令都重新握手纯属浪费。这里按主机复用一个连接池。
#
# 三条边界：
# 1. **同一连接不并发使用**：每台主机一把锁，把它的命令串行化（paramiko 的连接
#    不是为并发使用设计的）；
# 2. **失效即重建**：借出时用 ``transport.is_active()`` 判断，断了就丢掉重连；
# 3. **只管 run_command**：``open_command``（备份 / 终端流式）有自己的生命周期，
#    不池化。

class _PooledConnection:
    """池里的一条 SSH 连接 + 它在跑的命令数。"""

    __slots__ = ("client", "lock", "active", "last_used", "retired")

    def __init__(self, client: Any) -> None:
        self.client = client
        self.lock = threading.Lock()
        #: 正在该连接上执行的命令数。清理只能关 0 的连接 —— 长命令（安装
        #: Guest Agent、cloud-init 等待）动辄几分钟，超过空闲 TTL 并不代表它
        #: 已经不用了，关掉会把正在跑的命令变成「无输出」失败。
        self.active = 0
        self.last_used = time.time()
        #: 已从池里摘掉、等正在跑的命令结束后再关
        self.retired = False


#: 空闲多久就关掉（秒）：太短失去复用意义，太长对端早已断开。
POOL_IDLE_TTL = 180.0
#: 池子上限：超过就淘汰最旧的连接。
POOL_MAX = 32

_pool: Dict[str, _PooledConnection] = {}
_pool_guard = threading.Lock()


def _pool_key(row: Dict[str, Any]) -> str:
    return str(row.get("id") or "") or f"{row.get('host')}:{row.get('port')}"


def _close_quietly(client: Any) -> None:
    try:
        client.close()
    except Exception:  # noqa: BLE001 - 关闭失败无关紧要
        pass


def _retire_entry(entry: _PooledConnection) -> None:
    """把一条连接标记为「用完即关」。正在跑命令时不立即关 —— 关掉会把那条
    命令变成无输出的异常失败，还会在远端留下孤儿进程。"""
    with _pool_guard:
        entry.retired = True
        close_now = entry.active <= 0
    if close_now:
        _close_quietly(entry.client)


def _release_entry(entry: _PooledConnection) -> None:
    """一条命令结束：归还活跃计数，若是已退役的最后一条命令则顺手关闭。"""
    with _pool_guard:
        entry.active = max(0, entry.active - 1)
        entry.last_used = time.time()
        close_now = entry.retired and entry.active <= 0
    if close_now:
        _close_quietly(entry.client)


def _sweep_pool() -> None:
    """淘汰空闲过久与超上限的连接。惰性调用（借连接时顺手做一次）。

    **正在执行命令的连接不参与淘汰**：``last_used`` 只在开始 / 结束时更新，
    一条跑几分钟的命令（装 Guest Agent、等 cloud-init）很容易超过空闲 TTL，
    但此刻关掉连接等于把命令拦腰截断（现场表现是「无输出」失败且远端命令
    变成孤儿继续跑）。
    """
    now = time.time()
    with _pool_guard:
        for key, entry in list(_pool.items()):
            if entry.active > 0:
                continue
            if now - entry.last_used > POOL_IDLE_TTL:
                _pool.pop(key, None)
                _close_quietly(entry.client)
        while len(_pool) > POOL_MAX:
            idle = [
                (key, entry)
                for key, entry in _pool.items()
                if entry.active <= 0
            ]
            if not idle:
                break
            key, entry = min(idle, key=lambda kv: kv[1].last_used)
            _pool.pop(key, None)
            _close_quietly(entry.client)


def _drop(row: Dict[str, Any]) -> None:
    """把这台主机的连接从池里摘掉；有命令在跑时等它结束再关。"""
    key = _pool_key(row)
    with _pool_guard:
        entry = _pool.pop(key, None)
    if entry is not None:
        _retire_entry(entry)


def forget_connection(host_id: str) -> None:
    """忘掉一台主机的池化连接（地址 / 凭据改了、或主机被删除时调）。"""
    with _pool_guard:
        entry = _pool.pop(str(host_id or ""), None)
    if entry is not None:
        _retire_entry(entry)


def close_pool() -> None:
    """关闭所有池化连接（进程退出时调用）。"""
    with _pool_guard:
        entries = list(_pool.values())
        _pool.clear()
    for entry in entries:
        _close_quietly(entry.client)


def _acquire_pooled(row: Dict[str, Any]) -> _PooledConnection:
    """借一条可用连接；没有 / 已失效则新建（新建可能抛：未信任指纹、认证失败…）。"""
    key = _pool_key(row)
    _sweep_pool()

    with _pool_guard:
        entry = _pool.get(key)
        if entry is not None:
            transport = entry.client.get_transport()
            if transport is not None and transport.is_active():
                entry.last_used = time.time()
                return entry
            _pool.pop(key, None)
            _close_quietly(entry.client)

    client, _fingerprint = _connect(row)
    entry = _PooledConnection(client)
    with _pool_guard:
        existing = _pool.get(key)
        if existing is not None:
            transport = existing.client.get_transport()
            if transport is not None and transport.is_active():
                # 竞态：别人抢先放进来了，用自己的即可
                _close_quietly(client)
                existing.last_used = time.time()
                return existing
            _pool.pop(key, None)
            _close_quietly(existing.client)
        _pool[key] = entry
    return entry


def _open_channel(
    client: Any, command: str, timeout: float
) -> Tuple[Any, Any, Any]:
    """建立命令 channel。这一步失败说明**命令还没发出去**。"""
    return client.exec_command(command, timeout=timeout)


def _read_channel(
    stdout: Any,
    stderr: Any,
    on_output: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """读完一条命令的输出，返回 (成功?, 完整输出)。

    给了 ``on_output`` 就**边读边交出去**：AI 终端靠它在命令跑的时候就能看到
    输出，而不是等整条命令结束才一次性刷屏。回调在**阻塞线程**里被调用，实现方
    必须自己保证线程安全（见 ``aiterm.TerminalSession.feed_stream``）。

    不给回调时走 ``read()`` 一次读全：巡检、备份这类批量调用不需要实时性，
    少一层循环。
    """
    channel = stdout.channel
    if on_output is None:
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = channel.recv_exit_status()
        try:
            channel.close()
        except Exception:  # noqa: BLE001
            pass
        return code == 0, (out or "") + (err or "")

    # 增量解码：一次 recv 完全可能把多字节 UTF-8 字符劈成两半，to-decode 会变成
    # 一串替换符，中文输出就全废了。
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    parts: List[str] = []

    def _push(data: bytes) -> None:
        text = decoder.decode(data)
        if not text:
            return
        parts.append(text)
        try:
            on_output(text)
        except Exception:  # noqa: BLE001 - 镜像失败不能影响命令本身
            logger.debug("命令输出回调失败", exc_info=True)

    timed_out = False
    try:
        while True:
            moved = False
            while channel.recv_ready():
                _push(channel.recv(32768))
                moved = True
            while channel.recv_stderr_ready():
                _push(channel.recv_stderr(32768))
                moved = True
            # eof_received 只说明对端不再写，缓冲区里可能还有尾巴要读干净
            if (
                getattr(channel, "eof_received", False)
                and not channel.recv_ready()
                and not channel.recv_stderr_ready()
            ):
                break
            if not moved:
                time.sleep(0.02)
    except socket.timeout:
        # 超时也要把已经拿到的输出留下：用户至少能看到命令停在哪一步
        timed_out = True

    tail = decoder.decode(b"", final=True)
    if tail:
        parts.append(tail)
        try:
            on_output(tail)
        except Exception:  # noqa: BLE001
            logger.debug("命令输出回调失败", exc_info=True)
    try:
        code = channel.recv_exit_status()
    except Exception:  # noqa: BLE001 - 通道已断时拿不到退出码
        code = -1
    try:
        channel.close()
    except Exception:  # noqa: BLE001
        pass
    return (code == 0 and not timed_out), "".join(parts)


def run_command_sync(
    row: Dict[str, Any],
    command: str,
    timeout: float = DEFAULT_TIMEOUT,
    on_output: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """在远程主机上跑一条命令（阻塞版本）。返回 (成功?, 输出)。

    复用池里的连接（见上面「连接复用」）。只在 **channel 建立**那一步失败时重试
    一次 —— 那一步失败说明命令根本没发出去，重试是安全的；读取阶段失败不重试，
    因为命令可能已经执行过（重放会重复执行）。
    """
    entry = _acquire_pooled(row)
    try:
        with entry.lock:
            entry.last_used = time.time()
            channel = _open_channel(entry.client, command, timeout)
    except Exception:
        # 连接层面失败：丢掉这条连接，重建后重试一次
        _drop(row)
        entry = _acquire_pooled(row)
        with entry.lock:
            entry.last_used = time.time()
            channel = _open_channel(entry.client, command, timeout)

    # 命令已发出 —— 之后的失败一律如实抛出，不重试。
    # 活跃计数在发命令后加、命令结束才减：这期间连接不会被空闲清理 /
    # 凭据刷新误关（见 _sweep_pool / _retire_entry）。
    with _pool_guard:
        entry.active += 1
    _stdin, stdout, stderr = channel
    try:
        return _read_channel(stdout, stderr, on_output)
    finally:
        _release_entry(entry)


async def run_command(
    row: Dict[str, Any],
    command: str,
    timeout: float = DEFAULT_TIMEOUT,
    on_output: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """在远程主机上跑一条命令。

    ``on_output`` 给了就把输出**边产边交**（在阻塞线程里回调），用于把 AI 执行
    过程实时镜像到终端；不给就照旧一次性返回。
    """
    # 走巡检专用线程池：SSH 建立与读取全程阻塞，别占事件循环的默认 executor
    return await taskpool.run_blocking(run_command_sync, row, command, timeout, on_output)


#: 可达性预探测的超时（秒）。比 DEFAULT_TIMEOUT（20 秒）短得多：目的只是快速
#: 判断「TCP 能不能连上」，连不上就没必要再等一条完整的 SSH 握手。
REACHABLE_TIMEOUT = 3.0

#: 预探测失败时写进报告的原因（安全基线 / 端口巡检共用）。
UNREACHABLE_ERROR = "主机不可达：SSH 端口无响应（已跳过深度体检）"


def _probe_sync(row: Dict[str, Any], timeout: float) -> None:
    host = str(row.get("host") or "")
    port = int(row.get("port") or 22)
    with socket.create_connection((host, port), timeout=timeout):
        return


async def probe_reachable(
    row: Dict[str, Any], timeout: float = REACHABLE_TIMEOUT
) -> bool:
    """快速判断主机的 SSH 端口是否可达（只做 TCP 连接，不做认证）。

    深度体检对每台主机跑一条 45 秒超时的命令。主机宕机 / 网络不通时，那条命令要
    一直等到超时才失败 —— 一轮下来被拖满。先用几秒钟的 TCP 探测挡在前面：不可达
    的直接快速失败，可达的再进深度体检。

    注意：TCP 通 ≠ SSH 认证通过。认证失败仍会在后续 :func:`run_command` 里如实
    报错；这里只是把「连都连不上」这一类最慢的情况提前截断。
    """
    try:
        await taskpool.run_blocking(_probe_sync, row, timeout)
        return True
    except Exception:  # noqa: BLE001 - 超时 / 拒绝连接 / DNS 失败都算不可达
        return False


async def open_command(
    row: Dict[str, Any], command: str, timeout: float = DEFAULT_TIMEOUT
) -> Tuple[paramiko.SSHClient, Any, Any]:
    """打开一条远程命令，返回 ``(client, stdout, stderr)`` 供调用方边读边转发。

    与 :func:`run_command` 的区别是**不把输出读进内存**：备份归档动辄几个 GB，
    整份读进来会把面板内存吃光。三条约定：

    * 读取请用 ``await asyncio.to_thread(stdout.read, chunk)`` —— paramiko 的读取
      是阻塞的，直接在事件循环里调用会卡住所有请求；
    * 命令的退出码要在读完 stdout 之后用 ``stdout.channel.recv_exit_status()`` 取，
      失败信息在 ``stderr``；
    * 调用方必须在 ``finally`` 里 ``client.close()``，否则连接会一直挂着。
    """
    client, _ = await asyncio.to_thread(_connect, row)
    try:
        _stdin, stdout, stderr = await asyncio.to_thread(
            client.exec_command, command, timeout=timeout
        )
    except Exception:  # noqa: BLE001 - 打开失败也要把连接关掉
        client.close()
        raise
    return client, stdout, stderr


def write_file_sync(row: Dict[str, Any], path: str, content: str) -> Tuple[bool, str]:
    """写远程文件：先用 SFTP，失败再退回 sudo tee（口令 / 非 root 场景）。

    这是阻塞实现，由 :func:`write_file` 丢进线程池执行；不能声明为 ``async def``，
    否则 ``asyncio.to_thread`` 只会拿到一个未 await 的协程对象。
    """
    client, _ = _connect(row)
    try:
        try:
            sftp = client.open_sftp()
            with sftp.open(path, "w") as handle:
                handle.write(content)
            sftp.close()
            return True, ""
        except Exception as exc:  # noqa: BLE001 - 权限不足等情况
            fallback_error = str(exc)
    finally:
        client.close()
    # 退回：把内容交给远程的 tee。内容由面板生成；**路径必须转义** —— 它来自
    # ``/etc/fail2ban/jail.d/panel-<jail>.local``，一旦 jail 里混进 ``;`` / ``$()``，
    # 未加引号的路径就是一条以 sudo 执行的注入点。
    command = f"{_sudo_prefix(row)}tee {shlex.quote(path)} > /dev/null"
    client, _ = _connect(row)
    try:
        _, stdout, stderr = client.exec_command(command, timeout=DEFAULT_TIMEOUT)
        stdout.channel.send(content.encode("utf-8"))
        stdout.channel.shutdown_write()
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
    finally:
        client.close()
    if code != 0:
        return False, f"SFTP 写入失败（{fallback_error}），tee 也失败：{err.strip()}"
    return True, ""


async def write_file(row: Dict[str, Any], path: str, content: str) -> Tuple[bool, str]:
    return await asyncio.to_thread(write_file_sync, row, path, content)


async def test_host(row: Dict[str, Any], trust_first: bool = False) -> Dict[str, Any]:
    """连通性自检：能连上吗、是谁、有没有 fail2ban、日志源是什么。"""
    try:
        client, fingerprint = await asyncio.to_thread(_connect, row, trust_first)
    except FingerprintMismatch as exc:
        # 指纹不一致要单独成一类结果：界面据此把「重新信任」按钮亮出来
        #（普通连接失败可没什么可信任的）。两个指纹一并返回，用户要的就是
        # 拿它们跟自己的记录比对。
        return {
            "ok": False,
            "detail": str(exc),
            "fingerprint": exc.actual,
            "mismatch": True,
            "expected": exc.expected,
            "actual": exc.actual,
        }
    except Exception as exc:  # noqa: BLE001 - 各种网络/认证错误都要给成人话
        return {"ok": False, "detail": str(exc), "fingerprint": ""}
    try:
        commands = {
            "hostname": "hostname",
            "user": "whoami",
            "fail2ban": f"{_sudo_prefix(row)}fail2ban-client --version",
            "journal": "command -v journalctl",
            "secure": "test -r /var/log/secure && echo readable",
            "authlog": "test -r /var/log/auth.log && echo readable",
        }
        result: Dict[str, Any] = {"ok": True, "detail": "", "fingerprint": fingerprint}
        for key, command in commands.items():
            ok, out = await run_command(row, command, timeout=10)
            result[key] = out.strip() if ok else ""
        result["sudo_works"] = bool(result["user"]) and str(result["user"]).strip() != ""
        return result
    finally:
        client.close()


async def trust_fingerprint(row: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """显式确认并记住指纹。

    ``force=False``：首次信任 —— 库里还没有指纹（或本来就与实际一致）时用。
    ``force=True``：**重新信任** —— 实际指纹与库里记录的不一致时，管理员排查
    （确认是重装系统 / 轮换过 SSH 主机密钥，而不是中间人）后用实际指纹覆盖记录。

    为什么非要一个显式开关、不让它「不一致就自己覆盖」：主机密钥变了正是中间人
    攻击的特征。默认拒绝、由人来按这个确认，这个确认才有分量。
    """
    previous = str(row.get("known_host") or "")
    # 重新信任时必须先把旧指纹摘掉再连：_CapturePolicy 拿它做比对，留着就会
    # 当场再抛一次 FingerprintMismatch —— 按钮点了等于没点。
    target = {**row, "known_host": ""} if force else row
    try:
        client, fingerprint = await asyncio.to_thread(_connect, target, True)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "detail": str(exc),
            "fingerprint": "",
            "previous": previous,
        }
    client.close()
    if not fingerprint:
        # 宁可报错也不能「成功但没记下」：那会让界面上的「未确认」永远消不掉，
        # 用户点多少次都像没反应。
        return {
            "ok": False,
            "fingerprint": "",
            "previous": previous,
            "detail": i18n.tr(
                "没能从这台主机取到 SSH 指纹：请确认地址、端口与 SSH 服务正常后重试"
            ),
        }
    if previous == fingerprint:
        return {
            "ok": True,
            "fingerprint": fingerprint,
            "previous": previous,
            "changed": False,
            "detail": i18n.tr("主机指纹与记录一致，无需更新"),
        }
    await save_host({**row, "known_host": fingerprint}, row.get("updated_by") or "")
    return {
        "ok": True,
        "fingerprint": fingerprint,
        "previous": previous,
        "changed": bool(previous),
        "detail": i18n.tr("已更新主机指纹") if previous else i18n.tr("已记录主机指纹"),
    }


# ------------------------------------------------------------- 远程日志与统计

def log_command(row: Dict[str, Any], since_ts: float) -> str:
    source = str(row.get("log_source") or "auto")
    prefix = _sudo_prefix(row)
    if source == "secure":
        return f"{prefix}tail -n 20000 /var/log/secure 2>/dev/null"
    if source == "auth.log":
        return f"{prefix}tail -n 20000 /var/log/auth.log 2>/dev/null"
    if source == "journalctl":
        return f"{prefix}journalctl -u ssh -u sshd --since @{int(since_ts)} -o short-iso --no-pager -n 20000"
    return prefix + READ_LOG_CMD.format(since=int(since_ts))


async def remote_report(row: Dict[str, Any], hours: int = 24) -> Dict[str, Any]:
    """在远程主机上取日志并聚合，结构与本机 collect() 一致。"""
    since_ts = time.time() - max(1, min(168, hours)) * 3600
    try:
        ok, output = await run_command(row, log_command(row, since_ts), timeout=LOG_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 连接/认证/超时都按「这台读不到」处理，不能让整页 500
        ok, output = False, str(exc)
    report: Dict[str, Any] = {
        "host_id": row.get("id"),
        "host": row.get("host"),
        "name": row.get("name"),
        "ok": ok,
        "error": "" if ok else output.strip()[:300],
        "source": {
            "kind": "ssh",
            "path": str(row.get("host") or ""),
            "label": f"ssh://{row.get('username')}@{row.get('host')}",
            "available": ok,
            "host": str(row.get("name") or row.get("host") or ""),
            "detail": "远程执行" if ok else output.strip()[:200],
        },
        "summary": {"failures": 0, "distinct_ips": 0, "distinct_users": 0, "logins": 0},
        "top_ips": [],
        "top_users": [],
        "logins": [],
        "since": int(since_ts),
        "generated_at": int(time.time()),
    }
    if not ok:
        return report
    events = sshguard.parse_lines(output.splitlines())
    # 远程主机的 22 同样可能经 frp 暴露：它 sshd 日志里的来源是入口机地址，
    # 聚合前用入口机 haproxy 日志换回真实来源（和面板本机同一套逻辑，只是
    # frontend 不同 —— 靠「后端地址:端口」自动对出来）
    try:
        await sshguard.restore_real_ips(
            events,
            hours,
            host_id=str(row.get("id") or ""),
            addr=str(row.get("host") or ""),
            port=int(row.get("port") or 22),
        )
    except Exception:  # noqa: BLE001 - 还原失败只影响来源显示，不能让整页 500
        logger.warning("远程主机 %s 的真实来源解析失败", row.get("id"), exc_info=True)
    policy = await sshguard.load_policy()
    aggregated = sshguard.aggregate(
        events, since_ts, sshguard.split_ips(policy.get("ignore_ips", ""))
    )
    report.update(aggregated)
    report["source"] = {
        "kind": "ssh",
        "path": str(row.get("host") or ""),
        "label": f"ssh://{row.get('username')}@{row.get('host')}",
        "available": True,
        "host": str(row.get("name") or row.get("host") or ""),
        "detail": "",
    }
    return report


# ----------------------------------------------------------------- fail2ban

def _fail2ban_cmd(row: Dict[str, Any], args: str) -> str:
    return f"{_sudo_prefix(row)}fail2ban-client {args}"


async def remote_fail2ban_status(row: Dict[str, Any]) -> Dict[str, Any]:
    ok, output = await run_command(row, _fail2ban_cmd(row, "status"))
    policy = await sshguard.load_policy()
    base: Dict[str, Any] = {
        "installed": ok,
        "running": ok,
        "jails": [],
        "details": [],
        "preferred": policy.get("jail") or "",
        "host": str(row.get("name") or row.get("host") or ""),
        "binary": "",
        "checked": [],
        "hint": ""
        if ok
        else i18n.t("ssh.remoteF2bFail", output=output.strip()[:200]),
    }
    if not ok:
        return base
    match = re.search(r"Jail list:\s*(.*)", output)
    jails = [name.strip() for name in (match.group(1).split(",") if match else []) if name.strip()]
    base["jails"] = jails
    preferred = base["preferred"] if base["preferred"] in jails else ""
    if not preferred:
        ssh_jails = [name for name in jails if "ssh" in name.lower()]
        preferred = ssh_jails[0] if ssh_jails else (jails[0] if jails else "")
    base["preferred"] = preferred
    details: List[Dict[str, Any]] = []
    for name in jails:
        if not sshguard.JAIL_NAME_RE.match(name):
            continue
        jail_ok, jail_out = await run_command(row, _fail2ban_cmd(row, f"status {name}"))
        if not jail_ok:
            continue
        parsed = sshguard.parse_jail_status(jail_out)
        parsed["jail"] = parsed.get("jail") or name
        details.append(parsed)
    base["details"] = details
    return base


async def remote_fail2ban_action(
    row: Dict[str, Any], action: str, jail: str = "", ip: str = ""
) -> Dict[str, Any]:
    """对某个 jail 做封禁 / 解封，或整体 reload（reload 不需要 jail）。"""
    if action not in ("ban", "unban", "reload"):
        raise ValueError("不支持的操作：" + action)
    if action == "reload":
        ok, out = await run_command(row, _fail2ban_cmd(row, "reload"))
        if not ok:
            raise RuntimeError(out.strip()[:200])
        return {"ok": True, "detail": out.strip()[:200]}
    if not sshguard.JAIL_NAME_RE.match(jail or ""):
        raise ValueError("jail 名称不合法")
    if not sshguard.IP_RE.match(ip or ""):
        raise ValueError("IP 地址不合法")
    ok, out = await run_command(
        row, _fail2ban_cmd(row, f"set {jail} {'banip' if action == 'ban' else 'unbanip'} {ip}")
    )
    if not ok:
        raise RuntimeError(out.strip()[:200])
    return {"ok": True, "detail": out.strip()[:200]}


async def remote_write_jail(
    row: Dict[str, Any], jail: str, maxretry: int, findtime: int, bantime: int
) -> Dict[str, Any]:
    # jail 名会进两个地方：配置文件里的 ``[jail]`` 段名，和
    # ``/etc/fail2ban/jail.d/panel-<jail>.local`` 这个**远端路径**。不校验就等于
    # 让请求体决定写哪个文件、写什么内容（换行可以往片段里塞任意配置，``;`` /
    # ``$()`` 可以借着 sudo tee 在受管主机上执行命令）。
    if not sshguard.JAIL_NAME_RE.match(jail or ""):
        raise ValueError("jail 名称不合法")
    policy = await sshguard.load_policy()
    content = sshguard.render_jail_config(
        jail, maxretry, findtime, bantime, policy.get("ignore_ips", "")
    )
    path = sshguard.jail_file_path(jail)
    ok, detail = await write_file(row, path, content)
    if not ok:
        raise RuntimeError(detail)
    reload_ok, out = await run_command(row, _fail2ban_cmd(row, "reload"))
    if not reload_ok:
        raise RuntimeError("配置已写入，但 reload 失败：" + out.strip()[:200])
    return {"ok": True, "path": path, "config": content, "detail": out.strip()[:200]}


# --------------------------------------------------------------- 多机聚合

async def _remember_report_logins(report: Dict[str, Any]) -> None:
    """把受管主机的成功登录落库（按主机区分），供「登录活动 / 已知 IP」查看。

    与本机 :func:`app.sshguard.evaluate` 同一套口径：先用该主机已有的已知 IP
    标注哪些是陌生地址，再写登录历史与已知集合。失败只记日志 —— 展示用的
    落库动作不该让整个 fleet 总览返回 500。
    """
    host_id = str(report.get("host_id") or "")
    if not host_id or host_id == "local" or not report.get("ok"):
        return
    logins = report.get("logins") or []
    if not logins:
        return
    try:
        known = await sshguard.known_ips(host_id)
        marked = sshguard.mark_new_logins(logins, known)
        await sshguard.remember(marked, host_id)
    except Exception:  # noqa: BLE001
        logger.warning("记录受管主机 %s 的 SSH 登录历史失败", host_id, exc_info=True)


async def fleet_reports(
    hours: Optional[int] = None,
    host_ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """并发拉取启用主机的报告（远程 + 本机）。

    ``host_ids`` 为 ``None`` = 不限（后台告警任务用全量）；给了集合就只拉集合
    里的主机，且**只有集合里含 "local" 时才带本机** —— 与
    :mod:`app.baseline` / :mod:`app.portguard` 的同名参数保持同一套语义，
    普通用户因此拿不到面板本机那一份。
    """
    policy = await sshguard.load_policy()
    window = hours or int(policy["window_hours"])
    wanted = {str(item) for item in host_ids} if host_ids is not None else None
    hosts = [
        row
        for row in await list_hosts(include_disabled=False)
        if row.get("enabled") and (wanted is None or str(row.get("id")) in wanted)
    ]
    include_local = (wanted is None or "local" in wanted) and await localhost.enabled()
    reports: List[Dict[str, Any]] = []

    if hosts:
        results = await asyncio.gather(
            *[remote_report(row, window) for row in hosts], return_exceptions=True
        )
        for row, result in zip(hosts, results):
            if isinstance(result, Exception):
                reports.append(
                    {
                        "host_id": row.get("id"),
                        "host": row.get("host"),
                        "name": row.get("name"),
                        "ok": False,
                        "error": str(result)[:200],
                        "source": {
                            "kind": "ssh",
                            "label": f"ssh://{row.get('username')}@{row.get('host')}",
                            "available": False,
                            "host": str(row.get("name") or ""),
                            "detail": str(result)[:200],
                        },
                        "summary": {
                            "failures": 0,
                            "distinct_ips": 0,
                            "distinct_users": 0,
                            "logins": 0,
                        },
                        "top_ips": [],
                        "top_users": [],
                        "logins": [],
                    }
                )
            else:
                reports.append(result)

    if not include_local:
        return reports

    local = await sshguard.collect(window)
    local["host_id"] = "local"
    local["name"] = local["source"].get("host") or "本机（面板）"
    local["host"] = local["source"].get("host") or "localhost"
    local["ok"] = bool(local["source"].get("available"))
    local["error"] = (
        ""
        if local["ok"]
        else str(local["source"].get("detail") or i18n.t("ssh.noLocalLog"))
    )
    reports.append(local)
    return reports


async def _fleet_reports_cached(
    hours: Optional[int],
    host_ids: Optional[Iterable[str]],
    refresh: bool = False,
) -> List[Dict[str, Any]]:
    """页面用的 fleet 报告：2 分钟 TTL 缓存 + 同 key 并发去重。

    一轮要 SSH 每台主机（读日志、解析），几秒到几十秒。同一个人来回切页面、
    几个人同时打开、开两个标签，都不该重跑一遍 —— 这也是「每次进这一页都要
    等一会儿」的主因。

    告警巡检（:func:`evaluate_fleet`）仍走不带缓存的 :func:`fleet_reports`：
    那条路径不能晚一轮才看到爆破。

    key 里带可见主机集合（``None`` = 管理员不限，与空集合必须分开）、统计窗口
    与语言。主机增删改会经 :func:`save_host` / :func:`delete_host` 清掉它。

    ``refresh=True`` 绕过缓存真采一轮（页面「刷新 / 立即检测」用），并把新结果
    写回缓存 —— 否则点了刷新看到的还是那份旧报告。
    """
    from . import reportcache

    key = reportcache.scope_key(f"ssh-fleet:{int(hours or 0)}", host_ids)
    if refresh:
        payload = await fleet_reports(hours, host_ids)
        reportcache.store(key, payload)
    else:
        payload, _hit = await reportcache.get_or_scan(
            key, lambda: fleet_reports(hours, host_ids)
        )
    # 浅拷贝：缓存里那份列表是共享的，调用方就地改写会污染下一次读
    return [dict(item) for item in payload]


async def fleet_overview(
    hours: Optional[int] = None,
    host_ids: Optional[Iterable[str]] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """多机概览：每台主机的统计 + fail2ban 状态。"""
    reports = await _fleet_reports_cached(hours, host_ids, refresh)
    hosts_payload: List[Dict[str, Any]] = []
    for report in reports:
        fail2ban: Dict[str, Any] = {"installed": False, "running": False, "jails": [], "details": [], "preferred": "", "hint": ""}
        row = None
        if report.get("host_id") != "local":
            row = await get_host(str(report.get("host_id") or ""))
            if report.get("ok"):
                await _remember_report_logins(report)
        if row is not None and report.get("ok"):
            fail2ban = await remote_fail2ban_status(row)
        elif report.get("host_id") == "local":
            fail2ban = await sshguard.fail2ban_status()
        hosts_payload.append(
            {
                "id": report.get("host_id"),
                "name": report.get("name"),
                "host": report.get("host"),
                "ok": bool(report.get("ok")),
                "error": report.get("error") or "",
                "source": report.get("source"),
                "summary": report.get("summary"),
                "top_ips": (report.get("top_ips") or [])[:20],
                "fail2ban": fail2ban,
            }
        )
    totals = {
        "hosts": len(hosts_payload),
        "reachable": sum(1 for item in hosts_payload if item["ok"]),
        "failures": sum(int(item["summary"]["failures"]) for item in hosts_payload),
        "distinct_ips": sum(int(item["summary"]["distinct_ips"]) for item in hosts_payload),
        "logins": sum(int(item["summary"]["logins"]) for item in hosts_payload),
        "banned": sum(
            sum(int(jail.get("currently_banned") or 0) for jail in item["fail2ban"].get("details") or [])
            for item in hosts_payload
        ),
    }
    return {"hosts": hosts_payload, "totals": totals, "generated_at": int(time.time())}


# --------------------------------------------------------------- 多机告警

async def evaluate_fleet() -> List[Dict[str, Any]]:
    """按主机维度检查远程主机的 SSH 异常并告警。

    收件人跟着**主机归属**走（见 :class:`app.alerting.RecipientBook`）：受管主机归
    添加它的人，爆破告警就发给那个人 —— 一台机器上被撞库，该去封禁的是它主人，
    不是配策略的管理员。策略里的接收人只作为本机与无归属主机的兜底。
    """
    # 先给「面板下发」的主机补上首见指纹。这一步与 SSH 告警策略的开关无关：
    # 用户关掉告警也不该让新建的机器一直停在「未确认」。
    try:
        await adopt_panel_hosts()
    except Exception:  # noqa: BLE001 - 采纳失败不该拖垮整轮巡检
        logger.exception("采纳面板下发主机指纹失败")
    policy = await sshguard.load_policy()
    if not policy.get("enabled"):
        return []
    await sshguard.init_table()
    fallback_owner = policy.get("notify_user") or await store.first_admin_username() or ""
    book = alerting.RecipientBook()
    # 按收件人缓存通道配置，顺带把语言钉到这个人身上（巡检是后台跑的，
    # 没有请求上下文，见 alerting.resolve_language）
    channels = alerting.ChannelCache()
    cooldown = int(policy["cooldown_minutes"]) * 60
    threshold = int(policy["max_failures"])
    now = time.time()
    fired: List[Dict[str, Any]] = []

    active = {
        key: row
        for key, row in (await alerting.load_active()).items()
        if str(row.get("target_type")) == "ssh"
    }
    still: set = set()

    for report in await fleet_reports():
        if not report.get("ok"):
            continue
        if report.get("host_id") == "local":
            continue  # 本机由 sshguard.evaluate() 负责，避免重复告警
        await _remember_report_logins(report)
        label = str(report.get("name") or report.get("host") or "")
        recipient = await book.host_recipient(fallback_owner, report.get("host_id"))
        chans = await channels.of(recipient)
        feishu = chans["feishu"]
        email_cfg = chans["email"]
        for row in report.get("top_ips") or []:
            if row["count"] < threshold:
                continue
            ip = row["ip"]
            key = alerting.alarm_key(recipient, "ssh-fail", f"{label}:{ip}")
            still.add(key)
            # prev 非空 = 上一轮就在告警中，这一轮只是重复提醒（不写新历史）
            prev = active.get(key) or {}
            if not prev:
                # 升级前这条告警记在策略接收人名下（见 alerting.adopt_active）
                prev = await alerting.adopt_active(
                    active, fallback_owner, recipient, "ssh-fail", f"{label}:{ip}"
                )
            last = float(prev.get("ts") or 0)
            if now - last < cooldown:
                continue
            card = alerting.build_card(
                "critical" if row["count"] >= threshold * 2 else "warning",
                i18n.tr("🛡 pvecenter SSH 爆破告警"),
                i18n.pick(
                    f"{label}：{ip} 失败 {row['count']} 次",
                    f"{label}: {ip} failed {row['count']} times",
                ),
                [
                    (i18n.tr("主机"), label),
                    (i18n.tr("来源 IP"), ip),
                    (
                        i18n.tr("失败次数"),
                        f"**{row['count']}**"
                        + i18n.pick("（阈值 ", " (threshold ")
                        + str(threshold)
                        + i18n.pick("）", ")"),
                    ),
                    (
                        i18n.tr("统计窗口"),
                        i18n.pick(
                            f"最近 {policy['window_hours']} 小时",
                            f"Last {policy['window_hours']} hour(s)",
                        ),
                    ),
                    (
                        i18n.tr("尝试的用户名"),
                        i18n.pick("、", ", ").join(row["users"][:8]) or "-",
                    ),
                    (i18n.tr("发生时间"), alerting._now_text(now)),
                ],
                i18n.tr("可在「SSH 安全」页对该主机一键封禁，或用 fail2ban 自动封禁。"),
            )
            text = i18n.pick(
                f"SSH 爆破告警（{label}）：{ip} 在 {policy['window_hours']} 小时内失败"
                f" {row['count']} 次（阈值 {threshold}）\n"
                f"尝试的用户名：{'、'.join(row['users'][:8])}",
                f"SSH brute-force alert ({label}): {ip} failed {row['count']} times "
                f"within {policy['window_hours']} hour(s) (threshold {threshold})\n"
                f"Attempted usernames: {', '.join(row['users'][:8])}",
            )
            ok, detail = await alerting.dispatch(
                recipient,
                feishu,
                email_cfg,
                i18n.pick(
                    f"SSH 爆破告警 {label}/{ip}",
                    f"SSH brute-force alert {label}/{ip}",
                ),
                text,
                card,
                source=alerting.SOURCE_SSHREMOTE,
                webhook=chans["webhook"],
            )
            state = {
                # 告警归主机的归属者：他的告警页与站内铃铛才看得到这条
                "username": recipient,
                "rule_id": "ssh-fail",
                "rule_name": i18n.tr("SSH 登录失败次数"),
                "target_type": "ssh",
                "target": f"{label}:{ip}",
                "metric": "ssh_fail",
                "value": row["count"],
                "threshold": threshold,
                "node": label,
                "ip": ip,
                "vmid": None,
                "ts": int(now),
                "notify_source": alerting.SOURCE_SSHREMOTE,
            }
            await alerting.mark_active(key, state)
            active[key] = dict(state, alarm_key=key)
            entry = {
                **state,
                "result": "sent" if ok else "failed",
                "detail": detail,
                "kind": "alarm",
                # 远程主机登录爆破属于安全事件，按「严重」归档
                "severity": "critical",
                "message": text,
            }
            await alerting.record(
                entry,
                source=alerting.SOURCE_SSHREMOTE,
                repeat=bool(prev),
                channels=alerting.channel_ids(feishu, email_cfg, chans["webhook"]),
            )
            entry["text"] = text
            fired.append(entry)

    # 恢复：本轮不再超阈值的
    for key, row in list(active.items()):
        if row.get("rule_id") != "ssh-fail" or key in still:
            continue
        if ":" not in str(row.get("target") or ""):
            continue  # 本机告警由 sshguard 处理
        if not await alerting.recovery_confirmed(key, row):
            continue  # 本轮只是回落到阈值以下，还没到「连续 N 轮正常」的恢复门槛
        # 告警当初发给谁，恢复就发给谁
        row_owner = str(row.get("username") or "") or fallback_owner
        row_chans = await channels.of(row_owner)
        card = alerting.build_recovery_card(row, None, at=now)
        text = i18n.pick(
            f"{row.get('target')} 的 SSH 登录失败次数已回落到阈值以下，告警解除",
            f"Failed SSH sign-ins for {row.get('target')} dropped below the "
            "threshold; the alert is cleared",
        )
        ok, detail = await alerting.dispatch(
            row_owner,
            row_chans["feishu"],
            row_chans["email"],
            i18n.tr("恢复通知：") + str(row.get("target")),
            text,
            card,
            source=alerting.SOURCE_SSHREMOTE,
            webhook=row_chans["webhook"],
        )
        await alerting.record(
            {
                "username": row_owner,
                "rule_id": row.get("rule_id"),
                "rule_name": row.get("rule_name"),
                "target_type": "ssh",
                "target": row.get("target"),
                "metric": "ssh_fail",
                "value": float(row.get("value") or 0),
                "threshold": row.get("threshold"),
                "result": "sent" if ok else "failed",
                "detail": detail,
                "kind": "recovery",
                "severity": "critical",
                "message": text,
            },
            source=alerting.SOURCE_SSHREMOTE,
            channels=alerting.channel_ids(
                row_chans["feishu"], row_chans["email"], row_chans["webhook"]
            ),
        )
        await alerting.clear_active(key)
        fired.append({"kind": "recovery", "target": row.get("target"), "text": text})
    return fired
