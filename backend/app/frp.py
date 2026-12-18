"""内网穿透（frp 客户端）管理：配置、进程启停、状态与日志。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import frpguard, ownership, store, tenants
from .config import DATA_DIR

logger = logging.getLogger(__name__)

SETTING_KEY = "frp_config"
# 「进程停了自动拉起」开关。与配置分开存：配置是「连去哪」，这是「要不要一直跑」。
AUTOSTART_KEY = "frp_auto_restart"

# 连续拉起失败时的退避间隔（秒）。配置填错 / 服务端不通时不退避的话，
# 每 60 秒拉一次又崩一次，日志会被刷爆、真正的报错反而被淹掉。
_RETRY_DELAYS = [60.0, 120.0, 300.0, 600.0, 900.0]

#: 每次拉起进程前写进日志的分隔行前缀（``=== 启动 2026-... ===``）。
#: 日志是追加写的，「这次启动之后发生了什么」全靠它划界 —— 见 log_summary()。
_START_MARKER = '=== 启动 '

# 逐台的失败计数与退避截止时间。
#
# 用「按服务端分开」的一对字典而不是全局一个计数：一台连不上 frps 进入 15 分钟
# 退避后，如果共用同一个截止时间，另一台本来正常的服务端也会被一起拦住，
# 明明该拉起的却一直不拉起 —— 界面上就是「一台在跑、另一台怎么点都不起来」。
_failures_by_server: Dict[str, int] = {}
_next_attempt_by_server: Dict[str, float] = {}

DEFAULT_CONFIG: Dict[str, Any] = {
    "server_addr": "",
    "server_port": 7000,
    "token": "",
    "proxies": [],
}

# frp 代理名只认字母 / 数字 / 下划线 / 短横线（见 _owner_slug）
_PROXY_NAME_BAD = re.compile(r"[^A-Za-z0-9_-]+")

BIN_DIR = DATA_DIR / "frp"
# ``default`` 这台沿用旧目录：升级后原来在跑的 frpc 不用挪配置 / 日志就能继续跑。
CONFIG_PATH = BIN_DIR / "frpc.toml"
LOG_PATH = BIN_DIR / "frpc.log"
PID_PATH = BIN_DIR / "frpc.pid"

FRP_VERSION = "0.72.0"
DOWNLOAD_URL = (
    "https://github.com/fatedier/frp/releases/download/"
    f"v{FRP_VERSION}/frp_{FRP_VERSION}_linux_amd64.tar.gz"
)

# 每台服务端各自一个 frpc 子进程（frpc 一次只能连一台 frps）。
_processes: Dict[str, subprocess.Popen] = {}

# 每台服务端一把锁，串行化「判断在不在跑 → 停 → 写配置 → Popen → 写 pid」。
#
# 没有它就会出现重复进程：``start`` 会被三个入口并发调用（HTTP 处理、看护作业、
# 规则变更后的 ``restart_if_running``），而它内部要 sleep 1.5 秒探活 —— 这期间
# 第二个调用已经通过 ``is_running`` 判定「没在跑」（pid 文件还没写），于是再
# Popen 一份。多份 frpc 连同一个 frps 会互相抢同名代理，日志刷满
# ``proxy already exists``，而真正生效的只有先连上的那一个。
#
# 用 RLock 而不是 Lock：``start`` 内部会调 ``stop``，同一线程要能重入。
_locks: Dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(server_id: str) -> threading.RLock:
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    with _locks_guard:
        lock = _locks.get(sid)
        if lock is None:
            lock = threading.RLock()
            _locks[sid] = lock
        return lock


def _server_paths(server_id: str) -> Tuple[Path, Path, Path]:
    """一台服务端的 ``(配置, 日志, PID)`` 路径。

    默认服务端仍用 ``data/frp/frpc.*``（与升级前一致）；其余各占一个子目录，
    互不覆盖 —— 否则第二台一连上就会把第一台的配置和日志一起顶掉。
    """
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    if sid == DEFAULT_SERVER_ID:
        return CONFIG_PATH, LOG_PATH, PID_PATH
    folder = BIN_DIR / "servers" / sid
    return folder / "frpc.toml", folder / "frpc.log", folder / "frpc.pid"


def _port(value: Any, default: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return num if 1 <= num <= 65535 else default


def _optional_port(value: Any) -> int:
    """可选端口：空 / 非法 / 0 一律按「未记录」存 0（仅登记规则用）。"""
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if 1 <= num <= 65535 else 0


def _vhost_port(value: Any) -> int:
    """frps 的 HTTP(S) 虚拟主机端口：0 表示未启用 / 未配置。"""
    if value in (None, ""):
        return 0
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if 0 <= num <= 65535 else 0


def normalise_rule_mode(raw: Any) -> str:
    """规则模式：``takeover``（面板 frpc 接管，默认）或 ``record``（仅登记）。"""
    return "record" if str(raw or "").strip().lower() == "record" else "takeover"


def _normalise_proxy(raw: Any) -> Dict[str, Any]:
    item = raw if isinstance(raw, dict) else {}
    name = str(item.get('name') or 'proxy').strip().replace(' ', '_')
    return {
        'name': name or 'proxy',
        'type': 'tcp',
        'local_ip': str(item.get('local_ip') or '127.0.0.1').strip(),
        'local_port': _port(item.get('local_port'), 80),
        'remote_port': _port(item.get('remote_port'), 10000),
    }


def normalise(raw: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    cfg['server_addr'] = str(raw.get('server_addr') or '').strip()
    cfg['server_port'] = _port(raw.get('server_port'), 7000)
    cfg['token'] = str(raw.get('token') or '')
    proxies = raw.get('proxies')
    cfg['proxies'] = [_normalise_proxy(p) for p in proxies] if isinstance(proxies, list) else []
    return cfg


def render_toml(cfg: Dict[str, Any], log_path: Optional[str] = None) -> str:
    """把面板配置渲染成 frpc.toml。

    ``log_path`` 每台服务端各不相同（一个进程一份日志）；不传时沿用旧的
    全局日志路径，兼容旧调用方与测试。
    """
    lines: List[str] = [
        'serverAddr = ' + json.dumps(cfg['server_addr']),
        'serverPort = ' + str(cfg['server_port']),
        'auth.method = "token"',
        'auth.token = ' + json.dumps(cfg['token']),
        'log.level = "info"',
        'log.to = ' + json.dumps(str(log_path or LOG_PATH)),
        'log.maxDays = 3',
    ]
    for item in cfg['proxies']:
        lines.extend([
            '',
            '[[proxies]]',
            'name = ' + json.dumps(item['name']),
            'type = ' + json.dumps(item['type']),
            'localIP = ' + json.dumps(item['local_ip']),
            'localPort = ' + str(item['local_port']),
        ])
        if str(item.get('type') or '').lower() in ('http', 'https'):
            domains = item.get('custom_domains') or []
            if domains:
                lines.append(
                    'customDomains = ' + json.dumps(domains, ensure_ascii=False)
                )
            elif item.get('subdomain'):
                lines.append('subdomain = ' + json.dumps(item['subdomain']))
        else:
            lines.append('remotePort = ' + str(item['remote_port']))
    return chr(10).join(lines) + chr(10)


# ---------------------------------------------------------------------------
# 服务端配置与穿透规则分离
#
# 服务端（server_addr / server_port / token、启停与安装）属于基础设施，
# 只有管理员能改；穿透规则则是「每个人把自己的服务暴露出去」，按用户隔离。
# 但 frpc 只有一个进程、一份配置文件，所以运行时用的是两者合并后的结果。
# ---------------------------------------------------------------------------
SERVER_KEY = "frp_server"  # 旧版单服务端配置：仅用于迁移与兼容读取
SERVERS_KEY = "frp_servers"  # 新版：可配置多个 frps 服务端
RULES_KEY = "frp_rules"
LEGACY_KEY = "frp_config"

DEFAULT_SERVER_ID = "default"

DEFAULT_SERVER: Dict[str, Any] = {
    "id": DEFAULT_SERVER_ID,
    "name": "",
    "server_addr": "",
    "server_port": 7000,
    "public_addr": "",
    "token": "",
    # 节点开放范围：默认全部用户可用；关掉后只有 allowed_users 里的用户、
    # 或 allowed_tenants 里的租户成员能建规则 / 让规则生效。管理员在
    # 「frps 服务端」弹窗里设置（用户与租户二选一）。
    "open_to_all": True,
    "allowed_users": [],
    "allowed_tenants": [],
    # 只读 API 网关（见 scripts/setup-frps-api-gateway.sh）：安装完成后由脚本
    # 回调面板登记。令牌与证书只在服务端保存，接口只下发「是否已接入」。
    "gateway_url": "",
    "gateway_token": "",
    "gateway_cert": "",
    "gateway_metrics": False,
    "gateway_registered_at": 0,
    # HTTP / HTTPS 虚拟主机：frps 的 subdomainHost 与 vhostHTTPPort /
    # vhostHTTPSPort。subdomain_host 为空表示未配置子域名后缀（普通用户
    # 无法创建基于子域名的 HTTP/HTTPS 规则）；端口 0 = 未配置。
    "subdomain_host": "",
    "vhost_http_port": 0,
    "vhost_https_port": 0,
    # 服务端加入面板的时间（Unix 秒）。旧数据没有这个字段，读出来是 0；
    # 启动时会尝试从审计日志里那次 create / auto-create 回填一次。
    "created_at": 0,
}


def normalise_public_addr(raw: Any) -> str:
    """「对外访问地址」：用户拼 ``地址:公网端口`` 时看到的那一段。

    允许域名 / IP；顺手去掉误粘进来的 ``http(s)://`` 与前后的路径、空白 ——
    ``https://frp.example.com/`` 与 ``frp.example.com`` 是同一个地址，没必要
    让管理员为此吃一次报错。IPv6 可以带方括号（拼端口时正是这个形状）。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    for prefix in ("https://", "http://"):
        if lowered.startswith(prefix):
            text = text[len(prefix):]
            break
    text = text.split("/", 1)[0].strip()
    if any(ch.isspace() for ch in text) or "," in text:
        return ""
    # 带端口的写法（frp.example.com:7000）没有意义：用户端口来自 remote_port，
    # 拼进去只会变成 host:7000:40000。裸 IPv6（多个冒号、无方括号）不动它。
    if text.count(":") == 1 and not text.startswith("["):
        host, _, tail = text.rpartition(":")
        if host and tail.isdigit():
            text = host
    return text[:255]


def normalise_server_id(raw: Any, fallback: str = "") -> str:
    """服务端 id：只保留能安全拼进目录名的字符；认不出来就退回 fallback。"""
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", str(raw or "")).strip("-")[:40]
    return text or fallback


def normalise_allowed_users(raw: Any) -> List[str]:
    """节点开放名单：去空白、去重、限长；忽略非字符串条目。

    名单按用户名存（账号删掉后残留的名字不影响任何人，重新建同名账号会
    再次可用）。不在写入时校验用户是否存在：管理员可能先配节点、后建账号，
    而且删账号时没必要回头洗一遍所有节点。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out: List[str] = []
    seen: set = set()
    for item in raw:
        name = str(item or "").strip()[:64]
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out[:200]


def normalise_allowed_tenants(raw: Any) -> List[str]:
    """节点开放租户名单：租户 id 是 slug，统一小写、去掉非法字符后去重。

    与用户名名单同样的处理：不在写入时校验租户是否存在（管理员可能先配节点、
    后建租户；删租户时也没必要回头洗一遍所有节点）。租户被删 / 停用后名单里
    的 id 只是匹配不上，不会影响其他租户的成员。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out: List[str] = []
    seen: set = set()
    for item in raw:
        tid = re.sub(r"[^a-z0-9_-]+", "-", str(item or "").strip().lower()).strip("-")[:64]
        if tid and tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out[:100]


def normalise_server(raw: Any, fallback_id: str = DEFAULT_SERVER_ID) -> Dict[str, Any]:
    """一条 frps 服务端配置。

    ``fallback_id`` 是「这条数据没带 id」时的归属：读旧版单服务端配置时要固定
    落到 ``default``（沿用原来的目录与进程），而新建服务端时传空串，让调用方
    生成一个新的 id —— 否则第二条配置会覆盖掉 ``default``。
    """
    cfg: Dict[str, Any] = dict(DEFAULT_SERVER)
    cfg["id"] = normalise_server_id(
        raw.get("id") if isinstance(raw, dict) else None,
        fallback_id,
    ) or uuid.uuid4().hex[:12]
    if not isinstance(raw, dict):
        return cfg
    cfg["name"] = str(raw.get("name") or "").strip()[:64]
    cfg["server_addr"] = str(raw.get("server_addr") or "").strip()
    cfg["server_port"] = _port(raw.get("server_port"), 7000)
    cfg["public_addr"] = normalise_public_addr(raw.get("public_addr"))
    cfg["subdomain_host"] = frpguard.normalise_domain(raw.get("subdomain_host"))
    cfg["vhost_http_port"] = _vhost_port(raw.get("vhost_http_port"))
    cfg["vhost_https_port"] = _vhost_port(raw.get("vhost_https_port"))
    cfg["token"] = str(raw.get("token") or "")
    # 旧数据没有这两个字段：默认对所有用户开放，行为不变。
    # 开放状态下名单仍然保留：临时放开再收回时，管理员不必重选一遍。
    open_raw = raw.get("open_to_all", True)
    if isinstance(open_raw, str):
        cfg["open_to_all"] = open_raw.strip().lower() not in ("0", "false", "no", "off")
    else:
        cfg["open_to_all"] = open_raw is not False
    cfg["allowed_users"] = normalise_allowed_users(raw.get("allowed_users"))
    cfg["allowed_tenants"] = normalise_allowed_tenants(raw.get("allowed_tenants"))
    # 网关注册信息：普通编辑（PUT /servers/{id}）会带整条旧记录合并进来，
    # 所以这里必须原样保留，不能被一次改名 / 改端口顺手清掉。
    cfg["gateway_url"] = str(raw.get("gateway_url") or "").strip()[:255]
    cfg["gateway_token"] = str(raw.get("gateway_token") or "")
    cfg["gateway_cert"] = str(raw.get("gateway_cert") or "")
    gw_metrics = raw.get("gateway_metrics", False)
    if isinstance(gw_metrics, str):
        cfg["gateway_metrics"] = gw_metrics.strip().lower() in ("1", "true", "yes", "on")
    else:
        cfg["gateway_metrics"] = gw_metrics is True
    try:
        cfg["gateway_registered_at"] = int(raw.get("gateway_registered_at") or 0)
    except (TypeError, ValueError):
        cfg["gateway_registered_at"] = 0
    # 添加时间只由创建路径写入；这里必须原样保留，否则每次改名 / 改端口
    # 都会把「添加日期」刷成今天。
    cfg["created_at"] = int(_epoch(raw.get("created_at")))
    return cfg


def server_allows(
    server: Dict[str, Any], username: str, tenant_id: str = ""
) -> bool:
    """这个用户能否使用这台 frps（建规则 / 已有规则生效）。

    ``open_to_all`` 缺失按开放处理：升级前的节点不该因为新字段而突然停掉
    所有隧道。名单为空且关闭开放 = 只保留已有配置，谁都建不了新规则。

    按用户与按租户是**并集**：名单里直接列出的用户名、以及所列租户的成员都
    可用。界面一次只用一种，但数据上同时存在时不该互相否定。
    """
    if server.get("open_to_all", True):
        return True
    if str(username or "") in set(server.get("allowed_users") or []):
        return True
    return bool(tenant_id and tenant_id in set(server.get("allowed_tenants") or []))


async def user_tenant_map() -> Dict[str, str]:
    """用户名 → 租户 id。只给「按租户限制」的节点用，按需查一次账号表。"""
    rows = await store.list_users()
    out: Dict[str, str] = {}
    for row in rows:
        name = str(row.get("username") or "")
        if name:
            out[name] = str(row.get("tenant_id") or "").strip() or tenants.DEFAULT_TENANT_ID
    return out



def normalise_servers(raw: Any) -> List[Dict[str, Any]]:
    """服务端列表：去重 id、丢弃完全没填地址的空条目。"""
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw:
        server = normalise_server(item, fallback_id="")
        if not server["server_addr"]:
            continue
        if server["id"] in seen:
            server["id"] = uuid.uuid4().hex[:12]
        seen.add(server["id"])
        out.append(server)
    return out


def server_label(server: Dict[str, Any]) -> str:
    """服务端的展示名：优先用管理员填的名称，否则用地址。"""
    return str(server.get("name") or server.get("server_addr") or "").strip()



def normalise_guest_ref(raw: Any) -> str:
    """规则关联的客户机 ref（``<连接>:<节点>:<vmid>``）；认不出来就是空串。

    为什么存它：规则的目标合法性只在**写入时**校验过一次（见 :mod:`app.frpguard`），
    客户机改派之后那条隧道就成了一条「前主人仍能访问的通道」。记下它指向哪台机器，
    之后只读本地归属表就能判断这条规则该不该继续生效（见 :func:`annotate_rules`），
    不必再问 PVE —— PVE 抖动不该让所有隧道一起断。
    """
    text = str(raw or "").strip()
    parts = text.rsplit(":", 2)
    if len(parts) != 3:
        return ""
    connection, node, vmid = parts
    if not node or not vmid.isdigit():
        return ""
    return f"{connection or '-'}:{node}:{vmid}"


def _epoch(value: Any) -> float:
    """把存下来的时间戳读成 Unix 秒；读不出来（旧数据 / 手改过的 JSON）当 0。

    0 在界面上就是「—」：给存量规则编一个时间只会让人误以为它真是那天建的。
    """
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def normalise_rule(raw: Any, username: str = "") -> Dict[str, Any]:
    """把一条规则规整成落库形状（**只用于存储层，不用于校验请求**）。

    这里的默认值是为「读旧数据 / 迁移旧配置」服务的：历史上规则是裸 JSON，
    字段可能缺失。接口侧必须先用 ``schemas.FrpRuleIn`` / ``FrpRuleUpdateIn``
    校验（字段全必填），再把明确的值交进来 —— 否则一个 ``{}`` 就会被这里填成
    ``127.0.0.1:80 -> 10000`` 并直接落库（V2-01 的一半）。

    ``guest_ref`` 是后加的**关联线索**（不是鉴权字段本身）：老规则没有它，
    读出来是空串，表现为「未关联」，既不会被误停，也不会被误放行。

    ``created_at`` 只在**新建**时由路由写入：这里必须原样保留，否则每次保存
    （改个名字、重新关联）都会把创建时间抹掉。

    ``enabled`` 是**用户意图**（暂停 = False），与 ``stale`` 正交：后者是系统按
    当前归属 / 节点授权算出来的「现在不该生效」，机器归还后会自动恢复；暂停则
    一直有效，直到用户自己恢复。旧数据没有这个字段 → 默认启用，不需要迁移。
    ``paused_at`` / ``paused_by`` 只在暂停时保留，恢复时清空（历史留在审计里）。

    ``mode`` 是**接管方式**：``takeover``（默认，旧数据没有这个字段也按它处理）
    表示由面板 frpc 渲染这条规则；``record`` 表示仅登记 —— 面板只记录 frps 上
    已存在的代理，不把它写进 frpc 配置，也不需要内网目标。``record`` 的
    ``type`` 保留 frps 上的真实代理类型（可能是 http / https 等），
    ``source_proxy`` 记录原始代理名，用于和监控漂移对照时识别为「已登记」。
    """
    item = raw if isinstance(raw, dict) else {}
    # 只认真正的布尔值：手改过的 JSON 里出现 0 / 1 也按布尔处理
    enabled = item.get("enabled", True)
    enabled = enabled if isinstance(enabled, bool) else bool(enabled)
    mode = normalise_rule_mode(item.get("mode"))
    raw_type = str(item.get("type") or "tcp").strip().lower()[:16] or "tcp"
    source_proxy = (
        str(item.get("source_proxy") or "").strip()[:128]
        if mode == "record"
        else ""
    )
    if mode == "record":
        local_ip = str(item.get("local_ip") or "").strip()
        local_port = _optional_port(item.get("local_port"))
        remote_port = _optional_port(item.get("remote_port"))
        proxy_type = raw_type
        guest_ref = ""
        custom_domains = frpguard.normalise_domains(item.get("custom_domains"))
        subdomain = frpguard.normalise_subdomain(item.get("subdomain"))
    else:
        local_ip = str(item.get("local_ip") or "127.0.0.1").strip()
        local_port = _port(item.get("local_port"), 80)
        proxy_type = raw_type if raw_type in ("http", "https") else "tcp"
        guest_ref = normalise_guest_ref(item.get("guest_ref"))
        if proxy_type in ("http", "https"):
            # HTTP / HTTPS 走虚拟主机域名路由，不占公网端口
            remote_port = 0
            custom_domains = frpguard.normalise_domains(item.get("custom_domains"))
            subdomain = frpguard.normalise_subdomain(item.get("subdomain"))
            if custom_domains:
                subdomain = ""
        else:
            remote_port = _port(item.get("remote_port"), 10000)
            custom_domains = []
            subdomain = ""
    return {
        "id": str(item.get("id") or uuid.uuid4().hex[:12]),
        "username": str(item.get("username") or username or "").strip(),
        "name": str(item.get("name") or "proxy").strip().replace(" ", "_") or "proxy",
        "mode": mode,
        "type": proxy_type,
        "source_proxy": source_proxy,
        "local_ip": local_ip,
        "local_port": local_port,
        "remote_port": remote_port,
        "custom_domains": custom_domains,
        "subdomain": subdomain,
        "guest_ref": guest_ref,
        # 规则属于哪台 frps。旧数据没有这个字段：归到 default（迁移时也正是
        # 旧单服务端配置的 id），既不丢规则，也不会把历史隧道改到别台上。
        "server_id": normalise_server_id(item.get("server_id"), DEFAULT_SERVER_ID),
        "created_at": _epoch(item.get("created_at")),
        "enabled": enabled,
        "paused_at": 0.0 if enabled else _epoch(item.get("paused_at")),
        "paused_by": "" if enabled else str(item.get("paused_by") or "")[:64],
    }


def normalise_rules(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    return [normalise_rule(r) for r in raw]


async def load_servers() -> List[Dict[str, Any]]:
    """全部 frps 服务端配置。新版没有数据时回落到旧版单条配置。"""
    raw = await store.get_setting(SERVERS_KEY)
    if raw:
        try:
            return normalise_servers(json.loads(raw))
        except ValueError:
            return []
    legacy = await store.get_setting(SERVER_KEY)
    if not legacy:
        return []
    try:
        server = normalise_server(json.loads(legacy), fallback_id=DEFAULT_SERVER_ID)
    except ValueError:
        return []
    if not server["server_addr"]:
        return []
    return [server]


async def save_servers(servers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned = normalise_servers(servers)
    await store.set_setting(SERVERS_KEY, json.dumps(cleaned, ensure_ascii=False))
    return cleaned


async def find_server(server_id: str) -> Optional[Dict[str, Any]]:
    wanted = normalise_server_id(server_id)
    for server in await load_servers():
        if server["id"] == wanted:
            return server
    return None


async def load_server() -> Dict[str, Any]:
    """旧接口口径：第一台服务端（没有配置时返回空配置）。"""
    servers = await load_servers()
    return dict(servers[0]) if servers else normalise_server(None)


async def save_server(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """旧接口口径：写入第一台服务端（没有就新建一台 default）。"""
    cleaned = normalise_server(cfg, fallback_id=DEFAULT_SERVER_ID)
    servers = await load_servers()
    if servers:
        servers[0] = cleaned
    else:
        servers = [cleaned]
    await save_servers(servers)
    return cleaned


def rules_for_server(
    rules: List[Dict[str, Any]], server_id: str
) -> List[Dict[str, Any]]:
    """按服务端筛规则；旧规则没有 server_id 时视为 default。"""
    wanted = normalise_server_id(server_id)
    return [
        rule
        for rule in rules
        if normalise_server_id(rule.get("server_id"), DEFAULT_SERVER_ID) == wanted
    ]


async def load_rules() -> List[Dict[str, Any]]:
    raw = await store.get_setting(RULES_KEY)
    if not raw:
        return []
    try:
        return normalise_rules(json.loads(raw))
    except ValueError:
        return []


async def save_rules(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned = normalise_rules(rules)
    await store.set_setting(RULES_KEY, json.dumps(cleaned, ensure_ascii=False))
    return cleaned


async def drop_rules_of(username: str) -> int:
    """删掉某个账号名下的全部穿透规则，返回删除条数（删号时调用）。

    与告警规则的处理刻意不同：告警规则**转无主**保命（监控不能出现真空），
    穿透规则**直接删掉**。原因是它是一条活的网络通道 —— 账号都没了，还留着一条
    从公网指向内网某个地址的转发，只会是负担：没人能解释它为什么存在，也没人会
    去关它。而规则指向的目标是否还属于这个账号，本就不是规则自己能保证的
    （写入时校验过一次，之后客户机可能已经改派）。

    只改存储里的规则表：已经渲染出去的 frpc 配置要等下一次重载才少掉这条代理，
    与「手工删除一条规则」的现有行为一致（路由层也不在这里重启 frpc）。
    """
    name = str(username or "").strip()
    if not name:
        return 0
    rules = await load_rules()
    kept = [rule for rule in rules if str(rule.get("username") or "") != name]
    if len(kept) == len(rules):
        return 0
    await save_rules(kept)
    return len(rules) - len(kept)


# ---------------------------------------------------------------------------
# 用户授权：管理员额外放行某些目标的 IP / 网段
#
# 存储形状 ``{"alice": ["10.0.0.50", "10.0.0.0/24"], ...}``。它只影响
# 「能不能把某个地址作为 local_ip 建规则」，不改变虚机 / 容器的归属，也不
# 影响规则列表的可见性（规则仍然按 username 隔离）。
# ---------------------------------------------------------------------------
GRANTS_KEY = "frp_grants"


def normalise_grants(raw: Any) -> Dict[str, List[str]]:
    """去空、去重、保序；结构不对就当没配（宁可少放行，不能多放）。"""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for username, entries in raw.items():
        name = str(username or "").strip()
        if not name:
            continue
        values = entries if isinstance(entries, list) else [entries]
        cleaned: List[str] = []
        for value in values:
            text = str(value or "").strip()
            if text and text not in cleaned:
                cleaned.append(text)
        if cleaned:
            out[name] = cleaned
    return out


async def load_grants() -> Dict[str, List[str]]:
    raw = await store.get_setting(GRANTS_KEY)
    if not raw:
        return {}
    try:
        return normalise_grants(json.loads(raw))
    except ValueError:
        return {}


async def save_grants(grants: Dict[str, List[str]]) -> Dict[str, List[str]]:
    cleaned = normalise_grants(grants)
    await store.set_setting(GRANTS_KEY, json.dumps(cleaned, ensure_ascii=False))
    return cleaned


async def migrate_legacy() -> None:
    """把旧配置迁移到「多服务端 + 带 server_id 的规则」结构（仅执行一次）。

    两段迁移互不干扰：

      1. ``frp_server``（旧单服务端）→ ``frp_servers`` 里的一条 ``default``；
      2. 更早的 ``frp_config``（服务端 + 代理混在一起）→ 服务端 + 规则。

    旧规则没有归属，交给管理员（username 留空即视为无主，只有管理员可见可改）。
    """
    if not await store.get_setting(SERVERS_KEY):
        raw_server = await store.get_setting(SERVER_KEY)
        if raw_server:
            try:
                old_server = normalise_server(
                    json.loads(raw_server), fallback_id=DEFAULT_SERVER_ID
                )
            except ValueError:
                old_server = None
            if old_server and old_server["server_addr"]:
                await save_servers([old_server])

    if await store.get_setting(RULES_KEY):
        return
    raw = await store.get_setting(LEGACY_KEY)
    if not raw:
        return
    try:
        old = normalise(json.loads(raw))
    except ValueError:
        return
    if not await store.get_setting(SERVERS_KEY) and old.get("server_addr"):
        await save_servers(
            [
                normalise_server(
                    {
                        "server_addr": old.get("server_addr", ""),
                        "server_port": old.get("server_port", 7000),
                        "token": old.get("token", ""),
                    },
                    fallback_id=DEFAULT_SERVER_ID,
                )
            ]
        )
    await save_rules(
        [normalise_rule({**p, "server_id": DEFAULT_SERVER_ID}) for p in old.get("proxies", [])]
    )


#: 审计日志里代表「服务端被创建」的两个动作：手动新增与网关自动建机。
SERVER_CREATE_ACTIONS = ("frp.server.create", "frp.server.auto-create")


async def backfill_server_created_at() -> None:
    """给升级前创建的服务端补上添加日期（仅补缺失项，跑一次就够）。

    旧配置没有 ``created_at``。审计日志里那条 create / auto-create 就是准确
    的创建时间，查得到就写回；审计已过保留期、查不到则保持 0，界面显示“—”，
    不拿网关登记时间之类的近似值冒充创建时间。
    """
    servers = await load_servers()
    missing = [server for server in servers if not int(server.get("created_at") or 0)]
    if not missing:
        return
    changed = False
    for server in missing:
        when = await store.first_audit_time(
            f"frp/server/{server.get('id')}", SERVER_CREATE_ACTIONS
        )
        if when:
            server["created_at"] = int(when)
            changed = True
    if changed:
        await save_servers(servers)


# ------------------------------------------------- 规则与「当前归属」的对齐
def rule_guest_parts(ref: Any) -> Optional[Tuple[str, str, str]]:
    """把 ``guest_ref`` 拆成 ``(连接, 节点, vmid)``；认不出来返回 ``None``。"""
    text = normalise_guest_ref(ref)
    if not text:
        return None
    connection, node, vmid = text.rsplit(":", 2)
    return ("" if connection == "-" else connection, node, vmid)


async def annotate_rules(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给规则标注 ``stale`` / ``stale_reason``：目标机器是否仍归规则作者。

    判定完全基于**本地归属表**（:mod:`app.ownership`），不问 PVE：

      * 规则没有 ``guest_ref``（存量规则，或管理员指向白名单之外的地址）→ 不判断；
      * 目标机器仍归规则作者 → 有效；
      * 已改派给别人 → 失效，原因里写明现在归谁；
      * 机器已无归属（被删、被收回、对账清过）→ 失效；
      * 所在 frps 关闭了「对所有用户开放」且作者既不在用户名单、所属租户也
        不在租户名单里 → 失效（``stale_kind = "access"``，界面给出另一种说明）。

    失效的规则**不删、不改归属**：它仍是作者的一条配置，只是不再参与 frpc 渲染。
    机器改派回来 / 节点重新开放时它会自动恢复，也留下了「这条隧道为什么不通」的
    答案。返回新列表（每项一份拷贝），调用方可以安全地再加工。

    读不到归属表时按「全部失效」处理（fail-closed）：宁可让隧道断，也不能因为
    一次库抖动把一条指向别人机器的通道留在公网上。
    """
    items = list(rules or [])
    # 节点授权同样在这里判定：规则所属用户不在该 frps 的开放名单里（用户名单
    # 或所属租户）→ 失效。与「目标机器改派」分开成 stale_kind，界面才能给出
    # 不同的原因。租户归属只在存在「按租户限制」的节点时才查一次账号表。
    by_id = {str(s.get("id") or ""): s for s in await load_servers()}
    restricted = any(not s.get("open_to_all", True) for s in by_id.values())
    needs_tenants = any(
        not s.get("open_to_all", True) and s.get("allowed_tenants")
        for s in by_id.values()
    )
    has_guest = any(normalise_guest_ref(r.get("guest_ref")) for r in items)
    if not has_guest and not restricted:
        return [dict(r) for r in items]
    tenant_by_user = await user_tenant_map() if needs_tenants else {}
    owners: Dict[str, Dict[str, str]] = {}
    if has_guest:
        try:
            owners = await ownership.guest_owners_map()
        except Exception:  # noqa: BLE001 - 见 docstring 的 fail-closed 说明
            logger.warning("读取归属失败：本轮把所有已关联的穿透规则按失效处理", exc_info=True)
            owners = {}

    out: List[Dict[str, Any]] = []
    for rule in items:
        item = dict(rule)
        item["stale_kind"] = ""
        item["stale_owner"] = ""
        # 仅登记规则没有内网目标，也不会被面板 frpc 渲染 —— 归属 / 授权复核
        # 不适用于它，保持「未失效」，避免规则列表里出现误导性的状态提示。
        if normalise_rule_mode(item.get("mode")) == "record":
            item["stale"] = False
            item["stale_reason"] = ""
            item["owner_tenant"] = ""
            out.append(item)
            continue
        parts = rule_guest_parts(item.get("guest_ref"))
        if parts is None:
            item["stale"] = False
            item["stale_reason"] = ""
        else:
            connection, node, vmid = parts
            current = ownership.vm_owner_from(owners, node, vmid, connection)
            owner = str(item.get("username") or "")
            # stale_owner 是给界面用的**机器可读**字段：原因文案要按用户语言渲染，
            # 而后端不该替前端决定用哪国话（stale_reason 留作日志 / 兜底展示）。
            item["stale_owner"] = current or ""
            if current == owner:
                item["stale"] = False
                item["stale_reason"] = ""
            elif not current:
                item["stale"] = True
                item["stale_reason"] = "目标机器已无归属"
            else:
                item["stale"] = True
                item["stale_reason"] = f"目标机器已改派给 {current}"
            if item["stale"]:
                item["stale_kind"] = "guest"

        sid = normalise_server_id(item.get("server_id"), DEFAULT_SERVER_ID)
        server = by_id.get(sid)
        owner = str(item.get("username") or "")
        owner_tenant = tenant_by_user.get(owner, "")
        # 渲染层（effective_config）是同步函数，拿不到账号表；把归属租户随标注
        # 带下去，它才能对未标注的输入也做出同样的租户判定。
        item["owner_tenant"] = owner_tenant
        if server is not None and not server_allows(server, owner, owner_tenant):
            item["stale"] = True
            item["stale_kind"] = "access"
            item["stale_reason"] = "该服务端未对规则所属用户或租户开放"
            item["stale_owner"] = ""
        out.append(item)
    return out


async def suspend_count_for_guest(ref: str, new_owner: str) -> int:
    """这台机器改派后会有几条规则因此失效（用于审计，不修改任何数据）。"""
    target = normalise_guest_ref(ref)
    if not target:
        return 0
    owner = str(new_owner or "")
    rules = await load_rules()
    return sum(
        1
        for rule in rules
        if normalise_guest_ref(rule.get("guest_ref")) == target
        and str(rule.get("username") or "") != owner
    )


async def relink_guests() -> Dict[str, Any]:
    """给尚未关联客户机的规则补上 ``guest_ref``，返回统计。

    为什么需要这个动作：``guest_ref`` 是后加的字段，升级前建的规则读出来是空串，
    也就不受改派复核保护（见 :func:`annotate_rules`）。逐条重存当然也能补上，但那
    要求每个用户自己知道这件事 —— 管理员需要一个动作把存量一次性补齐。

    只补空的，**不覆盖已有值**：已有 ``guest_ref`` 的规则要么是对的，要么已经因为
    改派被判失效；后者要改的是目标地址，不该由批量操作替用户决定。

    按用户分组解析（每人一次），避免逐条规则各查一遍 PVE；某个用户解析失败只影响
    他自己的规则，不会让整批回滚。返回 ``{"checked", "linked", "unlinked"}``，
    ``unlinked`` 里逐条列出为什么没补上，交给界面显示。
    """
    from . import frpguard  # 延迟导入：frpguard 与本模块互相引用

    rules = await load_rules()
    pending: Dict[str, List[Dict[str, Any]]] = {}
    for rule in rules:
        if normalise_rule_mode(rule.get("mode")) == "record":
            continue
        if normalise_guest_ref(rule.get("guest_ref")):
            continue
        name = str(rule.get("username") or "")
        if name:
            pending.setdefault(name, []).append(rule)

    linked = 0
    unlinked: List[Dict[str, Any]] = []
    for name, items in pending.items():
        try:
            targets = await frpguard.own_guest_targets(name, include_connection=True)
        except Exception:  # noqa: BLE001 - 单个人解析失败不该拖垮整批
            logger.warning("重新关联穿透规则：解析 %s 名下机器失败", name, exc_info=True)
            targets = []
        mapping = {
            str(item.get("ip") or ""): ownership.vm_ref(
                str(item.get("connection_id") or ""),
                str(item.get("node") or ""),
                item.get("vmid"),
            )
            for item in targets
            if item.get("ip")
        }
        for rule in items:
            ref = mapping.get(str(rule.get("local_ip") or "").strip(), "")
            if ref:
                rule["guest_ref"] = ref
                linked += 1
            else:
                unlinked.append(
                    {
                        "id": str(rule.get("id") or ""),
                        "name": str(rule.get("name") or ""),
                        "username": name,
                        "local_ip": str(rule.get("local_ip") or ""),
                    }
                )

    if linked:
        await save_rules(rules)
    return {
        "checked": sum(len(items) for items in pending.values()),
        "linked": linked,
        "unlinked": unlinked,
    }


async def restart_if_running(server_id: Optional[str] = None) -> str:
    """规则集合变了就重启**正在运行的服务端**，返回错误说明（空串 = 正常）。

    每台 frps 各自一个 frpc 进程、一份配置（见 ``_server_dir``）；只重启在跑的
    那些，没启动的服务端不该因为「别人改了条规则」凭空起来。

    传 ``server_id`` 时只重启那一台：暂停 / 恢复单条规则只影响它所属的节点，
    不该把其它节点上的隧道一起抖一下（全量重启的 1.5 秒空窗 × 每台）。

    放在本模块而不是路由层，是为了让「归属变更」也能触发它：改派会让某些规则
    失效，不重启的话那条隧道会一直跑到下一次手工重启为止 —— 也就是这次修复
    想关掉的那个缺口。``start`` 内部有 1.5 秒同步等待，必须丢到线程里跑。
    """
    servers = await load_servers()
    if not servers:
        return ""
    wanted = normalise_server_id(server_id) if server_id else ""
    rules = await annotate_rules(await load_rules())
    names = proxy_names(rules)
    errors: List[str] = []
    for server in servers:
        if wanted and server["id"] != wanted:
            continue
        if not is_running(server["id"]):
            continue
        cfg = effective_config(
            server, rules_for_server(rules, server["id"]), names=names
        )
        try:
            await asyncio.to_thread(
                start, cfg, server["id"], allow_empty=True
            )
        except FrpError as exc:
            errors.append(f"{server_label(server)}：{exc}")
    return "；".join(errors)


def _owner_slug(username: Any) -> str:
    """用户名 → 能安全拼进 frp 代理名的片段。

    用户名允许中文 / 空格 / 邮箱符号，而 frp 的代理名只认字母、数字、下划线、
    短横线。整段被过滤空时退回一段**稳定**哈希：同一个账号永远得到同一个片段，
    代理名不会因为重启或增删规则而漂移。
    """
    text = str(username or "").strip()
    if not text:
        # 无主规则（改派后归属被收回但还没删除的历史数据）：给一个可读的占位
        return "shared"
    slug = _PROXY_NAME_BAD.sub("_", text).strip("_")
    if not slug:
        slug = "u" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return slug[:32]


def takeover_rules(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只保留由面板 frpc 接管的规则（排除仅登记）。

    公网端口占用、端口冲突检查、默认空闲端口都只看这些规则：仅登记规则不进入
    frpc 配置、不占用端口，不应该让接管规则选不到或建不了同一个公网端口。
    """
    return [rule for rule in rules if normalise_rule_mode(rule.get("mode")) != "record"]


def rule_proxy_base(rule: Dict[str, Any]) -> str:
    """一条规则对应的 frps 代理名（未做重名兜底前的基名）。

    接管规则是渲染名 ``<用户>_<规则名>``；仅登记规则优先用保存的原始代理名
    ``source_proxy``（frps 上实际显示的名字），为空才退回 ``<用户>_<规则名>``。
    单机监控的「未登记」对照与重名检查共用这一份口径。
    """
    record = normalise_rule_mode(rule.get("mode")) == "record"
    if record:
        source = str(rule.get("source_proxy") or "").strip()
        if source:
            return source
    return f"{_owner_slug(rule.get('username'))}_{str(rule.get('name') or 'proxy')}"


def proxy_names(rules: List[Dict[str, Any]]) -> Dict[str, str]:
    """每条规则在 frpc 配置里的**全局**名字（id → name）。

    为什么必须全局唯一：frpc 只有一个进程、一份 ``frpc.toml``，代理名重复会让它
    直接拒绝启动（``proxy name [tunnel-1] is duplicated``），**所有人的隧道一起
    躺下**。而规则名本身只保证「同一个用户内不重名」—— 接口的重名检查按 username
    过滤，新建弹窗的默认名又人人从 ``tunnel-1`` 开始，多用户面板上撞名是必然的。

    所以渲染名统一带上归属用户：``<用户>_<规则名>``。前缀只是**渲染层**的，
    存储里的规则名不变，用户在自己的列表里看到的还是 ``tunnel-1``。

    ``record``（仅登记）规则不参与 frpc 渲染，但它需要一个名字与 frps 上的实际
    代理对应 —— 否则「未登记」判断永远对不上。接管规则按 ``<用户>_<规则名>``
    照旧，并先占住这些名字；仅登记规则再按 :func:`rule_proxy_base` 占位
    （优先原始代理名），撞名时只在自身上追加后缀，绝不影响接管规则的渲染名。

    极端情况（两个用户名清洗后相同、或历史数据里同人重名）追加 ``-2``/``-3``
    兜底；排序保证同一份规则每次算出同样的名字。
    """
    names: Dict[str, str] = {}
    taken: set = set()
    ordered = sorted(
        rules,
        key=lambda r: (
            str(r.get("username") or ""),
            str(r.get("name") or ""),
            str(r.get("id") or ""),
        ),
    )
    takeover = [r for r in ordered if normalise_rule_mode(r.get("mode")) != "record"]
    records = [r for r in ordered if normalise_rule_mode(r.get("mode")) == "record"]
    for rule in takeover:
        rule_id = str(rule.get("id") or "")
        if not rule_id or rule_id in names:
            continue
        base = rule_proxy_base(rule)
        name = base
        index = 2
        while name in taken:
            name = f"{base}-{index}"
            index += 1
        taken.add(name)
        names[rule_id] = name
    for rule in records:
        rule_id = str(rule.get("id") or "")
        if not rule_id or rule_id in names:
            continue
        base = rule_proxy_base(rule)
        name = base
        index = 2
        while name in taken:
            name = f"{base}-{index}"
            index += 1
        taken.add(name)
        names[rule_id] = name
    return names


def rule_renders(rule: Dict[str, Any]) -> bool:
    """这条规则是否**应当**出现在 frpc 配置里（渲染口径的唯一判定）。

    只有同时满足「不是仅登记（``mode != record``）」「用户没有暂停
    （``enabled``）」和「系统没有判失效（``stale``）」的规则才进入 frpc 配置。
    配置漂移告警与单机监控的漂移明细都按这个口径算「应有」，否则暂停的规则、
    目标机器已改派 / 已删除的规则、以及仅做登记的代理会被当成「面板登记了但
    frps 上没有」而每轮误报。
    """
    return (
        normalise_rule_mode(rule.get("mode")) != "record"
        and bool(rule.get("enabled", True))
        and not rule.get("stale")
    )


def rule_domains(
    rule: Dict[str, Any], server: Optional[Dict[str, Any]] = None
) -> List[str]:
    """接管规则实际占用的完整域名列表（普通 TCP 规则 / 仅登记规则为空）。"""
    if normalise_rule_mode(rule.get("mode")) == "record":
        return []
    rtype = str(rule.get("type") or "tcp").strip().lower()
    if rtype not in ("http", "https"):
        return []
    custom = frpguard.normalise_domains(rule.get("custom_domains"))
    if custom:
        return custom
    fqdn = frpguard.subdomain_fqdn(
        rule.get("subdomain"), (server or {}).get("subdomain_host")
    )
    return [fqdn] if fqdn else []


def rule_target_view(
    rule: Dict[str, Any], server: Optional[Dict[str, Any]] = None
) -> str:
    """规则对外展示 / 漂移对照用的「单一标识」：TCP 端口号或第一个域名。"""
    rtype = str(rule.get("type") or "tcp").strip().lower()
    if rtype in ("http", "https"):
        domains = rule_domains(rule, server)
        if domains:
            return domains[0]
        sub = frpguard.normalise_subdomain(rule.get("subdomain"))
        return sub
    try:
        port = int(rule.get("remote_port") or 0)
    except (TypeError, ValueError):
        return ""
    return str(port) if port > 0 else ""


def rule_matches_proxy(
    rule: Dict[str, Any],
    server: Optional[Dict[str, Any]],
    proxy: Dict[str, Any],
) -> bool:
    """一条接管规则与 frps 上某个同名代理是否指向同一个目标。

    按类型区分：TCP 比公网端口，HTTP / HTTPS 比域名（frps 的 subdomain 只给
    子域名标签，因此同时接受「展开后的完整域名」与「标签本身」）。旧接口 / 测试
    里没有 ``type`` 字段的代理只按名字匹配（兼容）。
    """
    ptype = str(proxy.get("type") or "").strip().lower()
    if not ptype:
        return True
    rtype = str(rule.get("type") or "tcp").strip().lower()
    if ptype != rtype:
        return False
    if "target" not in proxy:
        return True
    target = str(proxy.get("target") or "").strip().lower()
    if rtype in ("http", "https"):
        domains = rule_domains(rule, server)
        if target in domains:
            return True
        sub = frpguard.normalise_subdomain(rule.get("subdomain"))
        return bool(sub and not rule.get("custom_domains") and target == sub)
    return target == rule_target_view(rule, server)


def effective_config(
    server: Dict[str, Any],
    rules: List[Dict[str, Any]],
    *,
    names: Optional[Dict[str, str]] = None,
    tenants_by_user: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """合并成 frpc 实际使用的配置（服务端 + 所有人的规则）。

    ``stale`` 与 ``enabled = False``（用户暂停）的规则一律跳过（见
    :func:`rule_renders`）：前者目标机器已经不属于规则作者（判定见
    :func:`annotate_rules`），后者是用户主动关掉。
    调用方即使传的是未过滤的列表也不会漏。

    名字仍按**全量**规则算（``proxy_names`` 的调用方负责），暂停或失效都不影响
    渲染名 —— 名字一漂移，frpc 里就会出现两套代理名。

    ``names`` 是 :func:`proxy_names` 的结果（id → 渲染名）。调用方如果只拿得到
    一份**子集**（普通用户只看自己的规则），要传完整规则集算出来的那份，否则
    极端撞名时子集算出的名字会与真正渲染出去的不一致。

    ``tenants_by_user`` 是「规则作者 → 租户」；不传时退回标注时写进规则里的
    ``owner_tenant``（见 :func:`annotate_rules`）。生产路径都先标注再渲染，
    所以两条路都能覆盖租户限制。
    """
    if names is None:
        names = proxy_names(rules)
    proxies = [
        {
            "name": names.get(str(r.get("id") or "")) or str(r.get("name") or "proxy"),
            "type": r["type"],
            "local_ip": r["local_ip"],
            "local_port": r["local_port"],
            "remote_port": r["remote_port"],
            "custom_domains": list(r.get("custom_domains") or []),
            "subdomain": str(r.get("subdomain") or ""),
        }
        for r in rules
        # 暂停（enabled=False）与失效（stale）的规则都不进入 frpc 配置，
        # 判定见 rule_renders；暂停的端口仍由它占着（见 check_remote_port），
        # 恢复时不会撞上后来者。
        if rule_renders(r)
        # 节点授权在渲染这层再兜一次：即使调用方传了未标注的规则，也不能把
        # 未开放用户的隧道配置到这台 frps 上（与 annotate_rules 的判定一致）。
        and server_allows(
            server,
            str(r.get("username") or ""),
            str(
                (tenants_by_user or {}).get(str(r.get("username") or ""))
                or r.get("owner_tenant")
                or ""
            ),
        )
    ]
    return {
        "server_addr": server.get("server_addr", ""),
        "server_port": server.get("server_port", 7000),
        "token": server.get("token", ""),
        "proxies": proxies,
    }


async def effective(server_id: Optional[str] = None) -> Dict[str, Any]:
    """某台服务端实际生效的配置。

    ``server_id`` 为空时取第一台（旧接口口径）。规则按 ``server_id`` 分组：
    一台 frps 一个 frpc 进程，各自的配置里只出现属于自己的规则 —— 否则同一份
    配置会把别人的代理也连到这台服务端上。
    """
    await migrate_legacy()
    servers = await load_servers()
    if server_id:
        server = next(
            (s for s in servers if s["id"] == normalise_server_id(server_id)), None
        ) or normalise_server(None)
    else:
        server = servers[0] if servers else normalise_server(None)
    # 刻意带上失效规则一起算名字：名字只跟「归属 + 规则名」有关，不随某条规则
    # 临时失效而漂移（否则一条规则被暂停，另一条的名字可能从 x-2 变回 x）
    rules = await annotate_rules(await load_rules())
    return effective_config(
        server, rules_for_server(rules, server["id"]), names=proxy_names(rules)
    )


class FrpError(RuntimeError):
    """frp 操作失败，带可直接展示给用户的中文说明。"""


def frpc_binary() -> Optional[str]:
    """优先使用面板自带（data/frp/frpc）的二进制，其次回退到系统 PATH。"""
    local = BIN_DIR / 'frpc'
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which('frpc')


# frpc 版本号缓存。状态接口是轮询的（默认 8 秒一次），每轮拉一个进程只为读
# 一行版本号没有必要，所以按「二进制路径 + 修改时间 + 大小」缓存：只有重新
# 安装 / 手动替换了二进制才会重问。
_version_cache: Dict[str, str] = {"key": "", "version": ""}

_VERSION_RE = re.compile(r"v?(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)")


def frpc_version() -> str:
    """frpc 二进制自报的版本号（如 ``0.72.0``）；拿不到时返回空串。

    界面上的「客户端版本」因此显示的是**实际装着的那个二进制**的版本，而不是
    代码里写死的 ``FRP_VERSION`` —— 后者只代表「点安装会下哪个版本」，机器上
    装的可能是更早的、或管理员自己放进去的。
    """
    binary = frpc_binary()
    if not binary:
        return ""
    try:
        info = os.stat(binary)
        key = f"{binary}:{int(info.st_mtime)}:{info.st_size}"
    except OSError:
        return ""
    if _version_cache["key"] == key:
        return _version_cache["version"]
    version = ""
    for flag in ("-v", "--version"):
        try:
            proc = subprocess.run(
                [binary, flag],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        text = f"{proc.stdout or ''} {proc.stderr or ''}".strip()
        match = _VERSION_RE.search(text)
        if match:
            version = match.group(1)
            break
    _version_cache["key"] = key
    _version_cache["version"] = version
    return version


def read_logs(limit: int = 200, server_id: str = DEFAULT_SERVER_ID) -> List[str]:
    """某台服务端那份 frpc 日志的最后 ``limit`` 行。"""
    _, log_path, _ = _server_paths(server_id)
    if not log_path.is_file():
        return []
    try:
        text = log_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return []
    return text.splitlines()[-limit:]


def _pid(server_id: str = DEFAULT_SERVER_ID) -> Optional[int]:
    _, _, pid_path = _server_paths(server_id)
    if not pid_path.is_file():
        return None
    try:
        return int(pid_path.read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    """这个 pid 是不是还活着，**而且确实是 frpc**。

    只看 ``os.kill(pid, 0)`` 有两个坑，都会让「自动拉起」形同虚设：

    * **僵尸进程**：frpc 是本进程 Popen 出来的子进程，它退出后没人 wait，
      会一直以僵尸形态挂着 —— ``os.kill`` 对僵尸照样返回成功，于是界面显示
      「运行中」，可穿透其实早就断了；
    * **PID 复用**：面板重启后 PID 文件里那个号可能已经被系统分给别的进程。

    僵尸的 ``/proc/<pid>/cmdline`` 是空的，被复用的进程则不是 frpc —— 核一下
    命令行这两个坑一起填掉。
    """
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        cmdline = Path("/proc").joinpath(str(pid), "cmdline").read_bytes()
    except OSError:
        return True  # 读不到（不是 Linux / 没权限）：退回只判存活
    return b"frpc" in cmdline


def is_running(server_id: str = DEFAULT_SERVER_ID) -> bool:
    pid = _pid(server_id)
    return bool(pid and _alive(pid))


def _reap(server_id: str = DEFAULT_SERVER_ID) -> None:
    """收掉我们自己拉起过的那个子进程（如果有）。

    frpc 退出后会变成僵尸等父进程来收；不收的话 ``os.kill`` 仍认为它活着，
    看护就永远不会去拉起 —— 所以每次判断是否要拉起之前先收一次。
    """
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    proc = _processes.get(sid)
    if proc is None:
        return
    try:
        proc.poll()  # 已退出则顺带回收，未退出则只是查状态
        if proc.poll() is not None:
            _processes.pop(sid, None)
    except Exception:  # noqa: BLE001 - 回收失败不影响后续判断
        _processes.pop(sid, None)


def _log(line: str, server_id: str = DEFAULT_SERVER_ID) -> None:
    """往某台服务端的 frpc 日志里补一行。

    自动拉起的痕迹要能在「日志」页看到：否则用户只看到进程在跑，不知道它
    崩过、又被谁拉起来了 —— 而「为什么断了又好了」正是要排查的东西。
    """
    _, log_path, _ = _server_paths(server_id)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "ab") as log:
            log.write(f"{stamp} [看护] {line}\n".encode("utf-8"))
    except OSError:
        pass


async def auto_restart_enabled() -> bool:
    """「停止后自动拉起」开关。存 settings，所以面板重启后依然记得。"""
    raw = await store.get_setting(AUTOSTART_KEY)
    return str(raw or "").strip() in ("1", "true", "yes", "on")


async def set_auto_restart(enabled: bool) -> bool:
    await store.set_setting(AUTOSTART_KEY, "1" if enabled else "0")
    return enabled


async def watchdog() -> Dict[str, Any]:
    """看护一轮：开关开着、而某台服务端的 frpc 不在且有规则，就重新拉起。

    一台 frps 一个进程，所以要逐台检查：只有「有规则却没在跑」的那些需要拉起，
    没有规则的服务端不应该空跑一个连接。

    返回值交给调度器做摘要（界面上看得到这一轮干了什么）。失败按
    :data:`_RETRY_DELAYS` 逐步退避，**按台各算**：一台连不上不该连累其它的。
    单台失败不再整轮抛异常 —— 否则同一轮里排在它后面的服务端根本轮不到。
    """
    if not await auto_restart_enabled():
        _failures_by_server.clear()
        _next_attempt_by_server.clear()
        return {"action": "skipped"}

    servers = await load_servers()
    if not servers:
        # 还没有配置服务端时保留旧版单进程路径：也许旧 frpc 还在跑，也许用户
        # 正等着看护把「服务端地址没填」这个错误写进日志。不能因为升级就静默。
        _reap()
        if is_running():
            _failures_by_server.clear()
            _next_attempt_by_server.clear()
            return {"action": "running"}
        now = time.time()
        legacy = DEFAULT_SERVER_ID
        if now < _next_attempt_by_server.get(legacy, 0.0):
            return {
                "action": "backoff",
                "failures": _failures_by_server.get(legacy, 0),
            }
        cfg = await effective()
        try:
            await asyncio.to_thread(start, cfg)
        except FrpError as exc:
            count = _failures_by_server.get(legacy, 0) + 1
            _failures_by_server[legacy] = count
            _next_attempt_by_server[legacy] = (
                now + _RETRY_DELAYS[min(count - 1, len(_RETRY_DELAYS) - 1)]
            )
            _log(f"自动拉起失败（第 {count} 次）：{exc}")
            # 与多服务端路径一致：不抛，交给返回值报出来
            return {"action": "failed", "servers": [legacy]}
        _log("检测到 frpc 已停止，已自动拉起")
        _failures_by_server.pop(legacy, None)
        _next_attempt_by_server.pop(legacy, None)
        return {"action": "restarted"}

    rules = await annotate_rules(await load_rules())
    names = proxy_names(rules)
    running = 0
    started: List[str] = []
    failed: List[str] = []
    skipped: List[str] = []
    for server in servers:
        sid = server["id"]
        _reap(sid)  # 先把可能已经变成僵尸的旧进程收掉，否则永远判定成「还在跑」
        if is_running(sid):
            running += 1
            continue
        cfg = effective_config(server, rules_for_server(rules, sid), names=names)
        if not cfg.get("proxies"):
            continue  # 这台没有要转发的规则，不必拉起

        now = time.time()
        # 退避按台各算：一台连不上不该把另一台也拦住（见 _next_attempt_by_server）
        if now < _next_attempt_by_server.get(sid, 0.0):
            skipped.append(server_label(server))
            continue
        try:
            # start() 里有写配置、Popen 和 1.5 秒的探活等待 —— 放进线程执行，
            # 别把事件循环里其它作业一起堵住。
            await asyncio.to_thread(start, cfg, sid)
        except FrpError as exc:
            count = _failures_by_server.get(sid, 0) + 1
            _failures_by_server[sid] = count
            _next_attempt_by_server[sid] = (
                now + _RETRY_DELAYS[min(count - 1, len(_RETRY_DELAYS) - 1)]
            )
            _log(f"自动拉起失败（第 {count} 次）：{exc}", sid)
            # 不 raise：一台起不来不该让同一轮里其它本来正常的服务端也起不来
            failed.append(server_label(server))
            continue
        _failures_by_server.pop(sid, None)
        _next_attempt_by_server.pop(sid, None)
        _log("检测到 frpc 已停止，已自动拉起", sid)
        started.append(server_label(server))

    if started:
        result: Dict[str, Any] = {"action": "restarted", "servers": started}
        if failed:
            result["failed"] = failed
        return result
    if failed:
        return {"action": "failed", "servers": failed}
    if skipped:
        return {"action": "backoff", "servers": skipped}
    return {"action": "running" if running else "idle"}


def start(
    cfg: Dict[str, Any],
    server_id: str = DEFAULT_SERVER_ID,
    *,
    allow_empty: bool = False,
) -> None:
    """写出该服务端的 frpc.toml 并拉起它自己的 frpc 进程。

    整个「验证 → 写配置 → 停旧进程 → Popen → 写 pid」在 :func:`_lock_for` 的锁里
    串行执行。``sleep(1.5)`` 的探活留在锁外：否则一次启动会把同一台服务端上
    其它排队的请求（状态轮询、规则保存）一起堵上 1.5 秒。

    ``allow_empty`` 给「规则集合变了」的重载用：把最后一条规则暂停 / 删除后，
    配置里一条代理都没有，这时仍要**重写配置并重启**，否则旧进程会带着旧配置
    继续把那条隧道跑下去 —— 用户看到的就是「点了暂停但隧道还通」。手动启动
    仍然拒绝空配置（见下面的校验），避免空跑一个连接。
    """
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    config_path, log_path, pid_path = _server_paths(sid)
    binary = frpc_binary()
    if not binary:
        raise FrpError('未找到 frpc 可执行文件，请先点击「下载安装 frpc」。')
    if not cfg.get('server_addr'):
        raise FrpError('请先填写 frps 服务端地址。')
    if not cfg.get('proxies') and not allow_empty:
        raise FrpError('请至少添加一条穿透规则。')
    config_path.parent.mkdir(parents=True, exist_ok=True)

    with _lock_for(sid):
        config_path.write_text(render_toml(cfg, str(log_path)), encoding='utf-8')
        _reap(sid)  # 收掉上一轮的僵尸，否则 is_running() 会把它当成还活着
        if is_running(sid):
            stop(sid)
        # pid 文件只有一份，进程却可能有孤儿（早先的并发漏洞 / 面板被强杀留下的
        # 子进程）。同一份配置上多开一个 frpc 只会让 frps 报代理重名，所以按配置
        # 文件路径把同类残留一起收掉。
        _kill_strays(config_path, keep=0)
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        header = chr(10) + _START_MARKER + stamp + ' ===' + chr(10)
        with open(log_path, 'ab') as log:
            log.write(header.encode('utf-8'))
            proc = subprocess.Popen(
                [binary, '-c', str(config_path)],
                stdout=log,
                stderr=log,
                cwd=str(config_path.parent),
            )
        pid_path.write_text(str(proc.pid), encoding='utf-8')
        _processes[sid] = proc  # 记下来：将来它退出时要靠 _reap() 回收（否则变僵尸）

    time.sleep(1.5)
    if proc.poll() is not None:
        with _lock_for(sid):
            pid_path.unlink(missing_ok=True)
        detail = _start_output(sid) or '未知原因'
        raise FrpError('frpc 启动失败：' + detail)


def _kill_strays(config_path: Path, keep: int) -> int:
    """杀掉**同一个配置文件**上的其它 frpc 进程（保留 ``keep`` 个）。

    一个 pid 文件只记得住一个进程号，而 frpc 可能被历史版本的并发漏洞多拉起过
    几份（面板重启后它们还能继续连 frps）。多份连同一台 frps 会互相争抢同名
    代理，日志刷满 ``proxy already exists``，看起来像「隧道一直连不上」。

    只认命令行里带同一份配置路径的进程：不同服务端的 frpc 各有各的配置，不能
    误伤（见 :func:`_server_paths`）。
    """
    target = str(config_path)
    found: List[int] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw or b"frpc" not in raw:
            continue
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        if target in parts:
            found.append(int(entry.name))
    found.sort()
    strays = found[keep:] if keep else found
    for pid in strays:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 2.0
    while strays and time.time() < deadline:
        if not any(_alive(pid) for pid in strays):
            break
        time.sleep(0.05)
    for pid in strays:
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return len(strays)


def _start_output(server_id: str = DEFAULT_SERVER_ID) -> str:
    """本次启动里 frpc 自己写的那几行（启动失败的原因）。

    不能直接取「日志最后 N 行」：看护把失败原因写回同一份日志，而那条记录里
    又含着上一次的整段原因 —— 每失败一次就套娃一层，几轮之后单行文本涨到十几
    KB，真正的报错（``proxy name [tunnel-1] is duplicated``）反而被埋在中间。
    所以只取**最后一个**「=== 启动 ... ===」之后、且不是看护自己写的行。
    """
    _, log_path, _ = _server_paths(server_id)
    try:
        text = log_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    marker = text.rfind(_START_MARKER)
    if marker >= 0:
        text = text[marker:]
    lines: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('===') or '[看护]' in line:
            continue
        lines.append(line)
    return '；'.join(lines[-3:])[:400]


def process_uptime(server_id: str = DEFAULT_SERVER_ID) -> Optional[int]:
    """这台服务端的 frpc 进程已经跑了多少秒；没在跑时返回 ``None``。

    取 ``/proc/<pid>/stat`` 的 ``starttime``（开机后的 tick 数）加 ``/proc/stat``
    的 ``btime``，再和当前时间相减 —— 这是进程真正的启动时刻，比 PID 文件或
    配置文件的 mtime 准：配置改过一次 mtime 就变，而进程可能根本没重启。

    读不到（非 Linux、/proc 被隐藏、进程刚退出）一律返回 ``None``，界面显示
    「—」，不拿 0 冒充「刚启动」。
    """
    pid = _pid(server_id)
    if not pid or not _alive(pid):
        return None
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        # comm 字段可能含空格与括号，按最后一个 ')' 切开再数
        fields = stat.rsplit(')', 1)[1].split()
        start_ticks = int(fields[19])  # 第 22 个字段，切掉前两个后下标 19
        btime = 0
        for line in Path('/proc/stat').read_text(encoding='utf-8', errors='replace').splitlines():
            if line.startswith('btime '):
                btime = int(line.split()[1])
                break
        if not btime:
            return None
        started = btime + start_ticks / os.sysconf('SC_CLK_TCK')
        return max(int(time.time() - started), 0)
    except (OSError, ValueError, IndexError):
        return None


#: 日志里「已经连上了」的标志：frpc 只在 TCP 握手 + 鉴权都通过之后才写这一行。
_RECOVER_MARK = 'login to server success'
#: 单条代理启动成功 / 失败的日志，捕获代理名。
_PROXY_OK = re.compile(r'\[([^\]]+)\] start proxy success')
_PROXY_FAIL = re.compile(r'start error: proxy \[([^\]]+)\]')
#: 日志行开头的时间戳（``2026-12-07 03:00:49.955``）。
_TS_RE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)')
#: 「当前故障」的有效期（秒）。frpc 断了会每 2~30 秒重试一次并写一条 [W]，
#: 真没恢复的话报错会被不断刷新；超过这个窗口还留在日志里的，只能是早就不再
#: 重试的历史残影 —— 进程还在跑却半天没有新日志，说明连接是通的。
_ERROR_ACTIVE_SECONDS = 600.0


def _line_epoch(line: str) -> Optional[float]:
    """日志行开头的时间戳转成 Unix 秒；没有时间戳（看护补写的行）返回 ``None``。"""
    match = _TS_RE.match(line)
    if not match:
        return None
    try:
        return time.mktime(time.strptime(match.group(1), '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None


def log_summary(server_id: str = DEFAULT_SERVER_ID) -> Dict[str, Any]:
    """从 frpc 日志里提炼卡片要看的两个数：今日重启次数、当前还没恢复的失败原因。

    日志本来就要读（排障页在用），这里只多扫一遍文件，不做任何网络请求。

    * ``restarts_today`` 数「[看护] ... 已自动拉起」——**这是唯一能看出
      「进程活着但一直崩」的信号**：进程在跑、状态是绿的，但底下可能每两分钟
      被拉起来一次。全天累计，按本地时区的当天日期过滤，跨零点自动归零。
    * ``last_error`` 是**当前故障**，不是「历史上出现过的最后一条报错」。
      日志是追加写的，几个月前那次配置写错的 ``no route to host`` 会一直躺在
      文件里；而一次十几秒的网络抖动，frpc 随后自己就连上了 —— 这两种都不该
      让卡片一直红着。所以：

      1. 只看最后一个「=== 启动 ... ===」之后的一段（之前的启动已作废）；
      2. **被后续成功记录证明恢复了的错误直接丢掉**：连接级错误
         （``connect to server error``）在出现新的 ``login to server success``
         后清除；代理级错误（``start error: proxy [x]``）只在**同一个代理**
         随后 ``start proxy success`` 时清除 —— 别的代理启动成功不能替它洗白；
      3. 进程还在跑、而这条报错已经超过 ``_ERROR_ACTIVE_SECONDS`` 没有更新，
         说明它早就不在重试了，同样不算当前故障。进程**没在跑**时不套用这条：
         那时报错正是它停下来的原因，留着才有排查价值。
    """
    out: Dict[str, Any] = {'restarts_today': 0, 'last_error': ''}
    _, log_path, _ = _server_paths(server_id)
    try:
        text = log_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return out
    today = time.strftime('%Y-%m-%d')
    # 今日重启次数要全天累计，所以在全文里数
    restarts = 0
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith(today) and '[看护]' in line and '已自动拉起' in line:
            restarts += 1
    out['restarts_today'] = restarts

    # 最近错误只看本次启动之后的那一段
    marker = text.rfind(_START_MARKER)
    if marker >= 0:
        text = text[marker:]

    # 三类故障分开记：连接级 / 单代理级 / 其它（配置写错之类）。
    # 存 (日志行, 时间戳)，最后挑时间最新的一条当作「当前故障」。
    connect_fail: Optional[Tuple[str, Optional[float]]] = None
    proxy_fail: Dict[str, Tuple[str, Optional[float]]] = {}
    other_fail: Optional[Tuple[str, Optional[float]]] = None

    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith('===') or '[看护]' in line:
            continue
        # 只认带时间戳的正经日志行，跳过看护把整段旧报错粘进来的套娃行
        stamp = _line_epoch(line)
        if stamp is None:
            continue
        if _RECOVER_MARK in line:
            connect_fail = None
            continue
        started = _PROXY_OK.search(line)
        if started:
            proxy_fail.pop(started.group(1), None)
            continue
        if '[W]' not in line and '[E]' not in line:
            continue
        if 'connect to server error' in line:
            connect_fail = (line, stamp)
            continue
        failed = _PROXY_FAIL.search(line)
        if failed:
            proxy_fail[failed.group(1)] = (line, stamp)
            continue
        other_fail = (line, stamp)

    pending = [item for item in (connect_fail, other_fail, *proxy_fail.values()) if item]
    if not pending:
        return out
    line, stamp = max(pending, key=lambda item: item[1] or 0.0)

    # 进程还在跑却这么久没有新的报错：连接早恢复了，别拿旧账当现状。
    if stamp is not None and is_running(server_id):
        if time.time() - stamp > _ERROR_ACTIVE_SECONDS:
            return out

    out['last_error'] = _log_message(line)[:160]
    return out


#: 日志行开头的时间戳 + 紧随其后的若干 ``[...]`` 前缀（级别 / 源文件 / run id）
_LOG_PREFIX = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?\s*|^\[[^\]]*\]\s*')


def _log_message(line: str) -> str:
    """砍掉日志行的机器前缀，只留人话。

    ``2026-12-05 09:12:21.343 [W] [client/control.go:172] [9c96...] [admin_x]
    start error: proxy [admin_x] already exists`` → ``start error: proxy
    [admin_x] already exists``。时间戳、日志级别、Go 源文件行号、run id 对卡片
    上那一行没有意义，留着只会把真正的一句挤到看不见的位置。
    """
    text = line
    while True:
        stripped = _LOG_PREFIX.sub('', text, count=1)
        if stripped == text:
            break
        text = stripped
    return text.strip()


def stop(server_id: str = DEFAULT_SERVER_ID) -> None:
    """优雅停止某台服务端的 frpc，超时后强杀。

    不止停 pid 文件里那一个：同一份配置上的孤儿进程（历史并发漏洞留下的）也
    一并收掉。否则界面显示「已停止」，而那条隧道其实还在别人的 frpc 上跑着 ——
    点停止却停不掉，比停不下来更糟。
    """
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    config_path, _, pid_path = _server_paths(sid)
    with _lock_for(sid):
        pid = _pid(sid)
        if pid and _alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(20):
                if not _alive(pid):
                    break
                time.sleep(0.1)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        _kill_strays(config_path, keep=0)
        pid_path.unlink(missing_ok=True)
        _processes.pop(sid, None)


def status(
    cfg: Dict[str, Any], server_id: str = DEFAULT_SERVER_ID
) -> Dict[str, Any]:
    """单台服务端的进程级状态。

    一个刻意的取舍：

    * **不下发 ``binary``**：安装路径是面板的实现细节，谁看过一眼就知道
      这台机器上装了什么、目录怎么摆。前端只需要「装没装」→ ``available``。

    服务端地址 / 端口对所有能看 frp 的用户下发：界面上它出现在「frpc 客户端」
    的运行时列表里（只读），排障时要能核对 frpc 连的是哪台 frps。

    ``version`` 是二进制自报的版本号（见 :func:`frpc_version`）：装没装之外，
    「装的是哪一版」同样是排障时要看的 —— 出问题的往往是某个旧版本，而
    界面上只说「已就绪」时没人知道它是不是那一版。拿不到时为空串。
    """
    sid = normalise_server_id(server_id, DEFAULT_SERVER_ID)
    available = bool(frpc_binary())
    return {
        'server_id': sid,
        'running': is_running(sid),
        'available': available,
        'version': frpc_version() if available else '',
        'proxy_count': len(cfg.get('proxies', [])),
        'server_addr': cfg.get('server_addr', ''),
        'server_port': cfg.get('server_port', 7000),
    }


#: 发行包里 frpc 的大小上限（正常 ~15MB）。超了多半不是官方包。
_FRPC_MAX_BYTES = 128 * 1024 * 1024


def _frpc_member(tar: tarfile.TarFile) -> Optional[tarfile.TarInfo]:
    """挑出 frpc 成员，并拒绝一切「会写到临时目录之外」的形态。

    ``tar.extract`` 默认会照成员名建目录：``../../root/.ssh/frpc`` 既满足
    ``endswith('/frpc')`` 又是普通文件，解包就落到 tmp 之外，随后被复制成
    可执行文件并拉起（PVE-FILE-004）。这里显式按**路径分段**判断，不靠字符串。
    """
    for member in tar.getmembers():
        name = str(member.name or '')
        if not name.endswith('/frpc') or not member.isfile():
            continue
        if member.size > _FRPC_MAX_BYTES:
            raise FrpError('发行包里的 frpc 体积异常，已拒绝安装。')
        if name.startswith('/') or '\\' in name:
            raise FrpError('发行包中的 frpc 路径不合法（绝对路径）。')
        parts = PurePosixPath(name).parts
        # 任何一段是 .. 都等于可以跳出 tmp；盘符 / 空段同样拒绝
        if any(part in ('..', '', '.') for part in parts) or ':' in parts[0]:
            raise FrpError('发行包中的 frpc 路径不合法（包含上级目录）。')
        if member.issym() or member.islnk():
            raise FrpError('发行包中的 frpc 不是普通文件，已拒绝安装。')
        return member
    return None


async def install() -> str:
    """从 GitHub 下载 frp 发行包，仅取出 frpc 二进制。"""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / 'frp.tar.gz'
        try:
            async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
                resp = await client.get(DOWNLOAD_URL)
        except httpx.HTTPError as exc:
            raise FrpError('下载失败，请检查服务器外网连通性：' + str(exc)) from exc
        if resp.status_code != 200:
            raise FrpError('下载失败（HTTP ' + str(resp.status_code) + '）。')
        content = resp.content
        # 供应链校验：管理员可以用 PC_FRPC_SHA256 钉住期望的发行包哈希。
        # 没配就跳过（默认不阻断安装），但至少链路被替换时有一个确定的开关。
        expected = str(os.environ.get('PC_FRPC_SHA256') or '').strip().lower()
        if expected:
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                raise FrpError(
                    '发行包 sha256 校验失败：期望 ' + expected + '，实际 ' + actual
                )
        archive.write_bytes(content)
        with tarfile.open(archive, 'r:gz') as tar:
            member = _frpc_member(tar)
            if member is None:
                raise FrpError('发行包中未找到 frpc 二进制。')
            try:
                # data filter 会再拦一次绝对路径 / 链接 / 设备文件（3.11.4+）
                tar.extract(member, path=tmp, filter='data')
            except TypeError:  # pragma: no cover - 更老的 3.11 没有 filter 参数
                tar.extract(member, path=tmp)
            target = BIN_DIR / 'frpc'
            shutil.copyfile(Path(tmp) / member.name, target)
            target.chmod(0o755)
    return str(BIN_DIR / 'frpc')
