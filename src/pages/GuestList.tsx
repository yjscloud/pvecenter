/* ==========================================================================
   pvecenter — 虚拟机 / 容器列表（同一套实现，按 kind 成页）
   ==========================================================================

「虚拟机」页与「容器」页共用这份实现。两边除了「列的是什么」以外，表格列、
批量操作、克隆 / 迁移 / 快照 / 删除 / 指派对话框的形状完全一致，强行拆成两份
1700 行的文件只会让改一处漏一处。

差异全部收在下面两处：
  * `KIND_META` —— 文案、量词、标题图标、创建按钮、空列表引导；
  * `kind === 'lxc'` 分支 —— 容器没有的能力（链接克隆、快照内存状态）。

数据来源也随 kind 分开：容器走 `GET /lxc`（只返回容器），虚拟机走
`GET /vms?type=qemu`。两条链路各自的缓存键独立，互不串数据。
*/

import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router';
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query';
import { useT, type MessageKey } from '../i18n';
import {
  configApi,
  connectionsApi,
  exportSelectedVms,
  exportUrl,
  lxcApi,
  nodesApi,
  quotaApi,
  sshFleetApi,
  templatesApi,
  vmMetaApi,
  vmMetaEntryOf,
  vmsApi,
} from '../api/endpoints';
import { guestPath, guestPower, guestsApi, guestTypeOf } from '../api/guests';
import { BulkResultNotice, bulkActionKey } from '../components/BulkResultNotice';
import { CreateResultNotice } from '../components/CreateResultNotice';
import {
  readCreateResult,
  type CreateResultPayload,
} from '../utils/createResult';
import { isValidGuestName, suggestGuestName } from '../utils/guestName';
import { SpecChangeDialog } from '../components/SpecChangeDialog';
import { SpecDiffPanel, BulkTile } from '../components/SpecDiff';
import type { BulkChip, BulkTally } from '../components/SpecDiff';
import { SpecPicker } from '../components/SpecPicker';
import {
  BulkSnapshotRestoreDialog,
  type RestoreCandidate,
} from '../components/BulkSnapshotRestoreDialog';
import { errorMessage } from '../api/client';
import { PageShell } from '../components/Layout';
import { Badge } from '../components/ui/Badge';
import { Button, IconButton } from '../components/ui/Button';
import {
  Checkbox,
  Input,
  RadioGroup,
  Select,
  Switch,
} from '../components/ui/Input';
import { Table, type Column, type SortState } from '../components/ui/Table';
import { useColumnSettings } from '../components/ui/ColumnSettings';
import { PagerBar } from '../hooks/usePaged';
import { InlineMeter } from '../components/ui/ProgressBar';
import { Notice } from '../components/ui/EmptyState';
import { QuotaChip } from '../components/QuotaChip';
import { PveQueryError } from '../components/SetupRequired';
import { usePveReady } from '../hooks/usePveStatus';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { panelPageSize } from '../utils/panelSettings';
import { guestLiveKey, useMetricsStream } from '../hooks/useMetricsStream';
import { ConfirmDialog, useConfirm } from '../components/ui/ConfirmDialog';
import { UserSelect } from '../components/ui/UserSelect';
import { OwnerAssignDialog } from '../components/OwnerAssignDialog';
import { useAiAssistantEntry } from '../components/AskAiButton';
import { useSnapshotQuota } from '../hooks/useSnapshotQuota';
import { useNodeStorages } from '../hooks/useNodeStorages';
import { useGuestPins } from '../hooks/useGuestPins';
/* VMware 互操作：OVF/OVA 导入与镜像导出（只有虚拟机有这两件事，容器不参与） */
import { VmImportWizard } from '../components/VmImportWizard';
import { VmExportDialog } from '../components/VmExportDialog';
/* 重装系统：用 Cloud-Init 模板重建系统盘（机器身份不变），只有虚拟机有 */
import {
  VmReinstallWizard,
  reinstallTargetOf,
  type VmReinstallTarget,
} from '../components/VmReinstallWizard';
import { ResetGuestPasswordDialog } from '../components/ResetGuestPasswordDialog';
import { OsLogo } from '../components/OsLogo';
import {
  allFamilies,
  familyByKey,
  osFamilyLabel,
  templateFamily,
} from '../utils/osFamily';
import {
  IconBox,
  IconVm,
  IconRefresh,
  IconSearch,
  IconPlay,
  IconPower,
  IconPause,
  IconStop,
  IconRestart,
  IconConsole,
  IconTrash,
  IconCopy,
  IconTemplate,
  IconSnapshot,
  IconLayers,
  IconDisk,
  IconUser,
  IconMore,
  IconPlus,
  IconDownload,
  IconEdit,
  IconCpu,
  IconMemory,
  IconKey,
  IconUpload,
  IconSparkle,
  IconStar,
  IconPin,
} from '../components/Icons';
import {
  formatBytes,
  formatDateTime,
  formatUptimeShort,
  toPercent,
} from '../utils/format';
import {
  isOperationBusy,
  isRunning,
  isStopped,
  isTransient,
  lockLabel,
  operationMeta,
  qmpAbnormalMeta,
  vmStatusMeta,
} from '../utils/status';
import {
  bulkPowerConfirmOptions,
  isDestructivePower,
  powerConfirmOptions,
  type DestructivePower,
} from '../utils/powerConfirm';
import { migrationTargetNodes } from '../utils/clusterNodes';
import { useTaskRunner } from '../hooks/useTaskRunner';
import { useToast } from '../hooks/useToast';
import { useAuth } from '../hooks/useAuth';
import type {
  BulkAction,
  BulkParams,
  BulkResponse,
  GuestListQuery,
  GuestOperation,
  VmSummary,
} from '../api/types';
import {
  SourceTemplatePicker,
  type SourceTemplateOption,
} from '../components/SourceTemplatePicker';
import { Modal } from '../components/ui/Modal';

/* 列表的状态筛选：模板不再是「状态」——模板有独立的「模板」页，
   列表这里只区分运行中 / 已关机。 */
type StatusFilter = 'all' | 'running' | 'stopped';

/* 「选择全部匹配」拉清单时的每页上限：与后端 MAX_PAGE_SIZE 一致，
   取满一页能把往返次数压到最少。 */
const MATCHING_PAGE_SIZE = 500;
/* 后端 /vms/bulk 单批最多 200 个目标（见 schemas.BulkRequest），
   更大的范围必须分段执行，否则整批会被 422 拒掉。 */
const BULK_CHUNK_SIZE = 200;
/* 后端 /export/vms/selected 单次最多 10000 个 ref（见 MAX_SELECTED_REFS）。
   导出的 CSV 是一次性附件、没法分段下载，超限只能请用户缩小选择范围。 */
const EXPORT_SELECTED_MAX = 10_000;

/* 稳定的空数组：`operationsQuery.data?.items ?? []` 每次渲染都会生成新引用，
   让下面的 guestRows memo 每帧重算整页。容器页与没有操作时都复用它。 */
const NO_OPERATIONS: GuestOperation[] = [];

/* 「创建中」占位行在操作态撤掉之后还要留多久（毫秒）。
 *
 * 为什么需要这段保留期：后端判「创建做完」用的是 ``status/current``（实时，
 * 见 app/guest_ops._guest_settled），而列表数据来自 ``/cluster/resources``，
 * 它有十几秒的缓存延迟。两者之间就有一段空窗 —— 操作态已经撤了、列表里还
 * 没这台机器，于是占位行先消失、真实行还没到，整行凭空闪没；列表的轮询间隔
 * 可能是 30 秒甚至被用户关掉，用户就只能手动刷新（这正是用户报的现象）。
 *
 * 所以占位行一旦出现过就记住它，直到真实行真的出现在结果集里为止。上限取
 * 30 秒：够盖住资源视图的延迟（实测十几秒），又短到创建失败时不会长时间挂
 * 一个假的「创建中」。
 */
const PLACEHOLDER_GRACE_MS = 30_000;

/** 记住出现过的占位行：键 → { 行数据, 最晚保留到何时 } */
type PlaceholderMemory = Map<string, { row: VmSummary; until: number }>;

/** 列表要有两种：虚拟机（qemu）/ 容器（lxc） */
export type GuestKind = 'qemu' | 'lxc';

/**
 * 两种 kind 的差异只有「图标 + 词条前缀」。文案一律走词条表：同一个名词会被
 * 拼进几十个句子，而中英语序不同（「暂无虚拟机」/「No VMs yet」），靠字符串
 * 拼接迟早会在某一种语言里拧巴。
 *
 * 前缀用 `as const` 收窄成字面量联合，`${prefix}.noun` 因此是 10 个具体键，
 * 拼错前缀会在编译期报错 —— 而不是静默回退成中文。
 */
const KIND_KEY = {
  qemu: 'guestList.vm',
  lxc: 'guestList.ct',
} as const;

interface KindMeta {
  /** 页面标题图标 */
  titleIcon: ReactNode;
  /** 创建按钮图标 */
  createIcon: ReactNode;
  /** 详情页无法定位 guest 时的兜底前缀（VM 100 / CT 100） */
  codePrefix: string;
}

const KIND_META: Record<GuestKind, KindMeta> = {
  qemu: {
    titleIcon: <IconVm size={20} />,
    createIcon: <IconPlus size={15} />,
    codePrefix: 'VM',
  },
  lxc: {
    titleIcon: <IconBox size={20} />,
    createIcon: <IconBox size={15} />,
    codePrefix: 'CT',
  },
};

/** 随语言变的六个常用词：页标题、名词、量词、创建按钮、空状态引导、克隆占位 */
function useKindLabels(kind: GuestKind): {
  title: string;
  noun: string;
  unit: string;
  create: string;
  empty: string;
  cloneName: string;
} {
  const t = useT();
  const prefix = KIND_KEY[kind];
  return useMemo(
    () => ({
      /* 页标题与侧栏对齐（「虚拟机」/「LXC 容器」），句子里的名词仍用
         「虚拟机」/「容器」—— 那些句子描述的是具体机型，不必跟着变 */
      title: t(`${prefix}.title`),
      noun: t(`${prefix}.noun`),
      unit: t(`${prefix}.unit`),
      create: t(`${prefix}.create`),
      empty: t(`${prefix}.empty`),
      cloneName: t(`${prefix}.cloneName`),
    }),
    [t, prefix],
  );
}

interface RowMenuProps {
  vm: VmSummary;
  kind: GuestKind;
  onClone: () => void;
  onTemplate: () => void;
  onSnapshot: () => void;
  onMigrate: () => void;
  /* 重装系统：只有虚拟机有（容器换系统盘就是换模板，没有对应端点） */
  onReinstall: () => void;
  /**
   * 挂起虚拟机。只有虚拟机有（PVE 的 LXC 没有 suspend 端点）。
   *
   * 放在「更多」里而不是行内图标：挂起远不如启停常用，而操作列已经很挤
   * （关机 / 强制停止 / 重启 / 控制台 / 更多 五个图标），再塞一个就放不下了。
   */
  onSuspend: () => void;
  onAssign: () => void;
  onResetPassword: () => void;
  /** 打开「备注」：面板侧的手动 IP + 系统标识（不写回 PVE） */
  onMeta: () => void;
  /** 打开「变更规格」：核数 / 内存 / 系统盘（需要 vm.config / ct.config） */
  onSpec: () => void;
  onExport: () => void;
  onDelete: () => void;
  disabled: boolean;
  /** 是否显示「指派归属」（需对应类型的 vm.assign / ct.assign） */
  canAssign: boolean;
  /** 是否显示「重置用户口令」（需要 vm.config） */
  canResetPassword: boolean;
  /** 是否显示「备注」（需要对应类型的 vm.config / ct.config） */
  canMeta: boolean;
  /** 是否显示「导出」（仅虚拟机，且需要 vm.backup） */
  canExport: boolean;
  /**
   * 这台机器对应的受管主机 id（面板下发的机器靠 vmid 关联，见 sshremote）。
   * 空串 = 还没登记为受管主机，此时「问 AI」只带问题过去，让用户自己选主机。
   */
  askHostId?: string;
  /** 是否已置顶 / 已收藏（决定菜单项文案与星标填充态） */
  pinned: boolean;
  starred: boolean;
  onTogglePin: () => void;
  onToggleStar: () => void;
}

function RowMenu({
  vm,
  kind,
  onClone,
  onTemplate,
  onSnapshot,
  onMigrate,
  onReinstall,
  onSuspend,
  onAssign,
  onResetPassword,
  onMeta,
  onExport,
  onDelete,
  onSpec,
  disabled,
  canAssign,
  canResetPassword,
  canMeta,
  canExport,
  askHostId,
  pinned,
  starred,
  onTogglePin,
  onToggleStar,
}: RowMenuProps) {
  const t = useT();
  const navigate = useNavigate();
  const { hasPermission } = useAuth();
  const L = useKindLabels(kind);
  /* 逐个动作按**后端接口真正要求的那把钥匙**判：没权限的入口不摆出来，而不是
     让人点进去吃 403（权限点随类型走：虚拟机 vm.*、容器 ct.*）。 */
  const isLxc = kind === 'lxc';
  const permPrefix = isLxc ? 'ct' : 'vm';
  const canCloneRow = hasPermission(`${permPrefix}.clone`);
  /* 转模板是集群级能力（后端 vms.py / lxc.py 都要 template.manage） */
  const canToTemplate = hasPermission('template.manage');
  const canSnapshotRow = hasPermission(`${permPrefix}.snapshot`);
  /* 迁移是独立权限点：后端 vms.py / lxc.py 的 migrate 接口要 vm.migrate / ct.migrate
     （原先与「修改配置」共用 config，矩阵上却写着迁移仅管理员）。 */
  const canMigrateRow = hasPermission(`${permPrefix}.migrate`);
  const canDeleteRow = hasPermission(`${permPrefix}.delete`);
  /* 重装只有虚拟机有，权限点与详情页 VmMoreMenu 同一把钥匙（vm.reinstall） */
  const canReinstallRow = !isLxc && hasPermission('vm.reinstall');
  /* 挂起：PVE 的 LXC 没有 suspend 端点，只有虚拟机有；要求机器正在运行
     （已关机 / 已挂起 / 正在切换时点它只会被 PVE 拒绝或没有意义）。
     与行内电源动作同一把钥匙（vm.power）。 */
  const canSuspendRow =
    !isLxc &&
    hasPermission(`${permPrefix}.power`) &&
    vm.status === 'running' &&
    !vm.operation &&
    !vm.lock;
  /* 「问 AI」能不能出现：与详情页那个按钮同一套判定（权限 + 面板级开关），
     见 AskAiButton.useAiAssistantEntry */
  const aiAvailable = useAiAssistantEntry();
  /* 「问 AI」只给虚拟机留。判定与入口写在一起，因为分隔线跟着它走：
     容器这一侧少了一项，若还照常画那条分隔线，菜单顶部就只剩一条孤零零的线。
     anyAction 也换成它 —— 否则「只有 AI 入口可用」的用户在容器列表上会看到一个
     能点亮、点开却空空的菜单。 */
  const showAskAi = aiAvailable && !isLxc;
  /* 菜单入口不再需要「有没有可做的事」的判断：置顶与收藏永远可用（纯本地
     偏好，不看机器权限、也不看机器是否在忙），所以点开必有内容。
     其余条目仍各自按权限 / busy 决定 disabled。 */
  const [open, setOpen] = useState(false);
  const anchorRef = useRef<HTMLSpanElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  /* fixed 定位坐标（视口系）。表格容器是 overflow 裁剪上下文，行内 absolute
     菜单在列表较长时会被容器/视口底边裁掉；fixed 脱离裁剪，并按空间翻转。 */
  const [pos, setPos] = useState<{
    top?: number;
    bottom?: number;
    right: number;
  } | null>(null);

  /* 打开期间：点击外部、页面 / 表格滚动、窗口尺寸变化都关闭 ——
     fixed 菜单不随内容滚动移动，留着只会错位。
     **菜单内部的滚动与点击除外**：下拉有 max-height，选项多时要能拖它自己的
     滚动条；把内部滚动也算成「外部活动」会让菜单一滚就关，滚动条看着就像
     拖不动。 */
  useEffect(() => {
    if (!open) return;
    const close = () => setOpen(false);
    const inside = (target: EventTarget | null) =>
      target instanceof Node && Boolean(menuRef.current?.contains(target));
    const onScroll = (event: Event) => {
      if (inside(event.target)) return;
      close();
    };
    const onClick = (event: MouseEvent) => {
      if (inside(event.target)) return;
      close();
    };
    document.addEventListener('click', onClick);
    window.addEventListener('scroll', onScroll, { capture: true, passive: true });
    window.addEventListener('resize', close);
    return () => {
      document.removeEventListener('click', onClick);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', close);
    };
  }, [open]);

  /* 菜单挂载后按真实高度修正方向：下方放不下且上方更宽裕则翻到按钮上方。
     同一帧内完成同步布局，视觉无闪烁。top 为 undefined 表示已向上，只翻一次。 */
  useLayoutEffect(() => {
    if (!open || !pos || pos.top === undefined) return;
    const anchor = anchorRef.current;
    const menu = menuRef.current;
    if (!anchor || !menu) return;
    const a = anchor.getBoundingClientRect();
    const spaceBelow = window.innerHeight - a.bottom;
    if (spaceBelow < menu.offsetHeight + 12 && a.top > spaceBelow) {
      setPos({ bottom: window.innerHeight - a.top + 4, right: pos.right });
    }
  }, [open, pos]);

  const toggle = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (open) {
      setOpen(false);
      return;
    }
    const rect = anchorRef.current?.getBoundingClientRect();
    setPos({
      top: rect ? rect.bottom + 4 : undefined,
      right: rect ? Math.max(8, window.innerWidth - rect.right) : 8,
    });
    setOpen(true);
  };

  const item = (
    label: string,
    icon: React.ReactNode,
    action: () => void,
    danger = false,
  ) => (
    <button
      type="button"
      className={`dropdown-item ${danger ? 'dropdown-item-danger' : ''}`}
      role="menuitem"
      onClick={(e) => {
        e.stopPropagation();
        setOpen(false);
        action();
      }}
      disabled={disabled}
    >
      {icon}
      <span>{label}</span>
    </button>
  );

  /* 只读条目：不吃上面那个 `disabled`。
     它是给「问 AI」用的 —— 问 AI 不改这台机器上的任何东西，被「你没有写权限」
     或「机器正在忙」拦住毫无道理（恰恰是只读账号、机器卡住时最想找人看看）。 */
  const readonlyItem = (label: string, icon: React.ReactNode, action: () => void) => (
    <button
      type="button"
      className="dropdown-item"
      role="menuitem"
      onClick={(e) => {
        e.stopPropagation();
        setOpen(false);
        action();
      }}
    >
      {icon}
      <span>{label}</span>
    </button>
  );

  return (
    <span
      className="row-menu"
      ref={anchorRef}
      onClick={(e) => e.stopPropagation()}
    >
      {/* 一个可做的动作都没有（例如只读用户）就别摆这个菜单：点开是个空壳。
          这里的判断**不**依赖角色名 —— 自定义角色完全可能只有一个 power 权限。 */}
      <IconButton label={t('guestList.moreActions')} onClick={toggle}>
        <IconMore size={16} />
      </IconButton>
      {open && pos ? (
        <div
          ref={menuRef}
          className="row-menu-dropdown"
          role="menu"
          style={{
            position: 'fixed',
            top: pos.top,
            bottom: pos.bottom,
            right: pos.right,
          }}
        >
          {/* 放在最前：机器出问题时，「让 AI 看看」是最先想找的入口。
              但要么有 AI 排查助手的权限、要么这个入口没被面板级开关关掉 —— 否则
              点进去只会被路由守卫弹回仪表盘（与详情页那个按钮同一套判定，
              见 AskAiButton.useAiAssistantEntry）。

              容器不摆这一项（见 showAskAi）。分隔线跟着它一起渲染，否则容器
              列表的菜单顶部会剩一条没有上文的分隔线。 */}
          {showAskAi ? (
            <>
              {readonlyItem(t('guestList.askAi'), <IconSparkle size={15} />, () => {
                const params = new URLSearchParams();
                if (askHostId) params.set('host', askHostId);
                params.set(
                  'question',
                  t('guestList.askAiQuestion', {
                    noun: L.noun,
                    name: vm.name || String(vm.vmid),
                  }),
                );
                navigate(`/ai-assistant?${params.toString()}`);
              })}
              <div className="user-dropdown-divider" />
            </>
          ) : null}
          {canCloneRow
            ? item(t('guestList.cloneTitle', { noun: L.noun }), <IconCopy size={15} />, onClone)
            : null}
          {/* 转模板两边都有：虚拟机走 qemu → template，容器走 pct template
              （后端 lxc.py 的 /lxc/{node}/{vmid}/template），都要求机器已关机 */}
          {!vm.template && canToTemplate
            ? item(t('guestList.toTemplate'), <IconTemplate size={15} />, onTemplate)
            : null}
          {canSnapshotRow
            ? item(t('guestList.newSnapshot'), <IconSnapshot size={15} />, onSnapshot)
            : null}
          {/* 导出：导的是磁盘镜像（VMDK/QCOW2/RAW/OVA），只有虚拟机有这个概念 */}
          {canExport
            ? item(t('vmExport.menuItem'), <IconDownload size={15} />, onExport)
            : null}
          {canMigrateRow
            ? item(t('guestList.migrate'), <IconLayers size={15} />, onMigrate)
            : null}
          {/* 规格变更：与详情页同一个弹窗。模板不摆（后端会拒绝） */}
          {canMeta && !vm.template
            ? item(t('specChange.action'), <IconCpu size={15} />, onSpec)
            : null}
          {/* 重装系统：换掉系统盘，VMID / 网卡与 MAC / CPU 内存都不变。
              容器不摆这一项 —— 它没有重装的概念（换系统盘就是换模板）。 */}
          {canReinstallRow
            ? item(t('vmReinstall.menu'), <IconDisk size={15} />, onReinstall)
            : null}
          {/* 挂起：不如启停常用，放进「更多」而不是行内图标。只对运行中的
              虚拟机出现 —— 已关机 / 已挂起 / 有任务在跑时摆出来也点不动。 */}
          {canSuspendRow
            ? item(t('power.suspend'), <IconPause size={15} />, onSuspend)
            : null}
          {canAssign
            ? item(t('guestList.assign'), <IconUser size={15} />, onAssign)
            : null}
          {canResetPassword
            ? item(t('guestList.resetPassword'), <IconKey size={15} />, onResetPassword)
            : null}
          {/* 置顶 / 收藏是纯个人偏好：不写 PVE、不改机器状态，所以走
              readonlyItem —— 机器正在忙、或账号只有只读权限时照样能标（这恰恰
              是最想收藏几台常看的机器的场景）。也因此它们排在分隔线之上，
              分隔线以下是「删除」这类不可逆动作与收尾用的「备注」。 */}
          {readonlyItem(
            pinned ? t('guestList.unpin') : t('guestList.pin'),
            <IconPin size={15} />,
            onTogglePin,
          )}
          {readonlyItem(
            starred ? t('guestList.unstar') : t('guestList.star'),
            <IconStar size={15} filled={starred} />,
            onToggleStar,
          )}
          <div className="user-dropdown-divider" />
          {canDeleteRow
            ? item(t('guestList.deleteTitle', { noun: L.noun }), <IconTrash size={15} />, onDelete, true)
            : null}
          {/* 备注排在「删除」下面。它是**面板侧**记录（手动 IP + 系统标识），
              不写 PVE、也不看机器是否在忙，所以走 readonlyItem（不吃 disabled）。
              以前它只藏在「IP 列的小铅笔」后面，而那支铅笔只在平台识别不到地址
              时才出现 —— 有 Agent 的机器等于没有入口，只能去翻接口。 */}
          {canMeta
            ? readonlyItem(t('guestList.metaMenu'), <IconEdit size={15} />, onMeta)
            : null}
        </div>
      ) : null}
    </span>
  );
}

/* ---------------------------------------------------------------------------
   列表页主体
   --------------------------------------------------------------------------- */

export function GuestListPage({ kind }: { kind: GuestKind }) {
  const t = useT();
  const meta = KIND_META[kind];
  const L = useKindLabels(kind);
  const isLxc = kind === 'lxc';

  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const toast = useToast();
  const runner = useTaskRunner();
  const { user, isAdmin, hasPermission } = useAuth();
  /* 权限点随类型走：虚拟机是 vm.*、容器是 ct.* —— 后端也是两套接口分别校验
     （routers/vms.py 用 vm.*，routers/lxc.py 用 ct.*）。 */
  const permPrefix = isLxc ? 'ct' : 'vm';
  /* 「新建虚拟机 / 容器」与「从 OVF 导入」都要 create */
  const canCreate = hasPermission(`${permPrefix}.create`);
  /* 后端的重置口令接口要 config；没这个权限就别把入口摆出来（点进去只会 403） */
  const canConfig = hasPermission(`${permPrefix}.config`);
  /* 批量快照同样按权限给（后端 bulk 的 snapshot 动作要 snapshot） */
  const canSnapshot = hasPermission(`${permPrefix}.snapshot`);
  /* 批量迁移要 migrate 这个独立权限点（后端 bulk.py 的 migrate 动作） */
  const canMigrate = hasPermission(`${permPrefix}.migrate`);
  /* 批量条上有没有可做的事（与行菜单同一套口径）：只读用户选中一行时，
     别弹出一条点不动的操作栏 */
  const canBulkPower = hasPermission(`${permPrefix}.power`);
  const canBulkDelete = hasPermission(`${permPrefix}.delete`);
  /* 指派归属：按类型的权限点判，**不能按角色名**，否则区域管理员（有
     vm.assign / ct.assign，不是 admin）永远看不到这个入口 */
  const canAssign = hasPermission(`${permPrefix}.assign`);
  const bulkAny =
    canBulkPower ||
    canBulkDelete ||
    canConfig ||
    canSnapshot ||
    canMigrate ||
    canAssign;
  const bulkMore = canConfig || canSnapshot || canMigrate || canAssign;
  /* 导出会把整块磁盘镜像交出去，与备份同一口径（只有虚拟机有导出这件事） */
  const canExport = kind === 'qemu' && hasPermission('vm.backup');
  /* 「这台归谁」这一列 / 无人认领筛选：管理员与区域管理员看得到（后端也只给
     这两类人回填 owner，见 routers/vms.py 的列表过滤） */
  const canSeeOwner = isAdmin || canAssign;

  const copyText = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      toast.success(t('guestList.copied'), text);
    } catch {
      toast.error(t('guestList.copyFailed'), t('guestList.clipboardDenied'));
    }
  };

  /* ---- 筛选状态 ---- */
  const [search, setSearch] = useState('');
  /* 连接点（来源 PVE）在节点之前：多台 PVE 合并展示时同名节点会撞车，
     先选定这台主机，节点选择器才收窄成它自己的节点 */
  const [connFilter, setConnFilter] = useState('');
  const [nodeFilter, setNodeFilter] = useState('');
  // 默认显示全部状态。只看运行中会把「刚建完没起来」「关机待排查」「关机待维护」
  // 这些恰恰需要被看见的机器一起藏掉，而页面看着像个空列表 —— 用户的第一反应是
  // 「我的机器呢」，要去猜还有状态筛选这回事。想安静的可以自己筛。
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  /* 归属筛选：只给能看全量机器的人（管理员）。「无归属」的机器在按人分配的
     额度里不算任何人 —— 面板外建的、或归属记录丢了的，就是一份白送的额度，
     而此前在界面上完全看不见。 */
  const [ownerFilter, setOwnerFilter] = useState<'all' | 'unowned'>('all');
  /* 「只看收藏」：与「无人认领」同一种 chip 交互（工具栏右侧），不额外占一行。
     它是**与**关系 —— 收藏只是缩小范围，状态、搜索、连接筛选仍然生效。 */
  const [starredOnly, setStarredOnly] = useState(false);
  /* 默认按创建时间升序：先建的排在最上面。取不到创建时间的存量机器
     （created 为 null，PVE 8 之前建的、或 meta 里没写 ctime 的）按 0 参与比较，
     会排在最前面 —— 它们的时间确实最早（未知）。用户点表头仍可改排序。 */
  const [sort, setSort] = useState<SortState | null>({
    key: 'created',
    direction: 'asc',
  });
  /* 选择存的是「键 → 整行」，不是只有一串键：
     * 勾选要跨页保留 —— 翻到第 2 页时本页 rows 里已经没有第 1 页的行，
       只存键就拼不出批量请求需要的 node/vmid/type/name；
     * 「选择全部 N 台匹配」是分页拉回来的，那些行同样不在当前页。
     键仍带连接（connection_id:node/vmid），多台 PVE 的同名节点/VMID 不会撞车。 */
  const [selected, setSelected] = useState<Map<string, VmSummary>>(new Map());
  /* 「选择全部匹配」正在按页拉取清单：按钮要能显示进度，期间不许重复点 */
  const [selectingAll, setSelectingAll] = useState(false);
  /* 超过后端单批上限（200）时分段执行，这里保存当前段数/总段数 */
  const [bulkProgress, setBulkProgress] = useState<{ done: number; total: number } | null>(
    null,
  );
  /* 创建入口现在是独立页面（/vms/new、/lxc/new），列表只负责跳过去 */
  const goCreate = useCallback(() => {
    navigate(isLxc ? '/lxc/new' : '/vms/new');
  }, [navigate, isLxc]);
  /* 导入 / 导出都是虚拟机专有：容器没有 OVF、也没有「导出磁盘镜像」这回事 */
  const [importOpen, setImportOpen] = useState(false);
  const [exportTarget, setExportTarget] = useState<VmSummary | null>(null);
  /* 正在导出勾选项：按钮转圈并挡住重复点击 */
  const [exportingSelected, setExportingSelected] = useState(false);

  /* 快捷入口深链：早期仪表盘工作台的「创建虚拟机」跳到 ?new=1 直接拉开弹窗。
     创建改成独立页之后，这里改成「跳去创建页」——旧书签 / 收藏仍然有效，
     不必让用户先落到列表再点一次按钮。 */
  const [searchParams, setSearchParams] = useSearchParams();
  useEffect(() => {
    if (searchParams.get('new') !== '1') return;
    if (canCreate) navigate(isLxc ? '/lxc/new' : '/vms/new', { replace: true });
    else {
      const next = new URLSearchParams(searchParams);
      next.delete('new');
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams, canCreate, navigate, isLxc]);

  /* 状态深链：仪表盘「资源分布」点某个状态跳过来（/vms?status=running）。
     只认三个合法值（模板不再是列表状态）；读完立刻把参数抹掉 —— 否则用户
     随后手动改筛选，地址栏仍停在一个已经不成立的查询上，刷新后会「跳回」旧筛选。 */
  useEffect(() => {
    const status = searchParams.get('status');
    if (!status) return;
    if (status === 'all' || status === 'running' || status === 'stopped') {
      setStatusFilter(status);
    }
    const next = new URLSearchParams(searchParams);
    next.delete('status');
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);

  /* ---- 弹窗状态 ---- */
  const [deleteTarget, setDeleteTarget] = useState<VmSummary | null>(null);
  const [bulkDelete, setBulkDelete] = useState(false);
  const [cloneTarget, setCloneTarget] = useState<VmSummary | null>(null);
  const [templateTarget, setTemplateTarget] = useState<VmSummary | null>(null);
  /* 规格变更（核数 / 内存 / 系统盘）：与详情页共用同一个弹窗 */
  const [specTarget, setSpecTarget] = useState<VmSummary | null>(null);
  const [migrateTarget, setMigrateTarget] = useState<VmSummary | null>(null);
  /* 重装系统（仅虚拟机）：用 Cloud-Init 模板重建系统盘，机器身份保持不变。
     状态里存的是「重装要用的那几项」（见 reinstallTargetOf），不是整行 —— 详情页
     的入口也走同一个映射，两个弹窗的字段来源因此完全一致。 */
  const [reinstallTarget, setReinstallTarget] = useState<VmReinstallTarget | null>(
    null,
  );
  const [snapshotTarget, setSnapshotTarget] = useState<VmSummary | null>(null);
  const [assignTarget, setAssignTarget] = useState<VmSummary | null>(null);
  /* 重置客户机内用户口令（虚拟机走 Guest Agent / cloud-init，容器走宿主机 SSH） */
  const [passwordTarget, setPasswordTarget] = useState<VmSummary | null>(null);
  const [pendingAction, setPendingAction] = useState(false);
  /* 关机 / 停止 / 重启前弹一次确认（见 utils/powerConfirm）：这三件事都会让机器上
     的服务中断，而它们在列表里只是三个挨着的图标按钮 */
  const [powerConfirmEl, confirmPower] = useConfirm();
  /* 跨页 / 全选匹配的执行范围确认：勾选已经不在「当前页看得见」的范围里，
     执行前必须把真实影响面摆出来（见 runBulk）。 */
  const [bulkScopeConfirmEl, confirmBulkScope] = useConfirm();
  /* 备注弹窗：平台识别不到 IP 时手工填；系统标识也能在这里纠正 */
  const [ipTarget, setIpTarget] = useState<VmSummary | null>(null);
  const [ipDraft, setIpDraft] = useState('');
  /* 系统家族 key；空串 = 自动（按来源模板 + ostype 推断） */
  const [osDraft, setOsDraft] = useState('');
  /* 手工关联的来源模板，值为 `节点|VMID`；空串 = 不关联（继续用克隆记录推断）。
     恢复备份、在 PVE 界面克隆、装 ISO 建的机器审计里没有克隆记录，靠这一条把
     「这台是从哪张模板来的」补上；它同时决定列表的系统徽标与重装推荐。 */
  const [templateDraft, setTemplateDraft] = useState('');
  const [ipBusy, setIpBusy] = useState(false);
  /* 列表内改名（虚拟机的 name / 容器的主机名） */
  const [renameTarget, setRenameTarget] = useState<VmSummary | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [renameBusy, setRenameBusy] = useState(false);
  /* 批量：需要额外参数的动作先弹窗收集；结果逐台回报，失败的可原地重试 */
  const [bulkDialog, setBulkDialog] = useState<BulkAction | null>(null);
  /* 批量还原快照：弹窗打开时把勾选的机器**定格**下来，之后再改列表勾选也不影响
     这张表（提交的必须就是用户刚才看到并逐台选过目标的那一批） */
  const [restoreGuests, setRestoreGuests] = useState<RestoreCandidate[] | null>(null);
  const [bulkResult, setBulkResult] = useState<BulkResponse | null>(null);
  /** 上一次批量用的参数 —— "仅重试失败的" 要带着它重放 */
  const lastBulkParams = useRef<BulkParams | undefined>(undefined);

  /* ---- 创建结果（创建页带回来的） ----
     创建成功后会导航到这一页，并把逐台结论放进 location.state。这里只读一次：
     先把 payload 落进本页 state，再把 state 清掉 —— 否则用户刷新或按浏览器
     后退，这张已经看过的卡会又冒出来。清 state 不影响渲染，卡片读的是 state
     里那份拷贝。 */
  const [createResult, setCreateResult] = useState<CreateResultPayload | null>(
    () => readCreateResult(location.state),
  );
  const createResultConsumed = useRef(false);
  useEffect(() => {
    if (createResultConsumed.current) return;
    createResultConsumed.current = true;
    if (!readCreateResult(location.state)) return;
    navigate(`${location.pathname}${location.search}`, {
      replace: true,
      state: null,
    });
  }, [location.pathname, location.search, location.state, navigate]);

  /* ---- 数据 ----
     两个页面各自的缓存键互不重叠：容器走 /lxc，虚拟机走 /vms?type=qemu。
     键里必须带 with-ip：仪表盘/模板/备份等页面用的是 ['vms','all'] 且不带
     with_ip，共用同一个键会导致先加载的那份缓存被复用，IP 列整列变空。 */
  /* 未配置连接时后端对每个请求都回 428，轮询只会刷一屏没人看的报错；
     配好之后这个值自动变回 true，轮询自己接上 */
  const pveReady = usePveReady();
  /* 轮询间隔跟「设置 → 面板设置 → 数据刷新间隔」走（见 useRefreshInterval） */
  const refresh = useRefreshInterval();

  /* 刚刚在面板里发起过一次写操作（电源 / 删除 / 重装…）的时刻。
     为什么要它：``/cluster/resources`` 里的 status 在操作过程中仍是 running，
     而 ``qmreboot`` 这类任务实测只活 3–5 秒。若操作态只靠「返回数据」驱动
     快刷，会陷入死循环 —— 没有数据 → 按 30 秒查一次 → 数据早已过期 → 永远
     没有数据。点完按钮前端明明知道刚发起了操作，就该立刻进入快刷。 */
  const [lastActionAt, setLastActionAt] = useState(0);
  const markAction = useCallback(() => setLastActionAt(Date.now()), []);

  /* 占位行的记忆（见 PLACEHOLDER_GRACE_MS）：键 → { 行数据, 最晚保留到何时 }。
     用 ref 而不是 state：它只是渲染期的一本账，改动它本身不该触发重渲染 ——
     重渲染由数据查询驱动。 */
  const placeholderMemory = useRef<PlaceholderMemory>(new Map());

  /* 还在等真实行就位的截止时刻。
     占位行摆着的时候，列表按 3 秒快刷（而不是等「数据刷新间隔」，那可能是
     30 秒、甚至被用户关掉）：资源视图一出现这台机器，占位行就被真实行替掉，
     空窗只有几秒。没有这一条，占位行能撑住画面，却要等下一轮轮询才换成
     真实数据。 */
  const awaitingRealRowsUntil = useRef(0);

  /* 服务端分页：页大小跟「设置 → 列表每页条数」的默认值走；翻页不再由前端
     对已加载数组切片，总数以后端 X-Total-Count 为准。 */
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(() => panelPageSize());
  /* 搜索防抖：每敲一个字都发一次请求会把 3000 台的列表打成筛子 */
  const [appliedSearch, setAppliedSearch] = useState('');
  /* 置顶 / 收藏：按账号存在服务端（/api/prefs 的 guest_pins）。查询要带上置顶
     顺序，所以这个 hook 必须排在 guestsQuery 之前。 */
  const pins = useGuestPins();

  /* ---- 实时读数 ----
     状态 / CPU / 内存 / 运行时长改为跟着实时流走（后端 3 秒一帧），不再只等
     「数据刷新间隔」那一轮 HTTP —— 那是默认 30 秒、还可能被用户关掉。

     这条流是全标签页共享的（见 hooks/useMetricsStream），仪表盘与全站状态
     监听用的是同一条连接，这里只是多一个订阅者。

     注意只**覆盖**这几个易变字段：IP、归属、来源模板之类仍以服务端清单为准，
     实时帧里没有它们，硬改会把列表改出一堆空格子。 */
  const live = useMetricsStream(pveReady);

  /* 服务端筛选：状态 / 归属 / 搜索词 / 收藏白名单 / 置顶顺序；排序与分页也在
     后端做，浏览器只拿当前页。规则与 /lxc 共用 app/guestquery.py。 */
  const serverSort = useMemo(() => {
    const key = sort?.key === 'sourceTemplate' ? 'source' : sort?.key || 'created';
    return { sort: key, order: sort?.direction ?? 'asc' } as const;
  }, [sort]);
  const guestQueryKey = useMemo(
    () =>
      [
        isLxc ? 'lxc' : 'vms',
        'paged',
        connFilter || 'all',
        nodeFilter || 'all',
        statusFilter,
        ownerFilter,
        starredOnly ? 'starred' : 'all',
        appliedSearch,
        page,
        pageSize,
        serverSort.sort,
        serverSort.order,
        pins.pinned.join('|'),
        [...pins.starredSet].sort().join('|'),
      ] as const,
    [
      isLxc,
      connFilter,
      nodeFilter,
      statusFilter,
      ownerFilter,
      starredOnly,
      appliedSearch,
      page,
      pageSize,
      serverSort,
      pins.pinned,
      pins.starredSet,
    ],
  );

  const guestsQuery = useQuery({
    queryKey: guestQueryKey,
    queryFn: () =>
      isLxc
        ? lxcApi.listPaged(nodeFilter || undefined, {
            withIp: true,
            connectionId: connFilter || undefined,
            page,
            pageSize,
            status: statusFilter === 'all' ? '' : statusFilter,
            /* 模板不再是列表里的状态：模板统一在「模板」页管理，列表只列
               真正可操作的机器，避免「已关机」把模板机也带出来。 */
            includeTemplates: false,
            owner: ownerFilter === 'unowned' ? 'unowned' : '',
            q: appliedSearch,
            refs: starredOnly
              ? [...pins.starredSet].length
                ? [...pins.starredSet]
                : ['-:-/0']
              : undefined,
            sort: serverSort.sort,
            order: serverSort.order,
            pins: pins.pinned,
          })
        : vmsApi.listPaged(nodeFilter || undefined, {
            withIp: true,
            type: 'qemu',
            connectionId: connFilter || undefined,
            page,
            pageSize,
            status: statusFilter === 'all' ? '' : statusFilter,
            /* 模板不再是列表里的状态：模板统一在「模板」页管理，列表只列
               真正可操作的机器，避免「已关机」把模板机也带出来。 */
            includeTemplates: false,
            owner: ownerFilter === 'unowned' ? 'unowned' : '',
            q: appliedSearch,
            refs: starredOnly
              ? [...pins.starredSet].length
                ? [...pins.starredSet]
                : ['-:-/0']
              : undefined,
            sort: serverSort.sort,
            order: serverSort.order,
            pins: pins.pinned,
          }),
    /* 翻页时保留上一页数据，避免表体在请求期间塌成骨架再弹回来 */
    placeholderData: keepPreviousData,
    /* IP 列现在读后端的落库快照（后台作业预热，见 app.inspection），请求本身
       已经很便宜；间隔由「数据刷新间隔」定，列表要的是「状态大致是新的」。 */
    enabled: pveReady,
    /* 有占位行在等真实行时按 3 秒快刷（见 awaitingRealRowsUntil）：
       ``/cluster/resources`` 比 ``status/current`` 慢十几秒，那段空窗里占位行
       是在替真实行撑画面 —— 越快换上真实数据，用户越看不到任何跳变。
       用函数形式：react-query 每次评估时才读，读得到占位行刚写下的截止时刻。 */
    refetchInterval: () => {
      if (!pveReady) return false;
      return Date.now() < awaitingRealRowsUntil.current ? 3_000 : refresh;
    },
    /* 切回标签页时立刻对一次账。全局默认是关的（见 main.tsx），而这里的轮询
       可能被「数据刷新间隔」拉到 30 秒、甚至被用户关掉 —— 用户切回来第一眼
       看到的必须是真实状态，而不是几分钟前那一份。 */
    refetchOnWindowFocus: 'always',
  });

  /* 面板正在进行的操作（创建中 / 启动中 / 关机中 / 重启中）。
     只做虚拟机；容器页不请求。下面三种情况按 3 秒快刷，与任务运行的节奏一致：
       * 已经查到有操作在跑；
       * 刚刚在面板里发起过操作（否则点完到第一次查到之间就是空窗）；
       * 实时帧（P0）已经在展示操作态 —— 此时仍保持快刷，保证 HTTP 侧的数据
         与帧一致，不至于任务结束后徽标靠帧收掉、列表状态却还是旧的。
     其余情况跟「数据刷新间隔」，避免空轮询。 */
  const recentlyActed = () => Date.now() - lastActionAt < 60_000;
  const operationsQuery = useQuery({
    queryKey: ['vms', 'operations', connFilter || 'all'],
    queryFn: () => vmsApi.operations(connFilter || undefined),
    /* 容器同样要拉：接口返回的是全部客户机的操作态（后端按 guest_type 区分），
       容器页以前关掉它，所以容器点完重启看不到「重启中」。 */
    enabled: pveReady,
    staleTime: 0,
    refetchInterval: (query) =>
      (query.state.data?.items?.length ?? 0) > 0 || recentlyActed()
        ? 3_000
        : refresh,
    refetchOnWindowFocus: 'always',
  });

  /* 连接点列表：节点选择器的选项要靠它圈定范围（而非从已过滤的节点里反推，
     否则选定一台主机后选项会自己塌成一个）。键与节点页共用，切页不重复请求。 */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    staleTime: 300_000,
    retry: false,
  });

  /* 节点列表跟着连接点收窄：选定来源 PVE 后，节点下拉只列这台主机上的节点。
     未选连接时用 ['nodes'] 这个键，与节点页共用同一份缓存。 */
  const nodesQuery = useQuery({
    queryKey: connFilter ? ['nodes', connFilter] : ['nodes'],
    queryFn: () => nodesApi.list(connFilter || undefined),
    staleTime: 60_000,
  });

  /* ---- 受管主机对照表 ----
     面板下发的机器在「SSH 安全 → 受管主机」里有一条记录，靠 vmid 关联（见
     sshremote.remember_host）；**手工添加**的受管主机没有 vmid，只能靠地址认。
     列表里的「问 AI」据此带上目标主机，AI 才能真的连上去查这台机器。

     读不到（无 ssh 权限）时整表为空，功能照旧可用，只是少一个预选 ——
     所以失败不提示、不打扰。 */
  const sshHostsQuery = useQuery({
    queryKey: ['ssh', 'hosts'],
    queryFn: sshFleetApi.hosts,
    /* 没有 ssh.view 时别发：这个查询只为「问 AI」预选主机，拿不到就按空表处理。
       不加门会让每个无权限账号打开列表都吃一个 403（烟测 zbh 实测）。 */
    enabled: hasPermission('ssh.view'),
    staleTime: 60_000,
    retry: false,
  });
  const hostIndex = useMemo(() => {
    const byVmid = new Map<number, string>();
    const byIp = new Map<string, string>();
    for (const item of sshHostsQuery.data ?? []) {
      if (item.vmid != null) byVmid.set(Number(item.vmid), item.id);
      const ip = String(item.host || '').trim();
      if (ip) byIp.set(ip, item.id);
    }
    return { byVmid, byIp };
  }, [sshHostsQuery.data]);

  /** 这台机器对应哪台受管主机：先按 vmid 认（最准），认不到再按 IP 认。 */
  const hostForGuest = (guest: VmSummary): string | undefined =>
    hostIndex.byVmid.get(Number(guest.vmid)) ||
    (guest.ip ? hostIndex.byIp.get(guest.ip) : undefined);

  /* ---- 可下发剩余数量 ----
     虚拟机与容器各有一份额度（后端按类型分开记账），所以键里要带类型，
     否则两个页面会共用同一份读数。所有登录用户都能读：这是给「还能建几台」
     一个明确答案的地方，不必等提交后被 403 打回来。 */
  const quotaQuery = useQuery({
    queryKey: ['guests', 'quota', isLxc ? 'lxc' : 'vm'],
    queryFn: () => guestsApi.quota(isLxc ? 'lxc' : 'vm'),
    staleTime: 30_000,
    retry: false,
  });
  const quota = quotaQuery.data;

  /* ---- 按人分配的额度（资源池）----
     与上面那份台数读数是两层：上面那份对普通用户只回「自己名下」的口径（全局
     护栏的数字不下发），这份是资源池里的「我名下还能用多少」；后端 can_create
     已经把两层取最严，任一层用尽都不能再建。 */
  const myQuotaQuery = useQuery({
    queryKey: ['quota', 'me'],
    queryFn: quotaApi.mine,
    staleTime: 30_000,
    retry: false,
  });
  const myGroup = myQuotaQuery.data?.groups[isLxc ? 'ct' : 'vm'];
  const myRemaining = myGroup?.remaining;
  const myCountUsedUp =
    myRemaining?.count != null && Number(myRemaining.count) <= 0;
  /* 额度用尽：禁用创建入口，并在按钮上说明原因 */
  const quotaBlocked = Boolean((quota && !quota.can_create) || myCountUsedUp);
  /* 创建入口被额度挡住时按钮上那句话。两层额度必须分开报（与快速部署同一条规矩）：
     混着报会把「你名下用完了」说成「平台用完了」，数字还是平台那份。上限也只在
     管理员那里有意义 —— 普通用户改不了那份设置，只需要知道该找谁。 */
  const createBlockedHint = !quotaBlocked
    ? undefined
    : myCountUsedUp
      ? t('guestList.myQuotaUsedUp')
      : isAdmin
        ? t('guestList.quotaExhausted', {
            noun: L.noun,
            quota: quota?.quota,
            unit: L.unit,
          })
        : t('quota.askAdmin');

  /* ---- 手动 IP（面板侧补充信息）----
     Guest Agent 没开、容器又用 DHCP 时平台拿不到地址，这里读回运维手工填的那份。
     只作为**回落**展示：自动识别到的地址优先，因为它反映的是机器此刻的真实状态。 */
  const metaQuery = useQuery({
    queryKey: ['vm-meta'],
    queryFn: vmMetaApi.list,
    staleTime: 60_000,
    retry: false,
  });
  const metaItems = useMemo(
    () => metaQuery.data?.items ?? {},
    [metaQuery.data],
  );
  /* 备注条目按「连接 + VMID」回落：条目键里的节点是可变的那一段，机器迁移之后
     条目还挂在旧节点下，只按当前键查会让系统标识 / 关联模板凭空消失（见
     `vmMetaEntryOf`）。 */
  const metaEntryOf = useCallback(
    (vm: VmSummary) =>
      vmMetaEntryOf(metaItems, vm.connection_id, vm.node, vm.vmid),
    [metaItems],
  );
  /* 系统信息快照（隔离 / 解除隔离 / 开机时后端采集）：OS 列的兜底证据，
     也是「解除隔离后信息仍在」的验证点（备注弹窗里会显示采集时间与内容）。 */
  const metaSnapshotOf = useCallback(
    (vm: VmSummary) => metaEntryOf(vm)?.snapshot ?? null,
    [metaEntryOf],
  );
  const manualIpOf = useCallback(
    (vm: VmSummary) => metaEntryOf(vm)?.ip ?? '',
    [metaEntryOf],
  );
  /* 面板侧记录的操作系统（家族 key）。优先级高于「来源模板名推断」：
     来源只说「从谁克隆的」，而这个字段说的是「它是什么系统」。 */
  const metaOsOf = useCallback(
    (vm: VmSummary) => familyByKey(metaEntryOf(vm)?.os),
    [metaEntryOf],
  );
  /* 面板侧手工关联的来源模板（备注弹窗里选的那张）。与 `vm.source_template`
     不是一回事：那份来自审计里真实的克隆记录，这份是运维补的线索。 */
  const metaTemplateOf = useCallback(
    (vm: VmSummary) => metaEntryOf(vm)?.template ?? null,
    [metaEntryOf],
  );
  /* 「备注」弹窗的系统标识候选：与列表列读的是同一张家族表，"自动" 用空串 */
  const osOptions = useMemo(
    () =>
      allFamilies().map((family) => ({
        value: family.key,
        label: osFamilyLabel(family, t),
      })),
    [t],
  );
  /* 可关联的模板：只列同类（虚拟机模板给虚拟机、容器模板给容器）。
     弹窗打开时才拉 —— 模板页另有一份缓存，这里的键与它不同但同属 `['templates']`
     前缀，任何一处转换 / 删除模板都会让两边一起失效。 */
  /* 候选只列**这台虚拟机所属连接**的模板：跨连接拉全量时，两边的模板可以同名
     同节点同 VMID，选中行与存档就对不上了（备注会记到另一台主机的模板上）。
     按连接收窄后 `node|vmid` 在连接内天然唯一。 */
  const metaPickConn = ipTarget?.connection_id;
  const templateChoicesQuery = useQuery({
    queryKey: ['templates', 'meta-pick', metaPickConn ?? '', isLxc ? 'lxc' : 'qemu'],
    queryFn: () => templatesApi.list(metaPickConn, isLxc ? 'lxc' : 'qemu'),
    enabled: Boolean(ipTarget),
    staleTime: 60_000,
    retry: false,
  });

  /* 来源模板的 ostype：**模板可以同名而系统不同**（两台 PVE 上各有一台叫
     ubuntu24 的模板，其中一台是 Windows）。列表列只按名称推断时会把 Windows
     那行画成 Linux 图标。这里与模板页共用 ['templates','all'] 缓存，模板页
     打开过就命中，不额外打 PVE。 */
  const templateLookupQuery = useQuery({
    queryKey: ['templates', 'all'],
    queryFn: () => templatesApi.list(undefined, undefined),
    staleTime: 60_000,
    retry: false,
  });
  const templateOstypeByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const tpl of templateLookupQuery.data ?? []) {
      if (tpl.ostype) {
        map.set(`${tpl.connection_id ?? ''}|${tpl.node}|${tpl.vmid}`, tpl.ostype);
      }
    }
    return map;
  }, [templateLookupQuery.data]);
  /* 选择器的候选：只换形状，不排序 —— 分组与排序交给选择器（按系统家族分组，
     组内按名称自然序），列表页这边不再维护第二套顺序。 */
  const templateOptions = useMemo<SourceTemplateOption[]>(
    () =>
      (templateChoicesQuery.data ?? []).map((item) => ({
        value: `${item.node}|${item.vmid}`,
        name: item.name?.trim() || `#${item.vmid}`,
        node: item.node,
        vmid: item.vmid,
      })),
    [templateChoicesQuery.data],
  );
  /* 存档里那张模板可能已经被删、或已被改回普通机器（不在模板清单里了）。
     仍要把它交给选择器显示成一行（带「已不在列表」标记），否则打开弹窗时草稿
     落不到任何选项上，看起来像「关联凭空消失」，一保存就真丢了。 */
  const archivedTemplate = ipTarget ? metaTemplateOf(ipTarget) : null;

  /* 连接点（来源 PVE）选项：只有一条连接时这一层没有意义，整只下拉不渲染
     （见工具栏），省掉一个恒为「全部连接」的占位控件。 */
  const connectionOptions = useMemo(() => {
    const items = connectionsQuery.data ?? [];
    return [
      { label: t('guestList.allConnections'), value: '' },
      ...items.map((c) => ({ label: c.name || c.id, value: c.id })),
    ];
  }, [connectionsQuery.data, t]);

  /* 多台 PVE 合并展示时同名节点会出现多次。筛选项按节点名去重
     （筛选本身就是按节点名匹配，跨主机同名节点会一起命中，行内会标出来源主机）。 */
  const nodeOptions = useMemo(() => {
    const names = Array.from(
      new Set((nodesQuery.data ?? []).map((n) => n.node)),
    ).sort();
    return [
      { label: t('guestList.allNodes'), value: '' },
      ...names.map((name) => ({ label: name, value: name })),
    ];
  }, [nodesQuery.data, t]);

  /* 面板登记的操作态：按「连接:节点/VMID」索引，列表行与占位行共用同一把键。
     接口已按 guest_type 区分返回，容器页也用同一份 —— 否则容器点完重启 / 关机
     看不到「重启中」「关机中」，只会在几秒后状态突跳。 */
  const operations = useMemo(
    () => operationsQuery.data?.items ?? NO_OPERATIONS,
    [operationsQuery.data],
  );
  const operationsByKey = useMemo(() => {
    const map = new Map<string, GuestOperation>();
    for (const op of operations) {
      map.set(`${op.connection_id ?? ''}:${op.node}/${op.vmid}`, op);
    }
    return map;
  }, [operations]);

  /* 出现过的「创建中」占位行（见 PLACEHOLDER_GRACE_MS）。
     记账用的 ref 声明在数据查询之前（见 placeholderMemory）。 */

  /* 清单 + 实时读数 + 操作态 + 创建中占位行。
     只替换真的变了的那几行，其余保持原对象引用 —— 表格的行是 memo 的，
     引用不变就不会白白重渲染一遍整页。断线时原样用轮询数据。 */
  const { guestRows, pendingCount } = useMemo(() => {
    const keyOf = (vm: { connection_id?: string; node: string; vmid: number }) =>
      `${vm.connection_id ?? ''}:${vm.node}/${vm.vmid}`;
    let rows = guestsQuery.data?.data ?? [];

    if (live.connected) {
      let patched = false;
      const next = rows.map((vm) => {
        const hit = live.guests[guestLiveKey(vm.connection_id, vm.node, vm.vmid)];
        if (!hit) return vm;
        const lock = hit.lock ?? undefined;
        /* 实时帧里的操作态 / 异常态：重启任务往往只活几秒，HTTP 轮询
           （默认 30 秒）抓不到，只有这条 3 秒一帧的通道能把它显示出来。
           ``?? undefined`` 是为了把帧里的 null（「确认没有」）落成「无值」。 */
        const operation = hit.operation ?? undefined;
        const operationStartedAt = hit.operation_started_at ?? undefined;
        const qmpstatus = hit.qmpstatus ?? undefined;
        if (
          hit.status === vm.status &&
          hit.cpu === vm.cpu &&
          hit.mem === vm.mem &&
          hit.maxmem === vm.maxmem &&
          hit.uptime === vm.uptime &&
          lock === vm.lock &&
          operation === vm.operation &&
          operationStartedAt === vm.operation_started_at &&
          qmpstatus === vm.qmpstatus
        ) {
          return vm;
        }
        patched = true;
        return {
          ...vm,
          status: hit.status ?? vm.status,
          cpu: hit.cpu ?? vm.cpu,
          maxcpu: hit.maxcpu ?? vm.maxcpu,
          mem: hit.mem ?? vm.mem,
          maxmem: hit.maxmem ?? vm.maxmem,
          uptime: hit.uptime ?? vm.uptime,
          lock,
          operation,
          operation_started_at: operationStartedAt,
          qmpstatus,
        };
      });
      if (patched) rows = next;
    }

    /* 已经在列表里的机器：把操作态挂上去。重启期间 PVE 的 status 仍是
       running，只有这一层能显示「重启中」。 */
    if (operationsByKey.size) {
      let patched = false;
      const next = rows.map((vm) => {
        const op = operationsByKey.get(keyOf(vm));
        if (!op) return vm;
        if (vm.operation === op.kind && vm.operation_started_at === op.started_at) {
          return vm;
        }
        patched = true;
        return { ...vm, operation: op.kind, operation_started_at: op.started_at };
      });
      if (patched) rows = next;
    }

    /* 还没出现在 PVE 列表里的创建操作：插一行占位。
       只在第一页、且没有筛选时插 —— 用户翻到第 2 页或正在搜别的机器时，
       突然多出一行不属于当前结果集的机器会更困惑。
       容器也要插（方案 A 起容器同样登记 creating）：解包系统模板要十几秒，
       这段时间列表里根本没有它，不插占位用户会以为下发失败。 */
    let pending: GuestOperation[] = [];
    const showPending =
      page === 1 &&
      statusFilter === 'all' &&
      !appliedSearch &&
      ownerFilter === 'all' &&
      !starredOnly;
    const livePlaceholders: VmSummary[] = [];
    if (showPending && operations.length) {
      const seen = new Set(rows.map(keyOf));
      pending = operations.filter(
        (op) =>
          op.kind === 'creating' &&
          /* 类型必须对得上：接口返回的是全部客户机，虚拟机页不能插容器的占位行
             （点进去会打到 /vms/{id} 上，而那台机器其实是 LXC）。缺字段时按
             虚拟机处理 —— 老后端的创建登记只有虚拟机。 */
          (op.guest_type === 'lxc') === isLxc &&
          !seen.has(`${op.connection_id ?? ''}:${op.node}/${op.vmid}`) &&
          (!connFilter || (op.connection_id ?? '') === connFilter) &&
          (!nodeFilter || op.node === nodeFilter),
      );
      for (const op of pending) {
        livePlaceholders.push({
          node: op.node,
          connection_id: op.connection_id,
          connection_name: op.connection_name,
          vmid: op.vmid,
          name: op.name || `${isLxc ? 'CT' : 'VM'} ${op.vmid}`,
          status: 'stopped',
          type: isLxc ? 'lxc' : 'qemu',
          template: false,
          created: Math.round(op.started_at) || null,
          operation: 'creating',
          operation_started_at: op.started_at,
        });
      }
    }

    /* 记账：刚出现的占位行记进记忆；真实行已经出现的（在任何位置，不限于第
       一页）立刻忘掉 —— 那说明资源视图已经对上了，占位行不再需要。 */
    const memory = placeholderMemory.current;
    const presentKeys = new Set(rows.map(keyOf));
    for (const key of [...memory.keys()]) {
      if (presentKeys.has(key)) memory.delete(key);
    }
    if (livePlaceholders.length) {
      const now = Date.now();
      for (const row of livePlaceholders) {
        memory.set(keyOf(row), {
          row,
          until: now + PLACEHOLDER_GRACE_MS,
        });
      }
    }

    /* 操作态撤了、真实行还没到：把记忆里的占位行继续摆出来，盖住那段空窗。
       这是「创建完成后整行闪没、要手动刷新才回来」的直接解法。 */
    const carried: VmSummary[] = [];
    if (showPending) {
      const now = Date.now();
      for (const [key, entry] of memory) {
        if (presentKeys.has(key)) continue;
        if (entry.until <= now) {
          memory.delete(key);
          continue;
        }
        /* 已经出现在 livePlaceholders 里的不要加两遍 */
        if (livePlaceholders.some((row) => keyOf(row) === key)) continue;
        /* 换了筛选范围（连接 / 节点）就别再摆不属于当前视图的行 */
        if (connFilter && (entry.row.connection_id ?? '') !== connFilter) continue;
        if (nodeFilter && entry.row.node !== nodeFilter) continue;
        carried.push(entry.row);
      }
    }

    if (livePlaceholders.length || carried.length) {
      rows = [...livePlaceholders, ...carried, ...rows];
      /* 有占位行在等真实行：让列表按 3 秒快刷（见 awaitingRealRowsUntil） */
      awaitingRealRowsUntil.current = Date.now() + PLACEHOLDER_GRACE_MS;
    } else if (memory.size === 0 && !livePlaceholders.length) {
      /* 没有任何占位行要等（也说明创建已完成 / 记录已过期）：恢复正常轮询间隔。
         只在记忆也空时清，避免「这轮因筛选没摆出来」把快刷误关掉。 */
      awaitingRealRowsUntil.current = 0;
    }

    return {
      guestRows: rows,
      pendingCount: livePlaceholders.length + carried.length,
    };
  }, [
    guestsQuery.data,
    live,
    operations,
    operationsByKey,
    placeholderMemory,
    isLxc,
    page,
    statusFilter,
    appliedSearch,
    ownerFilter,
    starredOnly,
    connFilter,
    nodeFilter,
  ]);
  /* 占位行不属于后端结果集，单独加进总数，否则页头会显示「共 0 台」却在下面
     列着一行「创建中」。 */
  const guestTotal =
    (guestsQuery.data?.total ?? guestRows.length - pendingCount) + pendingCount;


  /* 多台 PVE 合并展示时，不同主机的同名节点/VMID 会撞车，键里必须带连接。
     放在 filtered 之前：收藏筛选要用它，选择逻辑也用同一把键。 */
  const rowKeyOf = useCallback(
    (vm: VmSummary) => `${vm.connection_id ?? ''}:${vm.node}/${vm.vmid}`,
    [],
  );

  /* ---- 过滤 ----
     筛选与排序已经下沉到服务端（见 app/guestquery.py），这里拿到的就是当前页。
     保留 `filtered` 这个名字给选择 / 批量 / 计数用，但它的含义已经是「本页」。 */
  const filtered = guestRows;

  /* 「空表」有两种：本来就没有，和筛没了。后者要给一个一键清除筛选的出口，
     否则用户只能逐个回想自己点过哪些 chip。 */
  const hasActiveFilters = Boolean(
    search.trim() ||
      statusFilter !== 'all' ||
      ownerFilter !== 'all' ||
      starredOnly ||
      connFilter ||
      nodeFilter,
  );

  /* 搜索防抖：输入框立刻响应，请求等 300ms；清空时立即生效。 */
  useEffect(() => {
    if (!search.trim()) {
      setAppliedSearch('');
      return;
    }
    const timer = window.setTimeout(() => setAppliedSearch(search.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [search]);

  /* 任一筛选条件变化都回到第 1 页；否则会拿着第 5 页去查一个只有 2 页的结果集，
     用户看到一张空表还以为数据没了。 */
  useEffect(() => {
    setPage(1);
  }, [
    connFilter,
    nodeFilter,
    statusFilter,
    ownerFilter,
    starredOnly,
    appliedSearch,
    pageSize,
    serverSort.sort,
    serverSort.order,
  ]);

  /* 筛选条件变化 = 换了一个结果集：勾选只在当前筛选范围内成立，不清掉的话
     下一页的批量会悄悄带上旧筛选里的机器。**翻页不清** —— 选择跨页保留，
     这正是「选择全部匹配」和逐页勾选的共同前提。 */
  useEffect(() => {
    setSelected(new Map());
  }, [appliedSearch, statusFilter, ownerFilter, starredOnly, connFilter, nodeFilter]);

  /* ---- 选择 ----
     表头全选框只勾 / 取消**本页**；跨页勾选保留在 selected 里，操作条会
     单独说明「其中 N 台不在本页」，执行前再确认一次范围（见 runBulk）。
     创建中的占位行不是真实资源，不参与勾选与批量操作。 */
  const selectableRows = useMemo(
    () =>
      filtered.filter(
        (vm) => vm.operation !== 'creating' && vm.operation !== 'deleting',
      ),
    [filtered],
  );
  const allSelected =
    selectableRows.length > 0 &&
    selectableRows.every((vm) => selected.has(rowKeyOf(vm)));
  const someSelected = selectableRows.some((vm) => selected.has(rowKeyOf(vm)));
  const pageSelectedCount = selectableRows.reduce(
    (n, vm) => n + (selected.has(rowKeyOf(vm)) ? 1 : 0),
    0,
  );
  /* 不在当前页的已选台数：操作条据此把「看得见的」和「看不见的」分开说 */
  const offPageSelected = Math.max(0, selected.size - pageSelectedCount);

  const toggleAll = () => {
    setSelected((prev) => {
      const next = new Map(prev);
      if (allSelected) for (const vm of selectableRows) next.delete(rowKeyOf(vm));
      else for (const vm of selectableRows) next.set(rowKeyOf(vm), vm);
      return next;
    });
  };

  const toggleOne = (vm: VmSummary) => {
    const key = rowKeyOf(vm);
    setSelected((prev) => {
      const next = new Map(prev);
      if (next.has(key)) next.delete(key);
      else next.set(key, vm);
      return next;
    });
  };

  const clearSelection = useCallback(() => setSelected(new Map()), []);

  /* 「选择全部 M 台匹配」：按当前筛选条件分页取全，而不是只勾本页再宣称全选。
     后端单批最多 200 台，全选 3000 台若只动了看得见的那些，才是真正的事故。 */
  const selectAllMatching = useCallback(async () => {
    if (selectingAll) return;
    setSelectingAll(true);
    try {
      const base: GuestListQuery = {
        pageSize: MATCHING_PAGE_SIZE,
        connectionId: connFilter || undefined,
        status: statusFilter === 'all' ? '' : statusFilter,
        includeTemplates: false,
        owner: ownerFilter === 'unowned' ? 'unowned' : '',
        q: appliedSearch,
        refs: starredOnly
          ? [...pins.starredSet].length
            ? [...pins.starredSet]
            : ['-:-/0']
          : undefined,
        sort: serverSort.sort,
        order: serverSort.order,
        pins: pins.pinned,
        /* 这里只为拿到 node/vmid/name/type/状态等标识，不解析 IP：逐台问
           Guest Agent 在大集群上会把「全选」拖成几十秒。 */
        withIp: false,
        ...(isLxc ? {} : { type: 'qemu' as const }),
      };
      const collected = new Map<string, VmSummary>();
      let total = 0;
      /* 上限 100 页（5 万台）：服务端若忽略 page 参数，循环必须能停下来 */
      for (let p = 1; p <= 100; p += 1) {
        const res = isLxc
          ? await lxcApi.listPaged(nodeFilter || undefined, { ...base, page: p })
          : await vmsApi.listPaged(nodeFilter || undefined, { ...base, page: p });
        total = res.total ?? total;
        for (const vm of res.data) collected.set(rowKeyOf(vm), vm);
        /* 空页 / 取够总数 / 最后一页不满，三种情况都停。total 缺失（没有
           X-Total-Count 时）靠「不满一页」判断，不能拿 0 当已取全。 */
        if (res.data.length === 0) break;
        if (total > 0 && collected.size >= total) break;
        if (res.data.length < MATCHING_PAGE_SIZE) break;
      }
      setSelected(collected);
      if (collected.size < total) {
        toast.warning(
          t('guestList.selectAllPartial', {
            selected: collected.size,
            total,
            unit: L.unit,
          }),
        );
      }
    } catch (err) {
      toast.error(t('guestList.selectAllFailed'), errorMessage(err));
    } finally {
      setSelectingAll(false);
    }
  }, [
    selectingAll,
    connFilter,
    statusFilter,
    ownerFilter,
    appliedSearch,
    starredOnly,
    pins.starredSet,
    pins.pinned,
    serverSort,
    isLxc,
    nodeFilter,
    rowKeyOf,
    toast,
    t,
    L.unit,
  ]);

  /* 选择里存的就是整行，直接展开即可；不再从本页 rows 里反查 —— 那样跨页的
     勾选会在翻页后凭空消失。 */
  const selectedGuests = useMemo(() => [...selected.values()], [selected]);
  /* 只勾一台 = 单机操作：批量条上的文案 / 弹窗标题不能再说「批量」，否则
     用户只是选了一台机器，看到的却全是批量流程的措辞。 */
  const singleSelected = selectedGuests.length === 1;

  /* 批量迁移的目标节点：只保留「选中这些机器所在集群」的节点（取交集）。
     跨集群的批量迁移本身没有合法目标 —— PVE 的迁移只能在同一个集群里换节点，
     把所有连接的节点混在一起只会让用户选到一堆注定失败的选项（见 utils/clusterNodes）。
     交集为空时弹窗会显示「没有可迁移的目标节点」，比让人试一次再吃报错清楚。 */
  const bulkMigrateNodes = useMemo(() => {
    const rows = nodesQuery.data ?? [];
    const clusters = new Set(
      selectedGuests.map((vm) => String(vm.connection_id ?? '')),
    );
    if (clusters.size === 0) return [];
    let names: Set<string> | null = null;
    for (const cid of clusters) {
      const ofCluster = new Set(
        rows
          .filter((n) => String(n.connection_id ?? '') === cid)
          .map((n) => n.node),
      );
      /* 参数类型必须显式写出来：TypeScript 7 推断 filter 的重载时会把回调参数
         算成 never（报「'(name: never) => boolean' 不能赋给 '(value: string)
         => unknown'」），而 [...names] 明明已经是 string[]。补上 (name: string)
         就好 —— 运行期没有任何变化，别为了「简洁」把它删回去。 */
      names = names
        ? new Set([...names].filter((name: string) => ofCluster.has(name)))
        : ofCluster;
      if (names.size === 0) break;
    }
    return [...(names ?? [])].sort();
  }, [nodesQuery.data, selectedGuests]);

  /* ---- 刷新 ----
     两个列表是独立缓存，这里始终把 ['vms'] 与 ['lxc'] 一起失效：
     电源 / 克隆等动作在两边都可能改到对方列表里的行（例如容器页操作，
     虚拟机页的统计数字也会变），只刷自己这一份会留下过期数据。

     额度那两份也要一起失效，**这是「删了机器额度却没恢复」的元凶**：
     用量是从「归属表 ∩ PVE 实时清单」现算的，后端每次都会给对的数；但
     额度查询带 30 秒 staleTime，删除后没有任何东西去作废它，于是胶囊上
     一直挂着删除前的已用数，看着就像额度根本没还回来。
       * ['quota'] —— 「我的额度」（GET /quota/me）
       * ['guests'] —— 列表页顶部那份全局台数读数 */
  const invalidateGuests = useCallback(
    (guest?: VmSummary) => {
      void queryClient.invalidateQueries({ queryKey: ['vms'] });
      void queryClient.invalidateQueries({ queryKey: ['lxc'] });
      void queryClient.invalidateQueries({ queryKey: ['cluster'] });
      void queryClient.invalidateQueries({ queryKey: ['quota'] });
      void queryClient.invalidateQueries({ queryKey: ['guests'] });
      if (guest) {
        void queryClient.invalidateQueries({
          queryKey: [isLxc ? 'lxc' : 'vm', guest.node, guest.vmid],
        });
      }
    },
    [queryClient, isLxc],
  );

  /* 勾了「接入安全管控」的虚拟机在**创建那一刻**就登记成了受管主机（见
     backend/app/routers/vms._register_managed），于是「端口进程 / 安全基线 /
     SSH 安全」三页的主机清单与全平台总览都会多出一台。

     但那两页的总览不是现成数据：前端有 5 分钟 staleTime、后端还有 2 分钟巡检
     缓存（见 app.reportcache），不失效的话，刚纳管的机器会「看不见」几分钟 ——
     用户只会以为面板下发的虚拟机没被纳管。这里一并作废，让它们重新取一次。 */
  const invalidateSecurityViews = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['ports'] });
    void queryClient.invalidateQueries({ queryKey: ['baseline'] });
    void queryClient.invalidateQueries({ queryKey: ['ssh'] });
    /* 登录审计的主机下拉也是同一份受管主机清单（见 backend/app/routers/
       hostaudit.py 的 /hosts）；删除机器后不失效的话，下拉里还会留着它。 */
    void queryClient.invalidateQueries({ queryKey: ['host-audit'] });
  }, [queryClient]);

  /* ---- 批量操作后的短时高频刷新 ----
     批量启停一次打十几台，PVE 侧是每台一个任务、关机可能跑上一分钟；列表本身
     按「数据刷新间隔」轮询（默认 30 秒），这期间界面几乎不动，用户不知道做到
     第几台了。操作后开一个 45 秒的小窗口，每 3 秒对一次账，到点自动停 ——
     比全局调快轮询省得多，也不会影响其他页面。 */
  const burstTimer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (burstTimer.current) window.clearInterval(burstTimer.current);
    },
    [],
  );
  const startBurst = useCallback(() => {
    if (burstTimer.current) window.clearInterval(burstTimer.current);
    const stopAt = Date.now() + 45_000;
    burstTimer.current = window.setInterval(() => {
      if (Date.now() > stopAt) {
        if (burstTimer.current) window.clearInterval(burstTimer.current);
        burstTimer.current = null;
        return;
      }
      void queryClient.invalidateQueries({ queryKey: [isLxc ? 'lxc' : 'vms'] });
      void queryClient.invalidateQueries({ queryKey: ['cluster'] });
    }, 3_000);
  }, [queryClient, isLxc]);

  const doPower = useCallback(
    async (
      vm: VmSummary,
      action: 'start' | 'stop' | 'shutdown' | 'reboot' | 'suspend',
    ) => {
      /* 按**具体权限**判，不按角色粗判：自定义角色（角色名不是 operator）完全
         可能有 power 权限，用 canWrite 会把它们一律当成只读 —— 表现就是「明明勾了
         电源权限，点下去却提示权限不足」。容器对应 ct.power。 */
      if (!hasPermission(`${permPrefix}.power`)) {
        toast.warning(t('guestList.noPermission'), t('guestList.powerDenied'));
        return;
      }
      /* 关机 / 停止 / 重启先确认一次：列表里这三个图标紧挨着，误点一下机器就断
         了服务。启动不拦 —— 它没有这个风险，多一步反而碍事。 */
      if (isDestructivePower(action)) {
        const ok = await confirmPower(
          powerConfirmOptions(t, action, vm, isLxc ? 'lxc' : 'qemu'),
        );
        if (!ok) return;
      }
      const labels: Record<typeof action, MessageKey> = {
        start: 'power.start',
        stop: 'power.stop',
        shutdown: 'power.shutdown',
        reboot: 'power.reboot',
        suspend: 'power.suspend',
      };
      /* 打点必须早于请求：真正要覆盖的是「请求发出到后端登记完成」这段空窗 */
      markAction();
      // 容器与虚拟机是两套 PVE 端点，按类型分派
      const call: Record<typeof action, () => Promise<{ task?: string }>> = {
        start: () => guestPower.start(vm),
        stop: () => guestPower.stop(vm),
        shutdown: () => guestPower.shutdown(vm, 60, false),
        reboot: () => guestPower.reboot(vm),
        suspend: () => guestPower.suspend(vm),
      };

      try {
        await runner.run(call[action](), {
          title: t('guestList.powerTask', {
            action: t(labels[action]),
            name: vm.name || vm.vmid,
          }),
          node: vm.node,
          invalidate: [
            ['vms'],
            ['lxc'],
            [isLxc ? 'lxc' : 'vm', vm.node, vm.vmid],
            ['cluster'],
          ],
        });
      } catch {
        /* toast 已提示 */
      }
    },
    [hasPermission, permPrefix, runner, toast, isLxc, t, confirmPower, markAction],
  );

  /* ---- 确认批量操作范围 ----
     执行前把「动哪些机器」逐台摆出来：名称、类型、当前状态、所属分组。
     选择跨页保留之后，批量条上的台数只是数字，用户点「关机」时必须能核对
     另外 30 台是谁 —— 所以本页可见 / 其他页要分开列。只有勾选超过一台才算
     批量；单台走单机确认，不显示这一步。 */
  const confirmBulkScopeFor = useCallback(
    async (action: BulkAction): Promise<boolean> => {
      const targets = selectedGuests;
      if (targets.length === 0) return false;
      /* 只勾了一台时不弹「确认批量操作范围」：范围清单是给「看不见的另外几台」
         核对用的，单台没有这个歧义。电源类动作改由单机确认兜住（见 askBulkPower），
         其余动作本来就有自己的参数 / 结果对话框。 */
      if (targets.length === 1) return true;

      const pageKeys = new Set(filtered.map(rowKeyOf));
      const byLocation = (a: VmSummary, b: VmSummary) =>
        (a.connection_name || a.connection_id || '').localeCompare(
          b.connection_name || b.connection_id || '',
        ) ||
        a.node.localeCompare(b.node) ||
        a.vmid - b.vmid;
      const here = targets
        .filter((vm) => pageKeys.has(rowKeyOf(vm)))
        .sort(byLocation);
      const away = targets
        .filter((vm) => !pageKeys.has(rowKeyOf(vm)))
        .sort(byLocation);
      /* 多连接合并展示时同名节点 / VMID 会撞车：只有真的跨连接才多显示一列 */
      const showConn = new Set(targets.map((vm) => vm.connection_id ?? '')).size > 1;

      /* 状态分布是「影响范围」里最该先看的一行：关机 / 重启只对运行中的机器
         有实际影响，停止对已关机的机器也不会丢数据。 */
      const running = targets.filter((vm) => isRunning(vm.status)).length;
      const stopped = targets.filter((vm) => vm.status === 'stopped').length;
      const other = targets.length - running - stopped;

      const impact: { tone: 'info' | 'warning' | 'danger'; text: string } =
        action === 'start'
          ? { tone: 'info', text: t('guestList.bulkScopeImpactStart') }
          : action === 'shutdown'
            ? { tone: 'danger', text: t('guestList.bulkScopeImpactShutdown') }
            : action === 'stop'
              ? { tone: 'danger', text: t('guestList.bulkScopeImpactStop') }
              : action === 'reboot'
                ? { tone: 'warning', text: t('guestList.bulkScopeImpactReboot') }
                : {
                    tone: 'info',
                    text: t('guestList.bulkScopeImpactGeneric', {
                      action: t(bulkActionKey(action)),
                    }),
                  };

      return confirmBulkScope({
        title: t('guestList.bulkScopeTitle'),
        /* 要放机器清单，sm（460px）太窄；md 能一行放下名称 + 类型/状态/分组 */
        size: 'md',
        /* 危险按钮只表示「这一步有代价」；影响面由下面的清单与提示说清，
           不再套一层通用的「不可撤销」文案（见 ConfirmDialog 的 irreversible）。 */
        danger: action === 'stop' || action === 'shutdown',
        irreversible: false,
        message: (
          <div className="bulk-scope">
            <p className="bulk-scope-lead">
              {t('guestList.bulkScopeLead', {
                count: targets.length,
                unit: L.unit,
                action: t(bulkActionKey(action)),
              })}
            </p>
            <Notice tone={impact.tone}>{impact.text}</Notice>
            <div className="bulk-scope-stats">
              <span className="bulk-scope-stat">
                {t('guestList.bulkScopeStatTotal', {
                  count: targets.length,
                  unit: L.unit,
                })}
              </span>
              {running > 0 ? (
                <span className="bulk-scope-stat">
                  {t('guestList.bulkScopeStatRunning', { count: running })}
                </span>
              ) : null}
              {stopped > 0 ? (
                <span className="bulk-scope-stat">
                  {t('guestList.bulkScopeStatStopped', { count: stopped })}
                </span>
              ) : null}
              {other > 0 ? (
                <span className="bulk-scope-stat">
                  {t('guestList.bulkScopeStatOther', { count: other })}
                </span>
              ) : null}
              {away.length > 0 ? (
                <span className="bulk-scope-stat">
                  {t('guestList.bulkScopePageLine', {
                    page: here.length,
                    unit: L.unit,
                  })}
                </span>
              ) : null}
              {away.length > 0 ? (
                <span className="bulk-scope-stat is-away">
                  {t('guestList.bulkScopeAwayLine', {
                    other: away.length,
                    unit: L.unit,
                  })}
                </span>
              ) : null}
            </div>
            <BulkScopeMachineList
              here={here}
              away={away}
              showConn={showConn}
              prefix={meta.codePrefix}
              unit={L.unit}
            />
            {away.length > 0 ? (
              <p className="bulk-scope-note">{t('guestList.bulkScopeTail')}</p>
            ) : null}
          </div>
        ),
        confirmText: t('guestList.bulkScopeConfirm', {
          count: targets.length,
          unit: L.unit,
        }),
      });
    },
    [selectedGuests, filtered, rowKeyOf, confirmBulkScope, t, L.unit, meta.codePrefix],
  );

  /* ---- 批量操作 ----
     交给后端逐台执行并逐台回报（目标多时分段顺序提交）：
     * 前端逐台循环会把 N 台变成 N 次往返 + N 个 toast，中途失败也说不清动了几台；
     * 归属校验、按目标解析 PVE 连接这些只能在服务端做（前端拿不到全部连接信息）；
     * 后端返回逐台清单，失败的留在选择里，可以「仅重试失败的」。

     结果的提示口径：
     * 勾选 ≥2 台才算批量 —— 弹「批量…完成」toast + 逐台结果面板；
     * 只勾 1 台时按单机操作说话，只给一条普通成功 / 失败 toast，不出现「批量」字样。

     执行前的范围确认：
     * 勾选超过一台的批量动作（电源、打标签、改配、迁移、快照、指派…）都先
       确认范围；只有单台（走单机确认 / 各自的参数对话框）、「仅重试失败项」
       和删除走各自的既有确认；
     * 单批上限 200（见 schemas.BulkRequest），更大的范围分段顺序执行，
       逐段累计结果、显示进度，最后仍然是一张逐台清单。 */
  const runBulk = useCallback(
    async (
      action: BulkAction,
      params?: BulkParams,
      opts?: { skipScopeConfirm?: boolean },
    ) => {
      const targets = selectedGuests;
      if (targets.length === 0) return;

      if (!opts?.skipScopeConfirm) {
        const ok = await confirmBulkScopeFor(action);
        if (!ok) return;
      }

      setPendingAction(true);
      lastBulkParams.current = params;
      /* 批量电源 / 删除同样要进入快刷：一次勾几台点重启时，后端已经登记了
         「重启中」（见 app/bulk.py），但若还按 30 秒轮询，任务早就结束了 */
      markAction();
      const chunks = Math.ceil(targets.length / BULK_CHUNK_SIZE);
      setBulkProgress(chunks > 1 ? { done: 0, total: targets.length } : null);
      const merged: BulkResponse = {
        action,
        total: 0,
        ok: 0,
        failed: 0,
        results: [],
      };
      try {
        for (let i = 0; i < targets.length; i += BULK_CHUNK_SIZE) {
          const chunk = targets.slice(i, i + BULK_CHUNK_SIZE);
          try {
            const res = await vmsApi.bulk({
              action,
              // type 带上就省掉后端一轮探测
              targets: chunk.map((vm) => ({
                node: vm.node,
                vmid: vm.vmid,
                type: guestTypeOf(vm),
                name: vm.name,
              })),
              params,
            });
            merged.total += res.total;
            merged.ok += res.ok;
            merged.failed += res.failed;
            merged.results.push(...res.results);
          } catch (err) {
            /* 一段请求整体失败（网络 / 连接级错误）不该让后面几段跟着不算：
               把这一段逐台记成失败，继续跑剩下的。 */
            const message = errorMessage(err);
            for (const vm of chunk) {
              merged.results.push({
                node: vm.node,
                vmid: vm.vmid,
                name: vm.name ?? '',
                type: guestTypeOf(vm),
                ok: false,
                task: null,
                error: message,
              });
            }
            merged.total += chunk.length;
            merged.failed += chunk.length;
          }
          setBulkProgress({
            done: Math.min(i + chunk.length, targets.length),
            total: targets.length,
          });
        }
        /* 单台不算「批量」：不弹逐台结果面板，也不说「批量…完成」，按行内操作的
           口径只给一条普通成功 / 失败提示；多台才走批量结果清单。 */
        const single = targets.length === 1;
        if (single) setBulkResult(null);
        else setBulkResult(merged);

        // 失败的留在选择里，方便直接重试；全成功才清空
        if (merged.failed === 0) {
          setSelected(new Map());
          toast.success(
            single
              ? t('task.succeeded', { title: t(bulkActionKey(action)) })
              : t('guestList.bulkDone', { action: t(bulkActionKey(action)) }),
            single
              ? undefined
              : t('guestList.bulkProcessed', { count: merged.ok, unit: L.unit }),
          );
        } else {
          /* 逐台结果里没有 connection_id：按 node/vmid/type 找回原行，
             多台 PVE 撞号时宁可多留一台（重试最多再失败一次），也不漏。 */
          const failedRows = new Map<string, VmSummary>();
          for (const r of merged.results) {
            if (r.ok) continue;
            const hit = targets.find(
              (vm) =>
                vm.node === r.node &&
                vm.vmid === r.vmid &&
                (!r.type || guestTypeOf(vm) === r.type),
            );
            if (hit) failedRows.set(rowKeyOf(hit), hit);
          }
          setSelected(failedRows);
          if (single) {
            const failedItem = merged.results.find((r) => !r.ok);
            toast.error(
              t('task.failed', { title: t(bulkActionKey(action)) }),
              failedItem?.error ?? undefined,
            );
          }
        }
        invalidateGuests();
        /* 删除会连同这些机器的置顶 / 收藏一起清掉（见后端 prefs.forget_guest_refs）。
           本页内存里那份偏好还在，不重读的话，紧接着新建的同号机器会「自带星标」。 */
        if (action === 'delete' && merged.ok > 0) {
          void pins.reload();
          /* 受管主机（SSH 安全 / 端口进程 / 安全基线 / 登录审计）里的那一行
             也随删除一起清掉了，让这四页立刻重取，而不是等下次 staleTime。 */
          invalidateSecurityViews();
        }
        /* 逐台任务是异步的：让列表在这几十秒里跟着进度动（见 startBurst） */
        startBurst();
      } finally {
        setBulkProgress(null);
        setPendingAction(false);
      }
    },
    [
      selectedGuests,
      confirmBulkScopeFor,
      rowKeyOf,
      invalidateGuests,
      invalidateSecurityViews,
      startBurst,
      toast,
      t,
      L.unit,
      pins.reload,
      markAction,
    ],
  );

  /* 只导出勾选的机器：refs 就是选中 Map 的键（连接:节点/VMID），后端按白名单
     过滤后再走同一套归属隔离。走 blob 下载而不是 window.open —— 跨页全选可能
     上千台，URL 会被截断，且参数不合法时后端回 422，需要提示而不是空白页。 */
  const exportSelected = useCallback(async () => {
    if (selected.size === 0 || exportingSelected) return;
    if (selected.size > EXPORT_SELECTED_MAX) {
      toast.error(
        t('guestList.exportSelectedTooMany', { max: EXPORT_SELECTED_MAX }),
      );
      return;
    }
    setExportingSelected(true);
    try {
      await exportSelectedVms([...selected.keys()], { type: kind });
      toast.success(
        t('guestList.exportSelectedDone', { count: selected.size, unit: L.unit }),
      );
    } catch (err) {
      toast.error(t('guestList.exportSelectedFailed'), errorMessage(err));
    } finally {
      setExportingSelected(false);
    }
  }, [selected, exportingSelected, kind, toast, t, L.unit]);

  /* 批量电源操作：先核对范围（与批量启动同一步骤），强制停止再补一道最终确认。
     一次点击打的是勾选里的每一台，代价比单台大得多，所以不能只靠批量条上的
     台数判断影响面。
     只勾了一台时不算批量：不弹范围清单，按单机电源按钮的口径点名确认这一次
     动作（仍然是关机 / 停止 / 重启前拦一道，不会直接执行）。 */
  const askBulkPower = useCallback(
    async (action: DestructivePower) => {
      const count = selectedGuests.length;
      if (count === 0) return;
      if (count === 1) {
        const ok = await confirmPower(
          powerConfirmOptions(t, action, selectedGuests[0], isLxc ? 'lxc' : 'qemu'),
        );
        if (!ok) return;
        await runBulk(action, undefined, { skipScopeConfirm: true });
        return;
      }
      /* 第一步：逐台列出会被操作的机器（名称 / 类型 / 状态 / 分组） */
      if (!(await confirmBulkScopeFor(action))) return;
      /* 第二步：强制停止 = 直接断电，未落盘的数据会丢 —— 范围确认之后再要
         一次明确的「确认执行」，避免在清单里扫一眼就误点。 */
      if (action === 'stop') {
        const ok = await confirmPower(
          bulkPowerConfirmOptions(t, action, count, L.unit, L.noun),
        );
        if (!ok) return;
      }
      await runBulk(action, undefined, { skipScopeConfirm: true });
    },
    [
      selectedGuests,
      confirmBulkScopeFor,
      confirmPower,
      isLxc,
      t,
      L.unit,
      L.noun,
      runBulk,
    ],
  );

  /* 只重跑上一次批量里失败的那几台：此时选择已被换成失败清单 */
  const retryFailed = useCallback(() => {
    if (!bulkResult) return;
    void runBulk(bulkResult.action, lastBulkParams.current, {
      skipScopeConfirm: true,
    });
  }, [bulkResult, runBulk]);

  /* ---- 单机删除 ---- */
  const confirmDelete = async () => {
    const vm = deleteTarget;
    if (!vm) return;
    /* 兜一道：隔离中的机器不发删除请求（弹窗已改成引导去解除隔离，这里防缓存
       数据滞后 —— 列表刚被远程隔离时,行上的 isolated 仍是旧值）。 */
    if (vm.isolated) {
      toast.error(
        t('guestList.deleteIsolatedTitle', { noun: L.noun }),
        t('guestList.deleteIsolatedTail'),
      );
      return;
    }
    setPendingAction(true);
    /* 删除同样是异步任务：行要等销毁任务结束才消失，这段时间必须快刷 */
    markAction();
    try {
      await runner.run(guestsApi.remove(vm), {
        title: t('guestList.deleteTask', { name: vm.name || vm.vmid }),
        node: vm.node,
        /* 额度两份必须一起作废：机器没了，名下用量要立刻降下来。
           漏掉它们就会出现「删除成功、额度不动」的观感（见 invalidateGuests）。 */
        invalidate: [
          ['vms'],
          ['lxc'],
          ['cluster'],
          ['storages'],
          ['quota'],
          ['guests'],
          /* 这台机器若登记成了受管主机，后端已把四套安全数据一并清掉；前端
             这几页的查询仍缓存着旧清单，不失效就会在删除后继续显示它。 */
          ['ports'],
          ['baseline'],
          ['ssh'],
          ['host-audit'],
        ],
        destructive: true,
      });
      setDeleteTarget(null);
      /* 从批量条点进来的那台也要从选择里摘掉，否则画面上留着一台已经不存在的
         机器，下一次批量操作还会把它算进去。 */
      setSelected((prev) => {
        const key = rowKeyOf(vm);
        if (!prev.has(key)) return prev;
        const next = new Map(prev);
        next.delete(key);
        return next;
      });
    } catch {
      /* toast 已提示 */
    } finally {
      setPendingAction(false);
    }
  };

  const confirmBulkDelete = async () => {
    setBulkDelete(false);
    /* 删除确认框里已经写了台数，不再叠一层范围确认 */
    await runBulk('delete', { purge: true }, { skipScopeConfirm: true });
  };

  /* ---- 改名 ----
     放在列表页而不是只留在详情页：按规范批量重命名时，用户是在列表里扫着改的，
     每台都要点进详情再点回列表，二十台就是四十次跳转。 */
  const openRename = (vm: VmSummary) => {
    setRenameTarget(vm);
    setRenameDraft(vm.name ?? '');
  };

  const saveRename = async () => {
    const vm = renameTarget;
    if (!vm) return;
    const name = renameDraft.trim();
    /* 名称按 DNS 名称规则先在前端挡住：PVE 只会回一句技术性的
       「value does not look like a valid DNS name」。这里说明规则，并把
       自动规范化后的示例回填，用户改一下就能提交。 */
    if (!name) {
      toast.warning(
        t('guestList.nameRequired'),
        t('guestList.nameRequiredHint', { code: meta.codePrefix, vmid: vm.vmid }),
      );
      return;
    }
    if (name.length > 63) {
      toast.warning(t('guestList.nameTooLong'), t('guestList.nameTooLongHint'));
      return;
    }
    if (!isValidGuestName(name)) {
      const suggestion = suggestGuestName(
        name,
        `${isLxc ? 'ct' : 'vm'}-${vm.vmid}`,
      );
      toast.warning(
        t('guestList.nameInvalid'),
        t('guestList.nameInvalidHint', { name, suggestion }),
      );
      setRenameDraft(suggestion);
      return;
    }
    if (name === (vm.name ?? '')) {
      setRenameTarget(null);
      return;
    }
    setRenameBusy(true);
    try {
      await runner.run(guestsApi.rename(vm, name), {
        title: t('guestList.renameTask', { name }),
        node: vm.node,
        invalidate: [
          ['vms'],
          ['lxc'],
          [isLxc ? 'lxc' : 'vm', vm.node, vm.vmid],
          ['vm-meta'],
          // 虚拟机改名会一并同步「SSH 安全 / 端口进程 / 安全基线 / 登录审计」里的受管主机名
          ...(isLxc ? [] : [['ssh'], ['ports'], ['baseline'], ['host-audit']]),
        ],
      });
      setRenameTarget(null);
    } catch {
      /* toast 已提示 */
    } finally {
      setRenameBusy(false);
    }
  };

  /* 输入时就把格式问题显示在输入框下面，不必等点了保存才看到。 */
  const renameNameError = (value: string): string => {
    const name = value.trim();
    if (!name || isValidGuestName(name)) return '';
    return t('guestList.nameInvalidInline', {
      name,
      suggestion: suggestGuestName(name, `${isLxc ? 'ct' : 'vm'}-${renameTarget?.vmid ?? ''}`),
    });
  };

  /* ---- 备注（手动 IP + 系统标识 + 来源模板） ---- */
  const openIpEditor = (vm: VmSummary) => {
    setIpTarget(vm);
    setIpDraft(manualIpOf(vm));
    setOsDraft(metaOsOf(vm)?.key ?? '');
    const linked = metaTemplateOf(vm);
    setTemplateDraft(linked ? `${linked.node}|${linked.vmid}` : '');
  };

  const saveManualIp = async () => {
    const vm = ipTarget;
    if (!vm) return;
    const ip = ipDraft.trim();
    // 只做「看着像个地址」的轻校验：这里存的是备注性质的展示值，
    // 过严的规则会把 IPv6、带掩码、主机名这些合法写法挡在外面。
    if (ip && (/\s/.test(ip) || ip.length > 64)) {
      toast.warning(t('guestList.ipInvalid'), t('guestList.ipInvalidHint'));
      return;
    }
    /* 来源模板：弹窗里没选（草稿为空）= 解除关联，所以三个字段总是显式传。
       后端把「节点 + VMID」当作定位依据，名字只是存档 —— 模板日后改名 / 删除，
       这里仍然显示当初关联的是哪一张。存档里那张不在当前清单里时（模板已删）
       从 archivedTemplate 取名字，不能因为查不到就把它抹掉。 */
    const picked =
      templateOptions.find((c) => c.value === templateDraft) ??
      (archivedTemplate &&
      templateDraft === `${archivedTemplate.node}|${archivedTemplate.vmid}`
        ? archivedTemplate
        : null);
    setIpBusy(true);
    /* 「没读到」不等于「要清空」。
       `os` / `template_*` 在后端是「传了就覆盖」，而这个弹窗的草稿来自
       `metaOsOf(vm)` / `metaTemplateOf(vm)` —— 隔离期间机器关着、快照上锁、
       或列表刚刷新导致条目暂时读不到时，草稿是空的；此时若照旧把空串提交上去，
       已有的系统标识与关联模板就会被**静默清掉**，解隔离 / 重启也回不来。
       所以只在用户真的改过时才提交这几个字段（后端语义：省略 = 保持原值）。 */
    const currentOs = metaOsOf(vm)?.key ?? '';
    const currentTemplate = (() => {
      const linkedNow = metaTemplateOf(vm);
      return linkedNow ? `${linkedNow.node}|${linkedNow.vmid}` : '';
    })();
    try {
      await vmMetaApi.save({
        node: vm.node,
        vmid: vm.vmid,
        connection_id: vm.connection_id ?? null,
        // 容器的归属与权限都在 ct 侧，后端靠这个字段选对那一套
        type: isLxc ? 'lxc' : 'qemu',
        ip,
        ...(osDraft !== currentOs ? { os: osDraft } : {}),
        ...(templateDraft !== currentTemplate
          ? {
              template_node: picked?.node ?? '',
              template_vmid: picked?.vmid ?? null,
              template_name: picked?.name ?? '',
            }
          : {}),
      });
      await queryClient.invalidateQueries({ queryKey: ['vm-meta'] });
      toast.success(
        t('guestList.metaSaved'),
        ip ? `${vm.name || vm.vmid} → ${ip}` : t('guestList.ipFallback'),
      );
      setIpTarget(null);
    } catch (err) {
      toast.error(t('guestList.saveFailed'), errorMessage(err));
    } finally {
      setIpBusy(false);
    }
  };

  /* ---- 表格列 ----
     列清单在这里声明一次，「列设置」齿轮会据此渲染勾选项：
     表头是纯文本的列直接复用表头当菜单名，全选框（ReactNode）与操作列必须
     显式补 label / locked —— 前者念不出名字，后者被隐藏就再也删不了机器。 */
  const columns: Array<Column<VmSummary>> = [
    {
      key: 'select',
      label: t('guestList.colSelect'),
      locked: true,
      header: (
        <Checkbox
          checked={allSelected}
          indeterminate={!allSelected && someSelected}
          onChange={toggleAll}
          /* 表头只负责本页：「全选」在这种分页列表里就是误导 —— 用户点了它、
             看到 10 台被勾上，就以为 3000 台都选了。跨页 / 全选匹配的入口
             在下方操作条，写清台数再执行。 */
          aria-label={t('guestList.selectPage', {
            count: selectableRows.length,
            unit: L.unit,
          })}
          title={t('guestList.selectPageHint', {
            count: selectableRows.length,
            unit: L.unit,
          })}
        />
      ),
      width: 44,
      render: (vm) => (
        <span onClick={(e) => e.stopPropagation()}>
          <Checkbox
            checked={selected.has(rowKeyOf(vm))}
            onChange={() => toggleOne(vm)}
            disabled={
              vm.operation === 'creating' || vm.operation === 'deleting'
            }
            aria-label={t('guestList.selectOne', { name: vm.name || vm.vmid })}
          />
        </span>
      ),
    },
    {
      key: 'name',
      header: t('guestList.name'),
      /* 名称列放在最前（紧跟全选框）：它是每一行的身份标识，读列表先认名字。
         其余列都写死了宽度，名称列不写就会独占全部剩余空间，
         宽屏下被撑得很长；给一个上限后超出部分由 truncate 省略。
         178 = 原来的 160 + 改名按钮所占的宽度：按钮是 flex-shrink:0 的，
         不补回来的话名字会比加按钮之前更早被省略。 */
      /* 206 → 224：已收藏的行名称后面会有星标按钮（约 22px），名称前还可能
         多一枚图钉（约 14px）。按最宽的那一行留位，名字才不会提前被省略。 */
      width: 224,
      render: (vm) => {
        const ref = rowKeyOf(vm);
        const pinned = pins.isPinned(ref);
        const starred = pins.isStarred(ref);
        return (
        <div className="vm-name-cell">
          {/* 名称与改名按钮单独包一层横向行：.vm-name-cell 是纵向布局
              （名称在上、徽标在下），按钮直接放进去会掉到第二行，
              看起来像是在修饰下面那串徽标而不是名字。 */}
          <span className="vm-name-line">
            {/* 图钉标记：告诉人「它为什么排在最前面」。不可点 —— 取消置顶走菜单，
                行内再给一个可点图标会让名称区挤成一排按钮。 */}
            {pinned ? (
              <span className="vm-pin-mark" title={t('guestList.pinnedTitle')}>
                <IconPin size={12} />
              </span>
            ) : null}
            <span
              className="fw-500 vm-name-text"
              title={vm.name || `${meta.codePrefix} ${vm.vmid}`}
            >
              {vm.name || `${meta.codePrefix} ${vm.vmid}`}
            </span>
            {/* 星标：只有**已收藏**的行才画这颗星。收藏是个人偏好，不跟机器权限
                走 —— 只读账号一样可以把常看的几台标出来，这正是收藏的用处。
                未收藏时不出现空星（每行一颗灰星太吵），收藏入口在「更多操作」里。
                已收藏的星可直接点掉，等于取消收藏。 */}
            {starred ? (
              <IconButton
                label={t('guestList.unstarAria', { name: vm.name || vm.vmid })}
                className="vm-star-btn is-starred"
                onClick={(e) => {
                  e.stopPropagation();
                  pins.toggleStar(ref);
                }}
              >
                <IconStar size={13} filled />
              </IconButton>
            ) : null}
            {/* 就地改名：编辑入口贴着被编辑的对象，比塞进「更多」菜单更好找。
                模板不给入口 —— 模板名改动会牵连克隆来源，属于要谨慎对待的操作。 */}
            {canConfig && !vm.template ? (
              <IconButton
                label={t('guestList.renameAria', { name: vm.name || vm.vmid })}
                onClick={(e) => {
                  e.stopPropagation();
                  openRename(vm);
                }}
              >
                <IconEdit size={13} />
              </IconButton>
            ) : null}
          </span>
          {vm.template ? (
            <Badge variant="accent" size="sm">
              {t('guestList.status.template')}
            </Badge>
          ) : null}
          {/* 隔离标记（应急响应页登记过的隔离动作）：网络已被切断、处于取证状态，
              删除前必须先解除隔离 —— 见下面的删除确认分支。 */}
          {vm.isolated ? (
            <Badge variant="danger" size="sm" title={t('guestList.isolatedTitle')}>
              {t('guestList.isolated')}
            </Badge>
          ) : null}
          {/* 代管标记：这台不是我的，但由我日常运维（能操作、不能改派）。
              只看自己机器的人拿不到 ``owner``，没有这枚标记就会误以为机器归自己。 */}
          {vm.steward && vm.steward === user?.username ? (
            <Badge variant="info" size="sm" title={t('guestList.stewardBadgeTitle')}>
              {t('guestList.stewardBadge')}
            </Badge>
          ) : null}
          {vm.lock ? (
            <Badge
              variant="warning"
              size="sm"
              title={t('guestList.lockTitle', { lock: vm.lock })}
            >
              {t('guestList.locked')}
            </Badge>
          ) : null}
        </div>
        );
      },
      sortable: true,
      sortValue: (vm) => vm.name ?? '',
    },
    {
      key: 'status',
      header: t('guestList.colStatus'),
      width: 128,
      render: (vm) => {
        /* 面板发起的操作优先显示：重启期间 PVE 的 status 仍是 running，
           只看 status 的话用户点完重启看不到任何变化。操作态覆盖
           starting / stopping / rebooting / creating，其余仍按 PVE 状态显示。 */
        const status = vm.operation
          ? operationMeta(vm.operation, vm.operation_started_at, t)
          : vmStatusMeta(vm.status, t);
        /* PVE 在任务进行中只挂 ``lock``，``status`` 往往还是 running（关机要等
           QEMU 真正退出）。不把锁画出来，用户点完关机就是几十秒的「毫无反应」：
           按钮是灰的，状态还是「运行中」，看不出到底有没有在执行。
           已经有操作态时不再叠一个同义的锁徽标（例如「关机中」+「shutdown」）。 */
        const lock = vm.operation ? null : lockLabel(vm.lock, t);
        /* 异常 QMP 态（io-error / guest-panicked …）：PVE 眼里它还是 running，
           但它已经不干活了。单独一颗红色徽标，不能混进「运行中」里。 */
        const abnormal = qmpAbnormalMeta(vm.qmpstatus, t);
        return (
          <span className="row-status">
            <Badge
              variant={status.variant}
              dot
              pulse={status.pulse}
              size="sm"
              title={status.title}
            >
              {status.label}
            </Badge>
            {abnormal ? (
              <Badge variant={abnormal.variant} size="sm" title={abnormal.title}>
                {abnormal.label}
              </Badge>
            ) : null}
            {lock ? (
              <Badge variant="info" size="sm">
                {lock}
              </Badge>
            ) : null}
          </span>
        );
      },
      sortable: true,
      sortValue: (vm) => vm.status,
    },
    {
      key: 'vmid',
      header: 'VMID',
      width: 76,
      mono: true,
      render: (vm) => <span className="text-secondary">{vm.vmid}</span>,
      sortable: true,
      sortValue: (vm) => vm.vmid,
    },
    {
      key: 'node',
      header: t('common.node'),
      width: 110,
      render: (vm) => (
        <span className="fs-sm">
          {vm.node}
          {vm.connection_name ? (
            <span className="fs-xs text-muted"> · {vm.connection_name}</span>
          ) : null}
        </span>
      ),
      sortable: true,
      sortValue: (vm) => vm.node,
    },
    {
      key: 'network',
      header: t('guestList.networkLabel'),
      width: 140,
      render: (vm) => {
        /* 池名由后端回填：自动地址优先，解析不到时退而用手动备注的地址判网络
           归属（同一个 pool_covers 口径）。所以这里不再要求 vm.ip 非空 —— 手动
           地址的网络名也由后端算好了。池外地址没有归属，IP 列已有「池外」徽标，
           这里留空即可。 */
        const name = vm.ip_pool_name;
        return name ? (
          <span title={t('guestList.networkHint')}>
            <Badge variant="neutral" size="sm">
              {name}
            </Badge>
          </span>
        ) : (
          <span className="fs-sm text-muted" title={t('guestList.networkNone')}>
            —
          </span>
        );
      },
      sortable: true,
      sortValue: (vm) => vm.ip_pool_name ?? '',
    },
    {
      key: 'ip',
      header: t('guestList.ipLabel'),
      width: 190,
      render: (vm) => {
        const manual = manualIpOf(vm);
        const auto = vm.ip ?? '';
        /* 自动识别优先：它反映机器此刻的真实状态；
           手动值是回落，只在平台确实拿不到时顶上来。 */
        const shown = auto || manual;
        const fromManual = !auto && Boolean(manual);
        const manualBy = metaEntryOf(vm)?.by ?? '';
        /* 虚拟机这条提示不写「Cloud-Init」：Windows 客户机用的是 Cloudbase-Init，
           而列表接口里没有 ostype（只有详情接口有），判断不出该叫哪个名字，
           所以按「初始化」统称，两种都覆盖。 */
        const missingHint = isLxc ? t('guestList.ipMissingCt') : t('guestList.ipMissingVm');
        return (
          <div className="ip-cell" onClick={(e) => e.stopPropagation()}>
            {shown ? (
              <button
                type="button"
                className={`ip-copy mono fs-sm${fromManual ? ' is-manual' : ''}`}
                title={
                  fromManual
                    ? t('guestList.ipManualTitle', {
                        by: manualBy
                          ? t('guestList.ipManualBy', { name: manualBy })
                          : '',
                      })
                    : t('guestList.ipCopyTitle')
                }
                onClick={() => void copyText(shown)}
              >
                {shown}
                {fromManual ? (
                  <span className="ip-manual-tag">{t('guestList.ipManualTag')}</span>
                ) : null}
              </button>
            ) : (
              <span className="fs-sm text-muted" title={missingHint}>
                —
              </span>
            )}
            {/* 地址不在任何池里：实际用的是别的地址，池的占用表也看不到它 ——
                不标出来，用户会以为这台机器用的是池里分配的那一个。
                **只对自动识别到的地址判断**：`ip_in_pool` 是后端按自动解析结果算的，
                手动填的那份只是面板备注，拿它来标手动值必然误报（自动值为空时后端
                根本不知道这台机器写着手动地址）。手动地址是运维自己确认过的。 */}
            {!fromManual && vm.ip_in_pool === false && shown ? (
              <span title={t('guestList.ipOutOfPool')}>
                <Badge variant="warning" size="sm">
                  {t('guestList.ipOutOfPoolTag')}
                </Badge>
              </span>
            ) : null}
            {/* 只在平台拿不到地址时给编辑入口：自动值更准，
                让它旁边常驻一个「改」按钮只会诱导用户改错 */}
            {!auto && canConfig ? (
              <IconButton
                label={t('guestList.ipEditAria', { name: vm.name || vm.vmid })}
                onClick={() => openIpEditor(vm)}
                title={t('guestList.ipEditTitle')}
              >
                <IconEdit size={14} />
              </IconButton>
            ) : null}
          </div>
        );
      },
      sortable: true,
      sortValue: (vm) => vm.ip || manualIpOf(vm),
    },
    {
      key: 'cpu',
      header: 'CPU',
      width: 118,
      render: (vm) => {
        const pct = toPercent(vm.cpu);
        const running = isRunning(vm.status);
        return (
          <InlineMeter
            percent={pct}
            sub={t('guestList.meterCores', { count: vm.maxcpu ?? 0 })}
            dim={!running}
            title={t('guestList.meterUsage', { pct: pct.toFixed(1) })}
            width={106}
          />
        );
      },
      sortable: true,
      sortValue: (vm) => vm.maxcpu ?? 0,
    },
    {
      key: 'mem',
      header: t('guestList.colMem'),
      width: 142,
      render: (vm) => {
        const pct = vm.maxmem ? ((vm.mem ?? 0) / vm.maxmem) * 100 : 0;
        const running = isRunning(vm.status);
        return (
          <InlineMeter
            percent={pct}
            text={formatBytes(vm.mem, 0)}
            sub={`/ ${formatBytes(vm.maxmem, 0)}`}
            dim={!running}
            title={t('guestList.meterUsage', { pct: pct.toFixed(1) })}
            width={130}
          />
        );
      },
      sortable: true,
      sortValue: (vm) => vm.maxmem ?? 0,
    },
    {
      key: 'disk',
      header: t('guestList.colDisk'),
      width: 110,
      align: 'right',
      render: (vm) => (
        <span className="mono fs-sm">
          {vm.maxdisk ? formatBytes(vm.maxdisk, 0) : '—'}
        </span>
      ),
      sortable: true,
      sortValue: (vm) => vm.maxdisk ?? 0,
    },
    {
      key: 'uptime',
      header: t('guestList.colUptime'),
      width: 100,
      align: 'right',
      render: (vm) => (
        <span className="mono fs-sm text-secondary">
          {isRunning(vm.status) ? formatUptimeShort(vm.uptime) : '—'}
        </span>
      ),
      sortable: true,
      sortValue: (vm) => vm.uptime ?? 0,
    },
    {
      key: 'created',
      header: t('common.createdAt'),
      width: 150,
      /* 表头悬停说明：PVE 只在建机时写下这个时间，克隆 / 恢复出来的机器会
         继承来源机器的那一份 —— 不说清楚，用户会以为面板记错了。 */
      title: t('guestList.colCreatedTitle'),
      render: (vm) => (
        <span className="mono fs-sm text-secondary">
          {vm.created ? formatDateTime(vm.created) : '—'}
        </span>
      ),
      sortable: true,
      sortValue: (vm) => vm.created ?? 0,
    },
    {
      key: 'sourceTemplate',
      /* 表头叫「操作系统」：列里只剩一个系统图标，用户扫这一眼要认的是系统，
         不是「哪张模板」。取值的优先级见下面的 render。 */
      header: t('guestList.colSourceTemplate'),
      title: t('guestList.colSourceTemplateTitle'),
      /* 只放 22px 图标，宽度按中文表头「操作系统」+ 排序箭头给：96px 刚好，
         再窄中文会被截成「操作…」（英文表头只有 "OS"，宽度由中文这头决定）。 */
      width: 96,
      className: 'col-source-template',
      render: (vm) => {
        /* 两级「来源模板」证据：
           1. `vm.source_template` —— 后端从审计里推出来的真实克隆来源；
           2. `vm_meta.template` —— 备注里手工关联的那张（恢复备份、在 PVE 界面
              克隆、装 ISO 建的机器没有克隆记录，只有这一条）。
           审计那份优先，但它常常只剩个 VMID（模板被改名 / 删除），这时手工
           关联的名字反而更完整，所以名字为空也让它接管。 */
        const auditSource = vm.source_template;
        const linked = metaTemplateOf(vm);
        /* 克隆时后端会把「源克隆机所用的那张模板」写进 `vm_meta.template`
           （见 guest_created.source_template_of）：109 是普通机器，名字里没有
           系统线索，而它当初的模板 100 叫 TencentOS4 —— 操作系统列就是靠这个
           模板名判出来的。所以关联的模板优先于审计里的中间机器。 */
        const source = linked ?? auditSource;
        const name = source?.name?.trim() ?? '';
        /* 两级来源：
           1. 面板侧记录的系统家族（`vm_meta` 的 `os`）—— 人工确认过，最可信；
           2. 来源模板名推断（克隆 / 重装的出处）—— 没有记录时的回落。
           两者都没有才是「真不知道」，退回 `#VMID` / 「—」。 */
        const metaFamily = metaOsOf(vm);
        /* 同名模板未必同系统：按 (连接, 节点, VMID) 精确取来源模板的 ostype，
           让 Windows / Linux 大类以 PVE 的记录为准，其余仍看名称 */
        const sourceOstype = source?.vmid
          ? templateOstypeByKey.get(
              `${vm.connection_id ?? ''}|${source.node ?? ''}|${source.vmid}`,
            )
          : undefined;
        /* 机器自己的 ostype 是 PVE 的权威记录：容器直接就是发行版名
           （debian / ubuntu / alpine），虚拟机至少能分开 Windows 与 Linux。
           没有克隆记录的老机器（PVE 上原有的、ISO 装的、导入的）之前完全没有
           图标，靠的就是这一级证据。机器名作为最后一档文字线索（`ubuntu24`
           这类命名很常见），认不出仍是「···」，不会乱配。 */
        const guestOstype = vm.ostype || '';
        /* 第三级证据：面板在隔离 / 解除隔离 / 开机时采集的「系统信息快照」。
           隔离会把机器关掉、取证快照会给 VM 上锁，那些瞬间 ostype 与来源都可能
           读不到 —— 之前的实现直接退回「—」，看起来就是「系统信息丢了」。快照
           是上一次确认过的值，放在**现有证据之后**兜底：当前证据能判出更具体的
           发行版时仍以当前为准，快照只负责「不至于什么都没有」。 */
        const snapshot = metaSnapshotOf(vm);
        const snapshotFamily = familyByKey(snapshot?.family);
        const family =
          metaFamily ??
          (name || sourceOstype || guestOstype || vm.name
            ? templateFamily({
                name: name || vm.name,
                ostype: guestOstype || sourceOstype,
              })
            : null) ??
          snapshotFamily;

        /* 名字取不到（来源模板被改名 / 被删，或不在当前这一页的清单里）时退回
           `#VMID` —— VMID 是来源里唯一不会变的部分，比「—」有用得多。
           容器用系统模板新建时 vmid 是 0，只有文件名，所以两样都空才算没有。 */
        if (!family) {
          if (!source?.vmid) return <span className="fs-sm text-muted">—</span>;
          return (
            <span className="fs-sm text-muted" title={`#${source.vmid}`}>
              #{source.vmid}
            </span>
          );
        }

        /* 认不出的系统（`other`）不在这一步特判：OsLogo 会退成统一的「···」
           字母块，比随便挑一个发行版 logo 诚实。 */
        const label = osFamilyLabel(family, t);
        /* 列里只留图标，悬停说清「这个图标凭什么判出来的」：
           手动标注（vm_meta.os）与来源模板推断是两条不同的证据 —— 只写模板名的
           话，一台被手工标成 Windows 的 TencentOS 悬停出来仍是「TencentOS4」，
           用户根本没法解释「系统明明是对的，徽标为什么错」。哪条证据胜出必须
           能看见，否则这一类问题只能靠翻库排查。 */
        const basis = metaFamily
          ? name
            ? `${t('guestList.osFromMeta')} · ${name}`
            : t('guestList.osFromMeta')
          : name
            /* 来源模板就是来源模板：克隆时自动写入的那条与运维手工关联的那条
               在界面上没有区别，用户不需要知道它是怎么记下来的 */
            ? t('guestList.osFromTemplate', { name })
            : snapshotFamily && family === snapshotFamily
              ? t('guestList.osFromSnapshot', {
                  time: formatDateTime(snapshot?.taken_at ?? 0),
                })
              : label;
        /* 读屏把系统名与判定依据一起念出来（图标对读屏不可见） */
        return (
          <span
            className="os-tag source-os"
            data-os={family.key}
            role="img"
            aria-label={`${label} · ${basis}`}
            title={basis}
          >
            <span className="os-tag-mark">
              <OsLogo family={family} size="table" />
            </span>
          </span>
        );
      },
    },
      /* 「归属」列只对**能看全量机器**的人存在：管理员与区域管理员
         （后者有 vm.assign / ct.assign，进来就是为了改派归属）。
         普通用户看到的每一台都是自己的，这一列对他既没有信息量，又会误导：
         后端刻意不给「只能看自己」的人回填 ``owner``（少一处「哪台归谁」的
         暴露面），所以他这一列**每行都是「无人认领」** —— 连他自己名下那台
         也是。看起来像「我的机器全是无主的」，实际上只是这一列不该出现。 */
      ...(canSeeOwner
        ? [
            {
              key: 'owner',
              header: t('guestList.colOwner'),
              width: 132,
              render: (vm: VmSummary) =>
                vm.owner ? (
                  <span className="vm-owner-cell">
                    <span className="truncate" title={vm.owner}>
                      {vm.owner}
                    </span>
                    {vm.steward ? (
                      <span
                        className="fs-xs text-muted truncate"
                        title={t('guestList.stewardLine', { name: vm.steward })}
                      >
                        {t('guestList.stewardLine', { name: vm.steward })}
                      </span>
                    ) : null}
                  </span>
                ) : (
                  <span className="fs-xs text-muted">{t('guestList.ownerNone')}</span>
                ),
            } satisfies Column<VmSummary>,
          ]
        : []),
    {
      key: 'actions',
      header: t('common.actions'),
      /* 固定列：隐藏「操作」等于把启停、控制台、删除全部收走，
         用户只会以为面板坏了 */
      locked: true,
      width: 210,
      /* 类名给窄屏兜底用：触屏上图标按钮是 44px，五个排下来比 210 宽，
         而 table-layout: fixed 不会让单元格撑开 —— 超出部分被表格的
         横向滚动容器裁掉，最后一个「更多」只剩几个像素。
         见 responsive.css 里 .col-actions 的宽度覆盖。 */
      className: 'col-actions',
      render: (vm) => {
        /* 创建中 / 删除中的行没有可执行的电源动作：前者在 PVE 里还不存在，
           后者正在被销毁。整体不摆按钮，而不是摆一排灰按钮假装可以点。 */
        const gone = vm.operation === 'creating' || vm.operation === 'deleting';
        const running = !gone && isRunning(vm.status);
        const stopped = !gone && isStopped(vm.status);
        const frozen =
          !gone && (vm.status === 'paused' || vm.status === 'suspended');
        const busy = isTransient(vm.status) || isOperationBusy(vm.operation);
        const noPower =
          !hasPermission(`${permPrefix}.power`) || busy || Boolean(vm.lock);

        return (
          <span className="row-actions" onClick={(e) => e.stopPropagation()}>
            {stopped ? (
              <IconButton
                label={`${t('power.start')} ${vm.name}`}
                variant="primary"
                onClick={() => void doPower(vm, 'start')}
                disabled={noPower}
              >
                <IconPlay size={15} />
              </IconButton>
            ) : null}

            {running ? (
              <>
                <IconButton
                  label={`${t('power.shutdown')} ${vm.name}`}
                  onClick={() => void doPower(vm, 'shutdown')}
                  disabled={noPower}
                >
                  <IconPower size={15} />
                </IconButton>
                <IconButton
                  label={`${t('power.stop')} ${vm.name}`}
                  variant="danger"
                  onClick={() => void doPower(vm, 'stop')}
                  disabled={noPower}
                >
                  <IconStop size={14} />
                </IconButton>
                <IconButton
                  label={`${t('power.reboot')} ${vm.name}`}
                  onClick={() => void doPower(vm, 'reboot')}
                  disabled={noPower}
                >
                  <IconRestart size={15} />
                </IconButton>
              </>
            ) : null}

            {frozen ? (
              <IconButton
                label={`${t('power.resume')} ${vm.name}`}
                variant="primary"
                onClick={() =>
                  void runner.run(guestPower.resume(vm), {
                    title: t('guestList.resumeTask', { name: vm.name || vm.vmid }),
                    node: vm.node,
                    invalidate: [
                      ['vms'],
                      ['lxc'],
                      [isLxc ? 'lxc' : 'vm', vm.node, vm.vmid],
                    ],
                  })
                }
                disabled={noPower}
              >
                <IconPlay size={15} />
              </IconButton>
            ) : null}

            {/* 控制台要 vm.console / ct.console（后端 console.py 两个端点各判一次）：
                没这把钥匙就不摆按钮 —— 详情页的控制台标签同样打不开 */}
            {hasPermission(`${permPrefix}.console`) ? (
              <IconButton
                label={t('guestList.consoleAria', { name: vm.name })}
                /* 带上 tab 必须走 guestPath 的 extra：自己接 `?tab=console` 会在
                   连接参数后多出一个问号，后端收到的连接 id 就带上了 `?tab=console` */
                onClick={() => navigate(guestPath(vm, { tab: 'console' }))}
                disabled={busy}
              >
                <IconConsole size={15} />
              </IconButton>
            ) : null}

            <RowMenu
              vm={vm}
              kind={kind}
              /* 只传「忙」：能不能开菜单由 RowMenu 按逐项权限自己判（不再看角色名，
                 自定义角色完全可能只有一个 power 权限） */
              disabled={busy}
              onClone={() => setCloneTarget(vm)}
              onTemplate={() => setTemplateTarget(vm)}
              onSnapshot={() => setSnapshotTarget(vm)}
              onMigrate={() => setMigrateTarget(vm)}
              onReinstall={() => setReinstallTarget(reinstallTargetOf(vm))}
              onSuspend={() => void doPower(vm, 'suspend')}
              onAssign={() => setAssignTarget(vm)}
              canAssign={canAssign}
              onResetPassword={() => setPasswordTarget(vm)}
              canResetPassword={canConfig}
              onMeta={() => openIpEditor(vm)}
              canMeta={canConfig}
              onSpec={() => setSpecTarget(vm)}
              onExport={() => setExportTarget(vm)}
              canExport={canExport}
              onDelete={() => setDeleteTarget(vm)}
              askHostId={hostForGuest(vm)}
              pinned={pins.isPinned(rowKeyOf(vm))}
              starred={pins.isStarred(rowKeyOf(vm))}
              onTogglePin={() => pins.togglePin(rowKeyOf(vm))}
              onToggleStar={() => pins.toggleStar(rowKeyOf(vm))}
            />
          </span>
        );
      },
    },
  ];

  /* 列显隐与顺序：按账号存在 localStorage，虚拟机与容器各记一份
     （两边的列不完全一样，共用一份配置会互相打架）。 */
  /* orderVersion=1：这一版把「名称」列提到了最前 —— 老账号之前保存的列顺序
     （状态在前）作废，回到新的默认顺序；隐藏偏好保留。 */
  const cols = useColumnSettings(columns, isLxc ? 'lxc' : 'vms', 1);

  /* 数据变少（筛选 / 删除）时把页码夹回有效范围：服务端对越界页返回空数组，
     界面会显示一张空表却还能点「下一页」，看起来像数据丢了。 */
  useEffect(() => {
    const pageCount = Math.max(1, Math.ceil(guestTotal / pageSize));
    if (page > pageCount) setPage(pageCount);
  }, [guestTotal, pageSize, page]);

  /* ---- 分页 ----
     页大小与页码都由后端执行；这里只把 PagerBar 需要的形状拼出来。总数取
     X-Total-Count（getWithTotal 已经解析成 data.total）。 */
  const guestPage = {
    page,
    pageSize,
    total: guestTotal,
    setPage,
    setPageSize,
  };

  /* 未配置时查询被 enabled 关掉、不出错也不出数据：这里一并按「取不到数据」处理，
     否则页面会渲染成一张空表，比报错更让人摸不着头脑 */
  const hasError = !pveReady || guestsQuery.isError;

  return (
    <PageShell
      title={
        <>
          {meta.titleIcon}
          {L.title}
        </>
      }
      subtitle={
        guestsQuery.data
          ? `${t('guestList.countTotal', { count: guestTotal, unit: L.unit })}${
              selected.size > 0
                ? t('guestList.countSelected', { count: selected.size, unit: L.unit })
                : ''
            }`
          : t('common.loading')
      }
      actions={
        <>
          {/* 导出走服务端流式 CSV，两种范围共用一个入口：
              * 有勾选 → 只导出勾选的那几台（refs 白名单，走 POST + blob，
                跨页上千台也塞得下，参数不合法时还能拿到错误状态）；
              * 无勾选 → 按「当前筛选」导出全量清单（搜索 / 状态 / 归属 /
                节点 / PVE 集群都与列表一致），并带上 PVE 里没有的「归属人」列。
              新标签页带不了 X-PVE-Connection 请求头，筛选导出因此把连接放进查询参数。 */}
          <Button
            variant="secondary"
            icon={<IconDownload size={15} />}
            loading={exportingSelected}
            onClick={() => {
              if (selected.size > 0) {
                void exportSelected();
                return;
              }
              window.open(
                exportUrl('vms', {
                  type: kind,
                  node: nodeFilter || undefined,
                  connection_id: connFilter || undefined,
                  status: statusFilter === 'all' ? undefined : statusFilter,
                  q: appliedSearch || undefined,
                  owner: ownerFilter === 'unowned' ? 'unowned' : undefined,
                  refs: starredOnly
                    ? [...pins.starredSet].length
                      ? [...pins.starredSet].join(',')
                      : '-:-/0'
                    : undefined,
                  /* 与列表同一口径：模板统一在「模板」页管理，不混进清单 */
                  include_templates: false,
                }),
                '_blank',
              );
            }}
            title={
              selected.size > 0
                ? t('guestList.exportSelected', { noun: L.noun })
                : t('guestList.exportFiltered', { noun: L.noun })
            }
          >
            {selected.size > 0
              ? t('guestList.exportSelectedLabel', {
                  count: selected.size,
                  unit: L.unit,
                })
              : hasActiveFilters
                ? t('guestList.exportFilteredLabel', {
                    count: guestTotal,
                    unit: L.unit,
                  })
                : t('guestList.export')}
          </Button>
          <Button
            variant="secondary"
            icon={<IconRefresh size={15} />}
            onClick={() => {
              void guestsQuery.refetch();
              /* 节点筛选下拉、受管主机对照表是另外两路查询：不刷的话，新增节点 /
                 新登记的受管主机在这一页不会出现 */
              void queryClient.invalidateQueries({ queryKey: ['nodes'] });
              void queryClient.invalidateQueries({ queryKey: ['ssh', 'hosts'] });
            }}
            loading={guestsQuery.isFetching && !guestsQuery.isLoading}
          >
            {t('common.refresh')}
          </Button>
          {/* 从 OVF/OVA 导入（VMware 互操作）：与「新建」并列摆在创建区 ——
              对用户来说这两件事的意图是同一个（我要多一台机器），只是来源不同 */}
          {canCreate && kind === 'qemu' ? (
            <Button
              variant="secondary"
              icon={<IconUpload size={15} />}
              onClick={() => setImportOpen(true)}
              title={t('vmImport.entryTitle')}
            >
              {t('vmImport.entry')}
            </Button>
          ) : null}
          {canCreate ? (
            <Button
              variant="primary"
              icon={meta.createIcon}
              onClick={goCreate}
              disabled={quotaBlocked}
              title={createBlockedHint}
            >
              {L.create}
            </Button>
          ) : null}
        </>
      }
    >
      {/* ---- 创建结果回报：刚建完的机器在这里先报到，再往下才是列表 ---- */}
      {createResult ? (
        <CreateResultNotice
          payload={createResult}
          onClose={() => setCreateResult(null)}
        />
      ) : null}

      {/* ---- 批量结果回报 ---- */}
      {bulkResult ? (
        <BulkResultNotice
          result={bulkResult}
          retrying={pendingAction}
          onRetryFailed={retryFailed}
          onClose={() => setBulkResult(null)}
        />
      ) : null}

      {/* ---- 批量操作条 ----
          选择跨页保留，所以操作条必须把「影响范围」说清楚：本页多少台、
          其他页多少台、总匹配多少台。这里不能用「已选择 N 台」一句话带过 ——
          用户看不见的机器才是批量操作最容易误伤的地方。 */}
      {selected.size > 0 && bulkAny ? (
        <div className="bulk-bar">
          <div className="bulk-bar-scope">
            <span>
              {t('guestList.bulkSelectedPre')}
              <span className="bulk-bar-count">{selected.size}</span>{' '}
              {t('guestList.bulkSelectedPost', { unit: L.unit, noun: L.noun })}
            </span>
            {bulkProgress ? (
              <span className="bulk-bar-progress" role="status">
                {t('guestList.bulkProgress', {
                  done: bulkProgress.done,
                  total: bulkProgress.total,
                  unit: L.unit,
                })}
                <span className="bulk-bar-track" aria-hidden="true">
                  <span
                    style={{
                      width: `${
                        bulkProgress.total > 0
                          ? Math.round((bulkProgress.done / bulkProgress.total) * 100)
                          : 0
                      }%`,
                    }}
                  />
                </span>
              </span>
            ) : (
              <span className="bulk-bar-scope-line">
                {offPageSelected > 0
                  ? t('guestList.bulkScopeSummary', {
                      page: pageSelectedCount,
                      other: offPageSelected,
                      unit: L.unit,
                    })
                  : t('guestList.bulkScopeSummaryPage', {
                      page: pageSelectedCount,
                      total: guestTotal,
                      unit: L.unit,
                    })}
              </span>
            )}
            {!bulkProgress && allSelected && guestTotal > filtered.length ? (
              selected.size >= guestTotal ? (
                <span className="bulk-bar-scope-line is-all">
                  {t('guestList.selectAllDone', {
                    total: guestTotal,
                    unit: L.unit,
                  })}
                </span>
              ) : (
                <Button
                  variant="ghost"
                  size="sm"
                  className="bulk-bar-select-all"
                  loading={selectingAll}
                  disabled={pendingAction || selectingAll}
                  onClick={() => void selectAllMatching()}
                >
                  {t('guestList.selectAllMatching', {
                    total: guestTotal,
                    unit: L.unit,
                  })}
                </Button>
              )
            ) : null}
          </div>
          <div className="flex items-center gap-8 flex-wrap">
            {/* 批量动作同样按权限给：后端会逐台按 permission_for 拒，但摆一排点不动的
                按钮没有意义 —— 没权限就不显示这一类。 */}
            {canBulkPower ? (
              <>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconPlay size={14} />}
                  disabled={pendingAction}
                  onClick={() => void runBulk('start')}
                >
                  {t('power.start')}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconPower size={14} />}
                  disabled={pendingAction}
                  onClick={() => void askBulkPower('shutdown')}
                >
                  {t('power.shutdown')}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconRestart size={14} />}
                  disabled={pendingAction}
                  onClick={() => void askBulkPower('reboot')}
                >
                  {t('power.reboot')}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconStop size={14} />}
                  disabled={pendingAction}
                  onClick={() => void askBulkPower('stop')}
                >
                  {t('guestList.bulkForceStop')}
                </Button>
              </>
            ) : null}

            {/* 需要额外参数的动作走这个下拉：直接铺按钮会把操作条挤爆。
                选项按权限收敛（打标签 / 迁移 / 气球要 config，快照要 snapshot），
                一个都没有时整个下拉不渲染 —— 只剩占位项的下拉没有意义。 */}
            {bulkMore ? (
              <Select
                value=""
                onChange={(e) => {
                  const action = e.target.value as BulkAction;
                  if (!action) return;
                  /* 批量还原要**逐台**指定目标快照：各机器的快照链互相独立，
                     「一个名字套全批」在真实环境里不成立。这里单独弹一个窗，
                     把那批机器的快照清单逐行列出来让人各自选，勾选上下文不丢。 */
                  if (action === 'snapshot_restore') {
                    setRestoreGuests(
                      selectedGuests.map((vm) => ({
                        type: guestTypeOf(vm),
                        node: vm.node,
                        vmid: vm.vmid,
                        name: vm.name,
                        status: String(vm.status ?? ''),
                        template: Boolean(vm.template),
                      })),
                    );
                    return;
                  }
                  setBulkDialog(action);
                }}
                disabled={pendingAction}
                options={[
                  {
                    label: t(
                      singleSelected ? 'guestList.moreActions' : 'guestList.bulkMore',
                    ),
                    value: '',
                  },
                  /* 指派归在最前面：它是管理员在这个页面最常做的批量动作 */
                  ...(canAssign
                    ? [
                        {
                          label: t(
                            singleSelected ? 'bulk.assign' : 'guestList.bulkAssign',
                          ),
                          value: 'assign' as BulkAction,
                        },
                      ]
                    : []),
                  ...(canConfig
                    ? [
                        {
                          label: t(singleSelected ? 'bulk.tag' : 'guestList.bulkTag'),
                          value: 'tag' as BulkAction,
                        },
                        {
                          label: t(
                            singleSelected ? 'bulk.balloon' : 'guestList.bulkBalloon',
                          ),
                          value: 'balloon' as BulkAction,
                        },
                        {
                          label: t(
                            singleSelected
                              ? 'bulk.spec_change'
                              : 'guestList.bulkSpecChange',
                          ),
                          value: 'spec_change' as BulkAction,
                        },
                      ]
                    : []),
                  ...(canMigrate
                    ? [
                        {
                          label: t(
                            singleSelected ? 'bulk.migrate' : 'guestList.bulkMigrate',
                          ),
                          value: 'migrate' as BulkAction,
                        },
                      ]
                    : []),
                  ...(canSnapshot
                    ? [
                        {
                          label: t(
                            singleSelected ? 'bulk.snapshot' : 'guestList.bulkSnapshot',
                          ),
                          value: 'snapshot' as BulkAction,
                        },
                        {
                          label: t(
                            singleSelected
                              ? 'bulk.snapshot_restore'
                              : 'guestList.bulkSnapshotRestore',
                          ),
                          value: 'snapshot_restore' as BulkAction,
                        },
                      ]
                    : []),
                ]}
                aria-label={t(
                  singleSelected
                    ? 'guestList.moreActions'
                    : 'guestList.bulkMoreAria',
                )}
              />
            ) : null}

            {canBulkDelete ? (
              <Button
                variant="danger"
                size="sm"
                icon={<IconTrash size={14} />}
                disabled={pendingAction}
                onClick={() => {
                  /* 单台走单机删除的确认弹窗（点名 VMID / 节点、隔离机器会被
                     引导去应急响应页）；只有 ≥2 台才进批量删除确认。 */
                  if (selectedGuests.length === 1) setDeleteTarget(selectedGuests[0]);
                  else setBulkDelete(true);
                }}
              >
                {t('common.delete')}
              </Button>
            ) : null}
            <Button
              variant="ghost"
              size="sm"
              onClick={clearSelection}
              disabled={pendingAction}
            >
              {t('guestList.clearSelection')}
            </Button>
          </div>
        </div>
      ) : null}

      {/* ---- 工具栏 + 表格 ---- */}
      <div>
        <div className="toolbar">
          <div className="toolbar-left">
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={t('guestList.searchPlaceholder')}
              title={t('guestList.searchTitle')}
              prefix={<IconSearch size={15} />}
              block={false}
              aria-label={t('guestList.searchAria', { noun: L.noun })}
              /* 这格是页面里第一个纯文本框，浏览器的自动填充（尤其登录过面板之后）
                 有时会把保存的用户名塞进来 —— 表现为「搜索框自己多了一串字符」，
                 列表跟着被过滤成空。显式关掉自动填充与拼写检查。 */
              autoComplete="off"
              spellCheck={false}
            />
            {/* 连接点在节点之前：先圈定是哪台 PVE，再看它上面有哪些节点。
                切换连接会清掉节点筛选 —— 旧节点多半不属于新连接，留着会得到空列表。 */}
            {connectionOptions.length > 2 ? (
              <Select
                value={connFilter}
                onChange={(e) => {
                  setConnFilter(e.target.value);
                  setNodeFilter('');
                }}
                options={connectionOptions}
                aria-label={t('guestList.connFilterAria')}
              />
            ) : null}
            <Select
              value={nodeFilter}
              onChange={(e) => setNodeFilter(e.target.value)}
              options={nodeOptions}
              aria-label={t('guestList.nodeFilterAria')}
            />
            <Select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as StatusFilter)}
              options={[
                { label: t('guestList.status.all'), value: 'all' },
                { label: t('guestList.status.running'), value: 'running' },
                { label: t('guestList.status.stopped'), value: 'stopped' },
              ]}
              aria-label={t('guestList.statusFilterAria')}
            />
            {/* 归属筛选只给能看全量机器的人（管理员 / 区域管理员）：普通用户
                看到的每一台都是自己的，这一档对他没有意义。他们则需要它来找出
                「没人认领」的机器 —— 那种机器在按人分配的额度里不算任何人。 */}
            {canSeeOwner ? (
              <Select
                value={ownerFilter}
                onChange={(e) =>
                  setOwnerFilter(e.target.value as 'all' | 'unowned')
                }
                options={[
                  { label: t('guestList.ownerAll'), value: 'all' },
                  { label: t('guestList.ownerUnowned'), value: 'unowned' },
                ]}
                aria-label={t('guestList.ownerFilterAria')}
              />
            ) : null}
          </div>
          <div className="toolbar-right">
            {/* 额度只有管理员设过时才存在；两层合成一颗，明细点开看（见 QuotaChip） */}
            <QuotaChip
              quota={quota}
              mine={myGroup}
              current={myQuotaQuery.data}
              group={isLxc ? 'ct' : 'vm'}
              unit={L.unit}
              noun={L.noun}
            />
            {/* 无人认领是个**入口**而不是统计数字：点一下就把列表筛到那几台，
                接着逐台指派归属。没有它，这类机器在界面上完全看不见。
                能指派的人都需要它 —— 区域管理员就是靠它找出本区域待分配的机器。 */}
            {canSeeOwner ? (
              <button
                type="button"
                className={`unowned-chip${
                  ownerFilter === 'unowned' ? ' is-active' : ''
                }`}
                aria-pressed={ownerFilter === 'unowned'}
                onClick={() =>
                  setOwnerFilter((prev) =>
                    prev === 'unowned' ? 'all' : 'unowned',
                  )
                }
                title={t('guestList.unownedHint')}
              >
                {t('guestList.unownedFilter')}
              </button>
            ) : null}
            {/* 只看收藏：与「无人认领」同一套 chip 交互，点一下筛到标了星的那几台，
                再点一下取消。没有收藏时不显示 —— 一枚永远是 0 的入口只会占地方。 */}
            {/* 条件里带 starredOnly：否则「开着筛选又取消了最后一颗星」会让 chip
                消失，而筛选还生效着 —— 用户面对一张空表却找不到关掉它的地方。 */}
            {pins.starredSet.size > 0 || starredOnly ? (
              <button
                type="button"
                className={`unowned-chip starred-chip${
                  starredOnly ? ' is-active' : ''
                }`}
                aria-pressed={starredOnly}
                onClick={() => setStarredOnly((prev) => !prev)}
                title={t('guestList.starredOnlyHint')}
              >
                <IconStar size={12} filled />
                {t('guestList.starredFilter')}
              </button>
            ) : null}
            <span className="fs-sm text-muted">
              {t('guestList.showing', {
                shown: guestRows.length,
                total: guestTotal,
                unit: L.unit,
              })}
            </span>
            {/* 「列」按钮直接排进状态栏这一行：原先交给 Table 渲染，它会落在表格
                上方单独一条工具条里（.table-colbar）——为了一个按钮多占一整行，
                还把这张卡从中间切成两截。渲染位置本来就由调用方决定（见
                useColumnSettings 的说明），这里跟读数并排最省地方。 */}
            {cols.menu}
          </div>
        </div>

        {hasError ? (
          <div className="card" style={{ borderTopLeftRadius: 0, borderTopRightRadius: 0 }}>
            <PveQueryError
              title={t('guestList.loadFailed', { noun: L.noun })}
              error={guestsQuery.error}
              onRetry={() => void guestsQuery.refetch()}
            />
          </div>
        ) : (
          /* presorted：上面的 sorted 已经做过「置顶分区 + 组内排序」，Table
             内部再排一次会把置顶项按字段放回原位，置顶看起来就失效了。 */
          <Table<VmSummary>
            columns={cols.columns}
            rows={guestRows}
            rowKey={rowKeyOf}
            /* 列宽按「账号 + 资源类型」记住：虚拟机与容器各存一份，
               切页 / 刷新后拖过的宽度不会被重置 */
            storageKey={`${user?.username || 'anonymous'}:guest-list:${kind}`}
            loading={guestsQuery.isLoading}
            caption={t('guestList.caption', { noun: L.noun })}
            /* 窄屏的卡片样式按这张表单独一套（见 responsive.css 第 18 节）：
               十几列逐格铺开太长，虚拟机 / 容器列表要按「摘要卡」重排 */
            className="guest-table"
            mobileCards
            sort={sort}
            onSortChange={setSort}
            presorted
            onRowClick={(vm) => {
              /* 创建中 / 删除中的行点进去只会 404：前者在 PVE 里还没有详情，
                 后者正在被销毁。 */
              if (vm.operation === 'creating' || vm.operation === 'deleting') return;
              navigate(guestPath(vm));
            }}
            isRowSelected={(vm) => selected.has(rowKeyOf(vm))}
            emptyTitle={
              hasActiveFilters
                ? t('guestList.noMatch', { noun: L.noun })
                : t('guestList.empty', { noun: L.noun })
            }
            emptyDescription={
              hasActiveFilters ? t('guestList.emptyFiltered') : L.empty
            }
            emptyAction={
              hasActiveFilters ? (
                <Button
                  variant="secondary"
                  onClick={() => {
                    setSearch('');
                    setStatusFilter('all');
                    setOwnerFilter('all');
                    setStarredOnly(false);
                    setConnFilter('');
                    setNodeFilter('');
                  }}
                >
                  {t('guestList.clearFilters')}
                </Button>
              ) : canCreate ? (
                <Button
                  variant="primary"
                  icon={meta.createIcon}
                  onClick={goCreate}
                  disabled={quotaBlocked}
                  title={createBlockedHint}
                >
                  {L.create}
                </Button>
              ) : undefined
            }
          />
        )}

        {/* 分页条接在表格下沿 —— 工具栏 + 表格 + 分页条是同一张卡（见 .pagination
            的样式）。出错时不出分页：那会儿没有列表可翻 */}
        {!hasError ? <PagerBar pager={guestPage} /> : null}
      </div>

      {/* ---- 改名 ----
          虚拟机的名字是 PVE 配置里的 `name`；容器没有独立的 name，
          它的名字就是主机名 `hostname`。两边的字段名由 guestsApi.rename 收口。 */}
      <Modal
        open={Boolean(renameTarget)}
        onClose={() => setRenameTarget(null)}
        title={isLxc ? t('guestList.renameCt') : t('guestList.renameVm')}
        description={
          renameTarget
            ? `${meta.codePrefix} ${renameTarget.vmid} · ${renameTarget.node}`
            : undefined
        }
        size="sm"
        footer={
          <>
            <Button
              variant="secondary"
              onClick={() => setRenameTarget(null)}
              disabled={renameBusy}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="primary" onClick={() => void saveRename()} loading={renameBusy}>
              {t('common.save')}
            </Button>
          </>
        }
      >
        <Input
          label={isLxc ? t('guestList.hostname') : t('guestList.name')}
          value={renameDraft}
          onChange={(e) => setRenameDraft(e.target.value)}
          placeholder={`${meta.codePrefix} ${renameTarget?.vmid ?? ''}`}
          maxLength={63}
          autoFocus
          error={renameNameError(renameDraft)}
          hint={
            isLxc
              ? t('guestList.renameCtHint', {
                  name: renameTarget?.name || t('guestList.unset'),
                })
              : t('guestList.renameVmHint', {
                  name: renameTarget?.name || t('guestList.unset'),
                })
          }
        />
      </Modal>

      {/* ---- 备注：手动 IP + 系统标识 ----
          面板侧保存，用于补齐「Guest Agent 没开 / 容器走 DHCP」时看不到地址的场景；
          系统标识则用来纠正 PVE ostype 不正确（导入 / 手工建的机器常停在 win*）
          导致的徽标错误。两者都不会写回 PVE 配置 —— 只是给运维一个能记事的字段。 */}
      <Modal
        open={Boolean(ipTarget)}
        onClose={() => setIpTarget(null)}
        title={t('guestList.metaTitle')}
        description={
          ipTarget
            ? `${ipTarget.name || `${meta.codePrefix} ${ipTarget.vmid}`} · ${ipTarget.node}`
            : undefined
        }
        size="sm"
        footer={
          <>
            <Button
              variant="secondary"
              onClick={() => setIpTarget(null)}
              disabled={ipBusy}
            >
              {t('common.cancel')}
            </Button>
            <Button variant="primary" onClick={() => void saveManualIp()} loading={ipBusy}>
              {t('common.save')}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-16">
          <Notice tone="info" title={t('guestList.ipNoticeTitle')}>
            {isLxc ? t('guestList.ipNoticeCt') : t('guestList.ipNoticeVm')}{' '}
            {t('guestList.ipNoticeTail')}
          </Notice>
          <Input
            label={t('guestList.ipLabel')}
            value={ipDraft}
            onChange={(e) => setIpDraft(e.target.value)}
            placeholder={t('guestList.ipPlaceholder')}
            mono
            autoFocus
            hint={t('guestList.ipHint')}
          />
          <Select
            label={t('guestList.osLabel')}
            value={osDraft}
            onChange={(e) => setOsDraft(e.target.value)}
            placeholder={t('guestList.osAuto')}
            options={osOptions}
            hint={t('guestList.osHint')}
          />
          <span className="fs-xs text-muted">{t('guestList.osNotice')}</span>
          {/* 系统信息快照：隔离 / 解除隔离 / 开机时后端自动采集的那一份。
              它不参与编辑，只在设置标识之前告诉你「面板手上到底有什么」——
              解隔离后图标回来了，凭的就是这里。 */}
          {(() => {
            const snap = ipTarget ? metaSnapshotOf(ipTarget) : null;
            if (!snap) return null;
            const detail = [snap.ostype, snap.hostname || snap.name]
              .filter(Boolean)
              .join(' · ');
            return (
              <span className="fs-xs text-muted">
                {t('guestList.osSnapshot', {
                  detail: detail || t('guestList.osSnapshotEmpty'),
                  time: formatDateTime(snap.taken_at ?? 0),
                })}
              </span>
            );
          })()}
          {/* 来源模板：恢复备份 / 在 PVE 界面克隆 / 装 ISO 建的机器审计里没有
              克隆记录，列表认不出系统。手工指一张模板等于把那条线索补上。
              模板可能上百张，所以不用原生 <select>：收起态只占一行，展开后
              搜索 + 按系统分组，见 components/SourceTemplatePicker。 */}
          <SourceTemplatePicker
            options={templateOptions}
            value={templateDraft}
            onChange={setTemplateDraft}
            archived={archivedTemplate}
            loading={templateChoicesQuery.isFetching}
            error={
              templateChoicesQuery.error
                ? errorMessage(templateChoicesQuery.error)
                : null
            }
            hint={t('guestList.templateHint')}
          />
        </div>
      </Modal>

      {/* 创建入口已搬到独立页面（/vms/new、/lxc/new）：列表页不再挂创建向导，
          创建成功后在那边直接跳到详情，回到列表时数据自然是最新的。 */}

      {/* OVF/OVA 导入 与 镜像导出：两件事都只有虚拟机有（容器既没有 OVF，
          也没有「把磁盘导成 VMDK」这回事），所以整块按 kind 收口 */}
      {kind === 'qemu' ? (
        <>
          <VmImportWizard
            open={importOpen}
            onClose={() => setImportOpen(false)}
            onCreated={() => {
              invalidateGuests();
              invalidateSecurityViews();
              void pins.reload();
            }}
          />
          <VmExportDialog
            open={Boolean(exportTarget)}
            vm={exportTarget}
            onClose={() => setExportTarget(null)}
          />
          {/* 重装系统：与详情页 VmMoreMenu 共用同一个弹窗。成功后**不自动关窗** ——
              结果里带着每一步以及新旧盘的去向，那正是用户要确认的东西。 */}
          <VmReinstallWizard
            open={Boolean(reinstallTarget)}
            vm={reinstallTarget}
            onClose={() => setReinstallTarget(null)}
            onDone={() => invalidateGuests(reinstallTarget ?? undefined)}
          />
        </>
      ) : null}

      {/* 电源操作确认（关机 / 停止 / 重启）：列表里这三个图标挨着，点哪个都
          先问一次；启动不经过这里（见 doPower） */}
      {powerConfirmEl}
      {/* 跨页 / 全选匹配的执行范围确认（见 runBulk） */}
      {bulkScopeConfirmEl}

      {/* ---- 删除确认 ----
          隔离中的机器不走删除流程：那台机器就是证据（取证快照 + 断网状态）。
          这里先把「为什么不能删、下一步去哪儿」讲清楚，并直接跳到应急响应页
          选中它，而不是发一个注定被后端拒绝的请求。 */}
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onCancel={() => setDeleteTarget(null)}
        onConfirm={
          deleteTarget?.isolated
            ? () => {
                const target = deleteTarget;
                setDeleteTarget(null);
                if (target) {
                  navigate(
                    `/incident?target=${encodeURIComponent(
                      `${target.node}/${target.vmid}`,
                    )}`,
                  );
                }
              }
            : confirmDelete
        }
        title={
          deleteTarget?.isolated
            ? t('guestList.deleteIsolatedTitle', { noun: L.noun })
            : t('guestList.deleteTitle', { noun: L.noun })
        }
        danger={!deleteTarget?.isolated}
        irreversible={!deleteTarget?.isolated}
        confirmText={
          deleteTarget?.isolated
            ? t('guestList.deleteIsolatedGo')
            : t('common.delete')
        }
        loading={deleteTarget?.isolated ? false : pendingAction}
        requireText={
          deleteTarget?.isolated
            ? undefined
            : deleteTarget?.name || String(deleteTarget?.vmid ?? '')
        }
        message={
          deleteTarget?.isolated ? (
            <>
              {t('guestList.deleteIsolatedSoon')}{' '}
              <strong>
                {deleteTarget.name ||
                  `${meta.codePrefix} ${deleteTarget.vmid}`}
              </strong>{' '}
              {t('guestList.deleteIsolatedTail')}
            </>
          ) : (
            <>
              {t('guestList.deleteSoon', { noun: L.noun })}{' '}
              <strong>
                {deleteTarget?.name ||
                  `${meta.codePrefix} ${deleteTarget?.vmid ?? ''}`}
              </strong>
              {t('guestList.deleteTail', {
                vmid: deleteTarget?.vmid,
                node: deleteTarget?.node,
              })}
            </>
          )
        }
      />

      <ConfirmDialog
        open={bulkDelete}
        onCancel={() => setBulkDelete(false)}
        onConfirm={confirmBulkDelete}
        title={t('guestList.bulkDeleteTitle', { noun: L.noun })}
        danger
        confirmText={t('guestList.bulkDeleteConfirm', {
          count: selected.size,
          unit: L.unit,
        })}
        loading={pendingAction}
        message={
          <>
            {t('guestList.bulkDeleteSoon')} <strong>{selected.size}</strong>{' '}
            {t('guestList.bulkDeleteTail', { unit: L.unit, noun: L.noun })}
          </>
        }
      />

      {/* ---- 转模板确认 ---- */}
      <ConfirmDialog
        open={Boolean(templateTarget)}
        onCancel={() => setTemplateTarget(null)}
        onConfirm={async () => {
          const vm = templateTarget;
          if (!vm) return;
          setPendingAction(true);
          try {
            /* 容器与虚拟机的转模板端点是两条（pct template / qemu → template），
               都要带上来源连接 —— 不带的话后端会去归属表里推断。 */
            await runner.run(
              isLxc
                ? lxcApi.toTemplate(vm.node, vm.vmid, vm.connection_id ?? undefined)
                : vmsApi.toTemplate(vm.node, vm.vmid, vm.connection_id),
              {
                title: t('guestList.toTemplateTask', { name: vm.name || vm.vmid }),
                node: vm.node,
                invalidate: [['vms'], ['lxc'], ['cluster'], ['templates']],
              },
            );
            setTemplateTarget(null);
          } finally {
            setPendingAction(false);
          }
        }}
        title={t('guestList.toTemplate')}
        confirmText={t('guestList.toTemplateConfirm')}
        loading={pendingAction}
        message={
          <>
            {t('guestList.toTemplateSoon', { noun: L.noun })}{' '}
            <strong>{templateTarget?.name || `${L.noun} ${templateTarget?.vmid}`}</strong>{' '}
            {t('guestList.toTemplateTail', { noun: L.noun })}
          </>
        }
      />

      {/* ---- 克隆 / 迁移 / 快照 ---- */}
      <CloneDialog
        kind={kind}
        vm={cloneTarget}
        onClose={() => setCloneTarget(null)}
        onDone={() => {
          invalidateGuests();
          setCloneTarget(null);
        }}
      />

      <MigrateDialog
        noun={L.noun}
        vm={migrateTarget}
        onClose={() => setMigrateTarget(null)}
        onDone={() => {
          invalidateGuests();
          setMigrateTarget(null);
        }}
      />

      {/* 与虚拟机 / 容器详情页共用同一个弹窗（见 components/OwnerAssignDialog）：
          「会跟随 / 不会跟随」清单、改派二次确认、连带处理明细只有一份实现。
          列表页此前自己写了一个精简版 —— 从列表点进来看到的就只有「下拉 + 保存」，
          同一个功能在两个入口长得不一样。 */}
      <OwnerAssignDialog
        guest={
          assignTarget
            ? {
                node: assignTarget.node,
                vmid: assignTarget.vmid,
                type: guestTypeOf(assignTarget),
                connection_id: assignTarget.connection_id,
              }
            : null
        }
        label={assignTarget ? assignTarget.name || String(assignTarget.vmid) : ''}
        noun={L.noun}
        onClose={() => setAssignTarget(null)}
        onDone={() => {
          invalidateGuests();
          setAssignTarget(null);
        }}
      />

      <ResetGuestPasswordDialog
        guest={passwordTarget}
        noun={L.noun}
        onClose={() => setPasswordTarget(null)}
        onDone={() => {
          invalidateGuests(passwordTarget ?? undefined);
          setPasswordTarget(null);
        }}
      />

      <SpecChangeDialog
        open={Boolean(specTarget)}
        onClose={() => setSpecTarget(null)}
        kind={isLxc ? 'lxc' : 'qemu'}
        node={specTarget?.node ?? ''}
        vmid={specTarget?.vmid ?? 0}
        name={specTarget?.name || String(specTarget?.vmid ?? '')}
        onDone={() => {
          invalidateGuests(specTarget ?? undefined);
          setSpecTarget(null);
        }}
      />

      <SnapshotDialog
        vm={snapshotTarget}
        isLxc={isLxc}
        onClose={() => setSnapshotTarget(null)}
        onDone={() => {
          void queryClient.invalidateQueries({ queryKey: ['snapshots'] });
          setSnapshotTarget(null);
        }}
      />

      <BulkParamsDialog
        action={bulkDialog}
        count={selected.size}
        unit={L.unit}
        noun={L.noun}
        nodes={bulkMigrateNodes}
        guests={selectedGuests}
        hasContainer={isLxc}
        busy={pendingAction}
        onClose={() => setBulkDialog(null)}
        onSubmit={(params) => {
          const action = bulkDialog;
          setBulkDialog(null);
          if (action) void runBulk(action, params);
        }}
      />

      {/* 批量还原快照：一行一台机器，逐台选它自己的快照，一次提交 */}
      <BulkSnapshotRestoreDialog
        open={Boolean(restoreGuests)}
        guests={restoreGuests ?? []}
        onClose={() => setRestoreGuests(null)}
        onDone={(response) => {
          invalidateGuests();
          /* 全部成功的机器已被回滚，列表里的勾选没有意义；有失败的留着让人核对 */
          if (response.failed === 0) clearSelection();
        }}
      />
    </PageShell>
  );
}

/* ---------------------------------------------------------------------------
   克隆对话框
   --------------------------------------------------------------------------- */

function CloneDialog({
  vm,
  kind,
  onClose,
  onDone,
}: {
  vm: VmSummary | null;
  kind: GuestKind;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const meta = KIND_META[kind];
  const L = useKindLabels(kind);
  const runner = useTaskRunner();
  const toast = useToast();
  const [name, setName] = useState('');
  const [full, setFull] = useState(true);
  const [targetStorage, setTargetStorage] = useState('');
  const [busy, setBusy] = useState(false);

  const container = kind === 'lxc';

  useEffect(() => {
    if (vm) {
      const base = vm.name || (container ? `ct-${vm.vmid}` : `vm-${vm.vmid}`);
      const candidate = `${base}-clone`;
      setName(
        isValidGuestName(candidate)
          ? candidate
          : suggestGuestName(
              candidate,
              `${container ? 'ct' : 'vm'}-${vm.vmid}`,
            ),
      );
      /* 克隆模板默认链接克隆（秒级、省空间）；克隆普通虚拟机仍用完整克隆，
         因为链接克隆要求源磁盘处于可链接状态，普通虚机常不满足 */
      setFull(!vm.template);
      setTargetStorage('');
    }
  }, [vm, container]);

  /* 目标存储：只列**源机器所在节点**上、且能放这类磁盘的存储池（虚拟机 images、
     容器 rootdir）。原先是个自由文本框，名字写错（或写了别的主机上的池子）必然
     被 PVE 拒；候选随节点走，见 useNodeStorages。 */
  const storagesQuery = useNodeStorages(
    vm?.node ?? '',
    vm?.connection_id,
    Boolean(vm),
  );
  const storageOptions = useMemo(() => {
    const want = container ? 'rootdir' : 'images';
    return [
      { label: t('guestList.cloneTargetDefault'), value: '' },
      ...(storagesQuery.data ?? [])
        .filter(
          (s) =>
            s.active &&
            s.content.split(/[,;]/).some((c) => c.trim() === want),
        )
        .map((s) => ({
          label: t('templates.storageAvail', {
            storage: s.storage,
            avail: formatBytes(s.avail),
          }),
          value: s.storage,
        })),
    ];
  }, [storagesQuery.data, container, t]);

  /* 运行中的容器不能整机克隆（PVE 只允许从快照克隆）：直接拦在提交前 */
  const running = container && String(vm?.status ?? '') === 'running';

  const submit = async () => {
    if (!vm || running) return;
    const cloneName = name.trim();
    /* 名称留空 = 沿用来源机器名；填了就先按 PVE 的 DNS 名称规则校验，
       别等 PVE 回一句看不懂的 invalid format */
    if (cloneName && !isValidGuestName(cloneName)) {
      const suggestion = suggestGuestName(
        cloneName,
        `${container ? 'ct' : 'vm'}-${vm.vmid}`,
      );
      toast.warning(
        t('guestList.nameInvalid'),
        t('guestList.nameInvalidHint', { name: cloneName, suggestion }),
      );
      setName(suggestion);
      return;
    }
    setBusy(true);
    try {
      await runner.run(
        container
          ? lxcApi.clone(vm.node, vm.vmid, {
              hostname: cloneName || undefined,
              target_storage: targetStorage || undefined,
              confirm: true,
            })
          : vmsApi.clone(vm.node, vm.vmid, {
              name: cloneName || undefined,
              full,
              target_storage: targetStorage || undefined,
              confirm: true,
            }),
        {
          title: t('guestList.cloneTask', { name: vm.name || vm.vmid }),
          node: vm.node,
          invalidate: [['vms'], ['lxc'], ['cluster'], ['storages']],
        },
      );
      onDone();
    } catch {
      /* toast 已提示 */
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={Boolean(vm)}
      onClose={onClose}
      title={t('guestList.cloneTitle', { noun: L.noun })}
      description={
        vm
          ? t('guestList.cloneSource', {
              name: vm.name || `${meta.codePrefix} ${vm.vmid}`,
              node: vm.node,
            })
          : undefined
      }
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={submit}
            loading={busy}
            disabled={running}
          >
            {t('guestList.cloneStart')}
          </Button>
        </>
      }
    >
      <div className="form-grid">
        <Input
          label={t('guestList.cloneNewName')}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={L.cloneName}
          error={
            name.trim() && !isValidGuestName(name)
              ? t('guestList.nameInvalidInline', {
                  name: name.trim(),
                  suggestion: suggestGuestName(
                    name,
                    `${container ? 'ct' : 'vm'}-${vm?.vmid ?? 100}`,
                  ),
                })
              : undefined
          }
        />
        <Select
          label={t('guestList.cloneTarget')}
          value={targetStorage}
          onChange={(e) => setTargetStorage(e.target.value)}
          options={storageOptions}
          hint={t('guestList.cloneTargetHint')}
        />
      </div>
      {running ? (
        <div className="mt-16">
          <Notice tone="warning">{t('lxcMore.cloneRunningHint')}</Notice>
        </div>
      ) : null}
      {container ? (
        <div className="mt-16">
          <Notice tone="info" title={t('guestList.cloneCtOnlyTitle')}>
            {t('guestList.cloneCtOnlyDesc')}
          </Notice>
        </div>
      ) : (
        <div className="mt-16">
          <Checkbox
            checked={full}
            onChange={(e) => setFull(e.target.checked)}
            label={t('guestList.cloneFullLabel')}
          />
          {!full ? (
            <Notice tone="warning" title={t('guestList.cloneLinkedTitle')}>
              {t('guestList.cloneLinkedDesc')}
            </Notice>
          ) : null}
        </div>
      )}
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   迁移对话框
   --------------------------------------------------------------------------- */

function MigrateDialog({
  vm,
  noun,
  onClose,
  onDone,
}: {
  vm: VmSummary | null;
  noun: string;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const runner = useTaskRunner();
  const [target, setTarget] = useState('');
  /**
   * 一个开关，两种语义：虚拟机是「在线迁移」，容器是「迁移完成后启动」。
   * 容器**没有在线迁移**（PVE 直接回 lxc live migration is currently not
   * implemented），给它显示「不停机」只会是做不到的承诺。
   */
  const [option, setOption] = useState(true);
  const [busy, setBusy] = useState(false);
  const container = guestTypeOf(vm) === 'lxc';

  /* 节点清单按**这台机器所属的连接**单独查：页面级那份受「连接 / 节点」筛选项
     影响，可能压根不包含这台机器的集群，而迁移下拉绝不能混进别的集群 ——
     跨集群的节点 PVE 搬不过去（见 utils/clusterNodes）。 */
  const nodesQuery = useQuery({
    queryKey: ['nodes', vm?.connection_id ?? ''],
    queryFn: () => nodesApi.list(vm?.connection_id || undefined),
    enabled: Boolean(vm),
    staleTime: 60_000,
    retry: false,
  });

  useEffect(() => {
    if (vm) {
      setTarget('');
      /* 非 stopped 都默认勾上「在线迁移」：paused 也带着内存状态，PVE 同样拒绝
         不带 online 的迁移（"can't migrate running VM without --online"） */
      setOption(vm.status !== 'stopped');
    }
  }, [vm]);

  const options = migrationTargetNodes(nodesQuery.data, vm).map((n) => ({
    label: n.node,
    value: n.node,
  }));

  /* 运行中的虚拟机不能用停机方式迁移：拦在提交前，别让它走一趟 PVE 再拿回
     一句英文原文（后端同样会拦，这里只是第一道且能当场解释原因） */
  const offlineBlocked = !container && vm?.status !== 'stopped' && !option;
  /* 运行中的容器迁移后必须启动：LXC 没有在线迁移，PVE 对运行中的容器只接受
     --restart（不带就是 "can't migrate running container without --online or
     --restart"）。停机的容器不受这条约束。 */
  const containerRunning = container && vm?.status !== 'stopped';

  const submit = async () => {
    if (!vm || !target || offlineBlocked) return;
    setBusy(true);
    try {
      await runner.run(
        guestsApi.migrate(
          vm,
          target,
          container
            ? { restart: containerRunning ? true : option }
            : { online: option },
        ),
        {
          title: t('guestList.migrate.task', { name: vm.name || vm.vmid, node: target }),
          node: vm.node,
          /* 额度与台数也要作废：归属记录随机器搬到了新节点（后端 move_guest），
             这两份读数是按归属算的，不作废会停在迁移前的口径。 */
          invalidate: [['vms'], ['lxc'], ['nodes'], ['cluster'], ['quota'], ['guests']],
        },
      );
      onDone();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={Boolean(vm)}
      onClose={onClose}
      title={t('guestList.migrate.title', { noun })}
      description={
        vm
          ? t('guestList.migrate.desc', {
              node: vm.node,
              name: vm.name || `VM ${vm.vmid}`,
            })
          : undefined
      }
      size="sm"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={submit}
            loading={busy}
            disabled={!target || offlineBlocked}
          >
            {t('guestList.migrate.start')}
          </Button>
        </>
      }
    >
      {options.length === 0 && nodesQuery.isLoading ? null : options.length === 0 ? (
        <Notice tone="warning" title={t('guestList.migrate.noTargetTitle')}>
          {t('guestList.migrate.noTargetDesc')}
        </Notice>
      ) : (
        <div className="flex flex-col gap-16">
          <Select
            label={t('guestList.migrate.targetLabel')}
            required
            placeholder={t('guestList.migrate.targetPlaceholder')}
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            options={options}
          />
          {container ? (
            <>
              <Notice tone="info">{t('lxcMore.migrateDowntime')}</Notice>
              {containerRunning ? (
                <>
                  {/* 运行中的容器做不到「迁移后保持停机」，开关锁定为开 */}
                  <Switch
                    checked
                    onChange={setOption}
                    disabled
                    label={t('lxcMore.migrateStartAfter')}
                    hint={t('lxcMore.migrateRestartRequired')}
                  />
                  <Notice tone="info">{t('lxcMore.migrateStopFirstHint')}</Notice>
                </>
              ) : (
                <Notice tone="info">{t('lxcMore.migrateStopped')}</Notice>
              )}
            </>
          ) : (
            <>
              <Checkbox
                checked={option}
                onChange={(e) => setOption(e.target.checked)}
                label={t('guestList.migrate.online')}
              />
              {offlineBlocked ? (
                <Notice tone="warning">{t('guestList.migrate.offlineRunningWarn')}</Notice>
              ) : null}
            </>
          )}
        </div>
      )}
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   新建快照对话框
   --------------------------------------------------------------------------- */

function SnapshotDialog({
  vm,
  isLxc,
  onClose,
  onDone,
}: {
  vm: VmSummary | null;
  isLxc: boolean;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const runner = useTaskRunner();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [vmstate, setVmstate] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (vm) {
      setName(`snap-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}`);
      setDescription('');
      setVmstate(vm.status === 'running');
    }
  }, [vm]);

  /* 快照额度：配了就在这儿说清还剩几张，别等提交后被 403 打回来 */
  const snap = useSnapshotQuota(Boolean(vm));

  /* 容器快照的存储能力：列表页也先问一次。后端会以 409 拦下（detail 里带完整
     原因），但在这里就把「盘在哪块存储、能用哪些」摆出来，能省掉一次注定失败
     的提交 —— 尤其是 dir / NFS 这类大盘，用户往往试一次才知道不行。 */
  const capQuery = useQuery({
    queryKey: ['lxc', vm?.node, vm?.vmid, 'snapshot-capability'],
    queryFn: () => lxcApi.snapshotCapability(vm?.node ?? '', vm?.vmid ?? 0),
    enabled: Boolean(vm) && isLxc,
    staleTime: 30_000,
    retry: false,
  });
  const cap = capQuery.data;
  const storageBlocked = cap?.supported === false;
  const describeStorage = (item: { storage: string; type_label: string }) =>
    `${item.storage}（${item.type_label}）`;
  const blockedVolumes = (cap?.blocking ?? []).map(describeStorage).join('、');
  const availableStorages = (cap?.available_storages ?? [])
    .map(describeStorage)
    .join('、');

  const nameError =
    name && !/^[A-Za-z][A-Za-z0-9_-]*$/.test(name)
      ? t('guestList.snap.nameError')
      : undefined;

  const submit = async () => {
    /* 存储不支持时后端一定 409：按钮已置灰，这里再兜一层（键盘 / 旧缓存） */
    if (!vm || !name || nameError || storageBlocked) return;
    setBusy(true);
    try {
      await runner.run(
        guestsApi.createSnapshot(vm, {
          name,
          description: description || undefined,
          // 容器快照没有内存状态，后端会忽略这个字段
          vmstate: isLxc ? false : vmstate,
        }),
        {
          title: t('guestList.snap.task', { name }),
          node: vm.node,
          invalidate: [['snapshots'], ['vms'], ['lxc'], [isLxc ? 'lxc' : 'vm', vm.node, vm.vmid]],
        },
      );
      onDone();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={Boolean(vm)}
      onClose={onClose}
      title={t('guestList.snap.title')}
      description={
        vm
          ? t('guestList.snap.subtitle', {
              name: vm.name || `VM ${vm.vmid}`,
              node: vm.node,
            })
          : undefined
      }
      size="sm"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={submit}
            loading={busy}
            disabled={!name || Boolean(nameError) || snap.blocked || storageBlocked}
            title={
              storageBlocked
                ? t('lxcDetail.snapStorageBlockedHint')
                : snap.blocked
                  ? t('guestList.snap.quotaUsedUp', { limit: Number(snap.limit) })
                  : undefined
            }
          >
            {t('guestList.snap.create')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-16">
        {/* 存储不支持快照：先把「当前存储 / 支持的类型 / 可用存储」讲清楚，
            再让用户决定要不要先去迁磁盘，而不是提交后吃一句插件报错 */}
        {storageBlocked ? (
          <Notice tone="warning" title={t('lxcDetail.snapStorageTitle')}>
            <div className="flex flex-col gap-6">
              <div>
                {t('lxcDetail.snapStorageBlockedBody', { volumes: blockedVolumes })}
              </div>
              <div>
                {t('lxcDetail.snapStorageTypes', {
                  types: (cap?.supported_type_labels ?? []).join(' / '),
                })}
              </div>
              <div>
                {availableStorages
                  ? t('lxcDetail.snapStorageAvailable', {
                      storages: availableStorages,
                    })
                  : t('lxcDetail.snapStorageNone')}
              </div>
            </div>
          </Notice>
        ) : null}
        <Input
          label={t('guestList.snap.nameLabel')}
          required
          value={name}
          onChange={(e) => setName(e.target.value)}
          error={nameError}
          placeholder={t('guestList.snap.namePlaceholder')}
        />
        <Input
          label={t('common.description')}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder={t('guestList.snap.descPlaceholder')}
        />
        {/* 快照额度：只在管理员配了总额度时出现 */}
        {snap.limited ? (
          <Notice tone={snap.blocked ? 'warning' : 'info'}>
            {snap.blocked
              ? t('guestList.snap.quotaUsedUp', { limit: Number(snap.limit) })
              : t('guestList.snap.quotaRemaining', { n: Number(snap.remaining ?? 0) })}
          </Notice>
        ) : null}
        {/* 容器快照没有内存状态，这一项对容器不显示 */}
        {isLxc ? null : (
          <>
            <Checkbox
              checked={vmstate}
              onChange={(e) => setVmstate(e.target.checked)}
              label={t('guestList.snap.vmstate')}
            />
            {vmstate ? (
              <Notice tone="info">{t('guestList.snap.vmstateNote')}</Notice>
            ) : null}
          </>
        )}
      </div>
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   批量操作的参数弹窗（打标签 / 迁移 / 快照）
   --------------------------------------------------------------------------- */

function BulkParamsDialog({
  action,
  count,
  unit,
  noun,
  nodes,
  guests,
  hasContainer,
  busy,
  onClose,
  onSubmit,
}: {
  action: BulkAction | null;
  count: number;
  unit: string;
  noun: string;
  nodes: string[];
  /** 选中的机器：批量改规格的预览要知道每台当前的核数 / 内存 */
  guests: VmSummary[];
  /**
   * 目标是容器 —— 容器快照没有内存状态，迁移也没有在线迁移，
   * 这两处的开关 / 文案都要换成容器能兑现的说法
   */
  hasContainer: boolean;
  busy: boolean;
  onClose: () => void;
  onSubmit: (params: BulkParams) => void;
}) {
  const t = useT();
  const [tags, setTags] = useState('');
  const [tagMode, setTagMode] = useState<'replace' | 'append'>('append');
  const [target, setTarget] = useState('');
  const [online, setOnline] = useState(true);
  const [snapName, setSnapName] = useState('');
  const [snapDesc, setSnapDesc] = useState('');
  const [vmstate, setVmstate] = useState(false);
  /** 内存气球的最低保留量（MB）。空 = 没填（不能提交）；0 = 关闭气球驱动 */
  const [balloon, setBalloon] = useState('');
  /** 批量指派的目标用户；空 = 没选（不能提交，**不支持**批量清除归属） */
  const [assignUser, setAssignUser] = useState('');
  /** 批量 assign 写的是归属还是代管：代管只换运维的人，不动归属 */
  const [assignRole, setAssignRole] = useState<'owner' | 'steward'>('owner');
  const [assignReason, setAssignReason] = useState('');
  /** 批量改规格：选一个预设规格整批套用（磁盘比某台当前盘小时那台保持原盘） */
  const [specId, setSpecId] = useState('');
  const [restartAfter, setRestartAfter] = useState(false);

  /* 预设规格目录只有这个动作用得到：其它动作时查询关着，不会白打一次接口 */
  const specQuery = useQuery({
    queryKey: ['config', 'specs'],
    queryFn: configApi.getSpecs,
    enabled: action === 'spec_change',
    staleTime: 60_000,
    retry: false,
  });
  const specOptions = useMemo(
    () =>
      (specQuery.data?.specs ?? []).filter(
        (item) =>
          item.kind === (hasContainer ? 'lxc' : 'vm') || item.kind === 'both',
      ),
    [specQuery.data, hasContainer],
  );

  const selectedSpec = useMemo(
    () => specOptions.find((item) => item.id === specId),
    [specOptions, specId],
  );

  /* 统一目标的分布：核数 / 内存逐台和列表读数比。系统盘不参与统计 ——
     虚拟机的 maxdisk 是磁盘总量，不等于系统盘，拿它算增减会误导；磁盘的
     「只增不减」写在卡片说明里。读不到读数的机器直接跳过，不猜。 */
  const targetStats = useMemo(() => {
    if (!selectedSpec) return null;
    const tally = (pick: (vm: VmSummary) => number | undefined, target: number) => {
      let up = 0;
      let down = 0;
      let same = 0;
      for (const vm of guests) {
        const value = pick(vm);
        if (value == null || !Number.isFinite(value) || value <= 0) continue;
        if (value < target) up += 1;
        else if (value > target) down += 1;
        else same += 1;
      }
      return { up, down, same };
    };
    return {
      cores: tally((vm) => vm.maxcpu, selectedSpec.cores),
      memory: tally((vm) => vm.maxmem, selectedSpec.memory * 1024 * 1024),
    };
  }, [selectedSpec, guests]);

  /**
   * 列表能可靠给出的当前值，用来画「当前」一侧的区间：
   * 核数、内存（字节 → G）；容器的 maxdisk 就是 rootfs，可以进系统盘区间。
   * 虚拟机的 maxdisk 是磁盘总量而不是系统盘，不能拿来当当前盘（会显示错的
   * 增减方向），所以虚拟机不做系统盘区间。
   */
  const readings = useMemo(() => {
    const cores: number[] = [];
    const memoryGb: number[] = [];
    const diskGb: number[] = [];
    for (const vm of guests) {
      if (vm.maxcpu != null && vm.maxcpu > 0) cores.push(vm.maxcpu);
      if (vm.maxmem != null && vm.maxmem > 0) {
        memoryGb.push(Math.round(vm.maxmem / 1024 ** 3));
      }
      if (hasContainer && vm.maxdisk != null && vm.maxdisk > 0) {
        diskGb.push(Math.round(vm.maxdisk / 1024 ** 3));
      }
    }
    return { cores, memoryGb, diskGb };
  }, [guests, hasContainer]);

  useEffect(() => {
    if (!action) return;
    setTags('');
    setTagMode('append');
    setTarget('');
    setOnline(true);
    // 创建快照给一个当场可用的时间戳名字（批量还原不在这张弹窗里做，见菜单里的跳转）
    setSnapName(`snap-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}`);
    setSnapDesc('');
    setVmstate(false);
    setBalloon('');
    setAssignUser('');
    setAssignRole('owner');
    setAssignReason('');
    setSpecId('');
    setRestartAfter(false);
  }, [action]);

  const nodeOptions = nodes.map((n) => ({ label: n, value: n }));
  // 名字格式只约束「新建」：还原的目标是 PVE 里已有的快照，用是否真的存在
  // 来判定（后端逐台核对），前端不该拿创建规则把合法旧名字挡在门外。
  const snapNameError =
    action === 'snapshot' && snapName && !/^[A-Za-z][A-Za-z0-9_-]*$/.test(snapName)
      ? t('guestList.snap.nameError')
      : undefined;

  /* 内存气球：必须填，且是 >= 0 的整数（0 表示关掉气球驱动） */
  const balloonValue = balloon.trim() === '' ? NaN : Number(balloon);
  const balloonError =
    balloon.trim() === '' || !Number.isFinite(balloonValue) || balloonValue < 0
      ? t('guestList.bulkDialog.balloonError')
      : balloonValue > 0 && balloonValue < 128
        ? t('guestList.bulkDialog.balloonErrorMin')
        : undefined;

  const canSubmit =
    action === 'tag'
      ? Boolean(tags.trim())
      : action === 'migrate'
        ? Boolean(target)
        : action === 'balloon'
          ? !balloonError
          : action === 'assign'
            /* 必须选人：批量「清除归属」一次抹掉 N 台机器的归属，
               误点代价太大，要收回请单台操作 */
            ? Boolean(assignUser.trim())
            : action === 'snapshot'
              ? Boolean(snapName) && !snapNameError
              : action === 'spec_change'
                ? Boolean(specId)
                : false;

  const submit = () => {
    if (!action || !canSubmit) return;
    if (action === 'tag') onSubmit({ tags: tags.trim(), tag_mode: tagMode });
    /* 容器页固定带 restart（后端把 online 意图翻成 restart）；运行中的容器
       不带就会被 PVE 拒绝，而停机的容器不受影响 */
    else if (action === 'migrate')
      onSubmit({ target_node: target, online: hasContainer ? true : online });
    else if (action === 'balloon') onSubmit({ balloon: balloonValue });
    else if (action === 'assign')
      /* 两种角色共用同一个选人控件；空值在两边都是「清除」，后端会拒整批 */
      onSubmit(
        assignRole === 'steward'
          ? {
              role: 'steward',
              steward: assignUser.trim(),
              reason: assignReason.trim(),
            }
          : {
              role: 'owner',
              username: assignUser.trim(),
              reason: assignReason.trim(),
            },
      );
    else if (action === 'spec_change')
      onSubmit({ spec_id: specId, restart_after: restartAfter });
    else onSubmit({ name: snapName, description: snapDesc, vmstate });
  };

  /* 批量还原不在这张弹窗里做（它要逐台选快照，见上面的跳转），所以这里没有它的
     标题 / 说明；留着会让「打开一个没有输入框、Run 永远灰着」的老毛病再回来。 */
  const titles: Record<string, MessageKey> = {
    tag: 'guestList.bulkTag',
    migrate: 'guestList.bulkDialog.titleMigrate',
    balloon: 'guestList.bulkBalloon',
    snapshot: 'guestList.bulkSnapshot',
    assign: 'guestList.bulkDialog.titleAssign',
    spec_change: 'guestList.bulkDialog.titleSpecChange',
  };

  /** 当前值区间：各机不同就写 2–8C，只有一种值就写 2C */
  const rangeOf = (values: number[], unit: string) => {
    if (!values.length) return '—';
    const min = Math.min(...values);
    const max = Math.max(...values);
    return min === max ? `${min}${unit}` : `${min}–${max}${unit}`;
  };

  /** 卡片底色：整批只升 / 只降时沿用单台的绿 / 橙，混合时保持中性 */
  const tallyTone = (tally: BulkTally, known: boolean) => {
    if (!known) return 'same' as const;
    if (tally.up && tally.down) return 'mixed' as const;
    if (tally.up) return 'up' as const;
    if (tally.down) return 'down' as const;
    return 'same' as const;
  };

  /** 右上角标签：方向台数；读不到读数时退回「统一目标」，不谎报「不变」 */
  const tallyChips = (tally: BulkTally, known: boolean): BulkChip[] => {
    if (!known) return [{ tone: 'rule', text: t('specChange.bulkTargetChip') }];
    const chips: BulkChip[] = [];
    if (tally.up) {
      chips.push({ tone: 'up', text: t('specChange.bulkUp', { n: tally.up }) });
    }
    if (tally.down) {
      chips.push({ tone: 'down', text: t('specChange.bulkDown', { n: tally.down }) });
    }
    if (tally.same) {
      chips.push({ tone: 'same', text: t('specChange.bulkSame', { n: tally.same }) });
    }
    if (!chips.length) chips.push({ tone: 'same', text: t('specChange.diffSame') });
    return chips;
  };

  /* 批量预览：当前区间 → 统一目标，方向台数写在 chip 里 */
  const specPreview = (() => {
    if (!selectedSpec || !targetStats) return null;
    const cpuKnown = readings.cores.length > 0;
    const memKnown = readings.memoryGb.length > 0;
    const cpuChips = tallyChips(targetStats.cores, cpuKnown);
    const memChips = tallyChips(targetStats.memory, memKnown);
    const cpu = {
      from: rangeOf(readings.cores, 'C'),
      to: `${selectedSpec.cores}C`,
      tone: tallyTone(targetStats.cores, cpuKnown),
      chips: cpuChips,
    };
    const mem = {
      from: rangeOf(readings.memoryGb, 'G'),
      to: `${Math.round(selectedSpec.memory / 1024)}G`,
      tone: tallyTone(targetStats.memory, memKnown),
      chips: memChips,
    };
    const disk = {
      from: hasContainer ? rangeOf(readings.diskGb, 'G') : '—',
      to: `≥${selectedSpec.disk}G`,
    };
    const detail = (chips: BulkChip[], note?: string) =>
      [...chips.map((chip) => chip.text), note].filter(Boolean).join('，');
    return {
      cpu: {
        ...cpu,
        aria: t('specChange.bulkAria', {
          label: t('specChange.colCpu'),
          from: cpu.from,
          to: cpu.to,
          detail: detail(cpuChips),
        }),
      },
      mem: {
        ...mem,
        aria: t('specChange.bulkAria', {
          label: t('specChange.colMem'),
          from: mem.from,
          to: mem.to,
          detail: detail(memChips),
        }),
      },
      disk: {
        ...disk,
        aria: t('specChange.bulkAria', {
          label: t('specChange.colDisk'),
          from: disk.from,
          to: disk.to,
          detail: detail(
            [{ tone: 'rule', text: t('specChange.bulkDiskChip') }],
            t('specChange.bulkDiskNote'),
          ),
        }),
      },
    };
  })();

  return (
    <Modal
      open={Boolean(action)}
      onClose={onClose}
      title={
        action
          ? count === 1
            ? t(bulkActionKey(action))
            : t(titles[action] ?? 'guestList.bulkDialog.titleDefault')
          : t('guestList.bulkDialog.titleDefault')
      }
      description={t('guestList.bulkDialog.desc', {
        count,
        unit,
        noun,
        extra:
          action === 'snapshot'
            ? t(
                count === 1
                  ? 'guestList.bulkDialog.descSnapshotSingle'
                  : 'guestList.bulkDialog.descSnapshot',
              )
            : '',
      })}
      size={action === 'spec_change' ? 'lg' : 'sm'}
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button variant="primary" onClick={submit} loading={busy} disabled={!canSubmit}>
            {t('guestList.bulkDialog.run')}
          </Button>
        </>
      }
    >
      {action === 'tag' ? (
        <div className="flex flex-col gap-16">
          <Input
            label={t('guestList.bulkDialog.tagLabel')}
            required
            value={tags}
            onChange={(e) => setTags(e.target.value)}
            placeholder={t('guestList.bulkDialog.tagPlaceholder')}
            hint={t('guestList.bulkDialog.tagHint')}
          />
          <RadioGroup
            name="bulk-tag-mode"
            label={t('guestList.bulkDialog.tagMode')}
            value={tagMode}
            onChange={(v) => setTagMode(v as 'replace' | 'append')}
            options={[
              {
                label: t('guestList.bulkDialog.tagAppend'),
                value: 'append',
                hint: t('guestList.bulkDialog.tagAppendHint'),
              },
              {
                label: t('guestList.bulkDialog.tagReplace'),
                value: 'replace',
                hint: t('guestList.bulkDialog.tagReplaceHint'),
              },
            ]}
          />
        </div>
      ) : null}

      {action === 'migrate' ? (
        <div className="flex flex-col gap-16">
          {nodeOptions.length === 0 ? (
            <Notice tone="warning" title={t('guestList.migrate.noTargetTitle')}>
              {t('guestList.migrate.noTargetDesc')}
            </Notice>
          ) : (
            <Select
              label={t('guestList.migrate.targetLabel')}
              required
              placeholder={t('guestList.migrate.targetPlaceholder')}
              value={target}
              onChange={(e) => setTarget(e.target.value)}
              options={nodeOptions}
            />
          )}
          {/* 容器**没有在线迁移**（后端也是把「在线」翻译成「迁完启动」，
              见 bulk.py）：这里换成同一层语义的开关，别承诺不停机 */}
          {hasContainer ? (
            <>
              <Notice tone="info">{t('lxcMore.migrateDowntime')}</Notice>
              {/* 运行中的容器迁移后必须在目标节点启动（PVE 只接受 --restart）。
                  批量里各台状态混杂，逐台判会让开关变成一堆条件；这里固定带上
                  restart —— 对已停机的容器是 no-op，后端也只对运行中的生效 */}
              <Notice tone="info">{t('guestList.bulkDialog.ctRestartNotice')}</Notice>
            </>
          ) : (
            <>
              <Switch
                checked={online}
                onChange={setOnline}
                label={t('guestList.bulkDialog.onlineMigrate')}
                hint={t('guestList.bulkDialog.onlineMigrateHint')}
              />
              {/* 关机状态才能停机迁移：运行中的机器会在结果清单里逐台失败，
                  与其事后解释，不如现在就说明 */}
              {!online ? (
                <Notice tone="warning">
                  {t('guestList.bulkDialog.offlineRunningWarn')}
                </Notice>
              ) : null}
            </>
          )}
          <Notice tone="warning" title={t('guestList.bulkDialog.migrateWarnTitle')}>
            {t('guestList.bulkDialog.migrateWarnDesc')}
          </Notice>
        </div>
      ) : null}

      {action === 'balloon' ? (
        <div className="flex flex-col gap-16">
          <Input
            label={t('guestList.bulkDialog.balloonLabel')}
            required
            type="number"
            min={0}
            step={256}
            value={balloon}
            onChange={(e) => setBalloon(e.target.value)}
            error={balloon.trim() === '' ? undefined : balloonError}
            placeholder={t('guestList.bulkDialog.balloonPlaceholder')}
            hint={t('guestList.bulkDialog.balloonHint')}
          />
          <Notice tone="info" title={t('guestList.bulkDialog.balloonNoticeTitle')}>
            {t('guestList.bulkDialog.balloonNoticeDesc')}
          </Notice>
          {hasContainer ? (
            <Notice tone="warning" title={t('guestList.bulkDialog.balloonCtTitle')}>
              {t('guestList.bulkDialog.balloonCtDesc')}
            </Notice>
          ) : null}
        </div>
      ) : null}

      {action === 'spec_change' ? (
        <div className="flex flex-col gap-16">
          {specOptions.length ? (
            <SpecPicker specs={specOptions} value={specId} onChange={setSpecId} />
          ) : (
            <Notice tone="info" title={t('specChange.noSpecs')}>
              {t('specChange.noSpecsBody')}
            </Notice>
          )}
          {specPreview ? (
            <SpecDiffPanel
              title={t('specChange.diffTitle')}
              bulk
              note={t('specChange.bulkDiskNote')}
            >
              <BulkTile
                icon={<IconCpu size={14} />}
                label={t('specChange.colCpu')}
                from={specPreview.cpu.from}
                to={specPreview.cpu.to}
                beforeLabel={t('specChange.current')}
                afterLabel={t('specChange.diffAfter')}
                tone={specPreview.cpu.tone}
                chips={specPreview.cpu.chips}
                aria={specPreview.cpu.aria}
              />
              <BulkTile
                icon={<IconMemory size={14} />}
                label={t('specChange.colMem')}
                from={specPreview.mem.from}
                to={specPreview.mem.to}
                beforeLabel={t('specChange.current')}
                afterLabel={t('specChange.diffAfter')}
                tone={specPreview.mem.tone}
                chips={specPreview.mem.chips}
                aria={specPreview.mem.aria}
              />
              <BulkTile
                icon={<IconDisk size={14} />}
                label={t('specChange.colDisk')}
                from={specPreview.disk.from}
                to={specPreview.disk.to}
                beforeLabel={t('specChange.current')}
                afterLabel={t('specChange.diffAfter')}
                tone="same"
                chips={[{ tone: 'rule', text: t('specChange.bulkDiskChip') }]}
                aria={specPreview.disk.aria}
              />
            </SpecDiffPanel>
          ) : null}
          {!hasContainer ? (
            <Switch
              checked={restartAfter}
              onChange={setRestartAfter}
              label={t('specChange.restartAfter')}
              hint={t('guestList.bulkDialog.specRestartHint')}
            />
          ) : null}
        </div>
      ) : null}

      {action === 'assign' ? (
        <div className="flex flex-col gap-16">
          {/* 归属 vs 代管：两者都写在同一个 resource_owner/代管边上，但语义差很远
              （代管人只拿到运维权、不能转移归属），必须显式选一次 */}
          <RadioGroup
            name="bulk-assign-role"
            label={t('guestList.bulkDialog.assignRole')}
            value={assignRole}
            onChange={(v) => setAssignRole(v as 'owner' | 'steward')}
            options={[
              {
                label: t('guestList.bulkDialog.assignRoleOwner'),
                value: 'owner',
                hint: t('guestList.bulkDialog.assignRoleOwnerHint'),
              },
              {
                label: t('guestList.bulkDialog.assignRoleSteward'),
                value: 'steward',
                hint: t('guestList.bulkDialog.assignRoleStewardHint'),
              },
            ]}
          />
          <UserSelect
            label={
              assignRole === 'steward'
                ? t('guestList.bulkDialog.stewardField')
                : t('guestList.bulkDialog.assignField')
            }
            value={assignUser}
            onChange={setAssignUser}
            hint={
              assignRole === 'steward'
                ? t('guestList.bulkDialog.stewardHint')
                : t('guestList.bulkDialog.assignHint')
            }
          />
          <Input
            label={t('guestList.bulkDialog.assignReason')}
            placeholder={t('guestList.bulkDialog.assignReasonPlaceholder')}
            value={assignReason}
            maxLength={120}
            onChange={(e) => setAssignReason(e.target.value)}
            hint={t('guestList.bulkDialog.assignReasonHint')}
          />
          {assignRole === 'steward' ? (
            <Notice tone="info" title={t('guestList.bulkDialog.stewardWarnTitle')}>
              {t('guestList.bulkDialog.stewardWarnDesc')}
            </Notice>
          ) : (
            <Notice tone="warning" title={t('guestList.bulkDialog.assignWarnTitle')}>
              {t('guestList.bulkDialog.assignWarnDesc')}
            </Notice>
          )}
        </div>
      ) : null}

      {action === 'snapshot' ? (
        <div className="flex flex-col gap-16">
          <Input
            label={t('guestList.snap.nameLabel')}
            required
            value={snapName}
            onChange={(e) => setSnapName(e.target.value)}
            error={snapNameError}
            hint={t('guestList.bulkDialog.snapNameHint')}
          />
          <Input
            label={t('common.description')}
            value={snapDesc}
            onChange={(e) => setSnapDesc(e.target.value)}
          />
          {/* 容器没有内存状态，这个开关对容器页无意义 */}
          {hasContainer ? (
            <Notice tone="info" title={t('guestList.bulkDialog.snapCtTitle')}>
              {t('guestList.bulkDialog.snapCtDesc')}
            </Notice>
          ) : (
            <>
              <Switch
                checked={vmstate}
                onChange={setVmstate}
                label={t('guestList.bulkDialog.snapVmstate')}
                hint={t('guestList.bulkDialog.snapVmstateHint')}
              />
            </>
          )}
        </div>
      ) : null}

    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   批量操作范围确认：受影响的机器清单

   确认框里只写「将影响 N 台」是不够的 —— 跨页勾选时用户看不到其他页的机器，
   而「其他页有 30 台」正是最需要核对的部分。所以按「本页可见 / 其他页」分组
   逐台列出：

   · 名称、类型、当前状态、所属分组（PVE 资源池，未加入池的显示「未分组」）；
   · 落点（节点 · VMID）与来源连接只用于区分同名机器，不占主要位置；
   · 少量（≤ 8 台）：两块直接铺开，不加滚动条，窗口高度跟着内容走；
   · 较多：列表限高滚动、表头与分组头吸顶，几十上百台也不会把弹窗撑出屏幕；
   · 多连接合并时把来源连接一并写进「位置」，否则每行都挂一个相同的连接名只会添噪音。
   --------------------------------------------------------------------------- */
const SCOPE_SCROLL_THRESHOLD = 8;

const BulkScopeMachineList = memo(function BulkScopeMachineList({
  here,
  away,
  showConn,
  prefix,
  unit,
}: {
  /** 当前页可见的已选机器 */
  here: VmSummary[];
  /** 其他页的已选机器（当前页看不到） */
  away: VmSummary[];
  /** 多连接合并展示时是否额外显示来源连接 */
  showConn: boolean;
  /** 机器没有名字时的兜底前缀（VM / CT） */
  prefix: string;
  unit: string;
}) {
  const t = useT();
  const groups = useMemo(() => {
    const byLocation = (a: VmSummary, b: VmSummary) =>
      (a.connection_name || a.connection_id || '').localeCompare(
        b.connection_name || b.connection_id || '',
      ) ||
      a.node.localeCompare(b.node) ||
      a.vmid - b.vmid;
    return [
      {
        key: 'page',
        title: t('guestList.bulkScopeGroupPage'),
        rows: [...here].sort(byLocation),
      },
      {
        key: 'away',
        title: t('guestList.bulkScopeGroupAway'),
        rows: [...away].sort(byLocation),
      },
    ].filter((group) => group.rows.length > 0);
  }, [here, away, t]);

  const scroll = here.length + away.length > SCOPE_SCROLL_THRESHOLD;

  return (
    <div
      className={`bulk-scope-list${scroll ? ' is-scroll' : ''}`}
      role="region"
      aria-label={t('guestList.bulkScopeListAria')}
      tabIndex={scroll ? 0 : undefined}
    >
      <div className="bulk-scope-head" aria-hidden="true">
        <span>{t('guestList.bulkScopeColName')}</span>
        <span>{t('guestList.bulkScopeColType')}</span>
        <span>{t('guestList.bulkScopeColStatus')}</span>
        <span>{t('guestList.bulkScopeColGroup')}</span>
        <span>{t('guestList.bulkScopeColLocation')}</span>
      </div>
      {groups.map((group) => (
        <section className="bulk-scope-section" key={group.key}>
          <div className="bulk-scope-group-head">
            <span className="bulk-scope-group-title">
              <span
                className="bulk-scope-group-dot"
                data-group={group.key}
                aria-hidden="true"
              />
              {group.title}
            </span>
            <span className="bulk-scope-group-count">
              {t('guestList.bulkScopeGroupCount', {
                count: group.rows.length,
                unit,
              })}
            </span>
          </div>
          <div className="bulk-scope-rows">
            {group.rows.map((vm) => {
              const status = vm.operation
                ? operationMeta(vm.operation, vm.operation_started_at, t)
                : vmStatusMeta(vm.status, t);
              const name = vm.name || `${prefix} ${vm.vmid}`;
              /* 分组 = PVE 的资源池。没加入任何池的机器也要显式说「未分组」，
                 否则空着会被当成「信息还没加载出来」。 */
              const groupName = vm.pool || t('guestList.bulkScopeGroupNone');
              /* 多连接合并时把来源连接并进「位置」，少一列、窄屏也不挤 */
              const location = showConn
                ? `${vm.connection_name || vm.connection_id || '—'} · ${vm.node} · ${vm.vmid}`
                : `${vm.node} · ${vm.vmid}`;
              return (
                <div
                  className="bulk-scope-row"
                  key={`${vm.connection_id ?? ''}:${vm.node}/${vm.vmid}`}
                >
                  <span className="bulk-scope-name" title={name}>
                    {name}
                  </span>
                  <span className="bulk-scope-type">
                    {t(
                      guestTypeOf(vm) === 'lxc'
                        ? 'guestList.ct.noun'
                        : 'guestList.vm.noun',
                    )}
                  </span>
                  <span className="bulk-scope-status" data-status={vm.status}>
                    <span className="bulk-scope-dot" aria-hidden="true" />
                    {status.label}
                  </span>
                  <span
                    className="bulk-scope-pool"
                    title={`${t('guestList.bulkScopeGroupTitle')}: ${groupName}`}
                  >
                    {groupName}
                  </span>
                  <span className="bulk-scope-loc" title={location}>
                    {location}
                  </span>
                </div>
              );
            })}
          </div>
        </section>
      ))}
    </div>
  );
});
