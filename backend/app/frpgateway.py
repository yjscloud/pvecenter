"""frps 只读 API 网关安装脚本的分发。

脚本本体只有一份：仓库里的 ``scripts/setup-frps-api-gateway.sh``。面板把它
**原样**发给 frps 主机（不渲染、不拼参数），所以「界面上复制的命令」和「仓库
里那份脚本」不会漂移成两套 —— 要改行为只改脚本。

为什么由面板分发而不是只给一条 GitHub 链接：

* 面板升级时脚本跟着一起升级，命令里不用写死 ``main`` 分支；
* 面板配置了对外地址（:mod:`app.panel_url`）时，内网 / 反向代理部署也能拼出
  frps 主机真正访问得到的 URL。

脚本里没有任何凭据（Dashboard / metrics 口令由执行时交互输入），所以下发给
未登录调用方是安全的；反过来说，它也不需要注册码那种一次性凭据。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from cryptography import x509

from .config import settings

SCRIPT_NAME = "setup-frps-api-gateway.sh"

#: 自定义镜像 / 非常规目录时用它覆盖脚本位置。
ENV_OVERRIDE = "PC_FRPS_GATEWAY_SCRIPT"

#: 登记码有效期。够管理员复制命令、登录 frps 主机、跑完安装；过期重签一张即可。
ENROLL_TTL = 900

#: 网关令牌：与脚本的校验保持一致（过长会让 nginx 的 map 超出默认 hash 桶）。
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,32}$")

#: 服务端 id：与 frp.normalise_server_id 同一套字符集。
SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

#: 自动登记时脚本报上来的 frps 地址：域名或裸 IP，不含协议、端口、路径。
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _candidates() -> List[Path]:
    """脚本可能所在的位置，按可信度排序。

    ``Path(__file__).resolve().parents``：源码部署下是仓库根，
    Docker 镜像里 ``/app/backend/app/frpgateway.py`` → ``/app``（Dockerfile 把
    ``scripts/`` 一起 COPY 进去）。再兜一个进程工作目录，方便非标准布局。
    """
    here = Path(__file__).resolve()
    candidates: List[Path] = []
    override = os.environ.get(ENV_OVERRIDE, "").strip()
    if override:
        candidates.append(Path(override))
    candidates.append(here.parents[2] / "scripts" / SCRIPT_NAME)
    candidates.append(Path.cwd() / "scripts" / SCRIPT_NAME)
    return candidates


def script_file() -> Optional[Path]:
    """找到脚本文件；这个部署没带脚本时返回 ``None``。"""
    for path in _candidates():
        try:
            if path.is_file():
                return path
        except OSError:  # 权限 / 坏软链：继续试下一个候选
            continue
    return None


def read_script() -> Optional[bytes]:
    """脚本原文；文件不存在或读不了时返回 ``None``。

    不做缓存：这是一次性的下载请求，文件只有几十 KB，读盘比维护失效缓存的
    代码更省事，也不会出现「镜像里换了脚本、进程还发旧的」。
    """
    path = script_file()
    if path is None:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def meta() -> Dict[str, Any]:
    """给前端展示的脚本信息（不含内容）。

    ``sha256`` 用短摘要：管理员拿它和仓库里的文件比对，能确认面板发的是哪一版。
    """
    path = script_file()
    if path is None:
        return {"name": SCRIPT_NAME, "available": False}
    try:
        raw = path.read_bytes()
    except OSError:
        return {"name": SCRIPT_NAME, "available": False}
    return {
        "name": SCRIPT_NAME,
        "available": True,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest()[:16],
    }


def install_command(url: str) -> str:
    """给用户复制的那一条命令。

    用 ``bash -c "$(curl ...)"`` 而不是 ``curl ... | bash``：后者下载被中断时
    bash 会执行**半截脚本**（和 :func:`app.onboard` 的理由一样）。命令替换会等
    curl 完整退出；脚本正文走参数，stdin 仍是终端，所以脚本里的交互提问能工作。

    ``sudo`` 放在 bash 外面：下载由当前用户完成，安装以 root 执行。没有 sudo 的
    精简系统（如 Alpine）请用 root 登录后去掉 ``sudo``。
    """
    quoted = "'" + url.replace("'", "'\\''") + "'"
    return f'sudo bash -c "$(curl -fsSL {quoted})"'


def missing_script() -> str:
    """脚本没打进这个部署时，回一段「能被 bash 执行」的说明。

    命令是 ``bash -c "$(curl ...)"``，回 JSON / 空响应都会在对方终端里变成一屏
    语法错误；这里给一个正常退出码 1 的小脚本，原因一眼可见。
    """
    return (
        "#!/usr/bin/env bash\n"
        "printf '[gateway] [x] 面板当前部署没有附带网关脚本"
        f"（scripts/{SCRIPT_NAME}）。\\n' >&2\n"
        "printf '[gateway] 请升级面板，或直接从仓库 scripts/ 目录拷贝后在 frps 主机上执行。\\n' >&2\n"
        "exit 1\n"
    )


# ---------------------------------------------------------------------------
# 安装命令：登记码 + 网关地址
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _code_signature(payload: str) -> bytes:
    key = str(getattr(settings, "secret_key", "") or "").encode("utf-8")
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).digest()


def issue_enroll_code(
    server_id: str, ttl: int = ENROLL_TTL, now: Optional[int] = None
) -> str:
    """签发一张「只允许登记某台 frps 的网关」的短期凭据。

    ``server_id`` 传空串表示「还没有这台 frps」：脚本在 frps 主机上跑完后，把
    自己的地址 / 端口 / token 一并报上来，面板据此**新建**一条服务端记录。这
    正是「不手填地址端口 token」的入口，所以这类码等于一张短期建机券 —— 面板
    侧仍要求网关地址的主机名等于上报的地址，且该地址不能在回环 / 链路本地段
    （见 :func:`check_server_addr`）。

    无状态（HMAC + 过期时间），不落库：登记是幂等的，重放最多把同一台 frps 的
    网关地址/令牌覆盖成新值，而且 URL 的主机名必须等于该服务端的地址（见
    :func:`check_gateway_url`），拿不到那台机器就伪造不了。
    """
    exp = int(now if now is not None else time.time()) + max(60, int(ttl))
    payload = f"{server_id}.{exp}"
    return f"{_b64e(payload.encode('utf-8'))}.{_b64e(_code_signature(payload))}"


def verify_enroll_code(
    code: str, now: Optional[int] = None
) -> Optional[Tuple[str, int]]:
    """校验登记码，返回 ``(server_id, exp)``；无效 / 过期返回 ``None``。

    ``server_id`` 为空串表示「建机券」：面板上还没有这台 frps，登记时新建。
    """
    text = str(code or "").strip()
    if not text or text.count(".") != 1:
        return None
    body, sig = text.split(".", 1)
    try:
        payload = _b64d(body).decode("utf-8")
        got = _b64d(sig)
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(got, _code_signature(payload)):
        return None
    server_id, _, exp_text = payload.rpartition(".")
    if not exp_text.isdigit():
        return None
    if server_id and not SID_RE.match(server_id):
        return None
    exp = int(exp_text)
    if exp < int(now if now is not None else time.time()):
        return None
    return server_id, exp


def _shq(value: str) -> str:
    """单引号包裹，供 ``bash -c`` 里执行。"""
    return "'" + str(value).replace("'", "'\\''") + "'"


def enroll_command(
    *,
    script_url: str,
    register_url: str,
    code: str,
    gateway_url: str = "",
    install_frps: bool = False,
) -> str:
    """管理员复制的那条「装网关 + 自动登记」命令。

    中间那个 ``gateway`` 是 ``bash -c`` 的 ``$0`` 占位：脚本正文走参数，后面的
    选项才会进 ``$@``；没有它，第一个选项会被当成 ``$0`` 丢掉。

    ``gateway_url`` 留空时不带 ``--gateway-url``：面板还不知道这台 frps 的地址，
    由脚本按自己探测到的地址 + 监听端口拼，并写进自签证书的 SAN。

    ``install_frps`` 打开时追加 ``--install-frps``：脚本在装网关之前先去 GitHub
    查 frps 最新版本，未安装则装、已安装则升级（见 ``scripts/setup-frps-api-gateway.sh``）。
    它只是脚本参数，命令里仍然不带任何口令 / 令牌。

    命令不带任何交互参数：脚本默认会启动（已安装但停止的）nginx，reload 失败
    时还会重启它，所以「跑完就能用」，不需要人工再补一步。
    """
    command = (
        f'sudo bash -c "$(curl -fsSL {_shq(script_url)})" gateway'
        f" --register-url {_shq(register_url)}"
        f" --register-code {_shq(code)}"
    )
    if gateway_url:
        command += f" --gateway-url {_shq(gateway_url)}"
    if install_frps:
        command += " --install-frps"
    return command


def gateway_url_for(server_addr: str, port: int = 9443) -> str:
    """按 frps 服务端的对外地址拼网关地址（IPv6 自动加方括号）。"""
    host = str(server_addr or "").strip().strip("[]")
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}:{int(port)}"


def _norm_host(value: str) -> str:
    return str(value or "").strip().strip("[]").lower()


def check_gateway_url(url: str, server_addr: str) -> Optional[str]:
    """登记时校验网关地址。返回错误文案，``None`` = 通过。

    必须 HTTPS，且主机名就是该 frps 的地址 —— 这条限制把「注册接口」变成不了
    SSRF：攻击者即使拿到登记码，也只能让面板去连那台 frps 自己的 9443。
    """
    parts = urlsplit(str(url or "").strip())
    if parts.scheme != "https":
        return "网关地址必须是 https://"
    if parts.username or parts.password or parts.query or parts.fragment:
        return "网关地址不能带账号、查询串或锚点"
    if parts.path not in ("", "/"):
        return "网关地址只能是 https://host:port，不能带路径"
    try:
        port = parts.port
    except ValueError:
        return "网关端口不合法"
    if not parts.hostname or port is None or not (1 <= port <= 65535):
        return "网关地址必须是 https://host:端口"
    expected = _norm_host(server_addr)
    if not expected:
        return "这台 frps 还没填地址，无法登记网关"
    if _norm_host(parts.hostname) != expected:
        return f"网关地址的主机名必须是 {server_addr}"
    return None


def check_token(token: str) -> Optional[str]:
    if not TOKEN_RE.match(str(token or "")):
        return "网关令牌格式不对（16-32 位字母、数字、下划线、短横线）"
    return None


def check_server_addr(addr: str) -> Optional[str]:
    """校验脚本上报的 frps 地址（自动建服务端时用）。返回错误文案或 ``None``。

    只收裸主机名：域名 / IPv4 / IPv6（可带方括号）。回环、链路本地、组播、
    未指定地址一律拒绝 —— 这个匿名接口会让面板反连上报的地址，允许
    169.254.169.254 之类等于把云元数据服务暴露给任何拿到登记码的人。
    """
    text = str(addr or "").strip()
    if not text:
        return "缺少 frps 地址：请在 frps 主机上执行面板给的命令，或加 --server-addr"
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if len(text) > 253:
        return "frps 地址太长"
    if any(ch in text for ch in " \t\r\n/,") or "://" in text or ":" in text and text.count(":") < 2:
        return "frps 地址只填 IP 或域名，不要带协议、端口或路径"
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        if not HOST_RE.match(text) or ".." in text or "." not in text:
            return "frps 地址格式不对（域名或 IP）"
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return "frps 地址不能是回环 / 链路本地 / 组播地址"
    return None


def check_cert(pem: str) -> Optional[str]:
    """登记上来的服务端证书只做基本校验；真正的信任由面板拉数据时完成。"""
    text = str(pem or "")
    if not text.strip():
        return "缺少网关服务端证书"
    if len(text) > 64 * 1024:
        return "证书太大"
    if "BEGIN CERTIFICATE" not in text:
        return "证书不是 PEM 格式"
    try:
        cert = x509.load_pem_x509_certificate(text.encode("utf-8"))
    except Exception:  # noqa: BLE001 - 解析失败统一当成格式错误
        return "证书解析失败"
    try:
        if cert.not_valid_after_utc < datetime.now(timezone.utc):
            return "证书已过期"
    except AttributeError:  # 老版本 cryptography
        pass
    return None
