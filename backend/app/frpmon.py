"""通过只读 API 网关采集 frps 运行状态。

网关（``scripts/setup-frps-api-gateway.sh``）把 frps Dashboard 的只读 v2 API
包成 HTTPS + Bearer Token，面板只保存网关地址、令牌和网关的服务端证书，不保存
frps 的 Dashboard 口令。

**证书固定**：登记时脚本把自签证书一起发上来，这里把它当作唯一信任锚（OpenSSL
接受同一张叶子证书作为 trust anchor），所以不需要在面板上关掉 TLS 校验。登记
接口还要求 URL 的主机名等于该 frps 的地址（见 :func:`app.frpgateway.check_gateway_url`），
避免这个「面板主动发请求」的入口变成 SSRF。
"""
from __future__ import annotations

import asyncio
import logging
import ssl
import time
from typing import Any, Dict, List, Optional, Sequence

import httpx

from . import database, scheduler

logger = logging.getLogger(__name__)

#: 成功结果缓存 10 秒：前端按刷新间隔轮询，同一秒内多个请求不该打爆 frps。
CACHE_TTL = 10.0
#: 失败只缓存 5 秒：机器离线时用户修好后不该等一整轮。
FAIL_TTL = 5.0

_cache: Dict[str, tuple] = {}
#: 明细（客户端 / 代理 / 指标）单独一份缓存：轮询单机页时不必每次连三个接口。
_detail_cache: Dict[str, tuple] = {}


def invalidate(server_id: str) -> None:
    _cache.pop(str(server_id or ""), None)
    _detail_cache.pop(str(server_id or ""), None)


def _num(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _failure(message: str, url: str = "") -> Dict[str, Any]:
    return {
        "configured": bool(url),
        "connected": False,
        "url": url,
        "version": "",
        "clients": 0,
        "proxies": 0,
        "connections": 0,
        "traffic_in": 0,
        "traffic_out": 0,
        # 代理类型在失败时也保留空字典：前端不用区分「没这个字段」和「没有代理」
        "proxy_types": {},
        # 服务端配置同样给空字典：离线时前端按「未知」渲染，而不是画出一堆 0
        "config": {},
        # 证书到期信息由 probe 填；这里给空字典，前端字段形状保持一致
        "cert": {},
        "latency_ms": 0,
        "fetched_at": int(time.time()),
        "error": message,
    }


async def probe(
    server: Dict[str, Any], *, timeout: float = 4.0, force: bool = False
) -> Dict[str, Any]:
    """返回一台 frps 的网关状态 + 概览；未接入网关时 ``configured`` 为 False。"""
    sid = str(server.get("id") or "")
    url = str(server.get("gateway_url") or "").strip().rstrip("/")
    token = str(server.get("gateway_token") or "")
    if not url or not token:
        return {
            "configured": False,
            "connected": False,
            "url": "",
            "version": "",
            "clients": 0,
            "proxies": 0,
            "connections": 0,
            "traffic_in": 0,
            "traffic_out": 0,
            "proxy_types": {},
            "config": {},
            "cert": {},
            "latency_ms": 0,
            "fetched_at": int(time.time()),
            "error": "",
        }

    now = time.time()
    if force:
        _cache.pop(sid, None)
    hit = _cache.get(sid)
    if hit and hit[0] > now:
        return dict(hit[1])

    result = await _fetch(url, token, str(server.get("gateway_cert") or ""), timeout)
    # 证书到期信息与「这次连没连上」无关：面板存着登记时的那份证书，证书过期后
    # 正是靠它算出剩余天数 —— 服务端列表里每个节点旁的续期提示用它。
    result["cert"] = cert_info(str(server.get("gateway_cert") or ""))
    ttl = CACHE_TTL if result.get("connected") else FAIL_TTL
    _cache[sid] = (now + ttl, result)
    return dict(result)


class _GatewayError(Exception):
    """网关请求失败；``message`` 直接就是给用户看的那句话。"""


def _context(cert: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if cert.strip():
        try:
            ctx.load_verify_locations(cadata=cert)
        except (ssl.SSLError, ValueError) as exc:
            raise _GatewayError("网关证书无效，请重新安装网关") from exc
    return ctx


async def _request(
    url: str,
    token: str,
    cert: str,
    path: str,
    *,
    timeout: float,
    as_text: bool = False,
) -> Any:
    """带证书固定地读一条只读接口；所有失败都收敛成 _GatewayError。"""
    ctx = _context(cert)
    try:
        async with httpx.AsyncClient(
            verify=ctx, timeout=timeout, trust_env=False
        ) as client:
            resp = await client.get(
                f"{url}{path}",
                headers={"Authorization": f"Bearer {token}"},
            )
    except ssl.SSLCertVerificationError as exc:
        raise _GatewayError("网关证书校验失败（与登记时不一致，重装网关可重新登记）") from exc
    except httpx.TimeoutException as exc:
        raise _GatewayError("网关响应超时") from exc
    except httpx.ConnectError as exc:
        # httpx 把 TLS 握手失败包在 ConnectError 里，真正的原因在 __cause__。
        cause = exc.__cause__
        if isinstance(cause, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            raise _GatewayError("网关证书校验失败（与登记时不一致，重装网关可重新登记）") from exc
        raise _GatewayError("连不上网关") from exc
    except httpx.HTTPError as exc:
        raise _GatewayError("连不上网关") from exc

    if resp.status_code == 401:
        raise _GatewayError("网关令牌被拒绝（401）")
    if resp.status_code == 404:
        # 老版本 frps 没有 /api/v2/clients 这类接口：说清楚，别显示成「网络故障」
        raise _GatewayError("该 frps 版本不提供这个接口（HTTP 404）")
    if resp.status_code >= 400:
        raise _GatewayError(f"网关返回 HTTP {resp.status_code}")
    if as_text:
        return resp.text
    try:
        return resp.json()
    except ValueError as exc:
        raise _GatewayError("网关返回的不是有效 JSON") from exc


async def _fetch(
    url: str, token: str, cert: str, timeout: float
) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        payload = await _request(
            url, token, cert, "/api/v2/system/info", timeout=timeout
        )
    except _GatewayError as exc:
        return _failure(exc.args[0] if exc.args else "请求网关失败", url)
    except Exception as exc:  # noqa: BLE001 - 监控失败不能让页面 500
        logger.warning("frps 网关请求异常（%s）：%s", url, exc)
        return _failure("请求网关失败", url)

    if not isinstance(payload, dict):
        return _failure("网关返回的数据格式不对", url)
    result = parse_payload(payload, url)
    result["latency_ms"] = int((time.monotonic() - started) * 1000)
    return result


#: system/info 里原样透传的服务端配置。前端只做展示，不参与任何判定。
_CONFIG_FIELDS = (
    "bindPort",
    "vhostHTTPPort",
    "vhostHTTPSPort",
    "tcpmuxHTTPConnectPort",
    "kcpBindPort",
    "quicBindPort",
    "subdomainHost",
    "maxPoolCount",
    "maxPortsPerClient",
    "heartbeatTimeout",
    "allowPortsStr",
    "tlsForce",
)


def parse_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    raw = payload.get("config")
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in _CONFIG_FIELDS:
        value = raw.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = int(value)
        elif isinstance(value, str):
            out[key] = value[:256]
    return out


def parse_payload(payload: Dict[str, Any], url: str) -> Dict[str, Any]:
    """/api/v2/system/info 的回包 → 面板使用的扁平读数。

    独立成函数是为了能直接拿一份真实回包做测试，不必起 HTTPS 桩。

    网关（frps 自带 API）可能把结果包一层 ``{"code":200,"data":{...}}``：
    版本与 status 都在 data 里。只读顶层会把版本、客户端、流量全读成 0，
    面板上看着像「没数据」，其实数据一直都在。两种形状都要认。
    """
    body = payload.get("data")
    if isinstance(body, dict) and ("status" in body or "version" in body):
        payload = body
    status = payload.get("status")
    status = status if isinstance(status, dict) else {}
    types = status.get("proxyTypeCount")
    proxies = 0
    proxy_types: Dict[str, int] = {}
    if isinstance(types, dict):
        for key, value in types.items():
            count = _num(value)
            if count:
                proxy_types[str(key)[:32]] = count
                proxies += count

    return {
        "configured": True,
        "connected": True,
        "url": url,
        "version": str(payload.get("version") or "")[:64],
        "clients": _num(status.get("clientCounts")),
        "proxies": proxies,
        "connections": _num(status.get("curConns")),
        "traffic_in": _num(status.get("totalTrafficIn")),
        "traffic_out": _num(status.get("totalTrafficOut")),
        "proxy_types": proxy_types,
        "config": parse_config(payload),
        "latency_ms": 0,
        "fetched_at": int(time.time()),
        "error": "",
    }


def _paged(payload: Any) -> Dict[str, Any]:
    """v2 列表接口的回包：``{"code":200,"data":{"total":N,"items":[...]}}``。

    老版本可能直接把 items 放顶层，两种都认。
    """
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data
    if isinstance(payload.get("items"), list):
        return payload
    return {}


def _items(payload: Any) -> List[Dict[str, Any]]:
    """把「分页回包」或「已经摊平的 items 列表」统一成条目列表。

    ``_paged_items`` 翻完页返回的是 list，而单个回包是包裹结构；解析函数两种
    都要能吃，否则 detail() 里传 list 进来会被当成「没有 items」全部丢掉。
    """
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return [item for item in _paged(payload).get("items") or [] if isinstance(item, dict)]


async def _paged_items(
    url: str,
    token: str,
    cert: str,
    path: str,
    *,
    timeout: float,
    page_size: int = 200,
    max_items: int = 600,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    page = 1
    while page <= 10 and len(items) < max_items:
        payload = await _request(
            url,
            token,
            cert,
            f"{path}?page={page}&pageSize={page_size}",
            timeout=timeout,
        )
        data = _paged(payload)
        chunk = _items(payload)
        items.extend(chunk)
        total = _num(data.get("total"))
        if not chunk or len(chunk) < page_size or (total and len(items) >= total):
            break
        page += 1
    return items[:max_items]


def parse_clients(payload: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in _items(payload):
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "key": str(item.get("key") or item.get("clientID") or "")[:64],
                "user": str(item.get("user") or "")[:64],
                "version": str(item.get("version") or "")[:32],
                "hostname": str(item.get("hostname") or "")[:128],
                "client_ip": str(item.get("clientIP") or "")[:64],
                "online": bool(item.get("online", True)),
                "first_connected_at": _num(item.get("firstConnectedAt")),
                "last_connected_at": _num(item.get("lastConnectedAt")),
                "proxy_count": 0,
            }
        )
    return out


def _proxy_target(spec: Dict[str, Any], ptype: str) -> str:
    """把人最关心的那个标识取出来：远端端口或域名。"""
    detail = spec.get(ptype)
    if not isinstance(detail, dict):
        return ""
    port = _num(detail.get("remotePort"))
    if port:
        return str(port)
    domains = detail.get("customDomains")
    if isinstance(domains, list) and domains:
        return str(domains[0])[:128]
    sub = detail.get("subdomain")
    if sub:
        return str(sub)[:128]
    return ""


def parse_proxies(payload: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in _items(payload):
        if not isinstance(item, dict):
            continue
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        ptype = str(spec.get("type") or "")[:16]
        phase = str(status.get("phase") or "")[:16]
        out.append(
            {
                "name": str(item.get("name") or "")[:128],
                "type": ptype,
                "user": str(item.get("user") or "")[:64],
                "client_id": str(item.get("clientID") or "")[:64],
                "online": phase.lower() == "online",
                "phase": phase,
                "target": _proxy_target(spec, ptype),
                "cur_conns": _num(status.get("curConns")),
                "traffic_in": _num(status.get("todayTrafficIn")),
                "traffic_out": _num(status.get("todayTrafficOut")),
                "last_start_at": _num(status.get("lastStartAt")),
                "last_close_at": _num(status.get("lastCloseAt")),
            }
        )
    return out


#: 进程指标里我们真正会看的几个；其余（GC 细节、内存池）对运维判断没帮助。
def parse_metrics(text: str) -> Dict[str, Any]:
    """从 Prometheus 文本里挑出进程健康与 frps 计数。

    只取无标签的标量；``frp_server_*_counts`` 是带 name 标签的序列，需要求和。
    """
    scalars: Dict[str, float] = {}
    counts: Dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        try:
            name, value = line.rsplit(" ", 1)
            number = float(value)
        except ValueError:
            continue
        base = name.split("{", 1)[0]
        if base in (
            "frp_server_client_counts",
            "frp_server_connection_counts",
            "frp_server_proxy_counts",
            "frp_server_traffic_in",
            "frp_server_traffic_out",
        ):
            counts[base] = counts.get(base, 0.0) + number
        elif "{" not in name:
            scalars[base] = number

    def _pick(key: str) -> Optional[float]:
        value = scalars.get(key)
        return value if value is not None else None

    return {
        "goroutines": _pick("go_goroutines"),
        "threads": _pick("go_threads"),
        "heap_objects": _pick("go_memstats_heap_objects"),
        "mem_bytes": _pick("process_resident_memory_bytes"),
        "virtual_bytes": _pick("process_virtual_memory_bytes"),
        "open_fds": _pick("process_open_fds"),
        "max_fds": _pick("process_max_fds"),
        "cpu_seconds": _pick("process_cpu_seconds_total"),
        "start_time": _pick("process_start_time_seconds"),
        "client_counts": counts.get("frp_server_client_counts"),
        "connection_counts": counts.get("frp_server_connection_counts"),
        "proxy_counts": counts.get("frp_server_proxy_counts"),
        "traffic_in": counts.get("frp_server_traffic_in"),
        "traffic_out": counts.get("frp_server_traffic_out"),
    }


def cert_info(pem: str, now: Optional[float] = None) -> Dict[str, Any]:
    """网关证书的到期信息。解析不了就返回空字典（不影响监控读数）。"""
    if not str(pem or "").strip():
        return {}
    try:
        from cryptography import x509
    except Exception:  # noqa: BLE001 - 没装 cryptography 时静默降级
        return {}
    try:
        cert = x509.load_pem_x509_certificate(str(pem).encode("utf-8"))
    except ValueError:
        return {}
    try:
        expires = cert.not_valid_after_utc.timestamp()
    except AttributeError:  # 旧版 cryptography
        expires = cert.not_valid_after.timestamp()
    at = now if now is not None else time.time()
    try:
        subject = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        common = str(subject[0].value)[:128] if subject else ""
    except Exception:  # noqa: BLE001
        common = ""
    return {
        "expires_at": int(expires),
        "days": int((expires - at) // 86_400),
        "subject": common,
    }


async def detail(
    server: Dict[str, Any], *, timeout: float = 6.0, force: bool = False
) -> Dict[str, Any]:
    """一台服务端的明细：客户端、代理、进程指标与网关健康。

    与 :func:`probe` 分开：概览每 10 秒可刷，明细要连 2～3 个接口，只给单机页和
    5 分钟一次的采样作业用。每个接口独立失败：老版本 frps 没有 clients 接口时，
    代理列表照样能显示。
    """
    sid = str(server.get("id") or "")
    url = str(server.get("gateway_url") or "").strip().rstrip("/")
    token = str(server.get("gateway_token") or "")
    if not url or not token:
        return {
            "configured": False,
            "connected": False,
            "url": "",
            "version": "",
            "clients": [],
            "proxies": [],
            "metrics": {},
            "gateway": {},
            "config": {},
            "errors": {},
            "fetched_at": int(time.time()),
            "error": "",
        }

    now = time.time()
    if not force:
        hit = _detail_cache.get(sid)
        if hit and hit[0] > now:
            return dict(hit[1])

    cert = str(server.get("gateway_cert") or "")
    started = time.monotonic()
    result: Dict[str, Any] = {
        "configured": True,
        "connected": False,
        "url": url,
        "version": "",
        "clients": [],
        "proxies": [],
        "metrics": {},
        "gateway": {},
        "config": {},
        "errors": {},
        "fetched_at": int(now),
        "error": "",
    }

    try:
        payload = await _request(
            url, token, cert, "/api/v2/system/info", timeout=timeout
        )
        info = parse_payload(payload, url) if isinstance(payload, dict) else {}
        result["connected"] = bool(info.get("connected"))
        result["version"] = str(info.get("version") or "")
        result["config"] = info.get("config") or {}
        result["error"] = str(info.get("error") or "")
    except _GatewayError as exc:
        result["error"] = exc.args[0] if exc.args else "请求网关失败"
        _detail_cache[sid] = (now + FAIL_TTL, result)
        return dict(result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("frps 明细请求异常（%s）：%s", url, exc)
        result["error"] = "请求网关失败"
        _detail_cache[sid] = (now + FAIL_TTL, result)
        return dict(result)

    try:
        result["clients"] = parse_clients(
            await _paged_items(
                url, token, cert, "/api/v2/clients", timeout=timeout
            )
        )
    except _GatewayError as exc:
        result["errors"]["clients"] = exc.args[0] if exc.args else "读取客户端失败"
    except Exception as exc:  # noqa: BLE001
        logger.warning("frps 客户端列表异常（%s）：%s", url, exc)
        result["errors"]["clients"] = "读取客户端失败"

    try:
        result["proxies"] = parse_proxies(
            await _paged_items(
                url, token, cert, "/api/v2/proxies", timeout=timeout
            )
        )
    except _GatewayError as exc:
        result["errors"]["proxies"] = exc.args[0] if exc.args else "读取代理失败"
    except Exception as exc:  # noqa: BLE001
        logger.warning("frps 代理列表异常（%s）：%s", url, exc)
        result["errors"]["proxies"] = "读取代理失败"

    # 客户端卡片上的代理数：按 clientID 归并，省掉逐客户端再请求一次
    by_client: Dict[str, int] = {}
    for proxy in result["proxies"]:
        key = str(proxy.get("client_id") or "")
        if key:
            by_client[key] = by_client.get(key, 0) + 1
    for client in result["clients"]:
        client["proxy_count"] = by_client.get(str(client.get("key") or ""), 0)

    if server.get("gateway_metrics"):
        try:
            text = await _request(
                url,
                token,
                cert,
                "/metrics",
                timeout=timeout,
                as_text=True,
            )
            result["metrics"] = parse_metrics(text)
        except _GatewayError as exc:
            result["errors"]["metrics"] = exc.args[0] if exc.args else "读取指标失败"
        except Exception as exc:  # noqa: BLE001
            logger.warning("frps /metrics 异常（%s）：%s", url, exc)
            result["errors"]["metrics"] = "读取指标失败"

    gateway = {
        "latency_ms": int((time.monotonic() - started) * 1000),
        "metrics_enabled": bool(server.get("gateway_metrics")),
    }
    gateway.update(cert_info(cert, now))
    result["gateway"] = gateway
    _detail_cache[sid] = (now + CACHE_TTL, result)
    return dict(result)


async def probe_many(
    servers: List[Dict[str, Any]], *, timeout: float = 4.0
) -> Dict[str, Dict[str, Any]]:
    """并发探测多台服务端；单台失败不影响其它台。"""
    if not servers:
        return {}
    results = await asyncio.gather(
        *(probe(server, timeout=timeout) for server in servers),
        return_exceptions=True,
    )
    out: Dict[str, Dict[str, Any]] = {}
    for server, result in zip(servers, results):
        sid = str(server.get("id") or "")
        if isinstance(result, Exception):  # pragma: no cover - probe 自己兜了异常
            logger.warning("frps 网关探测失败（%s）：%s", sid, result)
            out[sid] = _failure("探测失败", str(server.get("gateway_url") or ""))
        else:
            out[sid] = result
    return out


# ---------------------------------------------------------------------------
# 历史采样与趋势
# ---------------------------------------------------------------------------
# 监控面板要画「流量趋势」和「连续在线时长」，但 frps 的 v2 API 只给当前快照：
# 累计流量是两个只增不减的计数器，连接数是瞬时值 —— 不自己按周期采一点，重启
# 页面就只剩一个孤立读数。这里用一张小表按分钟落点，采样作业注册在 main.py。
#
# 只采 8 个字段、每台服务端每分钟一行：7 天原始数据在一台机器上约 1 万行，
# 查询时再按区间抽稀到 240 点，前端拿到的永远是画得动的数据量。

#: 采样作业的默认周期（秒）。速率一律按相邻两点的真实时间差计算，
#: 管理员把作业频率改掉之后曲线不会失真。
SAMPLE_INTERVAL = 60
#: 调度器里的作业 id：查询「当前生效间隔」时用（管理员可改采样频率）。
JOB_ID = "frp_gateway_sample"
#: 原始采样保留 7 天；更久的历史用不上，留着只会让表无限长。
RETENTION = 7 * 86_400
#: 一次查询最多返回多少个点：700px 宽的曲线 240 点已经足够密。
MAX_POINTS = 240

#: 明细采样（客户端 / 代理 / 进程指标）每 5 分钟一轮：比概览稀，够画「突增」，
#: 也不至于让每台 frps 每分钟多挨三个请求。
DETAIL_INTERVAL = 300
DETAIL_JOB_ID = "frp_gateway_detail"
#: 代理级采样保留 72 小时：突增要和「昨天同时段」比，48 小时是下限。
PROXY_RETENTION = 72 * 3_600
#: 进程指标保留 7 天（每 5 分钟一行，一台一天 288 行）。
METRICS_RETENTION = 7 * 86_400
#: 单台服务端一次最多记多少条代理：极端情况下（几千条规则）截断，保住写入量。
PROXY_MAX_PER_SERVER = 400
#: 倍数展示封顶：超过这个倍数，通知里写「≥100×」。
#: 放大后的倍数（实测见过 17024×）不说明问题，写出来只会让人以为监控坏了；
#: 真正有意义的是绝对速率与增量，倍数只用来提示「确实反常」。
RATIO_DISPLAY_CAP = 100.0


def _step() -> int:
    """当前生效的采样间隔。

    间隔是可配置的，且会直接决定「多大的空隙算断档」：固守 60 秒的话，
    管理员把采样改成 5 分钟之后，每个点都会被判成断档，速率全是 0。
    """
    return max(scheduler.effective_interval(JOB_ID, SAMPLE_INTERVAL), 1)


def _rate_gap(step: Optional[int] = None) -> int:
    """相邻两点超过这个间隔就不算「连续」。

    取「当前间隔」与历史默认 60 秒的较大者：改过频率之后，库里早先按 60 秒
    采的点仍然算连续，不会因为一次配置变更让旧曲线整段归零。
    """
    base = step if step and step > 0 else _step()
    return max(base, SAMPLE_INTERVAL) * 3


SCHEMA = """
CREATE TABLE IF NOT EXISTS frp_gateway_sample (
    server_id   VARCHAR(64) NOT NULL,
    ts          BIGINT      NOT NULL,
    connected   TINYINT     NOT NULL DEFAULT 0,
    clients     INT         NOT NULL DEFAULT 0,
    proxies     INT         NOT NULL DEFAULT 0,
    connections INT         NOT NULL DEFAULT 0,
    traffic_in  BIGINT      NOT NULL DEFAULT 0,
    traffic_out BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (server_id, ts),
    KEY idx_frp_gateway_sample_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS frp_gateway_state (
    server_id    VARCHAR(64)  NOT NULL,
    connected    TINYINT      NOT NULL DEFAULT 0,
    online_since BIGINT       NOT NULL DEFAULT 0,
    last_seen    BIGINT       NOT NULL DEFAULT 0,
    version      VARCHAR(64)  NOT NULL DEFAULT '',
    last_error   VARCHAR(255) NOT NULL DEFAULT '',
    updated_at   BIGINT       NOT NULL DEFAULT 0,
    PRIMARY KEY (server_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS frp_gateway_proxy_sample (
    server_id   VARCHAR(64)  NOT NULL,
    proxy       VARCHAR(255) NOT NULL,
    ts          BIGINT       NOT NULL,
    traffic_in  BIGINT       NOT NULL DEFAULT 0,
    traffic_out BIGINT       NOT NULL DEFAULT 0,
    rate_in     BIGINT       NOT NULL DEFAULT 0,
    rate_out    BIGINT       NOT NULL DEFAULT 0,
    connections INT          NOT NULL DEFAULT 0,
    online      TINYINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (server_id, proxy, ts),
    KEY idx_frp_proxy_sample_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS frp_gateway_metrics_sample (
    server_id   VARCHAR(64) NOT NULL,
    ts          BIGINT      NOT NULL,
    cpu_seconds DOUBLE      NOT NULL DEFAULT 0,
    cpu_percent DOUBLE      NOT NULL DEFAULT 0,
    mem_bytes   BIGINT      NOT NULL DEFAULT 0,
    goroutines  INT         NOT NULL DEFAULT 0,
    open_fds    INT         NOT NULL DEFAULT 0,
    connections INT         NOT NULL DEFAULT 0,
    PRIMARY KEY (server_id, ts),
    KEY idx_frp_metrics_sample_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

_SAMPLE_COLUMNS = (
    "server_id",
    "ts",
    "connected",
    "clients",
    "proxies",
    "connections",
    "traffic_in",
    "traffic_out",
)
_STATE_COLUMNS = (
    "server_id",
    "connected",
    "online_since",
    "last_seen",
    "version",
    "last_error",
    "updated_at",
)

#: 上次清理时间（墙钟秒）。清理一天做一次就够，不必每分钟扫全表。
_last_purge = 0.0


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        await db.commit()


def _row_dict(row: Any) -> Dict[str, Any]:
    """Row → dict：下游只认识字段名，不关心驱动返回元组还是字典。"""
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}


async def _purge(ts: int, server_ids: Sequence[str] = ()) -> None:
    global _last_purge
    if _last_purge and ts - _last_purge < 3_600:
        return
    ids = [str(sid) for sid in server_ids if str(sid)]
    async with database.connect() as db:
        await db.execute(
            "DELETE FROM frp_gateway_sample WHERE ts < ?",
            (ts - RETENTION,),
        )
        # 服务端删掉后状态行没有查询会再读到，留着只会让表一直带着孤儿行
        if ids:
            marks = ", ".join("?" for _ in ids)
            await db.execute(
                f"DELETE FROM frp_gateway_state WHERE server_id NOT IN ({marks})",
                tuple(ids),
            )
        await db.commit()
    _last_purge = float(ts)


async def sample_once(now: Optional[float] = None) -> int:
    """采一轮网关读数并落库；返回写入的服务端台数。

    没接入网关（或没有服务端）时直接返回 0，调度器仍会照常唤醒它 —— 用户随时
    可能刚装好网关，作业不需要为此重注册。
    """
    from . import frp  # 延迟导入：frp 模块加载较重，且避免与路由层循环引用

    servers = [
        server
        for server in await frp.load_servers()
        if server.get("gateway_url") and server.get("gateway_token")
    ]
    if not servers:
        return 0

    step = _step()
    # 对齐到采样周期：同一周期内重复执行（手动补跑 / 多 worker）落同一行
    ts = int((now if now is not None else time.time()) // step * step)
    rate_gap = _rate_gap(step)
    results = await probe_many(servers)

    async with database.connect() as db:
        previous: Dict[str, Dict[str, Any]] = {}
        marks = ", ".join("?" for _ in servers)
        cursor = await db.execute(
            f"SELECT {', '.join(f'`{c}`' for c in _STATE_COLUMNS)} "
            f"FROM frp_gateway_state WHERE server_id IN ({marks})",
            tuple(str(server.get("id") or "") for server in servers),
        )
        for row in await cursor.fetchall():
            item = _row_dict(row)
            previous[str(item.get("server_id") or "")] = item

        samples: List[Dict[str, Any]] = []
        states: List[Dict[str, Any]] = []
        for server in servers:
            sid = str(server.get("id") or "")
            result = results.get(sid, {})
            connected = bool(result.get("connected"))
            old = previous.get(sid) or {}
            online_since = 0
            if connected:
                resumed = (
                    old.get("connected")
                    and ts - int(old.get("last_seen") or 0) <= rate_gap
                )
                online_since = int(old.get("online_since") or 0) if resumed else 0
                if not online_since:
                    online_since = ts
            samples.append(
                {
                    "server_id": sid,
                    "ts": ts,
                    "connected": 1 if connected else 0,
                    "clients": _num(result.get("clients")),
                    "proxies": _num(result.get("proxies")),
                    "connections": _num(result.get("connections")),
                    "traffic_in": _num(result.get("traffic_in")),
                    "traffic_out": _num(result.get("traffic_out")),
                }
            )
            states.append(
                {
                    "server_id": sid,
                    "connected": 1 if connected else 0,
                    "online_since": online_since,
                    "last_seen": ts,
                    "version": str(result.get("version") or "")[:64],
                    "last_error": str(result.get("error") or "")[:255],
                    "updated_at": ts,
                }
            )

        for table in ("frp_gateway_sample", "frp_gateway_state"):
            columns = _SAMPLE_COLUMNS if table == "frp_gateway_sample" else _STATE_COLUMNS
            rows = samples if table == "frp_gateway_sample" else states
            sql = database.upsert_sql(table, columns, ("server_id", "ts") if table.endswith("sample") else ("server_id",))
            await db.executemany(
                sql,
                [tuple(row.get(column) for column in columns) for row in rows],
            )
        await db.commit()

    await _purge(ts, [str(item["server_id"]) for item in samples])
    return len(samples)


def build_series(
    rows: Sequence[Dict[str, Any]],
    *,
    max_points: int = MAX_POINTS,
    rate_gap: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """把采样行变成曲线点：瞬时值取快照，累计流量差分成速率，再抽稀。

    抽稀按「桶」做：每桶的瞬时值取平均，流量速率用桶首尾的计数器差分，
    **不是**把每秒速率再平均 —— 后者会把一次突发摊平到整个桶里，长区间看起来
    永远是一条低平线。
    """
    points: List[Dict[str, Any]] = []
    prev: Optional[Dict[str, Any]] = None
    gap = rate_gap if rate_gap and rate_gap > 0 else SAMPLE_INTERVAL * 3
    for row in rows:
        total_in = _num(row.get("traffic_in"))
        total_out = _num(row.get("traffic_out"))
        rate_in = 0.0
        rate_out = 0.0
        if prev is not None and row.get("connected") and prev.get("connected"):
            dt = _num(row.get("ts")) - _num(prev.get("ts"))
            delta_in = total_in - _num(prev.get("traffic_in"))
            delta_out = total_out - _num(prev.get("traffic_out"))
            # 计数器回退 = frps 重启过；跨过停机间隙的差值同样不可信
            if 0 < dt <= gap and delta_in >= 0 and delta_out >= 0:
                rate_in = delta_in / dt
                rate_out = delta_out / dt
        points.append(
            {
                "ts": _num(row.get("ts")),
                "connected": bool(row.get("connected")),
                "clients": _num(row.get("clients")),
                "proxies": _num(row.get("proxies")),
                "connections": _num(row.get("connections")),
                "traffic_in": total_in,
                "traffic_out": total_out,
                "rate_in": round(rate_in, 1),
                "rate_out": round(rate_out, 1),
            }
        )
        prev = row

    if len(points) <= max_points:
        return points

    step = (len(points) + max_points - 1) // max_points
    out: List[Dict[str, Any]] = []
    for start in range(0, len(points), step):
        chunk = points[start : start + step]
        first, last = chunk[0], chunk[-1]
        dt = last["ts"] - first["ts"]
        delta_in = last["traffic_in"] - first["traffic_in"]
        delta_out = last["traffic_out"] - first["traffic_out"]
        rate_in = delta_in / dt if dt > 0 and delta_in >= 0 else 0.0
        rate_out = delta_out / dt if dt > 0 and delta_out >= 0 else 0.0
        out.append(
            {
                "ts": last["ts"],
                "connected": last["connected"],
                "clients": round(sum(p["clients"] for p in chunk) / len(chunk)),
                "proxies": round(sum(p["proxies"] for p in chunk) / len(chunk)),
                "connections": round(
                    sum(p["connections"] for p in chunk) / len(chunk)
                ),
                "traffic_in": last["traffic_in"],
                "traffic_out": last["traffic_out"],
                "rate_in": round(rate_in, 1),
                "rate_out": round(rate_out, 1),
            }
        )
    return out


def latest_point(
    rows: Sequence[Dict[str, Any]], *, rate_gap: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """最后一个原始采样点（不抽稀）。

    曲线可以按区间合并成桶，但卡片上的「实时下行 / 上行」不能拿桶均值冒充：
    7 天区间一个桶约 42 分钟，展示出来的会是半小时前的平均速率。
    """
    if not rows:
        return None
    points = build_series(
        rows,
        max_points=max(len(rows), 1),
        rate_gap=rate_gap,
    )
    return points[-1] if points else None


def summarize(
    rows: Sequence[Dict[str, Any]],
    *,
    checked_at: int,
    hours: int,
    step: int,
    rate_gap: int,
) -> Dict[str, Any]:
    """一段时间内的可用性、区间流量与采样健康度。

    口径说明（避免「在线率 99%」和「掉线三次」各说各话）：

    * 可用性按**已采到的点**算，缺失的点单独报 ``missing``。把缺失当离线会把
      「面板自己停了一小时」算成服务端故障，那是误报；反过来把缺失当在线则是
      漏报。
    * 连续 1 个点的掉线记 ``blips``（抖动），2 个点以上记 ``outages``（故障）。
      两者都计入 ``offline_seconds``，但处置动作不同。
    * 区间流量用相邻两个**都在线**的采样点做计数器差分，跨过停机间隙的差值
      不可信（frps 可能重启过），直接跳过。
    """
    start = checked_at - hours * 3_600
    empty: Dict[str, Any] = {
        "samples": 0,
        "expected": 0,
        "missing": 0,
        "coverage_start": 0,
        "online_samples": 0,
        "availability": None,
        "outages": 0,
        "blips": 0,
        "offline_seconds": 0,
        "last_offline_at": 0,
        "traffic_in": 0,
        "traffic_out": 0,
        "peak_in": 0,
        "peak_out": 0,
        "avg_in": 0,
        "avg_out": 0,
        "last_sample": 0,
        "sample_age": 0,
        "clients": 0,
        "proxies": 0,
        "connections": 0,
        "counter_in": 0,
        "counter_out": 0,
    }
    if not rows:
        return empty

    first_ts = max(_num(rows[0].get("ts")), start)
    last_ts = _num(rows[-1].get("ts"))
    expected = max(1, int((checked_at - first_ts) // max(step, 1)) + 1)
    online = sum(1 for row in rows if row.get("connected"))

    outages = 0
    blips = 0
    offline_seconds = 0
    last_offline = 0
    index = 0
    while index < len(rows):
        if rows[index].get("connected"):
            index += 1
            continue
        begin = index
        while index < len(rows) and not rows[index].get("connected"):
            index += 1
        length = index - begin
        span_start = _num(rows[begin].get("ts"))
        span_end = _num(rows[index].get("ts")) if index < len(rows) else checked_at
        offline_seconds += max(0, span_end - span_start)
        last_offline = span_start
        if length <= 1 and index < len(rows):
            blips += 1
        else:
            outages += 1

    total_in = 0
    total_out = 0
    peak_in = 0.0
    peak_out = 0.0
    connected_seconds = 0
    prev: Optional[Dict[str, Any]] = None
    for row in rows:
        if prev is not None and row.get("connected") and prev.get("connected"):
            dt = _num(row.get("ts")) - _num(prev.get("ts"))
            delta_in = _num(row.get("traffic_in")) - _num(prev.get("traffic_in"))
            delta_out = _num(row.get("traffic_out")) - _num(prev.get("traffic_out"))
            if 0 < dt <= rate_gap and delta_in >= 0 and delta_out >= 0:
                total_in += delta_in
                total_out += delta_out
                connected_seconds += dt
                peak_in = max(peak_in, delta_in / dt)
                peak_out = max(peak_out, delta_out / dt)
        prev = row

    last = rows[-1]
    return {
        "samples": len(rows),
        "expected": expected,
        "missing": max(0, expected - len(rows)),
        "coverage_start": first_ts,
        "online_samples": online,
        "availability": round(online * 100.0 / len(rows), 1),
        "outages": outages,
        "blips": blips,
        "offline_seconds": offline_seconds,
        "last_offline_at": last_offline,
        "traffic_in": total_in,
        "traffic_out": total_out,
        "peak_in": round(peak_in, 1),
        "peak_out": round(peak_out, 1),
        "avg_in": round(total_in / connected_seconds, 1) if connected_seconds else 0,
        "avg_out": round(total_out / connected_seconds, 1) if connected_seconds else 0,
        "last_sample": last_ts,
        "sample_age": max(0, checked_at - last_ts),
        "clients": _num(last.get("clients")),
        "proxies": _num(last.get("proxies")),
        "connections": _num(last.get("connections")),
        "counter_in": _num(last.get("traffic_in")),
        "counter_out": _num(last.get("traffic_out")),
    }


async def history(
    server_ids: Sequence[str], *, hours: int = 24, now: Optional[float] = None
) -> Dict[str, Any]:
    """按服务端返回一段时间内的曲线与在线状态。

    ``online`` 来自 :data:`frp_gateway_state`，不受查询区间限制：7 天窗口之外
    仍然能知道这台机器已经连续在线多久（面板观测口径）。
    """
    # 传字符串进来时按「一台」处理：否则 "cbef73c4…" 会被逐字符拆成十几个
    # 服务端 id，返回一堆空曲线，排查起来非常费劲。
    if isinstance(server_ids, str):
        server_ids = [server_ids]
    ids = [str(sid) for sid in server_ids if str(sid)]
    checked_at = int(now if now is not None else time.time())
    hours = min(max(int(hours), 1), 168)
    step = _step()
    rate_gap = _rate_gap(step)
    out: Dict[str, Any] = {
        "points": {sid: [] for sid in ids},
        "latest": {},
        "online": {},
        "summary": {},
        "hours": hours,
        "interval": step,
        "checked_at": checked_at,
    }
    if not ids:
        return out

    marks = ", ".join("?" for _ in ids)
    start = checked_at - hours * 3_600
    async with database.connect() as db:
        cursor = await db.execute(
            f"SELECT {', '.join(f'`{c}`' for c in _SAMPLE_COLUMNS)} "
            f"FROM frp_gateway_sample WHERE server_id IN ({marks}) AND ts >= ? "
            f"ORDER BY server_id, ts",
            (*ids, start),
        )
        rows = [_row_dict(row) for row in await cursor.fetchall()]
        cursor = await db.execute(
            f"SELECT {', '.join(f'`{c}`' for c in _STATE_COLUMNS)} "
            f"FROM frp_gateway_state WHERE server_id IN ({marks})",
            tuple(ids),
        )
        states = [_row_dict(row) for row in await cursor.fetchall()]

    grouped: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in ids}
    for row in rows:
        grouped.setdefault(str(row.get("server_id") or ""), []).append(row)
    for sid in ids:
        rows_sid = grouped.get(sid, [])
        out["points"][sid] = build_series(rows_sid, rate_gap=rate_gap)
        out["latest"][sid] = latest_point(rows_sid, rate_gap=rate_gap)
        out["summary"][sid] = summarize(
            rows_sid,
            checked_at=checked_at,
            hours=hours,
            step=step,
            rate_gap=rate_gap,
        )

    for state in states:
        sid = str(state.get("server_id") or "")
        if sid not in ids:
            continue
        last_seen = _num(state.get("last_seen"))
        connected = bool(state.get("connected"))
        stale = last_seen <= 0 or checked_at - last_seen > rate_gap
        out["online"][sid] = {
            # 掉线或数据过期时不给一个「还在涨」的在线时长
            "since": _num(state.get("online_since")) if connected and not stale else 0,
            "last_seen": last_seen,
            "connected": connected and not stale,
            "stale": stale,
            "version": str(state.get("version") or ""),
            "error": str(state.get("last_error") or ""),
        }
    return out


# ---------------------------------------------------------------------------
# 明细采样：客户端 / 代理 / 进程指标
# ---------------------------------------------------------------------------
# 概览每分钟只读 system/info（一个请求），明细三个接口、数据量也大，按 5 分钟
# 采一轮。代理级数据只留 72 小时：它存在的理由是回答「这条规则今天涨了多少、
# 和昨天同一时刻比是不是异常」，不是长期报表。
async def _gateway_servers() -> List[Dict[str, Any]]:
    from . import frp  # 延迟导入：与 sample_once 保持一致，避免循环引用

    return [
        server
        for server in await frp.load_servers()
        if server.get("gateway_url") and server.get("gateway_token")
    ]


async def sample_details_once(now: Optional[float] = None) -> Dict[str, int]:
    """采一轮客户端 / 代理 / 进程指标并落库；返回写入规模。"""
    servers = await _gateway_servers()
    if not servers:
        return {"servers": 0, "proxies": 0, "metrics": 0}

    ts = int(
        (now if now is not None else time.time()) // DETAIL_INTERVAL * DETAIL_INTERVAL
    )
    fetched = await asyncio.gather(
        *(detail(server, force=True) for server in servers),
        return_exceptions=True,
    )

    proxy_rows: List[tuple] = []
    metric_rows: List[tuple] = []
    sampled = 0
    async with database.connect() as db:
        ids = [str(server.get("id") or "") for server in servers]
        marks = ", ".join("?" for _ in ids)
        cursor = await db.execute(
            "SELECT server_id, proxy, ts, traffic_in, traffic_out "
            f"FROM frp_gateway_proxy_sample WHERE server_id IN ({marks}) "
            "AND ts >= ? AND ts < ?",
            (*ids, ts - 2 * DETAIL_INTERVAL, ts),
        )
        previous: Dict[tuple, Dict[str, Any]] = {}
        for row in await cursor.fetchall():
            item = _row_dict(row)
            key = (str(item.get("server_id") or ""), str(item.get("proxy") or ""))
            if _num(item.get("ts")) >= _num((previous.get(key) or {}).get("ts")):
                previous[key] = item

        cursor = await db.execute(
            "SELECT server_id, ts, cpu_seconds FROM frp_gateway_metrics_sample "
            f"WHERE server_id IN ({marks}) AND ts >= ? AND ts < ?",
            (*ids, ts - 2 * DETAIL_INTERVAL, ts),
        )
        prev_metrics: Dict[str, Dict[str, Any]] = {}
        for row in await cursor.fetchall():
            item = _row_dict(row)
            sid = str(item.get("server_id") or "")
            if _num(item.get("ts")) > _num((prev_metrics.get(sid) or {}).get("ts")):
                prev_metrics[sid] = item

        for server, data in zip(servers, fetched):
            if isinstance(data, Exception) or not isinstance(data, dict):
                continue
            if not data.get("connected"):
                continue
            sampled += 1
            sid = str(server.get("id") or "")

            for proxy in (data.get("proxies") or [])[:PROXY_MAX_PER_SERVER]:
                name = str(proxy.get("name") or "")[:255]
                if not name:
                    continue
                total_in = _num(proxy.get("traffic_in"))
                total_out = _num(proxy.get("traffic_out"))
                old = previous.get((sid, name)) or {}
                rate_in = 0
                rate_out = 0
                if old:
                    dt = ts - _num(old.get("ts"))
                    delta_in = total_in - _num(old.get("traffic_in"))
                    delta_out = total_out - _num(old.get("traffic_out"))
                    # frps 的 todayTraffic* 每天零点清零：跨零点的负差值按 0 处理，
                    # 否则会画出一次几十 MB/s 的假突发。
                    if 0 < dt <= 2 * DETAIL_INTERVAL and delta_in >= 0 and delta_out >= 0:
                        rate_in = int(delta_in / dt)
                        rate_out = int(delta_out / dt)
                proxy_rows.append(
                    (
                        sid,
                        name,
                        ts,
                        total_in,
                        total_out,
                        rate_in,
                        rate_out,
                        _num(proxy.get("cur_conns")),
                        1 if proxy.get("online") else 0,
                    )
                )

            metrics = data.get("metrics") or {}
            if metrics:
                cpu = metrics.get("cpu_seconds")
                cpu_percent = 0.0
                old_metric = prev_metrics.get(sid) or {}
                if cpu is not None and old_metric:
                    dt = ts - _num(old_metric.get("ts"))
                    delta = float(cpu) - float(old_metric.get("cpu_seconds") or 0)
                    if 0 < dt <= 2 * DETAIL_INTERVAL and delta >= 0:
                        cpu_percent = round(delta / dt * 100.0, 1)
                metric_rows.append(
                    (
                        sid,
                        ts,
                        float(cpu or 0),
                        cpu_percent,
                        _num(metrics.get("mem_bytes")),
                        _num(metrics.get("goroutines")),
                        _num(metrics.get("open_fds")),
                        _num(metrics.get("connection_counts")),
                    )
                )

        if proxy_rows:
            sql = database.upsert_sql(
                "frp_gateway_proxy_sample",
                (
                    "server_id",
                    "proxy",
                    "ts",
                    "traffic_in",
                    "traffic_out",
                    "rate_in",
                    "rate_out",
                    "connections",
                    "online",
                ),
                ("server_id", "proxy", "ts"),
            )
            await db.executemany(sql, proxy_rows)
        if metric_rows:
            sql = database.upsert_sql(
                "frp_gateway_metrics_sample",
                (
                    "server_id",
                    "ts",
                    "cpu_seconds",
                    "cpu_percent",
                    "mem_bytes",
                    "goroutines",
                    "open_fds",
                    "connections",
                ),
                ("server_id", "ts"),
            )
            await db.executemany(sql, metric_rows)
        await db.commit()

        await db.execute(
            "DELETE FROM frp_gateway_proxy_sample WHERE ts < ?",
            (ts - PROXY_RETENTION,),
        )
        await db.execute(
            "DELETE FROM frp_gateway_metrics_sample WHERE ts < ?",
            (ts - METRICS_RETENTION,),
        )
        await db.commit()

    return {
        "servers": sampled,
        "proxies": len(proxy_rows),
        "metrics": len(metric_rows),
    }


async def latest_health(server_id: str) -> Dict[str, Any]:
    """最近一条进程指标（含两次采样算出的 CPU%）。"""
    sid = str(server_id or "")
    if not sid:
        return {}
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT ts, cpu_percent, mem_bytes, goroutines, open_fds, connections "
            "FROM frp_gateway_metrics_sample WHERE server_id = ? "
            "ORDER BY ts DESC LIMIT 1",
            (sid,),
        )
        row = await cursor.fetchone()
    return _row_dict(row) if row else {}


async def client_drops(
    now: Optional[float] = None, *, minutes: int = 30, ratio: float = 0.6
) -> List[Dict[str, Any]]:
    """近半小时内客户端数明显下滑（当前 ≤ 峰值 60%）。"""
    checked = int(now if now is not None else time.time())
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT server_id, ts, clients, connected FROM frp_gateway_sample "
            "WHERE ts >= ? ORDER BY server_id, ts",
            (checked - minutes * 60,),
        )
        rows = [_row_dict(row) for row in await cursor.fetchall()]

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("server_id") or ""), []).append(row)

    out: List[Dict[str, Any]] = []
    for sid, series in grouped.items():
        last = series[-1]
        if not bool(last.get("connected")):
            continue  # 整台掉线由离线告警负责，不重复报
        peak = max(_num(row.get("clients")) for row in series)
        current = _num(last.get("clients"))
        if peak >= 2 and peak - current >= 1 and current <= peak * ratio:
            out.append(
                {
                    "server_id": sid,
                    "clients": current,
                    "peak": peak,
                    "ts": _num(last.get("ts")),
                }
            )
    return out


async def disconnect_streak(server_id: str, points: int = 3) -> int:
    """最近连续多少个采样点是断开的（从最新往回数）。"""
    sid = str(server_id or "")
    if not sid:
        return 0
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT connected FROM frp_gateway_sample WHERE server_id = ? "
            "ORDER BY ts DESC LIMIT ?",
            (sid, max(int(points), 1)),
        )
        rows = [_row_dict(row) for row in await cursor.fetchall()]
    streak = 0
    for row in rows:
        if bool(row.get("connected")):
            break
        streak += 1
    return streak


async def proxy_spikes(
    now: Optional[float] = None,
    *,
    threshold: float = 3.0,
    floor: int = 64 * 1_024,
    min_baseline: int = 16 * 1_024,
    min_delta: int = 512 * 1_024,
    window: int = 900,
) -> List[Dict[str, Any]]:
    """代理级流量突增：近 15 分钟速率 ≥ 昨日同时段 3 倍且 ≥ 64 KB/s。

    基线取「24 小时前的同一个窗口」，而不是全天均值 —— 白天和凌晨的流量差
    一个数量级，用全天均值做基线，每天上午都会误报一轮。

    倍数只是必要条件之一，还得过 ``min_baseline`` / ``min_delta`` 两道门槛：

    * ``min_baseline``：昨日基线本身太小时，倍数没有意义。实测过一条代理昨日
      同时段只有 3 个采样点、其中 2 个是 0，均值 1 KB/s，于是今天正常的
      17 MB/s 被算成「17024 倍」—— 数字吓人，结论却什么也没说明。
      基线低于这个量级一律不确认倍数（等价于「昨天没业务」）。
    * ``min_delta``：绝对增量太小也一样。半夜 2 KB/s → 90 KB/s 是 45 倍，
      但没有任何处置价值，报了只会让人把这类告警当背景噪音。

    返回项的 ``ratio`` 同时带上 ``ratio_capped``：调用方拿它渲染「≥100×」，
    避免把 17024 这种放大后的数字当成结论写进通知。
    """
    checked = int(now if now is not None else time.time())
    sql = (
        "SELECT server_id, proxy, AVG(rate_in) AS rate_in, "
        "AVG(rate_out) AS rate_out, COUNT(*) AS points "
        "FROM frp_gateway_proxy_sample "
        "WHERE ts BETWEEN ? AND ? AND online = 1 "
        "GROUP BY server_id, proxy"
    )
    async with database.connect() as db:
        cursor = await db.execute(sql, (checked - window, checked))
        current = [_row_dict(row) for row in await cursor.fetchall()]
        cursor = await db.execute(
            sql,
            (checked - 86_400 - window, checked - 86_400),
        )
        baseline = {
            (str(row.get("server_id") or ""), str(row.get("proxy") or "")): row
            for row in (_row_dict(item) for item in await cursor.fetchall())
        }

    out: List[Dict[str, Any]] = []
    for row in current:
        key = (str(row.get("server_id") or ""), str(row.get("proxy") or ""))
        base = baseline.get(key)
        if not base or _num(base.get("points")) < 1:
            continue
        for direction, field in (("in", "rate_in"), ("out", "rate_out")):
            rate = float(row.get(field) or 0)
            ref = float(base.get(field) or 0)
            if ref < min_baseline or rate < floor or rate < ref * threshold:
                continue
            if rate - ref < min_delta:
                continue
            ratio = rate / ref
            out.append(
                {
                    "server_id": key[0],
                    "proxy": key[1],
                    "direction": direction,
                    "rate": round(rate),
                    "baseline": round(ref),
                    "delta": round(rate - ref),
                    "ratio": round(ratio, 1),
                    # 展示用：超过 100 倍就写「≥100×」，不把 17024 当结论
                    "ratio_capped": round(min(ratio, RATIO_DISPLAY_CAP), 1),
                    "ratio_overflow": ratio > RATIO_DISPLAY_CAP,
                }
            )
    out.sort(key=lambda item: item["rate"], reverse=True)
    return out[:5]
