"""监控告警：阈值检测 + 飞书通知卡片。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote_plus, urlsplit

import httpx

from . import (
    alertcopy,
    alertmetrics,
    crypto,
    database,
    i18n,
    mailer,
    notifications,
    ownership,
    prefs,
    site,
    ssrfguard,
    store,
    tenantprefs,
)
from .pve import (
    all_connection_clients,
    get_client,
    parallel,
    requested_connection,
)
# 客户机 IP 的解析（Guest Agent / 容器网卡 / 静态配置）统一在 app.guestip，
# 这里只是把「只按 node+vmid 解析虚拟机 IP」那个入口再导出一份用
from .guestip import resolve_vm_ip

logger = logging.getLogger(__name__)

RULES_KEY = "alert_rules"
# 飞书通知配置按用户存：key = "alert_feishu:<username>"
FEISHU_KEY_PREFIX = "alert_feishu:"
# 升级前的全局配置（只有一份，没有归属）：管理员没保存过自己的配置时沿用，只读不写
LEGACY_FEISHU_KEY = "alert_feishu"
# 邮件通知的收件人同样按用户存：key = "alert_email:<username>"
# 注意与「全局的 SMTP 服务器配置」（mailer.MAIL_KEY）区分：服务器只有一台，
# 收件人是各人自己的。
ALERT_EMAIL_KEY_PREFIX = "alert_email:"
# 通用 Webhook 同样按用户存：key = "alert_webhook:<username>"
WEBHOOK_KEY_PREFIX = "alert_webhook:"

# 落库前需要加密的敏感字段。
SENSITIVE_KEYS = ("webhook", "secret", "sign_secret")

# ---------------------------------------------------------------- 通用 Webhook
#
# 为什么加一个「通用」通道而不是逐个接企业微信 / 钉钉 / Slack：
# 这些渠道的差异只在**请求体形状**上，鉴权与投递逻辑完全一样。与其为每家写一遍
# 发送代码与配置界面，不如让用户自己填请求体模板（内置几家常用的预设），
# 新增一家渠道不需要改代码。
#
# 签名是面板自己的约定（不是各家的原生签名）：``X-Panel-Signature: sha256=<hex>``，
# 计算方式为 ``HMAC-SHA256(secret, f"{timestamp}\n{body}")``。接收端照这个口径
# 校验即可确认请求确实来自本面板、且请求体没被篡改。
#
# 已知限制：钉钉开启「加签」后要求把 sign 放进 URL 查询参数（每请求重算），
# 那不是通用模板能表达的东西，需要在接收端关掉加签或自行中转。
DEFAULT_WEBHOOK: Dict[str, Any] = {
    "webhook": "",
    "secret": "",
    # 默认关闭：填了地址还要显式打开，避免试配置时就把告警泼到生产群里
    "enabled": False,
    "cooldown": 600,
    # 请求体模板（JSON 文本，支持 {{占位符}}）；留空用下面这份默认体
    "template": "",
    # 额外请求头（JSON 对象文本），用于渠道特有的鉴权头
    "headers": "",
    # 钉钉「加签」密钥：填了就按钉钉规则把 timestamp + sign 拼进 URL
    "sign_secret": "",
}

DEFAULT_WEBHOOK_TEMPLATE = (
    '{"source":"pvecenter","level":"{{level}}",'
    '"title":"{{title}}","text":"{{text}}","target":"{{target}}",'
    '"metric":"{{metric}}","value":"{{value}}","threshold":"{{threshold}}",'
    '"node":"{{node}}","time":"{{time}}"}'
)

# 一键填充的请求体模板。企业微信 / 钉钉 / Slack 都吃 JSON，只是字段名不同。
WEBHOOK_PRESETS: Dict[str, Dict[str, str]] = {
    "wecom": {
        "label": "企业微信机器人",
        "template": '{"msgtype":"markdown","markdown":{"content":"**{{title}}**\\n{{text}}\\n> {{time}}"}}',
        "headers": "",
    },
    "dingtalk": {
        "label": "钉钉机器人",
        "template": '{"msgtype":"markdown","markdown":{"title":"{{title}}","text":"### {{title}}\\n\\n{{text}}\\n\\n> {{time}}"}}',
        "headers": "",
    },
    "slack": {
        "label": "Slack Incoming Webhook",
        "template": '{"text":"*{{title}}*\\n{{text}}\\n> {{time}}"}',
        "headers": "",
    },
    "generic": {
        "label": "通用 JSON（自定义接收端）",
        "template": DEFAULT_WEBHOOK_TEMPLATE,
        "headers": "",
    },
}

# 模板里可用的占位符（前端把它列给用户，避免靠猜）
WEBHOOK_PLACEHOLDERS: List[str] = [
    "level",
    "title",
    "text",
    "target",
    "target_type",
    "metric",
    "value",
    "threshold",
    "node",
    "vmid",
    "status",
    "ip",
    "time",
]

# {{name}}：允许花括号内有空格，方便手写
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


class WebhookConfigError(ValueError):
    """通用 Webhook 配置不合法。"""


# --------------------------------------------------------------- 归属（分用户）
def feishu_key(owner: str) -> str:
    """飞书通知配置的存储 key：每个用户各自一份。"""
    return FEISHU_KEY_PREFIX + str(owner or "")


def owner_of(item: Dict[str, Any]) -> str:
    """条目的**创建人**（旧数据没有归属时为空串）。

    只回答「这条规则是谁配的」—— 规则的可见性与编辑权按它划分。它**不是**
    收件人判定的依据：告警发给谁、谁看得见，一律按目标资源**当前**的归属解析
    （见 :class:`RecipientBook`）。机器换了主人之后，旧规则不该继续把新主人的
    告警留在前任名下，也不该让前任继续持有「我正在告警」的状态。
    """
    return str((item or {}).get("username") or "").strip()


def alarm_key(owner: str, rule_id: Any, label: str) -> str:
    """告警状态的主键：同一对象在不同**收件人**下各自独立计数与冷却。"""
    return str(owner or "") + "|" + str(rule_id) + "|" + str(label)


def _owner_sql(column: str, owner: Any) -> Tuple[str, List[Any]]:
    """把可见范围翻译成 ``column IN (...)``；不限制时返回空条件。

    ``owner`` 三态（与 ``ownership.Scope`` 同一口径）：``None`` = 不限制、
    单个用户名（兼容老调用 / 写语义）、用户名集合（租户视角）。
    集合为空时返回恒假条件 —— 「什么都看不到」和「不限制」必须能区分开。
    """
    if owner is None:
        return "", []
    names = (
        [owner]
        if isinstance(owner, str)
        else [str(name) for name in owner if str(name)]
    )
    if not names:
        return "1 = 0", []
    marks = ", ".join("?" for _ in names)
    return f"{column} IN ({marks})", names


def visible_rules(
    rules: List[Dict[str, Any]], owner: Any
) -> List[Dict[str, Any]]:
    """按可见范围过滤规则：``owner=None``（管理员）表示全部。

    ``owner`` 可能是集合（租户 ``shared`` / 租户管理员）：同租户成员的规则互相
    可见。比较必须走 ``ownership.sees`` —— 集合永远不等于字符串。
    """
    if owner is None:
        return list(rules)
    return [rule for rule in rules if ownership.sees(owner, owner_of(rule))]


class RecipientBook:
    """「机器归谁，告警就找谁」。

    为什么不能照着规则归属投递
    --------------------------
    规则是**人**配的，告警说的是**机器**出事了。一条 ``target="*"`` 的规则通常由
    管理员配（他看得见全部机器），按规则归属发就等于把所有人机器的告警都堆进
    管理员一个人的通道；反过来，机器换了主人而规则没跟着改，告警还会继续发给
    前任主人。机器归属（:mod:`app.ownership`）才是「谁该去处理」的答案，它本来
    也是面板数据隔离的依据 —— 告警跟着归属走，机器主人在自己的告警页里才看得见
    这条告警。

    兜底：机器没有归属记录（面板之外创建的、对账时清掉的），或者归属记录指向一个
    **已经收不到告警的账号**（被删、被停用、待审批、已到期冻结）时，回落给配规则
    的人。宁可发给「不该收的人」，也不能让一条告警谁都不收到 —— 但这个兜底只对
    能看到全局机器的角色成立（见 :meth:`is_supervisor`）。

    **普通用户配的规则不走这条路**：他没有「别人的机器」可管，规则就该落到他自己
    名下（见 :meth:`is_supervisor`）。否则新建的普通账号配完规则，告警全被投到机器
    归属者那里，自己一条也收不到 —— 使用者的结论必然是「我给新账号配的规则不生效」。
    同理，无主机器也不进普通用户的规则范围（判定在 :func:`evaluate`）：机器不属于
    任何人，更不属于规则创建者；让 ``*`` 把它们捞进来，等于凭空多出一批「界面里
    看不见的机器」的告警。

    一轮巡检里同一个收件人会命中很多条规则，所以归属表与账号清单各读一次、
    之后都在内存里判断 —— 不按每台机器查库。
    """

    #: 能看到「全局机器」的角色：只有他们配的规则才按机器归属分散投递
    SUPERVISOR_ROLES = ("admin", "region_admin")

    def __init__(self) -> None:
        self._guests: Optional[Dict[str, str]] = None
        self._hosts: Optional[Dict[str, str]] = None
        self._users: Optional[set] = None
        self._roles: Optional[Dict[str, str]] = None
        self._reachable: Optional[set] = None
        self._supervisors: Dict[str, bool] = {}
        self._connection: Optional[str] = None
        # 账号表读取失败标记：失败时不能把每个规则主人都当成「账号已删除」，
        # 那条回落分支会把普通用户升级成「全局规则」的评估者（见 is_supervisor）。
        self._users_unavailable = False

    async def _guest_owners(self) -> Dict[str, str]:
        if self._guests is None:
            try:
                self._guests = await ownership.guest_owners_map()
            except Exception:  # noqa: BLE001 - 读不到归属就全按「没有归属」处理
                logger.warning(
                    "读取资源归属失败，本轮告警按规则归属投递", exc_info=True
                )
                self._guests = {}
        return self._guests

    async def _host_owners(self) -> Dict[str, str]:
        if self._hosts is None:
            try:
                self._hosts = await ownership.owners_map(ownership.KIND_SSH_HOST)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "读取受管主机归属失败，本轮告警按规则归属投递", exc_info=True
                )
                self._hosts = {}
        return self._hosts

    def _connection_id(self) -> str:
        """**兜底**的连接前缀（资源条目自己没带 connection_id 时才用）。

        巡检会给每条资源标注来源连接（见 :func:`_collect_resources`），归属必须按
        资源自己的连接去查：面板同时接多套 PVE 时，``<连接>:<节点>:<vmid>`` 里的
        连接是唯一能把「两套集群里都叫 pve 的 100 号机器」分开的东西。拿全局
        「当前连接」代替它，归属就会查到另一套集群上的同号机器 —— 告警发给别人。
        """
        if self._connection is None:
            try:
                self._connection = str(store.get_active_connection_id() or "")
            except Exception:  # noqa: BLE001
                self._connection = ""
        return self._connection

    async def _load_users(self) -> None:
        if self._users is not None:
            return
        try:
            users = await store.list_users()
        except Exception:  # noqa: BLE001
            users = []
            self._users_unavailable = True
            logger.warning(
                "读取账号表失败：本轮普通用户的规则按「只看自己名下」评估，"
                "不会以全局规则的身份评估别人的机器",
                exc_info=True,
            )
        self._users = {str(item.get("username") or "") for item in users}
        self._roles = {
            str(item.get("username") or ""): str(item.get("role") or "") for item in users
        }
        # 「还能收到告警」的账号：存在 ∧ 未停用 ∧ 审批通过 ∧ 未过期/未冻结。
        # 只看存在性是不够的 —— 一个被停用或已到期冻结的账号仍然在 users 表里，
        # 但它已经登不进面板，把告警发给它等于丢进黑洞（而且没人会发现）。
        now = time.time()
        reachable: set = set()
        for item in users:
            name = str(item.get("username") or "")
            if not name or not bool(item.get("enabled", True)):
                continue
            if str(item.get("status") or store.STATUS_ACTIVE) != store.STATUS_ACTIVE:
                continue
            try:
                expires_at = float(item.get("expires_at") or 0)
                frozen = float(item.get("expiry_frozen") or 0)
            except (TypeError, ValueError):
                expires_at, frozen = 0.0, 0.0
            if frozen or (expires_at and expires_at <= now):
                continue
            reachable.add(name)
        self._reachable = reachable

    async def _can_receive(self, username: str) -> bool:
        """这个人**现在**还能不能收到告警（账号存在且可用）。"""
        await self._load_users()
        return username in (self._reachable or set())

    async def is_supervisor(self, username: str) -> bool:
        """这个人配的规则要不要按「机器归属」投递（管理员 / 区域管理员：要）。

        普通用户看不到别人的机器，他配的规则只该影响自己：``*`` 只覆盖自己名下的
        机器，告警也只发给自己。返回 False 表示这条规则按规则归属投递。
        """
        name = str(username or "")
        if name not in self._supervisors:
            await self._load_users()
            role = (self._roles or {}).get(name)
            if role is None:
                if self._users_unavailable:
                    # 读不到账号表 ≠ 账号被删了。此时「按机器归属投递」会让一个
                    # 普通用户的 ``*`` 规则重新覆盖全平台机器，告警里出现别人的
                    # 虚拟机名（BUG-013 的成因之一）。失败方向必须是收紧：
                    # 只按规则归属投递给自己，宁可少报也不越权。
                    self._supervisors[name] = False
                else:
                    # 账号确实已不存在（规则的主人被删了）：保持旧口径 —— 按机器
                    # 归属投递，不能因为查不到角色就把这批规则改成「发给自己」
                    # 而没人收到。
                    self._supervisors[name] = True
            else:
                self._supervisors[name] = role in self.SUPERVISOR_ROLES
        return self._supervisors[name]

    async def guest_owner(self, res: Dict[str, Any]) -> str:
        """这台虚拟机 / 容器的归属者（没有归属时是空串，不做兜底）。

        连接前缀取**资源自己的** ``connection_id``（巡检会标注），只有拿不到时
        才回落到全局的当前连接 —— 否则多套 PVE 上同节点 + 同 VMID 的机器会互相
        顶替，告警投给错误的人。
        """
        if str(res.get("type") or "") not in ("qemu", "lxc"):
            return ""
        vmid = res.get("vmid")
        if vmid is None or not str(vmid):
            return ""
        connection_id = str(res.get("connection_id") or "") or self._connection_id()
        return ownership.vm_owner_from(
            await self._guest_owners(),
            str(res.get("node") or ""),
            vmid,
            connection_id,
        )

    async def recipient(self, fallback: str, machine_owner: Optional[str]) -> str:
        """合成收件人：机器归属者优先，不可用时回落给 ``fallback``（配规则的人）。

        「不可用」比「账号不存在」更宽：被停用、待审批、已到期冻结的账号同样收不到
        —— 它们登不进面板，告警发过去就是黑洞。这类账号的机器归属**不改**（那是不
        可逆的资源处置），只换投递对象，并在日志里留下原因。
        """
        owner = str(machine_owner or "").strip()
        if not owner or owner == fallback:
            return fallback
        if not await self._can_receive(owner):
            logger.info(
                "机器归属 %s 已不是可用账号（不存在 / 停用 / 未审批 / 已过期），"
                "告警回落到规则归属者",
                owner,
            )
            return fallback
        return owner

    async def guest_recipient(self, fallback: str, res: Dict[str, Any]) -> str:
        """一台虚拟机 / 容器的告警该找谁。

        ``res`` 是 ``/cluster/resources`` 的条目：只有 ``qemu`` / ``lxc`` 才有归属，
        宿主机（``node``）是集群基础设施、不属于任何人，直接回落。
        """
        if str(res.get("type") or "") not in ("qemu", "lxc"):
            return fallback
        vmid = res.get("vmid")
        if vmid is None or not str(vmid):
            return fallback
        return await self.recipient(fallback, await self.guest_owner(res))

    async def host_recipient(self, fallback: str, host_id: Any) -> str:
        """一台受管主机的告警该找谁。

        面板本机（``local``）没有归属可言 —— 它不是任何用户的机器，仍发给兜底
        收件人（策略里的接收人 / 第一个管理员）。
        """
        key = str(host_id or "")
        if not key or key == "local":
            return fallback
        owners = await self._host_owners()
        return await self.recipient(fallback, owners.get(key))


class ChannelCache:
    """一轮巡检内按收件人缓存通道配置、模板与级别路由，并按收件人的语言渲染。

    收件人从「一个」变成「按机器归属分散的多个」之后，语言不能再整轮钉一次
    （见 :func:`resolve_language`）：同一轮里 A 的中文告警和 B 的英文告警都要渲染
    对，所以每次取通道时顺手把语言钉到这个人身上。缓存是为了让「同一个人名下
    20 台机器」只读一次库。

    模板与级别路由也挂在这里：规则级覆盖需要它们做合并，而它们同样按**收件人**
    各有一份；如果每条规则各读一次库，一轮 50 条规则就是 150 次多余查询。
    """

    def __init__(self) -> None:
        self._items: Dict[str, Dict[str, Any]] = {}

    async def of(self, recipient: str) -> Dict[str, Any]:
        name = str(recipient or "")
        if name not in self._items:
            self._items[name] = {
                "feishu": await load_feishu(name),
                "email": await load_alert_email(name),
                "webhook": await load_webhook(name),
                "template": await load_alert_template(name),
                "routing": await load_severity_routing(name),
            }
        i18n.pin_language(await resolve_language(name))
        return self._items[name]


METRIC_LABELS = {key: spec.label for key, spec in alertmetrics.METRIC_SPECS.items()}

# 这些指标的「值」不是 0-100 的百分比，卡片与历史记录要换一种呈现方式
STATE_METRICS = set(alertmetrics.STATE_METRICS)

# 只在内部巡检状态里出现的指标：标签要能翻译，但不是用户可配的规则指标
# （它们没有阈值语义，出现在规则表里只会让评估分支走进百分比逻辑）
INTERNAL_METRICS = {key for key, spec in alertmetrics.METRIC_SPECS.items() if spec.internal}

# 判定「在线」的期望状态：节点是 online，虚拟机是 running
EXPECTED_STATUS = {"node": "online", "vm": "running"}

# 规则里的 target_type 与 /cluster/resources 返回的 type 并不一致：
# PVE 的条目用 "qemu" 表示虚拟机、"node" 表示宿主机，而面板面向的
# 虚拟机就是 QEMU 虚拟机（与「计算 → 虚拟机」页面一致）。
# storage / connection 两类对象不在资源清单的常规用法里：前者来自 storage
# 条目（按共享与否去重），后者由评估前按连接列表合成（见 connection_resources）。
RESOURCE_TYPES = {
    "vm": {"qemu"},
    "node": {"node"},
    "storage": {"storage"},
    "connection": {"connection"},
}

# 卡片头部配色：飞书模板色卡
CARD_TEMPLATES = {
    "critical": "red",
    "warning": "orange",
    "info": "blue",
    "success": "green",
}

# 卡片大标题里的产品名。各处的卡片标题都写成 "🔴 pvecenter 资源告警"
# 这种形式，发送前会被 :func:`_apply_title_brand` 统一换成用户配置的名字
# （见下面 DEFAULT_FEISHU 的 title 字段），所以这里是个**占位**而不是品牌。
DEFAULT_TITLE_BRAND = "pvecenter"
MAX_TITLE_BRAND = 32

DEFAULT_FEISHU: Dict[str, Any] = {
    "webhook": "",
    "secret": "",
    "enabled": True,
    "cooldown": 600,
    # 告警卡片标题里的名字：留空 = 用「设置 → 站点信息」里的面板名称
    "title": "",
}

# 告警邮件的收件人配置。收件人留空时回退到账号邮箱，所以默认「开」也不会
# 凭空发信 —— 没邮箱的用户根本不会被投递。
#
# 默认值曾经是 ``False``，理由大概是「通知要用户主动订阅」。实际效果很糟：
# 普通用户在个人中心填了账号邮箱（那是账号的必备字段之一），但从没打开
# 告警页这个开关，于是 **永远收不到告警邮件**，而面板里唯一能看出这件事的
# 地方在「告警」页的一行徽章上。使用者看到的现象就是「监控告警不发邮件，
# 可我的邮箱明明是好的」。告警本来就不该是订阅制，所以默认打开；存心不想
# 收的人保存一次 ``enabled=false`` 即可（保存过就以他的值为准）。
DEFAULT_ALERT_EMAIL: Dict[str, Any] = {
    "enabled": True,
    "recipients": "",
    # 重复提醒的节奏。**邮件原先没有自己的节奏**：它蹭的是飞书那份 cooldown
    # （默认 600 秒），而且改飞书的冷却会连邮件一起改 —— 一台机器持续高负载，
    # 一小时就能刷出 6 封邮件，用户还找不到地方关。
    #
    # interval    同一告警两次提醒之间至少间隔多少秒；0 = 只提醒首次
    # max_repeats 同一告警最多提醒几次（含首次）；0 = 不限，直到恢复为止
    "interval": 1800,
    "max_repeats": 3,
}

# ------------------------------------------------------- 通知内容模板（按用户）
#
# 邮件与飞书的文案原先写死在代码里（见 build_alert_card / send_alert_email）：
# 想加一行「内存 12.3G / 16G」都只能改代码。这里让每个用户自己写模板，
# 用 ``{变量}`` 取字段（与通用 Webhook 的 ``{{变量}}`` 刻意区分：那是 JSON，
# 双花括号更像模板语言的转义写法；这里是给人读的一段话，单括号更好写）。
#
# 留空的字段回落内置文案 —— 只想改邮件正文的人不必把飞书也重写一遍。
ALERT_TEMPLATE_KEY_PREFIX = "alert_template:"

DEFAULT_ALERT_TEMPLATE: Dict[str, Any] = {
    # 默认关闭：不填模板就与升级前完全一致，不会有人「更新完文案突然变了」
    "enabled": False,
    # 邮件主题；留空 = 内置的「虚拟机：xxx」
    "subject": "",
    # 邮件正文（纯文本，换行保留）
    "body": "",
    # 飞书卡片正文（markdown）；留空 = 内置的字段卡片
    "feishu": "",
    # 恢复通知的独立措辞：留空 = 沿用上面告警模板的对应页签
    "recovery_subject": "",
    "recovery_body": "",
    "recovery_feishu": "",
}

#: 模板里可用的变量。前端把它列出来并支持点击插入，避免用户对着一片空白猜。
ALERT_TEMPLATE_PLACEHOLDERS: List[str] = [
    "level",
    # 规则的严重级别（严重 / 重要 / 提示）。按收件人语言渲染，供模板做分级措辞。
    "severity",
    "title",
    "text",
    "rule",
    "kind",
    "target",
    "target_type",
    "metric",
    "value",
    "threshold",
    # 单位（% / × / 小时 / MB/s / 天）：默认模板里写成 {value}{unit}，
    # 否则非百分比指标会被迫在没有单位或写死「%」之间二选一
    "unit",
    "used",
    "total",
    # 一句话主数字（「17.4 MB/s 下行」「还有 9 天到期」）：卡片首行要能独立成句，
    # ``{value}{unit}`` 拼出来的「3 次」离开表格就读不懂。由各来源自己给，
    # 没给的来源渲染成空白，那一行会被整行省略。
    "headline",
    # 处置建议：frps 这类「一条告警对应一种处置」的来源由模块给出，
    # 与卡片上的「💡」是同一份文案（见 frpalerts.advice_for）。
    "advice",
    "node",
    "status",
    "ip",
    "vmid",
    "time",
]

#: ``{name}``：允许花括号内有空格，方便手写
_ALERT_VAR_RE = re.compile(r"\{\s*([a-z_]+)\s*\}")

#: 正文 / 飞书模板按指标分页签（key 与告警规则的 metric 同名，顺序即界面顺序）。
#: 这五个是「常用指标的例外」，不是全部指标：其余指标按下面的资源域回落，
#: 这样新增指标不必再加页签，也不会全部挤进 ``*``。
TEMPLATE_METRICS = ("mem", "cpu", "disk", "offline", "backup")
#: 资源域页签：指标级页签留空时用它。与推送来源的四个子域一一对应。
TEMPLATE_DOMAINS = (
    "domain_availability",
    "domain_performance",
    "domain_capacity",
    "domain_backup",
)
#: 非指标来源的族页签：端口 / SSH 走安全，备份类巡检走平台，额度与根因单独一组，
#: frps 网关单独一族。
TEMPLATE_SOURCE_FAMILIES = (
    "source_security",
    "source_platform",
    "source_quota",
    "source_frp",
)
#: 兜底页签：未分类来源回落到这里。
TEMPLATE_FALLBACK_METRIC = "*"
_TEMPLATE_SECTIONS: Tuple[str, ...] = (
    TEMPLATE_METRICS + TEMPLATE_DOMAINS + TEMPLATE_SOURCE_FAMILIES + (TEMPLATE_FALLBACK_METRIC,)
)
#: 恢复通知的独立字段：留空时继续用对应告警模板的措辞。
TEMPLATE_RECOVERY_FIELDS = ("recovery_subject", "recovery_body", "recovery_feishu")


def _template_section_candidates(metric_key: Any, source: str = "") -> List[str]:
    """正文页签的查找顺序：指标例外 → 资源域 → 来源族 → ``*``。

    指标与来源在真实投递里只会命中一条链路，但候选顺序让「只写域」的人也能
    覆盖该域下的所有指标；空字符串表示这一层没写，继续往下一层找。

    ``*`` 只对资源告警开放：它是「所有指标共用一段」的兜底，绝大多数人写它时
    脑子里想的是虚拟机（库里有人的 ``*`` 就写死了「内存：{used} / {total}
    （{value}%）」）。拿它去发 frps / 端口 / 配额告警，就会出现「内存 18125559%」
    这种把流量速率套进内存模板的卡片。非资源来源没有专属页签或内置文案时，
    宁可回落到调用方拼好的正文，也不套一段明显不属于它的措辞。
    """
    candidates: List[str] = []
    metric = str(metric_key or "")
    if metric:
        if metric in TEMPLATE_METRICS:
            candidates.append(metric)
        domain_section = RESOURCE_DOMAIN_TEMPLATE_SECTIONS.get(
            RESOURCE_METRIC_DOMAINS.get(metric, "")
        )
        if domain_section:
            candidates.append(domain_section)
    family = SOURCE_TEMPLATE_FAMILIES.get(str(source or ""))
    if family:
        candidates.append(family)
    # 非资源来源不认 ``*``：见上面的说明。来源为空（升级前的调用、第三方插件
    # 裸调 dispatch）保持旧行为 —— 那时没有「资源 / 非资源」之分。
    if _is_resource_source(source):
        candidates.append(TEMPLATE_FALLBACK_METRIC)
    return candidates


def _template_sections(raw: Any) -> Dict[str, str]:
    """把 body / feishu 字段规范成「按页签一节」的字典。

    旧格式是单个字符串（升级前对所有指标共用）：平铺到每个页签，界面上照常
    显示、再按指标分别改写；新格式是 ``{页签: 文本}``。页签留空 = 该页签回落
    内置文案（与「字段留空回落内置」同一约定）。
    """
    sections = {name: "" for name in _TEMPLATE_SECTIONS}
    if isinstance(raw, dict):
        for name, text in raw.items():
            if str(name) in sections:
                sections[str(name)] = str(text or "")[:4000]
    elif isinstance(raw, str):
        for name in _TEMPLATE_SECTIONS:
            sections[name] = raw[:4000]
    return sections


def _template_section(
    sections: Dict[str, str], metric_key: Any, source: str = ""
) -> str:
    """按「指标 → 域 → 来源族 → *」取正文；第一个非空页签胜出。"""
    for name in _template_section_candidates(metric_key, source):
        text = sections.get(name)
        if text:
            return text
    return ""


def _template_section_user(
    sections: Dict[str, str], metric_key: Any, source: str = ""
) -> str:
    """只看用户亲手写的页签（指标 → 域 → 族），不含 ``*`` 兜底。

    内置文案比 ``*`` 更具体：``*`` 是所有指标共用的一段话（老模板里往往还是
    写着「内存使用率」的那种），拿它去发配额 / 端口告警，正文与场景对不上。
    所以查找顺序是「指标 → 域 → 族 → 该分类内置文案 → *」，只有内置文案也没有
    的指标（插件自造指标、未登记的资源类型）才落到 ``*``。
    """
    for name in _template_section_candidates(metric_key, source):
        if name == TEMPLATE_FALLBACK_METRIC:
            break
        text = sections.get(name)
        if text:
            return str(text)
    return ""


def builtin_template_section(
    metric_key: Any, source: str = "", is_recovery: bool = False
) -> Dict[str, str]:
    """某个页签的内置文案（见 :mod:`app.alertcopy`）；没有就返回空字典。

    与用户模板不同，内置文案**不认 ``*`` 兜底页**：那会让所有没登记的指标、
    以及插件直接调 :func:`dispatch` 的调用都被套上同一段话，反而更难解释。
    调用方（dispatch / preview_rule_template）把它排在 ``*`` 之前：按分类写的
    内置文案比「所有指标共用一段」更贴场景，``*`` 只留给没有内置文案的指标。
    来源族只取族页签 —— 端口 / SSH / 备份 / 配额的真实细节在各自模块的
    ``{text}`` 里，这里只补版式。

    只认明确的来源：``source`` 为空（测试里的裸调用、第三方插件）时一律回落
    调用方拼好的文案，行为与升级前一致。
    """
    source = str(source or "")
    if not source:
        return {}
    if is_recovery:
        if source in RESOURCE_DOMAIN_TEMPLATE_SECTIONS or source == SOURCE_RESOURCE:
            return alertcopy.section_copy("recovery")
        return {}
    if source in RESOURCE_DOMAIN_TEMPLATE_SECTIONS or source == SOURCE_RESOURCE:
        # 候选链里「*」只对资源来源开放（见 _template_section_candidates），
        # 但这里显式补一次，免得那条规则以后变化时资源告警悄悄丢掉兜底文案。
        for name in (*_template_section_candidates(metric_key, source), TEMPLATE_FALLBACK_METRIC):
            if alertcopy.has_section(name):
                return alertcopy.section_copy(name)
        return {}
    family = SOURCE_TEMPLATE_FAMILIES.get(source)
    if family:
        return alertcopy.section_copy(family)
    return {}


def builtin_catalog() -> Dict[str, Dict[str, Dict[str, str]]]:
    """模板页用的双语内置文案（前端切语言时不必重新请求）。"""
    return alertcopy.catalog()


# =============================================================== 推送来源开关
#
# 五个告警来源各有一个「是否发送告警」开关。它**只管推送，不管巡检**：关掉之后
# 巡检照跑、告警历史照记，只是飞书 / 邮件 / 通用 Webhook / 站内消息都不再发出。
#
# 为什么不复用各巡检模块策略里的 enabled：那是「巡检总开关」，一关连检查都不跑
# （见 portguard.evaluate 开头的 ``if not policy.get("enabled"): return []``），
# 没有「继续巡检、但先别打扰人」这个中间档 —— 而割接窗口要的正是这个中间档：
# 告警不想发，但也不想让巡检停掉、事后什么记录都没有。
#
# 开关是**全局**的：端口/SSH/远程/备份四个来源的接收人由策略里的 notify_user
# 决定（通常是管理员），资源规则虽按用户隔离，但一条规则触发时也只该有一个
# 「发不发」的结论。所以这是管理员权限的操作，不是每用户一份。
NOTIFY_SOURCES: List[Dict[str, str]] = [
    {
        "id": "resource",
        "label": "资源告警",
        "description": "所有资源指标的总开关：可用性 / 性能 / 容量 / 备份时效",
        "group": "resource",
    },
    {
        "id": "resource_availability",
        "label": "可用性告警",
        "description": "离线、Guest Agent、PVE 连接不可达、磁盘健康",
        "group": "resource",
    },
    {
        "id": "resource_performance",
        "label": "性能告警",
        "description": "CPU、内存、Swap、负载、网络吞吐、磁盘 IO",
        "group": "resource",
    },
    {
        "id": "resource_capacity",
        "label": "容量告警",
        "description": "磁盘、根分区、存储池使用率与容量预测",
        "group": "resource",
    },
    {
        "id": "resource_backup",
        "label": "备份时效告警",
        "description": "备份失败与备份过期",
        "group": "resource",
    },
    {
        "id": "portguard",
        "label": "端口进程巡检",
        "description": "对外开放端口、可疑进程",
    },
    {
        "id": "sshguard",
        "label": "本机 SSH 安全",
        "description": "登录爆破、恶意 IP、账号异常",
    },
    {
        "id": "sshremote",
        "label": "远程主机 SSH 巡检",
        "description": "受管远程主机的登录安全",
    },
    {
        "id": "backupguard",
        "label": "受保护备份核对",
        "description": "受保护备份丢失或被改动",
    },
    {
        "id": "backupverify",
        "label": "备份校验巡检",
        "description": "PBS 归档校验（verify）未通过，备份可能无法恢复",
    },
    {
        "id": "pbsguard",
        "label": "PBS 运行状态",
        "description": "PBS 的垃圾回收（GC）失败、磁盘健康异常或备份盘容量越线（需登记只读凭据）",
    },
    {
        "id": "quorum",
        "label": "集群仲裁巡检",
        "description": "任意一套 PVE 集群失去仲裁（含非默认读取的连接）",
    },
    {
        "id": "frp",
        "label": "内网穿透（frps）",
        "description": "frps 网关离线、客户端骤降、配置漂移、流量突增与网关证书临期",
    },
    {
        "id": "quota",
        "label": "用户资源额度",
        "description": "某人的额度快用完或已超出（通知发给本人）",
    },
    {
        "id": "alert_rootcause",
        "label": "告警根因聚合",
        "description": "多条告警疑似同源时，聚合成一条根因报告",
    },
]

NOTIFY_SOURCE_IDS = tuple(item["id"] for item in NOTIFY_SOURCES)
# 审计日志里要把 id 翻成人话，否则「关掉了 portguard」没人看得懂
NOTIFY_LABELS = {item["id"]: item["label"] for item in NOTIFY_SOURCES}

# 各调用点用的常量。写成常量而不是散落的字面量：拼错一个字母不会报错，只会
# 让那一路的告警永远发不出去 —— 那是排查起来最费劲的一类故障。
SOURCE_RESOURCE = "resource"
SOURCE_PORTGUARD = "portguard"
SOURCE_SSHGUARD = "sshguard"
SOURCE_SSHREMOTE = "sshremote"
SOURCE_BACKUPGUARD = "backupguard"
SOURCE_BACKUPVERIFY = "backupverify"
SOURCE_PBSGUARD = "pbsguard"
SOURCE_QUORUM = "quorum"
SOURCE_QUOTA = "quota"
SOURCE_ROOTCAUSE = "alert_rootcause"
SOURCE_FRP = "frp"
#: 资源告警的子域：父开关（SOURCE_RESOURCE）关掉时一并失效。
#: 拆域的是「一类指标」，不是单个指标 —— 十几个开关没人记得住，
#: 而按可用性 / 性能 / 容量 / 备份时效分开，正好对应四种处置方式。
SOURCE_RESOURCE_AVAILABILITY = "resource_availability"
SOURCE_RESOURCE_PERFORMANCE = "resource_performance"
SOURCE_RESOURCE_CAPACITY = "resource_capacity"
SOURCE_RESOURCE_BACKUP = "resource_backup"
RESOURCE_DOMAIN_IDS = (
    SOURCE_RESOURCE_AVAILABILITY,
    SOURCE_RESOURCE_PERFORMANCE,
    SOURCE_RESOURCE_CAPACITY,
    SOURCE_RESOURCE_BACKUP,
)
#: 指标 → 子域。新增指标必须在这里登记，否则只会受父开关约束（宁可多推，
#: 不要因为漏登记就让某一类告警永远静默）。
RESOURCE_METRIC_DOMAINS: Dict[str, str] = {
    # 可用性：机器/连接还能不能用，处置通常是「先抢修」
    "offline": SOURCE_RESOURCE_AVAILABILITY,
    "agent": SOURCE_RESOURCE_AVAILABILITY,
    "pve_link": SOURCE_RESOURCE_AVAILABILITY,
    "disk_health": SOURCE_RESOURCE_AVAILABILITY,
    # 性能：资源紧张但还没坏，处置通常是「扩容或错峰」
    "cpu": SOURCE_RESOURCE_PERFORMANCE,
    "mem": SOURCE_RESOURCE_PERFORMANCE,
    "swap": SOURCE_RESOURCE_PERFORMANCE,
    "load": SOURCE_RESOURCE_PERFORMANCE,
    "net": SOURCE_RESOURCE_PERFORMANCE,
    "io": SOURCE_RESOURCE_PERFORMANCE,
    # 容量：可以提前安排，处置通常是「扩盘 / 清理 / 迁移」
    "disk": SOURCE_RESOURCE_CAPACITY,
    "rootfs": SOURCE_RESOURCE_CAPACITY,
    "storage": SOURCE_RESOURCE_CAPACITY,
    "forecast": SOURCE_RESOURCE_CAPACITY,
    # 备份时效：处置通常是「重跑备份 / 调整窗口」
    "backup": SOURCE_RESOURCE_BACKUP,
    "backup_age": SOURCE_RESOURCE_BACKUP,
}
#: 推送来源子域 → 模板页签。模板分类与推送开关共用同一套域，用户不需要记两套名字。
RESOURCE_DOMAIN_TEMPLATE_SECTIONS: Dict[str, str] = {
    SOURCE_RESOURCE_AVAILABILITY: "domain_availability",
    SOURCE_RESOURCE_PERFORMANCE: "domain_performance",
    SOURCE_RESOURCE_CAPACITY: "domain_capacity",
    SOURCE_RESOURCE_BACKUP: "domain_backup",
}
#: 非指标来源 → 模板族页签。安全与端口、备份与平台、额度与根因各一族。
SOURCE_TEMPLATE_FAMILIES: Dict[str, str] = {
    SOURCE_PORTGUARD: "source_security",
    SOURCE_SSHGUARD: "source_security",
    SOURCE_SSHREMOTE: "source_security",
    SOURCE_BACKUPGUARD: "source_platform",
    SOURCE_BACKUPVERIFY: "source_platform",
    SOURCE_PBSGUARD: "source_platform",
    SOURCE_QUORUM: "source_platform",
    SOURCE_QUOTA: "source_quota",
    SOURCE_ROOTCAUSE: "source_quota",
    SOURCE_FRP: "source_frp",
}
#: 命名模板库的适用范围标签：只用于筛选与提示，不限制复用。
TEMPLATE_LIBRARY_SCOPES: Tuple[str, ...] = (
    "all",
    *TEMPLATE_DOMAINS,
    *TEMPLATE_SOURCE_FAMILIES,
    "recovery",
)

NOTIFY_SOURCES_KEY = "alert_notify_sources"

# 停推时统一用这一句，区分「主动静默」与「发送失败」。
# 记录整条会被丢弃，所以它主要出现在日志与测试里，但仍要说清楚：
# 不是发失败了，是这类告警被关掉了。
MUTED_DETAIL = "该来源已停止推送告警（静默，不记录历史）"

# 告警历史的投递结果。
#
# ``sent`` = 至少有一个通道送达。
#
# ``muted`` 是**旧版本**对「来源被停推」的标记：那时停推的告警仍会落库
# （result=muted），供事后追溯。新版本改为整条丢弃、不再产生这种记录
# （见 record）。常量与两处读取端的过滤都留着，是为了让升级前已经在库里的那些
# 行不再冒出来 —— 它们既不该出现在告警历史里，也不该被算进首页工作台的待处理
# 条数。读取端过滤而不是删库：升级不该悄悄动用户的历史数据。
RESULT_SENT = "sent"
RESULT_MUTED = "muted"

# --------------------------------------------------------------- 投递渠道
#
# 落进 ``alert_history.channel``（逗号分隔），界面据此标出「这条告警是从哪个
# 渠道发出的」。用固定的英文 id 而不是渠道的中文名：这一列要进 CSV、也可能被
# 拿去做 SQL 过滤，翻译是展示层的事（见前端 alerts.channel* 词条）。
#
# 记的是**尝试过的渠道**，不是「成功的渠道」：一条告警确实走了邮件、但被 SMTP
# 拒了，用户最需要知道的恰恰是「它试过邮件，失败了」—— 只记成功的渠道会把
# 失败掩盖掉（这正是此前「飞书成功掩盖邮件失败」的老问题）。成功与否看同一行的
# ``result`` 与 ``detail``。
CHANNEL_FEISHU = "feishu"
CHANNEL_EMAIL = "email"
CHANNEL_WEBHOOK = "webhook"
#: 站内消息（顶栏铃铛）。record 会为每条告警留一条，所以它总是出现在渠道里。
CHANNEL_INBOX = "inbox"
CHANNEL_IDS = (CHANNEL_FEISHU, CHANNEL_EMAIL, CHANNEL_WEBHOOK, CHANNEL_INBOX)
#: 列宽（VARCHAR(64)）留足余量：四个渠道的 id 加起来不到 30 个字符。
CHANNEL_MAX = 64

# ------------------------------------------------------- 规则级通知覆盖（P1~P3）
#
# 规则上的覆盖**只能收窄**，不能把收件人自己关掉的渠道重新打开，更不能绕过
# 管理员的全局面停推。三态里的 ``on`` 不是「强开」，而是「不受级别路由限制」：
# 级别路由是收件人自己设的降噪默认值，某条关键规则可以声明不受它约束，但仍
# 受账号级渠道开关约束。
RULE_CHANNEL_STATES = ("inherit", "on", "off")
#: 可被规则单独控制的渠道。站内信不在其中：它是外部通道全挂时的兜底，
#: 一旦允许规则关闭，「三个渠道全关」就成了真正的静默漏报。
RULE_CHANNELS = (CHANNEL_FEISHU, CHANNEL_EMAIL, CHANNEL_WEBHOOK)

SEVERITIES = ("critical", "major", "info")
SEVERITY_LABELS = {
    "critical": "严重",
    "major": "重要",
    "info": "提示",
}
SEVERITY_SHORT = {"critical": "critical", "major": "major", "info": "info"}

DEFAULT_SEVERITY_ROUTING: Dict[str, Dict[str, bool]] = {
    severity: {channel: True for channel in RULE_CHANNELS}
    for severity in SEVERITIES
}

#: 规则级覆盖的总开关（回滚用）：关掉后所有规则退回升级前的行为，
#: 已存的覆盖配置原样保留，重新打开即恢复。
RULE_OVERRIDES_KEY = "alert_rule_overrides"
#: 收件人自己的「按级别走哪些渠道」配置
SEVERITY_ROUTING_PREFIX = "alert_severity_channels:"
#: 命名模板库（按用户存，规则可引用）
TEMPLATE_LIBRARY_PREFIX = "alert_template_library:"
#: 规则列表的自定义顺序（按用户存，纯展示偏好，不改规则本身）
RULE_ORDER_PREFIX = "alert_rule_order:"

TEMPLATE_LIBRARY_MAX = 50
TEMPLATE_LIBRARY_NAME_MAX = 60
TEMPLATE_LIBRARY_ID_MAX = 64
#: 顺序最多记多少条：规则通常几十条，留足余量即可，也防止异常请求把库撑大
RULE_ORDER_MAX = 500


def channel_ids(
    feishu: Dict[str, Any],
    email_cfg: Dict[str, Any],
    webhook: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """本次投递会用到的渠道。

    :func:`dispatch` 用它决定「发哪几个通道」，各告警来源用它填历史行的
    ``channel`` —— 两处共用同一个函数，渠道字段就**不可能**与实际投递不一致。
    复制一份判定条件到调用方是这类字段最常见的错法：改了 dispatch 忘了改
    记录端，历史里就开始出现「渠道写了邮件、实际没发」。
    """
    ids: List[str] = []
    if (feishu or {}).get("enabled"):
        ids.append(CHANNEL_FEISHU)
    if (email_cfg or {}).get("enabled"):
        ids.append(CHANNEL_EMAIL)
    if (webhook or {}).get("enabled"):
        ids.append(CHANNEL_WEBHOOK)
    return ids


def channel_text(raw: Any) -> str:
    """把渠道集合归一成数据库里那一列的样子（去重、按固定顺序、截断）。

    顺序固定而不是「按传入顺序」：同一条告警在两边（告警与恢复）的渠道写法
    一致，肉眼比对与 SQL 过滤都不用考虑顺序。未知值直接丢弃 —— 宁可少一个
    徽章，也不要往库里塞一个界面解释不了的字符串。
    """
    if isinstance(raw, str):
        raw = raw.split(",")
    wanted = {str(item or "").strip().lower() for item in (raw or ())}
    ordered = [cid for cid in CHANNEL_IDS if cid in wanted]
    return ",".join(ordered)[:CHANNEL_MAX]


# ------------------------------------------------------- 规则级有效渠道解析
def rule_severity(rule: Dict[str, Any]) -> str:
    """规则的严重级别：显式配置优先，否则按指标/阈值推导。

    推导口径与前端 ``ruleLevelOf`` 保持一致 —— 两处不一致时，规则编辑器显示的
    级别与级别路由实际使用的级别会各说各话。显式值只接受注册表里的三种，
    拼错 / 旧数据一律退回推导，避免一条规则因为一个错字失去路由资格。
    """
    explicit = str((rule or {}).get("severity") or "").strip().lower()
    if explicit in SEVERITIES:
        return explicit
    metric = str((rule or {}).get("metric") or "")
    try:
        threshold = float((rule or {}).get("threshold") or 0)
    except (TypeError, ValueError):
        threshold = 0.0
    if metric in STATE_METRICS:
        return "critical"
    if metric == "forecast":
        return "critical" if threshold <= 3 else "major"
    if metric == "backup_age":
        return "critical" if threshold >= 336 else "major"
    if metric in ("load", "net", "io"):
        return "major"
    if threshold >= 90:
        return "critical"
    if threshold >= 75:
        return "major"
    return "info"


def normalize_severity(raw: Any) -> str:
    """把级别归一成注册表里的三个键；空值 / 拼错一律给空串。

    历史行允许空级别（升级前的记录、没有级别概念的内置来源），界面会按指标
    推导一个展示级别。这里不塞默认值 —— 那会把「不知道」伪装成「提示」。
    """
    value = str(raw or "").strip().lower()
    return value if value in SEVERITIES else ""


def normalise_rule_channels(raw: Any) -> Dict[str, str]:
    """规则级渠道三态归一：未知渠道/未知取值一律按 ``inherit``。

    默认 ``inherit`` 是兼容性的根：升级前保存的规则没有这个字段，读取后行为
    必须与升级前完全一致。
    """
    cfg = {channel: "inherit" for channel in RULE_CHANNELS}
    if isinstance(raw, dict):
        for channel in RULE_CHANNELS:
            value = str(raw.get(channel) or "").strip().lower()
            if value in RULE_CHANNEL_STATES:
                cfg[channel] = value
    return cfg


def _normalise_rule_maintenance(raw: Any) -> Dict[str, int]:
    """规则级维护窗口：两个 epoch 秒；缺一个 / 顺序反了都视为未配置。"""
    if not isinstance(raw, dict):
        return {"start": 0, "end": 0}
    try:
        start = max(0, int(raw.get("start") or 0))
        end = max(0, int(raw.get("end") or 0))
    except (TypeError, ValueError):
        return {"start": 0, "end": 0}
    if start <= 0 or end <= start:
        return {"start": 0, "end": 0}
    return {"start": start, "end": end}


def rule_in_maintenance(rule: Dict[str, Any], at: Optional[float] = None) -> bool:
    """规则当前是否处于维护窗口（只看维护窗口，不看静默 TTL）。"""
    window = (rule or {}).get("maintenance") or {}
    try:
        start = int(window.get("start") or 0)
        end = int(window.get("end") or 0)
    except (TypeError, ValueError):
        return False
    now = time.time() if at is None else at
    return start > 0 and end > start and start <= now < end


def rule_silenced(rule: Dict[str, Any], at: Optional[float] = None) -> bool:
    """规则当前是否被静默：静默 TTL 或维护窗口任一命中。"""
    try:
        until = int((rule or {}).get("silence_until") or 0)
    except (TypeError, ValueError):
        until = 0
    now = time.time() if at is None else at
    return (until > 0 and now < until) or rule_in_maintenance(rule, now)


async def load_rule_overrides() -> bool:
    """规则级覆盖的总开关。缺失 / 存坏一律按**开启**处理。

    默认开启而不是关闭：字段本身默认 ``inherit``，老规则的行为不变；开关只用于
    「上线后发现解析逻辑有问题，先整体回滚」，回滚时不应连带让新规则也失效。
    """
    raw = await store.get_setting(RULE_OVERRIDES_KEY)
    if not raw:
        return True
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return True
    if isinstance(data, bool):
        return data
    if isinstance(data, dict) and "enabled" in data:
        return bool(data.get("enabled"))
    return True


async def save_rule_overrides(enabled: Any) -> bool:
    value = bool(enabled)
    await store.set_setting(
        RULE_OVERRIDES_KEY, json.dumps({"enabled": value}, ensure_ascii=False)
    )
    return value


def normalise_severity_routing(raw: Any) -> Dict[str, Dict[str, bool]]:
    """按级别的渠道路由：缺省全开（= 不额外收窄）。"""
    cfg = {
        severity: {channel: True for channel in RULE_CHANNELS}
        for severity in SEVERITIES
    }
    if isinstance(raw, dict):
        for severity in SEVERITIES:
            value = raw.get(severity)
            if not isinstance(value, dict):
                continue
            for channel in RULE_CHANNELS:
                if channel in value:
                    cfg[severity][channel] = bool(value[channel])
    return cfg


async def load_severity_routing(owner: str = "") -> Dict[str, Dict[str, bool]]:
    raw = await store.get_setting(SEVERITY_ROUTING_PREFIX + str(owner or ""))
    if not raw:
        return normalise_severity_routing(None)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("级别路由配置不是合法 JSON，已按全部放行处理")
        return normalise_severity_routing(None)
    return normalise_severity_routing(data)


async def save_severity_routing(
    raw: Any, owner: str = ""
) -> Dict[str, Dict[str, bool]]:
    merged = normalise_severity_routing(await load_severity_routing(owner))
    if isinstance(raw, dict):
        for severity in SEVERITIES:
            value = raw.get(severity)
            if not isinstance(value, dict):
                continue
            for channel in RULE_CHANNELS:
                if channel in value:
                    merged[severity][channel] = bool(value[channel])
    await store.set_setting(
        SEVERITY_ROUTING_PREFIX + str(owner or ""),
        json.dumps(merged, ensure_ascii=False),
    )
    return merged


def _normalise_rule_order(raw: Any) -> List[str]:
    """把任意输入收敛成「去重后的 id 列表」。

    顺序里可能残留已删除的规则；保留它们无害（前端按存在的 id 应用），但重复
    的 id 会让前端排序出现歧义，所以入库前就去重。非字符串 / 空串直接丢弃。
    """
    if not isinstance(raw, list):
        return []
    seen: set = set()
    order: List[str] = []
    for item in raw:
        rid = str(item or "").strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        order.append(rid)
        if len(order) >= RULE_ORDER_MAX:
            break
    return order


async def load_rule_order(owner: str = "") -> List[str]:
    """读取当前用户的规则排序。缺失 / 损坏一律回空列表（= 服务端顺序）。"""
    raw = await store.get_setting(RULE_ORDER_PREFIX + str(owner or ""))
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("规则排序不是合法 JSON，已按服务端顺序处理")
        return []
    return _normalise_rule_order(data)


async def save_rule_order(raw: Any, owner: str = "") -> List[str]:
    """保存当前用户的规则排序；只影响这个人的列表展示。"""
    order = _normalise_rule_order(raw)
    await store.set_setting(
        RULE_ORDER_PREFIX + str(owner or ""),
        json.dumps(order, ensure_ascii=False),
    )
    return order


def effective_channels(
    rule: Optional[Dict[str, Any]],
    feishu: Dict[str, Any],
    email_cfg: Dict[str, Any],
    webhook: Optional[Dict[str, Any]] = None,
    routing: Optional[Dict[str, Dict[str, bool]]] = None,
    overrides_enabled: bool = True,
) -> Dict[str, Any]:
    """一条规则这一轮**实际**会走哪些渠道，以及每个渠道被关掉的原因。

    这里是发送端与历史记录端唯一的判定出口（``dispatch`` 与 ``record`` 都用它），
    复制一份条件到调用方就会出现「历史写了邮件、实际没发」的老问题。

    收窄顺序（任何一层说「不发」就不发）：

    1. 账号级渠道开关（``enabled``）—— 规则不能强开；
    2. 规则级三态：``off`` 直接关闭；
    3. 级别路由：``inherit`` 受它约束，``on`` 绕过它。

    第 3 步是 ``on`` 唯一比 ``inherit`` 多出来的语义：默认仍受收件人的降噪策略
    约束，关键规则可以单独声明「这条不受级别路由限制」。
    """
    base = {
        CHANNEL_FEISHU: bool((feishu or {}).get("enabled")),
        CHANNEL_EMAIL: bool((email_cfg or {}).get("enabled")),
        CHANNEL_WEBHOOK: bool((webhook or {}).get("enabled")),
    }
    states = normalise_rule_channels((rule or {}).get("channels"))
    severity = rule_severity(rule or {})
    route = (routing or normalise_severity_routing(None)).get(
        severity, {channel: True for channel in RULE_CHANNELS}
    )
    enabled: Dict[str, bool] = {}
    reasons: Dict[str, str] = {}
    for channel in RULE_CHANNELS:
        if not base[channel]:
            enabled[channel] = False
            reasons[channel] = "channel_disabled"
            continue
        if overrides_enabled and states[channel] == "off":
            enabled[channel] = False
            reasons[channel] = "rule_off"
            continue
        if overrides_enabled and states[channel] != "on" and not route.get(channel, True):
            enabled[channel] = False
            reasons[channel] = "severity_routing"
            continue
        enabled[channel] = True
    return {
        "channels": enabled,
        "reasons": reasons,
        "severity": severity,
        "states": states,
    }


def plan_channel_ids(plan: Optional[Dict[str, Any]]) -> List[str]:
    """把解析结果翻成历史/投递用的渠道 id 列表（顺序与 :data:`CHANNEL_IDS` 一致）。"""
    channels = (plan or {}).get("channels") or {}
    return [cid for cid in CHANNEL_IDS if cid in RULE_CHANNELS and channels.get(cid)]


def default_notify_sources() -> Dict[str, bool]:
    """默认全开：升级后不会突然少收到本该收到的告警。"""
    return {source_id: True for source_id in NOTIFY_SOURCE_IDS}


async def load_notify_sources() -> Dict[str, bool]:
    """读推送来源开关。缺失 / 损坏一律回落默认全开。"""
    cfg = default_notify_sources()
    raw = await store.get_setting(NOTIFY_SOURCES_KEY)
    if not raw:
        return cfg
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("推送来源开关不是合法 JSON，已按默认全开处理")
        return cfg
    if not isinstance(data, dict):
        return cfg
    for source_id in NOTIFY_SOURCE_IDS:
        if source_id in data:
            cfg[source_id] = bool(data[source_id])
    return cfg


async def save_notify_sources(raw: Dict[str, Any]) -> Dict[str, bool]:
    """保存推送来源开关。只接受注册表里认得的来源，其余键忽略。"""
    cfg = await load_notify_sources()
    for source_id in NOTIFY_SOURCE_IDS:
        if source_id in raw:
            cfg[source_id] = bool(raw[source_id])
    await store.set_setting(NOTIFY_SOURCES_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg


def resource_domain(metric: Any) -> str:
    """规则指标属于哪个资源子域；认不出的指标回落到父开关。

    回落父开关而不是某个子域：漏登记的指标至少还能被「资源告警」一键停掉，
    不会被某个子开关误伤成永久静默。
    """
    return RESOURCE_METRIC_DOMAINS.get(str(metric or ""), SOURCE_RESOURCE)


def _is_resource_source(source: Any) -> bool:
    """这条告警状态是不是资源巡检自己写的。

    ``alert_active`` 是所有来源共用的一张表，但恢复 / 清理只该动**自己的**行。
    判据是 ``notify_source``：资源巡检写父开关或四个子域之一；其余来源
    （frp / portguard / sshguard / pbsguard / quota ...）各有各的 key 命名，
    交给各自的模块收尾。

    空值按资源处理：升级前的旧行没有这一列，它们确实是资源巡检写的。
    """
    source = str(source or "")
    return not source or source == SOURCE_RESOURCE or source in RESOURCE_DOMAIN_IDS


def source_enabled(cfg: Dict[str, bool], source: str) -> bool:
    """某个来源在给定配置下是否允许推送（资源子域同时受父开关约束）。"""
    if source in RESOURCE_DOMAIN_IDS and not cfg.get(SOURCE_RESOURCE, True):
        return False
    return cfg.get(source, True)


async def push_enabled(source: str) -> bool:
    """该来源当前是否允许推送。

    未知来源（含空串）一律放行：宁可多推一条，也不要因为某个调用点把来源名
    写错就让整类告警静默 —— 静默是「谁都收不到」的故障，最难被发现。

    资源子域（``resource_*``）还要过父开关：拆域是为了少误伤，不是为了让子开关
    绕过「全部停掉」。
    """
    if source not in NOTIFY_SOURCE_IDS:
        return True
    return source_enabled(await load_notify_sources(), source)


def alert_email_key(owner: str) -> str:
    """告警邮件配置的存储 key：每个用户各自一份。"""
    return ALERT_EMAIL_KEY_PREFIX + str(owner or "")


class FeishuConfigError(ValueError):
    """飞书通知配置不合法。"""


def _now_text(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts else time.time()))


# 告警状态（谁正在告警）落库保存，进程重启后依然能识别「恢复正常」并补发恢复通知
ACTIVE_COLUMNS = (
    "alarm_key",
    "username",
    "rule_id",
    "rule_name",
    "target_type",
    "target",
    "metric",
    "value",
    "threshold",
    "node",
    "ip",
    "vmid",
    # 资源来自哪条 PVE 连接。恢复判定要按「连接 + 节点 + VMID」还原对象身份
    # （见 alarm_subject_of_row）：VMID 只在**集群内**唯一，两套 PVE 都有 100
    # 号机器是常态，不带连接就会把另一套集群上的同号机器当成「同一个对象」。
    "connection_id",
    "ts",
    # 连续「正常」的巡检周期数，回落防抖用（见 recovery_confirmed）。
    # 放在状态表里而不是内存里：报警状态本身就是为了跨重启识别恢复，
    # 计数丢了会让恢复通知要么迟到要么抖动。
    "quiet_cycles",
    # 这条状态是哪个来源写进来的（NOTIFY_SOURCE_IDS 之一）。
    # 「谁正在告警」要看它才拦得住停推的来源：状态本身还得继续维护（冷却时间戳），
    # 但对外的清单（visible_active）与首页待办必须把已静默的来源排除掉。
    # 列名不叫 source —— 那是 MySQL 关键字，容易踩。
    "notify_source",
)

# 这几个整数列由代码维护、调用点不必传：没给就落 0，不能落 NULL（列是 NOT NULL）
ACTIVE_INT_COLUMNS = ("quiet_cycles",)

# 回落要连续这么多个巡检周期都正常，才认定「恢复了」。
#
# 取 3 是因为各来源的周期差别不小：资源告警 / SSH 巡检是 60 秒（约 3 分钟确认），
# 端口与备份核对是 300 秒（约 15 分钟确认）。指标贴着阈值抖动时（CPU 79%↔81%），
# 单次回落就宣布恢复，会让「告警 / 恢复」成对刷屏 —— 实测过 10:46 恢复 →
# 10:47 又告警 → 10:49 又恢复，一小时就刷出几十条。恢复通知不是救火通道，
# 这点延迟可以接受。
RECOVERY_CONFIRM_CYCLES = 3


# 主键 / 索引列定长，需要默认值的列不能用 TEXT（MySQL 的 TEXT 不允许 DEFAULT）
SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_history (
    id          BIGINT NOT NULL AUTO_INCREMENT,
    username    VARCHAR(64) NOT NULL DEFAULT '',
    rule_id     VARCHAR(64),
    rule_name   VARCHAR(128),
    target_type VARCHAR(32),
    target      VARCHAR(255),
    metric      VARCHAR(64),
    value       DOUBLE,
    threshold   DOUBLE,
    result      VARCHAR(32),
    detail      TEXT,
    -- 触发时的严重级别（critical / major / info）与告警正文。
    -- 单独落库而不是读取时按当前规则推导：规则可以改级别、删指标，
    -- 历史必须保留「当时是哪一级、当时说了什么」。
    severity    VARCHAR(16) NOT NULL DEFAULT '',
    message     TEXT,
    -- 本条告警尝试过的投递渠道（逗号分隔，取值见 CHANNEL_IDS）：
    -- feishu / email / webhook / inbox。成功与否仍看 result 与 detail ——
    -- 记「尝试过」而不是「成功的」，否则失败的通道会从历史里消失，用户
    -- 永远查不出「邮件为什么没收到」。
    channel     VARCHAR(64) NOT NULL DEFAULT '',
    kind        VARCHAR(16) DEFAULT 'alarm',
    -- 1 = 同一事件的重复提醒（告警没恢复、冷却到点又发了一次）。
    -- 每发一次就记一条（用户要的就是「发了三封 = 三条记录」），这一列让界面
    -- 能分清「三次告警」与「一条告警的三次提醒」，也不影响按事件去统计。
    is_repeat   TINYINT NOT NULL DEFAULT 0,
    ts          BIGINT,
    PRIMARY KEY (id),
    KEY idx_alert_history_owner (username, ts DESC),
    KEY idx_alert_history_ts (ts DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS alert_active (
    alarm_key   VARCHAR(255) NOT NULL,
    username    VARCHAR(64) NOT NULL DEFAULT '',
    rule_id     VARCHAR(64),
    rule_name   VARCHAR(128),
    target_type VARCHAR(32),
    target      VARCHAR(255),
    metric      VARCHAR(64),
    value       DOUBLE,
    threshold   DOUBLE,
    node        VARCHAR(64),
    ip          VARCHAR(64),
    vmid        VARCHAR(32),
    -- 资源来自哪条 PVE 连接（见 ACTIVE_COLUMNS 里的同名项）。旧行 / 其它告警
    -- 来源不传这一列，落 NULL —— 恢复判定按「没有连接」兼容处理。
    connection_id VARCHAR(64),
    ts          BIGINT,
    quiet_cycles INT NOT NULL DEFAULT 0,
    notify_source VARCHAR(32),
    -- 邮件通道自己的提醒节奏（ts 是飞书 / Webhook 的冷却时间戳，两者互不干扰）。
    -- 不复用 ts：否则「调飞书的冷却」会连带改掉邮件的节奏，那正是要修掉的问题。
    -- mail_ts = 上次给这个对象发邮件的时间；mail_count = 已经发了几封。
    mail_ts     BIGINT NOT NULL DEFAULT 0,
    mail_count  INT NOT NULL DEFAULT 0,
    PRIMARY KEY (alarm_key),
    KEY idx_alert_active_owner (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


async def init_table() -> None:
    async with database.connect() as db:
        await db.executescript(SCHEMA)
        # 旧库补列：kind（alarm / recovery）与归属（按用户隔离）都要补
        columns = await database.table_columns(db, "alert_history")
        if "kind" not in columns:
            # MySQL 的 TEXT 列不允许默认值，补列时用定长字符串
            await db.execute(
                "ALTER TABLE alert_history ADD COLUMN kind VARCHAR(16) DEFAULT 'alarm'"
            )
        if "username" not in columns:
            await db.execute(
                "ALTER TABLE alert_history ADD COLUMN username VARCHAR(64) NOT NULL DEFAULT ''"
            )
        if "is_repeat" not in columns:
            # 旧库补列：升级前的历史里没有「重复提醒」这种行，默认 0 正好
            await db.execute(
                "ALTER TABLE alert_history ADD COLUMN is_repeat TINYINT NOT NULL DEFAULT 0"
            )
        if "channel" not in columns:
            # 旧库补列：升级前的记录没有渠道信息，留空串（界面显示「-」）。
            # 不按 detail 里的「飞书：/邮件：」反推：detail 是展示文本、
            # 随语言变化，反推出来的渠道随时可能错，历史数据宁可缺失。
            await db.execute(
                "ALTER TABLE alert_history ADD COLUMN channel"
                " VARCHAR(64) NOT NULL DEFAULT ''"
            )
        if "severity" not in columns:
            # 旧库补列：升级前的记录没有级别，留空串由界面按指标推导兜底
            await db.execute(
                "ALTER TABLE alert_history ADD COLUMN severity"
                " VARCHAR(16) NOT NULL DEFAULT ''"
            )
        if "message" not in columns:
            # 旧库补列：升级前的记录没存正文，界面改用「指标 + 取值」拼一句概述
            await db.execute("ALTER TABLE alert_history ADD COLUMN message TEXT")
        columns = await database.table_columns(db, "alert_active")
        if "username" not in columns:
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN username VARCHAR(64) NOT NULL DEFAULT ''"
            )
        if "quiet_cycles" not in columns:
            # 旧库补列：回落防抖的计数（老行默认 0 = 还没正常过，恢复照常走流程）
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN quiet_cycles INT NOT NULL DEFAULT 0"
            )
        if "notify_source" not in columns:
            # 旧库补列：可空 —— 升级前写下的行为 NULL，按「来源未知」处理（照常展示）
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN notify_source VARCHAR(32)"
            )
        if "mail_ts" not in columns:
            # 旧库补列：邮件通道的提醒节奏。默认 0 = 「还没发过邮件」，
            # 存量正在告警的对象下一轮会照常收到第一封，不会被静默吞掉。
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN mail_ts BIGINT NOT NULL DEFAULT 0"
            )
        if "mail_count" not in columns:
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN mail_count INT NOT NULL DEFAULT 0"
            )
        if "connection_id" not in columns:
            # 旧库补列：可空。升级前写下的行没有连接信息，恢复判定按「连接未知」
            # 兼容（见 alarm_subject_of_row 与 evaluate 的恢复分支）。
            await db.execute(
                "ALTER TABLE alert_active ADD COLUMN connection_id VARCHAR(64)"
            )
        # 归属进了主键，key 会变长（旧表的 191 位不够装）
        cursor = await db.execute(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns"
            " WHERE table_schema = DATABASE() AND table_name = 'alert_active'"
            " AND column_name = 'alarm_key'"
        )
        row = await cursor.fetchone()
        if row and row[0] is not None and int(row[0]) < 255:
            await db.execute(
                "ALTER TABLE alert_active MODIFY COLUMN alarm_key VARCHAR(255) NOT NULL"
            )
        await db.commit()


async def load_rules() -> List[Dict[str, Any]]:
    raw = await store.get_setting(RULES_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def new_rule_id() -> str:
    """新规则的 id。

    必须**无条件唯一**：id 是「一条规则」的身份，而保存时同 id 的条目会被合并成
    一条（见 :func:`_dedupe_by_id` 与 :func:`save_rules_for`）。这里的实现曾经是
    ``int(time.time() * 1000)`` —— 毫秒级时间戳，同一个请求里循环生成的多条规则
    几乎必然落在同一毫秒，于是「为三台虚拟机各配一条规则」保存后只剩一条，
    最终只触发一个告警。随机 id 没有这个问题。
    """
    return uuid.uuid4().hex


def normalise_rule_template(raw: Any) -> Dict[str, Any]:
    """规则级模板覆盖：默认关闭 + 所有字段留空（= 不覆盖，落回用户模板）。

    结构复用用户模板的 ``body`` / ``feishu`` 按指标分页签，字段留空的语义也一致：
    该字段继续用下一层（用户模板 → 内置文案），而不是「清空这一段」。
    """
    item = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(item.get("enabled")),
        "subject": str(item.get("subject") or "").strip()[:200],
        "body": _template_sections(item.get("body")),
        "feishu": _template_sections(item.get("feishu")),
        "recovery_subject": str(item.get("recovery_subject") or "").strip()[:200],
        "recovery_body": str(item.get("recovery_body") or "").strip()[:4000],
        "recovery_feishu": str(item.get("recovery_feishu") or "").strip()[:4000],
    }


def normalise_rule(raw: Any, username: Optional[str] = None) -> Dict[str, Any]:
    item = raw if isinstance(raw, dict) else {}
    target_type = str(item.get("target_type") or "")
    if target_type not in RESOURCE_TYPES:
        target_type = "vm" if target_type == "vm" else "node"
    metric = str(item.get("metric") or "")
    spec = alertmetrics.METRIC_SPECS.get(metric)
    # 指标与对象类型必须配套：存储池指标只能落在存储池上，否则评估时连对象都
    # 匹配不到，规则会静默失效。配错了就退回该对象类型的默认指标。
    if spec is None or spec.internal or target_type not in spec.targets:
        metric = {"connection": "pve_link", "storage": "storage"}.get(
            target_type, "cpu"
        )
        spec = alertmetrics.METRIC_SPECS[metric]
    try:
        silence_until = max(0, int(item.get("silence_until") or 0))
    except (TypeError, ValueError):
        silence_until = 0
    severity = str(item.get("severity") or "").strip().lower()
    if severity not in SEVERITIES:
        # 空串 = 按指标自动推导（见 rule_severity）；拼错也退回自动
        severity = ""
    return {
        "id": str(item.get("id") or "").strip() or new_rule_id(),
        "name": str(item.get("name") or i18n.tr("告警规则")).strip(),
        "target_type": target_type,
        "target": str(item.get("target") or "*").strip() or "*",
        "metric": metric,
        # 阈值量纲跟着指标走：备份过期按小时、负载按倍率、预测按天，
        # 统一夹 1..100 会把 168 小时悄悄改成 100。
        "threshold": alertmetrics.clamp_threshold(metric, item.get("threshold")),
        "enabled": bool(item.get("enabled", True)),
        # 级别：空串 = 自动推导。兼容升级前的规则（没有该字段）
        "severity": severity,
        # 规则级渠道三态：默认全部继承，行为与升级前一致
        "channels": normalise_rule_channels(item.get("channels")),
        # 静默 TTL：epoch 秒，到点自动恢复，避免「关掉忘了开」
        "silence_until": silence_until,
        # 维护窗口：巡检照跑、通知不发，窗口结束自动恢复
        "maintenance": _normalise_rule_maintenance(item.get("maintenance")),
        # 规则级模板覆盖（P2）与命名模板引用（P3）
        "template": normalise_rule_template(item.get("template")),
        "template_id": str(item.get("template_id") or "").strip()[
            :TEMPLATE_LIBRARY_ID_MAX
        ],
        # 归属：新建的规则落到当前登录用户名下，已有归属原样保留
        "username": str(item.get("username") or username or "").strip()[:64],
    }


async def save_rules(rules: List[Dict[str, Any]]) -> None:
    await store.set_setting(RULES_KEY, json.dumps(rules, ensure_ascii=False))


def _merge_channel_states(
    previous: Dict[str, Any], current: Dict[str, Any]
) -> Dict[str, str]:
    """同一规则的两份副本合并渠道三态：任一份要求关闭就关闭。

    与 ``enabled`` 的「都启用才启用」同一口径：历史重复副本里只要有一份写着
    off，就不能因为另一份是 inherit 而把通知重新打开。
    """
    left = normalise_rule_channels((previous or {}).get("channels"))
    right = normalise_rule_channels((current or {}).get("channels"))
    merged: Dict[str, str] = {}
    for channel in RULE_CHANNELS:
        states = {left[channel], right[channel]}
        if "off" in states:
            merged[channel] = "off"
        elif "on" in states:
            merged[channel] = "on"
        else:
            merged[channel] = "inherit"
    return merged


def _dedupe_by_id(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按「归属 + id」合并重复条目，同一个人的同一条规则只保留一份。

    历史数据里同一条规则可能存了多份（升级前没有归属的旧条目 + 认领后的副本），
    直接拼接会让规则数每保存一次就增长一批。合并时字段取靠后提交的那份，
    ``enabled`` 取「都启用才启用」：只要有一份是停用的，结果就是停用，
    避免规则被意外重新启用。

    **归属要一起参与**：两个人各自的规则碰巧 id 相同（旧版本用毫秒时间戳当默认
    id，很容易撞）时，那是两条不同的规则，合并掉就等于悄悄删掉别人的规则。
    """
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []
    for rule in rules:
        key = (owner_of(rule), str(rule.get("id")))
        if key in merged:
            previous = merged[key]
            rule = {
                **rule,
                "enabled": bool(previous.get("enabled")) and bool(rule.get("enabled")),
                # 渠道覆盖只能收窄：任一副本 off 即 off（与 enabled 同口径）。
                "channels": _merge_channel_states(previous, rule),
            }
        else:
            order.append(key)
        merged[key] = rule
    return [merged[key] for key in order]


async def save_rules_for(rules: Any, username: str) -> List[Dict[str, Any]]:
    """保存规则集合：整体替换 ``username`` 名下的规则，别人的原样保留。

    列表里出现的他人规则一律忽略（以库里为准），既防止越权改别人的规则，也避免
    管理员页面长时间未刷新就把别人新加的规则冲掉。

    同 id 的库中旧条目要被本次提交「取代」而不是并存：升级前的规则没有归属，
    提交时会被认领到当前用户名下，若库里的无主副本继续保留，每保存一次就会多出
    一批同名规则（且副本不受停用影响，照样参与检测）。最后按 id 兜底去重，
    顺带清掉历史遗留的重复份。

    **一次提交里的 id 必须互不相同**：id 是「一条规则」的身份，两条内容不同、
    id 相同的规则（老客户端 / 脚本不带 id 时由毫秒时间戳生成，参见
    :func:`new_rule_id`）如果原样落库，会被上面的去重逻辑合并成一条 ——
    表现就是「给多台虚拟机各配一条规则，只有一台会告警」。这里给撞 id 的那条
    补一个新 id（是两条不同的规则，不是同一条的副本），并且不碰别人的同名 id。

    **旧客户端不认识的字段要保留**：规则列表是整表替换，而升级前的页面不会带
    ``channels`` / ``template`` 这些新字段。提交里**没出现**的覆盖字段按「本次
    不修改」处理，从库里同 id 的旧条目补齐；显式传 ``null`` / 默认值才表示重置。
    否则打开一个旧标签页点一次保存，就会把所有规则级开关悄悄抹掉。
    """
    items = [item for item in rules if isinstance(item, dict)] if isinstance(rules, list) else []
    existing = await load_rules()
    by_key: Dict[Tuple[str, str], Dict[str, Any]] = {
        (owner_of(rule), str(rule.get("id"))): rule for rule in existing
    }
    # 别人的规则占用的 id。升级前无主的条目算「我的」：它本来就是这条规则的旧副本，
    # 本次提交要取代它（见下面的 others 过滤），不能因此给规则换一个新 id。
    foreign_ids = {
        str(rule.get("id"))
        for rule in existing
        if owner_of(rule) and owner_of(rule) != username
    }
    used: set = set()
    incoming: List[Dict[str, Any]] = []
    for item in items:
        rid = str(item.get("id") or "").strip()
        previous = by_key.get((username, rid)) or by_key.get(("", rid))
        merged_item = dict(item)
        if previous:
            # 旧客户端 / 未升级的脚本：没带的覆盖字段沿用库里的值
            for field in (
                "severity",
                "channels",
                "silence_until",
                "maintenance",
                "template",
                "template_id",
            ):
                if field not in merged_item and field in previous:
                    merged_item[field] = previous[field]
        rule = normalise_rule(merged_item, username)
        rid = str(rule.get("id"))
        if rid in used or rid in foreign_ids:
            rule["id"] = new_rule_id()
        used.add(str(rule["id"]))
        incoming.append(rule)
    own = [{**rule, "username": username} for rule in incoming if owner_of(rule) == username]
    own_ids = {str(rule.get("id")) for rule in own}
    others = [
        rule
        for rule in existing
        if owner_of(rule) != username
        and not (owner_of(rule) == "" and str(rule.get("id")) in own_ids)
    ]
    merged = _dedupe_by_id(others + own)
    await save_rules(merged)
    return merged


def valid_webhook(url: str) -> bool:
    """只接受 http(s) 的完整 URL，避免把无效地址加密存进库里。"""
    if not url:
        return True
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def mask_webhook(url: str) -> str:
    """Webhook 打码：保留域名与路径结构，只隐藏最后一段令牌。"""
    if not url:
        return ""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return crypto.mask(url)
    segments = [seg for seg in parts.path.split("/") if seg]
    if segments:
        segments[-1] = crypto.mask(segments[-1], 4, 4)
    path = "/" + "/".join(segments) if segments else ""
    return parts.scheme + "://" + parts.netloc + path


async def _persist_feishu(
    cfg: Dict[str, Any], keep: Optional[Dict[str, str]] = None, owner: str = ""
) -> None:
    """把明文配置加密后写入该用户的 key；``keep`` 里的字段按原样保留。"""
    preserved = keep or {}
    stored = dict(cfg)
    for key in SENSITIVE_KEYS:
        stored[key] = preserved.get(key) or crypto.encrypt(str(cfg.get(key) or ""))
    await store.set_setting(feishu_key(owner), json.dumps(stored, ensure_ascii=False))


async def load_feishu(owner: str = "") -> Dict[str, Any]:
    """读取某个用户的飞书通知配置并解密敏感字段；历史明文会自动迁移为密文。"""
    raw = await store.get_setting(feishu_key(owner))
    if raw is None and owner and owner == await store.first_admin_username():
        # 升级前的那份全局配置继续对管理员生效，直到他重新保存
        raw = await store.get_setting(LEGACY_FEISHU_KEY)
    cfg = dict(DEFAULT_FEISHU)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                cfg.update(data)
        except ValueError:
            pass
    plaintext_found = False
    unreadable: Dict[str, str] = {}
    for key in SENSITIVE_KEYS:
        value = str(cfg.get(key) or "")
        if not value:
            continue
        if crypto.is_encrypted(value):
            plain = crypto.decrypt(value)
            if plain:
                cfg[key] = plain
            else:
                # 密文解不开（如 secret_key 被更换）：按未配置处理，但保留原密文
                logger.warning("飞书配置 %s 解密失败，请检查 secret_key 是否被更换", key)
                cfg[key] = ""
                unreadable[key] = value
        else:
            plaintext_found = True
    if plaintext_found:
        try:
            await _persist_feishu(cfg, keep=unreadable, owner=owner)
            logger.info("已将历史明文的飞书通知配置加密存储")
        except Exception:  # pragma: no cover - 迁移失败不影响读取
            logger.exception("飞书通知配置加密迁移失败")
    return cfg


async def save_feishu(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存某个用户的飞书配置：敏感字段加密落库，空值表示沿用旧值。"""
    current = await load_feishu(owner)
    try:
        cooldown = int(raw.get("cooldown") or 600)
    except (TypeError, ValueError):
        cooldown = 600

    webhook = str(raw.get("webhook") or "").strip()
    if not webhook and not raw.get("webhook_clear"):
        webhook = str(current.get("webhook") or "")
    secret = str(raw.get("secret") or "").strip()
    if not secret and not raw.get("secret_clear"):
        secret = str(current.get("secret") or "")

    if not valid_webhook(webhook):
        raise FeishuConfigError(i18n.tr("Webhook 地址需要是完整的 http(s) 链接"))

    cfg = {
        "webhook": webhook,
        "secret": secret,
        "enabled": bool(raw.get("enabled", True)),
        "cooldown": max(60, cooldown),
        # 这里的空串是**有效值**（= 用站点名称），不像 webhook / secret 那样
        # 表示「不改」——「清掉自定义标题」正是用户会做的动作
        "title": _clean_title(raw.get("title")),
    }
    await _persist_feishu(cfg, owner=owner)
    return cfg


def _clean_title(value: Any) -> str:
    """告警卡片标题里的名字：去空白、限长；空串 = 用面板名称。"""
    return str(value or "").strip()[:MAX_TITLE_BRAND]


async def resolve_title_brand(cfg: Dict[str, Any]) -> str:
    """卡片标题里的名字：用户填的优先，留空用「设置 → 站点信息」的面板名称。

    之所以收口成一个函数：告警卡片由 alerting / sshguard / portguard /
    backupguard / sshremote 五处拼出来，标题里都写死着 ``DEFAULT_TITLE_BRAND``，
    改名只能在这一处做。
    """
    custom = _clean_title((cfg or {}).get("title"))
    if custom:
        return custom
    try:
        info = await site.get_site_info()
        name = _clean_title(info.get("name"))
        return name or DEFAULT_TITLE_BRAND
    except Exception:  # 站点信息读不到，不该让告警发不出去
        logger.warning("读取站点名称失败，卡片标题回落内置名", exc_info=True)
        return DEFAULT_TITLE_BRAND


def _apply_title_brand(card: Dict[str, Any], brand: str) -> Dict[str, Any]:
    """把卡片大标题里的产品名换成 ``brand``。没命中就原样返回，且不改动入参。"""
    if not brand or brand == DEFAULT_TITLE_BRAND:
        return card
    header = card.get("header")
    if not isinstance(header, dict):
        return card
    title = header.get("title")
    if not isinstance(title, dict):
        return card
    content = str(title.get("content") or "")
    if DEFAULT_TITLE_BRAND not in content:
        return card
    return {
        **card,
        "header": {
            **header,
            "title": {
                **title,
                "content": content.replace(DEFAULT_TITLE_BRAND, brand),
            },
        },
    }


# ------------------------------------------------------- 通用 Webhook（按用户）
def webhook_key(owner: str) -> str:
    """通用 Webhook 配置的存储 key：每个用户各自一份。"""
    return WEBHOOK_KEY_PREFIX + str(owner or "")


async def _persist_webhook(
    cfg: Dict[str, Any], keep: Optional[Dict[str, str]] = None, owner: str = ""
) -> None:
    """与飞书配置同一套：地址与签名密钥加密后再落库。"""
    preserved = keep or {}
    stored = dict(cfg)
    for key in SENSITIVE_KEYS:
        stored[key] = preserved.get(key) or crypto.encrypt(str(cfg.get(key) or ""))
    await store.set_setting(webhook_key(owner), json.dumps(stored, ensure_ascii=False))


async def load_webhook(owner: str = "") -> Dict[str, Any]:
    """读取某个用户的通用 Webhook 配置并解密敏感字段。"""
    cfg = dict(DEFAULT_WEBHOOK)
    raw = await store.get_setting(webhook_key(owner))
    if not raw:
        return cfg
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("通用 Webhook 配置不是合法 JSON，已忽略（owner=%s）", owner or "-")
        return cfg
    if not isinstance(data, dict):
        return cfg

    unreadable: Dict[str, str] = {}
    plaintext_found = False
    for field, value in data.items():
        if field not in cfg:
            continue
        if field in SENSITIVE_KEYS and isinstance(value, str) and value:
            if crypto.is_encrypted(value):
                plain = crypto.decrypt(value)
                if not plain:
                    # 密钥换了之类的解不开：保留密文，别把配置写坏
                    unreadable[field] = value
                    continue
                cfg[field] = plain
            else:
                cfg[field] = value
                plaintext_found = True
        else:
            cfg[field] = value

    if plaintext_found:
        try:
            await _persist_webhook(cfg, keep=unreadable, owner=owner)
            logger.info("已将历史明文的通用 Webhook 配置加密存储")
        except Exception:  # pragma: no cover - 迁移失败不影响读取
            logger.exception("通用 Webhook 配置加密迁移失败")
    return cfg


async def save_webhook(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存通用 Webhook 配置。

    与飞书配置同一约定：敏感字段留空 = 沿用旧值，要清除得显式带 ``*_clear``。
    """
    current = await load_webhook(owner)

    webhook = str(raw.get("webhook") or "").strip()
    if not webhook and not raw.get("webhook_clear"):
        webhook = str(current.get("webhook") or "")
    secret = str(raw.get("secret") or "").strip()
    if not secret and not raw.get("secret_clear"):
        secret = str(current.get("secret") or "")
    sign_secret = str(raw.get("sign_secret") or "").strip()
    if not sign_secret and not raw.get("sign_secret_clear"):
        sign_secret = str(current.get("sign_secret") or "")

    if not valid_webhook(webhook):
        raise WebhookConfigError(i18n.tr("Webhook 地址需要是完整的 http(s) 链接"))
    if webhook:
        # 保存前就拦：内网 / 回环地址存进去之后，后台告警会反复替租户探测它
        try:
            await ssrfguard.assert_url_allowed(webhook)
        except ssrfguard.TargetBlocked as exc:
            raise WebhookConfigError(
                i18n.tr("Webhook 地址不被允许：") + str(exc)
            ) from exc

    template = str(raw.get("template") or "").strip()
    if template:
        _validate_template(template)

    try:
        cooldown = int(raw.get("cooldown") or 600)
    except (TypeError, ValueError):
        cooldown = 600

    cfg = {
        "webhook": webhook,
        "secret": secret,
        "sign_secret": sign_secret,
        "enabled": bool(raw.get("enabled", False)),
        "cooldown": max(60, cooldown),
        "template": template,
        "headers": str(raw.get("headers") or "").strip(),
    }
    # 请求头是 JSON 对象文本；不合法就拒掉，别等到发告警时才发现
    if cfg["headers"]:
        try:
            parsed = json.loads(cfg["headers"])
        except (TypeError, ValueError) as exc:
            raise WebhookConfigError(
                i18n.tr("自定义请求头需要是合法的 JSON 对象")
            ) from exc
        if not isinstance(parsed, dict):
            raise WebhookConfigError(
                i18n.tr('自定义请求头需要是 JSON 对象（形如 {"Key":"value"}）')
            )

    await _persist_webhook(cfg, owner=owner)
    return cfg


def _validate_template(template: str) -> None:
    """模板必须是合法 JSON（占位符先替换成空串再解析）。

    提前拦住：模板写坏了却要等到真出告警时才发现通知发不出去，代价太高。
    """
    probe = _PLACEHOLDER_RE.sub("", template)
    try:
        json.loads(probe)
    except (TypeError, ValueError) as exc:
        raise WebhookConfigError(
            i18n.tr(
                "请求体模板不是合法 JSON（占位符会替换成文本，其余部分需符合 JSON 语法）"
            )
        ) from exc


def render_webhook_body(template: str, context: Dict[str, Any]) -> str:
    """把 ``{{占位符}}`` 替换成实际值，返回请求体文本。

    替换值按 **JSON 字符串字面量** 转义：模板里的占位符总是写在引号内，而对象名、
    详情这类内容可能自带引号或反斜杠（``web-01"``、``C:\\data``）。不转义的话轻则
    请求体非法、渠道端 400，重则直接改掉了整段 JSON 的结构。
    """
    source = template or DEFAULT_WEBHOOK_TEMPLATE

    def substitute(match: "re.Match[str]") -> str:
        value = context.get(match.group(1))
        if value is None:
            return ""
        # json.dumps 会带上首尾引号，去掉它们把引号留给模板自己
        return json.dumps(str(value), ensure_ascii=False)[1:-1]

    return _PLACEHOLDER_RE.sub(substitute, source)


def webhook_signature(secret: str, ts: int, body: str) -> str:
    """``HMAC-SHA256(secret, f"{ts}\\n{body}")`` 的十六进制摘要。

    把时间戳一起签进去（而不是只签 body）：否则抓到一次请求就能无限重放。
    接收端应先校验时间戳在可接受窗口内，再比对签名。
    """
    message = f"{ts}\n{body}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def dingtalk_signed_url(url: str, secret: str) -> str:
    """按钉钉机器人「加签」规则给 Webhook URL 追加 timestamp + sign。

    钉钉要求签名放在查询参数里（每请求重算），这是通用模板表达不了的部分；
    单独抽出来，只有配置了 ``sign_secret`` 才会走到。
    """
    ts = str(int(time.time() * 1000))
    sign = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            f"{ts}\n{secret}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={quote_plus(sign)}"


def _parse_extra_headers(raw: str) -> Dict[str, str]:
    """自定义请求头（JSON 对象文本）→ dict；解析失败当作没有。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


async def send_webhook(
    title: str,
    text: str,
    context: Optional[Dict[str, Any]] = None,
    owner: str = "",
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """把一条告警投递到用户配置的通用 Webhook。

    ``cfg`` 可由调用方预先读好传进来（一轮评估里多个规则共用同一份配置，
    省掉每告警一次库读）。
    """
    config = cfg if cfg is not None else await load_webhook(owner)
    if not config.get("enabled"):
        return False, i18n.tr("未启用通用 Webhook")

    url = str(config.get("webhook") or "")
    if not url:
        return False, i18n.tr("未配置通用 Webhook 地址")
    if not valid_webhook(url):
        return False, i18n.tr("Webhook 地址不是合法的 http(s) 链接")
    # Webhook 是用户自由填写的出站地址：不拦内网 / 回环，面板就成了租户的内网
    # 探测器（且「测试」会把对端响应当成错误文案回显）。公网地址照常可用，
    # 内网目标需要管理员写进 CONNECTION_TEST_ALLOW_TARGETS 白名单。
    try:
        await ssrfguard.assert_url_allowed(url)
    except ssrfguard.TargetBlocked as exc:
        return False, i18n.tr("Webhook 地址不被允许：") + str(exc)

    sign_secret = str(config.get("sign_secret") or "")
    if sign_secret:
        url = dingtalk_signed_url(url, sign_secret)

    payload = dict(context or {})
    payload.setdefault("level", "alarm")
    payload.setdefault("title", title)
    payload.setdefault("text", text)
    payload.setdefault("time", _now_text())

    body = render_webhook_body(str(config.get("template") or ""), payload)

    headers: Dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
    headers.update(_parse_extra_headers(str(config.get("headers") or "")))
    headers.setdefault("X-Panel-Event", "alert")

    secret = str(config.get("secret") or "")
    if secret:
        ts = int(time.time())
        headers["X-Panel-Timestamp"] = str(ts)
        headers["X-Panel-Signature"] = "sha256=" + webhook_signature(secret, ts, body)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                url, content=body.encode("utf-8"), headers=headers
            )
    except httpx.HTTPError as exc:
        return False, i18n.tr("发送失败：") + str(exc)

    if resp.status_code >= 300:
        # 只回状态码：把对端响应体拼进错误文案，等于给「测试」按钮装了一个
        # 可读内网接口内容的回显通道（PVE-SSRF-002）。
        return False, "HTTP " + str(resp.status_code)
    return True, i18n.tr("已发送")


# ------------------------------------------------------- 告警邮件通道（按用户）
class AlertEmailConfigError(ValueError):
    """告警邮件配置不合法。"""


async def load_alert_email(owner: str = "") -> Dict[str, Any]:
    """某个用户的告警邮件配置。

    收件人是**明文**存的不加密：它不算密钥，而且用户自己要看得到自己填了什么。
    真正敏感的是发信用的 SMTP 密码，那是全局配置，见 :mod:`app.mailer`。
    """
    cfg = dict(DEFAULT_ALERT_EMAIL)
    raw = await store.get_setting(alert_email_key(owner))
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            cfg.update(parsed)

    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["recipients"] = ",".join(mailer.recipients_of(cfg.get("recipients")))
    cfg["interval"] = _non_negative_int(
        cfg.get("interval"), int(DEFAULT_ALERT_EMAIL["interval"])
    )
    cfg["max_repeats"] = _non_negative_int(
        cfg.get("max_repeats"), int(DEFAULT_ALERT_EMAIL["max_repeats"])
    )
    return cfg


def _non_negative_int(value: Any, fallback: int) -> int:
    """把界面传来的秒数 / 次数归一成非负整数；空值或脏值退回默认。

    「0」是有含义的取值（0 间隔 = 只提醒首次、0 次数 = 不限），所以**不能**
    按 falsy 处理 —— 空串 / None 才算没填。
    """
    if value is None or value == "":
        return max(0, fallback)
    try:
        num = int(value)
    except (TypeError, ValueError):
        return max(0, fallback)
    return max(0, num)


async def save_alert_email(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存某个用户的告警邮件配置。收件人留空 = 用账号邮箱。"""
    recipients = mailer.recipients_of(raw.get("recipients"))
    for item in recipients:
        if "@" not in item:
            raise AlertEmailConfigError(
                i18n.tr("收件地址格式不正确：") + item
            )

    cfg = {
        "enabled": bool(raw.get("enabled")),
        "recipients": ",".join(recipients),
        "interval": _non_negative_int(
            raw.get("interval"), int(DEFAULT_ALERT_EMAIL["interval"])
        ),
        "max_repeats": _non_negative_int(
            raw.get("max_repeats"), int(DEFAULT_ALERT_EMAIL["max_repeats"])
        ),
    }
    await store.set_setting(
        alert_email_key(owner), json.dumps(cfg, ensure_ascii=False)
    )
    return cfg


async def resolve_email_recipients(owner: str) -> List[str]:
    """这条告警实际该发给谁：填了收件地址就用它，否则退回账号邮箱。

    租户管理员可在租户设置里打开「告警抄送本租户管理员」：打开后把本租户管理
    员的邮箱一并附上（去重）。凭据与 SMTP 发件人仍是平台级，租户不能覆盖。
    """
    cfg = await load_alert_email(owner)
    if not cfg.get("enabled"):
        return []
    explicit = mailer.recipients_of(cfg.get("recipients"))
    targets = list(explicit)
    if not targets and owner:
        record = await store.get_user(owner) or {}
        targets = mailer.recipients_of(record.get("email"))
    if owner and await tenantprefs.notify_admins_for(owner):
        tenant = str((await store.get_user(owner) or {}).get("tenant_id") or "")
        for email in await tenantprefs.tenant_admin_emails(tenant):
            if email not in targets:
                targets.append(email)
    return targets


async def send_alert_email(
    owner: str, title: str, text: str
) -> Tuple[bool, str]:
    """把一条告警 / 恢复通知发到该用户的收件箱。"""
    targets = await resolve_email_recipients(owner)
    if not targets:
        return False, i18n.tr("未配置收件地址")

    cfg = await mailer.load_mail()
    if not mailer.is_configured(cfg):
        return False, i18n.tr("SMTP 未配置")

    lines = [line for line in text.splitlines() if line.strip()]
    subject, body, html = mailer.alert_mail(title, lines)
    return await mailer.send_mail(targets, subject, body, html=html, cfg=cfg)


# ------------------------------------------------------- 通知内容模板（按用户）
def template_key(owner: str) -> str:
    """通知模板的存储 key：每个用户各自一份（与告警邮件收件人同一口径）。"""
    return ALERT_TEMPLATE_KEY_PREFIX + str(owner or "")


async def load_alert_template(owner: str = "") -> Dict[str, Any]:
    """读取某个用户的通知模板；没配过 / 存坏了都回落默认（= 内置文案）。

    body / feishu 返回按指标分页签的字典（见 :data:`TEMPLATE_METRICS`），
    旧格式（整段字符串）在读取时平铺到每个页签。
    """
    cfg = dict(DEFAULT_ALERT_TEMPLATE)
    raw = await store.get_setting(template_key(owner))
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            if "enabled" in parsed:
                cfg["enabled"] = parsed["enabled"]
            if "subject" in parsed:
                cfg["subject"] = parsed["subject"]
            for field in ("body", "feishu", *TEMPLATE_RECOVERY_FIELDS):
                if field in parsed:
                    cfg[field] = parsed[field]
    return {
        "enabled": bool(cfg.get("enabled")),
        "subject": str(cfg.get("subject") or "").strip()[:200],
        "body": _template_sections(cfg.get("body")),
        "feishu": _template_sections(cfg.get("feishu")),
        "recovery_subject": str(cfg.get("recovery_subject") or "").strip()[:200],
        "recovery_body": str(cfg.get("recovery_body") or "").strip()[:4000],
        "recovery_feishu": str(cfg.get("recovery_feishu") or "").strip()[:4000],
    }


async def save_alert_template(raw: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """保存模板。某页签留空 = 该页签继续往下一层回落（不是「清空通知内容」）。

    body / feishu 按「指标例外 → 资源域 → 来源族 → ``*`` 兜底」分页签
    （见 :data:`TEMPLATE_METRICS` / :data:`TEMPLATE_DOMAINS` /
    :data:`TEMPLATE_SOURCE_FAMILIES`），另有恢复通知的三个独立字段。前端只传
    部分页签时其余页签沿用库里现值，不会被静默清空；旧客户端整段字符串上传时
    按升级前语义平铺到所有页签。
    """
    incoming = raw or {}
    current = await load_alert_template(owner)
    cfg: Dict[str, Any] = {
        "enabled": bool(incoming.get("enabled")),
        "subject": str(incoming.get("subject") or "").strip()[:200],
    }
    for field in TEMPLATE_RECOVERY_FIELDS:
        # 未携带该字段的旧客户端：沿用库里现值，别把恢复措辞静默清空；
        # 显式传空串才是「清空，回到沿用告警模板」。
        if field not in incoming:
            cfg[field] = current[field]
            continue
        limit = 200 if field == "recovery_subject" else 4000
        cfg[field] = str(incoming.get(field) or "").strip()[:limit]
    for field in ("body", "feishu"):
        value = incoming.get(field)
        if isinstance(value, dict):
            sections = dict(current[field])
            for name, text in value.items():
                if str(name) in sections:
                    sections[str(name)] = str(text or "")[:4000]
            cfg[field] = sections
        elif isinstance(value, str):
            cfg[field] = _template_sections(value)
        else:
            cfg[field] = dict(current[field])
    await store.set_setting(template_key(owner), json.dumps(cfg, ensure_ascii=False))
    return cfg


# ------------------------------------------------------- 命名模板库（P3）
def template_library_key(owner: str) -> str:
    return TEMPLATE_LIBRARY_PREFIX + str(owner or "")


def _normalise_library_variant(raw: Any) -> Dict[str, Any]:
    item = raw if isinstance(raw, dict) else {}
    return {
        "subject": str(item.get("subject") or "").strip()[:200],
        "body": _template_sections(item.get("body")),
        "feishu": _template_sections(item.get("feishu")),
        "recovery_subject": str(item.get("recovery_subject") or "").strip()[:200],
        "recovery_body": str(item.get("recovery_body") or "").strip()[:4000],
        "recovery_feishu": str(item.get("recovery_feishu") or "").strip()[:4000],
    }


def _normalise_library_scopes(raw: Any) -> List[str]:
    """命名模板的适用域标签：只接受注册表里的 id，未知值丢弃（不限制复用）。"""
    values = raw if isinstance(raw, list) else []
    out: List[str] = []
    for item in values:
        scope = str(item or "").strip()
        if scope in TEMPLATE_LIBRARY_SCOPES and scope not in out:
            out.append(scope)
    return out[:len(TEMPLATE_LIBRARY_SCOPES)]


def _normalise_library_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """一条命名模板；没有 id / 名称的一律丢弃（避免界面上出现空白项）。"""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:TEMPLATE_LIBRARY_NAME_MAX]
    if not name:
        return None
    entry_id = str(raw.get("id") or "").strip()[:TEMPLATE_LIBRARY_ID_MAX]
    if not entry_id:
        entry_id = uuid.uuid4().hex
    variants_raw = raw.get("variants") if isinstance(raw.get("variants"), dict) else {}
    variants = {
        i18n.LANG_ZH: _normalise_library_variant(
            variants_raw.get(i18n.LANG_ZH) or variants_raw.get("zh")
        ),
        i18n.LANG_EN: _normalise_library_variant(
            variants_raw.get(i18n.LANG_EN) or variants_raw.get("en")
        ),
    }
    # 空模板没有意义：两个语言都没有任何正文/主题时直接丢弃
    if not any(
        variant["subject"]
        or any(variant["body"].values())
        or any(variant["feishu"].values())
        or variant["recovery_subject"]
        or variant["recovery_body"]
        or variant["recovery_feishu"]
        for variant in variants.values()
    ):
        return None
    try:
        updated_at = int(raw.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    # 旧库条目没有 enabled：默认启用，升级后行为不变。
    # 停用只影响规则页的可选清单；已引用该模板的规则继续按原模板发送。
    enabled = True if raw.get("enabled") is None else bool(raw.get("enabled"))
    return {
        "id": entry_id,
        "name": name,
        "variants": variants,
        # 适用域标签：只用于筛选/提示，规则仍可引用任意模板
        "scopes": _normalise_library_scopes(raw.get("scopes")),
        "enabled": enabled,
        "updated_at": updated_at or int(time.time()),
    }


async def load_template_library(owner: str = "") -> List[Dict[str, Any]]:
    raw = await store.get_setting(template_library_key(owner))
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("命名模板库不是合法 JSON，已按空库处理")
        return []
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for item in data:
        entry = _normalise_library_entry(item)
        if entry and entry["id"] not in seen:
            seen.add(entry["id"])
            out.append(entry)
        if len(out) >= TEMPLATE_LIBRARY_MAX:
            break
    return out


async def save_template_library(raw: Any, owner: str = "") -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw if isinstance(raw, list) else []:
        entry = _normalise_library_entry(item)
        if entry and entry["id"] not in seen:
            seen.add(entry["id"])
            entries.append(entry)
        if len(entries) >= TEMPLATE_LIBRARY_MAX:
            break
    await store.set_setting(
        template_library_key(owner), json.dumps(entries, ensure_ascii=False)
    )
    return entries


def library_variant(
    entry: Optional[Dict[str, Any]], language: str = ""
) -> Optional[Dict[str, Any]]:
    """按语言取库模板变体；没有对应语言时回落另一种语言。

    回落而不是「没有就退回内置」：管理员只写了中文模板时，英文收件人至少还能
    看到内容（哪怕语言不对），比收到一条完全没定制的内置文案更接近本意。
    """
    if not isinstance(entry, dict):
        return None
    variants = entry.get("variants") if isinstance(entry.get("variants"), dict) else {}
    lang = i18n.normalize(language) or i18n.current_language()
    order = [lang, i18n.LANG_ZH, i18n.LANG_EN]
    for key in order:
        variant = variants.get(key)
        if not isinstance(variant, dict):
            continue
        if (
            str(variant.get("subject") or "").strip()
            or any(_template_sections(variant.get("body")).values())
            or any(_template_sections(variant.get("feishu")).values())
            or str(variant.get("recovery_subject") or "").strip()
            or str(variant.get("recovery_body") or "").strip()
            or str(variant.get("recovery_feishu") or "").strip()
        ):
            return variant
    return None


def merge_templates(*layers: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """按层合并模板：后面的层覆盖前面层的非空字段。

    **字段级**而不是整份覆盖：规则只改了邮件正文时，用户模板里的飞书卡片仍然
    生效；反过来也一样。空字符串表示「这一层不管这个字段」，继续用下一层。
    """
    merged: Dict[str, Any] = {
        "enabled": False,
        "subject": "",
        "body": {name: "" for name in _TEMPLATE_SECTIONS},
        "feishu": {name: "" for name in _TEMPLATE_SECTIONS},
        "recovery_subject": "",
        "recovery_body": "",
        "recovery_feishu": "",
    }
    for layer in layers:
        if not isinstance(layer, dict) or not layer.get("enabled"):
            continue
        merged["enabled"] = True
        subject = str(layer.get("subject") or "").strip()
        if subject:
            merged["subject"] = subject[:200]
        for field in TEMPLATE_RECOVERY_FIELDS:
            text = str(layer.get(field) or "").strip()
            if text:
                merged[field] = text[: 200 if field == "recovery_subject" else 4000]
        for field in ("body", "feishu"):
            sections = _template_sections(layer.get(field))
            for name, text in sections.items():
                if str(text or "").strip():
                    merged[field][name] = str(text)[:4000]
    return merged


def compose_rule_template(
    rule: Optional[Dict[str, Any]],
    user_template: Optional[Dict[str, Any]],
    library_entry: Optional[Dict[str, Any]] = None,
    language: str = "",
    overrides_enabled: bool = True,
) -> Dict[str, Any]:
    """规则最终模板：用户模板 → 命名库模板 → 规则内联模板（后者覆盖前者）。

    规则内联模板放在最后，是因为它离「这条规则」最近、意图最明确；命名库模板
    由规则引用，优先级高于用户默认模板 —— 引用本身就是一个显式选择。

    ``overrides_enabled=False``（管理员回滚）时只保留用户默认模板：规则内联模板
    与模板库引用一并忽略，但配置原样留在库里，重新打开即恢复。
    """
    layers: List[Optional[Dict[str, Any]]] = [user_template]
    if overrides_enabled and rule and rule.get("template_id"):
        variant = library_variant(library_entry, language)
        if variant:
            layers.append({**variant, "enabled": True})
    inline = (rule or {}).get("template")
    if overrides_enabled and isinstance(inline, dict):
        layers.append(inline)
    return merge_templates(*layers)


async def preview_rule_template(
    rule: Dict[str, Any],
    owner: str,
    library_entry: Optional[Dict[str, Any]] = None,
    level: str = "alarm",
) -> Dict[str, Any]:
    """按规则当前配置渲染一份**样例**，不投递、不落库。

    与真实告警共用 :func:`compose_rule_template` 与 :func:`render_alert_template`：
    预览看到的就是保存后会发出的样子，避免「预览挺好、真发出去不一样」。

    ``level="recovery"`` 时按恢复通知字段渲染（留空则继续用告警页签），
    模板页上的「恢复通知」预览与实际投递走同一套判断。
    """
    is_recovery = str(level or "") == "recovery"
    language = i18n.normalize(await resolve_language(owner)) or i18n.current_language()
    with i18n.use_language(language):
        template = compose_rule_template(
            rule,
            await load_alert_template(owner),
            library_entry,
            language,
            overrides_enabled=await load_rule_overrides(),
        )
        metric = str(rule.get("metric") or "cpu")
        metric_label = i18n.tr(METRIC_LABELS.get(metric, metric))
        severity = rule_severity(rule)
        state_metric = metric in STATE_METRICS
        target = SAMPLE_TARGET
        kind = i18n.pick("虚拟机", "VM")
        title = (
            i18n.tr("恢复测试：") if is_recovery else i18n.tr("告警测试：")
        ) + target
        text = (
            i18n.pick(
                f"虚拟机 {target} 的{metric_label}已恢复。",
                f"VM {target}: {metric_label} recovered.",
            )
            if is_recovery
            else i18n.pick(
                f"虚拟机 {target} 的{metric_label}触发告警。",
                f"VM {target}: {metric_label} alert.",
            )
        )
        values: Dict[str, Any] = {
            "level": "recovery" if is_recovery else "alarm",
            "severity": i18n.tr(SEVERITY_LABELS[severity]),
            "title": title,
            "text": text,
            "rule": str(rule.get("name") or ""),
            "kind": kind,
            "target": target,
            "target_type": str(rule.get("target_type") or "vm"),
            "metric": metric_label,
            "metric_key": metric,
            "value": "" if state_metric else "88.0",
            "threshold": "" if state_metric else alertmetrics.threshold_number(metric, 80),
            "unit": "" if state_metric else alertmetrics.unit_suffix(metric),
            "used": "" if metric not in ("mem", "disk") else "12.3 GB",
            "total": "" if metric not in ("mem", "disk") else "16.0 GB",
            "node": "pve-1",
            "vmid": "100",
            "status": i18n.pick("运行中", "running"),
            "ip": "10.0.0.50",
            "time": _now_text(),
        }
        source = resource_domain(metric)
        subject_tpl = (
            str(template.get("recovery_subject") or "") if is_recovery else ""
        ) or template["subject"]
        body_tpl = (
            str(template.get("recovery_body") or "").strip() if is_recovery else ""
        ) or _template_section_user(template["body"], metric, source)
        feishu_tpl = (
            str(template.get("recovery_feishu") or "").strip() if is_recovery else ""
        ) or _template_section_user(template["feishu"], metric, source)
        # 内置文案与真实投递同一份：预览里看到的默认措辞，保存后发出去也是它。
        builtin = builtin_template_section(metric, source, is_recovery)
        # 分类页签没写时先用内置文案；内置文案为空时保持留空（来源族的飞书继续
        # 用字段卡片），只有该指标压根没有内置文案的才退到「*」兜底。
        if not body_tpl:
            body_tpl = (
                str(builtin.get("body") or "")
                if builtin
                else _template_section(template["body"], metric, source)
            )
        if not feishu_tpl:
            feishu_tpl = (
                str(builtin.get("feishu") or "")
                if builtin
                else _template_section(template["feishu"], metric, source)
            )
        subject = (
            render_alert_template(subject_tpl, values) if template["enabled"] else ""
        ) or (render_alert_template(builtin.get("subject") or "", values) if builtin else "")
        subject = subject or title
        body = ""
        feishu = ""
        if template["enabled"]:
            body = render_alert_template(body_tpl or "", values)
            feishu = render_alert_template(feishu_tpl or "", values)
        if builtin:
            body = body or render_alert_template(builtin.get("body") or "", values)
            feishu = feishu or render_alert_template(
                builtin.get("feishu") or "", values
            )
        return {
            "subject": subject,
            "text": body or text,
            "feishu": feishu,
            "severity": severity,
            "template_enabled": bool(template["enabled"]),
        }


def render_alert_template(text: str, values: Dict[str, Any]) -> str:
    """把 ``{变量}`` 换成实际值；不认识的变量原样留着。

    留着而不是抹成空串，是为了让人一眼看出「这个变量名拼错了」—— 静默变空白
    的话，邮件里只会少一行，谁也不会去查模板。

    一行里引用的**已知变量全部为空**时，整行省略：模板是给内存告警写的，
    CPU 告警也照发的话，「内存：{used} / {total}」就会渲染成「内存： /」，
    与其留一排空心字段，不如把不适用的行整行拿掉（见 ALERT_TEMPLATE_PLACEHOLDERS
    的取值说明 —— {used}/{total} 只有内存与磁盘告警有值）。
    """
    if not text:
        return ""

    def replace(match: "re.Match[str]") -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        value = values.get(key)
        return "" if value is None else str(value)

    lines: List[str] = []
    for line in str(text).splitlines():
        keys = [key for key in _ALERT_VAR_RE.findall(line) if key in values]
        if keys and all(not str(values.get(key) or "").strip() for key in keys):
            continue
        lines.append(_ALERT_VAR_RE.sub(replace, line))
    return "\n".join(lines)


#: 正文里单独成行写这三个字符，就是一条分隔线（飞书卡片的 ``hr``）。
#:
#: 只替换正文时，模板渲染出来是一整块 ``div`` —— 主数字、事实、建议糊在一起，
#: 卡片看起来像一段没排版的文字。给一个极简的标记，写模板的人就能把「结论 /
#: 事实 / 建议」分成几段；比让每个人去拼 fields 更省事，也不用把卡片结构
#: 暴露成一套变量。
CARD_DIVIDER = "---"

#: 正文里的「键 :: 值」行，连续几行会合并成一块**两列字段**（飞书 ``fields``）。
#:
#: 为什么需要它：一串「服务端：xxx」「告警规则：yyy」竖排下来，标签长短不一，
#: 冒号对不齐，手机上还要多滑两屏。``fields`` 是飞书原生的两列布局 —— 宽屏
#: 两列并排、窄屏自动堆叠成单列，这正是「不同终端都要好读」的做法，而且它是
#: 卡片 1.0 就有的结构，不像 ``column_set`` 那样在老客户端整块不渲染。
#:
#: 用 ``::`` 而不是 ``:``：中英文文案里的冒号太常见（「服务端：」），拿它当
#: 分隔符会把普通句子误判成字段行。
CARD_FIELD_SEP = "::"


def _card_field_pair(line: str) -> Optional[tuple]:
    """``键 :: 值`` → ``(键, 值)``；不是字段行就返回 None。"""
    if CARD_FIELD_SEP not in line:
        return None
    name, _, value = line.partition(CARD_FIELD_SEP)
    name = name.strip()
    value = value.strip()
    if not name or not value:
        return None
    return name, value


def _card_fields_block(pairs: List[tuple]) -> Dict[str, Any]:
    """两列字段块：标签灰、值加粗，视觉权重统一（与卡片其余部分同一套）。"""
    return {
        "tag": "div",
        "fields": [
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"<font color='grey'>{name}</font>\n**{value}**",
                },
            }
            for name, value in pairs
        ],
    }


def _card_body_elements(body: str) -> List[Dict[str, Any]]:
    """把模板正文切成「段落 + 字段块 + 分隔线」。

    三种行：

    * ``---`` 独占一行 → ``hr``；
    * 连续若干行 ``键 :: 值`` → 合并成一块两列 ``fields``；
    * 其余 → 按段合并成一个 ``div``（``lark_md``）。

    没有这些标记时仍然只有一块 ``div`` —— 与升级前完全一致。
    """
    elements: List[Dict[str, Any]] = []
    chunk: List[str] = []
    pairs: List[tuple] = []

    def flush_chunk() -> None:
        text = "\n".join(chunk).strip("\n")
        chunk.clear()
        if not text.strip():
            return
        if elements:
            elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": text}})

    def flush_fields() -> None:
        if not pairs:
            return
        if elements:
            elements.append({"tag": "hr"})
        elements.append(_card_fields_block(list(pairs)))
        pairs.clear()

    for line in str(body).splitlines():
        if line.strip() == CARD_DIVIDER:
            flush_chunk()
            flush_fields()
            continue
        pair = _card_field_pair(line)
        if pair is not None:
            # 字段行前若已有正文，先把正文收掉：两类元素的排版规则不同。
            flush_chunk()
            pairs.append(pair)
            continue
        flush_fields()
        chunk.append(line)
    flush_chunk()
    flush_fields()
    return elements


def _apply_card_body(card: Dict[str, Any], body: str) -> Dict[str, Any]:
    """用自定义正文替换卡片的固定字段，保留标题与页脚（触发时间等）。"""
    if not body.strip():
        return card
    notes = [
        item
        for item in (card.get("elements") or [])
        if isinstance(item, dict) and item.get("tag") == "note"
    ]
    return {**card, "elements": [*_card_body_elements(body), *notes]}


def _capacity(value: Any, unit: str = "GB") -> str:
    """字节数 → 人类可读的容量（模板里的 ``{used}`` / ``{total}``）。"""
    try:
        size = float(value)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    return format(size / (1024 ** 3), ".1f") + " " + unit


def _metric_capacity(
    res: Dict[str, Any],
    metric: str,
    ctx: Optional[Any] = None,
) -> Tuple[str, str]:
    """某个指标的「已用 / 总量」，供模板写「内存 12.3 GB / 16.0 GB」。

    只对真正有容量的指标有意义：CPU 的「已用」是核数占比，负载 / 速率 / 天数
    没有容量概念，一律返回空串，模板里不会凭空多出「0.0 GB」。
    """
    if metric in ("mem",):
        return _capacity(res.get("mem")), _capacity(res.get("maxmem"))
    if metric in ("disk", "storage"):
        return _capacity(res.get("disk")), _capacity(res.get("maxdisk"))
    if metric in ("swap", "rootfs") and ctx is not None:
        # 这两个容量只在 /nodes/{node}/status 里，资源条目里没有
        status = ctx.node_status.get(
            (str(res.get("connection_id") or ""), str(res.get("node") or ""))
        ) or {}
        section = status.get(metric)
        if isinstance(section, dict):
            return _capacity(section.get("used")), _capacity(section.get("total"))
    return "", ""


# ------------------------------------------------------------ 收件人语言
#
# 告警绝大多数由**后台巡检**发出（见 scheduler），那一刻没有 HTTP 请求，
# ``current_language()`` 会回落到面板默认语言。于是「账号在公司看英文、在家
# 看中文」就不成立了：不管谁收，告警都是同一种语言。
#
# 界面语言同时存在两处是有意的（见 prefs.PREF_LANGUAGE 的说明）：
# localStorage 管「这台设备立刻显示什么」、服务端 user_prefs 管「发给这个人
# 的通知用什么语言」。告警属于后者 —— 收件人是谁，就按谁的语言渲染。
#
# 一轮巡检里同一个用户会触发多条告警（CPU、内存、磁盘各一条），逐条查库
# 没有意义，所以带一个短 TTL 的缓存；改了语言最迟 5 分钟生效是可以接受的。
LANG_CACHE_TTL = 300
_lang_cache: Dict[str, Tuple[str, float]] = {}


async def resolve_language(owner: str) -> str:
    """收件人的界面语言。没有偏好 / 读失败时退回当前语言。"""
    owner = str(owner or "")
    now = time.time()
    cached = _lang_cache.get(owner)
    if cached and now - cached[1] < LANG_CACHE_TTL:
        return cached[0]

    lang = i18n.current_language()
    if owner:
        try:
            value = await prefs.get(owner, prefs.PREF_LANGUAGE)
        except Exception:  # pragma: no cover - 偏好表坏了也不该让告警发不出去
            logger.warning("读取 %s 的语言偏好失败，按当前语言发送告警", owner)
            value = None
        lang = i18n.normalize(str(value or "")) or lang
    _lang_cache[owner] = (lang, now)
    return lang


@asynccontextmanager
async def recipient_language(owner: str) -> AsyncIterator[None]:
    """把后续的渲染与投递切到该收件人的语言。

    ``dispatch`` 拿到的 title / text / card 都是**调用方先渲染好**的成品，语言
    必须在渲染之前就位，所以渲染和投递要一起包进来::

        async with alerting.recipient_language(owner):
            card = build_alert_card(...)
            await alerting.dispatch(owner, ..., card, ...)

    退出时还原，不会让同一批任务里其它收件人的告警串语言。
    """
    with i18n.use_language(await resolve_language(owner)):
        yield


async def dispatch(
    owner: str,
    feishu: Dict[str, Any],
    email_cfg: Dict[str, Any],
    title: str,
    text: str,
    card: Dict[str, Any],
    webhook: Optional[Dict[str, Any]] = None,
    context: Optional[Dict[str, Any]] = None,
    source: str = "",
    template: Optional[Dict[str, Any]] = None,
    channels: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """按用户配置的通道发一条通知：飞书 + 邮件 + 通用 Webhook，任一送达即算送达。

    ``webhook`` 可由调用方预先读好传进来 —— 一轮评估里同一个用户的多个规则会
    触发多次 dispatch，逐次读库没有意义。不传则现读。

    ``source`` 是告警来源（见 NOTIFY_SOURCES）。该来源被停推时直接返回，一个
    通道都不碰。判定放在**最前面**：停推时连长啥样都不该去读库。

    ``channels`` 是 :func:`effective_channels` 的解析结果（规则级开关 + 级别路由）。
    调用方传了它，发送就只按它走；不传时退回账号级判定（端口 / SSH / 备份等
    没有规则对象的来源走这条路）。**历史记录的渠道必须用同一份结果**，否则会
    出现「历史写了邮件、实际没发」。

    ``context`` 同时喂给三处：Webhook 的请求体模板、以及用户自己的文案模板
    （``{变量}``）。没传 context 的来源只有 ``{title}`` / ``{text}`` / ``{time}``
    可用，其余变量渲染成空白（所在行会被整行省略，见 render_alert_template）。

    三个通道都没开时保持原提示「告警通知已停用，仅记录」，
    免得历史行为被这次改动改掉。
    """
    if source and not await push_enabled(source):
        return False, MUTED_DETAIL

    if webhook is None:
        webhook = await load_webhook(owner)

    used_ids = (
        plan_channel_ids(channels)
        if channels is not None
        else channel_ids(feishu, email_cfg, webhook)
    )
    if not used_ids:
        return False, i18n.tr("告警通知已停用，仅记录")

    # 自定义文案：只覆盖「邮箱标题/正文」与「飞书卡片正文」，通道开没开仍按上面的
    # 配置走。模板里留空的字段回落内置文案（见 :func:`builtin_template_section`）。
    # ``template`` 可由调用方传进来 —— 「发送测试」用的是编辑中、还没保存的那份。
    if template is None:
        template = await load_alert_template(owner)
    mail_title, mail_text, out_card = title, text, card
    # 已知变量先铺成空串：没传 context 的来源（端口 / SSH / 备份 / 配额）
    # 渲染出来就是空白，而不是让用户收到一条写满 "{target}" 的邮件。
    # 拼错的变量仍会原样保留（它不在这份清单里），这一点见 render_alert_template。
    values: Dict[str, Any] = {name: "" for name in ALERT_TEMPLATE_PLACEHOLDERS}
    values.update(context or {})
    values["title"] = values.get("title") or title
    values["text"] = values.get("text") or text
    values["time"] = values.get("time") or _now_text()
    # 容量类变量按来源**直接摘掉**，不只是置空。
    #
    # 「值为空就把整行省略」这条规则只在整行都取不到值时成立；一旦模板里
    # 同一行还引用了别的变量（`内存：{used} / {total}（{value}%）`），行就留下了，
    # 非资源来源渲染出来是「内存： / （18125559%）」—— 那个数是流量速率，被
    # 套上了「内存」和「%」。摘掉键之后 {used} 变成未知变量，按
    # render_alert_template 的约定原样保留，用户一眼能看出「这个页签不该写这行」，
    # 而不是收到一条看起来正常、内容全是错的告警。
    if not _is_resource_source(source):
        for name in ("used", "total"):
            values.pop(name, None)
    # 正文按「指标例外 → 资源域 → 来源族 → 内置文案 → *」取：CPU 仍优先用 CPU
    # 页签，存储池等没有专属页签的指标用容量域，SSH / 端口用安全族；分类没写时
    # 用该分类的内置文案，比「*」兜底更贴场景。恢复通知另有独立措辞：写了就用，
    # 没写继续用告警页签。
    metric_key = str(values.get("metric_key") or "")
    is_recovery = str(values.get("level") or "") == "recovery"
    builtin = builtin_template_section(metric_key, source, is_recovery)
    subject_tpl = ""
    body_tpl = ""
    feishu_tpl = ""
    if template.get("enabled"):
        subject_tpl = (
            str(template.get("recovery_subject") or "") if is_recovery else ""
        ) or template["subject"]
        body_tpl = (
            str(template.get("recovery_body") or "").strip()
            if is_recovery
            else ""
        ) or _template_section_user(template["body"], metric_key, source)
        feishu_tpl = (
            str(template.get("recovery_feishu") or "").strip()
            if is_recovery
            else ""
        ) or _template_section_user(template["feishu"], metric_key, source)
        # 分类页签没写时用该分类的内置文案；来源族的内置飞书文案只放
        # 「细节 + 时间」，与邮件正文同一份来源。分类要么整体用内置文案，
        # 要么整体退回 "*" 兜底，邮件与飞书才不会各说一套。
        if not body_tpl:
            body_tpl = (
                str(builtin.get("body") or "")
                if builtin
                else _template_section(template["body"], metric_key, source)
            )
        if not feishu_tpl:
            feishu_tpl = (
                str(builtin.get("feishu") or "")
                if builtin
                else _template_section(template["feishu"], metric_key, source)
            )
        if subject_tpl:
            mail_title = render_alert_template(subject_tpl, values) or title
        if body_tpl:
            mail_text = render_alert_template(body_tpl, values) or text
        if feishu_tpl:
            out_card = _apply_card_body(
                card, render_alert_template(feishu_tpl, values)
            )
    # 模板没启用、或字段留空时用内置文案补齐：这样「内置文案」与真正发出去的内容
    # 是同一份，每个分类也都有统一的主题 / 正文 / 卡片版式。
    if builtin:
        if not subject_tpl:
            rendered = render_alert_template(builtin.get("subject") or "", values)
            if rendered:
                mail_title = rendered
        if not body_tpl:
            rendered = render_alert_template(builtin.get("body") or "", values)
            if rendered:
                mail_text = rendered
        if not feishu_tpl:
            rendered = render_alert_template(builtin.get("feishu") or "", values)
            if rendered:
                out_card = _apply_card_body(card, rendered)

    # 用 channel_ids / plan_channel_ids 而不是在这里各写一遍 if：同一份判定同时服务
    # 「发哪些」与「历史里记哪些」（见 :func:`channel_ids`）。
    used = used_ids
    parts: List[str] = []
    delivered = False
    if CHANNEL_FEISHU in used:
        ok, detail = await send_feishu(out_card, owner)
        delivered = delivered or ok
        parts.append(i18n.tr("飞书：") + detail)
    if CHANNEL_EMAIL in used:
        ok, detail = await send_alert_email(owner, mail_title, mail_text)
        delivered = delivered or ok
        parts.append(i18n.tr("邮件：") + detail)
    if CHANNEL_WEBHOOK in used:
        ok, detail = await send_webhook(title, text, context, owner, cfg=webhook or {})
        delivered = delivered or ok
        parts.append(i18n.tr("Webhook：") + detail)
    return delivered, i18n.pick("；", "; ").join(parts)


#: 「发送测试」用的样例告警：字段与资源告警一致，好让人一眼看到每行会长什么样
SAMPLE_TARGET = "web-1"


async def test_template(
    cfg: Dict[str, Any], owner: str, *, dry_run: bool = False
) -> Tuple[bool, str]:
    """用**编辑中**（可能还没保存）的模板发一条样例通知，邮件 + 飞书各一份。

    刻意不看通道开关：点「测试」就是想看效果，被自己的开关拦下只会让人以为
    模板没生效。没配置的通道仍会如实报「未配置收件地址 / 未配置飞书」，那正是
    用户需要知道的信息。不落库、不写站内消息 —— 这是预览，不是真告警。

    ``cfg["section"]`` 指定按哪个页签渲染（界面上停在哪个页签就测哪个），
    兼容旧的 ``cfg["metric"]``；域 / 来源族页签用同域指标做探针，样例数据也
    换成对应形状：CPU 页签不会带出内存行，离线 / 备份页签没有百分比，
    安全 / 备份与平台 / 配额页签则用各自的来源样例 —— 与真告警一致。
    """
    section = str((cfg or {}).get("section") or (cfg or {}).get("metric") or "mem")
    if section not in _TEMPLATE_SECTIONS and section != "recovery":
        section = "mem"
    is_recovery = section == "recovery"
    # 测试页签 → 样例数据形状（百分比 / 状态），以及真正投递时用来命中该页签的指标。
    # 域/来源族没有自己的指标，用同域里「没有指标例外页签」的指标做探针，
    # 这样点击域页签测试时不会先命中 CPU 之类的指标页。
    section_sample = {
        "domain_availability": "offline",
        "domain_performance": "cpu",
        "domain_capacity": "disk",
        "domain_backup": "backup",
        "source_security": "offline",
        "source_platform": "backup",
        "source_quota": "offline",
        "source_frp": "offline",
        "recovery": "cpu",
    }
    section_probe = {
        "domain_availability": "agent",
        "domain_performance": "load",
        "domain_capacity": "storage",
        "domain_backup": "backup_age",
        # 来源族没有指标：空串让 dispatch 直接按 family 命中页签，
        # 不会被样例里的 offline 页签抢先
        "source_security": "",
        "source_platform": "",
        "source_quota": "",
        "source_frp": "",
    }
    metric = section_sample.get(section, section if section in TEMPLATE_METRICS else "mem")
    state_metric = metric in STATE_METRICS
    template = {
        "enabled": bool((cfg or {}).get("enabled")),
        "subject": str((cfg or {}).get("subject") or "").strip()[:200],
        "body": _template_sections((cfg or {}).get("body")),
        "feishu": _template_sections((cfg or {}).get("feishu")),
        "recovery_subject": str(
            (cfg or {}).get("recovery_subject") or ""
        ).strip()[:200],
        "recovery_body": str((cfg or {}).get("recovery_body") or "").strip()[:4000],
        "recovery_feishu": str((cfg or {}).get("recovery_feishu") or "").strip()[
            :4000
        ],
    }
    now = time.time()
    rule = {
        "mem": i18n.pick("内存使用率过高", "High memory usage"),
        "cpu": i18n.pick("CPU 使用率过高", "High CPU usage"),
        "disk": i18n.pick("磁盘使用率过高", "High disk usage"),
        "offline": i18n.pick("虚拟机离线", "VM offline"),
        "backup": i18n.pick("备份任务失败", "Backup task failed"),
    }[metric]
    metric_label = i18n.tr(METRIC_LABELS[metric])
    title = (
        i18n.tr("恢复测试：") if is_recovery else i18n.tr("告警测试：")
    ) + SAMPLE_TARGET
    # 样例字段按指标给真实形状：百分比型有 value/threshold，内存磁盘另有
    # used/total，状态型只有状态 —— 哪些行会渲染、哪些会被省略，一眼可见。
    sample = {
        "level": "recovery" if is_recovery else "alarm",
        "kind": i18n.pick("虚拟机", "VM"),
        "target": SAMPLE_TARGET,
        "target_type": "vm",
        "rule": rule,
        # 内置主题写的是「【{severity}】{title}」：不给值就会渲染成「【】」，
        # 用户点一次测试会以为模板坏了。样例按 critical 给，与告警截图一致。
        "severity": i18n.tr(
            SEVERITY_LABELS.get("critical", "critical")
        ),
        "metric": metric_label,
        # 域/来源族测试：探针指标只用于命中页签，不显示在卡片上
        "metric_key": section_probe.get(section, metric),
        "value": "",
        "threshold": "",
        "used": "",
        "total": "",
        "node": "pve-1",
        "vmid": "100",
        "status": i18n.pick("已停止", "stopped")
        if state_metric
        else i18n.pick("运行中", "running"),
        # 示例值：模板预览会原样渲染到界面上，不能写某套真实网段的地址
        "ip": "10.0.0.50",
        "time": _now_text(now),
    }
    if metric == "mem":
        sample.update(value="88.0", threshold="85", used="12.3 GB", total="16.0 GB")
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 的内存使用率 88.0%（12.3 GB / 16.0 GB），超过阈值 85%。",
            f"VM {SAMPLE_TARGET} memory usage 88.0% (12.3 GB / 16.0 GB), above the 85% threshold.",
        )
    elif metric == "cpu":
        sample.update(value="92.0", threshold="70")
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 的 CPU 使用率 92.0%，超过阈值 70%。",
            f"VM {SAMPLE_TARGET} CPU usage 92.0%, above the 70% threshold.",
        )
    elif metric == "disk":
        sample.update(value="45.0", threshold="80", used="90.0 GB", total="200.0 GB")
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 的磁盘使用率 45.0%（90.0 GB / 200.0 GB），超过阈值 80%。",
            f"VM {SAMPLE_TARGET} disk usage 45.0% (90.0 GB / 200.0 GB), above the 80% threshold.",
        )
    elif metric == "offline":
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 已离线（期望运行中，实际已停止）。",
            f"VM {SAMPLE_TARGET} is offline (expected running, actually stopped).",
        )
    else:  # backup
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 的备份任务失败。",
            f"Backup task for VM {SAMPLE_TARGET} failed.",
        )
    if is_recovery:
        text = i18n.pick(
            f"虚拟机 {SAMPLE_TARGET} 的{metric_label}已恢复。",
            f"VM {SAMPLE_TARGET}: {metric_label} recovered.",
        )
    # 来源族不是指标告警：给一段贴近该族的样例，别让「安全」页签的测试
    # 消息里写着「虚拟机已离线」。同时清空 {metric} / 百分比字段，因为真实
    # 投递时这些来源本来就没有指标上下文 —— 预览与实发必须同一个形状。
    source_rule = {
        "source_security": i18n.pick("端口暴露风险", "Exposed port risk"),
        "source_platform": i18n.pick("备份保护异常", "Backup protection issue"),
        "source_quota": i18n.pick("额度即将用尽", "Quota nearly exhausted"),
        "source_frp": i18n.pick("frps 代理流量突增", "frps proxy traffic spike"),
    }
    source_text = {
        "source_security": i18n.pick(
            "节点 pve-1 检测到端口 22 暴露在公网，建议收敛访问来源。",
            "Node pve-1 has port 22 exposed to the public internet; "
            "restrict the allowed sources.",
        ),
        "source_platform": i18n.pick(
            "节点 pve-1 的备份保护核对失败：受保护的卷缺少最近一次备份。",
            "Backup protection check failed on node pve-1: "
            "a protected volume has no recent backup.",
        ),
        "source_quota": i18n.pick(
            "用户 alice 的存储额度已用 92%，接近上限。",
            "User alice has used 92% of the storage quota, close to the limit.",
        ),
        "source_frp": i18n.pick(
            "代理 pve3_http_nas 的上行流量达到 17.3 MB/s。\n"
            "昨日同时段为 4.2 MB/s，本次高出 13.1 MB/s（4.1×）。",
            "Proxy pve3_http_nas is transferring 17.3 MB/s up.\n"
            "The same window yesterday was 4.2 MB/s: +13.1 MB/s (4.1×).",
        ),
    }
    if section in source_text:
        rule = source_rule[section]
        text = source_text[section]
        state_metric = True
        # rule 在 sample 里是**先前**就赋过值的那份（按 metric 取的），
        # 这里换了 rule 必须一起写回，否则模板里的 {rule} 还是「虚拟机离线」。
        sample.update(
            rule=rule,
            metric="",
            value="",
            threshold="",
            used="",
            total="",
            status=i18n.pick("运行中", "running"),
        )
        if section == "source_frp":
            # frps 的模板要写「{headline}」与「{value}{unit}（阈值 {threshold}{unit}）」：
            # 这里不给值，测试消息里那几行会被整行省略，看起来像模板没生效。
            sample.update(
                metric=i18n.pick("代理流量突增", "Proxy traffic spike"),
                headline=i18n.pick("17.3 MB/s 上行", "17.3 MB/s up"),
                value="17.3 MB",
                threshold="4.2 MB",
                unit="/s",
                node=i18n.pick("腾讯云 frps 节点", "Tencent Cloud frps node"),
                advice=i18n.pick(
                    "确认是预期业务；否则检查源站是否被刷、限速是否失效。",
                    "Confirm this is expected; otherwise check the origin for abuse "
                    "or a broken bandwidth limit.",
                ),
            )
    card_fields: List[Tuple[str, str]] = [
        (i18n.tr("对象"), i18n.pick("虚拟机 ", "VM ") + SAMPLE_TARGET),
        (i18n.tr("节点"), "pve-1"),
        (i18n.tr("状态"), str(sample["status"])),
    ]
    if not state_metric:
        card_fields.insert(
            1, (metric_label, str(sample["value"]) + "%")
        )
        if sample["used"]:
            card_fields.insert(
                2, (i18n.pick("用量", "Usage"), f'{sample["used"]} / {sample["total"]}')
            )
    card = build_card(
        "success" if is_recovery else "warning", title, rule, card_fields, _now_text(now)
    )
    feishu = await load_feishu(owner)
    email_cfg = await load_alert_email(owner)
    if dry_run:
        # 只渲染、不投递：把标题与正文回给调用方，既能看到模板效果，又不会
        # 往真实群 / 邮箱里灌消息（审计项 V-14）。
        channels = i18n.pick("飞书", "Feishu") if feishu.get("webhook") else ""
        if await resolve_email_recipients(owner):
            channels = (
                channels + i18n.pick(" / 邮件", " / email")
                if channels
                else i18n.pick("邮件", "email")
            )
        return True, i18n.pick(
            f"演练模式：未实际推送（{channels or '无已配置通道'}）。标题：{title}；正文：{text}",
            f"Dry run: nothing was sent ({channels or 'no channel configured'}). "
            f"Title: {title}; body: {text}",
        )
    section_source = {
        "domain_availability": SOURCE_RESOURCE_AVAILABILITY,
        "domain_performance": SOURCE_RESOURCE_PERFORMANCE,
        "domain_capacity": SOURCE_RESOURCE_CAPACITY,
        "domain_backup": SOURCE_RESOURCE_BACKUP,
        "source_security": SOURCE_SSHGUARD,
        "source_platform": SOURCE_BACKUPGUARD,
        "source_quota": SOURCE_QUOTA,
        "source_frp": SOURCE_FRP,
    }.get(section) or resource_domain(metric)
    return await dispatch(
        owner,
        {**feishu, "enabled": True},
        {**email_cfg, "enabled": True},
        title,
        text,
        card,
        # 通用 Webhook 与文案模板无关，别因为点一次预览就往那边灌一条请求
        webhook={"enabled": False},
        source=section_source,
        context=sample,
        template=template,
    )


def _sign(secret: str, ts: int) -> str:
    message = str(ts) + chr(10) + secret
    digest = hmac.new(message.encode("utf-8"), b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_card(
    level: str,
    title: str,
    subtitle: str,
    fields: List[Tuple[str, str]],
    note: str,
) -> Dict[str, Any]:
    """组装飞书交互式卡片（interactive card）。"""
    elements: List[Dict[str, Any]] = []
    if fields:
        elements.append(
            {
                "tag": "div",
                "fields": [
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md", "content": "**" + name + "**\n" + value},
                    }
                    for name, value in fields
                ],
            }
        )
    elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
    header: Dict[str, Any] = {
        "template": CARD_TEMPLATES.get(level, "blue"),
        "title": {"tag": "plain_text", "content": title},
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    return {"config": {"wide_screen_mode": True}, "header": header, "elements": elements}


def build_alert_card(
    rule: Dict[str, Any],
    *,
    kind: str,
    label: str,
    metric: str,
    value: float,
    threshold: float,
    node: str,
    status: str,
    ip: str = "",
    vmid: Optional[Any] = None,
    at: Optional[float] = None,
    cooldown: int = 0,
    target_type: str = "",
    state_note: str = "",
) -> Dict[str, Any]:
    """告警卡片。

    分两类：数值类展示「当前值 / 阈值」，单位随指标走（%、倍、小时、MB/s、天）；
    状态类（离线、备份失败、磁盘健康、连接不可达、agent 失联）陈述实际状态与
    异常原因 —— 给它们硬套一个百分比只会让人看不懂。
    """
    metric_label = i18n.tr(METRIC_LABELS.get(metric, str(metric)))
    spec = alertmetrics.METRIC_SPECS.get(str(metric))
    state_metric = metric in STATE_METRICS
    if state_metric:
        # 状态类本身就是严重级别，不存在「离阈值的远近」
        critical = True
    elif spec is not None and spec.unit == "pct":
        critical = value >= 90 or value >= threshold + 10
    elif spec is not None and spec.direction == "below":
        # 容量预测：剩得越少越急
        critical = value <= threshold / 2
    else:
        critical = value >= threshold * 1.5
    title = ("🔴 " if critical else "🟠 ") + "pvecenter " + i18n.tr(
        "状态告警" if state_metric else "资源告警"
    )

    target = kind + " · " + label
    if vmid:
        target += "（VMID " + str(vmid) + "）"
    fields: List[Tuple[str, str]] = [(i18n.tr("告警对象"), target)]
    # 连接没有地址，存储池的「接入地址」是同节点 PVE 的地址 —— 都留着
    if target_type != "connection":
        fields.append(
            (
                i18n.tr("IP 地址") if vmid else i18n.tr("接入地址"),
                ip or i18n.tr("未获取"),
            )
        )
    if vmid or target_type == "storage":
        fields.append((i18n.tr("所在节点"), node or "-"))
    fields.append((i18n.tr("监控指标"), metric_label))
    if state_metric:
        if metric == "offline":
            fields.append(
                (
                    i18n.tr("期望状态"),
                    EXPECTED_STATUS.get(target_type or "vm", "running"),
                )
            )
        else:
            fields.append(
                (i18n.tr("异常原因"), "**" + (state_note or status or "-") + "**")
            )
        fields.append((i18n.tr("实际状态"), "**" + (status or "-") + "**"))
    else:
        fields.append(
            (i18n.tr("当前值"), "**" + alertmetrics.format_value(str(metric), value) + "**")
        )
        fields.append(
            (
                i18n.tr("触发阈值"),
                alertmetrics.format_threshold(str(metric), threshold),
            )
        )
        # 状态型指标上面已经给出「实际状态」，这里再来一行只会重复
        fields.append((i18n.tr("运行状态"), status or "-"))

    note = i18n.tr("触发时间 ") + _now_text(at)
    if state_metric:
        note += i18n.tr(" · 恢复后会自动发送通知")
    if cooldown:
        note += " · " + str(cooldown) + i18n.tr(" 秒内同一对象不重复提醒")
    return build_card(
        "critical" if critical else "warning",
        title,
        str(rule.get("name") or i18n.tr("告警规则")),
        fields,
        note,
    )


def build_recovery_card(
    row: Dict[str, Any],
    value: Optional[float] = None,
    at: Optional[float] = None,
    threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """告警恢复卡片：指标回落或被监控对象恢复可用时发送。

    ``value`` 是**恢复时**的实测值、``threshold`` 是当时生效的阈值，都由调用方
    按本轮数据传入；缺省才回落到告警行里存的那份。拿告警快照顶替当前位置，
    卡片就会出现「当前值 18.2（阈值 10.0）已恢复」这种自相矛盾的提示。
    """
    metric_label = i18n.tr(
        METRIC_LABELS.get(row.get("metric"), str(row.get("metric") or "-"))
    )
    vmid = row.get("vmid")
    target_type = str(row.get("target_type") or "")
    is_vm = target_type == "vm"
    kind = {
        "node": i18n.pick("宿主机", "Node"),
        "storage": i18n.pick("存储池", "Storage"),
        "connection": i18n.pick("PVE 连接", "PVE connection"),
    }.get(target_type, i18n.pick("虚拟机", "VM"))

    target = kind + " · " + str(row.get("target") or "-")
    if vmid:
        target += "（VMID " + str(vmid) + "）"
    fields: List[Tuple[str, str]] = [(i18n.tr("告警对象"), target)]
    if target_type != "connection":
        fields.append(
            (
                i18n.tr("IP 地址") if is_vm else i18n.tr("接入地址"),
                str(row.get("ip") or "") or i18n.tr("未获取"),
            )
        )
    if is_vm or target_type == "storage":
        fields.append((i18n.tr("所在节点"), str(row.get("node") or "-")))
    fields.append((i18n.tr("监控指标"), metric_label))
    metric = str(row.get("metric") or "")
    if metric in STATE_METRICS:
        # 状态型指标没有百分比可回落，直接陈述「已恢复正常」
        fields.append((i18n.tr("恢复状态"), "**" + i18n.tr("已恢复正常") + "**"))
        reason = i18n.tr("对象已回到期望状态，告警自动解除")
    elif isinstance(value, (int, float)):
        fields.append(
            (i18n.tr("当前值"), "**" + alertmetrics.format_value(metric, value) + "**")
        )
        threshold_value = threshold if threshold is not None else row.get("threshold")
        fields.append(
            (
                i18n.tr("触发阈值"),
                alertmetrics.format_threshold(metric, float(threshold_value or 0)),
            )
        )
        reason = (
            i18n.tr("指标已回到阈值之上，告警解除")
            if (alertmetrics.METRIC_SPECS.get(metric) or None)
            and alertmetrics.METRIC_SPECS[metric].direction == "below"
            else i18n.tr("指标已回落至阈值以下，告警解除")
        )
    else:
        fields.append((i18n.tr("当前值"), i18n.tr("已恢复")))
        reason = i18n.tr("对象已恢复可用，告警自动解除")
    return build_card(
        "success",
        i18n.tr("✅ pvecenter 告警恢复"),
        str(row.get("rule_name") or i18n.tr("告警规则")),
        fields,
        i18n.tr("恢复时间 ") + _now_text(at) + " · " + reason,
    )


def build_test_card() -> Dict[str, Any]:
    """连通性测试卡片。"""
    return build_card(
        "success",
        i18n.tr("✅ pvecenter 通知测试"),
        i18n.tr("告警通道连通性验证"),
        [
            (i18n.tr("通知渠道"), i18n.tr("飞书机器人")),
            (i18n.tr("消息类型"), i18n.tr("交互式卡片")),
            (i18n.tr("发送时间"), _now_text()),
            (i18n.tr("通道状态"), "✅ " + i18n.tr("正常")),
        ],
        i18n.tr("收到这条消息，说明飞书机器人配置正确，可以正常接收 pvecenter 告警。"),
    )


async def send_feishu(card: Dict[str, Any], owner: str = "") -> Tuple[bool, str]:
    """推送一张交互式卡片到该用户的飞书群机器人。"""
    cfg = await load_feishu(owner)
    webhook = cfg.get("webhook") or ""
    if not webhook:
        return False, i18n.tr("未配置飞书机器人 Webhook")
    if not valid_webhook(webhook):
        return False, i18n.tr("Webhook 地址不是合法的 http(s) 链接")
    # 卡片标题里的产品名换成用户配置的名字 —— 所有飞书卡片都从这里出门，
    # 收口在这一处，五个拼卡片的模块不用各改一遍
    card = _apply_title_brand(card, await resolve_title_brand(cfg))
    payload: Dict[str, Any] = {"msg_type": "interactive", "card": card}
    secret = cfg.get("secret") or ""
    if secret:
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = _sign(secret, ts)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(webhook, json=payload)
    except httpx.HTTPError as exc:
        return False, i18n.tr("发送失败：") + str(exc)
    if resp.status_code != 200:
        return (
            False,
            i18n.tr("飞书返回 HTTP ")
            + str(resp.status_code)
            + i18n.tr("：")
            + resp.text[:160],
        )
    try:
        body = resp.json()
    except ValueError:
        return True, i18n.tr("已发送")
    if body.get("code") not in (0, None):
        return False, i18n.tr("飞书返回错误：") + str(body.get("msg"))
    return True, i18n.tr("已发送")


async def record(
    entry: Dict[str, Any],
    *,
    source: str = "",
    repeat: bool = False,
    channels: Optional[Iterable[str]] = None,
    inbox: bool = True,
) -> None:
    """记一条告警历史，并给这条告警的**收件人**留一条站内消息。

    收件人不一定是配规则的人：资源告警按机器归属投递（见 :class:`RecipientBook`），
    历史行与站内消息都记在收件人名下，两处口径必须一致 —— 否则「告警页里全是别人
    的机器」或「铃铛响了自己却查不到是哪条」都是从这里开始的。

    两件事放在一处，是因为它们描述的是同一个事件、且必须同时发生：
    「这条告警发生了」与「该有人知道」。分开写迟早会出现「历史里有、铃铛上没有」
    这种漏报 —— 而铃铛正是外部通道没配或发失败时的兜底。

    ``repeat=True`` 表示这是**同一对象持续告警期间的重复轮次**（上一轮的状态还在
    库里，冷却到点后又走到这里）。这种轮次**确实发出去了就照记一条**，用
    ``is_repeat=1`` 标出来：用户看到的是「邮件发了三封」，历史里就该有三条，
    否则复盘时会对不上账（原先是每轮只提醒不落库，发信次数与记录数永远不一致）。

    没送达的重复轮次不记：冷却窗口里那些被拦下的轮次本来就没发东西，记下来
    只会把同一个对象的失败刷满整页。首次告警不受此限 —— 失败也要留痕。

    来源被停推（``source`` 对应的开关关掉了）时**整条丢弃**：不写历史、不留站内
    消息。停推是「这一类告警我不要了」的明确说法，再往告警历史里塞记录，会连带
    把首页工作台的「N 条异常告警待处理」一直顶在高位 —— 关掉开关本就是为了让这个
    数字降下去，结果数字一分不少，那这个开关等于没关。

    唯一的例外是 ``result=sent``：这条其实已经投递出去了，说明开关是在投递之后
    才关的。这种时间差不该把一条真发出去的记录抹掉，所以照写。

    ``channels`` 是这次投递走过的渠道（调用方用 :func:`plan_channel_ids` 从
    :func:`dispatch` 实际使用的同一份计划算出来，别自己另判一遍；没有规则级计划时
    才退回 :func:`channel_ids`）。站内消息由本函数自己补上：
    只要这条告警有收件人，铃铛里就一定会多一条，所以 ``inbox`` 与外部渠道是两件
    事，不能指望调用方记得。
    """
    # 门禁一：重复轮次只在真的发出去了才补一条（恢复通知不算重复轮次，它是事件的终点）
    is_repeat = bool(repeat) and entry.get("kind", "alarm") == "alarm"
    if is_repeat and entry.get("result") != RESULT_SENT:
        return

    # 门禁二：判定放在入库前、且是唯一的写入口 —— record 是告警历史唯一的写点，
    # 五个来源（resource / portguard / sshguard / sshremote / backupguard）的
    # 十个调用点都从这里过，拦住一次就等于全拦住。
    # 先比 result 再查开关：已经送达的记录不必为了丢弃去读一次设置。
    already_sent = entry.get("result") == RESULT_SENT
    if source and not already_sent and not await push_enabled(source):
        return

    # 渠道：调用方给的（外部通道）+ 站内信（有收件人就一定有）。
    # 收件人为空 = 这条告警没有归属，push_alert 会直接丢弃，那就不该记 inbox。
    touched = list(channels or [])
    if str(entry.get("username") or "").strip():
        touched.append(CHANNEL_INBOX)
    channel = channel_text(touched)

    # 级别与正文：正文取调用方准备好的通知文本（与订阅者收到的同一句话），
    # 没有就留空 —— 界面会用「指标 + 取值」拼一句概述兜底。
    severity = normalize_severity(entry.get("severity"))
    message = str(entry.get("message") or entry.get("text") or "")

    sql = (
        "INSERT INTO alert_history (username, rule_id, rule_name, target_type, target, metric,"
        " value, threshold, result, detail, channel, kind, is_repeat, severity, message, ts)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    at = int(entry.get("ts") or time.time())
    async with database.connect() as db:
        await db.execute(
            sql,
            (
                str(entry.get("username") or ""),
                entry.get("rule_id", ""),
                entry.get("rule_name", ""),
                entry.get("target_type", ""),
                entry.get("target", ""),
                entry.get("metric", ""),
                entry.get("value", 0),
                entry.get("threshold", 0),
                entry.get("result", ""),
                entry.get("detail", ""),
                channel,
                entry.get("kind", "alarm"),
                1 if is_repeat else 0,
                severity,
                message,
                at,
            ),
        )
        await db.commit()

    # 证书事件自带站内信（正文比告警模板更贴合场景），用 inbox=False 只补历史，
    # 避免同一个事件在铃铛里出现两条。
    if inbox:
        await notifications.push_alert(entry, created=at)


async def load_active() -> Dict[str, Dict[str, Any]]:
    """读取当前处于告警状态的对象（含已静默来源的，供冷却与恢复判定使用）。"""
    async with database.connect() as db:
        cursor = await db.execute("SELECT * FROM alert_active")
        rows = await cursor.fetchall()
    return {str(r["alarm_key"]): dict(r) for r in rows}


async def visible_active(owner: Optional[str] = None) -> List[Dict[str, Any]]:
    """对外可见的「正在告警」清单：还没恢复、且来源没被停推的对象。

    与 :func:`history` 的分工要说清楚，两者经常被混着用：
      * ``history`` 是**发生过什么**（含早就恢复的），用于复盘与统计；
      * 这里回答**此刻还有几件事没解决** —— 首页工作台的待办数量以它为准。
    拿 history 当待办会虚高：实测过某个时刻一个对象都没在告警，待办却挂着
    50 条（都是过去 27 小时里反复触发的历史记录）。

    停推（静默）的来源要排除：用户已经说了不要这类告警，却还占着待办，
    等于那个开关没生效。来源缺失（升级前的旧行）按「来源未知」照常展示 ——
    宁可多显示一条，也不要因为一个空字段把真告警藏起来。
    """
    active = await load_active()
    sources = await load_notify_sources()
    rows: List[Dict[str, Any]] = []
    for row in active.values():
        if not ownership.sees(owner, row.get("username")):
            continue
        source = str(row.get("notify_source") or "")
        if source and not source_enabled(sources, source):
            continue
        rows.append(dict(row))
    return sorted(rows, key=lambda r: int(r.get("ts") or 0), reverse=True)


def _active_value(row: Dict[str, Any], col: str) -> Any:
    """取写入 alert_active 的值。

    整数统计列（quiet_cycles）调用点不传时必须落 0 而不是 NULL：列是 NOT NULL，
    显式写 NULL 在 MySQL 严格模式下会直接报错（而不是回落到默认值）。
    """
    value = row.get(col)
    if col in ACTIVE_INT_COLUMNS:
        return int(value or 0)
    return value


async def mark_active(key: str, row: Dict[str, Any]) -> None:
    """记录 / 刷新某个对象的告警状态（同时充当冷却时间戳）。

    走到这里就说明这个对象**又告警了**，所以顺手把连续正常周期数归零 ——
    回落防抖的计数（quiet_cycles）就靠这一句复位，不必让五个来源各记一遍。
    """
    values = [key] + [_active_value(row, col) for col in ACTIVE_COLUMNS[1:]]
    sql = database.upsert_sql(
        "alert_active",
        list(ACTIVE_COLUMNS),
        ["alarm_key"],
        list(ACTIVE_COLUMNS[1:]),
    )
    async with database.connect() as db:
        await db.execute(sql, values)
        await db.commit()


async def mark_mail_sent(key: str, ts: int, count: int) -> None:
    """只更新邮件通道的提醒节奏，不动其它列。

    单独一条 UPDATE 而不是把这两列并进 :data:`ACTIVE_COLUMNS`：那张表的列由五个
    告警来源共用，别的来源调 mark_active 时不带邮件计数，一并写就会把计数清零 ——
    「最多提醒 N 次」便永远数不到。调用前该行已由 mark_active 建好。
    """
    async with database.connect() as db:
        await db.execute(
            "UPDATE alert_active SET mail_ts = ?, mail_count = ? WHERE alarm_key = ?",
            (int(ts), int(count), key),
        )
        await db.commit()


async def clear_active(key: str) -> None:
    async with database.connect() as db:
        await db.execute("DELETE FROM alert_active WHERE alarm_key = ?", (key,))
        await db.commit()


async def forget_host(name: str, sources: Iterable[str]) -> int:
    """清掉某台主机**还挂着的活动告警**（主机被移除时调用），返回清掉几条。

    主机都没了，巡检再也不会跑到它，这些告警永远等不到「恢复」那几轮 ——
    留着就会在告警页的「当前告警」里一直挂着，看着像一直没修好。

    ``name`` 是主机显示名（``ssh_hosts.name``，形如 ``web01（pve/100）``）：
    远程 SSH 告警把它写在 ``node``、把 ``name:ip`` 写在 ``target``；端口告警
    直接把它写在 ``target`` 上。这里三种写法都覆盖。

    只清 ``alert_active``，**不动 ``alert_history``** —— 历史回答的是
    「这台机器当时出过什么事」，是痕迹，不该因为机器被删就一起消失。
    """
    target = str(name or "")
    wanted = {str(item) for item in sources or ()}
    if not target or not wanted:
        return 0
    removed = 0
    for key, row in (await load_active()).items():
        if str(row.get("notify_source") or "") not in wanted:
            continue
        state_target = str(row.get("target") or "")
        node = str(row.get("node") or "")
        if (
            node != target
            and state_target != target
            and not state_target.startswith(target + ":")
        ):
            continue
        await clear_active(key)
        removed += 1
    return removed


async def recovery_confirmed(key: str, row: Dict[str, Any]) -> bool:
    """该对象现在可以判定为「已恢复」了吗。

    回落不是看一眼就作数：必须连续 ``RECOVERY_CONFIRM_CYCLES`` 个巡检周期都
    正常。指标贴着阈值抖动时（CPU 79% ↔ 81%），单次回落就发恢复通知，会得到
    「告警 / 恢复」成对刷屏的列表；而且恢复会清掉告警状态，等于把冷却也一起
    清零，下一分钟立刻又告警 —— 这正是历史里几十条记录只对应一个对象的原因。

    计数落在 alert_active.quiet_cycles 上（重启不丢），对象再次越线时由
    :func:`mark_active` 归零。返回 False 表示「再等等」，调用方本轮什么都别做。
    """
    cycles = int(row.get("quiet_cycles") or 0) + 1
    if cycles >= RECOVERY_CONFIRM_CYCLES:
        return True
    async with database.connect() as db:
        await db.execute(
            "UPDATE alert_active SET quiet_cycles = ? WHERE alarm_key = ?",
            (cycles, key),
        )
        await db.commit()
    return False


def _like_escape(text: str) -> str:
    """把用户输入当成**字面量**去 LIKE：% 和 _ 是通配符，不转义就等于没筛。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def history(
    limit: int = 100,
    owner: Optional[str] = None,
    q: str = "",
    kind: str = "",
) -> List[Dict[str, Any]]:
    """告警历史：``owner=None``（管理员）返回全部，否则只返回该用户的。

    滤掉 ``result='muted'`` 的旧记录（见 RESULT_MUTED）。这一步放在读取端，
    对调用方透明：告警页的历史列表与首页工作台的待处理条数都用这一个函数，
    过滤写在这里就不存在「某个消费方忘了滤」的可能。

    ``q`` 同时匹配「对象名称」与「规则名称」：界面上就一个搜索框，让用户先想
    「我要按哪个字段查」再选下拉框，纯属多余。``kind`` 只认 alarm / recovery。
    """
    sql = "SELECT * FROM alert_history WHERE result <> ?"
    params: List[Any] = [RESULT_MUTED]
    clause, owner_params = _owner_sql("username", owner)
    if clause:
        sql += " AND " + clause
        params.extend(owner_params)
    keyword = str(q or "").strip()
    if keyword:
        like = "%" + _like_escape(keyword) + "%"
        sql += " AND (target LIKE ? OR rule_name LIKE ?)"
        params.extend([like, like])
    if kind in ("alarm", "recovery"):
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(max(1, min(1000, limit)))
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def history_record(
    record_id: int, owner: Optional[frozenset] = None
) -> Optional[Dict[str, Any]]:
    """按 id 取**单条**历史（含告警正文）。

    正文可能很长（自定义模板上限 4000 字），所以不随总览接口一起下发 ——
    告警总览每隔几十秒轮询一次，80 条正文每次都重传是纯浪费。前端只在
    展开某一行时才来这里取。

    可见范围与 :func:`history` 完全一致：管理员（``owner=None``）不限制，
    其余只认 ``username`` 在集合里的记录。看不到的记录返回 None，
    调用方统一按「不存在」处理 —— 不区分「没有」与「无权」，避免探测 id。
    """
    sql = "SELECT * FROM alert_history WHERE id = ? AND result <> ?"
    params: List[Any] = [int(record_id), RESULT_MUTED]
    clause, owner_params = _owner_sql("username", owner)
    if clause:
        sql += " AND " + clause
        params.extend(owner_params)
    async with database.connect() as db:
        cursor = await db.execute(sql, tuple(params))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def stream_history(
    *,
    owner: Optional[str] = None,
    kind: Optional[str] = None,
    batch: int = 2_000,
) -> AsyncIterator[Dict[str, Any]]:
    """流式读取告警历史（导出用），按时间倒序。

    与 :func:`history` 同一套归属口径（``owner=None`` = 管理员看全部），
    但走键集分页，不受 ``history`` 那个 1000 条上限约束。
    """
    # 与 history() 同一口径：旧版本写下的静默记录不对外输出（含导出）
    where: List[str] = ["result <> ?"]
    params: List[Any] = [RESULT_MUTED]
    clause, owner_params = _owner_sql("username", owner)
    if clause:
        where.append(clause)
        params.extend(owner_params)
    if kind:
        where.append("kind = ?")
        params.append(kind)

    last_id = 2**63 - 1
    batch = max(1, int(batch))

    while True:
        clause = " AND ".join([*where, "id < ?"])
        async with database.connect() as db:
            cursor = await db.execute(
                f"SELECT * FROM alert_history WHERE {clause} ORDER BY id DESC LIMIT ?",
                [*params, last_id, batch],
            )
            rows = await cursor.fetchall()

        if not rows:
            return
        for row in rows:
            item = dict(row)
            last_id = int(item["id"])
            yield item
        if len(rows) < batch:
            return


async def clear_history(owner: Optional[str] = None) -> int:
    """清空告警历史。正在告警中的状态不受影响，恢复通知照常发送。"""
    sql = "DELETE FROM alert_history"
    params: Tuple[Any, ...] = ()
    if owner is not None:
        sql += " WHERE username = ?"
        params = (owner,)
    async with database.connect() as db:
        cursor = await db.execute(sql, params)
        removed = cursor.rowcount or 0
        await db.commit()
    return removed


def _ratio(res: Dict[str, Any], used_key: str, total_key: str) -> Optional[float]:
    total = res.get(total_key)
    used = res.get(used_key)
    if not isinstance(total, (int, float)) or total <= 0:
        return None
    if not isinstance(used, (int, float)):
        return None
    return max(0.0, min(100.0, (used / total) * 100))


def usage(res: Dict[str, Any], metric: str) -> Optional[float]:
    """把 PVE 的 cluster resources 条目换算成百分比。"""
    if metric == "cpu":
        cpu = res.get("cpu")
        if not isinstance(cpu, (int, float)):
            return None
        return max(0.0, min(100.0, cpu * 100))
    if metric == "mem":
        return _ratio(res, "mem", "maxmem")
    if metric == "disk":
        return _ratio(res, "disk", "maxdisk")
    return None


# guest agent 里那些「不是磁盘」的文件系统：内存盘、只读镜像层、容器 overlay。
# 它们的 used/total 与用户关心的剩余空间无关，混进整机磁盘总量会把真实占用稀释
# （tmpfs 动辄几十 G），或者把 docker 数据重复计数（overlay 本就落在根分区里）。
_PSEUDO_FS = frozenset(
    {"tmpfs", "devtmpfs", "ramfs", "overlay", "squashfs", "iso9660", "proc", "sysfs"}
)


async def vm_disk_fs_usage(
    client: Any, node: str, vmid: int
) -> Optional[Tuple[float, float, float]]:
    """虚拟机**整机**磁盘的 ``(使用率%, 已用字节, 总字节)``。

    虚拟机没有「已用 / 总量」这对现成字段：``/cluster/resources`` 里 qemu 条目的
    ``disk`` 恒为 0、``maxdisk`` 只是磁盘大小，拿它算出来永远是 0%（这正是
    「虚拟机磁盘告警不触发」的原因）。真实数据在客户机的 ``get-fsinfo`` 里。

    「磁盘使用率」的语义是**整机总量**：把所有真实文件系统的已用 / 总量分别
    累加后求占比，而不是取某个最满的分区 —— 取单个分区的话，一块几乎写满的
    数据盘会把「根分区还有大半空间」的机器误报成高水位，反之同理。已用 / 总量
    一并返回，供模板的 ``{used}`` / ``{total}`` 用 —— 只返回百分比的话，
    「硬盘： / 」这种空心行还是会出现在通知里。

    没装 / 没起 qemu-guest-agent 的机器拿不到数据 —— 返回 None，由调用方按
    「本轮不判定」处理，**不能当成 0%**，否则规则会一直静默。
    """
    try:
        entries = await client.qemu_agent_fsinfo(node, vmid)
    except Exception:
        return None
    used_total = 0.0
    total_total = 0.0
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        total = item.get("total-bytes")
        used = item.get("used-bytes")
        if not isinstance(total, (int, float)) or total <= 0:
            continue
        if not isinstance(used, (int, float)) or used < 0:
            continue
        if str(item.get("type") or "").lower() in _PSEUDO_FS:
            continue
        used_total += float(used)
        total_total += float(total)
    if total_total <= 0:
        return None
    pct = max(0.0, min(100.0, used_total / total_total * 100))
    return (pct, used_total, total_total)


async def vm_disk_usage(client: Any, node: str, vmid: int) -> Optional[float]:
    """虚拟机的整机磁盘使用率（%）。"""
    info = await vm_disk_fs_usage(client, node, vmid)
    return None if info is None else info[0]


def _match_target(
    rule: Dict[str, Any],
    res: Dict[str, Any],
    default_connection_id: Optional[str] = None,
) -> Optional[str]:
    """这条规则命中这条资源吗？命中返回展示名（通知正文用）。

    抽出来是因为「预取虚拟机磁盘使用率」和主循环必须用同一套判定，否则会出现
    「预取了但不评估」或「评估了却没数据」的两套口径。

    目标比对统一走 :func:`target_matches`（连接 + 节点 + VMID），不再拿展示名
    直接当身份：名字不唯一、也可能被改，靠它匹配会「一台机器的规则去报另一台」。
    """
    target_type = rule.get("target_type")
    if res.get("type") not in RESOURCE_TYPES.get(target_type, set()):
        return None
    metric = rule.get("metric")
    if target_type == "vm":
        # 模板一律跳过 —— 它们按设计就不运行。
        # 使用率类指标需要运行中的数据，关机机器也跳过；
        # 但「离线」「备份」与备份时效恰恰在关机时才有意义（关机机器照样会
        # 错过备份），不能跟着一起跳过。
        if res.get("template"):
            return None
        if str(res.get("status")) != "running" and metric not in (
            "offline",
            "backup",
            "backup_age",
        ):
            return None
    if target_type == "storage":
        # 未激活的存储（节点没挂上 / 刚被禁用）没有容量数据，评估它只会得到
        # 一条永远「未测到」的规则；容量为 0 的条目同理
        if res.get("active") is False:
            return None
        try:
            if float(res.get("maxdisk") or 0) <= 0:
                return None
        except (TypeError, ValueError):
            return None
    if not target_matches(
        rule.get("target"), res, target_type, default_connection_id
    ):
        return None
    return _label(res, target_type)


async def prefetch_vm_disk_usage(
    clients: Dict[str, Any],
    rules: Iterable[Dict[str, Any]],
    resources: List[Dict[str, Any]],
    default_connection_id: Optional[str] = None,
) -> Dict[Tuple[str, str, str], Optional[Tuple[float, float, float]]]:
    """本轮需要的虚拟机磁盘使用率与容量，一次并发取完。

    每台虚拟机一次 agent 往返，串行会拖慢整轮评估（agent 无响应时更久）。
    同一个 VM 常被多条规则指到，按 **(连接, 节点, VMID)** 去重后只取一次；并发
    压在 6 以内，避免把 PVE 的 agent 通道占满。连接必须进 key：两套集群各有一台
    100 号机器时，只按 (node, vmid) 去重会把 A 的磁盘用量贴到 B 的告警上。
    """
    targets: set = set()
    for rule in rules:
        if str(rule.get("metric")) != "disk":
            continue
        if str(rule.get("target_type")) != "vm":
            continue
        for res in resources:
            if _match_target(rule, res, default_connection_id) is None:
                continue
            # 只有 qemu 需要问 agent。容器的 cluster/resources 条目本来就有真实
            # 的 disk / maxdisk（lxc 报的是文件系统已用量），走 agent 反而会 404，
            # 取不到值就再也触发不了 —— 别把容器一起拖进来。
            if res.get("type") != "qemu":
                continue
            vmid = res.get("vmid")
            if not isinstance(vmid, int):
                continue
            targets.add(res_key(res))
    if not targets:
        return {}

    sem = asyncio.Semaphore(6)

    async def one(connection_id: str, node: str, vmid: str) -> Optional[Tuple[float, float, float]]:
        client = clients.get(connection_id)
        if client is None:
            return None
        async with sem:
            try:
                return await vm_disk_fs_usage(client, node, int(vmid))
            except (TypeError, ValueError):
                return None

    items = sorted(targets)
    results = await asyncio.gather(
        *(one(*item) for item in items), return_exceptions=True
    )
    out: Dict[Tuple[str, str, str], Optional[Tuple[float, float, float]]] = {}
    for key, value in zip(items, results):
        out[key] = None if isinstance(value, BaseException) else value
    return out


def _label(res: Dict[str, Any], target_type: str) -> str:
    if target_type == "node":
        return str(res.get("node") or "")
    if target_type == "storage":
        # 共享存储在所有节点上是同一份容量，展示与身份都只用 id；
        # 本地存储同名（典型是每台机器各有一份 local）时靠 @节点 区分，
        # 否则同一个 key 会被两台机器的容量互相覆盖。
        sid = str(res.get("storage") or "")
        if res.get("shared"):
            return sid
        return sid + "@" + str(res.get("node") or "")
    if target_type == "connection":
        return str(res.get("name") or res.get("connection_id") or "")
    return str(res.get("name") or res.get("vmid") or "")


def res_key(res: Dict[str, Any]) -> Tuple[str, str, str]:
    """资源在「连接 + 节点 + VMID」上的索引键（磁盘预取 / 恢复快照共用）。

    三样缺一不可：VMID 与节点名只在集群内唯一，少一个连接就会把另一套 PVE 上
    同号机器的数据（磁盘用量、容量、状态）贴到本轮的告警里。
    """
    return (
        str(res.get("connection_id") or ""),
        str(res.get("node") or ""),
        str(res.get("vmid") or ""),
    )


def target_ref_of(res: Dict[str, Any], target_type: str) -> str:
    """一条资源的对象身份：``<连接>:<节点>:<VMID>``（宿主机为 ``<连接>:<节点>``）。

    为什么连接必须进 ref：VMID 与节点名都只在**集群内**唯一。面板同时接多套
    PVE 时，两套集群各有一台 100 号机器、各有一台叫 ``pve`` 的节点是常态 ——
    只按「节点 + VMID」认对象，规则会命中另一套集群上的同号机器（推送内容全是
    那台机器的），告警 key 也会撞在一起（互相压制冷却、恢复时清错状态）。

    存储池与连接是两种「非资源」对象：

    * 存储池 —— ``<连接>:storage:<id>``。共享存储（NFS / Ceph）在所有节点上是
      同一份容量，必须合成一个对象，否则同一个池会按节点数报出好几条；本地存储
      的 id 在集群内唯一（每台机器各有一份 ``local``），因此也不需要带节点。
    * 连接 —— ``<连接>:connection``。它没有节点，也不属于任何人。
    """
    connection_id = str(res.get("connection_id") or "")
    node = str(res.get("node") or "")
    if target_type == "node":
        return (connection_id or "-") + ":" + node
    if target_type == "storage":
        return (connection_id or "-") + ":storage:" + _label(res, target_type)
    if target_type == "connection":
        return (connection_id or "-") + ":connection"
    vmid = str(res.get("vmid") or "")
    if vmid:
        return ownership.vm_ref(connection_id, node, vmid)
    return _label(res, target_type)


def parse_target_ref(target: Any) -> Optional[Tuple[str, str, str]]:
    """把规则目标拆成 ``(连接, 节点, VMID)``；不是对象 ref 时返回 ``None``。

    连接 id / 节点名 / VMID 都不含 ``:``，所以按 ``:`` 切分是安全的；反过来说，
    **不带 ``:`` 的目标一定是升级前的旧口径**（纯 VMID / 展示名 / 节点名），
    见 :func:`target_matches` 对旧口径的兼容处理。
    """
    text = str(target or "").strip()
    if not text or text == "*" or ":" not in text:
        return None
    parts = text.split(":", 2)
    if len(parts) < 2:
        return None
    return parts[0], parts[1], (parts[2] if len(parts) > 2 else "")


def legacy_target_matches(target: str, res: Dict[str, Any], target_type: str) -> bool:
    """升级前的目标口径：虚拟机比 VMID 或展示名，宿主机比节点名。

    存储池与连接是后加的对象类型，没有真正的「旧口径」；这里同样按名称比对，
    让手写进 settings 的裸存储名 / 连接名也能命中。
    """
    if target_type == "vm":
        return target == str(res.get("vmid") or "") or target == _label(res, target_type)
    if target_type == "storage":
        return target == str(res.get("storage") or "")
    if target_type == "connection":
        return target == str(res.get("connection_id") or "") or target == _label(
            res, target_type
        )
    return target == str(res.get("node") or "")


def _default_connection_id() -> str:
    """「兜底读取」那条连接的 id —— 升级前的巡检只读它。"""
    try:
        return str(store.get_active_connection_id() or "")
    except Exception:  # noqa: BLE001 - 读不到就当作「没有默认连接」
        return ""


def target_matches(
    target: Any,
    res: Dict[str, Any],
    target_type: str,
    default_connection_id: Optional[str] = None,
) -> bool:
    """这条规则的目标指的是不是这条资源。

    * ``*`` —— 全部对象；
    * 对象 ref —— 精确比对「连接 + 节点 + VMID」，跨连接的同号机器不会互相命中；
    * 旧口径（纯 VMID / 展示名 / 节点名）—— **只认默认连接**：升级前巡检只读
      这一条连接，这样存量规则「原来会响的仍然会响」，同时不再误伤其它集群上的
      同号机器。巡检会尽量把这类目标归一成 ref（见 :func:`upgrade_legacy_targets`）。
    """
    want = str(target or "*").strip() or "*"
    if want == "*":
        return True
    if parse_target_ref(want) is not None:
        return want == target_ref_of(res, target_type)
    default_cid = (
        _default_connection_id() if default_connection_id is None else default_connection_id
    )
    if str(res.get("connection_id") or "") != str(default_cid or ""):
        return False
    return legacy_target_matches(want, res, target_type)


def alarm_subject(res: Dict[str, Any], target_type: str) -> str:
    """告警状态的「对象身份」：告警 key 里用的那一截。

    必须**跨集群唯一**，所以用带连接的对象 ref（见 :func:`target_ref_of`）：
    展示名不唯一（Proxmox 允许同名），「节点 + VMID」也只是集群内唯一。
    展示名（``_label``）仍然只用于界面与通知正文，两者不要混用。
    """
    return target_ref_of(res, target_type)


def alarm_subject_of_row(row: Dict[str, Any]) -> str:
    """从 ``alert_active`` 的一行还原对象身份（恢复判定时用）。

    ``connection_id`` 是后加的列：升级前写下的行没有值，按「连接未知」（``-``）
    还原，调用方再用 :func:`legacy_subjects` 同时认旧口径的 key，存量告警不会
    因为换了 key 就「消失」。
    """
    target_type = str(row.get("target_type") or "")
    connection_id = str(row.get("connection_id") or "")
    node = str(row.get("node") or "")
    vmid = str(row.get("vmid") or "")
    if target_type == "vm" and vmid:
        return ownership.vm_ref(connection_id, node, vmid)
    if target_type == "node" and node:
        return (connection_id or "-") + ":" + node
    if target_type == "storage":
        # 行里存的是展示名（共享池是 id，本地池是 id@节点），正好与 ref 的尾段一致
        return (connection_id or "-") + ":storage:" + str(row.get("target") or "")
    if target_type == "connection":
        return (connection_id or "-") + ":connection"
    return str(row.get("target") or "")


def _snapshot_for(
    row: Dict[str, Any],
    vm_resources: Dict[Tuple[str, str, str], Dict[str, Any]],
    node_resources: Dict[Tuple[str, str], Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """恢复通知要用的本轮资源快照。

    先按行里的「连接 + 节点 + VMID」精确取；升级前写下的行没有连接信息，退回
    「节点 + VMID」—— **只有唯一命中才认**：多套集群同号时不猜，宁可让模板留空，
    也不要拿另一台机器的状态/容量去渲染这条恢复通知。
    """
    cid = str(row.get("connection_id") or "")
    node = str(row.get("node") or "")
    if str(row.get("target_type")) == "vm":
        vmid = str(row.get("vmid") or "")
        snapshot = vm_resources.get((cid, node, vmid))
        if snapshot is not None or cid:
            return snapshot
        matches = [
            item for key, item in vm_resources.items() if key[1] == node and key[2] == vmid
        ]
    else:
        snapshot = node_resources.get((cid, node))
        if snapshot is not None or cid:
            return snapshot
        matches = [item for key, item in node_resources.items() if key[1] == node]
    return matches[0] if len(matches) == 1 else None


def legacy_subjects(subject: str) -> List[str]:
    """对象身份的旧写法：更早按展示名，「节点 + VMID」是上一版的写法。

    界面上曾经先后用过这两种 key，恢复判定必须一并认，否则升级那一刻正在告警
    的机器会被当成「不属于任何人」静默清掉 —— 用户看到的是告警凭空消失。
    """
    text = str(subject or "")
    if text.count(":") >= 2:
        return [text.split(":", 1)[1]]
    return []


def host_address(client: Any) -> str:
    """面板访问该宿主机所用的 PVE 地址。"""
    return str(getattr(getattr(client, "conn", None), "host", "") or "")


async def adopt_active(
    active: Dict[str, Dict[str, Any]],
    old_owner: str,
    recipient: str,
    rule_id: Any,
    label: str,
    legacy_label: str = "",
) -> Dict[str, Any]:
    """把记在旧收件人名下的活动告警改挂到新收件人，返回那一行（可能为空）。

    升级前的 key 用的是「配规则的人」，改造之后用的是「机器归属者」：同一台机器
    在库里会换成另一个 key。只在「同一条规则 + 同一个对象」的旧 key 上动手，并且
    只在机器**还在告警**时发生 —— 已经恢复的旧行走正常的恢复流程，通知发给原收件人，
    那条告警本来就是他收到的，回一句「已经好了」不算错。

    不搬会怎样：新 key 在库里查不到，于是这台机器同时产生一条新告警（给机器主人）
    和一条「已恢复」（给旧归属），后者的时间戳还更新 —— 看着像告警刚响就自己好了。

    ``legacy_label`` 是升级前写下的「按展示名」的 key 尾巴：告警 key 先后用过
    「展示名」与「节点 + VMID」，现在是「连接 + 节点 + VMID」（见
    :func:`alarm_subject`），存量行如果不同时认一下旧写法，升级那一刻正在告警的
    机器会被重复告警一遍、再补一条恢复通知。
    """
    if not old_owner:
        return {}
    new_key = alarm_key(recipient, rule_id, label)
    tails = [label, *legacy_subjects(label)]
    if legacy_label and legacy_label != label:
        tails.append(legacy_label)
    # 收件人没变时旧行也在自己名下（换的只是 key 尾巴），两个名字都要认
    owners = [old_owner] if old_owner == recipient else [old_owner, recipient]
    for tail in tails:
        for owner in owners:
            key = alarm_key(owner, rule_id, tail)
            if key == new_key:
                # 已经在目标位置了：没有可搬的东西（第二次调用是空操作）
                continue
            row = active.pop(key, None)
            if row is None:
                continue
            moved = dict(row, username=recipient)
            await mark_active(new_key, moved)
            # 邮件计数走单独的列（不在 ACTIVE_COLUMNS 里，见 mark_mail_sent）：
            # 不搬的话新行会从「没发过邮件」重新开始，下一轮立刻补一封 —— 换个人收
            # 一条旧告警的副本，没有任何意义。
            mail_ts = int(row.get("mail_ts") or 0)
            mail_count = int(row.get("mail_count") or 0)
            if mail_ts or mail_count:
                await mark_mail_sent(new_key, mail_ts, mail_count)
                moved["mail_ts"] = mail_ts
                moved["mail_count"] = mail_count
            await clear_active(key)
            active[new_key] = dict(moved, alarm_key=new_key)
            return moved
    return {}


async def retarget_guest(
    connection_id: str, node: str, vmid: Any, new_owner: str
) -> int:
    """把某台客户机还挂着的活动告警改挂到新收件人名下，返回搬动条数。

    为什么改派时要搬：``alert_active`` 的主键是「收件人 | 规则 | 对象」
    （见 :func:`alarm_key`），收件人又按机器归属算。机器换了主人之后，旧行再也
    不会被本轮评估命中 —— 恢复流程找的是新 key，旧 key 只会一直躺在库里。表现
    出来就是「机器已经给别人了，告警还挂在我这儿」，而接手的人看不到这台机器
    正在告警，直到它下一次重新触发。

    只动「同一个对象」的行：``target_type`` 是 vm、节点与 VMID 相同，连接两边
    都有值时必须相等（任一为空按「未知」处理，与恢复判定的口径一致）。

    ``new_owner`` 为空表示这台机器被收回了（无主）：行会挪到空收件人名下，
    只有管理员看得到 —— 正是「无主机器由管理员兜底」的既有语义。
    """
    vmid_text = str(vmid if vmid is not None else "").strip()
    if not vmid_text:
        return 0
    node_text = str(node or "")
    cid = str(connection_id or "")
    target_owner = str(new_owner or "")

    active = await load_active()
    moved = 0
    for key, row in list(active.items()):
        if str(row.get("target_type") or "") != "vm":
            continue
        if str(row.get("node") or "") != node_text:
            continue
        if str(row.get("vmid") or "") != vmid_text:
            continue
        row_cid = str(row.get("connection_id") or "")
        if cid and row_cid and row_cid != cid:
            continue
        if str(row.get("username") or "") == target_owner:
            continue
        # key 形状固定是「收件人|规则id|对象」，只换第一段，后面整段照搬
        rest = str(key).partition("|")[2]
        if not rest:
            continue
        new_key = f"{target_owner}|{rest}"
        await mark_active(new_key, dict(row, username=target_owner))
        # 邮件计数不在 ACTIVE_COLUMNS 里（见 mark_mail_sent）：不搬就会从「没发过」
        # 重新开始，接手的人立刻补收一封旧告警的副本。
        mail_ts = int(row.get("mail_ts") or 0)
        mail_count = int(row.get("mail_count") or 0)
        if mail_ts or mail_count:
            await mark_mail_sent(new_key, mail_ts, mail_count)
        await clear_active(key)
        moved += 1
    return moved


async def detach_owner(username: str) -> int:
    """把一个已删除账号名下的告警规则转为「无主」，返回改动条数。

    规则是**监控配置**，删号时一并删掉等于静默关掉一台机器的告警，而那台机器
    可能还在（归属已随删号清空），恰恰更需要有人盯。留空的 ``username`` 在评估
    时归第一个管理员（见 :func:`evaluate` 的 fallback），可见性也只给管理员；
    规则本身继续生效，不会出现监控真空。
    """
    name = str(username or "").strip()
    if not name:
        return 0
    rules = await load_rules()
    changed = 0
    for rule in rules:
        if owner_of(rule) == name:
            rule["username"] = ""
            changed += 1
    if changed:
        await save_rules(rules)
    return changed


def _needed_connections(rules: Iterable[Dict[str, Any]]) -> Optional[set]:
    """这批规则真正要读哪几条连接；``None`` 表示「全都要」。

    规则目标已经是对象 ref 时，只有目标所属的连接有意义 —— 一套装了 10 条连接的
    面板、规则只落在其中 2 条上，就没必要每轮去问另外 8 条（这是「多连接巡检」
    唯一的额外开销来源，能省就省）。

    两种情况必须全量：

    * ``*`` 规则：它本来就覆盖所有机器；
    * 旧口径目标（裸 VMID / 名字）：要拿全量资源才能判断该归一到哪台
      （见 :func:`upgrade_legacy_targets`），而且它只认兜底连接。
    """
    needed: set = set()
    for rule in rules:
        target = str(rule.get("target") or "*").strip() or "*"
        if target == "*":
            return None
        parsed = parse_target_ref(target)
        if parsed is None:
            return None
        needed.add(parsed[0])
    return needed or None


def _alert_clients(rules: Iterable[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """本轮巡检要读的连接：``{connection_id: client}``。

    未指定 ``X-PVE-Connection``（定时巡检就是这种情况）时合并已保存的**相关**
    连接 —— 与 ``/vms`` / ``/nodes`` 列表同一口径：用户在那两处能选到的机器，
    巡检就必须看得到，否则「给另一套 PVE 上的机器配的规则」永远命中不到；但只读
    规则真正指向的那几条（见 :func:`_needed_connections`），不做无用功。

    指定了连接（顶栏聚焦某套集群时手动「立即检测」）则只读那一套。

    只读默认连接是「规则漏触发 + 推送别的虚拟机」的总根因：规则按 VMID 选目标，
    而 VMID 只在集群内唯一 —— 巡检只读 A 集群时，配在 B 集群上的规则要么永不命中，
    要么命中 A 集群上同号的那台机器。
    """
    scoped = requested_connection()
    needed = _needed_connections(rules)
    clients: Dict[str, Any] = {}
    try:
        pairs = all_connection_clients() or []
    except Exception:  # noqa: BLE001 - 连接列表读不到就退回兜底连接
        pairs = []
        logger.warning("告警巡检：读取连接列表失败", exc_info=True)
    for profile, client in pairs:
        cid = str((profile or {}).get("id") or "")
        if not cid or (scoped and cid != scoped):
            continue
        if needed is not None and cid not in needed:
            continue
        clients[cid] = client
    if not clients and needed:
        # 规则指着的连接一条都不在（连接被删/改名）：不要退回兜底连接去猜，
        # 那正是「命中另一套集群上同号机器」的老问题；本轮这些规则就是没得评。
        logger.warning(
            "告警巡检：规则指向的连接不存在（%s），本轮跳过", ", ".join(sorted(needed))
        )
        return {}
    if clients or scoped:
        return clients
    # 单连接 / 升级前的部署：没有连接列表，退回「兜底读取」的那一条
    try:
        client = get_client()
    except Exception:  # noqa: BLE001
        logger.warning("告警巡检：取不到 PVE 客户端", exc_info=True)
        return {}
    if not getattr(getattr(client, "conn", None), "configured", True):
        return {}
    return {str(_default_connection_id() or ""): client}


async def _collect_resources(clients: Dict[str, Any]) -> List[Dict[str, Any]]:
    """并发拉取各连接的资源清单，并给每条资源标注来源连接。

    每条连接独立失败：一条 PVE 掉了只跳过它自己，其它连接的规则照常评估（以前
    是 ``except: return []``，一台连不上整轮静默，用户看到的是「配了规则不响」）。
    """
    items = list(clients.items())
    if not items:
        return []
    results = await parallel(
        (client.cluster_resources() for _cid, client in items),
        limit=max(1, len(items)),
    )
    resources: List[Dict[str, Any]] = []
    failed: List[str] = []
    for (cid, _client), result in zip(items, results):
        if isinstance(result, BaseException):
            failed.append(cid)
            logger.warning("告警巡检：连接 %s 读取资源清单失败：%s", cid or "-", result)
            continue
        for res in result or []:
            if not isinstance(res, dict):
                continue
            item = dict(res)
            # 连接是「对象身份」的一部分（见 target_ref_of），这里统一标注，
            # 后面的命中判定、状态 key、归属查询、磁盘预取都按它分流。
            item["connection_id"] = cid
            resources.append(item)
    if failed and not resources:
        logger.warning("告警巡检：所有 PVE 连接都读取失败，本轮跳过")
    return _dedupe_storages(resources)


def _dedupe_storages(resources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """共享存储按 (连接, 存储 id) 只留一条。

    ``/cluster/resources`` 会把一份共享存储（NFS / Ceph）在每个能访问它的节点上
    各列一行，容量完全相同。不去重的话，一条 ``*`` 规则会对同一个池报出 N 条
    告警（N = 节点数），而且每条的 key 不同，恢复时又各发一次通知。
    本地存储（``shared`` 为假）保留原样：它们本来就是每台机器各一份。
    """
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for res in resources:
        if str(res.get("type")) != "storage" or not res.get("shared"):
            out.append(res)
            continue
        key = (str(res.get("connection_id") or ""), str(res.get("storage") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(res)
    return out


def connection_resources(clients: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把「一条 PVE 连接」也做成可被规则指向的对象。

    连接本身不在 ``/cluster/resources`` 里，但「连不上 PVE」恰恰是最该告警的一种
    故障 —— 它一发生，其它所有指标都跟着失明。这里按连接列表合成条目，状态由
    本轮探测结果决定（见 :func:`app.alertmetrics.build_context`）。
    """
    return [
        {
            "type": "connection",
            "connection_id": cid,
            "name": cid,
            "status": "online",
        }
        for cid in clients
    ]


def _client_of(res: Dict[str, Any], clients: Dict[str, Any]) -> Any:
    """这条资源所属连接的客户端。

    取不到时退回任意一条（只为兼容「资源没标连接」的老调用方式）；正常路径下
    资源一定带着 connection_id，绝不会问到另一套集群上去。
    """
    client = clients.get(str(res.get("connection_id") or ""))
    if client is not None:
        return client
    return next(iter(clients.values()), None)


async def upgrade_legacy_targets(
    rules: List[Dict[str, Any]],
    resources: List[Dict[str, Any]],
    book: "RecipientBook",
) -> List[Dict[str, Any]]:
    """把旧口径的规则目标（裸 VMID / 展示名 / 节点名）归一成对象 ref。

    为什么必须归一：旧目标是「裸 VMID」，而 VMID 只在集群内唯一。面板接多套 PVE
    时同一个 VMID 往往在两套集群上都存在，规则只能靠「默认连接」去猜（见
    :func:`target_matches`）—— 猜错的表现就是「配的是 A 机，报出来的却是 B 机、
    A 机反倒永远不响」。归一之后规则与机器一一对应。

    冲突（同一个旧目标同时对上多台机器）时优先取**规则主人自己名下**的那台：
    「给自己的机器配规则」是绝大多数用法，而默认连接上那台往往根本不属于他。
    仍然判不出来就原样保留（继续按默认连接解释，与升级前行为一致），只记一条
    日志 —— 猜错比不猜更糟。

    返回归一后的完整规则列表（写库失败时就是原列表）。
    """
    pending: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for rule in rules:
        target = str(rule.get("target") or "*").strip() or "*"
        if target == "*" or parse_target_ref(target) is not None:
            continue
        key = (owner_of(rule), str(rule.get("target_type") or ""), target)
        pending.setdefault(key, []).append(rule)
    if not pending:
        return rules

    patches: Dict[str, Tuple[str, str]] = {}
    for (rule_owner, target_type, target), group in pending.items():
        if target_type not in RESOURCE_TYPES:
            continue
        candidates = [
            res
            for res in resources
            if res.get("type") in RESOURCE_TYPES.get(target_type, set())
            and legacy_target_matches(target, res, target_type)
        ]
        if not candidates:
            continue
        chosen: Optional[Dict[str, Any]] = None
        if len(candidates) == 1:
            chosen = candidates[0]
        elif target_type == "vm":
            mine = [
                res
                for res in candidates
                if await book.guest_owner(res) == rule_owner
            ]
            if len(mine) == 1:
                chosen = mine[0]
        if chosen is None:
            logger.warning(
                "告警规则目标「%s」同时匹配 %d 个对象，无法自动归一，继续按默认连接解释",
                target,
                len(candidates),
            )
            continue
        ref = target_ref_of(chosen, target_type)
        if ref == target:
            continue
        for rule in group:
            rule_id = str(rule.get("id") or "")
            if rule_id:
                patches[rule_id] = (target, ref)

    if not patches:
        return rules

    # 重新读一遍再改：巡检在后台跑，期间用户可能刚保存过规则，不能拿本轮开头
    # 那份快照整体覆盖回去。只改「目标仍是当初那个旧值」的行，用户的新编辑优先。
    current = await load_rules()
    changed = False
    for rule in current:
        patch = patches.get(str(rule.get("id") or ""))
        if not patch or str(rule.get("target") or "") != patch[0]:
            continue
        rule["target"] = patch[1]
        changed = True
        logger.info(
            "告警规则「%s」的目标已归一为 %s",
            rule.get("name") or rule.get("id"),
            patch[1],
        )
    if not changed:
        return rules
    await save_rules(current)
    return current


async def evaluate(owner: Optional[str] = None) -> List[Dict[str, Any]]:
    """拉取 PVE 资源，检查启用的规则：超阈值发告警，回落则发恢复通知。

    ``owner=None`` 表示评估全部用户（定时任务用）；传用户名则只评估该用户的规则与
    告警状态（用户手动「立即检测」用）。

    **收件人跟着机器归属走，不跟规则归属走**（见 :class:`RecipientBook`）：管理员
    给全部虚拟机配一条规则，告警照样落到每台机器的主人手上；宿主机与没有归属的
    机器才回落到配规则的人。普通用户（没有全局视野的角色）配的规则是**自己的**：
    ``*`` 只覆盖**自己名下**的机器（没有归属记录的也不算），告警只发给自己 ——
    否则新账号配完规则，告警全被投到机器归属者那里，他一条也收不到；而把无主机器
    也算进来，等于让任何人都能用一条 ``*`` 规则订阅到不在自己名下的机器告警。
    """
    await init_table()
    all_rules = await load_rules()
    scoped_rules = (
        [r for r in all_rules if owner_of(r) == owner]
        if owner is not None
        else list(all_rules)
    )
    rules = [r for r in scoped_rules if r.get("enabled")]
    if not rules:
        # 规则被全部停用/删除：清理它们的告警状态，避免下次重新启用时误报恢复。
        # 只清资源巡检自己写的行（见 _is_resource_source）：`owner is None` 时这里
        # 拿到的是全表，不过滤就等于把 frp / 端口 / PBS 的活动告警一并抹掉。
        scope_ids = {str(r.get("id")) for r in scoped_rules}
        for key, row in (await load_active()).items():
            if not _is_resource_source(row.get("notify_source")):
                continue
            if owner is not None and str(row.get("rule_id")) not in scope_ids:
                continue
            await clear_active(key)
        return []
    # 逐条连接读资源清单：规则的目标带连接（见 target_ref_of），只读默认连接会
    # 让「配在另一套 PVE 上」的规则永远命中不到；反过来，默认连接上恰好有同号
    # 机器时又会把别人的告警推出去。口径与 /vms、/nodes 列表保持一致。
    clients = _alert_clients(rules)
    if not clients:
        logger.warning("告警巡检：没有可用的 PVE 连接，本轮跳过")
        return []
    resources = await _collect_resources(clients)
    if any(str(rule.get("target_type")) == "connection" for rule in rules):
        # 「连接不可达」不依赖资源清单：PVE 全掉线时 resources 恰好是空的，
        # 而这条规则恰恰要在那时报警，所以连接本身也要成为一个可指向的对象。
        resources = resources + connection_resources(clients)
    if not resources:
        return []
    now = time.time()
    fired: List[Dict[str, Any]] = []
    # 本轮各对象的实测值（key -> 百分比）。**包含回落的对象**：恢复通知要拿它
    # 当「当前值」，只记超阈值的那批会让恢复时查不到数（见下面的写入口）。
    measured: Dict[str, float] = {}
    alarming: set = set()
    default_cid = _default_connection_id()
    # 「机器归谁，告警就找谁」：归属表与账号清单在本轮里各只读一次
    # （RecipientBook 内部按需加载，规则里没有虚拟机目标时一个查询都不发）。
    book = RecipientBook()
    # 旧口径的目标（裸 VMID / 展示名）尽量归一成对象 ref：不归一的话，配在另一套
    # 集群上的机器永远命中不到，只能命中默认连接上的同号机器（就是「规则 A 报出
    # 了机器 B」的成因）。
    all_rules = await upgrade_legacy_targets(all_rules, resources, book)
    rules = [
        r
        for r in all_rules
        if r.get("enabled") and (owner is None or owner_of(r) == owner)
    ]
    if not rules:
        return []
    enabled_ids = {str(r.get("id")) for r in rules}
    # 恢复通知要沿用规则上的渠道开关 / 模板 / 级别：告警状态行只存了 rule_id，
    # 这里按 id 索引一份（id 在同一老板本里可能跨用户撞车，取先出现的那条；
    # 现行 save_rules_for 已保证同一用户内唯一，跨用户撞车只影响恢复文案的
    # 模板选择，不会影响收件人）。
    rule_by_id: Dict[str, Dict[str, Any]] = {}
    for rule in rules:
        rule_by_id.setdefault(str(rule.get("id")), rule)
    active = await load_active()
    if owner is not None:
        # 「立即检测」只看自己名下规则的状态。不能按 username 过滤：状态现在记在
        # **收件人**（机器归属者）名下，和配规则的人未必是同一个。按规则 id 过滤
        # 才能连同该用户已停用规则留下的状态一起清理（见下面的恢复/清理分支）。
        own_ids = {str(r.get("id")) for r in all_rules if owner_of(r) == owner}
        active = {
            key: row
            for key, row in active.items()
            if str(row.get("rule_id")) in own_ids
        }
    # 虚拟机磁盘使用率要逐台问 guest agent，先并发取好（没有这类规则时是空表）
    disk_usage = await prefetch_vm_disk_usage(clients, rules, resources, default_cid)
    # 其余指标的数据源都不在资源条目里（节点状态 / 备份任务 / 历史速率 /
    # 磁盘健康 / agent / 连接探测）：按本轮用到的指标按需采集，一个多余的请求都不发
    mctx = await alertmetrics.build_context(
        clients, {str(rule.get("metric")) for rule in rules}, resources
    )
    # 本轮拿不到实测值的对象：既不判超阈值，也不能被恢复逻辑当成「已恢复」
    unmeasured: set = set()
    # 规则按**配置者**分组（决定兜底收件人、也决定旧数据的归属）；
    # 实际投递用哪个通道与冷却，按下面算出来的收件人走。
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for rule in rules:
        groups.setdefault(owner_of(rule), []).append(rule)
    need_fallback = "" in groups or any(
        not str(row.get("username") or "") for row in active.values()
    )
    fallback = await store.first_admin_username() if need_fallback else ""
    if fallback and "" in groups:
        # 没有归属的规则（手工写进 settings 的旧数据）算作管理员的
        groups.setdefault(fallback, []).extend(groups.pop(""))
    channels = ChannelCache()
    # 规则级覆盖的总开关只读一次：一轮巡检里所有规则用同一份结论，避免保存
    # 恰好发生在循环中途时，前半轮按旧语义、后半轮按新语义。
    overrides_enabled = await load_rule_overrides()
    # 命名模板库按**规则所有者**缓存：同一批规则通常属于同一个人，逐条读库
    # 没有意义；收件人语言在取通道时已经钉好，这里只做查表。
    libraries: Dict[str, Dict[str, Dict[str, Any]]] = {}

    async def library_of(name: str) -> Dict[str, Dict[str, Any]]:
        key = str(name or "")
        if key not in libraries:
            libraries[key] = {
                str(entry["id"]): entry
                for entry in await load_template_library(key)
            }
        return libraries[key]

    for rule_owner, owner_rules in groups.items():
        # 规则的主人是不是「能看到全局机器」的角色（管理员 / 区域管理员）：
        # 决定这条规则按机器归属投递，还是只在自己名下生效、发给自己。
        supervisor = await book.is_supervisor(rule_owner)
        owner_library = await library_of(rule_owner)
        for rule in owner_rules:
            target_type = rule.get("target_type")
            metric = rule.get("metric")
            # 这条规则归哪个资源子域：告警状态、投递门禁与历史记录必须共用
            # 同一个来源，否则「告警时按可用性停、恢复时却按性能放行」。
            notify_source = resource_domain(metric)
            for res in resources:
                # 判定与「预取磁盘使用率」共用同一套（见 _match_target），
                # 两边口径一旦不同就会漏评估或拿不到数据。
                label = _match_target(rule, res, default_cid)
                if label is None:
                    continue
                # 告警状态的 key 用「连接 + 节点 + VMID」：跨集群也不会有两台机器
                # 共用一个 key（见 alarm_subject）。
                subject = alarm_subject(res, target_type)
                if not supervisor and target_type == "vm":
                    # 普通用户没有全局视野：他的规则只覆盖**自己名下**的机器，
                    # 目标写 ``*`` 还是具体某一台都一样 —— 否则新账号一条 ``*``
                    # 规则会把别人的机器也算进来，而告警又按机器归属投给了别人
                    # （他自己什么也看不到）；手写一个别的机器的 ref 更会直接把
                    # 别人的告警拉进自己的页面。
                    # **没有归属记录的机器同样不算**：它不属于任何人，却也绝不
                    # 属于规则创建者。以前留给普通用户是怕「无主机器没人报」，
                    # 代价是任何人都能配一条 ``*`` 规则，把面板之外建的 / 对账
                    # 清掉的机器（名称、节点、指标值）全订阅到自己名下 —— 这些
                    # 机器在 /vms 里对普通用户本来是看不见的。无主机器的告警由
                    # 管理员的规则兜底（supervisor 规则会把它们回落到配规则的人）。
                    machine_owner = await book.guest_owner(res)
                    if machine_owner != rule_owner:
                        continue
                # 管理员 / 区域管理员配的规则是「全局规则」：规则是人配的，机器是
                # 有主的，该处理这条告警的是机器归属者。宿主机 / 没有归属的机器
                # 回落到配规则的人（见 RecipientBook）。普通用户配的规则发给自己。
                if supervisor:
                    recipient = await book.guest_recipient(rule_owner, res)
                else:
                    recipient = rule_owner
                # 按收件人的语言渲染：巡检是后台跑的，没有请求上下文，
                # 不钉住的话整轮都会按面板默认语言发出去（见 resolve_language）。
                chans = await channels.of(recipient)
                feishu = chans["feishu"]
                email_cfg = chans["email"]
                webhook_cfg = chans["webhook"]
                # 有效渠道与最终模板都在这里算好：发送、历史记录、冷却推进
                # 必须共用同一份结论，否则「历史写了邮件、实际没发」。
                plan = effective_channels(
                    rule,
                    feishu,
                    email_cfg,
                    webhook_cfg,
                    routing=chans.get("routing"),
                    overrides_enabled=overrides_enabled,
                )
                effective_template = compose_rule_template(
                    rule,
                    chans.get("template"),
                    owner_library.get(str(rule.get("template_id") or "")),
                    i18n.current_language(),
                    overrides_enabled=overrides_enabled,
                )
                cooldown = int(feishu.get("cooldown") or 600)
                # 邮件有自己的一套节奏（间隔 + 次数上限），不再跟飞书的冷却绑定：
                # 以前它只能蹭 feishu.cooldown，调飞书的冷却会连带改掉邮件，反之亦然。
                mail_on = bool(email_cfg.get("enabled"))
                mail_interval = int(email_cfg.get("interval") or 0)
                mail_max = int(email_cfg.get("max_repeats") or 0)

                metric_spec = alertmetrics.METRIC_SPECS.get(str(metric))
                state_text = ""
                if metric in STATE_METRICS:
                    # 状态型指标：不看阈值，只看是否偏离期望。
                    # 各类状态的含义不同（离线比状态、备份看最近一次任务、磁盘健康看
                    # SMART/ZFS、连接看探测结果），判定集中在 alertmetrics。
                    ok, state_text = alertmetrics.state_ok(
                        str(metric), res, mctx
                    )
                    if ok:
                        continue
                    value = 0.0
                    threshold = 0.0
                else:
                    if (
                        metric == "disk"
                        and target_type == "vm"
                        and res.get("type") == "qemu"
                    ):
                        # 虚拟机磁盘已用量只能来自 guest agent（cluster/resources
                        # 里 qemu 的 disk 恒为 0，算出来永远是 0%）。
                        # 容器不走这条路：它的 disk 字段就是真实已用量。
                        # key 带连接：跨集群同号机器不能互相取数。
                        disk_info = disk_usage.get(res_key(res))
                        value = None if disk_info is None else disk_info[0]
                    else:
                        value = usage(res, metric)
                        if value is None:
                            # 节点状态 / 备份任务 / 历史速率 / 容量预测这些不进
                            # cluster/resources 的指标，从本轮采集的上下文里取
                            value = alertmetrics.measure(str(metric), res, mctx)
                    if value is None:
                        # 数据缺失（典型：没装 qemu-guest-agent、刚加的面板还没有
                        # 历史采样）—— 本轮不判定，但要让恢复逻辑知道「没测到」，
                        # 别把静默当成已恢复。
                        unmeasured.add(alarm_key(recipient, rule.get("id"), subject))
                        continue
                    threshold = float(
                        rule.get("threshold")
                        if rule.get("threshold") is not None
                        else (metric_spec.default if metric_spec else 80.0)
                    )
                    # 容量预测是「剩余天数低于阈值」，方向与其余指标相反
                    if not alertmetrics.exceeds(str(metric), value, threshold):
                        # 没超阈值也要把本轮实测值记下来：恢复通知要展示「现在是
                        # 多少」。只记超阈值的那批，恢复时这里永远查不到它，只能
                        # 回落到告警当时存下的值，于是卡片上会出现「当前值 18.2
                        # MB/s（阈值 10.0 MB/s）已恢复」这种自相矛盾的提示。
                        measured[alarm_key(recipient, rule.get("id"), subject)] = value
                        continue

                # key 带上收件人：同一对象对不同人（同一台机器被多人关注过）各自
                # 独立计数与冷却，不会因为谁先触发就把别人的冷却一起推后
                key = alarm_key(recipient, rule.get("id"), subject)
                measured[key] = value
                alarming.add(key)
                # 冷却时间以库里的告警状态为准，重启后不会重复轰炸
                # prev 非空 = 上一轮它就在告警中，这一轮属于「重复轮次」：
                # 该提醒还是提醒，提醒成功也照记一条（标 is_repeat，见 record）
                prev = active.get(key) or {}
                if not prev:
                    # 升级前这条告警记在「配规则的人」名下：把旧行接到新 key 上
                    # （冷却与邮件计数一并带过去）。不接的话同一台机器会同时收到
                    # 一条新告警和一条发给旧归属的「恢复」，后者纯属噪声。
                    prev = await adopt_active(
                        active,
                        rule_owner,
                        recipient,
                        rule.get("id"),
                        subject,
                        legacy_label=label,
                    )
                last = float(prev.get("ts") or 0)
                base_due = now - last >= cooldown
                # 邮件单独判一次：间隔 + 次数上限。两次判断互不牵连，所以
                # 「飞书还在冷却」不会把邮件一起按住，反之亦然。
                mail_ts = float(prev.get("mail_ts") or 0)
                mail_count = int(prev.get("mail_count") or 0)
                mail_due = mail_on and (mail_max <= 0 or mail_count < mail_max)
                if mail_due:
                    # 第一封一定发；之后按间隔，interval=0 表示只提醒首次
                    mail_due = mail_count == 0 or (
                        mail_interval > 0 and now - mail_ts >= mail_interval
                    )
                if not base_due and not mail_due:
                    continue
                # 维护窗口 / 静默 TTL：巡检与状态判定照跑，但这一轮不产生任何通知
                # 与历史。不推进 ts / mail_count，窗口结束后的第一轮该提醒就提醒。
                # 恢复通知在下面的恢复分支单独处理（静默期间恢复不打扰）。
                if overrides_enabled and rule_silenced(rule, now):
                    continue
                # 真正要发的那几个渠道：规则级关闭的渠道即使到点也不算「本轮有投递」。
                due_feishu = base_due and plan["channels"][CHANNEL_FEISHU]
                due_email = mail_due and plan["channels"][CHANNEL_EMAIL]
                due_hook = base_due and plan["channels"][CHANNEL_WEBHOOK]
                any_effective = any(plan["channels"].values())
                if not (due_feishu or due_email or due_hook):
                    # 全部外部渠道都被规则/路由关掉时，仍按冷却节奏留一条历史与
                    # 站内信（让用户知道「规则在命中，只是没往外发」）；只要有渠道
                    # 可用，就只在该渠道真的到点时才进记录，避免「邮件冷却中」
                    # 被记成一条「通知已停用」。
                    if any_effective or not (base_due or mail_due):
                        continue
                metric_label = i18n.tr(
                    METRIC_LABELS.get(rule.get("metric"), str(rule.get("metric")))
                )
                kind = {
                    "node": i18n.pick("宿主机", "Node"),
                    "storage": i18n.pick("存储池", "Storage"),
                    "connection": i18n.pick("PVE 连接", "PVE connection"),
                }.get(target_type, i18n.pick("虚拟机", "VM"))
                node = str(res.get("node") or "-")
                status = str(res.get("status") or "-")
                if target_type == "storage":
                    status = "active" if res.get("active") else "inactive"
                elif target_type == "connection":
                    status = "online" if mctx.link_ok.get(
                        str(res.get("connection_id") or ""), True
                    ) else "offline"
                vmid = res.get("vmid") if target_type == "vm" else None
                # 一律用**资源所属连接**的客户端：IP 解析与宿主机地址都必须是
                # 那台机器自己的 PVE，拿默认连接去问只会问到另一套集群。
                res_client = _client_of(res, clients)
                # 虚拟机优先取 Guest Agent / cloud-init 里的地址，宿主机用 PVE 接入地址
                if target_type == "vm":
                    ip = await resolve_vm_ip(res_client, node, vmid)
                elif target_type == "connection":
                    ip = ""
                else:
                    ip = host_address(res_client)
                # 纯文本摘要仅用于面板历史记录展示，推送走卡片
                if metric in STATE_METRICS:
                    detail_text = (
                        metric_label
                        + i18n.tr("：")
                        + (state_text or i18n.tr("状态异常"))
                    )
                else:
                    # 单位跟着指标走：负载是倍率、备份时效是小时、速率是 MB/s，
                    # 一律套「88.0%」会把它们全说错
                    detail_text = (
                        metric_label
                        + i18n.tr("：")
                        + alertmetrics.format_value(str(metric), value)
                        + i18n.tr("（阈值 ")
                        + alertmetrics.format_threshold(str(metric), threshold)
                        + i18n.pick("）", ")")
                    )
                # 模板里的 {used}/{total}（「内存 12.3 GB / 16.0 GB」）。
                # 只有内存与磁盘有意义，CPU 返回空串，模板里不会凭空多出 0.0 GB。
                used, total = _metric_capacity(res, str(rule.get("metric")), mctx)
                if metric == "disk" and res.get("type") == "qemu":
                    # qemu 的 disk 恒为 0，容量同样要问 guest agent（上面取
                    # 使用率用的就是这份），否则模板里「硬盘： / 」又是一行空心。
                    disk_info = disk_usage.get(res_key(res))
                    if disk_info:
                        used, total = _capacity(disk_info[1]), _capacity(disk_info[2])
                text = (
                    kind + i18n.tr("：") + label + chr(10)
                    + detail_text + chr(10)
                    + (i18n.tr("IP：") + ip + chr(10) if ip else "")
                    + i18n.tr("节点：") + node + chr(10)
                    + i18n.tr("状态：") + status
                )
                card = build_alert_card(
                    rule,
                    kind=kind,
                    label=label,
                    metric=rule.get("metric"),
                    value=value,
                    threshold=threshold,
                    node=node,
                    status=status,
                    ip=ip,
                    vmid=vmid,
                    at=now,
                    cooldown=cooldown,
                    target_type=target_type,
                    state_note=state_text,
                )
                # 各发各的：用**收件人**自己的通道（飞书 / 邮件 / 通用 Webhook）推送。
                # context 供通用 Webhook 的请求体模板取用（飞书走卡片、邮件走正文，
                # 只有自定义 Webhook 需要这些散字段）。
                alert_title = kind + i18n.tr("：") + label
                # 本轮不该发的通道就地置为未启用：dispatch 只管「发什么」，
                # 「这一步该不该发」由 base_due / mail_due 与有效渠道共同决定。
                # 单独取变量是因为历史行的渠道必须按**同一份**配置算（见 channel_ids）
                send_feishu = feishu if due_feishu else {**feishu, "enabled": False}
                send_email = email_cfg if due_email else {**email_cfg, "enabled": False}
                send_hook = webhook_cfg if due_hook else {**webhook_cfg, "enabled": False}
                # 全部外部渠道都关时 dispatch 会返回「已停用」，但站内信与历史仍要
                # 留一条 —— 这正是「规则在命中、只是没有往外发」的可观测性。
                dispatch_plan = {
                    **plan,
                    "channels": {
                        CHANNEL_FEISHU: due_feishu,
                        CHANNEL_EMAIL: due_email,
                        CHANNEL_WEBHOOK: due_hook,
                    },
                }
                # 只有规则真的覆盖了模板时才把合并结果显式传给 dispatch：
                # 传空模板会绕过 dispatch 自己「读用户模板」的逻辑；不传则与
                # 升级前完全一致（用户模板仍由 dispatch 加载）。
                rule_template_override = bool(
                    overrides_enabled
                    and (
                        (rule.get("template") or {}).get("enabled")
                        or rule.get("template_id")
                    )
                )
                dispatch_kwargs: Dict[str, Any] = {
                    "source": notify_source,
                    "webhook": send_hook,
                    "context": {
                        "level": "alarm",
                        "title": alert_title,
                        "text": text,
                        "rule": str(rule.get("name") or ""),
                        "severity": i18n.tr(SEVERITY_LABELS[plan["severity"]]),
                        "kind": kind,
                        "target": label,
                        "target_type": target_type,
                        "metric": metric_label,
                        # 模板页签的选择依据（见 dispatch）；不进占位符清单
                        "metric_key": str(rule.get("metric") or ""),
                        # 状态型指标（离线 / 备份失败 / 磁盘健康）没有数量值：置空让
                        # 模板里「{metric}：{value}{unit}（阈值 {threshold}{unit}）」
                        # 这行整行省略，而不是渲染成「离线：0.0%」。
                        "value": "" if metric in STATE_METRICS else format(value, ".1f"),
                        "threshold": ""
                        if metric in STATE_METRICS
                        else alertmetrics.threshold_number(str(metric), threshold),
                        # 单位单独给一个占位符：模板不能把 % 写死，否则负载会是
                        # 「2.1%」、备份时效会是「36.5%」
                        "unit": ""
                        if metric in STATE_METRICS
                        else alertmetrics.unit_suffix(str(metric)),
                        "used": used,
                        "total": total,
                        "node": node,
                        "vmid": "" if vmid is None else vmid,
                        "status": status,
                        "ip": ip,
                        "time": _now_text(now),
                    },
                }
                if rule_template_override:
                    dispatch_kwargs["template"] = effective_template
                ok, detail = await dispatch(
                    recipient,
                    send_feishu,
                    send_email,
                    alert_title,
                    text,
                    card,
                    **dispatch_kwargs,
                )
                state = {
                    # 告警归收件人（机器归属者）：他的告警页与站内铃铛才看得到这条
                    "username": recipient,
                    "rule_id": rule.get("id"),
                    "rule_name": rule.get("name"),
                    "target_type": target_type,
                    "target": label,
                    "metric": rule.get("metric"),
                    "value": round(value, 1),
                    "threshold": threshold,
                    "node": node,
                    "ip": ip,
                    "vmid": vmid,
                    # 来源连接：恢复判定靠它还原对象身份（见 alarm_subject_of_row）
                    "connection_id": str(res.get("connection_id") or ""),
                    # ts 是飞书 / Webhook 的冷却时间戳：只有这一轮真按整轮节奏发过
                    # 才推进它，否则「仅邮件提醒」那轮会把飞书的节奏一起往后推。
                    # 全部渠道都被关闭时仍推进：否则每 60 秒都会重复记一条「已停用」。
                    "ts": int(now)
                    if base_due and (due_feishu or due_hook or not any_effective)
                    else int(last),
                    # 这两列不在 ACTIVE_COLUMNS 里，mark_active 不会写它们；放进
                    # state 只是让内存里的 active 行带着最新的邮件计数进入下一轮。
                    # 只有邮件**真的发了**才计数：规则关掉邮件后，计数不该继续涨。
                    "mail_ts": int(now) if due_email else int(mail_ts),
                    "mail_count": mail_count + (1 if due_email else 0),
                    # 只给站内消息用来判断该跳 /vms 还是 /lxc：qemu 与 lxc 的
                    # 详情页是两套。mark_active 按固定列写库，多出来的键会被忽略，
                    # 但它会留在内存里的 active 行上，恢复通知也能用上。
                    "guest_type": res.get("type") if target_type == "vm" else "",
                    "notify_source": notify_source,
                }
                await mark_active(key, state)
                if due_email:
                    # 邮件计数单独落库（理由见 mark_mail_sent 的注释）
                    await mark_mail_sent(key, int(now), mail_count + 1)
                active[key] = dict(state, alarm_key=key)
                entry = {
                    **state,
                    "result": "sent" if ok else "failed",
                    "detail": detail,
                    "kind": "alarm",
                    # 级别与正文随行落库：规则之后改了级别 / 文案，历史仍是当时那份
                    "severity": plan["severity"],
                    "message": text,
                }
                await record(
                    entry,
                    source=notify_source,
                    repeat=bool(prev),
                    channels=plan_channel_ids(dispatch_plan),
                )
                entry["text"] = text
                fired.append(entry)

    # ---- 恢复通知：上一轮告警中、本轮已不再超阈值的对象 ----
    # 本轮的资源快照按可寻址的 key 建索引：恢复通知的模板变量（状态、容量）
    # 从这里取实时值，而不是像以前那样一律留空 —— 否则用户自定义模板渲染出来
    # 全是空心行（「内存使用率： %（阈值 70.0%）」就是这么来的）。
    vm_resources: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    node_resources: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for res in resources:
        if res.get("type") in ("qemu", "lxc"):
            vm_resources[res_key(res)] = res
        elif res.get("type") == "node":
            node_resources[res_key(res)[:2]] = res
    for key, row in list(active.items()):
        if key in alarming:
            continue
        if not _is_resource_source(row.get("notify_source")):
            # 别的来源（frp / 端口 / SSH / PBS / 配额）的告警状态不归这里管。
            # 不加这一层，下面「key 对不上就清」会把它们当成升级遗留行清掉：
            # 那些 key 的尾段由各自模块自造（如 frp 的 ``sid:spike:proxy:dir``），
            # 永远还原不出 alarm_subject_of_row 的形态，于是每分钟被清一次 ——
            # 冷却、quiet_cycles、邮件计数全部失效，同一条告警每轮都算首次。
            continue
        if key in unmeasured:
            # 本轮没取到数据（agent 未就绪 / 无响应）：保持告警状态，不发恢复
            continue
        # 状态记的 username 就是这条告警的收件人（机器归属者），恢复通知原路返回
        row_owner = str(row.get("username") or "") or fallback
        # 恢复通知同样按收件人语言，且每行可能属于不同用户，逐行钉
        i18n.pin_language(await resolve_language(row_owner))
        # key 的尾巴先后有三种写法：最早是展示名，后来是「节点 + VMID」，
        # 现在是「连接 + 节点 + VMID」（alarm_subject）。三种都认，否则升级那一刻
        # 正在告警的行会被当成「不属于任何人」静默清掉 —— 用户看到的是告警凭空
        # 消失、也收不到恢复通知。
        subject = alarm_subject_of_row(row)
        expected = {
            alarm_key(row_owner, row.get("rule_id"), tail)
            for tail in (
                subject,
                *legacy_subjects(subject),
                str(row.get("target") or ""),
            )
        }
        if key not in expected:
            # 旧版（未按用户拆分）遗留的状态：静默清理，不误报恢复
            await clear_active(key)
            continue
        if str(row.get("rule_id")) not in enabled_ids:
            # 规则被停用或删除：静默清理状态，不打扰用户。
            # 比对的是**全部在评估的规则**而不是收件人名下的规则 —— 告警和规则
            # 已经不挂在同一个人名下了，按人找必然找不到，会误判成「规则没了」。
            await clear_active(key)
            continue
        if not await recovery_confirmed(key, row):
            # 只是本轮掉回阈值下方，还没到「连续 N 轮正常」的确认门槛：
            # 不发恢复通知、也不清状态（清了等于连冷却一起丢掉，下一轮立刻又告警）
            continue
        recovery_metric = str(row.get("metric") or "")
        value = measured.get(key)
        # 阈值用**这一轮生效的**那个，和上面的实测值配对。规则在告警期间被上调
        # （10 → 20）后，18.2 会被正常判为已恢复，卡片却写「18.2（阈值 10.0）
        # 已恢复」—— 又变回自相矛盾。规则已改到别的指标上时数字配不上，退回
        # 告警行里存的那份。
        recovery_rule = rule_by_id.get(str(row.get("rule_id"))) or {}
        recovery_threshold = row.get("threshold")
        if str(recovery_rule.get("metric") or "") == recovery_metric:
            if recovery_rule.get("threshold") is not None:
                recovery_threshold = recovery_rule.get("threshold")
        card = build_recovery_card(
            row, value, at=now, threshold=recovery_threshold
        )
        recovery_text = (
            str(row.get("target") or "-")
            + i18n.pick(" 的 ", " · ")
            + i18n.tr(str(METRIC_LABELS.get(row.get("metric"), row.get("metric"))))
            + i18n.pick(" 已恢复正常", " recovered")
        )
        # 模板变量尽量取本轮资源快照里的实时值（状态、内存 / 磁盘容量）。
        # 状态型指标没有百分比，下面会把 value_text 置空，让
        # render_alert_template 把「当前值」那一行整行省略。
        snapshot = _snapshot_for(row, vm_resources, node_resources)
        if snapshot:
            recovery_status = str(snapshot.get("status") or "")
            used, total = _metric_capacity(snapshot, recovery_metric, mctx)
            if recovery_metric == "disk" and snapshot.get("type") == "qemu":
                disk_info = disk_usage.get(res_key(snapshot))
                if disk_info:
                    used, total = _capacity(disk_info[1]), _capacity(disk_info[2])
        else:
            recovery_status, used, total = "", "", ""
        if recovery_metric in STATE_METRICS:
            # 状态型指标没有百分比，置空省掉「离线：0.0%」这种空心行
            value_text = ""
        elif value is None:
            # 本轮压根没测到（典型：这条指标已经从规则里删掉）。不知道就写不知道，
            # 不能拿告警时存下的 value 顶替 —— 「18.2（阈值 10.0）已恢复」会把
            # 一条正常恢复印成「根本没解除」。
            value_text = "—"
        else:
            value_text = format(float(value), ".1f")
        try:
            # 阈值只给数字，单位由 {unit} 提供：模板里写 {threshold}{unit}
            threshold_text = alertmetrics.threshold_number(
                recovery_metric, float(recovery_threshold)
            )
        except (TypeError, ValueError):
            threshold_text = ""
        # 告警当初发给谁，恢复就发给谁（同一条链路的收尾）
        chans = await channels.of(row_owner)
        feishu = chans["feishu"]
        email_cfg = chans["email"]
        # 恢复通知沿用告警那条规则上的静默 / 维护 / 渠道 / 模板：否则「告警时静默、
        # 恢复时突然发一条」会让人以为系统只发了半条链路。静默期间恢复直接清状态。
        # 恢复通知按**告警当初的指标**归域：活动行里存了 notify_source，
        # 但升级前的旧行可能还是父来源，统一从 metric 重新推导才能覆盖两种数据。
        recovery_source = resource_domain(row.get("metric"))
        if overrides_enabled and rule_silenced(recovery_rule, now):
            await clear_active(key)
            continue
        plan = effective_channels(
            recovery_rule,
            feishu,
            email_cfg,
            chans["webhook"],
            routing=chans.get("routing"),
            overrides_enabled=overrides_enabled,
        )
        recovery_library = await library_of(owner_of(recovery_rule))
        effective_template = compose_rule_template(
            recovery_rule,
            chans.get("template"),
            recovery_library.get(str(recovery_rule.get("template_id") or "")),
            i18n.current_language(),
            overrides_enabled=overrides_enabled,
        )
        recovery_title = i18n.tr("恢复通知：") + str(row.get("target") or "-")
        recovery_kwargs: Dict[str, Any] = {
            "source": recovery_source,
            "webhook": chans["webhook"],
            "context": {
                "level": "recovery",
                "title": recovery_title,
                "text": recovery_text,
                "rule": str(row.get("rule_name") or ""),
                "severity": i18n.tr(SEVERITY_LABELS[rule_severity(recovery_rule)]),
                "kind": {
                    "node": i18n.pick("宿主机", "Node"),
                    "storage": i18n.pick("存储池", "Storage"),
                    "connection": i18n.pick("PVE 连接", "PVE connection"),
                }.get(
                    str(row.get("target_type") or ""),
                    i18n.pick("虚拟机", "VM"),
                ),
                "target": row.get("target") or "",
                "target_type": row.get("target_type") or "",
                "metric": i18n.tr(
                    str(METRIC_LABELS.get(row.get("metric"), row.get("metric") or ""))
                ),
                "metric_key": recovery_metric,
                "value": value_text,
                "threshold": threshold_text,
                "unit": ""
                if recovery_metric in STATE_METRICS
                else alertmetrics.unit_suffix(recovery_metric),
                "used": used,
                "total": total,
                "node": row.get("node") or "",
                "vmid": row.get("vmid") or "",
                "status": recovery_status,
                "ip": row.get("ip") or "",
                "time": _now_text(now),
            },
        }
        # 同样只在规则真的覆盖了模板/渠道时才传新参数，保持对旧调用方
        # （测试里的替身、插件）的签名兼容。
        if overrides_enabled and (
            (recovery_rule.get("template") or {}).get("enabled")
            or recovery_rule.get("template_id")
        ):
            recovery_kwargs["template"] = effective_template
        if plan_channel_ids(plan) != channel_ids(feishu, email_cfg, chans["webhook"]):
            recovery_kwargs["channels"] = plan
        ok, detail = await dispatch(
            row_owner,
            feishu,
            email_cfg,
            recovery_title,
            recovery_text,
            card,
            **recovery_kwargs,
        )
        entry = {
            "username": row_owner,
            "rule_id": row.get("rule_id"),
            "rule_name": row.get("rule_name"),
            "target_type": row.get("target_type"),
            "target": row.get("target"),
            "metric": row.get("metric"),
            "value": round(value, 1) if isinstance(value, (int, float)) else 0,
            "threshold": recovery_threshold,
            "result": "sent" if ok else "failed",
            "detail": detail,
            "kind": "recovery",
            # 恢复行沿用原告警的级别：按「严重」筛选时，一条严重告警的
            # 恢复记录也应该跟着出现，否则事件链会缺尾
            "severity": plan["severity"],
            "message": recovery_text,
        }
        await record(
            entry,
            source=recovery_source,
            channels=plan_channel_ids(plan),
        )
        await clear_active(key)
        entry["text"] = recovery_text
        fired.append(entry)
    return fired
