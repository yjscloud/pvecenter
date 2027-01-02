"""Request/response models for the panel API."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from . import frpguard
from .config import settings


# ------------------------------------------------------------------- 证书
class CertRevokeRequest(BaseModel):
    """吊销请求：``reason`` 是 RFC 5280 的原因码，0 = 未指定。"""

    reason: int = Field(default=0, ge=0, le=10)


class CertExportRequest(BaseModel):
    """私钥导出：格式与 PFX 口令都放在请求体里（不进 URL / 访问日志）。"""

    format: Literal["pem", "pfx"] = "pem"
    password: str = Field(default="", max_length=128)


class CertRotateRequest(BaseModel):
    """主动轮换：是否在签发后立即部署。"""

    deploy: bool = True


class CertBulkRequest(BaseModel):
    """批量操作：一次最多 200 个站点，逐站点返回结果。"""

    action: Literal["apply", "sync", "deploy", "rotate", "revoke"]
    site_ids: List[str] = Field(default_factory=list, max_length=200)
    reason: int = Field(default=0, ge=0, le=10)


# ------------------------------------------------------------------- auth
class LoginRequest(BaseModel):
    username: str
    password: str
    # 图形验证码的答案；验证方式不是「图形验证码」时不校验，字段可缺省
    captcha_id: str = ""
    captcha_code: str = ""
    # 滑块验证码：拖动结束时手柄的水平位置（展示坐标 px）。
    # 与 captcha_code 二选一，用哪个由服务端的登录验证方式决定。
    captcha_x: Optional[float] = None
    # 拖动轨迹采样点：[{"x": 12.5, "t": 133.2}, ...]（t 为毫秒时间戳）。
    # 服务端用它判断「是不是人拖的」—— 只交一个坐标的脚本没有轨迹，
    # 直接判负（安全审计 H-1）。
    captcha_path: Optional[List[Dict[str, float]]] = None


class UserOut(BaseModel):
    id: Optional[int] = None
    username: str
    role: str
    email: str = ""
    enabled: bool = True
    # 账号审批状态：active / pending / rejected
    status: str = "active"
    permissions: List[str] = Field(default_factory=list)
    # 是否已绑定两步验证（密钥本身永不返回）
    totp_enabled: bool = False
    # 角色被要求绑定两步验证、但这个账号还没绑（前端据此把人带到绑定页）
    totp_setup_required: bool = False
    # 账号有效期（Unix 秒）；0 = 永不过期
    expires_at: float = 0
    # 区域管理员可管理的区域名（连接的 region 标签）；空 = 不按区域限制
    regions: List[str] = Field(default_factory=list)
    # 所属租户。存量账号与「还没建租户表」的旧库一律是 default
    tenant_id: str = "default"


class MyTenantOut(BaseModel):
    """「我所在的租户」摘要，供个人中心展示。

    与 :class:`app.routers.tenants` 的 ``TenantOut`` 不同，这里不返回成员数、
    额度这类管理面数据：普通账号没有 ``tenant.view``，个人中心只需要边界本身
    的名称、状态与开通时间。读取范围由后端按当前用户锁定，不接受任何入参。
    """

    id: str
    name: str
    description: str = ""
    # active / disabled
    status: str = "active"
    # 开通时间（Unix 秒）；旧库缺行时为 0，前端显示为「—」
    created: float = 0
    updated: float = 0


class LoginResponse(BaseModel):
    """登录结果。

    开了两步验证的账号第一次只拿到 ``mfa_token``（5 分钟内有效），要去
    ``POST /api/auth/login/2fa`` 补一次动态码才换得到 access_token。
    """

    # 需要第二步验证时为空
    access_token: str = ""
    token_type: str = "bearer"
    # 需要第二步验证时无 user
    user: Optional[UserOut] = None
    # 密码正确，但还要动态码
    mfa_required: bool = False
    # 第二步验证用的临时凭据
    mfa_token: str = ""
    # 该角色被要求开启两步验证但还没绑定，登录后先去绑定
    totp_setup_required: bool = False
    # 面板是否允许「信任设备」（settings.totp_trust_enabled）。第一步返回它，
    # 前端才知道第二步那个勾选框该不该出现 —— 否则管理员关掉之后，用户勾了
    # 也拿不到任何效果，是个说不清的静默失败。
    trust_device_available: bool = False


class LoginMfaRequest(BaseModel):
    """登录第二步：mfa_token + 动态码（或一次性恢复码）。"""

    mfa_token: str
    code: str
    # 勾了「信任设备（7 天后重新校验）」：验证通过后登记一台信任设备，
    # 之后 7 天内在同一台浏览器上只需口令即可登录。是否真的签发还取决于
    # 面板级开关 settings.totp_trust_enabled（见 routers/auth.py 的 login_mfa）。
    trust_device: bool = False


class TotpSetupIn(BaseModel):
    """生成 TOTP 种子前要验当前口令：绑定 2FA 等于「换锁」，只凭一枚
    access token 不能换（否则被盗令牌可绑定攻击者自己的认证器）。"""

    password: str = ""


class TotpCodeIn(BaseModel):
    code: str
    # 与 2fa/disable 对称：确认绑定同样要口令，不能只有动态码。
    password: str = ""


class TotpDisableIn(BaseModel):
    """关闭两步验证：口令 + 当前动态码双确认（防止 token 被盗后直接关掉）。"""

    password: str
    code: str = ""


# ------------------------------------------------------------------ config
class ConnectionConfigIn(BaseModel):
    # 多连接：id/name 用于标识一条保存的 PVE 连接
    id: Optional[str] = None
    name: str = ""
    #: 所属区域 / 机房。纯粹是**给界面分组用的标签**，不参与任何连接逻辑：
    #: 多机房时节点列表按「区域 → 连接 → 节点」展开，否则所有节点会揉在一起。
    #: 留空 = 未分区（界面上归进「未分区」一组）。
    region: str = ""
    host: str = ""
    port: int = 8006
    token_id: str = ""
    # "__UNCHANGED__" keeps the stored secret; empty string also keeps it.
    token_secret: Optional[str] = None
    # 默认取 PVE_VERIFY_SSL（生产默认校验证书）；前端表单始终显式传值
    verify_ssl: bool = settings.pve_verify_ssl
    # 证书钉扎：PVE 自签（cluster CA、CN=pve.local、无 IP SAN）时，把签发它的
    # 证书 PEM 填在这里，等于「只认这张证书」—— 比关掉校验安全得多。
    ca_cert: str = ""
    node_default: str = ""
    console_user: str = ""
    console_password: Optional[str] = None
    #: 暂停接入：面板不再向这台 PVE 采集，也不再计入异常与告警。
    #: 用 ``Optional`` 而不是 ``bool = False``：PUT 走 ``exclude_none=True``，
    #: 不传时保持原值；传 False 才是「恢复」。用零值默认会让每次编辑连接都把
    #: 暂停状态清掉。
    paused: Optional[bool] = None


class ConnectionPauseIn(BaseModel):
    """暂停 / 恢复一条连接的接入（PVE 与 PBS 共用）。

    单独一个接口、只改这一个字段：编辑连接要提交整份配置（含凭据、区域），
    开关状态不该被一次无关的保存覆盖，也不该因为两个人同时编辑而互相打架。
    """

    paused: bool = True


class ConnectionRegisterCodeIn(BaseModel):
    """签发一张「一键接入」注册码。

    注册码是给 PVE 节点上的脚本用的短期凭据（见 app/connregister.py）：它绕开了
    step-up 对 API Token 的限制，只能在有效期内、按次数限额建连接。
    """

    #: 机房标签。注册时若脚本没传 region，就用这张码上的值 —— 批量接入时
    #: 「一个机房一张码」比「每台机器手填机房」可靠得多。
    region: str = ""
    note: str = ""
    ttl_minutes: int = 30
    #: 可用次数：1 = 一次性（默认，与旧行为一致）；0 = 不限次数；上限 1000。
    max_uses: int = 1

    @field_validator("ttl_minutes")
    @classmethod
    def _ttl_valid(cls, value: int) -> int:
        if not 1 <= int(value) <= 1440:
            raise ValueError("有效期必须在 1 到 1440 分钟之间")
        return int(value)

    @field_validator("max_uses")
    @classmethod
    def _uses_valid(cls, value: int) -> int:
        # 0 是不限次数，别被「必须 ≥1」的直觉挡掉；负数没有意义，按不限处理
        count = int(value)
        if count < 0:
            raise ValueError("可用次数不能为负数（0 表示不限次数）")
        if count > 1000:
            raise ValueError("可用次数上限是 1000 次；长期自动化请改用 API Token")
        return count


class ConnectionRegisterIn(BaseModel):
    """脚本注册一条 PVE 连接。

    与 ``POST /api/connections`` 的差别：鉴权靠一次性注册码而不是登录会话，
    因此没有 step-up；字段也收窄了（不允许设置暂停状态等运维项）。

    控制台凭据（``console_user`` / ``console_password``）随请求一起收下：脚本现在
    总是创建控制台账号，签发时已经没有「是否启用控制台」可选。风险由注册码本身
    的时效与次数兜住 —— 持码者本来就能用 root@pam 令牌注册一条全权连接。
    """

    code: str
    host: str
    port: int = 8006
    token_id: str
    token_secret: str
    name: str = ""
    region: str = ""
    verify_ssl: bool = settings.pve_verify_ssl
    ca_cert: str = ""
    node_default: str = ""
    #: 脚本所在的 PVE 节点名（审计与提示用，不参与连接逻辑）
    node_name: str = ""
    #: 同集群已接入时是否强制把端点改成新地址（默认跳过，只提示）
    force_update: bool = False
    #: 控制台账号（可选）：脚本为它生成随机密码，用户不需要知道
    console_user: str = ""
    console_password: str = ""

    @field_validator("host")
    @classmethod
    def _host_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("PVE 地址不能为空")
        if "/" in cleaned or " " in cleaned:
            raise ValueError("PVE 地址只填主机名或 IP，不要带协议与路径")
        return cleaned

    @field_validator("port")
    @classmethod
    def _port_valid(cls, value: int) -> int:
        if not 1 <= int(value) <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        return int(value)

    @field_validator("token_id")
    @classmethod
    def _token_id_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        # PVE 的令牌全名形如 root@pam!panel，缺了 ! 一定是填错了
        if "!" not in cleaned:
            raise ValueError("令牌 ID 必须是「用户@realm!令牌名」的形式")
        return cleaned

    @field_validator("token_secret", "code")
    @classmethod
    def _secret_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("不能为空")
        return cleaned


class ConnectionTestIn(BaseModel):
    host: str
    port: int = 8006
    token_id: str = ""
    token_secret: Optional[str] = None
    verify_ssl: bool = settings.pve_verify_ssl
    # 与 ConnectionConfigIn 同义：填写后按这张证书钉扎（忽略主机名）
    ca_cert: str = ""
    #: 这条候选配置对应的已保存连接。``token_secret`` 留空表示复用它已存的
    #: 密钥 —— 必须是**这一条**的，不能回落到「兜底连接」（多连接下编辑第二条
    #: 连接会拿到第一条的 secret，报「凭据被拒绝」）。留空则沿用旧行为。
    connection_id: str = ""


class VmDefaultsIn(BaseModel):
    """面板级创建默认值：默认 DNS、默认克隆方式与默认接入安全管控。

    dns 留空 = 不干预（保持继承 DHCP / RA）；full_clone = 各创建入口预选的克隆
    方式（False 链接克隆 / True 完整克隆）；manage = 各创建入口预选的「接入安全
    管控」状态。三者都只是初值，用户在各自页面上仍可改。
    """

    dns: str = ""
    full_clone: bool = False
    manage: bool = False


class SiteLinkIn(BaseModel):
    """一条友情链接。名称与地址缺一不可，后端会丢掉残缺项。"""

    name: str = ""
    url: str = ""


class MailConfigIn(BaseModel):
    """邮件通知（SMTP）配置。

    ``password`` 留空表示沿用已保存的密码，要清空得显式传 ``password_clear``
    —— 与 PVE 的 token_secret 同一套约定。
    """

    enabled: Optional[bool] = None
    host: Optional[str] = None
    port: Optional[int] = None
    # starttls（587）/ ssl（465）/ none（内网明文）
    tls: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    password_clear: bool = False
    sender: Optional[str] = None
    sender_name: Optional[str] = None
    verify_ssl: Optional[bool] = None
    # 注册 / 审批通知的收件人；留空则发给所有填了邮箱的管理员
    admin_recipients: Optional[str] = None


class ForgotPasswordIn(BaseModel):
    """自助重置密码第 1 步：提交用户名，面板给账号邮箱发一次性链接。

    与登录 / 注册同级的人机校验（审计项 L-01）：这是公开接口，没有验证码时
    脚本可以按用户名高频触发重置邮件，既骚扰账号主人，也消耗 SMTP 配额。
    具体用图形码还是滑块由「设置 → 登录验证」决定；关闭时不校验。
    """

    username: str
    captcha_id: str = ""
    captcha_code: str = ""
    captcha_x: Optional[float] = None
    captcha_path: Optional[List[Dict[str, float]]] = None


class ResetTokenIn(BaseModel):
    """只带令牌：用于打开重置页面前先确认链接没失效。"""

    token: str


class ResetPasswordIn(BaseModel):
    """自助重置密码第 2 步：凭链接里的令牌设置新密码。

    与登录 / 注册 / 忘记密码同级的人机校验：这一步同样匿名可用，且会**写库
    （改掉账号口令）并吊销该账号的全部会话**。没有验证码，脚本可以拿偷来的
    或猜到的链接反复试；更直接的是它能被当成「口令强度探测接口」来刷。
    具体用图形码还是滑块由「设置 → 登录验证」决定；关闭时不校验。
    """

    token: str
    password: str = Field(min_length=12)
    captcha_id: str = ""
    captcha_code: str = ""
    captcha_x: Optional[float] = None
    captcha_path: Optional[List[Dict[str, float]]] = None


class VmQuotaIn(BaseModel):
    """虚拟机下发总配额。``None`` / 不传 value 表示「不限制」。"""

    quota: Optional[int] = None


class GuestQuotaIn(BaseModel):
    """一类 guest（虚拟机 / 容器）的额度。

    字段全部可选，``None`` / 缺省 = **不限制**、``0`` = 明确关闭（一台都不给建）。
    前四个是「名下总量」（该用户名下所有机器累加），后三个是「单台封顶」。
    """

    # 总量
    count: Optional[int] = Field(default=None, ge=0)
    cores: Optional[int] = Field(default=None, ge=0)
    memory_mb: Optional[int] = Field(default=None, ge=0)
    disk_gb: Optional[int] = Field(default=None, ge=0)
    # 单台封顶
    max_cores: Optional[int] = Field(default=None, ge=0)
    max_memory_mb: Optional[int] = Field(default=None, ge=0)
    max_disk_gb: Optional[int] = Field(default=None, ge=0)


class SnapshotQuotaIn(BaseModel):
    """快照额度：``count`` = 名下快照总数，``per_guest`` = 单台机器的快照数。"""

    count: Optional[int] = Field(default=None, ge=0)
    per_guest: Optional[int] = Field(default=None, ge=0)


class IpQuotaIn(BaseModel):
    """主 IP 地址数额度（当前只统计每台机器的主地址）。"""

    count: Optional[int] = Field(default=None, ge=0)


class QuotaLimitsIn(BaseModel):
    """一份完整额度。用户级与角色默认共用这一种形状。

    缺省的组等价于「全都不限制」；它与「显式把每个字段填 0」是**两种语义**：
    前者是没配（可继续往下继承），后者是明确禁止。
    """

    vm: GuestQuotaIn = Field(default_factory=GuestQuotaIn)
    ct: GuestQuotaIn = Field(default_factory=GuestQuotaIn)
    snapshot: SnapshotQuotaIn = Field(default_factory=SnapshotQuotaIn)
    ip: IpQuotaIn = Field(default_factory=IpQuotaIn)


class QuotaRequestIn(BaseModel):
    """用户提交额度申请（P2-2）。

    两种表达方式**二选一**：

    * ``delta``（普通用户界面默认）：只写「还要增加多少」。审批通过时按申请人
      **当时的生效额度**叠加，再整份写入用户层。``None`` / ``0`` 表示这一项不变；
      已经不受限的项不能再用增量表达（加多少都还是不限），服务端会拒绝。
    * ``quota``（旧接口 / 兼容路径）：直接给一份绝对值，通过后整份覆盖。保留它是
      为了滚动升级期间的老客户端与老数据，不再作为普通用户的输入方式。
    """

    quota: Optional[QuotaLimitsIn] = None
    delta: Optional[QuotaLimitsIn] = None
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _exactly_one_mode(self) -> "QuotaRequestIn":
        if self.quota is None and self.delta is None:
            raise ValueError("quota 与 delta 至少提供一个")
        if self.quota is not None and self.delta is not None:
            raise ValueError("quota 与 delta 只能提供一个")
        return self


class QuotaDecisionIn(BaseModel):
    """审批额度申请：通过则立即写用户额度。"""

    approve: bool
    note: str = Field(default="", max_length=500)


class BulkQuotaIn(BaseModel):
    """批量设置用户级额度（P2-3）。

    ``quota=None`` = 清除这些用户的额度、回到继承；传一份 = 显式覆盖。
    逐用户回报结果，部分失败不影响其余。
    """

    usernames: List[str] = Field(min_length=1, max_length=200)
    quota: Optional[QuotaLimitsIn] = None
    reason: str = Field(default="", max_length=191)


class QuotaTemplateIn(BaseModel):
    """保存额度模板（P2-3）。

    ``tenant_id`` 留空 = 全局模板（仅超管可建）；租户管理员始终落在自己租户，
    传别家会被按「租户不存在」拒绝。``quota`` 至少要填一项：空模板没有意义，
    且与「清除额度」在语义上会混起来。
    """

    name: str = Field(min_length=1, max_length=128)
    quota: QuotaLimitsIn
    description: str = Field(default="", max_length=255)
    tenant_id: str = ""


class QuotaTemplateApplyIn(BaseModel):
    """把模板应用到一批用户（逐条回报，部分失败不影响其余）。"""

    usernames: List[str] = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=191)


class QuotaIn(BaseModel):
    """设置用户级 / 角色 / 租户 / 组额度。

    ``quota`` 传 ``None`` = **清除**这份配置、回到继承上一层；传一份（哪怕字段
    全是 null）= **显式覆盖**。两者的区别决定「继承」还能不能生效。

    ``quota`` 必须显式出现：省略曾被当成 ``None``，于是一个字段层级写错的
    请求（例如 ``{"vm": {...}}`` 少了外层 ``quota``）会静默清空额度。现在缺
    这个键直接 422，未知字段也一律拒绝，避免拼写错误变成破坏性操作。
    """

    quota: Optional[QuotaLimitsIn] = None

    model_config = {"extra": "forbid"}

    @model_validator(mode="before")
    @classmethod
    def _require_quota_key(cls, data: Any) -> Any:
        if isinstance(data, dict) and "quota" not in data:
            raise ValueError(
                "缺少 quota 字段；清除额度请显式传 quota: null"
            )
        return data


class TenantIn(BaseModel):
    """新建租户。``id`` 是字符串 slug，创建后不可修改（见 app/tenants.py）。"""

    id: str = ""
    name: str = ""
    description: str = ""
    status: str = "active"
    internal_visibility: str = "isolated"


class TenantSettingsIn(BaseModel):
    """租户级行为开关（白名单，见 app/tenantprefs）。"""

    ai_enabled: Optional[bool] = None
    notify_tenant_admins: Optional[bool] = None


class UsageReportIn(BaseModel):
    """租户用量周期报表订阅（见 app/usage_reports）。"""

    #: 留空 = 新建；带上已有 id = 修改（周期 / 收件人 / 开关）
    id: Optional[str] = None
    #: 只看某个组；留空 = 整个租户
    group_id: str = ""
    #: weekly / monthly
    period: str = "weekly"
    #: 收件邮箱，逗号分隔或列表
    recipients: Any = ""
    enabled: bool = True


class TenantUpdateIn(BaseModel):
    """编辑租户。``None`` = 该字段不动；id 不提供修改。"""

    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    internal_visibility: Optional[str] = None


class UserGroupIn(BaseModel):
    """新建用户组。租户由服务端决定：租户管理员只能建在自己租户下。"""

    name: str = ""
    description: str = ""
    tenant_id: str = ""


class UserGroupUpdateIn(BaseModel):
    """编辑用户组。只允许改名称与备注，租户不提供修改（见 app/usergroups.py）。"""

    name: Optional[str] = None
    description: Optional[str] = None


class GroupMemberIn(BaseModel):
    """往组里加人。用户名必须与组属于同一租户（服务层再校验一次）。"""

    username: str = ""


class MailTestIn(BaseModel):
    """发送测试邮件。``to`` 留空时发给管理员收件人。

    ``dry_run`` 默认 **True**：只校验配置与收件人、不真正投递。前端点「测试
    发送」时会显式传 false —— 但要它先明确表达「我知道这封会真的发出去」。
    空 body / 脚本误调用因此不会再触发真实投递（审计项 V-14）。
    """

    to: str = ""
    dry_run: bool = True


class PanelUrlIn(BaseModel):
    """面板全局地址：邮件等外发内容里拼链接用的对外域名。

    留空 = 清除配置，回落到「本次请求的 Host」（仅适合内网直连场景）。
    """

    url: str = ""


class PanelAllowlistIn(BaseModel):
    """面板准入白名单 / 黑名单（超级管理员在「设置 → 公网暴露加固」维护）。

    ``enabled`` 为白名单总开关，``entries`` 为白名单条目；``deny_entries`` 为
    来源黑名单（始终生效，优先于白名单）。条目都支持单个 IP、CIDR 网段与
    起止 IP 段。``reset_to_env`` 为真时删除在线配置、回落到配置文件
    ``PANEL_ALLOW_CIDRS`` / ``PANEL_DENY_CIDRS``。
    """

    enabled: bool = False
    entries: List[str] = Field(default_factory=list)
    deny_entries: List[str] = Field(default_factory=list)
    reset_to_env: bool = False


class SiteInfoIn(BaseModel):
    """站点信息（品牌名 / 副标题 / 版权 / 备案号 / 友情链接）。

    品牌三项留空 = 恢复内置默认值；备案号与友情链接留空 = 不展示。
    """

    name: str = ""
    subtitle: str = ""
    copyright: str = ""
    icp: str = ""
    links: List[SiteLinkIn] = Field(default_factory=list)


class FaqItemIn(BaseModel):
    """一条常见问题。问题与答案缺一不可，后端会丢掉残缺项。"""

    q: str = ""
    a: str = ""


class FaqIn(BaseModel):
    """常见问题列表。传空列表 = 关闭官网上的 FAQ 区块。"""

    items: List[FaqItemIn] = Field(default_factory=list)


class LoginCaptchaIn(BaseModel):
    """登录页的验证方式：off / image / slider（见 app/captcha.py）。"""

    mode: str


class SessionPolicyIn(BaseModel):
    """会话有效期（管理员可调，见 app/security.py 的会话策略缓存）。

    上限不是随便定的：access 最多 30 天、refresh 最多 1 年 —— 再长就等于
    「永不过期」，令牌一旦泄露就永久有效。下限则是防止把所有人锁在门外。
    """

    access_minutes: int = Field(ge=5, le=60 * 24 * 30)
    refresh_days: int = Field(ge=1, le=365)


class UiPrefsIn(BaseModel):
    """面板级界面开关（服务端，全局生效，见 app/ui.py）。

    ``nav_disabled``：这些路径对应的导航栏入口被关闭（隐藏 + 路由弹回）。

    允许缺省（``None`` = 保持当前值），这样前端只提交改过的那一项也不会把
    其余设置重置。
    """

    nav_disabled: Optional[List[str]] = None


# -------------------------------------------------------------------- vms
class DiskSpec(BaseModel):
    storage: str
    size: int = Field(gt=0, description="Size in GB")
    interface: str = "scsi0"
    format: str = "raw"
    discard: bool = False
    ssd: bool = False


class NetworkSpec(BaseModel):
    bridge: str = "vmbr0"
    model: str = "virtio"
    vlan_tag: Optional[int] = None
    firewall: bool = False
    macaddr: Optional[str] = None
    rate: Optional[float] = None
    #: 建机时先切断虚拟网卡（必要时开机后再恢复），用于规避部分云镜像首启网卡改名竞态
    link_down: bool = False
    #: 用户选定的 IP 地址池 id。只用于「DHCP → 地址池」时**从哪个池**分配；
    #: 不写入 PVE 配置（format_network_spec 不读它）。多个池共享同一网桥 / VLAN
    #: 时，不靠它无法区分「业务网还是测试网」——按网桥匹配会永远取配置顺序第一个。
    pool_id: Optional[str] = None


class VmAddDisk(DiskSpec):
    """给已有虚拟机新增一块磁盘。

    ``interface`` 留空时由后端挑第一个空闲的 scsi 槽位 —— 前端不需要知道
    这台机器现有的磁盘占了哪些槽，也就不会出现「删掉 scsi0 再新增」时撞键。
    """

    interface: Optional[str] = None


class VmAddNetwork(NetworkSpec):
    """给已有虚拟机新增一张网卡，键名（netN）同样由后端挑空位。"""

    interface: Optional[str] = None


class IpConfig(BaseModel):
    ip: str = "dhcp"          # "dhcp" or "192.168.1.50/24"
    gateway: Optional[str] = None
    ipv6: Optional[str] = None
    #: 从哪个网段（IP 池）取地址。
    #:
    #: 只在 ``ip`` 是 dhcp 时有意义。**克隆模式必须靠它**：那时请求体里没有
    #: ``networks``（网卡由模板继承），网桥 / VLAN 只能从源机读，提不出「用户
    #: 选了哪个池」，地址就只能按网桥猜一个。带上它，后端只从该池分配。
    pool_id: Optional[str] = None


class CloudInitSpec(BaseModel):
    enabled: bool = False
    user: Optional[str] = None
    password: Optional[str] = None
    ssh_keys: Optional[str] = None
    ip_configs: List[IpConfig] = Field(default_factory=list)
    nameserver: Optional[str] = None
    searchdomain: Optional[str] = None


class CloneSpec(BaseModel):
    vmid: int
    #: **模板**所在的节点（不是克隆体的落点）
    node: str
    # 默认链接克隆：以源磁盘为 backing file 增量生成，秒级完成、几乎不占空间
    full: bool = False
    target_storage: Optional[str] = None
    #: 克隆体落到哪台节点。留空时按 :attr:`node` 落点；两者不同即跨节点克隆，
    #: 要求模板磁盘全在共享存储上且目标节点挂得到（见 app/cloneguard.py）。
    target_node: Optional[str] = None
    # 克隆完成后是否自动开机（默认开）。
    start: bool = True
    # 系统盘目标大小（GB）。模板磁盘是模板自己的尺寸，而「资源规格」里的磁盘
    # 是给新机器用的 —— 给了这个值就在克隆完成后把系统盘扩到它（**只增不减**，
    # 缩小由 PVE 拒绝；失败不阻断创建，原因随响应回给前端）。
    disk_size: Optional[int] = Field(default=None, gt=0)


class NodeScopeIn(BaseModel):
    """一条节点可见性授权（见 routers/node_scope.py）。

    ``subject_type='*'`` + ``subject='*'`` 表示「默认策略」，用来把某个节点标记
    为受限（``allowed=False``）；``user`` / ``group`` / ``tenant`` / ``role`` 则是
    针对具体人、组、租户或角色的例外。

    判定优先级（见 :func:`app.security.node_visibility`）：
    user > group > tenant > role > 默认 > 无行（可见）；组为多组 OR。
    """

    connection_id: str = ""
    node: str = Field(min_length=1, max_length=64)
    subject_type: str = Field(default="*", pattern=r"^(\*|role|user|tenant|group)$")
    subject: str = "*"
    allowed: bool = False


class NumaNodeSpec(BaseModel):
    """一个 NUMA 节点的绑定（对应 PVE 的 ``numaN``）。

    真实部署里「把虚拟机的 vCPU 钉在宿主机的某几个 NUMA 节点上」是绕不开的：
    不钉的话调度器会让 vCPU 跨节点访存，延迟敏感型负载（数据库、缓存）的尾延迟
    会抖得很厉害。``cpus`` 是必填的 —— PVE 要求每个 NUMA 节点显式声明自己拿到
    哪些逻辑 CPU。
    """

    # 本节点分到的逻辑 CPU，如 "0-3,8-11"（PVE 的 cpuset 写法）
    cpus: str
    # 本节点的内存（MB）。留空时按 NUMA 节点数均分虚拟机总内存
    memory: Optional[int] = Field(default=None, gt=0)
    # 绑定的宿主机 NUMA 节点，如 "0" / "0-1"。留空 = 只做虚拟机内部拓扑，不绑定物理节点
    hostnodes: Optional[str] = None
    # 内存分配策略（bind / interleave / preferred），仅在给了 hostnodes 时有意义
    policy: Optional[str] = None


class EfiDiskSpec(BaseModel):
    """EFI 变量盘（PVE 的 ``efidisk0``）。Windows 11 必需。

    走的是「存储 + 容量」形式（``local-lvm:1``）而不是卷 ID：PVE 会自己开一块
    变量盘，与界面上勾「EFI 磁盘」等价，不需要像导入镜像那样先分配卷再挂载。
    """

    storage: str
    # 4m 才能用 pre-enrolled-keys（Win11 的安全启动依赖它）
    efitype: str = "4m"
    pre_enrolled_keys: bool = True
    # EFI 变量盘极小，1MB 足够
    size: int = Field(default=1, ge=1, le=64)


class TpmSpec(BaseModel):
    """虚拟 TPM（PVE 的 ``tpmstate0``）。Windows 11 必需。"""

    storage: str
    version: str = "v2.0"
    # PVE 的 TPM 状态盘最小 4MB
    size: int = Field(default=4, ge=4, le=64)


class VmCreateRequest(BaseModel):
    """Create a VM: blank, from a cloud image, or as a clone.

    A few fields accept aliases so the frontend's camelCase spelling and the
    backend's snake_case spelling both work — the API contract is consumed by
    two codebases and a mismatch here silently skips a feature.
    """

    model_config = {"populate_by_name": True}

    node: str
    vmid: Optional[int] = None
    name: str
    memory: int = Field(default=2048, ge=16)
    cores: int = Field(default=2, ge=1)
    sockets: int = Field(default=1, ge=1)
    cpu_type: str = "host"
    ostype: str = "l26"
    bios: str = "seabios"
    # 机型：留空 = 用 PVE 自己的默认机型（就是 i440fx）。**不要在这里写 pc 或
    # i440fx** —— PVE 8 的 API 认 ``pc``、PVE 9 只认 ``i440fx``，写死哪个都会在
    # 另一个版本上被 PVE 驳回。要 q35 时显式传 "q35"。见 vmconfig.normalize_machine。
    machine: str = ""
    scsihw: str = Field(default="virtio-scsi-single", alias="scsi_hw")
    disks: List[DiskSpec] = Field(default_factory=list)
    networks: List[NetworkSpec] = Field(default_factory=list)
    #: 克隆时**只**换第一张网卡的接入网桥，其余（MAC / VLAN / 速率 / 防火墙）保留。
    #: 与 ``networks`` 互斥：给了 ``networks`` 就按整行覆盖（新建 / 快速部署）。
    #: 留空 = 沿用模板网卡。静态地址与 DHCP 都走同一块网卡，所以这一项与地址
    #: 模式无关 —— 选 DHCP 时同样可以指定「DHCP 请求从哪个桥出去」。
    bridge_override: str = ""
    iso: Optional[str] = None
    boot_order: Optional[str] = None
    start_on_boot: bool = False
    agent: bool = True
    # 内存气球的最低保留量（MiB）。PVE 在配置里没有这个键时按「整份内存」算 ——
    # 宿主机即使看到客户机空闲也收不回内存（实测 qemu/109 的 balloon = maxmem）。
    # 语义：None = 不下发，沿用 PVE 默认（不回收）；0 = 显式关掉气球驱动；
    # 其它值 = 保留这么多，余量可在宿主机内存紧张时收回（客户机需装气球驱动）。
    balloon: Optional[int] = None
    tags: Optional[str] = None
    description: Optional[str] = None
    cloudinit: Optional[CloudInitSpec] = None
    clone_from: Optional[CloneSpec] = None
    #: 是否把新建的这台机器自动接入安全管控：把面板公钥追加进 cloud-init 的
    #: ``sshkeys``，创建成功后登记成一台受管主机（origin=panel，首连自动信任）。
    #:
    #: 前提是**有 cloud-init**（公钥得有地方写）；没有它就没有登录凭据，后端跳过登记。
    #: 地址分两种情形，两种都支持：
    #: * 静态 IP：创建时地址就定了，立刻登记；
    #: * DHCP：创建那一刻地址并不存在，只能等机器起来后由 Guest Agent 自报 ——
    #:   创建时起的后台轮询 + 落库的待登记队列两条路兜底（最长 10 分钟）。
    #:   镜像里没有 qemu-guest-agent 的机器永远等不到，那种才需要手工添加。
    manage: bool = False

    # ---- 高级硬件（都可选）-------------------------------------------------
    # 开启 NUMA（对应 PVE 的 numa=1）。只开这个 = 给客户机呈现 NUMA 拓扑，
    # 不把 vCPU 钉到宿主机的具体节点上。
    numa: bool = False
    # 逐节点的绑定（numa0 / numa1 / ...）。给了这个就必然开 numa。
    numa_nodes: List[NumaNodeSpec] = Field(default_factory=list)
    # CPU 亲和性（PVE 的 affinity）：整台虚拟机允许落在哪些逻辑 CPU 上，如 "0-7"。
    # 与 NUMA 是两件事 —— 它是整机级别的宿主 CPU 限定，不含内存绑定。
    affinity: Optional[str] = None
    # Windows 11 必需的两件套：EFI 变量盘 + 虚拟 TPM。
    # 给任一项时后端会把固件校准成 OVMF + q35（否则机器建出来起不来）。
    efi_disk: Optional[EfiDiskSpec] = None
    tpm: Optional[TpmSpec] = None

    # When true the created VM is converted into a template after setup.
    template_mode: bool = Field(default=False, alias="templateMode")
    # Optional cloud image to import as the system disk (template pipeline).
    # Accepts either spelling.
    cloud_image: Optional[str] = Field(default=None, alias="source_image")

    @field_validator("name")
    @classmethod
    def _name_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("虚拟机名称不能为空")
        if len(cleaned) > 63:
            raise ValueError("虚拟机名称不能超过 63 个字符")
        return cleaned


#: 单批下发上限。既防误点「数量 500」，也给前端进度面板一个明确的边界。
BATCH_CREATE_MAX = 50


class VmBatchCreateRequest(BaseModel):
    """一次下发多台虚拟机。

    ``items`` 与单台接口的请求体完全一致（同一套字段、同一套校验），批量入口
    只在外面加「总量预检 / VMID 分配 / 逐台结果」这三件事。``batch_id`` 是前端
    生成的幂等键：同一账号重复提交同一个键，直接拿回上次的逐台结果，不会重复
    建机；``stop_on_error`` 控制某台失败后是否继续。
    """

    items: List[VmCreateRequest] = Field(min_length=1, max_length=BATCH_CREATE_MAX)
    batch_id: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    stop_on_error: bool = True


class VmConfigUpdate(BaseModel):
    """Arbitrary PVE config keys; validated by Proxmox itself."""

    model_config = {"extra": "allow"}

    memory: Optional[int] = None
    cores: Optional[int] = None
    sockets: Optional[int] = None
    cpu: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[str] = None
    onboot: Optional[int] = None
    protection: Optional[int] = None
    boot: Optional[str] = None

    # 下面这些原本靠 extra:allow 也能透传，显式列出来是为了让 OpenAPI 文档
    # 与详情页的「可编辑项」对得上 —— 否则前端加的字段在后端 schema 里查无此物。
    balloon: Optional[int] = None
    cpuunits: Optional[int] = None
    ostype: Optional[str] = None
    scsihw: Optional[str] = None
    bios: Optional[str] = None
    machine: Optional[str] = None
    # NUMA / 亲和性：numa 是开关，numaN 是逐节点定义（值形如
    # "cpus=0-3,memory=4096,hostnodes=0,policy=bind"，带逗号，按字符串透传）
    numa: Optional[int] = None
    numa0: Optional[str] = None
    numa1: Optional[str] = None
    numa2: Optional[str] = None
    numa3: Optional[str] = None
    affinity: Optional[str] = None
    # EFI 变量盘 / 虚拟 TPM：值同样是 PVE 的复合串（"local-lvm:1,efitype=4m,..."）
    efidisk0: Optional[str] = None
    tpmstate0: Optional[str] = None


class VmOwnerIn(BaseModel):
    """把虚拟机指派给某个用户。"""

    # 字段名是 username，不是 owner。未知字段必须直接报错：拼成 owner 时
    # 以前会被静默忽略、username 保持空，结果把归属清空了却返回 200。
    model_config = {"extra": "forbid"}

    # 空字符串 / null 表示清除归属（回到无主状态）
    username: Optional[str] = None
    # 这次写的是哪个角色：``owner``（默认，改归属）或 ``steward``（只设运维代管）。
    #
    # 为什么不是「同时接受两个字段」：``username`` 的空值在既有契约里就是
    # 「清除归属」，再加一个可选的 ``steward`` 就没法区分「只想改代管」与
    # 「顺手把归属也清了」。用一个显式的角色开关，老调用方（不带 role）行为
    # 完全不变。
    role: Optional[str] = None
    # 运维代管人：可查看 / 运维这台机器，不能转移归属。仅 ``role=steward`` 时生效
    steward: Optional[str] = None
    # 目标 PVE 连接；不传则用当前连接
    connection_id: Optional[str] = None
    # 客户机类型（qemu / lxc）。**不传按虚拟机处理** —— 这是历史上唯一会走这个
    # 端点的类型，保持老客户端的行为不变。传了 lxc 就落到 KIND_CT 桶。
    #
    # 为什么要它：归属的「类别」决定了额度记到哪一组。容器被记进 KIND_VM 时，
    # 列表因为有 legacy 回落仍然看得出归属人，但额度会把它**同时**算进虚拟机
    # 与容器两组（见 app.quota.py 里 refs 的构造），于是容器那一组的额度凭空
    # 变紧、虚拟机那组也虚占。正常路径上前端会按类型分派到 /lxc 那个端点，
    # 这个字段只是兜底：静默记错额度桶比报错难查得多。
    guest_type: Optional[str] = None
    # 变更理由 / 工单号：**只写进审计**，不参与任何判定。改派是覆盖式写入，
    # 事后能回答「谁改的、从谁到谁」，但答不了「为什么改」—— 那只能靠这个字段。
    reason: Optional[str] = None

    @model_validator(mode="after")
    def _require_target_field(self) -> "VmOwnerIn":
        """归属 / 代管必须明确点名，不能用空请求体「顺手清空」。

        清除归属仍是合法操作，但要显式传 ``username: null``（前端本来就会带
        这个字段）；完全没带的请求体一律拒绝，避免客户端字段拼错时静默清空。
        """
        role = str(self.role or "owner").strip().lower()
        if role == "steward":
            if "steward" not in self.model_fields_set:
                raise ValueError("role=steward 时必须提供 steward 字段")
            return self
        if "username" not in self.model_fields_set:
            raise ValueError(
                "请提供 username；如要清除归属，请显式传 username=null"
            )
        return self


class ResizeRequest(BaseModel):
    disk: str
    size: str  # e.g. "20G" or "+10G"


class GuestSpecChangeRequest(BaseModel):
    """改一台虚拟机 / 容器的规格（核数 / 内存 / 系统盘）。

    两种传法二选一：

    * ``spec_id``：从管理员配好的预设规格里挑一个，核数 / 内存取预设规格值，磁盘比
      当前小则**保持原盘**（PVE 不能缩盘）；
    * ``cores`` / ``memory_mb`` / ``disk_gb``：自定义（需要 ``vm.config.custom`` /
      ``ct.config.custom`` 权限）。

    两个都给时以 ``spec_id`` 为准 —— 那是有目录依据的来源，不该被表单里残留
    的旧数字覆盖。
    """

    cores: Optional[int] = Field(default=None, ge=1, le=128)
    memory_mb: Optional[int] = Field(default=None, ge=128, le=1024 * 1024)
    disk_gb: Optional[int] = Field(default=None, ge=1, le=65536)
    spec_id: Optional[str] = Field(default=None, max_length=64)
    #: 变更后立即重启（虚拟机的核数 / 内存需要重启才生效）
    restart_after: bool = False

    @model_validator(mode="after")
    def _need_something(self) -> "GuestSpecChangeRequest":
        if not self.spec_id and self.cores is None and self.memory_mb is None and self.disk_gb is None:
            raise ValueError("请提供目标规格，或至少填一项核数 / 内存 / 磁盘")
        return self


class MoveDiskRequest(BaseModel):
    disk: str
    storage: str
    delete_source: bool = True


class MigrateRequest(BaseModel):
    target_node: str
    online: bool = True


class PowerRequest(BaseModel):
    timeout: Optional[int] = None
    force_stop: bool = False


class CloneRequest(BaseModel):
    #: 不传（或 0）= 由后端分配下一个可用 VMID。克隆对话框已不再让用户填号。
    newid: Optional[int] = None
    name: Optional[str] = None
    full: bool = True
    target_storage: Optional[str] = None
    target_node: Optional[str] = None
    description: Optional[str] = None
    #: 克隆会真实创建一台新机器。空请求体曾被后端解释为「自动分配 VMID 并
    #: 立即执行」，一次误发的 POST 就会多出一台机器并占用额度；这里要求调用方
    #: 显式确认。UI 的克隆对话框始终会带 true。
    confirm: bool = False


class IpConfigRequest(BaseModel):
    ipconfig0: Optional[str] = None
    ipconfig1: Optional[str] = None
    ipconfig2: Optional[str] = None
    ipconfig3: Optional[str] = None
    nameserver: Optional[str] = None
    searchdomain: Optional[str] = None
    ciuser: Optional[str] = None
    cipassword: Optional[str] = None
    sshkeys: Optional[str] = None

    model_config = {"extra": "allow"}


class GuestPasswordRequest(BaseModel):
    """重置客户机（虚拟机 / 容器）内某个用户的口令。

    虚拟机与容器共用一套请求体：对用户来说这就是「改那台机器里某个账号的密码」，
    两边没有语义差别，差别只在后端走哪条通道（见 :mod:`app.guestpasswd`）。
    """

    username: str = Field(default="root", max_length=32)
    password: str = Field(max_length=128)
    # 留空 = 用后端推荐的方式（不重启的优先）。可选值：agent / cloudinit / ssh
    method: str = Field(default="", pattern="^(agent|cloudinit|ssh)?$")


# ------------------------------------------------------------------- lxc
class LxcNetworkSpec(BaseModel):
    """容器网卡（``net0``）。

    与虚拟机网卡最大的差别：容器没有「网卡型号」——``name`` 是**容器内的**
    接口名（eth0 / eth1 …），IP 直接写在网卡行里（``ip=`` / ``ip6=``），
    因为容器没有 cloud-init 去下发地址。
    """

    bridge: str = "vmbr0"
    # 容器内的接口名；留空由后端按序号分配 eth0 / eth1 …
    name: str = ""
    # dhcp | manual | 192.168.1.50/24
    ip: str = "dhcp"
    gateway: Optional[str] = None
    # dhcp | auto | static | <IPv6/CIDR>；留空表示不配 IPv6
    ip6: str = ""
    gateway6: Optional[str] = None
    vlan_tag: Optional[int] = None
    firewall: bool = False
    hwaddr: Optional[str] = None
    rate: Optional[float] = None
    mtu: Optional[int] = None
    #: 同 NetworkSpec.pool_id：用户选定的地址池，只用于 DHCP → 地址池分配时
    #: 定位池；format_lxc_network_spec 不读它，不会写进 PVE 的 net0 行。
    pool_id: Optional[str] = None


class LxcMountSpec(BaseModel):
    """容器挂载点（``mp0``）—— 给容器额外挂一块数据盘。"""

    storage: str
    size: int = Field(gt=0, description="Size in GB")
    mp: str = Field(description="容器内的挂载路径，如 /data")
    interface: Optional[str] = None
    backup: bool = False
    acl: bool = False


class LxcSetupSpec(BaseModel):
    """容器初始化。没有 cloud-init，只能给 root 口令与 SSH 公钥。"""

    password: Optional[str] = None
    # 多行粘贴；后端按 PVE 要求做 URL 编码后写 ssh-public-keys
    ssh_keys: Optional[str] = None
    nameserver: Optional[str] = None
    searchdomain: Optional[str] = None


class LxcCreateRequest(BaseModel):
    """创建 LXC 容器。

    必需项与 ``pct create`` 一致：``ostemplate``（模板 volid）+ ``storage``
    （rootfs 落在哪个存储）+ ``rootfs`` 容量。
    """

    model_config = {"populate_by_name": True}

    node: str
    vmid: Optional[int] = None
    # 容器主机名。同时接受 name（前端习惯）与 hostname（PVE 命名）
    hostname: str = Field(default="", alias="name")
    # 系统模板，形如 local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst
    ostemplate: str
    storage: str
    # rootfs 容量，单位 GB
    rootfs: int = Field(default=8, gt=0)
    memory: int = Field(default=512, ge=16)
    swap: int = Field(default=0, ge=0)
    cores: int = Field(default=1, ge=1)
    cpulimit: Optional[float] = None
    cpuunits: Optional[int] = None
    unprivileged: bool = True
    features: List[str] = Field(default_factory=list)
    ostype: Optional[str] = None
    networks: List[LxcNetworkSpec] = Field(default_factory=list)
    mounts: List[LxcMountSpec] = Field(default_factory=list)
    setup: Optional[LxcSetupSpec] = None
    start_on_boot: bool = False
    protection: bool = False
    tags: Optional[str] = None
    description: Optional[str] = None
    # 创建完成后是否立即启动
    start: bool = True

    @field_validator("hostname")
    @classmethod
    def _hostname_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        # 前端按 VmCreateRequest 的习惯传 name，两种拼写都要能落到 hostname
        if not cleaned:
            raise ValueError("容器名称不能为空")
        if len(cleaned) > 63:
            raise ValueError("容器名称不能超过 63 个字符")
        return cleaned

    @field_validator("features")
    @classmethod
    def _features_valid(cls, value: List[str]) -> List[str]:
        allowed = {"nesting", "keyctl", "fuse", "mknod", "mount"}
        return [v for v in value if v in allowed]


class LxcBatchCreateRequest(BaseModel):
    """一次下发多台容器，语义与 :class:`VmBatchCreateRequest` 相同。"""

    items: List[LxcCreateRequest] = Field(min_length=1, max_length=BATCH_CREATE_MAX)
    batch_id: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    stop_on_error: bool = True


class LxcConfigUpdate(BaseModel):
    """任意 PVE 容器配置键；合法性交给 Proxmox 自己校验。"""

    model_config = {"extra": "allow"}

    hostname: Optional[str] = None
    memory: Optional[int] = None
    swap: Optional[int] = None
    cores: Optional[int] = None
    cpulimit: Optional[float] = None
    cpuunits: Optional[int] = None
    description: Optional[str] = None
    tags: Optional[str] = None
    onboot: Optional[int] = None
    protection: Optional[int] = None
    nameserver: Optional[str] = None
    searchdomain: Optional[str] = None


class LxcAddNetwork(LxcNetworkSpec):
    """给已有容器加一张网卡，键名（netN）由后端挑空位。"""

    interface: Optional[str] = None


class LxcAddMount(LxcMountSpec):
    """给已有容器加一个挂载点，键名（mpN）由后端挑空位。"""

    interface: Optional[str] = None


class LxcResizeRequest(BaseModel):
    """扩容 rootfs / mpN。size 支持绝对值（20G）与增量（+10G）。"""

    disk: str = "rootfs"
    size: str


class LxcMoveRequest(BaseModel):
    volume: str = "rootfs"
    storage: str
    delete_source: bool = True


class LxcMigrateRequest(BaseModel):
    target_node: str
    #: 已废弃：PVE 的 LXC 迁移没有在线模式（``online=1`` 会被 PVE 直接拒绝）。
    #: 保留字段只为识别老客户端 —— 传 True 时接口会明确回 400，而不是把 PVE 的
    #: 英文原文透传出去，也不会静默降级成停机迁移（那会让人以为服务没中断）。
    online: Optional[bool] = None
    #: 迁移完成后在目标节点启动容器。PVE 侧对应 migrate 的 ``restart=1``；
    #: 容器原本已停机时无意义（后端会忽略）。
    restart: bool = False


class LxcCloneRequest(BaseModel):
    #: 不传（或 0）= 由后端分配下一个可用 VMID
    newid: Optional[int] = None
    hostname: Optional[str] = None
    target_storage: Optional[str] = None
    target_node: Optional[str] = None
    description: Optional[str] = None
    #: 与虚拟机克隆一致：必须显式确认，避免空请求体误触发真实克隆。
    confirm: bool = False


# ---------------------------------------------------------------- snapshots
class SnapshotCreate(BaseModel):
    name: str
    description: str = ""
    vmstate: bool = False

    @field_validator("name")
    @classmethod
    def _snap_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("快照名称不能为空")
        if not all(c.isalnum() or c in "-_" for c in cleaned):
            raise ValueError("快照名称只能包含字母、数字、连字符和下划线")
        return cleaned


class SnapshotBulkDeleteItem(BaseModel):
    """批量删除快照的一条目标。

    与 :class:`BulkTarget` 不同，这里定位的是**某一份快照**，所以必须带 ``name``；
    ``type`` 决定走虚拟机的 ``vm.snapshot`` 还是容器的 ``ct.snapshot`` —— 两边是
    两套 PVE 端点、两套权限点，光有 VMID 分不出来。
    """

    node: str
    vmid: int
    type: str = "qemu"
    name: str
    #: 这台机器所在的 PVE 连接。全局快照页合并了多套集群，同名节点 + 同号 VMID
    #: 在两套 PVE 上都成立；不带连接就可能删掉另一台机器上同名的快照。
    connection_id: str = ""

    @field_validator("type")
    @classmethod
    def _type_valid(cls, value: str) -> str:
        cleaned = (value or "qemu").strip()
        if cleaned not in ("qemu", "lxc"):
            raise ValueError("客户机类型只能是 qemu 或 lxc")
        return cleaned

    @field_validator("name")
    @classmethod
    def _name_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("快照名称不能为空")
        return cleaned


class SnapshotBulkDelete(BaseModel):
    """批量删除一批快照。

    与 :class:`BulkRequest` 同一口径：接口**不抛整批失败**，逐条执行、逐条回报，
    HTTP 200 只表示请求本身合法，成败看 ``results`` 里每一项的 ``ok``。
    """

    items: List[SnapshotBulkDeleteItem]

    @field_validator("items")
    @classmethod
    def _items_valid(
        cls, value: List[SnapshotBulkDeleteItem]
    ) -> List[SnapshotBulkDeleteItem]:
        if not value:
            raise ValueError("请至少选择一个快照")
        if len(value) > 200:
            raise ValueError("单次最多删除 200 个快照，请分批执行")
        seen = set()
        for item in value:
            # 连接进 key：两套集群可以有同节点 + 同 VMID + 同快照名的两条目标
            key = (item.connection_id, item.node, item.vmid, item.name)
            if key in seen:
                # 同一条点两次会让 PVE 收到两次删除，第二次必然报「快照不存在」
                raise ValueError(f"目标重复：{item.node}/{item.vmid}/{item.name}")
            seen.add(key)
        return value


class SnapshotBulkRestoreItem(BaseModel):
    """批量还原的一条目标：把**这一台**机器回滚到**它自己的**某一快照。

    与 :class:`SnapshotBulkDeleteItem` 形状相同，但语义完全不同（那条是「删掉这
    一份快照」，这条是「这台机器回到哪个时间点」），所以刻意分成两个模型：两者的
    权限判定、错误文案、失败后要不要补偿都不一样，合并会在提示里把「删除」写进
    「还原」。

    ``name`` 必填：批量还原**不是**「全批用同一个快照名」—— 每台机器的快照链各自
    独立，A 机器上的 ``before-upgrade`` 与 B 机器上的同名快照没有关系，甚至可能
    只有 A 有。逐条带名字，才能让用户在界面上逐台核对。
    """

    node: str
    vmid: int
    type: str = "qemu"
    name: str
    #: 同 :class:`SnapshotBulkDeleteItem`：跨集群时必须带，否则回滚到另一台
    #: 同名节点上的同名快照。
    connection_id: str = ""

    @field_validator("type")
    @classmethod
    def _type_valid(cls, value: str) -> str:
        cleaned = (value or "qemu").strip()
        if cleaned not in ("qemu", "lxc"):
            raise ValueError("客户机类型只能是 qemu 或 lxc")
        return cleaned

    @field_validator("name")
    @classmethod
    def _name_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("请选择要还原到的快照")
        # 「current」是 PVE 快照清单里的伪条目（表示「现在」），不是可回滚的目标
        if cleaned.lower() == "current":
            raise ValueError("「current」不是可还原的快照，请选择具体快照")
        return cleaned


class SnapshotBulkRestore(BaseModel):
    """批量还原一批机器到各自的指定快照。

    与 :class:`BulkRequest` 同一口径：接口**不抛整批失败**，逐条执行、逐条回报，
    HTTP 200 只表示请求本身合法，成败看 ``results`` 里每一项的 ``ok``。
    """

    items: List[SnapshotBulkRestoreItem]

    @field_validator("items")
    @classmethod
    def _items_valid(
        cls, value: List[SnapshotBulkRestoreItem]
    ) -> List[SnapshotBulkRestoreItem]:
        if not value:
            raise ValueError("请至少选择一台虚拟机或容器")
        if len(value) > 200:
            raise ValueError("单次最多还原 200 台机器，请分批执行")
        seen = set()
        for item in value:
            # 同一台机器出现两条 = 两个目标快照，先回滚哪一个都不对：
            # 后一条会在前一条刚回滚完的链上执行，用户看到的结果无法预期。
            # 连接进 key：两套集群可以有同节点 + 同 VMID 的两台不同机器。
            key = (item.connection_id, item.node, item.vmid, item.type)
            if key in seen:
                raise ValueError(
                    f"同一台机器只能指定一个快照：{item.node}/{item.vmid}"
                )
            seen.add(key)
        return value


# ------------------------------------------------------------------ bulk ops
class BulkTarget(BaseModel):
    """批量操作的一台目标机器。"""

    node: str
    vmid: int
    # qemu / lxc。留空时后端按 PVE 探测 —— 前端列表里已经有 type，带上能省一轮请求
    type: Optional[str] = None
    # 仅用于结果回显，不参与定位
    name: Optional[str] = None


class BulkParams(BaseModel):
    """按 action 取用的附加参数；用不到的字段留空即可。"""

    # power（stop / shutdown）
    timeout: Optional[int] = None
    force_stop: bool = False
    # delete
    purge: bool = True
    # tag
    tags: Optional[str] = None
    # replace = 覆盖原标签；append = 在原有标签后追加
    tag_mode: str = "replace"
    # balloon：内存气球的最低保留量（MiB）。0 = 关掉气球驱动；只对虚拟机有效
    balloon: Optional[int] = None
    # migrate
    target_node: Optional[str] = None
    online: bool = True
    # snapshot
    name: Optional[str] = None
    description: str = ""
    vmstate: bool = False
    # assign：目标用户名（空 = 收回归属）
    username: Optional[str] = None
    # assign：写哪个角色。``owner``（默认）= 改归属；``steward`` = 只设运维代管
    # （归属不变，代管人能运维、不能转移归属）。与单机 ``VmOwnerIn`` 同一套语义，
    # 老调用方不带这个字段时行为完全不变。
    role: str = "owner"
    # assign + role=steward：代管人用户名（空 = 撤销代管）
    steward: Optional[str] = None
    # assign：变更理由 / 工单号（只进审计，不参与判定）
    reason: str = ""
    # spec_change：预设规格 id（优先）；与下面三项自定义值二选一
    spec_id: Optional[str] = None
    cores: Optional[int] = Field(default=None, ge=1, le=128)
    memory_mb: Optional[int] = Field(default=None, ge=128, le=1024 * 1024)
    disk_gb: Optional[int] = Field(default=None, ge=1, le=65536)
    # spec_change：芯片变更后立即重启（虚拟机核数 / 内存需重启生效）
    restart_after: bool = False


class BulkRequest(BaseModel):
    """对一批虚拟机 / 容器执行同一个操作。

    与其它写接口不同，这个接口**不抛整批失败**：逐台执行、逐台回报，
    HTTP 200 表示「请求本身合法」，成败看 ``results`` 里每一项的 ``ok``。
    """

    action: str
    targets: List[BulkTarget]
    params: BulkParams = BulkParams()

    @field_validator("action")
    @classmethod
    def _action_valid(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("操作不能为空")
        return cleaned

    @field_validator("targets")
    @classmethod
    def _targets_valid(cls, value: List[BulkTarget]) -> List[BulkTarget]:
        if not value:
            raise ValueError("请至少选择一台机器")
        if len(value) > 200:
            raise ValueError("单次批量操作最多 200 台，请分批执行")
        seen = set()
        for item in value:
            key = (item.node, item.vmid)
            if key in seen:
                raise ValueError(f"目标重复：{item.node}/{item.vmid}")
            seen.add(key)
        return value


# ------------------------------------------------------------------ network
class NetworkUpsert(BaseModel):
    iface: str
    type: str = "bridge"          # bridge | bond | eth | vlan | OVSBridge
    address: Optional[str] = None
    netmask: Optional[str] = None
    cidr: Optional[str] = None
    gateway: Optional[str] = None
    bridge_ports: Optional[str] = None
    bridge_vlan_aware: Optional[bool] = None
    bond_mode: Optional[str] = None
    bond_slaves: Optional[str] = None
    vlan_id: Optional[int] = None
    vlan_raw_device: Optional[str] = None
    autostart: bool = True
    comments: Optional[str] = None
    mtu: Optional[int] = None


class IpPool(BaseModel):
    """一段可分配给虚拟机的静态地址范围（不依赖 DHCP/SDN）。

    ``subnet`` 决定地址掩码（如 192.168.1.0/24），``start``/``end`` 限定的
    区间内未被占用的地址，会在创建 / 克隆虚拟机时作为下拉选项给出。
    """

    id: str = ""
    name: str = ""
    bridge: str = ""
    subnet: str = ""          # 192.168.1.0/24
    gateway: str = ""
    start: str = ""           # 192.168.1.100
    end: str = ""             # 192.168.1.200
    dns: str = ""
    #: 这套地址适用于集群里的哪些节点（节点名）。
    #:
    #: 集群里不同节点常常接的是不同网段 —— 同一个 vmbr0，node1 上可能是
    #: 192.168.1.0/24、node2 上却是 10.0.0.0/24。池不绑定节点的话，在 node2 上
    #: 也会把 node1 的池列出来，选中后地址根本不通。
    #:
    #: **空列表 = 不限节点**（任何节点都能用）。这也让老数据天然兼容：保存时还
    #: 没有这个字段的池，读出来就是空列表，行为与改造前一致，不需要任何迁移。
    nodes: List[str] = Field(default_factory=list)
    #: 这套地址适用于哪些 PVE 连接（连接 id）。
    #:
    #: 只有节点名还不够：多套 PVE 上「同名节点」是常态（每台都可能叫 pve），
    #: 只按节点名匹配的话，为 A 主机配的池会在 B 主机的同名节点上也被列出来。
    #: 与 ``nodes`` 是**与**的关系；**空列表 = 不限连接**（同样是老数据的默认）。
    connections: List[str] = Field(default_factory=list)
    #: 这套地址属于哪个二层网络 —— 光有网桥不够：同一个 vmbr0 上可以挂多个 VLAN
    #: 网段（tag=100 是 192.168.1.0/24、tag=200 是 10.0.0.0/24），不记 tag 就分不清
    #: 池属于哪一个，下发时也容易把地址填到没打标签的网卡上。
    #:
    #: 取值就是 PVE 的 ``tag``（1~4094）。**None = 不限 VLAN**，老数据也是 None，
    #: 行为与改造前一致，不需要迁移。
    vlan: Optional[int] = None
    #: 这套地址分给哪些用户用（用户名列表）。
    #:
    #: 三种取值，语义互不相同：
    #:
    #: * **空列表 = 公共池**：只有管理员看得到、也只有管理员能改（沿用单归属时代
    #:   的语义，老数据里的空 ``owner`` 读出来就是空列表）；
    #: * ``["*"]`` = **全部用户**：任何登录用户都能看到并使用它；
    #: * 其余 = 指定用户：只有名单里的人看得到。
    #:
    #: 池本质是「从哪儿给谁取地址」的资源 —— 绑到用户之后，普通用户的池列表里只会
    #: 有自己那几个，否则他会在创建虚拟机时选到别人的网段，地址发下去也不通。
    #:
    #: 「全部用户」为什么用显式的 ``"*"`` 而不是空列表：空列表必须留给「仅管理员」，
    #: 否则升级之后，老数据里那些管理员自用的池会对所有用户可见。
    #:
    #: 老数据只有单值 ``owner``（用户名或空串），由 ``routers/ip_pools`` 在读的时候
    #: 包成名单，全链路只有那一处认识旧字段。
    owners: List[str] = Field(default_factory=list)
    #: 单归属时代的字段，**只用于兼容还没刷新的旧页面**：它只发 ``owner`` 而不发
    #: ``owners``，直接忽略就等于把池改回公共池，已经分出去的地址会被静默收走。
    #: 每次保存后都会从落盘数据里丢掉，新代码一律只读写 ``owners``。
    owner: Optional[str] = None


# ---------------------------------------------------------------- firewall
# PVE 原生防火墙的入参模型。字段名刻意与 PVE API 一致（proto / dport / source…），
# 免得每次调用再翻译一层；取值也照着 PVE 的枚举收紧，把明显写错的规则挡在入口。
FW_ACTIONS = ("ACCEPT", "DROP", "REJECT")
FW_TYPES = ("in", "out", "group")
FW_PROTOS = (
    "",
    "tcp",
    "udp",
    "icmp",
    "ipv6-icmp",
    "igmp",
    "esp",
    "ah",
    "gre",
    "sctp",
    "udplite",
    "dccp",
)
FW_LOG_LEVELS = ("nolog", "emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
# PVE 的端口写法：单个、逗号分隔、或 start:end 区间（可混用）
_PORT_RE = re.compile(r"^\d+(?::\d+)?(?:,\d+(?::\d+)?)*$")
# 安全组名：PVE 要求以字母开头，只允许字母数字与 _ -
_GROUP_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,17}$")
_IPSET_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,17}$")


def _check_ports(value: str, field: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if not _PORT_RE.match(text):
        raise ValueError(f"{field} 只能是端口、逗号分隔或 start:end 区间，如 22 或 8000:8100")
    return text


class FirewallRuleIn(BaseModel):
    """一条防火墙规则（集群 / 节点 / 虚拟机 / 安全组通用）。

    ``type=group`` 表示「引用某个安全组」，此时 ``group`` 必填，其余匹配字段忽略。
    """

    type: str = "in"
    action: str = "ACCEPT"
    enable: bool = True
    proto: str = ""
    dport: str = ""
    sport: str = ""
    source: str = ""
    dest: str = ""
    macro: str = ""
    iface: str = ""
    log: str = "nolog"
    comment: str = ""
    group: str = ""
    # 插入到第几条（PVE 的 pos 从 0 开始）；留空 = 追加到末尾
    pos: Optional[int] = Field(default=None, ge=0)

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        text = (v or "").strip().lower()
        if text not in FW_TYPES:
            raise ValueError(f"规则方向只能是 {'/'.join(FW_TYPES)}")
        return text

    @field_validator("action")
    @classmethod
    def _action(cls, v: str) -> str:
        text = (v or "").strip().upper()
        if text not in FW_ACTIONS:
            raise ValueError(f"动作只能是 {'/'.join(FW_ACTIONS)}")
        return text

    @field_validator("proto")
    @classmethod
    def _proto(cls, v: str) -> str:
        text = (v or "").strip().lower()
        if text not in FW_PROTOS:
            raise ValueError(f"不支持的协议：{v}（留空表示任意）")
        return text

    @field_validator("log")
    @classmethod
    def _log(cls, v: str) -> str:
        text = (v or "").strip().lower() or "nolog"
        if text not in FW_LOG_LEVELS:
            raise ValueError(f"不支持的日志级别：{v}")
        return text

    @field_validator("dport", "sport")
    @classmethod
    def _ports(cls, v: str, info) -> str:
        return _check_ports(v, "端口")

    @field_validator("macro")
    @classmethod
    def _macro(cls, v: str) -> str:
        # 保留原样大小写：PVE 的宏名区分大小写（MySQL 不是 MYSQL）
        text = (v or "").strip()
        if text and not re.match(r"^[A-Za-z0-9_-]{1,64}$", text):
            raise ValueError("宏名称只能是字母、数字、下划线或短横线")
        return text

    @field_validator("comment")
    @classmethod
    def _comment(cls, v: str) -> str:
        return (v or "").strip()[:255]

    @field_validator("source", "dest", "iface", "group")
    @classmethod
    def _short(cls, v: str) -> str:
        return (v or "").strip()[:128]

    @model_validator(mode="after")
    def _group_required(self) -> "FirewallRuleIn":
        if self.type == "group":
            if not self.group:
                raise ValueError("引用安全组时必须指定安全组名")
            if not _GROUP_RE.match(self.group):
                raise ValueError("安全组名非法：以字母开头，只允许字母、数字、_ 和 -")
        # 端口/协议只在非安全组引用时才有意义，避免把无效组合写进集群
        if self.type == "group":
            self.proto = ""
            self.dport = ""
            self.sport = ""
        return self


class FirewallOptionsIn(BaseModel):
    """作用域级开关与默认策略。只提交需要改的字段（None = 不动）。"""

    enable: Optional[bool] = None
    policy_in: Optional[str] = None
    policy_out: Optional[str] = None
    log_level_in: Optional[str] = None
    log_level_out: Optional[str] = None
    # 节点 / 集群
    ebtables: Optional[bool] = None
    # 虚拟机 / 容器
    dhcp: Optional[bool] = None
    ipfilter: Optional[bool] = None
    macfilter: Optional[bool] = None
    ndp: Optional[bool] = None
    radv: Optional[bool] = None

    @field_validator("policy_in", "policy_out")
    @classmethod
    def _policy(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        text = v.strip().upper()
        if text not in FW_ACTIONS:
            raise ValueError(f"默认策略只能是 {'/'.join(FW_ACTIONS)}")
        return text

    @field_validator("log_level_in", "log_level_out")
    @classmethod
    def _level(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        text = v.strip().lower()
        if text not in FW_LOG_LEVELS:
            raise ValueError(f"不支持的日志级别：{v}")
        return text


class FirewallGroupIn(BaseModel):
    group: str
    comment: str = ""

    @field_validator("group")
    @classmethod
    def _name(cls, v: str) -> str:
        text = (v or "").strip()
        if not _GROUP_RE.match(text):
            raise ValueError("安全组名以字母开头，最长 18 位，只允许字母、数字、_ 和 -")
        return text

    @field_validator("comment")
    @classmethod
    def _comment(cls, v: str) -> str:
        return (v or "").strip()[:255]


class FirewallIpsetIn(BaseModel):
    name: str
    comment: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        text = (v or "").strip()
        if not _IPSET_RE.match(text):
            raise ValueError("IP 集合名以字母开头，最长 18 位，只允许字母、数字、_ 和 -")
        return text

    @field_validator("comment")
    @classmethod
    def _comment(cls, v: str) -> str:
        return (v or "").strip()[:255]


class FirewallIpsetEntryIn(BaseModel):
    cidr: str
    comment: str = ""
    # 取反匹配（PVE 的 nomatch）
    nomatch: bool = False

    @field_validator("cidr")
    @classmethod
    def _cidr(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("请填写 IP 或网段，如 10.0.0.5 或 10.0.0.0/24")
        return text[:128]


class FirewallTemplateIn(BaseModel):
    """规则模板：面板自己存的一组规则，可批量下发到多台虚拟机。"""

    id: str = ""
    name: str = ""
    description: str = ""
    # 下发时是否同时打开目标 VM 的防火墙开关
    enable: bool = True
    policy_in: Optional[str] = None
    policy_out: Optional[str] = None
    rules: List[FirewallRuleIn] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("请填写模板名称")
        return text[:64]

    @field_validator("description")
    @classmethod
    def _desc(cls, v: str) -> str:
        return (v or "").strip()[:255]

    @field_validator("policy_in", "policy_out")
    @classmethod
    def _policy(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        text = v.strip().upper()
        if text not in FW_ACTIONS:
            raise ValueError(f"默认策略只能是 {'/'.join(FW_ACTIONS)}")
        return text


class FirewallTarget(BaseModel):
    """批量下发的目标：一台虚拟机（容器同样适用）。"""

    node: str
    vmid: int
    # qemu / lxc；留空由面板查集群资源判断
    type: str = ""
    # 这台机器所在的 PVE 连接：一次下发可能跨多套集群，节点名只在那台上有效。
    # 老客户端不带时后端按归属表 / 探测补（见 routers/firewall.apply_template）。
    connection_id: str = ""


class FirewallApplyIn(BaseModel):
    targets: List[FirewallTarget]
    # 是否先清空目标机现有的规则（默认覆盖式下发）
    replace: bool = True

    @field_validator("targets")
    @classmethod
    def _targets(cls, v: List[FirewallTarget]) -> List[FirewallTarget]:
        if not v:
            raise ValueError("请至少选择一台虚拟机")
        if len(v) > 200:
            raise ValueError("一次最多下发 200 台虚拟机")
        return v


# ------------------------------------------------------------------ backups
class BackupCreate(BaseModel):
    node: str
    vmid: Optional[int] = None
    storage: str
    mode: str = "snapshot"
    compress: str = "zstd"
    notes: Optional[str] = None
    all: bool = False


class BackupRestore(BaseModel):
    node: str
    volid: str
    vmid: int
    storage: Optional[str] = None
    # 默认**不**覆盖：fallback 成 True 会让前端那个「强制覆盖」开关形同虚设
    # （关着也照样 force=1），把别人的机器无声覆盖掉。
    force: bool = False
    start: bool = False
    # storage content 里那条记录的 ``format``（``pbs-ct`` / ``pbs-vm`` / ``vma.zst``…）。
    # 只是给 volid 解析做补充：PBS 的 volid 不带 vzdump 前缀，认类型得靠它兜底。
    format: Optional[str] = None


class BackupJobCreate(BaseModel):
    schedule: str = "02:00"
    storage: str
    node: Optional[str] = None
    vmid: Optional[str] = None      # comma-separated list
    mode: str = "snapshot"
    compress: str = "zstd"
    enabled: bool = True
    notes: Optional[str] = None
    all: bool = False
    comment: Optional[str] = None
    mailnotification: Optional[str] = None
    prune_backups: Optional[str] = None
    dow: Optional[str] = None
    starttime: Optional[str] = None
    # 更新时要移除的字段名（PVE 的更新是合并语义）。用于「整节点 ↔ 指定 VMID」
    # 互相切换：切到 all=1 时必须删掉 vmid，否则旧 vmid 会留下来继续生效。
    delete: Optional[List[str]] = None


# -------------------------------------------------------------------- users
class UserCreate(BaseModel):
    username: str
    # 与注册 / 自助改密同一套强度（security.password_policy_error 还会再校验
    # 字母 + 数字与常见弱口令）；以前这里只要求 6 位，比注册还弱，等于后门。
    password: str = Field(min_length=12, max_length=128)
    # 角色 id（内置 admin/operator/viewer 或 admin 自建的角色）
    role: str = "viewer"
    email: str = ""
    # 用户级权限覆盖：不传 = 继承角色；传列表（含空列表）= 以它为准
    permissions: Optional[List[str]] = None
    # 账号有效期（Unix 秒）；0 / 不传 = 永不过期
    expires_at: float = 0
    # 区域管理员可管理的区域名（来自连接的 region 标签），可多个
    regions: Optional[List[str]] = None
    # 所属租户；不传 = 落在默认租户
    tenant_id: str = "default"


class UserUpdate(BaseModel):
    role: Optional[str] = None
    email: Optional[str] = None
    enabled: Optional[bool] = None
    # 留空 = 不改密码；给了值就按统一强度校验（见 users.update_user）
    password: Optional[str] = Field(default=None, min_length=12, max_length=128)
    permissions: Optional[List[str]] = None
    # 与 permissions 配对：仅当它为 true 时才改动用户级覆盖
    # （用于区分「不改」和「清空覆盖、回到继承角色」）
    set_permissions: bool = False
    # 审批状态：active / pending / rejected。管理员可用它恢复已被拒绝的注册。
    status: Optional[str] = None
    # 账号有效期（Unix 秒）。不传 = 不改；0 = 取消有效期（永不过期）
    expires_at: Optional[float] = Field(default=None, ge=0)
    # 区域管理员可管理的区域；不传 = 不改，传空列表 = 清空
    regions: Optional[List[str]] = None
    set_regions: bool = False
    # 所属租户。与 set_regions 同一个套路：靠 set_tenant 区分「不改」和
    # 「改回默认租户（空串）」—— 没有这个开关，任何一次改名都会把人搬回默认租户。
    tenant_id: Optional[str] = None
    set_tenant: bool = False


class RegisterRequest(BaseModel):
    """自助注册。建出来的账号是 pending，管理员审批通过后才能登录。"""

    username: str
    # 与管理员建号 / 改密同一套强度：12 位起，且要字母 + 数字、不是常见弱口令
    password: str = Field(min_length=12, max_length=128)
    # 必填：审批结果（通过 / 拒绝）会发到这个邮箱
    email: str
    # 人机校验：与登录**同级**。注册是匿名写接口，没有它，脚本就能把审批队列
    # 刷满（管理员得逐条辨认），这是典型的「审批钓鱼」入口。具体用图形验证码
    # 还是滑块由「设置 → 登录验证」决定；该设置关闭时不校验，字段可缺省。
    captcha_id: str = ""
    captcha_code: str = ""
    # 滑块验证码：拖动结束时拼图块的水平位置（展示坐标 px）
    captcha_x: Optional[float] = None
    # 拖动轨迹采样点，语义同 LoginRequest.captcha_path
    captcha_path: Optional[List[Dict[str, float]]] = None
    # 注册凭证：邀请制填邀请码、注册码制填注册码。自助注册模式下忽略；
    # 需要凭证的模式下缺失会被 400 拒绝（见 app/regcodes.py）。
    invite_code: str = ""
    # 邀请链接的 token（注册页从 ``?invite=`` 取）。带了它就走链接那条路：
    # 校验次数 / 有效期、按链接写入角色与审批策略，与上面的 invite_code 互斥
    # （见 app/invites.py）。
    invite_token: str = ""
    # 邮箱验证码（自助注册模式必填，见 app/emailcodes.py）。只对「自助注册」
    # 生效：邀请制 / 注册码制的凭证本身就是管理员线下分发的，不需要再验一次邮箱。
    email_code: str = ""


class RegisterEmailCodeIn(BaseModel):
    """自助注册第 1 步：给填写的邮箱发一条一次性验证码。

    人机校验字段与注册请求同源：发信是「对外投递」，没有它就是个免费的邮件
    轰炸接口（收件人可以是任意地址）。
    """

    email: str
    captcha_id: str = ""
    captcha_code: str = ""
    captcha_x: Optional[float] = None
    captcha_path: Optional[List[Dict[str, float]]] = None


class RegistrationModeIn(BaseModel):
    """注册方式：off / invite / code / open（四选一，互斥）。"""

    mode: str


class RegistrationEmailCodeIn(BaseModel):
    """自助注册的邮箱验证码开关（设置页那个拨动开关）。"""

    enabled: bool


class RegistrationCodeIn(BaseModel):
    """签发注册码。``kind`` 缺省为注册码。"""

    kind: str = "code"
    note: str = ""
    # 有效期（分钟）：默认 24 小时；见 app/regcodes.py
    ttl_minutes: Optional[int] = None
    # 可用次数：0 = 不限，默认一次性
    max_uses: int = 1
    # 新账号的角色：注册那一刻写进账号，因此注册码制也能提前指定角色
    role: str = "viewer"
    # 新账号的资源额度；None / 全空 = 不额外限制，继承角色默认额度
    quota: Optional[QuotaLimitsIn] = None
    # 注册后是否要管理员审批：true → 账号建出来是 pending；false → 建好即可登录
    requires_approval: bool = True
    # 新账号落到哪个租户；空 = 默认租户
    tenant_id: str = "default"


class InviteLinkIn(BaseModel):
    """新建邀请链接：链接自带角色、审批策略与使用上限。"""

    note: str = ""
    # 新用户的角色（roles 表主键）。路由层校验它存在、且不高于操作者自己的角色
    role: str = "viewer"
    # 注册后是否要管理员审批：true → 账号建出来是 pending；false → 建好即可登录
    requires_approval: bool = True
    # 可用次数：0 = 不限
    max_uses: int = 0
    # 有效期（天）：0 = 永久
    ttl_days: int = 7
    # 新账号的资源额度；None / 全空 = 不额外限制，继承角色默认额度
    quota: Optional[QuotaLimitsIn] = None
    # 新账号落到哪个租户；空 = 默认租户
    tenant_id: str = "default"


class ApprovalRequest(BaseModel):
    """管理员审批注册申请：通过的同时直接定好角色与权限。"""

    # None = 沿用账号当前角色。邀请链接注册时角色在注册那一刻就写进去了，
    # 管理员只是「放行」，不该因为它没重新选一次就把角色打回 viewer。
    role: Optional[str] = None
    # 与 UserUpdate 同义：None = 继承角色；列表（含空列表）= 以它为准
    permissions: Optional[List[str]] = None
    set_permissions: bool = False
    # 审批时确认该账号归属哪个租户。None = 沿用注册时写入的租户（旧调用方
    # 无需改动）；前端显式传空串表示「没选」，由路由层挡掉，不静默落回 default。
    tenant_id: Optional[str] = None
    # 拒绝时的理由，写进审计日志
    reason: str = ""


class ProfileUpdate(BaseModel):
    """自助修改个人信息（仅邮箱；用户名与角色由管理员维护）。

    改邮箱等于改「找回密码的收件地址」，所以真正变更时要带当前口令（开了两步
    验证还要动态码）—— 否则一枚被捡到的 token 就能把账号的找回入口换成自己的。
    邮箱没变时这两项可以不传。
    """

    email: str = ""
    current_password: str = ""
    totp_code: str = ""


class StepUpRequest(BaseModel):
    """敏感操作前的二次确认：登录密码（开了 2FA 还要动态码 / 一张恢复码）。"""

    password: str
    totp_code: Optional[str] = None


class PasswordChange(BaseModel):
    """自助修改密码：必须提供当前密码，新密码至少 12 位且含字母与数字。

    开了两步验证的账号还要带一次动态码 —— 密码是「改密」这件事的第一重，
    动态码是第二重：只有一枚被盗的 access token 不足以接管账号。
    """

    current_password: str
    new_password: str = Field(min_length=12)
    totp_code: str = ""


class RoleIn(BaseModel):
    """自定义角色：角色 = 一组权限的命名预设。

    ``tenant_id`` 为空 = 全局角色；非空 = 租户私有角色。
    更新时用 ``set_tenant`` 区分「不改归属」与「清成全局」，与用户换租户同一套路。
    """

    id: Optional[str] = None
    name: str = ""
    description: str = ""
    permissions: List[str] = Field(default_factory=list)
    tenant_id: Optional[str] = None
    set_tenant: bool = False


# ------------------------------------------------------------- storage
class StorageDownloadUrl(BaseModel):
    """让 PVE 直接把镜像从 URL 下载进存储（``POST .../storage/{s}/download-url``）。

    面板不碰字节：下载由 PVE 自己发起，几百 MB 的云镜像几分钟内落盘，返回任务
    UPID 由调用方等。``content`` 决定落到哪个内容目录，也决定文件名规则：

    * ``import`` —— 磁盘镜像（.qcow2 / .raw / .vmdk / .ova），做云镜像模板走这里；
    * ``iso``    —— 安装盘（.iso）；
    * ``vztmpl`` —— 容器系统模板（.tar.gz / .tar.xz / .tar.zst / .tgz），新建容器用。

    ``filename`` 不填就用 URL 最后一段。面板会按内容类型校正后缀：``import``
    下 ``.img`` 一律改成 ``.qcow2``（PVE 只对白名单后缀跑 ``qemu-img info``，
    ``.img`` 会被当裸盘整块复制，建出来的机器开不了机 —— 见 vmconfig.PVE_IMAGE_EXT）。
    """

    node: str
    storage: str
    url: str
    content: str = "import"
    filename: Optional[str] = None
    checksum: Optional[str] = None
    checksum_algorithm: Optional[str] = None
    verify_certificates: bool = True


# ----------------------------------------------------- import / export
class VmImportRequest(BaseModel):
    """从 OVF / OVA 导入虚拟机（VMware 互操作）。

    ``volume`` 是**不带存储前缀**的相对卷名（``import/xx.ova``）：PVE 的
    import-metadata handler 内部就是 ``$volid = "$storage:$volume"``，
    多写一个前缀会被当成卷名的一部分去解析并报错。
    """

    node: str
    storage: str                      # 导入文件所在的存储（import 内容）
    volume: str = ""                  # import/xx.ova
    target_storage: str = ""          # 磁盘落地的存储；inspect 阶段可为空
    name: str = ""
    vmid: Optional[int] = None
    memory: Optional[int] = None
    cores: Optional[int] = None
    bridge: str = "vmbr0"
    # 网卡型号；留空 = 沿用 OVF 里写的型号（裸磁盘镜像则用 virtio）。
    # 换错型号的后果很直接：原系统没装这个型号的驱动，网卡在系统里就是认不出来。
    net_model: str = ""
    # 磁盘总线：auto（跟随 OVF，默认）/ scsi / virtio / sata / ide。
    # 默认跟随文件里写的控制器 —— 装系统时用的是什么，客户机 initramfs 里就只有
    # 那个驱动，换了就「内核起来了、停在那里等根盘」。
    bus: str = "auto"
    # 目标磁盘格式（与源卷格式无关）：qcow2 / raw / vmdk。ZFS 存储要用 raw
    disk_format: str = "qcow2"
    # 固件：auto（跟随 OVF，默认）/ seabios（传统 BIOS）/ ovmf（UEFI）。
    # ``auto`` 用 PVE 从 OVF 里解析出的 ``bios``：VMware 导出的 OVF 会带
    # ``<vmw:Config vmw:key="firmware" vmw:value="efi"/>``，PVE 据此在 create_args
    # 里给出 bios=ovmf。裸磁盘镜像没有这份描述，auto 会落到 BIOS。
    # 显式选错（UEFI 装出来的系统被当成 BIOS 启动）的后果是机器停在
    # 「Booting from Hard Disk...」然后黑屏。
    firmware: str = "auto"
    # CPU 型号。不设会退回 qemu64（x86-64 基线），装新发行版会因缺 x86-64-v2
    # 指令集而启动失败，所以默认给 PVE 8+ 的默认值。
    cpu: str = "x86-64-v2-AES"
    # SCSI 控制器：auto（默认，按源文件总线 + 固件解析）/ 具体型号（见
    # vmtransfer.resolve_scsihw）。以前写死 virtio-scsi-single —— 对 VMware 搬过来的
    # 客户机那是最不可能有驱动的那个（它的 initramfs 里通常只有 LSI/PVSCSI 驱动），
    # 表现是「内核起来了却找不到根盘」。
    scsihw: str = "auto"
    ostype: Optional[str] = None
    # ---- IP 分配（经 cloud-init 注入）----
    # 留空 = 不动，保持 OVF / 镜像里原有的网络配置
    ip_mode: str = ""                  # dhcp / static
    ip: str = ""
    gateway: str = ""
    dns: str = ""
    # ---- 首次登录凭据（经 cloud-init 注入，需要目标系统里装了 cloud-init）----
    ci_user: str = ""
    ci_password: str = ""
    ssh_keys: str = ""
    # ---- 其它 ----
    # 导入完成后是否立即启动这台机器（由前端在建机任务结束后调电源接口）
    start: bool = True


class VmExportRequest(BaseModel):
    """把**已关机**的虚拟机导出成镜像文件或 OVA 包。"""

    format: str = "vmdk"              # vmdk / qcow2 / raw / ova
    storage: str                      # 产物落地的目录型存储
    name: Optional[str] = None        # 产物名称；留空则用虚拟机名


class VmReinstallRequest(BaseModel):
    """用 Cloud-Init 模板重建虚拟机的系统盘。

    保留机器身份（VMID / 网卡与 MAC / CPU 内存 / 磁盘拓扑），只替换系统盘内容 ——
    这是「重装」与「删了重建」的区别所在。
    """

    template_node: str
    template_vmid: int
    target_storage: str               # 新系统盘落在哪个存储
    # PVE 的 cloud-init 用**虚拟机名**当客户机 hostname，所以填了它就会改虚拟机名
    hostname: str = ""
    ci_user: str = ""
    ci_password: str = ""
    ssh_keys: str = ""
    ip_mode: str = "dhcp"             # dhcp | static
    ip: str = ""
    gateway: str = ""
    dns: str = ""
    # 网卡接到哪个网桥；留空 = 沿用原机器所在的网桥。
    # 与 ip_mode 无关：DHCP 同样要能指定「DHCP 请求从哪个桥出去」。
    bridge: str = ""
    start: bool = False               # 重装完成后是否启动
    # 连数据盘一起删（默认开：重装的语义就是让这台机器回到干净状态）。
    # 要保留数据盘的用户在向导里取消勾选即可。
    wipe_data_disks: bool = True


# ----------------------------------------------------------------- template
class TemplateFromImage(BaseModel):
    """Build a cloud-init template from an uploaded/downloaded cloud image."""

    node: str
    name: str
    vmid: Optional[int] = None
    image: str                      # volid of the .img on a PVE storage
    storage: str                    # where the VM disk lands
    memory: int = 2048
    cores: int = 1
    # 内存气球的最低保留量（MiB）。模板设了它，克隆出来的机器才有可回收的余量
    balloon: Optional[int] = None
    cpu_type: str = "host"
    ostype: str = "l26"
    disk_size: Optional[int] = None  # GB, to grow the imported disk
    bridge: str = "vmbr0"
    net_model: str = "virtio"
    scsihw: str = "virtio-scsi-single"
    bios: str = "seabios"
    # 同上：留空 = PVE 默认机型。模板会被克隆继承，值写错了的模板会一直往下传
    machine: str = ""
    ci_user: str = ""
    ci_password: Optional[str] = None
    ssh_keys: Optional[str] = None
    nameserver: Optional[str] = None
    tags: str = "template,cloud-init"
    description: str = ""
    start_on_boot: bool = False


class TemplateAutoBuild(BaseModel):
    """自动制作 Cloud-Init 模板（下载/导入 → 启动 → Guest Agent → 云模板初始化 →
    核验 → 清理关机 → 转模板）。

    两种镜像来源二选一：``image``（已有 import 镜像卷 ID）或 ``url``（交给 PVE
    ``download-url`` 下载到 ``image_storage`` 的 import 目录）。
    """

    model_config = {"populate_by_name": True}

    node: str
    name: str
    vmid: Optional[int] = None
    #: ``vmid`` 只是向导预填的建议号（用户没改过）：被占用时后端自动换一个空号
    vmid_auto: bool = False
    storage: str                    # 系统盘落点（需要 images 内容）
    image: str = ""                 # 已有镜像 volid
    url: str = ""                   # 镜像下载地址
    image_storage: str = ""         # 下载镜像的目标存储（需要 import 内容，缺省同 storage）
    disk_size: int = Field(default=20, ge=1, le=4096)
    cores: int = Field(default=1, ge=1, le=128)
    memory: int = Field(default=2048, ge=512)
    ostype: str = "l26"
    cpu_type: str = "host"
    balloon: Optional[int] = Field(default=None, ge=0)
    bridge: str = "vmbr0"
    ci_user: str = ""
    ssh_keys: str = ""
    tags: str = ""
    description: str = ""
    delete_image: bool = Field(default=False, alias="deleteImage")


class FeaturedTemplateIn(BaseModel):
    """快速部署默认镜像的一条记录。

    身份（connection_id + node + vmid）与镜像键（key）都收：前者用于失效判断，
    后者用于把同一镜像在别的节点 / 连接上的副本归到同一张。字段上限只是输入
    校验，不表达「最多几张」——显示张数由前端按屏幕宽度决定。
    """

    connection_id: str = Field(default="", max_length=256)
    node: str = Field(default="", max_length=256)
    # qemu 用 vmid；lxc（vztmpl 文件）没有 VMID，用 volid。
    vmid: int = Field(default=0, ge=0)
    volid: str = Field(default="", max_length=256)
    name: str = Field(default="", max_length=255)
    rootfs_gb: Optional[int] = Field(default=None, ge=0)
    size: Optional[int] = Field(default=None, ge=0)
    key: str = Field(default="", max_length=256)


class FeaturedTemplatesIn(BaseModel):
    templates: List[FeaturedTemplateIn] = Field(default_factory=list, max_length=200)


class TemplateVisibilityIn(BaseModel):
    """一条模板上下线记录。

    身份与 featured 同口径：模板机用 ``vmid``，容器系统模板文件用 ``volid``。
    ``shared`` 为真时后端把 ``node`` 清空，让共享存储上的同一份文件只登记一次。
    ``hidden=False`` 表示上线（删除记录），不是写一行 hidden=0。
    """

    guest_type: Literal["qemu", "lxc"] = "qemu"
    connection_id: str = Field(default="", max_length=64)
    node: str = Field(default="", max_length=64)
    vmid: int = Field(default=0, ge=0)
    volid: str = Field(default="", max_length=255)
    name: str = Field(default="", max_length=255)
    ostype: str = Field(default="", max_length=64)
    shared: bool = False
    hidden: bool = True


class TemplateVisibilityUpdate(BaseModel):
    templates: List[TemplateVisibilityIn] = Field(default_factory=list, max_length=500)
    reason: str = Field(default="", max_length=255)


class TemplateFromVm(BaseModel):
    node: str
    vmid: int
    shutdown: bool = True
    shutdown_timeout: int = 120


class TemplateClone(BaseModel):
    source_node: str
    source_vmid: int
    target_node: Optional[str] = None
    newid: Optional[int] = None
    name: str
    # 模板克隆默认链接克隆（依赖模板磁盘，模板删除后克隆体不可用）
    full: bool = False
    storage: Optional[str] = None
    memory: Optional[int] = None
    cores: Optional[int] = None
    # 内存气球的最低保留量（MiB）：模板/来源机器自带的值会绑死克隆体，这里可覆盖
    balloon: Optional[int] = None
    ci_user: Optional[str] = None
    ci_password: Optional[str] = None
    ssh_keys: Optional[str] = None
    ip_config: Optional[str] = None      # e.g. "ip=dhcp" or "ip=10.0.0.5/24,gw=10.0.0.1"
    nameserver: Optional[str] = None
    description: Optional[str] = None
    start: bool = True


# -------------------------------------------------------------------- ssh
class SshPolicyIn(BaseModel):
    """SSH 异常登录策略（面板级，管理员维护）。"""

    enabled: bool = True
    window_hours: int = Field(default=24, ge=1, le=168)
    max_failures: int = Field(default=20, ge=1, le=10000)
    alert_unknown_ip: bool = True
    cooldown_minutes: int = Field(default=60, ge=1, le=1440)
    # 告警接收人（留空 = 第一个管理员）
    notify_user: str = ""
    # fail2ban 里要操作的 jail
    jail: str = ""
    # 不参与统计的来源（跳板机、监控探针等），逗号分隔
    ignore_ips: str = ""


class SshHostOwnerIn(BaseModel):
    """指派受管主机的归属。``username`` 留空 = 收回（收回后仅管理员可见）。"""

    username: str = ""
    # 变更理由 / 工单号：只写进审计。主机改派会连带改变四套安全数据的可见范围，
    # 「为什么交给这个人」比客户机改派更值得留痕。
    reason: Optional[str] = None


class SshHostIn(BaseModel):
    """一台受管主机（远程节点的 SSH 凭据）。

    ``secret`` 留空表示沿用旧值：口令与私钥一样是密钥，接口永远不回传明文。
    """

    id: Optional[str] = None
    name: str = ""
    host: str = ""
    port: int = Field(default=22, ge=1, le=65535)
    username: str = ""
    auth_type: str = Field(default="key", pattern="^(key|password)$")
    secret: str = ""
    use_sudo: bool = False
    log_source: str = Field(default="auto", pattern="^(auto|journalctl|secure|auth.log)$")
    enabled: bool = True
    known_host: str = ""
    # 这台主机对应集群里的哪台虚拟机（可选）。面板下发的机器会自动带上这三项；
    # 手工添加的主机没有它，于是「这台受管主机到底是哪台机器」只能靠地址猜 ——
    # 而地址会变、也可能撞车（同一台机器换 IP、或两台机器地址写反）。
    # 填上之后，虚拟机详情页的「问 AI」就能精确定位到这台主机。
    # 清空 = 解绑（传空字符串 / null 即可）。面板下发的主机不接受这里改，
    # 见 app/sshremote.py 的 save_host。
    node: str = ""
    vmid: Optional[int] = Field(default=None, ge=1)
    conn_id: str = ""


class SshJailPolicyIn(BaseModel):
    """自定义 fail2ban 封禁策略：写面板托管的 jail 片段并 reload。"""

    jail: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_.-]+$",
        description="fail2ban jail 名（会拼进远端路径与配置段名）",
    )
    maxretry: int = Field(default=5, ge=1, le=100)
    findtime: int = Field(default=600, ge=60, le=86400, description="统计窗口（秒）")
    bantime: int = Field(default=3600, ge=60, le=31536000, description="封禁时长（秒）")


class SshTargetIn(BaseModel):
    """对某个 jail 里的某个 IP 做操作。"""

    # jail / ip 的字符白名单在业务层校验（sshguard.JAIL_NAME_RE / IP_RE），
    # 那里同时覆盖本机与远端两条路径，且返回 400 带字段名。
    jail: str = Field(min_length=1, max_length=32)
    ip: str = Field(min_length=3, max_length=45)


class SshKnownIpIn(BaseModel):
    """把 IP 标记为已知（消掉「陌生 IP 登录」告警）。"""

    ip: str = Field(min_length=3, max_length=45)
    note: str = ""


# ---------------------------------------------------------------- 安全基线
class BaselineFixIn(BaseModel):
    """一键加固单个检查项。``host_id`` 为 ``local``（面板所在主机）或受管主机 id。"""

    key: str = Field(min_length=1, max_length=64)
    host_id: str = Field(default="local", max_length=64)


class BaselineFixAllIn(BaseModel):
    """批量加固：``keys`` 为空表示自动挑出所有可修复的失败项。"""

    keys: List[str] = Field(default_factory=list)
    host_id: str = Field(default="local", max_length=64)


# ---------------------------------------------------------------- 应急隔离
class QuarantineIn(BaseModel):
    """一键隔离一台可疑虚拟机。默认「先取证快照，再断网，再优雅关机」。"""

    # 取证快照：必须在处置之前拍，否则机器一关，现场就没了
    snapshot: bool = True
    cut_network: bool = True
    # none = 只断网不关机；shutdown = 优雅关机；stop = 强制关机（可能丢数据）
    power_action: str = Field(default="shutdown", pattern="^(none|shutdown|stop)$")
    # 给 VM 打上保护标记，防止慌乱中把证据机误删
    protect: bool = True
    note: str = Field(default="", max_length=500)


class QuarantineReleaseIn(BaseModel):
    """解除隔离。"""

    restore_network: bool = True
    unprotect: bool = True
    power_on: bool = False
    note: str = Field(default="", max_length=500)


# ---------------------------------------------------------------- PBS
class PbsConnectionIn(BaseModel):
    """一条 PBS 只读连接。

    ``token_secret`` 留空表示**沿用已保存的密钥**：列表接口从不回显密钥，
    编辑已有连接时用户不重填也不该把凭据清空。
    """

    id: str = ""
    # 名称 / 区域与 PVE 连接（ConnectionConfigIn）同义：name 用于区分多台 PBS，
    # region 只是界面分组标签，不参与连接逻辑；老记录没有 region 键时按空串兜底
    name: str = ""
    region: str = ""
    host: str
    port: int = Field(default=8007, ge=1, le=65535)
    # PBS 的 token id 形如 user@realm!tokenname
    token_id: str
    token_secret: str = ""
    # 留空则跟随环境默认（生产默认校验证书）
    verify_ssl: Optional[bool] = None
    # 钉扎用的证书 / CA PEM；PBS 自签时填它比“关掉校验”安全
    ca_cert: str = ""
    # 多节点 PBS 时指定读哪一台；留空取 /nodes 的第一台
    node: str = ""
    #: 暂停接入：面板不再采集这台 PBS（不读仓库容量 / 任务 / 磁盘），
    #: 也不再计入在线率与告警。恢复后下一轮采集自动重连。
    #: 用 ``Optional`` 而不是 ``bool = False``：不传时沿用已保存的值，否则一次
    #: 无关的连接编辑就会把暂停状态清掉（与 PVE 连接早先踩过的坑同一个）。
    paused: Optional[bool] = None


class PbsConfigIn(BaseModel):
    """整体保存 PBS 连接列表（列表为空 = 关闭直连）。"""

    connections: List[PbsConnectionIn] = Field(default_factory=list)


class PbsConnectionTestIn(PbsConnectionIn):
    """连通性测试：只需能拼出一次 /version 请求。"""


# ---------------------------------------------------------------- 备份防护
class BackupProtectIn(BaseModel):
    """把一个备份卷登记为「受保护」（面板层禁止删除 + 定期核对告警）。"""

    node: str = Field(min_length=1, max_length=128)
    storage: str = Field(min_length=1, max_length=128)
    volid: str = Field(min_length=1, max_length=255)
    vmid: Optional[int] = None
    note: str = Field(default="", max_length=255)


# ------------------------------------------------------------ 端口 / 进程巡检
class PortDispositionIn(BaseModel):
    """一条人工处置：确认 / 忽略 / 加白。

    ``detail`` 只是给处置记录留一个「当时处置的是什么」的说明快照
    （名称、命令行等），加白时还用它生成白名单条目。
    """

    host_id: str = Field(default="local", max_length=64)
    # 指纹：端口是 "port:8080"，进程是 "proc:bash|/usr/bin/bash|rebound_shell_i"
    fingerprint: str = Field(min_length=1, max_length=300)
    # ack = 确认；ignore = 忽略（有时效）；whitelist = 加白（永久，写进策略）
    action: str = Field(default="ack", max_length=16)
    note: str = Field(default="", max_length=200)
    # 仅 ignore 生效：多少天后重新提示（留空用默认 7 天）
    ttl_days: Optional[int] = Field(default=None, ge=1, le=365)
    detail: Dict[str, Any] = Field(default_factory=dict)


class PortPolicyIn(BaseModel):
    """端口巡检策略：预期端口进程白名单是压掉误报的主要手段。"""

    enabled: bool = True
    alert_open_ports: bool = True
    alert_suspicious: bool = True
    cooldown_minutes: int = Field(default=60, ge=1, le=1440)
    # 告警接收人（留空 = 第一个管理员）
    notify_user: str = Field(default="", max_length=64)
    # 预期对外开放的端口：可写 "22" / "0.0.0.0:80" / "*:443"
    expected_ports: List[str] = Field(default_factory=list)
    # 进程白名单（正则，匹配命令行即忽略）
    process_whitelist: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------- frp 穿透规则
#: 规则名：frpc 用它区分代理，只允许字母 / 数字 / 下划线 / 短横线（与前端一致）。
_FRP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


#: 仅登记规则允许的代理类型（frps 上实际存在的类型；接管规则支持 tcp / http / https）。
_FRP_PROXY_TYPE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
#: frps 代理名：比规则名略宽松，可带点号；用于仅登记时与监控里的代理名对齐。
_FRP_SOURCE_PROXY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _parse_domain_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("自定义域名必须是域名数组")
    out: List[str] = []
    seen: set = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        try:
            domain = frpguard.parse_domain(text)
        except frpguard.PolicyError as exc:
            raise ValueError(exc.message) from exc
        if domain not in seen:
            seen.add(domain)
            out.append(domain)
    if len(out) > 20:
        raise ValueError("自定义域名最多 20 个")
    return out


def _parse_subdomain(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return frpguard.parse_subdomain(text)
    except frpguard.PolicyError as exc:
        raise ValueError(exc.message) from exc


class _FrpRuleTarget(BaseModel):
    """穿透规则里与「暴露什么」有关的字段。

    **接管模式（默认）全部必填、没有默认值** —— 这正是修复的问题之一：原先接口
    收的是裸 dict，一个 ``{}`` 会被 :func:`app.frp.normalise_rule` 填成
    ``127.0.0.1:80 -> 10000`` 并直接落库，等于「什么都不填」也能开一条隧道。
    现在缺字段直接 422。

    接管模式支持 TCP / HTTP / HTTPS：TCP 填 ``remote_port``；HTTP / HTTPS 改用
    ``subdomain`` 或 ``custom_domains``（二选一，不占公网端口）。

    ``mode = "record"`` 是「仅登记」：面板不改 frpc 配置、也不接管这个代理，
    所以内网目标与公网端口都可以留空（留空即 0 / 空串），代理类型也不限于
    tcp —— frps 上原本是什么类型就记什么类型。校验放在 model_validator 里按
    模式区分，避免给仅登记强加接管模式的目标白名单 / 端口区间限制。
    """

    mode: Optional[Literal["takeover", "record"]] = Field(
        default="takeover",
        description="takeover = 面板 frpc 接管；record = 仅登记，不由面板 frpc 接管",
    )
    name: str = Field(..., min_length=1, max_length=64, description="规则名（同用户 / 服务端内唯一）")
    type: str = Field(
        default="tcp",
        max_length=16,
        description="代理类型；接管模式支持 tcp / http / https，仅登记记录实际类型",
    )
    local_ip: str = Field(default="", description="要暴露的内网服务 IP（仅登记模式可留空）")
    local_port: Optional[int] = Field(
        default=None,
        description="要暴露的内网服务端口（接管模式必填；仅登记模式可留空）",
    )
    remote_port: Optional[int] = Field(
        default=None,
        description="公网端口（TCP 接管模式必填并由 frpguard 判定；HTTP(S) 与仅登记可留空）",
    )
    custom_domains: Optional[List[str]] = Field(
        default=None,
        max_length=20,
        description="HTTP(S) 自定义域名列表（仅管理员可用于接管；与 subdomain 互斥）",
    )
    subdomain: Optional[str] = Field(
        default=None,
        max_length=128,
        description="HTTP(S) 子域名（单个 DNS 标签，拼在服务端 subdomain_host 前）",
    )
    source_proxy: Optional[str] = Field(
        default=None,
        max_length=128,
        description="仅登记：frps 上实际显示的代理名；留空时按「归属用户_规则名」匹配",
    )
    server_id: Optional[str] = Field(
        default=None,
        max_length=40,
        description="归属的 frps 服务端；不传时落到第一台（兼容旧调用方）",
    )

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        text = (v or "").strip()
        if not text:
            raise ValueError("请填写规则名称")
        if not _FRP_NAME_RE.match(text):
            raise ValueError("规则名只能以字母或数字开头，且只含字母、数字、下划线、短横线（最多 64 位）")
        return text

    @field_validator("source_proxy")
    @classmethod
    def _source_proxy(cls, v: Optional[str]) -> Optional[str]:
        text = str(v or "").strip()
        if not text:
            return None
        if not _FRP_SOURCE_PROXY_RE.match(text):
            raise ValueError("代理名称只能含字母、数字、下划线、短横线与点号（最多 128 位）")
        return text

    def _normalise_optional_address(self) -> None:
        text = str(self.local_ip or "").strip()
        if text:
            try:
                self.local_ip = str(frpguard.parse_ip(text))
            except frpguard.PolicyError as exc:
                raise ValueError(exc.message) from exc
        else:
            self.local_ip = ""

    @model_validator(mode="after")
    def _validate_by_mode(self) -> "_FrpRuleTarget":
        # 记住请求里真正显式传了的字段：下面的归一化赋值会改动模型字段，
        # 路由层要靠这个集合区分「没传，沿用原值」与「显式传空，清空」。
        provided = set(self.model_fields_set)

        # mode 缺省只可能出现在修改请求里（路由会按原规则模式决定怎么校验），
        # 这里只做语法规整，避免把仅登记规则的一次改名误判成接管模式。
        if self.mode is None:
            if "type" in provided:
                self.type = str(self.type or "tcp").strip().lower()[:16] or "tcp"
            self._normalise_optional_address()
            self.custom_domains = _parse_domain_list(self.custom_domains)
            self.subdomain = _parse_subdomain(self.subdomain) or None
            self.__pydantic_fields_set__ = provided
            return self

        if self.mode == "record":
            proxy_type = str(self.type or "tcp").strip().lower() or "tcp"
            if not _FRP_PROXY_TYPE_RE.match(proxy_type):
                raise ValueError("代理类型不合法（例如 tcp / http / https）")
            self.type = proxy_type
            # 仅登记不接管、也不验证白名单；只做地址语法层面的规整（允许留空）
            self._normalise_optional_address()
            if self.local_port is not None and not (0 <= int(self.local_port) <= 65535):
                raise ValueError("本地端口范围 1–65535，或留空")
            if self.remote_port is not None and not (0 <= int(self.remote_port) <= 65535):
                raise ValueError("公网端口范围 1–65535，或留空")
            # 保留已观测到的域名信息（不占域名、不校验权限；两者可同时存在）
            self.custom_domains = _parse_domain_list(self.custom_domains)
            self.subdomain = _parse_subdomain(self.subdomain) or None
            self.__pydantic_fields_set__ = provided
            return self

        proxy_type = str(self.type or "tcp").strip().lower() or "tcp"
        if proxy_type not in ("tcp", "http", "https"):
            raise ValueError("面板 frpc 接管只支持 TCP / HTTP / HTTPS 代理；其他类型请选择「仅登记」")
        self.type = proxy_type
        self.source_proxy = None
        if not str(self.local_ip or "").strip():
            raise ValueError("请填写目标 IP")
        try:
            addr = frpguard.parse_ip(self.local_ip)
        except frpguard.PolicyError as exc:
            raise ValueError(exc.message) from exc
        if addr.is_unspecified:
            raise ValueError("目标 IP 不能是未指定地址（0.0.0.0 / ::）")
        self.local_ip = str(addr)
        if self.local_port is None:
            raise ValueError("请填写本地端口")
        try:
            local_port = int(self.local_port)
        except (TypeError, ValueError) as exc:
            raise ValueError("本地端口必须是 1–65535 之间的数字") from exc
        if not 1 <= local_port <= 65535:
            raise ValueError("本地端口必须是 1–65535 之间的数字")
        self.local_port = local_port

        if proxy_type == "tcp":
            if self.remote_port is None:
                raise ValueError("请填写公网端口")
            try:
                remote_port = int(self.remote_port)
            except (TypeError, ValueError) as exc:
                raise ValueError("公网端口必须是 1–65535 之间的数字") from exc
            if not 1 <= remote_port <= 65535:
                raise ValueError("公网端口必须是 1–65535 之间的数字")
            self.remote_port = remote_port
            if _parse_domain_list(self.custom_domains) or _parse_subdomain(self.subdomain):
                raise ValueError("TCP 代理不使用域名：请清空自定义域名与子域名")
            self.custom_domains = []
            self.subdomain = None
            self.__pydantic_fields_set__ = provided
            return self

        # HTTP / HTTPS：不占公网端口，域名二选一
        self.remote_port = None
        self.custom_domains = _parse_domain_list(self.custom_domains)
        self.subdomain = _parse_subdomain(self.subdomain) or None
        if self.custom_domains and self.subdomain:
            raise ValueError("子域名与自定义域名只能二选一")
        if not self.custom_domains and not self.subdomain:
            raise ValueError("请填写子域名或自定义域名")
        self.__pydantic_fields_set__ = provided
        return self


class FrpRuleIn(_FrpRuleTarget):
    """新建规则。``username`` 仅管理员可用来代建。"""

    username: Optional[str] = Field(default=None, max_length=64)


class FrpRuleUpdateIn(_FrpRuleTarget):
    """修改规则：与新建同样校验；仅登记规则可以只传需要改的字段（名称 / 归属等）。"""

    # 修改时允许不传 mode：缺省沿用规则原值（见路由 update_rule），
    # 而不是把一条仅登记规则悄悄切回接管模式。
    mode: Optional[Literal["takeover", "record"]] = Field(
        default=None,
        description="不传时沿用原值；takeover = 面板接管，record = 仅登记",
    )


class FrpRuleEnabledIn(BaseModel):
    """暂停 / 恢复一条穿透规则。

    只改 ``enabled`` 一个字段，因此不复用全字段必填的 ``FrpRuleUpdateIn``：
    暂停不需要重新校验目标地址与端口（那些字段没有变），也不该因为目标机器
    今天解析不到、或端口区间被管理员收紧而失败。
    """

    enabled: bool


class FrpRuleBatchDeleteIn(BaseModel):
    """批量删除穿透规则：一次提交多条规则 id。"""

    ids: List[str] = Field(..., min_length=1, max_length=500)


class FrpGrantIn(BaseModel):
    """管理员给某个用户单独放行的目标（单个 IP 或网段）。"""

    username: str = Field(..., min_length=1, max_length=64, description="被授权的用户名")
    value: str = Field(..., min_length=1, max_length=64, description="IP 或网段（CIDR）")


class FrpPanelSubnetIn(BaseModel):
    """开关「阻止把穿透目标指向面板后端所在网段」（见 /api/frp/policy）。"""

    enabled: bool


class FrpAutoEnrollIn(BaseModel):
    """零输入新增 frps 服务端时的可选项。

    ``install_frps`` 打开后，面板给的那条命令会多带 ``--install-frps``：脚本先
    去 GitHub 查 frps 最新版本，未安装就安装、已安装就升级，然后再装监控网关。
    默认关闭 —— 只装网关、不动主机上已有的 frps。
    """

    install_frps: bool = False


class FrpPortRangeIn(BaseModel):
    """管理员设定的公网端口区间（见 /api/frp/policy/port-range）。

    只做「是不是端口」这一层校验，起止顺序与黑名单覆盖率由
    :func:`app.frpguard.normalise_port_range` 判定 —— 那里能给出中文原因。
    """

    remote_port_min: int = Field(..., ge=frpguard.PORT_LIMIT_MIN, le=frpguard.PORT_LIMIT_MAX)
    remote_port_max: int = Field(..., ge=frpguard.PORT_LIMIT_MIN, le=frpguard.PORT_LIMIT_MAX)


# -------------------------------------------------------------------- tasks
class TaskRef(BaseModel):
    task: str


# -------------------------------------------------------------------- misc
class HealthOut(BaseModel):
    status: str
    # 诊断字段是否可信：匿名请求只答 status，此时 pve_* 一律缺省，不能据此
    # 断言「PVE 连不上」（见 routers/config.py 的两档设计）。
    authenticated: bool = False
    pve_connected: Optional[bool] = None
    pve_configured: Optional[bool] = None
    pve_paused: Optional[bool] = None
    version: Optional[str] = None
    pve_version: Optional[str] = None
    node_count: int = 0
    error: Optional[str] = None


JsonDict = Dict[str, Any]
MaybeInt = Union[int, str, None]
