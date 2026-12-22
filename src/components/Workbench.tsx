/* ==========================================================================
   pvecenter — 工作台（首页第一屏）
   ==========================================================================

   仪表盘原来的第一屏是六张「看」的卡片：KPI、节点、分布、容量、排行、任务。
   看完了「现在是什么样」，还缺一句「接下来该做什么」—— 也就是腾讯云控制台
   首屏那三块里的**待办 + 快捷操作**。

   这一块刻意不参与仪表盘的「编辑布局」：它是首页的固定引导区，用户把 KPI
   拖走了也不该把「待办」一起拖没；顺序与显隐在这里没有意义。

   数据全部复用既有接口，且尽可能复用既有 queryKey —— react-query 按 key
   去重，仪表盘与告警页/设置页同时打开时不会重复打后端：
     * 连接配置 / 连接状态    → ['connections'] / ['connections','status']
     * 待审批注册（管理员）   → ['users','pending']
     * 下发配额              → ['vms','quota']
     * 告警历史              → ['alerts']
     * 安全基线全平台总览     → ['baseline','fleet']

   每一项都按「值得为它打断用户吗」排序：连接断了 / 配额耗尽这类会**阻塞工作**
   的排前面，安全体检这类「越早越省事」的排后面。
   ========================================================================== */

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import {
  alertsApi,
  backupsApi,
  baselineApi,
  certsApi,
  clusterApi,
  connectionsApi,
  dashboardApi,
  nodesApi,
  templatesApi,
  usersApi,
  vmsApi,
} from '../api/endpoints';
import { useAuth } from '../hooks/useAuth';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { QuotaApprovalList, useQuotaApprovals } from './QuotaApproval';
import {
  IconAlert,
  IconBackup,
  IconBell,
  IconCertificate,
  IconChevronRight,
  IconCheck,
  IconFrp,
  IconLayout,
  IconPlug,
  IconPlus,
  IconServer,
  IconShield,
  IconShieldCheck,
  IconStorage,
  IconTasks,
  IconTemplate,
  IconUsers,
  IconVm,
} from './Icons';
import { formatBytes, formatRelative } from '../utils/format';
import { classifyTaskExit } from '../utils/status';
import { useT } from '../i18n';

/* ---------------------------------------------------------------------------
   类型
   --------------------------------------------------------------------------- */

/** 待办的紧急程度：决定左侧色条与图标配色，也决定排序 */
type TodoTone = 'danger' | 'warning' | 'info';

interface TodoItem {
  id: string;
  tone: TodoTone;
  /** 同色调内的先后顺序：数值越小越靠前（健康异常按硬故障 → 容量 → 告警 → 数据保护 → 证书 → 任务） */
  rank: number;
  title: string;
  detail: string;
  /** 点击后跳转的目标 */
  to: string;
  icon: ReactNode;
}

interface QuickAction {
  id: string;
  label: string;
  hint: string;
  /** 单键快捷键（小写，按下即触发） */
  key: string;
  to: string;
  icon: ReactNode;
}

/** 上手清单的一步：读真实数据自动打勾，整条清单一做完就自己收起来 */
interface SetupStep {
  id: string;
  label: string;
  desc: string;
  /** 点它去哪儿做这件事 */
  to: string;
  done: boolean;
  icon: ReactNode;
}

/**
 * 「不再显示上手清单」记到本地。
 *
 * 记的是**用户名**而不是一个 true：同一台浏览器上换一个管理员登录时，他也有
 * 自己的上手过程，不该被上一个人的「不再显示」一并关掉。
 */
const SETUP_DISMISS_KEY = 'pve_setup_checklist_dismissed';

function setupDismissedFor(username: string | undefined): boolean {
  if (!username) return true;
  try {
    return localStorage.getItem(SETUP_DISMISS_KEY) === username;
  } catch {
    return false;
  }
}

const TONE_ORDER: Record<TodoTone, number> = { danger: 0, warning: 1, info: 2 };

/* 与仪表盘各卡片保持同一套轮询节拍：同一 queryKey 的两处观察者错开偏移，
   避免同一 tick 里并发打多路接口（见 Dashboard 的 stagger 说明）。 */
const stagger = (ms: number | false, offset: number): number | false =>
  ms === false ? false : ms + offset;

/** 容量预测「将满」窗口：与容量卡片同一档（90 天内视为需要处理） */
const CAPACITY_SOON_DAYS = 90;
/** 证书到期提醒窗口：与证书通知的 30/14/7/3 分级对齐，待办只收 14 天内 */
const CERT_EXPIRING_DAYS = 14;
/** 待办明细最多点名几个对象，其余折叠成「等」 */
const TODO_DETAIL_MAX = 3;

/* 配额告急的判定：剩余台数不超过 2 台，或只剩不到 10% 的额度。
   两者取其一即可 —— 100 台的额度剩 8 台还很宽裕，3 台的额度剩 1 台就很紧。 */
const LOW_QUOTA_ABSOLUTE = 2;
const LOW_QUOTA_RATIO = 0.1;

/* ---------------------------------------------------------------------------
   工作台
   --------------------------------------------------------------------------- */

export function Workbench() {
  const navigate = useNavigate();
  const { isAdmin, hasPermission, user } = useAuth();

  /* 能力开关：没这个权限就不去请求、也不显示对应条目（否则一点就 403）。
     连接探活 / 待审批这两路还额外受后端权限约束 —— 管理员带用户级权限覆盖时
     可能没有 settings.manage / users.view，只按 isAdmin 发请求会换回 403。 */
  const canVmCreate = hasPermission('vm.create');
  const canCtCreate = hasPermission('ct.create');
  const canFrp = hasPermission('frp.view');
  const canAlert = hasPermission('alert.view');
  const canBaseline = hasPermission('baseline.view');
  const canNodes = hasPermission('node.view');
  const canManageSettings = hasPermission('settings.manage');
  const canViewUsers = hasPermission('users.view');
  const canViewTemplates = hasPermission('template.view');
  const canManageTemplates = hasPermission('template.manage');
  const canTasks = hasPermission('task.view');
  /* 备份页与证书页的只读入口权限：与后端 BACKUP_VIEW / CERT_VIEW 对齐。
     没有权限就不请求，也不显示对应待办，避免点进去只换来一屏 403。 */
  const canBackup =
    hasPermission('backup.view') ||
    hasPermission('vm.backup') ||
    hasPermission('ct.backup');
  const canCert = hasPermission('cert.view');
  /* 集群级健康（仲裁 / 节点离线 / 容量预测）与仪表盘节点卡片同口径：管理员视角。
     普通用户的首页只讲自己名下的机器，不把全集群的容量与仲裁塞给他。 */
  const canClusterHealth = isAdmin && canNodes;
  /* 额度审批的可见范围与后端列表一致：超管、租户管理员（tenant.quota.manage），
     以及持有 users.manage / settings.manage 的账号（后端允许他们审批）。 */
  const canApproveQuota =
    isAdmin ||
    hasPermission('tenant.quota.manage') ||
    hasPermission('users.manage') ||
    hasPermission('settings.manage');

  const t = useT();

  /* ---- 数据 ---- */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    staleTime: 60_000,
    enabled: isAdmin && canManageSettings,
  });

  const connStatusQuery = useQuery({
    queryKey: ['connections', 'status'],
    queryFn: connectionsApi.status,
    /* **不跟**「数据刷新间隔」，刻意固定在 3 分钟：这个接口逐台真实探活，
       按设置里的间隔（默认 30 秒、最小可到 5 秒）反复打会把 PVE 敲满。
       后端另有 30 秒缓存；多开标签也不会反复打 PVE。 */
    staleTime: 120_000,
    refetchInterval: canManageSettings ? 180_000 : false,
    enabled: isAdmin && canManageSettings,
  });

  const pendingQuery = useQuery({
    queryKey: ['users', 'pending'],
    queryFn: () => usersApi.list({ status: 'pending' }),
    staleTime: 60_000,
    enabled: isAdmin && canViewUsers,
  });

  /* 上手清单的两项「有没有」：至少一张模板、至少第二个成员。
     两个 key 都跟模板页 / 选人框一致，来回切页面不会重复打后端。 */
  const templatesQuery = useQuery({
    queryKey: ['templates', 'all', canManageTemplates ? 'withHidden' : 'visible'],
    queryFn: () => templatesApi.list(undefined, undefined, canManageTemplates),
    staleTime: 60_000,
    enabled: canViewTemplates,
  });

  const membersQuery = useQuery({
    queryKey: ['users', 'all'],
    queryFn: () => usersApi.list(),
    staleTime: 60_000,
    retry: false,
    enabled: isAdmin && canViewUsers,
  });

  const quotaQuery = useQuery({
    queryKey: ['vms', 'quota'],
    queryFn: vmsApi.quota,
    staleTime: 60_000,
  });

  /* 待审批的额度申请。与租户页共用同一个 query key，审批动作会让两边一起刷新。 */
  const approvalsQuery = useQuotaApprovals(canApproveQuota);
  const approvals = approvalsQuery.data?.items ?? [];

  const refresh = useRefreshInterval();
  const alertsQuery = useQuery({
    queryKey: ['alerts'],
    // 首页只看「还有几件事没解决」，不需要搜索：显式传空参，别把 React Query
    // 的上下文对象漏给 alertsApi.get（它的第一个参数是搜索词）
    queryFn: () => alertsApi.get(),
    refetchInterval: refresh,
    enabled: canAlert,
  });

  /* ---- 健康类待办的数据来源 ----
     全部复用仪表盘 / 节点页 / 备份页 / 证书页已有的 queryKey 与查询口径，
     页面间共享同一份缓存；受各自权限守卫约束，没权限的查询保持 disabled。 */
  const nodesQuery = useQuery({
    queryKey: ['nodes'],
    queryFn: nodesApi.list,
    refetchInterval: stagger(refresh, 250),
    enabled: canClusterHealth,
  });

  const fleetQuery = useQuery({
    queryKey: ['cluster', 'fleet-status'],
    queryFn: clusterApi.fleetStatus,
    refetchInterval: stagger(refresh, 1000),
    retry: false,
    enabled: canClusterHealth,
  });

  const capacityQuery = useQuery({
    queryKey: ['dashboard', 'capacity', 'month'],
    queryFn: () => dashboardApi.capacity('month'),
    refetchInterval: stagger(refresh, 2250),
    retry: false,
    enabled: canManageSettings,
  });

  const backupStatsQuery = useQuery({
    queryKey: ['backups', 'stats'],
    queryFn: () => backupsApi.stats(),
    refetchInterval: stagger(refresh, 1750),
    retry: false,
    enabled: canBackup,
  });

  const certsQuery = useQuery({
    queryKey: ['certs'],
    queryFn: certsApi.get,
    refetchInterval: refresh,
    retry: false,
    enabled: canCert,
  });

  /* 最近任务里的失败项：与仪表盘「最近任务」卡片共用同一份查询 */
  const failedTasksQuery = useQuery({
    queryKey: ['cluster', 'tasks', 8],
    queryFn: () => clusterApi.tasks({ limit: 8 }),
    refetchInterval: stagger(refresh, 1500),
    retry: false,
    enabled: isAdmin && canTasks,
  });

  /* 基线体检会并发去 SSH 每台受管主机（实测 3 秒，主机不可达时几十秒）—— 它是
     待办里**最不紧急**的一项，所以三件事一起做，别让它拖慢首页：

     * `stale=1`：有旧值就先返回、真扫放到后台（后端 reportcache 的 stale 通路），
       于是几乎每次打开都是毫秒级；
     * 缓存留久一点（staleTime 10 分钟、gcTime 30 分钟），来回切页面不重扫；
     * 不轮询、不在挂载 / 聚焦时重取。 */
  const baselineQuery = useQuery({
    queryKey: ['baseline', 'fleet'],
    queryFn: () => baselineApi.fleet(false, true),
    staleTime: 10 * 60_000,
    gcTime: 30 * 60_000,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    enabled: canBaseline,
  });

  /* ---- 待办聚合 ----
     排序先按紧急度（danger → warning → info），同色调内再按 rank：
     硬故障（连接 / 仲裁 / 节点离线）→ 容量将满 → 未恢复告警 → 备份失败 →
     证书临期 → 近期任务失败 → 审批与配额 → 安全基线。 */
  const todos = useMemo<TodoItem[]>(() => {
    const items: TodoItem[] = [];
    const joinNames = (names: string[]) => {
      const list = names.filter(Boolean);
      const shown = list.slice(0, TODO_DETAIL_MAX).join(t('wb.listSep'));
      return list.length > TODO_DETAIL_MAX ? shown + t('wb.todo.andMore') : shown;
    };

    /* 1) 连接未配置 / 2) 已配置的 PVE 连不上。
       这是最该先说的事：它一断，页面上到处都是空的，别让用户以为是数据不刷新。 */
    if (canManageSettings && connectionsQuery.data) {
      const connections = connectionsQuery.data;
      if (connections.length === 0) {
        items.push({
          id: 'conn-missing',
          tone: 'danger',
          rank: 10,
          title: t('wb.todo.connMissing'),
          detail: t('wb.todo.connMissingDetail'),
          to: '/settings',
          icon: <IconPlug size={16} />,
        });
      } else {
        const down = (connStatusQuery.data ?? []).filter((c) => !c.ok);
        if (down.length > 0) {
          items.push({
            id: 'conn-down',
            tone: 'danger',
            rank: 10,
            title: t('wb.todo.connDown', { n: down.length }),
            detail: joinNames(down.map((c) => c.name || c.host)),
            to: '/settings',
            icon: <IconAlert size={16} />,
          });
        }
      }
    }

    /* 3) 集群失去仲裁 / 4) 节点离线 ----
       仲裁丢失比单个节点离线更重：整个集群会进入只读保护，配额内的写操作全被拒。
       节点离线若来自「连接不可达」已在上面报过，不重复计入。 */
    const fleetConnections = fleetQuery.data?.connections ?? [];
    const lostQuorum = fleetConnections.filter((c) => c.quorate === false);
    if (lostQuorum.length > 0) {
      items.push({
        id: 'cluster-quorum',
        tone: 'danger',
        rank: 20,
        title: t('wb.todo.quorum', { n: lostQuorum.length }),
        detail: t('wb.todo.quorumDetail', {
          names: joinNames(lostQuorum.map((c) => c.name || c.host || '')),
        }),
        to: '/nodes',
        icon: <IconServer size={16} />,
      });
    }

    const unreachableConnectionIds = new Set(
      fleetConnections.filter((c) => !c.ok).map((c) => String(c.id)),
    );
    const offlineNodes = (nodesQuery.data ?? []).filter(
      (n) =>
        n.status !== 'online' &&
        !(n.connection_id && unreachableConnectionIds.has(String(n.connection_id))),
    );
    if (offlineNodes.length > 0) {
      items.push({
        id: 'nodes-offline',
        tone: 'danger',
        rank: 30,
        title: t('wb.todo.nodesOffline', { n: offlineNodes.length }),
        detail: joinNames(offlineNodes.map((n) => n.node)),
        to: '/nodes?filter=attention',
        icon: <IconServer size={16} />,
      });
    }

    /* 5) 容量预测将满：与容量卡片的 90 天结论同一档；30 天内视为高危 */
    const capacity = capacityQuery.data;
    if (
      capacity &&
      capacity.days_to_full != null &&
      capacity.days_to_full < CAPACITY_SOON_DAYS
    ) {
      const days = Math.max(0, Math.round(capacity.days_to_full));
      const usedPct =
        capacity.total_bytes > 0
          ? (capacity.current_used / capacity.total_bytes) * 100
          : 0;
      items.push({
        id: 'capacity',
        tone: days < 30 ? 'danger' : 'warning',
        rank: 40,
        title: t('wb.todo.capacity', { days }),
        detail: t('wb.todo.capacityDetail', {
          pct: usedPct.toFixed(1),
          used: formatBytes(capacity.current_used),
          total: formatBytes(capacity.total_bytes),
        }),
        to: '/storages',
        icon: <IconStorage size={16} />,
      });
    }

    /* 6) 待处理告警：**只数还没恢复的**。
       早先这里数的是历史条数（除「恢复」外的都算），但历史回答的是「发生过
       什么」—— 实测过：某个时刻一个对象都没在告警，待办却挂着 50 条，全是
       过去 27 小时里反复触发的旧记录。
       改用后端给的 active（正在告警中的对象）：它已经排除了已恢复的，以及
       来源被静默（停推）的。按目标去重，同一台机器的 CPU 与内存两条规则也
       只算一个对象。 */
    const activeAlarms = alertsQuery.data?.active ?? [];
    const alarmingTargets = Array.from(
      new Set(activeAlarms.map((a) => String(a.target || '')).filter(Boolean)),
    );
    if (alarmingTargets.length > 0) {
      const shown = alarmingTargets.slice(0, 3).join(t('wb.listSep'));
      items.push({
        id: 'alerts',
        tone: 'warning',
        rank: 50,
        title: t('wb.todo.alerts', { n: alarmingTargets.length }),
        detail: t('wb.todo.alertsDetail', {
          shown,
          more: alarmingTargets.length > 3 ? t('wb.todo.andMore') : '',
        }),
        to: '/alerts',
        icon: <IconBell size={16} />,
      });
    }

    /* 7) 备份任务失败：近 7 天统计来自 /backups/stats。最怕「要恢复时才发现
       最近一次备份是空的」，所以按失败中列出的目标点名到具体机器。 */
    const backupStats = backupStatsQuery.data;
    if (backupStats && backupStats.failed > 0) {
      const failedTargets = backupStats.failures.map((f) =>
        `${
          f.vmid ? `VM ${f.vmid}` : f.node
        }${f.connection_name ? ` · ${f.connection_name}` : ''}`,
      );
      items.push({
        id: 'backups-failed',
        tone: 'warning',
        rank: 60,
        title: t('wb.todo.backupsFailed', {
          n: backupStats.failed,
          days: backupStats.days,
        }),
        detail: joinNames(failedTargets),
        to: '/backups',
        icon: <IconBackup size={16} />,
      });
    }

    /* 8) 证书临期 / 已过期：只收 14 天内到期的启用站点（含已过期），
       剩余 3 天内或已过期升级为 danger */
    const expiringCerts = (certsQuery.data?.sites ?? [])
      .filter(
        (s) =>
          s.enabled !== false &&
          typeof s.days_left === 'number' &&
          s.days_left <= CERT_EXPIRING_DAYS,
      )
      .sort((a, b) => (a.days_left ?? 0) - (b.days_left ?? 0));
    if (expiringCerts.length > 0) {
      const soonestDays = expiringCerts[0].days_left ?? 0;
      items.push({
        id: 'certs-expiring',
        tone: soonestDays <= 3 ? 'danger' : 'warning',
        rank: 70,
        title: t('wb.todo.certsExpiring', {
          n: expiringCerts.length,
          days: CERT_EXPIRING_DAYS,
        }),
        detail: joinNames(expiringCerts.map((s) => s.domain || s.name)),
        to: '/certificates',
        icon: <IconCertificate size={16} />,
      });
    }

    /* 9) 最近任务里的非备份失败项：备份（vzdump）已由上一项按 7 天统计兜住，
       这里排除它，避免同一次失败出现两条待办；软件源更新（aptupdate）
       失败通常只是镜像源临时不可达，也不进工作台打扰 */
    const failedTasks = (failedTasksQuery.data ?? []).filter(
      (task) =>
        task.type !== 'vzdump' &&
        task.type !== 'aptupdate' &&
        classifyTaskExit(task.status, task.exitstatus) === 'failed',
    );
    if (failedTasks.length > 0) {
      items.push({
        id: 'tasks-failed',
        tone: 'warning',
        rank: 75,
        title: t('wb.todo.tasksFailed', { n: failedTasks.length }),
        detail: joinNames(failedTasks.map((task) => `${task.type} · ${task.node}`)),
        to: '/tasks',
        icon: <IconTasks size={16} />,
      });
    }

    /* 10) 待审批注册（管理员）：账号在门外等着，审批前一步也走不了 */
    const pendingCount = pendingQuery.data?.length ?? 0;
    if (canViewUsers && pendingCount > 0) {
      items.push({
        id: 'pending-users',
        tone: 'warning',
        rank: 80,
        title: t('wb.todo.pending', { n: pendingCount }),
        detail: t('wb.todo.pendingDetail'),
        to: '/users',
        icon: <IconUsers size={16} />,
      });
    }

    /* 11) 下发配额告急：快没额度了，等建不出来时才说就晚了 */
    const quota = quotaQuery.data;
    if (quota?.limited && quota.remaining !== null) {
      const ratio = quota.quota && quota.quota > 0 ? quota.remaining / quota.quota : 1;
      const tight =
        quota.remaining <= LOW_QUOTA_ABSOLUTE || ratio <= LOW_QUOTA_RATIO;
      if (tight) {
        const exhausted = quota.remaining <= 0;
        items.push({
          id: 'quota-low',
          tone: exhausted ? 'danger' : 'warning',
          rank: 85,
          title: exhausted
            ? t('wb.todo.quotaExhausted')
            : t('wb.todo.quotaLow', { n: quota.remaining }),
          /* 普通用户可能只受全局限额约束（个人额度没配），此时后端不下发
             上限数字（quota 为 null）—— 别拼出「上限 null」，直接给出路。 */
          detail:
            quota.quota == null
              ? t('quota.askAdmin')
              : t('wb.todo.quotaDetail', {
                  used: quota.used,
                  quota: quota.quota,
                  hint: exhausted ? '' : t('wb.todo.quotaAdjust'),
                }),
          to: canManageSettings ? '/settings' : '/vms',
          icon: <IconVm size={16} />,
        });
      }
    }

    /* 12) 安全基线：不阻塞工作，但越早处理代价越小 */
    const totals = baselineQuery.data?.totals;
    if (totals && totals.fail > 0) {
      items.push({
        id: 'baseline',
        tone: 'info',
        rank: 90,
        title: t('wb.todo.baseline', { n: totals.fail }),
        detail: t('wb.todo.baselineDetail', {
          hosts: totals.hosts,
          fixable: totals.fixable,
        }),
        to: '/security-baseline',
        icon: <IconShield size={16} />,
      });
    }

    return items.sort(
      (a, b) => TONE_ORDER[a.tone] - TONE_ORDER[b.tone] || a.rank - b.rank,
    );
  }, [
    canManageSettings,
    canViewUsers,
    connectionsQuery.data,
    connStatusQuery.data,
    fleetQuery.data,
    nodesQuery.data,
    capacityQuery.data,
    pendingQuery.data,
    quotaQuery.data,
    alertsQuery.data,
    backupStatsQuery.data,
    certsQuery.data,
    failedTasksQuery.data,
    baselineQuery.data,
    t,
  ]);

  /* ---- 上手清单 ----
     只给「负责把面板配起来的人」看（settings.manage）：连 PVE、准备镜像、建第一
     台机器、拉第二个成员 —— 这四件事有先后，散在四个页面里，新装完面板的人基本
     要靠猜。每一步的勾都读真实数据，不靠「点过了」这种自说自话的标记。 */
  const [setupDismissed, setSetupDismissed] = useState(() =>
    setupDismissedFor(user?.username),
  );

  const setupSteps = useMemo<SetupStep[]>(() => {
    const steps: SetupStep[] = [];
    /* 全局口径的「现有台数」：settings.manage 拿到的 quota 就是全平台的读数，
       所以这个数字能回答「这台面板上建过机器没有」，不只是「我建过没有」。 */
    const guestCount = quotaQuery.data?.used ?? 0;

    if (canManageSettings) {
      steps.push({
        id: 'conn',
        label: t('wb.setup.conn'),
        desc: t('wb.setup.connDesc'),
        to: '/settings',
        done: (connectionsQuery.data?.length ?? 0) > 0,
        icon: <IconPlug size={14} />,
      });
    }
    if (canViewTemplates) {
      steps.push({
        id: 'image',
        label: t('wb.setup.image'),
        desc: t('wb.setup.imageDesc'),
        to: '/templates',
        done: (templatesQuery.data?.length ?? 0) > 0,
        icon: <IconTemplate size={14} />,
      });
    }
    if (canVmCreate || canCtCreate) {
      steps.push({
        id: 'machine',
        label: t('wb.setup.machine'),
        desc: t('wb.setup.machineDesc'),
        to: canVmCreate ? '/vms/new' : '/lxc/new',
        done: guestCount > 0,
        icon: <IconVm size={14} />,
      });
    }
    if (canViewUsers) {
      steps.push({
        id: 'member',
        label: t('wb.setup.member'),
        desc: t('wb.setup.memberDesc'),
        to: '/users',
        /* 面板自带的那个管理员之外还有别人，才算「拉过人」。待审批的不算：
           他们还没通过，登不进来。 */
        done: (membersQuery.data?.length ?? 0) > 1,
        icon: <IconUsers size={14} />,
      });
    }
    return steps;
  }, [
    canManageSettings,
    canViewTemplates,
    canVmCreate,
    canCtCreate,
    canViewUsers,
    connectionsQuery.data,
    templatesQuery.data,
    membersQuery.data,
    quotaQuery.data,
    t,
  ]);

  /* 数据还没回来时先不画：先显示「未完成」再翻成「已完成」，比晚半秒出现更像
     出了故障。 */
  const setupReady =
    (!canManageSettings || !connectionsQuery.isPending) &&
    (!canViewTemplates || !templatesQuery.isPending) &&
    (!(canVmCreate || canCtCreate) || !quotaQuery.isPending) &&
    (!(isAdmin && canViewUsers) || !membersQuery.isPending);

  const setupDone = setupSteps.filter((step) => step.done).length;
  const showSetup =
    isAdmin &&
    canManageSettings &&
    !setupDismissed &&
    setupReady &&
    setupSteps.length > 0 &&
    setupDone < setupSteps.length;

  const dismissSetup = () => {
    setSetupDismissed(true);
    try {
      if (user?.username) localStorage.setItem(SETUP_DISMISS_KEY, user.username);
    } catch {
      /* 存不下就只关这一次 */
    }
  };

  /* ---- 快捷操作：按权限裁剪，最多 6 个（两列三行正好铺满，再多就不「快」了） ---- */
  const actions = useMemo<QuickAction[]>(() => {
    const list: QuickAction[] = [];

    if (canVmCreate) {
      list.push({
        id: 'create-vm',
        label: t('wb.action.createVm'),
        hint: t('wb.action.createVmHint'),
        key: 'c',
        to: '/vms/new',
        icon: <IconPlus size={15} />,
      });
    }
    /* 紧跟在「创建虚拟机」之后：这两件事是同一个动作的两端 ——
       先建机器，再把它提供的服务放出去。放到列表末尾就得跨两行去找。 */
    if (canFrp) {
      list.push({
        id: 'frp',
        label: t('wb.action.frp'),
        hint: t('wb.action.frpHint'),
        key: 'f',
        to: '/frp',
        /* 与侧边栏 / 页头同一枚隧道字形：同一个功能在哪儿都是同一个标志 */
        icon: <IconFrp size={15} />,
      });
    }
    if (canTasks) {
      list.push({
        id: 'tasks',
        label: t('wb.action.tasks'),
        hint: t('wb.action.tasksHint'),
        key: 't',
        to: '/tasks',
        icon: <IconTasks size={15} />,
      });
    }
    if (canAlert) {
      list.push({
        id: 'alerts',
        label: t('wb.action.alerts'),
        hint: t('wb.action.alertsHint'),
        key: 'a',
        to: '/alerts',
        icon: <IconBell size={15} />,
      });
    }
    if (canNodes) {
      list.push({
        id: 'nodes',
        label: t('wb.action.nodes'),
        hint: t('wb.action.nodesHint'),
        key: 'n',
        to: '/nodes',
        icon: <IconServer size={15} />,
      });
    }
    if (canBaseline) {
      list.push({
        id: 'baseline',
        label: t('wb.action.baseline'),
        hint: t('wb.action.baselineHint'),
        key: 'b',
        to: '/security-baseline',
        icon: <IconShield size={15} />,
      });
    }
    return list.slice(0, 6);
  }, [canVmCreate, canFrp, canTasks, canAlert, canNodes, canBaseline, t]);

  /* ---- 单键快捷键 ----
     只在「没在输入框里、没按修饰键」时生效：面板里到处是搜索框，若不加这层
     判断，用户在筛选框里打个 c 就被弹去创建虚拟机了。 */
  useEffect(() => {
    if (actions.length === 0) return;
    const handler = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.repeat) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.isContentEditable ||
          /^(input|textarea|select)$/i.test(target.tagName))
      ) {
        return;
      }
      const hit = actions.find((a) => a.key === event.key.toLowerCase());
      if (!hit) return;
      event.preventDefault();
      navigate(hit.to);
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [actions, navigate]);

  /* 健康类查询还没回来的情况：不能先报「待办已清空」，它们随时可能带出异常项。
     与 loading 分开写，因为「已清空」分支在刻意不等基线体检之后仍要看这几路。 */
  const healthPending =
    (canClusterHealth && (nodesQuery.isPending || fleetQuery.isPending)) ||
    (canManageSettings && capacityQuery.isPending) ||
    (canBackup && backupStatsQuery.isPending) ||
    (canCert && certsQuery.isPending) ||
    (isAdmin && canTasks && failedTasksQuery.isPending);

  /* 「最近检查」时间取所有参与待办判定的查询里最新的一次成功更新时间 */
  const checkedAt = Math.max(
    alertsQuery.dataUpdatedAt,
    quotaQuery.dataUpdatedAt,
    nodesQuery.dataUpdatedAt,
    fleetQuery.dataUpdatedAt,
    capacityQuery.dataUpdatedAt,
    backupStatsQuery.dataUpdatedAt,
    certsQuery.dataUpdatedAt,
    failedTasksQuery.dataUpdatedAt,
    baselineQuery.dataUpdatedAt,
  );

  /* 首屏还在等数据（且暂时没有待办可展示）时才铺骨架屏；
     已有待办就先显示，剩下的慢慢补，避免整块区域闪烁。

     这里**刻意不算基线体检**：那一项要 SSH 每台主机（几秒到几十秒），而它是
     待办里最不紧急的一条 —— 因为它把整块待办按住、让「连接断了」这种真正
     阻塞工作的事一起等，是本末倒置。它到了自己会补上来。 */
  const loading =
    todos.length === 0 &&
    ((canManageSettings && connectionsQuery.isPending) ||
      (canViewUsers && pendingQuery.isPending) ||
      (isAdmin && canViewUsers && membersQuery.isPending) ||
      (canViewTemplates && templatesQuery.isPending) ||
      quotaQuery.isPending ||
      (canApproveQuota && approvalsQuery.isPending) ||
      (canAlert && alertsQuery.isPending) ||
      healthPending);

  if (
    todos.length === 0 &&
    actions.length === 0 &&
    approvals.length === 0 &&
    !showSetup
  ) {
    return null;
  }

  return (
    <section className="wb" aria-label={t('wb.aria')}>
      <div className="wb-head">
        <div className="wb-head-title">
          <IconLayout size={16} />
          <span>{t('wb.title')}</span>
          {todos.length + approvals.length > 0 ? (
            <span
              className={`wb-head-count wb-tone-${
                todos.length > 0 ? todos[0].tone : 'warning'
              }`}
            >
              {t('wb.todoCount', { n: todos.length + approvals.length })}
            </span>
          ) : null}
        </div>
        <div className="wb-head-note">{t('wb.shortcutNote')}</div>
      </div>

      {/* ---- 上手清单：新装面板的四步棋，全部做完自己收起来 ---- */}
      {showSetup ? (
        <div className="wb-setup">
          <div className="wb-setup-head">
            <span className="wb-setup-title">{t('wb.setup.title')}</span>
            <span className="wb-setup-progress">
              {t('wb.setup.progress', {
                done: setupDone,
                total: setupSteps.length,
              })}
            </span>
            <span className="wb-setup-track" aria-hidden="true">
              <span
                className="wb-setup-fill"
                style={{
                  width: `${Math.round((setupDone / setupSteps.length) * 100)}%`,
                }}
              />
            </span>
            <button
              type="button"
              className="wb-setup-dismiss"
              onClick={dismissSetup}
            >
              {t('wb.setup.dismiss')}
            </button>
          </div>
          <ol className="wb-setup-steps">
            {setupSteps.map((step) => (
              <li key={step.id}>
                <button
                  type="button"
                  className={`wb-setup-step${step.done ? ' is-done' : ''}`}
                  onClick={() => navigate(step.to)}
                  title={step.desc}
                >
                  <span className="wb-setup-mark" aria-hidden="true">
                    {step.done ? <IconCheck size={11} /> : step.icon}
                  </span>
                  <span className="wb-setup-text">
                    <span className="wb-setup-label">{step.label}</span>
                    <span className="wb-setup-desc truncate">{step.desc}</span>
                  </span>
                  {step.done ? null : <IconChevronRight size={13} />}
                </button>
              </li>
            ))}
          </ol>
        </div>
      ) : null}

      <div className="wb-grid">
        {/* ---- 待办事项 ---- */}
        <div className="wb-col">
          <div className="wb-col-title">{t('wb.colTodos')}</div>

          {/* 额度审批排在最前：这是唯一一件「别人在等我」的事 */}
          {approvals.length > 0 ? (
            <div className="wb-approvals">
              <div className="wb-approvals-head">
                <span className="wb-approvals-icon" aria-hidden="true">
                  <IconShieldCheck size={15} />
                </span>
                <span className="wb-approvals-title">
                  {t('wb.approvalTitle', { n: approvals.length })}
                </span>
                <button
                  type="button"
                  className="wb-approvals-all"
                  onClick={() => navigate('/users?tab=tenants')}
                >
                  {t('wb.approvalAll')}
                  <IconChevronRight size={12} />
                </button>
              </div>
              <QuotaApprovalList items={approvals.slice(0, 2)} compact />
              {approvals.length > 2 ? (
                <div className="wb-approvals-more">
                  {t('wb.approvalMore', { n: approvals.length - 2 })}
                </div>
              ) : null}
            </div>
          ) : null}

          {loading ? (
            <div className="wb-list" aria-hidden="true">
              {[0, 1].map((i) => (
                <div key={i} className="skeleton wb-skeleton" />
              ))}
            </div>
          ) : todos.length === 0 &&
            approvals.length === 0 &&
            (baselineQuery.isPending || healthPending) ? (
            /* 体检或健康类查询还没回来：这时候不能先说「待办已清空」—— 它随时可能带出一条 */
            <div className="wb-list">
              <div className="skeleton wb-skeleton" />
            </div>
          ) : todos.length === 0 && approvals.length === 0 ? (
            <div className="wb-clear">
              <span className="wb-clear-icon" aria-hidden="true">
                <IconCheck size={17} />
              </span>
              <div className="wb-clear-text">
                <div className="wb-clear-title">{t('wb.clearTitle')}</div>
                <div className="wb-clear-desc">{t('wb.clearDesc')}</div>
                {checkedAt > 0 ? (
                  <div className="wb-clear-checked">
                    {t('wb.clearChecked', {
                      time: formatRelative(checkedAt),
                    })}
                  </div>
                ) : null}
              </div>
            </div>
          ) : todos.length === 0 ? null : (
            <div className="wb-list">
              {todos.map((todo) => (
                <button
                  key={todo.id}
                  type="button"
                  className={`wb-todo wb-tone-${todo.tone}`}
                  onClick={() => navigate(todo.to)}
                >
                  <span className="wb-todo-icon" aria-hidden="true">
                    {todo.icon}
                  </span>
                  <span className="wb-todo-main">
                    <span className="wb-todo-title">{todo.title}</span>
                    {todo.detail ? (
                      <span className="wb-todo-detail truncate">
                        {todo.detail}
                      </span>
                    ) : null}
                  </span>
                  <IconChevronRight size={14} />
                </button>
              ))}
            </div>
          )}
        </div>

        {/* ---- 快捷操作 ---- */}
        {actions.length > 0 ? (
          <div className="wb-col">
            <div className="wb-col-title">{t('wb.colActions')}</div>
            <div className="wb-actions">
              {actions.map((action) => (
                <button
                  key={action.id}
                  type="button"
                  className="wb-action"
                  title={t('wb.actionTitle', {
                    hint: action.hint,
                    key: action.key.toUpperCase(),
                  })}
                  aria-keyshortcuts={action.key}
                  onClick={() => navigate(action.to)}
                >
                  <span className="wb-action-icon" aria-hidden="true">
                    {action.icon}
                  </span>
                  <span className="wb-action-label truncate">
                    {action.label}
                  </span>
                  <kbd className="wb-kbd">{action.key.toUpperCase()}</kbd>
                </button>
              ))}
            </div>
          </div>
        ) : null}
      </div>
    </section>
  );
}
