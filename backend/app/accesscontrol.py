"""面板准入白名单 / 黑名单（PANEL_ALLOW_CIDRS + PANEL_DENY_CIDRS + 管理界面）。

为什么需要它
------------
面板是 PVE 的全权管理入口：拿到一个面板账号，就等于拿到集群里所有虚拟机
的 root 控制台。面板通常又要对公网提供访问，于是它必须按互联网资产的标准
收敛来源：

* 首选把入口放在 VPN / 零信任网关之后；
* 第二节是**来源白名单**：只允许办公网 / 跳板机 / 固定公网 IP 访问，
  其余来源连登录页、接口文档、VNC WebSocket 都看不到，且拒绝时**不返回
  任何响应内容**（HTTP 444 空响应并断开连接，WebSocket 直接关闭），避免被
  扫描器探测和指纹识别；
* **来源黑名单**用于追加封禁：无论白名单是否启用、是否命中，黑名单里的来源
  一律拒绝（白名单没开时也能单独用黑名单挡掉扫描器 / 攻击源）。黑名单优先级
  高于白名单；本机回环是唯一例外（见下）。

配置来源（优先级从高到低）
--------------------------
1. **管理界面**（超级管理员在「设置 → 公网暴露加固」维护）：存 ``settings``
   表键 ``panel.allowlist``，值是一小段 JSON：

       {"enabled": true, "entries": ["203.0.113.10", "10.8.0.0/24"],
        "deny_entries": ["198.51.100.66", "192.0.2.0/24"]}

   保存后所有 worker 在缓存 TTL 内生效；``enabled=false`` 表示显式关闭白名单
   （此时不再回落到环境变量）；``deny_entries`` 与总开关无关，始终生效。
2. **配置文件**：``PANEL_ALLOW_CIDRS`` / ``PANEL_DENY_CIDRS``（逗号分隔，也
   接受分号）。管理界面没保存过配置时以它为准；两项都为空 = 不限制来源。

单个地址（``203.0.113.10``）、CIDR 网段（``10.8.0.0/24``，允许写
``10.0.0.5/24`` 按 ``10.0.0.0/24`` 处理）与起止地址区间
（``192.168.1.10-192.168.1.50``）都支持，IPv4 / IPv6 均可。

实现取舍
--------
* **留空 = 关闭**。让存量部署升级后行为不变；是否启用由运维显式决定。
* 本机回环永远放行：反代、健康检查、容器里的 sidecar 都从 127.0.0.1 来，
  一刀切会把它们一起挡掉；而能连到回环的攻击者已经在主机内，白名单不再是
  主要边界。
* 解析失败时**失败关闭**：配置文件里写错的条目记录 warning 后忽略（其余合法
  项仍生效，非法项不会放开访问）；管理界面保存时直接 400 拒绝，且拒绝保存
  会把当前管理员锁在门外的配置。
* 只认「可信反代」传来的 X-Forwarded-For（见 security.client_ip_from_scope）。
  直接暴露公网时，客户端自己填的头不参与判断 —— 否则白名单形同虚设。
* 每个请求都要判定来源，不能在请求路径上查库。生效配置放在进程内缓存：
  启动时加载一次、保存时立刻更新，其它 worker 最多滞后一个 TTL（5 秒）。
  缓存尚未加载时（测试 / 无 lifespan）回落到环境变量，不触发数据库查询。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from ipaddress import ip_address, ip_network, summarize_address_range
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config import settings

logger = logging.getLogger(__name__)

#: settings 表里的键名（管理界面保存的在线配置：白名单 + 黑名单）
KEY = "panel.allowlist"

#: 生效快照的缓存时长（秒）。保存时立即刷新本进程，其它 worker 最多滞后这么久。
CACHE_TTL = 5.0

#: 管理界面允许的最大条目数与单条长度：防止把 settings 表撑爆。
MAX_ENTRIES = 200
MAX_ENTRY_LEN = 64

#: 最近被拒绝来源的保留条数与内存上限。跨 worker 不一致可接受（各自保留自己
#: 看到的拒绝记录，界面显示任意一份即可），不需要落库。
RECENT_DENIED_MAX = 20
_RECENT_DENIED: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_RECENT_DENIED_LOCK = threading.Lock()

#: 生效快照：``None`` 表示尚未从数据库加载（此时回落到环境变量，不查库）
_cache: Optional[Dict[str, Any]] = None
_cache_at = 0.0


# ------------------------------------------------------------------ 解析
def _split_raw(raw: str) -> List[str]:
    """把环境变量里的逗号 / 分号分隔串拆成条目列表。"""
    return [
        piece.strip()
        for piece in (raw or "").replace(";", ",").split(",")
        if piece.strip()
    ]


def _parse_entry(item: str) -> Tuple[str, Tuple[Any, ...]]:
    """解析单条配置，返回 ``(规范化文本, 网络元组)``；非法时抛 ``ValueError``。

    支持三种写法：

    * 单个 IP（``203.0.113.10``）；
    * CIDR 网段（``10.8.0.0/24``；``10.0.0.5/24`` 按 ``10.0.0.0/24`` 处理，
      运维常把「某个地址所在的网段」直接抄进来）；
    * 起止地址区间（``192.168.1.10-192.168.1.50``）。
    """
    text = (item or "").strip()
    if not text:
        raise ValueError("empty")
    if len(text) > MAX_ENTRY_LEN:
        raise ValueError("too long")
    if "-" in text and "/" not in text:
        left, _, right = text.partition("-")
        start = ip_address(left.strip())
        end = ip_address(right.strip())
        if start.version != end.version:
            raise ValueError("mixed address family")
        if int(start) > int(end):
            raise ValueError("range start after end")
        networks = tuple(ip_network(net) for net in summarize_address_range(start, end))
        return f"{start}-{end}", networks
    if "/" in text:
        net = ip_network(text, strict=False)
        return str(net), (net,)
    addr = ip_address(text)
    return str(addr), (ip_network(addr),)


def _compile_entries(entries: Iterable[str]) -> Tuple[List[str], Tuple[Any, ...], List[str]]:
    """编译条目列表，返回 ``(规范化条目, 网络元组, 非法条目)``；自动去重。"""
    canonical: List[str] = []
    networks: List[Any] = []
    invalid: List[str] = []
    for item in entries:
        try:
            norm, nets = _parse_entry(item)
        except ValueError:
            invalid.append(str(item))
            continue
        if norm in canonical:
            continue
        canonical.append(norm)
        networks.extend(nets)
    return canonical, tuple(networks), invalid


def _compile_env_named(
    raw: str, var_name: str
) -> Tuple[Tuple[str, ...], Tuple[Any, ...], Tuple[str, ...]]:
    """解析环境变量配置；非法项告警后忽略。按原始字符串做 lru 缓存的公共实现。"""
    for piece in _split_raw(raw):
        try:
            _parse_entry(piece)
        except ValueError:
            logger.warning(
                "%s 中的 %r 不是合法的 IP / CIDR / IP 段，已忽略；"
                "其余合法项仍然生效（非法项不会放开访问）。",
                var_name,
                piece,
            )
    canonical, networks, invalid = _compile_entries(_split_raw(raw))
    return tuple(canonical), networks, tuple(invalid)


@lru_cache(maxsize=8)
def _compile_env(raw: str) -> Tuple[Tuple[str, ...], Tuple[Any, ...], Tuple[str, ...]]:
    """解析 ``PANEL_ALLOW_CIDRS``；按原始字符串缓存，非法项告警后忽略。

    用 ``lru_cache`` 按原始字符串缓存：环境变量在进程生命周期内不变，解析只
    发生一次；测试里改配置也能因为 key 变化而重新解析。
    """
    return _compile_env_named(raw, "PANEL_ALLOW_CIDRS")


@lru_cache(maxsize=8)
def _compile_env_deny(raw: str) -> Tuple[Tuple[str, ...], Tuple[Any, ...], Tuple[str, ...]]:
    """解析 ``PANEL_DENY_CIDRS``（缓存策略同 ``_compile_env``）。"""
    return _compile_env_named(raw, "PANEL_DENY_CIDRS")


def normalize_entries(entries: Iterable[str], label: str = "白名单") -> List[str]:
    """校验并规范化管理界面提交的条目；有非法项时抛 ``ValueError``。

    与配置文件不同：界面提交的错误必须当场拒绝，不能悄悄保存一份「看起来配了
    其实少了几条」的名单。超长 / 空项也在这里拦掉。
    """
    cleaned = [str(item).strip() for item in (entries or []) if str(item).strip()]
    if len(cleaned) > MAX_ENTRIES:
        raise ValueError(f"{label}最多 {MAX_ENTRIES} 条（当前 {len(cleaned)} 条）")
    canonical, _networks, invalid = _compile_entries(cleaned)
    if invalid:
        raise ValueError(
            "以下条目不是合法的 IP / CIDR / IP 段：" + "、".join(invalid[:20])
        )
    return canonical


def normalize_ip(value: str) -> str:
    """把来源地址归一成可比较的形态。

    * IPv4-mapped IPv6（``::ffff:1.2.3.4``，双栈监听时很常见）折回 IPv4；
    * 其他原样返回；解析失败返回空串（调用方按拒绝处理）。
    """
    text = (value or "").strip().strip("[]")
    if not text:
        return ""
    try:
        addr = ip_address(text)
    except ValueError:
        return ""
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _match(addr_text: str, networks: Tuple[Any, ...]) -> bool:
    try:
        addr = ip_address(addr_text)
    except ValueError:
        return False
    return any(net.version == addr.version and addr in net for net in networks)


# ------------------------------------------------------------------ 快照
def _env_snapshot_parts() -> Dict[str, Any]:
    raw = settings.panel_allow_cidrs or ""
    entries, networks, invalid = _compile_env(raw)
    deny_raw = getattr(settings, "panel_deny_cidrs", "") or ""
    deny_entries, deny_networks, deny_invalid = _compile_env_deny(deny_raw)
    return {
        "env_raw_set": bool(raw.strip()),
        "env_entries": list(entries),
        "env_networks": networks,
        "env_invalid": list(invalid),
        "env_deny_raw_set": bool(deny_raw.strip()),
        "env_deny_entries": list(deny_entries),
        "env_deny_networks": deny_networks,
        "env_deny_invalid": list(deny_invalid),
    }


def _snapshot_from_raw(raw: Optional[str]) -> Dict[str, Any]:
    """由数据库原始值（``None`` = 没有在线配置）构造生效快照。"""
    snap: Dict[str, Any] = _env_snapshot_parts()
    has_db = raw is not None
    db_enabled = False
    db_entries: List[str] = []
    db_networks: Tuple[Any, ...] = ()
    db_invalid: List[str] = []
    db_deny_entries: List[str] = []
    db_deny_networks: Tuple[Any, ...] = ()
    db_deny_invalid: List[str] = []

    if has_db:
        text = str(raw or "").strip()
        data: Any = None
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = None
        if isinstance(data, dict):
            db_enabled = bool(data.get("enabled"))
            raw_entries = data.get("entries")
            if isinstance(raw_entries, list):
                cleaned = [
                    str(item).strip()
                    for item in raw_entries
                    if isinstance(item, str) and str(item).strip()
                ]
                db_entries, db_networks, db_invalid = _compile_entries(cleaned)
            raw_deny = data.get("deny_entries")
            if isinstance(raw_deny, list):
                cleaned_deny = [
                    str(item).strip()
                    for item in raw_deny
                    if isinstance(item, str) and str(item).strip()
                ]
                db_deny_entries, db_deny_networks, db_deny_invalid = _compile_entries(
                    cleaned_deny
                )
        else:
            # 手工改坏的 JSON 不能悄悄退化成「允许所有人」：失败关闭，只留回环。
            logger.warning(
                "settings 中的 %s 不是合法 JSON，已按「仅允许本机回环」处理", KEY
            )
            db_enabled = True

    snap.update(
        {
            "has_db": has_db,
            "db_enabled": db_enabled,
            "db_entries": db_entries,
            "db_invalid": db_invalid,
            "db_deny_entries": db_deny_entries,
            "db_deny_invalid": db_deny_invalid,
        }
    )

    if has_db:
        snap.update(
            {
                "source": "db",
                "enabled": db_enabled,
                "entries": list(db_entries),
                "networks": db_networks,
                "invalid": list(db_invalid),
                # 黑名单总开关不单独设：在线配置里的黑名单始终生效
                "deny_enabled": bool(db_deny_entries or db_deny_invalid),
                "deny_entries": list(db_deny_entries),
                "deny_networks": db_deny_networks,
                "deny_invalid": list(db_deny_invalid),
            }
        )
    elif snap["env_raw_set"] or snap["env_deny_raw_set"]:
        snap.update(
            {
                "source": "env",
                "enabled": bool(snap["env_raw_set"]),
                "entries": list(snap["env_entries"]) if snap["env_raw_set"] else [],
                "networks": snap["env_networks"] if snap["env_raw_set"] else (),
                "invalid": list(snap["env_invalid"]) if snap["env_raw_set"] else [],
                "deny_enabled": bool(snap["env_deny_raw_set"]),
                "deny_entries": list(snap["env_deny_entries"]),
                "deny_networks": snap["env_deny_networks"],
                "deny_invalid": list(snap["env_deny_invalid"]),
            }
        )
    else:
        snap.update(
            {
                "source": "none",
                "enabled": False,
                "entries": [],
                "networks": (),
                "invalid": [],
                "deny_enabled": False,
                "deny_entries": [],
                "deny_networks": (),
                "deny_invalid": [],
            }
        )
    return snap


def _env_only_snapshot() -> Dict[str, Any]:
    """只按环境变量构造快照（不碰缓存、不查库）。"""
    return _snapshot_from_raw(None)


async def refresh_cache() -> Dict[str, Any]:
    """从数据库重新加载在线配置并刷新进程缓存（启动 / 保存后 / TTL 到期时）。"""
    global _cache, _cache_at
    raw: Optional[str] = None
    try:
        from . import store

        raw = await store.get_setting(KEY)
    except Exception:  # noqa: BLE001 - 读不到库不该让面板失去访问控制能力
        logger.warning("读取面板准入白名单失败，沿用现有配置", exc_info=True)
        if _cache is not None:
            return _cache
        snap = _env_only_snapshot()
        _cache = snap
        _cache_at = time.time()
        return snap
    snap = _snapshot_from_raw(raw)
    _cache = snap
    _cache_at = time.time()
    return snap


async def current_state(force: bool = False) -> Dict[str, Any]:
    """中间件与状态接口用的生效快照。

    * 缓存新鲜 → 直接返回（请求路径上零数据库开销）；
    * 缓存已过期 → 重新读库（每个 worker 最多每 TTL 一次）；
    * 缓存从未加载（lifespan 未跑 / 测试）→ 只按环境变量计算，**不查库**，
      避免健康检查等匿名请求被挂上一次数据库访问。
    """
    global _cache, _cache_at
    now = time.time()
    if not force:
        if _cache is not None:
            if now - _cache_at < CACHE_TTL:
                return _cache
            return await refresh_cache()
        return _env_only_snapshot()
    return await refresh_cache()


def cached_state() -> Dict[str, Any]:
    """同步读取当前生效快照（未加载时回落到环境变量）。"""
    if _cache is not None:
        return _cache
    return _env_only_snapshot()


# ------------------------------------------------------------ 判定 / 状态
def allowed_in_state(value: str, state: Dict[str, Any]) -> bool:
    """按给定快照判定来源是否允许访问。

    判定顺序固定为：

    1. 来源地址无法解析 → 拒绝；
    2. 本机回环 → 始终放行（反代 / 健康检查从回环来，黑名单也不拦它）；
    3. **黑名单**里命中 → 拒绝（优先于白名单，白名单未启用时也生效）；
    4. 白名单未启用 → 放行；
    5. 命中白名单网段 → 放行，否则拒绝。

    回环放在黑名单之前：把 127.0.0.1 写进黑名单通常是误操作，真让它生效会
    连反代一起挡掉，面板彻底失联。
    """
    ip = normalize_ip(value)
    if not ip:
        return False
    try:
        addr = ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    deny_networks = state.get("deny_networks") or ()
    if deny_networks and _match(ip, deny_networks):
        return False
    if not state.get("enabled"):
        return True
    networks = state.get("networks") or ()
    return _match(ip, networks)


def is_allowed(value: str) -> bool:
    """该来源是否允许访问面板（按当前缓存 / 环境变量）。"""
    return allowed_in_state(value, cached_state())


def is_denied(value: str) -> bool:
    """该来源是否命中黑名单（回环不算命中）。"""
    state = cached_state()
    ip = normalize_ip(value)
    if not ip:
        return False
    try:
        addr = ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback:
        return False
    return bool(state.get("deny_networks")) and _match(
        ip, state.get("deny_networks") or ()
    )


def configured() -> bool:
    """是否启用了准入白名单。"""
    return bool(cached_state().get("enabled"))


def deny_configured() -> bool:
    """是否配置了来源黑名单（在线或环境变量）。"""
    return bool(cached_state().get("deny_enabled"))


def allowed_networks() -> List[str]:
    """当前生效的合法白名单条目（启动日志 / 只读状态接口用）。"""
    return list(cached_state().get("entries") or [])


def denied_networks() -> List[str]:
    """当前生效的合法黑名单条目。"""
    return list(cached_state().get("deny_entries") or [])


def has_invalid_entries() -> bool:
    """当前生效的白名单配置里是否存在被忽略的非法条目（用于启动告警）。"""
    return bool(cached_state().get("invalid"))


def has_invalid_deny_entries() -> bool:
    """当前生效的黑名单配置里是否存在被忽略的非法条目。"""
    return bool(cached_state().get("deny_invalid"))


def preview_state(
    enabled: bool, entries: List[str], deny_entries: Optional[List[str]] = None
) -> Dict[str, Any]:
    """不落库地预览保存后的快照（用于锁死前校验）。"""
    canonical = normalize_entries(entries, "白名单")
    canonical_deny = normalize_entries(deny_entries or [], "黑名单")
    payload = json.dumps(
        {
            "enabled": bool(enabled),
            "entries": canonical,
            "deny_entries": canonical_deny,
        },
        ensure_ascii=False,
    )
    return _snapshot_from_raw(payload)


async def save(
    enabled: bool,
    entries: Iterable[str],
    deny_entries: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """保存管理界面配置（白名单 + 黑名单）到 settings 表并刷新本进程缓存。"""
    global _cache, _cache_at
    canonical = normalize_entries(entries, "白名单")
    canonical_deny = normalize_entries(deny_entries or [], "黑名单")
    payload = {
        "enabled": bool(enabled),
        "entries": canonical,
        "deny_entries": canonical_deny,
    }
    text = json.dumps(payload, ensure_ascii=False)
    from . import store

    await store.set_setting(KEY, text)
    snap = _snapshot_from_raw(text)
    _cache = snap
    _cache_at = time.time()
    return snap


async def clear() -> Dict[str, Any]:
    """删除在线配置，回落到配置文件（``PANEL_ALLOW_CIDRS`` / ``PANEL_DENY_CIDRS``）。"""
    global _cache, _cache_at
    from . import store

    await store.delete_setting(KEY)
    snap = _env_only_snapshot()
    _cache = snap
    _cache_at = time.time()
    return snap


def reset_cache() -> None:
    """丢掉进程缓存（测试与「刚保存完要立刻复核」的场景用）。"""
    global _cache, _cache_at
    _cache = None
    _cache_at = 0.0


def record_denied(ip: str, path: str = "", scope_type: str = "http",
                  reason: str = "allow") -> None:
    """记下一个被拒绝的来源（进程内，按 IP 去重，保留最近 ``RECENT_DENIED_MAX`` 条）。

    中间件在拒绝请求时调用。这只是给管理员的「误拦排查」视图：同一 IP 反复
    探测只更新最近时间与计数，不会把列表刷满；路径 / 协议只保留最近一次，
    不存请求体、不存 UA 等可能含敏感信息的内容。
    """
    normalized = normalize_ip(ip)
    if not normalized:
        return
    now = time.time()
    with _RECENT_DENIED_LOCK:
        entry = _RECENT_DENIED.get(normalized)
        if entry is None:
            _RECENT_DENIED[normalized] = {
                "ip": normalized,
                "first_at": now,
                "last_at": now,
                "count": 1,
                "path": (path or "")[:200],
                "scope": scope_type,
                "reason": "deny" if reason == "deny" else "allow",
            }
        else:
            entry["last_at"] = now
            entry["count"] = int(entry.get("count", 0)) + 1
            entry["path"] = (path or entry.get("path") or "")[:200]
            entry["scope"] = scope_type or entry.get("scope") or "http"
            entry["reason"] = "deny" if reason == "deny" else "allow"
            _RECENT_DENIED.move_to_end(normalized)
        while len(_RECENT_DENIED) > RECENT_DENIED_MAX:
            _RECENT_DENIED.popitem(last=False)


def recent_denied(limit: int = RECENT_DENIED_MAX) -> List[Dict[str, Any]]:
    """最近被拒绝的来源（按最近一次被拒时间倒序），全部字段可 JSON 序列化。"""
    with _RECENT_DENIED_LOCK:
        items = list(_RECENT_DENIED.values())
    items.sort(key=lambda item: float(item.get("last_at") or 0), reverse=True)
    return [dict(item) for item in items[: max(0, int(limit))]]


def clear_recent_denied() -> None:
    """清空拒绝记录（管理员手动清空 / 测试用）。"""
    with _RECENT_DENIED_LOCK:
        _RECENT_DENIED.clear()


def public_state(state: Dict[str, Any], current_ip: str = "") -> Dict[str, Any]:
    """给管理界面的状态视图（不含网络对象，全部可 JSON 序列化）。"""
    return {
        "enabled": bool(state.get("enabled")),
        "source": str(state.get("source") or "none"),
        "entries": list(state.get("entries") or []),
        "invalid": list(state.get("invalid") or []),
        "deny_enabled": bool(state.get("deny_enabled")),
        "deny_entries": list(state.get("deny_entries") or []),
        "deny_invalid": list(state.get("deny_invalid") or []),
        "has_db": bool(state.get("has_db")),
        "db_enabled": bool(state.get("db_enabled")),
        "db_entries": list(state.get("db_entries") or []),
        "db_deny_entries": list(state.get("db_deny_entries") or []),
        "env_entries": list(state.get("env_entries") or []),
        "env_deny_entries": list(state.get("env_deny_entries") or []),
        "env_invalid": bool(state.get("env_invalid")),
        "env_deny_invalid": bool(state.get("env_deny_raw_set") and state.get("env_deny_invalid")),
        "current_ip": current_ip,
        "max_entries": MAX_ENTRIES,
        "recent_denied": recent_denied(),
    }


def startup_hint() -> str:
    """启动日志一句话：白名单 / 黑名单是否生效、来源与包含哪些条目。"""
    state = cached_state()
    parts: List[str] = []
    if state.get("enabled"):
        entries = state.get("entries") or []
        source = "管理界面" if state.get("source") == "db" else "PANEL_ALLOW_CIDRS"
        if entries:
            parts.append(
                f"面板准入白名单已启用（来源：{source}）：{', '.join(entries)}"
            )
        else:
            parts.append(
                f"面板准入白名单已启用（来源：{source}），但没有合法条目：仅本机回环可访问。"
            )
    else:
        parts.append(
            "面板准入白名单未启用（管理界面未配置且 PANEL_ALLOW_CIDRS 为空）："
            "任何来源都能访问面板。公网部署请收敛到跳板机 / 固定 IP，"
            "并启用 TOTP_REQUIRED_ROLES=admin。"
        )
    deny_entries = state.get("deny_entries") or []
    if deny_entries:
        deny_source = (
            "管理界面" if state.get("source") == "db" else "PANEL_DENY_CIDRS"
        )
        parts.append(
            f"来源黑名单已生效（来源：{deny_source}）：{', '.join(deny_entries)}"
        )
    return " ".join(parts)
