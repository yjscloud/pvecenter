"""frps 只读 API 网关安装脚本的分发。

两个端点分工：

* ``GET /api/frp/gateway/install-command`` —— 管理员点「复制安装网关」时取；
* ``GET /api/frp/gateway/install.sh`` —— frps 主机上 curl 的那个地址，必须匿名。

脚本本体不做任何渲染，所以这里直接拿仓库里的文件逐字节比对 —— 哪天有人在
路由里「顺手拼一段」就会红。
"""
from __future__ import annotations

import asyncio
import datetime
import ipaddress
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app import frp, frpgateway, frpmon  # noqa: E402
from test_api_routes import api, auth_headers, user_with_permissions  # noqa: E402,F401

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "setup-frps-api-gateway.sh"
)


def test_install_command_is_admin_only(api) -> None:
    assert api.get("/api/frp/gateway/install-command").status_code == 401

    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer")
    assert api.get("/api/frp/gateway/install-command", headers=viewer).status_code == 403

    resp = api.get("/api/frp/gateway/install-command", headers=auth_headers(api))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["url"].endswith("/api/frp/gateway/install.sh")
    # 命令用命令替换而不是管道：下载中断时不会执行半截脚本（见 frpgateway 注释）
    assert body["command"] == f'sudo bash -c "$(curl -fsSL \'{body["url"]}\')"'
    assert body["script"]["available"] is True
    assert len(body["script"]["sha256"]) == 16


def test_command_uses_configured_panel_url(api) -> None:
    """命令里的地址取「设置 → 对外地址」：管理员从内网打开面板时也不会拼错。"""
    admin = auth_headers(api)
    saved = api.put(
        "/api/config/panel-url",
        headers=admin,
        json={"url": "https://panel.example.com"},
    )
    assert saved.status_code == 200, saved.text

    body = api.get("/api/frp/gateway/install-command", headers=admin).json()
    assert body["url"] == "https://panel.example.com/api/frp/gateway/install.sh"


def test_install_script_is_public_and_served_verbatim(api) -> None:
    resp = api.get("/api/frp/gateway/install.sh")
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    # 原样下发：不渲染、不追加参数（脚本只有仓库这一份）
    assert resp.text.encode() == SCRIPT.read_bytes()


def test_missing_script_reports_a_runnable_error(api, monkeypatch) -> None:
    """没带脚本的部署也要回「bash 能执行」的说明，而不是一段 JSON。"""
    monkeypatch.setattr(frpgateway, "script_file", lambda: None)

    script = api.get("/api/frp/gateway/install.sh")
    assert script.status_code == 200
    assert "没有附带网关脚本" in script.text
    assert "exit 1" in script.text

    command = api.get("/api/frp/gateway/install-command", headers=auth_headers(api))
    assert command.status_code == 503


# ---------------------------------------------------------------------------
# 安装 → 自动登记 → 面板采集
# ---------------------------------------------------------------------------
def _server(api, addr: str = "frp.example.com") -> tuple:
    admin = auth_headers(api)
    resp = api.post(
        "/api/frp/servers",
        headers=admin,
        json={"name": "gw", "server_addr": addr, "server_port": 7000},
    )
    assert resp.status_code == 200, resp.text
    return admin, resp.json()["id"]


def _cert_pem(host: str) -> str:
    """生成一张自签叶子证书（面板登记时只校验格式与有效期）。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    try:
        san = [x509.IPAddress(ipaddress.ip_address(host))]
    except ValueError:
        san = [x509.DNSName(host)]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _enroll(api, admin: dict, sid: str) -> dict:
    resp = api.post(f"/api/frp/servers/{sid}/gateway/enrollment", headers=admin)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_enrollment_command_is_bound_to_server(api) -> None:
    admin, sid = _server(api)
    body = _enroll(api, admin, sid)
    assert body["server_id"] == sid
    assert body["gateway_url"] == "https://frp.example.com:9443"
    assert body["gateway_url"] in body["command"]
    assert "--register-url" in body["command"]
    assert "--register-code" in body["command"]
    # 命令不带交互参数：nginx 未运行时脚本会自己启动，reload 失败会重启
    assert "--start-nginx" not in body["command"]
    assert "--no-register" not in body["command"]
    # 登记码只能解出这一台；别把别的服务端 id 带进去
    verdict = frpgateway.verify_enroll_code(body["code"])
    assert verdict is not None and verdict[0] == sid


def test_enrollment_requires_admin(api) -> None:
    admin, sid = _server(api)
    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer3")
    assert (
        api.post(f"/api/frp/servers/{sid}/gateway/enrollment", headers=viewer).status_code
        == 403
    )


def test_register_stores_gateway_and_hides_secrets(api) -> None:
    admin, sid = _server(api, "127.0.0.1")
    code = _enroll(api, admin, sid)["code"]
    token = "a" * 32
    cert = _cert_pem("127.0.0.1")

    resp = api.post(
        "/api/frp/gateway/register",
        data={
            "code": code,
            "url": "https://127.0.0.1:9",
            "token": token,
            "cert": cert,
            "metrics": "1",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["server_id"] == sid

    row = next(
        s
        for s in api.get("/api/frp/servers", headers=admin).json()["servers"]
        if s["id"] == sid
    )
    assert row["gateway_set"] is True
    assert row["gateway_url"] == "https://127.0.0.1:9"
    assert row["gateway_metrics"] is True
    # 令牌与证书永远不下发
    assert "gateway_token" not in row
    assert "gateway_cert" not in row

    # 普通用户连网关字段都看不到
    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer4")
    viewer_row = next(
        s
        for s in api.get("/api/frp/servers", headers=viewer).json()["servers"]
        if s["id"] == sid
    )
    assert "gateway_url" not in viewer_row


def test_register_rejects_foreign_host_and_bad_code(api) -> None:
    admin, sid = _server(api, "127.0.0.1")
    code = _enroll(api, admin, sid)["code"]
    base = {
        "code": code,
        "url": "https://127.0.0.1:9",
        "token": "b" * 32,
        "cert": _cert_pem("127.0.0.1"),
        "metrics": "0",
    }

    # 主机名必须是这台 frps 的地址：否则匿名登记接口就成了 SSRF 入口
    assert (
        api.post("/api/frp/gateway/register", data={**base, "url": "https://evil.example.com:9443"}).status_code
        == 400
    )
    # 令牌格式（脚本只生成 16-32 位）
    assert (
        api.post("/api/frp/gateway/register", data={**base, "token": "short"}).status_code
        == 400
    )
    # 过期码
    expired = frpgateway.issue_enroll_code(
        sid, ttl=60, now=int(time.time()) - 3600
    )
    assert (
        api.post("/api/frp/gateway/register", data={**base, "code": expired}).status_code
        == 400
    )
    # 篡改码
    assert (
        api.post("/api/frp/gateway/register", data={**base, "code": code + "x"}).status_code
        == 400
    )


def test_monitors_are_admin_only_and_report_offline(api) -> None:
    admin, sid = _server(api, "127.0.0.1")
    code = _enroll(api, admin, sid)["code"]
    api.post(
        "/api/frp/gateway/register",
        data={
            "code": code,
            "url": "https://127.0.0.1:9",
            "token": "c" * 32,
            "cert": _cert_pem("127.0.0.1"),
        },
    )

    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer5")
    assert api.get("/api/frp/gateway/monitors", headers=viewer).status_code == 403

    body = api.get("/api/frp/gateway/monitors", headers=admin).json()
    item = body["monitors"][sid]
    assert item["configured"] is True
    assert item["connected"] is False
    assert item["error"]


def test_monitors_parse_system_info(api, monkeypatch) -> None:
    admin, sid = _server(api, "127.0.0.1")
    code = _enroll(api, admin, sid)["code"]
    api.post(
        "/api/frp/gateway/register",
        data={
            "code": code,
            "url": "https://127.0.0.1:9",
            "token": "d" * 32,
            "cert": _cert_pem("127.0.0.1"),
        },
    )
    frpmon.invalidate(sid)

    async def fake_fetch(url: str, token: str, cert: str, timeout: float):
        return {
            "configured": True,
            "connected": True,
            "url": url,
            "version": "0.72.0",
            "clients": 3,
            "proxies": 5,
            "connections": 7,
            "traffic_in": 1024,
            "traffic_out": 2048,
            "fetched_at": int(time.time()),
            "error": "",
        }

    monkeypatch.setattr(frpmon, "_fetch", fake_fetch)
    item = api.get("/api/frp/gateway/monitors", headers=admin).json()["monitors"][sid]
    assert item["connected"] is True
    assert item["version"] == "0.72.0"
    assert (item["clients"], item["proxies"], item["connections"]) == (3, 5, 7)
    assert (item["traffic_in"], item["traffic_out"]) == (1024, 2048)


# ---------------------------------------------------------------------------
# 零输入添加服务端：建机券 → 脚本上报地址/端口/token → 面板自动建记录
# ---------------------------------------------------------------------------
def _auto_enroll(api, admin: dict, **body) -> dict:
    resp = api.post(
        "/api/frp/gateway/enrollment", headers=admin, json=body or None
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auto_form(code: str, addr: str = "203.0.113.9", **over) -> dict:
    data = {
        "code": code,
        "url": f"https://{addr}:9443",
        "token": "f" * 32,
        "cert": _cert_pem(addr),
        "metrics": "1",
        "addr": addr,
        "port": "7000",
        "frp_token": "frp-auth-token",
        "name": "hk-edge-1",
    }
    data.update(over)
    return data


def test_auto_enrollment_creates_server_and_is_idempotent(api) -> None:
    admin = auth_headers(api)
    body = _auto_enroll(api, admin)
    # 建机券不知道地址：命令里不能带 --gateway-url（否则会绑死一个猜的地址）
    assert "--gateway-url" not in body["command"]
    assert frpgateway.verify_enroll_code(body["code"])[0] == ""

    first = api.post("/api/frp/gateway/register", data=_auto_form(body["code"]))
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["created"] is True
    sid = payload["server_id"]

    rows = api.get("/api/frp/servers", headers=admin).json()["servers"]
    row = next(s for s in rows if s["id"] == sid)
    assert row["server_addr"] == "203.0.113.9"
    assert row["server_port"] == 7000
    assert row["name"] == "hk-edge-1"
    assert row["token_set"] is True
    assert row["gateway_set"] is True
    assert row["gateway_metrics"] is True
    assert "gateway_token" not in row

    # 重跑同一条命令 = 幂等更新，不造重复节点
    again = api.post("/api/frp/gateway/register", data=_auto_form(body["code"]))
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False
    assert again.json()["server_id"] == sid
    assert len(api.get("/api/frp/servers", headers=admin).json()["servers"]) == 1


def test_auto_enrollment_install_frps_flag(api) -> None:
    admin = auth_headers(api)
    # 打开「自动安装 / 更新 frps」：命令尾部带 --install-frps
    body = _auto_enroll(api, admin, install_frps=True)
    assert body["install_frps"] is True
    assert body["command"].rstrip().endswith("--install-frps")
    # 默认不带：不打开开关时脚本绝不碰主机上的 frps
    plain = _auto_enroll(api, admin)
    assert plain["install_frps"] is False
    assert "--install-frps" not in plain["command"]


def test_auto_enrollment_rejects_dangerous_or_mismatched_addr(api) -> None:
    admin = auth_headers(api)
    code = _auto_enroll(api, admin)["code"]

    def post(**over):
        return api.post("/api/frp/gateway/register", data=_auto_form(code, **over))

    # 回环 / 云元数据（链路本地）：匿名接口绝不能让面板去连它们
    assert post(addr="127.0.0.1").status_code == 400
    assert post(addr="169.254.169.254").status_code == 400
    # 网关地址的主机名必须等于上报的地址（否则等于 SSRF）
    assert post(url="https://evil.example.com:9443").status_code == 400
    # 端口必须是数字且在范围内
    assert post(port="70000").status_code == 400
    assert post(port="abc").status_code == 400
    # 协议必须是 https
    assert post(url="http://203.0.113.9:9443").status_code == 400
    # 以上全部失败后不该留下任何记录
    assert api.get("/api/frp/servers", headers=admin).json()["servers"] == []


def test_auto_enrollment_requires_admin_and_valid_code(api) -> None:
    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer6")
    assert api.post("/api/frp/gateway/enrollment", headers=viewer).status_code == 403

    admin = auth_headers(api)
    code = _auto_enroll(api, admin)["code"]
    expired = frpgateway.issue_enroll_code("", ttl=60, now=int(time.time()) - 3600)
    assert (
        api.post("/api/frp/gateway/register", data=_auto_form(expired)).status_code
        == 400
    )
    assert (
        api.post("/api/frp/gateway/register", data=_auto_form(code + "x")).status_code
        == 400
    )
    assert api.get("/api/frp/servers", headers=admin).json()["servers"] == []



# ---------------------------------------------------------------------------
# 监控趋势：累计流量 → 速率、断档归零、抽稀
# ---------------------------------------------------------------------------
def test_parse_payload_counts_proxy_types() -> None:
    item = frpmon.parse_payload(
        {
            "version": "0.72.0",
            "status": {
                "clientCounts": 2,
                "curConns": 4,
                "totalTrafficIn": 10,
                "totalTrafficOut": 20,
                "proxyTypeCount": {"tcp": 3, "udp": 2, "http": 0},
            },
        },
        "https://203.0.113.9:9443",
    )
    # 0 值的类型不占环形图的图例，但代理总数仍以各类型之和为准
    assert item["proxy_types"] == {"tcp": 3, "udp": 2}
    assert item["proxies"] == 5
    assert (item["clients"], item["connections"]) == (2, 4)


def test_parse_payload_unwraps_gateway_envelope() -> None:
    """真实回包外面还有一层 code/data（见网关对称的 system/info 转发）。

    只读顶层会把所有读数读成 0：面板显示「已连接」但版本为空、流量是 0。
    """
    item = frpmon.parse_payload(
        {
            "code": 200,
            "msg": "success",
            "data": {
                "version": "0.72.0",
                "status": {
                    "clientCounts": 2,
                    "curConns": 4,
                    "totalTrafficIn": 1_922_581,
                    "totalTrafficOut": 59_136_535,
                    "proxyTypeCount": {"http": 2, "https": 5, "tcp": 5},
                },
            },
        },
        "https://203.0.113.9:9443",
    )
    assert item["version"] == "0.72.0"
    assert (item["clients"], item["connections"]) == (2, 4)
    assert item["proxies"] == 12
    assert item["traffic_in"] == 1_922_581
    assert item["traffic_out"] == 59_136_535
    assert item["proxy_types"] == {"http": 2, "https": 5, "tcp": 5}


def _point(ts: int, **over: object) -> dict:
    row = {
        "ts": ts,
        "connected": True,
        "clients": 1,
        "proxies": 1,
        "connections": 1,
        "traffic_in": 0,
        "traffic_out": 0,
    }
    row.update(over)
    return row


def test_build_series_turns_counters_into_rates() -> None:
    points = frpmon.build_series(
        [
            _point(60, traffic_in=1_000, traffic_out=2_000),
            _point(120, traffic_in=1_600, traffic_out=2_600),
            _point(180, traffic_in=2_200, traffic_out=3_200),
        ]
    )
    assert [p["rate_in"] for p in points] == [0.0, 10.0, 10.0]
    assert [p["rate_out"] for p in points] == [0.0, 10.0, 10.0]
    # 累计值保留原样，卡片上的「累计流量」直接用最后一个点
    assert points[-1]["traffic_in"] == 2_200


def test_build_series_zeroes_rates_across_gaps_and_resets() -> None:
    points = frpmon.build_series(
        [
            _point(60, traffic_in=1_000),
            # 中间停了 3 分钟：差值不能摊成「这段时间一直在跑」
            _point(300, traffic_in=9_000),
            # frps 重启，计数器回退
            _point(360, traffic_in=500),
        ],
        rate_gap=180,
    )
    assert [p["rate_in"] for p in points] == [0.0, 0.0, 0.0]


def test_build_series_downsamples_but_keeps_tail() -> None:
    rows = [
        _point(60 * i, traffic_in=60 * i, clients=i % 5) for i in range(1, 101)
    ]
    points = frpmon.build_series(rows, max_points=10)
    assert len(points) <= 10
    assert points[-1]["ts"] == rows[-1]["ts"]
    assert points[-1]["traffic_in"] == rows[-1]["traffic_in"]


def test_gateway_history_is_admin_only(api, monkeypatch) -> None:
    viewer = user_with_permissions(api, ["frp.view"], "gw-viewer7")
    assert api.get("/api/frp/gateway/history", headers=viewer).status_code == 403

    async def fake_history(server_ids, *, hours=24, now=None):
        return {
            "points": {sid: [] for sid in server_ids},
            "online": {},
            "hours": hours,
            "interval": 60,
            "checked_at": 0,
        }

    monkeypatch.setattr(frpmon, "history", fake_history)
    admin = auth_headers(api)
    resp = api.get("/api/frp/gateway/history?hours=6", headers=admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["hours"] == 6
    # 越界区间由 FastAPI 参数校验挡下，不落到查询层
    assert api.get("/api/frp/gateway/history?hours=0", headers=admin).status_code == 422


def test_latest_point_keeps_raw_rate_for_long_ranges() -> None:
    """卡片上的实时速率取最后一个原始点，不能被长区间抽稀成桶均值。"""
    rows = [_point(60 * i, traffic_in=0) for i in range(1, 181)]
    rows[-1]["traffic_in"] = 120_000  # 最后 60 秒跑了 120 KB

    assert frpmon.latest_point(rows)["rate_in"] == 2000.0
    # 同样一批点画成 10 个桶时，最后一个桶把突发摊平了
    assert frpmon.build_series(rows, max_points=10)[-1]["rate_in"] < 500


# ---------------------------------------------------------------------------
# 明细：客户端 / 代理 / 进程指标 / 证书
# ---------------------------------------------------------------------------
CLIENTS_ENVELOPE = {
    "code": 200,
    "msg": "success",
    "data": {
        "total": 2,
        "page": 1,
        "pageSize": 50,
        "items": [
            {
                "key": "3d78a1dbe6f845fe",
                "user": "",
                "clientID": "3d78a1dbe6f845fe",
                "version": "0.71.1",
                "hostname": "pve",
                "clientIP": "120.230.122.29",
                "online": True,
                "firstConnectedAt": 1_796_515_089,
                "lastConnectedAt": 1_796_515_089,
            },
            {
                "key": "5bf268a5a33e4a23",
                "clientID": "5bf268a5a33e4a23",
                "version": "0.72.0",
                "hostname": "pvecenter",
                "clientIP": "112.94.130.86",
                "online": False,
            },
        ],
    },
}

PROXIES_ENVELOPE = {
    "code": 200,
    "data": {
        "total": 2,
        "items": [
            {
                "name": "pve3-pvecenter",
                "user": "",
                "clientID": "3d78a1dbe6f845fe",
                "spec": {"type": "https", "https": {"customDomains": ["frp.example.com"]}},
                "status": {
                    "phase": "online",
                    "curConns": 1,
                    "todayTrafficIn": 2_483_563,
                    "todayTrafficOut": 58_948_248,
                    "lastStartAt": 1_796_515_089,
                    "lastCloseAt": 0,
                },
            },
            {
                "name": "admin_tunnel-1",
                "clientID": "5bf268a5a33e4a23",
                "spec": {"type": "tcp", "tcp": {"remotePort": 40001}},
                "status": {"phase": "waiting", "curConns": 0},
            },
        ],
    },
}


def test_parse_clients_accepts_envelope_and_flat_list() -> None:
    """detail() 传进来的是翻页后的 list，单个回包是包裹结构 —— 两种都得认。

    只认包裹结构时 list 会被判成「没有 items」，详情页永远是 0 个客户端。
    """
    wrapped = frpmon.parse_clients(CLIENTS_ENVELOPE)
    assert [c["key"] for c in wrapped] == ["3d78a1dbe6f845fe", "5bf268a5a33e4a23"]
    assert wrapped[0]["hostname"] == "pve"
    assert wrapped[1]["online"] is False

    flat = frpmon.parse_clients(CLIENTS_ENVELOPE["data"]["items"])
    assert flat == wrapped
    assert frpmon.parse_clients([]) == []
    assert frpmon.parse_clients({}) == []


def test_parse_proxies_picks_target_and_status() -> None:
    proxies = frpmon.parse_proxies(PROXIES_ENVELOPE)
    https, tcp = proxies
    assert (https["type"], https["online"], https["phase"]) == ("https", True, "online")
    # 域名类代理展示域名，端口类展示端口
    assert https["target"] == "frp.example.com"
    assert https["traffic_out"] == 58_948_248
    assert (tcp["target"], tcp["online"]) == ("40001", False)
    # 摊平后的 list 也能解析（detail() 里传的就是它）
    assert frpmon.parse_proxies(PROXIES_ENVELOPE["data"]["items"]) == proxies


def test_parse_metrics_sums_labelled_counts() -> None:
    text = "\n".join(
        [
            "# HELP go_goroutines Number of goroutines.",
            "go_goroutines 49",
            "process_resident_memory_bytes 2.351104e+07",
            "process_open_fds 19",
            "process_max_fds 1048576",
            "process_cpu_seconds_total 123.5",
            'frp_server_client_counts{name="pve"} 1',
            'frp_server_client_counts{name="pvecenter"} 1',
            'frp_server_proxy_counts{name="pve3-pvecenter",type="https"} 1',
            'frp_server_connection_counts{name="pve3-pvecenter"} 3',
            "frp_server_traffic_in 1922581",
            "frp_server_traffic_out 59136535",
        ]
    )
    metrics = frpmon.parse_metrics(text)
    assert metrics["goroutines"] == 49
    assert metrics["mem_bytes"] == 2.351104e07
    assert metrics["open_fds"] == 19
    assert metrics["max_fds"] == 1048576
    assert metrics["cpu_seconds"] == 123.5
    assert metrics["client_counts"] == 2
    assert metrics["proxy_counts"] == 1
    assert metrics["connection_counts"] == 3
    assert metrics["traffic_out"] == 59136535
    # 不认识的指标不往面板上带
    assert "go_threads" not in metrics or metrics["go_threads"] is None


def test_cert_info_reports_days_and_subject() -> None:
    info = frpmon.cert_info(_cert_pem("gw.example.com"))
    assert info["subject"] == "gw.example.com"
    assert 0 <= info["days"] <= 1
    # 解析不了就返回空字典，不能把监控读数一起带崩
    assert frpmon.cert_info("not a certificate") == {}
    assert frpmon.cert_info("") == {}


# ---------------------------------------------------------------------------
# 可用性汇总：缺失、抖动、故障与区间流量
# ---------------------------------------------------------------------------
def test_summarize_counts_blip_and_skips_traffic_across_gap() -> None:
    rows = [
        _point(1000, traffic_in=0, traffic_out=0),
        _point(1060, traffic_in=600, traffic_out=1200),
        _point(1120, connected=False, traffic_in=60_000, traffic_out=60_000),
        _point(1180, traffic_in=60_100, traffic_out=60_100),
        _point(1240, traffic_in=60_200, traffic_out=60_200),
        _point(1300, traffic_in=60_300, traffic_out=60_300),
    ]
    summary = frpmon.summarize(
        rows, checked_at=1300, hours=1, step=60, rate_gap=180
    )
    assert summary["samples"] == 6
    assert summary["expected"] == 6
    assert summary["missing"] == 0
    assert summary["availability"] == 83.3
    # 单个点断开算抖动，不算故障
    assert (summary["blips"], summary["outages"]) == (1, 0)
    assert summary["offline_seconds"] == 60
    assert summary["last_offline_at"] == 1120
    # 跨过停机间隙的计数器差值不可信：1000→1060 与 1180→1240→1300 三段计入，
    # 中间两段（连通点 → 断开点、断开点 → 连通点）跳过
    assert summary["traffic_in"] == 800
    assert summary["avg_in"] == round(800 / 180, 1)
    assert summary["peak_in"] == round(600 / 60, 1)
    assert summary["sample_age"] == 0


def test_summarize_counts_missing_points_and_long_outage() -> None:
    # 起点在 1 小时窗口之外：expected 按 60 个点算，采到 4 个 → 有缺失
    rows = [
        _point(6460, connected=False),
        _point(6520, connected=False),
        _point(6580, connected=True),
        _point(6640, connected=True),
    ]
    summary = frpmon.summarize(
        rows, checked_at=10000, hours=1, step=60, rate_gap=180
    )
    assert summary["expected"] == 60
    assert summary["samples"] == 4
    assert summary["missing"] == 56
    assert summary["availability"] == 50.0
    # 连续两个点才算一次故障
    assert (summary["blips"], summary["outages"]) == (0, 1)
    assert summary["offline_seconds"] == 120

    empty = frpmon.summarize([], checked_at=7180, hours=1, step=60, rate_gap=180)
    assert empty["samples"] == 0
    assert empty["availability"] is None
    assert empty["missing"] == 0


def test_summarize_reports_sample_health() -> None:
    rows = [_point(60 * i, clients=2, proxies=12, connections=3) for i in range(1, 5)]
    summary = frpmon.summarize(
        rows, checked_at=60 * 4 + 120, hours=1, step=60, rate_gap=180
    )
    # 面板自己停了 2 分钟：missing 是采样健康度，不是可用率
    assert summary["missing"] == 2
    assert summary["availability"] == 100.0
    assert summary["sample_age"] == 120
    assert (summary["clients"], summary["proxies"], summary["connections"]) == (2, 12, 3)


# ---------------------------------------------------------------------------
# 流量突增：与昨日同时段比较
# ---------------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, rows) -> None:
        self._rows = rows

    async def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, batches) -> None:
        self._batches = list(batches)
        self.calls = 0

    async def execute(self, sql, params=()):
        self.calls += 1
        return _FakeCursor(self._batches.pop(0))


class _FakeConnect:
    def __init__(self, db) -> None:
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc):
        return False


def test_proxy_spikes_uses_same_window_yesterday(monkeypatch) -> None:
    current = [
        # 3 倍以上、超过 64 KB/s、基线也够大 → 报
        {"server_id": "s1", "proxy": "pve3-pvecenter", "rate_in": 700_000.0, "rate_out": 0.0, "points": 3},
        # 倍数够但绝对值太小（夜间基线 1 KB/s）→ 不报
        {"server_id": "s1", "proxy": "idle", "rate_in": 1_200.0, "rate_out": 0.0, "points": 3},
        # 没有昨日基线 → 不报
        {"server_id": "s1", "proxy": "new", "rate_in": 900_000.0, "rate_out": 0.0, "points": 3},
        # 上行突增
        {"server_id": "s2", "proxy": "backup", "rate_in": 0.0, "rate_out": 2_000_000.0, "points": 3},
    ]
    baseline = [
        {"server_id": "s1", "proxy": "pve3-pvecenter", "rate_in": 100_000.0, "rate_out": 0.0, "points": 3},
        {"server_id": "s1", "proxy": "idle", "rate_in": 400.0, "rate_out": 0.0, "points": 3},
        {"server_id": "s2", "proxy": "backup", "rate_in": 0.0, "rate_out": 200_000.0, "points": 3},
    ]
    db = _FakeDB([current, baseline])
    monkeypatch.setattr(frpmon.database, "connect", lambda: _FakeConnect(db))

    spikes = asyncio.run(frpmon.proxy_spikes(now=1_800_000_000))
    assert db.calls == 2
    assert [(s["proxy"], s["direction"]) for s in spikes] == [
        ("backup", "out"),
        ("pve3-pvecenter", "in"),
    ]
    assert spikes[1]["ratio"] == 7.0
    assert spikes[1]["delta"] == 600_000
    # 基线窗口确实取的是 24 小时前
    assert db.calls == 2


def test_proxy_spikes_ignores_noise_baseline(monkeypatch) -> None:
    """昨日基线接近 0 时不算突增：倍数放大会把噪声写成「17024 倍」。

    实测案例：昨日同时段只有 3 个采样点、其中 2 个是 0，均值 1 KB/s，
    今天正常的 17 MB/s 被算成 17024 倍，通知里全是这种数字。
    """
    current = [
        # 基线 1 KB/s → 倍数再大也不报
        {"server_id": "s1", "proxy": "nas", "rate_in": 18_000_000.0, "rate_out": 0.0, "points": 3},
        # 基线够大但绝对增量太小 → 不报
        {"server_id": "s1", "proxy": "trickle", "rate_in": 200_000.0, "rate_out": 0.0, "points": 3},
    ]
    baseline = [
        {"server_id": "s1", "proxy": "nas", "rate_in": 1_000.0, "rate_out": 0.0, "points": 3},
        {"server_id": "s1", "proxy": "trickle", "rate_in": 30_000.0, "rate_out": 0.0, "points": 3},
    ]
    db = _FakeDB([current, baseline])
    monkeypatch.setattr(frpmon.database, "connect", lambda: _FakeConnect(db))

    assert asyncio.run(frpmon.proxy_spikes(now=1_800_000_000)) == []


def test_proxy_spikes_caps_absurd_ratio(monkeypatch) -> None:
    """倍数超过封顶时给 ratio_capped，调用方据此写「≥100×」而不是 17024×。"""
    current = [
        {"server_id": "s1", "proxy": "nas", "rate_in": 18_000_000.0, "rate_out": 0.0, "points": 3},
    ]
    baseline = [
        {"server_id": "s1", "proxy": "nas", "rate_in": 100_000.0, "rate_out": 0.0, "points": 3},
    ]
    db = _FakeDB([current, baseline])
    monkeypatch.setattr(frpmon.database, "connect", lambda: _FakeConnect(db))

    spikes = asyncio.run(frpmon.proxy_spikes(now=1_800_000_000))
    assert len(spikes) == 1
    item = spikes[0]
    assert item["ratio"] == 180.0
    assert item["ratio_capped"] == frpmon.RATIO_DISPLAY_CAP
    assert item["ratio_overflow"] is True


# ---------------------------------------------------------------------------
# 明细缓存与 /gateway/detail 漂移
# ---------------------------------------------------------------------------
def _detail_server(**over) -> dict:
    server = {
        "id": "srv-detail",
        "gateway_url": "https://203.0.113.9:9443",
        "gateway_token": "token",
        "gateway_cert": "",
        "gateway_metrics": False,
    }
    server.update(over)
    return server


def test_detail_reads_list_endpoints_and_caches(monkeypatch) -> None:
    calls: list = []
    replies = {
        "/api/v2/system/info": {"version": "0.72.0", "status": {"clientCounts": 2}},
        "/api/v2/clients": CLIENTS_ENVELOPE,
        "/api/v2/proxies": PROXIES_ENVELOPE,
    }

    async def fake_request(url, token, cert, path, *, timeout, as_text=False):
        calls.append(path)
        return replies[path.split("?")[0]]

    monkeypatch.setattr(frpmon, "_request", fake_request)
    frpmon._detail_cache.clear()
    server = _detail_server()

    first = asyncio.run(frpmon.detail(server))
    assert first["connected"] is True
    assert [c["key"] for c in first["clients"]] == ["3d78a1dbe6f845fe", "5bf268a5a33e4a23"]
    assert len(first["proxies"]) == 2
    # 客户端卡片上的代理数按 clientID 归并
    assert first["clients"][0]["proxy_count"] == 1
    assert first["errors"] == {}
    assert len(calls) == 3

    # 10 秒缓存内不再请求网关
    asyncio.run(frpmon.detail(server))
    assert len(calls) == 3

    # 强制刷新（采样作业用）绕过缓存
    asyncio.run(frpmon.detail(server, force=True))
    assert len(calls) == 6

    frpmon._detail_cache.clear()


def test_detail_keeps_proxies_when_clients_interface_is_missing(monkeypatch) -> None:
    """老版本 frps 没有 /api/v2/clients：代理列表照常显示，错误按接口分开报。"""

    async def fake_request(url, token, cert, path, *, timeout, as_text=False):
        if path == "/api/v2/system/info":
            return {"version": "0.51.0", "status": {"clientCounts": 1}}
        if path.startswith("/api/v2/clients"):
            raise frpmon._GatewayError("该 frps 版本不提供这个接口（HTTP 404）")
        return PROXIES_ENVELOPE

    monkeypatch.setattr(frpmon, "_request", fake_request)
    frpmon._detail_cache.clear()
    data = asyncio.run(frpmon.detail(_detail_server(id="srv-old")))
    assert data["connected"] is True
    assert data["clients"] == []
    assert len(data["proxies"]) == 2
    assert "404" in data["errors"]["clients"]
    assert "proxies" not in data["errors"]
    frpmon._detail_cache.clear()


def test_gateway_detail_reports_drift(api, monkeypatch) -> None:
    admin, sid = _server(api, "203.0.113.9")

    async def fake_detail(server, *, timeout=6.0, force=False):
        return {
            "configured": True,
            "connected": True,
            "url": "https://203.0.113.9:9443",
            "version": "0.72.0",
            "clients": [],
            "proxies": [
                {"name": "alice_tunnel-1", "online": True, "phase": "online"},
                {"name": "alice_tunnel-2", "online": False, "phase": "waiting"},
                {"name": "direct-only", "online": True, "phase": "online"},
            ],
            "metrics": {},
            "gateway": {},
            "errors": {},
            "fetched_at": 0,
            "error": "",
        }

    async def fake_health(server_id):
        return {}

    async def fake_rules():
        return [
            {
                "id": "r1",
                "name": "tunnel-1",
                "username": "alice",
                "server_id": sid,
                "type": "tcp",
            },
            {
                "id": "r2",
                "name": "tunnel-2",
                "username": "alice",
                "server_id": sid,
                "type": "http",
            },
        ]

    monkeypatch.setattr(frpmon, "detail", fake_detail)
    monkeypatch.setattr(frpmon, "latest_health", fake_health)
    monkeypatch.setattr(frp, "load_rules", fake_rules)

    resp = api.get(f"/api/frp/gateway/detail?server_id={sid}", headers=admin)
    assert resp.status_code == 200, resp.text
    drift = resp.json()["drift"]
    assert drift["expected"] == 2
    # 面板登记了但 frps 上没在线的规则 → missing
    assert [(m["rule_id"], m["phase"]) for m in drift["missing"]] == [("r2", "waiting")]
    # frps 上别人直连的代理只作为参考，不报成漂移
    assert drift["unknown"] == ["direct-only"]


def test_gateway_detail_is_admin_only_and_404s(api) -> None:
    viewer = user_with_permissions(api, ["frp.view"], "gw-detail-viewer")
    assert api.get("/api/frp/gateway/detail", headers=viewer).status_code == 403
    admin = auth_headers(api)
    assert api.get("/api/frp/gateway/detail?server_id=nope", headers=admin).status_code == 404


def test_gateway_detail_drift_skips_paused_and_stale_rules(api, monkeypatch) -> None:
    """暂停的规则、目标机器已被删除（无归属）的规则都不算配置漂移。

    这两类规则都不会进 frpc 配置，列表里另有状态提示；单机监控的漂移明细
    若仍把它们算作「应有」，就会和配置漂移告警一样每轮误报。暂停 / 失效的
    规则也不应因为不在 expected 里就被标成「未登记」。
    """
    from app import ownership

    admin, sid = _server(api, "203.0.113.10")
    stale_ref = ownership.vm_ref("c1", "pve1", 404)

    async def fake_detail(server, *, timeout=6.0, force=False):
        return {
            "configured": True,
            "connected": True,
            "url": "https://203.0.113.10:9443",
            "version": "0.72.0",
            "clients": [],
            "proxies": [
                {"name": "alice_tunnel-1", "online": True, "phase": "online"},
                {"name": "alice_paused", "online": False, "phase": "waiting"},
                {"name": "alice_stale", "online": True, "phase": "online"},
            ],
            "metrics": {},
            "gateway": {},
            "errors": {},
            "fetched_at": 0,
            "error": "",
        }

    async def fake_health(server_id):
        return {}

    async def fake_rules():
        return [
            {
                "id": "r1",
                "name": "tunnel-1",
                "username": "alice",
                "server_id": sid,
                "type": "tcp",
            },
            {
                "id": "r2",
                "name": "paused",
                "username": "alice",
                "server_id": sid,
                "type": "tcp",
                "enabled": False,
            },
            {
                "id": "r3",
                "name": "stale",
                "username": "alice",
                "server_id": sid,
                "type": "tcp",
                "guest_ref": stale_ref,
            },
        ]

    async def no_owners():
        return {}

    monkeypatch.setattr(frpmon, "detail", fake_detail)
    monkeypatch.setattr(frpmon, "latest_health", fake_health)
    monkeypatch.setattr(frp, "load_rules", fake_rules)
    monkeypatch.setattr(ownership, "guest_owners_map", no_owners)

    resp = api.get(f"/api/frp/gateway/detail?server_id={sid}", headers=admin)
    assert resp.status_code == 200, resp.text
    drift = resp.json()["drift"]
    # 只有启用且未失效的 r1 算「应有」，且它已在线 → 没有漂移
    assert drift["expected"] == 1
    assert drift["missing"] == []
    # 暂停 / 失效规则仍是已登记的，不能被当成 frps 上的「未登记」代理
    assert drift["unknown"] == []
    # 登记明细标出每条代理对应规则是面板接管还是仅登记
    assert drift["registered"]["alice_tunnel-1"] == {
        "rule_id": "r1",
        "mode": "takeover",
    }
    assert drift["registered"]["alice_paused"]["mode"] == "takeover"
    assert drift["registered"]["alice_stale"]["mode"] == "takeover"



def test_gateway_detail_treats_record_rules_as_registered(api, monkeypatch) -> None:
    """仅登记规则不进 frpc 配置，但对应的 frps 代理仍算「已登记」。"""
    admin, sid = _server(api, "203.0.113.30")

    async def fake_detail(server, *, timeout=6.0, force=False):
        return {
            "configured": True,
            "connected": True,
            "url": "https://203.0.113.30:9443",
            "version": "0.72.0",
            "clients": [],
            "proxies": [
                {"name": "direct-http", "online": True, "phase": "online"},
                {"name": "direct-extra", "online": True, "phase": "online"},
            ],
            "metrics": {},
            "gateway": {},
            "errors": {},
            "fetched_at": 0,
            "error": "",
        }

    async def fake_health(server_id):
        return {}

    async def fake_rules():
        return [
            {
                "id": "rec1",
                "mode": "record",
                "name": "direct-http",
                "username": "alice",
                "server_id": sid,
                "type": "http",
                "source_proxy": "direct-http",
            }
        ]

    monkeypatch.setattr(frpmon, "detail", fake_detail)
    monkeypatch.setattr(frpmon, "latest_health", fake_health)
    monkeypatch.setattr(frp, "load_rules", fake_rules)

    resp = api.get(f"/api/frp/gateway/detail?server_id={sid}", headers=admin)
    assert resp.status_code == 200, resp.text
    drift = resp.json()["drift"]
    assert drift["expected"] == 0
    assert drift["missing"] == []
    assert drift["unknown"] == ["direct-extra"]
    assert drift["registered"] == {
        "direct-http": {"rule_id": "rec1", "mode": "record"}
    }
