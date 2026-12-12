/* ==========================================================================
   pvecenter — 状态映射工具
   ========================================================================== */

import type { BadgeVariant, GuestOperationKind, TaskStatus, VmStatus } from '../api/types';
import type { MessageKey, TFunc } from '../i18n';

export interface StatusMeta {
  /** 显示文案（由调用点传入的 t 现算，见下方表结构说明） */
  label: string;
  /** 徽章变体 */
  variant: BadgeVariant;
  /** 圆点是否脉冲（运行中）*/
  pulse?: boolean;
  /** 悬停说明（耗时较长时的原因提示等） */
  title?: string;
}

/**
 * 状态表项：表里存**词条键**而不是文案。
 *
 * 这些函数在页面、卡片、表格里被调用几十次，而模块级常量拿不到当前语言 ——
 * 所以每个 `xxMeta()` 都收一个 `t`，由调用点传入。调用形态只多了最后一个参数，
 * 调用点 `.label` 的用法保持不变。
 */
interface StatusTableEntry {
  /** null = 直接用状态码本身（不翻译） */
  key: MessageKey | null;
  variant: BadgeVariant;
  pulse?: boolean;
}

/** 表里没有的状态（PVE 新加的、后端返回的怪值）原样显示状态码，不编造文案 */
function resolveStatus(
  table: Record<string, StatusTableEntry>,
  status: string | null | undefined,
  t: TFunc,
): StatusMeta {
  const entry = status ? table[status] : undefined;
  if (!entry) return { label: status ?? t('status.unknown'), variant: 'neutral' };
  return {
    label: entry.key ? t(entry.key) : (status ?? ''),
    variant: entry.variant,
    pulse: entry.pulse,
  };
}

/* ---------------------------------------------------------------------------
   VM 状态
   --------------------------------------------------------------------------- */

const VM_STATUS_KEYS: Record<string, StatusTableEntry> = {
  running: { key: 'status.vm.running', variant: 'success', pulse: true },
  stopped: { key: 'status.vm.stopped', variant: 'neutral' },
  paused: { key: 'status.vm.paused', variant: 'warning' },
  suspended: { key: 'status.vm.suspended', variant: 'warning' },
  /* 容器被 ``pct freeze`` 冻结：进程还在、内存还占着，但不接受调度。
     不登记的话这一档会原样显示 "frozen"，用户看不出它和 paused 的区别。 */
  frozen: { key: 'status.vm.frozen', variant: 'warning' },
  stopping: { key: 'status.vm.stopping', variant: 'warning', pulse: true },
  starting: { key: 'status.vm.starting', variant: 'info', pulse: true },
  unknown: { key: 'status.unknown', variant: 'neutral' },
};

export function vmStatusMeta(
  status: VmStatus | null | undefined,
  t: TFunc,
): StatusMeta {
  return resolveStatus(VM_STATUS_KEYS, status, t);
}

/** 是否处于过渡态（不可操作）*/
export function isTransient(status?: VmStatus | null): boolean {
  return status === 'stopping' || status === 'starting';
}

/** VM 是否正在运行 */
export function isRunning(status?: VmStatus | null): boolean {
  return status === 'running';
}

/** VM 是否已停止（可启动）*/
export function isStopped(status?: VmStatus | null): boolean {
  return status === 'stopped' || status === 'unknown';
}

/* ---------------------------------------------------------------------------
   面板发起的操作态（创建中 / 启动中 / 关机中 / 重启中）
   ---------------------------------------------------------------------------
   PVE 的 status 在启停过程中仍是 running（关机要等 QEMU 真正退出），reboot
   连 lock 都不挂 —— 只看 status 的话，用户点完操作看不到任何变化。操作态由
   后端在面板发起的写操作里登记（见 app/guest_ops.py），前端把它当主徽标。 */

/** 中间态展示阈值（秒）。与后端 app/guest_ops.py 的 TTL_SECONDS 保持一致。 */
export const OPERATION_TIMEOUT: Record<GuestOperationKind, number> = {
  creating: 10 * 60,
  rebooting: 5 * 60,
  starting: 90,
  shutting_down: 90,
  stopping: 90,
  // 重装要复制整块系统盘，比建机更慢
  reinstalling: 20 * 60,
  deleting: 3 * 60,
  suspending: 3 * 60,
  resuming: 3 * 60,
};

const OPERATION_KEYS: Record<
  GuestOperationKind,
  { key: MessageKey; slowKey: MessageKey; variant: BadgeVariant }
> = {
  creating: {
    key: 'status.op.creating',
    slowKey: 'status.op.creatingSlow',
    variant: 'info',
  },
  starting: {
    key: 'status.vm.starting',
    slowKey: 'status.op.startingSlow',
    variant: 'info',
  },
  /* 优雅关机与强制停止分开：前者是通知客户机自己停（可能被忽略、会超时），
     后者是直接掐掉 QEMU。都写成「正在停止」会让用户以为系统被强杀了。 */
  shutting_down: {
    key: 'status.op.shuttingDown',
    slowKey: 'status.op.shuttingDownSlow',
    variant: 'warning',
  },
  stopping: {
    key: 'status.op.stopping',
    slowKey: 'status.op.stoppingSlow',
    variant: 'warning',
  },
  rebooting: {
    key: 'status.op.rebooting',
    slowKey: 'status.op.rebootingSlow',
    variant: 'info',
  },
  reinstalling: {
    key: 'status.op.reinstalling',
    slowKey: 'status.op.reinstallingSlow',
    variant: 'warning',
  },
  deleting: {
    key: 'status.op.deleting',
    slowKey: 'status.op.deletingSlow',
    variant: 'warning',
  },
  suspending: {
    key: 'status.op.suspending',
    slowKey: 'status.op.suspendingSlow',
    variant: 'warning',
  },
  resuming: {
    key: 'status.op.resuming',
    slowKey: 'status.op.resumingSlow',
    variant: 'info',
  },
};

/**
 * 操作态 → 徽标。超过阈值后不再脉冲，改成警告色 + 「耗时较长」，并给出
 * 已等待分钟数 —— 中间态最怕的是「一直转圈，不知道是慢还是卡死」。
 */
export function operationMeta(
  kind: GuestOperationKind | null | undefined,
  startedAt: number | null | undefined,
  t: TFunc,
): StatusMeta {
  const entry = kind ? OPERATION_KEYS[kind] : undefined;
  if (!entry) {
    return { label: kind ? String(kind) : t('status.unknown'), variant: 'neutral' };
  }
  const limit = OPERATION_TIMEOUT[kind as GuestOperationKind] ?? 90;
  const started = Number(startedAt) || 0;
  const elapsed = started ? Math.max(0, Math.floor(Date.now() / 1000 - started)) : 0;
  if (started && elapsed >= limit) {
    return {
      label: t(entry.slowKey),
      variant: 'warning',
      title: t('status.op.slowHint', {
        minutes: Math.max(1, Math.round(elapsed / 60)),
      }),
    };
  }
  return { label: t(entry.key), variant: entry.variant, pulse: true };
}

/** 是否处于面板登记的操作中（创建 / 启停 / 重启 / 重装 / 删除 / 挂起恢复）
 *  —— 动作按钮据此置灰 */
export function isOperationBusy(op?: GuestOperationKind | null): boolean {
  return Boolean(op);
}

/* ---------------------------------------------------------------------------
   QMP 运行态：机器在 PVE 眼里还在 running，但客户机已经停住了
   ---------------------------------------------------------------------------
   io-error（I/O 失败被 QEMU 挂起）、guest-panicked（客户机内核 panic）这些
   状态不会体现在 ``status`` 上，也不挂 lock —— 只看 status 的话，一台已经
   不干活的机器在列表里和正常机器长得一模一样。 */

const QMP_KEYS: Record<string, MessageKey> = {
  'io-error': 'status.qmp.ioError',
  'guest-panicked': 'status.qmp.guestPanicked',
  'internal-error': 'status.qmp.internalError',
  watchdog: 'status.qmp.watchdog',
  shutdown: 'status.qmp.shutdown',
};

/** 异常 QMP 态 → 徽标；不是异常态（或没有值）返回 ``null``，调用方不渲染。 */
export function qmpAbnormalMeta(
  state: string | null | undefined,
  t: TFunc,
): StatusMeta | null {
  const text = String(state ?? '').trim().toLowerCase();
  if (!text) return null;
  const key = QMP_KEYS[text];
  return {
    label: key ? t(key) : text,
    variant: 'danger',
    title: t('status.qmp.hint'),
  };
}

/* ---------------------------------------------------------------------------
   客户机操作锁（PVE 的 ``lock``）
   ---------------------------------------------------------------------------
   PVE 在任务进行中会往客户机配置写 ``lock``（备份 / 迁移 / 关机 / 克隆…），
   而 ``status`` 往往还是 ``running``（关机要等 QEMU 真正退出才变 stopped）。
   只渲染 status 的话，用户点了关机后 60 秒内界面上什么都没变 —— 锁是这段
   空窗期里唯一准确、实时的信号。 */

const LOCK_KEYS: Record<string, MessageKey> = {
  backup: 'status.lock.backup',
  clone: 'status.lock.clone',
  create: 'status.lock.create',
  migrate: 'status.lock.migrate',
  mounted: 'status.lock.mounted',
  restore: 'status.lock.restore',
  rollback: 'status.lock.rollback',
  shutdown: 'status.lock.shutdown',
  snapshot: 'status.lock.snapshot',
  'snapshot-delete': 'status.lock.snapshotDelete',
  suspend: 'status.lock.suspend',
  suspended: 'status.lock.suspend',
  template: 'status.lock.template',
  'disk-resize': 'status.lock.diskResize',
  'move-disk': 'status.lock.moveDisk',
};

/**
 * 操作锁的展示文案；空锁返回 ``null``（调用方据此决定要不要渲染徽章）。
 *
 * 认不出来的锁值原样返回（小写化后），不编造文案 —— PVE 新加的锁类型至少
 * 还能让用户知道「有别的事在跑」，而不是显示成正常的运行中。
 */
export function lockLabel(
  lock: string | null | undefined,
  t: TFunc,
): string | null {
  const text = String(lock ?? '').trim().toLowerCase();
  if (!text) return null;
  const key = LOCK_KEYS[text];
  return key ? t(key) : text;
}

/* ---------------------------------------------------------------------------
   节点状态
   --------------------------------------------------------------------------- */

const NODE_STATUS_KEYS: Record<string, StatusTableEntry> = {
  online: { key: 'status.node.online', variant: 'success', pulse: true },
  offline: { key: 'status.node.offline', variant: 'danger' },
  unknown: { key: 'status.unknown', variant: 'neutral' },
};

export function nodeStatusMeta(
  status: string | null | undefined,
  t: TFunc,
): StatusMeta {
  return resolveStatus(NODE_STATUS_KEYS, status, t);
}

/* ---------------------------------------------------------------------------
   任务状态
   --------------------------------------------------------------------------- */

const TASK_STATUS_KEYS: Record<string, StatusTableEntry> = {
  running: { key: 'status.task.running', variant: 'info', pulse: true },
  stopped: { key: 'status.task.stopped', variant: 'neutral' },
  unknown: { key: 'status.unknown', variant: 'neutral' },
};

export function taskStatusMeta(
  status: TaskStatus | null | undefined,
  exitstatus: string | null | undefined,
  t: TFunc,
): StatusMeta {
  // 已结束的任务，用 exitstatus 判断成功/失败
  if (status === 'stopped') {
    if (!exitstatus) return { label: t('status.task.stopped'), variant: 'neutral' };
    return taskExitMeta(exitstatus, t);
  }
  /* PVE 的任务列表接口（/nodes/{node}/tasks）没有单独的 exitstatus，终态退出码
     直接放在 status 里（``OK`` / ``WARNINGS: n`` / 错误文本）。这里不兜住的话，
     状态列会原样显示 ``OK``，而 KPI 与筛选又把它当 unknown。 */
  if (status && status !== 'running' && status !== 'unknown') {
    return taskExitMeta(status, t);
  }
  return resolveStatus(TASK_STATUS_KEYS, status, t);
}

/**
 * exitstatus 的展示映射。
 *
 * ``WARNINGS: n`` 是「任务完成但有警告」，不是失败 —— 例如批量创建 LXC 时
 * PVE 返回 ``WARNINGS: 1``，容器已经建好并在运行，页面必须显示为警告而不是失败。
 */
export function taskExitMeta(exitstatus: string, t: TFunc): StatusMeta {
  const outcome = classifyTaskExit('stopped', exitstatus);
  if (outcome === 'warning') {
    return { label: t('status.exit.warnings'), variant: 'warning' };
  }
  if (outcome === 'failed') {
    return { label: t('status.exit.failed'), variant: 'danger' };
  }
  return { label: t('status.exit.ok'), variant: 'success' };
}

/**
 * 任务是否算「成功结束」。
 *
 * ``WARNINGS`` 也属于成功结束（只是有告警），否则任务列表的「成功」筛选与
 * 「失败」筛选会同时把它排除，出现一个既不算成功也不算失败的第三态。
 */
export function isTaskSuccess(task: {
  status?: TaskStatus;
  exitstatus?: string;
}): boolean {
  const outcome = classifyTaskExit(task.status, task.exitstatus);
  return outcome === 'ok' || outcome === 'warning';
}

export function isTaskRunning(status?: TaskStatus | null): boolean {
  return status === 'running';
}

/* ---------------------------------------------------------------------------
   存储状态
   --------------------------------------------------------------------------- */

export function storageStatusMeta(
  active: boolean | null | undefined,
  t: TFunc,
): StatusMeta {
  if (active === undefined || active === null) {
    return { label: t('status.unknown'), variant: 'neutral' };
  }
  return active
    ? { label: t('status.storage.active'), variant: 'success' }
    : { label: t('status.storage.inactive'), variant: 'danger' };
}

/* ---------------------------------------------------------------------------
   审计结果
   --------------------------------------------------------------------------- */

const AUDIT_RESULT_KEYS: Record<string, StatusTableEntry> = {
  success: { key: 'status.audit.success', variant: 'success' },
  ok: { key: 'status.audit.success', variant: 'success' },
  failure: { key: 'status.audit.failed', variant: 'danger' },
  failed: { key: 'status.audit.failed', variant: 'danger' },
  error: { key: 'status.audit.error', variant: 'danger' },
  denied: { key: 'status.audit.denied', variant: 'warning' },
};

export function auditResultMeta(
  result: string | null | undefined,
  t: TFunc,
): StatusMeta {
  if (!result) return { label: t('status.unknown'), variant: 'neutral' };
  // 后端偶尔返回大写，查表用小写，显示仍用原值
  const entry = AUDIT_RESULT_KEYS[result.toLowerCase()];
  if (!entry) return { label: result, variant: 'neutral' };
  return { label: entry.key ? t(entry.key) : result, variant: entry.variant };
}

/* ---------------------------------------------------------------------------
   面板用户状态
   --------------------------------------------------------------------------- */

export function userEnabledMeta(
  enabled: boolean | null | undefined,
  t: TFunc,
): StatusMeta {
  if (enabled === undefined || enabled === null) {
    return { label: t('status.unknown'), variant: 'neutral' };
  }
  return enabled
    ? { label: t('status.user.enabled'), variant: 'success' }
    : { label: t('status.user.disabled'), variant: 'danger' };
}

/* 账号审批状态：自助注册的账号要先过这一关才能登录 */
const USER_STATUS_KEYS: Record<string, StatusTableEntry> = {
  active: { key: 'status.user.active', variant: 'success' },
  pending: { key: 'status.user.pending', variant: 'warning', pulse: true },
  rejected: { key: 'status.user.rejected', variant: 'danger' },
};

export function userStatusMeta(
  status: string | null | undefined,
  t: TFunc,
): StatusMeta {
  // 老接口不返回 status，按「正常」处理，避免无端冒出一个待审批标记
  return resolveStatus(USER_STATUS_KEYS, status ?? 'active', t);
}

/** 是否属于「还没通过审批」的账号（列表里需要高亮提示） */
export function isPendingApproval(status?: string | null): boolean {
  return status === 'pending';
}

/* ---------------------------------------------------------------------------
   角色
   --------------------------------------------------------------------------- */

const ROLE_KEYS: Record<string, StatusTableEntry> = {
  admin: { key: 'status.role.admin', variant: 'accent' },
  // 与后端 BUILTIN_ROLE_NAMES 保持一致（后端就叫「普通用户」），
  // 否则同一个角色在徽标里叫一个名、在别处叫另一个名。
  operator: { key: 'status.role.operator', variant: 'info' },
  viewer: { key: 'status.role.viewer', variant: 'neutral' },
  // 租户管理员是内置角色，但不在 PanelRole 的三个里；不登记就会把 id 直接亮出来
  tenant_admin: { key: 'status.role.tenant_admin', variant: 'info' },
  // 区域管理员同理：后端 BUILTIN_ROLE_NAMES 里就有它，前端漏登记会让角色列
  // 显示 region_admin 这个内部 id，看起来像自定义角色
  region_admin: { key: 'status.role.region_admin', variant: 'info' },
};

export function roleMeta(role: string | null | undefined, t: TFunc): StatusMeta {
  // 自定义角色名原样显示（它是用户自己起的名字，不该被翻译）
  return resolveStatus(ROLE_KEYS, role, t);
}

/* ---------------------------------------------------------------------------
   网卡类型
   --------------------------------------------------------------------------- */

const NET_TYPE_KEYS: Record<string, MessageKey> = {
  bridge: 'status.net.bridge',
  OVSBridge: 'status.net.ovsBridge',
  bond: 'status.net.bond',
  OVSBond: 'status.net.ovsBond',
  eth: 'status.net.eth',
  vlan: 'status.net.vlan',
  alias: 'status.net.alias',
  OVSPort: 'status.net.ovsPort',
  OVSIntPort: 'status.net.ovsIntPort',
  unknown: 'status.unknown',
};

export function netTypeLabel(type: string | null | undefined, t: TFunc): string {
  if (!type) return t('status.unknown');
  const key = NET_TYPE_KEYS[type];
  return key ? t(key) : type;
}

/** 桥接类网卡（可作为 VM 网桥使用）*/
export function isBridgeType(type?: string | null): boolean {
  return type === 'bridge' || type === 'OVSBridge';
}

/** 物理网卡（可作为桥接端口）*/
export function isPhysicalType(type?: string | null): boolean {
  return type === 'eth' || type === 'bond' || type === 'OVSPort';
}

/* ---------------------------------------------------------------------------
   内容类型（存储）
   --------------------------------------------------------------------------- */

const CONTENT_KEYS: Record<string, MessageKey> = {
  images: 'status.content.images',
  rootdir: 'status.content.rootdir',
  iso: 'status.content.iso',
  import: 'status.content.import',
  backup: 'status.content.backup',
  vztmpl: 'status.content.vztmpl',
  snippets: 'status.content.snippets',
  vm: 'status.content.images',
};

export function contentLabel(
  content: string | null | undefined,
  t: TFunc,
): string {
  if (!content) return '—';
  const items = content.split(/[,;]/).map((c) => c.trim()).filter(Boolean);
  return items.map((c) => (CONTENT_KEYS[c] ? t(CONTENT_KEYS[c]) : c)).join(' / ');
}

/* ---------------------------------------------------------------------------
   容器系统模板文件名
   --------------------------------------------------------------------------- */

/**
 * 容器模板的文件名 → 显示名。
 *
 * PVE 的 vztmpl 名字就是文件名（`debian-12-standard_12.7-1_amd64.tar.zst`），
 * 原样铺进列表一行放不下，而扩展名与架构后缀对「选哪套系统」没有信息量；
 * 去掉后留下的是发行版 + 版本 + 变体，正好是比较模板时要看的部分。
 *
 * 只做展示：`volid` 才是提交给后端的标识，不能拿这个结果去建容器。
 */
export function ctTemplateName(name: string | null | undefined): string {
  return String(name ?? '')
    .replace(/\.(?:tar\.(?:gz|xz|zst)|tgz)$/i, '')
    .replace(/_(?:amd64|arm64|i386|armhf)$/i, '');
}

/* ---------------------------------------------------------------------------
   OS 类型
   --------------------------------------------------------------------------- */

/* 下面这些选项组的 label 要随语言变，所以做成接收 t 的工厂函数：
   模块级常量拿不到当前语言，得由调用点把 t 传进来。 */
export function ostypeOptions(t: TFunc) {
  return [
    { label: t('opt.osL26'), value: 'l26' },
    { label: t('opt.osL24'), value: 'l24' },
    { label: t('opt.osWin11'), value: 'win11' },
    { label: t('opt.osWin10'), value: 'win10' },
    { label: t('opt.osWin8'), value: 'win8' },
    { label: t('opt.osWin7'), value: 'win7' },
    { label: t('opt.osOther'), value: 'other' },
  ];
}

const OSTYPE_KEYS: Record<string, MessageKey> = {
  l26: 'status.ostype.l26',
  l24: 'status.ostype.l24',
  win11: 'status.ostype.win11',
  win10: 'status.ostype.win10',
  win8: 'status.ostype.win8',
  win7: 'status.ostype.win7',
  other: 'status.ostype.other',
  w2k8: 'status.ostype.w2k8',
  wxp: 'status.ostype.wxp',
  solaris: 'status.ostype.solaris',
};

export function ostypeLabel(
  ostype: string | null | undefined,
  t: TFunc,
): string {
  if (!ostype) return '—';
  const key = OSTYPE_KEYS[ostype];
  return key ? t(key) : ostype;
}

/** PVE 的 Windows 系 ostype（与后端 vmconfig.VALID_OSTYPES 中的那批对齐） */
const WINDOWS_OSTYPES = new Set([
  'wxp',
  'w2k',
  'w2k3',
  'w2k8',
  'wvista',
  'win7',
  'win8',
  'win10',
  'win11',
]);

/**
 * 是不是 Windows 系客户机。
 *
 * 不只是显示问题：**官方 cloud-init 装不到 Windows 原生系统上**，Windows 上跑
 * 初始化的是 Cloudbase-Init。文案、默认开关、能不能下发静态 IP 都要按它分流，
 * 所以判断只留这一处（别在各页面里写 `ostype.startsWith('win')` —— `wxp`/`w2k8`
 * 这些老系统就漏了）。
 */
export function isWindowsOstype(ostype?: string | null): boolean {
  return WINDOWS_OSTYPES.has(String(ostype ?? '').trim().toLowerCase());
}

/** 客户机初始化工具的正式名字：Windows 是 Cloudbase-Init，其余是 Cloud-Init */
export function initAgentName(ostype?: string | null): string {
  return isWindowsOstype(ostype) ? 'Cloudbase-Init' : 'Cloud-Init';
}

/* ---------------------------------------------------------------------------
   磁盘总线 / 网卡型号常量（向导用）
   --------------------------------------------------------------------------- */

export const DISK_INTERFACE_OPTIONS = [
  { label: 'SCSI (virtio-scsi)', value: 'scsi' },
  { label: 'VirtIO Block', value: 'virtio' },
  { label: 'SATA', value: 'sata' },
  { label: 'IDE', value: 'ide' },
] as const;

export const DISK_FORMAT_OPTIONS = [
  { label: 'raw', value: 'raw' },
  { label: 'qcow2', value: 'qcow2' },
  { label: 'vmdk', value: 'vmdk' },
] as const;

export const SCSIHW_OPTIONS = [
  { label: 'VirtIO SCSI single', value: 'virtio-scsi-single' },
  { label: 'VirtIO SCSI', value: 'virtio-scsi-pci' },
  { label: 'LSI 53C895A', value: 'lsi' },
  { label: 'LSI 53C810', value: 'lsi53c810' },
  { label: 'MegaRAID SAS', value: 'megasas' },
  { label: 'VMware PVSCSI', value: 'pvscsi' },
] as const;

export function netModelOptions(t: TFunc) {
  return [
    { label: t('opt.netVirtio'), value: 'virtio' },
    { label: 'Intel E1000', value: 'e1000' },
    { label: 'VMware vmxnet3', value: 'vmxnet3' },
    { label: 'Realtek RTL8139', value: 'rtl8139' },
  ];
}

export function biosOptions(t: TFunc) {
  return [
    { label: t('opt.biosSeabios'), value: 'seabios' },
    { label: t('opt.biosOvmf'), value: 'ovmf' },
  ];
}

/* 机型：默认机型**不写进 PVE 配置** —— PVE 8 的 API 认 pc、PVE 9 只认 i440fx，
   写死哪个都会在另一个版本上被驳回（表现为机器建不出来）。这一项的值取空串 =
   交给 PVE 用它自己的默认机型（就是 i440fx）。 */
export function machineOptions(t: TFunc) {
  return [
    { label: t('opt.machineDefault'), value: '' },
    { label: t('opt.machineQ35'), value: 'q35' },
  ];
}

/* 高级硬件：NUMA 绑定与 EFI/TPM（Windows 11 必需）。仅在有 hostnodes 时生效。 */
export function numaPolicyOptions(t: TFunc) {
  return [
    { label: t('opt.numaBind'), value: 'bind' },
    { label: t('opt.numaInterleave'), value: 'interleave' },
    { label: t('opt.numaPreferred'), value: 'preferred' },
  ];
}

export function efiTypeOptions(t: TFunc) {
  return [
    { label: t('opt.efi4m'), value: '4m' },
    { label: t('opt.efi2m'), value: '2m' },
  ];
}

export function tpmVersionOptions(t: TFunc) {
  return [
    { label: t('opt.tpm2'), value: 'v2.0' },
    { label: t('opt.tpm12'), value: 'v1.2' },
  ];
}

export function cpuTypeOptions(t: TFunc) {
  return [
    { label: t('opt.cpuHost'), value: 'host' },
    { label: t('opt.cpuKvm64'), value: 'kvm64' },
    { label: 'x86-64-v2-AES', value: 'x86-64-v2-AES' },
    { label: 'x86-64-v3', value: 'x86-64-v3' },
    { label: 'Nehalem', value: 'Nehalem' },
    { label: 'Westmere', value: 'Westmere' },
    { label: 'SandyBridge', value: 'SandyBridge' },
    { label: 'Haswell', value: 'Haswell' },
    { label: 'Skylake-Client', value: 'Skylake-Client' },
    { label: 'EPYC', value: 'EPYC' },
  ];
}

export function backupModeOptions(t: TFunc) {
  return [
    { label: t('opt.backupSnapshot'), value: 'snapshot' },
    { label: t('opt.backupSuspend'), value: 'suspend' },
    { label: t('opt.backupStop'), value: 'stop' },
  ];
}

export function compressOptions(t: TFunc) {
  return [
    { label: t('opt.compressZstd'), value: 'zstd' },
    { label: 'LZO', value: 'lzo' },
    { label: 'GZIP', value: 'gzip' },
    { label: t('opt.compressNone'), value: '0' },
  ];
}

/**
 * 任务失败原因 → 可操作建议。
 *
 * PVE 的 exitstatus 是给管理员看的英文串（``vzdump ... failed: no space left``），
 * 用户拿到它并不知道下一步做什么。这里只认几类「高频且用户自己能解决」的成因，
 * 认不出来就返回 null（不编造），原串照旧展示。
 */
const FAILURE_HINTS: Array<{ re: RegExp; key: MessageKey }> = [
  /* 恢复一台**开机中**的机器：PVE 先拷盘再拒绝，留下半成品。这条要排在
     「锁」之前 —— 两者都会出现 "is running"，但用户要做的事完全不同。 */
  {
    re: /\b(?:vm|ct|container|lxc|guest)\b[^\n]*\bis running\b/i,
    key: 'task.hintGuestRunning',
  },
  { re: /no space|disk full|enospc|out of space/i, key: 'task.hintNoSpace' },
  { re: /permission denied|no permission|not allowed|403/i, key: 'task.hintPermission' },
  { re: /can'?t lock|is locked|lock file|already running/i, key: 'task.hintLocked' },
  { re: /timed? ?out|timeout/i, key: 'task.hintTimeout' },
  { re: /not exist|not found|no such|does not exist|404/i, key: 'task.hintMissing' },
];

/**
 * PVE 任务终态的「结果分类」。
 *
 * 关键点：**``exitstatus`` 不是只有 ``OK`` 与错误两种**。PVE 在任务完成但伴随
 * 警告时会返回 ``WARNINGS: 1``（LXC 创建尤其常见），此时机器已经建好并可能在
 * 运行；把它按失败处理，就会出现「页面说失败、实际容器在跑」的错位。反过来，
 * 只有 ``stopped`` 而没有 ``exitstatus`` 也不能算失败（老版本 / 任务被中断时
 * 都可能没有）。
 *
 * ``unknown`` 表示「没拿到可判定的终态」，调用方应展示「待确认」，而不是失败。
 */
export type TaskOutcome = 'running' | 'ok' | 'warning' | 'failed' | 'unknown';

/** 把一段退出状态文本归类为终态结果（``OK`` / ``WARNINGS: n`` / 其它错误）。 */
function classifyExitText(exit: string): TaskOutcome {
  if (/^OK\b/i.test(exit)) return 'ok';
  /* PVE 的写法是 ``WARNINGS: <n>``；个别版本会在前面加 ``TASK``。 */
  if (/^(?:TASK\s+)?WARNINGS?\b/i.test(exit)) return 'warning';
  return 'failed';
}

export function classifyTaskExit(
  status?: TaskStatus | null,
  exitstatus?: string | null,
): TaskOutcome {
  const exit = (exitstatus ?? '').trim();
  if (exit) return classifyExitText(exit);

  const state = (status ?? '').trim();
  if (!state) return 'unknown';
  if (state === 'running') return 'running';
  if (state === 'stopped') return 'ok';
  if (state === 'unknown') return 'unknown';
  /* PVE 的任务列表接口把终态退出码放在 status 里（``OK`` / ``WARNINGS: n`` /
     错误文本），没有单独的 exitstatus。不在这里兜住的话，KPI 与「成功 / 失败」
     筛选会把所有已结束任务都算成 unknown。 */
  return classifyExitText(state);
}

export function taskFailureHint(exit: string | undefined, t: TFunc): string | null {
  const text = (exit ?? '').trim();
  if (!text) return null;
  for (const item of FAILURE_HINTS) {
    if (item.re.test(text)) return t(item.key);
  }
  /* 备份/恢复类失败一定有日志，指个方向比让用户干瞪眼强 */
  if (/vzdump|backup|restore|qemu-server|pct/i.test(text)) {
    return t('task.hintCheckLog');
  }
  return null;
}

export function timeframeOptions(t: TFunc) {
  return [
    { label: t('opt.tfHour'), value: 'hour' },
    { label: t('opt.tfDay'), value: 'day' },
    { label: t('opt.tfWeek'), value: 'week' },
    { label: t('opt.tfMonth'), value: 'month' },
  ];
}
