"""全平台巡检报告的内存缓存（「端口进程」「安全基线」共用）。

这两页的「全平台总览」不是读一份现成数据，而是**现场巡检**：对每台主机新建
一条 SSH、跑一条合并的探测命令（单条最坏 45 秒超时），一轮下来几秒到几十秒。
而这一页会被反复打开 —— 同一个人来回切页面、几个人同时看、按 F5 刷新、
开两个标签 —— 每次都重跑整轮纯属浪费，于是这里放一层很薄的 TTL 缓存。

三条边界：

1. **key = 功能名 + 可见主机集合**，不是全局，也不是只有一个维度：

   * 功能名（``"ports"`` / ``"baseline"``）分开两份 —— 两个功能共用这一个模块
     的缓存，键里不带功能名就会串号：端口的总览落进基线的键里，基线取
     ``totals['fail']`` 直接 KeyError。
   * 可见主机集合：管理员（``None`` = 不限）与每个普通用户各自一个 key，不会
     把别人那几台主机的报告发出去。空集合（一个都不可见）与 ``None`` 必须
     分开 —— 前者是「什么都没有」，后者是「全部」。
2. **TTL 只有 2 分钟**，比前端的 staleTime（5 分钟）短：前端超过 5 分钟再来问，
   这里基本已经过期、会真扫一轮。缓存要解决的是「同一时刻别重复扫」，
   而不是「拿旧数据糊弄人」；报告本身的采集时间由 ``generated_at`` 如实回给前端。
3. **写操作要清缓存**：改巡检策略、处置 / 撤销、加固之后判定口径已经变了，
   再发旧报告就是自相矛盾。调用方在这些地方显式 :func:`clear`。
4. **「先看个大概」另有通路**：:func:`peek_stale` + :func:`refresh_later`
   允许调用方拿旧值先应答、把真扫放到后台。首页工作台只想知道「有没有不合格
   项」，为它 SSH 每台主机（几秒到几十秒）不值得；报告页仍然走 :func:`get_or_scan`
   等真结果 —— 那边要的是准确数据，不是个概数。

多 worker 部署时每个 worker 各持一份，命中率按 worker 摊薄，但「N 次打开 →
1 次巡检」的收益仍然成立。真要做跨进程共享得落到数据库或 Redis，对一块自建
面板不值当 —— 巡检本身也不适合被缓存太久。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Iterable, Optional, Set, Tuple

from . import i18n, inspection

logger = logging.getLogger(__name__)

# 缓存有效期（秒）。比前端 staleTime 短，理由见模块说明第 2 条。
TTL_SECONDS = 120.0

#: 「先给旧值、后台重扫」这条通路允许的最大陈旧时间（秒）。
#: 报告页现在也走这条路（见 :func:`peek_stale`），而报告页不能拿一份几小时前的
#: 巡检当现状：超过这个年龄就返回 ``None``，让调用方老实等一轮。
STALE_MAX_AGE = 900.0

# key -> (写入时间, 报告)；key -> 正在巡检时用的锁
_cache: Dict[Any, Tuple[float, Any]] = {}
_locks: Dict[Any, asyncio.Lock] = {}
# 后台重扫的任务引用：不留住会被 GC 掉（见 refresh_later）
_tasks: Set[asyncio.Task] = set()
# key -> 上次排后台重扫的时刻：用于给 refresh_later 做按 key 的时间节流
_refresh_marks: Dict[Any, float] = {}


def scope_key(
    namespace: str,
    host_ids: Optional[Iterable[str]],
) -> Tuple[str, Optional[FrozenSet[str]], str]:
    """把「哪个功能 + 可见主机集合 + 请求语言」归一成可哈希的缓存 key。

    三点都不能省：

    * ``namespace``（``"ports"`` / ``"baseline"``）—— 两个功能共用这一份缓存，
      键里不带功能名就会互相串号：端口的总览落进基线的键里，基线取
      ``totals['fail']`` 直接 KeyError，反过来则是把端口数据当体检结果显示出来。
    * ``None``（管理员不限）与空集合（一个都不可见）必须区分：混起来就是越权。
    * 请求语言：报告里的检查项名称 / 结论 / 加固建议都是**在出口按当前语言**
      渲染好的字符串（见 :func:`app.baseline._check`）。不分语言的话，第一个
      用户渲染出的报告会原样发给下一个用另一种语言打开页面的人 —— 表现为
      「框架切了英文，检查项还是中文」，而且刷新也修不好（要等 TTL 过期）。
      分开只是让每份报告各存一份，TTL 只有 2 分钟，代价可以忽略。
    """
    lang = i18n.current_language()
    if host_ids is None:
        return (namespace, None, lang)
    return (namespace, frozenset(str(item) for item in host_ids), lang)


ScopeKey = Tuple[str, Optional[FrozenSet[str]], str]


def _key_matches(key: Any, prefix: str) -> bool:
    """缓存 key 的第一段就是功能名（见 :func:`scope_key`）。"""
    return isinstance(key, tuple) and bool(key) and str(key[0]).startswith(prefix)


def peek(key: ScopeKey) -> Optional[Any]:
    """取未过期的缓存；没有（或已过期）返回 ``None``。"""
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL_SECONDS:
        return hit[1]
    if hit:
        # 过期条目顺手清掉，别让它一直占着内存
        _cache.pop(key, None)
    return None


def store(key: ScopeKey, payload: Any) -> None:
    """记下一轮巡检的结果。"""
    _cache[key] = (time.time(), payload)


def _rename_in(payload: Any, host_id: str, name: str) -> bool:
    """递归找 ``host_id`` 匹配的报告并改 ``name``，返回是否改过。"""
    changed = False
    if isinstance(payload, dict):
        if str(payload.get("host_id") or "") == host_id and payload.get("name") != name:
            payload["name"] = name
            changed = True
        for value in payload.values():
            if _rename_in(value, host_id, name):
                changed = True
    elif isinstance(payload, list):
        for item in payload:
            if _rename_in(item, host_id, name):
                changed = True
    return changed


def rename_host(host_id: str, name: str) -> int:
    """内存缓存里的报告同样原地改名，返回改过的缓存条目数。

    为什么不能 ``clear_memory()``：清掉之后下一次读只能拿落库快照，而某些刚
    扫出来、还没落库的主机只存在于内存里 —— 改名反而会让它从列表上消失一阵。
    原地改名字只影响显示，不碰巡检结论。
    """
    wanted = str(host_id or "")
    new_name = str(name or "").strip()
    if not wanted or not new_name:
        return 0
    changed = 0
    for _, payload in _cache.values():
        if _rename_in(payload, wanted, new_name):
            changed += 1
    return changed


def peek_stale(key: ScopeKey, max_age: float = 0.0) -> Optional[Any]:
    """取**任意**缓存值，包括已经过期的；一条都没有返回 ``None``。

    与 :func:`peek` 的差别就在一个 TTL：调用方要的是「先有个大概、别让人等」，
    而不是准确数据 —— 首页工作台的待办只关心「有没有不合格项」。

    ``max_age`` 给这个「大概」加一条上限（秒），``0`` 表示不限。报告页也走这条
    通路（有旧值先返回、真扫丢给后台），但它不能把几小时前的巡检当作现状：超过
    上限时返回 ``None``，调用方于是老实等一轮，而不是端出一份过时的结论。
    """
    hit = _cache.get(key)
    if not hit:
        return None
    if max_age > 0 and time.time() - hit[0] > max_age:
        return None
    return hit[1]


def refresh_later(
    key: ScopeKey,
    produce: Callable[[], Awaitable[Any]],
    *,
    min_interval: float = TTL_SECONDS,
) -> None:
    """后台重扫一轮：调用方先用旧值应答，这一轮的结果留给下一次请求。

    并发安全与去重交给 :func:`get_or_scan`（锁 + 命中检查）：缓存没过期时它
    **不会**真扫，所以反复调用也不会变成反复巡检。

    再叠一层**按 key 的时间节流**：读接口现在会在「内存未命中、但读到了落库
    快照」时也调用本函数（见 :func:`get_snapshot_or_scan`）。若不节流，页面上
    每个请求都会排一个后台任务 —— 真扫仍然只有一次（有锁），但任务会堆积。
    ``min_interval`` 内同一 key 只排一次。
    """
    now = time.time()
    if now - _refresh_marks.get(key, 0.0) < min_interval:
        return
    _refresh_marks[key] = now

    async def _runner() -> None:
        try:
            await get_or_scan(key, produce)
        except Exception:  # noqa: BLE001 - 后台任务的异常不能冒到事件循环里
            logger.debug("后台巡检失败（key=%s）", key, exc_info=True)

    task = asyncio.create_task(_runner())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def get_or_scan(
    key: ScopeKey,
    produce: Callable[[], Awaitable[Any]],
) -> Tuple[Any, bool]:
    """命中缓存就直接返回 ``(报告, True)``；否则真扫一轮再返回 ``(报告, False)``。

    同一 key 上并发时只允许一轮巡检：后来的请求等这把锁，拿到锁后先再瞄一眼
    缓存（等锁期间先到的那位可能已经扫完了）。两个人同时打开这一页，不该让
    每台主机各开两条 SSH。
    """
    hit = peek(key)
    if hit is not None:
        return hit, True

    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()

    async with lock:
        hit = peek(key)
        if hit is not None:
            return hit, True
        payload = await produce()
        store(key, payload)
        return payload, False


async def get_snapshot_or_scan(
    key: ScopeKey,
    namespace: str,
    host_ids: Optional[Iterable[str]],
    produce: Callable[[], Awaitable[Any]],
) -> Tuple[Any, bool]:
    """读路径三级回落：内存 → 落库快照 → 现场真扫。

    与 :func:`get_or_scan` 的区别只有一处：内存未命中时**先读 MySQL 快照**
    （由后台作业预热 / 上次真扫写入），命中就直接返回、并把真扫丢到后台刷新。
    这样面板重启、缓存过期、首次打开都只是「读一次快照」，不再现场 SSH。

    ``produce`` 必须是「真扫 + 落库 + 聚合」的组合（见
    :func:`app.inspection.scan_fleet`）—— 否则真扫结果不会进快照，下一次又得扫。

    快照命中时**不写内存缓存**：内存只承载「本轮真扫的结果」（TTL 2 分钟），
    DB 快照每次现查（只有几行 JSON，很便宜）。这样后台的 ``refresh_later``
    才能正常生效（否则会被刚写入的内存条目顶回去、永不真扫）。

    快照只有在**覆盖当前全部可见目标主机**时才算命中：单机详情刷新只会写入
    这一台的一行快照，若仅凭「有一条快照」就聚合返回，总览会只剩这一台主机，
    其余主机要等后台真扫完并强制刷新页面才回来（见 :func:`invalidate_host`）。
    快照不完整时直接走 ``produce`` 真扫一轮，宁可多等几秒也不端出残缺总览。
    """
    hit = peek(key)
    if hit is not None:
        return hit, True

    reports = await inspection.load_reports(
        namespace, host_ids, lang=i18n.current_language()
    )
    if reports:
        expected = await inspection.expected_host_ids(namespace, host_ids)
        loaded = {str(report.get("host_id") or "") for report in reports}
        if expected and expected <= loaded:
            # 只保留本轮真正的巡检目标（禁用 / 已删主机的残留快照不混进总览）
            scoped = [
                report
                for report in reports
                if str(report.get("host_id") or "") in expected
            ]
            payload = inspection.aggregate_reports(namespace, scoped)
            refresh_later(key, produce)
            return payload, True
        logger.info(
            "巡检快照不完整（%s：期望 %d 台，已有 %d 台），回落现场巡检",
            namespace,
            len(expected),
            len(expected & loaded),
        )

    payload = await produce()
    store(key, payload)
    return payload, False


def clear_namespace(prefix: str) -> None:
    """按**功能名前缀**清内存缓存（不碰落库快照）。

    :func:`clear` 是全清（连快照一起），适合「端口 / 基线」这种口径整体失效的
    场景。SSH 安全页只是多挂了一份只读汇总缓存，它的策略 / 主机变更没必要把
    端口与基线的快照一起清掉 —— 那会让对方下一次打开重扫一轮。

    前缀匹配让 ``"ssh"`` 能一次清掉 ``"ssh-log:24"`` / ``"ssh-fleet:0"`` 这些
    带参数后缀的键。
    """
    for key in [item for item in _cache if _key_matches(item, prefix)]:
        _cache.pop(key, None)
    for key in [item for item in _locks if _key_matches(item, prefix)]:
        _locks.pop(key, None)
    for key in [item for item in _refresh_marks if _key_matches(item, prefix)]:
        _refresh_marks.pop(key, None)


def clear_memory() -> None:
    """只清内存缓存，**不碰**落库快照。

    用于「某一台主机被移除」这类局部变更：落库快照按 ``host_id`` 精确删
    （见 :func:`app.inspection.purge_host`），但内存缓存的 key 是「功能名 +
    可见主机集合 + 语言」，没法按主机剔除，只能整片丢掉内存 —— 别的机器的
    落库快照因此得以保留，下一次打开不必全场重扫一轮。
    """
    _cache.clear()
    _locks.clear()
    _refresh_marks.clear()


async def clear() -> None:
    """清空缓存：策略 / 处置 / 加固变了之后，旧报告的判定口径已经不对了。

    内存与**落库快照**一起清：只清内存的话，下一次读会命中 DB 里的旧快照、
    把已经失效的结论又端出来。清干净后下一次读会真扫一轮（与改造前一致）。
    """
    _cache.clear()
    _locks.clear()
    _refresh_marks.clear()
    await inspection.purge_snapshots()


async def invalidate_host(host_id: str, namespace: Optional[str] = None) -> None:
    """只让**一台主机**的巡检报告失效（加固 / 结束进程这类单机变更）。

    内存缓存整片丢掉（key 带可见主机集合，没法按主机剔），落库快照只删这台
    （``namespace`` 为空则删它的所有功能快照），其他主机的快照得以保留。

    为什么不能用 :func:`clear`：全量清空后，页面并发的单机详情刷新会把其中一台
    的新快照写回表里；总览接口若把这「仅一条」当作整轮结果聚合，就会只剩这一台
    主机，其余主机要等后台真扫完成并强制刷新页面才出现。精确失效配合
    :func:`get_snapshot_or_scan` 的完整性校验，两侧都不再端出残缺总览。
    """
    clear_memory()
    await inspection.purge_host(host_id, namespace)
