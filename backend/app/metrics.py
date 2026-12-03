"""监控历史落库：节点与虚拟机的资源指标按周期采样进 MySQL。

为什么要自己存一份
------------------
PVE 的 ``rrddata`` 只能实时透传：**谁查谁取、取完即用**，面板这边不留任何痕迹。
带来的直接后果是：

* 查不了任意历史区间 —— 只能挑 PVE 预置的 hour/day/week/month/year；
* 出不了周报 / 月报 —— 每次都要重新把全集群的 rrddata 拉一遍再现场聚合；
* 容量预测只能「现算」—— 每次请求都重新拉历史 + 重新做最小二乘；
* 面板重启、PVE 主机重装或迁移后，面板能看见的历史就断档了。

因此把同一批指标按固定周期采样落一张 ``metrics_history`` 表：采样循环在
:mod:`app.main` 里跑（:func:`sample_once`），查询接口在
:mod:`app.routers.metrics`（:func:`query`），容量预测优先读这里
（:func:`capacity_series`），读不到再回落到 PVE 的 rrddata。

与 ``/ws/metrics`` 的分工
------------------------
``/ws/metrics`` 负责**实时**（3s 推一帧，进程内广播，不落库；帧里同时带节点
读数与客户机状态）；本模块负责**历史**（60s 采一点，落库、可查区间）。两者共用
同一份 PVE 数据源，因此实时曲线和历史曲线的口径天然一致，前端拼起来不会有台阶。

表结构说明
----------
* ``scope`` 区分 ``node`` / ``guest`` —— 两类对象的指标字段基本一致，拆两张表
  只会让查询分支翻倍；单表 + 作用域过滤更省事。
* ``vmid`` 在节点行上固定为 0（而不是 NULL）：NULL 不参与 UNIQUE 键判重，
  用它做去重键会让节点行每分钟无限重复。
* ``connection_id`` 存的是**归属口径**的连接标识（空 = ``-``，见
  :func:`ownership.vm_ref`）：多台 PVE 合并展示时，不同主机上可能出现同名节点
  + 相同 VMID，必须带连接才分得清；顺带让「按归属于过滤」能和
  ``resource_owner`` 表里的 ref 直接对得上。
* UNIQUE ``(scope, connection_id, node, vmid, ts)`` + ``ON DUPLICATE KEY UPDATE``
  让采样可重入：同一分钟内重复跑只更新那一行，不会插出重复点。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import database, pvecache, scheduler
from .config import settings
from .pve import ProxmoxError, all_connection_clients, get_client

logger = logging.getLogger(__name__)

# 采样作业在调度器里的 id（注册在 main.py）。align_ts 用它反查生效间隔。
METRICS_JOB_ID = "metrics_sample"

SCOPE_NODE = "node"
SCOPE_GUEST = "guest"
SCOPES = (SCOPE_NODE, SCOPE_GUEST)

# PVE 里「这台机器是活的」对应的状态值，作用域不同：节点是 online，虚拟机是 running
UP_STATUS = {SCOPE_NODE: "online", SCOPE_GUEST: "running"}

# 默认连接的占位标识，取值与 ownership.vm_ref 保持一致（空连接 id → "-"）
DEFAULT_CONNECTION = "-"

# 采样行的列顺序。建表语句、批量 INSERT、取行都按它走，改一处即可。
_COLUMNS: Tuple[str, ...] = (
    "ts",
    "scope",
    "connection_id",
    "node",
    "vmid",
    "guest_type",
    "name",
    "status",
    "cpu",
    "maxcpu",
    "mem",
    "maxmem",
    "disk",
    "maxdisk",
    "uptime",
    "netin",
    "netout",
    "diskread",
    "diskwrite",
)

# 冲突键：同一次采样内 (作用域, 连接, 节点, VMID, 时间) 唯一
_CONFLICT: Tuple[str, ...] = (
    "scope",
    "connection_id",
    "node",
    "vmid",
    "ts",
)

# 一次 INSERT 塞多少行。指标行很窄，100 行一条语句能显著减少往返，
# 又不会把 max_allowed_packet 顶到。
_BATCH = 100

# 保留清理每批删多少行、单轮最多删几批。
# 不加 LIMIT 的 DELETE 会长时间持锁；分批删则每批之间让出连接，对线上更友好。
_PURGE_BATCH = 5_000
_PURGE_MAX_BATCHES = 200

# 查询结果行数上限（分组后的桶数 × 对象数）。命中说明降采样不够狠，
# 由调用方按 step 参数收窄，同时用它置 truncated 标记。
#: 单次历史查询的桶数上限（安全阀，不是分页）。
#:
#: 清单里建议降到 5000，这里**故意没有降**：一年视图按 1 小时一桶就是 8760 桶，
#: 5000 会让单台机器的年视图在中途被截断，而且截断是静默的（前端只标一个
#: 「数据被截断」，用户看到的是曲线到一半就断了）。真正的性能问题在下面的
#: WHERE 条件（列上套函数导致索引失效），那条已经改掉了；这个阀门保持 5 万，
#: 只用来挡异常请求。
_QUERY_ROW_LIMIT = 50_000

# 降采样档位：区间越长，桶越大。分钟级只在几小时内才有意义。
_STEP_STEPS: Tuple[Tuple[int, int], ...] = (
    (6 * 3600, 60),
    (2 * 86_400, 300),
    (7 * 86_400, 900),
    (30 * 86_400, 3600),
)
_MAX_STEP = 86_400
_MIN_STEP = 60

# 单次查询最多返回多少条序列（对象数），防止「一次拉全集群两个月」把响应撑爆
DEFAULT_MAX_SERIES = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics_history (
    id            BIGINT       NOT NULL AUTO_INCREMENT,
    ts            BIGINT       NOT NULL,
    scope         VARCHAR(8)   NOT NULL,
    connection_id VARCHAR(64)  NOT NULL DEFAULT '-',
    node          VARCHAR(64)  NOT NULL DEFAULT '',
    -- 节点行固定写 0：NULL 不参与 UNIQUE 判重，会让节点行每次采样都插一条新行
    vmid          INT          NOT NULL DEFAULT 0,
    guest_type    VARCHAR(8)   NOT NULL DEFAULT '',
    name          VARCHAR(128) NOT NULL DEFAULT '',
    status        VARCHAR(32)  NOT NULL DEFAULT '',
    cpu           DOUBLE       NULL,
    maxcpu        INT          NULL,
    mem           BIGINT       NULL,
    maxmem        BIGINT       NULL,
    disk          BIGINT       NULL,
    maxdisk       BIGINT       NULL,
    uptime        BIGINT       NULL,
    netin         BIGINT       NULL,
    netout        BIGINT       NULL,
    diskread      BIGINT       NULL,
    diskwrite     BIGINT       NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_metrics_point (scope, connection_id, node, vmid, ts),
    KEY idx_metrics_ts (ts),
    KEY idx_metrics_scope_ts (scope, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


#: 小时聚合层（P2-3）。原始点保留 7 天，长区间与月报读这张表。
#:
#: 为什么存「和」而不是直接存平均：跨多个小时再按任意步长聚合时，只有用
#: ``SUM(x_sum)/SUM(samples)`` 才是样本加权的真实平均；直接平均各小时的平均值
#: 会让样本少的小时权重过大（夜间掉线的机器会污染曲线）。
#:
#: 计数器类字段（netin / netout / diskread / diskwrite）取小时内最大值近似
#: 「最后一次读数」。没有用 ``MAX(ts)`` 子查询：那要为每个对象再扫一遍，
#: 而计数器回退（重启 / 迁移）本来就该由读侧丢弃，这里不做额外校正。
ROLLUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics_hourly (
    hour          BIGINT       NOT NULL,
    scope         VARCHAR(8)   NOT NULL,
    connection_id VARCHAR(64)  NOT NULL DEFAULT '-',
    node          VARCHAR(64)  NOT NULL DEFAULT '',
    vmid          INT          NOT NULL DEFAULT 0,
    guest_type    VARCHAR(8)   NOT NULL DEFAULT '',
    name          VARCHAR(128) NOT NULL DEFAULT '',
    status        VARCHAR(32)  NOT NULL DEFAULT '',
    cpu_sum       DOUBLE       NOT NULL DEFAULT 0,
    mem_sum       DOUBLE       NOT NULL DEFAULT 0,
    disk_sum      DOUBLE       NOT NULL DEFAULT 0,
    uptime_sum    DOUBLE       NOT NULL DEFAULT 0,
    netin_last    BIGINT       NULL,
    netout_last   BIGINT       NULL,
    diskread_last BIGINT       NULL,
    diskwrite_last BIGINT      NULL,
    maxcpu        INT          NULL,
    maxmem        BIGINT       NULL,
    maxdisk       BIGINT       NULL,
    up_samples    INT          NOT NULL DEFAULT 0,
    samples       INT          NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, connection_id, node, vmid, hour),
    KEY idx_hourly_hour (hour)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA + ROLLUP_SCHEMA)
        await db.commit()


# --------------------------------------------------------------------- 工具
def _num(value: Any) -> Optional[float]:
    """PVE 的数字字段可能是 None / 字符串 / 布尔，统一成 float 或 None。

    归一化放在写入侧：查历史时直接 AVG/SUM，不必在 SQL 里到处写 CAST，
    也不会因为某个字段是字符串而让整条聚合查询报错。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _int(value: Any) -> Optional[int]:
    number = _num(value)
    return None if number is None else int(number)


def align_ts(value: float) -> int:
    """把时间对齐到采样周期，让同一周期内的重复采样命中同一行。

    周期取**调度器当前生效的间隔**而不是 settings 里的静态值：管理员在「后台
    作业」页把「监控历史采样」的间隔改掉之后，采样时刻与对齐粒度必须一起变 ——
    否则 60 秒的静态对齐配上 5 分钟的采样节奏，每个点都落在不同的对齐槽里，
    去重键失效，重复跑到同一周期会插出多行。
    """
    step = scheduler.effective_interval(
        METRICS_JOB_ID, int(settings.metrics_sample_interval)
    )
    return int(value // step * step)


def pick_step(span_seconds: int, requested: Optional[int] = None) -> int:
    """按区间长度选降采样步长（秒）。显式传入的 step 优先，但会夹到合法区间。"""
    if requested is not None and requested > 0:
        return max(_MIN_STEP, min(int(requested), _MAX_STEP))
    for limit, step in _STEP_STEPS:
        if span_seconds <= limit:
            return step
    return 3600


# ------------------------------------------------------------------ 采样写入
def _sampling_targets() -> List[Tuple[Optional[Dict[str, Any]], Any]]:
    """本次采样要遍历的 PVE 连接。

    没有保存任何连接时回落到进程内的默认连接（与 ``routers/lxc.py`` 的列表
    接口同一策略）；默认连接也没配的时候返回空表，采样直接跳过 —— 否则每分钟
    都会发一次必然失败的请求，日志被刷满。
    """
    targets: List[Tuple[Optional[Dict[str, Any]], Any]] = list(all_connection_clients())
    if targets:
        return targets

    client = get_client()
    if not getattr(client.conn, "configured", False):
        return []
    return [(None, client)]


def _node_point(connection_id: str, item: Dict[str, Any], ts: int) -> Dict[str, Any]:
    node = str(item.get("node") or "")
    return {
        "ts": ts,
        "scope": SCOPE_NODE,
        "connection_id": connection_id,
        "node": node,
        "vmid": 0,
        "guest_type": "",
        "name": node,
        "status": str(item.get("status") or ""),
        "cpu": _num(item.get("cpu")),
        "maxcpu": _int(item.get("maxcpu")),
        "mem": _int(item.get("mem")),
        "maxmem": _int(item.get("maxmem")),
        "disk": _int(item.get("disk")),
        "maxdisk": _int(item.get("maxdisk")),
        "uptime": _int(item.get("uptime")),
        "netin": _int(item.get("netin")),
        "netout": _int(item.get("netout")),
        "diskread": None,
        "diskwrite": None,
    }


def _guest_point(connection_id: str, item: Dict[str, Any], ts: int) -> Dict[str, Any]:
    return {
        "ts": ts,
        "scope": SCOPE_GUEST,
        "connection_id": connection_id,
        "node": str(item.get("node") or ""),
        "vmid": _int(item.get("vmid")) or 0,
        "guest_type": str(item.get("type") or ""),
        "name": str(item.get("name") or ""),
        "status": str(item.get("status") or ""),
        "cpu": _num(item.get("cpu")),
        "maxcpu": _int(item.get("maxcpu")),
        "mem": _int(item.get("mem")),
        "maxmem": _int(item.get("maxmem")),
        "disk": _int(item.get("disk")),
        "maxdisk": _int(item.get("maxdisk")),
        "uptime": _int(item.get("uptime")),
        "netin": _int(item.get("netin")),
        "netout": _int(item.get("netout")),
        "diskread": _int(item.get("diskread")),
        "diskwrite": _int(item.get("diskwrite")),
    }


def _insert_sql(batch: int) -> str:
    """多行 upsert 语句：同一次采样的所有点一条语句写完。"""
    columns = ", ".join(f"`{c}`" for c in _COLUMNS)
    placeholder = ", ".join("?" for _ in _COLUMNS)
    values = ", ".join(f"({placeholder})" for _ in range(batch))
    updates = ", ".join(
        f"`{c}`=VALUES(`{c}`)" for c in _COLUMNS if c not in _CONFLICT
    )
    return (
        f"INSERT INTO metrics_history ({columns}) VALUES {values} "
        f"ON DUPLICATE KEY UPDATE {updates}"
    )


async def _write(points: Sequence[Dict[str, Any]]) -> int:
    async with database.connect() as db:
        for start in range(0, len(points), _BATCH):
            chunk = points[start : start + _BATCH]
            params: List[Any] = []
            for point in chunk:
                params.extend(point.get(column) for column in _COLUMNS)
            await db.execute(_insert_sql(len(chunk)), tuple(params))
        await db.commit()
    return len(points)


async def sample_once(now: Optional[float] = None) -> int:
    """采样一轮：每个 PVE 连接取一次集群资源，节点与虚拟机各落一行。

    ``cluster_resources`` 一次就返回节点 / qemu / lxc 三类资源，所以每台 PVE
    每分钟只发一个请求 —— 比逐节点、逐虚拟机去问要省得多。

    单台 PVE 连不上只跳过它（并发多个集群时不能因为一台挂了就整体断采），
    返回本次写入的采样点数。
    """
    if not settings.metrics_history_enabled:
        return 0

    ts = align_ts(now if now is not None else time.time())
    points: List[Dict[str, Any]] = []

    for profile, client in _sampling_targets():
        cid = str((profile or {}).get("id") or "") or DEFAULT_CONNECTION
        label = "默认连接" if cid == DEFAULT_CONNECTION else cid
        try:
            resources = await client.cluster_resources() or []
        except ProxmoxError as exc:
            logger.warning("监控采样跳过连接 %s：%s", label, exc.message)
            continue
        except Exception:  # noqa: BLE001 - 采样失败不该影响其它连接
            logger.exception("监控采样读取 PVE 资源失败（连接 %s）", label)
            continue

        for item in resources:
            if not isinstance(item, dict):
                continue
            rtype = str(item.get("type") or "")
            if rtype == SCOPE_NODE:
                points.append(_node_point(cid, item, ts))
            elif rtype in ("qemu", "lxc"):
                points.append(_guest_point(cid, item, ts))

    if not points:
        return 0

    # 自适应降频（P2-3）：客户机数超过阈值时按 vmid 分片错峰。
    # 节点行永远是全量 —— 节点数量少、且告警与容量预测主要看节点。
    threshold = int(settings.metrics_guest_sample_threshold)
    guests = [p for p in points if p.get("scope") == SCOPE_GUEST]
    if threshold > 0 and len(guests) > threshold:
        factor = (len(guests) + threshold - 1) // threshold
        step = max(1, int(settings.metrics_sample_interval))
        slot = (ts // step) % factor
        guests = [
            point for point in guests if int(point.get("vmid") or 0) % factor == slot
        ]
        points = [p for p in points if p.get("scope") != SCOPE_GUEST] + guests

    return await _write(points)


# ------------------------------------------------------------------ 小时聚合
#: 聚合粒度：一小时。与保留期配合，3000 台时聚合层约 7.2 万行/天。
ROLLUP_HOUR = 3_600
#: 单轮最多回补多少小时：既覆盖「面板停机一夜」，又不至于首次启动扫全表。
_ROLLUP_LOOKBACK_HOURS = 48

_ROLLUP_COLUMNS = (
    "hour",
    "scope",
    "connection_id",
    "node",
    "vmid",
    "guest_type",
    "name",
    "status",
    "cpu_sum",
    "mem_sum",
    "disk_sum",
    "uptime_sum",
    "netin_last",
    "netout_last",
    "diskread_last",
    "diskwrite_last",
    "maxcpu",
    "maxmem",
    "maxdisk",
    "up_samples",
    "samples",
)


def _rollup_sql() -> str:
    columns = ", ".join(f"`{name}`" for name in _ROLLUP_COLUMNS)
    updates = ", ".join(
        f"`{name}`=VALUES(`{name}`)"
        for name in _ROLLUP_COLUMNS
        if name not in ("scope", "connection_id", "node", "vmid", "hour")
    )
    return (
        f"INSERT INTO metrics_hourly ({columns}) "
        "SELECT FLOOR(ts / 3600) * 3600 AS hour, scope, connection_id, node, vmid,"
        "       MAX(guest_type), MAX(name), MAX(status),"
        "       SUM(COALESCE(cpu, 0)), SUM(COALESCE(mem, 0)),"
        "       SUM(COALESCE(disk, 0)), SUM(COALESCE(uptime, 0)),"
        "       MAX(netin), MAX(netout), MAX(diskread), MAX(diskwrite),"
        "       MAX(maxcpu), MAX(maxmem), MAX(maxdisk),"
        "       SUM(CASE WHEN status IN ('online', 'running') THEN 1 ELSE 0 END),"
        "       COUNT(*) "
        "FROM metrics_history WHERE ts >= ? AND ts < ? "
        "GROUP BY scope, connection_id, node, vmid, hour "
        f"ON DUPLICATE KEY UPDATE {updates}"
    )


async def rollup_once(now: Optional[float] = None) -> int:
    """把已完成的整点小时折进 ``metrics_hourly``，返回写入/更新的行数。

    可重复执行：同一小时重跑会覆盖原行（UPSERT），所以调度晚点、手动补跑、
    以及「采样比聚合晚到几秒」都不会产生重复桶。
    """
    if not settings.metrics_rollup_enabled:
        return 0
    end = int((now if now is not None else time.time()) // ROLLUP_HOUR * ROLLUP_HOUR)
    if end <= 0:
        return 0

    async with database.connect() as db:
        cursor = await db.execute("SELECT MAX(hour) AS latest FROM metrics_hourly")
        row = await cursor.fetchone()
        latest = int(row["latest"]) if row and row["latest"] is not None else 0
        if latest:
            # 回补最后 6 小时：采样点可能比聚合晚到，重叠重算比留空洞便宜
            start = min(latest - ROLLUP_HOUR, end - 6 * ROLLUP_HOUR)
            start = max(start, end - _ROLLUP_LOOKBACK_HOURS * ROLLUP_HOUR)
        else:
            start = end - 24 * ROLLUP_HOUR
        if start >= end:
            return 0
        cursor = await db.execute(_rollup_sql(), (start, end))
        affected = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

        # 首次启用 / 从 30 天降到 7 天时，聚合层只有最近一段。这里每轮再往历史
        # 方向补 24 小时，直到覆盖到原始层的保留边界；清理任务在那之前不会删
        # 原始行（见 purge_old），所以不会出现「还没聚合就先把历史删了」。
        cursor = await db.execute("SELECT MIN(hour) AS oldest FROM metrics_hourly")
        row = await cursor.fetchone()
        oldest = int(row["oldest"]) if row and row["oldest"] is not None else 0
        retention_floor = end - max(1, int(settings.metrics_retention_days)) * 86_400
        if oldest and oldest > retention_floor:
            back_start = oldest - 24 * ROLLUP_HOUR
            cursor = await db.execute(_rollup_sql(), (back_start, oldest))
            affected += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

        await db.commit()

    if affected:
        logger.info("监控指标聚合：写入 %d 行（%d → %d）", affected, start, end)
    return affected


# ------------------------------------------------------------------ 保留策略
async def purge_old(now: Optional[float] = None) -> int:
    """清理超出保留期的历史行，返回删除行数。

    ``metrics_retention_days <= 0`` 表示永久保留，直接返回 0（留给「我自己归档」
    的部署形态）。
    """
    days = int(settings.metrics_retention_days)
    if not settings.metrics_history_enabled or days <= 0:
        return 0

    stamp = now if now is not None else time.time()
    cutoff = int(stamp - days * 86_400)
    deleted = 0

    async with database.connect() as db:
        # 安全闸门：只有聚合层已经覆盖到保留边界之后，才允许删原始行。
        # 否则「默认 30 天改成 7 天」的升级会在第一轮清理时直接抹掉 23 天历史，
        # 而这段时间还没进聚合层 —— 用户只是升级了一下，历史却没了。
        raw_cutoff: Optional[int] = cutoff
        if settings.metrics_rollup_enabled:
            cursor = await db.execute("SELECT MIN(hour) AS oldest FROM metrics_hourly")
            row = await cursor.fetchone()
            oldest = int(row["oldest"]) if row and row["oldest"] is not None else 0
            if not oldest or oldest > cutoff:
                raw_cutoff = None

        for _ in range(_PURGE_MAX_BATCHES if raw_cutoff is not None else 0):
            cursor = await db.execute(
                "DELETE FROM metrics_history WHERE ts < ? LIMIT ?",
                (raw_cutoff, _PURGE_BATCH),
            )
            affected = cursor.rowcount
            await db.commit()
            if affected <= 0:
                break
            deleted += affected
            # 没删满一批说明已经清干净了，不必再多跑一轮空查询
            if affected < _PURGE_BATCH:
                break

        # 聚合层按自己的保留期清理：原始行删掉之后，长区间仍然要靠它。
        rollup_days = int(settings.metrics_rollup_retention_days)
        if settings.metrics_rollup_enabled and rollup_days > 0:
            rollup_cutoff = int(stamp - rollup_days * 86_400)
            for _ in range(_PURGE_MAX_BATCHES):
                cursor = await db.execute(
                    "DELETE FROM metrics_hourly WHERE hour < ? LIMIT ?",
                    (rollup_cutoff, _PURGE_BATCH),
                )
                affected = cursor.rowcount
                await db.commit()
                if affected <= 0:
                    break
                deleted += affected
                if affected < _PURGE_BATCH:
                    break

    if deleted:
        logger.info(
            "清理过期监控历史 %d 行（原始保留 %d 天，聚合保留 %d 天）",
            deleted,
            days,
            int(settings.metrics_rollup_retention_days),
        )
    return deleted


# --------------------------------------------------------------------- 查询
def _series_key(connection_id: str, node: str, vmid: int) -> Tuple[str, str, int]:
    """一条序列的身份：**连接 + 节点 + VMID**。

    节点名在每套 PVE 上都是本地的，两台都叫 ``pve1`` 的节点、两台都有 vmid 100
    的机器在多连接部署里很常见。只按 ``(node, vmid)`` 分组会把它们揉成一条曲线
    （读数被平均、上限被取大），看起来像机器在「忽快忽慢」。
    """
    return (connection_id, node, vmid)


async def _hourly_covered(scope: str, start: int, end: int) -> bool:
    """区间内是否已有聚合行。一次走索引的存在性探测，比「查回来是空的」可靠。"""
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT 1 FROM metrics_hourly WHERE scope = ? AND hour >= ? AND hour <= ?"
            " LIMIT 1",
            (scope, int(start), int(end)),
        )
        return await cursor.fetchone() is not None


async def query(
    *,
    scope: str,
    start: int,
    end: int,
    step: int,
    node: Optional[str] = None,
    vmid: Optional[int] = None,
    connection_id: Optional[str] = None,
    owned_refs: Optional[Sequence[str]] = None,
    max_series: int = DEFAULT_MAX_SERIES,
) -> Dict[str, Any]:
    """按区间查历史，返回按对象分组的降采样序列。

    降采样在 SQL 里做（``FLOOR(ts / step) * step`` 分桶）：30 天 × 几十台机器
    的原始点是几十万行，直接吐给前端既慢又没意义。速率类字段取 ``AVG``，
    容量类字段取 ``MAX`` —— 后者是「上限」，平均会把峰值抹平。

    ``owned_refs`` 为 ``None`` 表示不做归属过滤（管理员）；空列表表示该用户
    名下没有任何虚拟机，直接返回空（严格隔离：没有归属记录的资源不可见）。

    ``connection_id`` 为 ``None`` 表示不限连接（多套 PVE 一起看）；空串表示
    **默认连接**（落库时用 ``"-"`` 标记）；其它值就是那条连接。序列本身一律按
    「连接 + 节点 + VMID」拆分 —— 同名节点上的同号机器是两台不同的机器，混成
    一条曲线会把读数悄悄平均掉。
    """
    if scope not in SCOPES:
        raise ValueError(f"未知作用域：{scope}")

    # 步长达到 1 小时就说明是长区间回看：原始层只保留 7 天，直接读小时聚合层，
    # 既避免扫爆原始表，也不会因为原始行被清掉而出现「越往前越空」。
    hourly = bool(settings.metrics_rollup_enabled) and step >= ROLLUP_HOUR
    if hourly and not await _hourly_covered(scope, start, end):
        # 聚合层还没跑到这段区间（刚升级 / 刚开启 / 查询的是历史旧数据）：
        # 回落到原始行。宁可多扫一点，也不能给出一张空图。
        hourly = False
    source = "hourly" if hourly else "raw"
    ts_column = "hour" if hourly else "ts"

    where = [f"scope = ?", f"{ts_column} >= ?", f"{ts_column} <= ?"]
    params: List[Any] = [scope, start, end]

    if node:
        where.append("node = ?")
        params.append(node)
    if connection_id is not None:
        # None = 不限；空串 = 默认连接（与落库口径一致）
        where.append("connection_id = ?")
        params.append(str(connection_id).strip() or DEFAULT_CONNECTION)
    if vmid is not None:
        where.append("vmid = ?")
        params.append(int(vmid))
    if owned_refs is not None:
        refs = [str(ref) for ref in owned_refs if ref]
        if not refs:
            return {
                "scope": scope,
                "step": step,
                "from": start,
                "to": end,
                "series": [],
                "truncated": False,
                "source": source,
            }
        # 与 resource_owner.ref 同一拼法：``<连接或 "-">:<节点>:<VMID>``。
        #
        # 原先是 ``CONCAT(connection_id, ':', node, ':', vmid) IN (...)`` ——
        # 在列上套函数，唯一键 ``uk_metrics_point (scope, connection_id, node,
        # vmid, ts)`` 完全用不上，等于把时间窗内的全表捞出来再逐行算字符串。
        # 改成**行值比较**后走得到索引前缀（scope 已经单独限定了）。
        refs = [str(ref) for ref in refs]
        tuples = []
        for ref in refs:
            # 节点名里不会有冒号，从右往左切两刀即可
            parts = ref.rsplit(":", 2)
            if len(parts) != 3 or not parts[2].isdigit():
                continue  # 形状不对的 ref 直接跳过，别让整个查询报 500
            cid, node_name, vmid_text = parts
            tuples.append((cid or "-", node_name, int(vmid_text)))
        marks = ", ".join("(?, ?, ?)" for _ in tuples)
        where.append(f"(connection_id, node, vmid) IN ({marks})")
        for cid, node_name, vmid_value in tuples:
            params.extend([cid, node_name, vmid_value])

    if hourly:
        # 聚合层存的是「和 + 样本数」，这里按样本加权还原平均；直接平均各小时的
        # 平均值会让夜间掉线的小时权重过大。
        sql = (
            "SELECT connection_id, node, vmid,"
            "       MAX(name) AS name, MAX(guest_type) AS guest_type,"
            "       FLOOR(hour / ?) * ? AS bucket,"
            "       SUM(cpu_sum) / NULLIF(SUM(samples), 0) AS cpu, MAX(maxcpu) AS maxcpu,"
            "       SUM(mem_sum) / NULLIF(SUM(samples), 0) AS mem, MAX(maxmem) AS maxmem,"
            "       SUM(disk_sum) / NULLIF(SUM(samples), 0) AS disk, MAX(maxdisk) AS maxdisk,"
            "       MAX(netin_last) AS netin, MAX(netout_last) AS netout,"
            "       MAX(diskread_last) AS diskread, MAX(diskwrite_last) AS diskwrite,"
            "       SUM(uptime_sum) / NULLIF(SUM(samples), 0) AS uptime,"
            "       SUM(up_samples) / NULLIF(SUM(samples), 0) AS up_ratio,"
            "       SUM(samples) AS samples "
            "FROM metrics_hourly WHERE " + " AND ".join(where) + " "
            "GROUP BY connection_id, node, vmid, bucket "
            "ORDER BY connection_id, node, vmid, bucket "
            "LIMIT ?"
        )
        query_params: List[Any] = [step, step]
    else:
        sql = (
            # name / guest_type 用 MAX() 包起来而不是进 GROUP BY：一旦窗口内改过名，
            # 按 name 分组会让同一个桶裂成两行、序列里出现重复的时间点。
            # connection_id 必须进 GROUP BY：两台 PVE 的同名节点 + 同号机器是两台机器。
            "SELECT connection_id, node, vmid,"
            "       MAX(name) AS name, MAX(guest_type) AS guest_type,"
            "       FLOOR(ts / ?) * ? AS bucket,"
            "       AVG(cpu) AS cpu, MAX(maxcpu) AS maxcpu,"
            "       AVG(mem) AS mem, MAX(maxmem) AS maxmem,"
            "       AVG(disk) AS disk, MAX(maxdisk) AS maxdisk,"
            "       AVG(netin) AS netin, AVG(netout) AS netout,"
            "       AVG(diskread) AS diskread, AVG(diskwrite) AS diskwrite,"
            "       AVG(uptime) AS uptime,"
            "       AVG(CASE WHEN status = ? THEN 1 ELSE 0 END) AS up_ratio,"
            "       COUNT(*) AS samples "
            "FROM metrics_history WHERE " + " AND ".join(where) + " "
            "GROUP BY connection_id, node, vmid, bucket "
            "ORDER BY connection_id, node, vmid, bucket "
            "LIMIT ?"
        )
        query_params: List[Any] = [step, step, UP_STATUS[scope]]
    # WHERE 的参数在 SELECT 参数之后（占位符按出现顺序绑定）
    query_params.extend(params)
    query_params.append(_QUERY_ROW_LIMIT + 1)

    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(query_params))
        rows = await cursor.fetchall()

    truncated = len(rows) > _QUERY_ROW_LIMIT
    if truncated:
        rows = rows[:_QUERY_ROW_LIMIT]

    series: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    for row in rows:
        stored_cid = str(row["connection_id"] or "") or DEFAULT_CONNECTION
        node_name = str(row["node"] or "")
        row_vmid = int(row["vmid"] or 0)
        key = _series_key(stored_cid, node_name, row_vmid)
        entry = series.get(key)
        if entry is None:
            entry = {
                # 空串对外表示「默认连接」（与 X-PVE-Connection 的空值同义）
                "connection_id": "" if stored_cid == DEFAULT_CONNECTION else stored_cid,
                "node": node_name,
                "vmid": row_vmid if scope == SCOPE_GUEST else None,
                "name": str(row["name"] or ""),
                "guest_type": str(row["guest_type"] or "") or None,
                "points": [],
            }
            series[key] = entry
        entry["points"].append(
            {
                "ts": int(row["bucket"]),
                "cpu": _num(row["cpu"]),
                "maxcpu": _int(row["maxcpu"]),
                "mem": _num(row["mem"]),
                "maxmem": _int(row["maxmem"]),
                "disk": _num(row["disk"]),
                "maxdisk": _int(row["maxdisk"]),
                "netin": _num(row["netin"]),
                "netout": _num(row["netout"]),
                "diskread": _num(row["diskread"]),
                "diskwrite": _num(row["diskwrite"]),
                "uptime": _num(row["uptime"]),
                "up_ratio": round(_num(row["up_ratio"]) or 0.0, 4),
                "samples": int(row["samples"] or 0),
            }
        )

    ordered = sorted(
        series.values(),
        key=lambda s: (
            s["connection_id"],
            s["node"],
            s["vmid"] if s["vmid"] is not None else 0,
        ),
    )
    truncated = truncated or len(ordered) > max_series

    return {
        "scope": scope,
        "step": step,
        "from": start,
        "to": end,
        "series": ordered[:max_series],
        "truncated": truncated,
        # raw / hourly：让调用方（与界面）知道长区间的点来自聚合层，
        # 精度是小时级，不要把曲线上一个点当成一分钟的读数。
        "source": source,
    }


#: 覆盖区间的缓存时长（秒）。``MIN/MAX(ts)`` 没有可用的 WHERE 条件，是整表扫描；
#: 而它只是用来在界面上显示「历史从什么时候开始」，一分钟内不会有变化。
COVERAGE_TTL = 60.0


async def _coverage_range() -> Tuple[Optional[int], Optional[int]]:
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT MIN(ts) AS earliest, MAX(ts) AS latest FROM metrics_history"
        )
        row = await cursor.fetchone()
    return (
        _int(row["earliest"]) if row else None,
        _int(row["latest"]) if row else None,
    )


async def coverage() -> Dict[str, Any]:
    """历史覆盖情况：最早/最晚采样时间。用于界面提示「历史从什么时候开始」。"""
    earliest, latest = await pvecache.cached(
        "metrics:coverage", COVERAGE_TTL, _coverage_range
    )
    return {
        "enabled": bool(settings.metrics_history_enabled),
        "interval": int(settings.metrics_sample_interval),
        "retention_days": int(settings.metrics_retention_days),
        "rollup_enabled": bool(settings.metrics_rollup_enabled),
        "rollup_retention_days": int(settings.metrics_rollup_retention_days),
        "guest_sample_threshold": int(settings.metrics_guest_sample_threshold),
        "earliest": earliest,
        "latest": latest,
    }


# ---------------------------------------------------------------- 容量预测用
async def capacity_series(start: int, step: int = 3600) -> Dict[str, Any]:
    """集群根分区已用量的历史时间线（容量预测用）。

    每个采样时刻先把各节点的 ``disk`` 求和得到「集群已用量」，再按 ``step``
    分桶取平均 —— 不能直接对整段区间求 SUM，那会把同一时刻的多行累加多次。

    返回 ``{"points": [(ts, used_bytes)], "total": 容量上限}``；
    ``points`` 不足两个点时由调用方回落到 PVE 的 rrddata。
    """
    # 原始层只保留 7 天：更长的回看（容量预测默认看 30 天）必须走小时聚合，
    # 否则曲线上会出现「一半有数据、一半空白」，外推出来的斜率是错的。
    raw_floor = int(time.time()) - int(settings.metrics_retention_days) * 86_400
    hourly = bool(settings.metrics_rollup_enabled) and int(start) < raw_floor
    if hourly and not await _hourly_covered(SCOPE_NODE, int(start), int(time.time())):
        hourly = False

    async with database.connect() as db:
        if hourly:
            sql = (
                "SELECT bucket, AVG(used) AS used, MAX(total) AS total FROM ("
                "  SELECT FLOOR(hour / ?) * ? AS bucket,"
                "         SUM(disk_sum / NULLIF(samples, 0)) AS used,"
                "         SUM(maxdisk) AS total"
                "  FROM metrics_hourly WHERE scope = ? AND hour >= ?"
                "  GROUP BY hour"
                ") AS per_hour GROUP BY bucket ORDER BY bucket"
            )
            cursor = await db.execute(sql, (step, step, SCOPE_NODE, int(start)))
        else:
            sql = (
                "SELECT bucket, AVG(used) AS used, MAX(total) AS total FROM ("
                "  SELECT FLOOR(ts / ?) * ? AS bucket, ts,"
                "         SUM(disk) AS used, SUM(maxdisk) AS total"
                "  FROM metrics_history WHERE scope = ? AND ts >= ?"
                "  GROUP BY ts"
                ") AS per_ts GROUP BY bucket ORDER BY bucket"
            )
            cursor = await db.execute(sql, (step, step, SCOPE_NODE, int(start)))
        rows = await cursor.fetchall()

    points: List[Tuple[int, float]] = []
    total = 0.0
    for row in rows:
        total = max(total, _num(row["total"]) or 0.0)
        points.append((int(row["bucket"]), _num(row["used"]) or 0.0))
    return {"points": points, "total": total}


# ---------------------------------------------------------------- 告警读侧
# 下面两个函数只服务告警巡检：它需要的是「最近一段读数的变化量」，与界面画
# 曲线要的聚合口径不同（曲线要平滑，告警要真实速率），因此不放进 query()。
async def recent_rates(
    since: int,
) -> Dict[Tuple[str, str, int], Dict[str, float]]:
    """最近一次采样区间的网络 / 磁盘速率（**字节/秒**）。

    ``netin`` / ``netout`` / ``diskread`` / ``diskwrite`` 都是累计计数器：
    直接用绝对值没有意义，必须取同一个对象相邻两点做差。计数器回退（机器重启、
    迁移）时差值会变负，这时整段丢弃而不是取绝对值 —— 把重启当成一次巨大的
    IO 尖峰，是这类告警最常见的误报来源。

    返回 ``{(connection, node, vmid): {"net": B/s, "io": B/s}}``。
    不足两个点、或计数器回退的对象不会出现在结果里，调用方按「本轮没有数据」处理。
    """
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT connection_id, node, vmid, ts, netin, netout, diskread, diskwrite"
            "  FROM metrics_history WHERE ts >= ? ORDER BY ts ASC",
            (int(since),),
        )
        rows = await cursor.fetchall()

    out: Dict[Tuple[str, str, int], Dict[str, float]] = {}
    prev: Dict[Tuple[str, str, int], Tuple[int, float, float, float, float]] = {}
    for row in rows:
        key = (
            str(row["connection_id"] or ""),
            str(row["node"] or ""),
            int(row["vmid"] or 0),
        )
        netin = _int(row["netin"])
        netout = _int(row["netout"])
        read = _int(row["diskread"])
        write = _int(row["diskwrite"])
        if None in (netin, netout, read, write):
            continue
        ts = int(row["ts"] or 0)
        last = prev.get(key)
        prev[key] = (ts, float(netin), float(netout), float(read), float(write))
        if last is None:
            continue
        span = ts - last[0]
        if span <= 0:
            continue
        d_net = (netin - last[1]) + (netout - last[2])
        d_io = (read - last[3]) + (write - last[4])
        if d_net < 0 or d_io < 0:
            # 计数器回退：重启 / 迁移，这一段不可用
            continue
        out[key] = {"net": d_net / span, "io": d_io / span}
    return out


async def node_disk_points(
    start: int, step: int = 3600
) -> Dict[Tuple[str, str], List[Tuple[int, float, float]]]:
    """每个节点根分区的 ``(ts, 已用字节, 容量字节)`` 时间线（容量预测用）。

    与 :func:`capacity_series` 的区别：那个把整集群求和（首页要「集群还剩多久」），
    这里按节点分开（告警要指出是哪台机器快满了）。只读原始层：预测窗口默认 7 天，
    正好落在原始层的保留期内，不必再去碰小时聚合。
    """
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT connection_id, node,"
            "       FLOOR(ts / ?) * ? AS bucket,"
            "       AVG(disk) AS used, MAX(maxdisk) AS total"
            "  FROM metrics_history"
            " WHERE scope = ? AND ts >= ?"
            " GROUP BY connection_id, node, bucket"
            " ORDER BY bucket ASC",
            (int(step), int(step), SCOPE_NODE, int(start)),
        )
        rows = await cursor.fetchall()

    out: Dict[Tuple[str, str], List[Tuple[int, float, float]]] = {}
    for row in rows:
        used = _num(row["used"])
        total = _num(row["total"])
        if used is None or not total:
            continue
        key = (str(row["connection_id"] or ""), str(row["node"] or ""))
        out.setdefault(key, []).append((int(row["bucket"]), used, total))
    return out
