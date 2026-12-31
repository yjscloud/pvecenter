/* ==========================================================================
   pvecenter — API 调用函数（按模块组织）
   路径严格对齐后端契约
   ========================================================================== */

import {
  CSRF_HEADER,
  del,
  get,
  getWithTotal,
  http,
  post,
  put,
  readCsrfToken,
  scoped,
  upload,
} from './client';
import type { AxiosResponse } from 'axios';
import type {
  AiCapabilities,
  AiChatStreamEvent,
  AiConfig,
  AiConversation,
  AiConversationDetail,
  AiInspectResponse,
  AiModelsResponse,
  AiMyProviders,
  AiPlaybook,
  AiSessionDetail,
  AiSessionPage,
  AiUsageStats,
  AiTargetsResponse,
  AiTerminalPreflight,
  RemediationAction,
  RemediationPreview,
  RemediationResult,
  AiStreamEvent,
  AssignOwnerResult,
  AuditEntry,
  AuditQuery,
  CaptchaChallenge,
  BackupCreateRequest,
  BackupItem,
  BackupOwnerDriftReport,
  BackupStats,
  BackupJob,
  BackupJobInput,
  BackupRestoreRequest,
  ClusterHaStatus,
  ClusterResource,
  ClusterStatus,
  ConnectionConfig,
  ConnectionConfigInput,
  ConnectionProfile,
  ConnectionStatus,
  FleetStatus,
  PermissionGroup,
  RoleOut,
  MyTenant,
  TenantOut,
  TenantQuotaReport,
  TenantSettings,
  TenantUsage,
  UsageReport,
  BulkQuotaResult,
  QuotaRequestOut,
  TenantStatus,
  TenantVisibility,
  UserGroupMember,
  UserGroupOut,
  GroupQuotaReport,
  UserAccountStatus,
  UserOut,
  ConnectionRepairResult,
  ConnectionTestResult,
  RegisterCodeIssued,
  RegisterCodeRow,
  DiagnosticsResult,
  LoginCaptchaMode,
  VmDefaults,
  SecurityPosture,
  VmQuotaInfo,
  ResourceSpec,
  SpecPlanConfig,
  SpecTier,
  GuestSpecInfo,
  SpecChangeRequest,
  SpecChangeResult,
  VmMetaEntry,
  VmMetaListResult,
  ExportJob,
  ImportMetadata,
  ReinstallJob,
  ReinstallNetwork,
  ReinstallTemplate,
  VmReinstallBody,
  ImportSource,
  ImportStorage,
  ImportWarning,
  FrpEffective,
  FrpGatewayCommand,
  FrpGatewayAutoEnrollment,
  FrpGatewayDetail,
  FrpGatewayEnrollment,
  FrpGatewayHistory,
  FrpGatewayMonitors,
  FrpGrantList,
  FrpPolicy,
  FrpRule,
  FrpRuleInput,
  FrpRuleList,
  FrpRulePatch,
  FrpServer,
  FrpStatus,
  HealthStatus,
  IpPool,
  IpPoolStatus,
  AlertEmailConfig,
  AlertTemplate,
  AlertTemplateLibraryEntry,
  AlertSeverityRouting,
  AllowlistInput,
  AllowlistState,
  MaintenanceState,
  ApiTokenCreated,
  ApiTokenList,
  AuthSession,
  PrefsPayload,
  SchedulerJob,
  SchedulerOverview,
  FirewallApplyResult,
  FirewallGroup,
  FirewallIpset,
  FirewallOptions,
  FirewallRefs,
  FirewallRule,
  FirewallRuleInput,
  FirewallScope,
  FirewallTemplate,
  Fail2banStatus,
  FleetOverview,
  HostAuditCursor,
  HostAuditHost,
  HostLoginsResult,
  HostSudoResult,
  VmAuditResult,
  BaselineFixAllResult,
  BaselineFixResult,
  BaselineFleetReport,
  BaselineHost,
  BaselineHostSummary,
  BaselineFleetTotals,
  InspectionStreamEvent,
  InspectionTrend,
  BaselineReport,
  BatchCreateRequest,
  BatchCreateResponse,
  BulkRequest,
  BulkResponse,
  PortDisposition,
  PortDispositionItem,
  PortFleetTotals,
  PortHostSummary,
  PortOverview,
  PortPolicy,
  PortReport,
  ProtectedBackupList,
  ProtectedVerifyResult,
  QuarantineRecord,
  QuarantineResult,
  QuarantineStatus,
  SshHost,
  SshHostTestResult,
  SshFailureRow,
  SshKnownIp,
  SshLogSource,
  SshCheckResult,
  SshLoginRow,
  SshOverview,
  SshPolicy,
  SshSummary,
  LoginRequest,
  LoginResponse,
  TwoFactorSetup,
  TwoFactorStatus,
  MailConfig,
  MailConfigInput,
  UpdateApplyResult,
  UpdateStatus,
  InviteLink,
  InviteLinkInput,
  InviteOverview,
  InvitePreview,
  MyPermissions,
  NetworkInterface,
  NetworkInterfaceInput,
  NodeInfo,
  NodeScopeEntry,
  PasswordChangeInput,
  ForgotPasswordInput,
  ForgotPasswordResult,
  ProfileUpdateInput,
  RegisterAvailability,
  RegisterEmailCodeInput,
  RegisterEmailCodeResult,
  RegisterInput,
  RegisterMode,
  RegistrationCode,
  RegistrationCodeInput,
  RegistrationModeInfo,
  RegistrationOverview,
  ResetPasswordInput,
  ResetTokenCheck,
  NodeStatus,
  DiskHealth,
  DiskSmart,
  FaqItem,
  Paginated,
  SiteInfo,
  UiPrefs,
  RrdPoint,
  ZfsPool,
  RrdTimeframe,
  Snapshot,
  SnapshotBulkDeleteItem,
  SnapshotBulkRestoreItem,
  SnapshotCapability,
  SnapshotCreateRequest,
  Storage,
  StorageContent,
  PbsConfigItem,
  PbsOverview,
  PbsStorageSummary,
  PbsTestResult,
  TaskDetail,
  TaskInfo,
  UserInfo,
  VmCloneRequest,
  VmConfig,
  VmCreateRequest,
  VmCreateResponse,
  VmAddDiskRequest,
  VmAddNetworkRequest,
  VmDetail,
  LxcTemplateItem,
  LxcDetail,
  LxcCreateRequest,
  LxcCreateResponse,
  LxcCreateNetwork,
  LxcCreateMount,
  LxcConfigUpdate,
  LxcCloneRequest,
  LxcResizeRequest,
  LxcMoveRequest,
  LxcMigrateRequest,
  VmDiskUsage,
  VmHardwareResult,
  MyQuotaReport,
  QuotaOverviewReport,
  QuotaDelta,
  QuotaLimits,
  QuotaTemplateOut,
  RoleQuotaReport,
  UserQuotaReport,
  GuestListQuery,
  GuestOperation,
  GuestPasswordMethods,
  GuestPasswordRequest,
  GuestPasswordResult,
  VmMigrateRequest,
  VmMoveRequest,
  VmResizeRequest,
  VmSummary,
  VncProxyResponse,
  ConsoleFileUpload,
  CloudInitConfig,
  TemplateItem,
  FeaturedTemplate,
  FeaturedTemplateKind,
  FeaturedTemplates,
  CtSystemTemplate,
  TemplateVisibilityEntry,
  TemplateVisibilityResponse,
  CloudImageItem,
  TemplateFromImageRequest,
  TemplateAutoBuildRequest,
  TemplateBuildJob,
  TemplateBuildResult,
  TemplateCloneRequest,
  TemplateCloneResult,
  CapacityForecast,
  DashboardSummary,
  DashboardTop,
  IsoItem,
  AplInfoItem,
  CtCatalogItem,
  StorageDownloadRequest,
  StorageDownloadResult,
  AlertRecord,
  AlertRule,
  AlertsOverview,
  BotCommand,
  BotConfig,
  AcmeCertConfig,
  CertBulkResult,
  CertDetail,
  CertInventoryItem,
  CertInventoryStats,
  CertProviderInfo,
  CertSite,
  CertTemplate,
  CertDeployLog,
  CertFlowRun,
  CertFlowRunDetail,
  CertRunStreamEvent,
  CertOptions,
  CertWorkflow,
  CertWorkflowImportResult,
  CertWorkflowNode,
  CertWorkflowNodeSpec,
  CertWorkflowRun,
  CertWorkflowRunAction,
  CertWorkflowRunInput,
  CertWorkflowRunList,
  CertWorkflowRunStatus,
  CertWorkflowSummary,
  CertWorkflowTemplate,
  CertWorkflowValidation,
  RemoteCertificate,
  TencentCertConfig,
  LocalHostState,
  PanelKeyState,
  NotificationListResult,
  SearchResult,
} from './types';

/** 统一的任务返回 */
interface TaskResponse {
  task: string;
}

/* ---------------------------------------------------------------------------
   认证
   --------------------------------------------------------------------------- */

export const authApi = {
  login: (body: LoginRequest) => post<LoginResponse>('/auth/login', body),
  /** 登录页验证码（公开接口）：required=false 时前端隐藏输入框 */
  captcha: () => get<CaptchaChallenge>('/auth/captcha'),
  /** 自助注册是否开放（公开接口）：关闭时登录页隐藏入口、注册页显示关闭提示 */
  registerAvailability: () =>
    get<RegisterAvailability>('/auth/register-availability'),
  /**
   * 当前注册方式（公开接口）：off / invite / code / open。
   * 登录页据此决定是否展示入口，注册页据此决定渲染哪个凭证输入框。
   */
  registrationMode: () =>
    get<RegistrationModeInfo>('/auth/registration-mode'),
  /**
   * 自助注册（公开接口）：默认进入待审批队列；免审批的邀请链接 / 注册码会
   * 直接返回 `status: "active"`。成功页必须读这个字段，不能只按邀请预览推断。
   */
  register: (body: RegisterInput) =>
    post<{ ok: boolean; status: string; message: string }>('/auth/register', body),
  /**
   * 自助注册第 1 步（公开接口）：把一次性验证码发到填写的邮箱。
   *
   * 单独一步是刻意的：发信要有自己的限频与冷却，和「提交注册」绑在一起会变成
   * 一个可被脚本无限触发的发信接口。返回值里带有效期 / 可错次数 / 冷却秒数，
   * 前端直接拿去显示与倒计时，不在前端重算一份配置。
   */
  sendRegisterEmailCode: (body: RegisterEmailCodeInput) =>
    post<RegisterEmailCodeResult>('/auth/register/email-code', body),
  /**
   * 邀请链接预览（公开）：注册页打开 ``?invite=`` 时先问一句「还能不能用、
   * 给什么角色、要不要审批」。链接无效时也是 200 + ``valid: false``。
   */
  invitePreview: (token: string) =>
    get<InvitePreview>(`/auth/invite/${encodeURIComponent(token)}`),
  /**
   * 自助重置第 1 步（公开接口）：给账号邮箱发一次性链接。
   * 无论账号是否存在都返回同一句话，防止被用来枚举账号。
   */
  forgotPassword: (body: ForgotPasswordInput) =>
    post<ForgotPasswordResult>('/auth/forgot-password', body),
  /** 校验重置链接是否还有效（不消耗令牌） */
  checkResetToken: (token: string) =>
    post<ResetTokenCheck>('/auth/reset-password/check', { token }),
  /** 自助重置第 2 步：凭令牌设置新密码，令牌一次性（含人机校验） */
  resetPassword: (body: ResetPasswordInput) =>
    post<{ ok: boolean; username: string; message: string }>(
      '/auth/reset-password',
      body,
    ),
  /**
   * 登录第二步：mfa_token + 动态码（或一次性恢复码）。
   *
   * `trust_device` 勾上时，验证通过后后端会登记一台信任设备并下发 cookie，
   * 之后 7 天内在同一台浏览器上只需口令即可登录。是否真的签发还取决于面板开关
   * （第一步返回的 `trust_device_available`）。
   */
  loginMfa: (body: { mfa_token: string; code: string; trust_device?: boolean }) =>
    post<LoginResponse>('/auth/login/2fa', body),
  /**
   * 用 HttpOnly 里的 refresh cookie 换新 access token。
   *
   * 正常情况下由 axios 拦截器在 401 时自动调用，前端不需要手动调它。
   */
  refresh: () => post<LoginResponse>('/auth/refresh'),
  logout: () => post<{ ok: boolean }>('/auth/logout'),
  /** 退出所有设备（撤销全部会话 + 会话版本 +1） */
  logoutAll: () =>
    post<{ message: string; sessions_revoked: number; token_version: number }>(
      '/auth/logout-all',
    ),
  me: () => get<UserInfo>('/auth/me'),
  /**
   * 当前账号所属租户的摘要（个人中心「租户信息」）。
   *
   * 单独一条而不是复用 `/tenants`：普通账号没有 `tenant.view`，租户列表对
   * 他们一律 403，但「我在哪个租户里」是每个人自己的事实。
   */
  myTenant: () => get<MyTenant>('/auth/tenant'),
  /** 修改自己的个人信息（邮箱） */
  updateProfile: (body: ProfileUpdateInput) => put<UserInfo>('/auth/me', body),
  /**
   * 敏感操作前的二次确认：重输密码（开了两步验证还要动态码或恢复码）。
   *
   * 前端一般不用直接调它 —— axios 拦截器收到 403 + ``X-Step-Up: required``
   * 时会自动弹框、调用本接口、再重放原请求。
   */
  stepUp: (password: string, totpCode?: string) =>
    post<{ ok: boolean; expires_in: number; message: string }>('/auth/step-up', {
      password,
      totp_code: totpCode ?? '',
    }),
  /**
   * 修改自己的密码（需提供当前密码；开了两步验证还要动态码）。
   * 改完其它设备全部下线，本次响应会把新的 Cookie 直接换发下来。
   */
  changePassword: (body: PasswordChangeInput) =>
    post<{
      ok: boolean;
      message: string;
      other_sessions_revoked?: number;
    }>('/auth/password', body),
  /** 自己的角色与生效权限（普通用户也能调用） */
  myPermissions: () => get<MyPermissions>('/auth/my-permissions'),

  /* ---- 已登录设备（服务端会话）---- */
  sessions: () =>
    get<{ sessions: AuthSession[]; limit: number }>('/auth/sessions'),
  /** 把某一台设备踢下线（只允许操作自己的会话） */
  revokeSession: (id: string) =>
    del<{ ok: boolean; message: string }>(`/auth/sessions/${id}`),

  /* ---- 两步验证（TOTP）---- */
  twoFactorStatus: () => get<TwoFactorStatus>('/auth/2fa'),
  /** 生成新种子（还没启用）：返回二维码与种子，扫完要用动态码确认。要当前口令 */
  setupTwoFactor: (password: string) =>
    post<TwoFactorSetup>('/auth/2fa/setup', { password }),
  /** 用一次动态码确认绑定，返回一次性恢复码（只显示这一次）。同样要当前口令 */
  enableTwoFactor: (code: string, password: string) =>
    post<{ ok: boolean; recovery_codes: string[]; message: string }>(
      '/auth/2fa/enable',
      { code, password },
    ),
  /** 关闭两步验证（口令 + 动态码双确认） */
  disableTwoFactor: (password: string, code: string) =>
    post<{ ok: boolean; message: string }>('/auth/2fa/disable', {
      password,
      code,
    }),
};

/* ---------------------------------------------------------------------------
   健康检查
   --------------------------------------------------------------------------- */

export const healthApi = {
  /** 面板自身的健康探测（后端是否可达 PVE） */
  check: () => get<HealthStatus>('/health'),

  /* ---- 硬件健康：磁盘 SMART / ZFS 池 / Ceph，属于「事前」信号 ---- */

  /** 磁盘健康总览：一次请求拿回该节点全部磁盘的 health 与 wearout */
  disks: (node: string, connectionId?: string) =>
    get<DiskHealth[]>(`/nodes/${node}/disks/health`, scoped(connectionId)),
  /** 单块磁盘的 SMART 详情，点开才请求（ATA 给结构化属性，NVMe 给原文） */
  diskSmart: (node: string, disk: string, connectionId?: string) =>
    get<DiskSmart>(`/nodes/${node}/disks/smart`, {
      params: { disk },
      ...scoped(connectionId),
    }),
  /** ZFS 池；没有池的节点返回空数组 */
  zfs: (node: string, connectionId?: string) =>
    get<ZfsPool[]>(`/nodes/${node}/disks/zfs`, scoped(connectionId)),
  /** Ceph 集群状态；未部署时返回 { installed: false } */
  ceph: () =>
    get<{
      installed: boolean;
      clusters: Array<Record<string, unknown>>;
    }>('/cluster/ceph/status'),
};

/* ---------------------------------------------------------------------------
   连接配置
   --------------------------------------------------------------------------- */

export const configApi = {
  getConnection: () => get<ConnectionConfig>('/config/connection'),
  updateConnection: (body: ConnectionConfigInput) =>
    put<ConnectionConfig | { ok: boolean }>('/config/connection', body),
  /**
   * 测试连接（不落库）。传 connectionId：``token_secret`` 留空时后端复用
   * **这条连接**已存的密钥 —— 不传就会回落到「兜底连接」，编辑第二条连接时
   * 拿第一条的 secret 去测，结果报「Proxmox 拒绝了该凭据」，而凭据其实是好的。
   */
  testConnection: (
    body: Omit<ConnectionConfigInput, 'node_default'>,
    connectionId?: string,
  ) => post<ConnectionTestResult>('/config/connection/test', body, scoped(connectionId)),
  /**
   * 环境自检：探测**指定连接**的凭据有效权限，并解释各项限制。
   *
   * 必须带上 connectionId：后端未指定连接时只探「兜底连接」（通常是保存的
   * 第一条），于是给新加的节点点自检、报告里却是另一台主机的地址 —— 正是
   * 「新增 172.16.149.42，自检返回 https://172.16.149.3:8006」的成因。
   */
  diagnostics: (connectionId?: string) =>
    get<DiagnosticsResult>('/config/diagnostics', scoped(connectionId)),
  /**
   * 面板级创建默认值（默认 DNS + 默认克隆方式），创建向导向所有用户预填。
   *
   * **读走 `/runtime`**：这份读数每个登录用户都要，所以它与 `/config/*`（整组
   * settings.manage）分家 —— 见 `app/routeguard.py`。写仍在 `/config`。
   */
  getVmDefaults: () => get<VmDefaults>('/runtime/vm-defaults'),
  /** 整份保存（与 IP 池同一契约）：漏传的字段会被写回默认值，所以要传全 */
  saveVmDefaults: (body: VmDefaults) => put<VmDefaults>('/config/vm-defaults', body),
  /**
   * 资源规格（预设规格）与档位。管理员在设置页维护、下单页读取：
   * **读走 `/runtime/specs`**（只要求登录，下单的人得能挑），
   * 保存是整份覆盖（与 IP 池同一契约），需要 settings.manage，
   * 不合法的规格条目会被后端逐条丢弃、档位结构不合法则整份拒绝，
   * 返回值才是真正落库的那份。
   */
  getSpecs: () => get<SpecPlanConfig>('/runtime/specs'),
  saveSpecs: (body: { specs: ResourceSpec[]; tiers: SpecTier[] }) =>
    put<SpecPlanConfig>('/config/specs', body),
  /**
   * 内置的一组常用规格（只读）。`getSpecs` 给的是「当前生效的配置」——老部署里早已
   * 存了自己的那套，内置表就读不到了；设置页的「添加常用规格」用它兜住这批部署。
   */
  getSpecPresets: () => get<{ specs: ResourceSpec[] }>('/runtime/specs/presets'),
  /**
   * 登录页的验证方式：关闭 / 图形验证码 / 拖动滑块。
   * 读与写都要 settings.manage（读写同一档，见 `app/routeguard.py`），
   * 写入还要二次确认。
   */
  getLoginCaptcha: () => get<{ mode: LoginCaptchaMode }>('/config/login-captcha'),
  saveLoginCaptcha: (mode: LoginCaptchaMode) =>
    put<{ mode: LoginCaptchaMode }>('/config/login-captcha', { mode }),
  /**
   * 注册方式（关闭 / 邀请制 / 注册码制 / 自助）：四种互斥，改完**下一次注册
   * 请求就生效**。读写都要 settings.manage，写入还要二次确认，并落审计。
   */
  getRegistration: () => get<RegistrationOverview>('/config/registration'),
  saveRegistrationMode: (mode: RegisterMode) =>
    put<{ mode: RegisterMode; requires: '' | 'invite' | 'code' }>(
      '/config/registration/mode',
      { mode },
    ),
  /**
   * 自助注册的邮箱验证码开关：只改这一个字段。
   *
   * 关掉之后注册退回「只要人机校验」，邮箱不再被验证 —— 邮件服务没配好的部署
   * 可以这样用，但确认弹窗里要讲清这层代价。
   */
  saveRegistrationEmailCode: (enabled: boolean) =>
    put<{ email_code_enabled: boolean }>('/config/registration/email-code', {
      enabled,
    }),
  /** 签发邀请凭证 / 注册码：明文只在这个响应里出现一次 */
  createRegistrationCode: (payload: RegistrationCodeInput) =>
    post<RegistrationCode & { code: string; ttl_minutes: number }>(
      '/config/registration/codes',
      payload,
    ),
  revokeRegistrationCode: (id: string) =>
    post<{ id: string; revoked: boolean }>(
      `/config/registration/codes/${encodeURIComponent(id)}/revoke`,
    ),
  deleteRegistrationCode: (id: string) =>
    del<{ id: string; deleted: boolean }>(
      `/config/registration/codes/${encodeURIComponent(id)}`,
    ),
  /**
   * 邀请链接：链接 = 注册入口 + 角色 + 审批策略 + 次数上限。
   *
   * 与上面的「邀请凭证 / 注册码」并存：带 ``?invite=`` 的注册走链接这条路，
   * 不带链接的仍按注册方式处理。写操作都要 settings.manage + step-up。
   */
  getInvites: () => get<InviteOverview>('/config/invites'),
  createInvite: (payload: InviteLinkInput) =>
    post<InviteLink>('/config/invites', payload),
  revokeInvite: (id: string) =>
    post<{ id: string; revoked: boolean }>(
      `/config/invites/${encodeURIComponent(id)}/revoke`,
    ),
  deleteInvite: (id: string) =>
    del<{ id: string; deleted: boolean }>(
      `/config/invites/${encodeURIComponent(id)}`,
    ),
  /**
   * 会话有效期：访问令牌多少分钟过期、会话（refresh token）保留几天。
   *
   * 读与写都要 settings.manage：这份读数会告诉调用方「偷到的会话还能撑多久」，
   * 只有设置页用它。写入还要二次确认，改完**立即生效**，不需要重启面板
   * （后端有一份进程内缓存）。
   */
  getSessionPolicy: () =>
    get<{
      access_minutes: number;
      refresh_days: number;
      limits: {
        access_min: number;
        access_max: number;
        refresh_min: number;
        refresh_max: number;
      };
      defaults: { access_minutes: number; refresh_days: number };
    }>('/config/session'),
  saveSessionPolicy: (body: { access_minutes: number; refresh_days: number }) =>
    put<{ access_minutes: number; refresh_days: number }>('/config/session', body),
  /**
   * 面板界面开关（导航栏里被逐个关闭的入口）。
   * **读走 `/runtime/ui`**：控制台外壳在每个用户登录后立刻要用，所以那条只要求
   * 登录。写入仍在 `/config/ui`（settings.manage，不需要二次确认 —— 它不降低
   * 安全门槛，只改新版式）。
   *
   * 提交时两个字段都带上：后端对缺省字段的处理是「保持原值」，前端显式给全，
   * 免得两份状态各改一半。
   */
  getUiPrefs: () => get<UiPrefs>('/runtime/ui'),
  saveUiPrefs: (prefs: UiPrefs) => put<UiPrefs>('/config/ui', prefs),
  /**
   * 虚拟机下发总配额（**管理端**读数：全平台护栏与已用台数）。
   *
   * 读与写都要 settings.manage —— 这是集群规模信息。用户自己那份额度与用量走
   * `quotaApi.mine`（`GET /quota/me`），两者口径不同，别混用。
   * `quota` 传 null 表示「不限制」；传 0 表示普通用户完全不能下发。
   */
  getVmQuota: () => get<VmQuotaInfo>('/config/vm-quota'),
  saveVmQuota: (quota: number | null) =>
    put<VmQuotaInfo>('/config/vm-quota', { quota }),
  /** 容器下发额度：与虚拟机额度互相独立 */
  getLxcQuota: () => get<VmQuotaInfo>('/config/lxc-quota'),
  saveLxcQuota: (quota: number | null) =>
    put<VmQuotaInfo>('/config/lxc-quota', { quota }),
  /**
   * 面板全局地址：邮件（重置密码 / 审批结果）与飞书回调里拼链接用的对外域名。
   * 空串 = 未配置，后端回落到本次请求的 Host。
   * 读与写都要 settings.manage：它是「面板在外网叫什么」，只有设置页用得到。
   */
  getPanelUrl: () => get<{ url: string }>('/config/panel-url'),
  savePanelUrl: (url: string) => put<{ url: string }>('/config/panel-url', { url }),
  /**
   * 公网暴露加固现状（只读）：白名单 / 代理信任边界 / 管理员 2FA / 新 IP 告警。
   * 需要 settings.manage；配置本身来自环境变量，不能在界面上改。
   */
  getSecurityPosture: () => get<SecurityPosture>('/config/security-posture'),
};

/* ---------------------------------------------------------------------------
   站点信息（品牌名 / 副标题 / 版权）
   --------------------------------------------------------------------------- */

export const siteApi = {
  /** 公开接口：登录页与落地页在未登录状态下也要展示品牌名 */
  get: () => get<SiteInfo>('/config/site'),
  /** 保存站点信息，需要 settings.manage 权限；留空 = 恢复该项默认值 */
  save: (body: SiteInfo) => put<SiteInfo>('/config/site', body),
  /** 上传自定义 Logo（PNG / JPG / WebP / GIF / SVG / ICO，≤ 512 KB） */
  uploadLogo: (file: File) => {
    const form = new FormData();
    form.append('file', file);
    return upload<SiteInfo>('/config/site/logo', form);
  },
  /** 移除自定义 Logo，界面回落内置图标 */
  removeLogo: () => del<SiteInfo>('/config/site/logo'),
  /** 上传登录页背景图（PNG / JPG / WebP / GIF，≤ 4 MB） */
  uploadLoginBg: (file: File) => {
    const form = new FormData();
    form.append('file', file);
    return upload<SiteInfo>('/config/site/login-bg', form);
  },
  /** 移除登录页背景图，登录页回落内置插画 */
  removeLoginBg: () => del<SiteInfo>('/config/site/login-bg'),
};

/* ---------------------------------------------------------------------------
   常见问题（产品官网 FAQ 区块）
   --------------------------------------------------------------------------- */

export const faqApi = {
  /** 公开接口：产品官网在未登录状态下也要渲染 FAQ */
  get: () => get<FaqItem[]>('/config/faq'),
  /** 保存 FAQ，需要 settings.manage 权限；传空数组 = 关闭官网的 FAQ 区块 */
  save: (items: FaqItem[]) => put<FaqItem[]>('/config/faq', { items }),
  /** 恢复内置的默认问题 */
  reset: () => del<FaqItem[]>('/config/faq'),
};

/* ---------------------------------------------------------------------------
   邮件通知（SMTP）
   --------------------------------------------------------------------------- */

export const mailApi = {
  /**
   * 读配置：**要 settings.manage**（SMTP 主机 / 端口 / 发件账号 / 管理员收件人
   * 拼起来就是一张钓鱼情报图，不是「登录即可」的读数）。
   * 返回体不含 SMTP 密码，只有 password_set。
   */
  get: () => get<MailConfig>('/config/mail'),
  /** 保存配置，需要 settings.manage；password 留空 = 沿用旧值 */
  save: (body: MailConfigInput) => put<MailConfig>('/config/mail', body),
  /**
   * 发一封测试邮件。to 留空时发给「管理员收件人」。
   * `dryRun` 默认 true：后端只校验配置与收件人、不实际投递；确认要真发时传 false。
   */
  test: (to = '', dryRun = true) =>
    post<{ ok: boolean; detail: string; dry_run: boolean }>('/config/mail/test', {
      to,
      dry_run: dryRun,
    }),
};

/* ---------------------------------------------------------------------------
   集群
   --------------------------------------------------------------------------- */

export const clusterApi = {
  /**
   * 集群版本与仲裁。**只能读一台**（PVE 的 /cluster/status 是单集群接口）：
   * 跟着顶栏作用域走，作用域为「全部集群」时读兜底连接。要「全机队」的版本 /
   * 仲裁请用 :func:`fleetStatus`。
   */
  status: () => get<ClusterStatus>('/cluster/status'),
  /** 集群仲裁与 HA 运行状态（多节点集群掉仲裁意味着整群只读） */
  haStatus: () => get<ClusterHaStatus>('/cluster/ha-status'),
  /**
   * 所有 PVE 连接的合计状态。
   *
   * 「控制台状态」「设置 → 系统信息」这类全局位置要用它，而不是只能读一套
   * 连接的 `/health` —— 否则 4 套连接只显示 1 个节点。
   */
  fleetStatus: () => get<FleetStatus>('/cluster/fleet-status'),
  resources: () => get<ClusterResource[]>('/cluster/resources'),
  /**
   * connectionId 可选：指定在另一台 PVE 主机上取号（多主机创建时用）。
   * 形参为 unknown 是为了兼容 `queryFn: clusterApi.nextId` 这种直接引用 ——
   * react-query 会传入查询上下文对象，`scoped` 会安全忽略非字符串入参。
   */
  nextId: (connectionId?: unknown) =>
    get<{ vmid: number }>('/cluster/nextid', scoped(connectionId)),
  /* connectionId 可选：只查那一套集群的任务。同名节点在两套 PVE 上都存在时，
     只传 node 会把两边同名的任务混在一起。 */
  tasks: (params: { node?: string; limit?: number } = {}, connectionId?: unknown) =>
    get<TaskInfo[]>('/cluster/tasks', { params, ...scoped(connectionId) }),
};

/* ---------------------------------------------------------------------------
   节点
   --------------------------------------------------------------------------- */

export const nodesApi = {
  /**
   * connectionId 可选：指定在另一台 PVE 主机上读取节点列表。
   * 形参为 unknown 是为了兼容 `queryFn: nodesApi.list` 这种直接引用 ——
   * react-query 会传入查询上下文对象，`scoped` 会安全忽略非字符串入参。
   */
  list: (connectionId?: unknown) => get<NodeInfo[]>('/nodes', scoped(connectionId)),
  /**
   * **全部连接**合并后的节点清单，显式忽略顶栏「集群作用域」。
   *
   * 连接配置页逐条回答的是「这台主机接进来后到底看到了几个节点」：按作用域
   * 收窄时，另外几台会显示成「无节点」—— 那读起来是「连接坏了」，而不是
   * 「你现在只看一套集群」。所以这里发一个空的 ``X-PVE-Scope``：拦截器
   * 见状不再补上顶栏那份（见 api/scope.ts），后端按「未指定 = 合并全部」处理。
   */
  listAll: () => get<NodeInfo[]>('/nodes', { headers: { 'X-PVE-Scope': '' } }),
  status: (node: string, connectionId?: string) =>
    get<NodeStatus>(`/nodes/${node}/status`, scoped(connectionId)),
  rrddata: (node: string, timeframe: RrdTimeframe = 'hour', connectionId?: string) =>
    get<RrdPoint[]>(`/nodes/${node}/rrddata`, {
      params: { timeframe },
      ...scoped(connectionId),
    }),
  network: (node: string, connectionId?: string) =>
    get<NetworkInterface[]>(`/nodes/${node}/network`, scoped(connectionId)),
  createNetwork: (node: string, body: NetworkInterfaceInput, connectionId?: string) =>
    post<TaskResponse>(`/nodes/${node}/network`, body, scoped(connectionId)),
  updateNetwork: (
    node: string,
    iface: string,
    body: NetworkInterfaceInput,
    connectionId?: string,
  ) => put<TaskResponse>(`/nodes/${node}/network/${iface}`, body, scoped(connectionId)),
  deleteNetwork: (node: string, iface: string, connectionId?: string) =>
    del<TaskResponse>(`/nodes/${node}/network/${iface}`, scoped(connectionId)),
  reloadNetwork: (node: string, iface: string, connectionId?: string) =>
    post<TaskResponse>(
      `/nodes/${node}/network/${iface}/reload`,
      undefined,
      scoped(connectionId),
    ),
};

/* ---------------------------------------------------------------------------
   IP 地址池
   --------------------------------------------------------------------------- */

export const ipPoolsApi = {
  get: () => get<{ pools: IpPoolStatus[]; used: string[] }>('/ip-pools'),
  save: (pools: IpPool[]) => put<{ pools: IpPool[] }>('/ip-pools', pools),
};

/* ---------------------------------------------------------------------------
   节点备注（面板侧存储）
   --------------------------------------------------------------------------- */

export const nodeNotesApi = {
  get: () =>
    get<{
      notes: Record<string, string>;
      /** 这次读到的备注来自哪一层：租户覆盖行存在时是 tenant，否则回落 global */
      source: 'global' | 'tenant';
      /** 判定来源时用的租户 id（无租户归属为 null） */
      tenant_id: string | null;
    }>('/node-notes'),
  save: (notes: Record<string, string>, scope: 'global' | 'tenant' = 'global') =>
    put<{
      notes: Record<string, string>;
      scope: 'global' | 'tenant';
      tenant_id: string | null;
    }>('/node-notes', notes, { params: { scope } }),
};

/* ---------------------------------------------------------------------------
   节点可见性（哪些用户 / 角色能看到哪些节点）
   ---------------------------------------------------------------------------
   默认所有节点可见；把某个节点标成受限（subject_type='*' / allowed=false）
   之后，只有被显式授权的用户或角色还能看到它。判定与写操作校验都在后端
   （见 routers/node_scope.py、security.node_visibility）。
   --------------------------------------------------------------------------- */

export const nodeScopeApi = {
  list: () => get<{ items: NodeScopeEntry[] }>('/node-scope'),
  save: (body: {
    connection_id?: string;
    node: string;
    subject_type?: '*' | 'role' | 'user' | 'tenant' | 'group';
    subject?: string;
    allowed?: boolean;
  }) => put<Omit<NodeScopeEntry, 'allowed'> & { allowed: boolean }>('/node-scope', body),
  remove: (params: {
    connection_id?: string;
    node: string;
    subject_type?: string;
    subject?: string;
  }) => del<{ removed: number }>('/node-scope', { params }),
};

/* ---------------------------------------------------------------------------
   虚拟机 / 容器的手动 IP（面板侧补充信息）
   ---------------------------------------------------------------------------
   只解决「平台拿不到 IP」的显示问题，不会回写 PVE 的网络配置。
   存法见后端 routers/vm_meta.py（settings KV）。
   --------------------------------------------------------------------------- */

export const vmMetaApi = {
  /** 当前用户可见的全部手动 IP（管理员拿全量，普通用户只有自己填的） */
  list: () => get<VmMetaListResult>('/vm-meta'),
  /** ip 传空串 = 清除该条记录，回落到平台自动识别 */
  save: (body: {
    node: string;
    vmid: number;
    connection_id?: string | null;
    /**
     * 客户机类型：后端据此决定用 `vm.config` 还是 `ct.config` 判权，以及按
     * `vm` / `ct` 查归属（容器的归属不记在虚拟机名下，传错会 404）。
     */
    type?: 'qemu' | 'lxc';
    ip: string;
    /**
     * 系统家族 key（如 `tencent`）。空串 = 清除标注、回到按来源模板/ostype 推断；
     * 不传 = 保留已有标注（只改 IP 的调用方不用管它）。
     */
    os?: string;
    /**
     * 手工关联的来源模板。`template_node` 三态：不传 = 保持原关联；
     * `''` = 解除关联；节点 + vmid = 关联到某张模板（name 只作存档展示）。
     */
    template_node?: string | null;
    template_vmid?: number | null;
    template_name?: string | null;
  }) => put<{ key: string; item: VmMetaEntry | null }>('/vm-meta', body),
};

/**
 * 手动 IP 的条目键。
 *
 * 必须与后端 `_entry_key` 完全一致：两台 PVE 上可以同时存在 node1/100，
 * 不带连接就会把两台不同的机器认成同一台。
 */
export function vmMetaKey(
  connectionId: string | null | undefined,
  node: string,
  vmid: number,
): string {
  return `${connectionId ?? ''}|${node}|${vmid}`;
}

/**
 * 取某台机器在面板侧的备注条目（手动 IP / 系统标识 / 关联的来源模板）。
 *
 * 条目键里带节点，而**节点是可变的那一段**：机器迁移之后条目还挂在旧节点下，
 * 按当前节点查就是空的 —— 界面表现为「系统标识、关联模板突然没了」。VMID 在
 * 一条连接（= 一个 PVE 集群）内唯一，所以精确键取不到时按「连接 + VMID」回落
 * （同一台机器万一留下两条，取最近保存的那条）。
 */
export function vmMetaEntryOf(
  items: Record<string, VmMetaEntry> | undefined,
  connectionId: string | null | undefined,
  node: string,
  vmid: number,
): VmMetaEntry | null {
  if (!items) return null;
  const exact = items[vmMetaKey(connectionId, node, vmid)];
  if (exact) return exact;
  const ident = `${connectionId ?? ''}|${vmid}`;
  let found: VmMetaEntry | null = null;
  for (const [key, entry] of Object.entries(items)) {
    const parts = key.split('|');
    if (parts.length !== 3 || `${parts[0]}|${parts[2]}` !== ident) continue;
    if (!found || (entry.at ?? 0) > (found.at ?? 0)) found = entry;
  }
  return found;
}



/* ---------------------------------------------------------------------------
   多 PVE 连接
   --------------------------------------------------------------------------- */

export const connectionsApi = {
  list: () => get<ConnectionProfile[]>('/connections'),
  /** 逐条探测已保存 PVE 的可达性（多台同时在线时提示哪台不可用） */
  status: () => get<ConnectionStatus[]>('/connections/status'),
  create: (body: ConnectionConfigInput & { name?: string }) =>
    post<ConnectionProfile>('/connections', body),
  update: (id: string, body: ConnectionConfigInput & { name?: string }) =>
    put<ConnectionProfile>(`/connections/${id}`, body),
  /**
   * 指定「集群级接口的兜底读取目标」。
   *
   * 多台 PVE 仍是**同级**的，没有哪台更「正式」—— 列表类接口（节点 / 虚拟机 /
   * 存储）默认合并全部连接，只有「一次只能读一台」的接口（健康探活、
   * `/cluster/status` 的版本与仲裁）才回落到它。后端会自动维护它（第一条连接
   * 创建时置为它，删除时顺延），管理员可在「设置 → 系统信息」这一处更换 ——
   * 节点页不再放这个开关，免得看起来像「有一台是主集群」。
   */
  activate: (id: string) => post<{ active: string }>(`/connections/${id}/activate`),
  remove: (id: string) => del<{ deleted: string; remaining: number }>(`/connections/${id}`),
  /** 一键修复：给该连接的 API Token 授予 PVEAdmin（需已保存 PVE 账号密码） */
  repair: (id: string) =>
    post<ConnectionRepairResult>(`/connections/${id}/repair-permissions`),
  /**
   * 暂停 / 恢复某条连接的接入。
   *
   * 单独一个接口、只改这一个字段：整份 `update` 会覆盖所有字段，两个人同时
   * 编辑时开关容易被对方那份旧数据带回旧值。
   */
  pause: (id: string, paused: boolean) =>
    post<ConnectionProfile>(`/connections/${encodeURIComponent(id)}/pause`, {
      paused,
    }),
  /**
   * 一键接入：签发一次性注册码（需 settings.manage + step-up）。
   *
   * 存在的理由：新建连接那条路径要求 step-up，而 step-up 对 API Token 一律 403，
   * PVE 节点上的无人值守脚本永远过不去。注册码把「管理员在浏览器里的一次授权」
   * 变成一张短期凭据，脚本用它只能建一条连接。
   */
  issueRegisterCode: (body: {
    region?: string;
    note?: string;
    ttl_minutes?: number;
    /** 可用次数：1 = 一次性；0 = 不限 */
    max_uses?: number;
  }) => post<RegisterCodeIssued>('/connections/register-codes', body),
  /** 最近的注册码（不含明文：库里也只有哈希，只回状态） */
  registerCodes: () => get<RegisterCodeRow[]>('/connections/register-codes'),
  revokeRegisterCode: (id: string) =>
    post<{ ok: boolean }>(
      `/connections/register-codes/${encodeURIComponent(id)}/revoke`,
    ),
  /**
   * 删除一条**已失效**的注册码（撤销 / 已用 / 过期）。
   *
   * 仍在有效期内的会被后端拒绝：从列表里删掉但链接还能用，等于让人以为处理过了。
   */
  deleteRegisterCode: (id: string) =>
    del<{ ok: boolean }>(`/connections/register-codes/${encodeURIComponent(id)}`),
};

/* ---------------------------------------------------------------------------
   存储
   --------------------------------------------------------------------------- */

export const storagesApi = {
  list: (node?: string, connectionId?: string) =>
    get<Storage[]>('/storages', {
      params: node ? { node } : {},
      ...scoped(connectionId),
    }),
  content: (
    params: {
      node: string;
      storage: string;
      content?: string;
    },
    connectionId?: string,
  ) => get<StorageContent[]>('/storages/content', { params, ...scoped(connectionId) }),
  /**
   * PBS 存储的备份概况（最近备份时间 / 归档数 / 控制台地址）。
   *
   * 只有存在 `type === 'pbs'` 的存储时才需要请求：它要为每个 PBS 存储额外扫
   * 一遍归档目录，不该在普通的存储页打开时无条件发生。
   */
  pbsSummary: (node?: string, connectionId?: string) =>
    get<PbsStorageSummary[]>('/storages/pbs-summary', {
      params: node ? { node } : {},
      ...scoped(connectionId),
    }),
  deleteContent: (
    body: { node: string; storage: string; volid: string },
    connectionId?: string,
  ) =>
    del<TaskResponse & { deleted?: string }>('/storages/content', {
      params: body,
      ...scoped(connectionId),
    }),
  /** PVE 官方容器模板目录（GET /nodes/{node}/aplinfo，只含 lxc 条目） */
  aplinfo: (node: string, connectionId?: string) =>
    get<AplInfoItem[]>('/storages/aplinfo', {
      params: { node },
      ...scoped(connectionId),
    }),
  /**
   * 各发行版官方容器模板目录（Linux Containers 官方镜像索引，amd64）。
   * 与 aplinfo 不同，不是 PVE 打包的模板，而是各系统官方构建的根文件系统。
   */
  ctCatalog: (fresh = false) =>
    get<CtCatalogItem[]>('/storages/ct-catalog', {
      params: fresh ? { fresh: true } : {},
    }),
  /**
   * 让 PVE 自己把镜像从 URL 下载进存储（云镜像模板的第一步）。
   *
   * 返回的是任务 UPID —— 下载完成前文件不存在，调用方要等任务结束再刷新列表。
   *
   * ``connectionId`` 必须带上：节点名在每台 PVE 上都是**本地的**，不带连接时
   * 请求会落到「面板当前连接」，那台机器上没有这个节点名就回
   * ``hostname lookup 'node02' failed`` —— 看着像 PVE 的 DNS 坏了，其实是
   * 下载任务被发去打另一台 PVE 了。
   */
  downloadUrl: (body: StorageDownloadRequest, connectionId?: string) =>
    post<StorageDownloadResult>(
      '/storages/download-url',
      body,
      scoped(connectionId),
    ),
  /** 上传（后端可能未实现，调用方需容错）*/
  upload: (
    params: { node: string; storage: string; content: string },
    file: File,
    onProgress?: (percent: number) => void,
    /* 存储行本身带着 connection_id：目标节点就在那台 PVE 上，必须硬指定，
       否则上传会落到「当前连接」（节点名在别的集群里不存在） */
    connectionId?: string,
  ) => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('node', params.node);
    fd.append('storage', params.storage);
    fd.append('content', params.content);
    return upload<{ volid?: string; task?: string; filename?: string; renamed_to?: string }>(
      '/storages/upload',
      fd,
      onProgress,
      scoped(connectionId),
    );
  },
};

/* ---------------------------------------------------------------------------
   PBS（直连概览与只读凭据）
   --------------------------------------------------------------------------- */

export const pbsApi = {
  /**
   * 概览：`pve_storages` 回答「PVE 侧有没有对接 PBS」，`connections` 回答
   * 「有没有直连凭据」。两个字段合成三态，前端不要自己拼两个接口拼错。
   */
  overview: () => get<PbsOverview>('/pbs/overview'),
  /** 连接列表（密钥只回 token_secret_set，不回明文） */
  config: () => get<PbsConfigItem[]>('/pbs/config'),
  /** 整份保存：留空的 token_secret 表示沿用已保存的密钥 */
  saveConfig: (connections: PbsConfigItem[]) =>
    put<PbsConfigItem[]>('/pbs/config', { connections }),
  /**
   * 暂停 / 恢复某台 PBS 的接入。
   *
   * 单独一个接口、只改这一个字段：整份 `saveConfig` 会覆盖所有连接，两个人
   * 同时编辑时开关容易被对方那份旧数据带回旧值。
   */
  pauseConnection: (id: string, paused: boolean) =>
    post<PbsConfigItem[]>(`/pbs/config/${encodeURIComponent(id)}/pause`, {
      paused,
    }),
  /**
   * 连通性测试：`/version` 通过后再探一次仓库与任务能力。
   *
   * PBS 没有只读的 system 角色（Sys.Audit 只在 Admin 里），所以“能连上”不代表
   * “任务/磁盘看得到”。capabilities 让前端能提前说清楚缺什么。
   */
  test: (connection: Partial<PbsConfigItem>) =>
    post<PbsTestResult>('/pbs/config/test', connection),
  /** 一条 PBS 任务的日志（点任务行时查看）。多连接时必须带 connectionId */
  taskLog: (params: { upid: string; node?: string; connectionId?: string }) =>
    get<{ lines: string[] }>('/pbs/task-log', {
      params: {
        upid: params.upid,
        node: params.node,
        connection_id: params.connectionId,
      },
    }),
};

/* ---------------------------------------------------------------------------
   虚拟机
   --------------------------------------------------------------------------- */

/** 列表查询参数 -> query string；数组按逗号拼，空值一律不下发。 */
function guestQueryParams(opts?: GuestListQuery): Record<string, string | number | boolean> {
  if (!opts) return {};
  const out: Record<string, string | number | boolean> = {};
  if (opts.page) out.page = opts.page;
  if (opts.pageSize) out.page_size = opts.pageSize;
  if (opts.status) out.status = opts.status;
  if (opts.tag) out.tag = opts.tag;
  if (opts.q) out.q = opts.q;
  if (opts.owner) out.owner = opts.owner;
  if (opts.refs?.length) out.refs = opts.refs.join(',');
  if (opts.includeTemplates === false) out.include_templates = false;
  if (opts.sort) out.sort = opts.sort;
  if (opts.order) out.order = opts.order;
  if (opts.pins?.length) out.pins = opts.pins.join(',');
  return out;
}

export const vmsApi = {
  /**
   * 虚拟机列表。
   *
   * `type` 支持 `qemu`（默认，只返回虚拟机）、`lxc`、`all`（虚拟机 + 容器混排）。
   * 列表页用 `all`，返回里每行的 `type` 决定该调哪套接口、跳哪个详情页。
   */
  list: (
    node?: string,
    opts?: { withIp?: boolean; connectionId?: string; type?: 'qemu' | 'lxc' | 'all' },
  ) =>
    get<VmSummary[]>('/vms', {
      params: {
        ...(node ? { node } : {}),
        ...(opts?.withIp ? { with_ip: true } : {}),
        ...(opts?.type ? { type: opts.type } : {}),
      },
      ...scoped(opts?.connectionId),
    }),
  /**
   * 列表页专用：带 ``limit`` 与总条数。
   *
   * 千台以上的集群整份列表能到 1MB+，而列表页一次只渲染一页 20 行。这里先要
   * 前 N 条，同时拿回 ``X-Total-Count``，页面上显示「已加载 500 / 共 3120」，
   * 用户点「加载全部」再去掉 limit。
   */
  listPaged: (node?: string, opts?: GuestListQuery) =>
    getWithTotal<VmSummary[]>('/vms', {
      params: {
        ...(node ? { node } : {}),
        ...(opts?.withIp ? { with_ip: true } : {}),
        ...(opts?.type ? { type: opts.type } : {}),
        ...(opts?.limit ? { limit: opts.limit } : {}),
        ...guestQueryParams(opts),
      },
      ...scoped(opts?.connectionId),
    }),
  /**
   * 面板正在进行的虚拟机操作（创建中 / 启动中 / 关机中 / 重启中）。
   *
   * 列表页用它给已有行挂操作徽标，并给还没出现在 PVE 列表里的创建操作
   * 生成占位行。只包含面板自己发起的操作。
   */
  operations: (connectionId?: string) =>
    get<{ items: GuestOperation[] }>('/vms/operations', scoped(connectionId)),
  create: (body: VmCreateRequest, connectionId?: string, options?: { timeout?: number }) =>
    post<VmCreateResponse>('/vms', body, {
      ...scoped(connectionId),
      /* 模板创建会等镜像导入 + 扩容 + 转模板完成（几十 GB 镜像可能十几分钟）；
         默认 60 秒会在中途超时，看起来像建好了却没转成模板。 */
      ...(options?.timeout ? { timeout: options.timeout } : {}),
    }),
  /** 一次下发多台（逐台结果；每台的 task 由前端继续轮询） */
  createBatch: (
    body: BatchCreateRequest<VmCreateRequest>,
    connectionId?: string,
  ) =>
    post<BatchCreateResponse>('/vms/batch', body, scoped(connectionId)),
  /** 下发配额读数：还能建几台（创建向导用它把数量摆在明面上） */
  quota: () => get<VmQuotaInfo>('/vms/quota'),
  /**
   * 批量操作：一次对多台机器执行同一动作，逐台回报结果。
   * HTTP 200 只表示请求合法，成败看 `results[]` 每一项的 `ok`。
   */
  bulk: (body: BulkRequest) => post<BulkResponse>('/vms/bulk', body),
  detail: (node: string, vmid: number) =>
    get<VmDetail>(`/vms/${node}/${vmid}`),
  delete: (node: string, vmid: number, purge = true, connectionId?: unknown) =>
    del<TaskResponse>(`/vms/${node}/${vmid}`, {
      params: { purge },
      ...scoped(connectionId),
    }),

  /* 电源操作 */
  start: (node: string, vmid: number, timeout?: number) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/start`, { timeout }),
  stop: (node: string, vmid: number) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/stop`),
  shutdown: (node: string, vmid: number, timeout?: number, forceStop?: boolean) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/shutdown`, {
      timeout,
      forceStop,
    }),
  reboot: (node: string, vmid: number) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/reboot`),
  suspend: (node: string, vmid: number) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/suspend`),
  resume: (node: string, vmid: number) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/status/resume`),

  /* 配置 */
  clone: (node: string, vmid: number, body: VmCloneRequest) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/clone`, body),
  /* connectionId 可选：多主机场景下模板 / 机器所在连接可能与默认连接不同，
     改配置必须打到它实际所在的那条连接上（与 delete 同口径） */
  updateConfig: (
    node: string,
    vmid: number,
    body: Partial<VmConfig>,
    connectionId?: string,
  ) => put<TaskResponse>(`/vms/${node}/${vmid}/config`, body, scoped(connectionId)),
  toTemplate: (node: string, vmid: number, connectionId?: unknown) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/template`, undefined, scoped(connectionId)),
  resize: (node: string, vmid: number, body: VmResizeRequest) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/resize`, body),
  /** 规格变更弹窗的现状读数（核数 / 内存 / 系统盘 / 命中的预设规格） */
  getSpec: (node: string, vmid: number) =>
    get<GuestSpecInfo>(`/vms/${node}/${vmid}/spec`),
  /** 改规格：预设规格或自定义值，核数 / 内存 / 系统盘一次提交 */
  changeSpec: (node: string, vmid: number, body: SpecChangeRequest) =>
    post<SpecChangeResult>(`/vms/${node}/${vmid}/spec`, body),
  /** 新增一块磁盘；槽位与 format= 都由后端按存储类型决定 */
  addDisk: (node: string, vmid: number, body: VmAddDiskRequest) =>
    post<VmHardwareResult>(`/vms/${node}/${vmid}/hardware/disk`, body),
  /** 新增一张网卡 */
  addNetwork: (node: string, vmid: number, body: VmAddNetworkRequest) =>
    post<VmHardwareResult>(`/vms/${node}/${vmid}/hardware/network`, body),
  /** 卸掉一件硬件（磁盘 / 网卡 / 光驱）。只删配置项，卷数据留在存储池 */
  removeHardware: (node: string, vmid: number, key: string) =>
    del<{ task: string; key: string }>(`/vms/${node}/${vmid}/hardware/${key}`),
  /**
   * 读取客户机内文件系统的真实用量。
   *
   * 后端会经 Guest Agent 在客户机里执行 df，所以是**按需调用**，不要放进
   * 轮询 —— 每调一次就会在客户机里起一个进程。
   */
  diskUsage: (node: string, vmid: number) =>
    post<VmDiskUsage>(`/vms/${node}/${vmid}/disk-usage`),
  move: (node: string, vmid: number, body: VmMoveRequest) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/move`, body),
  ipconfig: (node: string, vmid: number, body: Partial<CloudInitConfig>) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/ipconfig`, body),
  migrate: (node: string, vmid: number, body: VmMigrateRequest) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/migrate`, body),

  /**
   * 重置客户机内某个用户的口令。
   *
   * 后端按顺序试：Guest Agent（即时生效）→ cloud-init（会重启）。
   * 先读 `passwordMethods` 看这台机器现在能走哪条，别硬猜 —— 关机、没装
   * agent、没挂 cloud-init 盘的机器情况各不相同。
   */
  passwordMethods: (node: string, vmid: number, connectionId?: unknown) =>
    get<GuestPasswordMethods>(
      `/vms/${node}/${vmid}/password-methods`,
      scoped(connectionId),
    ),
  resetPassword: (
    node: string,
    vmid: number,
    body: GuestPasswordRequest,
    connectionId?: unknown,
  ) =>
    post<GuestPasswordResult>(
      `/vms/${node}/${vmid}/password`,
      body,
      scoped(connectionId),
    ),

  /* 归属指派（管理员：把存量虚拟机交给某个用户） */
  getOwner: (node: string, vmid: number, connectionId?: string) =>
    get<{ node: string; vmid: number; owner: string | null; steward: string | null }>(
      `/vms/${node}/${vmid}/owner`,
      {
        ...scoped(connectionId),
        params: connectionId ? { connection_id: connectionId } : {},
      },
    ),
  assignOwner: (
    node: string,
    vmid: number,
    username: string | null,
    connectionId?: string,
    /** 客户机类型：容器必须传 'lxc'，否则归属会落进 vm 桶，额度同时算两组 */
    guestType?: string,
    /** 变更理由 / 工单号：只进审计，不参与任何判定 */
    reason?: string,
    /**
     * 写哪个角色：``owner``（默认）改归属，``steward`` 只设运维代管。
     * 代管人不参与归属判定，也拿不到转移归属的资格（后端会拒）。
     */
    role?: 'owner' | 'steward',
    /** 代管人用户名；``role=steward`` 时生效，空串 = 撤销代管 */
    steward?: string | null,
  ) =>
    put<AssignOwnerResult>(
      `/vms/${node}/${vmid}/owner`,
      {
        username,
        connection_id: connectionId || null,
        guest_type: guestType ?? null,
        reason: reason || null,
        role: role ?? null,
        steward: role === 'steward' ? (steward ?? null) : null,
      },
      /* 归属读写都在「已知在哪条连接上」的场景里发生：把连接一并声明出去，
         后端就不用再按节点 / VMID 推断（那一步要么查归属表、要么逐台 PVE
         探测，批量指派时每台都要付一次代价）。 */
      scoped(connectionId),
    ),

  /* 快照 */
  /**
   * 全站快照汇总（一次请求）：服务端并发扫各客户机 + 60 秒缓存 + 变更即作废。
   * 快照页用它替代「前端逐台发 G 个请求」。
   */
  allSnapshots: (opts?: { fresh?: boolean; limit?: number }) =>
    get<Snapshot[]>('/snapshots', {
      params: {
        ...(opts?.fresh ? { fresh: true } : {}),
        ...(opts?.limit ? { limit: opts.limit } : {}),
      },
    }),
  snapshots: (node: string, vmid: number) =>
    get<Snapshot[]>(`/vms/${node}/${vmid}/snapshot`),
  /**
   * 批量删除快照（全局快照页）：一次请求逐条受理，返回逐条结果。
   *
   * 不循环调单条删除：归属与快照级隔离只能在服务端判，N 次往返还容易撞上
   * 每 IP 每分钟 300 次的限流，中途失败也说不清到底删掉了几条。
   */
  bulkDeleteSnapshots: (items: SnapshotBulkDeleteItem[]) =>
    post<BulkResponse>('/snapshots/bulk-delete', { items }),
  /**
   * 批量还原快照：每台机器回到**各自**指定的那一份快照。
   *
   * 与 `vmsApi.bulk({action:'snapshot_restore'})` 的区别是那边全批共用一个
   * 快照名；这里逐条带 name，因为每台机器的快照链是独立的。同样一次请求逐条
   * 受理、逐条回报 —— 快照级隔离只在服务端判，循环发 N 个单条请求既容易撞限流，
   * 中途失败也说不清动了几台。
   */
  bulkRestoreSnapshots: (items: SnapshotBulkRestoreItem[]) =>
    post<BulkResponse>('/snapshots/bulk-restore', { items }),
  createSnapshot: (node: string, vmid: number, body: SnapshotCreateRequest) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/snapshot`, body),
  rollbackSnapshot: (node: string, vmid: number, name: string) =>
    post<TaskResponse>(`/vms/${node}/${vmid}/snapshot/${name}/rollback`),
  deleteSnapshot: (node: string, vmid: number, name: string) =>
    del<TaskResponse>(`/vms/${node}/${vmid}/snapshot/${name}`),

  /* 监控 */
  rrddata: (node: string, vmid: number, timeframe: RrdTimeframe = 'hour') =>
    get<RrdPoint[]>(`/vms/${node}/${vmid}/rrddata`, { params: { timeframe } }),

  /* Guest Agent */
  agentNetwork: (node: string, vmid: number) =>
    get<unknown>(`/vms/${node}/${vmid}/agent/network`),

  /* 控制台代理：VNC（图形）与 termproxy（串口终端）各一条 */
  vncProxy: (node: string, vmid: number) =>
    post<VncProxyResponse>(`/vms/${node}/${vmid}/console/vncproxy`),

  /**
   * 串口终端票据（xterm.js 用）。
   *
   * 后端固定请求 ``serial=serial0``：虚拟机的 serial0 才是 termproxy 认的那个
   * 设备，没加串口的机器这里会拿到 PVE 的 400/500，前端据此提示「先加串口」。
   */
  xtermProxy: (node: string, vmid: number) =>
    post<VncProxyResponse>(`/vms/${node}/${vmid}/console/xtermproxy`),

  /**
   * 在客户机内把 serial0 交给 getty，让终端出现登录提示。
   *
   * 终端的画面来自客户机的串口输出：客户机里没有进程在 ttyS0 上等待输入时，
   * 面板只能显示 PVE 那句 starting serial terminal。这条路走 Guest Agent，
   * 因此要求客户机已安装并运行 qemu-guest-agent（非 systemd / Windows 会报错）。
   */
  enableSerialLogin: (node: string, vmid: number) =>
    post<{ ok: boolean; output: string }>(
      `/vms/${node}/${vmid}/console/serial-login`,
    ),

  /* 待生效配置 */
  pending: (node: string, vmid: number) =>
    get<Array<{ key: string; value?: string; pending?: string; delete?: number }>>(
      `/vms/${node}/${vmid}/pending`,
    ),
};

/* ---------------------------------------------------------------------------
   LXC 容器

   容器的 PVE 端点与虚拟机是两套（/lxc/{vmid}/... 而不是 /qemu/{vmid}/...），
   所以这里独立成一组；归属与权限仍在后端与 vms 共用。
   --------------------------------------------------------------------------- */

export const lxcApi = {
  list: (node?: string, opts?: { withIp?: boolean; connectionId?: string }) =>
    get<VmSummary[]>('/lxc', {
      params: {
        ...(node ? { node } : {}),
        ...(opts?.withIp ? { with_ip: true } : {}),
      },
      ...scoped(opts?.connectionId),
    }),
  /**
   * 列表页专用：带 ``limit`` 与总条数（语义同 ``vmsApi.listPaged``）。
   */
  listPaged: (node?: string, opts?: GuestListQuery) =>
    getWithTotal<VmSummary[]>('/lxc', {
      params: {
        ...(node ? { node } : {}),
        ...(opts?.withIp ? { with_ip: true } : {}),
        ...(opts?.limit ? { limit: opts.limit } : {}),
        ...guestQueryParams(opts),
      },
      ...scoped(opts?.connectionId),
    }),

  /** 容器下发额度的读数（与虚拟机的 /vms/quota 是两份独立额度） */
  quota: () => get<VmQuotaInfo>('/lxc/quota'),

  /** 节点上可用的容器模板（vztmpl），供创建向导选择 */
  templates: (
    node: string,
    connectionId?: string,
    includeHidden = false,
  ) =>
    get<LxcTemplateItem[]>('/lxc/templates', {
      params: { node, ...(includeHidden ? { include_hidden: true } : {}) },
      ...scoped(connectionId),
    }),

  create: (body: LxcCreateRequest, connectionId?: string) =>
    post<LxcCreateResponse>('/lxc', body, scoped(connectionId)),
  /** 一次下发多台容器（逐台结果；每台的 task 由前端继续轮询） */
  createBatch: (
    body: BatchCreateRequest<LxcCreateRequest>,
    connectionId?: string,
  ) =>
    post<BatchCreateResponse>('/lxc/batch', body, scoped(connectionId)),

  detail: (node: string, vmid: number) => get<LxcDetail>(`/lxc/${node}/${vmid}`),

  delete: (
    node: string,
    vmid: number,
    purge = true,
    force = false,
    connectionId?: string,
  ) =>
    del<TaskResponse>(`/lxc/${node}/${vmid}`, {
      params: { purge, force },
      ...scoped(connectionId),
    }),

  /* 电源操作（容器没有 hibernate） */
  start: (node: string, vmid: number) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/start`),
  stop: (node: string, vmid: number) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/stop`),
  shutdown: (node: string, vmid: number, timeout?: number, forceStop?: boolean) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/shutdown`, {
      timeout,
      forceStop,
    }),
  reboot: (node: string, vmid: number) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/reboot`),
  suspend: (node: string, vmid: number) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/suspend`),
  resume: (node: string, vmid: number) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/status/resume`),

  /* 配置 */
  /* connectionId 可选：与 vmsApi.updateConfig 同口径，见那段注释 */
  updateConfig: (
    node: string,
    vmid: number,
    body: LxcConfigUpdate,
    connectionId?: string,
  ) => put<TaskResponse>(`/lxc/${node}/${vmid}/config`, body, scoped(connectionId)),
  clone: (
    node: string,
    vmid: number,
    body: LxcCloneRequest,
    connectionId?: string,
  ) => post<TaskResponse>(`/lxc/${node}/${vmid}/clone`, body, scoped(connectionId)),

  /** 容器转模板（PVE 的 `pct template`；要求容器已关机） */
  toTemplate: (node: string, vmid: number, connectionId?: string) =>
    post<TaskResponse>(
      `/lxc/${node}/${vmid}/template`,
      undefined,
      scoped(connectionId),
    ),
  migrate: (node: string, vmid: number, body: LxcMigrateRequest) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/migrate`, body),
  /** 扩容 rootfs / mpN。容器只支持增容 */
  resize: (node: string, vmid: number, body: LxcResizeRequest) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/resize`, body),
  /** 规格变更弹窗的现状读数（核数 / 内存 / rootfs / 命中的预设规格） */
  getSpec: (node: string, vmid: number) =>
    get<GuestSpecInfo>(`/lxc/${node}/${vmid}/spec`),
  /** 改规格：预设规格或自定义值。容器核数 / 内存在线生效 */
  changeSpec: (node: string, vmid: number, body: SpecChangeRequest) =>
    post<SpecChangeResult>(`/lxc/${node}/${vmid}/spec`, body),
  /** 把 rootfs / mpN 迁到别的存储 */
  moveVolume: (node: string, vmid: number, body: LxcMoveRequest) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/move`, body),

  /**
   * 重置容器内某个用户的口令。
   *
   * 容器没有 Guest Agent，PVE 的 API 里也没有「在容器里执行命令」的端点，
   * 所以后端只有一条通道：借「SSH → 受管主机」的凭据在宿主机上执行
   * `pct exec <vmid> -- chpasswd`。没配受管主机时 `passwordMethods` 会说明。
   */
  passwordMethods: (node: string, vmid: number, connectionId?: unknown) =>
    get<GuestPasswordMethods>(
      `/lxc/${node}/${vmid}/password-methods`,
      scoped(connectionId),
    ),
  resetPassword: (
    node: string,
    vmid: number,
    body: GuestPasswordRequest,
    connectionId?: unknown,
  ) =>
    post<GuestPasswordResult>(
      `/lxc/${node}/${vmid}/password`,
      body,
      scoped(connectionId),
    ),

  /* 硬件增删：网卡（netN）与挂载点（mpN） */
  addNetwork: (node: string, vmid: number, body: LxcCreateNetwork) =>
    post<VmHardwareResult>(`/lxc/${node}/${vmid}/hardware/network`, body),
  addMount: (node: string, vmid: number, body: LxcCreateMount) =>
    post<VmHardwareResult>(`/lxc/${node}/${vmid}/hardware/mount`, body),
  removeHardware: (node: string, vmid: number, key: string) =>
    del<{ task: string; key: string }>(`/lxc/${node}/${vmid}/hardware/${key}`),

  /* 快照（没有 vmstate） */
  snapshots: (node: string, vmid: number) =>
    get<Snapshot[]>(`/lxc/${node}/${vmid}/snapshot`),
  /**
   * 快照存储能力：容器的盘落在什么存储上、支不支持快照、当前环境里哪些存储可用。
   * 在打开「快照」页签时问一次，用来把「创建快照」置灰并给出替代方案 ——
   * 别等用户填完对话框再吃一句 PVE 的英文插件错误。
   */
  snapshotCapability: (node: string, vmid: number) =>
    get<SnapshotCapability>(`/lxc/${node}/${vmid}/snapshot-capability`),
  createSnapshot: (node: string, vmid: number, body: SnapshotCreateRequest) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/snapshot`, body),
  rollbackSnapshot: (node: string, vmid: number, name: string) =>
    post<TaskResponse>(`/lxc/${node}/${vmid}/snapshot/${name}/rollback`),
  deleteSnapshot: (node: string, vmid: number, name: string) =>
    del<TaskResponse>(`/lxc/${node}/${vmid}/snapshot/${name}`),

  /* 监控 */
  rrddata: (node: string, vmid: number, timeframe: RrdTimeframe = 'hour') =>
    get<RrdPoint[]>(`/lxc/${node}/${vmid}/rrddata`, { params: { timeframe } }),

  /* 待生效配置 */
  pending: (node: string, vmid: number) =>
    get<Array<{ key: string; value?: string; pending?: string; delete?: number }>>(
      `/lxc/${node}/${vmid}/pending`,
    ),

  /* 控制台代理：VNC（图形）与 termproxy（容器 tty，xterm.js） */
  vncProxy: (node: string, vmid: number) =>
    post<VncProxyResponse>(`/lxc/${node}/${vmid}/console/vncproxy`),

  /** 容器的终端票据（容器本身就是 tty，不需要额外串口） */
  xtermProxy: (node: string, vmid: number) =>
    post<VncProxyResponse>(`/lxc/${node}/${vmid}/console/xtermproxy`),

  /* 归属指派（管理员） */
  getOwner: (node: string, vmid: number, connectionId?: string) =>
    get<{ node: string; vmid: number; owner: string | null; steward: string | null }>(
      `/lxc/${node}/${vmid}/owner`,
      {
        ...scoped(connectionId),
        params: connectionId ? { connection_id: connectionId } : {},
      },
    ),
  assignOwner: (
    node: string,
    vmid: number,
    username: string | null,
    connectionId?: string,
    reason?: string,
    role?: 'owner' | 'steward',
    steward?: string | null,
  ) =>
    put<AssignOwnerResult>(
      `/lxc/${node}/${vmid}/owner`,
      {
        username,
        connection_id: connectionId || null,
        reason: reason || null,
        role: role ?? null,
        steward: role === 'steward' ? (steward ?? null) : null,
      },
      scoped(connectionId),
    ),
};

/* ---------------------------------------------------------------------------
   控制台辅助：文件中转

   文件先传到面板，再让客户机用命令拉回去（原因见后端 app/console_files.py）。
   --------------------------------------------------------------------------- */

export const consoleFilesApi = {
  upload: (
    guestType: 'qemu' | 'lxc',
    file: File,
    target: { node?: string; vmid?: number },
    onProgress?: (percent: number) => void,
  ) => {
    const form = new FormData();
    form.append('file', file);
    form.append('guest_type', guestType);
    if (target.node) form.append('node', target.node);
    if (target.vmid !== undefined) form.append('vmid', String(target.vmid));
    return upload<ConsoleFileUpload>('/console/files', form, onProgress);
  },

  /** 作废下载链接（地址贴错地方时用） */
  revoke: (token: string) => del<{ ok: boolean }>(`/console/files/${token}`),
};

/** 容器 VNC WebSocket 地址 */
export function lxcVncWsUrl(
  node: string,
  vmid: number,
  port: number,
  ticket: string,
): string {
  return wsUrl(`/lxc/${node}/${vmid}/console/vncws`, {
    port: String(port),
    vncticket: ticket,
  });
}



/* ---------------------------------------------------------------------------
   站内通知 / 全局搜索
   --------------------------------------------------------------------------- */

export const notificationsApi = {
  /** 消息列表 + 未读数（一次拿全，角标与列表不会对不上） */
  list: (params: { limit?: number; unread_only?: boolean } = {}) =>
    get<NotificationListResult>('/notifications', { params }),
  /** 只取未读数：铃铛每 30 秒轮询一次，不必把整页消息拉回来 */
  unread: () => get<{ unread: number }>('/notifications/unread'),
  /** 标记已读：给 ids 或 all=true */
  markRead: (body: { ids?: number[]; all?: boolean }) =>
    post<{ marked: number; unread: number }>('/notifications/read', body),
  /** 一键清空消息中心（不可撤销，界面上必须二次确认） */
  clear: () => del<{ removed: number; unread: number }>('/notifications'),
};

export const searchApi = {
  /** 跨资源搜索（虚拟机 / 节点 / 存储 / 用户），按资源类型分组返回 */
  query: (q: string, limit?: number) =>
    get<SearchResult>('/search', {
      params: { q, ...(limit ? { limit } : {}) },
    }),
};

/* ---------------------------------------------------------------------------
   后台作业（调度器，见后端 app/scheduler.py）
   --------------------------------------------------------------------------- */

/* ---------------------------------------------------------------------------
   用户界面偏好（按用户存服务端，见后端 app/prefs.py）
   --------------------------------------------------------------------------- */

export const prefsApi = {
  /** 当前用户的全部偏好（仪表盘布局等） */
  list: () => get<PrefsPayload>('/prefs'),
  /** 覆盖写一条偏好 */
  save: (key: string, value: unknown) =>
    put<{ key: string; value: unknown }>(`/prefs/${key}`, { value }),
  /** 清除一条偏好，回到「未设置」（前端随即用默认值） */
  reset: (key: string) => del<{ key: string; removed: boolean }>(`/prefs/${key}`),
};

/* ---------------------------------------------------------------------------
   面板级设置（见后端 app/routers/panel.py）

   维护模式：开启后普通用户登不进来、已登录的也会收到 503 + code=maintenance；
   管理员照常，否则没人能把它关掉。
   --------------------------------------------------------------------------- */

export const panelApi = {
  /** 公开接口：登录页 / 维护公告页用它决定要不要显示维护提示 */
  maintenance: () => get<MaintenanceState>('/panel/maintenance'),
  /** 仅超级管理员 */
  saveMaintenance: (body: MaintenanceState) =>
    put<MaintenanceState>('/panel/maintenance', body),
  /** IP 访问白名单 / 黑名单状态（仅超级管理员） */
  allowlist: () => get<AllowlistState>('/panel/allowlist'),
  /** 保存白名单（仅超级管理员 + 二次确认）；重置到配置文件传 reset_to_env=true */
  saveAllowlist: (body: AllowlistInput) =>
    put<AllowlistState>('/panel/allowlist', body),
  /** 清空「最近被拒绝的来源」记录（仅超级管理员） */
  clearRecentDenied: () =>
    post<AllowlistState>('/panel/allowlist/recent-denied/clear', {}),
};

export const schedulerApi = {
  /** 全部作业及其运行状态 */
  list: () => get<SchedulerOverview>('/scheduler'),
  /** 改间隔 / 启停（改完立刻重算下次唤醒时刻） */
  configure: (id: string, body: { interval?: number; enabled?: boolean }) =>
    put<SchedulerJob>(`/scheduler/${id}`, body),
  /** 立即执行一次并等结果 —— 这个按钮就是拿来看错误信息的 */
  runNow: (id: string) => post<SchedulerJob>(`/scheduler/${id}/run`, {}),
  /** 恢复该作业的代码默认间隔与启用状态 */
  reset: (id: string) => post<SchedulerJob>(`/scheduler/${id}/reset`, {}),
};

/* ---------------------------------------------------------------------------
   面板自身的更新（见后端 app/update.py）

   全部只对「设置管理」权限开放：更新面板等于换掉面板自己运行的代码，
   普通用户少一个需要理解的按钮。
   --------------------------------------------------------------------------- */

export const updateApi = {
  /** 当前版本 / 最新版本 / 能否一键更新 / 该形态下的手工命令 */
  status: () => get<UpdateStatus>('/update/status'),
  /** 立刻查一次（失败不报错，原因在返回的 error 字段里） */
  check: () => post<UpdateStatus>('/update/check', {}),
  /** 自动检查开关 / 跳过版本 / 发布仓库（换仓库需要二次确认） */
  saveSettings: (body: {
    auto_check?: boolean;
    repo?: string;
    skipped_version?: string;
  }) => put<UpdateStatus>('/update/settings', body),
  /**
   * 一键更新。立刻返回，更新在后台跑（面板随后会重启）——
   * 进度看 `log`，状态变化看 status 的 applying / last_update。
   */
  apply: (body: { tag?: string; allow_dirty?: boolean } = {}) =>
    post<UpdateApplyResult>('/update/apply', body),
};

/* ---------------------------------------------------------------------------
   个人 API Token（脚本 / 外部系统对接，见后端 app/apitokens.py）
   --------------------------------------------------------------------------- */

export const tokensApi = {
  /** 我的令牌列表 + 配额与功能开关 */
  list: () => get<ApiTokenList>('/tokens'),
  /**
   * 创建令牌。响应里的 `token` 是明文唯一一次出现的地方。
   *
   * 后端要求二次确认（403 + X-Step-Up: required），axios 拦截器会自动弹框
   * 重放，调用方不用自己处理。
   */
  create: (body: { name: string; ttl_days?: number }) =>
    post<ApiTokenCreated>('/tokens', body),
  /** 吊销（软删除，列表里仍置灰可见，便于事后追溯） */
  revoke: (id: number) => del<{ ok: boolean; revoked: number; active: number }>(`/tokens/${id}`),
  /**
   * 把一枚**已经失效**（已吊销或已过期）的令牌记录从列表里删掉。
   *
   * 与吊销分成两个接口，因为后果不同：吊销是「让它失效」，删除是「连同那条记录
   * 也不要了」。后端只接受已失效的条目 —— 有效令牌先吊销再删，否则一枚正在被脚本
   * 使用的凭据会没有任何痕迹地消失。删不掉时回 404（与吊销同一口径，不区分原因）。
   */
  purge: (id: number) => del<{ ok: boolean; purged: number; active: number }>(`/tokens/${id}/record`),
};

/* ---------------------------------------------------------------------------
   备份
   --------------------------------------------------------------------------- */

export const backupsApi = {
  /**
   * 备份归档列表。
   *
   * ``connectionId`` 对**节点作用域**的接口是必需的：不带时后端会落到「面板当前
   * 连接」，选出别的 PVE 上的节点名就会变成在错误的主机上找节点 —— PVE 直接回
   * ``hostname lookup 'pve9' failed``。页面从聚合节点列表里取该节点自己的连接。
   */
  list: (
    params: { node?: string; storage?: string; vmid?: number } = {},
    connectionId?: string,
  ) => get<BackupItem[]>('/backups', { params, ...scoped(connectionId) }),
  /**
   * 备份归属对账（仅管理员，只读）。
   *
   * 对照归档 notes 里的 `[owner:x]` 与机器**当前**归属，列出不一致的条目。
   * 不回写任何内容 —— 存量 notes 是历史事实，改不改由人决定。
   */
  ownerDrift: (limit = 200) =>
    get<BackupOwnerDriftReport>('/backups/owner-drift', { params: { limit } }),
  /** 最近 N 天的备份任务成败统计，跨所有已保存的 PVE（本身就汇总，不带连接） */
  stats: (days = 7) =>
    get<BackupStats>('/backups/stats', { params: { days } }),
  create: (body: BackupCreateRequest, connectionId?: string) =>
    post<TaskResponse>('/backups', body, scoped(connectionId)),
  restore: (body: BackupRestoreRequest, connectionId?: string) =>
    post<TaskResponse>('/backups/restore', body, scoped(connectionId)),
  /** 删除备份归档（后端按 notes 归属标记做用户隔离） */
  remove: (
    params: { node: string; storage: string; volid: string },
    connectionId?: string,
  ) => del<{ deleted: string }>('/backups', { params, ...scoped(connectionId) }),
  jobs: (connectionId?: string) =>
    get<BackupJob[]>('/backups/jobs', scoped(connectionId)),
  createJob: (body: BackupJobInput, connectionId?: string) =>
    post<{ job_id: string | number }>('/backups/jobs', body, scoped(connectionId)),
  /** 改计划必须走 PUT：POST 会另建一条（表现为「改了没生效」） */
  updateJob: (jobId: string | number, body: BackupJobInput, connectionId?: string) =>
    put<{ job_id: string | number; updated: boolean }>(
      `/backups/jobs/${jobId}`,
      body,
      scoped(connectionId),
    ),
  deleteJob: (jobId: string | number, connectionId?: string) =>
    del<{ ok: boolean }>(`/backups/jobs/${jobId}`, scoped(connectionId)),
  /**
   * 下载直链（浏览器直接打开：会话在 HttpOnly Cookie 里，链接带不了请求头）。
   *
   * 因为带不了 ``X-PVE-Connection``，连接只能从 URL 参数推断：已知就传
   * ``connectionId``，否则后端按节点归属自己找。``node`` / ``storage`` 也**必须**
   * 带上 —— 归档在宿主机上的路径是 ``<存储路径>/dump/<归档名>``，只有 volid
   * 拼不出来（后端的 ``/storage`` 才拿得到存储的 path）。
   */
  downloadUrl: (params: {
    node: string;
    storage: string;
    volid: string;
    connectionId?: string;
  }) => {
    const query = new URLSearchParams({
      node: params.node,
      storage: params.storage,
      volid: params.volid,
    });
    if (params.connectionId) query.set('connection', params.connectionId);
    return `${http.defaults.baseURL}/backups/download?${query.toString()}`;
  },
};

/* ---------------------------------------------------------------------------
   任务
   --------------------------------------------------------------------------- */

export const tasksApi = {
  /**
   * `node` 可选：UPID 本身已编码节点名，后端会自动解析。
   * 仅在极少数无法解析的场景才需要显式传入。
   *
   * ``connectionId`` 也建议带上：批量下发是在用户选定的那条连接上发起的，而
   * 轮询请求若不带连接，后端只能按「当前生效连接」判定归属 —— 多连接部署里
   * 两者不一致时，普通用户会拿到 404（表现为「任务记录已不存在」），管理员
   * 因为不受归属限制反而正常。
   */
  detail: (upid: string, node?: string, connectionId?: string) =>
    get<TaskDetail>(`/tasks/${encodeURIComponent(upid)}`, {
      params: node ? { node } : {},
      ...scoped(connectionId),
    }),
  remove: (upid: string, node?: string) =>
    del<{ ok: boolean }>(`/tasks/${encodeURIComponent(upid)}`, {
      params: node ? { node } : {},
    }),
  stop: (upid: string, node?: string) =>
    post<{ ok: boolean }>(`/tasks/${encodeURIComponent(upid)}/stop`, undefined, {
      params: node ? { node } : {},
    }),
  list: (params: { node?: string; limit?: number; running_only?: boolean } = {}) =>
    get<TaskInfo[]>('/tasks', { params }),
};

/* ---------------------------------------------------------------------------
   面板用户
   --------------------------------------------------------------------------- */

export const usersApi = {
  /**
   * 用户列表。``status`` 给定时只返回该审批状态的账号（审批队列用）；
   * ``tenant_id`` 给定时只返回该租户成员（租户管理界面用），两者可叠加。
   *
   * 租户管理员传不传 ``tenant_id`` 都一样：后端会忽略入参并强制本租户，
   * 放行入参等于让他改一个 ``?tenant=xxx`` 就能看见别家的账号。
   */
  list: (params?: { status?: UserAccountStatus; tenant_id?: string }) =>
    get<UserOut[]>(
      '/users',
      params && (params.status || params.tenant_id)
        ? { params }
        : undefined,
    ),
  /**
   * 指派归属时的候选人：只有用户名与角色 id。
   *
   * 单独一条而不是复用 list() —— 列表要 `users.view`，区域管理员有
   * `vm.assign` 却没有它，直接调 list() 会 403（选人框看起来是空的）。
   */
  assignable: () =>
    get<Array<{ username: string; role?: string }>>('/users/assignable'),
  create: (body: {
    username: string;
    password: string;
    role: string;
    email?: string;
    comment?: string;
    /** 用户级权限覆盖：不传 = 继承角色；传数组（含空数组）= 以它为准 */
    permissions?: string[] | null;
    /** 账号有效期（Unix 秒）；0 / 不传 = 永不过期 */
    expires_at?: number;
    /** 区域管理员可管理的区域名（连接的 region 标签），可多个 */
    regions?: string[];
    /** 所属租户；不传 = 默认租户。租户管理员会被后端强制改写为本租户 */
    tenant_id?: string;
  }) => post<UserOut>('/users', body),
  update: (
    username: string,
    body: {
      role?: string;
      email?: string;
      enabled?: boolean;
      password?: string;
      permissions?: string[] | null;
      /** 只有为 true 时才改动用户级覆盖（用于区分「不改」与「清空覆盖」） */
      set_permissions?: boolean;
      /** 审批状态；管理员可借此恢复被拒绝的注册 */
      status?: UserAccountStatus;
      /** 账号有效期（Unix 秒）；不传 = 不改，0 = 永不过期 */
      expires_at?: number;
      /** 区域管理员可管理的区域名；配合 set_regions 决定是否写入 */
      regions?: string[];
      /** 只有为 true 时才改动区域列表（用于区分「不改」与「清空」） */
      set_regions?: boolean;
      /**
       * 所属租户。与 set_regions 同一个套路：靠 set_tenant 区分「不改」与
       * 「改回默认租户」—— 没有这个开关，任何一次改名都会把人搬回 default。
       * 只有超管能真正改动，其他人传了也会 403。
       */
      tenant_id?: string;
      set_tenant?: boolean;
    },
  ) => put<UserOut>(`/users/${username}`, body),
  remove: (username: string) => del<{ deleted?: boolean; username?: string }>(`/users/${username}`),
  /**
   * 角色目录（含管理员自建角色）：id / name / description / builtin，
   * **没有** user_count；`permissions` 只有持有 ``users.view`` 的账号才拿得到
   * （普通用户只看到角色名与说明，见 V2-04）。
   *
   * 用户页要显示「N 个用户在用」，所以那边统一用 ``rolesApi.list()``
   * （``/api/roles``，带计数）。这个接口留着是因为它只要求登录、不要求
   * ``users.view`` —— 是唯一一个普通用户也能读到的角色清单。
   */
  roles: () => get<RoleOut[]>('/users/roles'),
  /**
   * 可指派的区域名（各 PVE 连接上的 region 标签去重）。
   *
   * 区域不是独立实体，这份清单直接来自连接配置；没填区域的连接不出现
   * （它们不归任何区域管理员管）。
   */
  regions: () => get<string[]>('/users/regions'),
  /** 审批通过注册申请，同时定下角色、权限与所属租户 */
  approve: (
    username: string,
    body: {
      role: string;
      permissions?: string[] | null;
      set_permissions?: boolean;
      /** 审批人确认的归属租户；空串由后端明确拒绝 */
      tenant_id?: string;
    },
  ) => post<UserOut>(`/users/${username}/approve`, body),
  /** 拒绝注册申请（账号保留，状态置为 rejected） */
  reject: (username: string, reason?: string) =>
    post<UserOut>(`/users/${username}/reject`, { reason: reason ?? '' }),
  /**
   * 资源额度：用户级配置 + 角色默认 + 最终生效值。
   *
   * 与全局台数上限（``configApi.getVmQuota``）不是一回事：那是集群护栏，
   * 这里是按人分配。
   */
  getQuota: (username: string) => get<UserQuotaReport>(`/users/${username}/quota`),
  /** 设置额度；``null`` = 清除这份配置，回到继承角色默认 */
  saveQuota: (username: string, quota: QuotaLimits | null) =>
    put<UserQuotaReport>(`/users/${username}/quota`, { quota }),
};

/* ---------------------------------------------------------------------------
   多租户边界
   --------------------------------------------------------------------------- */

export const tenantsApi = {
  /** 全部租户（默认租户在前）。租户管理员只拿得到自己那一个 */
  list: () => get<TenantOut[]>('/tenants'),
  get: (id: string) => get<TenantOut>(`/tenants/${id}`),
  create: (body: {
    id: string;
    name: string;
    description?: string;
    status?: TenantStatus;
    internal_visibility?: TenantVisibility;
  }) => post<TenantOut>('/tenants', body),
  update: (
    id: string,
    body: {
      name?: string;
      description?: string;
      status?: TenantStatus;
      internal_visibility?: TenantVisibility;
    },
  ) => put<TenantOut>(`/tenants/${id}`, body),
  remove: (id: string) => del<{ deleted: string }>(`/tenants/${id}`),
  /** 租户级行为开关（AI 助手、告警抄送本租户管理员） */
  getSettings: (id: string) => get<TenantSettings>(`/tenants/${id}/settings`),
  saveSettings: (
    id: string,
    body: { ai_enabled?: boolean; notify_tenant_admins?: boolean },
  ) => put<TenantSettings>(`/tenants/${id}/settings`, body),
  /** 租户兜底额度：用户/组没配时才用它，不是上限 */
  getQuota: (id: string) => get<TenantQuotaReport>(`/tenants/${id}/quota`),
  saveQuota: (id: string, quota: QuotaLimits | null) =>
    put<TenantQuotaReport>(`/tenants/${id}/quota`, { quota }),
  /** 用量看板：总量 → 组 → 人；group 非空时只统计该组 */
  usage: (id: string, groupId?: string) =>
    get<TenantUsage>(
      `/tenants/${id}/usage${groupId ? `?group_id=${encodeURIComponent(groupId)}` : ''}`,
    ),
  usageReports: (id: string) => get<UsageReport[]>(`/tenants/${id}/usage/reports`),
  saveUsageReport: (
    id: string,
    body: {
      id?: string;
      group_id?: string;
      period: 'weekly' | 'monthly';
      recipients: string;
      enabled?: boolean;
    },
  ) => post<UsageReport>(`/tenants/${id}/usage/reports`, body),
  deleteUsageReport: (id: string, reportId: string) =>
    del<{ deleted: string }>(`/tenants/${id}/usage/reports/${reportId}`),
  /** 立即生成并投递一份；dryRun 默认 true（只渲染、不外发） */
  runUsageReport: (id: string, reportId: string, dryRun = true) =>
    post<{ ok: boolean; detail: string; subject: string; dry_run: boolean }>(
      `/tenants/${id}/usage/reports/${reportId}/run?dry_run=${dryRun}`,
    ),
};

/* ---------------------------------------------------------------------------
   用户组（租户内的一组人）
   --------------------------------------------------------------------------- */

export const userGroupsApi = {
  /** 组列表；租户管理员无论传什么都只看得到自己租户 */
  list: (tenantId?: string) =>
    get<UserGroupOut[]>(
      tenantId
        ? `/user-groups?tenant_id=${encodeURIComponent(tenantId)}`
        : '/user-groups',
    ),
  get: (id: string) => get<UserGroupOut>(`/user-groups/${id}`),
  create: (body: {
    name: string;
    description?: string;
    /** 仅超管有效；租户管理员由后端强制为自己租户 */
    tenant_id?: string;
  }) => post<UserGroupOut>('/user-groups', body),
  update: (
    id: string,
    body: { name?: string; description?: string },
  ) => put<UserGroupOut>(`/user-groups/${id}`, body),
  remove: (id: string) => del<{ deleted: string }>(`/user-groups/${id}`),
  members: (id: string) =>
    get<UserGroupMember[]>(`/user-groups/${id}/members`),
  addMember: (id: string, username: string) =>
    post<{ group_id: string; username: string; tenant_id: string }>(
      `/user-groups/${id}/members`,
      { username },
    ),
  removeMember: (id: string, username: string) =>
    del<{ removed: string }>(
      `/user-groups/${id}/members/${encodeURIComponent(username)}`,
    ),
  /** 组额度：成员没配个人额度时继承这一份（P2-1） */
  getQuota: (id: string) => get<GroupQuotaReport>(`/user-groups/${id}/quota`),
  /** ``quota=null`` = 清除这一层、回到继承（不是「显式不限」） */
  saveQuota: (id: string, quota: QuotaLimits | null) =>
    put<GroupQuotaReport>(`/user-groups/${id}/quota`, { quota }),
};

/* ---------------------------------------------------------------------------
   角色与权限目录
   --------------------------------------------------------------------------- */

export const rolesApi = {
  /** 按域分组的权限清单，供勾选界面渲染 */
  catalog: () => get<PermissionGroup[]>('/permissions/catalog'),
  list: () => get<RoleOut[]>('/roles'),
  create: (body: {
    id?: string;
    name: string;
    description?: string;
    permissions: string[];
    tenant_id?: string | null;
  }) => post<RoleOut>('/roles', body),
  update: (
    id: string,
    body: {
      name?: string;
      description?: string;
      permissions: string[];
      tenant_id?: string | null;
      set_tenant?: boolean;
    },
  ) => put<RoleOut>(`/roles/${id}`, body),
  remove: (id: string) => del<{ deleted: string }>(`/roles/${id}`),
  /** 角色默认额度：没单独配过的用户就按它走（超管角色不受额度限制，拒收） */
  getQuota: (id: string) => get<RoleQuotaReport>(`/roles/${id}/quota`),
  saveQuota: (id: string, quota: QuotaLimits | null) =>
    put<RoleQuotaReport>(`/roles/${id}/quota`, { quota }),
};

/* ---------------------------------------------------------------------------
   资源额度（用户侧读数）
   --------------------------------------------------------------------------- */

export const quotaApi = {
  /**
   * 我自己（当前登录用户）的额度与名下用量。
   *
   * 创建向导与列表页都靠它：普通用户同样该知道「还能建几台 / 还能用几核」。
   * 看别人的额度是管理端的事（``usersApi.getQuota`` / ``rolesApi.getQuota``）。
   */
  mine: () => get<MyQuotaReport>('/quota/me'),
  /**
   * **所有用户**的额度与用量一览（管理端，需 ``users.view``）。
   *
   * 与 `mine` 同一套口径，只是把读数取一次、按归属分桶算全 —— 管理端要知道
   * 「谁快满了」不必逐个打开用户编辑器，也不必为此发 N 次 PVE 请求。
   */
  overview: () => get<QuotaOverviewReport>('/quota/overview'),
  /** 批量设置用户级额度；quota=null = 清除（回到继承） */
  bulkApply: (body: {
    usernames: string[];
    quota: QuotaLimits | null;
    reason?: string;
  }) => post<BulkQuotaResult>('/quota/bulk', body),
  /**
   * 额度模板：保存一份额度，批量下发时直接选。
   *
   * 租户管理员只看得到「全局 + 本租户」；删除模板不会回滚已下发的额度。
   */
  templates: () => get<QuotaTemplateOut[]>('/quota/templates'),
  createTemplate: (body: {
    name: string;
    quota: QuotaLimits;
    description?: string;
    tenant_id?: string;
  }) => post<QuotaTemplateOut>('/quota/templates', body),
  updateTemplate: (
    id: string,
    body: { name: string; quota: QuotaLimits; description?: string },
  ) => put<QuotaTemplateOut>(`/quota/templates/${id}`, body),
  deleteTemplate: (id: string) =>
    del<{ deleted: string }>(`/quota/templates/${id}`),
  /** 把模板应用到一批用户；逐条回报，部分失败不影响其余 */
  applyTemplate: (id: string, body: { usernames: string[]; reason?: string }) =>
    post<BulkQuotaResult>(`/quota/templates/${id}/apply`, body),
  /** 提交额度申请（给自己）；普通用户默认传增量，绝对值仅保留兼容路径 */
  requestQuota: (body: { delta?: QuotaDelta; quota?: QuotaLimits; reason?: string }) =>
    post<QuotaRequestOut>('/quota/requests', body),
  /** 申请列表：超管全量 / 租户管理员本租户 / 普通用户自己 */
  requests: (status?: 'pending' | 'approved' | 'rejected') =>
    get<{ items: QuotaRequestOut[] }>('/quota/requests', {
      params: status ? { status } : {},
    }),
  decideRequest: (id: string, body: { approve: boolean; note?: string }) =>
    post<QuotaRequestOut>(`/quota/requests/${id}/decide`, body),
};

/* ---------------------------------------------------------------------------
   审计日志
   --------------------------------------------------------------------------- */

export const auditApi = {
  /**
   * 审计日志列表。
   *
   * **可见范围由后端决定**：管理员看全部（`scope: 'all'`），其他人只能看
   * 自己的记录（`scope: 'own'`）；非管理员传别人的 `username` 会直接 403。
   * 前端不承担隔离职责，隐藏筛选框只是别让人误会。
   */
  list: (params: AuditQuery = {}) =>
    get<Paginated<AuditEntry> & { scope?: 'all' | 'own' }>('/audit', { params }),
};

/* ---------------------------------------------------------------------------
   模板
   --------------------------------------------------------------------------- */

export const templatesApi = {
  /**
   * 集群内的模板（不按归属过滤 —— 模板是共享资源，普通用户也能用于部署）。
   * connectionId 可选：指定在另一台 PVE 主机上读取。
   * guestType 可选：只取某一类（虚拟机克隆源只要 qemu；模板页两类都要，不传）。
   */
  list: (
    connectionId?: unknown,
    guestType?: 'qemu' | 'lxc',
    includeHidden = false,
  ) =>
    get<TemplateItem[]>('/templates', {
      params: {
        ...(guestType ? { guest_type: guestType } : {}),
        ...(includeHidden ? { include_hidden: true } : {}),
      },
      ...scoped(connectionId),
    }),
  /**
   * 所有节点上的容器**系统模板**（vztmpl 文件，跨连接聚合）。
   *
   * 与 `list()` 的区别是关键：`list()` 返回「被转成模板的机器」（有 VMID，用来克隆），
   * 这个返回「存储里的模板**文件**」（没有 VMID，用来新建容器）。PVE 里两者都叫
   * 「模板」——模板页原先只统计前者，于是「我有 2 个容器模板」显示成 0。
   */
  vztmpl: (opts?: { includeHidden?: boolean; fresh?: boolean }) =>
    get<CtSystemTemplate[]>('/templates/vztmpl', {
      params: {
        ...(opts?.includeHidden ? { include_hidden: true } : {}),
        ...(opts?.fresh ? { fresh: true } : {}),
      },
    }),
  /**
   * 快速部署首屏要显示的镜像集合（管理员在系统模板页勾选）。
   *
   * 空数组 = 没配过，快速部署按现有规则自动显示；不是「一个都不显示」。
   */
  featured: (kind: FeaturedTemplateKind = 'qemu', includeHidden = false) =>
    get<FeaturedTemplates>('/templates/featured', {
      params: { kind, ...(includeHidden ? { include_hidden: true } : {}) },
    }),
  /** 整份替换快速部署默认镜像（需要 template.manage）；两类配置分开存 */
  setFeatured: (
    templates: FeaturedTemplate[],
    kind: FeaturedTemplateKind = 'qemu',
  ) =>
    put<FeaturedTemplates>(
      '/templates/featured',
      { templates },
      { params: { kind } },
    ),
  /** 已下线模板清单（需要 template.manage） */
  visibility: (guestType?: 'qemu' | 'lxc') =>
    get<TemplateVisibilityResponse>('/templates/visibility', {
      params: guestType ? { guest_type: guestType } : {},
    }),
  /** 批量上线 / 下线模板（需要 template.manage） */
  setVisibility: (
    templates: TemplateVisibilityEntry[],
    reason = '',
  ) =>
    put<TemplateVisibilityResponse>('/templates/visibility', {
      templates,
      reason,
    }),
  /** 某节点上可用的 cloud 镜像（.img/.qcow2）*/
  images: (node: string, connectionId?: unknown) =>
    get<CloudImageItem[]>('/templates/images', {
      params: { node },
      ...scoped(connectionId),
    }),
  /** 提交自动制作模板作业（后台执行，立即返回作业） */
  autoBuild: (body: TemplateAutoBuildRequest) =>
    post<{ job: TemplateBuildJob }>('/templates/auto-build', body),
  /** 自动制作模板作业列表 */
  autoBuildJobs: () => get<{ jobs: TemplateBuildJob[] }>('/templates/auto-build-jobs'),
  /** 单个自动制作模板作业（含一次性 root 密码） */
  autoBuildJob: (jobId: string) =>
    get<{ job: TemplateBuildJob }>(`/templates/auto-build-jobs/${jobId}`),
  /** 停止正在执行的自动制作作业（会清理临时虚拟机与本次下载的镜像） */
  cancelAutoBuild: (jobId: string) =>
    post<{ job: TemplateBuildJob; stopping: boolean }>(
      `/templates/auto-build-jobs/${jobId}/cancel`,
    ),
  /** 流水线：从 cloud 镜像构建模板（后端逐步执行并等待每步完成）*/
  buildFromImage: (body: TemplateFromImageRequest) =>
    post<TemplateBuildResult>('/templates/from-image', body),
  /** 把现有虚拟机转换为模板（必要时自动关机）*/
  convertVm: (body: { node: string; vmid: number; shutdown?: boolean; shutdown_timeout?: number }) =>
    post<TemplateBuildResult>('/templates/from-vm', body),
  /** 从模板部署新虚拟机，支持 cloud-init 个性化 */
  /** 从模板部署新虚拟机；connectionId 指定该模板所在的 PVE 主机 */
  clone: (body: TemplateCloneRequest, connectionId?: unknown) =>
    post<TemplateCloneResult>('/templates/clone', body, scoped(connectionId)),
};

/* ---------------------------------------------------------------------------
   仪表盘
   --------------------------------------------------------------------------- */

export const dashboardApi = {
  /**
   * 仪表盘的**客户机口径**汇总：台数 + 资源占用 + TopN 榜单。
   *
   * 首页原本分别拉 `/vms`、`/lxc`、`/dashboard/top` 三条（前两条是全量列表，
   * 500 台时 0.5–1.5 MB），三份数据在后端却来自同一批 `cluster/resources`。
   * 合成一条后，首页每 tick 从 8 条降到 6 条，payload 也从 MB 级降到 KB 级。
   */
  summary: () => get<DashboardSummary>('/dashboard/summary'),
  top: (limit = 5) =>
    get<DashboardTop>('/dashboard/top', { params: { limit } }),
  capacity: (timeframe: 'week' | 'month' | 'year' = 'month') =>
    get<CapacityForecast>('/dashboard/capacity', { params: { timeframe } }),
};

/* ---------------------------------------------------------------------------
   ISO / cloud 镜像
   --------------------------------------------------------------------------- */

export const isoApi = {
  list: (node: string) => get<IsoItem[]>('/storages/iso', { params: { node } }),
};

/* ---------------------------------------------------------------------------
   WebSocket
   --------------------------------------------------------------------------- */

/**
 * 通用 WebSocket 地址构造（同源，自动匹配 ws/wss）。
 *
 * 鉴权走 HttpOnly Cookie：浏览器在 WS 握手上会把同源 Cookie 一起带上，
 * 所以不再把令牌拼进查询串 —— URL 会漏进 Nginx access log、浏览器历史与
 * Referer。脚本客户端仍可在 extra 里显式传 token。
 */
export function wsUrl(path: string, extra?: Record<string, string>): string {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const base = http.defaults.baseURL ?? '/api';
  const entries = Object.entries(extra ?? {}).filter(([, v]) => v !== '');
  const query = new URLSearchParams(entries).toString();
  return `${proto}//${window.location.host}${base}${path}${query ? `?${query}` : ''}`;
}

/**
 * 导出直链（供 window.open / <a download> 使用）。
 *
 * 服务端流式吐 CSV，覆盖全量数据、不受分页限制 —— 合规归档要的是「这张表里的
 * 全部记录」，前端那 50 条一页导出来没有意义。
 *
 * 鉴权同样走 HttpOnly Cookie：浏览器打开链接会带上同源 Cookie，所以不把令牌
 * 拼进查询串（URL 会进 Nginx access log、浏览器历史与 Referer）。
 * 空值参数一律丢掉，后端按「未筛选」处理。
 */
export function exportUrl(
  resource: 'audit' | 'tasks' | 'vms' | 'alerts' | 'ai',
  params?: Record<string, string | number | boolean | undefined | null>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === undefined || value === null || value === '') continue;
    search.set(key, String(value));
  }
  const query = search.toString();
  return `${http.defaults.baseURL}/export/${resource}${query ? `?${query}` : ''}`;
}

/**
 * 把 blob 响应存成文件，文件名优先取 ``content-disposition`` 的 filename*。
 *
 * 按勾选导出改走 XHR 而不是 ``window.open``：选择可能有上千台，塞不进 URL；
 * 而且后端对空选择 / 非法参数回 422，``window.open`` 只会开一个空白页，
 * 拿不到错误状态。
 */
function saveBlobResponse(resp: AxiosResponse<Blob>, fallback: string): void {
  const disposition = String(resp.headers['content-disposition'] || '');
  const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  const filename = match ? decodeURIComponent(match[1]) : fallback;
  const url = URL.createObjectURL(resp.data);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/**
 * 只导出勾选的虚拟机 / 容器清单（``refs`` 为列表行的 ``连接:节点/VMID``）。
 *
 * 与「导出筛选结果」是两条独立路径：全量导出的条件在 URL 上，勾选导出走
 * POST 请求体 —— 跨页全选可能上千台，URL 会被代理 / 浏览器截断，而截断
 * 意味着「少导了几台」却不报错。归属隔离由后端 collect_vms 保证。
 */
export async function exportSelectedVms(
  refs: string[],
  options: { type?: 'qemu' | 'lxc' | 'all'; withIp?: boolean } = {},
): Promise<void> {
  const resp = await http.post(
    '/export/vms/selected',
    {
      refs,
      type: options.type ?? 'all',
      ...(options.withIp ? { with_ip: true } : {}),
    },
    { responseType: 'blob' },
  );
  saveBlobResponse(resp, 'vm-inventory.csv');
}

/** 任务进度 WebSocket 地址 */
export function taskWsUrl(): string {
  return wsUrl('/ws/tasks');
}

/** 实时节点指标 WebSocket 地址 */
export function metricsWsUrl(): string {
  return wsUrl('/ws/metrics');
}

/** 虚拟机串口终端的 WebSocket 地址（xterm.js 用） */
export function xtermWsUrl(
  node: string,
  vmid: number,
  port: number,
  ticket: string,
): string {
  return wsUrl(`/vms/${node}/${vmid}/console/xtermws`, {
    port: String(port),
    vncticket: ticket,
  });
}

/** 容器终端的 WebSocket 地址（xterm.js 用） */
export function lxcXtermWsUrl(
  node: string,
  vmid: number,
  port: number,
  ticket: string,
): string {
  return wsUrl(`/lxc/${node}/${vmid}/console/xtermws`, {
    port: String(port),
    vncticket: ticket,
  });
}

/** VNC WebSocket 地址（ticket 仍是查询参数，那是 PVE 的一次性凭据） */
export function vncWsUrl(
  node: string,
  vmid: number,
  port: number,
  ticket: string,
): string {
  return wsUrl(`/vms/${node}/${vmid}/console/vncws`, {
    port: String(port),
    vncticket: ticket,
  });
}

/**
 * AI 排查助手左侧终端的 WebSocket 地址。
 *
 * 鉴权走同源 HttpOnly Cookie（浏览器在 WS 握手上会自动带上），所以不把令牌
 * 拼进 URL —— 那会漏进 Nginx access log、浏览器历史与 Referer。
 * host_id 决定连哪台受管主机；cols / rows 只是初值，之后由 resize 消息更新。
 */
export function aiTerminalWsUrl(hostId: string, cols: number, rows: number): string {
  return wsUrl('/ai/terminal/ws', {
    host_id: hostId,
    cols: String(cols),
    rows: String(rows),
  });
}



/* ---------------------------------------------------------------------------
   聚合 API 对象（方便 import）
   --------------------------------------------------------------------------- */

export const api = {
  auth: authApi,
  health: healthApi,
  config: configApi,
  cluster: clusterApi,
  nodes: nodesApi,
  storages: storagesApi,
  vms: vmsApi,
  templates: templatesApi,
  dashboard: dashboardApi,
  iso: isoApi,
  backups: backupsApi,
  tasks: tasksApi,
  users: usersApi,
  roles: rolesApi,
  audit: auditApi,
  ipPools: ipPoolsApi,
  nodeNotes: nodeNotesApi,
  connections: connectionsApi,
};

/* 面板本地设置（刷新间隔 / 每页条数 / 时区）已挪到 utils/panelSettings.ts：
   那是「存在这台浏览器里」的偏好，不是接口，放在这一层只会让人觉得它没人用。 */

/* ---------------------------------------------------------------------------
   内网穿透 —— 按职责拆成两个维度：

   - frpApi.servers.*: 多台 frps 服务端的增删查改（写仅 admin），每台一个 frpc
   - frpApi.rules.*: 规则按用户归属，且每条带 server_id
   - frpApi.server.start/stop/autoRestart/install: 全局进程控制（仅 admin）
   - frpApi.effective() / status() / logs(): 合并渲染与进程状态
   --------------------------------------------------------------------------- */

export interface FrpServerList {
  servers: FrpServer[];
  is_admin: boolean;
  available: boolean;
  version: string;
  /** 管理员：授权弹窗的候选用户名；普通用户为空数组 */
  users: string[];
  /** 管理员：授权弹窗的候选租户；普通用户为空数组 */
  tenants?: Array<{ id: string; name: string }>;
}

export interface FrpServerInput {
  name?: string;
  server_addr: string;
  server_port: number;
  public_addr?: string;
  /** HTTP / HTTPS 子域名后缀与虚拟主机端口（0 = 未启用） */
  subdomain_host?: string;
  vhost_http_port?: number;
  vhost_https_port?: number;
  token?: string;
  token_clear?: boolean;
  /** 节点开放范围；不传 = 保持原值（新建默认全部用户） */
  open_to_all?: boolean;
  allowed_users?: string[];
  /** 按租户开放（与 allowed_users 并集）；界面一次只配一种 */
  allowed_tenants?: string[];
}

export const frpApi = {
  servers: {
    /** 所有 frp.view 用户可读（token 只回显 token_set） */
    list: () => get<FrpServerList>("/frp/servers"),
    create: (payload: FrpServerInput) => post<FrpServer>("/frp/servers", payload),
    update: (id: string, payload: FrpServerInput) =>
      put<FrpServer & { restarted?: boolean; restart_error?: string }>(
        `/frp/servers/${id}`,
        payload,
      ),
    remove: (id: string) => del<{ deleted: string }>(`/frp/servers/${id}`),
    start: (id: string) => post<FrpStatus>(`/frp/servers/${id}/start`),
    /** 停止这台服务端的 frpc，同时关掉全局「自动拉起」 */
    stop: (id: string) => post<FrpStatus>(`/frp/servers/${id}/stop`),
  },
  server: {
    /** 启动 / 停止所有有规则的服务端（保留旧端点的全局语义） */
    start: () => post<FrpStatus>("/frp/server/start"),
    stop: () => post<FrpStatus>("/frp/server/stop"),
    /** frpc 二进制只有一份，所有服务端共用 */
    install: () => post<{ binary: string }>("/frp/server/install"),
    /**
     * 开关「frpc 停止后自动拉起」。开启时若 frpc 当前没在跑会**立刻**拉起一次，
     * 不用等看护的下一个周期；失败原因在 start_error 里。
     */
    autoRestart: (enabled: boolean) =>
      post<FrpStatus & { started?: boolean; start_error?: string }>(
        "/frp/server/auto-restart",
        { enabled },
      ),
  },
  /**
   * frps 只读 API 网关（Nginx）的安装命令（仅管理员）。
   *
   * 脚本由面板按「设置里的对外地址」分发，frps 主机要能访问那个地址；命令里
   * 不带口令，执行时脚本会交互询问。见 backend/app/frpgateway.py。
   */
  gateway: {
    installCommand: () =>
      get<FrpGatewayCommand>("/frp/gateway/install-command"),
    /** 给某台 frps 签登记码，返回「装网关 + 自动登记」的一条命令 */
    enroll: (serverId: string) =>
      post<FrpGatewayEnrollment>(
        `/frp/servers/${serverId}/gateway/enrollment`,
      ),
    /** 还没有这台 frps 时：签建机券，脚本跑完自动创建记录（无需手填） */
    autoEnroll: (installFrps = false) =>
      post<FrpGatewayAutoEnrollment>("/frp/gateway/enrollment", {
        install_frps: installFrps,
      }),
    /** 所有已接入网关的 frps 概览（管理员） */
    monitors: () => get<FrpGatewayMonitors>("/frp/gateway/monitors"),
    /** 趋势曲线：累计流量差分后的速率 + 连接 / 代理数（管理员） */
    history: (hours: number, serverId?: string) => {
      const search = new URLSearchParams({ hours: String(hours) });
      if (serverId) search.set("server_id", serverId);
      return get<FrpGatewayHistory>(`/frp/gateway/history?${search.toString()}`);
    },
    /** 单台明细：客户端、代理、进程指标、配置快照与漂移（管理员） */
    detail: (serverId: string) =>
      get<FrpGatewayDetail>(
        `/frp/gateway/detail?${new URLSearchParams({ server_id: serverId }).toString()}`,
      ),
  },
  rules: {
    list: () => get<FrpRuleList>("/frp/rules"),
    create: (payload: FrpRuleInput & { username?: string }) =>
      post<FrpRule>("/frp/rules", payload),
    update: (id: string, payload: FrpRulePatch) =>
      put<FrpRule>(`/frp/rules/${id}`, payload),
    /**
     * 暂停 / 恢复一条规则（owner 或 admin）。
     *
     * 只改 `enabled` 一个字段，所以不走全字段必填的 `update`：暂停不需要重新
     * 校验目标地址与端口。后端只重启这条规则所属的那台 frpc，响应里的
     * `restart_error` 非空表示「已落库但节点没重载成功」。
     */
    setEnabled: (id: string, enabled: boolean) =>
      put<FrpRule & { restart_error?: string }>(`/frp/rules/${id}/enabled`, {
        enabled,
      }),
    remove: (id: string) =>
      del<{ deleted: string }>(`/frp/rules/${id}`),
    /** 批量删除规则（owner 或 admin；全有或全无，失败时不会删掉任何一条） */
    removeMany: (ids: string[]) =>
      post<{ deleted: string[]; count: number }>("/frp/rules/batch-delete", { ids }),
    /**
     * 给升级前创建的规则补上「指向哪台机器」（仅管理员）。
     *
     * 只有补上之后，规则才会在目标机器改派时自动失效。只补空字段，不覆盖已有值；
     * 反查不到地址的规则会在 `unlinked` 里返回。
     */
    relink: () =>
      post<{
        checked: number;
        linked: number;
        unlinked: { id: string; name: string; username: string; local_ip: string }[];
      }>("/frp/rules/relink"),
  },
  /**
   * 用户授权（仅管理员）：给某个用户额外放行可穿透的目标 IP / 网段。
   * 与规则写入一样要二次确认（拦截器自动补一次）。
   */
  grants: {
    list: () => get<FrpGrantList>("/frp/grants"),
    add: (username: string, value: string) =>
      post<{ username: string; entries: string[] }>("/frp/grants", {
        username,
        value,
      }),
    remove: (username: string, value: string) =>
      del<{ username: string; entries: string[] }>("/frp/grants", {
        params: { username, value },
      }),
  },
  /** 目标白名单 / 端口区间 / 已占用端口 —— 前端即时校验与提示用 */
  /**
   * 策略快照。`withTargets` 只对管理员有意义：带上它才会计算「全平台目标清单」
   * （逐连接读 PVE，离线连接会拖到超时），所以只在新建规则弹窗打开时按需取。
   */
  policy: (opts?: {
    withTargets?: boolean;
    serverId?: string;
    excludeRuleId?: string;
  }) =>
    get<FrpPolicy>("/frp/policy", {
      params: {
        ...(opts?.withTargets ? { with_targets: true } : {}),
        ...(opts?.serverId ? { server_id: opts.serverId } : {}),
        ...(opts?.excludeRuleId ? { exclude_rule_id: opts.excludeRuleId } : {}),
      },
    }),
  /** 开关「阻止把穿透目标指向面板所在网段」（admin only，需二次确认） */
  setBlockPanelSubnet: (enabled: boolean) =>
    put<{ block_panel_subnet: boolean }>("/frp/policy/panel-subnet", {
      enabled,
    }),
  /**
   * 设定用户可用的公网端口区间（admin only，需二次确认）。
   *
   * 响应里的 `out_of_range_ports` 是「已有规则中落在新区间外的端口」——
   * 区间收窄不会让这些规则失效，只是它们下次修改时必须改到区间内。
   */
  setPortRange: (remote_port_min: number, remote_port_max: number) =>
    put<{
      remote_port_min: number;
      remote_port_max: number;
      out_of_range_ports: number[];
    }>("/frp/policy/port-range", { remote_port_min, remote_port_max }),
  effective: () => get<FrpEffective>("/frp/effective"),
  status: () => get<FrpStatus>("/frp/status"),
  logs: (serverId?: string) =>
    get<{
      logs: string[];
      server_id: string;
      servers: Array<{ id: string; name: string }>;
    }>("/frp/logs", serverId ? { params: { server_id: serverId } } : undefined),
};

export const alertsApi = {
  /** 告警总览；q 同时匹配对象名称与规则名称（服务端筛，不是只筛当前页）。
   *  tenantId 仅管理员生效：按租户成员收窄规则 / 历史 / 进行中告警。 */
  get: (q?: string, tenantId?: string) =>
    get<AlertsOverview>("/alerts", {
      params: {
        ...(q ? { q } : {}),
        ...(tenantId ? { tenant_id: tenantId } : {}),
      },
    }),
  /** 单条告警历史（含当时发出的正文）：正文可能很长，展开时才取 */
  historyRecord: (id: number) => get<AlertRecord>(`/alerts/history/${id}`),
  /** 保存当前用户的邮件 / 飞书文案模板 */
  saveTemplate: (cfg: AlertTemplate) =>
    put<{ template: AlertTemplate; template_placeholders: string[] }>(
      "/alerts/template",
      cfg,
    ),
  /**
   * 用编辑中的模板发一条样例通知（邮件 + 飞书），不落库。
   * `dryRun` 默认 true：只渲染返回、不实际投递；确认要真发时传 false。
   */
  testTemplate: (cfg: AlertTemplate, dryRun = true) =>
    post<{ detail: string; dry_run: boolean }>(
      `/alerts/template/test?dry_run=${dryRun}`,
      cfg,
    ),
  saveFeishu: (cfg: any) => put<any>("/alerts/feishu", cfg),
  /** 推送来源开关（全局，管理员）。只传要改的来源即可，其余保持不变。 */
  saveNotifySources: (cfg: Record<string, boolean>) =>
    put<Pick<AlertsOverview, "notify_sources" | "notify_enabled">>(
      "/alerts/notify-sources",
      cfg,
    ),
  /** 保存当前用户的通用 Webhook（地址与签名密钥加密存储） */
  saveWebhook: (cfg: any) => put<any>("/alerts/webhook", cfg),
  /** 保存当前用户的告警邮件收件人（只影响自己那一份） */
  saveEmail: (cfg: AlertEmailConfig) =>
    put<{ email: AlertEmailConfig; mail_ready: boolean }>("/alerts/email", cfg),
  saveRules: (rules: AlertRule[]) => put<{ rules: AlertRule[] }>("/alerts/rules", rules),
  /** 保存当前用户的规则显示顺序（纯展示偏好，不改规则内容） */
  saveRuleOrder: (order: string[]) =>
    put<{ rule_order: string[] }>("/alerts/rules/order", { order }),
  /** 规则级通知覆盖的总开关（管理员 / settings.manage）：停用即整体回滚。 */
  saveRuleOverrides: (enabled: boolean) =>
    put<{ rule_overrides_enabled: boolean }>("/alerts/rule-overrides", { enabled }),
  /** 当前用户按严重级别收窄渠道 */
  saveSeverityRouting: (routing: AlertSeverityRouting) =>
    put<{ severity_routing: AlertSeverityRouting }>(
      "/alerts/severity-routing",
      routing,
    ),
  /** 当前用户的命名模板库（规则通过 template_id 引用） */
  saveTemplateLibrary: (templates: AlertTemplateLibraryEntry[]) =>
    put<{ template_library: AlertTemplateLibraryEntry[] }>(
      "/alerts/template-library",
      { templates },
    ),
  /** 用编辑中的规则预览最终文案（不投递、不落库） */
  previewRule: (rule: AlertRule) =>
    post<{
      subject: string;
      text: string;
      feishu: string;
      severity: string;
      template_enabled: boolean;
    }>("/alerts/rules/preview", { rule }),
  /**
   * 发测试通知；channel 默认飞书，通用 Webhook 传 "webhook"。
   * `dryRun` 默认 true：只检查通道配置、不实际推送；确认要真发时传 false。
   */
  test: (channel: "feishu" | "webhook" = "feishu", dryRun = true) =>
    post<any>(`/alerts/test?channel=${channel}&dry_run=${dryRun}`),
  check: () => post<{ fired: AlertRecord[]; count: number }>("/alerts/check"),
  clearHistory: () =>
    del<{ removed: number; detail: string }>("/alerts/history"),
};

/* ---------------------------------------------------------------------------
   证书管理（云厂商 + ACME + 托管证书）
   --------------------------------------------------------------------------- */

export interface CertsOverview {
  tencent: TencentCertConfig;
  secret_set: boolean;
  /** 当前用户的 ACME 配置（凭据已脱敏） */
  acme: AcmeCertConfig;
  /** 已登记的签发渠道（字段 schema + 当前用户配置视图） */
  providers?: CertProviderInfo[];
  /** 证书清单：按「厂商 + 证书 ID」聚合的绑定关系 */
  inventory?: CertInventoryItem[];
  /** 证书到期分布与渠道/状态统计 */
  inventory_stats?: CertInventoryStats;
  sites: CertSite[];
  /** 当前用户的站点模板 */
  templates: CertTemplate[];
  logs: CertDeployLog[];
  options: CertOptions;
  /** 当前登录用户名 */
  own_username?: string;
  /** 是否管理员：管理员可见全部用户的站点与日志 */
  is_admin?: boolean;
  /** 容器内运行时非空：本机目录部署写不到宿主机，提示改用 SSH / 虚拟机 */
  local_deploy_hint?: string;
}

export const certsApi = {
  get: () => get<CertsOverview>("/certs"),
  /* ---- 签发渠道（统一抽象层：腾讯云 / 阿里云 / 华为云 … 共用同一组接口） ---- */
  providers: () => get<{ providers: CertProviderInfo[] }>("/certs/providers"),
  saveProvider: (kind: string, cfg: Record<string, unknown>) =>
    put<{ provider: CertProviderInfo | null; providers: CertProviderInfo[] }>(
      `/certs/providers/${kind}`,
      cfg,
    ),
  testProvider: (kind: string) =>
    post<{ total: number; detail: string; provider: string }>(
      `/certs/providers/${kind}/test`,
    ),
  /** 列出某家厂商账号下已有的证书（绑定用） */
  remoteCerts: (kind: string, search = "") =>
    get<{ certificates: RemoteCertificate[]; count: number; provider: string }>(
      `/certs/providers/${kind}/certificates`,
      { params: { search } },
    ),
  saveTencent: (cfg: Partial<TencentCertConfig> & { secret_key_clear?: boolean }) =>
    put<{ tencent: TencentCertConfig; secret_set: boolean }>("/certs/tencent", cfg),
  testTencent: () =>
    post<{ total: number; detail: string }>("/certs/tencent/test"),
  saveAcme: (cfg: Partial<AcmeCertConfig>) =>
    put<{ acme: AcmeCertConfig }>("/certs/acme", cfg),
  remoteList: (search = "") =>
    get<{ certificates: RemoteCertificate[]; count: number }>(
      "/certs/tencent/list",
      { params: { search } },
    ),
  createSite: (site: Partial<CertSite>) =>
    post<{ site: CertSite }>("/certs/sites", site),
  updateSite: (id: string, site: Partial<CertSite>) =>
    put<{ site: CertSite }>(`/certs/sites/${id}`, site),
  removeSite: (id: string) =>
    del<{
      removed: boolean;
      detail: string;
      /** 级联清理的行数：runs / logs / jobs / leases / workflow_runs */
      purged?: Record<string, number>;
    }>(`/certs/sites/${id}`),
  apply: (id: string, domain?: string) =>
    post<{ cert_id: string; detail: string; site: CertSite }>(
      `/certs/sites/${id}/apply`,
      domain ? { domain } : {},
    ),
  deploy: (id: string) =>
    post<{ ok: boolean; detail: string; site: CertSite }>(
      `/certs/sites/${id}/deploy`,
    ),
  /** 主动吊销当前证书；吊销后自动续期会被关闭 */
  revoke: (id: string, reason = 0) =>
    post<{
      revoked: boolean;
      cert_id: string;
      reason: number;
      verified: boolean;
      detail: string;
      site: CertSite;
    }>(`/certs/sites/${id}/revoke`, { reason }),
  /** 证书详情：链、SAN、指纹、签发者与线上 TLS 体检 */
  detail: (id: string) => get<CertDetail>(`/certs/sites/${id}/detail`),
  /** 主动轮换：不等到期就重新签发（托管证书会被后端拒绝） */
  rotate: (id: string, deploy = true) =>
    post<{ rotated: boolean; deployed: boolean; detail: string; site: CertSite }>(
      `/certs/sites/${id}/rotate`,
      { deploy },
    ),
  /** 批量操作：逐站点执行并逐站点返回结果 */
  bulk: (action: 'apply' | 'sync' | 'deploy' | 'rotate' | 'revoke', siteIds: string[], reason = 0) =>
    post<CertBulkResult>('/certs/sites/bulk', { action, site_ids: siteIds, reason }),
  sync: (id: string) =>
    post<{ site: CertSite }>(`/certs/sites/${id}/sync`),
  bind: (id: string, certId: string, provider?: string) =>
    post<{ detail: string; site: CertSite }>(`/certs/sites/${id}/bind`, {
      cert_id: certId,
      ...(provider ? { provider } : {}),
    }),
  importCertificate: (id: string, pem: string, key: string) =>
    post<{ cert_id: string; detail: string; site: CertSite }>(
      `/certs/sites/${id}/certificate`,
      { pem, key },
    ),
  templates: () => get<{ templates: CertTemplate[] }>("/certs/templates"),
  saveTemplate: (body: Partial<CertTemplate> & { site_id?: string }) =>
    post<{ template: CertTemplate }>("/certs/templates", body),
  removeTemplate: (id: string) =>
    del<{ removed: boolean }>(`/certs/templates/${id}`),
  syncAll: () => post<{ sites: CertSite[] }>("/certs/sync"),
  clearLogs: () => del<{ removed: number; detail: string }>("/certs/logs"),
  /* ---- 流水线运行记录与步骤日志 ----
     运行头是「可选」的：关掉新引擎时旧调度器不写 cert_flow_run，但部署日志
     照样按 run_id/node_id 归因，所以这两个接口在两种模式下都能用。 */
  runs: (siteId = "", limit = 20) =>
    get<{ items: CertFlowRun[]; engine_enabled: boolean }>("/certs/runs", {
      params: { site_id: siteId, limit },
    }),
  runDetail: (runId: string) => get<CertFlowRunDetail>(`/certs/runs/${runId}`),
  /** 从失败的那一步重跑一次（签发 / 部署 / 同步 / 轮换 / 吊销） */
  retryRun: (runId: string) =>
    post<{
      run_id: string;
      site_id: string;
      step: string;
      detail: string;
      site: CertSite | null;
    }>(`/certs/runs/${runId}/retry`, {}),
  /** 游标增量拉日志（SSE 不可用时的兜底）：把上次的 cursor 当 after 传回 */
  runLogs: (runId: string, after = 0, nodeId = "") =>
    get<{ items: CertDeployLog[]; cursor: number; node_id: string }>(
      `/certs/runs/${runId}/logs`,
      { params: { after, ...(nodeId ? { node_id: nodeId } : {}) } },
    ),
  /** 订阅某次运行的实时进度；返回的 Promise 在流关闭时 resolve */
  streamRun: (
    runId: string,
    onEvent: (event: CertRunStreamEvent) => void,
    signal?: AbortSignal,
  ) =>
    streamSse<CertRunStreamEvent>(
      `/certs/runs/${runId}/stream`,
      {},
      onEvent,
      signal,
      "GET",
    ),
  /* ---- 证书清单与多站点绑定 ---- */
  /** 证书事件推送档位：failures / failures_success / all */
  notifyMode: () =>
    get<{ mode: string; options: { value: string; label: string }[] }>(
      "/certs/notify-mode",
    ),
  saveNotifyMode: (mode: string) =>
    put<{ mode: string }>("/certs/notify-mode", { mode }),
  stats: () => get<CertInventoryStats>("/certs/stats"),
  inventory: () =>
    get<{ items: CertInventoryItem[]; count: number }>("/certs/inventory"),
  bindInventory: (body: { provider: string; cert_id: string; site_ids: string[] }) =>
    post<{
      bound: number;
      detail: string;
      sites: { id: string; name: string }[];
      skipped: { id: string; name: string; reason: string }[];
      inventory: CertInventoryItem[];
    }>("/certs/inventory/bind", body),
};

/* ---------------------------------------------------------------------------
   证书工作流
   ------------------------------------------------------------------------- */

/** 创建工作流时提交的定义。`origin` 只影响后端是否自动处理重名 */
export interface CertWorkflowInput {
  name: string;
  description: string;
  nodes: CertWorkflowNode[];
  origin?: 'template' | 'blank' | 'import' | 'editor';
}

export const certWorkflowsApi = {
  list: () =>
    get<{ items: CertWorkflowSummary[]; count: number }>("/cert-workflows"),
  get: (id: string) => get<{ workflow: CertWorkflow }>(`/cert-workflows/${id}`),
  templates: () =>
    get<{ templates: CertWorkflowTemplate[] }>("/cert-workflows/templates"),
  nodeTypes: () =>
    get<{ types: CertWorkflowNodeSpec[]; max_nodes: number }>(
      "/cert-workflows/node-types",
    ),
  create: (body: CertWorkflowInput) =>
    post<{ workflow: CertWorkflow }>("/cert-workflows", body),
  update: (id: string, body: CertWorkflowInput) =>
    put<{ workflow: CertWorkflow }>(`/cert-workflows/${id}`, body),
  remove: (id: string) =>
    del<{ removed: boolean; detached_sites?: number; removed_runs?: number }>(
      `/cert-workflows/${id}`,
    ),
  validate: (body: CertWorkflowInput) =>
    post<CertWorkflowValidation>("/cert-workflows/validate", body),
  importFile: (filename: string, content: string) =>
    post<CertWorkflowImportResult>("/cert-workflows/import", { filename, content }),
  /** 导出文本：页面自己创建 blob 下载，后端只负责序列化 */
  exportText: (id: string, format: 'yaml' | 'json') =>
    http
      .get<string>(`/cert-workflows/${id}/export`, {
        params: { format },
        responseType: 'text',
        // axios 在 responseType=text 时可能仍按 JSON 解析：显式关掉转换
        transformResponse: [(data) => data],
      })
      .then((resp) => String(resp.data ?? '')),
};

/** 工作流运行实例：发起、审批与逐步流转 */
export const certWorkflowRunsApi = {
  list: (params?: {
    site_id?: string;
    status?: CertWorkflowRunStatus | '';
    limit?: number;
  }) =>
    get<CertWorkflowRunList>("/cert-workflow-runs", {
      params: params
        ? {
            ...(params.site_id ? { site_id: params.site_id } : {}),
            ...(params.status ? { status: params.status } : {}),
            ...(params.limit ? { limit: params.limit } : {}),
          }
        : undefined,
    }),
  get: (id: string) =>
    get<{ run: CertWorkflowRun }>(`/cert-workflow-runs/${id}`),
  create: (body: CertWorkflowRunInput) =>
    post<{ run: CertWorkflowRun }>("/cert-workflow-runs", body),
  /** 删除一条终态的审批实例（进行中的后端会 409） */
  remove: (id: string) => del<{ removed: boolean }>(`/cert-workflow-runs/${id}`),
  transition: (id: string, action: CertWorkflowRunAction, note = "") =>
    post<{ run: CertWorkflowRun }>(`/cert-workflow-runs/${id}/transition`, {
      action,
      note,
    }),
};

/**
 * 下载站点证书（PEM zip / PFX）。
 * 从响应头的 filename* 取文件名，避免中文域名被转义成乱码。
 *
 * 用 POST 而不是 GET：PFX 口令属于凭据，放进 URL 会落进访问日志、浏览器
 * 历史与反向代理日志。后端对导出另有 ``cert.export`` 权限与审计。
 */
export async function downloadCertificate(
  siteId: string,
  format: "pem" | "pfx",
  password = "",
): Promise<void> {
  const resp = await http.post(
    `/certs/sites/${siteId}/export`,
    { format, ...(password ? { password } : {}) },
    { responseType: "blob" },
  );
  saveBlobResponse(resp, `certificate.${format === "pem" ? "zip" : format}`);
}

/* ---------------------------------------------------------------------------
   飞书机器人（指令控制）
   --------------------------------------------------------------------------- */

export const feishuApi = {
  get: () =>
    get<{ config: BotConfig; event_url: string; commands: BotCommand[] }>(
      "/feishu/config",
    ),
  save: (cfg: Record<string, unknown>) =>
    put<{ config: BotConfig }>("/feishu/config", cfg),
  test: (chatId: string) =>
    post<{ detail: string }>("/feishu/test", { chat_id: chatId }),
};

/* ---------------------------------------------------------------------------
   防火墙（PVE 原生：集群 / 节点 / 虚拟机 + 安全组 / IP 集合 / 规则模板）
   --------------------------------------------------------------------------- */

/**
 * 作用域参数：集群级不需要 node/vmid，节点级要 node，虚拟机级要 node+vmid。
 *
 * ``connectionId`` 是**硬指定**（``X-PVE-Connection``）：防火墙的寻址参数全是
 * 查询参数，节点名 / VMID 只在机器真正所在的那台 PVE 上有效。不带就会落到
 * 「顶栏作用域 / 兜底连接」，在另一套集群上读防火墙时 PVE 把节点名当主机名解析，
 * 回 ``hostname lookup 'node02' failed``。集群级（``/firewall/cluster/*``、安全组、
 * IP 集合）无法由 node/vmid 推断，更必须显式指定 —— 否则会静默读写错集群。
 */
function fwScope(
  scope: FirewallScope,
  node?: string,
  vmid?: number,
  connectionId?: string,
): { params: Record<string, string | number> } & ReturnType<typeof scoped> {
  const params: Record<string, string | number> = {};
  if (scope !== 'cluster' && node) params.node = node;
  // vm 与 ct 都是「某台客户机」：都要带 vmid（后端按 scope 区分类型）
  if ((scope === 'vm' || scope === 'ct') && vmid !== undefined) params.vmid = vmid;
  return { params, ...scoped(connectionId) };
}

export const firewallApi = {
  /* ---- 规则 ----
     统一参数顺序：(scope, node, vmid, ...载荷, connectionId)，用途是让页面能直接
     `fwApi.createRule(...scopeParams, rule, conn)` 这样展开，不必每个调用点记两套顺序。
     **connectionId 永远是最后一个参数**。 */
  rules: (scope: FirewallScope, node?: string, vmid?: number, connectionId?: string) =>
    get<FirewallRule[]>(
      `/firewall/${scope}/rules`,
      fwScope(scope, node, vmid, connectionId),
    ),
  createRule: (
    scope: FirewallScope,
    node: string | undefined,
    vmid: number | undefined,
    body: FirewallRuleInput,
    connectionId?: string,
  ) =>
    post<{ ok: boolean }>(
      `/firewall/${scope}/rules`,
      body,
      fwScope(scope, node, vmid, connectionId),
    ),
  updateRule: (
    scope: FirewallScope,
    node: string | undefined,
    vmid: number | undefined,
    pos: number,
    body: FirewallRuleInput,
    connectionId?: string,
  ) =>
    put<{ ok: boolean }>(
      `/firewall/${scope}/rules/${pos}`,
      body,
      fwScope(scope, node, vmid, connectionId),
    ),
  deleteRule: (
    scope: FirewallScope,
    node: string | undefined,
    vmid: number | undefined,
    pos: number,
    connectionId?: string,
  ) =>
    del<{ ok: boolean }>(
      `/firewall/${scope}/rules/${pos}`,
      fwScope(scope, node, vmid, connectionId),
    ),
  /** 调整优先级：防火墙先匹配先生效 */
  moveRule: (
    scope: FirewallScope,
    node: string | undefined,
    vmid: number | undefined,
    pos: number,
    to: number,
    connectionId?: string,
  ) =>
    post<{ ok: boolean }>(`/firewall/${scope}/rules/${pos}/move`, undefined, {
      params: { to, ...fwScope(scope, node, vmid).params },
      ...scoped(connectionId),
    }),

  /* ---- 选项（开关 / 默认策略 / 日志级别）---- */
  options: (scope: FirewallScope, node?: string, vmid?: number, connectionId?: string) =>
    get<FirewallOptions>(
      `/firewall/${scope}/options`,
      fwScope(scope, node, vmid, connectionId),
    ),
  saveOptions: (
    scope: FirewallScope,
    node: string | undefined,
    vmid: number | undefined,
    body: FirewallOptions,
    connectionId?: string,
  ) =>
    put<{ ok: boolean }>(
      `/firewall/${scope}/options`,
      body,
      fwScope(scope, node, vmid, connectionId),
    ),

  /* ---- 编辑器用的引用清单（集群级：属于某一套 PVE）---- */
  refs: (connectionId?: string) =>
    get<FirewallRefs>('/firewall/refs', scoped(connectionId)),

  /* ---- 安全组（集群级）---- */
  groups: (connectionId?: string) =>
    get<FirewallGroup[]>('/firewall/groups', scoped(connectionId)),
  createGroup: (group: string, comment: string, connectionId?: string) =>
    post<{ ok: boolean }>(
      '/firewall/groups',
      { group, comment },
      scoped(connectionId),
    ),
  deleteGroup: (group: string, connectionId?: string) =>
    del<{ ok: boolean }>(`/firewall/groups/${group}`, scoped(connectionId)),
  groupRules: (group: string, connectionId?: string) =>
    get<FirewallRule[]>(
      `/firewall/groups/${group}/rules`,
      scoped(connectionId),
    ),
  createGroupRule: (
    group: string,
    body: FirewallRuleInput,
    connectionId?: string,
  ) =>
    post<{ ok: boolean }>(
      `/firewall/groups/${group}/rules`,
      body,
      scoped(connectionId),
    ),
  updateGroupRule: (
    group: string,
    pos: number,
    body: FirewallRuleInput,
    connectionId?: string,
  ) =>
    put<{ ok: boolean }>(
      `/firewall/groups/${group}/rules/${pos}`,
      body,
      scoped(connectionId),
    ),
  deleteGroupRule: (group: string, pos: number, connectionId?: string) =>
    del<{ ok: boolean }>(
      `/firewall/groups/${group}/rules/${pos}`,
      scoped(connectionId),
    ),

  /* ---- IP 集合（集群级）---- */
  ipsets: (connectionId?: string) =>
    get<FirewallIpset[]>('/firewall/ipsets', scoped(connectionId)),
  createIpset: (name: string, comment: string, connectionId?: string) =>
    post<{ ok: boolean }>(
      '/firewall/ipsets',
      { name, comment },
      scoped(connectionId),
    ),
  deleteIpset: (name: string, connectionId?: string) =>
    del<{ ok: boolean }>(`/firewall/ipsets/${name}`, scoped(connectionId)),
  createIpsetEntry: (
    name: string,
    body: { cidr: string; comment: string; nomatch: boolean },
    connectionId?: string,
  ) =>
    post<{ ok: boolean }>(
      `/firewall/ipsets/${name}/entries`,
      body,
      scoped(connectionId),
    ),
  deleteIpsetEntry: (name: string, cidr: string, connectionId?: string) =>
    del<{ ok: boolean }>(
      `/firewall/ipsets/${name}/entries/${encodeURIComponent(cidr)}`,
      scoped(connectionId),
    ),

  /* ---- 规则模板（面板侧存储，与 PVE 连接无关）---- */
  templates: () => get<FirewallTemplate[]>('/firewall/templates'),
  saveTemplate: (body: FirewallTemplate) =>
    post<{ ok: boolean; template: FirewallTemplate }>('/firewall/templates', body),
  deleteTemplate: (id: string) =>
    del<{ ok: boolean }>(`/firewall/templates/${id}`),
  /**
   * 批量下发到多台虚拟机（需要二次确认）。
   *
   * 目标里带 ``connection_id``：一次下发可能跨多套 PVE，后端逐台用它取客户端，
   * 不再共用一个「当前连接」。
   */
  applyTemplate: (
    id: string,
    targets: Array<{
      node: string;
      vmid: number;
      type?: string;
      connection_id?: string;
    }>,
    replace: boolean,
  ) =>
    post<FirewallApplyResult>(`/firewall/templates/${id}/apply`, {
      targets,
      replace,
    }),
};

/* ---------------------------------------------------------------------------
   SSH 登录安全
   --------------------------------------------------------------------------- */

export const sshApi = {
  /**
   * 概览：日志源、失败排行、fail2ban 状态与当前策略。
   *
   * 后端对「读日志 + 聚合」这一轮有 2 分钟缓存（多人同时打开时只采一次）。
   * `refresh = true` 绕过它强制重采 —— 只给页面上的「刷新 / 立即检测」用，
   * 普通轮询走缓存即可。
   */
  overview: (hours?: number, refresh?: boolean) =>
    get<SshOverview>('/ssh/overview', {
      params: { ...(hours ? { hours } : {}), ...(refresh ? { refresh: 1 } : {}) },
    }),
  /** 失败来源明细 */
  failures: (hours = 24, minCount = 1) =>
    get<{
      source: SshLogSource;
      since: number;
      generated_at: number;
      summary: SshSummary;
      top_users: Array<{ user: string; count: number }>;
      failures: SshFailureRow[];
    }>('/ssh/failures', { params: { hours, min_count: minCount } }),
  /** 成功登录记录（面板每次检查时落库） */
  logins: (limit = 100) =>
    get<{ logins: SshLoginRow[]; known_ips: number }>('/ssh/logins', {
      params: { limit },
    }),

  /* ---- 已知 IP（消掉「陌生 IP 登录」告警）---- */
  knownIps: () => get<SshKnownIp[]>('/ssh/known-ips'),
  trustIp: (ip: string, note = '') => post<{ ok: boolean }>('/ssh/known-ips', { ip, note }),
  forgetIp: (ip: string) =>
    del<{ ok: boolean; removed: number }>(`/ssh/known-ips/${encodeURIComponent(ip)}`),

  /* ---- fail2ban ---- */
  fail2ban: () => get<Fail2banStatus>('/ssh/fail2ban'),
  ban: (jail: string, ip: string) =>
    post<{ ok: boolean; detail: string; jail: string; ip: string }>('/ssh/fail2ban/ban', {
      jail,
      ip,
    }),
  unban: (jail: string, ip: string) =>
    post<{ ok: boolean; detail: string; jail: string; ip: string }>(
      '/ssh/fail2ban/unban',
      { jail, ip },
    ),
  /** 自定义封禁策略：写 /etc/fail2ban/jail.d/panel-<jail>.local 并 reload */
  saveJail: (body: { jail: string; maxretry: number; findtime: number; bantime: number }) =>
    put<{ ok: boolean; path: string; config: string; detail: string }>(
      '/ssh/fail2ban/jail',
      body,
    ),

  /* ---- 策略与手动检测 ---- */
  /** 只读告警策略（ssh.view；不返回本机日志报告等宿主机数据） */
  policy: () => get<{ policy: SshPolicy }>('/ssh/policy'),
  savePolicy: (policy: SshPolicy) =>
    put<{ policy: SshPolicy }>('/ssh/policy', policy),
  check: () => post<SshCheckResult>('/ssh/check'),
};

/* ---- 受管主机 + 多机聚合 ---- */
/* ---- 虚拟机重装系统（用 Cloud-Init 模板重建系统盘）---- */
export const vmReinstallApi = {
  /** 同节点上可作为重装来源的模板 */
  templates: (node: string) =>
    get<{ templates: ReinstallTemplate[] }>(`/vms/${node}/reinstall-templates`),
  /**
   * 这台机器当前在用的网络配置。重装默认沿用它而不是掉回 DHCP —— 原地址写在
   * PVE 的 `ipconfigN` 里，只有后端读得到（列表接口不带 config）。
   */
  network: (node: string, vmid: number) =>
    get<ReinstallNetwork>(`/vms/${node}/${vmid}/reinstall/network`),
  /**
   * 提交重装。**立即返回作业** —— 复制系统盘那几分钟在服务端后台跑，
   * 进度与结果从 `jobs()` 拿，所以这里不需要长超时。
   */
  run: (node: string, vmid: number, body: VmReinstallBody) =>
    post<{ job: ReinstallJob }>(`/vms/${node}/${vmid}/reinstall`, body),
  /**
   * 重装作业列表（管理员看全部，其他人只看自己提交的）。
   * 全局通知器轮询它来决定要不要弹「成功 / 失败」提示。
   */
  jobs: () => get<{ jobs: ReinstallJob[] }>('/vms/reinstall-jobs'),
};

/* ---- 虚拟机导入 / 导出（VMware 互操作）---- */
export const vmTransferApi = {
  /** 可导入的文件 + 可作为导入源的存储 */
  importSources: (node: string, connectionId?: string) =>
    get<{ storages: ImportStorage[]; sources: ImportSource[] }>('/vms/import/sources', {
      params: { node },
      ...scoped(connectionId),
    }),
  /** 上传 OVA / OVF / VMDK / QCOW2 到存储的 import 内容 */
  uploadImport: (
    params: { node: string; storage: string },
    file: File,
    onProgress?: (percent: number) => void,
    /* 目标节点可能属于另一套 PVE：node 在 multipart 里，后端依赖看不到它 */
    connectionId?: string,
  ) => {
    const fd = new FormData();
    fd.append('node', params.node);
    fd.append('storage', params.storage);
    fd.append('file', file);
    return upload<{ volume: string; name: string; storage: string }>(
      '/vms/import/upload',
      fd,
      onProgress,
      scoped(connectionId),
    );
  },
  /** 读 OVF/OVA 元数据（PVE 解析，面板只透传） */
  inspectImport: (body: {
    node: string;
    storage: string;
    volume: string;
  }, connectionId?: string) => post<ImportMetadata>('/vms/import/inspect', body, scoped(connectionId)),
  /** 按元数据建机（磁盘用 import-from 拉进来） */
  createImport: (body: {
    node: string;
    storage: string;
    volume: string;
    target_storage: string;
    name?: string;
    vmid?: number | null;
    memory?: number | null;
    cores?: number | null;
    bridge?: string;
    /** 留空 = 沿用 OVF 里的型号（裸磁盘镜像则用 virtio） */
    net_model?: string;
    /** 留空 = 跟随 OVF（PVE 元数据里磁盘键的前缀：ide / scsi / sata） */
    bus?: string;
    /** 留空 = 跟随 OVF：PVE 只给总线、给不出控制器型号，后端按「BIOS → lsi、
        UEFI → virtio-scsi」选最可能的那个；也可以显式写具体型号覆盖 */
    scsihw?: string;
    /** 目标磁盘格式；ZFS 存储要用 raw */
    disk_format?: string;
    /** '' = 跟随 OVF（PVE 从 `vmw:Config firmware` 解析，UEFI 会给 bios=ovmf）；
        也可以显式写 seabios（传统 BIOS）/ ovmf（UEFI）覆盖它 */
    firmware?: string;
    /** 不设会退回 qemu64（缺 x86-64-v2），新发行版起不来 */
    cpu?: string;
    /** '' = 保持镜像原有配置；dhcp / static */
    ip_mode?: string;
    ip?: string;
    gateway?: string;
    dns?: string;
    ci_user?: string;
    ci_password?: string;
    ssh_keys?: string;
    /** 导入完成后是否立即启动（前端在建机任务结束后调电源接口） */
    start?: boolean;
  }, connectionId?: string) =>
    post<{
      task: string;
      vmid: number;
      node: string;
      warnings: ImportWarning[];
      disks: Record<string, string>;
    }>('/vms/import', body, scoped(connectionId)),

  /**
   * 删掉一个已上传的导入文件。参数走 query —— 有些代理会剥掉 DELETE 的请求体。
   * 普通用户只能删自己上传的（后端按归属判定），管理员不受限。
   */
  /** 导入任务的真实进度（从 PVE 任务日志里解析） */
  importProgress: (upid: string, node: string, connectionId?: string) =>
    get<{ percent: number; transferred: string; total: string; lines: number }>(
      `/vms/import/progress?upid=${encodeURIComponent(upid)}&node=${encodeURIComponent(node)}`,
      scoped(connectionId),
    ),

  deleteImportSource: (node: string, storage: string, volume: string, connectionId?: string) =>
    del<{ ok: boolean }>(
      `/vms/import/source?node=${encodeURIComponent(node)}&storage=${encodeURIComponent(storage)}&volume=${encodeURIComponent(volume)}`,
      scoped(connectionId),
    ),

  /** 启动导出作业（仅关机可导出） */
  startExport: (
    node: string,
    vmid: number,
    body: { format: string; storage: string; name?: string },
    connectionId?: string,
  ) =>
    post<{ job: ExportJob }>(
      `/vms/${node}/${vmid}/export`,
      body,
      scoped(connectionId),
    ),
  exports: () => get<{ jobs: ExportJob[] }>('/vms/exports'),
  getExport: (id: string) => get<{ job: ExportJob }>(`/vms/exports/${id}`),
  deleteExport: (id: string) => del<{ ok: boolean }>(`/vms/exports/${id}`),
  /** 产物下载直链（浏览器直接打开，鉴权走 Cookie） */
  exportDownloadUrl: (id: string, file: string) =>
    `/api/vms/exports/${id}/download?file=${encodeURIComponent(file)}`,
  /** 全部产物打成一个压缩包的直链（同一次导出不止一个文件时用） */
  exportArchiveUrl: (id: string) => `/api/vms/exports/${id}/archive`,
};

export const sshFleetApi = {
  hosts: () => get<SshHost[]>('/ssh/hosts'),
  createHost: (body: Record<string, unknown>) =>
    post<{ host: SshHost }>('/ssh/hosts', body),
  updateHost: (id: string, body: Record<string, unknown>) =>
    put<{ host: SshHost }>(`/ssh/hosts/${id}`, body),
  deleteHost: (id: string) => del<{ ok: boolean; removed: number }>(`/ssh/hosts/${id}`),
  testHost: (id: string) =>
    post<{ host: SshHost; result: SshHostTestResult }>(`/ssh/hosts/${id}/test`),
  /**
   * 指派受管主机的归属（管理员）。``username`` 留空 = 收回，
   * 收回后这台主机只有管理员可见。
   *
   * ``reason`` 只进审计：主机改派会连带改变 SSH 安全 / 基线 / 端口 / 登录审计
   * 四套数据的可见范围，事后要能答「为什么把这台主机交出去」。
   */
  assignOwner: (id: string, username: string, reason?: string) =>
    put<{ ok: boolean; host_id: string; owner: string; previous?: string | null }>(
      `/ssh/hosts/${id}/owner`,
      { username, ...(reason ? { reason } : {}) },
    ),
  /**
   * 确认并记住主机指纹（首次连接后必须做一次）。
   *
   * `force = true` 是「重新信任」：实际指纹与库里记录不一致时（主机重装 / 轮换过
   * SSH 主机密钥），管理员确认无误后用实际指纹覆盖记录；返回值里带被覆盖的旧指纹。
   */
  trustHost: (id: string, force = false) =>
    post<{
      host: SshHost;
      ok: boolean;
      fingerprint: string;
      /** 被覆盖的旧指纹（首次信任时为空） */
      previous?: string;
      /** 是否真的更新了记录（指纹本来就一致时为 false） */
      changed?: boolean;
      detail?: string;
    }>(`/ssh/hosts/${id}/trust`, undefined, force ? { params: { force: true } } : undefined),

  /**
   * 多机概览。一轮要 SSH 每台主机，后端因此有 2 分钟缓存；
   * `refresh = true` 绕过去强制重采（页面「刷新 / 立即检测」用）。
   */
  overview: (hours?: number, refresh?: boolean) =>
    get<FleetOverview>('/ssh/fleet', {
      params: { ...(hours ? { hours } : {}), ...(refresh ? { refresh: 1 } : {}) },
    }),
  failures: (hostId: string, hours = 24, minCount = 1) =>
    get<{
      source: SshLogSource;
      summary: SshSummary;
      top_users: Array<{ user: string; count: number }>;
      failures: SshFailureRow[];
    }>(`/ssh/fleet/${hostId}/failures`, {
      params: { hours, min_count: minCount },
    }),
  /** 某台主机（本机或受管主机）的成功登录记录与已知 IP 数量 */
  hostLogins: (hostId: string, limit = 100) =>
    get<{ logins: SshLoginRow[]; known_ips: number }>(
      `/ssh/hosts/${encodeURIComponent(hostId)}/logins`,
      { params: { limit } },
    ),
  /** 某台主机的已知 IP 列表 */
  hostKnownIps: (hostId: string) =>
    get<SshKnownIp[]>(`/ssh/hosts/${encodeURIComponent(hostId)}/known-ips`),
  hostTrustIp: (hostId: string, ip: string, note = '') =>
    post<{ ok: boolean }>(`/ssh/hosts/${encodeURIComponent(hostId)}/known-ips`, {
      ip,
      note,
    }),
  hostForgetIp: (hostId: string, ip: string) =>
    del<{ ok: boolean; removed: number }>(
      `/ssh/hosts/${encodeURIComponent(hostId)}/known-ips/${encodeURIComponent(ip)}`,
    ),
  ban: (hostId: string, jail: string, ip: string) =>
    post<{ ok: boolean; detail: string }>(`/ssh/fleet/${hostId}/fail2ban/ban`, { jail, ip }),
  unban: (hostId: string, jail: string, ip: string) =>
    post<{ ok: boolean; detail: string }>(`/ssh/fleet/${hostId}/fail2ban/unban`, {
      jail,
      ip,
    }),
  saveJail: (
    hostId: string,
    body: { jail: string; maxretry: number; findtime: number; bantime: number },
  ) =>
    put<{ ok: boolean; path: string; config: string; detail: string }>(
      `/ssh/fleet/${hostId}/fail2ban/jail`,
      body,
    ),
};

/* ---- 面板 SSH 密钥对 ----
   面板下发虚拟机时用它把公钥写进 cloud-init。私钥加密落库、永不回传，
   所以只有两个动作：看公钥、轮换。 */
export const sshPanelKeyApi = {
  state: () => get<PanelKeyState>('/ssh/panel-key'),
  /**
   * 轮换密钥对。**旧公钥立即失效** —— 已用它接入的机器会连不上，
   * 返回里的 `affected` 就是这些机器的数量。
   */
  rotate: () =>
    post<{ ok: boolean; key: PanelKeyState; affected: number }>(
      '/ssh/panel-key/rotate',
    ),
};

/* ---- 面板本机（导入 / 移出）----
   本机默认不在管控范围内。state() 特意**不要求已导入** —— 否则未导入时前端
   连「该不该显示导入按钮」都问不出来。 */
export const sshLocalApi = {
  state: () => get<LocalHostState>('/ssh/local'),
  /** 导入本机（需要二次确认，后端会校验 step-up） */
  importLocal: () => post<{ ok: boolean; local: LocalHostState }>('/ssh/local'),
  /** 移出本机；不删已有数据，只是不再采集 */
  removeLocal: () => del<{ ok: boolean; local: LocalHostState }>('/ssh/local'),
};

/* ---------------------------------------------------------------------------
   主机登录审计
   --------------------------------------------------------------------------- */

export const hostAuditApi = {
  hosts: () => get<HostAuditHost[]>('/host-audit/hosts'),
  logins: (hostId = 'local', kind: 'success' | 'failed' = 'success', limit = 200) =>
    get<HostLoginsResult>('/host-audit/logins', {
      params: { host_id: hostId, kind, limit },
    }),
  sudo: (hostId = 'local', hours = 24) =>
    get<HostSudoResult>('/host-audit/sudo', { params: { host_id: hostId, hours } }),
  cursors: () => get<HostAuditCursor[]>('/host-audit/cursors'),
  importNow: (hostId?: string) =>
    post<{ hosts: number; imported: number; details: Array<{ host: string; ok: boolean; imported?: number; error?: string }> }>(
      '/host-audit/import',
      undefined,
      hostId ? { params: { host_id: hostId } } : undefined,
    ),
  vm: (node: string, vmid: number, hours = 24, connectionId?: string) =>
    get<VmAuditResult>(`/host-audit/vm/${node}/${vmid}`, {
      params: { hours },
      ...scoped(connectionId),
    }),
  actions: () => get<Record<string, string>>('/host-audit/actions'),
};

/* ---------------------------------------------------------------------------
   安全基线（面板所在主机的体检与一键加固）
   --------------------------------------------------------------------------- */

export const baselineApi = {
  /** 可体检的服务器清单（本机 + 受管主机）；不触发体检 */
  targets: () => get<{ hosts: BaselineHost[] }>('/baseline/targets'),
  /**
   * 全平台总览：并发体检所有服务器，只回摘要（最需要处理的排最前）。
   *
   * 后端对这份报告有一层 2 分钟的 TTL 缓存（同一时刻的重复打开只跑一轮体检），
   * `refresh` = 绕过缓存强制重新体检 —— 页面上的「重新体检」用它。
   *
   * `stale` = 有旧值（哪怕已过期）就先返回、真扫放到后台 —— 首页工作台用它：
   * 一轮体检要 SSH 每台主机（实测 3 秒，主机不可达时几十秒），不该让首页等着。
   * 体检报告**不要**传这个参数，那边要的是准确数据。
   */
  fleet: (refresh = false, stale = false) =>
    get<BaselineFleetReport>(
      refresh
        ? '/baseline/fleet?refresh=1'
        : stale
          ? '/baseline/fleet?stale=1'
          : '/baseline/fleet',
    ),
  /**
   * 流式体检（SSE）：每台一完成就推一条事件。
   *
   * 「重新体检」按钮走这条 —— 不必等整轮跑完就能逐台看到结果（边到边渲染）。
   * 跑完后端照样把结果落库，所以下一次打开页面读的仍是快照。
   */
  fleetStream: (
    onEvent: (
      event: InspectionStreamEvent<BaselineHostSummary, BaselineFleetTotals>,
    ) => void,
    signal?: AbortSignal,
  ) =>
    streamSse<InspectionStreamEvent<BaselineHostSummary, BaselineFleetTotals>>(
      '/baseline/fleet/stream',
      {},
      onEvent,
      signal,
    ),
  /** 巡检趋势（按小时桶）；hostId 留空 = 全平台趋势 */
  history: (hostId = '', days = 30) =>
    get<InspectionTrend>(
      `/baseline/history?days=${days}${hostId ? `&host_id=${encodeURIComponent(hostId)}` : ''}`,
    ),
  /** 单台服务器的完整体检报告（hostId 为 local 或受管主机 id） */
  /**
   * 单台服务器的完整体检报告（hostId 为 local 或受管主机 id）。
   *
   * 后端对单机报告也有一层短 TTL 缓存（「几台主机来回看」不该每台都重开一条
   * SSH），所以页面上的「扫描」必须传 `refresh` —— 否则按钮转一圈，拿回来的
   * 还是缓存里那份旧报告。
   */
  host: (hostId: string, refresh = false) =>
    get<BaselineReport>(
      `/baseline/hosts/${encodeURIComponent(hostId)}${refresh ? '?refresh=1' : ''}`,
    ),
  /** 本机完整报告（等价于 host('local')，保留给「只看面板本机」的场景） */
  report: (refresh = false) =>
    get<BaselineReport>(refresh ? '/baseline/report?refresh=1' : '/baseline/report'),
  /** 单项加固（改动服务器配置，需 baseline.manage + 二次确认） */
  fix: (key: string, hostId = 'local') =>
    post<BaselineFixResult>('/baseline/fix', { key, host_id: hostId }),
  /** 批量加固；keys 为空时自动挑出所有可安全自动处理的失败项 */
  fixAll: (hostId = 'local', keys: string[] = []) =>
    post<BaselineFixAllResult>('/baseline/fix-all', { host_id: hostId, keys }),
};

/* ---------------------------------------------------------------------------
   端口 / 进程异常检测
   --------------------------------------------------------------------------- */

export const portsApi = {
  /** 可巡检的服务器清单；不触发巡检 */
  hosts: () => get<{ hosts: BaselineHost[] }>('/ports/hosts'),
  /**
   * 全平台总览（最需要看的排最前）。
   *
   * 后端对这份报告有一层 2 分钟的 TTL 缓存（同一时刻的重复打开只跑一轮巡检），
   * `refresh` = 绕过缓存强制重新巡检 —— 页面上的「重新巡检」用它。
   *
   * `stale` = 有旧值就先返回、真扫放到后台（与安全基线同一条通路，上限 15 分钟）。
   * 页面上走的是这条：这一屏是每台主机一行摘要，不该让人为它干等一轮 SSH。
   * 「重新巡检」按钮仍然传 `refresh`，不走这里。
   */
  overview: (refresh = false, stale = false) =>
    get<PortOverview>(
      refresh
        ? '/ports/overview?refresh=1'
        : stale
          ? '/ports/overview?stale=1'
          : '/ports/overview',
    ),
  /**
   * 流式巡检（SSE）：每台一完成就推一条事件。
   *
   * 「重新巡检」按钮走这条（与安全基线同一套）；跑完后端照样落库。
   */
  overviewStream: (
    onEvent: (event: InspectionStreamEvent<PortHostSummary, PortFleetTotals>) => void,
    signal?: AbortSignal,
  ) =>
    streamSse<InspectionStreamEvent<PortHostSummary, PortFleetTotals>>(
      '/ports/overview/stream',
      {},
      onEvent,
      signal,
    ),
  /** 巡检趋势（按小时桶）；hostId 留空 = 全平台趋势 */
  history: (hostId = '', days = 30) =>
    get<InspectionTrend>(
      `/ports/history?days=${days}${hostId ? `&host_id=${encodeURIComponent(hostId)}` : ''}`,
    ),
  /**
   * 单台服务器详情（监听端口 + 可疑进程）。
   *
   * 与 `baselineApi.host` 同理：后端有短 TTL 缓存，「巡检」按钮要传 `refresh`。
   */
  host: (hostId: string, refresh = false) =>
    get<PortReport>(
      `/ports/hosts/${encodeURIComponent(hostId)}${refresh ? '?refresh=1' : ''}`,
    ),
  /** 手动结束一条已巡检出的可疑进程（后端会再次核对 PID 与进程名） */
  killProcess: (hostId: string, pid: number, name: string) =>
    post<{ ok: boolean; pid: number; name: string }>(
      `/ports/hosts/${encodeURIComponent(hostId)}/processes/${pid}/kill?name=${encodeURIComponent(name)}`,
      {},
    ),
  policy: () => get<{ policy: PortPolicy }>('/ports/policy'),
  savePolicy: (policy: PortPolicy) =>
    put<{ policy: PortPolicy }>('/ports/policy', policy),
  /** 立即巡检并按策略推送告警 */
  check: () =>
    post<{ fired: number; items: unknown[] }>('/ports/check', {}),

  /* ---- 人工处置：确认 / 忽略 / 加白 ---- */
  dispositions: {
    list: (hostId: string) =>
      get<{ host_id: string; items: PortDispositionItem[] }>(
        `/ports/dispositions?host_id=${encodeURIComponent(hostId)}`,
      ),
    create: (body: {
      host_id: string;
      fingerprint: string;
      action: 'ack' | 'ignore' | 'whitelist';
      note?: string;
      ttl_days?: number | null;
      detail?: Record<string, unknown>;
    }) => post<{ record: PortDisposition; policy: PortPolicy }>('/ports/dispositions', body),
    remove: (hostId: string, fingerprint: string) =>
      del<{ deleted: boolean }>(
        `/ports/dispositions?host_id=${encodeURIComponent(hostId)}&fingerprint=${encodeURIComponent(fingerprint)}`,
      ),
  },
};

/* ---------------------------------------------------------------------------
   应急响应：虚拟机隔离
   --------------------------------------------------------------------------- */

export interface QuarantineInput {
  snapshot?: boolean;
  cut_network?: boolean;
  /** none 只断网 / shutdown 优雅关机 / stop 强制关机 */
  power_action?: 'none' | 'shutdown' | 'stop';
  protect?: boolean;
  note?: string;
}

export interface QuarantineReleaseInput {
  restore_network?: boolean;
  unprotect?: boolean;
  power_on?: boolean;
  note?: string;
}

export const isolationApi = {
  /** 面板登记过的隔离清单（最近的排前面）—— 刷新页面后仍能看到的那些 */
  list: () =>
    get<{ items: QuarantineRecord[]; count: number }>('/isolation'),
  /**
   * 当前隔离状态（断了几张网卡、是否保护、有哪些取证快照）。
   *
   * ``connectionId`` 是**硬指定**：隔离接口和虚拟机详情同属
   * ``/vms/{node}/{vmid}/...`` 的单机语义，节点名只在那台 PVE 上有效。不带就会
   * 落到「顶栏作用域 / 当前连接」，在另一套集群上做隔离时 PVE 会把节点名当主机名
   * 去解析（``hostname lookup 'node02' failed``）。
   */
  status: (node: string, vmid: number, connectionId?: string) =>
    get<QuarantineStatus>(`/vms/${node}/${vmid}/quarantine`, scoped(connectionId)),
  /** 一键隔离（需 vm.isolate + 二次确认） */
  quarantine: (
    node: string,
    vmid: number,
    body: QuarantineInput,
    connectionId?: string,
  ) =>
    post<QuarantineResult>(
      `/vms/${node}/${vmid}/quarantine`,
      body,
      scoped(connectionId),
    ),
  /** 解除隔离 */
  release: (
    node: string,
    vmid: number,
    body: QuarantineReleaseInput,
    connectionId?: string,
  ) =>
    post<QuarantineResult>(
      `/vms/${node}/${vmid}/quarantine/release`,
      body,
      scoped(connectionId),
    ),
};

/* ---------------------------------------------------------------------------
   备份防护（防删 / 防篡改核对）
   --------------------------------------------------------------------------- */

export const protectedBackupsApi = {
  list: (verify = false) =>
    get<ProtectedBackupList>('/backups/protected', { params: { verify } }),
  protect: (body: {
    node: string;
    storage: string;
    volid: string;
    vmid?: number | null;
    note?: string;
  }, connectionId?: string) => post<{ ok: boolean; detail: string }>(
    '/backups/protected',
    body,
    scoped(connectionId),
  ),
  /* connectionId：同一 volid 在两套集群上都存在时用它精确到那一条 */
  unprotect: (volid: string, connectionId?: string) =>
    del<{ ok: boolean; detail: string }>('/backups/protected', {
      params: { volid, ...(connectionId ? { connection_id: connectionId } : {}) },
    }),
  verify: (push = true) =>
    post<ProtectedVerifyResult>('/backups/protected/verify', {}, { params: { push } }),
};

/* ---------------------------------------------------------------- AI 排查助手 */
/* ---------------------------------------------------------------- 统一处置 */
/**
 * 预览 → 确认 → 执行。
 *
 * 预览只读（不必二次确认）；执行是写操作，后端会要求二次确认 —— 命中时
 * axios 拦截器自动弹框并重放原请求，业务代码不用自己处理。
 */
export const remediationApi = {
  actions: () => get<{ actions: RemediationAction[] }>('/remediation/actions'),
  preview: (action: string, params: Record<string, unknown>) =>
    post<RemediationPreview>('/remediation/preview', { action, params }),
  apply: (action: string, params: Record<string, unknown>) =>
    post<RemediationResult>('/remediation/apply', { action, params }),
};

/**
 * SSE 流式 POST 的公共实现（一次性排查与会话消息共用）。
 *
 * 用 POST + `fetch` 读 `ReadableStream` 而不是 `EventSource` —— 后者只能发 GET，
 * 而这里要传 body。事件格式是 SSE（`data: {json}\n\n`），所以还要自己切帧：
 * 网络分片不保证落在事件边界上。
 */
async function streamSse<T>(
  path: string,
  body: Record<string, unknown>,
  onEvent: (event: T) => void,
  signal?: AbortSignal,
  method: 'POST' | 'GET' = 'POST',
): Promise<void> {
  const base = import.meta.env.VITE_API_BASE || '/api';

  /*
   * 读超时：后端每 15 秒发一条 SSE 注释帧（`: ping`）保活，所以正常情况下
   * 45 秒收不到任何字节就是真的断了（上游挂死 / 代理掐连接）。以前这里只有
   * `await reader.read()`，断了也永远等下去，界面一直转圈、没有任何提示。
   * 自己的 AbortController 与调用方传进来的（用户点「终止」）串起来。
   */
  const controller = new AbortController();
  if (signal) {
    if (signal.aborted) controller.abort(signal.reason);
    else
      signal.addEventListener(
        'abort',
        () => controller.abort(signal.reason),
        { once: true },
      );
  }
  let lastChunkAt = Date.now();
  const watchdog = window.setInterval(() => {
    if (Date.now() - lastChunkAt > 45_000) {
      controller.abort(new Error('服务端 45 秒没有返回数据，连接可能已中断，请重试'));
    }
  }, 5_000);

  let resp: Response;
  try {
    resp = await fetch(`${base}${path}`, {
      method,
      headers:
        method === 'POST'
          ? {
              'Content-Type': 'application/json',
              // 这条是手写 fetch，不经过 axios 的请求拦截器，CSRF 头必须自己补上 ——
              // 漏掉会被后端直接拒（"请求缺少 CSRF 校验信息"）。
              [CSRF_HEADER]: readCsrfToken(),
            }
          : {},
      credentials: 'include',
      // GET 不能带 body：某些代理会直接拒掉带正文的 GET 请求
      ...(method === 'POST' ? { body: JSON.stringify(body) } : {}),
      signal: controller.signal,
    });
  } catch (err) {
    window.clearInterval(watchdog);
    if (controller.signal.reason instanceof Error) throw controller.signal.reason;
    throw err;
  }

  if (!resp.ok) {
    // 后端把可预期的失败放在 detail 里（没配模型、越权、上游报错）
    let message = `HTTP ${resp.status}`;
    try {
      const payload = await resp.json();
      if (payload?.detail) message = String(payload.detail);
    } catch {
      /* 不是 JSON 就用状态码 */
    }
    window.clearInterval(watchdog);
    throw new Error(message);
  }
  if (!resp.body) {
    window.clearInterval(watchdog);
    throw new Error('当前浏览器不支持流式响应');
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      lastChunkAt = Date.now();
      buffer += decoder.decode(value, { stream: true });

      const frames = buffer.split('\n\n');
      buffer = frames.pop() ?? ''; // 最后一段可能不完整，留到下一轮
      for (const frame of frames) {
        const line = frame.trim();
        // 后端的心跳帧（`: ping`）不是 data 事件，直接忽略即可
        if (!line.startsWith('data:')) continue;
        try {
          onEvent(JSON.parse(line.slice(5).trim()) as T);
        } catch {
          /* 坏帧跳过，不能让一行解析失败中断整次排查 */
        }
      }
    }
  } catch (err) {
    // 读超时是我们自己 abort 的：把原因变成可读错误，而不是 DOMException
    if (controller.signal.aborted && controller.signal.reason instanceof Error) {
      throw controller.signal.reason;
    }
    throw err;
  } finally {
    window.clearInterval(watchdog);
  }
}

/** 一张虚拟机授权（租约）：范围、时长、动作额度都写在票面上，过期或撤销即失效 */
export interface VmAiLease {
  id: string;
  username: string;
  connection_id: string;
  node: string;
  vmid: number;
  vm_name: string;
  guest_type: 'qemu' | 'lxc' | string;
  /** 可读目录 */
  fs_ro: string[];
  /** 可写目录（空 = 只读授权） */
  fs_rw: string[];
  /** 允许重启的 systemd 单元 */
  units: string[];
  risk_max: number;
  risk_label: string;
  minutes: number;
  expires_at: number;
  /** 剩余秒数（后端按当前时间算好，前端不用本地时钟去推） */
  remaining: number;
  status: 'active' | 'revoked' | 'expired' | string;
  reason: string;
  /** 授权时自动打的快照名（存储不支持时为空） */
  snapshot: string;
  actions_used: number;
  actions_max: number;
  created: number;
  revoke_reason: string;
  writable: boolean;
  /** 客户机系统：决定路径语义与命令白名单 */
  os_type: 'linux' | 'windows' | string;
  /** PVE 标签（策略按它生效，例如 prod 禁写） */
  tags: string[];
  /**
   * standard = 客户机内装了 diagd（有 CPU/内存上限、可终止）；
   * compat = 没装，隔离只靠服务端白名单
   */
  mode: 'standard' | 'compat' | string;
  /** 高危动作是否要求两名用户分别批准 */
  double_approve: boolean;
  /** 策略命中说明（例如「标签命中禁止写入：prod」） */
  policy_note: string;
  /**
   * 授权级别：read 只读 / write 受限变更（目录 + 服务清单）/
   * ops 运维授权（整机 shell，可装软件，逐条审批 + 不可回滚黑名单）
   */
  access: 'read' | 'write' | 'ops' | string;
  /** 后端给的级别中文名，前端未命中词条时兜底显示 */
  access_label: string;
}

/** 虚拟机授权策略（管理员可改） */
export interface VmAiPolicy {
  max_minutes: number;
  double_approve: boolean;
  /** 带这些标签的机器不允许授予写权限 */
  deny_write_tags: string[];
  auto_snapshot: boolean;
  keep_snapshot_hours: number;
  /** 是否允许签发运维授权（整机 shell）。关掉后只能签只读/受限变更 */
  allow_ops: boolean;
}

/** 可授权的虚拟机（当前连接） */
export interface VmAiTarget {
  node: string;
  vmid: number;
  name: string;
  guest_type: 'qemu' | 'lxc';
  status: string;
  /** 所属 PVE 连接：统一授权要靠它把主机与虚拟机对上 */
  connection_id?: string;
}

/** 统一授权的虚拟机部分 */
export interface AiAuthorizationVmGrant {
  node: string;
  vmid: number;
  connection_id?: string;
  vm_name?: string;
  guest_type?: string;
  access: 'read' | 'write' | 'ops';
  minutes?: number;
  actions_max?: number;
  fs_ro?: string[];
  fs_rw?: string[];
  units?: string[];
  reason?: string;
}

/** 一次确认同时处理两条通道 */
export interface AiAuthorizationGrantInput {
  conversation_id?: string;
  host_id?: string;
  host_name?: string;
  /** 期望的主机通道状态 */
  host: boolean;
  /** 主机命令级别：read 只读，write 允许提议写命令 */
  exec_access?: 'read' | 'write';
  /** 期望的虚拟机通道状态；false 会撤销该目标上仍生效的票 */
  vm: boolean;
  vm_grant?: AiAuthorizationVmGrant;
  /** 已有不同级别 / 范围票据时，是否在同一动作里撤销并重签 */
  replace_existing?: boolean;
}

export interface AiAuthorizationGrantResult {
  conversation: AiConversation;
  host: {
    authorized: boolean;
    scope: 'session' | string;
    access: 'read' | 'write' | string;
  };
  lease: VmAiLease | null;
  reused: boolean;
  /** 被替换掉的旧票（同一动作里已撤销） */
  replaced: VmAiLease | null;
  /** 因取消虚拟机通道而撤销的票 */
  revoked: VmAiLease | null;
  warnings: string[];
}

export interface AiAuthorizationRevokeResult {
  host_updated: boolean;
  lease: VmAiLease | null;
  kill?: { ok: boolean; output: string };
}

/** 一条虚拟机内动作的流水：做了啥、被判了什么风险、结果与可回滚点 */
export interface VmAiAction {
  id: string;
  lease_id: string;
  username: string;
  seq: number;
  tool: string;
  target: string;
  risk: number;
  risk_label: string;
  verdict: 'allow' | 'deny' | 'error' | string;
  ok: boolean;
  exitcode: number;
  output: string;
  diff: string;
  backup: string;
  elapsed_ms: number;
  created: number;
}

export const aiApi = {
  /** 全局模型配置（仅管理员；密钥只回传「配没配」与打码值） */
  config: () => get<AiConfig>('/ai/config'),

  /**
   * 我自己的模型（外加平台共享的只读项）。
   *
   * 和 ``config`` 的区别不只是权限：普通用户**根本看不到**别人配了什么 ——
   * 每条模型背后是某个人的 API key，看得见就等于能拿去用。
   */
  myProviders: () => get<AiMyProviders>('/ai/my-providers'),

  saveMyProviders: (payload: {
    providers: Record<string, unknown>[];
    /** 个人设置：记在**这个人**名下，不改平台默认值 */
    hours?: number;
    token_budget?: number;
    /** 回复字数上限的两个档位（自由对话 / 预案） */
    reply_chars_terse?: number;
    reply_chars_deep?: number;
  }) => put<AiMyProviders>('/ai/my-providers', payload),

  /** 保存配置。api_key 留空 = 沿用旧密钥，api_key_clear = 清除 */
  saveConfig: (payload: Record<string, unknown>) => put<AiConfig>('/ai/config', payload),

  /**
   * 用表单当前值测连通性（不必先保存）；密钥留空则回退到已存的那一份。
   *
   * ``note``：连得上、但有话要说（例如推理模型只输出了思考过程就被测试的预算
   * 截断）。它是**成功**的附加说明，不是错误。
   */
  testProvider: (provider: Record<string, unknown>) =>
    post<{ ok: boolean; model: string; reply: string; note?: string }>('/ai/config/test', {
      provider,
    }),

  /**
   * 可排查的主机 + 助手可用状态（区分「没配模型」与「可以排查」）。
   *
   * 后端已按「运行中 + 已纳管 + Guest Agent + cloud-init + 虚拟机」五项
   * 与运算筛过；`excluded` 只给计数与原因，用来解释列表为什么变短。
   */
  targets: () => get<AiTargetsResponse>('/ai/targets'),

  /** 已接入的模型清单（不含密钥，普通用户可见，用于页面上的状态条） */
  models: () => get<AiModelsResponse>('/ai/models'),

  /**
   * 助手能力说明：工具清单 + 边界。
   *
   * 清单由后端从工具表实时生成，不是手写文档 —— 加一个工具、改一条描述，
   * 说明页立刻跟着变，不会出现"文档说能做，代码其实做不了"。
   */
  capabilities: () => get<AiCapabilities>('/ai/capabilities'),

  /**
   * 终端连接前的自检：权限 / 主机归属 / SSH 可达。
   *
   * 为什么不让前端直接连 WebSocket 试：握手失败时浏览器**拿不到任何状态码**，
   * 「后端拒绝了」和「反向代理没转发 WebSocket」在界面上长得一模一样。
   * 先走一次普通 HTTP，才能把这两种情况分开说清楚。
   */
  terminalPreflight: (hostId: string) =>
    get<AiTerminalPreflight>(
      `/ai/terminal/preflight${hostId ? `?host_id=${encodeURIComponent(hostId)}` : ''}`,
    ),

  /**
   * 批准 / 拒绝 AI 提议的写命令（逐条确认）。
   *
   * 与排查是两条连接：排查挂在流式响应上等，这里用一次普通 POST 把它唤醒。
   *
   * ``done`` 才是「这一票让等待结束了吗」：高危动作需要**两个人**分别批准，
   * 第一票只记账（``ok: true, done: false``），后端还在等。界面必须据此保留
   * 审批卡 —— 当成成功收掉的话，用户会以为批完了，而后端一直到超时按拒绝处理。
   */
  approve: (approvalId: string, approved: boolean) =>
    post<{
      ok: boolean;
      done?: boolean;
      approved?: boolean;
      count?: number;
      required?: number;
    }>('/ai/approval', {
      approval_id: approvalId,
      approved,
    }),

  /* ------------------------------------------------ 虚拟机内排查（限时授权） */

  /** 可授权的虚拟机清单（后端已按归属过滤，且只含运行中的机器） */
  vmTargets: () => get<{ items: VmAiTarget[] }>('/ai/vm/targets'),

  /**
   * 选中机器后确认 Guest Agent 是否应答。
   * `ok: false` 表示这台机器没被纳管（未运行 / 未装 agent），不能签发授权。
   */
  vmAgent: (node: string, vmid: number) =>
    get<{ ok: boolean }>('/ai/vm/agent', { params: { node, vmid } }),

  /** 我的授权记录；管理员看全部 */
  vmLeases: () => get<{ items: VmAiLease[] }>('/ai/vm/leases'),

  /** 统一授权：一次确认同时处理主机命令与虚拟机票据 */
  authorizationGrant: (payload: AiAuthorizationGrantInput) =>
    post<AiAuthorizationGrantResult>('/ai/authorization/grant', payload),

  /** 续期虚拟机票据（不改变级别与范围） */
  authorizationRenew: (payload: { lease_id: string; minutes?: number }) =>
    post<{ lease: VmAiLease }>('/ai/authorization/renew', payload),

  /** 撤销统一授权：两条通道可分别撤或一次撤全部 */
  authorizationRevoke: (payload: {
    conversation_id?: string;
    host?: boolean;
    vm?: boolean;
    lease_id?: string;
    vm_grant?: { connection_id?: string; node: string; vmid: number };
    reason?: string;
  }) => post<AiAuthorizationRevokeResult>('/ai/authorization/revoke', payload),

  /** 仅同步会话的主机授权状态（切主机接续旧会话时关闭旧授权） */
  setExecAuthorization: (
    conversationId: string,
    payload: { enabled: boolean; exec_access?: 'read' | 'write' },
  ) =>
    post<{ conversation_id: string; allow_exec: number; exec_access: string }>(
      `/ai/conversations/${encodeURIComponent(conversationId)}/exec-authorization`,
      payload,
    ),

  /** 授权详情 + 完整动作流水（谁、改了什么、能不能回滚） */
  vmLease: (id: string) =>
    get<{ lease: VmAiLease; actions: VmAiAction[] }>(
      `/ai/vm/leases/${encodeURIComponent(id)}`,
    ),

  /**
   * 签发授权。写能力需要 ``ai.vm.write``，只读只需要 ``ai.vm.read``。
   * 同一台机器已有生效授权时后端直接复用（``reused``）——
   * 反复点授权不该刷出一堆票据，否则撤销时不知道撤哪张。
   */
  vmGrant: (payload: {
    node: string;
    vmid: number;
    vm_name?: string;
    guest_type?: string;
    connection_id?: string;
    fs_ro?: string[];
    fs_rw?: string[];
    units?: string[];
    /**
     * 授权级别。read 只看；write 只能改勾选目录 / 重启勾选服务；
     * ops 是整机运维授权（装软件、改任意配置），每一步变更仍需批准。
     */
    access?: 'read' | 'write' | 'ops';
    minutes?: number;
    actions_max?: number;
    reason?: string;
  }) => post<{ lease: VmAiLease; reused: boolean }>('/ai/vm/leases', payload),

  /** 撤销授权：下一次工具调用就会被拦下（执行前重读状态） */
  vmRevoke: (id: string, reason = '') =>
    post<{
      lease: VmAiLease;
      /** 是否成功终止了客户机内正在运行的命令（兼容模式下做不到） */
      kill?: { ok: boolean; output: string };
    }>(`/ai/vm/leases/${encodeURIComponent(id)}/revoke`, { reason }),

  /** 立即终止该授权在客户机内仍在运行的命令（不撤销授权本身） */
  vmKill: (id: string) =>
    post<{ ok: boolean; output: string }>(
      `/ai/vm/leases/${encodeURIComponent(id)}/kill`,
      {},
    ),

  /** 授权策略：管理员可改；普通用户读来展示（知道为什么写被禁） */
  vmPolicy: () => get<{ policy: VmAiPolicy; defaults: VmAiPolicy }>('/ai/vm/policy'),

  saveVmPolicy: (payload: Partial<VmAiPolicy>) =>
    put<{ policy: VmAiPolicy }>('/ai/vm/policy', payload),

  /** 客户机内受限执行器（diagd）的安装脚本 */
  vmDiagd: () => get<{ version: string; script: string; hint: string }>('/ai/vm/diagd'),

  /**
   * 回滚：按动作还原单个文件，或整机回到授权前打的快照。
   * 整机回滚会等 PVE 任务跑完再回话：ok=true 表示确认成功，pending=true 表示
   * 任务已提交但等待超时、结果未知，失败时 output 里是 PVE 给出的具体原因。
   */
  vmRollback: (
    id: string,
    payload: { action_id?: string; mode?: 'file' | 'snapshot' },
  ) =>
    post<{ ok: boolean; output: string; pending?: boolean }>(
      `/ai/vm/leases/${encodeURIComponent(id)}/rollback`,
      payload,
    ),

  /** 排查记录（工具调用明细的入口）。普通用户只看得到自己的 */
  sessions: (params: { limit?: number; offset?: number; host_id?: string } = {}) => {
    const search = new URLSearchParams();
    if (params.limit != null) search.set('limit', String(params.limit));
    if (params.offset != null) search.set('offset', String(params.offset));
    if (params.host_id) search.set('host_id', params.host_id);
    const qs = search.toString();
    return get<AiSessionPage>(`/ai/sessions${qs ? `?${qs}` : ''}`);
  },

  /** 单次排查的详情：会话 + 每一步工具调用 */
  sessionDetail: (id: string) =>
    get<AiSessionDetail>(`/ai/sessions/${encodeURIComponent(id)}`),

  /**
   * AI 用量统计（token 消耗）。
   *
   * 与记录页同一个归属口径：管理员看全平台，普通用户只看自己的 ——
   * 消耗是花在谁头上的成本，不该互相可见。
   */
  usage: (params: { days?: number; host_id?: string } = {}) => {
    const search = new URLSearchParams();
    if (params.days != null) search.set('days', String(params.days));
    if (params.host_id) search.set('host_id', params.host_id);
    const qs = search.toString();
    return get<AiUsageStats>(`/ai/usage${qs ? `?${qs}` : ''}`);
  },

  /** 跑一次排查（L1：只读解读）。要等一轮体检 + 一次模型推理 */
  inspect: (hostId: string, providerId?: string) =>
    post<AiInspectResponse>('/ai/inspect', {
      host_id: hostId,
      provider_id: providerId || undefined,
    }),

  /** L2：一次性排查（带工具调用），边跑边推事件。 */
  inspectStream: (
    hostId: string,
    onEvent: (event: AiStreamEvent) => void,
    signal?: AbortSignal,
    providerId?: string,
    allowExec = false,
    execAccess: 'read' | 'write' = 'write',
  ) =>
    streamSse<AiStreamEvent>(
      '/ai/inspect/stream',
      {
        host_id: hostId,
        provider_id: providerId || undefined,
        // 用户本次是否授权 AI 上机执行只读命令（不勾就不带这个字段）
        allow_exec: allowExec || undefined,
        exec_access: allowExec ? execAccess : undefined,
      },
      onEvent,
      signal,
    ),

  /* ---- 会话式对话（首轮体检 + 追问）---- */

  /** 新建一条会话。首轮体检前调用，拿到 conversation.id */
  createConversation: (body: {
    host_id: string;
    provider_id?: string;
    /** 会话级授权：记在会话上，刷新后开关能回到用户上次的选择 */
    allow_exec?: boolean;
    /** 主机命令级别：read 只读 / write 允许提议写命令 */
    exec_access?: 'read' | 'write';
  }) => post<AiConversation>('/ai/conversations', body),

  /** 排障预案清单：空会话的快捷入口由它渲染（后端可插拔，前端不用改） */
  playbooks: () => get<{ items: AiPlaybook[] }>('/ai/playbooks'),

  /** 我的会话列表（管理员看全部）。用于「继续上次的对话」与记录页的会话视图 */
  conversations: (params: {
    host_id?: string;
    limit?: number;
    offset?: number;
  } = {}) => {
    const search = new URLSearchParams();
    if (params.host_id) search.set('host_id', params.host_id);
    if (params.limit != null) search.set('limit', String(params.limit));
    if (params.offset != null) search.set('offset', String(params.offset));
    const qs = search.toString();
    return get<{ total: number; items: AiConversation[] }>(
      `/ai/conversations${qs ? `?${qs}` : ''}`,
    );
  },

  /**
   * 会话详情：元信息 + 消息 + 最近一次运行的元信息。
   *
   * ``sinceSeq`` 只取比它更新的消息 —— 一轮结束后页面只需要新追加的那几条，
   * 不必把整条会话重新拉一遍（长会话那一下能明显感觉到卡顿）。
   */
  conversation: (id: string, sinceSeq?: number) =>
    get<AiConversationDetail>(`/ai/conversations/${encodeURIComponent(id)}`, {
      params: sinceSeq ? { since_seq: sinceSeq } : {},
    }),

  /**
   * 在会话里发一条消息，边跑边推事件。
   *
   * ``mode`` 决定这一轮的形态：
   * - ``chat``（默认）：自由对话，不预采集证据、不强制 JSON；
   * - ``inspect``：体检模板，采集证据并产出 findings 报告（text 可留空）。
   */
  sendMessageStream: (
    conversationId: string,
    text: string,
    onEvent: (event: AiChatStreamEvent) => void,
    signal?: AbortSignal,
    providerId?: string,
    allowExec = false,
    mode: 'chat' | 'inspect' = 'chat',
    preset = '',
    /** 生效中的虚拟机授权（租约 id）。不传则模型拿不到进虚拟机的工具 */
    vmLease = '',
    /** 主机命令级别：read 只读 / write 允许提议写命令 */
    execAccess: 'read' | 'write' = 'write',
  ) =>
    streamSse<AiChatStreamEvent>(
      `/ai/conversations/${encodeURIComponent(conversationId)}/messages/stream`,
      {
        text,
        mode,
        // 给了预案就用预案的指令代替 text（text 留空即可）
        preset: preset || undefined,
        provider_id: providerId || undefined,
        allow_exec: allowExec || undefined,
        exec_access: allowExec ? execAccess : undefined,
        vm_lease: vmLease || undefined,
      },
      onEvent,
      signal,
    ),
};
