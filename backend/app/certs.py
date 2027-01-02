"""网站证书管理：腾讯云免费证书的申请、下载、部署与自动续期。

设计要点：

* **站点配置**存 ``settings`` 表（key = ``cert_sites``），一个站点对应
  一个域名 + 一个部署目录 + 可选的部署后重载命令；
* **按用户隔离**：站点带 ``username`` 归属，腾讯云密钥按用户分别存放
  （``cert_tencent:<username>``），每个用户用自己的账号申请与部署证书；
* **腾讯云密钥**（SecretId/SecretKey）复用 :mod:`app.crypto` 加密后落库，
  与飞书 Webhook 一致，接口不回传明文；
* **部署**是把下载到的证书链/私钥写入目标目录（原子替换 + 权限收敛），
  再执行用户配置的重载命令（如 ``nginx -s reload``）；
* **自动续期**由 :func:`renew_tick` 驱动：证书剩余天数小于阈值时先用
  ``OldCertificateId`` 申请续期证书，待 CA 签发成功后自动下载并部署。
  免费证书有效期只有 90 天，这一步是必须的。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import secrets
import socket
import shlex
import signal
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12


from . import acme as acme_mod
from . import (
    certdeployers,
    certflow,
    certflow_store,
    certnotify,
    certworkflow_run,
    crypto,
    database,
    dnsproviders,
    formatters,
    i18n,
    ownership,
    store,
)
from .certpipeline import Context, Pipeline, RunResult, Step, StepResult
from .config import settings
from .certproviders import (
    DEFAULTS as PROVIDER_DEFAULTS,
    FIELDS as PROVIDER_FIELDS,
    SECRET_FIELDS as PROVIDER_SECRETS,
    PROVIDERS as PROVIDER_KINDS,
    ProviderError,
    build_provider,
    label as provider_label,
)
from .certproviders.base import STATUS_EXPIRED
from .pve import ProxmoxError, client_for_connection, get_client
from .tencent_ssl import (
    STATUS_FAILED,
    STATUS_ISSUED,
    STATUS_PENDING,
    TencentCloudError,
    parse_certificate_bundle,
    status_text,
)
from .certstatus import StatusTransitionError, set_status

logger = logging.getLogger(__name__)

#: 已吊销（与 certstatus 的统一口径一致）
STATUS_REVOKED = 10

SETTING_KEY = "cert_sites"
# 腾讯云配置按用户存：key = "cert_tencent:<username>"
TENCENT_KEY_PREFIX = "cert_tencent:"
# 升级前的那份全局（无归属）腾讯云配置，仅作为首个管理员的兜底回退
LEGACY_TENCENT_KEY = "cert_tencent"


# --------------------------------------------------------------- 归属（分用户）
def tencent_key(owner: str) -> str:
    """腾讯云密钥的存储 key：每个用户各自一份。"""
    return TENCENT_KEY_PREFIX + str(owner or "")


def site_owner(site: Dict[str, Any]) -> str:
    """站点归属的用户名；旧数据没有归属时为空串。"""
    return str((site or {}).get("username") or "").strip()

# 部署后重载命令的超时时间
RELOAD_TIMEOUT = 30
# 腾讯云返回的时间是北京时间
CN_TZ = timezone(timedelta(hours=8))

DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
#: ``.`` / ``..`` 单独成文件名时等于「目录本身 / 上一级目录」，必须排除
FILENAME_RE = re.compile(r"^(?!\.\.?$)[A-Za-z0-9._-]+$")
# 部署目录：绝对路径，禁止 .. 与 shell 元字符（路径会被拼进远程命令）
DEPLOY_DIR_RE = re.compile(r"^/[A-Za-z0-9._/@+-]*(/[A-Za-z0-9._@+-]+)*$")

#: 本机目录部署允许的根目录。部署证书本质上是「以面板进程身份写文件」，而进程
#: 通常是 root：只校验「绝对路径 + 字符集」等于把根目录写权限借给任何拿到
#: ``cert.manage`` 的人（``/root/.ssh``、``/etc/sudoers.d`` 都是合法输入）。
#: 默认只放开放证书的地方；确有别的路径需求时用 PC_CERT_DEPLOY_ROOTS 追加
#: （冒号分隔），而不是靠改代码。
LOCAL_DEPLOY_ROOTS = ("/etc", "/usr/local/etc", "/var/www", "/srv", "/opt")
_LOCAL_DEPLOY_ROOTS_ENV = "PC_CERT_DEPLOY_ROOTS"

#: 即使落在上面的根目录里，这些位置也不许写：认证、提权与开机自启相关。
LOCAL_DEPLOY_DENY = (
    "/etc/passwd", "/etc/shadow", "/etc/gshadow", "/etc/group",
    "/etc/sudoers", "/etc/sudoers.d", "/etc/ssh", "/etc/pam.d",
    "/etc/security", "/etc/systemd", "/etc/init.d", "/etc/rc.local",
    "/etc/crontab", "/etc/cron.d", "/etc/cron.daily", "/etc/cron.hourly",
    "/etc/cron.weekly", "/etc/cron.monthly", "/etc/ld.so.conf.d",
    "/etc/ld.so.preload", "/etc/profile.d", "/etc/fstab",
)

# PVE 节点证书：走 ``/nodes/{node}/certificates/custom`` 上传，PVE 会把证书
# 落盘为 ``/etc/pve/local/pveproxy-ssl.pem`` / ``.key``（面板不直接写该目录）。
PVE_CERT_DIR = "/etc/pve/local"
# 节点名会拼进 API 路径：只允许 PVE 合法主机名（字母 / 数字 / . _ -）
PVE_NODE_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")

# 部署后重载命令只允许这些程序（比对 argv[0] 的 basename）。命令一律以 argv
# 形式执行、不经过 shell，所以管道 / 重定向 / 命令串联在保存时就会被拒绝 ——
# 否则拿到 cert.manage 就等于拿到容器内的任意命令执行。
RELOAD_ALLOWED = frozenset(
    {
        "nginx",
        "openresty",
        "systemctl",
        "service",
        "apachectl",
        "apache2ctl",
        "httpd",
        "caddy",
        "traefik",
    }
)
# sudo / doas / env 只是前缀：真正执行的是它们后面的那条命令，仍需过白名单
RELOAD_PREFIX = frozenset({"sudo", "doas", "env"})
RELOAD_BAD_CHARS = (";", "|", "&", "$", "`", ">", "<", "\n", "\r")

#: 续期失败后的重试间隔（秒）：10 分钟 → 30 分钟 → 2 小时 → 6 小时。
#: 90 天的免费证书大约只有 6 次机会，靠"失败就等 6 小时"很容易把次数耗光。
BACKOFF_STEPS = (600, 1800, 7200, 21600)

#: 云厂商异步签发时的轮询间隔（秒）。腾讯云免费证书通常 1–5 分钟签出；
#: 这个值同时写进 ``next_attempt_at``，补跑作业（5 分钟一轮）据此提前接手，
#: 不必等 6 小时的主轮 —— 页面上的「等待 CA 签发 · 下次 10:23」就是它。
CA_POLL_SECONDS = 120
#: 等待签发的上限（秒）：超过就停下高频轮询并告警，避免无效 API 调用。
CA_WAIT_TIMEOUT = 6 * 3600

#: 同一签发账号的并发上限。云厂商的证书接口普遍有 QPS 限制，站点一多，一轮
#: 并发 sync/apply 很容易打成 429。按 (kind, owner) 各一个信号量。
PROVIDER_CONCURRENCY = 2
_PROVIDER_SLOTS: Dict[Tuple[str, str], asyncio.Semaphore] = {}
#: describe 结果短缓存：同一张证书会被主轮、补跑与手动同步反复查询，
#: 60 秒内复用同一个结论，既不改变判定，又省掉大部分调用。
DESCRIBE_TTL = 60
_DESCRIBE_CACHE: Dict[Tuple[str, str, str], Tuple[float, Any]] = {}


def _provider_slot(kind: str, owner: str) -> asyncio.Semaphore:
    key = (str(kind or ""), str(owner or ""))
    sem = _PROVIDER_SLOTS.get(key)
    if sem is None:
        sem = asyncio.Semaphore(PROVIDER_CONCURRENCY)
        _PROVIDER_SLOTS[key] = sem
    return sem


def backoff_after(attempts: int) -> int:
    """第 N 次失败后等多久再试；超过表长就按最后一档封顶。"""
    if attempts <= 0:
        return 0
    return BACKOFF_STEPS[min(attempts, len(BACKOFF_STEPS)) - 1]

# 支持五种部署方式
DEPLOY_METHODS = (
    "local",
    "ssh",
    "agent",
    "lxc",
    "pve",
    "tencent_clb",
    "aliyun_slb",
    "tencent_cdn",
    "aliyun_cdn",
)
#: 部署到这些目标等于「改动生产入口」。自动部署默认允许，但站点把
#: ``prod_auto_deploy`` 关掉后，自动轮次会停下等人工确认（手动部署不受限）。
PROD_DEPLOY_METHODS = (
    "pve",
    "tencent_clb",
    "aliyun_slb",
    "tencent_cdn",
    "aliyun_cdn",
)

DEPLOY_METHOD_LABELS = {
    "local": "本机目录（面板所在服务器）",
    "ssh": "SSH 远程服务器",
    "agent": "Proxmox 虚拟机（QEMU Guest Agent）",
    "lxc": "Proxmox 容器（经节点 SSH 执行 pct push/exec）",
    "pve": "PVE 节点（API 上传自定义证书）",
    "tencent_clb": "腾讯云 CLB（上传并绑定 HTTPS 监听器）",
    "aliyun_slb": "阿里云 SLB（上传并绑定 HTTPS 监听）",
    "tencent_cdn": "腾讯云 CDN（上传并开启 HTTPS）",
    "aliyun_cdn": "阿里云 CDN（上传并开启 HTTPS）",
}

# 站点里需要加密存储的字段（ACME 签发 / 用户上传的私钥同样不能明文落库）
SITE_SECRETS = ("ssh_password", "ssh_key", "acme_key")
#: 单个部署目标里需要加密的字段（多目标后每个目标各有一套 SSH 凭据）
TARGET_SECRETS = ("ssh_password", "ssh_key")

#: 一个部署目标。站点可以挂多个，同一张证书依次写到所有目标。
DEFAULT_TARGET: Dict[str, Any] = {
    "id": "",
    "name": "",
    # local = 面板本机；ssh = 远程服务器；agent = QEMU Guest Agent；
    # lxc = PVE 容器（经 PVE 节点 SSH 执行 pct push/exec）；
    # pve = PVE 节点证书（经节点 API 上传，由 PVE 自行落盘并重启 pveproxy）
    "method": "local",
    "deploy_dir": "",
    "cert_filename": "fullchain.pem",
    "key_filename": "privkey.pem",
    "reload_command": "",
    # SSH / LXC（LXC 填的是 PVE 节点的登录信息）
    "ssh_host": "",
    "ssh_port": 22,
    "ssh_user": "root",
    "ssh_auth": "password",
    "ssh_password": "",
    "ssh_key": "",
    "ssh_host_key": "",
    # Guest Agent / LXC / PVE 节点：这三个通道都要经 PVE 接口执行，
    # 节点名只在它所属的那台 PVE 上成立（多连接部署里同名节点很常见）
    "connection_id": "",
    "agent_node": "",
    "agent_vmid": "",
    # --- 云负载均衡 / CDN ---
    "cloud_region": "",       # 腾讯云 CLB 地域（默认 ap-guangzhou）
    "lb_id": "",              # 负载均衡实例 ID
    "listener_id": "",        # 腾讯云 CLB 监听器 ID
    "listener_port": 443,     # 阿里云 SLB HTTPS 监听端口
    "cdn_domain": "",         # CDN 加速域名（留空用站点主域名）
    # 每个目标自己的部署结果
    "last_error": "",
    "last_deploy_at": 0,
    # --- 部署侧观测（幂等与排障用）-----------------------------------------
    #: 最近一次**成功写入**的证书指纹（fullchain 的 sha256 前 16 位）。
    #: 同一张证书重复部署时可以据此跳过；也为「部署到底生效没有」提供比对基线。
    "deployed_fingerprint": "",
    #: 该指纹首次落地的时间
    "deployed_at": 0,
    #: 连续部署失败次数
    "deploy_attempts": 0,
    #: 该目标自己的下次重试时间：多目标时失败的那一个退避，成功的那个不受影响
    "next_retry_at": 0,
}
SSH_AUTH_METHODS = ("password", "key")

DEFAULT_TENCENT: Dict[str, Any] = {
    "secret_id": "",
    "secret_key": "",
    "dv_auth_method": "DNS_AUTO",
    "encrypt_algo": "RSA",
    "renew_before_days": 15,
}

DEFAULT_SITE: Dict[str, Any] = {
    "id": "",
    "name": "",
    # 归属：站点由谁创建就归谁，管理员可代为管理（不改变归属）
    "username": "",
    "domain": "",
    "cert_id": "",
    "pending_cert_id": "",
    # 部署方式：local（面板本机）/ ssh（远程服务器）/ agent（PVE 虚拟机 Guest Agent）
    # / lxc（PVE 容器）/ pve（PVE 节点证书）
    "deploy_method": "local",
    "deploy_dir": "",
    "cert_filename": "fullchain.pem",
    "key_filename": "privkey.pem",
    "reload_command": "",
    # --- SSH 远程部署 ---
    "ssh_host": "",
    "ssh_port": 22,
    "ssh_user": "root",
    "ssh_auth": "password",  # password | key
    "ssh_password": "",
    "ssh_key": "",
    "ssh_host_key": "",  # 首次连接后记录的主机指纹（TOFU）
    # --- PVE 虚拟机 Guest Agent 部署 ---
    # 站点级字段只用于兼容单目标入参；真正的连接记在 targets 里
    "connection_id": "",
    "agent_node": "",
    "agent_vmid": "",
    "auto_renew": True,
    # 工作流开关：关闭后流水线只申请不自动部署 / 不发到期提醒，交给人工决定
    "auto_deploy": True,
    # 审批闸门：绑定的证书工作流（空 = 不审批，签发/续期全自动）。
    # 只拦签发、不拦部署 —— 部署可逆且幂等，签发才占用 CA 配额。
    "workflow_id": "",
    # 闸门已经建过一条审批实例，等人工处理（列表徽标用）
    "approval_pending": False,
    # 同步分级：下一次允许向 CA 拉状态的时间（按剩余天数决定间隔）
    "next_sync_at": 0,
    # 生产目标（PVE 节点 / CLB / CDN）是否允许自动部署；关掉后自动部署会停下等确认
    "prod_auto_deploy": True,
    # 上次自动部署因「生产目标待确认」被拦下
    "deploy_blocked": False,
    # 部署后的线上校验结论：{ok, at, expected, actual, detail}
    "tls_verify": {},
    "notify_expiring": True,
    "renew_before_days": 0,  # 0 = 跟随全局设置
    # 签发渠道：tencent（腾讯云免费证书）/ acme（自建 ACME，支持泛域名与多域名）
    # / upload（托管用户自己上传的证书，不申请也不续期，只部署与提醒）
    "ca": "tencent",
    # 额外域名（SAN）。主域名始终在 domain 里，这里只放其余域名
    "domains": [],
    "acme_challenge": "dns",  # dns | http
    "acme_webroot": "",       # http-01 的站点根目录
    "acme_dns_provider": "",  # 空 = 跟随账号级 ACME 配置
    # ACME 签发或用户上传的证书链与私钥（私钥加密存储，见 SITE_SECRETS）
    "acme_pem": "",
    "acme_key": "",
    # 多部署目标：一张证书依次写到列表里的每个目标；空 = 用上面的单目标字段
    "targets": [],
    # --- 站点可用性监控 ---
    "monitor_enabled": False,
    "monitor_url": "",
    "monitor_status": "",  # up / down / ""
    "monitor_checked_at": 0,
    "monitor_latency_ms": 0,
    "monitor_error": "",
    # TLS 体检结论（certmonitor.inspect_tls）：ok / warn / bad；空 = 未检查
    "health_status": "",
    "health_issues": [],  # expired / expiring / weak_protocol / hostname_mismatch / chain_untrusted / weak_key / weak_signature
    "health_detail": "",
    "health_checked_at": 0,
    "tls_protocol": "",
    "tls_trusted": False,
    "tls_hostname_ok": False,
    # 证书静态信息（详情页展示；吊销后清空）
    "cert_issuer": "",
    "cert_serial": "",
    "cert_fingerprint": "",
    "cert_chain_length": 0,
    # 环境 / 集群维度：用于分组、筛选与按环境授权（空 = 未标注）
    "environment": "",
    "cluster": "",
    # 主动轮换：auto_rotate 打开后，剩余天数低于 rotate_before_days 就换新钥
    "auto_rotate": False,
    "rotate_before_days": 0,  # 0 = 关闭计划轮换
    "last_rotated_at": 0,
    "rotate_count": 0,
    # 部署成功后是否删除 CA 侧的旧证书（腾讯云没有吊销，只能删）
    "auto_delete_old": True,
    # 续期失败计数与下次可重试时间（指数退避，见 certs.BACKOFF_STEPS）
    "attempt_count": 0,
    "next_attempt_at": 0,
    # 已发过的告警事件与时间戳，用于冷却去重（见 certnotify）
    "notices": {},
    "enabled": True,
    "notes": "",
    # 运行时状态
    "cert_status": -1,
    #: 进入「等待 CA 签发」的起点（epoch 秒）。短轮询靠它计算是否已超时，
    #: 避免 CA 长期不返回时补跑作业无限期地每 5 分钟打一次接口。
    "wait_started_at": 0,
    "cert_status_text": "",
    "cert_domain": "",
    "expire_at": 0,
    # 状态跃迁审计：上一个状态与变更时间（见 certstatus.set_status）
    "status_prev": -1,
    "status_changed_at": 0,
    # 吊销现场：cert_id 清空后，这里保留「吊销了哪一张、什么时候、为什么、
    # CA 侧是否回查确认」，供审计与排障使用
    "revoked_cert_id": "",
    "revoked_at": 0,
    "revoke_reason": 0,
    "revoke_verified": False,
    "last_deploy_at": 0,
    "last_check_at": 0,
    "last_error": "",
    # 上一次续期流水线的逐步结果（见 certpipeline）：只保留最近一次，排障用
    "last_run": [],
    # 上一次运行的 id：部署日志按它归属，页面据此拉「这一步到底打了什么日志」
    "last_run_id": "",
    "last_run_at": 0,
    "last_run_status": "",
}


class CertError(ValueError):
    """证书配置或部署过程中的错误。"""


class ReloadError(CertError):
    """证书文件已经写到位，但重载命令执行失败。"""


# ------------------------------------------------------------------ 基础工具
def now_ts() -> int:
    return int(time.time())


def _new_id() -> str:
    return secrets.token_hex(6)


def parse_cn_time(value: Any) -> int:
    """把腾讯云的 ``2025-05-14 07:59:59``（北京时间）转成时间戳。"""
    text = str(value or "").strip()
    if not text or text in ("--", "-"):
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text, fmt).replace(tzinfo=CN_TZ).timestamp())
        except ValueError:
            continue
    return 0


def normalise_domain(raw: Any) -> str:
    """规整域名：允许粘贴完整 URL，去掉协议、路径与端口。

    泛域名（``*.example.com``）在这里**只做格式校验**，能不能签由调用方按
    渠道判断：腾讯云免费证书不支持，ACME + DNS-01 支持（见 :func:`site_domains`）。
    """
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    text = re.sub(r"^[a-z]+://", "", text)
    text = text.split("/")[0].split("?")[0]
    text = text.split(":")[0].strip().rstrip(".")
    if not text:
        return ""
    wildcard = text.startswith("*.")
    rest = text[2:] if wildcard else text
    # IP 证书（RFC 8738）只支持 ACME + HTTP-01，这里只放行格式，
    # 渠道/验证方式的硬约束统一在 normalise_site 里兜底
    if acme_mod.is_ip(rest):
        if wildcard:
            raise CertError(i18n.pick("IP 地址不能使用泛域名", "An IP address cannot be a wildcard"))
        return rest
    if not DOMAIN_RE.match(rest):
        raise CertError(i18n.tr("域名格式不正确：") + text)
    if len(rest) > 64:
        raise CertError("域名长度不能超过 64 个字符")
    return ("*." + rest) if wildcard else rest


def site_domains(site: Dict[str, Any]) -> List[str]:
    """站点要签的全部域名：主域名 + 额外（SAN），去重且泛域名在前。

    ACME 下单与 CSR 都用这一份，避免「主域名改了、附加域名没跟着去重」这类
    「证书里少一个名字」的隐蔽问题。
    """
    raw = [site.get("domain") or ""]
    extra = site.get("domains")
    if isinstance(extra, (list, tuple)):
        raw.extend(str(item or "") for item in extra)
    return acme_mod.normalise_domains([str(item) for item in raw if str(item or "").strip()])


# ------------------------------------------------------------------ 部署目标
def _legacy_target(site: Dict[str, Any]) -> Dict[str, Any]:
    """把单目标时代的站点字段合成一个目标，兼容多目标改造前的数据。"""
    target = dict(DEFAULT_TARGET)
    target.update(
        {
            "id": "default",
            "method": str(site.get("deploy_method") or "local"),
            "deploy_dir": str(site.get("deploy_dir") or ""),
            "cert_filename": str(site.get("cert_filename") or "fullchain.pem"),
            "key_filename": str(site.get("key_filename") or "privkey.pem"),
            "reload_command": str(site.get("reload_command") or ""),
        }
    )
    for key in (
        "ssh_host",
        "ssh_port",
        "ssh_user",
        "ssh_auth",
        "ssh_password",
        "ssh_key",
        "ssh_host_key",
        "connection_id",
        "agent_node",
        "agent_vmid",
    ):
        value = site.get(key)
        if value not in (None, ""):
            target[key] = value
    return target


def site_targets(site: Dict[str, Any]) -> List[Dict[str, Any]]:
    """站点的全部部署目标；空列表表示「还没有选写入位置」。

    新数据直接读 ``targets``；旧数据（只有 deploy_dir 等单目标字段）在这里
    动态合成一个目标，不写库、不需要迁移脚本。
    """
    raw = site.get("targets")
    if isinstance(raw, list) and raw:
        targets: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            target = dict(DEFAULT_TARGET)
            target.update({k: v for k, v in item.items() if k in DEFAULT_TARGET})
            targets.append(target)
        if targets:
            return targets
    if not str(site.get("deploy_dir") or "").strip():
        return []
    return [_legacy_target(site)]


def _target_view(site: Dict[str, Any], target: Dict[str, Any]) -> Dict[str, Any]:
    """把「站点 + 目标」合并成部署函数认识的单站点结构。

    部署通道（本机 / SSH / Agent / LXC）只关心一套字段，多目标在调用处展开，
    通道实现本身不用改 —— 这是拆目标时刻意保住的边界。
    """
    view = dict(site)
    view["deploy_method"] = str(target.get("method") or "local")
    for key in DEFAULT_TARGET:
        if key == "method":
            continue
        if key in target:
            view[key] = target[key]
    return view


def _safe_filename(raw: Any, default: str) -> str:
    text = str(raw or "").strip() or default
    if not FILENAME_RE.match(text):
        raise CertError(
            i18n.tr("文件名只能包含字母、数字、点、下划线和短横线：") + text
        )
    return text


def reload_argv(command: Any) -> List[str]:
    """把重载命令解析成 argv 并做白名单校验；空命令返回 ``[]``。

    所有部署通道（本机 / SSH / Guest Agent）都用这里的结果执行，差别只在于
    本机与虚拟机直接以 argv 启动、SSH 用 :func:`shlex.quote` 拼成远端命令行。
    因此「管道、重定向、多条命令」在保存阶段就被拒掉，``cert.manage`` 不再
    等价于任意命令执行。
    """
    text = str(command or "").strip()
    if not text:
        return []
    if len(text) > 400:
        raise CertError(i18n.t("cert.reloadTooLong"))
    if any(ch in text for ch in RELOAD_BAD_CHARS):
        raise CertError(i18n.t("cert.reloadBadChars"))
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        raise CertError(i18n.t("cert.reloadParseFail", error=str(exc))) from exc
    if not argv:
        raise CertError(i18n.t("cert.reloadEmpty"))

    # sudo / doas / env 只是前缀：跳过它们的选项与 VAR=VAL，校验真正的目标命令
    idx = 0
    if os.path.basename(argv[0]) in RELOAD_PREFIX:
        idx = 1
        while idx < len(argv) and (argv[idx].startswith("-") or "=" in argv[idx]):
            idx += 1
    target = os.path.basename(argv[idx]) if idx < len(argv) else ""
    if target not in RELOAD_ALLOWED:
        raise CertError(
            i18n.t("cert.reloadNotAllowed", allowed=" / ".join(sorted(RELOAD_ALLOWED)))
        )
    return argv


def _normalise_target(
    raw: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
    fallback: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """校验单个部署目标。

    规则与单目标时代完全一致（目录白名单、文件名、reload 命令白名单、SSH /
    Proxmox 参数），只是把字段从「站点上的 method」搬进目标对象。``fallback``
    是站点级字段：旧前端只提交站点级字段时，用它合成第一个目标。
    """
    item = raw if isinstance(raw, dict) else {}
    base = fallback or {}
    target = dict(DEFAULT_TARGET)
    if existing:
        target.update({k: v for k, v in existing.items() if k in DEFAULT_TARGET})
    for key in DEFAULT_TARGET:
        if key in base and base[key] not in (None, ""):
            target[key] = base[key]
    target.update({k: v for k, v in item.items() if k in DEFAULT_TARGET})
    target["id"] = str((existing or {}).get("id") or item.get("id") or _new_id())
    target["name"] = str(item.get("name", target.get("name")) or "").strip()[:40]

    method = str(
        item.get("method", item.get("deploy_method", target.get("method"))) or "local"
    ).lower()
    if method not in DEPLOY_METHODS:
        raise CertError("部署方式只能是 本机目录 / SSH 远程 / Proxmox 虚拟机 / PVE 容器 / PVE 节点")
    target["method"] = method
    is_cloud = method in ("tencent_clb", "aliyun_slb", "tencent_cdn", "aliyun_cdn")

    if method == "pve":
        # 证书由 PVE 的 custom 接口落盘，目录由 PVE 固定，用户不需要填写；
        # 重载也由 restart=1 交给 pveproxy，保留一条 reload 命令只会造成误解。
        target["deploy_dir"] = PVE_CERT_DIR
        target["reload_command"] = ""
    elif not is_cloud:
        deploy_dir = str(item.get("deploy_dir", target.get("deploy_dir")) or "").strip()
        if not deploy_dir:
            raise CertError("请填写证书部署目录")
        if not deploy_dir.startswith("/"):
            raise CertError("部署目录必须是绝对路径，例如 /etc/nginx/ssl")
        deploy_dir = deploy_dir.rstrip("/") or "/"
        if not DEPLOY_DIR_RE.match(deploy_dir) or any(
            part in (".", "..") for part in deploy_dir.split("/")
        ):
            raise CertError("部署目录只能包含字母、数字与 . _ - @ + /，且不能包含 . 或 .. 路径片段")
        target["deploy_dir"] = deploy_dir
        target["reload_command"] = " ".join(
            reload_argv(item.get("reload_command", target.get("reload_command")))
        )

    target["cert_filename"] = _safe_filename(
        item.get("cert_filename", target.get("cert_filename")), "fullchain.pem"
    )
    target["key_filename"] = _safe_filename(
        item.get("key_filename", target.get("key_filename")), "privkey.pem"
    )
    if target["cert_filename"] == target["key_filename"]:
        raise CertError("证书文件名与私钥文件名不能相同")

    target["ssh_host"] = str(item.get("ssh_host", target.get("ssh_host")) or "").strip()
    try:
        port = int(item.get("ssh_port", target.get("ssh_port")) or 22)
    except (TypeError, ValueError):
        port = 22
    target["ssh_port"] = max(1, min(65535, port))
    target["ssh_user"] = str(item.get("ssh_user", target.get("ssh_user")) or "root").strip()
    auth = str(item.get("ssh_auth", target.get("ssh_auth")) or "password").lower()
    if auth not in SSH_AUTH_METHODS:
        auth = "password"
    target["ssh_auth"] = auth
    for key in TARGET_SECRETS:
        value = str(item.get(key) or "").strip()
        if not value and existing:
            value = str(existing.get(key) or "")
        target[key] = value
    target["ssh_host_key"] = str(item.get("ssh_host_key", target.get("ssh_host_key")) or "").strip()

    # 部署到哪台 PVE：空串 = 当前连接（旧站点的行为），新数据由前端按选中的
    # 机器 / 节点带上。少了它，节点名会在「当前连接」那台上被当主机名解析。
    target["connection_id"] = str(
        item.get("connection_id", target.get("connection_id")) or ""
    ).strip()
    target["agent_node"] = str(item.get("agent_node", target.get("agent_node")) or "").strip()
    if method == "pve":
        # pve 方式复用 agent_node 存节点名；VMID 与它无关，切换方式后清掉旧值
        target["agent_vmid"] = ""
    else:
        vmid = str(item.get("agent_vmid", target.get("agent_vmid")) or "").strip()
        if vmid and not vmid.isdigit():
            raise CertError("虚拟机 / 容器 ID 必须是数字")
        target["agent_vmid"] = vmid

    # --- 云负载均衡 / CDN 参数 ---
    target["cloud_region"] = str(
        item.get("cloud_region", target.get("cloud_region")) or ""
    ).strip()
    target["lb_id"] = str(item.get("lb_id", target.get("lb_id")) or "").strip()
    target["listener_id"] = str(
        item.get("listener_id", target.get("listener_id")) or ""
    ).strip()
    try:
        listener_port = int(item.get("listener_port", target.get("listener_port")) or 443)
    except (TypeError, ValueError):
        listener_port = 443
    target["listener_port"] = max(1, min(65535, listener_port))
    target["cdn_domain"] = str(
        item.get("cdn_domain", target.get("cdn_domain")) or ""
    ).strip()
    if method == "tencent_clb":
        if not target["lb_id"] or not target["listener_id"]:
            raise CertError("腾讯云 CLB 需要填写负载均衡实例 ID 与监听器 ID")
    elif method == "aliyun_slb":
        if not target["lb_id"]:
            raise CertError("阿里云 SLB 需要填写负载均衡实例 ID")

    if method == "ssh":
        if not target["ssh_host"]:
            raise CertError("SSH 部署需要填写目标服务器地址")
        if not target["ssh_user"]:
            raise CertError("SSH 部署需要填写登录用户名")
        if auth == "password" and not target["ssh_password"]:
            raise CertError("SSH 密码认证需要填写密码（已保存的站点可留空表示不修改）")
        if auth == "key" and not target["ssh_key"]:
            raise CertError("SSH 密钥认证需要粘贴私钥内容（已保存的站点可留空表示不修改）")
    if method in ("agent", "lxc"):
        if not target["agent_node"] or not target["agent_vmid"]:
            raise CertError("Proxmox 部署需要选择节点与 VMID")
    if method == "lxc":
        # LXC 没有 API 级文件写入，只能 SSH 到节点执行 pct，节点凭据必须齐全
        if not target["ssh_host"]:
            raise CertError("PVE 容器部署需要填写节点地址（用于 SSH 执行 pct push / pct exec）")
        if auth == "password" and not target["ssh_password"]:
            raise CertError("PVE 容器部署需要填写节点 SSH 密码（或改用密钥）")
        if auth == "key" and not target["ssh_key"]:
            raise CertError("PVE 容器部署需要填写节点 SSH 私钥")
    if method == "pve":
        # PVE 节点证书走面板已配置的 API 连接，只需指定证书要覆盖到哪个节点
        if not target["agent_node"]:
            raise CertError("PVE 节点部署需要填写节点名称")
        if not PVE_NODE_RE.match(target["agent_node"]):
            raise CertError("PVE 节点名称不合法：" + target["agent_node"])
    return target


def normalise_site(raw: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    item = raw if isinstance(raw, dict) else {}
    # 只提交 targets（新版前端）时，用第一个目标补齐站点级字段，让下面的
    # 单目标校验逻辑继续可用 —— 两套入参走同一条校验路径
    raw_targets = item.get("targets")
    if isinstance(raw_targets, list) and raw_targets and isinstance(raw_targets[0], dict):
        first = raw_targets[0]
        item = dict(item)
        for key in DEFAULT_TARGET:
            # id / name 是**目标自己**的身份，不能当成站点字段搬上来：
            # 前端把第一个目标固定叫 primary（或 t-<时间戳>），一旦被当成站点
            # id，每个「新增站点」都会拿到同一个 id，落库时按 id 覆盖上一个
            # 站点 —— 域名、证书绑定、部署目标会一起消失。
            if key in ("id", "name"):
                continue
            if key in first and key not in item:
                item[key] = first[key]
        item.setdefault("deploy_method", first.get("method"))
    site = dict(DEFAULT_SITE)
    if existing:
        site.update(existing)
    site.update({k: v for k, v in item.items() if k in DEFAULT_SITE})

    # 站点 id 是服务端身份：编辑沿用原 id，新建一律随机生成，**不接受**请求体
    # 里的值（否则客户端给一个已存在的 id 就能借「新增」覆盖掉那条站点）。
    site["id"] = str(existing.get("id")) if existing and existing.get("id") else _new_id()
    site["name"] = str(item.get("name") or site.get("name") or "").strip()[:60]
    # 归属只由服务端决定：编辑沿用原归属，新站点由接口层补上创建者
    site["username"] = site_owner(existing) if existing else ""

    domain = normalise_domain(item.get("domain", site.get("domain")))
    if not domain:
        raise CertError("请填写要签发证书的域名")
    site["domain"] = domain
    if not site["name"]:
        site["name"] = domain

    method = str(item.get("deploy_method", site.get("deploy_method")) or "local").lower()
    if method not in DEPLOY_METHODS:
        raise CertError("部署方式只能是 本机目录 / SSH 远程 / Proxmox 虚拟机 / PVE 容器 / PVE 节点")
    site["deploy_method"] = method

    if method == "pve":
        # 证书由 PVE 落盘到固定路径，目录与重载命令都不需要用户填写
        site["deploy_dir"] = PVE_CERT_DIR
    else:
        deploy_dir = str(item.get("deploy_dir", site.get("deploy_dir")) or "").strip()
        if not deploy_dir:
            raise CertError("请填写证书部署目录")
        if not deploy_dir.startswith("/"):
            raise CertError("部署目录必须是绝对路径，例如 /etc/nginx/ssl")
        deploy_dir = deploy_dir.rstrip("/") or "/"
        if not DEPLOY_DIR_RE.match(deploy_dir) or any(
            part in (".", "..") for part in deploy_dir.split("/")
        ):
            raise CertError("部署目录只能包含字母、数字与 . _ - @ + /，且不能包含 . 或 .. 路径片段")
        site["deploy_dir"] = deploy_dir

    site["cert_filename"] = _safe_filename(
        item.get("cert_filename", site.get("cert_filename")), "fullchain.pem"
    )
    site["key_filename"] = _safe_filename(
        item.get("key_filename", site.get("key_filename")), "privkey.pem"
    )
    if site["cert_filename"] == site["key_filename"]:
        raise CertError("证书文件名与私钥文件名不能相同")

    # 保存时就校验白名单，并把命令规范化成 argv 拼接（前端拿到的就是最终执行形式）
    if method == "pve":
        site["reload_command"] = ""
    else:
        site["reload_command"] = " ".join(
            reload_argv(item.get("reload_command", site.get("reload_command")))
        )
    # --- 签发渠道、附加域名与 ACME 参数 ---
    # 渠道就是厂商注册表里的 kind；ACME 与「托管证书」是两条非厂商通道
    ca = str(item.get("ca", site.get("ca")) or "tencent").lower()
    if ca not in ("acme", "upload") and not is_cloud_provider(ca):
        raise CertError(
            "不支持的签发渠道："
            + ca
            + "（可选："
            + "、".join(PROVIDER_KINDS)
            + "、acme、upload）"
        )
    site["ca"] = ca

    raw_extra = item.get("domains", site.get("domains"))
    if isinstance(raw_extra, str):
        # 界面上是一个逗号分隔的输入框，容忍空格、逗号、分号混用
        raw_extra = re.split(r"[,;\s]+", raw_extra)
    extra: List[str] = []
    for entry in raw_extra or []:
        normalized = normalise_domain(entry)
        if normalized and normalized != site["domain"] and normalized not in extra:
            extra.append(normalized)
    if len(extra) > 5:
        raise CertError("一个站点最多附加 5 个域名")
    site["domains"] = extra

    challenge = str(item.get("acme_challenge", site.get("acme_challenge")) or "dns").lower()
    if challenge not in ("dns", "http"):
        challenge = "dns"
    site["acme_challenge"] = challenge
    webroot = str(item.get("acme_webroot", site.get("acme_webroot")) or "").strip()
    if webroot and not webroot.startswith("/"):
        raise CertError("HTTP-01 的站点根目录必须是绝对路径，例如 /var/www/html")
    site["acme_webroot"] = webroot.rstrip("/") or ("/" if webroot else "")
    provider = str(item.get("acme_dns_provider", site.get("acme_dns_provider")) or "").lower()
    if provider and provider not in dnsproviders.PROVIDERS:
        raise CertError("不支持的 DNS 服务商：" + provider)
    site["acme_dns_provider"] = provider

    # 证书内容只由签发流程写入：请求体里带了也不认，避免伪造/覆盖
    for key in ("acme_pem", "acme_key"):
        site[key] = str((existing or {}).get(key) or "")

    site["auto_renew"] = bool(item.get("auto_renew", site.get("auto_renew", True)))
    site["auto_deploy"] = bool(item.get("auto_deploy", site.get("auto_deploy", True)))
    site["notify_expiring"] = bool(
        item.get("notify_expiring", site.get("notify_expiring", True))
    )
    site["enabled"] = bool(item.get("enabled", site.get("enabled", True)))
    site["notes"] = str(item.get("notes", site.get("notes")) or "").strip()[:200]
    # 环境 / 集群维度：只用于分组、筛选与授权范围，不参与签发逻辑
    site["environment"] = str(item.get("environment", site.get("environment")) or "").strip()[:64]
    site["cluster"] = str(item.get("cluster", site.get("cluster")) or "").strip()[:64]

    try:
        days = int(item.get("renew_before_days", site.get("renew_before_days")) or 0)
    except (TypeError, ValueError):
        days = 0
    site["renew_before_days"] = max(0, min(60, days))

    site["auto_rotate"] = bool(item.get("auto_rotate", site.get("auto_rotate", False)))
    try:
        rotate_days = int(item.get("rotate_before_days", site.get("rotate_before_days")) or 0)
    except (TypeError, ValueError):
        rotate_days = 0
    site["rotate_before_days"] = max(0, min(60, rotate_days))

    # --- 远程部署参数 ---
    site["ssh_host"] = str(item.get("ssh_host", site.get("ssh_host")) or "").strip()
    try:
        port = int(item.get("ssh_port", site.get("ssh_port")) or 22)
    except (TypeError, ValueError):
        port = 22
    site["ssh_port"] = max(1, min(65535, port))
    site["ssh_user"] = str(item.get("ssh_user", site.get("ssh_user")) or "root").strip()
    ssh_auth = str(item.get("ssh_auth", site.get("ssh_auth")) or "password").lower()
    if ssh_auth not in SSH_AUTH_METHODS:
        ssh_auth = "password"
    site["ssh_auth"] = ssh_auth
    for key in SITE_SECRETS:
        # 留空表示沿用已保存的凭据（接口不回传明文，前端提交时必然是空串）
        value = str(item.get(key) or "").strip()
        if not value and existing:
            value = str(existing.get(key) or "")
        site[key] = value
    site["ssh_host_key"] = str(item.get("ssh_host_key", site.get("ssh_host_key")) or "").strip()

    site["agent_node"] = str(item.get("agent_node", site.get("agent_node")) or "").strip()
    if method == "pve":
        site["agent_vmid"] = ""
    else:
        agent_vmid = str(item.get("agent_vmid", site.get("agent_vmid")) or "").strip()
        if agent_vmid and not agent_vmid.isdigit():
            raise CertError("虚拟机 ID 必须是数字")
        site["agent_vmid"] = agent_vmid

    if method == "ssh":
        if not site["ssh_host"]:
            raise CertError("SSH 部署需要填写目标服务器地址")
        if not site["ssh_user"]:
            raise CertError("SSH 部署需要填写登录用户名")
        if ssh_auth == "password" and not site["ssh_password"]:
            raise CertError("SSH 密码认证需要填写密码（已保存的站点可留空表示不修改）")
        if ssh_auth == "key" and not site["ssh_key"]:
            raise CertError("SSH 密钥认证需要粘贴私钥内容（已保存的站点可留空表示不修改）")
    if method == "agent":
        if not site["agent_node"] or not site["agent_vmid"]:
            raise CertError("Guest Agent 部署需要选择目标虚拟机的节点与 VMID")
    if method == "pve":
        if not site["agent_node"]:
            raise CertError("PVE 节点部署需要填写节点名称")
        if not PVE_NODE_RE.match(site["agent_node"]):
            raise CertError("PVE 节点名称不合法：" + site["agent_node"])

    for key in ("cert_id", "pending_cert_id"):
        value = str(item.get(key, site.get(key)) or "").strip()
        site[key] = value

    # 域名集合或渠道变了，旧证书已经覆盖不到新名字：清掉缓存让下次重新签
    if existing and (
        site["domain"] != str(existing.get("domain") or "")
        or site["domains"] != list(existing.get("domains") or [])
        or site["ca"] != str(existing.get("ca") or "tencent")
    ):
        site["acme_pem"] = ""
        site["acme_key"] = ""
        site["cert_id"] = ""
        site["pending_cert_id"] = ""
        set_status(site, -1, changed_at=now_ts())
        site["expire_at"] = 0

    # 渠道与验证方式的硬约束
    all_domains = site_domains(site)
    if not all_domains:
        raise CertError("请填写要签发证书的域名")
    # IP 证书：ACME + HTTP-01（RFC 8738）。DNS-01 无法为 IP 建 _acme-challenge 记录
    if any(acme_mod.is_ip(d) for d in all_domains):
        if site["ca"] != "acme":
            raise CertError("IP 证书只支持 ACME 渠道")
        if site["acme_challenge"] != "http":
            raise CertError("IP 证书只能用 HTTP-01 验证，请把验证方式改成 HTTP")
        if not site["acme_webroot"]:
            raise CertError("HTTP-01 需要填写站点根目录（webroot）")
    if is_cloud_provider(site["ca"]):
        # 各家的免费 DV 证书都只签单域名，且不支持泛域名：在保存时就拦住
        label = provider_label(site["ca"])
        if any(d.startswith("*.") for d in all_domains):
            raise CertError(label + " 免费证书不支持泛域名（*.example.com），请改用 ACME")
        if len(all_domains) > 1 and not PROVIDER_KINDS[site["ca"]].supports_multi_domain:
            raise CertError(label + " 免费证书只支持单域名，多域名请改用 ACME")
    elif site["ca"] == "acme":
        if site["acme_challenge"] == "http" and any(
            d.startswith("*.") for d in all_domains
        ):
            raise CertError("泛域名只能用 DNS-01 验证，请把验证方式改成 DNS")
        if site["acme_challenge"] == "http" and not site["acme_webroot"]:
            raise CertError("HTTP-01 需要填写站点根目录（webroot）")

    # --- 部署目标：多目标优先，否则用站点级字段合成一个 ---
    existing_targets = {
        str(t.get("id")): t
        for t in ((existing or {}).get("targets") or [])
        if isinstance(t, dict)
    }
    raw_target_list = item.get("targets")
    targets: List[Dict[str, Any]] = []
    if isinstance(raw_target_list, list) and raw_target_list:
        for entry in raw_target_list[:10]:
            if not isinstance(entry, dict):
                continue
            targets.append(
                _normalise_target(entry, existing_targets.get(str(entry.get("id"))))
            )
    if not targets:
        targets = [_normalise_target(item, existing_targets.get("default"))]
    site["targets"] = targets
    # 站点级字段跟随第一个目标：列表页摘要与旧接口都还读这几个字段
    first = targets[0]
    site["deploy_method"] = str(first["method"])
    for key in DEFAULT_TARGET:
        # ``id`` / ``name`` 是**目标自己**的身份，不是站点字段：目标名默认是
        # ``primary``（或空串），搬上来会把用户在「站点名称」里填的值直接覆盖掉
        # —— 保存看似成功，读回来却是空的（或者变成 primary）。
        if key in ("id", "name", "method", "last_error", "last_deploy_at"):
            continue
        site[key] = first.get(key)
    return site


# ------------------------------------------------------------------ 配置读写
async def load_tencent(owner: str = "") -> Dict[str, Any]:
    """读取某个用户的腾讯云配置（密钥各自独立）。"""
    raw = await store.get_setting(tencent_key(owner))
    if raw is None and owner and owner == await store.first_admin_username():
        # 升级前的那份全局配置继续对管理员生效，直到他重新保存
        raw = await store.get_setting(LEGACY_TENCENT_KEY)
    cfg = dict(DEFAULT_TENCENT)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                cfg.update(data)
        except ValueError:
            pass
    if cfg.get("secret_key"):
        cfg["secret_key"] = crypto.decrypt(str(cfg["secret_key"]))
    return cfg


async def save_tencent(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存某个用户的腾讯云配置；密钥留空表示沿用旧值。"""
    current = await load_tencent(owner)
    item = raw if isinstance(raw, dict) else {}
    secret_key = str(item.get("secret_key") or "").strip()
    if not secret_key and not item.get("secret_key_clear"):
        secret_key = str(current.get("secret_key") or "")
    dv = str(item.get("dv_auth_method", current.get("dv_auth_method")) or "DNS_AUTO").upper()
    if dv not in ("DNS_AUTO", "DNS", "FILE"):
        raise CertError("域名验证方式只能是 DNS_AUTO / DNS / FILE")
    algo = str(item.get("encrypt_algo", current.get("encrypt_algo")) or "RSA").upper()
    if algo not in ("RSA", "ECC"):
        algo = "RSA"
    try:
        renew_days = int(item.get("renew_before_days", current.get("renew_before_days")) or 15)
    except (TypeError, ValueError):
        renew_days = 15

    cfg = {
        "secret_id": str(item.get("secret_id", current.get("secret_id")) or "").strip(),
        "secret_key": secret_key,
        "dv_auth_method": dv,
        "encrypt_algo": algo,
        "renew_before_days": max(1, min(60, renew_days)),
    }
    stored = dict(cfg)
    stored["secret_key"] = crypto.encrypt(secret_key)
    await store.set_setting(tencent_key(owner), json.dumps(stored, ensure_ascii=False))
    return cfg


# ------------------------------------------------------------- 签发厂商配置
PROVIDER_KEY_PREFIX = "cert_provider:"


def provider_key(kind: str, owner: str = "") -> str:
    """厂商配置的存储 key：``cert_provider:<kind>:<username>``，按用户隔离。"""
    return PROVIDER_KEY_PREFIX + str(kind or "") + ":" + str(owner or "")


def ca_kind(site: Dict[str, Any]) -> str:
    """站点的签发渠道：``tencent`` / ``aliyun`` / ``huawei``，或 ``acme`` / ``upload``。

    老数据没有 ``ca`` 字段，一律当腾讯云处理（历史行为）。
    """
    return str((site or {}).get("ca") or "tencent").strip().lower()


def is_cloud_provider(kind: str) -> bool:
    return str(kind or "") in PROVIDER_KINDS


async def load_provider(kind: str, owner: str = "") -> Dict[str, Any]:
    """读取某个用户在某家厂商上的配置（密文字段在这里解密）。

    腾讯云沿用历史 key（``cert_tencent:<owner>``）与首个管理员的全局兜底，
    所以升级后旧配置继续生效，不需要用户重新填一遍。
    """
    kind = str(kind or "").strip().lower()
    if kind == "tencent":
        return await load_tencent(owner)
    if not is_cloud_provider(kind):
        raise CertError(i18n.tr("不支持的证书签发厂商：") + str(kind or "(空)"))
    cfg = dict(PROVIDER_DEFAULTS.get(kind, {}))
    raw = await store.get_setting(provider_key(kind, owner))
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                cfg.update(data)
        except ValueError:
            pass
    for field in PROVIDER_SECRETS.get(kind, ()):
        text = str(cfg.get(field) or "")
        if text:
            cfg[field] = crypto.decrypt(text) if crypto.is_encrypted(text) else text
    return cfg


def _normalise_provider_cfg(
    kind: str, raw: Any, current: Dict[str, Any]
) -> Dict[str, Any]:
    """按 schema 收口一份厂商配置：密文留空表示沿用旧值，选项越界直接拒绝。"""
    item = raw if isinstance(raw, dict) else {}
    cfg = dict(current)
    for field in PROVIDER_FIELDS.get(kind, []):
        key = str(field.get("key") or "")
        if not key:
            continue
        if field.get("secret"):
            value = str(item.get(key) or "").strip()
            if not value and not item.get(key + "_clear"):
                value = str(current.get(key) or "")
            cfg[key] = value
            continue
        if key not in item:
            continue
        value = item.get(key)
        if field.get("type") == "number":
            try:
                number = int(value)
            except (TypeError, ValueError):
                number = int(current.get(key) or field.get("default") or 0)
            low = int(field.get("min") or 0)
            high = int(field.get("max") or 9999)
            cfg[key] = max(low, min(high, number))
        elif field.get("type") == "select":
            allowed = {str(opt.get("value")) for opt in field.get("options") or []}
            text = str(value or "").strip()
            if text not in allowed:
                raise CertError(
                    i18n.tr("不支持的取值：") + text + i18n.tr("（字段 ") + key + "）"
                )
            cfg[key] = text
        else:
            cfg[key] = str(value or "").strip()
    return cfg


async def save_provider(kind: str, raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存某个用户的厂商配置；密文字段留空表示不修改。"""
    kind = str(kind or "").strip().lower()
    if kind == "tencent":
        return await save_tencent(raw or {}, owner)
    if not is_cloud_provider(kind):
        raise CertError(i18n.tr("不支持的证书签发厂商：") + str(kind or "(空)"))
    current = await load_provider(kind, owner)
    cfg = _normalise_provider_cfg(kind, raw or {}, current)
    stored = dict(cfg)
    for field in PROVIDER_SECRETS.get(kind, ()):
        stored[field] = crypto.encrypt(str(cfg.get(field) or ""))
    await store.set_setting(
        provider_key(kind, owner), json.dumps(stored, ensure_ascii=False)
    )
    return cfg


async def provider_cfg_for(site: Dict[str, Any]) -> Dict[str, Any]:
    """站点对应的厂商配置：证书属于站点归属者，用谁的账号就用谁的密钥。"""
    return await load_provider(ca_kind(site), site_owner(site))


async def cfg_for(site: Dict[str, Any]) -> Dict[str, Any]:
    """兼容旧调用点：等价于 :func:`provider_cfg_for`。"""
    return await provider_cfg_for(site)


async def provider_for(site: Dict[str, Any]) -> Any:
    """造一个已配置好的厂商客户端；没配密钥时给出可读的业务错误。"""
    kind = ca_kind(site)
    if not is_cloud_provider(kind):
        raise CertError(
            i18n.tr("该站点使用的是") + provider_label(kind) + i18n.tr("，不需要云厂商密钥")
        )
    provider = build_provider(kind, await load_provider(kind, site_owner(site)))
    if not provider.configured:
        raise CertError(
            i18n.tr("请先在证书设置里配置")
            + provider_label(kind)
            + i18n.tr("的 API 密钥")
        )
    return provider


# ------------------------------------------------------------------ ACME 配置
ACME_KEY_PREFIX = "cert_acme:"

DEFAULT_ACME: Dict[str, Any] = {
    "email": "",
    "directory": acme_mod.DIRECTORY_LETSENCRYPT,
    "encrypt_algo": "RSA",
    #: 外部账户绑定（RFC 8555 §7.3.4）。GTS / SSL.com / Actalis / Buypass 要求
    "eab_kid": "",
    "eab_hmac_key": "",
    #: 账号密钥（PEM）。首次签发时生成并回写，换掉等于换一个 ACME 账号
    "account_key": "",
    "dns_provider": "",
    #: 加完 TXT 记录后等多久再让 CA 来查。各家 DNS 生效速度差很多，交给用户调
    "dns_wait": 30,
    # 各家 DNS 服务商的默认配置块由 dnsproviders 的 schema 派生（新增一家只改那边）
    **dnsproviders.schema_defaults(),
}

#: 各 provider 里需要加密落库的字段
ACME_SECRET_FIELDS = {
    kind: dnsproviders.secret_keys(kind) for kind in dnsproviders.PROVIDERS
}


def acme_key(owner: str) -> str:
    """ACME 账号配置的存储 key（按用户隔离，与腾讯云密钥同一条约定）。"""
    return ACME_KEY_PREFIX + str(owner or "")


def _decrypt_text(value: Any) -> str:
    text = str(value or "")
    return crypto.decrypt(text) if crypto.is_encrypted(text) else text


async def load_acme(owner: str = "") -> Dict[str, Any]:
    """读取某个用户的 ACME 配置；凭据在库里是密文，这里统一解密。"""
    cfg: Dict[str, Any] = json.loads(json.dumps(DEFAULT_ACME))  # 深拷贝，别改到常量
    raw = await store.get_setting(acme_key(owner))
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for key, value in data.items():
                    if key in ACME_SECRET_FIELDS:
                        if isinstance(value, dict):
                            cfg[key].update(value)
                    elif key in cfg:
                        cfg[key] = value
        except ValueError:
            pass
    cfg["account_key"] = _decrypt_text(cfg.get("account_key"))
    cfg["eab_hmac_key"] = _decrypt_text(cfg.get("eab_hmac_key"))
    for name, fields in ACME_SECRET_FIELDS.items():
        block = cfg.get(name)
        if not isinstance(block, dict):
            block = {}
            cfg[name] = block
        for field in fields:
            block[field] = _decrypt_text(block.get(field))
    return cfg


#: 各 DNS 服务商在 ACME 配置里需要哪几个字段（含非密文），同样由 schema 派生
ACME_DNS_FIELDS = {
    kind: dnsproviders.field_keys(kind) for kind in dnsproviders.PROVIDERS
}

_ACME_FIELD_LABELS = dnsproviders.FIELD_LABELS


def acme_fields() -> List[Dict[str, Any]]:
    """ACME 账号的字段 schema。

    形状与 ``certproviders`` 下发的厂商字段一致，所以前端同一个弹窗就能渲染；
    只是 DNS 凭据要跟着 ``dns_provider`` 走，用 ``show_if`` 声明「选了哪家才出现」。
    """
    fields: List[Dict[str, Any]] = [
        {
            "key": "email",
            "label_key": "cert.acmeEmail",
            "type": "text",
            "required": True,
            "placeholder": "ops@example.com",
        },
        {
            "key": "directory",
            "label_key": "cert.acmeDirectory",
            "type": "select",
            "required": True,
            "options": [
                {"value": value, "label_key": "cert.acmeDir_" + name}
                for name, value in acme_mod.DIRECTORIES
            ],
        },
        {
            "key": "encrypt_algo",
            "label_key": "cert.acmeKeyAlgo",
            "type": "select",
            "options": [
                {"value": "RSA", "label_key": "cert.algoRsa"},
                {"value": "ECC", "label_key": "cert.algoEcc"},
            ],
        },
        {
            "key": "dns_provider",
            "label_key": "cert.acmeProvider",
            "type": "select",
            "options": [{"value": "", "label_key": "cert.acmeProviderNone"}]
            + [
                {"value": key, "label_key": "cert.dnsProvider_" + key}
                for key in dnsproviders.PROVIDERS
            ],
        },
        {
            "key": "dns_wait",
            "label_key": "cert.acmeWait",
            "type": "number",
            "min": 0,
            "max": 900,
            "hint_key": "cert.acmeWaitHint",
        },
        {
            "key": "eab_kid",
            "label_key": "cert.acmeEabKid",
            "type": "text",
            "placeholder": "kid-xxxxxxxx",
            "hint_key": "cert.acmeEabHint",
        },
        {
            "key": "eab_hmac_key",
            "label_key": "cert.acmeEabHmacKey",
            "type": "password",
            "secret": True,
        },
    ]
    for name in dnsproviders.PROVIDERS:
        for item in dnsproviders.form_fields(name):
            key = str(item["key"])
            fields.append(
                {
                    "key": name + "_" + key,
                    "label_key": item["label_key"],
                    "type": "password" if item["secret"] else "text",
                    "secret": item["secret"],
                    # required 也来自注册表：region / username / client_ip 等可留空
                    "required": item["required"],
                    "show_if": {"key": "dns_provider", "in": [name]},
                }
            )
    return fields


def acme_channel_view(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """ACME 账号按「签发渠道」的形状返回，和厂商共用列表与弹窗。"""
    values: Dict[str, Any] = {
        key: cfg.get(key)
        for key in (
            "email",
            "directory",
            "encrypt_algo",
            "dns_provider",
            "dns_wait",
            "eab_kid",
        )
    }
    # EAB HMAC Key 是密文，只回「有没有配」，不回明文
    values["eab_hmac_key"] = ""
    secret_set: Dict[str, bool] = {"eab_hmac_key": bool(cfg.get("eab_hmac_key"))}
    for name, keys in ACME_DNS_FIELDS.items():
        block = cfg.get(name) if isinstance(cfg.get(name), dict) else {}
        for key in keys:
            values[name + "_" + key] = str(block.get(key) or "")
            secret_set[name + "_" + key] = bool(block.get(key))
    return {
        "kind": "acme",
        "label": "ACME（Let's Encrypt / ZeroSSL）",
        "label_key": "cert.providerAcme",
        "tagline": "免费泛域名 / 多域名证书；走 DNS 验证时填 DNS 服务商凭据",
        "tagline_key": "cert.providerAcmeTagline",
        "configured": bool(str(cfg.get("email") or "").strip()),
        "identity_key": "email",
        # ACME 没有「列一次证书」的接口，但可以验证配置：CA 目录可达 / 账号
        # 可注册（含 EAB）+ DNS 凭据能定位托管域。两者都是只读，不签发。
        "test_disabled": False,
        "synchronous": True,
        "fields": acme_fields(),
        "values": values,
        "secret_set": secret_set,
    }


def acme_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """前端弹窗提交的扁平字段 → ``save_acme`` 认识的嵌套结构。"""
    item = raw if isinstance(raw, dict) else {}
    payload: Dict[str, Any] = {
        key: item[key]
        for key in (
            "email",
            "directory",
            "encrypt_algo",
            "dns_provider",
            "dns_wait",
            "eab_kid",
            "eab_hmac_key",
        )
        if key in item
    }
    for name, keys in ACME_DNS_FIELDS.items():
        block = {key: item[name + "_" + key] for key in keys if name + "_" + key in item}
        if block:
            payload[name] = block
    return payload


async def save_acme(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存 ACME 配置；凭据留空表示沿用旧值（与腾讯云密钥同一套约定）。"""
    current = await load_acme(owner)
    item = raw if isinstance(raw, dict) else {}
    directory = str(item.get("directory", current.get("directory")) or "").strip()
    if not directory:
        directory = acme_mod.DIRECTORY_LETSENCRYPT
    if not directory.startswith("https://"):
        raise CertError("ACME 目录必须是 https:// 开头的地址")
    algo = str(item.get("encrypt_algo", current.get("encrypt_algo")) or "RSA").upper()
    if algo not in ("RSA", "ECC"):
        algo = "RSA"
    provider = str(item.get("dns_provider", current.get("dns_provider")) or "").lower()
    if provider and provider not in dnsproviders.PROVIDERS:
        raise CertError("不支持的 DNS 服务商：" + provider)
    try:
        wait = int(item.get("dns_wait", current.get("dns_wait")) or 0)
    except (TypeError, ValueError):
        wait = 30
    cfg: Dict[str, Any] = {
        "email": str(item.get("email", current.get("email")) or "").strip(),
        "directory": directory,
        "encrypt_algo": algo,
        "eab_kid": str(item.get("eab_kid", current.get("eab_kid")) or "").strip(),
        # HMAC Key 留空表示沿用旧值（与其它密文字段同一约定）
        "eab_hmac_key": str(item.get("eab_hmac_key") or "")
        or str(current.get("eab_hmac_key") or ""),
        "account_key": str(item.get("account_key", current.get("account_key")) or ""),
        "dns_provider": provider,
        "dns_wait": max(0, min(900, wait)),
    }
    for name, fields in ACME_SECRET_FIELDS.items():
        current_block = current.get(name) or {}
        incoming = item.get(name) if isinstance(item.get(name), dict) else {}
        block: Dict[str, str] = {}
        for key in current_block:
            block[key] = str(incoming.get(key) or "") or str(current_block.get(key) or "")
        for key in fields:
            block.setdefault(key, str(incoming.get(key) or ""))
        cfg[name] = block

    # 空请求体不能悄悄落一份空配置：对没有历史配置的账号，这等于把 ACME
    # 页面初始化成「已保存但什么都签发不了」。至少要有一种可用凭据。
    has_credential = any(
        str(cfg.get(key) or "").strip()
        for key in ("email", "account_key", "eab_kid", "eab_hmac_key", "dns_provider")
    ) or any(
        str((cfg.get(name) or {}).get(field) or "").strip()
        for name, fields in ACME_SECRET_FIELDS.items()
        for field in fields
    )
    if not has_credential:
        raise CertError(
            "请填写 ACME 邮箱、账号密钥或 DNS 服务商凭据；空配置不会保存"
        )

    stored = json.loads(json.dumps(cfg))
    stored["account_key"] = crypto.encrypt(str(cfg["account_key"]))
    stored["eab_hmac_key"] = crypto.encrypt(str(cfg["eab_hmac_key"]))
    for name, fields in ACME_SECRET_FIELDS.items():
        for field in fields:
            stored[name][field] = crypto.encrypt(str(cfg[name].get(field) or ""))
    await store.set_setting(acme_key(owner), json.dumps(stored, ensure_ascii=False))
    return cfg


# ------------------------------------------------------------------ 站点模板
TEMPLATE_KEY_PREFIX = "cert_templates:"

#: 模板保存的字段：部署方式、目录、文件名、重载命令、Proxmox 目标、续期策略。
#: 刻意不含域名（每个站点不同）与任何密码（模板会被复制粘贴，不该带凭据）。
TEMPLATE_FIELDS = (
    "name",
    "deploy_method",
    "deploy_dir",
    "cert_filename",
    "key_filename",
    "reload_command",
    "ssh_host",
    "ssh_port",
    "ssh_user",
    "ssh_auth",
    "agent_node",
    "agent_vmid",
    "auto_renew",
    "auto_deploy",
    "notify_expiring",
    "auto_delete_old",
    "renew_before_days",
    "ca",
    "acme_challenge",
    "acme_webroot",
    "acme_dns_provider",
    "monitor_enabled",
)

_TEMPLATES_LOCK = asyncio.Lock()


def template_key(owner: str) -> str:
    return TEMPLATE_KEY_PREFIX + str(owner or "")


async def load_templates(owner: str = "") -> List[Dict[str, Any]]:
    """读取某个用户的站点模板（模板不含任何凭据，明文存）。"""
    raw = await store.get_setting(template_key(owner))
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [dict(item) for item in data if isinstance(item, dict) and item.get("id")]


async def save_template(
    raw: Dict[str, Any], owner: str = "", site: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """保存模板。可以从现有站点（``site``）或请求体（``raw``）生成。"""
    item = raw if isinstance(raw, dict) else {}
    source = dict(site or {})
    template: Dict[str, Any] = {
        "id": str(item.get("id") or _new_id()),
        "name": str(item.get("name") or source.get("name") or "").strip()[:40],
    }
    if not template["name"]:
        raise CertError(i18n.tr("请填写模板名称"))
    for key in TEMPLATE_FIELDS:
        if key in item:
            template[key] = item[key]
        elif key in source:
            template[key] = source[key]

    async with _TEMPLATES_LOCK:
        templates = [t for t in await load_templates(owner) if t.get("id") != template["id"]]
        templates.append(template)
        await store.set_setting(
            template_key(owner), json.dumps(templates[-50:], ensure_ascii=False)
        )
    return template


async def delete_template(template_id: str, owner: str = "") -> bool:
    async with _TEMPLATES_LOCK:
        templates = await load_templates(owner)
        remain = [t for t in templates if str(t.get("id")) != str(template_id)]
        if len(remain) == len(templates):
            return False
        await store.set_setting(
            template_key(owner), json.dumps(remain, ensure_ascii=False)
        )
    return True


#: 站点列表是 settings 表里的**一个 JSON 数组**，读-改-写必须串行：主续期作业
#: （6 小时）与退避补跑作业（5 分钟）、以及页面上的保存/同步接口都可能同时落库，
#: 否则后写的一方会用自己那份旧快照盖掉对方刚写进去的状态。
_SITES_LOCK = asyncio.Lock()
#: 续期作业之间也互斥。``update_site`` 一次只覆盖一个站点，但一轮流水线持有多份
#: 站点副本，两轮并存时仍会用旧副本盖掉对方刚写的 pending_cert_id / 退避计数。
_TICK_LOCK = asyncio.Lock()


async def _read_sites() -> List[Dict[str, Any]]:
    """读站点列表（不加锁的版本，只在已持锁的调用点里用）。"""
    raw = await store.get_setting(SETTING_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    sites: List[Dict[str, Any]] = []
    for item in data:
        site = dict(DEFAULT_SITE)
        if isinstance(item, dict):
            site.update({k: v for k, v in item.items() if k in DEFAULT_SITE})
        for key in SITE_SECRETS:
            value = str(site.get(key) or "")
            site[key] = crypto.decrypt(value) if crypto.is_encrypted(value) else value
        targets = site.get("targets")
        if isinstance(targets, list):
            for target in targets:
                if not isinstance(target, dict):
                    continue
                for key in TARGET_SECRETS:
                    value = str(target.get(key) or "")
                    target[key] = crypto.decrypt(value) if crypto.is_encrypted(value) else value
        sites.append(site)
    return sites


def _seal_site(site: Dict[str, Any]) -> Dict[str, Any]:
    """返回凭据字段已加密的站点副本（空值/已加密值原样保留）。"""
    item = dict(site)
    for key in SITE_SECRETS:
        item[key] = crypto.encrypt(str(site.get(key) or ""))
    targets = site.get("targets")
    if isinstance(targets, list):
        item["targets"] = []
        for target in targets:
            sealed = dict(target) if isinstance(target, dict) else {}
            for key in TARGET_SECRETS:
                sealed[key] = crypto.encrypt(str(sealed.get(key) or ""))
            item["targets"].append(sealed)
    return item


async def _write_sites(sites: List[Dict[str, Any]]) -> None:
    """写站点列表（不加锁的版本，只在已持锁的调用点里用）。"""
    stored = [_seal_site(site) for site in sites]
    await store.set_setting(SETTING_KEY, json.dumps(stored, ensure_ascii=False))


async def rewrap_secrets(owner: str = "") -> Dict[str, int]:
    """用当前根密钥重写证书模块内的全部密文（密钥轮换的收尾步骤）。

    只做「解密 → 重新加密」：``_read_sites`` 读出的是明文，``_write_sites``
    会用当前 ``secret_key`` 重新加密，因此站点私钥、SSH 凭据、部署目标凭据
    一次即可完成迁移。厂商配置与 ACME 账号密钥同理（load 解密 / save 加密）。

    ``owner`` 为空表示处理所有用户（管理员轮换场景）；否则只处理该用户的
    厂商配置与 ACME 配置，站点仍按其归属过滤。
    """
    counts = {"sites": 0, "providers": 0, "acme": 0}
    async with _SITES_LOCK:
        raw = await store.get_setting(SETTING_KEY)
        try:
            items = json.loads(raw) if raw else []
        except ValueError:
            items = []
        if not isinstance(items, list):
            items = []
        touched = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            if not ownership.sees(owner, item.get("username")):
                continue
            has_secret = _rewrap_fields(item, SITE_SECRETS)
            for target in item.get("targets") or []:
                if isinstance(target, dict):
                    has_secret = _rewrap_fields(target, TARGET_SECRETS) or has_secret
            if has_secret:
                touched += 1
        # 注意：即使 owner 指定，也整份写回（用当前密钥重加密其余站点是安全的）；
        # 只有计数按 owner 过滤。
        await store.set_setting(SETTING_KEY, json.dumps(items, ensure_ascii=False))
        counts["sites"] = touched

    owners = [owner]
    if not owner:
        try:
            owners = [
                str(item.get("username") or "")
                for item in await store.list_users()
                if str(item.get("username") or "")
            ]
        except Exception:  # noqa: BLE001 - 列不出用户时至少把站点处理完
            logger.warning("轮换密钥时列举用户失败，跳过厂商/ACME 配置", exc_info=True)
            owners = []
    for name in owners:
        for kind in PROVIDER_KINDS:
            try:
                # 腾讯云历史上用的是独立的 key（cert_tencent:<user>），其余厂商走
                # cert_provider:<kind>:<user>。两套都要覆盖，否则腾讯密钥漏轮换。
                setting_key = tencent_key(name) if kind == "tencent" else provider_key(kind, name)
                if await _rewrap_setting(setting_key, PROVIDER_SECRETS.get(kind, ())):
                    counts["providers"] += 1
            except Exception:  # noqa: BLE001 - 单家厂商失败不阻断整轮
                logger.warning("重写厂商凭据失败：%s / %s", name, kind, exc_info=True)
        try:
            acme_fields = ("account_key", "eab_hmac_key")
            if await _rewrap_setting(acme_key(name), acme_fields, nested=True):
                counts["acme"] += 1
        except Exception:  # noqa: BLE001
            logger.warning("重写 ACME 配置失败：%s", name, exc_info=True)
    return counts


def _rewrap_fields(item: Dict[str, Any], fields: tuple) -> bool:
    """就地重写一个字典里的密文字段；返回是否处理过密文。

    解不开的密文直接中止（抛 ``CertError``）：宁可轮换失败，也不能把
    「解不开」写成空串，那等于静默删掉用户的私钥与凭据。
    """
    touched = False
    for field in fields:
        value = str(item.get(field) or "")
        if not crypto.is_encrypted(value):
            continue
        plain = crypto.decrypt(value)
        if not plain:
            raise CertError(
                i18n.pick(
                    "有密文无法用当前/旧根密钥解开，已中止重加密：" + field,
                    "Ciphertext cannot be decrypted with current/previous keys: " + field,
                )
            )
        item[field] = crypto.encrypt(plain)
        touched = True
    return touched


async def _rewrap_setting(key: str, fields: tuple, *, nested: bool = False) -> bool:
    """重写某个 settings 条目里的密文字段（厂商配置 / ACME 配置）。"""
    raw = await store.get_setting(key)
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    touched = _rewrap_fields(data, fields)
    if nested:
        for block in data.values():
            if isinstance(block, dict):
                touched = _rewrap_fields(block, tuple(block.keys())) or touched
    if not touched:
        return False
    await store.set_setting(key, json.dumps(data, ensure_ascii=False))
    return True


async def load_sites() -> List[Dict[str, Any]]:
    async with _SITES_LOCK:
        return await _read_sites()


async def save_sites(sites: List[Dict[str, Any]]) -> None:
    async with _SITES_LOCK:
        await _write_sites(sites)


async def migrate_site_connections() -> int:
    """把存量站点固定到升级时的「当前连接」。

    早期站点的 target 没有 ``connection_id``，部署时按「当前连接」走 —— 默认
    连接一换，证书就悄悄部署到另一台机器上（同名节点 + 同号 VMID 时甚至是
    无关机器）。升级时把当时那条连接写死，之后再换默认连接也不会漂。
    返回改动过的站点数。
    """
    sites = await load_sites()
    active = str(store.get_active_connection_id() or "")
    if not active or not sites:
        return 0
    changed = 0
    for site in sites:
        touched = False
        for target in site.get("targets") or []:
            if str(target.get("connection_id") or ""):
                continue
            target["connection_id"] = active
            touched = True
        # 站点级字段只用于兼容单目标入参，同步补上：旧结构再次合成 target 时才不会丢
        if not str(site.get("connection_id") or ""):
            site["connection_id"] = active
            touched = True
        if touched:
            changed += 1
    if changed:
        await save_sites(sites)
    return changed


def visible_sites(sites: List[Dict[str, Any]], owner: Optional[str]) -> List[Dict[str, Any]]:
    """按可见范围过滤站点：``owner=None``（管理员）表示全部。"""
    if owner is None:
        return list(sites)
    return [site for site in sites if ownership.sees(owner, site_owner(site))]


async def get_site(site_id: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """按 id 取站点；``owner`` 有值时只在该用户的站点里找（管理员传 None）。"""
    for site in visible_sites(await load_sites(), owner):
        if str(site.get("id")) == str(site_id):
            return site
    return None


#: 站点列表跨进程写入的乐观锁重试次数。冲突意味着别的实例刚写过，
#: 重读后基于新快照再改一次即可。
SITE_WRITE_RETRIES = 5


def _load_site_items(raw: str) -> List[Dict[str, Any]]:
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        items = []
    return items if isinstance(items, list) else []


async def update_site(site: Dict[str, Any]) -> Dict[str, Any]:
    """按 id 覆盖站点并落库，返回最新站点。

    多副本下不能只靠进程内锁：两个实例各自持有一份旧快照时，后写的会把
    对方刚写入的 ``pending_cert_id`` / 退避计数盖掉。这里用「快照 CAS」——
    库里内容与本次读到的原始 JSON 一致才写入，否则重读重试。
    """
    async with _SITES_LOCK:
        for _ in range(SITE_WRITE_RETRIES):
            raw = await store.get_setting(SETTING_KEY) or ""
            items = _load_site_items(raw)
            sealed = _seal_site(site)
            for index, item in enumerate(items):
                if isinstance(item, dict) and str(item.get("id")) == str(site.get("id")):
                    items[index] = sealed
                    break
            else:
                items.append(sealed)
            payload = json.dumps(items, ensure_ascii=False)
            if payload == raw:
                return site
            if not raw:
                # 首次写入：只有真正由本次创建成功才算赢，否则重读后走 CAS
                if await store.insert_setting_if_absent(SETTING_KEY, payload):
                    return site
                continue
            if await store.compare_and_set_setting(SETTING_KEY, payload, raw):
                return site
    raise CertError(
        i18n.pick(
            "站点状态写入冲突（可能有其它实例在同时更新），请重试",
            "Concurrent site update conflict (another instance may be writing), please retry",
        )
    )


async def delete_site(site_id: str) -> bool:
    async with _SITES_LOCK:
        for _ in range(SITE_WRITE_RETRIES):
            raw = await store.get_setting(SETTING_KEY) or ""
            items = _load_site_items(raw)
            remain = [
                item for item in items if str((item or {}).get("id")) != str(site_id)
            ]
            if len(remain) == len(items):
                return False
            payload = json.dumps(remain, ensure_ascii=False)
            if not raw:
                if await store.insert_setting_if_absent(SETTING_KEY, payload):
                    return True
                continue
            if await store.compare_and_set_setting(SETTING_KEY, payload, raw):
                return True
    raise CertError(
        i18n.pick(
            "站点删除冲突（可能有其它实例在同时更新），请重试",
            "Concurrent site deletion conflict (another instance may be writing), please retry",
        )
    )


async def purge_site_data(site_id: str) -> Dict[str, int]:
    """站点删除后的级联清理：运行记录 / 部署日志 / 队列 / 租约 / 审批实例。

    站点配置是唯一事实来源（清单表每次都从它重建），但下面这些是按 ``site_id``
    记账的独立表，删站点时不会跟着走：

    * ``cert_flow_run``（连同步骤 / 日志 / 产物）—— 否则运行记录页签里还挂着
      一台已经不存在的机器，点进去查不到站点；
    * ``cert_deploy_log`` —— 部署日志仍能查到，但归属的站点已经没了；
    * ``cert_job`` —— 队列里残留的 tick 会被反复取出、反复失败；
    * ``cert_lease`` —— 占着租约（虽然会过期，但同号新站点可能立刻被挡住）；
    * ``cert_workflow_run`` —— 审批实例引用的是已删除的站点。

    任何一步失败都只记日志：站点已经删掉了，善后失败不能把「删除成功」变成
    500（否则用户会重试，而第二次是 404，更难查）。返回各表实际删除的行数，
    供审计与前端提示使用。
    """
    counts = {"runs": 0, "logs": 0, "jobs": 0, "leases": 0, "workflow_runs": 0}
    sid = str(site_id or "")
    if not sid:
        return counts
    try:
        async with database.connect() as db:
            cursor = await db.execute(
                "SELECT id FROM cert_flow_run WHERE site_id = ?", (sid,)
            )
            run_ids = [str(row["id"]) for row in (await cursor.fetchall()) or []]
            if run_ids:
                marks = ",".join("?" for _ in run_ids)
                await db.execute(
                    f"DELETE FROM cert_flow_step WHERE run_id IN ({marks})",
                    tuple(run_ids),
                )
                await db.execute(
                    f"DELETE FROM cert_flow_step_log WHERE run_id IN ({marks})",
                    tuple(run_ids),
                )
                await db.execute(
                    f"DELETE FROM cert_flow_artifact WHERE run_id IN ({marks})",
                    tuple(run_ids),
                )
                cursor = await db.execute(
                    f"DELETE FROM cert_flow_run WHERE id IN ({marks})",
                    tuple(run_ids),
                )
                counts["runs"] = cursor.rowcount or 0
            cursor = await db.execute(
                "DELETE FROM cert_deploy_log WHERE site_id = ?", (sid,)
            )
            counts["logs"] = cursor.rowcount or 0
            cursor = await db.execute(
                "DELETE FROM cert_job WHERE site_id = ?", (sid,)
            )
            counts["jobs"] = cursor.rowcount or 0
            cursor = await db.execute(
                "DELETE FROM cert_lease WHERE site_id = ?", (sid,)
            )
            counts["leases"] = cursor.rowcount or 0
            await db.commit()
    except Exception:  # noqa: BLE001 - 善后失败不影响「站点已删除」
        logger.warning("清理站点残留数据失败（%s）", sid, exc_info=True)
    try:
        counts["workflow_runs"] = await certworkflow_run.delete_for_site(sid)
    except Exception:  # noqa: BLE001
        logger.warning("清理站点审批实例失败（%s）", sid, exc_info=True)
    return counts


async def detach_workflow(owner: str, workflow_id: str) -> int:
    """把某用户名下绑定了该工作流的站点解绑，返回受影响的站点数。

    工作流定义被删掉之后，站点的 ``workflow_id`` 会变成悬空引用：闸门逻辑
    （``certworkflow_gate``）会检测到并放弃签发，但证书页仍显示「已绑定」。
    删除定义时顺手解绑，界面与数据才一致。
    """
    wid = str(workflow_id or "")
    if not wid:
        return 0
    async with _SITES_LOCK:
        for _ in range(SITE_WRITE_RETRIES):
            raw = await store.get_setting(SETTING_KEY) or ""
            items = _load_site_items(raw)
            changed = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("workflow_id") or "") != wid:
                    continue
                if str(item.get("username") or "") != str(owner or ""):
                    continue
                item["workflow_id"] = ""
                # 审批挂起标记也一起清：否则站点永远停在「等审批」，
                # 而审批已经不可能再来了。
                if item.get("approval_pending"):
                    item["approval_pending"] = False
                changed += 1
            if not changed:
                return 0
            payload = json.dumps(items, ensure_ascii=False)
            if not raw:
                if await store.insert_setting_if_absent(SETTING_KEY, payload):
                    return changed
                continue
            if await store.compare_and_set_setting(SETTING_KEY, payload, raw):
                return changed
    raise CertError(
        i18n.pick(
            "站点解绑冲突（可能有其它实例在同时更新），请重试",
            "Concurrent site update conflict (another instance may be writing), please retry",
        )
    )


# ------------------------------------------------------------------ 部署日志
SCHEMA = """
CREATE TABLE IF NOT EXISTS cert_deploy_log (
    id        BIGINT NOT NULL AUTO_INCREMENT,
    username  VARCHAR(64) NOT NULL DEFAULT '',
    site_id   VARCHAR(64),
    site_name VARCHAR(128),
    domain    VARCHAR(255),
    action    VARCHAR(64),
    result    VARCHAR(32),
    detail    TEXT,
    ts        BIGINT,
    -- 流水线归因：哪一次运行（cert_flow_run.id）、哪一步（cert_flow_step.node_id）。
    -- 手工触发的动作（部署 / 绑定 / 导入 / 吊销）没有运行上下文，两列为空串，
    -- 日志仍然可查，只是不会挂到某个步骤下。
    run_id    VARCHAR(48) NOT NULL DEFAULT '',
    node_id   VARCHAR(32) NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    KEY idx_cert_log_owner (username, ts DESC),
    KEY idx_cert_log_ts (ts DESC),
    -- 步骤内联日志的主查询：WHERE run_id = ? AND node_id = ? ORDER BY id
    KEY idx_cert_log_run (run_id, node_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 证书库存快照：由站点全量派生后物化（见 _rebuild_inventory_table）。
-- 站点仍是唯一事实来源；这张表只服务于统计与到期日历，避免每次统计都重新
-- 解析站点 JSON。每次读取清单时整体重建，所以不会出现两份数据各自漂移。
CREATE TABLE IF NOT EXISTS cert_inventory (
    username   VARCHAR(64)  NOT NULL DEFAULT '',
    cert_id    VARCHAR(128) NOT NULL,
    provider   VARCHAR(32)  NOT NULL DEFAULT '',
    domains    TEXT,
    status     INT          NOT NULL DEFAULT 0,
    expire_at  BIGINT       NOT NULL DEFAULT 0,
    days_left  INT,
    updated_at BIGINT       NOT NULL DEFAULT 0,
    PRIMARY KEY (username, cert_id, provider),
    KEY idx_cert_inventory_expire (expire_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 站点执行租约：同一站点同一时刻只允许一个 worker 跑流水线。
-- 多副本部署时进程内锁跨不过去，这条记录是唯一的仲裁点；过期即可被抢占，
-- 所以进程崩溃不会留下永久死锁。
CREATE TABLE IF NOT EXISTS cert_lease (
    site_id    VARCHAR(64) NOT NULL,
    holder     VARCHAR(96) NOT NULL DEFAULT '',
    expires_at BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (site_id),
    KEY idx_cert_lease_expire (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 待办队列：建站即签发、部署失败重试这类「稍后要做」的动作先入队，
-- 由独立的轻量作业消费。相比扫全表，入队是 O(1)、重启不丢、重试次数可查。
CREATE TABLE IF NOT EXISTS cert_job (
    id         BIGINT      NOT NULL AUTO_INCREMENT,
    site_id    VARCHAR(64) NOT NULL,
    action     VARCHAR(24) NOT NULL DEFAULT 'tick',
    not_before BIGINT      NOT NULL DEFAULT 0,
    state      VARCHAR(16) NOT NULL DEFAULT 'queued',
    attempts   INT         NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at BIGINT      NOT NULL DEFAULT 0,
    updated_at BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    KEY idx_cert_job_due (state, not_before),
    KEY idx_cert_job_site (site_id, state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        columns = await database.table_columns(db, "cert_deploy_log")
        # 旧库补列：日志按用户隔离
        if "username" not in columns:
            await db.execute(
                "ALTER TABLE cert_deploy_log ADD COLUMN username VARCHAR(64) NOT NULL DEFAULT ''"
            )
        # 旧库补列：日志归因到运行 / 步骤。升级前写下的日志两列为空串，
        # 仍然照常展示，只是不会出现在某一步的「本步日志」里。
        if "run_id" not in columns:
            await db.execute(
                "ALTER TABLE cert_deploy_log ADD COLUMN run_id VARCHAR(48) NOT NULL DEFAULT ''"
            )
        if "node_id" not in columns:
            await db.execute(
                "ALTER TABLE cert_deploy_log ADD COLUMN node_id VARCHAR(32) NOT NULL DEFAULT ''"
            )
        await db.commit()
        await _ensure_log_index(db, "idx_cert_log_run", "(run_id, node_id, id)")
    # 流水引擎的表与内置定义。表始终建好，与开关是否打开无关：这样「先升级建表、
    # 再打开 certflow_enabled」不需要二次发版，回滚也只是把开关关掉。
    await certflow_store.init_table()
    await seed_flow_definition()


async def _ensure_log_index(db: Any, name: str, columns: str) -> None:
    """补建索引。``CREATE INDEX`` 没有 ``IF NOT EXISTS``，只能先查一次元数据。

    只在启动时跑一次，多查一条 information_schema 的代价可以忽略；用
    ``ALTER TABLE ... ADD INDEX`` 也能做，但重复执行同样报错，本质一样。
    """
    cursor = await db.execute(
        "SELECT COUNT(*) AS n FROM information_schema.statistics"
        " WHERE table_schema = DATABASE() AND table_name = 'cert_deploy_log'"
        " AND index_name = ?",
        (name,),
    )
    row = await cursor.fetchone()
    if row and int(row["n"] or 0) == 0:
        await db.execute(f"CREATE INDEX {name} ON cert_deploy_log {columns}")
        await db.commit()


async def seed_flow_definition() -> None:
    """把内置的续期流水定义写进定义表（按版本幂等 upsert）。

    失败只记日志：定义表是旁路，建不出来不该拦住面板启动 —— 旧线性流水仍然
    能跑完一整轮续期。
    """
    try:
        await certflow_store.save_definition(RENEW_FLOW)
    except Exception:  # noqa: BLE001 - 定义落库失败不影响签发
        logger.debug("写入证书流水定义失败", exc_info=True)


def log_attribution(
    run_id: Optional[str] = None, node_id: Optional[str] = None
) -> Tuple[str, str]:
    """算出这条日志该归到「哪次运行的哪一步」。

    显式参数优先（``None`` 才算「没指定」，空串是明确的「不属于任何运行」），
    否则读流水线上下文。抽成独立函数是为了能直接单测这条优先级。

    归因是排障用的旁路信息，任何异常都不该让它变成签发路径上的失败点，
    所以这里不做校验、不做截断（截断在写库处统一做）。
    """
    resolved_run = certflow.current_run_id() if run_id is None else str(run_id)
    resolved_node = certflow.current_node_id() if node_id is None else str(node_id)
    return resolved_run, resolved_node


async def record_log(
    site: Dict[str, Any],
    action: str,
    result: str,
    detail: str,
    *,
    run_id: Optional[str] = None,
    node_id: Optional[str] = None,
) -> None:
    """记一条部署日志，并尽量归因到「哪次运行的哪一步」。

    归因优先级：

    1. **显式传入**（``run_id`` / ``node_id`` 不为 None）—— 少数需要跨步骤归属的
       动作，比如部署成功后对 CA 侧的收尾清理，写起来更直白；
    2. **流水线上下文** —— ``certflow.step_scope`` 记录了运行 id，
       ``enter_step`` 记录了当前步骤，``record_log`` 自己读。绝大多数调用点
       （签发 / 同步 / 部署 / 清理 / 提醒）走这条，签名一行没改；
    3. **都取不到就是空串** —— 手工接口（立即部署 / 绑定 / 导入 / 吊销）以及
       调度器在流水线之外补记的失败日志。这类日志照常出现在「操作日志」里，
       只是不进某一步的「本步日志」。

    归因失败绝不能反过来影响签发，所以读上下文这一层不做任何校验。
    """
    resolved_run, resolved_node = log_attribution(run_id, node_id)
    async with database.connect() as db:
        await db.execute(
            "INSERT INTO cert_deploy_log"
            " (username, site_id, site_name, domain, action, result, detail, ts,"
            " run_id, node_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                site_owner(site),
                str(site.get("id") or ""),
                str(site.get("name") or ""),
                str(site.get("domain") or ""),
                action,
                result,
                detail[:800],
                now_ts(),
                resolved_run[:48],
                resolved_node[:32],
            ),
        )
        await db.commit()


async def logs(
    limit: int = 80,
    site_id: str = "",
    owner: "ownership.Scope" = None,
    *,
    run_id: str = "",
    node_id: str = "",
    after_id: int = 0,
    ascending: bool = False,
) -> List[Dict[str, Any]]:
    """部署日志查询。

    ``owner`` 支持三种形态（与 ``security.visible_owners`` 的三态一致）：
    ``None``（管理员）返回全部；单个用户名只看该用户；用户名集合（租户
    ``shared`` / 租户管理员）按 ``IN (...)`` 过滤。**集合不能当单个绑定参数用** ——
    直接塞进 ``username = ?`` 会让 MySQL 报「Operand should contain 1 column(s)」。

    可按运行 / 步骤过滤，``after_id`` 是做增量拉取的游标（自增主键，比时间戳更
    可靠 —— 同一秒里可能连着写好几条）。

    ``ascending=True`` 时按写入顺序返回：步骤内的日志要的是「先申请、后下载、
    再写盘」的因果顺序，倒序读起来是反的。
    """
    clauses: List[str] = []
    params: List[Any] = []
    if site_id:
        clauses.append("site_id = ?")
        params.append(str(site_id))
    if owner is not None:
        if isinstance(owner, str):
            clauses.append("username = ?")
            params.append(owner)
        else:
            names = sorted({str(name) for name in owner if str(name)})
            if not names:
                # 空集合 = 什么都看不见（不能退化成「不过滤」）
                return []
            marks = ", ".join("?" for _ in names)
            clauses.append(f"username IN ({marks})")
            params.extend(names)
    if run_id:
        clauses.append("run_id = ?")
        params.append(str(run_id))
    if node_id:
        clauses.append("node_id = ?")
        params.append(str(node_id))
    if after_id:
        clauses.append("id > ?")
        params.append(int(after_id))
    sql = "SELECT * FROM cert_deploy_log"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    # 同一秒内的多条日志靠 id 定序：只用 ts 排序时，同一轮的「写盘 → 重载 → 推送」
    # 可能被排成任意顺序。
    sql += " ORDER BY id ASC" if ascending else " ORDER BY ts DESC, id DESC"
    sql += " LIMIT ?"
    params.append(max(1, min(500, limit)))
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def run_logs(
    run_id: str,
    node_id: str = "",
    after_id: int = 0,
    limit: int = 200,
    owner: "ownership.Scope" = None,
) -> Dict[str, Any]:
    """某次运行的步骤日志（增量拉取）。

    ``owner`` 透传给底层查询做归属过滤 —— 一次运行的日志本就属于同一个人，
    但流式接口是长连接，多一层约束总比只靠调用方记着更稳妥。

    ``cursor`` 是本次返回的最大主键 id，下一次把它当 ``after_id`` 传回来即可拿到
    新增部分。用主键而不是时间戳：部署阶段「写盘 → 重载 → 推送」常常落在同一秒，
    用秒级时间戳做游标会漏行或重复。
    """
    items = await logs(
        limit=limit,
        owner=owner,
        run_id=run_id,
        node_id=node_id,
        after_id=after_id,
        ascending=True,
    )
    return {
        "items": items,
        "cursor": int(items[-1]["id"]) if items else int(after_id or 0),
        "node_id": node_id,
    }


async def run_detail(run_id: str, owner: Optional[str] = None) -> Dict[str, Any]:
    """运行详情：运行头 + 逐步状态 + **每一步的部署日志**。

    ``cert_flow_run`` 里可能没有这条运行：开关关闭时旧调度器不写运行表，但它
    照样会把日志归因到 ``run_id``/``node_id``。所以这里把「运行头」当成可选的，
    无论有没有，都返回同一套 ``logs`` / ``groups``，前端不必写两条分支。
    """
    head = await certflow_store.get_run(run_id)
    rows = await logs(limit=500, run_id=run_id, ascending=True)
    if owner is not None:
        rows = [r for r in rows if ownership.sees(owner, r.get("username"))]

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("node_id") or ""), []).append(row)

    detail: Dict[str, Any] = dict(head) if head else {
        "id": run_id,
        "status": "",
        "steps": [],
        "artifacts": [],
    }
    for step in detail.get("steps") or []:
        step["logs"] = grouped.get(str(step.get("node_id") or ""), [])
    detail["logs"] = rows
    detail["groups"] = grouped
    return detail


async def run_manual(
    site: Dict[str, Any],
    node_id: str,
    job: Any,
    *,
    trigger: str = "manual",
    version: int = 0,
) -> Any:
    """把一次手动动作（申请 / 部署 / 同步 / 轮换 / 吊销 / 导入 / 绑定）跑成一条运行。

    以前手动接口直接调底层函数，站点上只留一句 ``last_run``，运行详情里什么都
    看不到。现在走 :func:`certflow.execute_unit`：

    * 动作内部调用的 ``record_log`` 与 ``emit_step`` 都会归因到这一步（含子步骤）；
    * 运行头与步骤写进 ``cert_flow_run`` / ``cert_flow_step``（引擎开关打开时），
      于是手动动作、定时续期、工作流审批在运行历史里是同一套记录；
    * 失败时异常原样抛出（``run.exc``），接口层原有的 400 / 500 分支不用改。

    用法::

        result = await run_manual(site, "deploy", lambda: deploy_site(site, action="renew"))
    """
    sink = (
        certflow_store.SqlSink(site, settings.certflow_store_payload)
        if settings.certflow_enabled
        else None
    )
    run = await certflow.execute_unit(
        site,
        node_id,
        job,
        trigger=trigger,
        node_type=node_id or "manual",
        pipeline="cert-manual",
        version=int(version or RENEW_FLOW_VERSION),
        sink=sink,
    )
    certflow.project_last_run(site, run)
    try:
        await update_site(site)
    except Exception:  # noqa: BLE001 - 运行记录落库失败不该让动作本身失败
        logger.debug("写入手动运行记录失败", exc_info=True)
    if run.failed:
        if run.exc is not None:
            raise run.exc
        raise CertError(str(run.error or i18n.tr("执行失败")))
    return run.value


#: 「重跑这一步」支持的动作：只放行**不需要额外输入**的步骤。
#: 导入 / 绑定依赖用户当时粘贴的 PEM 或选择的证书 ID，重跑只能回站点上做。
RETRYABLE_STEPS = ("issue", "deploy", "sync", "rotate", "revoke")


async def retry_run(run_id: str, owner: Optional[str] = None) -> Dict[str, Any]:
    """从运行里失败的那一步重跑一次动作。

    语义是「再执行一次同样的动作」，不是续跑整条流程：失败多半来自外部状态
    （CA 抖动、目标主机不可达），重新执行才有意义。新运行会重新投影到站点，
    页面刷新即可看到新的时间线。
    """
    head = await certflow_store.get_run(run_id)
    if not head:
        raise CertError(i18n.tr("运行记录不存在"))
    site = await get_site(str(head.get("site_id") or ""), owner)
    if not site:
        raise CertError(i18n.tr("站点不存在"))
    steps = [
        item for item in head.get("steps") or [] if not str(item.get("parent_id") or "")
    ]
    target = next(
        (item for item in steps if str(item.get("status")) == "failed"), None
    ) or (steps[0] if steps else None)
    node_id = str((target or {}).get("node_id") or "")
    if node_id not in RETRYABLE_STEPS:
        raise CertError(
            i18n.pick(
                "该步骤需要原始输入（PEM / 证书 ID），请在站点上重新执行",
                "This step needs its original input (PEM / certificate ID); retry it from the site",
            )
        )
    if node_id == "issue":
        job = lambda: apply_certificate(site, None, renew=bool(site.get("cert_id")))
    elif node_id == "deploy":
        action = "renew" if site.get("pending_cert_id") else "deploy"
        job = lambda: deploy_site(site, None, action=action, force=True)
    elif node_id == "sync":
        job = lambda: sync_site_cert(site)
    elif node_id == "rotate":
        job = lambda: rotate_site(site, None, deploy=True)
    else:
        job = lambda: revoke_certificate(site, int(site.get("revoke_reason") or 0))
    result = await run_manual(site, node_id, job, trigger="retry")
    detail = str(result.get("detail") or "") if isinstance(result, dict) else ""
    return {
        "run_id": str(site.get("last_run_id") or ""),
        "site_id": str(site.get("id") or ""),
        "step": node_id,
        "detail": detail,
    }


async def clear_logs(owner: "ownership.Scope" = None) -> int:
    """清空部署日志；``owner`` 的语义与 :func:`logs` 相同（集合按 ``IN`` 过滤）。"""
    sql = "DELETE FROM cert_deploy_log"
    params: Tuple[Any, ...] = ()
    if owner is not None:
        if isinstance(owner, str):
            sql += " WHERE username = ?"
            params = (owner,)
        else:
            names = sorted({str(name) for name in owner if str(name)})
            if not names:
                return 0
            marks = ", ".join("?" for _ in names)
            sql += f" WHERE username IN ({marks})"
            params = tuple(names)
    async with database.connect() as db:
        cursor = await db.execute(sql, params)
        removed = cursor.rowcount or 0
        await db.commit()
    return removed


# ------------------------------------------------------------------ 文件写入
def _in_container() -> bool:
    """面板是否跑在容器里（Docker / Podman）。"""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def local_deploy_hint() -> str:
    """容器内运行时「本机目录」写的是容器文件系统，宿主机 Web 服务器读不到。

    这里只负责给页面一句提示：面板直接跑在宿主机上时 ``local`` 方式完全有效，
    所以不能在后端拦截，只能在 UI 上说清楚。
    """
    if _in_container():
        return i18n.t("cert.localDeployInContainer")
    return ""


def deploy_target_text(site: Dict[str, Any]) -> str:
    """部署目标的简短描述，用于日志与页面展示。"""
    directory = str(site.get("deploy_dir") or "")
    method = str(site.get("deploy_method") or "local")
    if method == "ssh":
        return (
            str(site.get("ssh_user") or "root") + "@" + str(site.get("ssh_host") or "")
            + ":" + str(site.get("ssh_port") or 22) + directory
        )
    if method == "agent":
        return (
            "VM " + str(site.get("agent_vmid") or "") + "@" + str(site.get("agent_node") or "")
            + directory
        )
    if method == "pve":
        return i18n.pick("PVE 节点 ", "PVE node ") + str(site.get("agent_node") or "?")
    if method == "tencent_clb":
        return (
            "Tencent CLB "
            + str(site.get("lb_id") or "?")
            + " / "
            + str(site.get("listener_id") or "?")
        )
    if method == "aliyun_slb":
        return (
            "Aliyun SLB "
            + str(site.get("lb_id") or "?")
            + ":"
            + str(site.get("listener_port") or 443)
        )
    if method in ("tencent_cdn", "aliyun_cdn"):
        prefix = "Tencent CDN " if method.startswith("tencent") else "Aliyun CDN "
        return prefix + str(site.get("cdn_domain") or "?")
    return i18n.tr("本机 ") + directory


def _site_files(site: Dict[str, Any], bundle: Dict[str, Any]) -> List[Tuple[str, str, int]]:
    return [
        (str(site.get("cert_filename") or "fullchain.pem"), bundle["fullchain"], 0o644),
        (str(site.get("key_filename") or "privkey.pem"), bundle["private_key"], 0o600),
    ]


def _atomic_write(path: Path, text: str, mode: int) -> None:
    """原子写入：先写临时文件再 rename，避免 Web 服务器读到半个证书。"""
    tmp = path.with_name("." + path.name + ".tmp-" + secrets.token_hex(4))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _reload_argv_checked(command: str) -> List[str]:
    """取重载命令的 argv；旧数据里不合规的命令按「重载失败」处理。

    走到部署这一步时证书文件已经写好了，命令不合规不该让整个接口 400，
    否则用户会以为证书没部署。转成 :class:`ReloadError` 后由 ``deploy_site``
    记成「已写入、但重载失败」，用户改完命令重试即可。
    """
    try:
        return reload_argv(command)
    except CertError as exc:
        raise ReloadError(str(exc)) from exc


def _kill_tree(proc: Any) -> None:
    """超时后连同子进程一起杀掉。

    ``start_new_session=True`` 让子进程自成一个进程组，只 kill 主进程会留下
    孙进程（例如命令里再起的辅助脚本），所以整组 SIGKILL。
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _run_reload(command: str) -> str:
    """在本机执行重载命令，返回输出摘要；失败抛 :class:`ReloadError`。"""
    # 不经过 shell：命令在保存时已过白名单，这里再解析一次做纵深防御
    argv = _reload_argv_checked(command)
    if not argv:
        return ""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        raise ReloadError(i18n.tr("无法执行重载命令：") + str(exc)) from exc
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=RELOAD_TIMEOUT)
    except asyncio.TimeoutError as exc:
        _kill_tree(proc)
        raise ReloadError(
            i18n.pick("重载命令执行超时（", "Reload command timed out (")
            + str(RELOAD_TIMEOUT)
            + i18n.pick(" 秒）：", "s): ")
            + command
        ) from exc
    text = (out or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise ReloadError(
            i18n.tr("重载命令返回 ")
            + str(proc.returncode)
            + i18n.tr("：")
            + (text[-300:] or command)
        )
    return text[-300:]


# ------------------------------------------------------------- 本机目录部署
def _snapshot(files: List[Tuple[Path, int]]) -> List[Tuple[Path, int, Any]]:
    """记录部署前的文件内容，供重载失败时回滚。"""
    snap: List[Tuple[Path, int, Any]] = []
    for path, mode in files:
        try:
            snap.append((path, mode, path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            snap.append((path, mode, None))  # 文件不存在（或不是文本）：回滚时删掉
    return snap


def _rollback(snap: List[Tuple[Path, int, Any]]) -> bool:
    """把部署前的文件写回去；返回是否全部成功。"""
    ok = True
    for path, mode, text in snap:
        try:
            if text is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write(path, text, mode)
        except OSError:
            ok = False
    return ok


def _deploy_roots() -> List[str]:
    """本机部署允许的根目录（默认值 + 环境变量追加）。"""
    roots = list(LOCAL_DEPLOY_ROOTS)
    for item in os.environ.get(_LOCAL_DEPLOY_ROOTS_ENV, "").split(":"):
        text = item.strip()
        if text.startswith("/"):
            roots.append(text)
    out: List[str] = []
    for root in roots:
        norm = os.path.normpath(root)
        if norm not in out:
            out.append(norm)
    return out


def _within(path: str, root: str) -> bool:
    """``path`` 是否等于 ``root`` 或位于其下（按路径分段，不按字符串前缀）。"""
    base = root.rstrip("/") or "/"
    return path == base or path.startswith(base.rstrip("/") + "/")


def local_deploy_dir(raw: Any) -> Path:
    """把 ``deploy_dir`` 解析成**本机**可写的目标目录；越界直接抛 :class:`CertError`。

    这是证书部署唯一写本机文件系统的入口，必须在写盘前（而不是在保存配置时）
    判定：模板、历史数据、旧版本落库的值都绕过了保存期校验。

    三道检查：字符集与 ``.``/``..``（拼进远程命令的老问题）→ ``resolve()`` 后
    是否仍在允许的根目录内（同时挡掉符号链接逃逸）→ 是否落在禁止写入的系统路径。
    """
    text = str(raw or "").strip()
    if not text or not text.startswith("/"):
        raise CertError("部署目录必须是绝对路径，例如 /etc/nginx/ssl")
    if not DEPLOY_DIR_RE.match(text.rstrip("/") or "/") or any(
        part in (".", "..") for part in text.split("/")
    ):
        raise CertError("部署目录只能包含字母、数字与 . _ - @ + /，且不能包含 . 或 .. 路径片段")
    try:
        # resolve() 会把符号链接展开：``/var/www/ssl -> /root`` 这类跳板在这里失效
        target = Path(text).resolve()
    except OSError as exc:
        raise CertError("部署目录无法解析：" + str(exc)) from exc
    resolved = str(target)
    if resolved == "/":
        raise CertError("部署目录不能是根目录")
    for denied in LOCAL_DEPLOY_DENY:
        if _within(resolved, denied):
            raise CertError("不允许写系统配置/认证相关目录：" + resolved)
    roots = _deploy_roots()
    if not any(_within(resolved, root) for root in roots):
        raise CertError(
            "本机部署目录必须在以下目录之内："
            + "、".join(roots)
            + "（确有需要可用 "
            + _LOCAL_DEPLOY_ROOTS_ENV
            + " 追加）"
        )
    return target


def _preflight_local(
    site: Dict[str, Any], target_dir: Path, files: List[Tuple[Path, int]]
) -> None:
    """部署前检查：目录可写、文件名合法、重载命令能被解析。

    这些都能在"写盘之前"发现：写完了再发现命令不合法，轻则留下半套证书，
    重则站点 502 而用户以为是证书问题。
    """
    problems: List[str] = []
    if not os.access(str(target_dir), os.W_OK):
        problems.append(i18n.tr("部署目录不可写：") + str(target_dir))
    for path, _mode in files:
        name = path.name
        if not name or name in (".", "..") or "/" in name:
            problems.append(i18n.tr("证书文件名不合法：") + repr(name))
    command = str(site.get("reload_command") or "").strip()
    if command:
        try:
            reload_argv(command)
        except CertError as exc:
            problems.append(str(exc))
    if problems:
        raise CertError(
            i18n.tr("部署前检查未通过：") + i18n.pick("；", "; ").join(problems)
        )


async def _push_local(site: Dict[str, Any], bundle: Dict[str, Any]) -> Tuple[str, str]:
    # 目录可能在保存时是合法的、之后被换成符号链接；也可能来自模板或旧版本数据。
    # 写盘前一律重新解析 + 白名单校验（见 local_deploy_dir）。
    target_dir = local_deploy_dir(site.get("deploy_dir"))
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CertError(i18n.tr("创建部署目录失败：") + str(exc)) from exc

    files = [
        (target_dir / name, mode)
        for name, _content, mode in _site_files(site, bundle)
    ]
    _preflight_local(site, target_dir, files)
    snap = _snapshot(files)

    names: List[str] = []
    for name, content, mode in _site_files(site, bundle):
        path = target_dir / name
        try:
            _atomic_write(path, content, mode)
        except OSError as exc:
            _rollback(snap)
            raise CertError(i18n.tr("写入证书文件失败：") + str(exc)) from exc
        names.append(path.name)

    detail = i18n.pick("已写入本机 ", "Written to local ")
    detail += (
        str(target_dir)
        + i18n.pick("（", " (")
        + " / ".join(names)
        + i18n.pick("，来源 ", ", from ")
        + str(bundle["chain_file"])
        + i18n.pick("）", ")")
    )
    command = str(site.get("reload_command") or "").strip()
    if command:
        try:
            output = await _run_reload(command)
        except ReloadError as exc:
            # 新证书写进去了但服务没起来 —— 先把旧文件放回去再重载一次，
            # 让站点继续用上一份有效证书，而不是挂着一份没生效的新证书。
            rolled = _rollback(snap)
            if rolled:
                try:
                    await _run_reload(command)
                except ReloadError:
                    pass
            raise ReloadError(
                str(exc)
                + (
                    i18n.pick("；已回滚到上一份证书", "; rolled back to the previous certificate")
                    if rolled
                    else i18n.pick("；回滚失败，请人工检查", "; rollback failed, check manually")
                )
            ) from exc
        detail += i18n.tr("，重载命令已执行") + (i18n.tr("：") + output if output else "")
    return detail, ""


# ---------------------------------------------------------------- SSH 部署
def _fingerprint(key: Any) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _parse_private_key(paramiko: Any, text: str) -> Any:
    candidates = [
        getattr(paramiko, name, None)
        for name in ("Ed25519Key", "ECDSAKey", "RSAKey", "DSSKey")
    ]
    for cls in candidates:
        if cls is None:
            continue
        try:
            return cls.from_private_key(io.StringIO(text))
        except Exception:  # noqa: BLE001 - 逐类型尝试，全部失败才算错误
            continue
    raise CertError(
        i18n.tr("无法解析 SSH 私钥，支持 RSA / ECDSA / Ed25519 且不能带密码")
    )


def _sftp_makedirs(sftp: Any, path: str) -> None:
    parts = [p for p in path.split("/") if p]
    current = ""
    for part in parts:
        current += "/" + part
        try:
            sftp.stat(current)
        except IOError:
            sftp.mkdir(current)


def _ssh_snapshot(sftp: Any, paths: List[str]) -> Dict[str, Any]:
    """把远端现有文件读进内存（内容 + 权限位），供失败时回滚。

    读不到（首次部署、权限不足）记 ``None``：回滚时删掉这次新写的文件即可。
    与本地通道的 :func:`_snapshot` 同一套语义，只是走 SFTP。
    """
    snap: Dict[str, Any] = {}
    for path in paths:
        try:
            attrs = sftp.stat(path)
            with sftp.open(path, "rb") as handle:
                snap[path] = (handle.read(), attrs.st_mode & 0o777)
        except (IOError, OSError):
            snap[path] = None
    return snap


def _ssh_restore(sftp: Any, snap: Dict[str, Any]) -> bool:
    """按快照恢复远端文件；返回是否全部成功。"""
    ok = True
    for path, saved in snap.items():
        try:
            if saved is None:
                try:
                    sftp.remove(path)
                except (IOError, OSError):
                    pass
                continue
            content, mode = saved
            tmp = path + ".rollback-" + secrets.token_hex(4)
            with sftp.open(tmp, "wb") as handle:
                handle.write(content)
            sftp.chmod(tmp, mode)
            try:
                sftp.posix_rename(tmp, path)
            except (IOError, OSError):
                try:
                    sftp.remove(path)
                except (IOError, OSError):
                    pass
                sftp.rename(tmp, path)
        except (IOError, OSError):
            ok = False
    return ok


def _ssh_rollback(client: Any, snap: Dict[str, Any], command: str) -> bool:
    """重新开一个 SFTP 会话恢复文件，并把恢复后的配置重新加载一次。

    重载失败的服务（如 nginx）通常还挂着旧配置在跑，光把文件放回去不够 ——
    再 reload 一次，才能让「文件内容」与「进程实际加载的配置」重新对齐。
    """
    if not snap:
        return False
    try:
        sftp = client.open_sftp()
        try:
            restored = _ssh_restore(sftp, snap)
        finally:
            sftp.close()
    except Exception:  # noqa: BLE001 - 回滚是尽力而为
        return False
    if restored and command:
        try:
            remote_cmd = " ".join(
                shlex.quote(part) for part in _reload_argv_checked(command)
            )
            _, stdout, _ = client.exec_command(remote_cmd, timeout=RELOAD_TIMEOUT)
            stdout.read()  # 等命令真正结束，不能发出去就关连接
        except Exception:  # noqa: BLE001 - 回滚后的重载失败不再升级错误
            pass
    return restored


def _ssh_deploy_sync(
    site: Dict[str, Any], bundle: Dict[str, Any], captured: Dict[str, str]
) -> str:
    """SSH 上传并重载（同步实现，由 :func:`asyncio.to_thread` 调用）。"""
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise CertError(i18n.tr("缺少 paramiko 依赖，无法使用 SSH 部署")) from exc

    host = str(site.get("ssh_host") or "")
    port = int(site.get("ssh_port") or 22)
    user = str(site.get("ssh_user") or "root")
    recorded = str(site.get("ssh_host_key") or "")

    class _Policy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
            fingerprint = _fingerprint(key)
            captured["fp"] = fingerprint
            if recorded and recorded != fingerprint:
                raise CertError(
                    i18n.pick(
                        "目标主机指纹与记录不一致（记录 ",
                        "The target host key fingerprint does not match the "
                        "recorded one (recorded ",
                    )
                    + recorded
                    + i18n.pick("，实际 ", ", got ")
                    + fingerprint
                    + i18n.pick(
                        "），可能存在中间人风险，已中止部署",
                        "); possible man-in-the-middle, deployment aborted",
                    )
                )

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(_Policy())
    kwargs: Dict[str, Any] = {
        "hostname": host,
        "port": port,
        "username": user,
        "timeout": 15,
        "banner_timeout": 20,
        "auth_timeout": 20,
        "allow_agent": False,
        "look_for_keys": False,
    }
    if str(site.get("ssh_auth") or "password") == "key":
        kwargs["pkey"] = _parse_private_key(paramiko, str(site.get("ssh_key") or ""))
    else:
        kwargs["password"] = str(site.get("ssh_password") or "")
    try:
        client.connect(**kwargs)
    except CertError:
        raise
    except paramiko.AuthenticationException as exc:
        raise CertError(
            i18n.tr("SSH 认证失败，请检查用户名与密码/私钥")
        ) from exc
    except paramiko.SSHException as exc:
        raise CertError(i18n.tr("SSH 连接失败：") + str(exc)) from exc
    except OSError as exc:
        raise CertError(
            i18n.tr("无法连接 ")
            + host
            + ":"
            + str(port)
            + i18n.pick("（", " (")
            + str(exc)
            + i18n.pick("）", ")")
        ) from exc

    directory = str(site.get("deploy_dir") or "")
    files = _site_files(site, bundle)
    remotes = [directory.rstrip("/") + "/" + name for name, _content, _mode in files]
    snap: Dict[str, Any] = {}
    names: List[str] = []
    try:
        sftp = client.open_sftp()
    except Exception as exc:  # noqa: BLE001 - Paramiko 各版本抛的异常不统一
        client.close()
        raise CertError(
            i18n.tr("上传证书文件到 ") + host + i18n.tr(" 失败：") + str(exc)
        ) from exc
    try:
        try:
            _sftp_makedirs(sftp, directory)
            # 覆盖前先留一份旧文件：写一半失败或 reload 失败时要能放回去
            snap = _ssh_snapshot(sftp, remotes)
            for name, content, mode in files:
                remote = directory.rstrip("/") + "/" + name
                tmp = remote + ".tmp-" + secrets.token_hex(4)
                with sftp.open(tmp, "wb") as handle:
                    handle.write(content.encode("utf-8"))
                sftp.chmod(tmp, mode)
                try:
                    sftp.posix_rename(tmp, remote)
                except (IOError, OSError):
                    # 老服务器不支持 posix-rename 时退化为普通 rename
                    try:
                        sftp.remove(remote)
                    except (IOError, OSError):
                        pass
                    sftp.rename(tmp, remote)
                names.append(name)
        except CertError:
            raise
        except (IOError, OSError) as exc:
            # 已经写进去的部分还原，别留一半新一半旧
            _ssh_restore(sftp, snap)
            raise CertError(
                i18n.tr("上传证书文件到 ") + host + i18n.tr(" 失败：") + str(exc)
            ) from exc
    finally:
        sftp.close()

    detail = i18n.pick("已部署到 ", "Deployed to ")
    detail += (
        user
        + "@"
        + host
        + ":"
        + str(port)
        + directory
        + i18n.pick("（", " (")
        + " / ".join(names)
        + i18n.pick("，来源 ", ", from ")
        + str(bundle["chain_file"])
        + i18n.pick("）", ")")
    )
    command = str(site.get("reload_command") or "").strip()
    try:
        if command:
            # 远端一定经过 shell，所以逐段 quote；命令本身已过白名单
            remote_cmd = " ".join(
                shlex.quote(part) for part in _reload_argv_checked(command)
            )
            _, stdout, stderr = client.exec_command(remote_cmd, timeout=RELOAD_TIMEOUT)
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            code = stdout.channel.recv_exit_status()
            output = (out or err).strip()
            if code != 0:
                raise ReloadError(
                    i18n.tr("远程重载命令返回 ")
                    + str(code)
                    + i18n.tr("：")
                    + (output[-300:] or command)
                )
            detail += i18n.tr("，远程重载命令已执行") + (
                i18n.tr("：") + output[-200:] if output else ""
            )
    except ReloadError as exc:
        # 新证书传上去了但服务没起来：把旧文件放回去再重载，避免站点停在
        # 「文件是新的、进程加载的还是旧的」这种错配状态
        rolled = _ssh_rollback(client, snap, command)
        raise ReloadError(
            str(exc)
            + (
                i18n.pick("；已回滚到上一份证书", "; rolled back to the previous certificate")
                if rolled
                else i18n.pick("；回滚失败，请人工检查", "; rollback failed, check manually")
            )
        ) from exc
    finally:
        client.close()
    return detail


async def _push_ssh(site: Dict[str, Any], bundle: Dict[str, Any]) -> Tuple[str, str]:
    captured: Dict[str, str] = {}
    try:
        detail = await asyncio.to_thread(_ssh_deploy_sync, site, bundle, captured)
    except ReloadError:
        # 文件已经传上去了，指纹仍然要记住，避免下次再提示
        if captured.get("fp") and captured["fp"] != site.get("ssh_host_key"):
            site["ssh_host_key"] = captured["fp"]
            await update_site(site)
        raise
    return detail, captured.get("fp", "")


# --------------------------------------------------- Proxmox Guest Agent 部署
async def _agent_exec(
    client: Any, node: str, vmid: int, argv: List[str], timeout: int = RELOAD_TIMEOUT
) -> str:
    """在虚拟机内执行命令并等待结果（依赖 QEMU Guest Agent）。"""
    try:
        result = await client.qemu_agent_exec(node, vmid, argv)
    except ProxmoxError as exc:
        raise CertError(
            i18n.tr("Guest Agent 调用失败：")
            + str(exc.message)
            + i18n.tr("（请确认虚拟机内已安装并运行 qemu-guest-agent）")
        ) from exc
    pid = (result or {}).get("pid")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status = await client.qemu_agent_exec_status(node, vmid, pid)
        except ProxmoxError as exc:
            raise CertError(i18n.tr("读取命令执行结果失败：") + str(exc.message)) from exc
        if status.get("exited"):
            # PVE 文档说 out-data 是 base64，实测 8.4 返回明文，
            # 用 formatters.decode_agent_output 两种都兼容
            out = formatters.decode_agent_output(status.get("out-data"))
            err = formatters.decode_agent_output(status.get("err-data"))
            code = int(status.get("exitcode") or 0)
            if code != 0:
                raise CertError(
                    i18n.pick("虚拟机内命令执行失败（", "Command failed in the VM (")
                    + " ".join(argv)
                    + i18n.pick("）：", "): ")
                    + (
                        (err or out).strip()[-300:]
                        or i18n.pick("退出码 ", "exit code ") + str(code)
                    )
                )
            return (out or err).strip()
        await asyncio.sleep(0.4)
    raise CertError(
        i18n.pick("虚拟机内命令执行超时：", "Command timed out in the VM: ")
        + " ".join(argv)
    )


async def _agent_backup(
    client: Any, node: str, vmid: int, remotes: List[str]
) -> Dict[str, str]:
    """在虚拟机内给现有文件留一份 ``.bak``；返回 {原路径: 备份路径}。

    原文件不存在（首次部署）时备份路径为空串 —— 回滚就是把新写的删掉。
    Guest Agent 没有「读文件」接口，用 ``cp -p`` 借用虚拟机自己的文件系统，
    大文件也不会占面板内存。
    """
    backups: Dict[str, str] = {}
    for remote in remotes:
        backup = remote + ".bak-" + secrets.token_hex(4)
        try:
            await _agent_exec(client, node, vmid, ["cp", "-p", remote, backup])
            backups[remote] = backup
        except CertError:
            backups[remote] = ""
    return backups


async def _agent_rollback(
    client: Any, node: str, vmid: int, backups: Dict[str, str], argv: List[str]
) -> bool:
    """按备份还原虚拟机内的文件；``argv`` 非空时再重载一次配置。"""
    ok = True
    for remote, backup in backups.items():
        try:
            if backup:
                await _agent_exec(client, node, vmid, ["mv", "-f", backup, remote])
            else:
                try:
                    await _agent_exec(client, node, vmid, ["rm", "-f", remote])
                except CertError:
                    pass
        except CertError:
            ok = False
    if ok and argv:
        try:
            await _agent_exec(client, node, vmid, argv)
        except CertError:
            pass
    return ok


def _client_for_site(site: Dict[str, Any]):
    """站点该用哪条 PVE 连接。

    空值表示站点没有指定（单连接部署 / 升级前的存量站点）：沿用当前连接，
    与旧行为一致。指定了就用那一条 —— 同名的节点 + 同号的 VMID 在两套集群上
    都成立，落到错的连接就是往另一台无关机器里写文件。
    """
    conn_id = str(site.get("connection_id") or "")
    return client_for_connection(conn_id) if conn_id else get_client()


async def _push_guest_agent(
    site: Dict[str, Any], bundle: Dict[str, Any]
) -> Tuple[str, str]:
    # 站点的目标是哪台 PVE 就用它：``agent_exec`` 会在客户机里执行命令（mkdir /
    # 写证书 / 私钥）。落到「当前连接」时，同名的节点 + 同号的 VMID 可能是另一套
    # 集群里**完全无关的一台机器** —— 那就不是「报个错」而是写错机器。
    try:
        client = _client_for_site(site)
    except ProxmoxError as exc:
        # 连接被删 / id 过期：按部署失败记账（站点状态里能看到原因），
        # 而不是让整个部署请求 500
        raise CertError(str(exc)) from exc
    node = str(site.get("agent_node") or "")
    vmid = int(str(site.get("agent_vmid") or "0"))
    directory = str(site.get("deploy_dir") or "")
    await _agent_exec(client, node, vmid, ["mkdir", "-p", directory])

    files = _site_files(site, bundle)
    remotes = [directory.rstrip("/") + "/" + name for name, _content, _mode in files]
    backups = await _agent_backup(client, node, vmid, remotes)

    names: List[str] = []
    try:
        for name, content, mode in files:
            remote = directory.rstrip("/") + "/" + name
            tmp = remote + ".tmp-" + secrets.token_hex(4)
            try:
                handle = await client.qemu_agent_file_open(node, vmid, tmp, "wb")
            except ProxmoxError as exc:
                raise CertError(
                    i18n.tr("打开虚拟机内文件失败：") + str(exc.message)
                ) from exc
            if handle is None:
                raise CertError(
                    i18n.tr("Guest Agent 未返回文件句柄，可能是磁盘路径不可写")
                )
            try:
                await client.qemu_agent_file_write(
                    node, vmid, handle, base64.b64encode(content.encode("utf-8")).decode("ascii")
                )
            except ProxmoxError as exc:
                raise CertError(
                    i18n.tr("写入虚拟机内文件失败：") + str(exc.message)
                ) from exc
            finally:
                try:
                    await client.qemu_agent_file_close(node, vmid, handle)
                except ProxmoxError:
                    pass
            await _agent_exec(client, node, vmid, ["chmod", format(mode, "o"), tmp])
            await _agent_exec(client, node, vmid, ["mv", "-f", tmp, remote])
            names.append(name)
    except CertError:
        # 写了一半就失败：把已替换掉的文件还原，别留新的旧的混在一起
        await _agent_rollback(client, node, vmid, backups, [])
        raise

    detail = i18n.pick("已写入虚拟机 ", "Written to VM ")
    detail += (
        str(vmid)
        + "@"
        + node
        + directory
        + i18n.pick("（", " (")
        + " / ".join(names)
        + i18n.pick("，来源 ", ", from ")
        + str(bundle["chain_file"])
        + i18n.pick("）", ")")
    )
    command = str(site.get("reload_command") or "").strip()
    argv = _reload_argv_checked(command)
    if argv:
        # Guest Agent 支持直接传 argv，不需要 /bin/sh -c
        try:
            output = await _agent_exec(client, node, vmid, argv)
        except CertError as exc:
            # 与 local / ssh 通道保持同一语义：文件已写入但重载失败，
            # 先还原文件再报 ReloadError（部署结果里 deployed=True）
            rolled = await _agent_rollback(client, node, vmid, backups, argv)
            raise ReloadError(
                str(exc)
                + (
                    i18n.pick("；已回滚到上一份证书", "; rolled back to the previous certificate")
                    if rolled
                    else i18n.pick("；回滚失败，请人工检查", "; rollback failed, check manually")
                )
            ) from exc
        detail += i18n.tr("，虚拟机内重载命令已执行") + (
            i18n.tr("：") + output[-200:] if output else ""
        )
    return detail, ""


# ------------------------------------------------------------- PVE 容器部署
#: PVE 没有「往容器里写文件」的 API（没有 lxc exec / 文件上传端点），
#: 所以这条路走节点 SSH + ``pct push`` / ``pct exec``：先把证书 SFTP 到节点
#: 的 /tmp，再推进容器，最后在容器里跑重载命令。
def _node_exec(
    client: Any, argv: List[str], timeout: int = RELOAD_TIMEOUT
) -> Tuple[int, str]:
    """在 PVE 节点上执行一条命令，返回 (退出码, 输出)。"""
    command = " ".join(shlex.quote(part) for part in argv)
    _, stdout, stderr = client.exec_command(command, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    return code, (out or err).strip()


def _node_or_raise(client: Any, argv: List[str], message: str) -> str:
    code, output = _node_exec(client, argv)
    if code != 0:
        raise CertError(message + (output[-300:] or f"exit {code}"))
    return output


def _lxc_restore(client: Any, vmid: int, backups: Dict[str, str]) -> bool:
    """把容器里的旧文件放回去；首次部署（没有备份）就删掉新写的。"""
    ok = True
    for dest, backup in backups.items():
        argv = ["pct", "exec", str(vmid), "--"] + (
            ["mv", "-f", backup, dest] if backup else ["rm", "-f", dest]
        )
        code, _ = _node_exec(client, argv)
        ok = ok and code == 0
    return ok


def _lxc_deploy_sync(
    site: Dict[str, Any], bundle: Dict[str, Any], captured: Dict[str, str]
) -> str:
    """经 PVE 节点把证书推入容器并重载（同步实现，由 asyncio.to_thread 调用）。"""
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise CertError(i18n.tr("缺少 paramiko 依赖，无法通过节点部署到容器")) from exc

    host = str(site.get("ssh_host") or "")
    port = int(site.get("ssh_port") or 22)
    user = str(site.get("ssh_user") or "root")
    vmid = int(str(site.get("agent_vmid") or "0"))
    directory = str(site.get("deploy_dir") or "")
    recorded = str(site.get("ssh_host_key") or "")

    class _Policy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
            fingerprint = _fingerprint(key)
            captured["fp"] = fingerprint
            if recorded and recorded != fingerprint:
                raise CertError(
                    i18n.pick(
                        "PVE 节点主机指纹与记录不一致（记录 ",
                        "The PVE node host key does not match the recorded one (recorded ",
                    )
                    + recorded
                    + i18n.pick("，实际 ", ", got ")
                    + fingerprint
                    + i18n.pick("），已中止部署", "); deployment aborted")
                )

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(_Policy())
    kwargs: Dict[str, Any] = {
        "hostname": host,
        "port": port,
        "username": user,
        "timeout": 15,
        "banner_timeout": 20,
        "auth_timeout": 20,
        "allow_agent": False,
        "look_for_keys": False,
    }
    if str(site.get("ssh_auth") or "password") == "key":
        kwargs["pkey"] = _parse_private_key(paramiko, str(site.get("ssh_key") or ""))
    else:
        kwargs["password"] = str(site.get("ssh_password") or "")
    try:
        client.connect(**kwargs)
    except CertError:
        raise
    except paramiko.AuthenticationException as exc:
        raise CertError(i18n.tr("PVE 节点 SSH 认证失败，请检查用户名与密码/私钥")) from exc
    except paramiko.SSHException as exc:
        raise CertError(i18n.tr("PVE 节点 SSH 连接失败：") + str(exc)) from exc
    except OSError as exc:
        raise CertError(
            i18n.tr("无法连接 PVE 节点 ") + host + ":" + str(port) + i18n.pick("（", " (")
            + str(exc) + i18n.pick("）", ")")
        ) from exc

    files = _site_files(site, bundle)
    tmpdir = "/tmp/pvecenter-cert-" + secrets.token_hex(4)
    backups: Dict[str, str] = {}
    names: List[str] = []
    try:
        sftp = client.open_sftp()
        try:
            try:
                sftp.mkdir(tmpdir)
            except (IOError, OSError):
                pass
            for name, content, mode in files:
                with sftp.open(tmpdir + "/" + name, "wb") as handle:
                    handle.write(content.encode("utf-8"))
                sftp.chmod(tmpdir + "/" + name, mode)
        finally:
            sftp.close()

        try:
            for name, _content, mode in files:
                dest = directory.rstrip("/") + "/" + name
                backup = dest + ".bak-" + secrets.token_hex(4)
                code, _ = _node_exec(
                    client, ["pct", "exec", str(vmid), "--", "cp", "-p", dest, backup]
                )
                backups[dest] = backup if code == 0 else ""
                _node_or_raise(
                    client,
                    ["pct", "push", str(vmid), tmpdir + "/" + name, dest],
                    i18n.tr("推送证书到容器 ") + str(vmid) + i18n.tr(" 失败："),
                )
                _node_or_raise(
                    client,
                    ["pct", "exec", str(vmid), "--", "chmod", format(mode, "o"), dest],
                    i18n.tr("设置容器内证书权限失败："),
                )
                names.append(name)
        except CertError:
            _lxc_restore(client, vmid, backups)
            raise
    finally:
        _node_exec(client, ["rm", "-rf", tmpdir])

    detail = i18n.pick("已写入容器 ", "Written to container ") + str(vmid) + "@" + host + directory
    detail += (
        i18n.pick("（", " (")
        + " / ".join(names)
        + i18n.pick("，来源 ", ", from ")
        + str(bundle["chain_file"])
        + i18n.pick("）", ")")
    )

    command = str(site.get("reload_command") or "").strip()
    argv = _reload_argv_checked(command)
    try:
        if argv:
            code, output = _node_exec(client, ["pct", "exec", str(vmid), "--", *argv])
            if code != 0:
                raise ReloadError(
                    i18n.tr("容器内重载命令返回 ")
                    + str(code)
                    + i18n.tr("：")
                    + (output[-300:] or command)
                )
            detail += i18n.tr("，容器内重载命令已执行") + (
                i18n.tr("：") + output[-200:] if output else ""
            )
    except ReloadError as exc:
        rolled = _lxc_restore(client, vmid, backups)
        raise ReloadError(
            str(exc)
            + (
                i18n.pick("；已回滚到上一份证书", "; rolled back to the previous certificate")
                if rolled
                else i18n.pick("；回滚失败，请人工检查", "; rollback failed, check manually")
            )
        ) from exc
    finally:
        client.close()
    return detail


async def _push_lxc(site: Dict[str, Any], bundle: Dict[str, Any]) -> Tuple[str, str]:
    captured: Dict[str, str] = {}
    try:
        detail = await asyncio.to_thread(_lxc_deploy_sync, site, bundle, captured)
    except ReloadError:
        if captured.get("fp") and captured["fp"] != site.get("ssh_host_key"):
            site["ssh_host_key"] = captured["fp"]
            await update_site(site)
        raise
    return detail, captured.get("fp", "")


# ------------------------------------------------------------- PVE 节点证书
async def _push_pve_node(
    site: Dict[str, Any], bundle: Dict[str, Any]
) -> Tuple[str, str]:
    """通过 PVE 接口上传自定义证书（等价 certd 的「上传证书到 Proxmox」）。

    与其它通道不同，这里不写文件、不执行重载命令：``certificates/custom``
    负责把证书落到 ``/etc/pve/local/pveproxy-ssl.pem``，``restart=1`` 会让
    pveproxy 自己重载。因此也没有回滚动作 —— 接口失败时 PVE 保持原证书。
    """
    node = str(site.get("agent_node") or "").strip()
    if not node:
        raise CertError(i18n.tr("PVE 节点部署需要填写节点名称"))
    try:
        # 与 Agent 通道同理：证书落到 /etc/pve/local/，必须就是那台节点的 PVE
        client = _client_for_site(site)
    except ProxmoxError as exc:
        # 作用域指定的连接不存在 / 已被删除时，get_client 抛的是 ProxmoxError；
        # 统一转成 CertError，部署结果里才会记「失败」而不是整个请求 500。
        raise CertError(str(exc)) from exc
    if not client.conn.configured:
        raise CertError(
            i18n.tr("请先在设置里配置 Proxmox 连接（地址与 API Token）")
        )
    try:
        # force=1：新证书有效期不比旧证书长时也覆盖，否则 PVE 会保留旧证书
        # 却返回成功（certd 早期版本踩过的坑）。
        result = await client.upload_node_certificate(
            node,
            str(bundle["fullchain"]),
            str(bundle["private_key"]),
            force=True,
            restart=True,
        )
    except ProxmoxError as exc:
        raise CertError(
            i18n.tr("上传证书到 PVE 节点 ")
            + node
            + i18n.tr(" 失败：")
            + str(exc)
            + i18n.pick(
                "（请检查节点名称，以及 API Token 是否具备 Sys.Modify 权限）",
                " (check the node name and whether the API token has Sys.Modify)",
            )
        ) from exc
    detail = i18n.pick(
        "已通过 PVE API 上传到节点 ", "Uploaded through the PVE API to node "
    )
    detail += node + i18n.pick(
        "（已由 PVE 落盘并重启 pveproxy）",
        " (written by PVE; pveproxy restarted)",
    )
    upid = str(result or "").strip()
    if upid.startswith("UPID:"):
        # 上传是**异步任务**：``restart=1`` 让 PVE 在任务里落盘并重启 pveproxy。
        # 不等它完成，紧接着的线上校验必然抓到旧证书（5–10 秒的空窗）。
        # 超时不算部署失败 —— 证书多半已经写好，只是任务状态没及时回来。
        try:
            await client.wait_for_task(upid, timeout=30)
        except Exception:  # noqa: BLE001 - 等待失败不影响部署结论
            logger.debug("等待 PVE 证书上传任务超时（%s）", upid, exc_info=True)
        detail += i18n.pick("，任务 ", ", task ") + upid
    return detail, ""


# ---------------------------------------------------------------- 证书状态同步
def _apply_cert_meta(site: Dict[str, Any], info: Any) -> None:
    """把厂商无关的证书快照写回站点。``info`` 是 ``certproviders.CertInfo``。"""
    set_status(site, info.status, changed_at=now_ts())
    if info.domains:
        site["cert_domain"] = info.domains[0]
    if info.expire_at:
        site["expire_at"] = int(info.expire_at)
    site["last_check_at"] = now_ts()


async def sync_site_cert(site: Dict[str, Any], provider: Any = None) -> Dict[str, Any]:
    """拉取该站点证书在厂商侧的最新状态并写回站点。

    ``provider`` 由流水线的 prepare 步骤传进来（省一次配置读取）；单独调用时
    按站点归属者现造一个。
    """
    kind = ca_kind(site)
    if kind in ("acme", "upload"):
        # ACME / 托管证书没有「远端状态」可拉：证书就在站点上，到期时间已落库
        return site
    cert_id = str(site.get("pending_cert_id") or site.get("cert_id") or "")
    if not cert_id:
        return site
    if provider is None:
        provider = await provider_for(site)
    owner = site_owner(site)
    cache_key = (kind, owner, cert_id)
    cached = _DESCRIBE_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < DESCRIBE_TTL:
        info = cached[1]
    else:
        try:
            # 同账号串行一部分请求：避免多站点并发把厂商接口打成 429
            async with _provider_slot(kind, owner):
                info = await provider.describe(cert_id)
        except ProviderError as exc:
            raise CertError(str(exc)) from exc
        _DESCRIBE_CACHE[cache_key] = (time.time(), info)
    if not info:
        site["last_error"] = (
            i18n.pick("证书 ", "Certificate ")
            + cert_id
            + i18n.pick(
                " 在" + provider_label(kind) + "账号下不存在",
                " does not exist in the " + provider_label(kind) + " account",
            )
        )
        return site
    _apply_cert_meta(site, info)
    if not site.get("pending_cert_id"):
        site["last_error"] = ""
    return site


# -------------------------------------------------------------------- 部署
async def _push_cloud(
    view: Dict[str, Any], bundle: Dict[str, Any], method: str
) -> Tuple[str, str]:
    """云负载均衡 / CDN：用站点归属者的云账号上传并绑定证书。"""
    provider_kind = "tencent" if method.startswith("tencent") else "aliyun"
    config = await load_provider(provider_kind, site_owner(view))
    domain = str(view.get("domain") or "")
    try:
        if method == "tencent_clb":
            detail = await certdeployers.deploy_tencent_clb(config, bundle, view, domain)
        elif method == "aliyun_slb":
            detail = await certdeployers.deploy_aliyun_slb(config, bundle, view, domain)
        elif method == "tencent_cdn":
            detail = await certdeployers.deploy_tencent_cdn(config, bundle, view, domain)
        else:
            detail = await certdeployers.deploy_aliyun_cdn(config, bundle, view, domain)
    except certdeployers.DeployError as exc:
        raise CertError(str(exc)) from exc
    return detail, ""


async def _push_target(view: Dict[str, Any], bundle: Dict[str, Any]) -> Tuple[str, str]:
    """按目标的方式分派到具体通道，返回 ``(detail, 主机指纹)``。"""
    method = str(view.get("deploy_method") or "local")
    if method == "ssh":
        return await _push_ssh(view, bundle)
    if method == "agent":
        return await _push_guest_agent(view, bundle)
    if method == "lxc":
        return await _push_lxc(view, bundle)
    if method == "pve":
        return await _push_pve_node(view, bundle)
    if method in ("tencent_clb", "aliyun_slb", "tencent_cdn", "aliyun_cdn"):
        return await _push_cloud(view, bundle, method)
    return await _push_local(view, bundle)


def _leaf_fingerprint(bundle: Dict[str, Any]) -> str:
    """证书链里**叶证书**的 SHA256（DER）指纹，用于与线上探测结果比对。

    不能用「PEM 文本的 sha256」：``certmonitor.inspect_tls`` 返回的是证书 DER 的
    SHA256，两者格式不同，拿来比会永远不相等。
    """
    from cryptography.hazmat.primitives import hashes

    pem = str(bundle.get("fullchain") or "")
    match = re.search(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.S
    )
    if not match:
        return ""
    try:
        cert = x509.load_pem_x509_certificate(match.group(0).encode("utf-8"))
    except Exception:  # noqa: BLE001 - 解析失败只表示「没法校验」
        return ""
    return cert.fingerprint(hashes.SHA256()).hex()


#: 线上校验的重试次数与间隔。
#:
#: 部署动作返回时，**新证书往往还没开始对外服务**：
#:
#: * 本机 / SSH 目标：``nginx -s reload`` 只是发信号，旧 worker 还在优雅退出；
#: * PVE 节点目标：证书上传后 ``pveproxy`` 要重启，反向代理（nginx → 8006）
#:   的连接池也要重建，动辄 5–10 秒。
#:
#: 第一次握手拿到旧证书是常态，不是失败。这里轮询到期望指纹出现为止，间隔
#: 2.5 秒、最多 6 次（约 12.5 秒）—— 覆盖上面两种延迟，又不会让一次失败的
#: 部署等太久。
TLS_VERIFY_RETRIES = 6
TLS_VERIFY_DELAY = 2.5


async def _verify_deployed(
    site: Dict[str, Any], bundle: Dict[str, Any], cert_fp: str
) -> bool:
    """部署后做一次线上生效校验（依赖站点监控地址），返回是否通过。

    证书文件写成功 ≠ 浏览器看到的已经是新证书：反代没 reload、目标写到了另一台
    机器、CDN 还在用旧证书，都会出现「部署成功但线上没换」。这里用监控地址做一次
    TLS 握手，比对叶证书指纹，不一致就记一步并通知。
    """
    from . import certmonitor

    url = str(site.get("monitor_url") or "").strip()
    if not url:
        await certflow.emit_step(
            "verify",
            status=certflow.NODE_SKIPPED,
            title=i18n.pick("线上校验", "Online verification"),
            detail=i18n.pick(
                "未配置站点监控地址，跳过线上校验",
                "No monitor URL configured; skipped online verification",
            ),
        )
        return True

    expected = _leaf_fingerprint(bundle)
    host, port = certmonitor._url_host(url)
    health: Dict[str, Any] = {}
    actual = ""
    ok = False

    # ``nginx -s reload`` 是**异步**的：命令返回只代表信号已送达 master，旧 worker
    # 还在优雅退出（``worker process is shutting down``），新的握手仍可能落到旧
    # worker 上 —— 立刻校验会拿到**上一张**证书，把一次成功的部署报成「未通过」。
    # 重试几次即可覆盖这段时间；顺带也盖住 CDN / 反代回源的秒级延迟。
    for attempt in range(TLS_VERIFY_RETRIES):
        health = {}
        if host:
            try:
                health = await asyncio.to_thread(certmonitor.inspect_tls, host, port)
            except Exception:  # noqa: BLE001 - 探测失败只是没有结论
                health = {}
        actual = str(health.get("fingerprint") or "")
        ok = bool(expected) and actual.lower() == expected.lower()
        if ok or not expected:
            break
        if attempt < TLS_VERIFY_RETRIES - 1:
            await asyncio.sleep(TLS_VERIFY_DELAY)

    site["tls_verify"] = {
        "ok": ok,
        "at": now_ts(),
        "expected": expected[:64],
        "actual": actual[:64],
        "detail": str(health.get("detail") or ""),
    }
    await certflow.emit_step(
        "verify",
        status=certflow.NODE_OK if ok else certflow.NODE_FAILED,
        title=i18n.pick("线上校验", "Online verification"),
        detail=(
            i18n.pick("线上叶证书已更新（", "Live leaf certificate updated (")
            + expected[:16]
            + ")"
        )
        if ok
        else i18n.pick(
            "线上证书与本次部署不一致：期望 " + expected[:16] + "，实际 " + (actual[:16] or "读不到"),
            "Live certificate mismatch: expected "
            + expected[:16]
            + ", got "
            + (actual[:16] or "unreadable"),
        ),
        level="info" if ok else "error",
    )
    if not ok:
        await certflow.emit_log(
            i18n.pick(
                "线上证书指纹对不上：先确认反代是否 reload、监控地址是否指向这台机器。",
                "Live fingerprint mismatch: check whether the reverse proxy reloaded "
                "and whether the monitor URL points at this host.",
            ),
            level="error",
        )
        await certnotify.notify(
            site_owner(site),
            site,
            certnotify.EVENT_VERIFY_MISMATCH,
            i18n.pick(
                "部署后线上证书不一致：" + str(site.get("domain") or ""),
                "Live certificate still stale after deploy: " + str(site.get("domain") or ""),
            ),
            i18n.pick(
                "本次部署的证书指纹 " + expected[:16] + "，线上读到 " + (actual[:16] or "读不到") + "。",
                "Deployed fingerprint " + expected[:16] + ", live reads " + (actual[:16] or "unreadable") + ".",
            ),
            key="verify:" + cert_fp,
            once=True,
            level="error",
        )
    return ok


async def deploy_site(
    site: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    action: str = "deploy",
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """把证书写到站点的**每一个**部署目标；任一目标失败即整体算失败。

    证书只取一次（腾讯云下载 / ACME 与托管直接用站点缓存的 PEM），然后逐个
    目标落地。失败的目标单独记 ``last_error``，站点保留 ``pending_cert_id``，
    下一轮流水线会重试部署。

    ``force=False``（自动部署）时，目标上已经是同一张证书（指纹一致且上次没有
    报错）就跳过写入与 reload；用户显式点「部署」/工作流推进时传 ``force=True``，
    保证他们看到的动作真的发生了。
    """
    cert_id = str(site.get("pending_cert_id") or site.get("cert_id") or "")
    if not cert_id:
        raise CertError(i18n.tr("该站点还没有证书，请先申请或上传证书"))

    kind = ca_kind(site)
    if kind in ("acme", "upload"):
        # 证书与私钥在签发 / 上传时就放到站点上了，不必再去 CA 下载
        bundle = _acme_bundle(site)
    else:
        # 同步签发（如 ACME）已经在 upload/apply 阶段落库；云厂商在这里才去下载
        provider = build_provider(kind, cfg or await provider_cfg_for(site))
        if not provider.configured:
            raise CertError(
                i18n.tr("请先在证书设置里配置") + provider_label(kind) + i18n.tr("的 API 密钥")
            )
        try:
            bundle = await provider.download(cert_id)
        except ProviderError as exc:
            raise CertError(str(exc)) from exc

    targets = site_targets(site)
    if not targets:
        raise CertError(i18n.tr("请先添加部署目标（至少一个写入位置）"))

    # 部署的是哪一张证书：指纹同时用于「同一张证书重复部署」的观测与通知去重。
    cert_fp = hashlib.sha256(
        str(bundle.get("fullchain") or "").encode("utf-8")
    ).hexdigest()[:16]
    await certflow.emit_log(
        i18n.pick("证书指纹 ", "Certificate fingerprint ")
        + cert_fp
        + i18n.pick("，共 ", ", targets: ")
        + str(len(targets))
        + i18n.pick(" 个目标", "")
    )

    results: List[Dict[str, Any]] = []
    failures: List[str] = []
    #: 因「生产目标待确认」被拦下的目标：既不算成功也不算失败
    blocked: List[str] = []
    #: 仍在各自退避窗口里的目标：本轮跳过，等 not_before 到点
    deferred: List[int] = []
    # 每个目标一条日志：部署是最需要「逐个目标看结果」的一步 —— 三个目标里挂了
    # 一个，只看汇总那句「部署失败」根本不知道是哪个。
    target_logs: List[Tuple[bool, str, str]] = []
    for target in targets:
        view = _target_view(site, target)
        label = str(target.get("name") or "").strip() or deploy_target_text(view)
        # 子步骤 id 用目标自己的 id：同一目标重试复用同一行（sink 按 node_id 更新），
        # 失败计数靠 attempt 区分。
        node_key = "deploy:" + (str(target.get("id") or label))[:48]
        started = time.perf_counter()
        previous_fp = str(target.get("deployed_fingerprint") or "")
        retry_at = int(target.get("next_retry_at") or 0)
        if not force and retry_at > now_ts():
            detail = i18n.pick(
                "目标仍在退避中，"
                + str(max(1, (retry_at - now_ts()) // 60))
                + " 分钟后重试",
                "Target is backing off; retry in "
                + str(max(1, (retry_at - now_ts()) // 60))
                + " min",
            )
            deferred.append(retry_at)
            target_logs.append((False, label, detail))
            results.append(
                {
                    "id": target.get("id"),
                    "name": label,
                    "ok": False,
                    "written": False,
                    "deferred": True,
                    "detail": detail,
                }
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_WAITING,
                title=label,
                detail=detail,
                next_at=retry_at,
            )
            continue
        if (
            not force
            and str(target.get("method") or "local") in PROD_DEPLOY_METHODS
            and not site.get("prod_auto_deploy", True)
        ):
            # 生产目标要人工确认：不写、不 reload、不算失败（避免无限重试）
            detail = i18n.pick(
                "等待人工确认后部署到生产目标",
                "Waiting for confirmation before deploying to a production target",
            )
            blocked.append(label)
            target["last_error"] = ""
            results.append(
                {
                    "id": target.get("id"),
                    "name": label,
                    "ok": False,
                    "written": False,
                    "blocked": True,
                    "detail": detail,
                }
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_WAITING,
                title=label,
                detail=detail,
            )
            continue
        if not force and previous_fp and previous_fp == cert_fp and not target.get("last_error"):
            # 自动部署且目标上已经是这张证书：不重复写文件、不 reload。
            # 用户显式点「部署」时 force=True，跳过这段，保证动作真的发生。
            detail = i18n.pick("已是最新证书，跳过写入", "Already up to date; skipped")
            target_logs.append((True, label, detail))
            results.append(
                {"id": target.get("id"), "name": label, "ok": True, "written": False, "detail": detail}
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_OK,
                title=label,
                detail=detail,
                ms=0,
            )
            continue
        try:
            detail, fingerprint = await _push_target(view, bundle)
        except ReloadError as exc:
            cost = int((time.perf_counter() - started) * 1000)
            target["last_error"] = str(exc)
            target["deploy_attempts"] = int(target.get("deploy_attempts") or 0) + 1
            target["next_retry_at"] = now_ts() + backoff_after(
                min(int(target["deploy_attempts"]), len(BACKOFF_STEPS))
            )
            failures.append(
                label
                + i18n.pick("：证书已写入，但重载失败：", ": written, but reload failed: ")
                + str(exc)
            )
            target_logs.append(
                (False, label, i18n.pick("证书已写入，但重载失败：", "written, but reload failed: ") + str(exc))
            )
            results.append(
                {"id": target.get("id"), "name": label, "ok": False, "written": True, "detail": str(exc)}
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_FAILED,
                title=label,
                error=str(exc),
                level="error",
                attempt=int(target.get("deploy_attempts") or 0),
                ms=cost,
            )
        except CertError as exc:
            cost = int((time.perf_counter() - started) * 1000)
            target["last_error"] = str(exc)
            target["deploy_attempts"] = int(target.get("deploy_attempts") or 0) + 1
            target["next_retry_at"] = now_ts() + backoff_after(
                min(int(target["deploy_attempts"]), len(BACKOFF_STEPS))
            )
            failures.append(label + i18n.pick("：", ": ") + str(exc))
            target_logs.append((False, label, str(exc)))
            results.append(
                {"id": target.get("id"), "name": label, "ok": False, "written": False, "detail": str(exc)}
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_FAILED,
                title=label,
                error=str(exc),
                level="error",
                attempt=int(target.get("deploy_attempts") or 0),
                ms=cost,
            )
        else:
            cost = int((time.perf_counter() - started) * 1000)
            target["last_error"] = ""
            target["last_deploy_at"] = now_ts()
            target["deployed_fingerprint"] = cert_fp
            target["deployed_at"] = (
                int(target.get("deployed_at") or 0)
                if previous_fp == cert_fp
                else now_ts()
            )
            target["deploy_attempts"] = 0
            target["next_retry_at"] = 0
            if fingerprint:
                target["ssh_host_key"] = fingerprint
            target_logs.append((True, label, detail))
            results.append(
                {"id": target.get("id"), "name": label, "ok": True, "written": True, "detail": detail}
            )
            await certflow.emit_step(
                node_key,
                status=certflow.NODE_OK,
                title=label,
                detail=detail,
                ms=cost,
            )

    site["targets"] = targets
    # 站点级字段跟着第一个目标走：列表页与旧接口仍然按「一个目录」展示
    first = targets[0]
    site["deploy_method"] = str(first.get("method") or "local")
    for key in DEFAULT_TARGET:
        if key in ("id", "method", "last_error", "last_deploy_at"):
            continue
        site[key] = first.get(key)

    ok_all = not failures and not blocked and not deferred
    site["deploy_blocked"] = bool(blocked)
    if failures:
        # 部署失败进待办队列（持久化、重启不丢）：取失败目标里最早的重试时间。
        # 补跑作业据此让路，不会同一站点做两遍。
        retry_at = min(
            [int(t.get("next_retry_at") or 0) for t in targets if t.get("last_error")]
            or [now_ts() + backoff_after(1)]
        )
        site["next_attempt_at"] = 0
        await enqueue_job(str(site.get("id") or ""), "deploy", retry_at)
    if ok_all:
        site["cert_id"] = cert_id
        site["pending_cert_id"] = ""
        site["wait_started_at"] = 0
        site["approval_pending"] = False
        site["deploy_blocked"] = False
        site["next_attempt_at"] = 0
        site["last_deploy_at"] = now_ts()
        site["last_error"] = ""
        detail = i18n.pick(
            "已部署到 " + str(len(results)) + " 个目标：" + "、".join(str(r["name"]) for r in results),
            "Deployed to " + str(len(results)) + " target(s): "
            + ", ".join(str(r["name"]) for r in results),
        )
        detail += i18n.tr("，证书 ID ") + cert_id
    elif deferred and not failures and not blocked:
        site["next_attempt_at"] = 0
        site["last_error"] = i18n.pick(
            "有 " + str(len(deferred)) + " 个目标在退避中，稍后自动重试",
            str(len(deferred)) + " target(s) backing off; retrying automatically",
        )
        detail = site["last_error"]
        await enqueue_job(str(site.get("id") or ""), "deploy", min(deferred))
    elif blocked and not failures:
        # 证书已经签发，只是生产目标在等确认：不安排自动重试，等人点一次部署
        site["next_attempt_at"] = 0
        site["last_error"] = i18n.pick(
            "等待确认部署到生产目标：" + "、".join(blocked),
            "Waiting for confirmation to deploy to: " + ", ".join(blocked),
        )
        detail = site["last_error"]
    else:
        site["last_error"] = "；".join(failures)[:500]
        detail = site["last_error"]

    if ok_all:
        # 线上生效校验：只有配了监控地址才做，结果作为独立子步骤可见
        verified = await _verify_deployed(site, bundle, cert_fp)
        if not verified:
            detail += i18n.pick("；线上校验未通过", "; online verification failed")
            site["last_error"] = detail
        # 部署完成后立刻刷新一次体检：定时探测每 5 分钟才跑一轮，部署前后
        # 撞上探测窗口时会把旧证书的结论（体检异常 / 错误天数）留在页面上。
        if str(site.get("monitor_url") or "").strip():
            try:
                from . import certmonitor

                await certmonitor.check_site(site)
            except Exception:  # noqa: BLE001 - 体检失败不影响部署结论
                logger.info("部署后刷新站点体检失败：%s", site.get("id"), exc_info=True)

    # 先逐目标落明细、再落汇总：步骤日志按 id 升序展示时，读到的顺序正好是
    # 「目标 A → 目标 B → 整体结论」，符合排障时的阅读习惯。
    for ok, label, text in target_logs:
        await record_log(
            site,
            action,
            "success" if ok else "failed",
            i18n.pick("目标「", "Target \"") + label + i18n.pick("」：", "\": ") + text,
        )
    await record_log(site, action, "success" if ok_all else "failed", detail)
    # 逐目标结果再进一遍「步骤日志」：结构化的一行一条，展开 deploy 步骤就能看，
    # 不必在汇总那段话里找是哪一个目标挂了。
    for ok, label, text in target_logs:
        await certflow.emit_log(
            (i18n.pick("[成功] ", "[OK] ") if ok else i18n.pick("[失败] ", "[FAIL] "))
            + label
            + i18n.pick("：", ": ")
            + text,
            level="info" if ok else "error",
        )

    owner = site_owner(site)
    domain = str(site.get("domain") or "")
    if ok_all:
        # 成功也发（用户明确要求）：同一张证书只发一次，自动重试成功不会重复刷屏。
        await certnotify.notify(
            owner,
            site,
            certnotify.EVENT_DEPLOY_OK,
            i18n.pick("证书部署成功：" + domain, "Certificate deployed: " + domain),
            detail,
            key="deploy_ok:" + cert_id + ":" + cert_fp,
            once=True,
            level="info",
        )
    elif deferred and not failures and not blocked:
        # 目标都在退避中：上一次失败已经发过通知，这里不重复喊
        pass
    elif blocked and not failures:
        # 生产目标待确认：不是故障，但必须让人知道「还差最后一次确认」
        await certnotify.notify(
            owner,
            site,
            certnotify.EVENT_DEPLOY_HELD,
            i18n.pick(
                "证书部署待确认：" + domain,
                "Certificate deployment awaiting confirmation: " + domain,
            ),
            i18n.pick(
                "证书已签发，但这些生产目标需要人工确认后才会写入：" + "、".join(blocked)
                + "。在站点上点一次「部署」即可完成。",
                "The certificate is issued, but these production targets need manual "
                "confirmation: " + ", ".join(blocked) + ". Click Deploy on the site to finish.",
            ),
            key="held:" + cert_fp,
            once=True,
            level="error",
        )
    else:
        ok_count = sum(1 for item in results if item.get("ok"))
        attempts = int(site.get("attempt_count") or 0)
        # 部分成功也用独立事件：只在群里说一句「部署失败」会让人以为全站都挂了。
        event = (
            certnotify.EVENT_DEPLOY_PARTIAL if ok_count else certnotify.EVENT_DEPLOY_FAILED
        )
        title = (
            i18n.pick(
                "证书部署部分失败：" + domain + "（" + str(ok_count) + "/" + str(len(results)) + " 成功）",
                f"Certificate partially deployed: {domain} ({ok_count}/{len(results)} OK)",
            )
            if ok_count
            else i18n.pick("证书部署失败：" + domain, "Certificate deploy failed: " + domain)
        )
        await certnotify.notify(
            owner,
            site,
            event,
            title,
            detail,
            escalate=attempts >= 1,
        )
    await update_site(site)
    return {
        "ok": ok_all,
        "detail": detail,
        "deployed": True,
        "files": bundle["files"],
        "targets": results,
        "target": deploy_target_text(_target_view(site, first)),
    }


# ------------------------------------------------------------------ 申请证书
def _acme_bundle(site: Dict[str, Any]) -> Dict[str, Any]:
    """把站点上缓存的 ACME 证书包装成与腾讯云 ZIP 解析结果同构的 bundle。"""
    fullchain = str(site.get("acme_pem") or "").strip()
    private_key = str(site.get("acme_key") or "").strip()
    if "BEGIN CERTIFICATE" not in fullchain or "PRIVATE KEY" not in private_key:
        raise CertError(
            i18n.tr("该站点还没有可部署的证书，请先申请（ACME）或上传证书（托管）")
        )
    return {
        "fullchain": fullchain + "\n",
        "private_key": private_key + "\n",
        "chain_file": "ACME",
        "key_file": "ACME",
        "files": ["ACME"],
    }


# ---------------------------------------------------------------- 证书导出
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _export_filename(value: str) -> str:
    name = _FILENAME_SAFE_RE.sub("_", str(value or "")).strip("._-")
    return name or "certificate"


def _load_export_material(site: Dict[str, Any]) -> Dict[str, Any]:
    """解析出导出需要的证书链与私钥对象（PEM / PFX 共用）。"""
    bundle = _acme_bundle(site)
    fullchain = bundle["fullchain"]
    private_key = bundle["private_key"]
    try:
        key = serialization.load_pem_private_key(
            private_key.encode("utf-8"), password=None
        )
    except (ValueError, TypeError) as exc:
        raise CertError(i18n.tr("私钥无法解析（可能带密码短语）")) from exc
    certs = [
        x509.load_pem_x509_certificate(block.encode("utf-8"))
        for block in acme_mod.split_chain(fullchain)
    ]
    if not certs:
        raise CertError(i18n.tr("证书链解析失败"))
    return {
        "name": _export_filename(site.get("domain") or site.get("name") or "certificate"),
        "fullchain": fullchain,
        "private_key": private_key,
        "key": key,
        "leaf": certs[0],
        "chain": certs[1:],
    }


def _pkcs12_bytes(
    material: Dict[str, Any], password: str
) -> bytes:
    """生成 PKCS#12（PFX）。密码为空则不加保护，便于导入时直接用。"""
    key = material["key"]
    algorithm: Any = (
        serialization.BestAvailableEncryption(password.encode("utf-8"))
        if password
        else serialization.NoEncryption()
    )
    return pkcs12.serialize_key_and_certificates(
        name=material["name"].encode("utf-8"),
        key=key,
        cert=material["leaf"],
        cas=material["chain"] or None,
        encryption_algorithm=algorithm,
    )


def export_certificate(
    site: Dict[str, Any], fmt: str = "pem", password: str = ""
) -> Dict[str, Any]:
    """把站点证书导出成 PEM（zip）/ PFX。

    返回 ``{"filename", "content": bytes, "media_type"}``，由路由层直接回文件。
    PEM 打成 zip（证书链 + 私钥两个文件）；PFX 是标准 PKCS#12。
    """
    fmt = str(fmt or "pem").strip().lower()
    material = _load_export_material(site)
    name = material["name"]

    if fmt == "pem":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(name + ".crt.pem", material["fullchain"])
            archive.writestr(name + ".key.pem", material["private_key"])
        return {
            "filename": name + "-pem.zip",
            "content": buffer.getvalue(),
            "media_type": "application/zip",
        }

    if fmt == "pfx":
        return {
            "filename": name + ".pfx",
            "content": _pkcs12_bytes(material, password),
            "media_type": "application/x-pkcs12",
        }

    raise CertError(i18n.tr("不支持的导出格式：") + fmt)


def _acme_solver(site: Dict[str, Any], cfg: Dict[str, Any]) -> Any:
    """按站点配置造挑战执行器：HTTP-01 写 webroot，DNS-01 改 TXT 记录。"""
    if str(site.get("acme_challenge") or "dns") == "http":
        return acme_mod.Http01Solver(str(site.get("acme_webroot") or ""))
    kind = str(site.get("acme_dns_provider") or cfg.get("dns_provider") or "")
    if not kind:
        raise CertError(i18n.tr("DNS-01 需要先在证书设置里选择 DNS 服务商"))
    provider = dnsproviders.build_provider(kind, cfg.get(kind) or {})
    return acme_mod.Dns01Solver(provider, wait=float(cfg.get("dns_wait") or 0))


async def _apply_acme(site: Dict[str, Any], *, renew: bool = False) -> Dict[str, Any]:
    """走 ACME 签发：同步跑完下单 → 验证 → finalize → 下载。

    与腾讯云的异步申请不同，这一步返回时证书已经在手上，但**先不部署**：
    仍然留 ``pending_cert_id`` 交给流水线的 deploy 步骤，保证两条渠道的
    日志、失败退避与通知走同一套路径。
    """
    owner = site_owner(site)
    cfg = await load_acme(owner)
    domains = site_domains(site)
    if not domains:
        raise CertError(i18n.tr("请填写要签发的域名"))
    solver = _acme_solver(site, cfg)
    key_type = (
        acme_mod.KEY_ECC
        if str(cfg.get("encrypt_algo") or "RSA").upper() == "ECC"
        else acme_mod.KEY_RSA
    )
    try:
        async with acme_mod.AcmeClient(
            str(cfg.get("directory") or acme_mod.DIRECTORY_LETSENCRYPT),
            email=str(cfg.get("email") or ""),
            account_key_pem=str(cfg.get("account_key") or ""),
            eab_kid=str(cfg.get("eab_kid") or ""),
            eab_hmac_key=str(cfg.get("eab_hmac_key") or ""),
        ) as client:
            issued = await client.issue(domains, solver, key_type=key_type)
            if not cfg.get("account_key"):
                # 首次签发：把新生成的账号密钥存下来，否则下次会再注册一个账号
                await save_acme({**cfg, "account_key": client.account_key.pem}, owner)
    except acme_mod.AcmeError as exc:
        raise CertError(str(exc)) from exc
    except dnsproviders.DnsError as exc:
        raise CertError(str(exc)) from exc
    except OSError as exc:
        raise CertError(i18n.tr("连接 CA 失败：") + str(exc)) from exc

    site["acme_pem"] = issued.fullchain
    site["acme_key"] = issued.private_key
    cert_id = "acme-" + hashlib.sha256(
        (issued.fullchain[:256] + str(issued.expire_at)).encode("utf-8")
    ).hexdigest()[:16]
    site["pending_cert_id"] = cert_id
    site["approval_pending"] = False
    site["wait_started_at"] = now_ts()
    set_status(site, STATUS_ISSUED, changed_at=now_ts())
    site["cert_domain"] = domains[0]
    site["expire_at"] = issued.expire_at
    site["last_check_at"] = now_ts()
    site["last_error"] = ""
    action = "renew" if renew else "apply"
    await record_log(
        site,
        action,
        "pending",
        i18n.pick(
            "ACME 已签发证书（" + " / ".join(domains) + "），等待部署",
            "ACME issued the certificate (" + " / ".join(domains) + "); waiting for deployment",
        ),
    )
    await certflow.emit_step(
        "issue.persist",
        title=i18n.pick("写入站点", "Save site"),
        detail=i18n.pick("ACME 证书已落库：", "ACME certificate stored: ") + cert_id,
    )
    await update_site(site)
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_ISSUE_SUBMITTED,
        i18n.pick(
            "证书已签发：" + str(site.get("domain") or ""),
            "Certificate issued: " + str(site.get("domain") or ""),
        ),
        i18n.pick(
            "ACME 已签发证书（" + " / ".join(domains) + "），签发后会自动部署。",
            "ACME issued the certificate (" + " / ".join(domains) + "); it will be deployed automatically.",
        ),
        key="issue_submitted:" + cert_id,
        once=True,
        level="info",
    )
    return {
        "cert_id": cert_id,
        "domain": domains[0],
        "domains": domains,
        "detail": i18n.pick("证书已签发，正在部署", "Certificate issued; deploying"),
    }


def parse_uploaded_certificate(pem: str, key: str) -> Dict[str, Any]:
    """解析用户上传的证书与私钥，返回域名 / 到期时间；不配对时直接拒绝。

    同时校验两件事：私钥与叶子证书是否同一对（贴错文件很常见），以及内容
    里是否有 PEM 头。证书本身是公开信息，但私钥必须整段完整。
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID

    pem = str(pem or "").strip()
    key = str(key or "").strip()
    if "BEGIN CERTIFICATE" not in pem:
        raise CertError(i18n.tr("证书内容不是 PEM 格式（缺少 BEGIN CERTIFICATE）"))
    if "PRIVATE KEY" not in key:
        raise CertError(i18n.tr("私钥内容不是 PEM 格式（缺少 PRIVATE KEY）"))
    try:
        leaf = x509.load_pem_x509_certificate(pem.encode("utf-8"))
        private = serialization.load_pem_private_key(key.encode("utf-8"), password=None)
    except Exception as exc:  # noqa: BLE001 - 解析失败就是内容不对
        raise CertError(i18n.tr("证书或私钥无法解析：") + str(exc)) from exc

    leaf_pub = leaf.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    key_pub = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    if leaf_pub != key_pub:
        raise CertError(i18n.tr("私钥与证书不匹配（不是同一对）"))

    try:
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        domains = [str(item).lower() for item in san.get_values_for_type(x509.DNSName)]
    except x509.ExtensionNotFound:
        names = leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        domains = [str(names[0].value).lower()] if names else []
    expire = getattr(leaf, "not_valid_after_utc", None)
    expire_at = int(expire.timestamp()) if expire is not None else int(leaf.not_valid_after.timestamp())
    return {"domains": domains, "expire_at": expire_at}


def _cert_covers(cert_domains: List[str], wanted: str) -> bool:
    """通配符只覆盖一级：``*.example.com`` 覆盖 a.example.com，不覆盖 a.b.example.com。"""
    for name in cert_domains:
        if name == wanted:
            return True
        if name.startswith("*.") and wanted.count(".") == name.count("."):
            if wanted.endswith(name[1:]):
                return True
    return False


async def import_certificate(
    site: Dict[str, Any], pem: str, key: str
) -> Dict[str, Any]:
    """托管一张外部证书：只校验 + 落库，不申请、不自动续期。"""
    meta = parse_uploaded_certificate(pem, key)
    cert_domains = list(meta["domains"])
    wanted = site_domains(site)
    missing = [name for name in wanted if not _cert_covers(cert_domains, name)]
    if missing:
        raise CertError(
            i18n.tr("证书不包含这些域名：") + "、".join(missing)
        )
    site["acme_pem"] = str(pem).strip() + "\n"
    site["acme_key"] = str(key).strip() + "\n"
    site["ca"] = "upload"
    site["cert_id"] = "upload-" + hashlib.sha256(str(pem).encode("utf-8")).hexdigest()[:16]
    site["pending_cert_id"] = ""
    site["wait_started_at"] = 0
    set_status(site, STATUS_ISSUED, changed_at=now_ts())
    site["cert_domain"] = cert_domains[0] if cert_domains else (wanted[0] if wanted else "")
    site["expire_at"] = meta["expire_at"]
    site["last_check_at"] = now_ts()
    site["last_error"] = ""
    await record_log(
        site,
        "import",
        "success",
        i18n.pick(
            "已托管证书（" + " / ".join(cert_domains[:5]) + "），等待部署",
            "Certificate imported (" + " / ".join(cert_domains[:5]) + "); waiting for deployment",
        ),
    )
    await update_site(site)
    return {
        "cert_id": site["cert_id"],
        "domains": cert_domains,
        "expire_at": site["expire_at"],
        "detail": i18n.pick("证书已导入，可以部署了", "Certificate imported; ready to deploy"),
    }


async def apply_certificate(
    site: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    *,
    renew: bool = False,
) -> Dict[str, Any]:
    """申请证书（或为已有证书申请续期），返回新的证书 ID。

    云厂商是异步的（提交后等 CA 签发）；ACME 在这个调用里就跑完验证与签发。
    两条路径的对外语义保持一致：都留下 ``pending_cert_id``，由部署步骤接手。
    具体走哪家厂商由 ``site['ca']`` 决定，这里不再出现厂商名。
    """
    kind = ca_kind(site)
    if kind == "upload":
        raise CertError(
            i18n.tr("该站点使用托管证书，请直接上传证书，而不是向 CA 申请")
        )
    if kind == "acme":
        return await _apply_acme(site, renew=renew)

    provider = build_provider(kind, cfg or await provider_cfg_for(site))
    if not provider.configured:
        raise CertError(
            i18n.tr("请先在证书设置里配置") + provider_label(kind) + i18n.tr("的 API 密钥")
        )
    domains = site_domains(site)
    old_id = str(site.get("cert_id") or "") if renew else ""
    await certflow.emit_log(
        i18n.pick("向 ", "Submitting to ")
        + provider_label(kind)
        + i18n.pick(" 提交申请：", " for ")
        + ", ".join(domains)
    )
    try:
        result = await provider.apply(
            domains, renew_from=old_id, alias=str(site.get("name") or domains[0])
        )
    except ProviderError as exc:
        await certflow.emit_step(
            "issue.order",
            status=certflow.NODE_FAILED,
            title=i18n.pick("提交申请", "Submit request"),
            error=str(exc),
            level="error",
        )
        raise CertError(str(exc)) from exc
    except TencentCloudError as exc:  # 兼容直接抛腾讯云异常的老客户端
        await certflow.emit_step(
            "issue.order",
            status=certflow.NODE_FAILED,
            title=i18n.pick("提交申请", "Submit request"),
            error=str(exc),
            level="error",
        )
        raise CertError(str(exc)) from exc

    await certflow.emit_step(
        "issue.order",
        title=i18n.pick("提交申请", "Submit request"),
        detail=provider_label(kind)
        + i18n.pick(" 已受理，证书 ID ", " accepted, certificate ID ")
        + result.cert_id
        + i18n.pick("，状态：", ", status: ")
        + i18n.tr(status_text(result.status)),
    )

    site["pending_cert_id"] = result.cert_id
    site["approval_pending"] = False
    # 新的申请从此刻开始计等待时间：短轮询的超时判定依赖它
    site["wait_started_at"] = now_ts()
    # 排一次短轮询：5 分钟一轮的补跑作业到点会再查一次 CA，签出后立刻部署。
    # （以前这里什么都不写，异步签发只能等 6 小时主作业。）
    site["next_attempt_at"] = now_ts() + CA_POLL_SECONDS
    set_status(site, result.status, changed_at=now_ts())
    if result.expire_at:
        site["expire_at"] = int(result.expire_at)
    if result.pem:
        # 同步签发的厂商（如自建 CA）直接把证书落库，部署时不必再远程取
        site["acme_pem"] = result.pem
        site["acme_key"] = result.key
    site["last_error"] = ""
    await certflow.emit_step(
        "issue.persist",
        title=i18n.pick("写入站点", "Save site"),
        detail=i18n.pick("已记录待签发证书 ", "Pending certificate recorded: ") + result.cert_id,
    )
    action = "renew" if renew else "apply"
    await record_log(
        site,
        action,
        "pending",
        provider_label(kind)
        + i18n.pick(" 已受理申请（ID ", " accepted the request (ID ")
        + result.cert_id
        + i18n.pick("），等待 CA 签发后自动部署", "); it will be deployed once the CA issues it"),
    )
    await update_site(site)
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_ISSUE_SUBMITTED,
        i18n.pick(
            "证书申请已提交：" + str(site.get("domain") or ""),
            "Certificate request submitted: " + str(site.get("domain") or ""),
        ),
        provider_label(kind)
        + i18n.pick(" 已受理（ID ", " accepted (ID ")
        + result.cert_id
        + i18n.pick("），签发后会自动部署。", "); it will be deployed once issued."),
        key="issue_submitted:" + result.cert_id,
        once=True,
        level="info",
    )
    return {
        "cert_id": result.cert_id,
        "domain": domains[0] if domains else "",
        "domains": domains,
        "provider": kind,
        "detail": i18n.pick("证书申请已提交，等待签发", "Request submitted; waiting for the CA to issue"),
    }


async def bind_certificate(
    site: Dict[str, Any],
    cert_id: str,
    *,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    """绑定厂商账号下已有的证书。

    ``kind`` 用于「把某家厂商的证书绑到站点上」：绑定同时把站点的签发渠道切到
    这家厂商，否则部署时会拿着别家的证书 ID 去错误的接口下载。
    """
    cert_id = str(cert_id or "").strip()
    if not cert_id:
        raise CertError(i18n.tr("请填写证书 ID"))
    target_kind = str(kind or ca_kind(site)).strip().lower()
    if not is_cloud_provider(target_kind):
        raise CertError(i18n.tr("不支持的证书签发厂商：") + target_kind)
    provider = build_provider(target_kind, await load_provider(target_kind, site_owner(site)))
    if not provider.configured:
        raise CertError(
            i18n.tr("请先在证书设置里配置") + provider_label(target_kind) + i18n.tr("的 API 密钥")
        )
    try:
        info = await provider.describe(cert_id)
    except ProviderError as exc:
        raise CertError(str(exc)) from exc
    if not info:
        raise CertError(
            i18n.pick(
                "证书 " + cert_id + " 不存在或不属于当前账号",
                f"Certificate {cert_id} does not exist or belongs to another account",
            )
        )
    site["ca"] = target_kind
    site["cert_id"] = cert_id
    site["pending_cert_id"] = ""
    site["wait_started_at"] = 0
    _apply_cert_meta(site, info)
    site["last_error"] = ""
    await record_log(
        site,
        "bind",
        "success",
        i18n.pick("已绑定证书 ", "Bound certificate ")
        + cert_id
        + "（"
        + (info.domains[0] if info.domains else "")
        + "，"
        + provider_label(target_kind)
        + "，"
        + status_text(info.status)
        + "）",
    )
    await update_site(site)
    return {
        "cert_id": cert_id,
        "provider": target_kind,
        "detail": i18n.tr("证书已绑定"),
        "cert_status_text": site["cert_status_text"],
    }


#: RFC 5280 / RFC 8555 允许在吊销请求里携带的 reason 码。
#: 2（cACompromise）与 7（未使用）不在其中；非法值直接拒绝，避免把错误原因
#: 提交给 CA 之后无法撤回。
REVOKE_REASONS = (0, 1, 3, 4, 5, 6, 8, 9, 10)


async def _verify_cloud_revoke(provider: Any, cert_id: str) -> bool:
    """回查 CA 侧：证书是否已经不在账号下（或已是吊销/过期态）。

    厂商的删除接口可能「返回成功但实际没删」（或反过来超时但其实删了），
    所以吊销后必须回查一次。优先按 ID 精确查询；只有厂商没实现 ``describe``
    时才退回列表扫描。查询失败按「未确认」处理，不把它当成吊销失败 ——
    真正的失败在 ``remove`` 那一步已经抛出了。
    """
    try:
        info = await provider.describe(cert_id)
    except NotImplementedError:
        try:
            items = await provider.list_certs()
        except Exception:  # noqa: BLE001
            logger.warning("吊销后回查失败：cert_id=%s", cert_id, exc_info=True)
            return False
        return all(str(getattr(item, "cert_id", "")) != cert_id for item in items)
    except Exception:  # noqa: BLE001 - 回查是增强项，不该掩盖已经成功的吊销
        logger.warning("吊销后回查失败：cert_id=%s", cert_id, exc_info=True)
        return False
    if info is None:
        return True
    # 厂商把「已吊销 / 已过期」仍作为一条记录返回，也算吊销生效
    return int(getattr(info, "status", 0) or 0) in (STATUS_EXPIRED, STATUS_REVOKED)


async def revoke_certificate(site: Dict[str, Any], reason: int = 0) -> Dict[str, Any]:
    """主动吊销（或删除）站点当前证书。

    - ACME：走 RFC 8555 的 revokeCert，用签发时的账号密钥签名；
    - 云厂商：调用其删除接口（免费 DV 证书一般只能删除，不能指定吊销原因），
      删除后回查一次，确认证书确实不在账号下；
    - 上传类证书：只存在于面板内，直接标记吊销。

    吊销意味着私钥可能已经泄露，因此这里必须**闭环**：通知 CA、销毁面板内的
    证书链与私钥、关闭自动续期、留下可审计的现场（原因 / 时间 / 回查结果）。
    本地材料不清掉的话，「已吊销」只是一行状态，泄露的私钥仍然可用。
    """
    try:
        code = int(reason or 0)
    except (TypeError, ValueError) as exc:
        raise CertError(i18n.pick("吊销原因码不合法", "Invalid revocation reason")) from exc
    if code not in REVOKE_REASONS:
        raise CertError(
            i18n.pick(
                "吊销原因码不合法：" + str(code),
                "Invalid revocation reason: " + str(code),
            )
        )

    kind = ca_kind(site)
    cert_id = str(site.get("cert_id") or site.get("revoked_cert_id") or "")
    verified = False
    if kind == "acme":
        pem = str(site.get("acme_pem") or "")
        if "BEGIN CERTIFICATE" not in pem:
            raise CertError(i18n.pick("该站点没有可吊销的证书", "This site has no certificate to revoke"))
        cfg = await load_acme(site_owner(site))
        try:
            async with acme_mod.AcmeClient(
                str(cfg.get("directory") or acme_mod.DIRECTORY_LETSENCRYPT),
                email=str(cfg.get("email") or ""),
                account_key_pem=str(cfg.get("account_key") or ""),
                eab_kid=str(cfg.get("eab_kid") or ""),
                eab_hmac_key=str(cfg.get("eab_hmac_key") or ""),
            ) as client:
                await client.revoke(pem, code)
        except acme_mod.AcmeError as exc:
            raise CertError(str(exc)) from exc
        # ACME 没有「按 ID 查吊销状态」的通用接口，服务端接受 revokeCert 即视为完成
        verified = True
    elif kind == "upload":
        # 本地托管：没有 CA 可通知，销毁本地材料即完成
        verified = True
    else:
        if not cert_id:
            raise CertError(i18n.pick("该站点没有可吊销的证书", "This site has no certificate to revoke"))
        provider = await provider_for(site)
        try:
            await provider.remove(cert_id)
        except Exception as exc:  # noqa: BLE001 - 各厂商异常类型不一，统一转业务错误
            raise CertError(str(exc)) from exc
        verified = await _verify_cloud_revoke(provider, cert_id)

    now = now_ts()
    set_status(site, STATUS_REVOKED, changed_at=now)
    # 现场留痕：吊销后 cert_id 不再代表「可用证书」，只留作审计线索
    site["revoked_cert_id"] = cert_id
    site["revoked_at"] = now
    site["revoke_reason"] = code
    site["revoke_verified"] = bool(verified)
    site["cert_id"] = ""
    site["pending_cert_id"] = ""
    site["expire_at"] = 0
    # 私钥/证书链不留在库里：吊销的前提通常是泄露或误签发
    site["acme_pem"] = ""
    site["acme_key"] = ""
    site["next_attempt_at"] = 0
    site["auto_renew"] = False
    site["last_error"] = ""
    detail = i18n.pick(
        "已吊销证书 " + (cert_id or "（本地托管）")
        + ("" if verified else "，CA 侧回查未确认"),
        "Certificate revoked: " + (cert_id or "(locally managed)")
        + ("" if verified else " (CA-side verification not confirmed)"),
    )
    await record_log(site, "revoke", "success", detail)
    await update_site(site)
    return {
        "revoked": True,
        "cert_id": cert_id,
        "reason": code,
        "verified": bool(verified),
        "detail": detail,
    }


# ---------------------------------------------------------------- 证书详情
def _cert_summary(cert: Any) -> Dict[str, Any]:
    """把一张 x509 证书压成详情页可用的字段。"""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, rsa
    from cryptography.x509.oid import NameOID

    expire = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
    start = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before
    try:
        san = list(
            cert.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value.get_values_for_type(x509.DNSName)
        )
    except x509.ExtensionNotFound:
        san = []
    try:
        is_ca = bool(
            cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        )
    except x509.ExtensionNotFound:
        is_ca = False

    public_key = cert.public_key()
    key_type = type(public_key).__name__
    key_bits = 0
    if isinstance(public_key, rsa.RSAPublicKey):
        key_type, key_bits = "RSA", int(public_key.key_size)
    elif isinstance(public_key, ec.EllipticCurvePublicKey):
        key_type, key_bits = "EC", int(public_key.curve.key_size)
    elif isinstance(public_key, ed25519.Ed25519PublicKey):
        key_type = "Ed25519"
    elif isinstance(public_key, ed448.Ed448PublicKey):
        key_type = "Ed448"

    return {
        "subject": cert.subject.rfc4514_string(),
        "common_name": ", ".join(
            str(attr.value)
            for attr in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        ),
        "issuer": cert.issuer.rfc4514_string(),
        "serial": format(cert.serial_number, "x"),
        "fingerprint_sha256": cert.fingerprint(hashes.SHA256()).hex(),
        "not_before": int(start.timestamp()),
        "not_after": int(expire.timestamp()),
        "days_left": int((expire.timestamp() - time.time()) // 86400),
        "san": san,
        "key": {"type": key_type, "bits": key_bits},
        "signature_hash": str(cert.signature_hash_algorithm.name or ""),
        "is_ca": is_ca,
    }


async def cert_detail(site: Dict[str, Any]) -> Dict[str, Any]:
    """证书详情：链结构、SAN、指纹、签发者、密钥参数 + 线上体检结论。

    ``acme/upload`` 直接用站点缓存的 PEM；云厂商在缓存为空时尝试下载一次。
    下载失败不报错 —— 详情页至少还能显示状态、剩余天数和部署目标。
    """
    pem = str(site.get("acme_pem") or "").strip()
    source = "cache" if pem else ""
    if not pem and ca_kind(site) not in ("upload",):
        cert_id = str(site.get("cert_id") or site.get("pending_cert_id") or "")
        if cert_id:
            try:
                provider = build_provider(ca_kind(site), await provider_cfg_for(site))
                if provider.configured:
                    bundle = await provider.download(cert_id)
                    pem = str(bundle.get("fullchain") or bundle.get("pem") or "")
                    source = "provider" if pem else ""
            except Exception:  # noqa: BLE001 - 详情页不该因为 CA 抖动打不开
                logger.info("详情页取证书失败：%s", cert_id, exc_info=True)

    chain: List[Dict[str, Any]] = []
    leaf: Dict[str, Any] = {}
    if pem:
        try:
            blocks = acme_mod.split_chain(pem)
            certs = [x509.load_pem_x509_certificate(b.encode("utf-8")) for b in blocks]
        except Exception:  # noqa: BLE001
            certs = []
        for index, cert in enumerate(certs):
            item = _cert_summary(cert)
            if index == 0:
                leaf = item
                continue
            chain.append(
                {
                    "subject": item["subject"],
                    "issuer": item["issuer"],
                    "serial": item["serial"],
                    "fingerprint_sha256": item["fingerprint_sha256"],
                    "not_before": item["not_before"],
                    "not_after": item["not_after"],
                    "is_ca": item["is_ca"],
                }
            )

    targets = site_targets(site)
    return {
        "site_id": str(site.get("id") or ""),
        "name": str(site.get("name") or ""),
        "domain": str(site.get("domain") or ""),
        "domains": site_domains(site),
        "ca": ca_kind(site),
        "cert_id": str(site.get("cert_id") or site.get("pending_cert_id") or ""),
        "status": int(site.get("cert_status") or -1),
        "status_text": status_text(int(site.get("cert_status") or -1)),
        "expire_at": int(site.get("expire_at") or 0),
        "days_left": days_left(site),
        "source": source,
        "leaf": leaf,
        "chain": chain,
        "chain_length": len(chain) + (1 if leaf else 0),
        # 线上体检（certmonitor 写入）：能回答「浏览器到底认不认」
        "health": {
            "status": str(site.get("health_status") or ""),
            "issues": list(site.get("health_issues") or []),
            "detail": str(site.get("health_detail") or ""),
            "checked_at": int(site.get("health_checked_at") or 0),
            "protocol": str(site.get("tls_protocol") or ""),
            "trusted": bool(site.get("tls_trusted")),
            "hostname_ok": bool(site.get("tls_hostname_ok")),
        },
        "environment": str(site.get("environment") or ""),
        "cluster": str(site.get("cluster") or ""),
        "targets": [
            {
                "id": str(target.get("id") or ""),
                "name": str(target.get("name") or ""),
                "method": str(target.get("method") or ""),
                "last_error": str(target.get("last_error") or ""),
                "last_deploy_at": int(target.get("last_deploy_at") or 0),
            }
            for target in targets
        ],
    }


# ---------------------------------------------------------------- 主动轮换
async def rotate_site(
    site: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    *,
    deploy: bool = True,
) -> Dict[str, Any]:
    """主动轮换：重新签发一张新证书（同时换新私钥）。

    与「续期」的区别只在触发语义：续期是到期前的自动行为，轮换是「不等到期，
    现在就换」——私钥可能泄露、员工离职、或者合规要求定期换钥时用。

    * ACME / 云厂商：重新下单，CA 会生成新的密钥对；
    * 托管证书：无法代为签发，必须重新上传（在这里明确拒绝，而不是假装成功）。

    轮换成功后可选立即部署；部署失败不回滚 —— 新证书已经在 CA 侧签发，
    回滚只会留下一张没人管的证书。
    """
    kind = ca_kind(site)
    if kind == "upload":
        raise CertError(
            i18n.pick(
                "托管证书不能自动轮换，请上传新的证书与私钥",
                "Uploaded certificates cannot be rotated; upload a new certificate and key",
            )
        )
    old_id = str(site.get("cert_id") or "")
    await apply_certificate(site, cfg, renew=True)
    site["last_rotated_at"] = now_ts()
    site["rotate_count"] = int(site.get("rotate_count") or 0) + 1
    await record_log(
        site,
        "rotate",
        "success",
        i18n.pick(
            "已轮换证书：" + (old_id or "（无旧证书）") + " → " + str(site.get("pending_cert_id") or ""),
            "Rotated certificate: "
            + (old_id or "(none)")
            + " -> "
            + str(site.get("pending_cert_id") or ""),
        ),
    )
    detail = i18n.pick("已提交轮换", "Rotation submitted")
    deployed = False
    if deploy and str(site.get("pending_cert_id") or ""):
        # 只有同步签发的渠道（ACME）能立刻部署；云厂商还在审核中，等流水线
        if int(site.get("cert_status") or -1) == STATUS_ISSUED and site.get("acme_pem"):
            outcome = await deploy_site(site, cfg, action="rotate")
            deployed = bool(outcome.get("ok"))
            detail = str(outcome.get("detail") or detail)
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_ROTATED,
        i18n.pick(
            "证书已轮换：" + str(site.get("domain") or ""),
            "Certificate rotated: " + str(site.get("domain") or ""),
        ),
        detail,
        key="rotated:" + str(site.get("cert_id") or site.get("pending_cert_id") or ""),
    )
    await update_site(site)
    return {"rotated": True, "deployed": deployed, "detail": detail, "site": site}


# ---------------------------------------------------------------- 批量操作
#: 批量操作允许的动作。删除单独走 DELETE，不混在这里：它不可逆，需要前端二次确认。
BULK_ACTIONS = ("apply", "sync", "deploy", "rotate", "revoke")


async def bulk_action(
    sites: List[Dict[str, Any]], action: str, reason: int = 0
) -> Dict[str, Any]:
    """对一批站点执行同一动作，逐站点返回结果（部分失败不影响其它站点）。

    批量操作最容易踩的坑是「一个失败整批回滚」：20 个站点里第 3 个的 SSH 密码
    过期了，另外 19 个明明可以正常续期。所以这里永远逐站点执行、逐站点汇报。
    """
    action = str(action or "").strip().lower()
    if action not in BULK_ACTIONS:
        raise CertError(
            i18n.pick("不支持的批量操作：" + action, "Unsupported bulk action: " + action)
        )
    results: List[Dict[str, Any]] = []
    # 批量里逐站点发通知会变成「20 条消息」：先全部压制，结束后按归属各发一条汇总。
    with certnotify.suppress():
        for site in sites:
            item: Dict[str, Any] = {
                "site_id": str(site.get("id") or ""),
                "name": str(site.get("name") or ""),
                "domain": str(site.get("domain") or ""),
                "ok": False,
                "detail": "",
            }
            try:
                # 每个站点也跑成一条运行：运行详情里能逐个站点看「批量部署」
                if action == "apply":
                    result = await run_manual(
                        site,
                        "issue",
                        lambda: apply_certificate(site, None, renew=bool(site.get("cert_id"))),
                        trigger="bulk",
                    )
                    item["ok"] = True
                    item["detail"] = str(
                        (result or {}).get("detail")
                        or i18n.pick("已提交申请", "Request submitted")
                    )
                elif action == "sync":
                    await run_manual(
                        site, "sync", lambda: sync_site_cert(site, None), trigger="bulk"
                    )
                    item["ok"] = True
                    item["detail"] = i18n.pick("已同步", "Synced")
                elif action == "deploy":
                    outcome = await run_manual(
                        site,
                        "deploy",
                        lambda: deploy_site(site, None, action="deploy", force=True),
                        trigger="bulk",
                    )
                    item["ok"] = bool((outcome or {}).get("ok"))
                    item["detail"] = str((outcome or {}).get("detail") or "")
                elif action == "rotate":
                    outcome = await run_manual(
                        site,
                        "rotate",
                        lambda: rotate_site(site, None, deploy=True),
                        trigger="bulk",
                    )
                    item["ok"] = True
                    item["detail"] = str((outcome or {}).get("detail") or "")
                else:  # revoke
                    outcome = await run_manual(
                        site,
                        "revoke",
                        lambda: revoke_certificate(site, reason),
                        trigger="bulk",
                    )
                    item["ok"] = True
                    item["detail"] = str((outcome or {}).get("detail") or "")
            except (CertError, ProviderError, TencentCloudError) as exc:
                item["detail"] = str(exc)
            results.append(item)

    ok_count = sum(1 for row in results if row["ok"])
    await _notify_bulk_summary(action, sites, results)
    return {
        "action": action,
        "total": len(results),
        "ok": ok_count,
        "failed": len(results) - ok_count,
        "results": results,
    }


async def _notify_bulk_summary(
    action: str, sites: List[Dict[str, Any]], results: List[Dict[str, Any]]
) -> None:
    """批量操作结束后按归属者各发一条汇总（成功/部分失败同一个事件）。"""
    by_owner: Dict[str, List[Dict[str, Any]]] = {}
    for site, row in zip(sites, results):
        by_owner.setdefault(site_owner(site), []).append(row)
    for owner, rows in by_owner.items():
        if not owner:
            continue
        ok = sum(1 for row in rows if row["ok"])
        level = "info" if ok == len(rows) else ("warning" if ok else "error")
        label = {
            "apply": i18n.pick("申请", "issue"),
            "deploy": i18n.pick("部署", "deploy"),
            "sync": i18n.pick("同步", "sync"),
            "rotate": i18n.pick("轮换", "rotate"),
            "revoke": i18n.pick("吊销", "revoke"),
        }.get(action, action)
        lines = [
            ("✓ " if row["ok"] else "✗ ")
            + str(row.get("domain") or row.get("name") or "")
            + ("" if row["ok"] else i18n.pick("：", ": ") + str(row.get("detail") or ""))
            for row in rows
        ]
        marker = next(
            (site for site in sites if ownership.sees(owner, site_owner(site))),
            {"id": "", "username": owner, "domain": ""},
        )
        await certnotify.notify(
            owner,
            marker,
            certnotify.EVENT_BULK,
            i18n.pick(
                "批量" + label + "：" + str(ok) + "/" + str(len(rows)) + " 成功",
                "Bulk " + action + ": " + str(ok) + "/" + str(len(rows)) + " succeeded",
            ),
            "\n".join(lines),
            level=level,
            key="bulk:" + action,
            # 每次批量都要发（这是用户主动触发的动作），不能被 12 小时冷却吃掉
            ttl=0,
        )


# ------------------------------------------------------------ Prometheus 指标
def _prom_label(value: Any) -> str:
    """转义 label 值（反斜杠、双引号、换行），避免破坏 exposition 格式。"""
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def metrics_text(sites: List[Dict[str, Any]]) -> str:
    """证书模块的 Prometheus 文本指标。

    不引入 ``prometheus_client``：只需要一组 gauge，手写 exposition 更轻，
    也不会把依赖树再撑大一层。指标以站点为粒度，另给一组按状态的汇总，
    方便直接写「30 天内到期 == 0」这类告警规则。
    """
    lines: List[str] = []
    lines.append("# HELP pvecenter_cert_days_left Days until the certificate expires")
    lines.append("# TYPE pvecenter_cert_days_left gauge")
    for site in sites:
        left = days_left(site)
        labels = (
            f'site="{_prom_label(site.get("id"))}",'
            f'domain="{_prom_label(site.get("domain"))}",'
            f'ca="{_prom_label(ca_kind(site))}",'
            f'environment="{_prom_label(site.get("environment"))}",'
            f'cluster="{_prom_label(site.get("cluster"))}"'
        )
        if left is not None:
            lines.append(f"pvecenter_cert_days_left{{{labels}}} {int(left)}")

    lines.append("# HELP pvecenter_cert_expire_timestamp Certificate not-after timestamp")
    lines.append("# TYPE pvecenter_cert_expire_timestamp gauge")
    for site in sites:
        expire = int(site.get("expire_at") or 0)
        if expire:
            labels = (
                f'site="{_prom_label(site.get("id"))}",'
                f'domain="{_prom_label(site.get("domain"))}"'
            )
            lines.append(f"pvecenter_cert_expire_timestamp{{{labels}}} {expire}")

    lines.append("# HELP pvecenter_cert_status Certificate status code (see certstatus)")
    lines.append("# TYPE pvecenter_cert_status gauge")
    for site in sites:
        labels = (
            f'site="{_prom_label(site.get("id"))}",'
            f'domain="{_prom_label(site.get("domain"))}",'
            f'status="{int(site.get("cert_status") or -1)}"'
        )
        lines.append(f"pvecenter_cert_status{{{labels}}} 1")

    lines.append("# HELP pvecenter_cert_health_ok TLS health verdict (1 = no issue)")
    lines.append("# TYPE pvecenter_cert_health_ok gauge")
    for site in sites:
        status = str(site.get("health_status") or "")
        if status:
            labels = f'site="{_prom_label(site.get("id"))}",domain="{_prom_label(site.get("domain"))}"'
            lines.append(
                f"pvecenter_cert_health_ok{{{labels}}} {1 if status == 'ok' else 0}"
            )

    # 汇总：按状态与健康度分桶，写规则时不用逐站点过滤
    tally: Dict[str, int] = {}
    for site in sites:
        key = str(site.get("health_status") or "unknown")
        tally[key] = tally.get(key, 0) + 1
    lines.append("# HELP pvecenter_certs_total Number of certificate sites by health")
    lines.append("# TYPE pvecenter_certs_total gauge")
    for key, count in sorted(tally.items()):
        lines.append(f'pvecenter_certs_total{{health="{_prom_label(key)}"}} {count}')

    failed = sum(1 for site in sites if str(site.get("last_run_status") or "") == "failed")
    lines.append("# HELP pvecenter_cert_renew_failed_total Sites whose last renewal failed")
    lines.append("# TYPE pvecenter_cert_renew_failed_total gauge")
    lines.append(f"pvecenter_cert_renew_failed_total {failed}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 定时续期
def days_left(site: Dict[str, Any]) -> Optional[int]:
    expire = int(site.get("expire_at") or 0)
    if not expire:
        return None
    return int((expire - time.time()) // 86400)


def renew_threshold(site: Dict[str, Any], cfg: Dict[str, Any]) -> int:
    own = int(site.get("renew_before_days") or 0)
    if own:
        return own
    return int(cfg.get("renew_before_days") or 15)


#: 单站点续期流水线。顺序固定，分支只表现为「哪几步被跳过」：
#:
#:     prepare（取该站点归属者的密钥与客户端）
#:     sync（拉 CA 侧状态） → decide（纯计算，不写库）
#:       ├─ deploy  已签发   → 下载 + 部署 + 重载
#:       ├─ drop    申请失败 → 清掉 pending 并记原因
#:       ├─ notice  到期但未开自动续期 → 记提示
#:       ├─ due     到期且允许续期 → 提交续期申请
#:       └─ wait    仍在签发中 → 只落库
#:
#: 要加动作（到期提醒、多目标分发、部署后回滚），往列表里 append 一个 Step 即可。
def _sync_interval(days: Optional[int]) -> int:
    """按剩余天数决定「多久向 CA 拉一次状态」。

    离到期远的时候没必要每次 tick 都打接口：>30 天 12 小时、7–30 天 1 小时、
    7 天内 15 分钟。等待签发（pending）时由调用方强制每次同步。
    """
    if days is None or days > 30:
        return 12 * 3600
    if days > 7:
        return 3600
    return 900


def _schedule_sync(ctx: Context) -> None:
    """计算本轮要不要 sync，并把下一次时间写回站点。"""
    site = ctx.site
    now = now_ts()
    pending = bool(site.get("pending_cert_id"))
    at = int(site.get("next_sync_at") or 0)
    due = pending or not at or at <= now
    ctx.set("sync_due", due)
    if due:
        site["next_sync_at"] = now + _sync_interval(days_left(site))


async def _step_prepare(ctx: Context) -> str:
    """取「这个站点归属者」在该签发渠道上的配置。

    以前是整轮共用一个 ``load_tencent()`` 的客户端，管理员和普通用户都会因
    归属不同而拿不到自己的密钥（管理员那份存在 ``cert_tencent:<username>``），
    结果是定时续期对谁都不生效。现在按站点归属逐个取，并且按 ``site['ca']``
    选厂商 —— 同一轮里可以混着腾讯云、阿里云、华为云与 ACME 的站点。
    """
    kind = ca_kind(ctx.site)
    _schedule_sync(ctx)
    if kind == "upload":
        # 托管证书不签发也不续期，只需要部署与到期提醒
        ctx.set("cfg", {})
        ctx.set("provider", None)
        ctx.set("configured", True)
        ctx.set("prepared", True)
        return i18n.pick("托管证书（自行上传）", "Managed certificate (uploaded manually)")
    if kind == "acme":
        cfg = await load_acme(site_owner(ctx.site))
        configured = bool(cfg.get("email"))
        if str(ctx.site.get("acme_challenge") or "dns") == "dns":
            configured = configured and bool(
                ctx.site.get("acme_dns_provider") or cfg.get("dns_provider")
            )
        else:
            configured = configured and bool(ctx.site.get("acme_webroot"))
        ctx.set("cfg", cfg)
        ctx.set("provider", None)
        ctx.set("configured", configured)
        ctx.set("prepared", True)
        if configured:
            return i18n.pick("已配置", "Configured")
        # 配置不全时别让补跑作业每 5 分钟打一次：退到 1 小时后再说，
        # 并把原因写进 last_error，页面上能直接看到「为什么没签出来」。
        ctx.site["next_attempt_at"] = now_ts() + 3600
        ctx.site["last_error"] = i18n.pick(
            "ACME 配置不完整（邮箱 / 验证方式 / DNS 服务商）",
            "Incomplete ACME configuration (email / validation / DNS provider)",
        )
        return str(ctx.site["last_error"])
    # 云厂商：按站点归属者取配置，造一个统一客户端（不认厂商名）
    kind = ca_kind(ctx.site)
    cfg = await provider_cfg_for(ctx.site)
    provider = build_provider(kind, cfg)
    ctx.set("cfg", cfg)
    ctx.set("provider", provider)
    ctx.set("configured", bool(provider.configured))
    ctx.set("prepared", True)
    if provider.configured:
        return provider_label(kind) + i18n.pick(" 已配置", " configured")
    ctx.site["next_attempt_at"] = now_ts() + 3600
    ctx.site["last_error"] = provider_label(kind) + i18n.pick(
        " 未配置 API 密钥", " API credentials missing"
    )
    return str(ctx.site["last_error"])


async def _step_sync(ctx: Context) -> None:
    """拉取证书在 CA 侧的最新状态（签发结果、到期时间）。

    还没签出来的（``pending_cert_id`` 存在、状态既不是已签发也不是失败）顺带
    排一次短轮询：写 ``next_attempt_at`` 并申报一个 ``waiting`` 子步骤，
    页面显示倒计时，补跑作业到点就会再来查一次。
    """
    site = ctx.site
    await sync_site_cert(site, ctx.get("provider"))
    ctx.set("synced", True)

    pending = str(site.get("pending_cert_id") or "")
    status = int(site.get("cert_status") or 0)
    if pending and status not in STATUS_FAILED and status != STATUS_ISSUED:
        started = int(site.get("wait_started_at") or 0) or now_ts()
        site["wait_started_at"] = started
        waited = now_ts() - started
        if waited > CA_WAIT_TIMEOUT:
            # 超时不等于失败：证书可能已经在 CA 侧签出，只是同步一直拿不到。
            # 这里停掉高频轮询并喊一次，交给人看一眼。
            site["next_attempt_at"] = 0
            site["last_error"] = i18n.pick(
                "证书签发超时（超过 " + str(CA_WAIT_TIMEOUT // 3600) + " 小时仍未签出）",
                f"Certificate issuance timed out (not issued within {CA_WAIT_TIMEOUT // 3600}h)",
            )
            await certnotify.notify(
                site_owner(site),
                site,
                certnotify.EVENT_ISSUE_FAILED,
                i18n.pick(
                    "证书签发超时：" + str(site.get("domain") or ""),
                    "Certificate issuance timed out: " + str(site.get("domain") or ""),
                ),
                site["last_error"]
                + i18n.pick(
                    "，请到签发渠道确认，或在站点上重新申请。",
                    "; check the CA console or re-apply from the site.",
                ),
                escalate=True,
            )
        else:
            site["next_attempt_at"] = now_ts() + CA_POLL_SECONDS
            await certflow.emit_step(
                "wait-ca",
                status=certflow.NODE_WAITING,
                title=i18n.pick("等待 CA 签发", "Waiting for the CA"),
                detail=i18n.pick("证书 ", "Certificate ")
                + pending
                + i18n.pick("，状态：", ", status: ")
                + i18n.tr(status_text(status)),
                next_at=site["next_attempt_at"],
                attempt=max(1, waited // max(1, CA_POLL_SECONDS)),
            )


def _decide(ctx: Context) -> str:
    """纯计算：本次该走哪条分支。不写库、不发请求，便于单独测试。"""
    site = ctx.site
    pending = str(site.get("pending_cert_id") or "")
    if pending:
        status = int(site.get("cert_status") or 0)
        if status == STATUS_ISSUED:
            return "deploy"
        if status in STATUS_FAILED:
            return "drop"
        return "wait"
    if not site.get("cert_id"):
        # 从来没有证书：这是「首次签发」，不是「续期」。托管证书没有可签发的
        # 东西，回到原来的提醒语义（让人上传）。
        if ca_kind(site) == "upload":
            return "notice"
        if not site.get("auto_renew"):
            return "notice"
        ctx.set("left", None)
        return _issue_decision(site)
    left = days_left(site)
    ctx.set("left", left)
    threshold = renew_threshold(site, ctx.get("cfg"))
    # 计划轮换：auto_rotate 打开时，轮换窗口可以早于续期阈值 —— 到期续期是
    # 「别断」，轮换是「定期换钥」，两者共用同一条签发/部署链路。
    rotate_days = int(site.get("rotate_before_days") or 0)
    if site.get("auto_rotate") and rotate_days > 0:
        threshold = max(threshold, rotate_days)
    if left is None or left > threshold:
        return "none"
    if str(site.get("ca") or "tencent") == "upload":
        # 托管证书无法自动续期：到期只能提醒用户重新上传
        return "notice"
    if not site.get("auto_renew"):
        return "notice"
    return _issue_decision(site)


def _issue_decision(site: Dict[str, Any]) -> str:
    """需要签发时走哪条路：绑定工作流就走审批闸门，否则直接签发。"""
    return "gate" if str(site.get("workflow_id") or "").strip() else "due"


async def _step_gate(ctx: Context) -> str:
    """审批闸门：创建（或复用）一条待审批的工作流实例，本轮不签发。

    只拦签发、不拦部署：部署可逆且幂等，没必要让人再点一次。
    """
    from . import certworkflow_gate

    site = ctx.site
    run = await certworkflow_gate.ensure_gate(site)
    if run:
        site["approval_pending"] = True
        site["gate_at"] = now_ts()
        detail = i18n.pick(
            "已创建工作流审批：" + str(run.get("title") or run.get("workflow_name") or ""),
            "Workflow approval created: "
            + str(run.get("title") or run.get("workflow_name") or ""),
        )
        await certflow.emit_log(
            i18n.pick(
                "证书需要签发，已提交工作流审批，批准后推进「申请证书」即会真实签发。",
                "Issuance requires approval; approve and advance the apply node to issue.",
            )
        )
        await certnotify.notify(
            site_owner(site),
            site,
            certnotify.EVENT_APPROVAL,
            i18n.pick(
                "证书签发待审批：" + str(site.get("domain") or ""),
                "Certificate issuance awaiting approval: " + str(site.get("domain") or ""),
            ),
            i18n.pick(
                "站点「" + str(site.get("name") or site.get("domain") or "")
                + "」需要签发证书，已按绑定的工作流发起审批。",
                "Site \""
                + str(site.get("name") or site.get("domain") or "")
                + "\" needs a certificate; an approval was created from the bound workflow.",
            ),
            key="approval:" + str(site.get("domain") or ""),
            ttl=0,
        )
    else:
        open_run = await certworkflow_gate.has_open(site)
        site["approval_pending"] = open_run
        if not open_run:
            # 上一条被驳回 / 取消 / 工作流被删：压一小时再重新发起，
            # 否则补跑作业每 5 分钟就会建一条新审批。
            site["next_attempt_at"] = now_ts() + 3600
            detail = i18n.pick(
                "审批未通过或工作流不可用，1 小时后再试（也可到站点上手动处理）",
                "Approval was rejected or the workflow is unavailable; retrying in 1h "
                "(or handle it manually on the site)",
            )
        else:
            # 已有审批：半小时后再看一次，别让补跑作业每 5 分钟记一轮「仍在等待」
            site["next_attempt_at"] = now_ts() + 1800
            detail = i18n.pick(
                "已有待处理的审批，等待处理",
                "An approval is already open; waiting",
            )
    ctx.set(
        "result",
        {"site": site.get("name"), "action": "gate", "detail": detail},
    )
    return detail


async def _step_decide(ctx: Context) -> str:
    decision = _decide(ctx)
    ctx.set("decision", decision)
    return decision


async def _step_guard(ctx: Context) -> str:
    """失败退避窗口内先不动手。

    没有这道闸，重试作业（5 分钟一轮）会变成"每 5 分钟打一次 CA"，既浪费
    调用配额，也让失败日志刷屏。窗口只拦"静默续期"，不影响手动操作。
    """
    site = ctx.site
    due = int(site.get("next_attempt_at") or 0)
    if due and due > now_ts() and not site.get("pending_cert_id"):
        ctx.set("hold", True)
        return i18n.pick("等待重试（", "Retry in ") + str(max(1, (due - now_ts()) // 60)) + i18n.pick(" 分钟后）", " min")
    return i18n.pick("可以执行", "Ready")


async def _step_issue(ctx: Context) -> None:
    site = ctx.site
    first_time = not site.get("cert_id")
    await apply_certificate(site, ctx.get("cfg"), renew=not first_time)
    left = ctx.get("left")
    kind = ca_kind(site)
    if first_time:
        detail = i18n.pick(
            "首次签发：" + provider_label(kind) + " 已受理，等待签出后自动部署",
            "First issuance: " + provider_label(kind) + " accepted; will deploy after issuance",
        )
    elif kind == "acme":
        detail = i18n.pick(
            "证书剩余 " + str(left) + " 天，已通过 ACME 重新签发",
            f"Certificate expires in {left} days; reissued through ACME",
        )
    else:
        detail = (
            provider_label(kind)
            + i18n.pick("：证书剩余 ", ": certificate expires in ")
            + str(left)
            + i18n.pick(" 天，已提交续期申请", " days; renewal request submitted")
        )
    ctx.set(
        "result",
        {
            "site": site.get("name"),
            "action": "issue" if first_time else "renew",
            "detail": detail,
        },
    )


async def _cleanup_old_cert(
    ctx: Context, site: Dict[str, Any], old_id: str, new_id: str
) -> None:
    """部署成功后删掉 CA 侧的旧证书。

    删除失败不算部署失败：新证书已经在用了，旧证书只是多占一个配额，
    记一条 cleanup 日志让人知道就行。
    """
    if not site.get("auto_delete_old") or not old_id or old_id == new_id:
        return
    provider = ctx.get("provider")
    if provider is None:
        return
    try:
        await provider.remove(old_id)
    except Exception as exc:  # noqa: BLE001 - 清理是尽力而为
        await record_log(
            site,
            "cleanup",
            "failed",
            i18n.pick("旧证书 " + old_id + " 删除失败：", f"Failed to delete old cert {old_id}: ")
            + str(exc),
        )
        return
    await record_log(
        site,
        "cleanup",
        "success",
        i18n.pick("已删除 CA 侧旧证书 " + old_id, f"Deleted the old certificate {old_id}"),
    )


async def _step_deploy(ctx: Context) -> None:
    site = ctx.site
    pending = str(site.get("pending_cert_id") or "")
    old_id = str(site.get("cert_id") or "")
    outcome = await deploy_site(site, ctx.get("cfg"), action="renew")
    ok = bool(outcome.get("ok"))
    detail = str(outcome.get("detail") or "")
    if ok:
        message = i18n.pick(
            "续期证书 " + pending + " 已签发并部署",
            f"Renewal certificate {pending} was issued and deployed",
        )
    else:
        message = (
            i18n.pick("续期证书 " + pending + " 部署失败：", f"Renewal certificate {pending} failed to deploy: ")
            + detail
        )
    await record_log(site, "renew", "success" if ok else "failed", message)
    owner = site_owner(site)
    if ok:
        site["attempt_count"] = 0
        site["next_attempt_at"] = 0
        await _cleanup_old_cert(ctx, site, old_id, pending)
        await certnotify.notify(
            owner,
            site,
            certnotify.EVENT_RENEWED,
            i18n.pick("证书已续期：" + str(site.get("domain") or ""), "Certificate renewed: " + str(site.get("domain") or "")),
            i18n.pick(
                "站点「" + str(site.get("name") or "") + "」已换上新证书并完成部署。",
                "Site \"" + str(site.get("name") or "") + "\" was renewed and deployed.",
            ),
        )
    # 部署失败的通知由 deploy_site 统一发出（手动与自动同一条路径），这里不再重复
    ctx.set(
        "result",
        {"site": site.get("name"), "action": "deploy", "detail": outcome.get("detail")},
    )


async def _step_drop(ctx: Context) -> None:
    """CA 侧申请失败：清掉 pending，排一次退避重试，并告警。"""
    site = ctx.site
    status = int(site.get("cert_status") or 0)
    site["pending_cert_id"] = ""
    site["wait_started_at"] = 0
    site["last_error"] = i18n.pick(
        "续期证书申请失败：" + status_text(status),
        f"Renewal request failed: {i18n.tr(status_text(status))}",
    )
    attempts = int(site.get("attempt_count") or 0) + 1
    site["attempt_count"] = attempts
    if attempts >= len(BACKOFF_STEPS):
        # 连续失败到上限就停手，避免把配额和日志都刷光；等人为介入
        site["next_attempt_at"] = 0
        site["last_error"] += i18n.pick(
            "（已连续失败 " + str(attempts) + " 次，暂停自动重试）",
            f" ({attempts} failures in a row; auto-retry paused)",
        )
    else:
        site["next_attempt_at"] = now_ts() + backoff_after(attempts)
    await record_log(site, "renew", "failed", site["last_error"])
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_RENEW_FAILED,
        i18n.pick("证书续期失败：" + str(site.get("domain") or ""), "Certificate renewal failed: " + str(site.get("domain") or "")),
        site["last_error"],
        # 到达退避上限后自动重试已停手：这一条必须绕过冷却再喊一次，否则
        # 12 小时冷却会把「已经不会再有人重试了」这件事一起吞掉
        escalate=attempts >= len(BACKOFF_STEPS),
    )
    ctx.set("result", {"site": site.get("name"), "action": "renew", "detail": site["last_error"]})


async def _step_notice(ctx: Context) -> None:
    """到期但没开自动续期：记提示，并且真的发一次提醒。"""
    site = ctx.site
    left = ctx.get("left")
    site["last_error"] = i18n.pick(
        "证书剩余 " + str(left) + " 天，未开启自动续期",
        f"Certificate expires in {left} days; auto-renew is off",
    )
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_EXPIRING,
        i18n.pick("证书即将到期：" + str(site.get("domain") or ""), "Certificate expiring: " + str(site.get("domain") or "")),
        i18n.pick(
            "站点「" + str(site.get("name") or "") + "」的证书剩余 " + str(left) + " 天，且未开启自动续期。",
            "Site \"" + str(site.get("name") or "") + "\" expires in " + str(left) + " days and auto-renew is off.",
        ),
    )
    ctx.set("result", {"site": site.get("name"), "action": "notice", "detail": site["last_error"]})


#: 多级到期预警：剩余天数落入哪一档就按那一档发一次。按「从紧急到宽松」匹配，
#: 因此证书一路逼近到期时会依次触发 30 → 14 → 7 → 3 天各一次，而不是只在 7 天响。
EXPIRY_STAGES = (30, 14, 7, 3)


async def _step_warn(ctx: Context) -> str:
    """到期前按 30/14/7/3 天分级提醒（每档独立冷却），兜住"续期一直没成功"。"""
    site = ctx.site
    left = ctx.get("left")
    if left is None:
        return ""
    days = int(left)
    stage = next((d for d in EXPIRY_STAGES if days <= d), None)
    if stage is None:
        return ""
    await certnotify.notify(
        site_owner(site),
        site,
        certnotify.EVENT_EXPIRING,
        i18n.pick(
            "证书即将到期（" + str(stage) + " 天档）：" + str(site.get("domain") or ""),
            "Certificate expiring (" + str(stage) + "-day mark): " + str(site.get("domain") or ""),
        ),
        i18n.pick(
            "站点「" + str(site.get("name") or "") + "」的证书剩余 " + str(left) + " 天。",
            "Site \"" + str(site.get("name") or "") + "\" expires in " + str(left) + " days.",
        ),
        # 每档一个冷却键：发过 30 天档不影响 14 天档再发
        key="expiring_" + str(stage),
    )
    return (
        i18n.pick("剩余 ", "")
        + str(left)
        + i18n.pick(" 天（" + str(stage) + " 天档）", " days left (" + str(stage) + "-day mark)")
    )


def _only(decision: str) -> Any:
    """只有被 decide 选中时才执行该步骤。"""
    return lambda ctx: ctx.get("decision") == decision


def _has_cert(ctx: Context) -> bool:
    """这个站点要不要进自动化流水线。

    有证书 / 待签发证书的站点当然要（续期、同步、部署）；**新建但还没有证书**
    的站点同样要 —— 否则「新建站点」永远进不来，「建站即签发」就无从谈起。
    托管证书（upload）没有可签发的东西，没证书时仍然不进来。
    """
    site = ctx.site
    if not site.get("enabled", True):
        return False
    if site.get("pending_cert_id") or site.get("cert_id"):
        return True
    return ca_kind(site) != "upload" and bool(site.get("auto_renew", True))


_RENEW_PIPELINE = Pipeline(
    "cert-renew",
    [
        Step("guard", _step_guard, when=_has_cert, detail=lambda ctx, value: value),
        Step(
            "prepare",
            _step_prepare,
            when=lambda ctx: _has_cert(ctx) and not ctx.get("hold"),
            detail=lambda ctx, value: value,
        ),
        # 分级同步：没到期的站点本轮可以跳过 CA 查询，decide 用上次的到期时间判定
        Step(
            "sync",
            _step_sync,
            when=lambda ctx: ctx.get("configured", False)
            and ctx.get("sync_due", True),
        ),
        Step(
            "decide",
            _step_decide,
            when=lambda ctx: ctx.get("prepared", False),
            detail=lambda ctx, value: i18n.pick("决策：", "Decision: ") + str(value),
        ),
        Step(
            "warn",
            _step_warn,
            when=lambda ctx: ctx.get("decision") in ("due", "notice")
            and ctx.site.get("notify_expiring", True),
        ),
        # 审批闸门：绑定了工作流的站点先把签发挂起，等人工批准
        Step("gate", _step_gate, when=_only("gate")),
        Step("issue", _step_issue, when=_only("due")),
        Step(
            "deploy",
            _step_deploy,
            # 关掉自动部署时只签发、不写目标，等人工确认后再点「立即部署」
            when=lambda ctx: ctx.get("decision") == "deploy"
            and ctx.site.get("auto_deploy", True),
        ),
        Step("drop", _step_drop, when=_only("drop")),
        Step("notice", _step_notice, when=_only("notice")),
    ],
)


# ------------------------------------------------------------- 流水定义（新引擎）
#: 定义版本。节点组合或顺序一变就必须 +1：回滚是「切回上一版定义」，
#: 靠覆盖同一个版本号会让历史运行动态地换了含义。
RENEW_FLOW_VERSION = 2


def _same_detail(ctx: Any, value: Any) -> str:
    """旧 Pipeline 里 ``detail=lambda ctx, value: value`` 的等价物。"""
    return str(value)


def _silent_detail(ctx: Any, value: Any) -> str:
    """旧 Pipeline 没配 ``detail`` 的步骤。

    ``warn`` 有返回值但旧实现同样不展示，所以这里是"显式压成空串"，而不是
    依赖默认推断 —— 两种引擎写同一个 ``last_run``，detail 差一个字都算回归。
    """
    return ""


def _decision_detail(ctx: Any, value: Any) -> str:
    return i18n.pick("决策：", "Decision: ") + str(value)


def _register_renew_nodes() -> None:
    """把续期动作登记成节点类型。

    登记的就是现成的 ``_step_*`` 函数：它们只依赖 ``ctx.site`` / ``ctx.get`` /
    ``ctx.set``，而 ``certflow.RunContext`` 提供了同样三个接口，所以新旧两个
    调度器能共用同一份实现 —— 这是「迁移期两条路径结果等价」的前提。

    用 ``replace`` 而不是 ``register``：模块被 reload（开发热重载、测试重复导入）
    时不该因为类型已存在而炸掉。
    """
    specs = (
        ("guard", _step_guard, ()),
        ("prepare", _step_prepare, ()),
        ("sync", _step_sync, ()),
        ("decide", _step_decide, ()),
        ("warn", _step_warn, ()),
        # 审批闸门：只创建工作流审批实例，不产出证书
        ("gate", _step_gate, ()),
        # 签发节点是唯一真正产出证书正文的地方，显式声明产物类别，
        # 后续「多目标分发」节点就能按 kind 找上游，而不是靠节点顺序猜。
        ("issue", _step_issue, ("cert", "key")),
        ("deploy", _step_deploy, ("deploy",)),
        ("drop", _step_drop, ()),
        ("notice", _step_notice, ()),
    )
    for type_name, handler, produces in specs:
        certflow.REGISTRY.replace(
            certflow.NodeSpec(
                type=type_name,
                handler=handler,
                produces=produces,
                description=str(getattr(handler, "__doc__", "") or "").strip().split("\n")[0],
            )
        )


_register_renew_nodes()


#: 与 ``_RENEW_PIPELINE`` 等价的节点图。区别只在三处：
#:
#: * 顺序由 ``needs`` 算出（拓扑排序 + 原始顺序兜底），不再靠列表位置隐含；
#: * 依赖是**数据依赖**：``issue`` / ``deploy`` / ``drop`` / ``notice`` 都只依赖
#:   ``decide``，而不是「上一步」—— 它们本就互斥，串成链会让一个被跳过的分支
#:   连带跳过另一个；
#: * 每次运行可落库（``cert_flow_*``），站点上的 ``last_run`` 退化为投影。
RENEW_FLOW = certflow.Definition(
    name="cert-renew",
    version=RENEW_FLOW_VERSION,
    description="站点证书续期：退避闸 → 取配置 → 同步 → 判定 → 提醒 → 签发 → 部署",
    nodes=[
        certflow.Node(
            "guard", "guard", title="退避检查", when=_has_cert, detail=_same_detail
        ),
        certflow.Node(
            "prepare",
            "prepare",
            title="取签发配置",
            needs=("guard",),
            when=lambda ctx: _has_cert(ctx) and not ctx.get("hold"),
            detail=_same_detail,
        ),
        certflow.Node(
            "sync",
            "sync",
            title="同步 CA 侧状态",
            needs=("prepare",),
            when=lambda ctx: ctx.get("configured", False)
            and ctx.get("sync_due", True),
            detail=_silent_detail,
        ),
        certflow.Node(
            "decide",
            "decide",
            title="判定本次动作",
            needs=("prepare",),
            when=lambda ctx: ctx.get("prepared", False),
            detail=_decision_detail,
        ),
        certflow.Node(
            "warn",
            "warn",
            title="到期分级提醒",
            needs=("decide",),
            when=lambda ctx: ctx.get("decision") in ("due", "notice")
            and ctx.site.get("notify_expiring", True),
            detail=_silent_detail,
        ),
        certflow.Node(
            "gate",
            "gate",
            title="创建工作流审批",
            needs=("decide",),
            when=_only("gate"),
            detail=_silent_detail,
        ),
        certflow.Node(
            "issue",
            "issue",
            title="申请续期证书",
            needs=("decide",),
            when=_only("due"),
            detail=_silent_detail,
        ),
        certflow.Node(
            "deploy",
            "deploy",
            title="部署新证书",
            needs=("decide",),
            # 关掉自动部署时只签发、不写目标，等人工确认后再点「立即部署」
            when=lambda ctx: ctx.get("decision") == "deploy"
            and ctx.site.get("auto_deploy", True),
            detail=_silent_detail,
        ),
        certflow.Node(
            "drop",
            "drop",
            title="清理失败申请",
            needs=("decide",),
            when=_only("drop"),
            detail=_silent_detail,
        ),
        certflow.Node(
            "notice",
            "notice",
            title="托管证书到期提醒",
            needs=("decide",),
            when=_only("notice"),
            detail=_silent_detail,
        ),
    ],
)


def _as_legacy_result(flow: certflow.Run) -> RunResult:
    """把新引擎的运行结果改写成旧返回类型。

    上层（``_run_sites`` / 接口）按 ``RunResult`` 消费 ``status`` / ``value`` /
    ``exc`` / ``as_list()``。返回类型不换，「开不开新引擎」对上层的代码路径就
    完全没有差别，出问题也能一行配置切回去。
    """
    return RunResult(
        status=flow.status,
        steps=[
            StepResult(s.node_id, s.status, s.detail, s.ms, s.at)
            for s in flow.steps
            # 子步骤只给运行详情页看；旧返回值（last_run 的粒度）保持只有顶层步骤
            if not s.parent_id
        ],
        value=flow.value,
        error=flow.error,
        exc=flow.exc,
    )


async def renew_site(site: Dict[str, Any], trigger: str = "tick") -> RunResult:
    """跑一次单站点续期流水线，并把「最后运行结果」投影回站点。

    配置与客户端由 ``prepare`` 按站点归属现取（见该步骤的说明），调用方不必也
    不该传一份「全局」客户端进来。

    两条调度路径由 ``settings.certflow_enabled`` 决定，但**共用同一批步骤实现、
    同一个投影出口**：站点上的 ``last_run`` 结构因此不随开关变化，切换前后前端
    看到的字段完全一样。
    """
    if settings.certflow_enabled:
        # 运行 id 与步骤上下文由 Runner 自己维护，这里不用插手
        flow = await certflow.Runner().run(
            RENEW_FLOW,
            site,
            trigger=trigger,
            sink=certflow_store.SqlSink(site, settings.certflow_store_payload),
        )
    else:
        ctx = Context(site=site)
        # 旧调度器同样要带归因：先定好 run_id，用 step_scope 圈住执行范围、
        # on_step 逐步骤切换上下文。于是「关掉新引擎」时部署日志照样按步骤可查，
        # 只是没有 cert_flow_run 那张运行头（回滚语义不变：不写新表）。
        rid = certflow.new_run_id()
        with certflow.step_scope(rid):
            legacy = await _RENEW_PIPELINE.run(ctx, on_step=certflow.enter_step)
        flow = certflow.run_from_legacy(
            legacy,
            RENEW_FLOW.name,
            version=RENEW_FLOW.version,
            trigger=trigger,
            site_id=str(site.get("id") or ""),
            owner=site_owner(site),
            run_id=rid,
            state=ctx.data,
        )

    certflow.project_last_run(site, flow)
    # 「什么都没做」的一次检查（decision=none）不占运行历史：主作业 6 小时一轮，
    # 一天 4 条纯检查记录会把真正有动作的运行刷到翻页。站点上的 last_run 投影
    # 仍然更新，「最近一次巡检时间」不受影响。
    if (
        str(flow.state.get("decision") or "") == "none"
        and str(flow.status or "") == "ok"
    ):
        await certflow_store.drop_run(flow.id)
    # 取过配置或同步过的站点才落库；没证书的站点保持「不碰库」的旧行为
    if flow.state.get("prepared", False) or flow.state.get("synced", False):
        await update_site(site)
    return _as_legacy_result(flow)


async def _run_sites(
    sites: List[Dict[str, Any]], trigger: str = "tick"
) -> List[Dict[str, Any]]:
    """逐站点跑流水线；单站点失败登记退避后继续下一个。

    ``trigger`` 只进运行记录：同一张证书可能是「6 小时主作业」「5 分钟退避补跑」
    或人工触发，出问题时先看是哪条路径来的，比看时间戳更直接。
    """
    results: List[Dict[str, Any]] = []
    for site in sites:
        if not site.get("enabled"):
            continue
        run = await _renew_with_lease(site, trigger=trigger)
        if run.error == "busy":
            continue
        if run.exc is not None:
            # 接口抖动：记一笔就继续下一个站点，别让一个坏站点拖垮整轮；
            # 其它异常（代码 bug / 数据库）照旧往上抛，交给调度器记失败。
            if not isinstance(run.exc, TencentCloudError):
                raise run.exc
            site["last_error"] = str(run.exc)
            attempts = int(site.get("attempt_count") or 0) + 1
            site["attempt_count"] = attempts
            site["next_attempt_at"] = (
                0 if attempts >= len(BACKOFF_STEPS) else now_ts() + backoff_after(attempts)
            )
            await record_log(
                site, "sync", "failed",
                i18n.tr("腾讯云接口调用失败：") + str(run.exc),
            )
            await update_site(site)
            continue
        if run.value:
            results.append(run.value)
        # 定时/补跑触发的每一轮都进 audit_log（含「本轮无动作」）：
        # 只写 cert_deploy_log 的话，安全复盘时「凌晨那张证书是谁签的 / 为什么没签」
        # 在审计里查不到。
        value = run.value or {}
        await store.add_audit(
            username=site_owner(site) or "system",
            action="cert.auto_" + str(value.get("action") or "check"),
            target=str(site.get("domain") or ""),
            result="success" if run.status == "ok" else "failed",
            detail={
                "site_id": str(site.get("id") or ""),
                "site": str(site.get("name") or ""),
                "trigger": trigger,
                "detail": str(value.get("detail") or site.get("last_error") or "")[:800],
            },
            ip="scheduler",
        )
    return results


async def auto_issue(site_id: str, owner: Optional[str] = None) -> None:
    """建站即签发：在后台跑一轮流水线，把「新建站点」推进到已签发/已部署。

    不阻塞保存请求：失败了由 5 分钟补跑作业接手（``next_attempt_at`` 与
    「没有证书」的判定都会把它捞回来）。这里吞掉所有异常——建站已经成功，
    签发的事交给流水线自己的重试与通知。
    """
    try:
        site = await get_site(site_id, owner)
        if not site or not site.get("enabled", True):
            return
        if site.get("cert_id") or site.get("pending_cert_id"):
            return
        await renew_site(site, trigger="create")
    except Exception:  # noqa: BLE001 - 后台任务失败不该影响建站结果
        logger.warning("建站自动签发失败：%s", site_id, exc_info=True)


# ---------------------------------------------------- 单飞租约 / 待办队列
#: 租约时长。流水线单站点最长也就几分钟，10 分钟足够；进程崩溃后过期即被抢占。
LEASE_TTL = 600
#: 队列里同一站点连续失败的上限：到顶转 failed，等人看（并已发过通知）
JOB_MAX_ATTEMPTS = 4


def _lease_holder() -> str:
    """租约持有者标识：进程 + 随机串，日志里能看出是哪台/哪个 worker。"""
    return f"{socket.gethostname()[:32]}:{os.getpid()}:{secrets.token_hex(4)}"


async def acquire_lease(site_id: str, holder: str, ttl: int = LEASE_TTL) -> bool:
    """抢占站点执行租约；返回是否抢到（过期租约可直接抢占）。"""
    site_id = str(site_id or "")
    if not site_id:
        return True
    now = now_ts()
    try:
        async with database.connect() as db:
            await db.execute(
                "INSERT INTO cert_lease (site_id, holder, expires_at)"
                " VALUES (?, '', 0) ON DUPLICATE KEY UPDATE holder = holder",
                (site_id,),
            )
            cursor = await db.execute(
                "UPDATE cert_lease SET holder = ?, expires_at = ?"
                " WHERE site_id = ? AND (expires_at <= ? OR holder = ?)",
                (str(holder), now + max(30, int(ttl)), site_id, now, str(holder)),
            )
            await db.commit()
            return bool(cursor.rowcount)
    except Exception:  # noqa: BLE001 - 租约表不可用时退回「不串行」，不让整轮停摆
        logger.warning("抢占证书执行租约失败，本轮不做单飞约束：%s", site_id, exc_info=True)
        return True


async def release_lease(site_id: str, holder: str) -> None:
    """释放租约（只释放自己持有的那条）。"""
    if not site_id:
        return
    try:
        async with database.connect() as db:
            await db.execute(
                "UPDATE cert_lease SET holder = '', expires_at = 0"
                " WHERE site_id = ? AND holder = ?",
                (str(site_id), str(holder)),
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - 释放失败最多让下一个 worker 等 TTL
        logger.debug("释放证书执行租约失败：%s", site_id, exc_info=True)


async def enqueue_job(site_id: str, action: str = "tick", not_before: int = 0) -> bool:
    """把站点排进待办队列；同一站点已有排队任务时不重复建，只前移时间。"""
    site_id = str(site_id or "")
    if not site_id:
        return False
    now = now_ts()
    when = int(not_before or now)
    try:
        async with database.connect() as db:
            cursor = await db.execute(
                "SELECT id FROM cert_job WHERE site_id = ? AND state = 'queued' LIMIT 1",
                (site_id,),
            )
            row = await cursor.fetchone()
            if row:
                await db.execute(
                    "UPDATE cert_job SET not_before = ?, updated_at = ? WHERE id = ?",
                    (min(when, now), now, int(row["id"])),
                )
                await db.commit()
                return False
            await db.execute(
                "INSERT INTO cert_job (site_id, action, not_before, state, attempts,"
                " created_at, updated_at) VALUES (?, ?, ?, 'queued', 0, ?, ?)",
                (site_id, str(action or "tick"), when, now, now),
            )
            await db.commit()
        return True
    except Exception:  # noqa: BLE001 - 入队失败不影响当前动作，退避/扫描仍会兜底
        logger.warning("写入证书待办任务失败：%s/%s", site_id, action, exc_info=True)
        return False


async def queued_site_ids() -> set:
    """队列里还没跑完的站点 id（补跑作业据此让路，避免同一站点做两遍）。"""
    try:
        async with database.connect() as db:
            cursor = await db.execute(
                "SELECT DISTINCT site_id FROM cert_job WHERE state IN ('queued','running')"
            )
            rows = await cursor.fetchall()
        return {str(row["site_id"]) for row in rows}
    except Exception:  # noqa: BLE001 - 队列不可用时退回原来的扫表逻辑
        return set()


async def claim_job() -> Optional[Dict[str, Any]]:
    """认领一条到点任务（条件更新，多 worker 下只有一人抢到）。"""
    now = now_ts()
    async with database.connect() as db:
        cursor = await db.execute(
            "SELECT id, site_id, action, attempts FROM cert_job"
            " WHERE state = 'queued' AND not_before <= ? ORDER BY not_before, id LIMIT 1",
            (now,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        cursor = await db.execute(
            "UPDATE cert_job SET state = 'running', updated_at = ?"
            " WHERE id = ? AND state = 'queued'",
            (now, int(row["id"])),
        )
        await db.commit()
        if not cursor.rowcount:
            return None
    return dict(row)


async def finish_job(
    job: Dict[str, Any], ok: bool, error: str = "", retry_in: int = 0
) -> None:
    """收尾：成功置 done；失败按退避回队，连续失败到顶转 failed。"""
    job_id = int(job.get("id") or 0)
    attempts = int(job.get("attempts") or 0)
    now = now_ts()
    async with database.connect() as db:
        if ok:
            await db.execute(
                "UPDATE cert_job SET state = 'done', attempts = ?, last_error = '',"
                " updated_at = ? WHERE id = ?",
                (attempts, now, job_id),
            )
        else:
            attempts += 1
            if attempts >= JOB_MAX_ATTEMPTS:
                await db.execute(
                    "UPDATE cert_job SET state = 'failed', attempts = ?, last_error = ?,"
                    " updated_at = ? WHERE id = ?",
                    (attempts, str(error or "")[:1000], now, job_id),
                )
            else:
                await db.execute(
                    "UPDATE cert_job SET state = 'queued', attempts = ?, last_error = ?,"
                    " not_before = ?, updated_at = ? WHERE id = ?",
                    (
                        attempts,
                        str(error or "")[:1000],
                        now + max(60, int(retry_in or 60)),
                        now,
                        job_id,
                    ),
                )
        await db.commit()


async def _renew_with_lease(site: Dict[str, Any], trigger: str) -> RunResult:
    """带租约跑一轮流水线：抢不到就跳过（另一个 worker 正在处理同一站点）。"""
    site_id = str(site.get("id") or "")
    if not site_id:
        return await renew_site(site, trigger=trigger)
    holder = _lease_holder()
    if not await acquire_lease(site_id, holder):
        logger.info("站点 %s 正由其它 worker 处理，本轮跳过", site.get("domain"))
        return RunResult(status="ok", steps=[], value=None, error="busy", exc=None)
    try:
        return await renew_site(site, trigger=trigger)
    finally:
        await release_lease(site_id, holder)


async def job_tick(limit: int = 5) -> List[Dict[str, Any]]:
    """待办队列消费者：每次最多处理 N 条，失败按退避回队。"""
    results: List[Dict[str, Any]] = []
    for _ in range(max(1, int(limit))):
        job = await claim_job()
        if job is None:
            break
        site = await get_site(str(job.get("site_id") or ""))
        if site is None:
            await finish_job(job, True)
            continue
        try:
            run = await _renew_with_lease(site, "job")
            if run.error == "busy":
                await finish_job(job, False, "busy", retry_in=60)
                continue
            ok = run.status == "ok" and not str(site.get("last_error") or "")
            await finish_job(
                job,
                ok,
                str(site.get("last_error") or "")[:400],
                retry_in=backoff_after(int(job.get("attempts") or 0) + 1),
            )
            results.append(
                {"site": site.get("domain"), "action": job.get("action"), "ok": ok}
            )
        except Exception as exc:  # noqa: BLE001 - 单条任务失败不影响其它任务
            await finish_job(
                job,
                False,
                str(exc)[:400],
                retry_in=backoff_after(int(job.get("attempts") or 0) + 1),
            )
    return results


async def renew_tick() -> List[Dict[str, Any]]:
    """定时任务：逐站点跑续期流水线（配置 → 同步 → 判定 → 申请/部署 → 落库）。"""
    if _TICK_LOCK.locked():
        logger.info("续期流水线仍在执行，本轮跳过")
        return []
    async with _TICK_LOCK:
        sites = await load_sites()
        if not sites:
            return []
        return await _run_sites(sites)


async def retry_tick() -> List[Dict[str, Any]]:
    """补跑作业：只处理退避到点（``next_attempt_at`` 已到期）的站点。

    6 小时一轮的主作业覆盖不到 10 分钟 / 30 分钟这类短退避，所以单独起一个
    5 分钟的轻量作业。每轮最多 3 个站点，避免一条坏链路把 5 分钟窗口占满。
    """
    if _TICK_LOCK.locked():
        # 主作业正在跑：它本次会重新判定每个站点，补跑没有额外价值
        logger.info("续期流水线仍在执行，退避补跑本轮跳过")
        return []
    async with _TICK_LOCK:
        now = now_ts()
        sites = await load_sites()
        queued = await queued_site_ids()
        due = []
        for site in sites:
            if not site.get("enabled"):
                continue
            at = int(site.get("next_attempt_at") or 0)
            if at:
                # 有排期就完全按排期走：窗口内的一律等主作业，不因为「没证书」插队
                if at <= now:
                    due.append(site)
                continue
            # 新建站点（没有证书、也没有待签发）没有排期：交给队列消费；
            # 队列不可用（未建表等）时才退回扫表，避免同一站点做两遍。
            if (
                not site.get("cert_id")
                and not site.get("pending_cert_id")
                and site.get("auto_renew", True)
                and ca_kind(site) != "upload"
                and str(site.get("id") or "") not in queued
            ):
                due.append(site)
        if not due:
            return []
        return await _run_sites(due[:3], trigger="retry")


async def sync_all(owner: Optional[str] = None) -> List[Dict[str, Any]]:
    """手动同步站点的证书状态（``owner=None`` 表示管理员同步全部）。

    按「归属 + 厂商」分组：同一家厂商的密钥只读一次，不同厂商的站点互不影响；
    某一家没配密钥时只跳过它，不让整批同步失败。
    """
    sites = [
        site
        for site in visible_sites(await load_sites(), owner)
        if (site.get("cert_id") or site.get("pending_cert_id"))
        # ACME / 托管证书没有远端状态，混进来只会让整批同步无谓失败
        and ca_kind(site) not in ("acme", "upload")
    ]
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for site in sites:
        groups.setdefault((site_owner(site), ca_kind(site)), []).append(site)
    for (owner_name, kind), group_sites in groups.items():
        provider = build_provider(kind, await load_provider(kind, owner_name))
        if not provider.configured:
            raise CertError(
                i18n.tr("请先配置") + provider_label(kind) + i18n.tr("的 API 密钥")
            )
        for site in group_sites:
            await sync_site_cert(site, provider)
            await update_site(site)
    # 重新读一遍：上面的 site 是副本，读回来才是刚写库的最新状态
    return visible_sites(await load_sites(), owner)


async def list_remote_certificates(
    kind: str = "tencent",
    owner: str = "",
    search: str = "",
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """列出某家厂商账号下的证书，供页面绑定选择。"""
    kind = str(kind or "tencent").strip().lower()
    provider = build_provider(kind, await load_provider(kind, owner))
    if not provider.configured:
        raise CertError(i18n.tr("请先配置") + provider_label(kind) + i18n.tr("的 API 密钥"))
    try:
        items = await provider.list_certs(search=search, limit=limit)
    except ProviderError as exc:
        raise CertError(str(exc)) from exc
    result: List[Dict[str, Any]] = []
    for info in items:
        item = info.as_dict()
        item["domain"] = info.domains[0] if info.domains else ""
        item["domains"] = list(info.domains)
        item["status_text"] = i18n.tr(info.status_text)
        item["provider"] = kind
        item["provider_label"] = provider_label(kind)
        result.append(item)
    return result


async def _test_acme(owner: str) -> Dict[str, Any]:
    """验证 ACME 配置：CA 目录 / 账号注册（含 EAB）+ DNS 凭据能否定位托管域。

    全程**只读**：不签发、不下单、不写 TXT 记录。目的是把「配置类错误」提前
    到设置页 —— 目录拼错、邮箱格式、EAB kid/hmac、DNS 密钥失效、域名不在
    该账号下，这些问题以前都要等点了「申请」、等 DNS 传播完才暴露。

    返回的 ``detail`` 是一段人话（CA / DNS 两段），前端直接展示。
    """
    cfg = await load_acme(owner)
    email = str(cfg.get("email") or "").strip()
    if not email:
        raise CertError(
            i18n.pick("请先填写 ACME 账号邮箱", "Enter the ACME account email first")
        )
    directory = str(cfg.get("directory") or acme_mod.DIRECTORY_LETSENCRYPT)
    notes: List[str] = []

    # 1) CA 侧：读目录 + 注册/复用账号。account_key 复用已保存的那把，
    #    不会每次点「验证」都在 CA 上新建账号（Let's Encrypt 对 newAccount
    #    也有限流）。
    client = acme_mod.AcmeClient(
        directory,
        email=email,
        account_key_pem=str(cfg.get("account_key") or ""),
        eab_kid=str(cfg.get("eab_kid") or ""),
        eab_hmac_key=str(cfg.get("eab_hmac_key") or ""),
    )
    try:
        async with client:
            await client.ensure_account()
        if not cfg.get("account_key"):
            # 首次验证就把账号密钥落库：否则每次点「验证」都会在 CA 上新建一个
            # 账号（Let's Encrypt 对 newAccount 也限流）。与签发流程同一套做法。
            await save_acme({**cfg, "account_key": client.account_key.pem}, owner)
    except acme_mod.AcmeError as exc:
        raise CertError(
            i18n.pick("ACME 账号验证失败：", "ACME account check failed: ") + str(exc)
        ) from exc
    notes.append(i18n.pick("CA 连接正常（账号可用）", "CA reachable (account ready)"))

    # 2) DNS 侧：用该用户的 ACME 站点域名做一次托管域探测
    kind = str(cfg.get("dns_provider") or "").lower()
    if not kind:
        notes.append(
            i18n.pick(
                "未选择 DNS 服务商（仅 HTTP-01 可用）",
                "No DNS provider selected (HTTP-01 only)",
            )
        )
        return {"total": 0, "detail": "；".join(notes)}

    block = cfg.get(kind) if isinstance(cfg.get(kind), dict) else {}
    provider = dnsproviders.build_provider(kind, block)
    domains = [
        str(site.get("domain") or "")
        for site in await load_sites()
        if site_owner(site) == str(owner or "")
        and ca_kind(site) == "acme"
        and site.get("domain")
    ]
    if not domains:
        notes.append(
            i18n.pick(
                "DNS 凭据已填写（还没有 ACME 站点可校验域名）",
                "DNS credentials set (no ACME site yet to check a domain)",
            )
        )
        return {"total": 0, "detail": "；".join(notes)}

    challenge = "_acme-challenge." + domains[0]
    try:
        zone = await provider.check_domain(challenge)
    except dnsproviders.DnsError as exc:
        text = str(exc)
        low = text.lower()
        # 把「服务商原话」翻译成「该去改哪里」：这两类失败的处置完全不同，
        # 只回一句 "The SecretId is not found" / "域名不正确" 用户还得再猜。
        if "secretid" in low or "authfailure" in low or "signature" in low:
            hint = i18n.pick(
                "请检查 SecretId / SecretKey 是否有效、是否具备该 DNS 的权限",
                "Check that the SecretId/SecretKey are valid and allowed to manage this DNS",
            )
        elif "域名" in text or "domain" in low:
            hint = i18n.pick(
                "请确认 " + domains[0] + " 已托管在该 DNS 账号下",
                "Confirm that " + domains[0] + " is hosted in this DNS account",
            )
        else:
            hint = ""
        raise CertError(
            i18n.pick("DNS 凭据验证失败：", "DNS credential check failed: ")
            + text
            + (i18n.pick("（", " (") + hint + i18n.pick("）", ")") if hint else "")
        ) from exc
    notes.append(
        i18n.pick(
            "DNS 凭据可用（"
            + domains[0]
            + " 托管在 "
            + (zone or "未知域")
            + "）",
            "DNS credentials work ("
            + domains[0]
            + " is hosted on "
            + (zone or "unknown zone")
            + ")",
        )
    )
    return {"total": 0, "detail": "；".join(notes)}


#: 渠道自检结果的存储前缀：每用户一份，按 kind 存
#: ``{"ok": bool, "detail": str, "at": ts}``。
#:
#: 以前自检结果只存在页面 state 里，刷新就退回「未自检」——用户明明刚验过，
#: 下次进来又不知道能不能用。落库之后「上次自检 5 分钟前 / 自检失败：原因」
#: 才会一直留在卡片上。
PROVIDER_TEST_KEY = "cert_provider_test:"


def provider_test_key(owner: str) -> str:
    return PROVIDER_TEST_KEY + str(owner or "")


async def load_provider_tests(owner: str) -> Dict[str, Dict[str, Any]]:
    raw = await store.get_setting(provider_test_key(owner))
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def record_provider_test(owner: str, kind: str, result: Dict[str, Any]) -> None:
    """记住一次自检结论（成功或失败）。失败只记日志，不影响本次返回。"""
    kind = str(kind or "").strip().lower()
    if not kind:
        return
    try:
        data = await load_provider_tests(owner)
        data[kind] = {
            "ok": bool(result.get("ok")),
            "detail": str(result.get("detail") or "")[:500],
            "at": int(result.get("at") or now_ts()),
        }
        await store.set_setting(
            provider_test_key(owner), json.dumps(data, ensure_ascii=False)
        )
    except Exception:  # noqa: BLE001 - 自检已完成，记不住不影响结果
        logger.warning("记录渠道自检结果失败（%s）", kind, exc_info=True)


async def test_connection(kind: str = "tencent", owner: str = "") -> Dict[str, Any]:
    """验证该用户在指定厂商上的密钥是否可用（顺带返回账号下的证书数量）。"""
    kind = str(kind or "tencent").strip().lower()
    if kind == "acme":
        return await _test_acme(owner)
    provider = build_provider(kind, await load_provider(kind, owner))
    if not provider.configured:
        raise CertError(
            i18n.tr("请先填写") + provider_label(kind) + i18n.tr("的 API 密钥")
        )
    try:
        result = await provider.test()
    except ProviderError as exc:
        raise CertError(str(exc)) from exc
    total = int(result.get("total") or 0)
    return {
        "total": total,
        "detail": i18n.pick(
            "连接成功，账号下共有 " + str(total) + " 张证书",
            f"Connected; this account has {total} certificate(s)",
        ),
    }


# ---------------------------------------------------------------- 证书清单
def _cert_covered_by(info: Any, site: Dict[str, Any]) -> List[str]:
    """证书覆盖不到的站点域名（返回空列表表示可以绑）。"""
    missing: List[str] = []
    for name in site_domains(site):
        if not _cert_covers(list(info.domains), name):
            missing.append(name)
    return missing


def _inventory_from_sites(sites: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """从站点派生证书清单（纯计算，不落库）。"""
    # key 里带上归属者：不同用户的证书 ID 来自各自账号，理论上可能撞号
    groups: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for site in sites:
        cert_id = str(site.get("cert_id") or site.get("pending_cert_id") or "")
        if not cert_id:
            continue
        kind = ca_kind(site)
        item = groups.setdefault(
            (site_owner(site), kind, cert_id),
            {
                "provider": kind,
                "provider_label": provider_label(kind),
                "username": site_owner(site),
                "cert_id": cert_id,
                "domains": [],
                "status": int(site.get("cert_status") or 0),
                "status_text": status_text(int(site.get("cert_status") or 0)),
                "expire_at": int(site.get("expire_at") or 0),
                "days_left": days_left(site),
                "pending": not bool(site.get("cert_id")),
                "sites": [],
            },
        )
        for name in site_domains(site):
            if name not in item["domains"]:
                item["domains"].append(name)
        item["sites"].append(
            {
                "id": str(site.get("id") or ""),
                "name": str(site.get("name") or ""),
                "domain": str(site.get("domain") or ""),
                "username": site_owner(site),
            }
        )
        # 同一张证书被多个站点使用时，取最保守的到期/状态信息
        if int(site.get("expire_at") or 0) and (
            not item["expire_at"] or int(site["expire_at"]) < item["expire_at"]
        ):
            item["expire_at"] = int(site["expire_at"])
            item["days_left"] = days_left(site)
    items = sorted(
        groups.values(),
        key=lambda item: (item["days_left"] if item["days_left"] is not None else 9999),
    )
    for item in items:
        item["site_count"] = len(item["sites"])
        item["status_text"] = i18n.tr(item["status_text"])
    return items


#: 快照重建是「全表删 + 全量插」，并发请求交错会让表内容错乱；串行化即可
_INVENTORY_LOCK = asyncio.Lock()


async def _rebuild_inventory_table(items: List[Dict[str, Any]]) -> None:
    """把当前派生出的证书清单物化到 ``cert_inventory``（全量重建，幂等）。

    物化失败只记 warning，不影响清单接口：实时数据仍然从站点派生返回，快照表
    缺的只是统计/日历那部分。
    """
    try:
        async with _INVENTORY_LOCK:
            async with database.connect() as db:
                await db.execute("DELETE FROM cert_inventory")
                if items:
                    await db.executemany(
                        "INSERT INTO cert_inventory"
                        " (username, cert_id, provider, domains, status, expire_at,"
                        "  days_left, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        [
                            (
                                str(item.get("username") or ""),
                                str(item.get("cert_id") or ""),
                                str(item.get("provider") or ""),
                                ",".join(str(d) for d in item.get("domains") or []),
                                int(item.get("status") or 0),
                                int(item.get("expire_at") or 0),
                                int(item["days_left"])
                                if item.get("days_left") is not None
                                else None,
                                now_ts(),
                            )
                            for item in items
                        ],
                    )
                await db.commit()
    except Exception:  # noqa: BLE001 - 物化是增强能力，失败不该阻断清单
        logger.warning("刷新证书库存快照表失败", exc_info=True)


async def inventory(owner: "ownership.Scope" = None) -> List[Dict[str, Any]]:
    """站点证书清单：按「厂商 + 证书 ID」聚合，一张证书绑了几个站点一目了然。

    站点是唯一事实来源：这里先全量派生，再把结果物化到 ``cert_inventory``
    快照表供统计/日历使用；``owner`` 只影响返回结果的可见范围，支持
    ``None`` / 单个用户名 / 用户名集合（``ownership.sees`` 统一判定）。
    """
    items = _inventory_from_sites(visible_sites(await load_sites(), None))
    await _rebuild_inventory_table(items)
    if owner is None:
        return items
    return [item for item in items if ownership.sees(owner, item.get("username"))]


def _expiry_bucket(days: Optional[int]) -> str:
    if days is None:
        return "unknown"
    if days < 0:
        return "expired"
    if days <= 7:
        return "d7"
    if days <= 30:
        return "d30"
    if days <= 90:
        return "d90"
    return "d90plus"


def inventory_stats_from_items(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从清单结果计算到期分布与渠道/状态统计（纯函数，便于复用同一份清单）。"""
    buckets = {"expired": 0, "d7": 0, "d30": 0, "d90": 0, "d90plus": 0, "unknown": 0}
    by_ca: Dict[str, int] = {}
    by_status: Dict[int, int] = {}
    for item in items:
        buckets[_expiry_bucket(item.get("days_left"))] += 1
        provider = str(item.get("provider") or "")
        by_ca[provider] = by_ca.get(provider, 0) + 1
        status = int(item.get("status") or 0)
        by_status[status] = by_status.get(status, 0) + 1
    return {
        "total": len(items),
        "buckets": buckets,
        "by_ca": [
            {"provider": key, "label": provider_label(key), "count": value}
            for key, value in sorted(by_ca.items(), key=lambda pair: -pair[1])
        ],
        "by_status": [
            {"status": key, "text": status_text(key), "count": value}
            for key, value in sorted(by_status.items())
        ],
    }


async def inventory_stats(owner: "ownership.Scope" = None) -> Dict[str, Any]:
    """证书到期分布与渠道/状态统计，供页面的统计卡与到期日历使用。"""
    return inventory_stats_from_items(await inventory(owner))


async def bind_to_sites(
    kind: str,
    cert_id: str,
    site_ids: List[str],
    owner: str = "",
) -> Dict[str, Any]:
    """把一张已有证书一次性绑到多个站点上（多站点多证书绑定的入口）。

    只处理归属者自己的站点；证书覆盖不到某个站点的域名时跳过并给出原因，
    不会因为一个不匹配的站点让整批失败。
    """
    kind = str(kind or "").strip().lower()
    cert_id = str(cert_id or "").strip()
    if not is_cloud_provider(kind):
        raise CertError(i18n.tr("不支持的证书签发厂商：") + kind)
    if not cert_id:
        raise CertError(i18n.tr("请填写证书 ID"))
    wanted = {str(item) for item in site_ids or [] if str(item)}
    if not wanted:
        raise CertError(i18n.tr("请选择要绑定的站点"))
    provider = build_provider(kind, await load_provider(kind, owner))
    if not provider.configured:
        raise CertError(i18n.tr("请先配置") + provider_label(kind) + i18n.tr("的 API 密钥"))
    try:
        info = await provider.describe(cert_id)
    except ProviderError as exc:
        raise CertError(str(exc)) from exc
    if not info:
        raise CertError(
            i18n.pick(
                "证书 " + cert_id + " 不存在或不属于当前账号",
                f"Certificate {cert_id} does not exist or belongs to another account",
            )
        )

    bound: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for site in await load_sites():
        if str(site.get("id") or "") not in wanted:
            continue
        if not ownership.sees(owner, site_owner(site)):
            continue
        missing = _cert_covered_by(info, site)
        if missing:
            skipped.append(
                {
                    "id": str(site.get("id") or ""),
                    "name": str(site.get("name") or ""),
                    "reason": i18n.pick(
                        "证书不包含域名：" + "、".join(missing),
                        "Certificate does not cover: " + ", ".join(missing),
                    ),
                }
            )
            continue
        site["ca"] = kind
        site["cert_id"] = cert_id
        site["pending_cert_id"] = ""
        _apply_cert_meta(site, info)
        site["last_error"] = ""
        await record_log(
            site,
            "bind",
            "success",
            i18n.pick(
                "已绑定" + provider_label(kind) + "证书 " + cert_id + "（多站点绑定）",
                f"Bound the {provider_label(kind)} certificate {cert_id} (multi-site binding)",
            ),
        )
        await update_site(site)
        bound.append({"id": site.get("id"), "name": site.get("name")})
    if not bound and skipped:
        raise CertError(skipped[0]["reason"])
    return {
        "bound": len(bound),
        "sites": bound,
        "skipped": skipped,
        "detail": i18n.pick(
            "已绑定 " + str(len(bound)) + " 个站点",
            f"Bound to {len(bound)} site(s)",
        ),
    }
