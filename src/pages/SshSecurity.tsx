/* ==========================================================================
   pvecenter — SSH 登录安全（监测数据）

   数据分两种来源：
   * **本机**：面板直接读自己所在主机的日志与 fail2ban（见后端 sshguard）；
   * **受管主机**：面板用 SSH 凭据连上去执行固定几条命令，读回来后走同一套
     解析逻辑 —— 结构与本机完全一致，所以下面的表格可以复用。

   版式与「端口进程」页同一口径：
     · 顶部一条读数带（失败、来源、登录、未拦截、封禁）+ 一条结论条；
     · 攻击来源、封禁防护、本机登录、已知 IP 收进同一张面板，用视图切换；
     · 搜索与筛选都在面板标题行，明细表压到 12–13px 行高。

   主机凭据与告警策略**不在这里**：那些是偶尔改一次的配置，放在同一入口的
   另一个模块 SshSecurityConfig（/ssh-security/config）里，顶部模块切换一步可达。
   ========================================================================== */

import { useEffect, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query';
import { sshApi, sshFleetApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { AskAiButton } from '../components/AskAiButton';
import { PageShell } from '../components/Layout';
import { SshModuleNav } from '../components/SshModuleNav';
import { SshChipTabs, SshStatBar } from '../components/SshChrome';
import { Button, IconButton } from '../components/ui/Button';
import {
  Field,
  Input,
  SegmentedControl,
  Select,
  type SelectOptionItem,
} from '../components/ui/Input';
import { Table, sortRows, type Column, type SortState } from '../components/ui/Table';
import { Notice } from '../components/ui/EmptyState';
import {
  IconActivity,
  IconAlert,
  IconCheck,
  IconChevronDown,
  IconClose,
  IconCopy,
  IconLock,
  IconRefresh,
  IconSearch,
  IconShieldCheck,
} from '../components/Icons';
import { formatDateTime, formatNumber, formatRelative } from '../utils/format';
import { copyText } from '../utils/clipboard';
import { PagerBar, usePaged } from '../hooks/usePaged';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { LocalHostNotice, ManagedSourcesHint, useLocalHost } from '../components/LocalHostNotice';
import { useT } from '../i18n';
import type {
  Fail2banJail,
  FleetHost,
  SshFailureRow,
  SshKnownIp,
  SshLoginRow,
} from '../api/types';

/* 本页样式随页面懒加载，不进首屏包 */
import '../styles/ssh-security.css';

/* 监测数据是**现场采集**的：本机读日志，受管主机各拨一条 SSH 跑 journalctl 与
   fail2ban，一轮几秒到几十秒。所以缓存要留久一点 —— 5 分钟内再进这一页直接吃
   缓存、一个请求都不发；超过 5 分钟也是先把上次结果画出来、后台静默重采，页面
   不再空等一轮 SSH（与「端口进程 / 安全基线」同一口径）。 */
const SSH_STALE_TIME = 5 * 60_000;
/** 离开页面后缓存还留多久：去别的页看一眼再回来，不该重扫（默认只留 5 分钟）。 */
const SSH_GC_TIME = 30 * 60_000;

/* 面板主区：攻击来源 / 封禁防护（跟随作用域），本机登录 / 已知 IP（固定本机） */
type MonitorView = 'failures' | 'jails' | 'logins' | 'known';
type FailureFilter = 'all' | 'unbanned' | 'banned';
type LoginFilter = 'all' | 'new';
type KnownFilter = 'all' | 'active' | 'stale' | 'banned';
type KnownStatus = 'banned' | 'active' | 'stale';

/** 已知 IP 的「近期活跃」窗口：最近 30 天内有登录记录。 */
const KNOWN_ACTIVE_WINDOW = 30 * 86_400;

/** IPv4 按数值序排：各段补零后比较；IPv6 退回普通字符串比较。 */
function knownIpSortKey(ip: string): string {
  const parts = ip.split('.');
  if (parts.length === 4 && parts.every((part) => /^\d{1,3}$/.test(part))) {
    return parts.map((part) => part.padStart(3, '0')).join('.');
  }
  return ip.toLowerCase();
}

export function SshSecurity() {
  const t = useT();
  const { hasPermission, isAdmin } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  const canManage = hasPermission('ssh.manage');
  const [searchParams, setSearchParams] = useSearchParams();

  /* 面板本机是否已导入 —— 未导入时作用域里不出现本机，默认落到受管主机上 */
  const localHostInfo = useLocalHost();
  const [busy, setBusy] = useState(false);
  /** 「立即检测」单独一个忙碌态：封禁/信任时不该让检测按钮一起转圈 */
  const [checking, setChecking] = useState(false);
  const [banIp, setBanIp] = useState('');
  const [jailDraft, setJailDraft] = useState({
    jail: '',
    maxretry: 5,
    findtime: 600,
    bantime: 3600,
  });
  /** 自定义封禁策略是低频 + 写配置的高危操作，默认收起来 */
  const [showJailForm, setShowJailForm] = useState(false);
  /** jail 的封禁清单默认收起：一份清单不该把整节拖长 */
  const [openJail, setOpenJail] = useState<string | null>(null);
  /** 面板主区的四个视图。无论是否带主机作用域，进入监测页都默认「登录活动」。 */
  const [view, setView] = useState<MonitorView>('logins');
  /** 失败来源只看未拦截：多数巡检就是奔着「还有谁没封」来的 */
  const [failureFilter, setFailureFilter] = useState<FailureFilter>('all');
  const [loginFilter, setLoginFilter] = useState<LoginFilter>('all');
  const [knownFilter, setKnownFilter] = useState<KnownFilter>('all');
  /** 正在取消标记的已知 IP：只让这一行的按钮转圈，不锁住整张表 */
  const [knownBusy, setKnownBusy] = useState('');
  /** 当前视图的搜索词：表格一多，按 IP / 用户名 / 备注直接找 */
  const [search, setSearch] = useState('');
  /* 默认按次数倒序，与标题里的说明一致；用户点表头可以改成按最近一次排。 */
  const [failureSort, setFailureSort] = useState<SortState | null>({
    key: 'count',
    direction: 'desc',
  });
  /* 已知 IP 默认最近登录优先；点表头可改为按地址 / 备注 / 登录次数 / 最近登录排序。 */
  const [knownSort, setKnownSort] = useState<SortState | null>({
    key: 'last',
    direction: 'desc',
  });

  /* ---- 本机 ----
     本机数据只有管理员能读（后端按归属隔离），而且**必须已导入**（未导入是 409）。
     两个条件不满足就不发请求，免得一进页面就吃三个错误。 */
  const localReady = isAdmin && localHostInfo.enabled;
  /* 轮询间隔跟「设置 → 面板设置 → 数据刷新间隔」走（见 useRefreshInterval）。
     但这一页的两份数据都是**现场采集**（读日志 / SSH 每台主机），而后端给它们
     加了 2 分钟的采集缓存 —— 轮得比缓存还密只是重复读同一份，压到 60 秒起。
     要立刻看最新数据，用右上角「刷新」（它带 refresh=1 绕开缓存）。 */
  const refresh = useRefreshInterval();
  const pollInterval = refresh ? Math.max(refresh, 60_000) : false;
  const overviewQuery = useQuery({
    queryKey: ['ssh', 'overview'],
    queryFn: () => sshApi.overview(),
    enabled: localReady,
    staleTime: SSH_STALE_TIME,
    gcTime: SSH_GC_TIME,
    placeholderData: keepPreviousData,
    refetchInterval: pollInterval,
    retry: false,
  });
  /* 告警策略走只读接口：普通账号（ssh.view）看不到管理员专属的本机概览，
     但仍需要阈值来标红失败来源、显示正确的统计窗口。 */
  const policyQuery = useQuery({
    queryKey: ['ssh', 'policy'],
    queryFn: () => sshApi.policy(),
    staleTime: SSH_STALE_TIME,
    gcTime: SSH_GC_TIME,
    retry: false,
  });
  /* ---- 多机 ---- */
  const fleetQuery = useQuery({
    queryKey: ['ssh', 'fleet'],
    queryFn: () => sshFleetApi.overview(),
    staleTime: SSH_STALE_TIME,
    gcTime: SSH_GC_TIME,
    placeholderData: keepPreviousData,
    refetchInterval: pollInterval,
    retry: false,
  });
  const hostsQuery = useQuery({
    queryKey: ['ssh', 'hosts'],
    queryFn: sshFleetApi.hosts,
    /* 主机清单是配置：不常变，也不该为它每次进来打一次接口 */
    staleTime: 5 * 60_000,
    gcTime: SSH_GC_TIME,
    retry: false,
  });

  const local = overviewQuery.data;
  const fleet = fleetQuery.data;
  const hosts = hostsQuery.data ?? [];

  /* 本机也伪装成一台「受管主机」：下面所有面板都只认 FleetHost 这一种形状 */
  const localHost: FleetHost | null = local
    ? {
        id: 'local',
        name: local.report.source.host || t('ssh.localPanelName'),
        host: local.report.source.host || 'localhost',
        ok: local.report.source.available,
        error: local.report.source.available ? '' : local.report.source.detail,
        source: local.report.source,
        summary: local.report.summary,
        top_ips: local.report.top_ips,
        fail2ban: local.fail2ban,
      }
    : null;

  /* 作用域优先读 URL（配置页点主机名会带 ?scope=<id> 过来），没有时兜底：
     * 本机已导入 → 本机；
     * 本机状态还没回来 → 先按本机等待，避免先跳到受管主机再跳回来；
     * 否则 → 第一台已启用的受管主机。
     这样从配置页进来的主机、刷新、前进后退都能还原到同一台。 */
  const scopeParam = searchParams.get('scope') ?? '';
  const localScopePending = isAdmin && localHostInfo.state === undefined;
  const defaultScope = localScopePending
    ? 'local'
    : isAdmin && localHostInfo.enabled
      ? 'local'
      : (hosts.find((row) => row.enabled)?.id ?? '');
  const scopeId = scopeParam || defaultScope;

  /** 切换作用域时同步写回 URL，链接可直接分享 / 刷新不丢 */
  const changeScope = (next: string) => {
    const nextParams = new URLSearchParams(searchParams);
    if (next) nextParams.set('scope', next);
    else nextParams.delete('scope');
    setSearchParams(nextParams, { replace: true });
  };

  const fleetById = new Map((fleet?.hosts ?? []).map((item) => [item.id, item]));

  /* 当前作用域的数据：远程直接从 fleet 里取，本机走本机接口 */
  const current: FleetHost | null =
    scopeId === 'local' ? localHost : (fleetById.get(scopeId) ?? null);

  /* 登录活动与已知 IP 跟随当前主机作用域（不再固定读面板本机）：
     * 本机：仍只有管理员且已导入时可读（后端 hostscope 同样是这个门槛）；
     * 受管主机：主机可达时读它自己的落库记录，普通用户只能读自己名下主机。 */
  const loginsReady =
    scopeId === 'local' ? localReady : Boolean(scopeId && current?.ok);
  const loginsQuery = useQuery({
    queryKey: ['ssh', 'logins', scopeId],
    queryFn: () => sshFleetApi.hostLogins(scopeId, 100),
    enabled: loginsReady,
    /* 登录明细来自库里（巡检时落的），不是现读日志：留一分钟足够 */
    staleTime: 60_000,
    gcTime: SSH_GC_TIME,
    retry: false,
  });
  const knownQuery = useQuery({
    queryKey: ['ssh', 'known-ips', scopeId],
    queryFn: () => sshFleetApi.hostKnownIps(scopeId),
    enabled: loginsReady,
    /* 已知 IP 只有人工「信任 / 不再信任」才会变，且本地改动后自己会失效 */
    staleTime: 60_000,
    gcTime: SSH_GC_TIME,
    retry: false,
  });

  const policy = policyQuery.data?.policy ?? null;
  const jail = current?.fail2ban?.preferred || '';
  const windowHours = local?.window_hours ?? policy?.window_hours ?? 24;

  /* 当前作用域的封禁汇总 */
  const jails: Fail2banJail[] = current?.fail2ban?.details ?? [];
  const bannedNow = jails.reduce((sum, item) => sum + item.currently_banned, 0);
  const bannedTotal = jails.reduce((sum, item) => sum + item.total_banned, 0);

  /* 作用域下拉的选项：本机固定排第一，其余只列「已启用」的主机 ——
     与「端口进程 / 安全基线 / 登录审计」三页的主机选择器同一个口径。 */
  const scopeOptions: SelectOptionItem[] = [
    /* 本机要**已导入**且是管理员才出现：普通用户拿到 'local' 只会 403，
       未导入时更是 409 */
    ...(isAdmin && localHostInfo.enabled
      ? [{ value: 'local', label: t('ssh.localName') }]
      : []),
    ...hosts
      .filter((row) => row.enabled)
      .map((row) => ({
        value: row.id,
        /* 受管主机名通常就是虚拟机名：带上 VMID，选择器就能按它搜索 */
        label: `${row.name || row.host}${
          row.vmid != null ? `（VMID ${row.vmid}）` : ''
        }`,
      })),
  ];

  useEffect(() => {
    if (jail && !jailDraft.jail) setJailDraft((prev) => ({ ...prev, jail }));
  }, [jail, jailDraft.jail]);

  /* 手动刷新 = **真采一轮**：后端读接口带 2 分钟缓存（挡掉多人同时打开时的
     重复 SSH 与重复读日志），这里必须用 refresh=1 绕开它 —— 否则点了刷新看到的
     还是那份旧报告，像是按钮坏了。其余三份是便宜查询，直接重取即可。 */
  const refreshAll = () => {
    void (async () => {
      try {
        await Promise.all([
          ...(localReady
            ? [
                qc.fetchQuery({
                  queryKey: ['ssh', 'overview'],
                  queryFn: () => sshApi.overview(undefined, true),
                  staleTime: 0,
                }),
              ]
            : []),
          qc.fetchQuery({
            queryKey: ['ssh', 'fleet'],
            queryFn: () => sshFleetApi.overview(undefined, true),
            staleTime: 0,
          }),
        ]);
      } catch {
        /* 失败已经落在各自的 query 状态上（页面顶部与卡片里会显示），
           这里不必再弹一次 */
      } finally {
        /* 受管主机的登录明细由刚采集的 fleet 报告落库，必须等它完成再重取 */
        void loginsQuery.refetch();
        void knownQuery.refetch();
      }
    })();
    void hostsQuery.refetch();
    void policyQuery.refetch();
  };

  /* --------------------------------------------------------------- 操作 */

  const invalidateSsh = () => qc.invalidateQueries({ queryKey: ['ssh'] });

  const checkNow = async () => {
    setChecking(true);
    try {
      const res = await sshApi.check();
      toast.success(
        res.count ? t('ssh.checkHits', { n: res.count }) : t('ssh.checkDone'),
        res.count ? t('ssh.checkPushed') : undefined,
      );
      refreshAll();
    } catch (err) {
      toast.error(t('ssh.checkFailed'), errorMessage(err));
    } finally {
      setChecking(false);
    }
  };

  const ban = async (ip: string) => {
    if (!jail) {
      toast.warning(t('ssh.noJailTitle'), t('ssh.noJailHint'));
      return;
    }
    setBusy(true);
    try {
      await sshFleetApi.ban(scopeId, jail, ip);
      toast.success(
        t('ssh.bannedDone', { ip }),
        t('ssh.bannedDetail', { name: current?.name ?? '', jail }),
      );
      await invalidateSsh();
    } catch (err) {
      toast.error(t('ssh.banFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const unban = async (ip: string, jailName: string) => {
    setBusy(true);
    try {
      await sshFleetApi.unban(scopeId, jailName, ip);
      toast.success(t('ssh.unbannedDone', { ip }), current?.name);
      await invalidateSsh();
    } catch (err) {
      toast.error(t('ssh.unbanFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const saveJail = async () => {
    setBusy(true);
    try {
      const res = await sshFleetApi.saveJail(scopeId, jailDraft);
      toast.success(t('ssh.jailSaved'), res.path);
      await invalidateSsh();
    } catch (err) {
      toast.error(t('ssh.jailSaveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const trust = async (ip: string) => {
    if (!scopeId) return;
    setBusy(true);
    try {
      await sshFleetApi.hostTrustIp(scopeId, ip, t('ssh.trustNote'));
      toast.success(t('ssh.trusted', { ip }));
      await invalidateSsh();
    } catch (err) {
      toast.error(t('common.opFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const forget = async (ip: string) => {
    if (!scopeId || knownBusy) return;
    setKnownBusy(ip);
    try {
      await sshFleetApi.hostForgetIp(scopeId, ip);
      toast.success(t('ssh.untrusted', { ip }));
      await invalidateSsh();
    } catch (err) {
      toast.error(t('common.opFailed'), errorMessage(err));
    } finally {
      setKnownBusy('');
    }
  };

  const copyIp = async (ip: string) => {
    const ok = await copyText(ip);
    if (ok) toast.success(t('common.copied'), ip);
    else toast.error(t('common.copyFailed'), ip);
  };

  /* --------------------------------------------------------------- 表格 */

  /** 这个地址当前在哪个 jail 里被封着（不在任何 jail 里返回空串） */
  const bannedJail = (ip: string) =>
    jails.find((item) => item.banned_ips.includes(ip))?.jail ?? '';

  const failures = current?.top_ips ?? [];
  const logins = loginsQuery.data?.logins ?? [];
  const knownIps = knownQuery.data ?? [];
  const knownSet = useMemo(() => new Set(knownIps.map((row) => row.ip)), [knownIps]);
  const knownNowSeconds = Math.floor(Date.now() / 1000);
  const knownStatusOf = (row: SshKnownIp): KnownStatus => {
    if (bannedJail(row.ip)) return 'banned';
    const lastSeen = Number(row.last_seen) || 0;
    return knownNowSeconds - lastSeen <= KNOWN_ACTIVE_WINDOW ? 'active' : 'stale';
  };
  const knownStats = knownIps.reduce(
    (acc, row) => {
      const status = knownStatusOf(row);
      if (status === 'banned') acc.banned += 1;
      else if (status === 'active') acc.active += 1;
      else acc.stale += 1;
      return acc;
    },
    { active: 0, stale: 0, banned: 0 },
  );
  /* 「未拦截」是巡检里最常用的一个视图：把已经封住的地址折叠掉，
     剩下的才是需要动手的东西。 */
  const unbannedFailures = failures.filter((row) => !bannedJail(row.ip));

  /* 搜索：失败来源按 IP / 用户名，登录按用户 / IP，已知 IP 按地址 / 备注 */
  const keyword = search.trim().toLowerCase();
  const searchFailures = failures.filter(
    (row) =>
      !keyword ||
      row.ip.toLowerCase().includes(keyword) ||
      row.users.some((user) => user.toLowerCase().includes(keyword)),
  );
  const visibleFailures = searchFailures.filter((row) => {
    if (failureFilter === 'unbanned') return !bannedJail(row.ip);
    if (failureFilter === 'banned') return Boolean(bannedJail(row.ip));
    return true;
  });

  const searchLogins = logins.filter(
    (row) =>
      !keyword ||
      row.ip.toLowerCase().includes(keyword) ||
      row.username.toLowerCase().includes(keyword),
  );
  const visibleLogins = searchLogins.filter(
    (row) => loginFilter === 'all' || (Boolean(row.new_ip) && !knownSet.has(row.ip)),
  );

  const visibleKnown = knownIps.filter((row) => {
    if (
      keyword &&
      !row.ip.toLowerCase().includes(keyword) &&
      !(row.note ?? '').toLowerCase().includes(keyword)
    ) {
      return false;
    }
    if (knownFilter === 'all') return true;
    return knownStatusOf(row) === knownFilter;
  });

  /* 次数条的基准：当前过滤结果里失败最多的那个地址。用占比而不是绝对值，
     一行行读下来能直接看出「谁的攻击量最大」。 */
  const maxFailures = visibleFailures.reduce((max, row) => Math.max(max, row.count), 0) || 1;

  const failureColumns: Array<Column<SshFailureRow>> = [
    {
      key: 'ip',
      header: t('ssh.colIp'),
      width: 196,
      render: (row) => {
        const inJail = bannedJail(row.ip);
        return (
          <span className="sshs-ip">
            <span className="mono">{row.ip}</span>
            {inJail ? (
              <span
                className="sshs-tag is-danger"
                title={t('ssh.bannedInJail', { jail: inJail })}
              >
                <span className="sshs-tag-dot" aria-hidden="true" />
                {t('ssh.banned')}
              </span>
            ) : (
              <span className="sshs-tag is-warn" title={t('ssh.notBannedTitle')}>
                <span className="sshs-tag-dot" aria-hidden="true" />
                {t('ssh.filterUnbanned')}
              </span>
            )}
          </span>
        );
      },
    },
    {
      key: 'count',
      header: t('ssh.colCount'),
      width: 168,
      align: 'right',
      sortable: true,
      sortValue: (row) => row.count,
      render: (row) => {
        const high = Boolean(policy && row.count >= policy.max_failures);
        return (
          <span
            className="sshs-vol"
            title={t('ssh.thresholdTitle', { n: policy?.max_failures ?? '-' })}
          >
            <span className="sshs-vol-track" aria-hidden="true">
              <span
                className={`sshs-vol-fill${high ? ' is-high' : ''}`}
                style={{ width: `${Math.max(3, Math.round((row.count / maxFailures) * 100))}%` }}
              />
            </span>
            <b className={`sshs-vol-num${high ? ' is-high' : ''}`}>
              {formatNumber(row.count)}
            </b>
          </span>
        );
      },
    },
    {
      key: 'users',
      header: t('ssh.colUsers'),
      /* 不写宽度时这一列会吃掉整张表的剩余宽度：地址与次数都挤在左侧，
         中间留出一大片空白。给一个上限附近的宽度，让富余量摊到各列。 */
      width: 320,
      className: 'sshs-col-optional',
      render: (row) => (
        <span className="sshs-users mono" title={row.users.join('、')}>
          {row.users.slice(0, 3).join('、') || '—'}
          {row.users.length > 3 ? ` +${row.users.length - 3}` : ''}
        </span>
      ),
    },
    {
      key: 'last',
      header: t('ssh.colLast'),
      width: 96,
      align: 'right',
      className: 'sshs-col-optional',
      sortable: true,
      sortValue: (row) => row.last_ts,
      render: (row) => (
        <span
          className="sshs-muted"
          title={`${t('ssh.colFirst')}：${formatDateTime(row.first_ts)}`}
        >
          {formatRelative(row.last_ts)}
        </span>
      ),
    },
    {
      key: 'ops',
      header: t('common.actions'),
      width: 150,
      align: 'right',
      render: (row) => {
        if (!canManage) return <span className="sshs-muted">{t('sshConfig.readOnly')}</span>;
        const inJail = bannedJail(row.ip);
        return (
          <span className="sshs-acts">
            {/* 已经封着的地址，按钮直接变成「解封」——省掉「先去上面找它」这一步 */}
            {inJail ? (
              <Button
                size="sm"
                variant="ghost"
                disabled={busy}
                title={t('ssh.unbanTitle', { jail: inJail, ip: row.ip })}
                onClick={() => void unban(row.ip, inJail)}
              >
                {t('ssh.unban')}
              </Button>
            ) : (
              <Button
                size="sm"
                variant="ghost"
                disabled={busy || !canBan}
                title={canBan ? t('ssh.banTitle', { ip: row.ip, jail }) : t('ssh.noJail')}
                onClick={() => void ban(row.ip)}
              >
                {t('ssh.ban')}
              </Button>
            )}
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              title={t('ssh.trustTitle', { ip: row.ip })}
              onClick={() => void trust(row.ip)}
            >
              {t('ssh.trust')}
            </Button>
          </span>
        );
      },
    },
  ];

  const loginColumns: Array<Column<SshLoginRow>> = [
    {
      key: 'user',
      header: t('ssh.colUser'),
      width: 150,
      render: (row) => (
        <span className="sshs-ident">
          <span className="mono">{row.username || '—'}</span>
          {row.new_ip && !knownSet.has(row.ip) ? (
            <span className="sshs-tag is-warn" title={t('ssh.newIpTitle')}>
              {t('ssh.newIp')}
            </span>
          ) : null}
        </span>
      ),
    },
    {
      key: 'ip',
      header: t('ssh.colIp'),
      width: 176,
      render: (row) => <span className="mono sshs-cell-strong">{row.ip}</span>,
    },
    {
      key: 'method',
      header: t('ssh.colMethod'),
      width: 120,
      className: 'sshs-col-optional',
      render: (row) => <span className="sshs-muted">{row.method || '—'}</span>,
    },
    {
      key: 'time',
      header: t('ssh.colTime'),
      width: 100,
      align: 'right',
      render: (row) => (
        <span className="sshs-muted" title={formatDateTime(row.ts)}>
          {formatRelative(row.ts)}
        </span>
      ),
    },
    {
      key: 'ops',
      header: t('common.actions'),
      width: 104,
      align: 'right',
      render: (row) => {
        if (!canManage) return <span className="sshs-muted">{t('sshConfig.readOnly')}</span>;
        return knownSet.has(row.ip) ? (
          <span className="sshs-muted">{t('ssh.knownMark')}</span>
        ) : (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            title={t('ssh.trustTitle', { ip: row.ip })}
            onClick={() => void trust(row.ip)}
          >
            {t('ssh.trust')}
          </Button>
        );
      },
    },
  ];

  const knownColumns: Array<Column<SshKnownIp>> = [
    {
      key: 'ip',
      header: t('ssh.colIp'),
      width: 236,
      sortable: true,
      sortValue: (row) => knownIpSortKey(row.ip),
      render: (row) => {
        const status = knownStatusOf(row);
        const inJail = bannedJail(row.ip);
        return (
          <span className="sshs-ip sshs-known-ip">
            <span className="mono">{row.ip}</span>
            {status === 'banned' ? (
              <span
                className="sshs-tag is-danger"
                title={inJail ? t('ssh.bannedInJail', { jail: inJail }) : undefined}
              >
                <span className="sshs-tag-dot" aria-hidden="true" />
                {t('ssh.knownStatusBanned')}
              </span>
            ) : status === 'active' ? (
              <span className="sshs-tag is-ok" title={t('ssh.knownStatusTitleActive')}>
                <span className="sshs-tag-dot" aria-hidden="true" />
                {t('ssh.knownStatusActive')}
              </span>
            ) : (
              <span className="sshs-tag is-muted" title={t('ssh.knownStatusTitleStale')}>
                {t('ssh.knownStatusStale')}
              </span>
            )}
            <IconButton
              className="sshs-copy-btn"
              label={t('ssh.copyIp', { ip: row.ip })}
              onClick={() => void copyIp(row.ip)}
            >
              <IconCopy size={13} />
            </IconButton>
          </span>
        );
      },
    },
    {
      key: 'note',
      header: t('ssh.knownNote'),
      width: 140,
      sortable: true,
      sortValue: (row) => row.note ?? '',
      render: (row) =>
        row.note ? (
          <span className="sshs-known-note" title={row.note}>
            {row.note}
          </span>
        ) : (
          <span className="sshs-muted">{t('ssh.knownNoteEmpty')}</span>
        ),
    },
    {
      key: 'hits',
      header: t('ssh.colHits'),
      width: 112,
      align: 'right',
      sortable: true,
      sortValue: (row) => (typeof row.hits === 'number' ? row.hits : 0),
      render: (row) => (
        <span className="sshs-cell-strong">
          {typeof row.hits === 'number' ? formatNumber(row.hits) : '—'}
        </span>
      ),
    },
    {
      key: 'last',
      header: t('ssh.colLastSeen'),
      width: 112,
      align: 'right',
      sortable: true,
      sortValue: (row) => Number(row.last_seen) || 0,
      render: (row) => (
        <span
          className="sshs-muted"
          title={`${t('ssh.colFirst')}：${formatDateTime(row.first_seen)} · ${formatDateTime(row.last_seen)}`}
        >
          {formatRelative(row.last_seen)}
        </span>
      ),
    },
    {
      key: 'ops',
      header: t('common.actions'),
      width: 96,
      align: 'right',
      render: (row) =>
        canManage ? (
          <span className="sshs-acts">
            <Button
              size="sm"
              variant="ghost"
              className="sshs-known-untrust"
              loading={knownBusy === row.ip}
              disabled={Boolean(knownBusy) && knownBusy !== row.ip}
              title={t('ssh.untrustTitle', { ip: row.ip })}
              onClick={() => void forget(row.ip)}
            >
              {t('ssh.untrust')}
            </Button>
          </span>
        ) : (
          <span className="sshs-muted">{t('sshConfig.readOnly')}</span>
        ),
    },
  ];

  /* --------------------------------------------------------------- 渲染 */

  /* 「加载中」只看一件事：**当前作用域还没有任何数据**。
     作用域内的旧值先画出来，后台刷新由顶栏的「检查于」体现。 */
  const scopeLoading =
    scopeId === 'local'
      ? !local && (localHostInfo.state === undefined || overviewQuery.isPending)
      : !fleet && fleetQuery.isPending;

  /* 采集时间跟着作用域走：远程作用域下显示本机报告的采集时间会误导人。 */
  const scopeGeneratedAt =
    scopeId === 'local' ? local?.report.generated_at : fleet?.generated_at;

  /* 三张长表格各自分页：失败排行最多 50 条、登录明细 100 条、已知 IP 不封顶。
     失败来源先在整份数据上排序，再切页 —— 只排当前页会让人以为「第二页又乱了」。 */
  const sortedFailures = useMemo(
    () => sortRows(visibleFailures, failureColumns, failureSort),
    // failureColumns 每次渲染重建，但列定义只依赖 t / policy，排序结果仍然稳定
    [visibleFailures, failureColumns, failureSort],
  );
  const failurePage = usePaged(sortedFailures, `${scopeId}:${failureFilter}:${keyword}`);
  const loginPage = usePaged(visibleLogins, `${scopeId}:${loginFilter}:${keyword}`);
  const sortedKnown = useMemo(
    () => sortRows(visibleKnown, knownColumns, knownSort),
    // knownColumns 每次渲染重建，但列定义只依赖 t / knownStatusOf，排序结果仍然稳定
    [visibleKnown, knownColumns, knownSort],
  );
  const knownPage = usePaged(
    sortedKnown,
    `${scopeId}:${knownFilter}:${keyword}:${knownSort?.key ?? ''}:${knownSort?.direction ?? ''}`,
  );

  /* 当前作用域的展示名与 fail2ban 状态：标题、徽章、提示条共用一份。 */
  const scopeName = current?.name || (scopeId === 'local' ? t('ssh.localName') : '');
  const f2b = current?.fail2ban;
  const f2bRunning = Boolean(f2b?.running);
  const f2bLabel = !f2b?.installed
    ? t('ssh.f2bAbsent')
    : f2bRunning
      ? t('ssh.f2bRunning')
      : t('ssh.f2bStopped');
  /* 手动封禁只在「主机可达 + fail2ban 在跑」时可用，否则点了也只会失败 */
  const canBan = canManage && Boolean(f2b?.installed) && f2bRunning && Boolean(current?.ok);

  /* 一条能直接读的结论，代替「几个数字自己拼」。 */
  const topFailure = failures[0] ?? null;
  const topFailureJail = topFailure ? bannedJail(topFailure.ip) : '';
  const otherUnbanned = topFailure
    ? failures.filter((row) => row.ip !== topFailure.ip && !bannedJail(row.ip)).length
    : 0;
  const insight = scopeLoading
    ? t('ssh.gathering')
    : !scopeId
      ? t('ssh.noScopeBody')
      : !current
        ? t('ssh.insightUnavailable')
        : current.summary.failures === 0
          ? t('ssh.insightClear', { hours: windowHours })
          : topFailure
            ? t('ssh.insightTop', {
                ip: topFailure.ip,
                n: formatNumber(topFailure.count),
                state: topFailureJail
                  ? t('ssh.insightBanned')
                  : t('ssh.insightNotBanned'),
              }) +
              (otherUnbanned > 0
                ? t('ssh.insightUnbanned', { n: otherUnbanned })
                : '')
            : t('ssh.insightClear', { hours: windowHours });

  /* 攻击来源区的三种「没内容」：没有作用域、主机读不到、主机已消失。 */
  const failureNotice = !scopeId && !scopeLoading
    ? {
        tone: 'info' as const,
        title: t('ssh.noScopeTitle'),
        body: t('ssh.noScopeBody'),
        action: (
          <Link className="btn btn-secondary btn-sm" to="/ssh-security/config">
            {t('ssh.goConfig')}
          </Link>
        ),
      }
    : current && !current.ok
      ? {
          tone: 'warning' as const,
          title: t('ssh.readErrorTitle', { name: current.name }),
          body: (
            <>
              {current.error || t('ssh.unknownReason')}
              {scopeId !== 'local' ? (
                <span className="sshs-note">{t('ssh.readErrorHint')}</span>
              ) : null}
            </>
          ),
          action: null,
        }
      : !current && !scopeLoading
        ? {
            tone: 'warning' as const,
            title: t('ssh.hostGoneTitle'),
            body: t('ssh.hostGoneBody'),
            action: null,
          }
        : null;

  /* 读数带：拦截率不再画环，直接给「未拦截」一个数，其余是背景读数。 */
  const blockedCount = Math.max(0, failures.length - unbannedFailures.length);
  const blockPct = failures.length
    ? Math.round((blockedCount / failures.length) * 100)
    : 0;
  const reachableAll = Boolean(fleet && fleet.totals.reachable === fleet.totals.hosts);

  const verdictTone = scopeLoading
    ? 'accent'
    : !scopeId || !current
      ? 'warn'
      : !current.ok
        ? 'warn'
        : unbannedFailures.length
          ? 'danger'
          : 'success';

  /* 一句结论：每种状态只写一种说法，结论条与读数都从这里取 */
  const verdict = scopeLoading
    ? t('common.loading')
    : !scopeId
      ? t('ssh.verdictNone')
      : !current
        ? t('ssh.hostGoneTitle')
        : !current.ok
          ? t('ssh.readErrorTitle', { name: current.name })
          : current.summary.failures === 0
            ? t('ssh.verdictClear', { hours: windowHours })
            : unbannedFailures.length === 0
              ? t('ssh.verdictBlocked')
              : t('ssh.verdictOpen', { n: unbannedFailures.length });

  const verdictIcon = scopeLoading ? (
    <IconActivity size={14} />
  ) : verdictTone === 'success' ? (
    <IconCheck size={14} />
  ) : verdictTone === 'danger' ? (
    <IconAlert size={14} />
  ) : (
    <IconLock size={14} />
  );

  /* 结论条右侧只放一个「现在能做」的动作，不同时摆三四个按钮 */
  const verdictAction = scopeLoading ? null : !scopeId || !current ? (
    <Link className="btn btn-secondary btn-sm" to="/ssh-security/config">
      {t('ssh.goConfig')}
    </Link>
  ) : !current.ok ? null : unbannedFailures.length ? (
    <Button
      size="sm"
      variant="secondary"
      onClick={() => {
        setView('failures');
        setFailureFilter('unbanned');
      }}
    >
      {t('ssh.actionReview')}
    </Button>
  ) : f2b && !f2bRunning ? (
    <Button size="sm" variant="secondary" onClick={() => setView('jails')}>
      {t('ssh.actionJails')}
    </Button>
  ) : f2b && !f2b.installed ? (
    <Button size="sm" variant="secondary" onClick={() => setView('jails')}>
      {t('ssh.actionJails')}
    </Button>
  ) : null;

  const failureFilterOptions = [
    { value: 'all' as const, label: t('ssh.filterAll'), count: failures.length },
    {
      value: 'unbanned' as const,
      label: t('ssh.filterUnbanned'),
      count: unbannedFailures.length,
      tone: 'danger' as const,
    },
    {
      value: 'banned' as const,
      label: t('ssh.filterBanned'),
      count: blockedCount,
    },
  ];

  const loginFilterOptions = [
    { value: 'all' as const, label: t('ssh.filterAll'), count: logins.length },
    {
      value: 'new' as const,
      label: t('ssh.filterNew'),
      count: logins.filter((row) => Boolean(row.new_ip) && !knownSet.has(row.ip)).length,
      tone: 'warning' as const,
    },
  ];

  const knownFilterOptions = [
    { value: 'all' as const, label: t('ssh.filterAll'), count: knownIps.length },
    {
      value: 'active' as const,
      label: t('ssh.knownStatusActive'),
      count: knownStats.active,
      tone: 'success' as const,
    },
    {
      value: 'stale' as const,
      label: t('ssh.knownStatusStale'),
      count: knownStats.stale,
    },
    {
      value: 'banned' as const,
      label: t('ssh.knownStatusBanned'),
      count: knownStats.banned,
      tone: 'danger' as const,
    },
  ];

  const viewOptions: Array<{ label: string; value: MonitorView }> = [
    { label: t('ssh.viewLogins'), value: 'logins' },
    { label: t('ssh.viewKnown'), value: 'known' },
    { label: t('ssh.viewFailures'), value: 'failures' },
    { label: t('ssh.viewJails'), value: 'jails' },
  ];

  const viewCount =
    view === 'failures'
      ? failures.length
      : view === 'jails'
        ? jails.length
        : view === 'logins'
          ? logins.length
          : knownIps.length;

  const searchPlaceholder =
    view === 'logins' ? t('ssh.searchLogins') : t('ssh.searchKnown');
  const showSearch =
    view === 'failures' ||
    ((view === 'logins' || view === 'known') && loginsReady);

  /* 切换视图时清掉搜索词与筛选：上一个视图的关键词留在下一个视图里只会让人
     以为「数据没了」。 */
  const switchView = (next: MonitorView) => {
    setView(next);
    setSearch('');
    if (next === 'failures') setFailureFilter('all');
    if (next === 'logins') setLoginFilter('all');
    if (next === 'known') setKnownFilter('all');
  };

  const resetKnownFilters = () => {
    setSearch('');
    setKnownFilter('all');
  };

  /* 仅在明确选中「面板本机」但本机不可读时提示（普通管理员未导入 / 非管理员）。
     受管主机作用域不再落到这条管理员专属提示上。 */
  const localNotice =
    scopeId === 'local' && !localReady ? (
      isAdmin && !localHostInfo.state ? (
        <div className="sshs-panel-body">
          <p className="sshs-loading">{t('common.loading')}</p>
        </div>
      ) : (
        <div className="sshs-panel-body">
          {isAdmin ? (
            <Notice
              tone="info"
              title={t('ssh.localPendingTitle')}
              action={
                <Link className="btn btn-secondary btn-sm" to="/ssh-security/config">
                  {t('ssh.goConfig')}
                </Link>
              }
            >
              {t('ssh.localPendingLine')}
            </Notice>
          ) : (
            <Notice tone="info" title={t('ssh.localNotManagedTitle')}>
              {t('ssh.localNotManagedBody')}
            </Notice>
          )}
        </div>
      )
    ) : null;

  /* 登录活动 / 已知 IP 的空态与失败态：本机沿用本机提示，受管主机沿用
     作用域级的错误 / 无主机提示。 */
  const loginNotice =
    scopeId === 'local'
      ? localNotice
      : failureNotice
        ? (
          <div className="sshs-panel-body">
            <Notice
              tone={failureNotice.tone}
              title={failureNotice.title}
              action={failureNotice.action}
            >
              {failureNotice.body}
            </Notice>
          </div>
        )
        : null;

  return (
    <PageShell
      className="sshs-page"
      title={t('ssh.pageTitle')}
      subtitle={t('ssh.pageSubtitle')}
      /* 来源说明挂在副标题旁：两个子页面都渲染同一行，切换时页签不会上下跳 */
      subtitleExtra={<ManagedSourcesHint />}
      actions={
        <div className="form-row">
          {canManage ? (
            <Button
              size="sm"
              variant="primary"
              icon={<IconShieldCheck size={14} />}
              loading={checking}
              onClick={() => void checkNow()}
            >
              {t('ssh.checkNow')}
            </Button>
          ) : null}
          <Button
            size="sm"
            variant="ghost"
            icon={<IconRefresh size={14} />}
            loading={fleetQuery.isFetching}
            onClick={refreshAll}
          >
            {t('common.refresh')}
          </Button>
        </div>
      }
    >
      {/* 面板本机未导入时提示一次（来源说明已挪到页头副标题旁） */}
      <LocalHostNotice />

      {/* 模块切换 + 作用域：页签靠左，作用域与状态说明靠右，一条底线收口 */}
      <SshModuleNav
        active="monitor"
        side={
          <>
            <Select
              aria-label={t('ssh.scopeLabel')}
              value={scopeId}
              onChange={(event) => changeScope(event.target.value)}
              options={scopeOptions}
              searchable
              style={{ maxWidth: 300 }}
            />
            {scopeId ? <AskAiButton hostId={scopeId} question={t('ai.askFromSsh')} /> : null}
            <span className="sshs-topbar-note">
              {fleet ? (
                <span className={reachableAll ? 'is-ok' : 'is-warn'}>
                  <span className="sshs-dot" aria-hidden="true" />
                  {t('ssh.reachable', {
                    reachable: fleet.totals.reachable,
                    total: fleet.totals.hosts,
                  })}
                </span>
              ) : null}
              {scopeGeneratedAt ? (
                <span>{t('ssh.checkedAt', { time: formatRelative(scopeGeneratedAt) })}</span>
              ) : null}
              <span>{t('ssh.windowBadge', { hours: windowHours })}</span>
              {current?.ok && current.source.label ? (
                <span className="mono">
                  {t('ssh.sourceChip', { source: current.source.label })}
                </span>
              ) : null}
              {fleetQuery.isFetching ? (
                <span className="is-live">{t('ssh.rescanningShort')}</span>
              ) : null}
            </span>
          </>
        }
      />

      {/* 读数带：五个数字，一条看完 */}
      <SshStatBar
        ariaLabel={t('ssh.scopeSection')}
        items={[
          {
            key: 'failures',
            label: t('ssh.kpi.failures'),
            value: current ? formatNumber(current.summary.failures) : '—',
            hint: t('ssh.kpi.failuresHint', { hours: windowHours }),
            tone: current && current.summary.failures > 0 ? 'danger' : undefined,
          },
          {
            key: 'ips',
            label: t('ssh.kpi.ips'),
            value: current ? formatNumber(current.summary.distinct_ips) : '—',
            hint: t('ssh.kpi.ipsHint', { n: current?.summary.distinct_users ?? 0 }),
          },
          {
            key: 'unbanned',
            label: t('ssh.statUnbanned'),
            value: current ? formatNumber(unbannedFailures.length) : '—',
            hint: t('ssh.statUnbannedHint', { pct: blockPct }),
            tone: current
              ? unbannedFailures.length
                ? 'danger'
                : 'success'
              : undefined,
          },
          {
            key: 'logins',
            label: t('ssh.kpi.logins'),
            value: current ? formatNumber(current.summary.logins) : '—',
            hint:
              scopeId === 'local'
                ? t('ssh.kpi.loginsHintLocal')
                : t('ssh.kpi.loginsHintRemote'),
          },
          {
            key: 'banned',
            label: t('ssh.kpi.banned'),
            value: current ? formatNumber(bannedNow) : '—',
            hint: t('ssh.kpi.bannedHint', { n: formatNumber(bannedTotal) }),
            tone: bannedNow > 0 ? 'accent' : undefined,
          },
        ]}
        note={
          f2b ? (
            <span
              className={`sshs-state${
                !f2b.installed ? ' is-off' : f2bRunning ? ' is-ok' : ' is-warn'
              }`}
            >
              <span className="sshs-state-dot" aria-hidden="true" />
              {t('ssh.f2bStatusLine', { state: f2bLabel })}
            </span>
          ) : null
        }
      />

      {/* 一句结论 + 一个下一步动作，代替原来占半屏的态势卡 */}
      <div className={`sshs-verdictbar is-${verdictTone}`} role="status">
        <span className="sshs-verdictbar-icon" aria-hidden="true">
          {verdictIcon}
        </span>
        <b className="sshs-verdictbar-title">{verdict}</b>
        <span className="sshs-verdictbar-text">{insight}</span>
        {verdictAction ? <span className="sshs-verdictbar-action">{verdictAction}</span> : null}
      </div>

      <section className="sshs-panel" aria-busy={fleetQuery.isFetching || undefined}>
        <div className="sshs-panel-head">
          <h2 className="sshs-panel-title">
            {t('ssh.panelTitle')}
            <span className="sshs-count">{viewCount}</span>
          </h2>
          <SegmentedControl<MonitorView>
            value={view}
            onChange={switchView}
            ariaLabel={t('ssh.viewAria')}
            options={viewOptions}
          />
          {view === 'failures' ? (
            <SshChipTabs<FailureFilter>
              value={failureFilter}
              onChange={setFailureFilter}
              ariaLabel={t('ssh.filterLabel')}
              options={failureFilterOptions}
            />
          ) : view === 'logins' && loginsReady ? (
            <SshChipTabs<LoginFilter>
              value={loginFilter}
              onChange={setLoginFilter}
              ariaLabel={t('ssh.loginsFilterAria')}
              options={loginFilterOptions}
            />
          ) : view === 'known' && loginsReady ? (
            <SshChipTabs<KnownFilter>
              value={knownFilter}
              onChange={setKnownFilter}
              ariaLabel={t('ssh.knownFilterAria')}
              options={knownFilterOptions}
            />
          ) : null}
          {showSearch ? (
            <div className="sshs-tools">
              <div className="sshs-search">
                <Input
                  block={false}
                  value={search}
                  prefix={<IconSearch size={14} />}
                  placeholder={
                    view === 'failures' ? t('ssh.searchFailures') : searchPlaceholder
                  }
                  aria-label={
                    view === 'failures' ? t('ssh.searchFailures') : searchPlaceholder
                  }
                  onChange={(event) => setSearch(event.target.value)}
                />
              </div>
              {search || (view === 'known' && knownFilter !== 'all') ? (
                <button
                  type="button"
                  className="sshs-linkbtn"
                  onClick={() => {
                    if (view === 'known') resetKnownFilters();
                    else setSearch('');
                  }}
                >
                  {t('ssh.filterReset')}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>

        {view === 'failures' ? (
          failureNotice ? (
            <div className="sshs-panel-body">
              <Notice
                tone={failureNotice.tone}
                title={failureNotice.title}
                action={failureNotice.action}
              >
                {failureNotice.body}
              </Notice>
            </div>
          ) : (
            <>
              <div className="sshs-tablewrap">
                <Table
                  caption={t('ssh.failuresCaption')}
                  rows={failurePage.rows}
                  columns={failureColumns}
                  rowKey={(row) => row.ip}
                  loading={scopeLoading}
                  dense
                  mobileCards
                  sort={failureSort}
                  onSortChange={setFailureSort}
                  emptyTitle={
                    failures.length === 0
                      ? t('ssh.failuresEmpty')
                      : keyword || failureFilter !== 'all'
                        ? t('ssh.noMatch')
                        : t('ssh.failuresEmpty')
                  }
                  emptyDescription={
                    failures.length === 0
                      ? current?.ok === false
                        ? t('ssh.failuresEmptyDesc')
                        : t('ssh.failuresEmptyHint')
                      : t('ssh.noMatchHint')
                  }
                />
              </div>
              {visibleFailures.length > failurePage.pageSize ? (
                <PagerBar pager={failurePage} />
              ) : null}
            </>
          )
        ) : null}

        {view === 'jails' ? (
          <div className="sshs-panel-body sshs-f2b">
            {!current ? (
              <p className="sshs-loading">
                {scopeLoading ? t('common.loading') : t('ssh.insightUnavailable')}
              </p>
            ) : !current.ok ? (
              <Notice
                tone="warning"
                title={t('ssh.readErrorTitle', { name: current.name })}
              >
                {current.error || t('ssh.unknownReason')}
              </Notice>
            ) : (
              <>
                <div className="sshs-f2b-bar">
                  <span
                    className={`sshs-state${
                      !f2b?.installed ? ' is-off' : f2bRunning ? ' is-ok' : ' is-warn'
                    }`}
                  >
                    <span className="sshs-state-dot" aria-hidden="true" />
                    {f2bLabel}
                  </span>
                  <span className="sshs-f2b-note">
                    {f2b?.installed
                      ? t('ssh.f2bSummary', {
                          n: f2b.jails.length || 0,
                          banned: bannedNow,
                        })
                      : t('ssh.f2bSubtitleMissing', {
                          name: scopeName || t('ssh.localName'),
                        })}
                  </span>
                  {canManage && current.ok && f2b?.installed && f2b.running ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      className="sshs-f2b-action"
                      onClick={() => setShowJailForm((value) => !value)}
                    >
                      {showJailForm ? t('ssh.jailFormHide') : t('ssh.jailFormShow')}
                    </Button>
                  ) : null}
                </div>

                {f2b?.installed ? (
                  <div className="sshs-statline">
                    <div>
                      <b>{jails.length}</b>
                      <span>{t('ssh.f2bJailCount')}</span>
                    </div>
                    <div>
                      <b className={bannedNow > 0 ? 'is-danger' : ''}>
                        {formatNumber(bannedNow)}
                      </b>
                      <span>{t('ssh.jailCurrentlyBanned')}</span>
                    </div>
                    <div>
                      <b>{formatNumber(bannedTotal)}</b>
                      <span>{t('ssh.jailTotalBanned')}</span>
                    </div>
                  </div>
                ) : null}

                {f2b && !f2b.installed ? (
                  <Notice
                    tone="info"
                    title={t('ssh.f2bMissingTitle', {
                      host: f2b.host || current.name || scopeName,
                    })}
                  >
                    {f2b.hint}
                  </Notice>
                ) : null}

                {f2b?.installed && !f2b.running ? (
                  <Notice tone="warning" title={t('ssh.f2bDownTitle')}>
                    {f2b.hint}
                  </Notice>
                ) : null}

                {jails.length ? (
                  <div className="sshs-jails">
                    {jails.map((item) => {
                      const open = openJail === item.jail;
                      return (
                        <div className={`sshs-jail${open ? ' is-open' : ''}`} key={item.jail}>
                          <button
                            type="button"
                            className="sshs-jail-head"
                            aria-expanded={open}
                            onClick={() => setOpenJail(open ? null : item.jail)}
                          >
                            <span className="sshs-jail-icon" aria-hidden="true">
                              <IconLock size={13} />
                            </span>
                            <span className="sshs-jail-main">
                              <span className="sshs-jail-name">
                                {item.jail}
                                {item.jail === f2b?.preferred ? (
                                  <span className="sshs-tag is-ok">
                                    {t('ssh.jailPreferred')}
                                  </span>
                                ) : null}
                                {item.managed_config ? (
                                  <span
                                    className="sshs-tag is-muted"
                                    title={item.managed_config}
                                  >
                                    {t('ssh.jailManaged')}
                                  </span>
                                ) : null}
                              </span>
                              <span className="sshs-jail-sub">
                                {t('ssh.jailCurrentlyFailed')}{' '}
                                {formatNumber(item.currently_failed)} ·{' '}
                                {t('ssh.jailTotalFailed')}{' '}
                                {formatNumber(item.total_failed)}
                              </span>
                            </span>
                            <span className="sshs-jail-num">
                              <b className={item.currently_banned > 0 ? 'is-danger' : ''}>
                                {formatNumber(item.currently_banned)}
                              </b>
                              <span>{t('ssh.jailCurrentlyBanned')}</span>
                            </span>
                            <span className="sshs-jail-chevron" aria-hidden="true">
                              <IconChevronDown size={13} />
                            </span>
                          </button>
                          {open ? (
                            <div className="sshs-jail-body">
                              {item.banned_ips.length ? (
                                item.banned_ips.map((ip) => (
                                  <span className="sshs-chip" key={ip}>
                                    {ip}
                                    {canManage ? (
                                      <button
                                        type="button"
                                        className="sshs-chip-x"
                                        disabled={busy}
                                        aria-label={t('ssh.unbanIp', { ip })}
                                        title={t('ssh.unbanIp', { ip })}
                                        onClick={() => void unban(ip, item.jail)}
                                      >
                                        <IconClose size={10} />
                                      </button>
                                    ) : null}
                                  </span>
                                ))
                              ) : (
                                <span className="sshs-empty">{t('ssh.jailEmpty')}</span>
                              )}
                            </div>
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                ) : f2b?.installed && f2b.running ? (
                  <p className="sshs-empty">{t('ssh.noJail')}</p>
                ) : null}

                {canBan ? (
                  <div className="sshs-banbar">
                    <Input
                      value={banIp}
                      onChange={(event) => setBanIp(event.target.value)}
                      placeholder="1.2.3.4"
                      mono
                      aria-label={t('ssh.banIpAria')}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' && banIp.trim() && jail) {
                          void ban(banIp.trim());
                          setBanIp('');
                        }
                      }}
                    />
                    <Button
                      variant="danger"
                      size="sm"
                      loading={busy}
                      disabled={!banIp.trim() || !jail}
                      onClick={() => {
                        void ban(banIp.trim());
                        setBanIp('');
                      }}
                    >
                      {t('ssh.ban')}
                    </Button>
                    <span className="sshs-banbar-hint">
                      {jail ? t('ssh.joinJail', { jail }) : t('ssh.enableJailFirst')}
                    </span>
                  </div>
                ) : null}

                {showJailForm && canManage && f2b?.installed && f2b.running ? (
                  <div className="sshs-jail-form">
                    <div className="sshs-jail-form-head">
                      {t('ssh.jailFormShow')}
                      <span>
                        {t('ssh.jailFormHint', {
                          jail: jailDraft.jail || '<jail>',
                        })}
                      </span>
                    </div>
                    <div className="sshs-fields">
                      <Field label={t('ssh.jailName')} hint={t('ssh.jailNameHint')}>
                        <Input
                          value={jailDraft.jail}
                          onChange={(event) =>
                            setJailDraft({ ...jailDraft, jail: event.target.value })
                          }
                          placeholder="sshd"
                          mono
                        />
                      </Field>
                      <Field label={t('ssh.maxretry')} hint="maxretry">
                        <Input
                          type="number"
                          min={1}
                          value={jailDraft.maxretry}
                          onChange={(event) =>
                            setJailDraft({
                              ...jailDraft,
                              maxretry: Number(event.target.value),
                            })
                          }
                        />
                      </Field>
                      <Field label={t('ssh.findtime')} hint="findtime">
                        <Input
                          type="number"
                          min={60}
                          value={jailDraft.findtime}
                          onChange={(event) =>
                            setJailDraft({
                              ...jailDraft,
                              findtime: Number(event.target.value),
                            })
                          }
                        />
                      </Field>
                      <Field label={t('ssh.bantime')} hint="bantime">
                        <Input
                          type="number"
                          min={60}
                          value={jailDraft.bantime}
                          onChange={(event) =>
                            setJailDraft({
                              ...jailDraft,
                              bantime: Number(event.target.value),
                            })
                          }
                        />
                      </Field>
                      <Button
                        variant="primary"
                        size="sm"
                        loading={busy}
                        onClick={() => void saveJail()}
                      >
                        {t('ssh.saveJail')}
                      </Button>
                    </div>
                  </div>
                ) : null}
              </>
            )}
          </div>
        ) : null}

        {view === 'logins' ? (
          loginNotice ?? (
            <>
              <div className="sshs-tablewrap">
                <Table
                  caption={t('ssh.loginsCaption')}
                  rows={loginPage.rows}
                  columns={loginColumns}
                  rowKey={(row) => String(row.id ?? `${row.ip}-${row.ts}`)}
                  loading={scopeLoading || loginsQuery.isLoading}
                  dense
                  mobileCards
                  emptyTitle={logins.length ? t('ssh.noMatch') : t('ssh.loginsEmpty')}
                  emptyDescription={
                    logins.length ? t('ssh.noMatchHint') : t('ssh.loginsEmptyDesc')
                  }
                />
              </div>
              {visibleLogins.length > loginPage.pageSize ? (
                <PagerBar pager={loginPage} />
              ) : null}
            </>
          )
        ) : null}

        {view === 'known' ? (
          loginNotice ?? (
            <>
              <div className="sshs-tablewrap sshs-known-table">
                <Table
                  caption={t('ssh.knownCaption')}
                  rows={knownPage.rows}
                  columns={knownColumns}
                  rowKey={(row) => row.ip}
                  loading={scopeLoading || knownQuery.isLoading}
                  dense
                  mobileCards
                  presorted
                  sort={knownSort}
                  onSortChange={setKnownSort}
                  emptyTitle={knownIps.length ? t('ssh.noMatch') : t('ssh.knownEmpty')}
                  emptyDescription={
                    knownIps.length ? t('ssh.noMatchHint') : t('ssh.knownEmptyDesc')
                  }
                  emptyAction={
                    knownIps.length ? (
                      <Button size="sm" variant="secondary" onClick={resetKnownFilters}>
                        {t('ssh.filterReset')}
                      </Button>
                    ) : undefined
                  }
                />
              </div>
              {visibleKnown.length > knownPage.pageSize ? (
                <PagerBar pager={knownPage} />
              ) : null}
            </>
          )
        ) : null}
      </section>

      <p className="sshs-footnote">
        <IconActivity size={13} aria-hidden="true" />
        <span>{t('ssh.footnote')}</span>
      </p>
    </PageShell>
  );
}
