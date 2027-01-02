/* ==========================================================================
   pvecenter — 全局 TS 类型定义
   对齐后端 FastAPI 契约（Proxmox VE 8.x / 9.x）
   ========================================================================== */

/* ---------------------------------------------------------------------------
   认证 / 用户
   --------------------------------------------------------------------------- */

export type PanelRole = 'admin' | 'operator' | 'viewer';

/**
 * 账号审批状态。
 * 自助注册的账号先进 `pending`，管理员审批通过才是 `active`；
 * `rejected` 的账号会留在库里（占住用户名），但无法登录。
 */
export type UserAccountStatus = 'active' | 'pending' | 'rejected';

/** 一条权限（来自 /api/permissions/catalog） */
export interface PermissionEntry {
  key: string;
  label: string;
  desc?: string;
  /**
   * 只对这些角色生效；缺省 = 所有角色都能持有。
   *
   * 用来标注「勾了却不生效」的那几项：`vm.assign` / `ct.assign` 是管理动作
   * （改派归属），普通角色即使勾上也做不成事，所以目录里写明适用角色，勾选
   * 界面对其它角色置灰并说明原因。后端写入时同样会拒绝（见
   * `security.validate_permissions` 的 `role_id` 参数）。
   */
  roles?: string[];
}

/** 权限目录的一个分组 */
export interface PermissionGroup {
  key: string;
  label: string;
  permissions: PermissionEntry[];
}

/** 角色：一组权限的命名预设（内置或 admin 自建） */
export interface RoleOut {
  id: string;
  name: string;
  description: string;
  /**
   * 权限矩阵。`/api/roles` 一定有；`/api/users/roles` **只对持有 users.view
   * 的用户**返回（V2-04），其余账号拿到的是 `undefined`。
   */
  permissions?: string[];
  builtin: boolean;
  /** 归属租户；空 = 全局角色（内置与超管创建的角色） */
  tenant_id?: string | null;
  /** 有多少用户在使用该角色 */
  user_count?: number;
}

/** 用户列表 / 详情条目 */
export interface UserOut {
  id?: number | null;
  username: string;
  role: string;
  email?: string;
  enabled?: boolean;
  /** 审批状态；后端老版本可能不返回，按 active 处理 */
  status?: UserAccountStatus;
  created?: number;
  /** 该用户实际生效的权限 */
  permissions?: string[];
  comment?: string;
  /** 用户级覆盖：null/undefined = 继承角色；有值 = 以它为准 */
  permissions_override?: string[] | null;
  /** 账号有效期（Unix 秒）；0 / undefined = 永不过期 */
  expires_at?: number;
  /** 已到期冻结的时间（Unix 秒）；非 0 = 名下机器已关机、账号已锁定 */
  expiry_frozen?: number;
  /** 最近一次成功登录（Unix 秒）；0 / undefined = 建号后还没登录过 */
  last_login?: number;
  /** 区域管理员可管理的区域名；空 = 不按区域限制 */
  regions?: string[];
  /**
   * 所属租户 id。后端老版本 / 未升级的库不返回该字段，一律按内置的
   * `default` 租户处理（与后端的兜底口径一致）。
   */
  tenant_id?: string;
}

export interface UserInfo {
  id: number;
  username: string;
  role: PanelRole | string;
  permissions: string[];
  /** 用户级权限覆盖：null/undefined = 继承角色；有值 = 以它为准 */
  permissions_override?: string[] | null;
  /** 可选字段：列表接口返回 */
  enabled?: boolean;
  status?: UserAccountStatus;
  email?: string;
  comment?: string;
  created?: string;
  /** 是否已绑定两步验证（TOTP） */
  totp_enabled?: boolean;
  /** 角色被要求绑定 2FA 但还没绑：除了 2FA 相关接口，其余请求都会 403 */
  totp_setup_required?: boolean;
  /** 账号有效期（Unix 秒）；0 = 永不过期 */
  expires_at?: number;
  /** 所属租户（后端老版本不返回，按内置 default 处理） */
  tenant_id?: string;
  /**
   * 区域管理员可管理的区域名（来自连接的 region 标签）。
   * 空数组 = 不按区域限制（对 admin 无意义，admin 本来就是全平台视角）。
   */
  regions?: string[];
}

/**
 * 一条节点可见性授权（见后端 routers/node_scope.py）。
 *
 * ``subject_type`` 为 ``'*'`` 时是「默认策略」：``allowed=false`` 表示该节点
 * 对普通用户默认隐藏；``user`` / ``role`` 则是针对具体人或角色的例外。
 */
export interface NodeScopeEntry {
  connection_id: string;
  node: string;
  subject_type: '*' | 'role' | 'user' | 'tenant' | 'group';
  subject: string;
  allowed: boolean;
}

/** 自助注册是否开放（后端公开接口）：关闭时登录页不展示注册入口 */
export interface RegisterAvailability {
  enabled: boolean;
  /** 关闭时的提示文案，enabled=true 时为空串 */
  message: string;
}

/** 注册方式：四种互斥，同一时间只有一种生效 */
export type RegisterMode = 'off' | 'invite' | 'code' | 'open';

/** 当前注册方式（公开接口）：驱动登录页入口与注册页表单 */
export interface RegistrationModeInfo {
  mode: RegisterMode;
  /** 需要哪种凭证：空串 = 不需要；invite / code = 要填对应输入框 */
  requires: '' | 'invite' | 'code';
  enabled: boolean;
  /** 关闭时的提示，或「请填写邀请码 / 注册码」 */
  message: string;
  /**
   * 自助注册的邮箱验证码策略（后端配置，前端只读）。
   * ``required`` 为 false 时注册页不渲染验证码输入框与「发送」按钮 ——
   * 判断依据只能是这个字段，不能按模式自己推：管理员可以用环境变量关掉。
   */
  email_code: {
    required: boolean;
    /** 有效期（秒）：用于提示「N 分钟内有效」 */
    ttl_seconds: number;
    /** 一条码最多能填错几次：用于提示文案 */
    max_attempts: number;
    /** 两次发送的最小间隔（秒）：发送按钮倒计时 */
    resend_after: number;
  };
}

/** 自助注册第 1 步：给填写的邮箱发一次性验证码 */
export interface RegisterEmailCodeInput {
  email: string;
  /** 人机校验：发信是对外投递，没有它就成了免费的邮件轰炸接口 */
  captcha_id?: string;
  captcha_code?: string;
  captcha_x?: number;
  captcha_path?: SliderTracePoint[];
}

/** 发码成功：message 由后端按语言给好，前端不自己拼 */
export interface RegisterEmailCodeResult {
  ok: boolean;
  message: string;
  ttl_seconds: number;
  max_attempts: number;
  resend_after: number;
}

/** 一枚邀请凭证 / 注册码（列表视图，**不含明文**） */
export interface RegistrationCode {
  id: string;
  kind: 'invite' | 'code';
  note: string;
  /** 注册时写进新账号的角色（注册码也能预先指定） */
  role: string;
  /** 新账号所属租户；历史凭证没有这一列时后端回落到 default */
  tenant_id: string;
  /** 注册时写进新账号的资源额度；null = 不额外限制（继承角色默认） */
  quota: QuotaLimits | null;
  /** 注册后是否需要管理员审批：false = 建好即可登录 */
  requires_approval: boolean;
  created_by: string;
  created: number;
  expires: number;
  max_uses: number;
  used_count: number;
  /** 剩余次数；0 = 不限时返回 null */
  remaining: number | null;
  used: number;
  used_by: string;
  status: 'active' | 'used' | 'exhausted' | 'expired' | 'revoked';
}

/** 签发凭证：kind 决定是邀请码还是注册码 */
export interface RegistrationCodeInput {
  kind: 'invite' | 'code';
  note?: string;
  ttl_minutes?: number;
  /** 0 = 不限次，默认一次性 */
  max_uses?: number;
  /** 新账号角色：注册那一刻写进账号 */
  role?: string;
  /** 新账号资源额度；不传 = 不额外限制（继承角色默认） */
  quota?: QuotaLimits;
  /** 注册后是否需要管理员审批；默认 true */
  requires_approval?: boolean;
  /** 新账号所属租户；空 = 默认租户 */
  tenant_id?: string;
}

/** 设置页的注册方式总览 */
export interface RegistrationOverview {
  mode: RegisterMode;
  requires: '' | 'invite' | 'code';
  /** null = 还没在设置页选过，仍跟着 REGISTER_ENABLED 走 */
  configured: RegisterMode | null;
  modes: RegisterMode[];
  /** 自助注册是否要求邮箱验证码（设置页的开关，只对 open 模式生效） */
  email_code_enabled: boolean;
  codes: RegistrationCode[];
  limits: {
    default_ttl_minutes: Record<string, number>;
    default_max_uses: number;
    max_ttl_minutes: number;
    max_uses: number;
  };
}

/** 一条邀请链接（列表视图，**含 token**：链接要能被再次复制） */
export interface InviteLink {
  id: string;
  token: string;
  /** 相对路径：``/register?invite=<token>``，前端拼 origin 得到完整 URL */
  path: string;
  note: string;
  role: string;
  role_name: string;
  /** 新账号所属租户；历史链接没有这一列时后端回落到 default */
  tenant_id: string;
  requires_approval: boolean;
  /** 注册时写进新账号的资源额度；null = 不额外限制（继承角色默认） */
  quota: QuotaLimits | null;
  max_uses: number;
  used_count: number;
  /** 剩余次数；0 = 不限时返回 null */
  remaining: number | null;
  expires: number;
  created: number;
  created_by: string;
  revoked: boolean;
  last_used: number;
  last_used_by: string;
  status: 'active' | 'exhausted' | 'expired' | 'revoked';
}

/** 新建邀请链接 */
export interface InviteLinkInput {
  note?: string;
  role?: string;
  requires_approval?: boolean;
  /** 0 = 不限 */
  max_uses?: number;
  /** 0 = 永久 */
  ttl_days?: number;
  /** 新账号资源额度；不传 = 不额外限制（继承角色默认） */
  quota?: QuotaLimits;
  /** 新账号所属租户；空 = 默认租户 */
  tenant_id?: string;
}

/** 设置页的邀请链接总览 */
export interface InviteOverview {
  invites: InviteLink[];
  limits: {
    max_uses: number;
    max_ttl_days: number;
    default_ttl_days: number;
  };
}

/** 邀请链接的公开预览：注册页据此展示角色 / 审批要求 / 剩余次数 */
export interface InvitePreview {
  valid: boolean;
  /** 不可用时的原因（已失效 / 过期 / 次数用尽） */
  reason?: string;
  role?: string;
  role_name?: string;
  requires_approval?: boolean;
  remaining?: number | null;
  expires?: number;
  note?: string;
}

/** 自助注册：提交后进入待审批队列 */
export interface RegisterInput {
  username: string;
  password: string;
  email?: string;
  /**
   * 人机校验：与登录同级（注册成功会往审批队列塞记录并给管理员发信）。
   * 验证方式为「关闭」时后端不校验，字段可省略。
   */
  captcha_id?: string;
  captcha_code?: string;
  /** 滑块验证码：拖动结束时拼图块的水平位置（展示坐标 px） */
  captcha_x?: number;
  /** 拖动轨迹采样点，语义同 LoginRequest.captcha_path */
  captcha_path?: SliderTracePoint[];
  /** 注册凭证：邀请制填邀请码、注册码制填注册码（自助注册忽略） */
  invite_code?: string;
  /** 邀请链接 token（从 ``?invite=`` 取）：带它时角色与审批策略由链接决定 */
  invite_token?: string;
  /**
   * 邮箱验证码（自助注册必填，见 `authApi.sendRegisterEmailCode`）。
   * 邀请制 / 注册码制不需要：那两种的凭证本身就是管理员线下分发的。
   */
  email_code?: string;
}

/** 自助重置第 1 步：提交用户名，面板给账号邮箱发一次性链接 */
export interface ForgotPasswordInput {
  username: string;
  /** 人机校验：与登录 / 注册同级（审计项 L-01），关闭时可不传 */
  captcha_id?: string;
  captcha_code?: string;
  captcha_x?: number;
  captcha_path?: SliderTracePoint[];
}

/**
 * 自助重置的响应。
 *
 * 刻意不区分「账号是否存在」：这是公开接口，一旦给出不同响应
 * 就成了一台账号枚举机，所以永远返回同一句话。
 */
export interface ForgotPasswordResult {
  ok: boolean;
  message: string;
}

/**
 * 自助重置第 2 步：凭令牌设置新密码。
 *
 * 与登录 / 注册 / 忘记密码同级的人机校验：这一步会改掉账号口令并踢掉全部
 * 会话，属于匿名入口里破坏力最大的一个。验证方式同样由「设置 → 登录验证」
 * 决定，关闭时这些字段可以省略。
 */
export interface ResetPasswordInput {
  token: string;
  password: string;
  captcha_id?: string;
  captcha_code?: string;
  /** 滑块验证码：拖动结束时手柄的水平位置（展示坐标 px） */
  captcha_x?: number;
  /** 拖动轨迹采样点，语义同 LoginRequest.captcha_path */
  captcha_path?: SliderTracePoint[];
}

/** 校验重置链接是否还有效（不消耗令牌） */
export interface ResetTokenCheck {
  valid: boolean;
  username: string;
}

export interface LoginRequest {
  username: string;
  password: string;
  /** 图形验证码：验证方式为「关闭」时不校验，可不传 */
  captcha_id?: string;
  captcha_code?: string;
  /** 滑块验证码：拖动结束时手柄的水平位置（展示坐标 px） */
  captcha_x?: number;
  /** 拖动轨迹采样点：服务端据此判断是不是人拖的（缺了直接判失败） */
  captcha_path?: SliderTracePoint[];
}

/**
 * 登录页的验证方式。
 * off = 不校验；image = 四位图形码；slider = 拖动滑块拼图。
 * 由管理员在「设置 → 登录验证」里切换。
 */
export type LoginCaptchaMode = 'off' | 'image' | 'slider';

/** 登录验证挑战：required=false 表示后端已关闭验证 */
export interface CaptchaChallenge {
  required: boolean;
  /** 后端老版本不返回这个字段，按 image 处理 */
  mode?: LoginCaptchaMode;
  id?: string;
  /** 图形验证码：data:image/png;base64,... */
  image?: string;
  /* ---- 滑动验证（把滑块推到最右端） ---- */
  /** 轨道的设计宽度（展示坐标）：手柄宽度与可拖动范围都按它换算百分比 */
  width?: number;
  /** 手柄宽度（展示坐标） */
  handle_size?: number;
  /** 到末端还差这么多 px 也算拖到底，前端据此提前给出「已达标」的反馈 */
  tolerance?: number;
}

/** 滑动验证的轨迹采样点：x 为展示坐标，t 为毫秒时间戳 */
export interface SliderTracePoint {
  x: number;
  t: number;
}

/** 自助修改个人信息（当前仅邮箱可改） */
export interface ProfileUpdateInput {
  email: string;
  /** 改邮箱等于改「找回密码」的收件地址，需再验证一次身份；邮箱没变可不传 */
  current_password?: string;
  totp_code?: string;
}

/** 自助修改密码：需提供当前密码；开了两步验证还要带动态码 */
export interface PasswordChangeInput {
  current_password: string;
  new_password: string;
  totp_code?: string;
}

/** 个人中心：自己的角色与生效权限（已翻译为中文标签） */
export interface MyPermissionEntry {
  key: string;
  label: string;
  desc: string;
}

export interface MyPermissionGroup {
  key: string;
  label: string;
  permissions: MyPermissionEntry[];
}

export interface MyPermissions {
  role: string;
  role_name: string;
  role_description: string;
  is_admin: boolean;
  permissions: string[];
  groups: MyPermissionGroup[];
}

/**
 * 登录 / 刷新令牌的结果。
 *
 * 开了两步验证的账号，第一次只拿得到 `mfa_required: true` 与 `mfa_token`，
 * 要用它 + 动态码再调一次 `/auth/login/2fa` 才换得到 access_token。
 */
export interface LoginResponse {
  /** 需要第二步验证时为空字符串 */
  access_token: string;
  token_type: string;
  /** 需要第二步验证时为 null */
  user: UserInfo | null;
  mfa_required?: boolean;
  mfa_token?: string;
  /** 该角色被强制要求开 2FA，但还没绑定 */
  totp_setup_required?: boolean;
  /**
   * 面板是否允许「信任设备」。第一步（mfa_required）返回它，第二步据此决定
   * 要不要显示那个勾选框 —— 管理员关掉之后，勾了也不会生效，不如不显示。
   */
  trust_device_available?: boolean;
}

/** 两步验证状态 */
export interface TwoFactorStatus {
  enabled: boolean;
  /** 角色被要求必须开启（TOTP_REQUIRED_ROLES） */
  required: boolean;
  recovery_codes_left: number;
}

/** 绑定两步验证：扫码用的二维码与种子（种子明文只在这一步返回） */
export interface TwoFactorSetup {
  secret: string;
  otpauth_url: string;
  /** data:image/png;base64,... */
  qr_png: string;
  message: string;
}

/** 一台已登录设备（= 一个服务端会话） */
export interface AuthSession {
  id: string;
  created: number;
  expires_at: number;
  ip: string;
  user_agent: string;
  /** 是否就是当前这台设备 */
  current: boolean;
}

/* ---------------------------------------------------------------------------
   个人 API Token（脚本 / 外部系统用的长期凭据）
   --------------------------------------------------------------------------- */

/**
 * 一枚 API Token。
 *
 * 注意这里**没有明文**：明文只在创建那一次的响应（`ApiTokenCreated`）里出现，
 * 之后服务端只剩摘要，谁也取不回来。
 */
export interface ApiToken {
  id: number;
  name: string;
  /** 展示用前缀（zp_ 开头），用来认出是哪一枚；不足以还原出完整令牌 */
  prefix: string;
  created: number;
  /** 0 表示永不过期 */
  expires_at: number;
  last_used: number;
  last_ip: string;
  revoked: boolean;
  expired: boolean;
  /** 服务端现算的「是否已过期」，与 expires_at 一起给 */
  username?: string;
}

/** 创建令牌的响应：比 ApiToken 多一个只在这一次出现的明文。 */
export interface ApiTokenCreated extends ApiToken {
  /** 唯一一次能拿到明文的时机，务必当场复制走 */
  token: string;
}

export interface ApiTokenList {
  items: ApiToken[];
  /** 管理员可整体停用该功能；为 false 时界面只做只读展示 */
  enabled: boolean;
  /** 每人的有效令牌上限 */
  max: number;
  /** 当前仍然有效的数量 */
  active: number;
  default_ttl_days: number;
}

/* ---------------------------------------------------------------------------
   后台作业（调度器）
   --------------------------------------------------------------------------- */

/** 作业最近一次执行的结局 */
export type SchedulerRunStatus = 'never' | 'running' | 'ok' | 'error';

export interface SchedulerJob {
  id: string;
  name: string;
  /** 界面上按组分块展示 */
  group: string;
  description: string;
  /** 当前生效的间隔（秒） */
  interval: number;
  /** 代码里的默认间隔（秒） */
  default_interval: number;
  min_interval: number;
  max_interval: number;
  enabled: boolean;
  /** 间隔或启停被改过（≠ 代码默认值） */
  modified: boolean;
  running: boolean;
  runs: number;
  failures: number;
  /** 因为上一轮还没跑完而跳过的次数：说明间隔设得比实际耗时还短 */
  skipped: number;
  last_status: SchedulerRunStatus;
  last_start: number;
  last_end: number;
  last_duration_ms: number;
  last_error: string;
  last_summary: string;
  /** 本次是手动「立即执行」触发的 */
  last_manual: boolean;
  /** 距下次执行还有多少秒 */
  next_in: number;
  /** 下次执行的绝对时间（秒） */
  next_at: number;
}

export interface SchedulerOverview {
  jobs: SchedulerJob[];
  /** 调度器检查周期（秒） */
  tick: number;
  total: number;
  enabled: number;
  running: number;
  /** 最近一次以失败收场的作业数 */
  failing: number;
  /** 一次都没跑过的作业数 */
  never_run: number;
}

/* ---------------------------------------------------------------------------
   用户界面偏好（仪表盘布局）
   --------------------------------------------------------------------------- */

/**
 * 仪表盘布局。
 *
 * `order` 是全部 widget 的 id 顺序（含被隐藏的），`hidden` 是被隐藏的 id。
 * 隐藏项仍然保留在 `order` 里 —— 这样「显示回来」能回到原来的位置，
 * 而不是被甩到最末尾。
 */
export interface DashboardLayout {
  order: string[];
  hidden: string[];
}

export interface PrefsPayload {
  prefs: Record<string, unknown>;
  /** 服务端认识的偏好键，前端据此决定要不要写 */
  keys: string[];
}

export interface RoleInfo {
  role: string;
  privs: string[];
  description?: string;
}

/* ---------------------------------------------------------------------------
   连接配置
   --------------------------------------------------------------------------- */

/**
 * 一条已保存的 PVE 连接。
 *
 * **敏感字段只对管理员返回**：``host`` / ``port`` / ``token_id`` /
 * ``console_user`` / ``verify_ssl`` / ``node_default`` 描述的是「面板能碰哪些
 * 集群、拿什么凭据碰」，属于管理信息 —— 非管理员请求 ``/api/connections`` 时
 * 后端**不会**返回它们（见后端 ``store.public_connection_brief``）。普通用户
 * 只拿到最小视图：``id`` / ``name`` / ``region``；暂停 / 配好状态与 ``active``
 * 标记仍只属于管理员视角（审计项 PVE-01）。``region`` 留着是因为节点 / 存储 /
 * 网络三页要用它分组，没有它普通用户只能看到「未分区」。
 *
 * 类型上没把这些标成可选（管理员视角的完整形状更好用），但**读取时一律按
 * 「可能没有」处理** —— 各处取用都写了 ``?? ''`` / ``find(c => c.active) ?? first``
 * 兜底。
 */
export interface ConnectionConfig {
  host: string;
  port: number;
  token_id: string;
  /** 后端只回传「是否已设置」，不回传明文 secret */
  token_secret_set: boolean;
  console_user: string;
  console_password_set: boolean;
  verify_ssl: boolean;
  /**
   * 证书钉扎用的 PEM（可空）。填了就只认这张证书 —— PVE 自签证书（cluster CA、
   * CN=pve.local、无 IP SAN）靠它来「校验」而不是关掉校验。
   */
  ca_cert?: string;
  /**
   * 新建连接时的默认校验策略（跟随后端 PVE_VERIFY_SSL，生产默认开启）。
   * 仅 GET /config/connection 返回，已保存连接的值以 verify_ssl 为准。
   */
  verify_ssl_default?: boolean;
  node_default: string;
  configured: boolean;
  /** 多连接：连接标识与名称 */
  id?: string;
  name?: string;
  /**
   * 所属区域 / 机房。只是**给界面分组用的标签**，不参与任何连接逻辑：
   * 多机房时节点列表按「区域 → 连接 → 节点」展开。空串 = 未分区。
   */
  region?: string;
  /**
   * 暂停接入：面板不再向这台 PVE 采集（节点列表、机队状态、连接探测、告警巡检
   * 全部跳过），界面显示「已暂停」而不是「不可达」。配置与凭据保留，随时可恢复。
   */
  paused?: boolean;
}

/** 一条已保存的 PVE 连接（多连接列表项） */
export interface ConnectionProfile extends ConnectionConfig {
  id: string;
  name: string;
  active: boolean;
}

/**
 * 「一键接入」注册码。
 *
 * 它替代 step-up 让 PVE 节点上的脚本能自助注册一条连接：管理员在浏览器里签发，
 * 脚本拿着它建**一条**连接，用完即废（见后端 app/connregister.py）。
 */
export interface RegisterCodeIssued {
  id: string;
  /** 明文注册码。**只在签发响应里出现这一次**，之后列表接口只回状态 */
  code: string;
  region: string;
  expires: number;
  ttl_minutes: number;
  /** 可用次数：1 = 一次性；0 = 不限次数 */
  max_uses: number;
  used_count: number;
  /** 剩余次数；`null` = 不限次数 */
  remaining: number | null;
  /** 安装脚本地址（免登录，凭据在查询串里），可点开让运维先审一遍 */
  script_url: string;
  /** 复制粘贴到节点终端的那一条命令 */
  command: string;
}

/** 注册码列表项（不含明文，用于回答「这张码为什么用不了」） */
export interface RegisterCodeRow {
  id: string;
  region: string;
  note: string;
  created_by: string;
  created: number;
  expires: number;
  /** 可用次数：1 = 一次性；0 = 不限次数 */
  max_uses: number;
  /** 已经成功用掉的次数（重复接入、失败重试不计数） */
  used_count: number;
  /** 剩余次数；`null` = 不限次数 */
  remaining: number | null;
  /** 首次使用时间戳（0 = 从未使用） */
  used: number;
  used_by: string;
  /** 最近一次建出的连接 id（未使用 / 失败为空） */
  connection_id: string;
  status: 'active' | 'used' | 'exhausted' | 'expired' | 'revoked';
}

export interface ConnectionConfigInput {
  /** 连接显示名（多连接用） */
  name?: string;
  /** 所属区域 / 机房（界面分组标签）；留空 = 未分区 */
  region?: string;
  host: string;
  port: number;
  token_id: string;
  /**
   * 留空 = 保持后端已存的 secret 不变（后端据此区分「未修改」与「清空」）。
   * 首次配置时必须填写。
   */
  token_secret?: string;
  /** 控制台（VNC）用的 PVE 账号，留空则禁用控制台 */
  console_user?: string;
  /** 留空 = 保持后端已存的密码不变 */
  console_password?: string;
  verify_ssl: boolean;
  /** 证书钉扎用的 PEM；留空 = 不钉扎（按 verify_ssl 走） */
  ca_cert?: string;
  node_default: string;
}

/** 测试连接时后端回报的一个可见节点（PVE `/nodes` 的裁剪版） */
export interface ConnectionTestNode {
  /** 节点名（后端把 PVE 的 node 字段映射过来的） */
  name?: string;
  /** online / offline 等 */
  status?: string;
  /** PVE 原始 type，节点恒为 node */
  type?: string;
}

export interface ConnectionTestResult {
  ok: boolean;
  version: string;
  release: string;
  /**
   * 可见节点。
   *
   * 是**对象数组**而不是字符串数组：后端 `/config/connection/test` 在把 PVE 的
   * `node` 映射成 `name` 时顺带带上了 `status` / `type`（见 routers/config.py）。
   * 这里曾经写成 `string[]`，类型说谎让「把对象当子节点渲染」没被 TS 拦住，
   * 一点「测试连接」就抛 React #31（object with keys {name, status, type}）。
   */
  nodes: ConnectionTestNode[];
  message?: string;
}

/** 一条已保存 PVE 连接的可达性（多台同时在线时用于提示哪台不可用） */
export interface ConnectionStatus {
  id: string;
  name: string;
  host: string;
  port: number;
  ok: boolean;
  /** 不可用时的原因 */
  error: string | null;
  node_count: number;
  /** 节点 CPU/内存指标是否可读；false 通常意味着令牌权限不足（虚拟机列表也会是空的） */
  node_metrics: boolean;
}

/**
 * 单条 PVE 连接的合计状态（`/api/cluster/fleet-status`）。
 *
 * 面板把多条连接当同级，所以全局位置上的读数必须是**所有连接合计**；
 * 这个形状就是把「每台一眼看完」所需的最小字段凑在一起。
 */
export interface FleetConnectionStatus {
  id: string;
  name: string;
  host: string;
  ok: boolean;
  error: string | null;
  /** PVE 版本号，如 "9.0.3"；不可达时为空串 */
  version: string;
  node_count: number;
  /** cluster = 多节点集群；standalone = 单机（这时候 HA 无从谈起） */
  cluster_mode: 'cluster' | 'standalone';
  /** 只有集群才有意义；单机与读取失败都是 null */
  quorate: boolean | null;
  ha_enabled: boolean;
  ha_resources: number;
}

export interface FleetTotals {
  connections: number;
  online: number;
  nodes: number;
  clusters: number;
  standalone: number;
  ha_enabled: number;
  ha_resources: number;
  /** quorate === false 的连接数，非零即代表有集群失去仲裁 */
  no_quorum: number;
}

export interface FleetStatus {
  connections: FleetConnectionStatus[];
  totals: FleetTotals;
  /**
   * 只能读单台的接口（健康探活、`/cluster/status`）走这一套。
   * 管理员可在「设置 → 系统信息」里改；它不是「主连接」，其余连接照样同级。
   */
  default_connection?: { id: string; name: string };
}

/** 「一键修复令牌权限」的结果：给该连接的 API Token 授予 PVEAdmin */
export interface ConnectionRepairResult {
  ok: boolean;
  /** true = 令牌本来就全权，这次只是探了一下，没有改任何 ACL */
  already_ok: boolean;
  token_id: string;
  role: string;
  /** 授权后该令牌的有效权限，形如 "VM.Audit@/" */
  effective_privileges: string[];
  /** 节点 CPU / 内存 / 磁盘指标是否已可读 */
  node_metrics: boolean;
}

/** 单项环境自检结果 */
export interface DiagnosticsCheck {
  key: string;
  label: string;
  /** ok = 正常；warn = 可用但有提醒；fail = 该能力不可用 */
  status: 'ok' | 'warn' | 'fail';
  detail: string;
  /** 成因说明或修复提示 */
  hint?: string;
}

/** 环境自检汇总。用于把「令牌权限不足」这类问题讲清楚 */
export interface DiagnosticsResult {
  /** 核心功能是否可用（status !== 'fail'） */
  ok: boolean;
  status: 'ok' | 'warn' | 'fail';
  reachable: boolean;
  /** 本次实际探测的连接 id（多连接下报告必须说清「打的是哪一条」） */
  connection_id?: string;
  /** 连接名称（未命名时是主机地址）；与 connection_id 一起标注报告归属 */
  connection_name?: string;
  /** 该连接的 PVE 地址，形如 https://172.16.149.42:8006 */
  host: string;
  token_id: string;
  pve_version: string | null;
  /** 当前凭据的有效权限，形如 "VM.Audit@/" */
  effective_privileges: string[];
  checks: DiagnosticsCheck[];
  /** 可直接执行的修复命令或操作步骤 */
  remediation: string[];
}

/** 面板级创建默认值：新建 / 克隆虚拟机时自动套用 */
export interface VmDefaults {
  /** 默认 DNS（空格分隔）；空串 = 不干预，保持继承 DHCP / RA 下发的 DNS */
  dns: string;
  /**
   * 默认克隆方式：true = 完整克隆，false = 链接克隆。
   *
   * 各创建入口（快速部署 / 自定义部署 / 模板页克隆）把它当作**初值**预选，
   * 用户在各自页面上仍可单独改 —— 这是一份默认值，不是开关锁。
   */
  full_clone: boolean;
  /**
   * 默认「接入安全管控」：true = 创建时预选，false = 不预选。
   *
   * 与 `full_clone` 一样只是初值：快速部署与自定义部署会按它预选开关，
   * 用户在下单页仍可单独覆盖（关掉或打开）。
   */
  manage: boolean;
}

/**
 * 公网暴露加固现状（只读）。
 *
 * 这些开关来自环境变量（面板准入白名单 / 黑名单除外 —— 超级管理员可在设置页在线维护，
 * 见 `AllowlistState`）。设置页只展示「现在生效的是什么」。
 */
export interface SecurityPosture {
  /** 是否启用了面板准入白名单（在线配置优先，未配置时看环境变量） */
  allow_configured: boolean;
  /** 已解析的合法条目（单 IP / CIDR / 起止 IP 段） */
  allow_cidrs: string[];
  /** 当前生效配置里是否有写错被忽略的条目 */
  allow_invalid: boolean;
  /** 生效来源：`db`（管理界面） / `env`（PANEL_ALLOW_CIDRS） / `none` */
  allow_source: 'db' | 'env' | 'none';
  /** 是否配置了来源黑名单 */
  deny_configured: boolean;
  /** 已解析的合法黑名单条目 */
  deny_cidrs: string[];
  /** 黑名单配置里是否有写错被忽略的条目 */
  deny_invalid: boolean;
  forwarded_allow_ips: string;
  /** 是否信任任意代理（= `*`，来源 IP 可被伪造） */
  trusts_any_proxy: boolean;
  force_https: boolean;
  /** 被强制要求绑定 TOTP 的角色 */
  totp_required_roles: string[];
  /** 还没绑定 TOTP 的管理员用户名 */
  admins_without_totp: string[];
  login_ip_alert: boolean;
  panel_url: string;
}

/**
 * 资源规格（预设规格）：管理员在设置页定义「几核 / 几 G 内存 / 多大盘」，
 * 用户在下单页直接挑一个，不用自己算资源。
 *
 * 规格只是**一组数字**：创建时被翻译成 `cores` / `memory` / 磁盘大小交给既有的
 * 创建接口，不参与配额判定（配额按台数，见 `VmQuotaInfo`）。
 */
export interface ResourceSpec {
  /** 稳定标识，前端拿它当 key 与表单值 */
  id: string;
  name: string;
  /** 适用类型：虚拟机 / 容器 / 通用 */
  kind: 'vm' | 'lxc' | 'both';
  /** 核数 */
  cores: number;
  /** 内存（MB） */
  memory: number;
  /** 磁盘（GB） */
  disk: number;
  description?: string;
}

/** 档位配色：枚举而非自由色值，深色主题只需为这几个 token 各配一套浅调 */
export type SpecTierPalette =
  | 'teal'
  | 'blue'
  | 'violet'
  | 'amber'
  | 'rose'
  | 'slate';

/** 档位图标：同样是枚举，未知值由前端回退 */
export type SpecTierIcon =
  | 'layers'
  | 'server'
  | 'cpu'
  | 'sparkle'
  | 'database'
  | 'cloud';

/**
 * 档位（下单页的分组带）。
 *
 * 分配规则是**上限级联**：从第一档往下看，核数、内存与磁盘都不超过上限就归它；
 * 最后一档 `max_cores` 必为 `null`，接住所有规格。`label` 为空时回退到
 * `specPicker.tier.*` 的内置文案，非默认 id 则直接显示 id。
 */
export interface SpecTier {
  id: string;
  label: string;
  max_cores: number | null;
  max_memory: number | null;
  /** 磁盘上限（GB）；null = 不限。默认不限，只有管理员显式设置才参与分组 */
  max_disk: number | null;
  palette: SpecTierPalette;
  icon: SpecTierIcon;
}

/** 规格与档位一起读写：一次请求拿到下单页需要的全部配置 */
export interface SpecPlanConfig {
  specs: ResourceSpec[];
  tiers: SpecTier[];
}

/* ---------------------------------------------------------------------------
   规格变更（改核 / 改内存 / 扩系统盘）
   --------------------------------------------------------------------------- */

/** 变更弹窗里的「当前」读数 */
export interface GuestSpecCurrent {
  /** 总核数（虚拟机是 cores × sockets） */
  cores: number;
  sockets: number;
  memory_mb: number;
  /** 系统盘容量；读不到时为 null */
  disk_gb: number | null;
  /** 系统盘配置键（scsi0 / rootfs …） */
  disk: string | null;
}

export interface GuestSpecDiskInfo {
  interface: string;
  storage: string;
  size: string;
  gb: number | null;
}

/** `GET /vms|/lxc/{node}/{vmid}/spec` */
export interface GuestSpecInfo {
  node: string;
  vmid: number;
  type: 'qemu' | 'lxc';
  current: GuestSpecCurrent;
  system_disk: GuestSpecDiskInfo | null;
  /** 当前规格正好等于某个预设规格时给出它的 id */
  matched_spec_id: string | null;
  template: boolean;
  running: boolean;
  /** PVE 上的 lock（backup / migrate …）：非空时不能改规格 */
  lock: string | null;
}

export interface SpecChangeRequest {
  /** 预设规格 id；与下面三项二选一，同时给时以预设规格为准 */
  spec_id?: string;
  cores?: number;
  memory_mb?: number;
  disk_gb?: number;
  /** 变更后立即重启（停机的机器则是启动） */
  restart_after?: boolean;
}

/** 变更过程中的一步：改配置 / 扩盘 / 重启 */
export interface SpecChangeStep {
  kind: 'config' | 'disk' | 'power';
  task: string | null;
  action?: string;
}

/** 变更提示：code 决定文案，其余字段是给文案用的数字 */
export interface SpecChangeWarning {
  code: string;
  [key: string]: string | number | null | undefined;
}

export interface SpecChangeResult {
  node: string;
  vmid: number;
  type: 'qemu' | 'lxc';
  task: string | null;
  steps: SpecChangeStep[];
  applied: {
    cores: number;
    memory_mb: number;
    disk_gb: number | null;
  };
  warnings: SpecChangeWarning[];
  /** 前半段已生效、后半段失败时为 true（当前实现直接抛错，保留字段给批量结果） */
  partial: boolean;
  restarted: boolean;
}


/* ---------------------------------------------------------------------------
   硬件健康
   --------------------------------------------------------------------------- */

/** 磁盘健康（来自 PVE 的 /nodes/{node}/disks/list，一次拿全部磁盘） */
export interface DiskHealth {
  devpath: string;
  type: string;
  vendor: string;
  model: string;
  serial: string;
  size?: number | null;
  /** 用途说明，如 "BIOS boot"、"ZFS"；空串表示未使用 */
  used: string;
  /** passed | warning | failed | unknown */
  health: string;
  /** 固态硬盘的**剩余**寿命百分比；机械盘没有这个概念，为 null */
  wearout?: number | null;
  rpm?: number | null;
  gpt: boolean;
}

/** 单块磁盘的 SMART 详情（点开才请求） */
export interface DiskSmart {
  health: string;
  /** ATA 盘为 "attributes"，NVMe 盘为 "text" */
  type: string;
  wearout?: number | null;
  attributes: Array<{
    id?: number;
    name: string;
    value?: number | null;
    worst?: number | null;
    threshold?: number | null;
    /** 该属性已触发失败阈值 —— 最该高亮的一列 */
    fail: boolean;
    flags: string;
  }>;
  /** NVMe 盘的原始 SMART 文本 */
  text: string;
}

/** ZFS 池状态 */
export interface ZfsPool {
  name: string;
  state: string;
  size?: number | null;
  alloc?: number | null;
  free?: number | null;
  frag?: string | null;
  dedup?: string | null;
  health?: string | null;
  errors: string;
}

/** 一条友情链接 */
export interface SiteLink {
  name: string;
  /** http / https 绝对地址，或站内相对路径（后端做白名单校验） */
  url: string;
}

/** 备份任务成败统计 */
export interface BackupStats {
  days: number;
  total: number;
  ok: number;
  failed: number;
  running: number;
  /** null 表示统计窗口内一次备份都没有 —— 与 0% 有本质区别 */
  success_rate: number | null;
  failures: Array<{
    node: string;
    vmid?: string;
    upid: string;
    user: string;
    starttime: number;
    endtime: number;
    status: string;
    connection_id: string;
    connection_name: string;
  }>;
}

/** 一条常见问题（产品官网 FAQ 区块） */
export interface FaqItem {
  /** 问题，作为可点击展开的标题 */
  q: string;
  /** 答案，展开后显示的正文 */
  a: string;
}

/** 站点信息：品牌名 / 副标题 / 版权 / 备案号 / 友情链接 / 自定义 Logo，可在「设置 → 站点信息」中自定义 */
export interface SiteInfo {
  /** 站点名称：侧边栏、登录页、落地页与浏览器标题都用它 */
  name: string;
  /** 侧边栏品牌区副标题 */
  subtitle: string;
  /** 落地页页脚的版权信息 */
  copyright: string;
  /** 备案号（如「京ICP备2024000000号-1」）；空串 = 页脚不展示 */
  icp: string;
  /** 友情链接；空数组 = 页脚不展示该区块 */
  links: SiteLink[];
  /** 自定义 Logo 地址（带版本号，换图后自动失效）；未上传时为 null，界面回落内置图标 */
  logo_url: string | null;
  /** 自定义登录页背景图地址（带版本号）；未上传时为 null，登录页回落内置插画 */
  login_bg_url: string | null;
}

/**
 * 面板级界面开关（服务端，全局生效），可在「设置 → 导航栏功能开关」中修改。
 *
 * 当前只有一组：导航栏里哪些入口被关闭（见 app/ui.py）。导航栏本身始终渲染。
 */
export interface UiPrefs {
  /**
   * 已关闭的入口路径清单（如 `['/frp']`）。命中的入口从侧边栏、顶栏菜单与
   * 全局搜索里消失，直接输 URL 也会被弹回一个还开着的页面。
   * 匹配按前缀走：关掉 `/nodes` 连它的子页面一起关。
   */
  nav_disabled: string[];
}

/* ---------------------------------------------------------------------------
   邮件通知（SMTP）
  服务器配置是全局的（管理员在设置页配），告警的收件人则按用户各自配置。
   --------------------------------------------------------------------------- */

export type MailTlsMode = 'starttls' | 'ssl' | 'none';

/** 邮件配置（读接口返回）：**不含密码明文**，只有 password_set */
export interface MailConfig {
  enabled: boolean;
  host: string;
  port: number;
  tls: MailTlsMode;
  username: string;
  sender: string;
  sender_name: string;
  verify_ssl: boolean;
  /** 注册 / 审批通知的收件人，英文逗号分隔；留空则发给填了邮箱的管理员 */
  admin_recipients: string;
  /** 是否已保存过 SMTP 密码 */
  password_set: boolean;
  /** 是否已经配到「能发信」的程度 */
  configured: boolean;
}

/** 保存邮件配置：password 留空 = 沿用旧值，password_clear 才清空 */
export interface MailConfigInput {
  enabled?: boolean;
  host?: string;
  port?: number;
  tls?: MailTlsMode;
  username?: string;
  password?: string;
  password_clear?: boolean;
  sender?: string;
  sender_name?: string;
  verify_ssl?: boolean;
  admin_recipients?: string;
}

/** 某个用户的告警邮件收件人配置 */
export interface AlertEmailConfig {
  enabled: boolean;
  /** 英文逗号分隔；留空 = 用账号邮箱 */
  recipients: string;
  /** 重复提醒间隔（秒）；0 = 同一告警只提醒首次 */
  interval: number;
  /** 同一告警最多提醒几次（含首次）；0 = 不限，直到恢复为止 */
  max_repeats: number;
}

/**
 * 邮件 / 飞书的告警文案模板（按用户存）。
 *
 * 字段留空 = 该处仍用内置文案：只想改邮件正文的人，飞书卡片不会被一起改掉。
 */
export interface AlertTemplate {
  enabled: boolean;
  /** 邮件主题；留空 = 用该分类的内置主题（如「【严重】虚拟机 web-1 内存使用率 88.0%」） */
  subject: string;
  /** 邮件正文（纯文本，换行保留），按页签存：五个指标例外 + 四个资源域 +
   *  三个来源族 + "*" 兜底。页签留空 = 继续往下一层回落 */
  body: Record<string, string>;
  /** 飞书卡片正文（markdown），与 body 同样按页签存 */
  feishu: Record<string, string>;
  /** 恢复通知的独立措辞；留空 = 沿用告警模板对应页签 */
  recovery_subject?: string;
  recovery_body?: string;
  recovery_feishu?: string;
  /** 发送测试时按哪个页签渲染（不落库） */
  section?: string;
  /** 旧字段，兼容仍在传 metric 的客户端 */
  metric?: string;
}

/** 一个模板页签的内置文案（后端 alertcopy 提供，中英双语） */
export interface AlertBuiltinCopy {
  subject: string;
  body: string;
  feishu: string;
}

/**
 * 通用 Webhook 通道配置。
 *
 * 一个通道覆盖企业微信 / 钉钉 / Slack / 自建接收端：差异只在请求体形状上，
 * 用「模板 + 占位符」表达即可，新增一家渠道不需要改代码。
 */
export interface AlertWebhookConfig {
  enabled: boolean;
  /** 留空 = 不修改；读取时后端永远返回空串（地址加密存储，不回显） */
  webhook?: string;
  /** 签名密钥：留空 = 不修改；读取时同样为空串 */
  secret?: string;
  /** 钉钉加签密钥：留空 = 不修改；读取时同样为空串 */
  sign_secret?: string;
  /** 冷却时间（秒） */
  cooldown: number;
  /** 请求体模板（JSON 文本，支持 {{占位符}}）；留空用内置默认体 */
  template: string;
  /** 额外请求头（JSON 对象文本），用于渠道特有的鉴权头 */
  headers: string;
}

/** Webhook 请求体预设模板（企业微信 / 钉钉 / Slack / 通用） */
export interface AlertWebhookPreset {
  label: string;
  template: string;
  headers: string;
}

/* ---------------------------------------------------------------------------
   站内通知（顶部铃铛）
   --------------------------------------------------------------------------- */

/**
 * 一条站内消息。
 *
 * 与 AlertRecord（告警历史）的分工：历史是「评估结果清单」，这里是「面向人的
 * 待办」—— 有未读/已读状态、可点进去。同一条告警对多个收件人只算一条历史，
 * 但每个收件人各有一条自己的未读消息。
 */
export interface AppNotification {
  id: number;
  /** 事件类别：alert / recovery */
  kind: string;
  /** 级别：danger / success / info */
  level: string;
  title: string;
  body: string;
  /** 点击后跳转的面板路径；为空表示没有可跳转的目标 */
  link: string;
  /** Unix 秒 */
  created: number;
  read: boolean;
}

export interface NotificationListResult {
  items: AppNotification[];
  unread: number;
}

/* ---------------------------------------------------------------------------
   全局搜索 / 命令面板
   --------------------------------------------------------------------------- */

export interface SearchItem {
  key: string;
  title: string;
  subtitle: string;
  /** 面板内路径，如 /vms/pve1/100 或 /nodes/pve1 */
  link: string;
  /** 结果右侧的小标签，如「容器」「模板」「节点」 */
  badge: string;
}

export interface SearchGroup {
  key: string;
  label: string;
  /** 命中总数（items 已按 limit 截断） */
  count: number;
  items: SearchItem[];
}

export interface SearchResult {
  query: string;
  groups: SearchGroup[];
  total: number;
}

export interface HealthStatus {
  status: string;
  /**
   * 这份载荷是否来自**已登录**的探测。
   *
   * `false`（或旧后端的 `undefined` + 缺 `pve_configured`）表示只有 liveness，
   * 下面的诊断字段不可信：**不能**把缺省当成 `pve_connected: false` 去弹
   * 「PVE 连不上」。access cookie 过期、代理缓存、面板刚启动都可能拿到这一档。
   *
   * 匿名访问 `/api/health` 只得到 `{"status": "ok", "authenticated": false}`：
   * PVE 版本、节点数与连接状态属于内网指纹（版本可对公开漏洞库做匹配），
   * 不该给未登录访客（审计项 FD-04）。
   */
  authenticated?: boolean;
  /**
   * 只有**已登录**才返回下面这些诊断字段。
   *
   * 凡是从 health 读这些字段的界面，都必须按「可能不存在」处理：先看
   * `authenticated`，再看 `pve_configured` 是否存在。
   */
  pve_connected?: boolean;
  /**
   * 面板是否已保存可用的 Proxmox 连接。
   *
   * 与 `pve_connected` 是两件事：`pve_configured=false` 表示「还没填过连接」，
   * 该做的是去添加；`configured=true` 但 `connected=false` 才是「配了连不上」，
   * 该做的是排查。
   */
  pve_configured?: boolean;
  /**
   * 兜底读取的那台连接被「暂停接入」：`pve_connected` 为 false 但不是故障，
   * 界面应该说「已暂停」并指向连接配置，而不是让用户去排查网络与令牌。
   */
  pve_paused?: boolean;
  /** 面板自身版本（仅登录后返回） */
  version?: string;
  /** 当前连接到的 Proxmox VE 版本（仅登录后返回） */
  pve_version?: string | null;
  node_count?: number;
  /**
   * 全机队状态（仅登录且持有 `node.view` 时返回）。
   *
   * 与 `/cluster/fleet-status` 是同一份数据、同一个 30 秒缓存：顶栏原先同时轮询
   * 两条接口，其中后者逐条连接真实探活（C×(2~4) 次上游请求）。合并到 health
   * 后顶栏每 tick 只发一条，探活由缓存统一切流。
   */
  fleet?: FleetStatus | null;
}

/* ---------------------------------------------------------------------------
   集群
   --------------------------------------------------------------------------- */

export interface ClusterNodeStatus {
  name: string;
  online: boolean;
  type: string;
}

export interface ClusterStatus {
  /** 单机（未组集群）时后端返回 null，不要当成「仲裁丢失」 */
  quorate: boolean | null;
  nodes: ClusterNodeStatus[];
  version: string;
}

/**
 * 集群仲裁与 HA 状态（`/api/cluster/ha-status`）。
 *
 * 读的是**默认连接**那一套 PVE，所以带上 `connection_name`：多连接部署下
 * 不标出名字，这张卡会被当成全站结论。
 */
export interface ClusterHaStatus {
  quorum: { quorate: boolean | null; status: string };
  /** HA 已启用：有托管资源，或集群选出了 master（多节点） */
  ha_enabled: boolean;
  ha_resources: Array<{
    id?: string;
    state?: string;
    node?: string;
    sid?: string;
    type?: string;
  }>;
  /** CRM master 所在节点；单机或未启用时为空串 */
  ha_master?: string;
  node_count?: number;
  cluster_mode?: 'cluster' | 'standalone';
  connection_name?: string;
}

export type ResourceType = 'qemu' | 'lxc' | 'node' | 'storage' | 'sdn' | string;

export interface ClusterResource {
  id: string;
  type: ResourceType;
  node: string;
  vmid?: number;
  name?: string;
  status?: string;
  cpu?: number;
  maxcpu?: number;
  mem?: number;
  maxmem?: number;
  disk?: number;
  maxdisk?: number;
  uptime?: number;
  template?: number | boolean;
  tags?: string;
  storage?: string;
}

/* ---------------------------------------------------------------------------
   节点
   --------------------------------------------------------------------------- */

export interface NodeInfo {
  node: string;
  /** 多台 PVE 合并展示时，标注该节点来自哪条连接 */
  connection_id?: string;
  connection_name?: string;
  status: 'online' | 'offline' | 'unknown' | string;
  /* 监控概况随节点列表下发：建机向导要靠这三条读数挑宿主机（vm.create /
     ct.create 也能拿到）。更细的 per-core / swap 等读数仍只在 node.view
     可访问的 /nodes/{node}/status 里。 */
  cpu?: number;
  maxcpu?: number;
  mem?: number;
  maxmem?: number;
  disk?: number;
  maxdisk?: number;
  uptime?: number;
  level?: string;
  /** 补充信息（部分后端会返回） */
  ssl_fingerprint?: string;
  /** PVE 可能返回字符串数组（如 ["0.52","0.58","0.59"]），展示前需转数字 */
  loadavg?: Array<number | string>;
  kernel?: string;
}

export interface NodeStatus {
  node: string;
  status: string;
  uptime: number;
  cpu: number;
  cpus: number;
  memory: {
    total: number;
    used: number;
    free: number;
  };
  swap?: {
    total: number;
    used: number;
    free: number;
  };
  rootfs?: {
    total: number;
    used: number;
    free: number;
    avail: number;
  };
  /** PVE 可能返回字符串数组（如 ["0.52","0.58","0.59"]），展示前需转数字 */
  loadavg?: Array<number | string>;
  pveversion?: string;
  kernel?: string;
  ksm?: unknown;
}

export interface RrdPoint {
  time: number;
  cpu?: number;
  memused?: number;
  mem?: number;
  memtotal?: number;
  netin?: number;
  netout?: number;
  diskread?: number;
  diskwrite?: number;
  maxcpu?: number;
  maxmem?: number;
  /** 虚拟机磁盘用量（字节），仅虚拟机 rrddata 提供 */
  disk?: number;
  maxdisk?: number;
  /** IO 等待占比（0~1）：CPU 不高但磁盘慢时，最先在这里体现 */
  iowait?: number;
  /** 负载均值，PVE 返回字符串数组 ["0.52","0.58","0.59"] */
  loadavg?: Array<number | string>;
  /** 根文件系统用量（字节） */
  rootused?: number;
  roottotal?: number;
  /** Swap 用量（字节），节点未启用 swap 时为 0 */
  swapused?: number;
  swaptotal?: number;
  /** PSI 压力指标（PVE 8）：某类资源「有多少比例的时间被阻塞」，取值为 0~1 */
  pressurecpusome?: number;
  pressureiosome?: number;
  pressurememorysome?: number;
}

export type RrdTimeframe = 'hour' | 'day' | 'week' | 'month' | 'year';

/* ---------------------------------------------------------------------------
   网络
   --------------------------------------------------------------------------- */

export type NetworkType =
  | 'bridge'
  | 'bond'
  | 'eth'
  | 'vlan'
  | 'alias'
  | 'OVSBridge'
  | 'OVSBond'
  | 'OVSPort'
  | 'OVSIntPort'
  | 'unknown';

export interface NetworkInterface {
  iface: string;
  type: NetworkType | string;
  active: boolean;
  address?: string;
  cidr?: string;
  netmask?: string;
  gateway?: string;
  bridge_ports?: string;
  bridge_vlan_aware?: boolean;
  bond_slaves?: string;
  vlan_id?: number;
  vlan_raw_device?: string;
  autostart?: boolean;
  mtu?: number;
  comments?: string;
  method?: string;
  families?: string[];
  /** 前端本地标记：有未应用的变更 */
  _pending?: boolean;
}

export interface NetworkInterfaceInput {
  iface: string;
  type: NetworkType | string;
  address?: string;
  cidr?: string;
  gateway?: string;
  bridge_ports?: string;
  autostart?: boolean;
  comments?: string;
  mtu?: number;
  vlan_id?: number;
  vlan_raw_device?: string;
  bond_slaves?: string;
  bond_mode?: string;
}

/** IP 地址池：一段可分配的静态地址范围（不依赖 DHCP / SDN） */
export interface IpPool {
  id: string;
  name: string;
  bridge: string;
  subnet: string;
  gateway: string;
  start: string;
  end: string;
  dns: string;
  /** 适用于集群里的哪些节点（节点名）；**空数组 = 不限节点**。判定见 utils/ippool.ts */
  nodes: string[];
  /**
   * 适用于哪些 PVE 连接（连接 id）；**空数组 = 不限连接**。
   * 多套 PVE 上「同名节点」是常态，只有它能把「哪一台上的那个节点」区分开。
   */
  connections: string[];
  /**
   * 这套地址属于哪个 VLAN（PVE 的 tag）；**null = 不限 VLAN**。
   * 同一个网桥上可以挂多个 VLAN 网段，只记网桥分辨不出池属于哪一个。
   */
  vlan: number | null;
  /**
   * 归属用户（用户名列表）；三种取值：
   *
   * - **空数组 = 公共池**：只有管理员看得到、也只有管理员能用（老数据里的空
   *   `owner` 读出来就是它）；
   * - **含 {@link POOL_OWNER_ALL}（`"*"`）= 全部用户**：任何登录用户都能看到并使用；
   * - 其余 = 指定用户：只有名单里的人看得到。
   *
   * 普通用户只会拿到自己可用范围内的池（后端 `GET /ip-pools` 按它过滤），
   * 于是在创建虚拟机 / 加网卡时选不出别人的网段。判定见 `utils/ippool.ts`。
   */
  owners: string[];
}

/** 带空闲地址信息的地址池（GET 返回） */
export interface IpPoolStatus extends IpPool {
  free: string[];
  free_count: number;
}

/* ---------------------------------------------------------------------------
   存储
   --------------------------------------------------------------------------- */

export type StorageType =
  | 'dir'
  | 'lvm'
  | 'lvmthin'
  | 'nfs'
  | 'cifs'
  | 'zfspool'
  | 'rbd'
  | 'glusterfs'
  | 'cephfs'
  | 'iscsi'
  | 'pbs'
  | 'btrfs'
  | string;

export interface Storage {
  storage: string;
  type: StorageType;
  content: string;
  active: boolean;
  total: number;
  used: number;
  avail: number;
  shared: boolean;
  node: string;
  /** 多台 PVE 聚合时，标注该存储来自哪条连接（同名存储是各自独立的两份容量） */
  connection_id?: string;
  connection_name?: string;
}

export interface StorageContent {
  volid: string;
  format: string;
  size: number;
  ctime: number;
  vmid?: number;
  name?: string;
  content?: string;
  notes?: string;
  /** 后端可能用 parent / verification 等字段 */
  parent?: string;
}

/**
 * PBS 存储概况（`GET /api/storages/pbs-summary`）。
 *
 * 只有 `type === 'pbs'` 的存储才有这一行：归档目录要额外扫一次，所以单独取，
 * 不塞进存储列表。`console_url` 由后端的存储定义拼出，读不到定义时为 null。
 */
export interface PbsStorageSummary {
  connection_id: string;
  connection_name: string;
  node: string;
  storage: string;
  /** 该存储里的归档总数 */
  archive_count: number;
  /** 最近一份归档的时间戳；空存储为 null */
  last_ctime: number | null;
  last_vmid: number | null;
  /** 最近一份归档的 PBS 校验状态：ok / failed / none */
  last_verified: BackupVerifyState | null;
  /** PBS 控制台地址；拿不到 server 时为 null */
  console_url: string | null;
  datastore: string;
}

/* ---------------------------------------------------------------------------
   PBS 直连（只读凭据 + 概览）
   --------------------------------------------------------------------------- */

/** 一条 PBS 只读连接（`GET /api/pbs/config` 的返回；不含密钥）。 */
export interface PbsConfigItem {
  id: string;
  name: string;
  /**
   * 区域 / 机房：与 PVE 连接（`ConnectionConfig.region`）同一语义，
   * 只是界面分组标签，不参与连接逻辑；空串 = 未分区。
   */
  region?: string;
  host: string;
  port: number;
  token_id: string;
  /** 已保存过密钥（编辑时留空即沿用） */
  token_secret_set?: boolean;
  /** 只在提交时使用：留空表示沿用已保存的密钥 */
  token_secret?: string;
  verify_ssl: boolean | null;
  ca_cert: string;
  /** 指定读取哪个 PBS 节点；留空取第一台 */
  node: string;
  configured?: boolean;
  /**
   * 暂停接入：停用这条连接（不发请求、不告警、不参与在线率），配置与凭据
   * 全部保留。只由 `POST /pbs/config/{id}/pause` 改动 —— 整份保存时后端会
   * 原样带回，前端也不要自己往 `saveConfig` 里塞这个字段。
   */
  paused?: boolean;
  /**
   * 最近一次手动测试的结论（后端持久化，按配置指纹对齐）。
   *
   * `null` / 缺省 = **未测试**：只有「从没测过」或「改了地址 / 凭据还没重测」
   * 两种情况。时间流逝不会把它变成未测试 —— 结论是某一刻的事实，不该被
   * 刷新、轮询或重新登录抹掉。
   */
  last_test?: PbsLastTest | null;
}

/** 一条连接最近一次手动测试的结论。 */
export interface PbsLastTest {
  /** 测试时间（Unix 秒） */
  at: number;
  ok: boolean;
  /** 失败原因码，如 `pbs_auth_failed` */
  code: string;
  /** 失败原因（后端给的那句人话，成功时为空串） */
  message: string;
  /** 测到的 PBS 版本，失败时为空串 */
  version: string;
  /** 结论超过一周：仍算「已测试」，界面另行提示建议复测 */
  stale: boolean;
}

/**
 * 测试连接时探测到的能力。
 *
 * PBS 没有只读的 system 角色（Sys.Audit 只在 Admin 里），所以「连上了」不等于
 * 「都看得到」。三项各自独立：任务列表只要 Datastore.Audit，节点负载与磁盘健康
 * 才要 Sys.Audit。
 */
export interface PbsCapabilities {
  datastores: boolean;
  /** 仓库容量（/admin/datastore/{store}/status）；老后端不返回这个键 */
  datastore_status?: boolean;
  tasks: boolean;
  node_status: boolean;
}

/** 401 时的凭据形状诊断：只说「长什么样」，绝不回传 secret 明文。 */
export interface PbsCredentialDiagnostics {
  token_id: string;
  token_id_has_bang: boolean;
  secret_length: number;
  secret_uuid_like: boolean;
  secret_hex_like: boolean;
  secret_has_at: boolean;
  secret_looks_like_token_id: boolean;
  secret_has_space: boolean;
}

/**
 * 连通性测试结果（`POST /api/pbs/config/test`）。
 *
 * 注意后端对**认证失败**也返回 200 + `ok:false`（不是抛错）：这样诊断信息能
 * 一起带回来。前端因此既看 `ok`，也按 `code` 分流文案。
 */
export interface PbsTestResult {
  ok: boolean;
  error?: string;
  code?: string;
  version?: string;
  capabilities?: PbsCapabilities;
  /** 探测失败项的错误码，例如 { datastore_status: 'pbs_permission_denied' } */
  probe_errors?: Record<string, string>;
  diagnostics?: PbsCredentialDiagnostics;
  /**
   * 后端已把这次结论写进连接记录时给的视图（未保存的新表单为 null）。
   * 卡片据此就地更新徽章，不必再等一次列表请求。
   */
  last_test?: PbsLastTest | null;
}

/** PBS 任务（备份 / 校验 / 回收 / 同步），字段已由后端白名单化。 */
export interface PbsTask {
  upid: string;
  /** 任务日志接口要按节点取 */
  node: string;
  type: string;
  status: string;
  starttime: number;
  endtime: number;
  /** endtime 为 0：任务还在跑 */
  running: boolean;
  worker_id: string;
  user: string;
}

/** PBS 自报健康状态异常的磁盘（后端只挑异常盘，正常盘不下发）。 */
export interface PbsDiskAlert {
  device: string;
  model: string;
  serial: string;
  health: string;
}

export interface PbsNodeStatus {
  name: string;
  /**
   * 节点状态是否真的读到了。
   *
   * `/nodes` 与 `/nodes/{node}/status` 需要 Sys.Audit，而 PBS 没有只读的
   * system 角色。缺权限时后端退回 `localhost` 继续读任务，这里为 false，
   * 界面据此提示“需要 Sys.Audit”，而不是显示一片 0。
   */
  status_available?: boolean;
  /**
   * 节点状态读不到的原因：
   * `no_permission` = token 缺 Sys.Audit（补权限即可见）；`error` = 其它上游原因。
   */
  status_hint?: 'no_permission' | 'error';
  /** 读取失败时的上游原文（只用于悬停提示，帮管理员定位） */
  status_error?: string;
  /**
   * 连接里手填的「节点」名在 PBS 上不存在（PBS 回 400）时，这里带回那个写错的值，
   * 实际使用的名字在 `name` 上（通常是 localhost）。
   */
  name_ignored?: string;
  uptime?: number;
  cpus?: number;
  mem_total?: number;
  mem_used?: number;
  load1?: number | null;
  load5?: number | null;
  load15?: number | null;
  /** 健康状态不是 PASSED 的盘；读不到时为空数组 */
  disks?: PbsDiskAlert[];
  /** 磁盘总数：0 表示没读到（缺权限 / 老版本），用于区分「全正常」与「没数据」 */
  disks_total?: number;
  /** 磁盘清单读不到的原因，取值同上 */
  disks_hint?: 'no_permission' | 'error';
  /** 读取失败时的上游原文（只用于悬停提示） */
  disks_error?: string;
  /** 磁盘汇总：盘数 / 健康数 / 总容量 / SSD·HDD 构成（不做温度等 SMART 明细） */
  disks_summary?: PbsDiskSummary;
  /** 全部磁盘的轻量明细，供悬停提示用（型号 / 容量 / 健康） */
  disks_all?: PbsDiskRow[];
  /** 最近一次 GC 任务；没有记录时为 null */
  gc?: PbsGcStatus | null;
}

/** 单块磁盘的轻量信息（不含温度 / 坏道这类 SMART 明细） */
export interface PbsDiskRow {
  device: string;
  model: string;
  size: number;
  health: string;
}

/** 磁盘汇总：同一句「2 块盘正常」在 128G SSD 与 4T HDD 下含义完全不同 */
export interface PbsDiskSummary {
  count: number;
  healthy: number;
  total_bytes: number;
  ssd: number;
  hdd: number;
}

/** 最近一次 garbage_collection 任务：卡片只关心成没成、什么时候跑的 */
export interface PbsGcStatus {
  status: string;
  starttime: number;
  endtime: number;
  running: boolean;
}

/** 备份盘使用率级别：阈值由后端判定并随响应下发，前端只负责上色 */
export type PbsUsageLevel = 'ok' | 'warn' | 'crit' | 'unknown';

export interface PbsDatastore {
  store: string;
  path: string;
  comment: string;
  /** 总容量（字节） */
  total: number;
  /** 已用（字节） */
  used: number;
  /** 剩余（字节）= PBS 的 avail */
  avail: number;
  /** 剩余空间（与 avail 同值，语义化别名） */
  free?: number;
  /** 使用率百分比（后端已夹在 0~100，保留一位小数） */
  used_percent?: number;
  level?: PbsUsageLevel;
  /**
   * 容量读取失败的原因（权限码或 HTTP 码），成功时为 null/undefined。
   * 用来区分「403 没权限」和「版本没有这个端点」，两者在界面上都表现为空。
   */
  capacity_error?: string | null;
  gc_schedule: string;
  verify_new: boolean;
  maintenance_mode: string;
}

export interface PbsConnectionOverview {
  id: string;
  name: string;
  /** 区域 / 机房（来自连接配置）；空串或缺失 = 未分区 */
  region?: string;
  host: string;
  port: number;
  configured: boolean;
  online: boolean;
  /**
   * 暂停接入：这一行只是「占位」—— 后端不发请求，`online` 恒为 false。
   * 界面必须显示「已暂停」而不是「不可达」，且不计入在线率与健康判定。
   */
  paused?: boolean;
  version: string;
  /** pbs_not_configured / 上游错误文案；online 时通常为 null */
  error: string | null;
  node: PbsNodeStatus | null;
  datastores: PbsDatastore[];
  /** 只包含备份与校验两类任务（后端已过滤仓库维护类任务） */
  tasks: PbsTask[];
  /**
   * 仓库列表为空时的原因提示。
   * `no_permission`：token 在 /datastore 上没有 Datastore.Audit —— PBS 对这种
   * 情况返回空数组而不是 403，只看列表会误判成「没有仓库」。
   */
  datastore_hint?: 'no_permission';
  /** 被合并掉的重复配置名称（同一 host:port 登记了多次） */
  shared_with?: string[];
}

/** PVE 侧登记的 PBS 存储：用于判断「是否已对接」。 */
export interface PbsPveStorage {
  connection_id: string;
  connection_name?: string;
  storage: string;
  datastore: string;
  server: string;
  port: number;
  /** 共用这台 PBS 的 PVE 连接名（按 server:port 聚合后） */
  used_by?: string[];
}

export interface PbsOverview {
  /** 是否登记了直连凭据 */
  configured: boolean;
  /**
   * 视角：`all` = 管理员全量；`tenant` = 租户只读，容量 / 主机负载 / 任务
   * 明细已被后端清空，只保留接入与在线状态。
   */
  scope?: 'all' | 'tenant';
  /** PVE 侧有没有 PBS 存储；为空即「未对接」 */
  pve_storages: PbsPveStorage[];
  connections: PbsConnectionOverview[];
  /** 备份盘使用率阈值（%）：达到即标黄 / 标红 */
  thresholds?: { warn: number; crit: number };
  /** 服务端采集时刻（unix 秒）；界面「数据更新于」用它，未被 20 秒缓存放大 */
  generated_at?: number;
}

/* ---------------------------------------------------------------------------
   虚拟机
   --------------------------------------------------------------------------- */

export type VmStatus =
  | 'running'
  | 'stopped'
  | 'paused'
  | 'suspended'
  | 'stopping'
  | 'starting'
  | 'unknown'
  | string;

/**
 * 面板发起的虚拟机操作态（与后端 `app.guest_ops` 的 kind 一一对应）。
 *
 * 它和 `VmStatus` 是两个维度：`status` 是 PVE 的生命周期真相，`operation`
 * 是「面板正在对它做什么」。例如重启期间 `status` 可能仍是 `running`，
 * 但 `operation = 'rebooting'`，列表应显示「重启中」。
 */
export type GuestOperationKind =
  | 'creating'
  | 'starting'
  /** 优雅关机：通知客户机自己停（可能被忽略、也会超时） */
  | 'shutting_down'
  /** 强制停止：直接掐掉 QEMU */
  | 'stopping'
  | 'rebooting'
  | 'reinstalling'
  | 'deleting'
  | 'suspending'
  | 'resuming';

/** `/vms/operations` 的一行：谁、对哪台机器、在做什么、从什么时候开始 */
export interface GuestOperation {
  connection_id?: string;
  connection_name?: string;
  node: string;
  vmid: number;
  name?: string;
  kind: GuestOperationKind;
  /**
   * 这台机器是虚拟机还是容器。列表页用它把占位行分流到正确的页面 ——
   * 少了它，容器创建中会往虚拟机列表里插一行 `type=qemu`，点进去是个 404。
   */
  guest_type?: 'qemu' | 'lxc';
  /** 开始时间（秒级 Unix 时间戳），前端据此判断是否「耗时较长」 */
  started_at: number;
  /** 后端清理时间；前端只作参考，实际以 started_at + 阈值判 */
  expires_at?: number;
  username?: string;
}

/**
 * 客户机列表的服务端查询参数（`/api/vms` 与 `/api/lxc` 共用）。
 *
 * 筛选/排序规则在后端 `app/guestquery.py`，两边口径必须一致；前端只负责把
 * 界面状态翻译成这里的字段，不再自己 slice 数组。
 */
export interface GuestListQuery {
  page?: number;
  pageSize?: number;
  /** 逗号分隔：running / stopped / paused / template */
  status?: string;
  tag?: string;
  q?: string;
  /** 归属人用户名；`unowned` = 无归属 */
  owner?: string;
  /** 行白名单（连接:节点/VMID），用于「只看收藏」 */
  refs?: string[];
  includeTemplates?: boolean;
  sort?: string;
  order?: 'asc' | 'desc';
  /** 置顶顺序（连接:节点/VMID） */
  pins?: string[];
  withIp?: boolean;
  connectionId?: string;
  limit?: number;
  type?: 'qemu' | 'lxc' | 'all';
}

export interface VmSummary {
  node: string;
  /** 多台 PVE 合并展示时，标注该虚拟机来自哪条连接 */
  connection_id?: string;
  connection_name?: string;
  vmid: number;
  name: string;
  status: VmStatus;
  /** 主 IP（列表接口 with_ip=true 时返回，Guest Agent 优先、回退静态配置） */
  ip?: string;
  /**
   * 这个地址归不归平台 IP 地址池管。
   *
   * - `true`：落在某个池的子网里；
   * - `false`：**不在任何池的子网里** —— 客户机可能没吃到 cloud-init 下发的静态
   *   地址（自己从外部 DHCP 拿了一个），或者有人在系统内部改过 IP；
   * - `null` / 缺省：环境里一个池都没配，或这台机器没解析到地址，判断不适用。
   *
   * 注意它描述的是**自动识别到的地址**（`ip`），不是面板里手动备注的那份 ——
   * 手动值由界面单独展示，不参与这个判断。
   */
  ip_in_pool?: boolean | null;
  /**
   * 这个地址所属 IP 地址池的名字 —— 列表「网络」一列展示它。
   *
   * 由后端按自动识别到的 `ip` 与 `pool_covers` 回填，与 `ip_in_pool` 同一口径
   * （`true` 时一定有值）。不用前端拉 `/ip-pools` 自行判断：那个接口会按用户
   * 裁剪可见池，普通用户会漏掉公共池的名字，还会触发一次全集群扫描。
   * 手动备注的地址后端看不到，所以它不参与判定。
   */
  ip_pool_name?: string | null;
  cpu?: number;
  maxcpu?: number;
  mem?: number;
  maxmem?: number;
  disk?: number;
  maxdisk?: number;
  uptime?: number;
  /**
   * 创建时间（秒级 Unix 时间戳）。两个来源，面板侧优先：
   *
   * 1. 面板发起的新建 / 克隆 / 恢复 —— 操作那一刻记下，**准确**；
   * 2. PVE 写在 config 里的 `meta.ctime` —— 存量机器用这个，但**克隆 / 恢复会
   *    继承来源机器的时间**（面板自身发起的克隆已按实际时刻纠正）。
   *
   * 两处都取不到时为 `null`（PVE 8 之前建的机器、以及容器普遍如此），界面显示「—」。
   * 细节见 backend/app/guest_created.py。
   */
  created?: number | null;
  template?: number | boolean;
  tags?: string;
  /**
   * guest 类型：`qemu` = 虚拟机，`lxc` = 容器。
   * 只在 `/vms?type=all` 下才有意义（默认接口只返回虚拟机）。
   * 前端靠它决定跳转到 `/vms/:node/:id` 还是 `/lxc/:node/:id`、
   * 以及电源 / 快照 / 删除该调哪一套接口。
   */
  type?: string;
  /** 集群资源 ID，形如 qemu/100 */
  id?: string;
  pool?: string;
  /** 操作锁（如 backup、migrate、clone），非空时表示有任务进行中 */
  lock?: string;
  /**
   * 面板发起的操作态（见 `/vms/operations`）。
   *
   * 由列表页合并进来，不是 `/vms` 接口的字段；创建中的占位行也会带这个值。
   */
  operation?: GuestOperationKind;
  /** 操作开始时间（秒级 Unix 时间戳），配合 operation 判断是否耗时较长 */
  operation_started_at?: number;
  /**
   * QMP 运行态，**只在异常时**才有值（`io-error` / `guest-panicked` /
   * `internal-error` / `watchdog` / `shutdown`）。
   *
   * 与 `status` 是两个维度：机器在 PVE 眼里仍是 `running`，但客户机已经
   * 因为 I/O 错误或内核 panic 停住了。见 backend/app/guest_qmp.py。
   */
  qmpstatus?: string | null;
  /**
   * 是否处于隔离状态（面板登记过的隔离动作，见 ``app/quarantine_store``）。
   *
   * 列表页据此打「隔离」标签，并在删除前拦一道「请先解除隔离」。真实状态仍以
   * 详情页的 ``isolationApi.status`` 为准 —— 在面板之外做的隔离不会出现在这里。
   */
  isolated?: boolean;
  netin?: number;
  netout?: number;
  diskread?: number;
  diskwrite?: number;
  /**
   * 归属人用户名；``null`` = **无人认领**。
   *
   * 只有「能看全量机器」的人（管理员）才拿得到这个字段：普通用户本来就只看得到
   * 自己名下的机器，回填只是把他自己重复一遍。列表页据此筛出无人认领的机器 ——
   * 那种机器在按人分配的额度里**不算任何人**，而平台台数上限是算它的。
   */
  owner?: string | null;
  /**
   * 运维代管人用户名（P2-7 的第二个角色）；``null`` / 缺省 = 没有代管人。
   *
   * 代管人能看到并运维这台机器（电源、改配、快照、控制台），但**不能**转移
   * 归属。列表只给「看得到这台机器的人」回填：管理员 / 区域 / 同租户共享看到
   * 全部，单独代管人只会拿到自己那一行。
   */
  steward?: string | null;
  /**
   * 来源模板（克隆 / 重装产生的机器才有）。列表只展示 ``name``；``node`` /
   * ``vmid`` 留给排查与跳转，不显示在表格里，避免出现完整路径或多余信息。
   */
  source_template?: { node: string; vmid: number; name: string } | null;
  /**
   * 客户机自己的系统类型：qemu 是 ``l26`` / ``win11``，容器是 ``debian`` /
   * ``ubuntu`` / ``alpine`` 这类发行版名（读取自 PVE 的节点级列表，每节点一次
   * 请求 + 2 分钟缓存）。
   *
   * 列表页的「操作系统」列要靠它：没有克隆记录的机器（PVE 上原有的、ISO 装的、
   * 导入的）既没有来源模板也没有人工标注，只按名称判断时整列都是空白。
   */
  ostype?: string;
}

/** guest 类型：虚拟机 / 容器 */
export type GuestType = 'qemu' | 'lxc';

/**
 * 归一取出 guest 类型。
 *
 * 后端在 `/vms?type=all` 返回 `type` 字段，但很多调用点拿到的是
 * `VmSummary` 之外的形状（快照行、下拉选项…），统一走这个函数避免出现
 * 「容器被当成虚拟机、调到 qemu 接口上」的串台。
 */
export function guestTypeOf(guest: { type?: unknown } | null | undefined): GuestType {
  return guest?.type === 'lxc' ? 'lxc' : 'qemu';
}

/* ---------------------------------------------------------------------------
   批量操作
   一次请求对多台机器执行同一动作；逐台回报结果（与防火墙模板下发同一套形状）。
   --------------------------------------------------------------------------- */

export type BulkAction =
  | 'start'
  | 'stop'
  | 'shutdown'
  | 'reboot'
  | 'suspend'
  | 'resume'
  | 'delete'
  | 'tag'
  | 'migrate'
  | 'balloon'
  | 'snapshot'
  /** 还原到指定名称的快照（每台都必须有同名快照） */
  | 'snapshot_restore'
  /**
   * 批量删除快照（全局快照页）。与其它动作不同，它走 ``/snapshots/bulk-delete``：
   * 目标是「某一份快照」而不是整台机器，每条的 name 各不相同。
   */
  | 'snapshot_delete'
  /** 指派归属（管理员）：一台一次改归属，整批只失效一次缓存 */
  | 'assign'
  /** 批量变更规格：核数 / 内存 / 系统盘（磁盘只增不减） */
  | 'spec_change';

/** 一台目标机器。type 能带就带，省掉后端一次探测请求。 */
export interface BulkTarget {
  node: string;
  vmid: number;
  type?: 'qemu' | 'lxc';
  /** 仅用于结果回显 */
  name?: string;
}

/** 各动作取用的附加参数，用不到的留空。 */
export interface BulkParams {
  /** stop / shutdown 的超时与强制兜底 */
  timeout?: number;
  force_stop?: boolean;
  /** delete */
  purge?: boolean;
  /** tag */
  tags?: string;
  /** replace = 覆盖；append = 追加到原标签之后 */
  tag_mode?: 'replace' | 'append';
  /** balloon：内存气球的最低保留量（MB）。0 = 关掉气球驱动；只对虚拟机有效 */
  balloon?: number;
  /** migrate */
  target_node?: string;
  online?: boolean;
  /** snapshot */
  name?: string;
  description?: string;
  vmstate?: boolean;
  /** assign：目标用户名（整批同一个） */
  username?: string;
  /**
   * assign：写哪个角色。``owner``（默认）= 改归属；``steward`` = 只设运维代管
   * （归属不变，代管人能运维、不能转移归属）。
   */
  role?: 'owner' | 'steward';
  /** assign + role=steward：代管人用户名 */
  steward?: string;
  /** assign：变更理由 / 工单号，只进审计 */
  reason?: string;
  /** spec_change：预设规格 id（优先） */
  spec_id?: string;
  cores?: number;
  memory_mb?: number;
  disk_gb?: number;
  /** spec_change：变更后立即重启（虚拟机核数 / 内存需重启生效） */
  restart_after?: boolean;
}

export interface BulkRequest {
  action: BulkAction;
  targets: BulkTarget[];
  params?: BulkParams;
}

export interface BulkItemResult {
  node: string;
  vmid: number;
  name: string;
  type: string;
  ok: boolean;
  /** PVE 任务 UPID（有些动作没有任务，如打标签） */
  task: string | null;
  error: string | null;
}

export interface BulkResponse {
  action: BulkAction;
  total: number;
  ok: number;
  failed: number;
  results: BulkItemResult[];
}

/* ---------------------------------------------------------------------------
   批量下发（create）：一次请求建 N 台，逐台返回 UPID。
   HTTP 200 只表示批次已受理；每台的 PVE 任务还要前端继续轮询（方案 A）。
   --------------------------------------------------------------------------- */

/** 创建时每块额外硬盘 / 挂载点的处理结果 */
export interface DiskResult {
  /** 在请求 disks / mounts 里的序号（从 0 开始） */
  index: number;
  storage: string;
  /** 容量，GB */
  size: number;
  /** 落到的配置键（scsiN / mpN）；分配失败时为空 */
  key: string;
  /** 容器挂载路径；虚拟机为空 */
  mount: string;
  ok: boolean;
  error: string;
}

export interface BatchCreateItemResult extends BulkItemResult {
  index: number;
  /**
   * 创建请求是否已被受理 —— **不代表 PVE 任务已经成功完成**。
   *
   * 真正的终态由 ``task``（UPID）轮询得出：``stopped + OK`` 才是成功，
   * ``stopped + WARNINGS: n`` 是「完成但有警告」，只有其它 exitstatus 才是失败。
   * 页面不能拿这里的 ``ok`` 直接当最终结果。
   */
  ok: boolean;
  /** PVE 任务 UPID；创建请求被拒时为 null */
  task: string | null;
  /** 因前序任务失败被跳过（``stop_on_error=true``）；跳过不是失败 */
  skipped?: boolean;
  post_steps?: string[];
  disk_note?: string;
  /** 规格的系统盘容量是否真的达成（扩容失败 / 规格小于模板时为 false） */
  disk_ok?: boolean;
  /** 规格要求的系统盘容量（GB）；未走规格时为 0 */
  disk_gb?: number;
  /** 额外数据盘 / 挂载点逐块处理结果 */
  disk_results?: DiskResult[];
  template?: boolean;
}

export interface BatchCreateResponse {
  action: 'create';
  batch_id: string;
  kind: 'vm' | 'lxc';
  total: number;
  /** 已受理台数（不是最终成功台数） */
  ok: number;
  /** 未受理台数，**包含被跳过的**；逐台明细里的 skipped 才是可区分的跳过 */
  failed: number;
  /** 因前序失败被跳过的台数（failed 的子集，仅为展示方便） */
  skipped?: number;
  results: BatchCreateItemResult[];
}

export interface BatchCreateRequest<T> {
  items: T[];
  /** 幂等键：同一账号重复提交同一个键不会重复建机 */
  batch_id?: string;
  stop_on_error?: boolean;
}

export interface VmDiskConfig {
  key: string;
  storage: string;
  size: string;
  format?: string;
  volume?: string;
  interface?: string;
}

export interface VmNetworkConfig {
  key: string;
  /** PVE 返回的接口名（如 net0）。部分后端字段用 interface，展示时需兼容 key。 */
  interface?: string;
  bridge?: string;
  model?: string;
  macaddr?: string;
  /* VLAN tag：后端两个字段名都出现过（PVE 配置里写作 tag） */
  vlan_tag?: number | string;
  tag?: number | string;
  /* 开关与数值参数：PVE 配置里全是字符串（firewall=1 / link_down=1 / mtu=14500），
     过 JSON 后也可能是数字或 bool，所以这里按实际放宽 */
  firewall?: boolean | string | number;
  /** 限速，单位 MB/s */
  rate?: number | string;
  /** 链路被人为关闭（link_down=1） */
  link_down?: boolean | string | number;
  mtu?: number | string;
  /** 多队列网卡队列数 */
  queues?: number | string;
  /** PVE 原始配置值，展示与排障用 */
  raw?: string;
}

export interface VmAgentInterface {
  name: string;
  hardware_address?: string;
  ip_addresses?: Array<{ ip_address: string; prefix?: number; ip_address_type?: string }>;
}

export interface VmDetail {
  node: string;
  vmid: number;
  name: string;
  status: VmStatus;
  template?: number | boolean;
  config: VmConfig;
  /** 实时资源 */
  cpu?: number;
  /** QEMU 的 status/current 里没有 maxcpu，vCPU 数在 cpus 字段 */
  cpus?: number;
  maxcpu?: number;
  mem?: number;
  maxmem?: number;
  /**
   * 注意：QEMU 虚拟机的 status.disk 恒为 0（那是容器才有的字段），
   * maxdisk 是磁盘的分配总量。所以这两个字段不能当「已用 / 容量」用。
   */
  disk?: number;
  maxdisk?: number;
  uptime?: number;
  /**
   * 异常 QMP 运行态（``io-error`` / ``guest-panicked`` …）。
   *
   * 详情页的 ``status`` 来自 ``status/current``，那里同样只有 running /
   * stopped —— 一台 I/O 出错被 QEMU 挂起的机器看起来一切正常。这个字段由
   * 实时推送补齐（见 hooks/useMetricsStream），后台轮询里没有。
   */
  qmpstatus?: string | null;
  /**
   * 面板正对这台机器做的操作（重启中 / 关机中 / 挂起中 …）。
   *
   * 与列表页同一个来源：``/vms/operations`` 登记、实时帧下发（见
   * ``hooks/useMetricsStream``）。详情接口本身不返回它 —— 操作态是「正在
   * 发生什么」，不是「这台机器是什么」，两者的过期与清理规则也不同。
   */
  operation?: GuestOperationKind;
  /** 操作开始时间（秒级 Unix 时间戳），配合 operation 判断是否耗时较长 */
  operation_started_at?: number;
  /** 创建时间；面板记录优先，其次 PVE 的 `meta.ctime`，都没有时为 null */
  created?: number | null;
  /**
   * 来源模板：这台机器从哪个模板克隆来的（模板已删时 name 为空串）。
   *
   * 新建、ISO 安装、导入出来的机器没有来源模板，这里是 null —— 那是「确实没有」，
   * 不是「没查到」。链接克隆的机器尤其要看这一行：磁盘依赖该模板，模板一删这台
   * 机器就起不来了。
   */
  source_template?: { node: string; vmid: number; name: string } | null;
  disks: VmDiskConfig[];
  networks: VmNetworkConfig[];
  /** 配置里是否启用了 QEMU Guest Agent（agent: 1 / enabled=1）*/
  agent_enabled: boolean;
  /** Guest Agent 是否真的回话了（虚拟机没运行时恒为 false）*/
  agent_available: boolean;
  /** 客户机内网卡（来自 Guest Agent）*/
  agent_interfaces?: VmAgentInterface[];
  tags?: string;
  lock?: string;
}

export interface VmConfig {
  /** 常用字段，其余走索引签名 */
  name?: string;
  description?: string;
  memory?: number | string;
  balloon?: number | string;
  cores?: number | string;
  sockets?: number | string;
  cpu?: string;
  cpuunits?: number | string;
  vcpus?: number | string;
  ostype?: string;
  bios?: string;
  machine?: string;
  scsihw?: string;
  boot?: string;
  onboot?: number | boolean;
  agent?: number | string;
  bootdisk?: string;
  iso?: string;
  /* 高级硬件 */
  /** NUMA 开关（0/1） */
  numa?: number | boolean;
  /** 整机 CPU 亲和性 cpuset，如 "0-7" */
  affinity?: string;
  /** EFI 变量盘，值形如 "local-lvm:1,efitype=4m,pre-enrolled-keys=1" */
  efidisk0?: string;
  /** 虚拟 TPM，值形如 "local-lvm:4,version=v2.0" */
  tpmstate0?: string;
  /** 磁盘 / 网卡 / cloud-init 等动态字段 */
  [key: string]: string | number | boolean | undefined;
}

export interface VmCreateDisk {
  storage: string;
  size: number;
  interface: string;
  format?: string;
}

export interface VmCreateNetwork {
  bridge: string;
  model: string;
  vlan_tag?: number | null;
  firewall?: boolean;
  macaddr?: string;
  /** 速率上限（MB/s）。留空 = 不限速；PVE 的 net 行里就是 `rate=`。 */
  rate?: number | null;
  /** 用户选定的 IP 地址池 id。只用于「DHCP → 地址池」时从哪个池分配，
   *  不写入 PVE 配置。多个池共享同一网桥 / VLAN 时，靠它区分业务网 / 测试网。 */
  pool_id?: string | null;
}

/* ---- 高级硬件（NUMA 绑定 / EFI 盘 / 虚拟 TPM）----
   后端 PVE 的 numaN 是一节点一项；cpus 必填，memory 留空时由后端按节点数均分。 */

export interface NumaNodeSpec {
  /** 本节点分到的逻辑 CPU，cpuset 写法，如 "0-3,8-11" */
  cpus: string;
  /** 本节点内存（MB）。留空由后端均分总内存 */
  memory?: number | null;
  /** 绑定的宿主机 NUMA 节点，如 "0" / "0-1"。留空=只做客户机内部拓扑 */
  hostnodes?: string;
  /** 内存策略，仅在给了 hostnodes 时生效 */
  policy?: string;
}

/** EFI 变量盘（PVE efidisk0）。Windows 11 必需 */
export interface EfiDiskSpec {
  storage: string;
  /** 4m 才支持 pre-enrolled-keys（Win11 安全启动） */
  efitype?: string;
  pre_enrolled_keys?: boolean;
  /** 容量 MB，EFI 变量盘极小 */
  size?: number;
}

/** 虚拟 TPM（PVE tpmstate0）。Windows 11 必需 */
export interface TpmSpec {
  storage: string;
  version?: string;
  /** 容量 MB，PVE 最小 4 */
  size?: number;
}

export interface CloudInitConfig {
  enabled: boolean;
  user?: string;
  password?: string;
  ssh_keys?: string;
  /**
   * 逐张网卡的地址。
   *
   * `pool_id` 只在 `ip === 'dhcp'` 时有意义：克隆模式下网卡沿用模板（请求体里
   * 没有 networks），网段只能从这里带 —— 不带的话后端只能按网桥猜一个池。
   */
  ip_configs?: Array<{ ip: string; gateway: string; pool_id?: string }>;
  nameserver?: string;
  searchdomain?: string;
}

/* ---------------------------------------------------------------------------
   重置客户机内用户口令（虚拟机 / 容器共用）
   --------------------------------------------------------------------------- */

/** 重置通道。容器只有 ssh 一条，虚拟机有 agent / cloudinit 两条 */
export type GuestPasswordMethodId = 'agent' | 'cloudinit' | 'ssh';

/** 一条重置通道的可用性与说明（后端探测后回传，前端渲染成单选） */
export interface GuestPasswordMethod {
  id: GuestPasswordMethodId;
  label: string;
  description: string;
  available: boolean;
  /** 不可选的原因；available=false 时必定有值 */
  reason: string;
  /** 这条路会不会重启客户机 */
  restarts: boolean;
}

/** 「这台客户机现在能怎么改口令」的探测结果 */
export interface GuestPasswordMethods {
  kind: 'qemu' | 'lxc';
  node: string;
  vmid: number;
  running: boolean;
  methods: GuestPasswordMethod[];
  /** 后端推荐的方式；一条都不可用时为空串 */
  recommended: string;
  /** 默认用户名 */
  username: string;
  /** 容器走 ssh 时命中的受管主机（仅容器有） */
  ssh_host?: { name: string; host: string; username: string };
}

export interface GuestPasswordRequest {
  username: string;
  password: string;
  /** 留空 = 用后端推荐的方式（不重启的优先） */
  method?: GuestPasswordMethodId | '';
}

export interface GuestPasswordResult {
  ok: boolean;
  method: GuestPasswordMethodId;
  username: string;
  detail: string;
  /** 是否已经重启客户机（cloud-init 那条路会） */
  restarted: boolean;
  /** cloud-init 那条路带回的重启任务 UPID */
  task: string;
}

/* ---------------------------------------------------------------------------
   硬件增删（虚拟机详情 → 硬件）
   --------------------------------------------------------------------------- */

/** 新增一块磁盘。interface 留空时由后端挑第一个空闲的 scsi 槽位 */
export interface VmAddDiskRequest {
  storage: string;
  /** 容量，单位 GB */
  size: number;
  interface?: string;
  format?: string;
  discard?: boolean;
  ssd?: boolean;
}

/** 新增一张网卡，键名（netN）由后端挑空位 */
export interface VmAddNetworkRequest {
  bridge: string;
  model?: string;
  vlan_tag?: number | null;
  firewall?: boolean;
  macaddr?: string;
  rate?: number | null;
}

/** 新增硬件后后端回传的结果：实际落到了哪个键 */
export interface VmHardwareResult {
  task: string;
  key: string;
  value?: string;
}

/* ===========================================================================
   LXC 容器
   =========================================================================== */

/** 容器网卡（netN）。与虚拟机不同：IP 直接写在网卡行里，没有 cloud-init */
export interface LxcNetworkConfig {
  /** 键名，如 net0 */
  interface: string;
  /** 容器内的接口名，如 eth0 */
  name?: string;
  bridge?: string;
  /** dhcp | manual | 192.168.1.50/24 */
  ip?: string;
  gw?: string;
  ip6?: string;
  gw6?: string;
  tag?: string;
  firewall?: string;
  hwaddr?: string;
  rate?: string;
  mtu?: string;
  /** PVE 原始配置值，展示与排障用 */
  raw?: string;
}

/** 容器挂载点（mpN） */
export interface LxcMountConfig {
  interface?: string;
  storage?: string;
  volid?: string;
  size?: string;
  /** 容器内的挂载路径 */
  mp?: string;
  raw?: string;
}

/** rootfs（容器系统盘）。创建前是「存储:GiB」，创建后 PVE 换成 volid */
export interface LxcRootfsConfig {
  interface: string;
  storage: string;
  volid: string;
  size: string;
  raw?: string;
}

export interface LxcDetail {
  node: string;
  vmid: number;
  name: string;
  hostname?: string;
  type: 'lxc';
  status: VmStatus;
  template?: number | boolean;
  config: VmConfig;
  /** 系统盘 */
  rootfs: LxcRootfsConfig;
  /** 额外挂载点（mp0…mpN） */
  mounts: LxcMountConfig[];
  networks: LxcNetworkConfig[];
  /** 特权容器 = false；非特权（推荐、更安全）= true */
  unprivileged: boolean;
  features?: string;
  ostemplate?: string;
  tags?: string;
  description?: string;
  nameserver?: string;
  searchdomain?: string;
  /** 是否已注入 SSH 公钥（后端只回布尔值，不回明文） */
  ssh_keys_set?: boolean;
  /**
   * 来源模板。两种形态：
   * - 克隆 / 重装来的：`vmid > 0`，`name` 是来源模板机的名字；
   * - 用系统模板（vztmpl）新建的：`vmid === 0`，`name` 是模板文件名 ——
   *   这种容器没有「来源机器」，来源就是那个模板文件。
   * 都没有时为 null（确实没有来源，不是没查到）。
   */
  source_template?: { node: string; vmid: number; name: string } | null;

  /* 实时资源 */
  cpu?: number;
  cpus?: number;
  maxcpu?: number;
  mem?: number;
  maxmem?: number;
  /**
   * 与虚拟机相反：容器的 disk / maxdisk 是**真实**用量，可以直接算百分比，
   * 不需要像 QEMU 那样进客户机跑 df。
   */
  disk?: number;
  maxdisk?: number;
  swap?: number;
  maxswap?: number;
  uptime?: number;
  /** 创建时间；面板记录优先，容器普遍没有 PVE 的 `meta` 记录，通常为 null */
  created?: number | null;
  netin?: number;
  netout?: number;
  diskread?: number;
  diskwrite?: number;
  lock?: string;
  /**
   * 面板发起的操作态（见 `/vms/operations`）。与列表页同源：启停过程中
   * `status` 可能还是旧值，只有它能把徽标换成「重启中 / 关机中」。
   */
  operation?: GuestOperationKind;
  /** 操作开始时间（秒级 Unix 时间戳），配合 operation 判断是否耗时较长 */
  operation_started_at?: number;
}

/** 节点上可用的容器模板（vztmpl） */
export interface LxcTemplateItem {
  volid: string;
  storage: string;
  name: string;
  size?: number;
  ctime?: number;
  /**
   * 这份 vztmpl 是在哪台节点上看到的。**本地存储的两个节点可以各有一份同名文件，
   * volid 完全相同**（都叫 `local:vztmpl/debian-12.tar.zst`），只有节点能区分；
   * 共享存储才是同一份，后端已按 volid 去重且 ``shared`` 为 true。
   */
  node?: string;
  shared?: boolean;
  connection_id?: string;
  connection_name?: string;
  /** 是否已下线（仅管理员请求 include_hidden 时出现） */
  hidden?: boolean;
}

/** 创建容器时的网卡配置 */
export interface LxcCreateNetwork {
  bridge: string;
  /** 容器内接口名；留空后端按 eth0 / eth1 顺序分配 */
  name?: string;
  /** dhcp | manual | 192.168.1.50/24 */
  ip?: string;
  gateway?: string;
  /** dhcp | auto | <IPv6/CIDR>；留空不配 IPv6 */
  ip6?: string;
  gateway6?: string;
  vlan_tag?: number | null;
  firewall?: boolean;
  hwaddr?: string;
  rate?: number | null;
  mtu?: number | null;
  /** 同 VmCreateNetwork.pool_id：用户选定的地址池，只用于 DHCP → 地址池分配，
   *  不写进 PVE 的 netN 行。 */
  pool_id?: string | null;
}

/** 创建容器时的挂载点 */
export interface LxcCreateMount {
  storage: string;
  /** 容量，单位 GB */
  size: number;
  /** 容器内挂载路径，如 /data */
  mp: string;
  backup?: boolean;
  acl?: boolean;
}

/**
 * 容器初始化。**没有 cloud-init** —— 只能给 root 口令与 SSH 公钥，
 * 所以这里没有 user / ip_configs 那些字段。
 */
export interface LxcSetupConfig {
  password?: string;
  /** 多行粘贴的 SSH 公钥，写入容器内 /root/.ssh/authorized_keys */
  ssh_keys?: string;
  nameserver?: string;
  searchdomain?: string;
}

export interface LxcCreateRequest {
  node: string;
  vmid?: number;
  /** 主机名 / 名称 */
  name: string;
  /** 系统模板 volid，如 local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst */
  ostemplate: string;
  /** rootfs 落在哪个存储 */
  storage: string;
  /** rootfs 容量，单位 GB */
  rootfs: number;
  memory: number;
  swap: number;
  cores: number;
  cpulimit?: number | null;
  cpuunits?: number | null;
  unprivileged?: boolean;
  /** nesting / keyctl / fuse / mknod / mount */
  features?: string[];
  ostype?: string;
  networks?: LxcCreateNetwork[];
  mounts?: LxcCreateMount[];
  setup?: LxcSetupConfig;
  start_on_boot?: boolean;
  protection?: boolean;
  tags?: string;
  description?: string;
  /** 创建完成后是否立即启动 */
  start?: boolean;
}

export interface LxcCreateResponse {
  task: string;
  vmid: number;
  node: string;
  type: 'lxc';
  /** 额外挂载点逐块处理结果 */
  disk_results?: DiskResult[];
}

export interface LxcCloneRequest {
  /** 省略 = 由后端分配下一个可用 VMID（克隆对话框已不再让用户填号） */
  newid?: number;
  hostname?: string;
  target_storage?: string;
  target_node?: string;
  description?: string;
  /** 必须显式确认：克隆会真实创建一个新容器 */
  confirm?: boolean;
}

export interface LxcResizeRequest {
  /** rootfs 或 mpN */
  disk: string;
  /** 绝对值（20G）或增量（+10G） */
  size: string;
}

export interface LxcMoveRequest {
  /** rootfs 或 mpN */
  volume: string;
  storage: string;
  delete_source?: boolean;
}

export interface LxcMigrateRequest {
  target_node: string;
  /**
   * 迁移完成后在目标节点启动容器。
   *
   * 注意：LXC **没有在线迁移**（PVE 会回 ``lxc live migration is currently not
   * implemented``），所以这里没有 online 字段 —— 迁移期间容器必然停机，`restart`
   * 只决定迁完要不要自动拉起。
   */
  restart?: boolean;
}

/** 容器可改的配置项（其余 PVE 键走索引签名） */
export interface LxcConfigUpdate {
  hostname?: string;
  memory?: number;
  swap?: number;
  cores?: number;
  cpulimit?: number | null;
  cpuunits?: number | null;
  description?: string;
  tags?: string;
  onboot?: number;
  protection?: number;
  nameserver?: string;
  searchdomain?: string;
  [key: string]: string | number | boolean | null | undefined;
}

/* ---------------------------------------------------------------------------
   Guest 下发配额（全局容量上限，不是按用户分配）
   ---------------------------------------------------------------------------
   虚拟机与容器**各有一份额度**，互不占用：容器堆满不会吃掉虚拟机的额度。
   --------------------------------------------------------------------------- */

/**
 * 平台全局护栏的读数（只有能管理面板设置的人会拿到数字）。
 *
 * 与顶层字段的关系：``scope === 'global'`` 时顶层就是这份数；普通用户的顶层
 * 是「自己名下」的口径，``global`` 为 ``null``（不泄露集群规模）。
 */
export interface GlobalQuotaInfo {
  /** 全平台总配额；null = 不限制 */
  quota: number | null;
  /** 全平台现有数量（跨所有 PVE 连接，**不含模板** —— 模板不进这本账） */
  used: number;
  /** 被排除在 ``used`` 之外的模板台数（只用于说明统计范围，不占额度） */
  templates: number;
  /** 全平台还能下发几台；null = 不限制 */
  remaining: number | null;
  /** 是否启用了全局配额 */
  limited: boolean;
}

export interface VmQuotaInfo {
  /** vm = 虚拟机额度；lxc = 容器额度 */
  kind?: 'vm' | 'lxc';
  /** 该类 guest 的中文名（"虚拟机" / "容器"），直接用于文案 */
  label?: string;
  /**
   * 读数口径：
   * * ``user`` —— 普通用户：顶层 ``quota/used/remaining`` 只描述**自己名下**；
   * * ``global`` —— 能管理面板设置的人（含管理员）：顶层是**全平台**读数，
   *   设置页回显「已用 / 上限」用它。
   */
  scope?: 'user' | 'global';
  /** 总配额：最多能下发多少台。null = 不限制（口径见 ``scope``） */
  quota: number | null;
  /**
   * 现有数量（口径见 ``scope``）：
   * * ``global`` —— 全平台非模板台数（模板不占全局额度）；
   * * ``user`` —— 自己名下台数（按人分配那层仍按预分配容量记账，含模板）。
   */
  used: number;
  /** 被排除在全局 ``used`` 之外的模板台数；只有 ``scope === 'global'`` 才有 */
  templates?: number;
  /** 还能下发几台；null = 不限制 */
  remaining: number | null;
  /** 是否启用了配额限制（任一层） */
  limited: boolean;
  /** 当前用户此刻能否创建（全局护栏与个人额度取最严；管理员恒为 true） */
  can_create: boolean;
  /** 统计现有台数时的错误（例如某条 PVE 连不上）；null = 正常 */
  count_error: string | null;
  /** 全局护栏明细；只有能管理设置的人有值，普通用户为 null */
  global?: GlobalQuotaInfo | null;
  /** 个人额度的来源（user / role / none），仅 user 口径返回 */
  source?: 'user' | 'role' | 'none';
}

/* ---------------------------------------------------------------------------
   资源额度（按所有者分配的那一层）

   与上面 VmQuotaInfo 的区别：那个是**全局**台数上限（整个集群、所有人共享）；
   这里是**按人**配置的额度，维度是台数 / 核数 / 内存 / 磁盘 / 快照。

   字段为 ``null`` = 这一项不限制；``0`` = 明确禁止（而「整份配置不存在」表示
   这一层不生效、继续往下继承 —— 见后端 app/quota.py 的三层说明）。
   --------------------------------------------------------------------------- */

/** 一类客户机（虚拟机 / 容器）的额度 */
export interface GuestQuotaLimits {
  /** 名下台数 */
  count: number | null;
  /** 名下核数合计（总量） */
  cores: number | null;
  /** 名下内存合计，MB（总量） */
  memory_mb: number | null;
  /** 名下磁盘合计，GB（总量） */
  disk_gb: number | null;
  /** 单台核数封顶 */
  max_cores: number | null;
  /** 单台内存封顶，MB */
  max_memory_mb: number | null;
  /** 单台磁盘封顶，GB */
  max_disk_gb: number | null;
}

/** 快照额度 */
export interface SnapshotQuotaLimits {
  /** 名下快照总数 */
  count: number | null;
  /** 单台机器的快照数 */
  per_guest: number | null;
}

/** 一份完整额度（用户级与角色默认共用这一种形状） */
export interface IpQuotaLimits {
  /** 名下主 IP 地址数（每台机器最多一条） */
  count: number | null;
}

export interface QuotaLimits {
  vm: GuestQuotaLimits;
  ct: GuestQuotaLimits;
  snapshot: SnapshotQuotaLimits;
  ip: IpQuotaLimits;
}

/**
 * 一份「增量」额度：只写还要增加多少，缺省 = 这一项不变。
 *
 * 与 :interface:`QuotaLimits` 的 ``null`` 语义不同：这里的 ``null`` / 缺省不是
 * 「不限制」，而是「不申请」。已经不受限的项不能再用增量表达，后端会拒绝。
 */
export interface GuestQuotaDelta {
  count?: number;
  cores?: number;
  memory_mb?: number;
  disk_gb?: number;
  max_cores?: number;
  max_memory_mb?: number;
  max_disk_gb?: number;
}

export interface QuotaDelta {
  vm?: GuestQuotaDelta;
  ct?: GuestQuotaDelta;
  snapshot?: { count?: number; per_guest?: number };
  ip?: { count?: number };
}

/** 某一组额度的用量（后端按字节累加，这里已换算成 MB / GB） */
export interface QuotaUsage {
  count: number;
  cores: number;
  memory_mb: number;
  disk_gb: number;
}

/**
 * 读数字典里的用量（``GET /api/quota/me``）。
 *
 * 比 :interface:`QuotaUsage` 松：快照那组只有 ``count`` —— 核数 / 内存 / 磁盘记的
 * 是「预分配容量」，快照不改配置，与它们无关。
 */
export interface QuotaGroupUsage {
  count: number;
  cores?: number;
  memory_mb?: number;
  disk_gb?: number;
}

/** 额度是哪一层给的 */
export type QuotaSource = 'user' | 'role' | 'none';

/**
 * 一组额度的读数（``GET /api/quota/me``）。
 *
 * ``limits`` 用扁平的 ``字段 → 数字 | null``：分组不同字段也不同（快照组只有
 * ``count`` / ``per_guest``），用联合类型反而要在每个调用点收窄。
 */
export interface QuotaGroupReport {
  limits: Record<string, number | null>;
  /**
   * 名下用量；``null`` = 这一组没配额度、也就没去统计（快照要逐台向 PVE 枚举，
   * 没配就不查）。
   */
  usage: QuotaGroupUsage | null;
  /** 还能用多少；``null`` = 不限制。**可以是负数**（下调额度后已建的机器会超出） */
  remaining: Record<string, number | null> | null;
  /** 统计不全时的原因；非空 = 这一次的用量不可信（后端会直接拒绝下发） */
  error: string;
}

/**
 * 额度总览里的一行（``GET /api/quota/overview``，管理端）。
 *
 * 与 :interface:`MyQuotaReport` 的区别：那是「我自己」的读数，这是**所有用户**
 * 的一行一条 —— 额度唯一需要管理员持续做的决策是「要不要给谁放宽」，得先看得见
 * 谁快满了。
 */
export interface QuotaOverviewRow {
  username: string;
  role: string;
  source: QuotaSource;
  /** 三层解析之后的**最终生效**额度，不是某一层的原始配置 */
  limits: QuotaLimits;
  /** 名下用量（预分配容量：配了多大，不是实际占了多少） */
  usage: { vm: QuotaUsage; ct: QuotaUsage };
  /** 还能用多少；``null`` = 那一项不限制。**可以是负数**（下调额度后已建的会超出） */
  remaining: {
    vm: Record<string, number | null>;
    ct: Record<string, number | null>;
  };
  /** 不受额度约束（超管，或带 ``*`` 的角色） */
  bypass: boolean;
}

/** 额度总览（``GET /api/quota/overview``） */
export interface QuotaOverviewReport {
  users: QuotaOverviewRow[];
  /**
   * 集群读数不全的原因；非空 = 用量偏小。
   * **界面必须把它说出来** —— 当成「大家都还没用」会让管理员配错额度。
   */
  error: string;
}

/** 我自己的额度与用量 */
export interface MyQuotaReport {
  username: string;
  role: string;
  source: QuotaSource;
  /** 管理员（或带 ``*`` 的角色）不受额度约束 */
  bypass: boolean;
  groups: {
    vm: QuotaGroupReport;
    ct: QuotaGroupReport;
    snapshot: QuotaGroupReport;
    ip: QuotaGroupReport;
  };
}

/** 某个用户的额度读数（管理端） */
export interface UserQuotaReport {
  username: string;
  role: string;
  /** 用户级额度；``null`` = 没配过（继承角色） */
  quota: QuotaLimits | null;
  configured: boolean;
  updated: number | null;
  updated_by: string;
  /** 该用户所属角色的默认额度 */
  role_quota: QuotaLimits | null;
  role_configured: boolean;
  /** 最终生效的那一份 */
  effective: QuotaLimits;
  source: QuotaSource;
  bypass: boolean;
  /** 他名下的实时用量（顺手带的，管理员据此才知道配多少合适） */
  usage?: {
    vm: QuotaUsage;
    ct: QuotaUsage;
    /** 快照：只有配了快照额度时才有值（后端才去逐台枚举） */
    snapshot?: QuotaGroupUsage | null;
    /** 统计不全时的原因；非空 = 这次的用量偏小 */
    error: string;
  } | null;
}

/** 某个角色的默认额度读数 */
export interface RoleQuotaReport {
  role: string;
  quota: QuotaLimits | null;
  configured: boolean;
  /** 有多少人的额度会从这份默认里来（改之前先看看影响到谁） */
  user_count: number;
  bypass: boolean;
}

/* ---------------------------------------------------------------------------
   虚拟机 / 容器的手动补充信息（面板侧，见后端 routers/vm_meta.py）
   --------------------------------------------------------------------------- */

/**
 * 一条手动 IP 记录。
 *
 * 只用于展示：面板不会把它写回 PVE 的 ipconfig / net0，
 * 它存在的意义是补齐「Guest Agent 没开、容器又用 DHCP」时看不到地址的场景。
 */
export interface VmMetaEntry {
  ip: string;
  /**
   * 面板侧记录的操作系统家族 key（如 `tencent` / `openwrt`，见 utils/osFamily）。
   *
   * 列表的「操作系统」列先读它，读不到再从来源模板名推断。运维可以在「备注」
   * 弹窗里纠正（PVE 的 ostype 对导入 / 手工建的机器经常是错的）；空串等价于
   * 没记录。它**不会**写回 PVE 的 ostype。
   */
  os?: string;
  /**
   * 手工关联的「来源模板」。
   *
   * 面板对系统的另一条证据是「从哪张模板克隆的」，但那是从审计里推出来的 ——
   * 恢复备份、在 PVE 界面克隆、装 ISO 建的机器根本没有这条记录。手工关联一张
   * 模板相当于把线索补上：列表的系统徽标、模板名回填与重装推荐都会用它。
   * `name` 只是关联当时的存档，模板被改名 / 删除后仍然显示「当初关联的是哪张」。
   */
  template?: { node: string; vmid: number; name: string };
  /**
   * 系统信息快照：隔离 / 解除隔离 / 开机时由后端主动采集（见 app/guest_osinfo）。
   *
   * 它解决的是「读不到的瞬间」：隔离把机器关掉、取证快照上锁、迁移期间 config
   * 短暂不可读时，面板侧至少还有一份上次确认过的系统信息 —— 列表的「操作系统」
   * 列据此兜底，不至于退化成「—」，解除隔离时也能用它把缺失的标注补回来。
   * 采集失败**不会**清空任何字段。
   */
  snapshot?: VmOsSnapshot;
  /** 快照采集时间（秒） */
  snapshot_at?: number;
  /** true = 面板自动采集（非人工填写），用于区分「系统补的」与「人改的」 */
  auto?: boolean;
  /** 填写人；普通用户只拿得到自己填的条目 */
  by?: string;
  /** 填写时间（秒） */
  at?: number;
}

/** 一次系统信息采集的结果（PVE config 里「这台机器是什么系统」的那一部分）。 */
export interface VmOsSnapshot {
  /** PVE 的 ostype（qemu: l26 / win11；lxc: debian / ubuntu …） */
  ostype?: string;
  /** 由 ostype 推出的面板家族 key（windows / linux / debian …） */
  family?: string;
  /** 机器名（qemu 的 name / lxc 的 hostname） */
  name?: string;
  /** lxc 的主机名 */
  hostname?: string;
  /** 容器模板卷（lxc 独有） */
  ostemplate?: string;
  /** 架构 */
  arch?: string;
  cores?: string;
  sockets?: string;
  /** 内存（MB，PVE 原样字符串） */
  memory?: string;
  kind?: 'qemu' | 'lxc' | string;
  /** 采集原因：quarantine / release / power.start … */
  reason?: string;
  /** 采集时刻（秒） */
  taken_at?: number;
}

export interface VmMetaListResult {
  /** 键为 `<connection_id>|<node>|<vmid>`，与后端 _entry_key 一致 */
  items: Record<string, VmMetaEntry>;
}

/* ---------------------------------------------------------------------------
   客户机磁盘用量（Guest Agent）
   --------------------------------------------------------------------------- */

/** 客户机内一个文件系统的用量。后端经 Guest Agent 在客户机里执行 df 取回 */
export interface VmGuestFilesystem {
  /** 设备名，如 /dev/mapper/centos-root */
  filesystem: string;
  /** 挂载点，如 / 或 /boot */
  mountpoint: string;
  total_bytes: number;
  used_bytes: number;
  available_bytes: number;
  /** 已用百分比（0-100，保留一位小数） */
  percent: number;
}

export interface VmDiskUsage {
  filesystems: VmGuestFilesystem[];
  /** 解析不出内容时后端回传的原始输出，用于排查少见的 df 实现 */
  raw?: string;
}

/* ---------------------------------------------------------------------------
   模板
   --------------------------------------------------------------------------- */

/** 集群中的一个模板 */
export interface TemplateItem {
  node: string;
  vmid: number;
  name: string;
  status: string;
  template: boolean;
  /**
   * 是虚拟机模板（qemu）还是容器模板（lxc）—— PVE 对两者都给 ``template=1``。
   * 前端据此决定克隆 / 删除走哪套接口：两者的参数与能力不同（容器没有链接克隆）。
   */
  guest_type?: 'qemu' | 'lxc';
  /** 客户机 OS 类型；后端当前未填充，保留以便与 VmSummary 对齐 */
  type?: string;
  /**
   * PVE 自己认的客户机系统类型（`l26` / `win11` / `debian` …），读自 guest config。
   * **同名模板不等于同系统**：两台 PVE 上各有一台叫 `ubuntu24` 的模板，其中一台
   * 可能是 Windows。OS 图标必须靠它兜底，不能只看名称。
   */
  ostype?: string;
  /** 模板自带的 cloud-init 用户名（PVE 配置里的 ciuser）；克隆时作为默认用户名 */
  ciuser?: string;
  maxcpu?: number;
  maxmem?: number;
  maxdisk?: number;
  disk?: number;
  /**
   * 系统盘容量（GB，整数）。选资源规格时据此判断「装不装得下」：规格盘小于它
   * 时克隆出来的机器会背着模板那块盘，缩盘又会把分区表截断。
   *
   * `null` / `undefined` = 读不到（节点离线、模板刚被删）—— 按「未知」处理，
   * 不拦截，由后端在创建时再判一次。
   */
  rootfs_gb?: number | null;
  tags?: string;
  uptime?: number;
  pool?: string;
  /** 所属 PVE 连接：多主机场景下节点名与 VMID 可能重复，必须靠它区分 */
  connection_id?: string;
  connection_name?: string;
  /**
   * 模板磁盘所在的存储名（去重）。
   *
   * 用来判断「能不能把模板克隆到另一台节点」：跨节点克隆要求这些存储既是
   * **共享**存储、又在目标节点上挂着（PVE 的 clone 接口带 `target` 时的限制）。
   * 空数组表示没读到配置 —— 此时按「未知」处理，不据此拦候选。
   */
  storages?: string[];
  /**
   * 是否已下线。默认列表不返回已下线项；管理员传 `include_hidden` 后才会
   * 看到，并据此显示「已下线」提示。普通用户永远拿不到 `hidden=true` 的项。
   */
  hidden?: boolean;
}

/**
 * 系统模板页勾选的「快速部署默认镜像」。
 *
 * `key` 是具体副本的身份键：`connection_id + node + vmid/volid`。名称不参与，
 * 两张同名但 VMID 不同的模板互不串台；旧配置里的名称聚合键在后端读取 / 保存时
 * 会迁移为身份键。名称与容量只是快照，用于模板页显示和「已失效」提示。
 */
export interface FeaturedTemplate {
  connection_id?: string;
  node: string;
  /** qemu：模板 VMID；lxc（vztmpl 文件）没有 VMID */
  vmid?: number;
  /** lxc：卷标识，如 local:vztmpl/debian-12.tar.zst */
  volid?: string;
  name: string;
  /** 保存时的容量快照：qemu 用系统盘 GB，lxc 用文件大小字节；排序必须用实时值 */
  rootfs_gb?: number | null;
  size?: number | null;
  key: string;
  /** 是否已下线（仅管理员请求 include_hidden 时出现） */
  hidden?: boolean;
}

/** 模板类型：qemu = 虚拟机模板，lxc = 容器系统模板（vztmpl 文件） */
export type FeaturedTemplateKind = 'qemu' | 'lxc';

/** `GET/PUT /api/templates/featured` 的返回体 */
export interface FeaturedTemplates {
  templates: FeaturedTemplate[];
}

/**
 * 存储里的一个容器**系统模板**（vztmpl，`*.tar.zst`）。
 *
 * 与 :interface:`TemplateItem` 不是一回事：那边是「被转成模板的机器」（有 VMID，
 * 用来克隆）；这边是**文件**（没有 VMID，用来新建容器时选操作系统）。PVE 里两者
 * 都叫「模板」，界面上必须分清楚，否则模板页会把「有 2 个系统模板」显示成 0。
 */
export interface CtSystemTemplate {
  /**
   * 枚举到它的那个节点。**共享存储**上这个值只代表「从哪个节点读到的」，
   * 模板本身集群内任意节点都能用（见 `shared`）。
   */
  node: string;
  storage: string;
  /** 卷标识，如 `local:vztmpl/rocky-9-default_20240912_amd64.tar.xz` */
  volid: string;
  name: string;
  size?: number;
  /** 解包后大约需要的根盘（GB）：容器 rootfs 低于它会在解包阶段失败 */
  min_rootfs_gb?: number;
  ctime?: number;
  /**
   * 所在的存储是共享存储（CephFS / NFS 这类）。
   *
   * 后端按卷去重，共享存储上的同一个卷只会返回一条（否则每个节点都会列一遍，
   * 同一个模板重复 N 次）。界面据此把节点名换成「共享」，避免暗示它只属于
   * 某一个节点。
   */
  shared?: boolean;
  connection_id?: string;
  connection_name?: string;
  /** 是否已下线（仅管理员请求 include_hidden 时出现） */
  hidden?: boolean;
}

/**
 * 一条模板上下线记录（`GET/PUT /api/templates/visibility`）。
 *
 * 身份与 featured 同口径：模板机用 `vmid`，容器系统模板文件用 `volid`；
 * `shared=true` 时后端把 `node` 存成空串，表示共享存储上的同一份文件。
 */
export interface TemplateVisibilityEntry {
  id?: number;
  guest_type: 'qemu' | 'lxc';
  connection_id: string;
  node: string;
  vmid?: number;
  volid?: string;
  name?: string;
  ostype?: string;
  shared?: boolean;
  hidden?: boolean;
  reason?: string;
  updated_by?: string;
  updated_at?: number;
}

/** `GET/PUT /api/templates/visibility` 的返回体 */
export interface TemplateVisibilityResponse {
  templates: TemplateVisibilityEntry[];
}

/** 节点上的一个 cloud 镜像（.img / .qcow2 / .raw）*/
export interface CloudImageItem {
  volid: string;
  storage: string;
  name: string;
  size?: number;
  format?: string;
  /**
   * 来自哪种存储内容：`import`（磁盘镜像）或 `iso`。
   * PVE 对这两个目录的扩展名规则不同，出问题时得知道该去哪个目录找。
   */
  content?: string;
  /**
   * 扩展名不在 PVE 会解析的容器清单里 —— 也就是说 PVE 可能把它按裸盘整块复制。
   *
   * 典型就是 Ubuntu 官方的 `*-cloudimg-amd64.img`：内容是 qcow2，名字却是
   * `.img`。这样导入出来的系统盘没有引导签名，开机会停在
   * `Boot failed: not a bootable disk`（见后端 `vmconfig.PVE_IMAGE_EXT`）。
   */
  import_risk?: boolean;
}

/**
 * 让 PVE 自己从 URL 把镜像下载进存储。
 *
 * 面板只转发参数、不代理字节：几十 GB 的镜像走面板既占内存又容易在反向代理层
 * 超时，PVE 的 download-url 是原生任务（进度、限速、重试都由它管）。
 */
export interface StorageDownloadRequest {
  node: string;
  storage: string;
  url: string;
  /** import（磁盘镜像，做模板用这个）、iso（安装盘）或 vztmpl（容器系统模板） */
  content?: 'iso' | 'import' | 'vztmpl';
  /** 不填就用 URL 最后一段。面板会按内容类型校正后缀（import 下 .img → .qcow2） */
  filename?: string;
  checksum?: string;
  checksum_algorithm?: string;
  verify_certificates?: boolean;
}

export interface StorageDownloadResult {
  /** PVE 任务 UPID，任务结束才有文件 */
  task: string;
  /** 下载完成后就是这一卷，可直接当作模板镜像来源 */
  volid: string;
  filename: string;
  /** 非空表示后缀被校正过（典型：.img → .qcow2，否则 PVE 会按裸盘复制） */
  renamed_to?: string;
}

/** PVE 官方容器模板目录条目（`GET /api/storages/aplinfo`） */
export interface AplInfoItem {
  /** 模板文件名，如 alpine-3.23-default_20261105_amd64.tar.xz */
  template: string;
  os: string;
  version: string;
  section: string;
  description: string;
  headline: string;
  /** 官方下载直链 */
  location: string;
  sha512sum: string;
  md5sum: string;
  architecture: string;
  package: string;
}

/** 各发行版官方容器模板条目（`GET /api/storages/ct-catalog`，Linux Containers 镜像索引） */
export interface CtCatalogItem {
  /** 产品标识，如 ubuntu:noble:amd64:default */
  id: string;
  os: string;
  release: string;
  /** 可读版本号（如 24.04），没有时退回 release */
  version_label: string;
  variant: string;
  arch: string;
  /** 建议保存到 vztmpl 的文件名（已按 PVE 规则归一化） */
  file: string;
  /** 官方下载直链（扁平 root.tar.xz） */
  url: string;
  /** 字节数 */
  size: number;
  sha256: string;
  updated: string;
}

/** 任意可挂载的 ISO / 镜像卷 */
export interface IsoItem {
  volid: string;
  storage: string;
  name: string;
  size?: number;
  content: string;
  format?: string;
  is_cloud_image?: boolean;
}

/** 构建模板的流水线请求 */
export interface TemplateFromImageRequest {
  node: string;
  name: string;
  vmid?: number;
  /** cloud 镜像的 volid，如 local:iso/ubuntu-24.04-cloudimg.img */
  image: string;
  /** 系统盘落地的存储池 */
  storage: string;
  memory?: number;
  cores?: number;
  /** 内存气球的最低保留量（MB）：设了它，克隆出来的机器才有可回收的余量 */
  balloon?: number;
  cpu_type?: string;
  ostype?: string;
  /** 目标磁盘大小（GB），仅在大于镜像原始大小时生效 */
  disk_size?: number;
  bridge?: string;
  net_model?: string;
  scsihw?: string;
  bios?: string;
  machine?: string;
  ci_user?: string;
  ci_password?: string;
  ssh_keys?: string;
  nameserver?: string;
  tags?: string;
  description?: string;
  start_on_boot?: boolean;
}

/** 流水线每一步的执行结果 */
export interface TemplateBuildStep {
  step: string;
  ok: boolean;
  detail?: string;
}

/** 自动制作模板的步骤计划项（后端实时更新每一步状态） */
export interface TemplateBuildPlanStep {
  key: string;
  step: string;
  status: 'pending' | 'running' | 'done' | 'failed' | 'skipped' | 'warn' | 'cancelled';
  detail: string;
}

export interface TemplateBuildResult {
  vmid: number;
  node: string;
  name?: string;
  success: boolean;
  steps: TemplateBuildStep[];
  task?: string;
}

/** 自动制作模板作业 */
export interface TemplateBuildJob {
  id: string;
  owner: string;
  connection: string;
  node: string;
  vmid: number;
  name: string;
  storage: string;
  image_storage: string;
  image_url: string;
  image: string;
  volume: string;
  /** 客户机系统类型（l26 / win11 等），乐观插入新模板时用 */
  ostype?: string;
  /** 模板标签（逗号分隔），乐观插入新模板时用 */
  tags?: string;
  disk_size: number;
  cores: number;
  memory: number;
  bridge: string;
  ci_user: string;
  status: 'running' | 'success' | 'failed' | 'cancelled';
  /** 用户已请求停止（流水线正在收尾） */
  cancel_requested?: boolean;
  stage: string;
  detail: string;
  steps: TemplateBuildStep[];
  /** 全流程步骤计划与状态（pending / running / done / failed / skipped / warn） */
  plan?: TemplateBuildPlanStep[];
  ip: string;
  template: boolean;
  created: number;
  finished: number;
  started_at: number;
}

export interface TemplateAutoBuildRequest {
  node: string;
  name: string;
  vmid?: number;
  /** vmid 只是向导预填的建议号（用户未手改）；被占用时后端自动换号 */
  vmid_auto?: boolean;
  storage: string;
  image?: string;
  url?: string;
  image_storage?: string;
  disk_size?: number;
  cores?: number;
  memory?: number;
  bridge?: string;
  ci_user?: string;
  ssh_keys?: string;
  tags?: string;
  description?: string;
  deleteImage?: boolean;
  /** 客户机类型（l26 / win11 等） */
  ostype?: string;
  /** CPU 类型（host / kvm64 等） */
  cpu_type?: string;
  /** 内存气球下限（MB）；不传则整份内存不回收 */
  balloon?: number;
}

/** 从模板克隆一台新虚拟机 */
export interface TemplateCloneRequest {
  source_node: string;
  source_vmid: number;
  target_node?: string;
  newid?: number;
  name: string;
  full?: boolean;
  storage?: string;
  memory?: number;
  cores?: number;
  /** 内存气球的最低保留量（MB）：覆盖模板自带的值（模板不带就是「整份内存」） */
  balloon?: number;
  ci_user?: string;
  ci_password?: string;
  ssh_keys?: string;
  /** 形如 "ip=dhcp" 或 "ip=10.0.0.5/24,gw=10.0.0.1"，多网卡用 ; 分隔 */
  ip_config?: string;
  nameserver?: string;
  description?: string;
  start?: boolean;
}

export interface TemplateCloneResult {
  vmid: number;
  node: string;
  task: string;
  start_task?: string;
  name: string;
  success: boolean;
}

/* ---------------------------------------------------------------------------
   仪表盘
   --------------------------------------------------------------------------- */

export interface DashboardTopEntry {
  node: string;
  vmid: number;
  name: string;
  cpu: number;
  maxcpu: number;
  mem: number;
  maxmem: number;
  uptime?: number;
  /** 所属 PVE 连接。榜单汇总全部连接，靠它才能链到正确的详情页 */
  connection_id?: string;
}

export interface DashboardTop {
  by_cpu: DashboardTopEntry[];
  by_memory: DashboardTopEntry[];
  total_running: number;
}

/** 仪表盘的客户机口径汇总（`GET /api/dashboard/summary`） */
export interface DashboardGuestStats {
  /** 排除模板后的台数 */
  total: number;
  running: number;
  stopped: number;
  vms: number;
  cts: number;
  vm_running: number;
  ct_running: number;
  vm_stopped: number;
  /** 运行 / 停止以外的状态（暂停、挂起、未知），资源分布卡单独一档 */
  vm_other: number;
  /** 容器的已停止 / 其余状态：分布卡把虚拟机与容器分开画段 */
  ct_stopped: number;
  ct_other: number;
  used_cores: number;
  total_cores: number;
  used_mem: number;
  total_mem: number;
  used_disk: number;
  total_disk: number;
}

export interface DashboardSummary {
  /** 这份汇总算出来的时刻（秒）：命中后端 10 秒缓存时会略早于「现在」 */
  as_of: number;
  guests: DashboardGuestStats;
  top: DashboardTop;
}

export interface CapacityForecastPoint {
  time: number;
  used: number;
}

/** 容量预测：基于节点磁盘历史做线性外推，估算满容时间 */
export interface CapacityForecast {
  /** 集群磁盘总容量（字节） */
  total_bytes: number;
  /** 历史已用量时间线（跨节点求和） */
  history: CapacityForecastPoint[];
  /** 当前已用字节 */
  current_used: number;
  /** 日均增长字节（可为负）；无增长或数据不足为 null */
  daily_rate_bytes: number | null;
  /** 预计满容天数；不会满 / 数据不足为 null */
  days_to_full: number | null;
  method: string;
}


export interface VmCreateRequest {
  node: string;
  vmid: number;
  name: string;
  memory: number;
  cores: number;
  sockets?: number;
  cpu_type?: string;
  ostype?: string;
  disks: VmCreateDisk[];
  networks: VmCreateNetwork[];
  /**
   * 克隆时**只**换第一张网卡的接入网桥（MAC / VLAN / 速率保留）。
   * 与 `networks` 互斥；留空 = 沿用模板网卡。DHCP 与静态地址都适用。
   */
  bridge_override?: string;
  iso?: string;
  scsi_hw?: string;
  bios?: string;
  machine?: string;
  boot_order?: string;
  start_on_boot?: boolean;
  /**
   * 内存气球的最低保留量（MiB）。不传时 PVE 按「整份内存」算，宿主机收不回
   * 客户机的空闲内存；0 = 显式关掉气球驱动，其它值 = 保留这么多。
   */
  balloon?: number;
  cloudinit?: CloudInitConfig;
  /**
   * 接入安全管控：把面板公钥追加进 cloud-init 的 `sshkeys`，创建成功后把这台
   * 机器登记成受管主机（凭据是面板统一密钥对，首次连接自动信任指纹）。
   * 只在「全新创建 + cloud-init + 静态 IP」下有意义 —— DHCP 时后端直接拒绝。
   */
  manage?: boolean;
  clone_from?: {
    vmid: number;
    node: string;
    full: boolean;
    target_storage?: string;
    /**
     * 克隆体落到哪台节点。
     *
     * `node` 是**模板**所在的节点，两者不同就是跨节点克隆。不传时后端按 `node`
     * 落点 —— 所以「模板在 node01、要建到 node03」时必须显式带上它，否则机器
     * 会静静建在模板那台节点上。
     *
     * 跨节点要求模板的磁盘全在共享存储上、且目标节点挂得到（后端会先校验，
     * 见 app/cloneguard.py）。
     */
    target_node?: string;
    /** 克隆完成后是否自动开机（默认 true） */
    start?: boolean;
    /**
     * 系统盘目标大小（GB）。模板磁盘是模板自己的尺寸；给了这个值，后端会在
     * 克隆完成后把系统盘扩到它（**只增不减**）。失败不阻断创建，原因见
     * `VmCreateResponse.disk_note`。
     */
    disk_size?: number;
  };
  tags?: string;
  description?: string;
  /* ---- 高级硬件（都可选）---- */
  /** 开启 NUMA：只开这个 = 给客户机呈现 NUMA 拓扑，不绑定宿主机节点 */
  numa?: boolean;
  /** 逐节点的绑定；给了就必然开 NUMA */
  numa_nodes?: NumaNodeSpec[];
  /** 整机 CPU 亲和性 cpuset，如 "0-7" */
  affinity?: string;
  /** EFI 变量盘；与 tpm 同为 Windows 11 必需 */
  efi_disk?: EfiDiskSpec;
  /** 虚拟 TPM */
  tpm?: TpmSpec;
  /** 从镜像生成模板标记（后端走 importdisk 流水线） */
  templateMode?: boolean;
  /** 源镜像 volid（模板模式 A 使用） */
  source_image?: string;
  target_storage?: string;
}

export interface VmCreateResponse {
  task: string;
  vmid: number;
  /**
   * 系统盘扩容的结果说明：未请求扩容时为空串；成功是「系统盘已从 20G 扩到
   * 100G」；失败（存储不支持、模板盘更大等）如实写明原因。
   */
  disk_note?: string;
  /**
   * 规格的系统盘容量是否真的达成。
   *
   * `false` 表示机器建出来了但**没有**达到规格容量（扩容失败，或规格小于模板
   * 盘而 PVE 不支持缩盘）：这时候不能报成功，否则用户以为买的是 20G / 100G。
   */
  disk_ok?: boolean;
  /** 规格要求的系统盘容量（GB）；未走规格时缺省 */
  disk_gb?: number;
  /**
   * 建机成功了、但结果可能不可用时的警告。
   *
   * 目前只有一种：源镜像的扩展名不在 PVE 会解析的清单里（典型是 Ubuntu 官方的
   * `*.img`，实际是 qcow2）。PVE 会把容器按裸盘整块复制，机器能建出来却永远
   * 开不了机（`Boot failed: not a bootable disk`），必须当面告诉用户。
   */
  warnings?: string[];
  /** 额外数据盘逐块处理结果 */
  disk_results?: DiskResult[];
}

export interface VmCloneRequest {
  /** 省略 = 由后端分配下一个可用 VMID */
  newid?: number;
  name?: string;
  full?: boolean;
  target_storage?: string;
  target_node?: string;
  description?: string;
  /** 必须显式确认：克隆会真实创建一台新虚拟机 */
  confirm?: boolean;
}

export interface VmResizeRequest {
  disk: string;
  size: string;
}

export interface VmMoveRequest {
  disk: string;
  storage: string;
  delete_source?: boolean;
}

export interface VmMigrateRequest {
  target_node: string;
  online?: boolean;
}

/* ---------------------------------------------------------------------------
   快照
   --------------------------------------------------------------------------- */

export interface Snapshot {
  name: string;
  description?: string;
  snaptime?: number;
  parent?: string;
  vmstate?: number | boolean;
  /** 创建者（用户隔离：普通用户只看得到自己创建的，admin 看全部） */
  owner?: string | null;
  /** 前端补充：所属 VM（全局快照视图用） */
  vmid?: number;
  node?: string;
  /** 这台机器所在的 PVE 连接：跳详情页 / 批量操作都要带上 */
  connection_id?: string;
  vmname?: string;
  /** 后端 /snapshots 聚合接口给的字段名（前端映射成 vmname） */
  vm_name?: string;
  /** qemu | lxc —— 全局快照视图里据此跳到虚拟机页还是容器页 */
  vm_type?: string;
}

export interface SnapshotCreateRequest {
  name: string;
  description?: string;
  vmstate?: boolean;
}

/**
 * 批量删除快照的一条目标（全局快照页）。
 *
 * 与 :interface:`BulkTarget` 不同，这里定位的是**某一份快照**，所以必须带
 * ``name``；``type`` 决定走后端虚拟机的 ``vm.snapshot`` 还是容器的
 * ``ct.snapshot``（两套 PVE 端点与权限点）。
 */
export interface SnapshotBulkDeleteItem {
  node: string;
  vmid: number;
  type: 'qemu' | 'lxc';
  name: string;
  /** 这台机器所在的 PVE 连接：跨集群同名节点时必须带 */
  connection_id?: string;
}

/**
 * 批量还原的一台目标：某台机器回到**它自己**的某一快照。
 *
 * 与 `SnapshotBulkDeleteItem` 形状相同、语义相反（那条是「删掉这份快照」）。
 * `name` 必填且逐台不同 —— 各自机器的快照链互相独立，同名也只是巧合。
 */
export interface SnapshotBulkRestoreItem {
  node: string;
  vmid: number;
  type: 'qemu' | 'lxc';
  /** 目标快照名（不能是 `current`，那是 PVE 的伪条目） */
  name: string;
  /** 这台机器所在的 PVE 连接：跨集群同名节点时必须带 */
  connection_id?: string;
}

/* ---------------------------------------------------------------------------
   快照的存储能力（容器）
   --------------------------------------------------------------------------- */

/** 容器的一块盘（rootfs / mpN）与它所在存储的快照能力 */
export interface SnapshotCapabilityVolume {
  /** PVE 配置键：`rootfs` / `mp0`，界面自己把 rootfs 显示成「系统盘」 */
  key: string;
  storage: string;
  /** PVE 存储插件名；读不到存储清单时为空串 */
  type: string;
  /** 展示名：ZFS / LVM-thin / Ceph RBD / dir … */
  type_label: string;
  storage_known: boolean;
  /** true = 支持；false = 明确不支持；null = 无法确定（放行，由 PVE 最终裁决） */
  supports_snapshot: boolean | null;
  active: boolean;
  shared: boolean;
}

/** 当前环境里可用（类型支持、已启用、在线）的快照存储 */
export interface SnapshotStorageOption {
  storage: string;
  type: string;
  type_label: string;
  shared: boolean;
}

export interface SnapshotCapability {
  /** 没有任何一块盘落在不支持快照的存储上 */
  supported: boolean;
  volumes: SnapshotCapabilityVolume[];
  /** 明确不支持、会挡住快照的卷 */
  blocking: SnapshotCapabilityVolume[];
  /** 类型无法确定的卷：不阻止，但界面要提示 */
  unknown: SnapshotCapabilityVolume[];
  supported_types: string[];
  supported_type_labels: string[];
  available_storages: SnapshotStorageOption[];
}

/* ---------------------------------------------------------------------------
   备份
   --------------------------------------------------------------------------- */

/**
 * PBS 归档的校验状态。
 *
 * `ok` 通过、`failed` 未通过（这份备份可能无法恢复）、`none` 尚未校验过。
 * 目录型存储没有这个概念，后端会返回 null。
 */
export type BackupVerifyState = 'ok' | 'failed' | 'none' | string;

export interface BackupVerification {
  state: BackupVerifyState;
  /** 校验任务 UPID（后端只在 PVE 给了才带） */
  upid?: string;
}

export interface BackupItem {
  volid: string;
  ctime: number;
  size: number;
  format: string;
  vmid: number;
  notes?: string;
  node?: string;
  storage?: string;
  name?: string;
  /** 创建者（用户隔离，见后端 notes 里的归属标记） */
  owner?: string | null;
  /** PBS 校验状态；非 PBS 存储为 null */
  verification?: BackupVerification | null;
}

export type BackupMode = 'snapshot' | 'suspend' | 'stop';

export interface BackupCreateRequest {
  node: string;
  vmid?: number;
  storage: string;
  mode: BackupMode;
  compress: string;
  notes?: string;
  all?: boolean;
}

export interface BackupRestoreRequest {
  node: string;
  storage: string;
  volid: string;
  vmid: number;
  force?: boolean;
  start?: boolean;
  /**
   * 归档在 storage content 里的 `format`（`pbs-ct` / `pbs-vm` / `vma.zst`…）。
   *
   * PBS 的 volid 形如 `pbs:backup/ct/104/…`，没有 vzdump 前缀 —— 后端靠这个
   * 字段（以及 volid 里的 `backup/ct|vm`）判断该恢复到容器还是虚拟机端点。
   */
  format?: string;
}

export interface BackupJob {
  job_id: string | number;
  schedule: string;
  storage: string;
  mode: BackupMode;
  compress: string;
  vmid?: string;
  node?: string;
  /** 备份整个节点（PVE 的 all=1）：与 vmid 二选一 */
  all?: boolean;
  enabled: boolean;
  notes?: string;
  comment?: string;
  /** 保留策略 */
  prune_backups?: string;
  keep_daily?: number;
  keep_weekly?: number;
  keep_monthly?: number;
  next_run?: number;
  last_run?: number;
  /** 创建者（用户隔离，见后端 comment 里的归属标记） */
  owner?: string | null;
}

export interface BackupJobInput {
  schedule: string;
  storage: string;
  mode: BackupMode;
  compress: string;
  vmid?: string;
  node?: string;
  /** 备份整个节点（PVE 的 all=1）：与 vmid 二选一 */
  all?: boolean;
  enabled: boolean;
  notes?: string;
  prune_backups?: string;
  /**
   * 更新时要从计划里删掉的字段（PVE 的更新是**合并**语义）。
   *
   * 仅用于「整节点 ↔ 指定 VMID」互相切换：切到 all=1 时必须显式删掉 vmid，
   * 否则旧的 vmid 会留下来继续生效。创建时忽略。
   */
  delete?: string[];
}

/* ---------------------------------------------------------------------------
   任务
   --------------------------------------------------------------------------- */

export type TaskStatus = 'running' | 'stopped' | 'unknown' | string;

export interface TaskInfo {
  upid: string;
  node: string;
  type: string;
  status: TaskStatus;
  exitstatus?: string;
  starttime?: number;
  endtime?: number;
  user?: string;
  id?: string;
  /** WebSocket 推送的字段 */
  progress?: number;
  /**
   * 任务来自哪条 PVE 连接。只有「跨连接合并」时才由后端补上
   * （`/cluster/tasks` 未指定作用域、或作用域为「全部集群」）；
   * 指定了作用域或只有一套 PVE 时是 undefined —— 那时不需要它。
   */
  connection_id?: string;
  connection_name?: string;
}

export interface TaskLogLine {
  n: number;
  t: string;
}

export interface TaskDetail extends TaskInfo {
  log: TaskLogLine[];
}

/* ---------------------------------------------------------------------------
   WS 消息
   --------------------------------------------------------------------------- */

export interface TaskWsMessage {
  upid: string;
  node: string;
  status: TaskStatus;
  progress?: number;
  log?: string;
  exitstatus?: string;
}

/* ---------------------------------------------------------------------------
   审计
   --------------------------------------------------------------------------- */

export interface AuditEntry {
  id: number;
  timestamp: string;
  username: string;
  action: string;
  target: string;
  result: string;
  detail?: string;
  ip?: string;
}

export interface AuditQuery {
  limit?: number;
  offset?: number;
  username?: string;
  action?: string;
  result?: string;
  start?: string;
  end?: string;
  /** 关键词，服务端在动作/对象/详情/用户/来源 IP 上做全量匹配 */
  search?: string;
  /** 按租户筛选（仅管理员生效；租户管理员/普通用户传了也只看自身范围） */
  tenant_id?: string;
}

export interface Paginated<T> {
  items: T[];
  total: number;
}

/* ---------------------------------------------------------------------------
   控制台
   --------------------------------------------------------------------------- */

export interface VncProxyResponse {
  ticket: string;
  port: number;
  cert?: string;
  /** VNC 口令（vncproxy 才有） */
  password?: string;
  /**
   * termproxy（终端）回传的 PVE 账号，例如 root@pam。
   *
   * WebSocket 建连后必须先用 ``<user>:<ticket>`` 做一行鉴权，
   * 这个字段就是那一行里的 user —— 不能拿面板用户名顶替。
   */
  user?: string;
  node: string;
  vmid: number;
}

/**
 * 控制台文件中转的上传结果。
 *
 * 文件暂存在面板上（不是直接塞进客户机），`url` 是给**客户机**用的限时下载
 * 地址：用户把生成的 curl / PowerShell 命令粘进控制台，由客户机自己拉取。
 */
export interface ConsoleFileUpload {
  token: string;
  name: string;
  size: number;
  /** Unix 时间戳（秒） */
  expires_at: number;
  /** 相对路径，形如 /api/console/files/<token>/<name> */
  path: string;
  /** 绝对地址（优先取面板配置的对外域名） */
  url: string;
  max_bytes: number;
}



/* ---------------------------------------------------------------------------
   面板设置
   --------------------------------------------------------------------------- */

export interface PanelSettings {
  refreshInterval: number;
  pageSize: number;
  timezone: string;
}

/* ---------------------------------------------------------------------------
   前端 UI 辅助类型
   --------------------------------------------------------------------------- */

/**
 * 通知语义。
 *
 * `destructive` 是「破坏性操作成功」：删除、隔离这类不可撤销的动作，成功也
 * 需要用户注意到（默认绿勾会被当成「一切照旧」划过去），所以单独给它一档
 * 更强的视觉权重，而不是复用 error —— 它并不是失败。
 */
export type ToastType = 'success' | 'error' | 'warning' | 'info' | 'destructive';

/** toast 里的操作链接（失败/超时后指一条下一步的路） */
export interface ToastAction {
  href: string;
  label: string;
}

export interface ToastItem {
  id: string;
  type: ToastType;
  title: string;
  message?: string;
  /** 持久 toast（loading 用） */
  persistent?: boolean;
  loading?: boolean;
  /** 可选操作链接，如「打开任务队列」 */
  action?: ToastAction;
}

export type BadgeVariant =
  | 'success'
  | 'warning'
  | 'danger'
  | 'info'
  | 'neutral'
  | 'accent';

/* ---- 内网穿透（frp 客户端） ----
   服务端 + 规则两个独立维度：
   - server_addr / server_port / token 由 admin 集中管理；
   - 规则按用户归属：每条 rule 带 username，普通用户只能增删改自己的。
   frpc 实际渲染时是两者合并后的结果（见 ``FrpEffective``）。 */

export interface FrpServer {
  /** 服务端 id：规则靠它选择所属服务端，接口路径也用它 */
  id: string;
  /** 管理员给这台服务端起的名称；没填时后端回落到地址 */
  name: string;
  /** 连接用的 frps 地址；**所有能看 frp 的用户都能读到**，界面上只读展示 */
  server_addr: string;
  server_port: number;
  /**
   * 用户实际访问穿透服务时该连的地址（域名 / 公网 IP）。
   * frps 在 NAT 后面或走域名时与 ``server_addr`` 不同；空串 = 未配置。
   */
  public_addr: string;
  /**
   * HTTP / HTTPS 子域名后缀（对应 frps 的 subdomainHost，如 ``frp.example.com``）。
   * 空串 = 未配置，普通用户无法创建基于子域名的 HTTP/HTTPS 规则。
   */
  subdomain_host?: string;
  /** frps 的 vhostHTTPPort；0 = 未配置（HTTP 规则无法拼出完整公网地址） */
  vhost_http_port?: number;
  /** frps 的 vhostHTTPSPort；0 = 未配置（HTTPS 规则无法拼出完整公网地址） */
  vhost_https_port?: number;
  /** 服务端 token 是否已设置（前端永远拿不到明文） */
  token_set: boolean;
  /**
   * 是否对所有用户开放。``false`` 时只有 ``allowed_users`` 里的人能在这台
   * 节点建规则、已有规则才会生效；管理员看得到全部节点，但同样受名单约束。
   */
  open_to_all?: boolean;
  /** 允许使用该节点的用户名（仅管理员列表回填；普通用户拿不到） */
  allowed_users?: string[];
  /**
   * 允许使用该节点的租户 id（仅管理员列表回填）。
   *
   * 与 ``allowed_users`` 是并集：节点关闭「全部用户」后，名单里的用户与
   * 所列租户的成员都能建规则。界面一次只配一种。
   */
  allowed_tenants?: string[];
  /** /frp/servers 列表附带：该服务端的 frpc 进程是否在跑 */
  running?: boolean;
  /** /frp/servers 列表附带：当前用户可见的规则条数 */
  rule_count?: number;
  /**
   * /frp/servers 列表附带：这台服务端已被占用的公网端口。
   *
   * 按台统计 —— 不同 frps 的端口空间互相独立，两台各占 40000 是两个端口。
   */
  used_ports?: number[];
  /** /frp/servers 列表附带：全局端口区间下界（每台共用同一个区间） */
  port_min?: number;
  /** /frp/servers 列表附带：全局端口区间上界 */
  port_max?: number;
  /** /frp/servers 列表附带：frpc 进程已运行的秒数；没在跑时为空 */
  uptime_seconds?: number | null;
  /** /frp/servers 列表附带（仅管理员）：今天被看护自动拉起过几次 */
  restarts_today?: number;
  /** /frp/servers 列表附带（仅管理员）：当前还没恢复的失败原因（已去掉日志前缀） */
  last_error?: string;
  /** /frp/servers 列表附带：frpc 二进制是否可用（全局，每台都带一份） */
  available?: boolean;
  /** 管理员：只读 API 网关地址；空串 = 未接入 */
  gateway_url?: string;
  /** 管理员：网关是否已登记（令牌只在服务端保存） */
  gateway_set?: boolean;
  /** 管理员：网关是否暴露了 /metrics（metricsServer 可用） */
  gateway_metrics?: boolean;
  /** 管理员：网关注册时间（Unix 秒） */
  gateway_registered_at?: number;
  /** 服务端加入面板的时间（Unix 秒）；0 = 旧数据没有记录 */
  created_at?: number;
}

/** 「安装监控网关」返回的命令（含一次性登记码，15 分钟有效） */
export interface FrpGatewayEnrollment {
  server_id: string;
  /** 一次性登记码；已包含在 command 里，单独返回便于排错 */
  code: string;
  /** 复制到 frps 主机执行的一整条命令 */
  command: string;
  /** 面板访问网关的地址（已写进自签证书 SAN） */
  gateway_url: string;
  /** 登记码过期时间（Unix 秒） */
  expires_at: number;
  script: {
    name: string;
    available: boolean;
    bytes?: number;
    sha256?: string;
  };
}

/** 「在新服务器上自动创建」返回的建机券（地址/端口/token 全由脚本上报） */
export interface FrpGatewayAutoEnrollment {
  /** 一次性登记码；已包含在 command 里 */
  code: string;
  /** 复制到 frps 主机执行的一整条命令 */
  command: string;
  /** 命令是否带了 --install-frps（把 frps 安装 / 升级到最新版） */
  install_frps?: boolean;
  /** 登记码过期时间（Unix 秒） */
  expires_at: number;
  script: {
    name: string;
    available: boolean;
    bytes?: number;
    sha256?: string;
  };
}

/** 一台 frps 的网关采集结果 */
export interface FrpGatewayMonitor {
  /** 是否已登记网关（未接入时 false） */
  configured: boolean;
  /** 网关是否连得上、令牌与证书是否通过 */
  connected: boolean;
  url: string;
  /** frps 版本（来自 /api/v2/system/info） */
  version: string;
  clients: number;
  proxies: number;
  connections: number;
  traffic_in: number;
  traffic_out: number;
  /** 代理类型 → 数量（tcp / udp / http / https / stcp …），用于环形图 */
  proxy_types?: Record<string, number>;
  /** 登记时存下的网关证书到期信息（后端解析 PEM，读不到时为空对象） */
  cert?: {
    /** Unix 秒 */
    expires_at?: number;
    /** 剩余天数，已过期为负 */
    days?: number;
    subject?: string;
  };
  fetched_at: number;
  /** 失败原因；connected 为 true 时为空串 */
  error: string;
}

/** 趋势曲线上的一个采样点（区间较长时后端已抽稀） */
export interface FrpGatewayPoint {
  /** Unix 秒 */
  ts: number;
  connected: boolean;
  clients: number;
  proxies: number;
  connections: number;
  /** 累计入 / 出流量（字节） */
  traffic_in: number;
  traffic_out: number;
  /** 相邻采样点差分后的速率（字节/秒） */
  rate_in: number;
  rate_out: number;
}

/** 一台 frps 的在线状态（面板观测口径，不受查询区间影响） */
export interface FrpGatewayOnline {
  /** 连续在线起点；0 表示当前不在线或数据已过期 */
  since: number;
  last_seen: number;
  connected: boolean;
  stale: boolean;
  version: string;
  error: string;
}

export interface FrpGatewayHistory {
  points: Record<string, FrpGatewayPoint[]>;
  /** 每台服务端最近一个原始采样点：实时读数用它，不随区间抽稀变粗 */
  latest: Record<string, FrpGatewayPoint | null>;
  online: Record<string, FrpGatewayOnline>;
  /** 每台服务端在查询区间内的可用性与流量汇总 */
  summary: Record<string, FrpGatewaySummary>;
  hours: number;
  /** 采样间隔（秒） */
  interval: number;
  checked_at: number;
}

/**
 * 一段时间内的可用性、区间流量与采样健康度。
 *
 * 可用率按**已采到的点**算，``missing`` 单独报：把缺失当离线会把「面板自己停了
 * 一会儿」算成服务端故障，反过来把缺失当在线则是漏报。
 */
export interface FrpGatewaySummary {
  /** 区间内实际采到的点数 */
  samples: number;
  /** 按采样间隔推断的应有样点数 */
  expected: number;
  /** 缺失点数（采样作业没跑 / 面板停机），不是掉线 */
  missing: number;
  /** 第一条采样点的时间；0 = 区间内没有数据 */
  coverage_start: number;
  online_samples: number;
  /** 在线率（%）；没有数据时为 null */
  availability: number | null;
  /** 连续 2 个点以上的掉线次数 */
  outages: number;
  /** 单点抖动次数 */
  blips: number;
  offline_seconds: number;
  last_offline_at: number;
  /** 区间流量（相邻在线点差分累计，字节） */
  traffic_in: number;
  traffic_out: number;
  /** 峰值速率（字节/秒） */
  peak_in: number;
  peak_out: number;
  /** 均值速率（字节/秒） */
  avg_in: number;
  avg_out: number;
  last_sample: number;
  /** 距最近一个采样点的秒数 */
  sample_age: number;
  clients: number;
  proxies: number;
  connections: number;
  /** 累计计数器（frps 进程启动以来的总量，不是区间流量） */
  counter_in: number;
  counter_out: number;
}

/** 网关连上后原样透传的服务端配置（只做展示） */
export interface FrpGatewayConfig {
  bindPort?: number;
  vhostHTTPPort?: number;
  vhostHTTPSPort?: number;
  tcpmuxHTTPConnectPort?: number;
  kcpBindPort?: number;
  quicBindPort?: number;
  subdomainHost?: string;
  maxPoolCount?: number;
  maxPortsPerClient?: number;
  heartbeatTimeout?: number;
  allowPortsStr?: string;
  tlsForce?: boolean;
}

/** 一台连到 frps 的客户端（frpc） */
export interface FrpGatewayClient {
  key: string;
  user: string;
  version: string;
  hostname: string;
  client_ip: string;
  online: boolean;
  first_connected_at: number;
  last_connected_at: number;
  /** 该客户端当前生效的代理条数 */
  proxy_count: number;
}

/** frps 上的一条代理（规则的实际生效状态） */
export interface FrpGatewayProxy {
  name: string;
  /** tcp / udp / http / https / stcp / xtcp / tcpmux / sudp */
  type: string;
  user: string;
  client_id: string;
  online: boolean;
  /** frps 给出的阶段：online / waiting / … */
  phase: string;
  /** 域名或远端端口 */
  target: string;
  cur_conns: number;
  /** 今日流量（frps 每天零点清零，不是累计计数器） */
  traffic_in: number;
  traffic_out: number;
  last_start_at: number;
  last_close_at: number;
}

/** 面板登记的规则与 frps 实际代理的差异 */
export interface FrpGatewayDrift {
  /** 面板接管并应生效的规则数 */
  expected: number;
  /** 登记了但 frps 上没在线的规则 */
  missing: Array<{
    rule_id: string;
    rule_name: string;
    proxy: string;
    username: string;
    type: string;
    phase: string;
  }>;
  /** frps 上有、但不在本面板登记里的代理（可能是别人直连） */
  unknown: string[];
  /**
   * frps 上已有对应面板规则的代理：key 是代理名。
   * takeover = 面板 frpc 接管（穿透规则列表里可见），record = 仅登记（只打标签）。
   */
  registered?: Record<
    string,
    { rule_id: string; mode: 'takeover' | 'record' }
  >;
}

/** 代理流量突增（近 15 分钟 vs 昨日同一时段） */
export interface FrpGatewaySpike {
  server_id: string;
  proxy: string;
  direction: 'in' | 'out';
  /** 当前平均速率（字节/秒） */
  rate: number;
  /** 昨日同一窗口的平均速率（字节/秒） */
  baseline: number;
  /** 较昨日多出来的速率（字节/秒） */
  delta: number;
  ratio: number;
  /** 展示用倍数：超过 100 之后不再放大，配合 ratio_overflow 写成「≥100×」 */
  ratio_capped: number;
  ratio_overflow: boolean;
}

/** frps 进程自身指标（来自 /metrics，需 metricsServer） */
export interface FrpGatewayMetrics {
  goroutines?: number;
  threads?: number;
  heap_objects?: number;
  mem_bytes?: number;
  virtual_bytes?: number;
  open_fds?: number;
  max_fds?: number;
  cpu_seconds?: number;
  start_time?: number;
  client_counts?: number;
  connection_counts?: number;
  proxy_counts?: number;
  traffic_in?: number;
  traffic_out?: number;
  /** 采样作业按相邻两次 cpu_seconds 差分算出的占用率 */
  cpu_percent?: number;
  sampled_at?: number;
}

/** 网关自身的健康度：响应耗时与证书 */
export interface FrpGatewayHealth {
  latency_ms?: number;
  metrics_enabled?: boolean;
  expires_at?: number;
  /** 证书剩余天数 */
  days?: number;
  subject?: string;
}

/** 单台 frps 的明细（客户端 / 代理 / 进程指标 / 配置 / 漂移） */
export interface FrpGatewayDetail {
  configured: boolean;
  connected: boolean;
  url: string;
  version: string;
  clients: FrpGatewayClient[];
  proxies: FrpGatewayProxy[];
  metrics: FrpGatewayMetrics;
  gateway: FrpGatewayHealth;
  config: FrpGatewayConfig;
  /** 按接口分的失败原因：老版本 frps 可能只有 clients 接口不存在 */
  errors: Record<string, string>;
  drift: FrpGatewayDrift;
  spikes: FrpGatewaySpike[];
  fetched_at: number;
  checked_at: number;
  error: string;
}

export interface FrpGatewayMonitors {
  monitors: Record<string, FrpGatewayMonitor>;
  checked_at: number;
}

/**
 * 「复制安装网关命令」的返回（frps 只读 API 网关）。
 *
 * 命令里**不含任何口令**：脚本在 frps 主机上执行时会交互询问 Dashboard 用户名
 * 与口令，口令既不进命令历史，也不出现在 `ps` 里。
 */
export interface FrpGatewayCommand {
  /** 脚本下载地址：按设置里的「对外地址」拼出，frps 主机要能访问 */
  url: string;
  /** 给用户复制的一整条命令（含 sudo） */
  command: string;
  /** 面板这次实际分发的脚本版本（短 sha256 便于和仓库比对） */
  script: {
    name: string;
    available: boolean;
    bytes?: number;
    sha256?: string;
  };
}

/**
 * 指派 / 收回客户机归属的结果。
 *
 * 后端除了改归属那一行，还会连带处理一批「跟着机器走」的东西（见
 * backend/app/ownership.py:transfer_guest）。这些数字拿来做结果提示：
 * 管理员需要知道「这次改派顺手动了什么」，否则改派就成了一个黑箱。
 */
export interface AssignOwnerResult {
  node: string;
  vmid: number;
  /** 改派后的归属；null = 已收回（无人认领） */
  owner: string | null;
  /** 改派前的归属；首次指派 / 本来就无人认领时为 null */
  previous?: string | null;
  /** 当前的运维代管人（改派归属不会动它） */
  steward?: string | null;
  /** 本次代管变更前的代管人（``role=steward`` 时有意义） */
  previous_steward?: string | null;
  /** 连带清掉的快照归属标记条数（快照跟随机器） */
  snapshots_removed?: number;
  /** 跟着换收件人的活动告警条数 */
  active_alerts_moved?: number;
  /** 因改派而失效的穿透规则条数（规则保留，但不再渲染） */
  frp_rules_suspended?: number;
}

/**
 * 备份归档「创建者标记 vs 机器当前归属」的一条差异。
 *
 * 只读视图：后端不写 notes、不改归属。`reason` 是机器可读的分类，文案由界面按
 * 语言组织（不要把后端的说明文字当展示文本用）。
 */
export interface BackupOwnerDrift {
  volid: string;
  node: string;
  storage: string;
  vmid: number | null;
  ctime: number | null;
  /** 归档 notes 里写的创建者（空串 = 没有标记） */
  marker: string;
  /** 机器**现在**的归属者（空串 = 已无归属） */
  owner: string;
  /** reassigned = 标记与归属不一致；machine-unowned = 机器已无主；unmarked = 缺标记 */
  reason: 'reassigned' | 'machine-unowned' | 'unmarked';
}

export interface BackupOwnerDriftReport {
  checked: number;
  total: number;
  truncated: boolean;
  drift: BackupOwnerDrift[];
}

/** 规则的接管方式：takeover = 由面板 frpc 接管；record = 仅做登记 */
export type FrpRuleMode = 'takeover' | 'record';

export interface FrpRule {
  id: string;
  username: string;
  name: string;
  /** 接管方式；旧后端可能不返回，按 takeover 处理 */
  mode?: FrpRuleMode;
  /** 仅登记规则对应的 frps 原始代理名（接管规则为空串） */
  source_proxy?: string;
  /**
   * 这条规则在 frpc 里的**实际代理名**（`<归属用户>_<规则名>`）。
   *
   * frpc 只有一份配置，代理名必须全局唯一，而规则名只在同一个人内不重名 ——
   * 所以渲染时统一加了归属前缀（见后端 frp.proxy_names）。判断「已生效 / 未应用」
   * 必须比对这个名字，用 `name` 会永远对不上。
   */
  proxy_name?: string;
  type: string;
  local_ip: string;
  local_port: number;
  remote_port: number;
  /** HTTP / HTTPS 自定义域名（与 subdomain 二选一；仅登记时保留已观测值） */
  custom_domains?: string[];
  /** HTTP / HTTPS 子域名（单个 DNS 标签；与 custom_domains 二选一） */
  subdomain?: string;
  /** 实际占用的完整域名（子域名已按服务端 subdomain_host 展开） */
  domains?: string[];
  /** HTTP / HTTPS 的完整公网地址 http(s)://...；端口未配置时为空串 */
  public_url?: string;
  /** 这条规则连往哪台 frps（对应 FrpServer.id） */
  server_id?: string;
  /** 服务端显示名（后端按 name 回落 server_addr 给出） */
  server_name?: string;
  /** 这台服务端对应的公网访问地址；空串 = 尚未配置 */
  public_host?: string;
  /**
   * 规则关联到的客户机（`<连接>:<节点>:<vmid>`）；空串 = 未关联。
   *
   * 存量规则（升级前创建的）没有这个字段，读出来是空串：既不算失效，也不受
   * 改派复核保护。重新保存一次规则即可补上。
   */
  guest_ref?: string;
  /**
   * 目标机器已经不属于规则创建者 —— 规则保留，但**不再参与 frpc 渲染**。
   *
   * 机器改派回原主人后会自动恢复，所以它是「状态」而不是「错误」。
   */
  stale?: boolean;
  /** 失效原因（后端按日志口径给的中文说明；界面文案请用 stale_owner 自行组织） */
  stale_reason?: string;
  /**
   * 失效来源：``guest`` = 目标机器改派 / 无主；``access`` = 所在 frps 未对
   * 规则作者开放。界面据此选择原因文案，不解析中文。
   */
  stale_kind?: 'guest' | 'access' | '';
  /** 目标机器现在归谁；空串 = 已无归属（收回 / 删除） */
  stale_owner?: string;
  /**
   * 创建时间（Unix 秒）。0 = 加这个字段之前建的旧规则 —— 界面显示「—」而不是
   * 拿别的时间凑数。只读：改规则不会更新它。
   */
  created_at?: number;
  /**
   * 用户是否启用这条规则（暂停 = `false`）。
   *
   * 与 `stale` **正交**：`stale` 是系统按目标归属 / 节点授权判定的「现在不该
   * 生效」，条件恢复后会自动回来；`enabled` 是用户自己的意图，只有用户（或
   * 管理员）能改回来。旧规则没有这个字段，读出来按启用处理 —— 判断暂停请用
   * `rule.enabled === false`，不要用 `!rule.enabled`。
   */
  enabled?: boolean;
  /** 暂停时间（Unix 秒）；仅暂停时有值，恢复后清空 */
  paused_at?: number;
  /** 暂停操作者；仅暂停时有值，恢复后清空 */
  paused_by?: string;
}

export interface FrpRuleInput {
  /** 接管方式；缺省 = takeover（兼容旧调用方） */
  mode?: FrpRuleMode;
  name: string;
  /** 代理类型；接管模式支持 tcp / http / https，仅登记模式记录 frps 上的实际类型 */
  type?: string;
  /** 仅登记规则对应的 frps 代理名；留空按「归属用户_规则名」匹配 */
  source_proxy?: string;
  /** HTTP / HTTPS 自定义域名（仅管理员接管可用；与 subdomain 互斥） */
  custom_domains?: string[];
  /** HTTP / HTTPS 子域名（单个 DNS 标签；普通用户唯一可选项） */
  subdomain?: string | null;
  /** 仅登记模式可留空（端口传 null 表示留空） */
  local_ip?: string;
  local_port?: number | null;
  remote_port?: number | null;
  /** 创建时选中的 frps 服务端；不传时后端落到第一台 */
  server_id?: string;
}

/**
 * 修改规则的请求体。
 *
 * **全字段必填**（与后端 ``FrpRuleUpdateIn`` 对齐）：后端不再对没传的字段
 * 「沿用旧值」，少传一个就 422 —— 隐式沿用正是「只想改个名字，结果把目标
 * 地址一起提交成旧值」这类问题的温床。
 */
export interface FrpRulePatch {
  name: string;
  /** 接管方式；不传时后端沿用原值 */
  mode?: FrpRuleMode;
  type?: string;
  source_proxy?: string;
  /** HTTP / HTTPS 域名（与创建接口同口径） */
  custom_domains?: string[];
  subdomain?: string | null;
  /** 仅登记规则可以只传需要改的字段；接管规则仍按后端要求必填 */
  local_ip?: string;
  local_port?: number | null;
  remote_port?: number | null;
  /** 可把一条规则迁到另一台服务端；不传时保持原值 */
  server_id?: string;
}

/**
 * 一个可指向的目标：某台虚机 / 容器的地址。
 *
 * 普通用户只能在这些地址里选（`/api/frp/policy` 的 `targets`）。归属与地址
 * 都由后端从 PVE + 归属表算出来，前端不自行拼装，也不用猜。
 */
export interface FrpTarget {
  ip: string;
  /** 客户机名（PVE 里的 name），可能为空 */
  name: string;
  vmid: number;
  node: string;
  /** qemu = 虚拟机，lxc = 容器 */
  type: string;
}

/**
 * 规则策略：端口区间 / 关键端口黑名单 / 目标白名单。
 *
 * 普通用户 ``restricted=true``，创建规则时只能指向 ``targets`` 里的地址、
 * ``granted``（管理员按人放行的 IP / 网段）或 ``allow_cidrs`` 覆盖的网段；
 * 管理员不受目标白名单限制。
 */
export interface FrpPolicy {
  /** 公网端口区间的起始值（管理员可在页面上调整，默认 40000） */
  remote_port_min: number;
  /** 公网端口区间的结束值（管理员可在页面上调整，默认 50000） */
  remote_port_max: number;
  /** 关键端口黑名单：与区间无关，始终不可占用 */
  forbidden_ports: number[];
  allow_cidrs: string[];
  block_panel_subnet: boolean;
  restricted: boolean;
  /** 管理员在「用户授权」里单独放行给当前用户的 IP / 网段 */
  granted: string[];
  /** 规则列表里展示的对外访问地址（public_addr 回落 server_addr，空串 = 未配置） */
  public_host?: string;
  /** 选中服务端的 HTTP / HTTPS 子域名后缀与虚拟主机端口 */
  subdomain_host?: string;
  vhost_http_port?: number;
  vhost_https_port?: number;
  /** 端口占用按哪台服务端计算（新建弹窗按选中的服务端重新取） */
  server_id?: string;
  /** 可指向的目标（仅普通用户有；管理员为空数组） */
  targets: FrpTarget[];
  /** ``targets`` 的 IP 投影，便于成员判断 */
  own_ips: string[];
  own_ips_error?: string;
  /** 单台口径（``server_id`` 那台）已被占用的公网端口，建 / 改规则判冲突用 */
  used_remote_ports: number[];
  /**
   * 全局口径的端口占用：按「服务端 + 端口」逐台累加。
   *
   * 不同 frps 的公网端口空间互相独立，两台各占 40000 是两个端口而不是一个，
   * 所以运行概况的 KPI 不能用 ``used_remote_ports.length``。``capacity`` 是
   * ``每台区间宽度 × servers``。
   */
  port_usage?: FrpPortUsage;
  default_remote_port: number | null;
}

/** 端口占用的全局汇总（多台 frps 相加，见 FrpPolicy.port_usage） */
export interface FrpPortUsage {
  /** 参与统计的服务端台数 */
  servers: number;
  /** 各台已占用端口数之和 */
  used: number;
  /** 各台端口区间容量之和（区间宽度 × servers） */
  capacity: number;
}

/** 一条「用户授权」：管理员给某个用户额外放行的目标 */
export interface FrpGrant {
  username: string;
  /** IP 或网段（CIDR） */
  value: string;
  kind: 'ip' | 'cidr';
}

/** 用户授权列表（仅管理员），users 供界面下拉 */
export interface FrpGrantList {
  items: FrpGrant[];
  users: string[];
}

/** 列出规则接口返回（含可见性信息，让普通用户能区分「自己的」与「别人的」） */
export interface FrpRuleList {
  rules: FrpRule[];
  /** 已配置的服务端（新建 / 编辑规则的下拉选项） */
  servers: FrpServer[];
  /** 当前登录用户的用户名 */
  own_username: string;
  /** 当前用户是否能看/改所有人的规则 */
  is_admin: boolean;
  /** 对外访问地址（public_addr 回落 server_addr）；空串 = 管理员还没配 */
  public_host?: string;
}

export interface FrpEffectiveConfig {
  server_addr: string;
  server_port: number;
  /** token 始终为空字符串 —— 不回显明文 */
  token: string;
  proxies: FrpRule[];
}

export interface FrpEffective {
  /** 旧口径：第一台服务端的合并配置（未配置服务端时是所有规则的合并视图） */
  config: FrpEffectiveConfig;
  /** 每台服务端各自的合并配置（前端据此判断规则是否已生效） */
  servers?: Array<{
    id: string;
    name: string;
    config: FrpEffectiveConfig;
    token_set: boolean;
    rule_count: number;
    running: boolean;
  }>;
  token_set: boolean;
  rule_count: number;
}

export interface FrpStatus {
  /**
   * **任意一台** frpc 在跑（不是「全部」）。页头状态不要直接用它：
   * 多台时它会把「另一台已经停了」显示成一片正常，界面按 ``servers`` 逐台计数
   * 得出全部 / 部分 / 全停三种状态。
   */
  running: boolean;
  available: boolean;
  /**
   * frpc 二进制自报的版本号（如 ``0.72.0``），空串 = 取不到。
   * 界面直接显示它而不是写死的目标版本：机器上装的可能是更早的版本。
   */
  version?: string;
  /**
   * 旧口径：**第一台**服务端的地址 / 端口，只为兼容旧调用方保留。
   * 现在的界面从 ``servers[]`` 逐台取（多台时页头会全部列出来），不再读它。
   * 写入仍然只有管理员（见 /api/frp/server）。
   */
  server_addr?: string;
  server_port?: number;
  proxy_count: number;
  /**
   * 「frpc 停了自动拉起」是否开启。开启时面板的看护作业会把它重新拉起来，
   * 面板重启后也会按这个开关恢复。手动点「停止穿透」会把它一起关掉
   * （否则点了停止却被看护立刻拉回来）。
   */
  auto_restart?: boolean;
  /** 每台服务端一行的进程状态（服务端页面与客户端页面共用） */
  servers?: Array<
    FrpStatus & {
      id: string;
      name: string;
      token_set: boolean;
      rule_count: number;
    }
  >;
  /** 开启 / 关闭自动拉起时，立即启动了哪些服务端 */
  started?: string[];
  start_error?: string;
}

/* 以下保留向后兼容 —— 旧前端 / 老 API 兼容字段。 */
export interface FrpProxy {
  name: string;
  type: string;
  local_ip: string;
  local_port: number;
  remote_port: number;
}

export interface FrpConfig {
  server_addr: string;
  server_port: number;
  token: string;
  proxies: FrpProxy[];
}

export type AlertRuleChannelState = "inherit" | "on" | "off";
export type AlertSeverity = "critical" | "major" | "info";

/** 规则级渠道三态：inherit = 跟随账号开关 / 级别路由；on = 绕过级别路由；off = 关闭 */
export interface AlertRuleChannels {
  feishu: AlertRuleChannelState;
  email: AlertRuleChannelState;
  webhook: AlertRuleChannelState;
}

/** 规则级维护窗口（epoch 秒）；start/end 任一为 0 表示未配置 */
export interface AlertRuleMaintenance {
  start: number;
  end: number;
}

/** 规则级模板覆盖；字段留空继续用用户模板 / 内置文案 */
export interface AlertRuleTemplate {
  enabled: boolean;
  subject: string;
  body: Record<string, string>;
  feishu: Record<string, string>;
  recovery_subject?: string;
  recovery_body?: string;
  recovery_feishu?: string;
}

/** 命名模板库里的一个语言变体 */
export interface AlertTemplateVariant {
  subject: string;
  body: Record<string, string>;
  feishu: Record<string, string>;
  /** 恢复通知覆盖；留空继承告警模板 */
  recovery_subject?: string;
  recovery_body?: string;
  recovery_feishu?: string;
}

/** 命名模板库条目：规则用 template_id 引用，按收件人语言取 variant */
export interface AlertTemplateLibraryEntry {
  id: string;
  name: string;
  variants: Record<string, AlertTemplateVariant>;
  /** 适用域标签（只用于筛选与提示，不限制复用） */
  scopes?: string[];
  /** 停用后从规则的可选清单隐藏；已引用的规则继续生效 */
  enabled?: boolean;
  updated_at?: number;
}

/** 按严重级别收窄渠道（每级每渠道一个布尔） */
export type AlertSeverityRouting = Record<
  AlertSeverity,
  Record<"feishu" | "email" | "webhook", boolean>
>;

export interface AlertRule {
  id: string;
  name: string;
  target_type: string;
  target: string;
  metric: string;
  threshold: number;
  enabled: boolean;
  /** 归属用户：规则按用户隔离，管理员可以看到并区分多个用户的规则 */
  username?: string;
  /** 显式严重级别；留空 = 按指标与阈值自动推导 */
  severity?: AlertSeverity | "";
  /** 规则级渠道三态；缺省 = 全部 inherit（与升级前行为一致） */
  channels?: AlertRuleChannels;
  /** 静默截止时间（epoch 秒），到点自动恢复 */
  silence_until?: number;
  /** 维护窗口：巡检照跑、通知不发 */
  maintenance?: AlertRuleMaintenance;
  /** 规则级模板覆盖 */
  template?: AlertRuleTemplate;
  /** 引用命名模板库中的一项 */
  template_id?: string;
}

export interface AlertRecord {
  id: number;
  rule_name: string;
  target_type: string;
  target: string;
  metric: string;
  value: number;
  threshold: number;
  result: string;
  detail: string;
  /**
   * 触发时的严重级别（critical / major / info），与当时规则路由用的是同一级。
   * 升级前的历史没有这一列，会是空串 —— 界面按指标推导展示级别，
   * 不要把它当成「提示」处理。
   */
  severity?: 'critical' | 'major' | 'info' | '';
  /**
   * 当时发出的告警正文（与订阅者收到的同一段话）。规则之后改了文案，
   * 历史仍然保留当时那一版。升级前的历史为 null。
   */
  message?: string | null;
  /**
   * 这条告警**尝试过**的投递渠道，逗号分隔（见后端 alerting.CHANNEL_IDS）：
   * feishu / email / webhook / inbox（站内信）。
   *
   * 记「尝试过」而不是「成功的」：邮件发失败时最需要知道的恰恰是「它试过
   * 邮件」；成功与否看同一行的 result 与 detail。升级前的历史没有这一列，
   * 会是空串。
   */
  channel?: string;
  /** alarm = 触发告警，recovery = 恢复正常 */
  kind?: 'alarm' | 'recovery';
  /**
   * 1 = 同一事件的重复提醒（告警没恢复、冷却到点又发了一次）。
   *
   * 每发一次通知就有一条记录，所以「发了三封邮件」在历史里是三条；
   * 这一列让界面能分清「三个事件」与「一个事件提醒了三次」。
   */
  is_repeat?: number;
  /** 归属用户：普通用户只看得到自己的，管理员可以看到全部 */
  username?: string;
  ts: number;
}

/**
 * 当前处于告警状态、尚未恢复的对象。
 *
 * 与 AlertRecord（历史记录）的区别：历史是「发生过什么」，含早就恢复的；
 * 这里是「此刻还有几件事没解决」，首页工作台的待办数量以它为准。
 * 已停推（静默）的来源不会出现在这里。
 */
export interface AlertActiveItem {
  alarm_key: string;
  username?: string;
  rule_id?: string;
  rule_name?: string;
  target_type?: string;
  target?: string;
  metric?: string;
  value?: number;
  threshold?: number;
  node?: string;
  ip?: string;
  vmid?: string | number | null;
  ts?: number;
  /** 写这条状态的来源（NOTIFY_SOURCE_IDS 之一），后端过滤静默来源时用 */
  notify_source?: string;
}

/** 告警概览（含可见性信息，用于区分「自己的」与「别人的」） */
export interface AlertsOverview {
  feishu: Record<string, any>;
  webhook_set: boolean;
  webhook_masked: string;
  secret_set: boolean;
  /** 通用 Webhook 通道；字段名刻意与飞书那组区分（两个通道各自独立） */
  hook: AlertWebhookConfig;
  hook_set: boolean;
  hook_masked: string;
  hook_secret_set: boolean;
  /** 钉钉加签密钥是否已配置 */
  hook_sign_secret_set?: boolean;
  /** 一键填充用的请求体预设（key → 预设） */
  hook_presets: Record<string, AlertWebhookPreset>;
  /** 模板里可用的占位符名 */
  hook_placeholders: string[];
  /** 当前用户自己的告警邮件收件人配置 */
  email: AlertEmailConfig;
  /** 当前用户自己的邮件 / 飞书文案模板 */
  template: AlertTemplate;
  /** 模板里可用的变量名（后端注册表，前端列出来供点击插入） */
  template_placeholders: string[];
  /** 各分类的内置文案（中英双语）：字段留空时模板页直接预览这一份 */
  template_builtin: Record<"zh" | "en", Record<string, AlertBuiltinCopy>>;
  /** 全局 SMTP 是否已配好；没配好时邮件通道发不出去 */
  mail_ready: boolean;
  /** 账号邮箱，收件人留空时用它 */
  account_email: string;
  rules: AlertRule[];
  /** 当前用户的自定义规则顺序（id 列表）；未记录的规则保持服务端顺序 */
  rule_order: string[];
  history: AlertRecord[];
  /** 尚未恢复的告警（待办数量看这个，不是 history 的条数） */
  active: AlertActiveItem[];
  metrics: Record<string, string>;
  /** 规则级通知覆盖的总开关（管理员可回滚；关闭后规则退回升级前行为） */
  rule_overrides_enabled: boolean;
  /** 严重级别清单（id + 展示名） */
  severity_levels: Array<{ id: AlertSeverity; label: string }>;
  /** 当前用户「按级别走哪些渠道」的路由 */
  severity_routing: AlertSeverityRouting;
  /** 当前用户的命名模板库 */
  template_library: AlertTemplateLibraryEntry[];
  /** 可开关的告警来源清单（后端注册表，前端照着渲染开关） */
  notify_sources: AlertNotifySource[];
  /** 各来源当前是否允许推送 */
  notify_enabled: Record<string, boolean>;
  /** 当前登录用户名 */
  own_username: string;
  /** 是否管理员：管理员可见全部用户的规则与历史 */
  is_admin: boolean;
  /**
   * 能否修改告警配置（规则 / 通道 / 模板 / 立即检测），即 alert.manage。
   * 新建账号默认是 viewer，只有 alert.view：界面必须据此置为只读，否则用户
   * 配完规则点保存才拿到 403，页面上却还留着那份「看起来配好了」的规则。
   */
  can_manage: boolean;
}

/** 一个可开关的告警来源（资源规则 / 端口 / SSH / 远程主机 / 备份） */
export interface AlertNotifySource {
  id: string;
  label: string;
  description: string;
  /** 来源分组：资源告警的父开关与子域同属 "resource"，其余为空 */
  group?: string;
}

/* ---- 证书管理（云厂商 + ACME + 托管证书） ---- */

export interface TencentCertConfig {
  secret_id: string;
  secret_key: string;
  /** DNS_AUTO / DNS / FILE */
  dv_auth_method: string;
  /** RSA / ECC */
  encrypt_algo: string;
  /** 全局默认：到期前多少天开始续期 */
  renew_before_days: number;
}

/** ACME 账号配置（Let's Encrypt / ZeroSSL，自建客户端签发） */
export interface AcmeCertConfig {
  email: string;
  /** ACME 目录地址，如 https://acme-v02.api.letsencrypt.org/directory */
  directory: string;
  /** RSA / ECC */
  encrypt_algo: string;
  /** 账号密钥（PEM）。后端只回传空串，用 account_key_set 判断是否已生成 */
  account_key: string;
  account_key_set?: boolean;
  /** dnspod / aliyun / huawei / cloudflare，空 = 未配置 */
  dns_provider: string;
  /** 加完 TXT 记录后等多少秒再让 CA 验证 */
  dns_wait: number;
  dnspod?: { secret_id?: string; secret_key?: string };
  aliyun?: { access_key_id?: string; access_key_secret?: string };
  huawei?: { access_key_id?: string; access_key_secret?: string };
  cloudflare?: { api_token?: string };
  /** 各 provider 的密文字段是否已配置（后端计算） */
  secret_set?: Record<string, Record<string, boolean>>;
}

/** 一个部署目标：同一张证书写到多个位置时，每个位置一条 */
export interface CertTarget {
  id?: string;
  name?: string;
  method?:
    | 'local'
    | 'ssh'
    | 'agent'
    | 'lxc'
    | 'pve'
    | 'tencent_clb'
    | 'aliyun_slb'
    | 'tencent_cdn'
    | 'aliyun_cdn';
  deploy_dir?: string;
  cert_filename?: string;
  key_filename?: string;
  reload_command?: string;
  ssh_host?: string;
  ssh_port?: number;
  ssh_user?: string;
  ssh_auth?: string;
  ssh_password?: string;
  ssh_key?: string;
  ssh_host_key?: string;
  /** 部署目标所在的 PVE 连接（agent / lxc / pve 三种方式用） */
  connection_id?: string;
  agent_node?: string;
  agent_vmid?: string;
  /** 云负载均衡 / CDN 参数 */
  cloud_region?: string;
  lb_id?: string;
  listener_id?: string;
  listener_port?: number;
  cdn_domain?: string;
  last_error?: string;
  last_deploy_at?: number;
}

/** 站点模板：只存部署方式与续期策略，不含域名与任何凭据 */
export type CertTemplate = Partial<CertSite> & { id: string; name: string };

export interface CertSite {
  id: string;
  name: string;
  /** 归属用户：站点按用户隔离，管理员可以看到并区分多个用户的站点 */
  username?: string;
  domain: string;
  cert_id: string;
  /** 已提交申请、等待 CA 签发的证书 ID */
  pending_cert_id: string;
  /** local / ssh / agent / lxc / pve / 云负载均衡 / CDN */
  deploy_method:
    | 'local'
    | 'ssh'
    | 'agent'
    | 'lxc'
    | 'pve'
    | 'tencent_clb'
    | 'aliyun_slb'
    | 'tencent_cdn'
    | 'aliyun_cdn';
  deploy_dir: string;
  /** 云负载均衡 / CDN 参数（站点级字段跟随第一个目标） */
  cloud_region?: string;
  lb_id?: string;
  listener_id?: string;
  listener_port?: number;
  cdn_domain?: string;
  cert_filename: string;
  key_filename: string;
  reload_command: string;
  /* ---- SSH 远程部署 ---- */
  ssh_host: string;
  ssh_port: number;
  ssh_user: string;
  /** password / key */
  ssh_auth: string;
  ssh_password: string;
  ssh_key: string;
  /** 首次连接后记录的主机指纹 */
  ssh_host_key: string;
  /* ---- PVE 虚拟机 Guest Agent 部署 ---- */
  /** 目标机器 / 节点所在的 PVE 连接（空 = 当前连接；多集群时必须指定） */
  connection_id?: string;
  agent_node: string;
  agent_vmid: string;
  auto_renew: boolean;
  /** 签发后是否自动部署（关闭后只签发，等人工部署） */
  auto_deploy?: boolean;
  /** 审批闸门：绑定的证书工作流 id（空 = 不审批） */
  workflow_id?: string;
  /** 是否有待处理的工作流审批 */
  approval_pending?: boolean;
  /** 自动部署被「生产目标待确认」拦下 */
  deploy_blocked?: boolean;
  /** 生产目标（PVE 节点 / CLB / CDN）是否允许自动部署 */
  prod_auto_deploy?: boolean;
  /** 下一次向 CA 同步状态的时间（分级同步） */
  next_sync_at?: number;
  /** 部署后线上校验结论 */
  tls_verify?: {
    ok: boolean;
    at: number;
    expected?: string;
    actual?: string;
    detail?: string;
  };
  /** 后端派生的阶段：valid / expiring / expired / issuing / failed / paused / empty … */
  stage?: string;
  /** 后端派生的下一步动作：issue / wait_ca / deploy / confirm / approve / retry / sync / renew */
  next_action?: string;
  /** 下一步动作的时间（epoch 秒，0 表示无排期） */
  next_action_at?: number;
  /** 是否发送 30/14/7/3 天到期提醒 */
  notify_expiring?: boolean;
  /** 0 表示跟随全局设置 */
  renew_before_days: number;
  /** 部署成功后是否删除 CA 侧的旧证书 */
  auto_delete_old?: boolean;
  /**
   * 签发渠道：云厂商 kind（tencent / aliyun / huawei …，见后端 certproviders 注册表）；
   * acme = 自建 ACME（泛域名 / 多域名）；upload = 托管证书（自行上传 PEM / 私钥）。
   * 换厂商只改这个字段，站点其它配置与历史日志都不受影响。
   */
  ca?: string;
  /** 后端下发的厂商展示名（只读） */
  ca_label?: string;
  /** 额外域名（SAN）：主域名在 domain，这里放其余 */
  domains?: string[];
  /** ACME 验证方式：dns = 自动加 TXT；http = 写 webroot 文件 */
  acme_challenge?: 'dns' | 'http';
  acme_webroot?: string;
  /** 空 = 跟随账号级配置 */
  acme_dns_provider?: string;
  /** 后端只回传「有没有」，不回传证书与私钥本体 */
  acme_pem_set?: boolean;
  acme_key_set?: boolean;
  /** 多部署目标：一张证书依次写到每个目标（第一个与上面的单目标字段等价） */
  targets?: CertTarget[];
  /* ---- 站点可用性监控 ---- */
  monitor_enabled?: boolean;
  monitor_url?: string;
  monitor_status?: '' | 'up' | 'down';
  monitor_checked_at?: number;
  monitor_latency_ms?: number;
  monitor_error?: string;
  /** 连续续期失败次数（成功后清零） */
  attempt_count?: number;
  /** 下次允许重试的时间戳，0 = 不排队 */
  next_attempt_at?: number;
  enabled: boolean;
  notes: string;
  cert_status: number;
  cert_status_text: string;
  cert_domain: string;
  expire_at: number;
  /** 上一个状态与最近一次变更时间（状态机审计） */
  status_prev?: number;
  status_changed_at?: number;
  /** 吊销现场：cert_id 清空后，这里保留吊销对象与 CA 侧回查结果 */
  revoked_cert_id?: string;
  revoked_at?: number;
  revoke_reason?: number;
  revoke_verified?: boolean;
  /** 线上 TLS 体检结论：ok / warn / bad；空 = 未检查 */
  health_status?: '' | 'ok' | 'warn' | 'bad' | 'unknown';
  health_issues?: string[];
  health_detail?: string;
  health_checked_at?: number;
  tls_protocol?: string;
  tls_trusted?: boolean;
  tls_hostname_ok?: boolean;
  cert_issuer?: string;
  cert_serial?: string;
  cert_fingerprint?: string;
  cert_chain_length?: number;
  /** 环境 / 集群维度（空 = 未标注） */
  environment?: string;
  cluster?: string;
  /** 主动轮换策略 */
  auto_rotate?: boolean;
  rotate_before_days?: number;
  last_rotated_at?: number;
  rotate_count?: number;
  last_deploy_at: number;
  last_check_at: number;
  last_error: string;
  /* 后端计算字段 */
  days_left?: number | null;
  renew_before_days_effective?: number;
  needs_renew?: boolean;
  ssh_password_set?: boolean;
  ssh_key_set?: boolean;
  /** 最近一次续期流水线的逐步结果（见后端 certpipeline） */
  last_run?: CertRunStep[];
  /** 最近一次运行的 id：部署日志按它归属，页面据此拉「这一步到底打了什么日志」 */
  last_run_id?: string;
  last_run_at?: number;
  last_run_status?: '' | 'ok' | 'failed' | 'running';
}

/** 证书详情（链 / SAN / 指纹 / 密钥参数 + 线上体检） */
export interface CertDetail {
  site_id: string;
  name: string;
  domain: string;
  domains: string[];
  ca: string;
  cert_id: string;
  status: number;
  status_text: string;
  expire_at: number;
  days_left: number | null;
  /** cache = 站点缓存；provider = 现从 CA 取回；空 = 没有证书内容 */
  source: string;
  leaf: {
    subject?: string;
    common_name?: string;
    issuer?: string;
    serial?: string;
    fingerprint_sha256?: string;
    not_before?: number;
    not_after?: number;
    days_left?: number;
    san?: string[];
    key?: { type: string; bits: number };
    signature_hash?: string;
    is_ca?: boolean;
  };
  chain: {
    subject: string;
    issuer: string;
    serial: string;
    fingerprint_sha256: string;
    not_before: number;
    not_after: number;
    is_ca: boolean;
  }[];
  chain_length: number;
  health: {
    status: string;
    issues: string[];
    detail: string;
    checked_at: number;
    protocol: string;
    trusted: boolean;
    hostname_ok: boolean;
  };
  environment: string;
  cluster: string;
  targets: {
    id: string;
    name: string;
    method: string;
    last_error: string;
    last_deploy_at: number;
  }[];
}

/** 批量操作结果：逐站点汇报，部分失败不影响其它站点 */
export interface CertBulkResult {
  action: string;
  total: number;
  ok: number;
  failed: number;
  results: {
    site_id: string;
    name?: string;
    domain?: string;
    ok: boolean;
    detail: string;
  }[];
}

/** 续期流水线的一步：guard / prepare / sync / decide / warn / issue / deploy / drop / notice */
export interface CertRunStep {
  step: string;
  status: 'ok' | 'skipped' | 'failed';
  detail?: string;
  ms?: number;
  /** 相对本次运行开始的毫秒偏移（日志视图按它排时间轴） */
  at?: number;
}

export interface CertDeployLog {
  id: number;
  /** 归属用户：普通用户只看得到自己的部署日志 */
  username?: string;
  site_id: string;
  site_name: string;
  domain: string;
  /** apply / renew / deploy / bind / sync / import / revoke / cleanup */
  action: string;
  result: string;
  detail: string;
  ts: number;
  /** 归因：哪次运行（为空表示手工接口 / 流水线之外的动作） */
  run_id?: string;
  /** 归因：哪一步（guard / prepare / sync / decide / warn / issue / deploy / drop / notice） */
  node_id?: string;
}

/** 步骤内部的一行操作日志（cert_flow_step_log） */
export interface CertFlowStepLog {
  id: number;
  run_id: string;
  node_id: string;
  seq: number;
  ts: number;
  level: 'info' | 'warn' | 'error' | string;
  text: string;
}

/** 某次运行里的一步。字段与后端 cert_flow_step 对齐 */
export interface CertFlowRunStep {
  node_id: string;
  node_type: string;
  /** waiting = 异步等待（CA 签发 / DNS 生效），页面上显示倒计时 */
  status: 'ok' | 'skipped' | 'failed' | 'running' | 'waiting';
  detail?: string;
  ms?: number;
  /** 相对运行开始的毫秒偏移 */
  at_ms?: number;
  error?: string;
  /** 所属的顶层步骤；空串表示自己就是顶层步骤 */
  parent_id?: string;
  /** 后端给出的可读标题（子步骤用，顶层仍走文案表） */
  title?: string;
  /** 第几次尝试（同一目标重试时 node_id 不变） */
  attempt?: number;
  /** waiting 状态的下次检查时间（epoch 秒） */
  next_at?: number;
  level?: string;
  /** 该步骤内部的日志行 */
  step_logs?: CertFlowStepLog[];
  /** 本步产生的部署日志（按 id 升序，即产生顺序） */
  logs?: CertDeployLog[];
}

/**
 * 运行实时流的事件。
 *
 * 后端是「按游标轮询数据库」的 SSE：多 worker 下跑流水的进程和接流的进程往往
 * 不是同一个，进程内事件总线跨不过去，数据库才是唯一共享状态。
 */
export type CertRunStreamEvent =
  | { type: 'snapshot'; run: CertFlowRunDetail }
  | { type: 'logs'; items: CertDeployLog[]; cursor: number }
  /** 步骤状态变化（开始跑 / 失败 / 等待）：直接替换步骤列表，不必等运行结束 */
  | { type: 'steps'; steps: CertFlowRunStep[] }
  | {
      type: 'done';
      reason: 'finished' | 'idle' | 'timeout';
      status?: string;
      steps?: CertFlowRunStep[];
    };

/** 运行头（列表用）。字段与后端 cert_flow_run 对齐 */
export interface CertFlowRun {
  id: string;
  username?: string;
  site_id?: string;
  site_name?: string;
  domain?: string;
  pipeline?: string;
  /** 关联的证书流水运行（工作流执行时写入，详情页互跳用） */
  cert_run_id?: string;
  version?: number;
  /** 触发来源：tick / retry / manual / legacy */
  trigger_by?: string;
  status: string;
  error?: string;
  started_at?: number;
  finished_at?: number;
}

/** 运行详情：运行头 + 步骤 + 按步骤分组的日志 */
export interface CertFlowRunDetail extends CertFlowRun {
  steps: CertFlowRunStep[];
  /** 本次运行的全部日志（按产生顺序） */
  logs: CertDeployLog[];
  /** 步骤内部的日志行（按产生顺序） */
  step_logs?: CertFlowStepLog[];
  /** 按 node_id 分组；旧路径没有运行头时前端只用这份 */
  groups: Record<string, CertDeployLog[]>;
  artifacts?: Array<Record<string, unknown>>;
}

export interface RemoteCertificate {
  cert_id: string;
  domain: string;
  alias: string;
  status: number;
  status_text: string;
  expire_at: number;
  encrypt_algo: string;
  wildcard: boolean;
  is_dv: boolean;
  source: string;
  /** 以下字段由统一抽象层补充（不同厂商字段名不同，这里已经抹平） */
  domains?: string[];
  provider?: string;
  provider_label?: string;
}

export interface CertOptions {
  dv_auth_methods: { value: string; label: string }[];
  encrypt_algos: { value: string; label: string }[];
  deploy_methods: { value: string; label: string }[];
  /** 签发渠道：云厂商 kind + acme + upload（由后端注册表下发） */
  cas: { value: string; label: string }[];
  /** 已登记的云厂商 kind，顺序与注册表一致 */
  provider_kinds?: string[];
  /** dns / http */
  acme_challenges: { value: string; label: string }[];
  acme_directories: { value: string; label: string }[];
  dns_providers: { value: string; label: string }[];
}

/* ---- 签发渠道（统一抽象层） ---- */

export interface CertProviderFieldOption {
  value: string;
  /** 前端词条 key：后端只描述结构，文案归前端 */
  label_key: string;
}

export interface CertProviderField {
  key: string;
  label_key: string;
  /** text（默认）/ password / select / number */
  type?: string;
  /** 密文字段：读接口不回显，写入时留空表示沿用旧值 */
  secret?: boolean;
  /** 必填（后端 schema 声明，前端只负责提示与拦截） */
  required?: boolean;
  /** 条件显示：``{ key, in }`` —— 例：DNS 凭据只在选到那家 DNS 时出现 */
  show_if?: { key: string; in: string[] };
  placeholder?: string;
  /** 字段下方说明的词条 key；不给则按字段语义兜底 */
  hint_key?: string;
  min?: number;
  max?: number;
  options?: CertProviderFieldOption[];
}

export interface CertProviderInfo {
  kind: string;
  label: string;
  label_key: string;
  /** 一句话说明（词条 key + 中文兜底） */
  tagline?: string;
  tagline_key?: string;
  /** 「去哪拿密钥」的控制台地址 */
  help_url?: string;
  /** 凭据是否齐全（缺凭据时页面禁用「测试连接」） */
  configured: boolean;
  /** 列表里用哪个字段当标识（AK ID / 邮箱） */
  identity_key?: string;
  /** 没有可用于自检的接口（ACME 现在可以「验证配置」，恒为 false） */
  test_disabled?: boolean;
  /**
   * 上一次自检的结论（服务端持久化）。
   *
   * 以前它只存在页面 state 里，刷新就退回「未自检」——用户刚验过、下次进来
   * 又不知道能不能用。现在跟随渠道视图一起下发，卡片上能一直看到
   * 「上次自检 X 前」或失败原因。
   */
  last_test?: { ok: boolean; detail: string; at: number } | null;
  /** 签发即拿证书（不需要轮询） */
  synchronous?: boolean;
  fields: CertProviderField[];
  values: Record<string, string | number>;
  secret_set: Record<string, boolean>;
}

/** 一张证书绑了哪些站点：按「厂商 + cert_id」聚合的结果 */
export interface CertInventorySite {
  id: string;
  name: string;
  domain: string;
  username: string;
}

export interface CertInventoryItem {
  provider: string;
  provider_label: string;
  /** 证书归属者（管理员视角下可能有多人） */
  username?: string;
  cert_id: string;
  domains: string[];
  status: number;
  status_text: string;
  expire_at: number;
  days_left: number | null;
  /** 证书还在签发中（只有 pending_cert_id） */
  pending: boolean;
  sites: CertInventorySite[];
  site_count: number;
}

/** 证书到期分桶（统计卡与到期分布图共用） */
export interface CertInventoryBuckets {
  expired: number;
  d7: number;
  d30: number;
  d90: number;
  d90plus: number;
  unknown: number;
}

export interface CertInventoryStats {
  total: number;
  buckets: CertInventoryBuckets;
  by_ca: { provider: string; label: string; count: number }[];
  by_status: { status: number; text: string; count: number }[];
}

/* ---- 飞书机器人（指令控制） ---- */

export interface BotConfig {
  enabled: boolean;
  app_id: string;
  app_secret: string;
  verification_token: string;
  encrypt_key: string;
  allowed_chat_ids: string[];
  allowed_user_ids: string[];
  allow_write: boolean;
  allow_create: boolean;
  default_template_vmid: string;
  /** 创建走哪套 PVE（空 = 按模板所处连接推断） */
  default_connection_id?: string;
  default_node: string;
  default_storage: string;
  default_backup_storage: string;
  max_vms: number;
  app_secret_set?: boolean;
  verification_token_set?: boolean;
  encrypt_key_set?: boolean;
}

export interface BotCommand {
  cmd: string;
  desc: string;
}

/* ---------------------------------------------------------------------------
   防火墙（PVE 原生）
   --------------------------------------------------------------------------- */

/** 一条防火墙规则。字段名与 PVE 保持一致，便于对照官方文档排查。 */
export interface FirewallRule {
  /** 位置：PVE 按 pos 从小到大匹配，越靠前优先级越高 */
  pos: number;
  /** in（入站）/ out（出站）/ group（引用安全组） */
  type: 'in' | 'out' | 'group' | string;
  action: 'ACCEPT' | 'DROP' | 'REJECT' | string;
  enable: boolean;
  /** tcp / udp / icmp … 空 = 任意 */
  proto: string;
  /** 目标端口：22 / 80,443 / 8000:8100 */
  dport: string;
  sport: string;
  /** 源地址：IP、CIDR，或 +集合名 */
  source: string;
  dest: string;
  /** PVE 内置宏，如 SSH、HTTP */
  macro: string;
  iface: string;
  /** nolog / info / debug … */
  log: string;
  comment: string;
  /** type=group 时引用的安全组名 */
  group: string;
  digest?: string;
}

/** 规则编辑器的入参：pos 留空表示追加到末尾 */
export type FirewallRuleInput = Omit<FirewallRule, 'pos' | 'digest'> & {
  pos?: number | null;
};

export interface FirewallOptions {
  enable?: boolean;
  policy_in?: string;
  policy_out?: string;
  log_level_in?: string;
  log_level_out?: string;
  ebtables?: boolean;
  dhcp?: boolean;
  ipfilter?: boolean;
  macfilter?: boolean;
  ndp?: boolean;
  radv?: boolean;
}

/**
 * 防火墙作用域。
 *
 * ``vm`` 与 ``ct`` 都是「某台客户机」，但在面板里是**两个独立入口**（各看各的）：
 * 前者是虚拟机，后者是容器。后端把 ``ct`` 当作 ``vm`` 的别名并钉死成 lxc 类型
 * （见 backend/app/routers/firewall.py 的 _scope_base），因此权限也天然分开 ——
 * ``firewall.*`` 管虚拟机与集群 / 节点，``ct.firewall.*`` 管容器。
 */
export type FirewallScope = 'cluster' | 'node' | 'vm' | 'ct';

export interface FirewallRefs {
  macros: string[];
  aliases: string[];
  ipsets: string[];
  groups: string[];
}

export interface FirewallGroup {
  group: string;
  comment: string;
  digest?: string;
}

export interface FirewallIpsetEntry {
  cidr: string;
  comment: string;
  nomatch: boolean;
}

export interface FirewallIpset {
  name: string;
  comment: string;
  digest?: string;
  entries: FirewallIpsetEntry[];
}

/** 规则模板：面板侧保存，可批量下发到多台虚拟机 */
export interface FirewallTemplate {
  id: string;
  name: string;
  description: string;
  /** 下发时是否同时打开目标机的防火墙开关 */
  enable: boolean;
  policy_in: string;
  policy_out: string;
  rules: FirewallRuleInput[];
  updated?: number;
  updated_by?: string;
}

export interface FirewallApplyResultItem {
  node: string;
  vmid: number;
  ok: boolean;
  removed: number;
  added: number;
  /** 例如「网卡未开防火墙」的提醒 */
  warning: string;
  error: string;
}

export interface FirewallApplyResult {
  applied: number;
  failed: number;
  results: FirewallApplyResultItem[];
}

/* ---------------------------------------------------------------------------
   SSH 登录安全（读面板所在主机的日志 + fail2ban）
   --------------------------------------------------------------------------- */

export interface SshLogSource {
  kind: 'file' | 'journalctl' | 'none' | string;
  path: string;
  label: string;
  available: boolean;
  /** 数据来自哪台主机（面板只能读自己所在主机） */
  host?: string;
  detail: string;
}

export interface SshFailureRow {
  ip: string;
  count: number;
  users: string[];
  first_ts: number;
  last_ts: number;
}

export interface SshLoginRow {
  id?: number;
  ts: number;
  username: string;
  ip: string;
  method: string;
  /** 1 = 当时是第一次见到的地址 */
  new_ip: number | boolean;
}

export interface SshSummary {
  failures: number;
  distinct_ips: number;
  distinct_users: number;
  logins: number;
}

export interface SshReport {
  source: SshLogSource;
  since: number;
  generated_at: number;
  summary: SshSummary;
  top_ips: SshFailureRow[];
  top_users: Array<{ user: string; count: number }>;
  logins: SshLoginRow[];
  scanned_lines?: number;
}

export interface SshPolicy {
  enabled: boolean;
  window_hours: number;
  max_failures: number;
  alert_unknown_ip: boolean;
  cooldown_minutes: number;
  notify_user: string;
  jail: string;
  ignore_ips: string;
}

export interface Fail2banJail {
  jail: string;
  filter: string;
  /** 面板托管的 jail 片段路径（存在说明是本面板写的） */
  managed_config?: string;
  currently_failed: number;
  total_failed: number;
  currently_banned: number;
  total_banned: number;
  banned_ips: string[];
  log_files: string[];
}

export interface Fail2banStatus {
  installed: boolean;
  running: boolean;
  jails: string[];
  details: Fail2banJail[];
  preferred: string;
  /** 面板所在主机名 */
  host?: string;
  /** 找到的 fail2ban-client 绝对路径（没装则为空） */
  binary?: string;
  /** 没找到时，面板实际查过哪些路径 */
  checked?: string[];
  hint: string;
}

export interface SshOverview {
  policy: SshPolicy;
  report: SshReport;
  fail2ban: Fail2banStatus;
  known_ips: number;
  window_hours: number;
  notify_user: string;
}

export interface SshKnownIp {
  ip: string;
  first_seen: number;
  last_seen: number;
  hits: number;
  note: string;
}

export interface SshCheckResult {
  fired: Array<Record<string, unknown>>;
  count: number;
}

/* ---------------------------------------------------------------------------
   多机 SSH 安全（受管主机）
   --------------------------------------------------------------------------- */

/**
 * 面板本机的管控状态（`GET /api/ssh/local`）。
 *
 * 「SSH 安全 / 安全基线 / 端口进程 / 登录审计」四个功能都能管面板自己所在
 * 那台服务器，但它**默认不管控** —— 读宿主机日志与 /proc、改 sshd 与 fail2ban
 * 都需要相当高的权限，要由管理员在「受管主机」里显式导入。
 */
export interface LocalHostState {
  id: string;
  /** 展示名，形如 `pve01（面板本机）` */
  name: string;
  hostname: string;
  /** 是否已导入；false 时这四个功能里不会出现本机 */
  enabled: boolean;
  /** 导入者用户名，未导入时为空 */
  by: string;
  /** 导入时间（epoch 秒），未导入时为 0 */
  at: number;
  /**
   * 面板是否跑在容器里（后端自检，见 `app/localhost.in_container`）。
   * 容器里「本机管控」读到的是容器自身的数据而非宿主机的，所以前端据此
   * **不再提示导入本机** —— 不把一个用不起来的开关摆在用不了的场景里。
   */
  container: boolean;
}

/**
 * 面板 SSH 公钥的状态（`GET /api/ssh/panel-key`）。
 *
 * 面板下发虚拟机时把公钥写进 cloud-init，之后自己 SSH 进去做安全采集（见
 * `app/panelkey.py`）。私钥加密落库、**永不回传前端**，所以这里只有公钥。
 */
export interface PanelKeyState {
  /** 是否已生成。false = 从没用过「接入安全管控」，没有多余的密钥存在 */
  present: boolean;
  /** 公钥单行，形如 `ssh-ed25519 AAAAC3...`；未生成时为空 */
  public: string;
  /** 生成时间（epoch 秒），未生成时为 0 */
  created: number;
  /** 生成者用户名 */
  by: string;
  /** 靠这把钥匙接入的受管主机数 */
  in_use: number;
  /** 受管主机总数（只有 state 接口返回，rotate 的返回值没有） */
  host_total?: number;
}

export interface SshHost {
  id: string;
  name: string;
  host: string;
  port: number;
  username: string;
  /** key = 私钥；password = 口令 */
  auth_type: 'key' | 'password' | string;
  use_sudo: boolean;
  /** auto | journalctl | secure | auth.log */
  log_source: string;
  enabled: boolean;
  /**
   * 主机来源：`manual` = 用户手工添加；`panel` = 面板下发虚拟机时自动登记
   * （凭据是面板统一密钥对，首次连接自动信任指纹）。
   */
  origin: 'manual' | 'panel' | string;
  /** 已确认的 SSH 主机指纹；为空表示首次连接还没信任 */
  known_host: string;
  /**
   * 来源虚拟机（`origin=panel` 时才有）：面板靠它把「这台受管主机」与
   * `node/vmid` 对应起来 —— 虚拟机详情页据此找到可以问 AI 的目标主机。
   */
  node?: string;
  vmid?: number | null;
  conn_id?: string;
  /** 凭据是否设置（私钥 / 口令永不回传前端） */
  secret_set: boolean;
  /**
   * 归属用户名：这台主机归谁。空串 = 没有归属记录（存量主机），
   * 此时普通用户看不到它，只有管理员能管（并可指派归属）。
   */
  owner?: string;
  updated?: number;
  updated_by?: string;
}

export interface SshHostTestResult {
  ok: boolean;
  detail: string;
  fingerprint?: string;
  hostname?: string;
  user?: string;
  fail2ban?: string;
  journal?: string;
  secure?: string;
  authlog?: string;
  /**
   * 本次连接看到的指纹与库里记录的不一致。
   * 可能是中间人，也可能是主机重装过 —— 排查无误后可以「重新信任」。
   */
  mismatch?: boolean;
  /** 库里记录的指纹（mismatch 时给出，供用户比对） */
  expected?: string;
  /** 本次连接看到的实际指纹 */
  actual?: string;
}

/* ---------------------------------------------------- 虚拟机导入 / 导出 */
/** 已上传到 PVE 的 import 内容的文件（导入源） */
export interface ImportSource {
  volid: string;
  /** 相对卷名（import/xx.ova）—— 接口要的就是它，不带存储前缀 */
  volume: string;
  storage: string;
  name: string;
  format: string;
  size?: number | null;
}

/** 可以承载导入文件的存储（支持 import 内容类型） */
export interface ImportStorage {
  storage: string;
  type: string;
  active: boolean;
  avail?: number | null;
  content?: string | null;
  /**
   * 目录型存储在宿主机上的路径（拿不到时是空串）。散开的 OVF 传不上去，
   * 只能由用户 scp 到 `<path>/import/`，所以界面上要把这个路径指出来。
   */
  path?: string;
}

/** PVE 对 OVF/OVA 的告警（缺 SCSI 控制器、OVA 需要解包空间等） */
export interface ImportWarning {
  type: string;
  key?: string;
  value?: string;
}

export interface ImportMetadata {
  source: string;
  type: string;
  /** 可直接用于建机的参数（内存 / 核数 / 名称 / 网卡…） */
  create_args: Record<string, unknown>;
  /**
   * 磁盘位 → 源卷。PVE 9.2 给的是 `{ scsi0: { size, volid } }`，
   * 早期文档写的是字符串形式，两种都做兼容。
   */
  disks: Record<string, string | { size?: number; volid?: string }>;
  net: Record<string, unknown>;
  warnings: ImportWarning[];
  /**
   * 裸磁盘镜像（VMDK / QCOW2 / RAW…）：里面只有盘上的数据，没有 OVF 那种描述
   * 机器配置的 XML，所以 PVE 解析不了，由面板合成一份等价描述。
   * 这种情况下 create_args 是空的，内存 / CPU 核数需要人来填。
   */
  bare?: boolean;
}

/** 一次导出作业 */
export interface ExportJob {
  id: string;
  node: string;
  vmid: number;
  name: string;
  format: string;
  storage: string;
  status: 'running' | 'done' | 'failed' | string;
  /** preparing / converting / packing / done / failed */
  stage: string;
  progress: number;
  detail: string;
  files: Array<{ name: string; size: number }>;
  created: number;
  finished: number;
  /**
   * 面板重启前留下的产物：磁盘上还在，但已经查不到它属于哪台机器。
   * 列表里照样给下载与删除 —— 用户要的正是「把它清掉」。
   */
  orphan?: boolean;
}

/* -------------------------------------------------- 虚拟机重装系统 */
/** 可作为重装来源的模板 */
export interface ReinstallTemplate {
  node: string;
  vmid: number;
  name: string;
  ostype: string;
  /** 模板的系统盘卷 ID */
  disk: string;
  size: number;
  used: number;
  /** 模板是否带 cloud-init 配置 */
  cloudinit: boolean;
}

/**
 * 这台虚拟机**当前**在用的网络配置（重装向导的默认值来源）。
 * 后端从 PVE 的 `ipconfigN` 读回来，所以机器关着也有值。
 */
export interface ReinstallNetwork {
  /** static = 配置里写死了地址；dhcp = 原配置就是 DHCP；'' = 没配过 cloud-init 网络 */
  mode: 'static' | 'dhcp' | '';
  /** 带掩码，与 PVE 里的写法一致（如 10.0.0.10/24） */
  ip: string;
  /** 网关；没配（或老后端字段缺失）时按空串处理 */
  gateway?: string;
  /** DNS；VM 没配 nameserver 时后端返回空串（老版本可能直接缺键，调用方要兜底） */
  dns?: string;
  /** 网卡当前接在哪个网桥（重装向导的默认值；与静态/DHCP 无关） */
  bridge?: string;
  /**
   * 原机器的系统类型（PVE 的 `ostype`，如 `l26` / `win11`）：向导据此判断
   * 「原来装的是什么」并过滤掉跨平台（Windows ↔ Linux）的模板。
   * 老后端可能没有这个键，调用方要按空串处理。
   */
  ostype?: string;
}

export interface ReinstallStep {
  step: string;
  ok: boolean;
  detail?: string;
}

/**
 * 一次重装的作业记录（后端后台任务）。
 * 提交后立即返回，进度与结果都靠轮询 `GET /vms/reinstall-jobs` 拿。
 */
export interface ReinstallJob {
  id: string;
  /** 提交人（普通用户只能看到自己的作业） */
  owner: string;
  connection: string;
  node: string;
  vmid: number;
  /** 原来的虚拟机名（重装后改叫什么另说） */
  name: string;
  /** 模板，形如 node/vmid */
  template: string;
  storage: string;
  status: 'running' | 'success' | 'failed';
  /** 正在做的一步（running 时有值） */
  stage: string;
  /** 失败原因；成功时是新系统盘卷名 */
  detail: string;
  steps: ReinstallStep[];
  old_volume: string;
  new_volume: string;
  /** Unix 秒 */
  created: number;
  finished: number;
}

export interface VmReinstallBody {
  template_node: string;
  template_vmid: number;
  target_storage: string;
  hostname?: string;
  ci_user?: string;
  ci_password?: string;
  ssh_keys?: string;
  ip_mode?: string;
  ip?: string;
  gateway?: string;
  dns?: string;
  /**
   * 网卡接到哪个网桥；留空 = 沿用原机器的网桥。
   * 与 `ip_mode` 无关：DHCP 也要能指定「DHCP 请求从哪个桥出去」。
   */
  bridge?: string;
  start?: boolean;
  /** 连数据盘一起删（默认 true：重装 = 回到干净状态） */
  wipe_data_disks?: boolean;
}

export interface FleetHost {
  id: string;
  name: string;
  host: string;
  ok: boolean;
  error: string;
  source: SshLogSource;
  summary: SshSummary;
  top_ips: SshFailureRow[];
  fail2ban: Fail2banStatus;
}

export interface FleetOverview {
  hosts: FleetHost[];
  totals: {
    hosts: number;
    reachable: number;
    failures: number;
    distinct_ips: number;
    logins: number;
    banned: number;
  };
  generated_at: number;
}

/* ---------------------------------------------------------------------------
   主机登录审计（last / lastb / sudo）
   --------------------------------------------------------------------------- */

export interface HostAuditHost {
  id: string;
  name: string;
  host: string;
  /** 是否面板本机 */
  local: boolean;
  /** 来源虚拟机（面板下发的受管主机才有）：选择器据此显示/搜索 VMID */
  node?: string;
  vmid?: number | null;
  conn_id?: string;
}

export interface HostLoginEntry {
  /** login / failed / reboot */
  kind: string;
  user: string;
  tty: string;
  ip: string;
  start?: number | null;
  end?: number | null;
  duration?: string;
  state?: string;
  kernel?: string;
  success?: boolean;
  /** 这条记录的地址是从入口机还原出来的（原值见这里） */
  forwarded_from?: string;
  /** 还原不出来：ip 仍是入口机地址，别当成真实来源 */
  unresolved_from?: string;
  /** 虚拟机视角下补上的所属主机 */
  host?: string;
  host_id?: string;
}

export interface HostSudoEntry {
  /** sudo / su */
  kind: string;
  success: boolean;
  ts?: number | null;
  user: string;
  target: string;
  tty: string;
  command: string;
}

export interface HostAuditCursor {
  host_id: string;
  name: string;
  last_ts: number;
  updated: number;
}

export interface HostLoginsResult {
  host_id: string;
  name: string;
  ok: boolean;
  error: string;
  kind: string;
  entries: HostLoginEntry[];
  generated_at?: number;
}

export interface HostSudoResult {
  host_id: string;
  name: string;
  ok: boolean;
  error: string;
  entries: HostSudoEntry[];
  generated_at?: number;
}

export interface VmAuditResult {
  node: string;
  vmid: number;
  ip: string;
  hours: number;
  entries: HostLoginEntry[];
  note: string;
}

/* ---------------------------------------------------------------------------
   安全基线（全平台服务器的体检与加固：本机 + SSH 受管主机）
   --------------------------------------------------------------------------- */

/** pass 通过 / warn 待改进 / fail 不合格 / unknown 无法检测 */
export type BaselineStatus = 'pass' | 'warn' | 'fail' | 'unknown';
export type BaselineSeverity = 'high' | 'medium' | 'low';

/** 加固权限来源：本机 root / 受管主机的 sudo / 都没有 */
export type BaselinePrivilege = 'root' | 'sudo' | 'none';

/** 可体检的一台服务器 */
export interface BaselineHost {
  /** local 或受管主机 id */
  id: string;
  /** 展示名（本机为主机名，远程为备注名） */
  name: string;
  /** 实际主机名（体检后才知道，选择器阶段用不到） */
  host: string;
  /** 连接地址（本机为 localhost） */
  address: string;
  local: boolean;
  enabled: boolean;
  /**
   * 这台主机由哪台虚拟机登记而来（面板下发的机器才有）。
   *
   * 不是凭据，但足够让前端把「虚拟机」和「受管主机」对上 —— 于是选择器可以
   * 只让用户选一次：选中一台虚拟机，就同时确定了主机命令与进机取证两个目标。
   */
  node?: string;
  vmid?: number | null;
  conn_id?: string;
}

export interface BaselineCheck {
  key: string;
  /** ssh / password / firewall / ntp / accounts / kernel */
  category: string;
  label: string;
  status: BaselineStatus;
  severity: BaselineSeverity;
  /** 观测到的实际值 */
  value: string;
  /** 期望值 */
  expected: string;
  detail: string;
  /** 加固建议 */
  hint: string;
  /** 是否支持一键修复 */
  fixable: boolean;
  /** 是否纳入「一键加固」批量执行（false = 只能单独点名修复） */
  auto: boolean;
}

export interface BaselineCategory {
  key: string;
  label: string;
  score: number;
  checks: BaselineCheck[];
}

export interface BaselineSummary {
  total: number;
  pass: number;
  warn: number;
  fail: number;
  unknown: number;
  /** 当前可一键修复的失败 / 待改进项数 */
  fixable: number;
  /** 其中可纳入「一键加固」批量的项数 */
  auto_fixable: number;
}

export interface BaselineOsInfo {
  system?: string;
  distribution?: string;
  kernel?: string;
  hostname?: string;
}

/** 单台服务器的完整体检报告（本机与远程同构） */
export interface BaselineReport {
  /** local 或受管主机 id */
  host_id: string;
  local: boolean;
  /** 展示名 */
  name: string;
  /** 实际主机名 */
  host: string;
  /** 连接地址 */
  address: string;
  checked_at: number;
  /** 是否体检成功（远程不可达时为 false，其余字段为占位） */
  ok: boolean;
  error: string;
  /** 是否具备加固权限 */
  elevated: boolean;
  privilege: BaselinePrivilege;
  os: BaselineOsInfo;
  score: number;
  /** A / B / C / D（未体检为空串） */
  grade: string;
  grade_label: string;
  summary: BaselineSummary;
  categories: BaselineCategory[];
  checks: BaselineCheck[];
}

/** 总览里的一条问题摘要 */
export interface BaselineIssue {
  key: string;
  label: string;
  severity: BaselineSeverity;
  status: BaselineStatus;
  category: string;
}

/** 总览里的一台服务器（不带全部检查项） */
export interface BaselineHostSummary {
  host_id: string;
  name: string;
  host: string;
  local: boolean;
  ok: boolean;
  error: string;
  elevated: boolean;
  privilege: BaselinePrivilege;
  score: number;
  grade: string;
  grade_label: string;
  summary: BaselineSummary;
  os: BaselineOsInfo;
  /** 最需要处理的几项（高危优先，最多 4 条） */
  issues: BaselineIssue[];
}

export interface BaselineFleetTotals {
  hosts: number;
  reachable: number;
  unreachable: number;
  fail: number;
  warn: number;
  fixable: number;
  avg_score: number;
  worst_score: number;
  healthy: number;
}

export interface BaselineFleetReport {
  /** 已按「最需要处理」排序 */
  hosts: BaselineHostSummary[];
  totals: BaselineFleetTotals;
  generated_at: number;
}

export interface BaselineFixResult {
  key: string;
  host_id?: string;
  ok: boolean;
  detail: string;
  path?: string;
  error?: string;
}

export interface BaselineFixAllResult {
  host_id?: string;
  applied: BaselineFixResult[];
  fixed: number;
  failed: number;
}

/* ---------------------------------------------------------------------------
   端口 / 进程异常检测（全平台服务器）
   --------------------------------------------------------------------------- */

export type PortSeverity = 'high' | 'medium' | 'low';
/** loopback 仅本机可访问 / all 监听全部网卡 / specific 监听某个地址 */
export type PortScope = 'loopback' | 'all' | 'specific';

export interface PortListener {
  proto: string;
  state: string;
  address: string;
  port: number;
  scope: PortScope;
  /** 归属进程名（需要 root 才能看到别人的进程） */
  process: string;
  pid?: number | null;
  /** 是否监听在非回环地址 */
  exposed: boolean;
  /** 是否属于常见的「不该对公网开放」的服务端口 */
  sensitive: boolean;
  /** 是否在策略的预期端口清单里 */
  expected: boolean;
  /** 人工处置：确认 / 忽略 / 加白。有值即不再计入「非预期」，但仍列出、可撤销 */
  disposition?: PortDisposition | null;
  /** 处置指纹：调「确认 / 忽略 / 加白」时用 */
  fingerprint?: string;
  /** 巡检时刻该归属进程的资源占用；旧快照或权限不足时缺省 */
  cpu?: number | null;
  mem?: number | null;
  rss_kb?: number | null;
}

/**
 * 一条人工处置。
 *
 * 处置不是删除：它只是把这条发现从「待处理」里挪出去，因此必须能被撤销
 * （否则「忽略」就成了永久放弃）。
 */
export interface PortDisposition {
  /** ack = 确认；ignore = 忽略（有时效）；whitelist = 加白（永久） */
  action: 'ack' | 'ignore' | 'whitelist';
  actor: string;
  ts: number;
  /** 仅 ignore 有值：到期自动回到待处理 */
  expires_at?: number | null;
  note: string;
  label: string;
  kind: 'port' | 'process';
}

export interface PortDispositionItem extends PortDisposition {
  fingerprint: string;
}

export interface SuspiciousSignal {
  code: string;
  severity: PortSeverity;
  label: string;
}

export interface SuspiciousProcess {
  pid: number;
  ppid: number;
  user: string;
  name: string;
  args: string;
  etime: string;
  exe: string;
  severity: PortSeverity;
  /** 巡检时刻的资源占用（%CPU / %MEM / RSS KB）；旧快照可能缺省 */
  cpu?: number | null;
  mem?: number | null;
  rss_kb?: number | null;
  signals: SuspiciousSignal[];
  connections: Array<{ local: string; peer: string }>;
  /** 处置指纹：同一个程序命中同一条规则算同一件事（PID 每次都变，不能当标识） */
  fingerprint: string;
  /** 人工处置：确认 / 忽略 / 加白 */
  disposition?: PortDisposition | null;
}

export interface PortSummary {
  listeners: number;
  exposed: number;
  unexpected: number;
  unexpected_ports: number[];
  suspicious: number;
  /** 已处置（确认 / 忽略 / 加白）但仍列出的条目数 */
  disposed?: number;
  highest: string;
  unattributed: number;
  firewall_active: boolean;
}

export interface PortFirewall {
  active?: boolean;
  manager?: string;
  detail?: string;
}

/** 单台服务器的完整巡检结果 */
export interface PortReport {
  host_id: string;
  local: boolean;
  name: string;
  host: string;
  address: string;
  checked_at: number;
  ok: boolean;
  error: string;
  elevated: boolean;
  os: BaselineOsInfo;
  listeners: PortListener[];
  exposed: PortListener[];
  unexpected: PortListener[];
  suspicious: SuspiciousProcess[];
  firewall: PortFirewall;
  summary: PortSummary;
}

export interface PortTopPort {
  port: number;
  proto: string;
  address: string;
  process: string;
  sensitive: boolean;
  severity: PortSeverity;
}

export interface PortTopSuspicious {
  pid: number;
  name: string;
  user: string;
  severity: PortSeverity;
  labels: string[];
}

export interface PortHostSummary {
  host_id: string;
  name: string;
  host: string;
  local: boolean;
  ok: boolean;
  error: string;
  elevated: boolean;
  os: BaselineOsInfo;
  summary: PortSummary;
  top_ports: PortTopPort[];
  top_suspicious: PortTopSuspicious[];
  firewall: PortFirewall;
}

export interface PortFleetTotals {
  hosts: number;
  reachable: number;
  unreachable: number;
  exposed: number;
  unexpected: number;
  suspicious: number;
  no_firewall: number;
}

export interface PortOverview {
  hosts: PortHostSummary[];
  totals: PortFleetTotals;
  generated_at: number;
}

export interface PortPolicy {
  enabled: boolean;
  alert_open_ports: boolean;
  alert_suspicious: boolean;
  cooldown_minutes: number;
  notify_user: string;
  /** 预期对外开放的端口："22" / "0.0.0.0:80" / "*:443" */
  expected_ports: string[];
  /** 进程白名单（正则，匹配命令行即忽略） */
  process_whitelist: string[];
}

/* ---------------------------------------------------------------------------
   巡检趋势与流式巡检（SSE）
   --------------------------------------------------------------------------- */

/**
 * 巡检趋势的一个时间桶（按小时归并）。
 *
 * 全平台趋势与单机趋势共用这个形状，靠字段有无区分：
 * - 单机：`ok` / `issues` 有值，`score` 是该机评分；
 * - 全平台：`hosts` / `reachable` 有值，`score` 是平均分。
 *
 * `fail` / `warn` 的口径跟着功能走：安全基线是「不合格 / 待改进」，
 * 端口巡检是「可疑进程 / 非预期开放端口」。
 */
export interface InspectionTrendPoint {
  ts: number;
  score: number;
  fail: number;
  warn: number;
  /** 单机：问题合计（不合格 + 待改进） */
  issues?: number;
  /** 全平台：参与统计的主机数 */
  hosts?: number;
  /** 全平台：其中可达的主机数 */
  reachable?: number;
  /** 单机：这一轮是否可达 */
  ok?: boolean;
}

export interface InspectionTrend {
  namespace: string;
  /** 空串 = 全平台趋势 */
  host_id: string;
  /** 时间桶（秒） */
  bucket: number;
  days: number;
  points: InspectionTrendPoint[];
}

/** 流式巡检事件：`start` → 若干 `host` → `done`（见后端 app.inspection.stream_fleet） */
export interface InspectionStreamStart {
  type: 'start';
  namespace: string;
  total: number;
}

export interface InspectionStreamHost<T> {
  type: 'host';
  host: T;
  done: number;
  total: number;
}

export interface InspectionStreamDone<T, Totals> {
  type: 'done';
  namespace: string;
  hosts: T[];
  totals: Totals;
  generated_at: number;
}

export type InspectionStreamEvent<T, Totals> =
  | InspectionStreamStart
  | InspectionStreamHost<T>
  | InspectionStreamDone<T, Totals>;

/* ---------------------------------------------------------------------------
   应急响应：虚拟机隔离
   --------------------------------------------------------------------------- */

export interface QuarantineStep {
  step: string;
  ok: boolean;
  detail: string;
  snapshot?: string;
  interfaces?: string[];
  action?: string;
}

export interface QuarantineResult {
  node: string;
  vmid: number;
  /** 机器名（来自 VM config；老后端不返回时前端按 VMID 兜底） */
  name?: string;
  ok: boolean;
  steps: QuarantineStep[];
  summary: string;
  snapshot?: string;
  interfaces?: string[];
  power_action?: string;
  note?: string;
  started_at?: number;
  /** 处置能力的边界说明（快照非内存取证、link_down 不覆盖直通网卡…） */
  caveats?: string[];
}

export interface QuarantineNet {
  interface: string;
  value: string;
  link_down: boolean;
}

export interface QuarantineEvidence {
  name: string;
  description: string;
  snaptime?: number | null;
}

export interface QuarantineStatus {
  node: string;
  vmid: number;
  isolated: boolean;
  cut_interfaces: string[];
  networks: QuarantineNet[];
  protected: boolean;
  evidence_snapshots: QuarantineEvidence[];
}

/**
 * 面板登记过的一次隔离动作（``GET /api/isolation``）。
 *
 * 它只是**索引**：真实的隔离状态仍以 PVE 读到的为准（见 ``QuarantineStatus``），
 * 但列表页要标「隔离」标签、应急响应页要列出「现在哪些机器被隔离」，都只能靠它
 * （PVE 的 /cluster/resources 不带 protection）。
 */
export interface QuarantineRecord {
  conn_id: string;
  node: string;
  vmid: number;
  name: string;
  snapshot: string;
  interfaces: string[];
  power_action: string;
  note: string;
  summary: string;
  /** ok = 全部步骤成功；partial = 部分失败（仍然是半隔离状态） */
  state: 'ok' | 'partial' | string;
  started_at: number;
  recorded_at: number;
  recorded_by: string;
}

/* ---------------------------------------------------------------------------
   备份防护（防删 / 防篡改核对）
   --------------------------------------------------------------------------- */

/** ok 一致 / missing 已丢失 / changed 元数据变了 / unknown 无法确认 */
export type ProtectedBackupState = 'ok' | 'missing' | 'changed' | 'unknown';

export interface ProtectedBackup {
  /** 登记时所在的 PVE 连接；旧记录为空串（= 当时的当前连接） */
  connection?: string;
  volid: string;
  node: string;
  storage: string;
  vmid: string;
  size: number;
  ctime: number;
  meta_fingerprint: string;
  note: string;
  created: number;
  created_by: string;
  last_seen: number;
  state: ProtectedBackupState;
  state_detail: string;
  pve_protected: boolean;
}

export interface ProtectedBackupList {
  items: ProtectedBackup[];
  note: string;
}

export interface ProtectedVerifyResult {
  checked: number;
  ok: number;
  missing: number;
  changed: number;
  unknown: number;
  items: Array<{ volid: string; state: ProtectedBackupState; detail: string }>;
  fired: number;
  /**
   * true = 本次核对**只统计当前用户自己登记的**受保护备份，且没有触发告警。
   * 后端对普通用户按归属过滤（管理员拿到全量结果，这个字段为 undefined）。
   */
  scoped?: boolean;
}

/* ---------------------------------------------------------------------------
   面板自身的更新（检查新版本 / 一键更新，见后端 app/update.py）
   --------------------------------------------------------------------------- */

/** 安装目录的 git 状态（容器与打包安装时只有 is_git: false） */
export interface UpdateGitInfo {
  is_git?: boolean;
  root?: string;
  remote?: string;
  branch?: string;
  head?: string;
  /** HEAD 正好落在某个 tag 上时的 tag 名（不在 tag 上就是空串） */
  tag?: string;
  /** 工作区有未提交改动 —— 一键更新会覆盖它们，所以默认被挡住 */
  dirty?: boolean;
  dirty_files?: number;
  /** 改动的文件名（最多 8 个）—— 用户据此判断「这是不是我改的、要不要先提交」 */
  dirty_paths?: string[];
}

/** 面板「是怎么装的」：这决定更新能不能一键做 */
export interface UpdateDeployment {
  form?: 'docker' | 'git' | 'archive' | 'other';
  root?: string;
  /**
   * 服务名（**不带** `.service`）—— 这个值会交给 `deploy.sh --service` 与 systemctl。
   * 带不带后缀不是小事：deploy.sh 自己拼 `<名字>.service`，多带一层就会写出
   * `pvecenter.service.service` 并去重启那个假单元（详见后端 app.update.service_id）。
   */
  service?: string;
  /** 完整单元名（`pvecenter.service`）；只用于界面展示，空串 = 不是 systemd 托管的 */
  unit?: string;
  /** 真的由 systemd 托管：手工起的实例重启的是另一个进程，代码不会换 */
  managed?: boolean;
  is_root?: boolean;
  git?: UpdateGitInfo;
}

export interface UpdateStatus {
  current: string;
  /** 最近一次检查到的最新版本（空串 = 还没检查出结果） */
  latest: string;
  tag: string;
  release_name: string;
  /** Release 说明（GitHub 的 body，可能较长） */
  notes: string;
  release_url: string;
  published_at: string;
  /** 上次检查的 Unix 秒；0 = 从未检查 */
  checked_at: number;
  update_available: boolean;
  /** 用户选择「跳过」的版本（空串 = 不跳过） */
  skipped: string;
  auto_check: boolean;
  repo: string;
  /** 上次检查的失败原因（空串 = 成功） */
  error: string;
  /** 更新进行中时的信息（空对象 = 当前没有在更新） */
  applying?: {
    tag?: string;
    started_at?: number;
    log?: string;
    from?: string;
    /** 进度：脚本打在日志里的标记 + deploy.sh 的分步（后端算好，label 已本地化） */
    progress?: { percent: number; stage: string; label: string; tail: string };
  };
  last_update?: {
    tag?: string;
    ok?: boolean;
    at?: number;
    log?: string;
    /**
     * 失败时的可操作提示（后端从日志尾部认出来的，已本地化）。
     * 目前认的是「前端依赖没装齐」——原始输出只有一堆 tsc 报错，用户看不出该做什么。
     */
    hint?: string;
  };
  /**
   * 前端构建产物与后端的版本一致性（见后端 `app.buildinfo`）。
   *
   * 不一致说明界面上跑的是旧前端：代码已是新版、服务照常运行、页面照常打开，
   * 但少了新功能或行为不对。`reason` 为 `no_dist` 是正常情况（只跑后端 API）。
   */
  build?: {
    backend: string;
    /** 产物版本；没有构建标记时为 null */
    frontend: string | null;
    consistent: boolean;
    built_at: number | null;
    reason: '' | 'mismatch' | 'no_build' | 'no_dist';
  };
  /** 能否一键更新；为 false 时看 reason */
  can_apply: boolean;
  /**
   * 条件全满足、只差「工作区干净」。
   * 为 true 时界面给一个次级按钮：仍然更新（更新脚本会先把本地改动 stash 起来，可恢复）。
   */
  can_apply_dirty?: boolean;
  /** 工作区里未提交的改动数（can_apply_dirty 的说明里会用到） */
  dirty_files?: number;
  /** 未提交改动涉及的文件名（最多 8 个）；界面列在「为什么不能一键更新」下面 */
  dirty_paths?: string[];
  /** 不能一键更新的原因，直接展示给用户 */
  reason: string;
  deployment: UpdateDeployment;
  /** 该部署形态下的手工升级命令 */
  manual: string[];
}

/** 一键更新启动后的回执（更新本身在后台跑，进度看日志） */
export interface UpdateApplyResult {
  started: boolean;
  tag: string;
  log: string;
  script: string;
  command: string;
  current: string;
}

/* ---------------------------------------------------------------- AI 排查助手 */

/** external = 外部 API（DeepSeek / 通义 / OpenAI）；internal = 内网自建（vLLM / Ollama） */
export type AiProviderKind = 'external' | 'internal';

export interface AiProvider {
  id: string;
  name: string;
  kind: AiProviderKind;
  base_url: string;
  model: string;
  enabled: boolean;
  /** 密钥只回传「配没配」与打码值，明文永不出后端 */
  api_key_set: boolean;
  api_key_masked: string;
  /** 归属：空 = 平台共享；用户名 = 那个人私有 */
  owner?: string;
  /** 授权名单：所有者把自己的模型开放给哪些人（能用，但改不了） */
  granted?: string[];
  /** 平台共享项对普通用户只读：看得见在用哪个，但改不了 */
  readonly?: boolean;
}

/**
 * 助手能力：工具清单 + 边界。由后端按**当前用户的权限**实时生成。
 *
 * 刻意只有工具名与描述：命令白名单 / 参数黑名单 / 路径白名单是服务端的判定
 * 依据，不下发前端（V2-04）—— 页面不需要它们，拿到手却等于拿到一份绕过指南。
 */
export interface AiCapabilities {
  tools: Array<{
    name: string;
    description: string;
    /**
     * host = 会在目标主机上执行命令；internal = 只读平台已有的巡检数据；
     * guest = 进入虚拟机内部，只有签发限时授权后才会下发给模型
     */
    kind: 'host' | 'internal' | 'guest';
  }>;
  max_steps: number;
  timeout_seconds: number;
}

/**
 * 终端连接前的自检结果。
 *
 * WebSocket 握手失败时浏览器拿不到任何状态码，这个接口专门用来把「为什么连不上」
 * 问清楚：``ok=false`` 时 ``reason`` 就是后端的结论；``ok=true`` 却仍然连不上，
 * 说明问题在中间的**反向代理没有转发 WebSocket**。
 */
export interface AiTerminalPreflight {
  ok: boolean;
  /** 第一处不满足的原因（ok=true 时为空串） */
  reason: string;
  /** 逐项结论，便于把「哪一步过了」也展示出来 */
  checks: Array<{ key: string; ok: boolean; detail?: string }>;
}

/** 个人视角的配置：自己配的（可编辑）+ 平台共享的（只读） */
export interface AiMyProviders extends AiConfig {
  /** 个人不能创建全局共享项 —— 那等于把自己的凭据推给所有人用 */
  can_share: boolean;
}

/** 厂商预设：选一个，Base URL 与常用模型名自动就位（后端下发，加厂商不用改前端） */
export interface AiPreset {
  name: string;
  /** 界面分组；自定义兜底项是 other */
  group: 'cn' | 'intl' | 'local' | 'other';
  kind: AiProviderKind;
  base_url: string;
  models: string[];
  custom?: boolean;
}

export interface AiConfig {
  enabled: boolean;
  active_id: string;
  providers: AiProvider[];
  temperature: number;
  max_tokens: number;
  timeout: number;
  /** 交给模型的分析窗口（小时） */
  hours: number;
  /** 单次排查累计 token 上限；到顶直接收口 */
  token_budget?: number;
  /** 自由对话档的回复字数上限（默认 150） */
  reply_chars_terse?: number;
  /** 预案档的回复字数上限（默认 400） */
  reply_chars_deep?: number;
  /** 厂商预设（仅管理员读配置时下发） */
  presets?: AiPreset[];
}

/** 已接入的模型。不含密钥 —— 普通用户也能看到平台接了哪些模型 */
export interface AiModelInfo {
  id: string;
  name: string;
  model: string;
  kind: AiProviderKind;
  active: boolean;
  /** 平台共享（管理员建的、不属于任何人） */
  shared?: boolean;
  /** 别人点名授权给我的：能用，但改不了 */
  granted?: boolean;
}

export interface AiModelsResponse {
  enabled: boolean;
  active_id: string;
  models: AiModelInfo[];
}

/** 一次排查的记录（工具调用明细的列表行） */
export interface AiSession {
  id: string;
  username: string;
  host_id: string;
  host_name: string;
  mode: string;
  status: string;
  model: string;
  provider: string;
  steps: number;
  tool_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  duration_ms: number;
  error: string;
  /** 这次排查的结论（summary + findings 的 JSON 字符串）；旧记录可能为空 */
  result?: string;
  /** 所属对话线程；一次性排查（旧路径）为空 */
  conversation_id?: string;
  created: number;
  finished: number;
}

/** 审计表里的单次工具调用（后端持久化形态：args / output 是字符串） */
export interface AiAuditCall {
  id: string;
  session_id: string;
  step: number;
  tool: string;
  args: string;
  ok: number;
  output: string;
  elapsed_ms: number;
  created: number;
}

export interface AiSessionPage {
  total: number;
  items: AiSession[];
}

export interface AiSessionDetail {
  session: AiSession;
  calls: AiAuditCall[];
}

/** AI 用量统计（token 消耗）。归属口径与排查记录页一致 */
export interface AiUsageTotals {
  runs: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  tool_calls: number;
  duration_ms: number;
  /** 平均每次运行的 token 数。后端算好，前端不再除一遍 —— 两边各除一次迟早不一样 */
  avg_tokens: number;
  avg_duration_ms: number;
}

export interface AiUsageByModel {
  model: string;
  provider: string;
  runs: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

export interface AiUsageDaily {
  /** ``YYYY-MM-DD``（后端按 MySQL 时区切的天） */
  day: string;
  runs: number;
  total_tokens: number;
}

export interface AiUsageStats {
  /** 回看窗口（天）；后端会把入参夹到合法区间后再回传 */
  days: number;
  /** 窗口起点（秒级时间戳），文案里显示「起算时间」用 */
  since: number;
  total: AiUsageTotals;
  by_model: AiUsageByModel[];
  daily: AiUsageDaily[];
  /** 最近若干轮的分段耗时（毫秒）。老数据没有 metrics，只贡献端到端 */
  perf?: AiUsagePerf;
}

/**
 * 性能分栏：把「慢」拆成能动手的几段。
 *
 * 只有一个「平均耗时」时，看到 18s 也不知道该动模型、工具还是前端；分成
 * 首字 / 端到端 / 排队三段并给 p95，才看得出是长尾尖刺还是整体偏慢。
 */
export interface AiUsagePerf {
  /** 参与统计的会话数（后端最多取最近 500 轮） */
  samples: number;
  /** 发送 → 首个 token（不排队） */
  ttfb_p50: number;
  ttfb_p95: number;
  /** 发送 → done */
  e2e_p50: number;
  e2e_p95: number;
  /** 进闸门 → 真正开始 */
  queue_p50: number;
  queue_p95: number;
  llm_avg_ms: number;
  tool_avg_ms: number;
  steps_avg: number;
}

/** 助手可用状态：让页面区分「还没配模型」与「可以排查」 */
export interface AiStatus {
  enabled: boolean;
  ready: boolean;
  provider: string;
  provider_kind: string;
}

/**
 * 被准入条件排除的一台主机（`GET /api/ai/targets` 的 `excluded.items`）。
 *
 * 只包含当前用户**本来就能看到**的受管主机（后端已按可见范围过滤），因此
 * 可以点名到机器并给出修复入口，不构成新的资产泄露。
 */
export interface AiTargetExclusionItem {
  id: string;
  name: string;
  /** 原因码：not_vm / stopped / cloudinit / agent / unreachable */
  reason: string;
  node?: string;
  vmid?: number | null;
  conn_id?: string;
}

/**
 * 被准入条件排除的主机（`GET /api/ai/targets`）。
 *
 * `total` 与各原因计数用于一句话概括，`items` 用于点名到具体机器 + 原因 +
 * 修复入口。页面用它解释「为什么这里比受管主机少」，并让人能直接去修。
 */
export interface AiTargetExclusion {
  total: number;
  /** 没有关联虚拟机（容器 / 模板 / 手工主机） */
  not_vm?: number;
  /** 虚拟机未开机运行 */
  stopped?: number;
  /** cloud-init 配置不完整 */
  cloudinit?: number;
  /** Guest Agent 未响应 */
  agent?: number;
  /** PVE 不可达或权限不足 */
  unreachable?: number;
  /** 被排除主机的明细（后端按用户可见范围过滤后给出） */
  items?: AiTargetExclusionItem[];
}

/** 一轮目标扫描的自述：探了几台、花了多久、有几条 PVE 连接读不到 */
export interface AiScanStats {
  total?: number;
  probed?: number;
  pending?: number;
  /** 本轮探活失败（整条连接不可达）的 PVE 条数 */
  pve_down?: number;
  elapsed_ms?: number;
  /** 本轮实际使用的并发上限（来自后端配置，排障时用来确认改配置生效了） */
  concurrency?: number;
  cache_ttl?: number;
}

/** 可排查的目标主机清单 + 助手状态 + 被排除计数 */
export interface AiTargetsResponse {
  hosts: BaselineHost[];
  status: AiStatus;
  excluded?: AiTargetExclusion;
  /**
   * 还没探完的候选台数。候选多时后端先回列表（状态整批取、每台一轮往返），
   * 大于 0 时前端从 0.5 秒起退避轮询，列表于是「先出来、很快就补齐」。
   */
  pending_total?: number;
  /** 本轮扫描的统计（进度展示与排障用） */
  scan?: AiScanStats;
}

/* ---------------------------------------------------------------- 统一处置 */
/** 处置风险：reversible 可回滚 / 可反向操作；irreversible 会断网、关机等 */
export type RemediationRisk = 'reversible' | 'irreversible';

export type RemediationTargetKind = 'host' | 'vm' | 'local';

export interface RemediationAction {
  id: string;
  label: string;
  description: string;
  target_kind: RemediationTargetKind;
  risk: RemediationRisk;
  permission: string;
  params: string[];
}

/** 执行前预览（dry-run）：后端只读生成，不产生任何副作用 */
export interface RemediationPreview {
  action: string;
  label: string;
  risk: RemediationRisk;
  params: Record<string, unknown>;
  summary: string;
  steps: string[];
  note: string;
  current?: Record<string, unknown>;
}

export interface RemediationResult {
  action: string;
  risk: RemediationRisk;
  params: Record<string, unknown>;
  ok: boolean;
  detail: unknown;
}

export type AiSeverity = 'high' | 'medium' | 'low';

export interface AiFinding {
  severity: AiSeverity;
  title: string;
  phenomenon: string;
  evidence: string[];
  suggestion: string;
  /** 指回原始检查项，例如 baseline:ssh_root_login */
  source_ref: string[];
}

export interface AiResult {
  summary: string;
  findings: AiFinding[];
  data_gaps: string[];
  confidence: string;
}

/** 一次工具调用（L2）。落库的审计记录与此同构 */
export interface AiToolCall {
  step: number;
  tool: string;
  args: Record<string, unknown>;
  ok: boolean;
  output: string;
  elapsed_ms?: number | null;
}

export interface AiInspectResponse {
  ok: boolean;
  /** analyze = L1 只读解读；agent = L2 带工具调用 */
  mode?: 'analyze' | 'agent';
  host_id: string;
  host_name: string;
  address: string;
  generated_at: number;
  model: string;
  provider: string;
  provider_kind: string;
  result: AiResult;
  /** L2：实际用了几轮 */
  steps?: number;
  /** L2：这次排查调用了哪些工具 */
  tool_calls?: AiToolCall[];
  usage: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
  };
  timing: { collect_ms: number; total_ms: number };
}

/**
 * 排障预案（可插拔的提问模板）。
 *
 * `title` 既当按钮文案，也是对话里那条用户消息（后端落库的就是它）；
 * `prompt` 是真正发给模型的指令，只在服务端流转，前端拿不到也不需要。
 */
export interface AiPlaybook {
  key: string;
  /** chat（默认）| inspect（触发一次完整体检） */
  mode: string;
  title: string;
  hint: string;
}

/** 会话里的一条消息（与后端 ai_messages 同构） */
export interface AiChatMessage {
  id: string;
  conversation_id: string;
  seq: number;
  /** user | assistant | tool | context（context 是喂给模型的 [数据] 段，界面不展示） */
  role: string;
  content: string;
  /** assistant 的 tool_calls（JSON 字符串） */
  tool_calls?: string | null;
  tool_call_id?: string;
  tool_name?: string;
  /**
   * 这条工具调用**实际在主机上执行的那条命令**（内部工具读平台数据，不走命令行，
   * 所以为空）。回看历史会话时「AI 到底敲了什么」就靠它 —— 光有 tool_name 和
   * args 只说明「选了哪个工具、填了什么参数」。
   */
  command?: string;
  /** 工具调用是否成功；非工具消息为 null（「不适用」与「失败」是两回事） */
  ok?: number | null;
  created: number;
}

/** 一条对话线程（首轮体检产出报告，之后可追问） */
export interface AiConversation {
  id: string;
  username: string;
  host_id: string;
  host_name: string;
  provider: string;
  title: string;
  /** 首轮体检产出的 findings 报告（JSON 字符串）；还没体检过则为空 */
  report?: string | null;
  /** 会话级「允许上机执行」授权：刷新后据此恢复开关（1 / 0） */
  allow_exec?: number;
  /** 主机命令授权级别：read 只读 / write 允许提议写命令 */
  exec_access?: 'read' | 'write' | string;
  /** 这条会话跑过多少轮（列表接口附带，用于记录页） */
  runs?: number;
  created: number;
  updated: number;
}

/** 会话最近一次运行的元信息（报告卡上「值不值信」的参照） */
export interface AiChatSessionMeta {
  model: string;
  provider: string;
  status: string;
  steps: number;
  tool_calls: number;
  total_tokens: number;
  duration_ms: number;
  created: number;
  finished: number;
}

export interface AiConversationDetail {
  conversation: AiConversation;
  messages: AiChatMessage[];
  session: AiChatSessionMeta | null;
}

/**
 * 会话流的 SSE 事件。
 *
 * 与 {@link AiStreamEvent} 的区别：多了 ``assistant``（本轮回复文本）与
 * ``report``（首轮产出的报告）；``done`` 也不再携带整份结果（结果已经落库）。
 */
export type AiChatStreamEvent =
  | {
      type: 'stage';
      stage: string;
      /** 排队中：前面还有几轮（不含正在跑的） */
      ahead?: number;
      /** 排队中：粗估还要等多少秒 */
      eta_s?: number;
    }
  | { type: 'thinking'; step: number; max_steps: number }
  | {
      type: 'tool_start';
      tool: string;
      args: Record<string, unknown>;
      /**
       * 准备在主机上执行的那条命令；内部工具（读平台数据）不走命令行，为空串。
       * 由后端按工具模板 + 参数还原，展示的命令与实际执行的一致。
       */
      command?: string;
      step: number;
    }
  | {
      type: 'tool_done';
      tool: string;
      step: number;
      /** 实际执行的那条命令（执行层回传的精确形态）；没执行成时是按参数还原的意图 */
      command?: string;
      ok: boolean;
      preview: string;
      elapsed_ms?: number | null;
    }
  /**
   * 一次性敏感值（例如一键开启 root SSH 时生成的口令）。只走事件流，
   * 不落库、不进聊天记录；前端只在本轮页面里展示。
   */
  | {
      type: 'secret';
      tool: string;
      step: number;
      label: string;
      value: string;
      note?: string;
    }
  /** 提议执行写命令：本轮挂在这里，等用户点批准 / 拒绝 */
  | {
      type: 'approval';
      approval_id: string;
      command: string;
      purpose: string;
      timeout: number;
      /** ``vm_action`` 表示这是虚拟机内的写操作（带 diff），缺省是宿主机命令 */
      kind?: string;
      risk?: number;
      risk_label?: string;
      /** 变更预览：虚拟机内写文件的 unified diff */
      detail?: string;
    }
  /** 开始新一段流式文本（上一次的增量到此为止）；收尾时的 ``assistant`` 才是权威文本 */
  | { type: 'token_reset' }
  /** 回复文本的流式增量（打字机效果） */
  | { type: 'token'; text: string }
  /**
   * 报告模式（体检）生成进度：正文不推（半截 JSON 没法看），只报已生成字数。
   * 体检生成要几十秒，没有这个事件用户只能对着转圈猜是不是卡死了。
   */
  | { type: 'report_progress'; chars: number }
  /** 本轮回复文本（已落库） */
  | { type: 'assistant'; message_id: string; content: string }
  /** 首轮体检产出的报告 */
  | { type: 'report'; report: AiResult }
  | { type: 'done'; conversation_id: string; session_id: string }
  | { type: 'error'; message: string }
  | { type: 'aborted' };

/** SSE 事件（排查过程的实时推送） */
export type AiStreamEvent =
  | {
      type: 'stage';
      stage: string;
      /** 排队中：前面还有几轮（不含正在跑的） */
      ahead?: number;
      /** 排队中：粗估还要等多少秒 */
      eta_s?: number;
    }
  | { type: 'thinking'; step: number; max_steps: number }
  /** 提议执行写命令：排查在这条挂起，等用户点批准 / 拒绝 */
  | {
      type: 'approval';
      approval_id: string;
      command: string;
      purpose: string;
      /** 等待上限（秒），超时按拒绝处理 */
      timeout: number;
      /** ``vm_action`` 表示虚拟机内的写操作（带 diff），缺省是宿主机命令 */
      kind?: string;
      risk?: number;
      risk_label?: string;
      /** 变更预览：虚拟机内写文件的 unified diff */
      detail?: string;
    }
  | {
      type: 'tool_start';
      tool: string;
      args: Record<string, unknown>;
      /** 准备在主机上执行的命令（内部工具为空串），见 AiChatStreamEvent */
      command?: string;
      step: number;
    }
  | {
      type: 'tool_done';
      tool: string;
      step: number;
      /** 实际执行的那条命令，见 AiChatStreamEvent */
      command?: string;
      ok: boolean;
      preview: string;
      elapsed_ms?: number | null;
    }
  | { type: 'done'; result: AiInspectResponse; session_id: string }
  | { type: 'error'; message: string }
  /** 用户点了终止：排查停在当前这一步，属正常结束，不是失败 */
  | { type: 'aborted' };

/**
 * 维护模式（服务端设置，见后端 app/maintenance.py）。
 *
 * 开启后普通用户既登录不了、已登录的也会被 503 挡住；管理员完全不受影响。
 */
export interface MaintenanceState {
  enabled: boolean;
  /**
   * 管理员写的公告正文；空串表示用内置文案（前端按当前语言渲染，
   * 所以这里不回填默认值 —— 否则一保存就把某一种语言写死了）。
   */
  message: string;
}

/**
 * IP 访问白名单 / 黑名单状态（见后端 app/accesscontrol.py、/api/panel/allowlist）。
 *
 * 来源不在名单内的请求在面板最外层被拒：HTTP 直接 444 空响应并断开连接，
 * WebSocket 握手直接关闭（不返回任何内容）。本机回环始终放行。
 */
export interface AllowlistState {
  /** 当前是否已启用白名单 */
  enabled: boolean;
  /** 生效来源：`db`（管理界面） / `env`（PANEL_ALLOW_CIDRS / PANEL_DENY_CIDRS） / `none` */
  source: 'db' | 'env' | 'none';
  /** 当前生效的合法白名单条目（单 IP / CIDR / 起止 IP 段） */
  entries: string[];
  /** 当前生效配置里被忽略的非法白名单条目 */
  invalid: string[];
  /** 是否配置了来源黑名单 */
  deny_enabled: boolean;
  /** 当前生效的合法黑名单条目（优先于白名单，回环例外） */
  deny_entries: string[];
  /** 当前生效配置里被忽略的非法黑名单条目 */
  deny_invalid: string[];
  /** 管理界面是否保存过在线配置（false = 尚未覆盖配置文件） */
  has_db: boolean;
  /** 在线配置里的白名单总开关（仅在 has_db 时有意义） */
  db_enabled: boolean;
  /** 在线配置里的白名单条目（不区分生效与否，编辑用） */
  db_entries: string[];
  /** 在线配置里的黑名单条目 */
  db_deny_entries: string[];
  /** 配置文件 PANEL_ALLOW_CIDRS 里的合法条目 */
  env_entries: string[];
  /** 配置文件 PANEL_DENY_CIDRS 里的合法条目 */
  env_deny_entries: string[];
  /** 配置文件里是否有非法白名单条目 */
  env_invalid: boolean;
  /** 配置文件里是否有非法黑名单条目 */
  env_deny_invalid: boolean;
  /** 本次请求的来源 IP：保存前用来核对「别把自己锁在门外」 */
  current_ip: string;
  /** 条目数量上限 */
  max_entries: number;
  /** 最近被拒绝的来源（进程内记录，按最近一次被拒时间倒序） */
  recent_denied: RecentDeniedSource[];
}

/** 最近一次被面板拒绝访问的来源（用于排查误拦并一键加入白名单） */
export interface RecentDeniedSource {
  /** 来源 IP（已归一化） */
  ip: string;
  /** 首次被拒时间（Unix 秒） */
  first_at: number;
  /** 最近一次被拒时间（Unix 秒） */
  last_at: number;
  /** 累计被拒次数 */
  count: number;
  /** 最近一次被拒时的请求路径 */
  path: string;
  /** 请求协议：http / websocket */
  scope: string;
  /** 拒绝原因：deny = 命中黑名单，allow = 不在白名单 */
  reason: 'deny' | 'allow';
}

/** 保存白名单 / 黑名单的请求体；`reset_to_env=true` 表示删除在线配置、回落到配置文件 */
export interface AllowlistInput {
  enabled: boolean;
  entries: string[];
  deny_entries?: string[];
  reset_to_env?: boolean;
}

/* ---------------------------------------------------------------------------
   证书工作流（模板 / 导入 / 可视化编排）
   ------------------------------------------------------------------------- */

/** 节点在画布上的坐标；由后端在导入缺失时补一个不重叠的初始布局 */
export interface CertWorkflowPosition {
  x: number;
  y: number;
}

/**
 * 一个节点实例。
 *
 * `type` 对应后端 `NODE_SCHEMAS` 的键；`options` 的字段由节点类型契约动态决定，
 * 所以这里是 `Record<string, unknown>`，表单按 `/node-types` 的描述渲染。
 */
export interface CertWorkflowNode {
  id: string;
  type: string;
  title: string;
  options: Record<string, unknown>;
  /** 依赖的上游节点 id；为空表示这是起点 */
  needs: string[];
  position: CertWorkflowPosition;
}

/** 节点参数描述：前端据此渲染输入框、下拉与开关 */
export interface CertWorkflowFieldSpec {
  key: string;
  type: 'text' | 'number' | 'switch' | 'select' | 'stringlist' | 'multiselect';
  label_key: string;
  hint_key?: string;
  placeholder?: string;
  required?: boolean;
  min?: number;
  max?: number;
  choices?: Array<{ value: string; label_key: string }>;
  default?: unknown;
  show_if?: { key: string; in?: string[]; contains?: string };
  format?: string;
}

export interface CertWorkflowNodeSpec {
  type: string;
  label_key: string;
  desc_key: string;
  fields: CertWorkflowFieldSpec[];
}

/** 列表行。后端不返回节点正文，只给数量，列表接口因此很轻 */
export interface CertWorkflowSummary {
  id: string;
  name: string;
  description: string;
  version: number;
  /** template / blank / import / editor */
  origin: string;
  node_count: number;
  created_at: number;
  updated_at: number;
}

export interface CertWorkflow extends CertWorkflowSummary {
  nodes: CertWorkflowNode[];
}

export interface CertWorkflowTemplate {
  key: string;
  name_key: string;
  description_key: string;
  /** 后端按当前请求语言附带的展示文本 */
  name: string;
  description: string;
  nodes: CertWorkflowNode[];
}

/** 导入 / 校验的错误项。`path` 形如 `nodes[2].options.domain` */
export interface CertWorkflowIssue {
  message: string;
  path: string;
  line?: number;
}

export interface CertWorkflowValidation {
  valid: boolean;
  errors: CertWorkflowIssue[];
  warnings: CertWorkflowIssue[];
  definition?: {
    name: string;
    description: string;
    nodes: CertWorkflowNode[];
  } | null;
}

export interface CertWorkflowImportResult {
  ok: boolean;
  workflow?: CertWorkflow;
  errors: CertWorkflowIssue[];
  warnings: CertWorkflowIssue[];
  format: string;
  renamed_from?: string;
}

/* ---- 工作流运行实例：发起 / 审批 / 流转 ---- */

export type CertWorkflowRunStatus =
  | 'pending'
  | 'running'
  | 'succeeded'
  | 'rejected'
  | 'cancelled';

export type CertWorkflowStepStatus = 'pending' | 'running' | 'done' | 'skipped';

export type CertWorkflowRunAction = 'approve' | 'reject' | 'advance' | 'cancel';

export interface CertWorkflowRunStep {
  node_id: string;
  type: string;
  /** 节点自定义标题；为空时前端用节点类型的本地化名称兜底 */
  title: string;
  status: CertWorkflowStepStatus;
  note: string;
  started_at: number;
  finished_at: number;
}

export interface CertWorkflowRun {
  id: string;
  workflow_id: string;
  workflow_name: string;
  site_id: string;
  site_domain: string;
  /** 该流程执行时产生的证书流水运行 id（详情页可跳到运行日志） */
  cert_run_id?: string;
  title: string;
  status: CertWorkflowRunStatus;
  /** 当前步骤下标；-1 表示待审批，steps.length 表示已完成 */
  current_index: number;
  steps: CertWorkflowRunStep[];
  requester: string;
  approver: string;
  request_note: string;
  approval_note: string;
  created_at: number;
  updated_at: number;
  started_at: number;
  finished_at: number;
  /** 当前状态下允许的操作，由后端状态机给出 */
  actions: CertWorkflowRunAction[];
}

export interface CertWorkflowRunStats {
  pending: number;
  running: number;
  succeeded: number;
  rejected: number;
  cancelled: number;
  total: number;
  active: number;
}

export interface CertWorkflowRunList {
  items: CertWorkflowRun[];
  count: number;
  stats: CertWorkflowRunStats;
}

export interface CertWorkflowRunInput {
  workflow_id: string;
  site_id?: string;
  title?: string;
  note?: string;
}

/* ---------------------------------------------------------------------------
   多租户
   --------------------------------------------------------------------------- */

export type TenantStatus = 'active' | 'disabled';
export type TenantVisibility = 'isolated' | 'shared';

export interface TenantOut {
  id: string;
  name: string;
  description: string;
  status: TenantStatus;
  internal_visibility: TenantVisibility;
  /** 该租户下的账号数；列表接口一并返回，省掉逐行再查 */
  member_count: number;
  /** 该租户下的用户组数 */
  group_count: number;
  created: number;
  updated: number;
  created_by: string;
}

/**
 * 「我所在的租户」摘要（GET /auth/tenant）。
 *
 * 与 {@link TenantOut} 的区别是刻意不给管理面字段：普通账号没有 `tenant.view`，
 * 个人中心只需要边界本身的名称、状态与开通时间。
 */
export interface MyTenant {
  id: string;
  name: string;
  description: string;
  status: TenantStatus;
  /** 开通时间（Unix 秒）；0 = 旧库缺行，展示为「—」 */
  created: number;
  /** 最近更新时间（Unix 秒）；0 = 从未更新 */
  updated: number;
}

/** 租户级行为开关（白名单，见 app/tenantprefs） */
export interface TenantSettings {
  tenant_id: string;
  ai_enabled: boolean;
  notify_tenant_admins: boolean;
}

/** 用量看板的一个数量维度（与额度页同名同单位，见 app/tenantusage）。 */
export interface TenantUsageBucket {
  guests: number;
  vms: number;
  cts: number;
  cores: number;
  memory_mb: number;
  disk_gb: number;
  ip: number;
}

export interface TenantUsageUser {
  username: string;
  role: string;
  user_groups: string[];
  group_names: string[];
  usage: TenantUsageBucket;
  limits: QuotaLimits;
  remaining: Record<string, Record<string, number | null>>;
}

export interface TenantUsageGroup {
  id: string;
  name: string;
  member_count: number;
  usage: TenantUsageBucket;
}

/** 租户用量：总量 → 组 → 人三级（`group` 非空时 totals / users 已按组收窄）。 */
export interface TenantUsage {
  tenant: { id: string; name: string; status: string };
  group: string;
  totals: TenantUsageBucket;
  groups: TenantUsageGroup[];
  users: TenantUsageUser[];
  /** 非空 = 本轮 PVE 读数不全，用量会偏小，界面必须提示 */
  error: string;
  generated_at: number;
}

/** 周期报表订阅（P2-5，见 app/usage_reports） */
export interface UsageReport {
  id: string;
  tenant_id: string;
  group_id: string;
  period: 'weekly' | 'monthly';
  recipients: string[];
  enabled: boolean;
  last_sent: number;
  next_due: number;
  updated: number;
  updated_by: string;
}

/** 一条额度申请（P2-2） */
export interface QuotaRequestOut {
  id: string;
  username: string;
  tenant_id: string;
  /** 租户中文名；旧后端不返回时前端回落为 tenant_id */
  tenant_name?: string;
  /** 审批通过后会写入的目标值（增量申请为提交时的预览，审批后为实际结果） */
  quota: QuotaLimits;
  /** 申请方式；旧数据 / 旧后端不返回时按绝对值处理 */
  mode?: 'delta' | 'absolute';
  /** 增量模式：这次要增加的额度 */
  delta?: QuotaDelta | null;
  /** 增量模式：提交时的生效额度，用来画「当前 → 结果」 */
  base?: QuotaLimits | null;
  /** 增量模式：审批时按最新额度重算后的实际结果 */
  result?: QuotaLimits | null;
  reason: string;
  status: 'pending' | 'approved' | 'rejected';
  created: number;
  decided: number;
  decided_by: string;
  note: string;
}

/** 批量额度结果（逐用户） */
export interface BulkQuotaResult {
  applied: number;
  results: Array<{ username: string; ok: boolean; error?: string }>;
}

/**
 * 额度模板（P2-3）：保存下来的一份额度，批量下发时直接选它。
 *
 * `tenant_id` 为空串表示全局模板（只有超管能建）；租户成员看得到「全局 + 本租户」。
 * 模板只是输入副本，删除它不会回滚已下发的用户额度。
 */
export interface QuotaTemplateOut {
  id: string;
  name: string;
  tenant_id: string;
  description: string;
  quota: QuotaLimits;
  created: number;
  created_by: string;
  updated: number;
  updated_by: string;
}

export interface TenantQuotaReport {
  tenant: string;
  quota: QuotaLimits | null;
  configured: boolean;
  updated: number | null;
  updated_by: string;
  /** 租户额度是「用户/组没配时的兜底」，不是上限；界面文案据此写 */
  fallback: boolean;
}

/** 租户内的用户组：用于把归属 / 授权一次发给多个人 */
export interface UserGroupOut {
  id: string;
  tenant_id: string;
  name: string;
  description: string;
  member_count: number;
  created: number;
  created_by: string;
}

/** 组成员。``added`` 是加入时间（Unix 秒），可能是 0（历史数据） */
export interface UserGroupMember {
  username: string;
  tenant_id: string;
  added: number;
  added_by: string;
}

/**
 * 组额度（P2-1 继承链的中间层）。
 *
 * ``configured=false`` 表示这一层没配过、成员继续向下继承（角色默认 → 不限）；
 * ``quota=null`` 时**不是**「不限」，而是「这一层不生效」—— 与租户额度的语义一致。
 */
export interface GroupQuotaReport {
  group_id: string;
  tenant_id: string;
  quota: QuotaLimits | null;
  configured: boolean;
  updated: number | null;
  updated_by: string;
  /** 组额度是继承层而不是上限（界面文案用） */
  fallback: boolean;
}
