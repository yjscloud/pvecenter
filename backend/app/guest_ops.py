"""面板发起的虚拟机操作态（创建中 / 启动中 / 关机中 / 重启中）。

## 为什么单独一张表

PVE 的 ``status`` 只有稳定态（``running`` / ``stopped`` / ``paused`` /
``suspended``），启停过程中它不会返回 ``starting`` / ``stopping``；``lock``
也只挂在部分任务上（``backup`` / ``clone`` / ``shutdown`` …），而 ``reboot``
根本不挂 lock。结果就是：用户点完「重启」，列表上仍然是「运行中」，看起来
像没生效。

这里只登记**面板自己发起**的虚拟机操作：写操作返回 UPID 时记一行，列表侧
读出来渲染成「创建中 / 启动中 / 关机中 / 重启中」。面板之外（PVE 原生界面）
发起的操作不登记 —— 那需要轮询 PVE 任务，代价与复杂度都不在本期范围。

## 状态与 TTL

* ``creating``  10 分钟：克隆 / 镜像导入可能很久；
* ``rebooting`` 5 分钟；
* ``starting`` / ``stopping`` 90 秒。

超过 TTL 的行会被清掉，前端在超过阈值时改成「耗时较长」的提示，而不是
一直转圈。任务真正结束（UPID 变成 ``stopped``）时会立刻清掉，不必等 TTL。

## 多 worker

操作行落库（与 ``app.guest_created`` 同一套 ``database`` 封装），所以多个
worker 看到的是同一份状态。读的时候顺手做两件事：过期行删除、已结束任务
删除 —— 这两步都是幂等的，多个 worker 同时做没有副作用。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from . import database
from .pve import ProxmoxError, client_for_connection, parallel

logger = logging.getLogger(__name__)

#: 一轮「确认操作是否到位」最多并发探多少台。
#:
#: 批量关机 30 台时就是 30 行，每行要打两次 PVE（任务状态 + status/current）。
#: 串行排队会让各台机器的徽标一台接一台地收起，看起来仍是「状态不一致」；
#: 但也不能不限并发 —— PVE 的任务队列本来就不宽。取 6 与批量执行的并发度一致。
PROBE_CONCURRENCY = 6

KIND_CREATING = "creating"
KIND_STARTING = "starting"
#: 优雅关机（``qmshutdown``）：通知客户机自己停，可能被系统忽略、也可能超时。
KIND_SHUTTING_DOWN = "shutting_down"
#: 强制停止（``qmstop`` / 带 ``forceStop`` 的 shutdown）：直接掐掉 QEMU。
KIND_STOPPING = "stopping"
KIND_REBOOTING = "rebooting"
#: P1：重装系统（面板自己的作业，PVE 侧不一定挂 lock）
KIND_REINSTALLING = "reinstalling"
#: P1：删除 / 销毁（机器消失前的过渡，否则用户以为删除没生效）
KIND_DELETING = "deleting"
#: P1：挂起与从挂起恢复（``lock=suspend`` 只覆盖前半段）
KIND_SUSPENDING = "suspending"
KIND_RESUMING = "resuming"

#: 允许登记的操作态。值同时是前端 ``GuestOperationKind`` 的取值。
KINDS = (
    KIND_CREATING,
    KIND_STARTING,
    KIND_SHUTTING_DOWN,
    KIND_STOPPING,
    KIND_REBOOTING,
    KIND_REINSTALLING,
    KIND_DELETING,
    KIND_SUSPENDING,
    KIND_RESUMING,
)

#: 每个操作态「做完之后应该变成什么样」的判据。
#:
#: 任务 ``stopped`` **不等于**操作已经生效：``qmshutdown`` 跑完任务就结束了，
#: 而 /cluster/resources 里这台机器可能还是 ``running``（PVE 的缓存刷新有延迟，
#: 实测可达十几秒）；任务失败（``exitstatus`` 不是 OK，例如
#: ``VM quit/powerdown failed - got timeout``）时更是根本没关掉。
#: 只看任务状态的后果就是：徽标先闪回「运行中」再跳到「已关机」，
#: 或者操作失败了界面却短暂显示成成功。
#:
#: 值是 `(期望的 status 集合, 期望的 qmpstatus 集合, 不该再出现的 lock 集合)`，
#: 空集合表示这一项不参与判断。三类条件都要满足才算「到位」：只看 ``lock``
#: 会漏掉「锁解开了但机器没挂起」（挂起失败时 qmpstatus 还是 running）。
#:
#: 没列在这里的操作（创建 / 删除 / 重装）只看任务：它们结束时机器已经不存在
#: 或状态无关紧要，多探一次 ``status/current`` 只会白打一轮请求。
#: 没有占位意义的 ``status`` 取值：PVE 在 config 真正写出来之前，会先在
#: ``/cluster/resources`` 里给一条 ``status=unknown`` 的空壳（实测克隆与空白
#: 新建都会出现，持续数秒）。它**不是**一种机器状态，只是「还没准备好」。
_UNKNOWN_STATUS = "unknown"

#: 机器「真的存在了」的状态集合。创建 / 启动类操作要等到这里才算到位，
#: 否则徽标会在机器还是个空壳时就收起（见 :func:`_guest_settled`）。
_SETTLED_STATUSES = frozenset({"running", "stopped", "paused", "suspended"})

#: 「机器还没准备好」也要算作**未到位**的操作。
#:
#: 只有在这些操作里，``unknown`` 才意味着「正在变」而不是「读不到」：
#: 创建的任务刚下发、启动的任务刚下发，PVE 的资源视图都会先抖一段
#: ``unknown``（实测持续数秒），随后才稳定成 stopped / running。
#: 不特殊对待的话，``want_status={"running"}` 遇到 ``unknown`` 会立刻判成
#: 「未到位」并把行删掉 —— 徽标消失，界面随即露出「未知」。
PENDING_KINDS = frozenset({KIND_CREATING, KIND_STARTING})

_TERMINAL_EXPECT: Dict[str, tuple[frozenset, frozenset, frozenset]] = {
    KIND_STARTING: (frozenset({"running"}), frozenset(), frozenset()),
    # 优雅关机与强制停止的到位判据相同（都要等到 stopped），区别只在文案与
    # 用户预期：关机可能被客户机拒绝、也会超时；强制停止是直接掐掉。
    KIND_SHUTTING_DOWN: (
        frozenset({"stopped"}),
        frozenset(),
        frozenset({"shutdown", "stop"}),
    ),
    KIND_STOPPING: (
        frozenset({"stopped"}),
        frozenset(),
        frozenset({"shutdown", "stop"}),
    ),
    KIND_REBOOTING: (frozenset({"running"}), frozenset(), frozenset()),
    # 创建：任务结束 ≠ 机器可用了。实测 ``qmclone`` / ``qmcreate`` 结束后资源
    # 视图还会给几秒 ``status=unknown``（空壳），按「任务结束就收」会让徽标在
    # 真正就绪前消失，列表直接显示「未知」。
    KIND_CREATING: (
        _SETTLED_STATUSES,
        frozenset(),
        frozenset({"clone", "create", "template"}),
    ),
    # 挂起 / 恢复必须看 ``qmpstatus``，不能看 ``status``。
    #
    # 本轮在真实 PVE（8.x）上实测：``POST .../status/suspend`` 下发的是
    # ``qmpause``，任务 1.1 秒就以 ``OK`` 结束，之后
    #
    #     status/current   : status=running  qmpstatus=paused  lock=None
    #     ?full=1          : status=running  qmpstatus=paused
    #     /cluster/resources: 约 5 秒后才变 paused
    #
    # 也就是说 ``status`` 从头到尾都是 ``running``，``lock`` 也从不挂
    # ``suspend``。按 ``status`` 判的话「挂起中」会一直挂到 TTL 然后凭空消失，
    # 期间界面还一直说「运行中」。唯一能证明它生效的是 ``qmpstatus``。
    # 恢复同理：``qmresume`` 前后 ``status`` 都是 ``running``，但挂起中的机器
    # ``qmpstatus`` 是 ``paused`` —— 它回到 ``running`` 才算恢复完成。
    KIND_SUSPENDING: (
        frozenset(),
        frozenset({"paused", "suspended"}),
        frozenset({"suspend"}),
    ),
    KIND_RESUMING: (frozenset(), frozenset({"running"}), frozenset()),
    KIND_DELETING: (frozenset(), frozenset(), frozenset()),
    KIND_REINSTALLING: (frozenset(), frozenset(), frozenset()),
}

#: ``qmpstatus`` 落到前端的展示状态。挂起成功时 ``status`` 仍是 ``running``，
#: 必须按 ``qmpstatus`` 记住 ``paused``，否则帧会把资源视图里刚变对的
#: ``paused`` 又按回「运行中」。
_QMP_DISPLAY: Dict[str, str] = {
    "paused": "paused",
    "suspended": "suspended",
    "running": "running",
}


def qmp_display_status(status: Any, qmpstatus: Any) -> str:
    """按 ``qmpstatus`` 纠正 ``status``，让各处对「已挂起」给同一个答案。

    ``status/current`` 在挂起后仍报 ``running``（只有 ``qmpstatus=paused``），
    而 ``/cluster/resources`` 过几秒会报 ``paused``。两个视图不一致的后果很
    具体：列表说「已挂起」，点进去详情页却说「运行中」，还给出关机 / 重启 /
    挂起按钮 —— 用户点下去必然失败（机器是暂停的），也找不到「恢复」。

    只覆盖 QEMU 的暂停态：``qmpstatus`` 的其它取值（``shutdown`` /
    ``io-error`` …）不是「挂起」，不能拿来改 ``status``，它们由异常徽标单独
    表达。
    """
    text = str(status or "unknown")
    qmp = str(qmpstatus or "").strip().lower()
    if qmp in ("paused", "suspended") and text == "running":
        return _QMP_DISPLAY[qmp]
    return text


def display_status(
    status: Any,
    qmpstatus: Any = None,
    operation: Optional[str] = None,
) -> str:
    """列表 / 详情 / 实时帧共用的展示状态。

    两件事，之前分散在各调用点、口径不一：

    1. **挂起**：按 ``qmpstatus`` 把 ``running`` 纠正成 ``paused``
       （见 :func:`qmp_display_status`）。
    2. **创建 / 启动中的空壳**：PVE 在机器真正可用之前会先给一条
       ``status=unknown`` 的占位（实测克隆、空白新建都有，持续数秒）。它没有
       任何信息量，直接透传就是用户看到的「新建的机器先显示未知」。面板正在
       创建或启动它时，就报 ``starting`` —— 前端画成「创建中」，这也正是实际
       发生的事。

       不在创建 / 启动中的 ``unknown`` 原样保留：那是真的读不到状态（节点
       失联、机器在面板外被删），不能替它编一个「创建中」。
    """
    text = qmp_display_status(status, qmpstatus)
    # 创建 / 启动途中，PVE 给的 ``unknown`` 就是「还没准备好」，不是「读不到」。
    # 启动也要算：克隆完成后会自动开机，那时操作态已从 ``creating`` 换成
    # ``starting``，而资源视图还在抖 —— 不翻的话列表照样闪一下「未知」。
    if text == _UNKNOWN_STATUS and str(operation or "") in (
        KIND_CREATING,
        KIND_STARTING,
    ):
        return KIND_STARTING
    return text

#: 中间态的最长**展示**时间（秒）。超过后前端改成「耗时较长」，后端再等
#: :data:`GRACE_SECONDS` 才把行清掉 —— 不留这段缓冲的话，阈值一到行就没了，
#: 用户永远看不到「耗时较长」，只会看到徽标突然消失、机器显示成正常状态。
TTL_SECONDS: Dict[str, float] = {
    KIND_CREATING: 10 * 60.0,
    KIND_REBOOTING: 5 * 60.0,
    KIND_STARTING: 90.0,
    # 优雅关机要等客户机自己响应：面板下发的 timeout 是 60 秒，留一点余量
    KIND_SHUTTING_DOWN: 90.0,
    KIND_STOPPING: 90.0,
    # 重装要复制整块系统盘：几十 GB 起步，比建机更慢
    KIND_REINSTALLING: 20 * 60.0,
    # 销毁通常几秒；留着是为了覆盖大磁盘 / 慢存储
    KIND_DELETING: 3 * 60.0,
    KIND_SUSPENDING: 3 * 60.0,
    KIND_RESUMING: 3 * 60.0,
}

#: 超过展示阈值后继续保留多久（秒）。给前端留出看到「耗时较长」的窗口，
#: 之后行被清掉，界面回落到 PVE 的真实状态。
GRACE_SECONDS = 15 * 60.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS guest_operation (
    conn_id    VARCHAR(64)  NOT NULL DEFAULT '',
    node       VARCHAR(128) NOT NULL DEFAULT '',
    vmid       INT          NOT NULL DEFAULT 0,
    kind       VARCHAR(16)  NOT NULL DEFAULT '',
    name       VARCHAR(255) NOT NULL DEFAULT '',
    upid       VARCHAR(255) NOT NULL DEFAULT '',
    username   VARCHAR(64)  NOT NULL DEFAULT '',
    started_at DOUBLE       NOT NULL DEFAULT 0,
    expires_at DOUBLE       NOT NULL DEFAULT 0,
    -- qemu / lxc。同一个节点内 VMID 不会撞（PVE 自己也是这么分配的），
    -- 所以主键不必带它；但「探状态」要调不同的接口，必须知道是哪一类。
    guest_type VARCHAR(8)   NOT NULL DEFAULT 'qemu',
    PRIMARY KEY (conn_id, node, vmid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

#: 「先清同号旧节点行、再写本行」这段需要串行执行。
#:
#: 为什么必须串行：批量操作会**并发**登记 N 台机器（见 ``bulk.CONCURRENCY``），
#: 而每条登记都先 ``DELETE FROM guest_operation WHERE conn_id=? AND vmid=? AND
#: node<>?``。这条 DELETE 走主键 ``(conn_id, node, vmid)``，InnoDB 会在
#: ``(conn_id, *, vmid)`` 这段范围上加间隙锁；两个并发事务的范围重叠时互相等待，
#: MySQL 直接抛出 ``1213 Deadlock found``。异常又被下面的 ``except`` 吞掉
#: （附加状态不该让主操作失败），结果就是**部分机器根本没有登记上**：
#: 一次批量关机里 vm-01 / vm-03 有「关机中」、vm-02 没有，过一会儿才靠
#: 资源视图刷新一起变「已关机」—— 正是用户报的现象。
#:
#: 换一种写法（先按主键点查、再点写）能减小锁范围，但批量并发下仍会互相冲突；
#: 登记本身是几十微秒级的本地写，用一把进程内锁排队最稳，也不影响 PVE 侧
#: 真正的并发（电源请求早已发出，这里只是记一笔）。
_WRITE_LOCK = asyncio.Lock()

#: MySQL 的可重试错误码：``1213 Deadlock`` / ``1205 Lock wait timeout``。
#:
#: 进程内的 :data:`_WRITE_LOCK` 只能解决同一进程里的并发。部署成多 worker
#: （或与运维脚本共用同一个库）时，另一条进程仍可能和本进程抢同一段主键，
#: 这时重试一次就能过去 —— 登记是幂等的 ``REPLACE``，重试没有副作用。
_RETRYABLE_DB_ERRORS = frozenset({1213, 1205})


def _is_retryable(exc: BaseException) -> bool:
    """这条数据库异常值不值得再试一次（死锁 / 锁等待超时）。"""
    args = getattr(exc, "args", ())
    return bool(args) and args[0] in _RETRYABLE_DB_ERRORS


async def _transaction(work: Any) -> Any:
    """在串行锁 + 一个事务里执行 ``work(db)``，提交后返回它的结果。

    为什么要串行：批量操作会**并发**登记 N 台机器（见 ``bulk.CONCURRENCY``），
    而每条登记都在同一张表上做「查旧行 → 删旧行 → 写本行」。两个并发事务的
    范围锁重叠时互等，MySQL 直接抛 ``1213 Deadlock``，而登记失败是被吞掉的
    （附加状态不该让电源本身失败）—— 结果就是**部分机器根本没登记上**：一次
    批量关机里 vm-01 / vm-03 显示「关机中」、vm-02 还是「运行中」，过一会儿
    才靠资源视图刷新一起变「已关机」。

    为什么要重试：进程内的锁只能管住自己。多 worker（或运维脚本共用同一个库）
    时另一条进程仍可能撞上来，这时重试一次就过去了 —— ``REPLACE`` 是幂等的。
    """
    for attempt in range(3):
        try:
            async with _WRITE_LOCK:
                async with database.connect() as db:
                    outcome = await work(db)
                    await db.commit()
                    return outcome
        except Exception as exc:  # noqa: BLE001
            if _is_retryable(exc) and attempt < 2:
                # 两个事务同时重试还会再撞一次，退避一点点
                await asyncio.sleep(0.02 * (attempt + 1))
                continue
            raise
    return None  # pragma: no cover - 循环里已要么返回要么抛出


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        # 旧库补列：表是上一轮建的，没有 guest_type。默认 'qemu' 正好覆盖
        # 那时的全部行（当时容器根本没接入）。
        try:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = 'guest_operation' "
                "AND column_name = 'guest_type'"
            )
            row = await cursor.fetchone()
            present = int((row[0] if row else 0) or 0)
        except Exception:  # noqa: BLE001 - 探测失败就跳过补列
            logger.debug("检查 guest_operation.guest_type 失败", exc_info=True)
            present = 1
        if not present:
            try:
                await db.execute(
                    "ALTER TABLE guest_operation "
                    "ADD COLUMN guest_type VARCHAR(8) NOT NULL DEFAULT 'qemu'"
                )
                await db.commit()
            except Exception:  # noqa: BLE001 - 并发启动时可能已被别的 worker 加过
                logger.debug("补 guest_operation.guest_type 失败", exc_info=True)


async def record(
    kind: str,
    *,
    connection_id: Any,
    node: Any,
    vmid: Any,
    name: Any = "",
    upid: Any = "",
    username: Any = "",
    keep: tuple = (),
    guest_type: str = "qemu",
) -> None:
    """登记一条「面板正在对这台机器做什么」。

    落库失败只记日志：它是列表上的附加状态，不该让电源 / 创建本身失败。
    同一条连接内的 VMID 唯一，所以同号机器只会有一行（迁移走的是同一个
    VMID，先清掉其它节点下的旧行）。

    ``keep`` 列出的操作态不会被覆盖。典型用法：克隆建机里的**自动开机**是
    创建流程的一部分，不该把「创建中」盖成「启动中」—— 那样用户几乎看不到
    「创建中」，而机器其实还在收尾（覆盖配置、扩盘、附加数据盘）。

    ``guest_type`` 决定后面探状态时调哪个接口（``qemu_status`` 还是
    ``lxc_status``）。容器没有 ``qmpstatus``，挂起 / 恢复的判据对它不适用。
    """
    if kind not in TTL_SECONDS or not node or vmid is None:
        return
    gtype = "lxc" if str(guest_type or "") == "lxc" else "qemu"
    conn = str(connection_id or "")
    host = str(node)
    vid = int(vmid)
    now = time.time()
    # 落库的过期时间 = 展示阈值 + 缓冲，见 GRACE_SECONDS 的说明
    expires = now + TTL_SECONDS[kind] + GRACE_SECONDS

    async def work(db: Any) -> bool:
        if keep:
            cursor = await db.execute(
                "SELECT kind FROM guest_operation "
                "WHERE conn_id = ? AND node = ? AND vmid = ?",
                (conn, host, vid),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                current = str(existing.get("kind") or "")
                if current in keep and current != kind:
                    # 已有更贴切的操作态（例如「创建中」）：保留它。
                    return False
        # 迁移场景：同一个 VMID 换了节点，旧节点下的行要清掉。
        # 先按主键点查再点删（而不是一条带 ``node <> ?`` 的范围 DELETE）：
        # 范围条件会退化成「锁住这段主键」，并发下正是不必要的争用来源。
        cursor = await db.execute(
            "SELECT node FROM guest_operation "
            "WHERE conn_id = ? AND vmid = ? AND node <> ?",
            (conn, vid, host),
        )
        stale = [str(item.get("node") or "") for item in await cursor.fetchall()]
        for old_node in stale:
            await db.execute(
                "DELETE FROM guest_operation "
                "WHERE conn_id = ? AND node = ? AND vmid = ?",
                (conn, old_node, vid),
            )
        await db.execute(
            "REPLACE INTO guest_operation "
            "(conn_id, node, vmid, kind, name, upid, username, started_at, "
            "expires_at, guest_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conn,
                host,
                vid,
                kind,
                str(name or ""),
                str(upid or ""),
                str(username or ""),
                now,
                expires,
                gtype,
            ),
        )
        return True

    try:
        await _transaction(work)
    except Exception:  # noqa: BLE001 - 附加状态写不进去不影响主操作
        logger.warning(
            "登记客户机操作态失败（%s %s/%s）", kind, node, vmid, exc_info=True
        )


async def clear(connection_id: Any, node: Any, vmid: Any) -> None:
    """清掉一台机器的操作态（创建 / 电源调用失败时用）。"""
    conn = str(connection_id or "")
    host = str(node)
    vid = int(vmid)

    async def work(db: Any) -> None:
        await db.execute(
            "DELETE FROM guest_operation "
            "WHERE conn_id = ? AND node = ? AND vmid = ?",
            (conn, host, vid),
        )

    try:
        await _transaction(work)
    except Exception:  # noqa: BLE001
        logger.warning("清理虚拟机操作态失败（%s/%s）", node, vmid, exc_info=True)


async def active() -> List[Dict[str, Any]]:
    """当前仍然有效的操作态。

    读取时顺手清理：超过过期时间的行、以及**已经真正做完**的行。

    注意「做完」不等于「任务结束」：``qmshutdown`` 任务结束后这台机器可能还是
    ``running``（PVE 缓存延迟，实测十几秒），任务也可能失败结束
    （``exitstatus`` 非 OK）。这两种情况都继续保留徽标，否则界面会出现
    「关机中 → 运行中 → 已关机」的乱跳，或者一次失败被画成成功。

    逐行的判定（查任务、查实时状态）**并发**做：批量关机 30 台时这里就是
    30 行，串行的话每一行要打两次 PVE（任务状态 + ``status/current``），
    60 次往返排成一队 —— 各台机器的徽标就会一台接一台地收起，看起来仍是
    「状态不一致」。判据本身不变，只是不再互相排队等待。
    """
    rows = await _load()
    now = time.time()
    if not rows:
        return []
    # 过期行不必问 PVE，直接清
    expired = [row for row in rows if float(row.get("expires_at") or 0) <= now]
    pending = [row for row in rows if float(row.get("expires_at") or 0) > now]
    for row in expired:
        await _delete(row)
    if not pending:
        return []

    results = await parallel(
        (_settle_row(row) for row in pending), limit=PROBE_CONCURRENCY
    )
    alive: List[Dict[str, Any]] = []
    for row, verdict in zip(pending, results):
        # parallel 把异常原样返回：单行探测出错时保留徽标（与原来一致）
        if isinstance(verdict, BaseException):
            alive.append(row)
            continue
        if verdict:
            alive.append(row)
        else:
            await _delete(row)
    return alive


async def _settle_row(row: Dict[str, Any]) -> bool:
    """这一行还要不要继续显示（``True`` = 还在进行）。

    判定顺序与原来逐行版完全一致：任务未结束 → 保留；任务失败结束 → 收起；
    任务成功但机器还没到位（PVE 资源视图有延迟）→ 保留。
    """
    if not await _task_finished(row):
        return True
    # 任务结束了：先看是不是失败，失败就收起徽标（不该继续转圈）
    if await _task_failed(row):
        return False
    # 成功了，还要确认状态真的到了位（PVE 的缓存有延迟）
    try:
        client = client_for_connection(str(row.get("connection_id") or ""))
    except Exception:  # noqa: BLE001
        return False
    settled, _status = await _guest_settled(client, row)
    return not settled


async def _load() -> List[Dict[str, Any]]:
    try:
        async with database.connect() as db:
            cursor = await db.execute(
                "SELECT conn_id, node, vmid, kind, name, upid, username, "
                "started_at, expires_at, guest_type FROM guest_operation"
            )
            found = await cursor.fetchall()
    except Exception:  # noqa: BLE001 - 表还没建 / 库暂时不可用：当作没有操作
        logger.debug("读取客户机操作态失败", exc_info=True)
        return []

    rows: List[Dict[str, Any]] = []
    for item in found:
        # 数据库封装返回的 Row 与 dict 都支持按键取值（见 app.database.Row）
        try:
            vmid = int(item.get("vmid") or 0)
        except (TypeError, ValueError):
            continue
        if not vmid:
            continue
        rows.append(
            {
                "connection_id": str(item.get("conn_id") or ""),
                "node": str(item.get("node") or ""),
                "vmid": vmid,
                "kind": str(item.get("kind") or ""),
                "name": str(item.get("name") or ""),
                "upid": str(item.get("upid") or ""),
                "username": str(item.get("username") or ""),
                "started_at": float(item.get("started_at") or 0),
                "expires_at": float(item.get("expires_at") or 0),
                # 旧行没有这个字段：默认 qemu（那时代理容器根本没接入）
                "guest_type": (
                    "lxc" if str(item.get("guest_type") or "") == "lxc" else "qemu"
                ),
            }
        )
    return rows


#: 任务终态的进程内缓存：``upid -> (是否已结束, 过期时刻)``。
#: 列表页有操作时 3 秒一轮，而每一轮都会为每条操作行查一次任务状态 ——
#: 批量下发 30 台时就是 30 次 PVE 请求。任务一旦 ``stopped`` 就不会再变，
#: 所以把终态结论缓存住（不缓存"仍在跑"，那需要持续观察）。
#: 用短 TTL 而不是永久：任务记录被轮转后重新查反而能更快清掉残留行。
_FINISHED_CACHE: Dict[str, tuple[bool, float]] = {}
_FINISHED_TTL = 60.0

#: 刚探测到的**权威状态**：``(连接, 节点, vmid) -> (status, 过期时刻)``。
#:
#: 为什么需要单独一份而不是跟着操作行走：``active()`` 一旦判定「操作已完成」
#: 就会把行删掉，之后 ``live_index()`` 再读就什么都没有，帧只能回落到
#: ``/cluster/resources`` —— 而那份数据有十几秒缓存。实测启动一台机器：
#:
#:     t+1.1s  任务=stopped  status/current=running  resources=stopped
#:
#: 机器其实已经起来了，界面却因为资源视图还报 stopped 而显示「已关机」，
#: 要等十几秒缓存刷新才跳成「运行中」—— 就是用户看到的
#: 「启动中 → 已关机 → 运行中」。
#:
#: 行删掉之后这份缓存还在，帧据此覆盖陈旧值。TTL 取得比资源视图的缓存长一点，
#: 正好覆盖「PVE 已经变了、列表还没收到」的那段窗口。
_SETTLED_STATUS: Dict[tuple, tuple[str, float]] = {}
_SETTLED_TTL = 20.0


def _remember_status(connection_id: Any, node: Any, vmid: Any, status: Any) -> None:
    text = str(status or "").strip()
    if not text:
        return
    _SETTLED_STATUS[(str(connection_id or ""), str(node or ""), int(vmid or 0))] = (
        text,
        time.monotonic() + _SETTLED_TTL,
    )


def authoritative_status(connection_id: Any, node: Any, vmid: Any) -> Optional[str]:
    """最近一次实测到的状态（未过期时）。没有就返回 ``None``。"""
    key = (str(connection_id or ""), str(node or ""), int(vmid or 0))
    hit = _SETTLED_STATUS.get(key)
    if hit is None:
        return None
    if hit[1] <= time.monotonic():
        _SETTLED_STATUS.pop(key, None)
        return None
    return hit[0]


def forget_status(connection_id: Any, node: Any, vmid: Any) -> None:
    """丢掉某台机器的权威状态（删除 / 重建时用，避免贴到同号新机器上）。"""
    _SETTLED_STATUS.pop(
        (str(connection_id or ""), str(node or ""), int(vmid or 0)), None
    )


async def _task_finished(row: Dict[str, Any]) -> bool:
    """UPID 指向的任务是否已经结束。

    没有 UPID（创建请求没拿到任务）时只能靠 TTL，返回 ``False``。
    """
    upid = str(row.get("upid") or "")
    if not upid:
        return False
    hit = _FINISHED_CACHE.get(upid)
    if hit is not None and hit[1] > time.monotonic():
        return hit[0]
    try:
        client = client_for_connection(str(row.get("connection_id") or ""))
        status = await client.task_status(upid, str(row.get("node") or "") or None)
    except ProxmoxError as exc:
        # 任务记录已被轮转 / 不存在：这条操作已经无从跟踪，直接清掉。
        finished = exc.status_code in (400, 404)
        if finished:
            _FINISHED_CACHE[upid] = (True, time.monotonic() + _FINISHED_TTL)
        return finished
    except Exception:  # noqa: BLE001 - 连接不可用等瞬时问题：保留到 TTL
        return False
    finished = str((status or {}).get("status") or "") == "stopped"
    if finished:
        # 只在「已结束」这一侧落缓存：仍在跑的任务需要持续观察，缓存它会让
        # 行多留一会儿，反而更糟。
        _FINISHED_CACHE[upid] = (True, time.monotonic() + _FINISHED_TTL)
    return finished


async def _task_failed(row: Dict[str, Any]) -> bool:
    """任务是否**失败**结束（``exitstatus`` 不是 OK **也不是 WARNING**）。

    失败必须单独判：``qmshutdown`` 超时会以 ``stopped`` 结束，但虚拟机根本
    没关掉（实测 ``VM quit/powerdown failed - got timeout``）。把它当成
    「操作完成」清掉徽标，界面就会从「关机中」跳回「运行中」—— 看起来像
    面板在乱跳，实际是一次失败被画成了成功又退回原状。

    ``exitstatus`` 以 ``WARNINGS:`` 开头表示**动作成功了、但有附带警告**
    （实测容器 ``vzstart`` 就是 ``WARNINGS: 1``，机器正常起来了）。把它当成
    失败会让徽标在操作真正完成的瞬间被清掉 —— 容器启动会闪一下「启动中」
    然后直接消失，看起来像没执行。只有真正以失败措辞结束的才算失败。
    """
    upid = str(row.get("upid") or "")
    if not upid:
        return False
    try:
        client = client_for_connection(str(row.get("connection_id") or ""))
        status = await client.task_status(upid, str(row.get("node") or "") or None)
    except Exception:  # noqa: BLE001 - 查不到就不下结论
        return False
    if str((status or {}).get("status") or "") != "stopped":
        return False
    exit_status = str((status or {}).get("exitstatus") or "").strip()
    # 空 exitstatus：任务刚结束、字段还没写全，先当作正常
    if not exit_status:
        return False
    if exit_status == "OK":
        return False
    # WARNINGS 表示成功但有警告（PVE 的惯例，见 PVE::Tools::run_command）
    return not exit_status.upper().startswith("WARNING")


#: 某些操作「再快也不能当场算完」的最短时长（秒）。
#:
#: 创建是唯一需要这条的：PVE 对刚建出来的机器会抖一次 —— 实测
#: ``qmclone`` / ``qmcreate`` 任务 0.1–0.8 秒就结束，资源视图先报 ``stopped``
#: （或 ``unknown``），再过几秒才稳定成真正的状态。若按「任务结束 + 状态
#: 到位」立刻收起徽标，列表就会在这段抖动里显示「未知」，然后突然变成
#: 「运行中」—— 正是用户报的那个现象。
#:
#: 只有创建需要：其余操作的对象是已经在跑 / 已经在关机流程里的机器，
#: 状态读到那一刻就是可信的。
_MIN_SETTLE_SECONDS: Dict[str, float] = {
    KIND_CREATING: 10.0,
}


async def _guest_settled(client: Any, row: Dict[str, Any]) -> tuple[bool, Optional[str]]:
    """任务结束后，这台机器有没有真的到「该到的样子」。

    返回 ``(是否已到位, 权威 status)``。``status`` 来自 ``status/current``
    （不走缓存），调用方用它覆盖帧里的状态 —— 否则会出现「徽标收起了、列表
    却还显示运行中」：``/cluster/resources`` 有十几秒缓存，而这里读的是实时值。

    任务结束**不等于**操作生效：PVE 的 ``/cluster/resources`` 有缓存延迟
    （实测关机后十几秒仍报 running），而重启更特殊 —— 任务结束时机器可能
    刚好处于「已经关了、还没起来」的中间态。

    挂起 / 恢复的判据在 ``qmpstatus`` 上，不在 ``status`` 上，理由见
    ``_TERMINAL_EXPECT`` 里那段实测记录。
    """
    kind = str(row.get("kind") or "")
    # 容器走 lxc_status：它没有 qmpstatus，挂起 / 恢复的判据对它不适用
    # （方案 A 只给容器接启停 / 重启 / 删除，挂起不接 —— 见模块顶部说明）。
    is_lxc = str(row.get("guest_type") or "") == "lxc"
    # 「再快也不当场算完」：创建任务的抖动期必须盖住，否则徽标一收起就露出
    # 资源视图的 unknown / stopped（见 _MIN_SETTLE_SECONDS）。
    floor = _MIN_SETTLE_SECONDS.get(kind, 0.0)
    if floor and time.time() - float(row.get("started_at") or 0) < floor:
        return False, None
    want_status, want_qmp, want_lock_gone = _TERMINAL_EXPECT.get(
        kind, (frozenset(), frozenset(), frozenset())
    )
    if not want_status and not want_qmp and not want_lock_gone:
        return True, None
    try:
        status = client.lxc_status if is_lxc else client.qemu_status
        detail = await status(
            str(row.get("node") or ""), int(row.get("vmid") or 0)
        )
    except Exception:  # noqa: BLE001 - 探不到就再等一轮
        return False, None
    current = str((detail or {}).get("status") or "")
    qmp = str((detail or {}).get("qmpstatus") or "")
    lock = str((detail or {}).get("lock") or "")
    # ``status/current`` 对刚建出来 / 刚开机的机器会短暂给 ``unknown`` 或空串。
    # 对创建与启动来说，它是「正在变」而不是「到位」—— 必须继续显示徽标，
    # 否则行会被删掉、界面露出「未知」（用户报的正是这个）。
    unsettled = kind in PENDING_KINDS and current in ("", _UNKNOWN_STATUS)
    if current and current not in _SETTLED_STATUSES:
        # 认不出的取值不参与判断，也不写进权威状态缓存（别把 unknown 贴到界面）
        current = ""
    # 探到了就记下来：active() 删行之后，帧仍能据此覆盖陈旧的资源视图。
    #
    # 挂起 / 恢复必须按 ``qmpstatus`` 记：这两种操作的 ``status/current``
    # 全程都是 ``running``（见 _TERMINAL_EXPECT）。照抄 ``current`` 会让
    # 「挂起中」收起后帧把资源视图里刚变对的 ``paused`` 又按回「运行中」，
    # 于是又出现一次「挂起中 → 运行中 → 已挂起」。
    remember = _QMP_DISPLAY.get(qmp) if want_qmp else ""
    if not remember:
        remember = current
    if remember:
        _remember_status(
            row.get("connection_id"), row.get("node"), row.get("vmid"), remember
        )
    if lock in want_lock_gone:
        return False, current or None
    if want_qmp and qmp not in want_qmp:
        return False, current or None
    if unsettled:
        return False, None
    if want_status and current not in want_status:
        return False, current or None
    return True, current or None


async def _delete(row: Dict[str, Any]) -> None:
    conn = str(row.get("connection_id") or "")
    host = str(row.get("node") or "")
    vid = int(row.get("vmid") or 0)
    kind = str(row.get("kind") or "")

    async def work(db: Any) -> None:
        await db.execute(
            "DELETE FROM guest_operation "
            "WHERE conn_id = ? AND node = ? AND vmid = ? AND kind = ?",
            (conn, host, vid, kind),
        )

    try:
        await _transaction(work)
    except Exception:  # noqa: BLE001
        logger.debug("删除过期的虚拟机操作态失败", exc_info=True)


def timeout_seconds(kind: Optional[str]) -> float:
    """某个操作态的展示阈值（前端用同一组数字，见 src/utils/status.ts）。"""
    return TTL_SECONDS.get(str(kind or ""), 90.0)


async def live_index() -> Dict[tuple, Dict[str, Any]]:
    """``(连接, 节点, vmid) -> {kind, started_at}``，给实时帧合并用。

    与 :func:`active` 的区别：这里**不**逐行查任务是否结束，只用
    ``_guest_settled`` 确认「机器状态有没有到位」—— 后者本来就要打
    ``status/current``，而它能同时回答「操作生效了没」，比查任务更有用。
    调用方是 3 秒一帧的推送循环，逐行查任务会把它拖慢。

    状态一旦到位就立刻不再返回这一行：这正是修掉「关机中 → 运行中 →
    已关机」乱跳的关键 —— 徽标只在「还没到位」时存在，绝不会提前收起。

    读取失败一律返回空字典：操作态是列表的附加信息，不该让整帧推送失败。

    逐行的探测同样**并发**做（与 :func:`active` 同理）：这个函数每 3 秒被
    推送循环调一次，批量关机 30 台时串行探测就是 30~60 次排队往返，会把整帧
    拖慢，各台机器的徽标也就一台接一台地变 —— 看起来仍是「状态不一致」。
    """
    try:
        rows = await _load()
    except Exception:  # noqa: BLE001 - 附加信息，失败就当没有
        logger.debug("读取实时操作态失败", exc_info=True)
        return {}

    now = time.time()
    live = [row for row in rows if float(row.get("expires_at") or 0) > now]
    if not live:
        return {}

    results = await parallel(
        (_live_entry(row) for row in live), limit=PROBE_CONCURRENCY
    )
    index: Dict[tuple, Dict[str, Any]] = {}
    for row, entry in zip(live, results):
        # parallel 把异常原样返回：单行出错就跳过这一行（不影响整帧）
        if isinstance(entry, BaseException) or not entry:
            continue
        index[(row["connection_id"], row["node"], row["vmid"])] = entry
    return index


async def _live_entry(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """这一行当前该不该显示徽标；该显示就返回 ``{kind, started_at, status?}``。

    判据与原来逐行版一致：任务还在跑就显示；任务结束但机器没到位也显示；
    到位或失败就收起。
    """
    kind = str(row.get("kind") or "")
    # 有任务在跑就一直显示（不用探状态，省一次往返）
    if not await _task_finished(row):
        return {"kind": kind, "started_at": row["started_at"]}
    # 任务结束但状态没到位：继续显示，避免「运行中」闪现
    try:
        client = client_for_connection(str(row.get("connection_id") or ""))
    except Exception:  # noqa: BLE001
        return None
    # 失败结束就别再转圈：机器根本没关掉/没起来，继续显示「关机中」是
    # 在撒谎 —— 用户会一直等一个永远不会完成的动作。
    if await _task_failed(row):
        return None
    settled, current = await _guest_settled(client, row)
    if settled:
        # 状态已到位：不再显示徽标。实测状态已由 _guest_settled 记进
        # _SETTLED_STATUS，帧侧用它覆盖陈旧的资源视图（见
        # authoritative_status），所以这里不必再返回条目。
        return None
    entry: Dict[str, Any] = {"kind": kind, "started_at": row["started_at"]}
    if current:
        entry["status"] = current
    return entry
