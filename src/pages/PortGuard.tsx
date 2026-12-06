/* ==========================================================================
   pvecenter — 端口进程

   这一页是一张「端口 / 进程控制台」，不是体检报告：
     · 顶栏一条紧凑读数带，主机、监听、暴露、非预期、可疑、无防火墙一眼看完；
     · 总览只保留服务器清单（列表 / 卡片），筛选、搜索、排序都在同一行；
     · 单机把主机摘要压成一条，端口与可疑进程共用一张表，靠行内展开看证据；
     · 端口行突出「端口号 / 归属进程 / 状态 / CPU 内存」，快捷操作不占正文。

   巡检仍然是 SSH 现场采集（见后端 app/portguard.py）：资源数字是巡检时刻的
   快照，不是实时监控；旧快照没有这一节时显示「—」，不编造。
   ========================================================================== */

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { portsApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { AskAiButton } from '../components/AskAiButton';
import { LocalHostNotice, ManagedSourcesHint, useLocalHost } from '../components/LocalHostNotice';
import { PageShell } from '../components/Layout';
import { Button } from '../components/ui/Button';
import { Input, SegmentedControl, Select, Switch, Textarea } from '../components/ui/Input';
import { Table, sortRows, type Column, type SortState } from '../components/ui/Table';
import { TabBar } from '../components/ui/TabBar';
import { EmptyState, ErrorState, Notice } from '../components/ui/EmptyState';
import {
  IconAlert,
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconCopy,
  IconGlobe,
  IconInfo,
  IconRefresh,
  IconSearch,
  IconServer,
  IconShield,
  IconTerminal,
} from '../components/Icons';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { PagerBar, usePaged } from '../hooks/usePaged';
import { formatDateTime } from '../utils/format';
import { TrendCard, PORTS_TREND_SERIES } from '../components/TrendCard';
import { useT, type MessageKey, type TFunc } from '../i18n';
import '../styles/ports.css';
import type {
  BadgeVariant,
  PortDisposition,
  PortDispositionItem,
  PortHostSummary,
  PortListener,
  PortOverview,
  PortPolicy,
  PortSeverity,
  PortSummary,
  SuspiciousProcess,
} from '../api/types';

/* ---------------------------------------------------------------------------
   常量与小工具
   --------------------------------------------------------------------------- */

const SEVERITY_META: Record<
  PortSeverity,
  { label: MessageKey; variant: 'danger' | 'warning' | 'accent'; rank: number }
> = {
  high: { label: 'ports.sev.high', variant: 'danger', rank: 0 },
  medium: { label: 'ports.sev.medium', variant: 'warning', rank: 1 },
  low: { label: 'ports.sev.low', variant: 'accent', rank: 2 },
};

/**
 * 三种人工处置的展示口径。
 *
 * 「忽略」与「加白」看着差不多，后果差很远：前者到期会重新冒出来，
 * 后者是永久放行并写进策略 —— 后果写在菜单条目里，不靠 hover 才知道。
 */
const DISPOSITION_META: Record<
  'ack' | 'ignore' | 'whitelist',
  { label: MessageKey; variant: BadgeVariant; done: MessageKey }
> = {
  ack: {
    label: 'ports.disp.ack',
    variant: 'success',
    done: 'ports.disp.ackDone',
  },
  ignore: {
    label: 'ports.disp.ignore',
    variant: 'neutral',
    done: 'ports.disp.ignoreDone',
  },
  whitelist: {
    label: 'ports.disp.whitelist',
    variant: 'accent',
    done: 'ports.disp.whitelistDone',
  },
};

const SCOPE_LABEL: Record<string, MessageKey> = {
  loopback: 'ports.scope.loopback',
  all: 'ports.scope.all',
  specific: 'ports.scope.specific',
};

/** 按钮顺序：确认 → 忽略 → 加白，后果由轻到重 */
const DISPOSITION_ORDER = ['ack', 'ignore', 'whitelist'] as const;

const DISPOSITION_LABEL: Record<(typeof DISPOSITION_ORDER)[number], MessageKey> = {
  ack: 'ports.dispAction.ack',
  ignore: 'ports.dispAction.ignore',
  whitelist: 'ports.dispAction.whitelist',
};

/** 菜单里的短说明：三种处置的后果差别很大，不能只靠 title 提示 */
const DISPOSITION_SHORT: Record<(typeof DISPOSITION_ORDER)[number], MessageKey> = {
  ack: 'ports.dispAckShort',
  ignore: 'ports.dispIgnoreShort',
  whitelist: 'ports.dispWhitelistShort',
};

/* 总览筛选：只看需要动的那部分 */
type FleetFilter = 'all' | 'pending' | 'firewall' | 'unreachable';

/* 单机筛选：按暴露范围切开 */
type PortFilter = 'all' | 'exposed' | 'loopback' | 'unexpected' | 'sensitive' | 'disposed';

/* 可疑进程筛选：按级别 */
type ProcFilter = 'all' | 'high' | 'medium' | 'low' | 'disposed';

/* 单机主区：端口与进程分开看，默认落在端口上 */
type HostTab = 'ports' | 'processes';

/* 总览的两种视图 */
type HostViewMode = 'card' | 'list';

const HOST_VIEW_KEY = 'pvecenter.ports.host-view';

/** 内存 KB → 可读单位；表里不展示，只在展开详情里给全 */
function formatRss(kb?: number | null): string {
  if (kb == null || !Number.isFinite(kb) || kb <= 0) return '—';
  if (kb >= 1024 * 1024) return `${(kb / 1024 / 1024).toFixed(1)} GB`;
  if (kb >= 1024) return `${(kb / 1024).toFixed(1)} MB`;
  return `${Math.round(kb)} KB`;
}

function formatPercent(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value.toFixed(1)}%`;
}

/** IPv6 要加方括号：`[::]:8080`，否则 `:::8080` 既难读也没法直接复制使用 */
function endpoint(address: string, port: number): string {
  return address.includes(':') ? `[${address}]:${port}` : `${address}:${port}`;
}

/** 处置徽章：把「什么时候、被谁、忽略到什么时候」说给看的人听 */
function dispositionHint(item: PortDisposition, t: TFunc): string {
  const parts: string[] = [];
  if (item.actor) parts.push(item.actor);
  parts.push(formatDateTime(new Date(item.ts * 1000)));
  if (item.action === 'ignore' && item.expires_at) {
    parts.push(
      t('ports.ignoreUntil', {
        time: formatDateTime(new Date(item.expires_at * 1000)),
      }),
    );
  }
  return parts.join(' · ');
}

/**
 * 流式巡检时把一台新到的结果并进总览缓存。
 *
 * 按 host_id 替换/追加（不重排）：排序由「done」事件给出的最终列表负责 ——
 * 中途重排会让卡片在眼皮底下跳来跳去。
 */
function upsertOverviewHost(
  prev: PortOverview | undefined,
  host: PortHostSummary,
): PortOverview {
  const hosts = prev?.hosts ?? [];
  const index = hosts.findIndex((item) => item.host_id === host.host_id);
  const next =
    index >= 0 ? hosts.map((h, i) => (i === index ? host : h)) : [...hosts, host];
  return {
    hosts: next,
    totals:
      prev?.totals ?? {
        hosts: 0,
        reachable: 0,
        unreachable: 0,
        exposed: 0,
        unexpected: 0,
        suspicious: 0,
        no_firewall: 0,
      },
    generated_at: prev?.generated_at ?? Math.floor(Date.now() / 1000),
  };
}

/** 表格在 700px 以下折成卡片；平板宽度仍适合横向比对 */
function useNarrowTable(): boolean {
  const [matches, setMatches] = useState(() =>
    typeof window === 'undefined' || typeof window.matchMedia !== 'function'
      ? false
      : window.matchMedia('(max-width: 700px)').matches,
  );

  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(max-width: 700px)');
    const onChange = () => setMatches(media.matches);
    onChange();
    media.addEventListener?.('change', onChange);
    return () => media.removeEventListener?.('change', onChange);
  }, []);

  return matches;
}

function readHostView(): HostViewMode {
  try {
    return localStorage.getItem(HOST_VIEW_KEY) === 'card' ? 'card' : 'list';
  } catch {
    return 'list';
  }
}

const EMPTY_POLICY: PortPolicy = {
  enabled: true,
  alert_open_ports: true,
  alert_suspicious: true,
  cooldown_minutes: 60,
  notify_user: '',
  expected_ports: [],
  process_whitelist: [],
};

function linesToArray(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

/*
  巡检的缓存时长：总览与单机都是现场 SSH 巡检（最坏 45 秒/台），
  5 分钟内再进来直接吃缓存，超过则先画旧值、后台静默重扫。
*/
const SCAN_STALE_TIME = 5 * 60_000;

/** 一台机器的巡检结论（列表、卡片共用同一套口径） */
function hostStatusMeta(
  host: PortHostSummary,
  t: TFunc,
): { variant: BadgeVariant; label: string } {
  if (!host.ok) return { variant: 'neutral', label: t('ports.status.notScanned') };
  if (host.summary.suspicious > 0) {
    return {
      variant: 'danger',
      label: t('ports.status.suspicious', { n: host.summary.suspicious }),
    };
  }
  if (host.summary.unexpected > 0) {
    return {
      variant: 'warning',
      label: t('ports.status.unexpected', { n: host.summary.unexpected }),
    };
  }
  return { variant: 'success', label: t('ports.status.clean') };
}

function summaryTone(summary: PortSummary, ok: boolean): BadgeVariant {
  if (!ok) return 'neutral';
  if (summary.suspicious > 0) return 'danger';
  if (summary.unexpected > 0) return 'warning';
  return 'success';
}

/* ---------------------------------------------------------------------------
   基础视觉件
   --------------------------------------------------------------------------- */

/** 端口构成条：预期 / 对外未确认 / 非预期 */
function PortMeter({
  listeners,
  exposed,
  unexpected,
}: {
  listeners: number;
  exposed: number;
  unexpected: number;
}) {
  if (listeners <= 0) return null;
  const expected = Math.max(0, listeners - exposed);
  const openNotUnexpected = Math.max(0, exposed - unexpected);
  return (
    <span className="ports-meter" aria-hidden="true">
      <span className="is-expected" style={{ width: `${(expected / listeners) * 100}%` }} />
      <span className="is-exposed" style={{ width: `${(openNotUnexpected / listeners) * 100}%` }} />
      <span className="is-unexpected" style={{ width: `${(unexpected / listeners) * 100}%` }} />
    </span>
  );
}

/** 计数型分段筛选：比 segmented 更轻，计数直接跟在标签后 */
function ChipTabs<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
}: {
  value: T;
  onChange: (value: T) => void;
  options: Array<{
    value: T;
    label: string;
    count?: number;
    tone?: 'danger' | 'warning' | 'success';
  }>;
  ariaLabel: string;
}) {
  return (
    <div className="ports-chiptabs" role="tablist" aria-label={ariaLabel}>
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="tab"
            aria-selected={active}
            className={[
              'ports-chiptab',
              active ? 'is-active' : '',
              option.tone ? `is-${option.tone}` : '',
            ]
              .filter(Boolean)
              .join(' ')}
            onClick={() => onChange(option.value)}
          >
            {option.label}
            {option.count != null ? <em>{option.count}</em> : null}
          </button>
        );
      })}
    </div>
  );
}

/** 页首读数带：只读数字，不做大卡片 */
function StatBar({
  items,
  note,
  ariaLabel,
}: {
  items: Array<{
    key: string;
    label: string;
    value: ReactNode;
    hint?: string;
    tone?: 'danger' | 'warning' | 'success' | 'accent';
  }>;
  note?: ReactNode;
  ariaLabel: string;
}) {
  return (
    <section className="ports-statbar" aria-label={ariaLabel}>
      {items.map((item) => (
        <div
          key={item.key}
          className={`ports-stat ${item.tone ? `is-${item.tone}` : ''}`}
          title={item.hint}
        >
          <span className="ports-stat-value">{item.value}</span>
          <span className="ports-stat-label">{item.label}</span>
        </div>
      ))}
      {note ? <div className="ports-statbar-note">{note}</div> : null}
    </section>
  );
}

/** CPU / 内存：一行两个读数，超阈值变色；没有采集就不显示假数字 */
function ResourceCell({
  cpu,
  mem,
  rss,
}: {
  cpu?: number | null;
  mem?: number | null;
  rss?: number | null;
}) {
  const t = useT();
  if (cpu == null && mem == null && rss == null) {
    return (
      <span className="ports-res is-empty" title={t('ports.resource.none')}>
        —
      </span>
    );
  }
  return (
    <span className="ports-res" title={t('ports.resource.hint')}>
      <span className="ports-res-item">
        <em>{t('ports.resource.cpu')}</em>
        <b className={cpu != null && cpu >= 50 ? 'is-warn' : ''}>{formatPercent(cpu)}</b>
      </span>
      <span className="ports-res-item">
        <em>{t('ports.resource.mem')}</em>
        <b className={mem != null && mem >= 50 ? 'is-warn' : ''}>{formatPercent(mem)}</b>
      </span>
    </span>
  );
}

/** 展开后的字段：标签在上、值在下，等宽值单独给 mono 类 */
function DetailItem({
  label,
  children,
  mono,
}: {
  label: string;
  children: ReactNode;
  mono?: boolean;
}) {
  return (
    <div className="ports-detail-item">
      <span className="ports-detail-label">{label}</span>
      <span className={`ports-detail-value ${mono ? 'mono' : ''}`}>{children}</span>
    </div>
  );
}

/** 一行发现：可疑进程优先，其次是非预期开放端口 */
function HostFindings({ host, max = 3 }: { host: PortHostSummary; max?: number }) {
  const t = useT();

  if (!host.ok) {
    return (
      <span className="ports-note">
        <IconAlert size={12} aria-hidden="true" />
        {host.error || t('baseline.cannotConnectHost')}
      </span>
    );
  }

  const findings = host.top_suspicious.length
    ? host.top_suspicious.map((item) => ({
        key: `pid-${item.pid}`,
        severity: item.severity,
        primary: item.name,
        secondary: item.user,
        mono: false,
        title: `${item.name}（${item.user}）· ${item.labels.join('、')}`,
      }))
    : host.top_ports.map((item) => ({
        key: `${item.proto}-${item.address}-${item.port}`,
        severity: item.severity,
        primary: endpoint(item.address, item.port),
        secondary: item.process || t('ports.unknownProcess'),
        mono: true,
        title: `${endpoint(item.address, item.port)}/${item.proto} · ${
          item.process || t('ports.unknownProcess')
        }`,
      }));

  /* 结论是「未发现异常」时，端口列表只是背景信息，不该再染成告警色 */
  const calm = host.summary.suspicious === 0 && host.summary.unexpected === 0;
  if (!findings.length) return null;

  const shown = findings.slice(0, max);
  const rest = findings.slice(max);

  return (
    <span className="ports-chips">
      {shown.map((item) => (
        <span
          key={item.key}
          className={`ports-chip ${calm ? 'is-calm' : `is-${item.severity}`}`}
          title={item.title}
        >
          <span className="ports-dot" aria-hidden="true" />
          <span className={item.mono ? 'mono' : 'ports-chip-name'}>{item.primary}</span>
          <span className="ports-chip-meta">{item.secondary}</span>
        </span>
      ))}
      {rest.length > 0 ? (
        <span className="ports-chip is-more" title={rest.map((item) => item.title).join('\n')}>
          {t('ports.moreFindings', { n: rest.length })}
        </span>
      ) : null}
    </span>
  );
}

/**
 * 一条发现的处置入口：三种选择常驻行内，不再收进下拉菜单。
 *
 * 处置是这一页最常用的动作，藏进「处置」再展开等于每次多点一下；
 * 三项都用短标签 + title 说明后果，行里直接看得见。
 */
function InlineDispositionActions({
  label,
  busy,
  onPick,
}: {
  label: string;
  busy?: boolean;
  onPick: (action: (typeof DISPOSITION_ORDER)[number]) => void;
}) {
  const t = useT();
  return (
    <span
      className="ports-inline-actions"
      role="group"
      aria-label={t('ports.dispMenuAria', { label })}
      aria-busy={busy || undefined}
    >
      {DISPOSITION_ORDER.map((action) => {
        const hint = `${t(DISPOSITION_LABEL[action])} · ${t(DISPOSITION_SHORT[action])}`;
        return (
          <button
            key={action}
            type="button"
            className={`ports-inline-action is-${action}`}
            title={hint}
            aria-label={hint}
            disabled={busy}
            onClick={() => onPick(action)}
          >
            {t(DISPOSITION_LABEL[action])}
          </button>
        );
      })}
    </span>
  );
}

/* ---------------------------------------------------------------------------
   总览卡片视图
   --------------------------------------------------------------------------- */

function HostTile({
  host,
  onOpen,
  onScan,
  scanning,
}: {
  host: PortHostSummary;
  onOpen: (hostId: string) => void;
  onScan: (hostId: string) => void;
  scanning: boolean;
}) {
  const t = useT();
  const { summary } = host;
  const status = hostStatusMeta(host, t);
  const name = host.name || host.host_id;
  return (
    <div
      className={`ports-tile is-${status.variant} ${host.ok ? '' : 'is-unreachable'}`}
      role="button"
      tabIndex={0}
      aria-label={t('ports.viewHostAria', { name })}
      onClick={() => onOpen(host.host_id)}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onOpen(host.host_id);
        }
      }}
    >
      <div className="ports-tile-top">
        <div className="ports-tile-ident">
          <span className="ports-tile-name">
            {host.local ? <IconServer size={12} aria-hidden="true" /> : null}
            {name}
          </span>
          <span className="ports-tile-addr mono">
            {host.local ? t('baseline.localPanelHost') : host.host || host.host_id}
          </span>
        </div>
        <span className={`ports-pill is-${status.variant}`}>
          <span className="ports-dot" aria-hidden="true" />
          {status.label}
        </span>
      </div>

      {host.ok ? (
        <>
          <div className="ports-tile-stats">
            <span>
              <b>{summary.listeners}</b>
              <em>{t('ports.stats.listeners')}</em>
            </span>
            <span>
              <b>{summary.exposed}</b>
              <em>{t('ports.stats.exposed')}</em>
            </span>
            <span className={summary.unexpected ? 'is-warn' : ''}>
              <b>{summary.unexpected}</b>
              <em>{t('ports.stats.unexpected')}</em>
            </span>
            <span className="ports-tile-flags">
              {!summary.firewall_active ? (
                <span className="ports-pill is-danger" title={t('ports.noFirewallBadgeTitle')}>
                  <span className="ports-dot" aria-hidden="true" />
                  {t('ports.noFirewallBadge')}
                </span>
              ) : null}
              {!host.elevated ? (
                <span className="ports-pill is-neutral" title={t('ports.readonlyTitle')}>
                  <span className="ports-dot" aria-hidden="true" />
                  {t('baseline.readonlyBadge')}
                </span>
              ) : null}
            </span>
          </div>
          <PortMeter
            listeners={summary.listeners}
            exposed={summary.exposed}
            unexpected={summary.unexpected}
          />
          <HostFindings host={host} max={2} />
        </>
      ) : (
        <span className="ports-note">
          <IconAlert size={12} aria-hidden="true" />
          {host.error || t('baseline.cannotConnectHost')}
        </span>
      )}

      <div className="ports-tile-foot">
        <span className="ports-tile-link">
          {t('baseline.viewDetails')} <IconChevronRight size={12} />
        </span>
        <span
          onClick={(event) => event.stopPropagation()}
          onKeyDown={(event) => event.stopPropagation()}
        >
          <button
            type="button"
            className="ports-scan"
            disabled={scanning}
            title={t('ports.scanOneTitle', { name })}
            onClick={() => onScan(host.host_id)}
          >
            {scanning ? t('ports.scanning') : t('ports.scan')}
          </button>
        </span>
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   主组件
   --------------------------------------------------------------------------- */

export function PortGuard() {
  const t = useT();
  const { hasPermission, isAdmin } = useAuth();
  const toast = useToast();
  const queryClient = useQueryClient();
  const canManage = hasPermission('ports.manage');
  const narrowTable = useNarrowTable();

  /*
    列表 / 详情放进 URL（?host=<id>），与「安全基线」一致。
    左侧菜单是 <NavLink>：点一个「当前已经在的那个路由」不会重新挂载组件，
    组件 state 会原样保留 —— 从详情点菜单就回不到总览。URL 一变即可回到列表。
  */
  const [searchParams, setSearchParams] = useSearchParams();
  const localHostInfo = useLocalHost();
  const localUsable = isAdmin && localHostInfo.enabled;
  const hostParam = searchParams.get('host') ?? '';
  const view: 'fleet' | 'host' =
    hostParam || searchParams.get('view') === 'host' ? 'host' : 'fleet';
  /** 空串 = 还没选主机；所有单机请求都要求它非空 */
  const hostId = hostParam;
  const [busy, setBusy] = useState(false);
  /** 正在单机巡检的 host_id：按钮就地转圈，不阻塞其它主机 */
  const [scanningId, setScanningId] = useState<string | null>(null);
  const [policyDraft, setPolicyDraft] = useState<PortPolicy>(EMPTY_POLICY);
  const [expectedText, setExpectedText] = useState('');
  const [whitelistText, setWhitelistText] = useState('');
  const [savingPolicy, setSavingPolicy] = useState(false);
  /** 正在处置 / 撤销的指纹：按钮就地转圈 */
  const [disposing, setDisposing] = useState<string | null>(null);
  /** 总览：列表 / 卡片。偏好记在本地 —— 它只是口味，不该进分享出去的链接 */
  const [hostView, setHostView] = useState<HostViewMode>(readHostView);
  /** 巡检趋势默认展开：它是总览结论的一部分，不再要求用户多点一次 */
  const [trendOpen, setTrendOpen] = useState(true);
  /** 总览筛选与搜索 */
  const [fleetFilter, setFleetFilter] = useState<FleetFilter>('all');
  const [fleetSearch, setFleetSearch] = useState('');
  /** 单机：页签、搜索、筛选、展开行 */
  const [hostTab, setHostTab] = useState<HostTab>('ports');
  const [hostSearch, setHostSearch] = useState('');
  const [portFilter, setPortFilter] = useState<PortFilter>('all');
  const [procFilter, setProcFilter] = useState<ProcFilter>('all');
  const [expandedPort, setExpandedPort] = useState<string | null>(null);
  const [expandedProc, setExpandedProc] = useState<number | null>(null);
  /** 结束进程的二次确认：只对用户明确点过的那一条生效 */
  const [killTarget, setKillTarget] = useState<SuspiciousProcess | null>(null);
  const [killingPid, setKillingPid] = useState<number | null>(null);
  const [hostSort, setHostSort] = useState<SortState | null>(null);
  const [portSort, setPortSort] = useState<SortState | null>({
    key: 'port',
    direction: 'asc',
  });
  const [procSort, setProcSort] = useState<SortState | null>({
    key: 'severity',
    direction: 'asc',
  });

  useEffect(() => {
    try {
      localStorage.setItem(HOST_VIEW_KEY, hostView);
    } catch {
      /* 隐私模式下写不进去，不影响本次使用 */
    }
  }, [hostView]);

  /* 换一台主机：搜索、筛选、展开与确认都回到初始状态，别把上一台带过来 */
  useEffect(() => {
    setHostTab('ports');
    setHostSearch('');
    setPortFilter('all');
    setProcFilter('all');
    setExpandedPort(null);
    setExpandedProc(null);
    setKillTarget(null);
  }, [hostId]);

  const hostsQuery = useQuery({
    queryKey: ['ports', 'hosts'],
    queryFn: portsApi.hosts,
    staleTime: 300_000,
    retry: false,
  });
  const overviewQuery = useQuery({
    queryKey: ['ports', 'overview'],
    /*
    与安全基线同一条通路：有上次的结果就先显示、真扫丢给后台（顶部会显示采集
    时间与「正在重新巡检」）。策略 / 处置变更会清掉后端缓存。
  */
    queryFn: () => portsApi.overview(false, true),
    enabled: view === 'fleet',
    staleTime: SCAN_STALE_TIME,
    gcTime: 30 * 60_000,
    retry: false,
  });
  const reportQuery = useQuery({
    queryKey: ['ports', 'host', hostId],
    queryFn: () => portsApi.host(hostId),
    /* 没选主机就不发请求：空 id 会落到后端的「本机」兜底，等于又替用户选了一次 */
    enabled: view === 'host' && Boolean(hostId),
    staleTime: SCAN_STALE_TIME,
    gcTime: 30 * 60_000,
    retry: false,
  });

  /* 趋势（按小时桶）：与总览分开取，不参与「扫描中」状态 */
  const historyQuery = useQuery({
    queryKey: ['ports', 'history'],
    queryFn: () => portsApi.history('', 30),
    enabled: view === 'fleet',
    staleTime: 10 * 60_000,
    retry: false,
  });
  const policyQuery = useQuery({
    queryKey: ['ports', 'policy'],
    queryFn: portsApi.policy,
    enabled: canManage && view === 'host' && Boolean(hostId),
    retry: false,
  });

  const hosts = hostsQuery.data?.hosts ?? [];
  const overview = overviewQuery.data;
  const report = reportQuery.data;

  /* 总览的筛选口径：待处理 = 可疑进程或非预期开放端口；无防火墙与未响应分开看 */
  const fleetCounts = useMemo(() => {
    const list = overview?.hosts ?? [];
    return {
      all: list.length,
      pending: list.filter(
        (host) => host.ok && (host.summary.suspicious > 0 || host.summary.unexpected > 0),
      ).length,
      firewall: list.filter((host) => host.ok && !host.summary.firewall_active).length,
      unreachable: list.filter((host) => !host.ok).length,
    };
  }, [overview]);

  const fleetVisible = useMemo(() => {
    const list = overview?.hosts ?? [];
    const filtered =
      fleetFilter === 'pending'
        ? list.filter(
            (host) => host.ok && (host.summary.suspicious > 0 || host.summary.unexpected > 0),
          )
        : fleetFilter === 'firewall'
          ? list.filter((host) => host.ok && !host.summary.firewall_active)
          : fleetFilter === 'unreachable'
            ? list.filter((host) => !host.ok)
            : list;
    const keyword = fleetSearch.trim().toLowerCase();
    if (!keyword) return filtered;
    return filtered.filter((host) =>
      [host.name, host.host, host.host_id].join(' ').toLowerCase().includes(keyword),
    );
  }, [overview, fleetFilter, fleetSearch]);

  useEffect(() => {
    if (!policyQuery.data) return;
    setPolicyDraft(policyQuery.data.policy);
    setExpectedText(policyQuery.data.policy.expected_ports.join('\n'));
    setWhitelistText(policyQuery.data.policy.process_whitelist.join('\n'));
  }, [policyQuery.data]);

  const hostOptions = useMemo(
    () =>
      hosts.map((host) => {
        const base = host.local
          ? `${t('baseline.localOption')}（${host.name}）`
          : host.name || host.address;
        return {
          label: host.vmid != null ? `${base}（VMID ${host.vmid}）` : base,
          value: host.id,
        };
      }),
    [hosts, t],
  );

  /** 进单机详情；不带 id = 只切到单机视图，具体主机交给用户自己选 */
  const openHost = (id?: string) => {
    if (id) setSearchParams({ host: id });
    else setSearchParams({ view: 'host' });
  };
  const showFleet = () => setSearchParams({});

  /* 单机巡检：只巡检这一台，再把总览拉一遍。 */
  const scanHost = async (id: string) => {
    setScanningId(id);
    try {
      const fresh = await queryClient.fetchQuery({
        queryKey: ['ports', 'host', id],
        /* 点了「巡检」就必须真跑一遍。两头都要让开：前端 staleTime: 0，
           后端 refresh —— 单机详情后端也有短 TTL 缓存。 */
        queryFn: () => portsApi.host(id, true),
        staleTime: 0,
      });
      await queryClient.invalidateQueries({ queryKey: ['ports', 'overview'] });
      const s = fresh.summary;
      toast.success(
        t('ports.scannedToast', { name: fresh.name || id }),
        fresh.ok
          ? t('ports.scannedDetail', {
              listeners: s.listeners,
              exposed: s.exposed,
              unexpected: s.unexpected,
              suspicious: s.suspicious,
            })
          : fresh.error || t('ports.hostUnreachable'),
      );
    } catch (err) {
      toast.error(t('ports.scanFailed'), errorMessage(err));
    } finally {
      setScanningId(null);
    }
  };

  const checkNow = async () => {
    setBusy(true);
    try {
      const result = await portsApi.check();
      toast.success(
        result.fired
          ? t('ports.pushedN', { n: result.fired })
          : t('ports.checkDone'),
        t('ports.cooldownNote'),
      );
      /* 这一下后端已经跑完一轮全平台巡检了，只标脏不重取。 */
      await queryClient.invalidateQueries({
        queryKey: ['ports'],
        refetchType: 'none',
      });
    } catch (err) {
      toast.error(t('ports.checkFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const savePolicy = async () => {
    setSavingPolicy(true);
    try {
      const saved = await portsApi.savePolicy({
        ...policyDraft,
        expected_ports: linesToArray(expectedText),
        process_whitelist: linesToArray(whitelistText),
      });
      setPolicyDraft(saved.policy);
      setExpectedText(saved.policy.expected_ports.join('\n'));
      setWhitelistText(saved.policy.process_whitelist.join('\n'));
      toast.success(t('ports.policySaved'), t('ports.policySavedDetail'));
      await queryClient.invalidateQueries({ queryKey: ['ports'] });
    } catch (err) {
      toast.error(t('ports.saveFailed'), errorMessage(err));
    } finally {
      setSavingPolicy(false);
    }
  };

  /* 人工处置记录：处置过的条目不再计入「待处理」，但必须还能看见、能撤销 */
  const dispositionsQuery = useQuery({
    queryKey: ['ports', 'dispositions', hostId],
    queryFn: () => portsApi.dispositions.list(hostId),
    enabled: canManage && view === 'host' && Boolean(hostId),
    staleTime: 30_000,
    retry: false,
  });

  const applyDisposition = async (
    fingerprint: string,
    action: 'ack' | 'ignore' | 'whitelist',
    detail: Record<string, unknown>,
  ) => {
    setDisposing(fingerprint);
    try {
      await portsApi.dispositions.create({
        host_id: hostId,
        fingerprint,
        action,
        detail,
      });
      toast.success(
        t(DISPOSITION_META[action].done),
        action === 'ignore'
          ? t('ports.dispIgnoreDetail')
          : action === 'whitelist'
            ? t('ports.dispWhitelistDetail')
            : t('ports.dispAckDetail'),
      );
      await queryClient.invalidateQueries({ queryKey: ['ports'] });
    } catch (err) {
      toast.error(t('common.opFailed'), errorMessage(err));
    } finally {
      setDisposing(null);
    }
  };

  const undoDisposition = async (fingerprint: string) => {
    setDisposing(fingerprint);
    try {
      await portsApi.dispositions.remove(hostId, fingerprint);
      toast.success(t('ports.undoDone'), t('ports.undoDoneDetail'));
      await queryClient.invalidateQueries({ queryKey: ['ports'] });
    } catch (err) {
      toast.error(t('ports.undoFailed'), errorMessage(err));
    } finally {
      setDisposing(null);
    }
  };

  /*
    「重新巡检全部」不能走 refetch()：后端的这份总览有一层报告缓存，
    普通 GET 会直接吃缓存。这里显式带 refresh=1 重扫一轮。
  */
  const [rescanningAll, setRescanningAll] = useState(false);
  const [scanProgress, setScanProgress] = useState({ done: 0, total: 0 });

  const rescanAll = async () => {
    setRescanningAll(true);
    setScanProgress({ done: 0, total: 0 });
    try {
      await portsApi.overviewStream((event) => {
        if (event.type === 'start') {
          setScanProgress({ done: 0, total: event.total });
          queryClient.setQueryData<PortOverview>(
            ['ports', 'overview'],
            (prev) => (prev ? { ...prev, hosts: [] } : prev),
          );
        } else if (event.type === 'host') {
          setScanProgress((p) => ({ ...p, done: event.done }));
          queryClient.setQueryData<PortOverview>(
            ['ports', 'overview'],
            (prev) => upsertOverviewHost(prev, event.host),
          );
        } else {
          queryClient.setQueryData<PortOverview>(['ports', 'overview'], {
            hosts: event.hosts,
            totals: event.totals,
            generated_at: event.generated_at,
          });
          toast.success(
            t('ports.rescannedAll'),
            t('ports.rescannedAllDetail', {
              hosts: event.totals.hosts,
              time: formatDateTime(event.generated_at),
            }),
          );
          void queryClient.invalidateQueries({ queryKey: ['ports', 'history'] });
        }
      });
    } catch (err) {
      toast.error(t('ports.checkFailed'), errorMessage(err));
    } finally {
      setRescanningAll(false);
    }
  };

  const refreshing = view === 'fleet' ? rescanningAll : reportQuery.isFetching;

  const refreshData = () => {
    if (view === 'fleet') void rescanAll();
    else if (hostId) void reportQuery.refetch();
  };

  /* 结束进程只作用于用户明确选中的那一条 */
  const askKill = (item: SuspiciousProcess) => {
    setExpandedProc(item.pid);
    setKillTarget(item);
  };

  const killSelectedProcess = async () => {
    if (!hostId || !killTarget) return;
    setKillingPid(killTarget.pid);
    try {
      await portsApi.killProcess(hostId, killTarget.pid, killTarget.name);
      toast.success(
        t('ports.killedToast'),
        t('ports.killedDetail', {
          name: killTarget.name,
          pid: killTarget.pid,
        }),
      );
      setKillTarget(null);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['ports', 'host', hostId] }),
        queryClient.invalidateQueries({ queryKey: ['ports', 'overview'] }),
      ]);
    } catch (err) {
      toast.error(t('ports.killFailed'), errorMessage(err));
    } finally {
      setKillingPid(null);
    }
  };

  const copyText = async (text: string) => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        /* 内网面板常用 http 访问，不是安全上下文，Clipboard API 不可用 */
        const area = document.createElement('textarea');
        area.value = text;
        area.setAttribute('readonly', '');
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        const copied = document.execCommand('copy');
        document.body.removeChild(area);
        if (!copied) throw new Error('copy failed');
      }
      toast.success(t('ports.copy'), t('ports.copied', { addr: text }));
    } catch {
      toast.error(t('common.opFailed'), t('ports.copyFailed'));
    }
  };

  /** 一条发现上的「确认 / 忽略 / 加白」 */
  const renderDispositionActions = (
    fingerprint: string,
    detail: Record<string, unknown>,
  ) =>
    canManage ? (
      <InlineDispositionActions
        label={String(detail.label ?? fingerprint)}
        busy={disposing === fingerprint}
        onPick={(action) => void applyDisposition(fingerprint, action, detail)}
      />
    ) : null;

  /* -------------------------------------------------------------------------
     总览：服务器清单
     ------------------------------------------------------------------------- */

  const hostColumns = useMemo<Array<Column<PortHostSummary>>>(
    () => [
      {
        key: 'name',
        header: t('baseline.colHost'),
        width: '22%',
        sortable: true,
        sortValue: (host) => host.name || host.host_id,
        render: (host) => (
          <div className="ports-hostcell">
            <span className="ports-hostcell-name">
              {host.local ? <IconServer size={12} aria-hidden="true" /> : null}
              {host.name || host.host_id}
            </span>
            <span className="ports-hostcell-addr mono">
              {host.local ? t('baseline.localPanelHost') : host.host || host.host_id}
            </span>
          </div>
        ),
      },
      {
        key: 'status',
        header: t('ports.colVerdict'),
        width: '14%',
        align: 'center',
        sortable: true,
        sortValue: (host) =>
          !host.ok
            ? 3
            : host.summary.suspicious
              ? 0
              : host.summary.unexpected
                ? 1
                : 2,
        render: (host) => {
          const meta = hostStatusMeta(host, t);
          return (
            <span className={`ports-pill is-${meta.variant}`}>
              <span className="ports-dot" aria-hidden="true" />
              {meta.label}
            </span>
          );
        },
      },
      {
        key: 'ports',
        header: <span title={t('ports.colPorts')}>{t('ports.colPortsShort')}</span>,
        label: t('ports.colPortsShort'),
        width: '14%',
        align: 'center',
        sortable: true,
        title: t('ports.sortByUnexpected'),
        sortValue: (host) => (host.ok ? host.summary.unexpected : -1),
        render: (host) => {
          if (!host.ok) return <span className="ports-none">—</span>;
          const { listeners, exposed, unexpected } = host.summary;
          return (
            <span className="ports-counts" title={t('ports.colPorts')}>
              <span className="ports-counts-num mono">
                <span>{listeners}</span>
                <span className="is-sep">/</span>
                <span>{exposed}</span>
                <span className="is-sep">/</span>
                <span className={unexpected ? 'is-warn' : 'is-pass'}>{unexpected}</span>
              </span>
              <PortMeter listeners={listeners} exposed={exposed} unexpected={unexpected} />
            </span>
          );
        },
      },
      {
        key: 'findings',
        header: t('baseline.colPending'),
        width: '28%',
        render: (host) => <HostFindings host={host} />,
      },
      {
        key: 'firewall',
        header: t('ports.colFirewall'),
        width: '10%',
        align: 'center',
        sortable: true,
        sortValue: (host) => (host.ok && host.summary.firewall_active ? 0 : 1),
        render: (host) =>
          !host.ok ? (
            <span className="ports-none">—</span>
          ) : host.summary.firewall_active ? (
            <span className="ports-pill is-success">
              <span className="ports-dot" aria-hidden="true" />
              {t('ports.firewallEnabled')}
            </span>
          ) : (
            <span className="ports-pill is-danger" title={t('ports.noFirewallBadgeTitle')}>
              <span className="ports-dot" aria-hidden="true" />
              {t('ports.noFirewallBadge')}
            </span>
          ),
      },
      {
        key: 'actions',
        header: '',
        width: '12%',
        align: 'right',
        locked: true,
        label: t('common.actions'),
        render: (host) => (
          /* 整行可点进详情，两个按钮得把事件挡住 —— 点「巡检」不该顺带跳走 */
          <span
            className="ports-rowactions"
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => event.stopPropagation()}
          >
            <button
              type="button"
              className="ports-iconbtn"
              title={t('baseline.details')}
              aria-label={t('baseline.details')}
              onClick={() => openHost(host.host_id)}
            >
              <IconChevronRight size={13} />
            </button>
            <button
              type="button"
              className="ports-scan"
              disabled={scanningId === host.host_id}
              title={t('ports.scanOneTitle', { name: host.name || host.host_id })}
              onClick={() => void scanHost(host.host_id)}
            >
              {scanningId === host.host_id ? t('ports.scanning') : t('ports.scan')}
            </button>
          </span>
        ),
      },
    ],
    [openHost, scanHost, scanningId, t],
  );

  /* 排序 + 分页：先排整份、再切页 */
  const sortedHosts = useMemo(
    () => sortRows(fleetVisible, hostColumns, hostSort),
    [fleetVisible, hostColumns, hostSort],
  );
  const hostPage = usePaged(sortedHosts, `ports-fleet:${fleetFilter}:${fleetSearch}`);

  /* -------------------------------------------------------------------------
     单机：端口清单
     ------------------------------------------------------------------------- */

  const listenerRows = report?.listeners ?? [];
  const listenerCounts = {
    all: listenerRows.length,
    exposed: listenerRows.filter((row) => row.exposed).length,
    loopback: listenerRows.filter((row) => !row.exposed).length,
    unexpected: listenerRows.filter(
      (row) => row.exposed && !row.expected && !row.disposition,
    ).length,
    sensitive: listenerRows.filter((row) => row.sensitive).length,
    disposed: listenerRows.filter((row) => Boolean(row.disposition)).length,
  };

  const portKeyword = hostSearch.trim().toLowerCase();
  const visibleListeners = listenerRows.filter((row) => {
    if (portFilter === 'exposed' && !row.exposed) return false;
    if (portFilter === 'loopback' && row.exposed) return false;
    if (portFilter === 'unexpected' && !(row.exposed && !row.expected && !row.disposition)) {
      return false;
    }
    if (portFilter === 'sensitive' && !row.sensitive) return false;
    if (portFilter === 'disposed' && !row.disposition) return false;
    if (!portKeyword) return true;
    return [
      String(row.port),
      row.address,
      row.process,
      row.proto,
      row.pid != null ? `#${row.pid}` : '',
    ]
      .join(' ')
      .toLowerCase()
      .includes(portKeyword);
  });

  const listenerColumns = useMemo<Array<Column<PortListener>>>(
    () => [
      {
        key: 'port',
        header: t('ports.colPort'),
        width: '11%',
        sortable: true,
        sortValue: (row) => row.port,
        render: (row) => (
          <span className="ports-portcell">
            <span className="ports-port-num mono">{row.port}</span>
            <span className="ports-proto">{row.proto}</span>
            {row.exposed && !row.expected && !row.disposition ? (
              <span className="ports-rowmark is-alert" aria-hidden="true" />
            ) : null}
          </span>
        ),
      },
      {
        key: 'address',
        header: t('ports.colAddress'),
        width: '15%',
        sortable: true,
        sortValue: (row) => row.address,
        render: (row) => (
          <span className="ports-addresscell">
            <span className="mono ports-address">{row.address}</span>
            <span className={`ports-scope is-${row.scope}`}>
              <span className="ports-dot" aria-hidden="true" />
              {SCOPE_LABEL[row.scope] ? t(SCOPE_LABEL[row.scope]) : row.scope}
            </span>
          </span>
        ),
      },
      {
        key: 'process',
        header: t('ports.colOwner'),
        width: '20%',
        sortable: true,
        sortValue: (row) => row.process || '',
        render: (row) => (
          <span className="ports-proccell">
            <span className="ports-procname">
              {row.process || (
                <span className="text-muted">{t('ports.unknownNeedsRoot')}</span>
              )}
            </span>
            {row.pid ? <span className="ports-procpid mono">#{row.pid}</span> : null}
          </span>
        ),
      },
      {
        key: 'status',
        header: t('ports.colStatus'),
        width: '22%',
        sortable: true,
        sortValue: (row) =>
          row.disposition
            ? 3
            : row.exposed && !row.expected
              ? 0
              : row.sensitive
                ? 1
                : row.expected
                  ? 2
                  : 4,
        render: (row) => {
          const unexpected = row.exposed && !row.expected && !row.disposition;
          return (
            <span className="ports-pills">
              <span className={`ports-pill is-${row.exposed ? 'open' : 'neutral'}`}>
                <span className="ports-dot" aria-hidden="true" />
                {t(row.exposed ? 'ports.portExposed' : 'ports.portLoopback')}
              </span>
              {row.sensitive ? (
                <span className="ports-pill is-warning">{t('ports.sensitiveShort')}</span>
              ) : null}
              {unexpected ? (
                <span className="ports-pill is-danger">{t('ports.tagUnexpected')}</span>
              ) : row.expected ? (
                <span className="ports-pill is-success">{t('ports.tagExpected')}</span>
              ) : null}
              {row.disposition ? (
                <span
                  className="ports-pill is-accent"
                  title={dispositionHint(row.disposition, t)}
                >
                  {t(DISPOSITION_META[row.disposition.action].label)}
                </span>
              ) : null}
            </span>
          );
        },
      },
      {
        key: 'resource',
        header: t('ports.colResource'),
        width: '14%',
        sortable: true,
        title: t('ports.resource.hint'),
        sortValue: (row) => row.cpu ?? -1,
        render: (row) => (
          <ResourceCell cpu={row.cpu} mem={row.mem} rss={row.rss_kb} />
        ),
      },
      {
        key: 'actions',
        header: '',
        width: '18%',
        align: 'right',
        locked: true,
        label: t('common.actions'),
        render: (row) => {
          const key = row.fingerprint || `port:${row.port}`;
          const unexpected = row.exposed && !row.expected && !row.disposition;
          /* 没有 ports.manage 时只给复制，不摆出点了会 403 的处置按钮 */
          const showCopy = !unexpected || !canManage;
          return (
            <span
              className="ports-rowactions"
              onClick={(event) => event.stopPropagation()}
              onKeyDown={(event) => event.stopPropagation()}
            >
              {showCopy ? (
                <button
                  type="button"
                  className="ports-iconbtn"
                  title={t('ports.copyAddress', { addr: endpoint(row.address, row.port) })}
                  aria-label={t('ports.copyAddress', { addr: endpoint(row.address, row.port) })}
                  onClick={() => void copyText(endpoint(row.address, row.port))}
                >
                  <IconCopy size={13} />
                </button>
              ) : null}
              {row.disposition && canManage ? (
                <button
                  type="button"
                  className="ports-iconbtn"
                  title={dispositionHint(row.disposition, t)}
                  disabled={disposing === key}
                  onClick={() => void undoDisposition(key)}
                >
                  {t('ports.undo')}
                </button>
              ) : unexpected && canManage ? (
                <InlineDispositionActions
                  label={`${endpoint(row.address, row.port)}/${row.proto}`}
                  busy={disposing === key}
                  onPick={(action) =>
                    void applyDisposition(key, action, {
                      label: `${endpoint(row.address, row.port)}/${row.proto}`,
                      port: String(row.port),
                    })
                  }
                />
              ) : null}
            </span>
          );
        },
      },
    ],
    [applyDisposition, canManage, disposing, t, undoDisposition],
  );

  const renderPortDetail = (row: PortListener) => {
    const key = row.fingerprint || `port:${row.port}`;
    const unexpected = row.exposed && !row.expected && !row.disposition;
    return (
      <div className="ports-detail">
        <div className="ports-detail-grid">
          <DetailItem label={t('ports.detail.listen')} mono>
            {endpoint(row.address, row.port)}/{row.proto}
          </DetailItem>
          <DetailItem label={t('ports.detail.scope')}>
            {SCOPE_LABEL[row.scope] ? t(SCOPE_LABEL[row.scope]) : row.scope}
          </DetailItem>
          <DetailItem label={t('ports.detail.owner')}>
            {row.process || t('ports.unknownNeedsRoot')}
            {row.pid ? <span className="ports-detail-muted"> · #{row.pid}</span> : null}
          </DetailItem>
          <DetailItem label={t('ports.colResource')}>
            <ResourceCell cpu={row.cpu} mem={row.mem} rss={row.rss_kb} />
          </DetailItem>
          <DetailItem label="RSS">
            <span className="mono">{formatRss(row.rss_kb)}</span>
          </DetailItem>
          <DetailItem label={t('ports.detail.fingerprint')} mono>
            {row.fingerprint || '—'}
          </DetailItem>
        </div>
        {row.disposition ? (
          <p className="ports-detail-note">{dispositionHint(row.disposition, t)}</p>
        ) : null}
        {canManage && (unexpected || row.disposition) ? (
          <div className="ports-detail-actions">
            {row.disposition ? (
              <Button
                size="sm"
                variant="ghost"
                loading={disposing === key}
                onClick={() => void undoDisposition(key)}
              >
                {t('ports.undoDisposition')}
              </Button>
            ) : (
              <InlineDispositionActions
                label={`${endpoint(row.address, row.port)}/${row.proto}`}
                busy={disposing === key}
                onPick={(action) =>
                  void applyDisposition(key, action, {
                    label: `${endpoint(row.address, row.port)}/${row.proto}`,
                    port: String(row.port),
                  })
                }
              />
            )}
          </div>
        ) : null}
      </div>
    );
  };

  /* -------------------------------------------------------------------------
     单机：可疑进程
     ------------------------------------------------------------------------- */

  const processRows = report?.suspicious ?? [];
  const processCounts = {
    all: processRows.length,
    high: processRows.filter((item) => item.severity === 'high').length,
    medium: processRows.filter((item) => item.severity === 'medium').length,
    low: processRows.filter((item) => item.severity === 'low').length,
    disposed: processRows.filter((item) => Boolean(item.disposition)).length,
  };

  const visibleProcesses = processRows.filter((item) => {
    if (procFilter === 'high' && item.severity !== 'high') return false;
    if (procFilter === 'medium' && item.severity !== 'medium') return false;
    if (procFilter === 'low' && item.severity !== 'low') return false;
    if (procFilter === 'disposed' && !item.disposition) return false;
    if (!portKeyword) return true;
    return [
      item.name,
      item.user,
      String(item.pid),
      item.args,
      item.exe,
      ...item.signals.map((signal) => signal.label),
    ]
      .join(' ')
      .toLowerCase()
      .includes(portKeyword);
  });

  const processColumns = useMemo<Array<Column<SuspiciousProcess>>>(
    () => [
      {
        key: 'severity',
        header: t('ports.colLevel'),
        width: '8%',
        sortable: true,
        sortValue: (item) => SEVERITY_META[item.severity].rank,
        render: (item) => (
          <span className={`ports-sev is-${item.severity}`}>
            <span className="ports-dot" aria-hidden="true" />
            {t(SEVERITY_META[item.severity].label)}
          </span>
        ),
      },
      {
        key: 'name',
        header: t('ports.colProcess'),
        width: '19%',
        sortable: true,
        sortValue: (item) => item.name,
        render: (item) => (
          <span className="ports-proccell">
            <span className="ports-procname">{item.name}</span>
            {item.exe ? (
              <span className="ports-procpath mono" title={item.exe}>
                {item.exe}
              </span>
            ) : null}
          </span>
        ),
      },
      {
        key: 'user',
        header: t('ports.colUser'),
        width: '9%',
        sortable: true,
        sortValue: (item) => item.user,
        render: (item) => <span className="ports-cell-text">{item.user || '—'}</span>,
      },
      {
        key: 'pid',
        header: t('ports.colPid'),
        width: '8%',
        sortable: true,
        sortValue: (item) => item.pid,
        render: (item) => <span className="mono ports-cell-muted">#{item.pid}</span>,
      },
      {
        key: 'etime',
        header: t('ports.colRuntime'),
        width: '10%',
        sortable: true,
        sortValue: (item) => item.etime,
        render: (item) => <span className="mono ports-cell-muted">{item.etime}</span>,
      },
      {
        key: 'resource',
        header: t('ports.colResource'),
        width: '14%',
        sortable: true,
        title: t('ports.resource.hint'),
        sortValue: (item) => item.cpu ?? -1,
        render: (item) => (
          <ResourceCell cpu={item.cpu} mem={item.mem} rss={item.rss_kb} />
        ),
      },
      {
        key: 'status',
        header: t('ports.colStatus'),
        width: '14%',
        sortable: true,
        sortValue: (item) =>
          item.disposition ? 9 : SEVERITY_META[item.severity].rank,
        render: (item) => (
          <span className="ports-pills">
            <span
              className={`ports-pill is-${
                item.severity === 'high'
                  ? 'danger'
                  : item.severity === 'medium'
                    ? 'warning'
                    : 'neutral'
              }`}
            >
              {t('ports.signalCount', { n: item.signals.length })}
            </span>
            {item.connections.length ? (
              <span className="ports-pill is-warning">
                {t('ports.connCount', { n: item.connections.length })}
              </span>
            ) : null}
            {item.disposition ? (
              <span
                className="ports-pill is-accent"
                title={dispositionHint(item.disposition, t)}
              >
                {t(DISPOSITION_META[item.disposition.action].label)}
              </span>
            ) : null}
          </span>
        ),
      },
      {
        key: 'actions',
        header: '',
        width: '18%',
        align: 'right',
        locked: true,
        label: t('common.actions'),
        render: (item) => (
          <span
            className="ports-rowactions"
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => event.stopPropagation()}
          >
            {item.disposition ? (
              <Button
                size="sm"
                variant="ghost"
                loading={disposing === item.fingerprint}
                onClick={() => void undoDisposition(item.fingerprint)}
              >
                {t('ports.undo')}
              </Button>
            ) : (
              renderDispositionActions(item.fingerprint, {
                label: `${item.name}（PID ${item.pid}）`,
                name: item.name,
                exe: item.exe,
              })
            )}
          </span>
        ),
      },
    ],
    [disposing, renderDispositionActions, t, undoDisposition],
  );

  const renderProcessDetail = (item: SuspiciousProcess) => (
    <div className="ports-detail">
      <div className="ports-cmd" title={item.args}>
        <span className="ports-cmd-label">{t('ports.cmdline')}</span>
        <code>{item.args}</code>
      </div>
      <div className="ports-detail-grid">
        <DetailItem label={t('ports.exePath')} mono>
          {item.exe || '—'}
        </DetailItem>
        <DetailItem label={t('ports.colRuntime')}>
          <span className="mono">{item.etime}</span>
          <span className="ports-detail-muted">
            {' '}
            · {t('ports.colPid')} {item.pid} · {item.user}
          </span>
        </DetailItem>
        <DetailItem label={t('ports.colResource')}>
          <ResourceCell cpu={item.cpu} mem={item.mem} rss={item.rss_kb} />
        </DetailItem>
        <DetailItem label="RSS">
          <span className="mono">{formatRss(item.rss_kb)}</span>
        </DetailItem>
      </div>
      <div className="ports-detail-item">
        <span className="ports-detail-label">{t('ports.detail.signals')}</span>
        <span className="ports-signals">
          {item.signals.map((signal) => (
            <span className="ports-signal" key={signal.code}>
              {signal.label}
              <span className="mono">{signal.code}</span>
            </span>
          ))}
        </span>
      </div>
      {item.connections.length > 0 ? (
        <div className="ports-detail-item">
          <span className="ports-detail-label">{t('ports.detail.connections')}</span>
          <span className="ports-conns mono">
            {item.connections.map((conn) => `${conn.local} → ${conn.peer}`).join(
              t('ports.connectionSeparator'),
            )}
          </span>
        </div>
      ) : null}
      {item.disposition ? (
        <p className="ports-detail-note">{dispositionHint(item.disposition, t)}</p>
      ) : null}
      <p className="ports-detail-hint">
        <IconInfo size={12} aria-hidden="true" />
        {t('ports.processDetailHint')}
      </p>
      {canManage && !item.disposition && killTarget?.pid !== item.pid ? (
        <div className="ports-detail-actions">
          {/* 结束进程是不可逆动作：放到展开详情里，看完命令行与证据再执行 */}
          <Button
            size="sm"
            variant="danger"
            icon={<IconTerminal size={13} />}
            onClick={() => askKill(item)}
          >
            {t('ports.action.kill')}
          </Button>
        </div>
      ) : null}
      {killTarget?.pid === item.pid && canManage ? (
        <div className="ports-kill-confirm" role="alertdialog">
          <strong>{t('ports.killConfirmTitle')}</strong>
          <p>{t('ports.killConfirmBody', { name: item.name, pid: item.pid })}</p>
          <div className="ports-kill-confirm-actions">
            <Button size="sm" variant="ghost" onClick={() => setKillTarget(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              size="sm"
              variant="danger"
              loading={killingPid === item.pid}
              onClick={() => void killSelectedProcess()}
            >
              {t('ports.killConfirm')}
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  );

  /* -------------------------------------------------------------------------
     页首读数与主机摘要
     ------------------------------------------------------------------------- */

  const totals = overview?.totals;
  const totalListeners = (overview?.hosts ?? []).reduce(
    (sum, host) => sum + (host.ok ? host.summary.listeners : 0),
    0,
  );
  const attentionHosts = (overview?.hosts ?? []).filter(
    (host) => host.ok && (host.summary.suspicious > 0 || host.summary.unexpected > 0),
  ).length;
  const attentionCount = (totals?.suspicious ?? 0) + (totals?.unexpected ?? 0);
  const checkedAt = view === 'fleet'
    ? overview
      ? formatDateTime(overview.generated_at)
      : ''
    : report
      ? formatDateTime(report.checked_at)
      : '';
  const liveScanning =
    view === 'fleet' ? overviewQuery.isFetching || rescanningAll : reportQuery.isFetching;

  const fleetStats = [
    {
      key: 'hosts',
      label: t('ports.metric.hosts'),
      value: totals?.hosts ?? '—',
      hint: totals
        ? totals.unreachable
          ? t('baseline.kpi.reachable', {
              reachable: totals.reachable,
              unreachable: totals.unreachable,
            })
          : t('baseline.kpi.allReachable')
        : undefined,
    },
    {
      key: 'listeners',
      label: t('ports.metric.listeners'),
      value: overview ? totalListeners : '—',
      tone: 'accent' as const,
    },
    {
      key: 'exposed',
      label: t('ports.metric.exposed'),
      value: totals?.exposed ?? '—',
      hint: t('ports.fleetFacts', {
        reachable: totals?.reachable ?? 0,
        listen: totals?.exposed ?? 0,
      }),
    },
    {
      key: 'unexpected',
      label: t('ports.metric.unexpected'),
      value: totals?.unexpected ?? '—',
      tone: totals?.unexpected ? ('warning' as const) : undefined,
      hint: t('ports.kpi.unexpectedHint'),
    },
    {
      key: 'suspicious',
      label: t('ports.metric.suspicious'),
      value: totals?.suspicious ?? '—',
      tone: totals?.suspicious ? ('danger' as const) : undefined,
      hint: t('ports.kpi.suspiciousHint'),
    },
    {
      key: 'firewall',
      label: t('ports.metric.noFirewall'),
      value: totals?.no_firewall ?? '—',
      tone: totals?.no_firewall ? ('warning' as const) : undefined,
      hint: t('ports.kpi.noFirewallHint'),
    },
  ];

  const verdict = report ? summaryTone(report.summary, report.ok) : 'neutral';
  const hasSuspicious = (report?.summary.suspicious ?? 0) > 0;
  const showManagePanel = canManage && view === 'host' && Boolean(hostId);
  const disposedItems = canManage ? (dispositionsQuery.data?.items ?? []) : [];

  const fleetFilterOptions = [
    { value: 'all' as const, label: t('ports.fleetFilter.all'), count: fleetCounts.all },
    {
      value: 'pending' as const,
      label: t('ports.fleetFilter.pending'),
      count: fleetCounts.pending,
      tone: fleetCounts.pending ? ('danger' as const) : undefined,
    },
    {
      value: 'firewall' as const,
      label: t('ports.fleetFilter.noFirewall'),
      count: fleetCounts.firewall,
      tone: fleetCounts.firewall ? ('warning' as const) : undefined,
    },
    {
      value: 'unreachable' as const,
      label: t('ports.fleetFilter.unreachable'),
      count: fleetCounts.unreachable,
    },
  ];

  const portFilterOptions = [
    { value: 'all' as const, label: t('ports.portFilter.all'), count: listenerCounts.all },
    {
      value: 'exposed' as const,
      label: t('ports.portFilter.exposed'),
      count: listenerCounts.exposed,
    },
    {
      value: 'loopback' as const,
      label: t('ports.portFilter.loopback'),
      count: listenerCounts.loopback,
    },
    {
      value: 'unexpected' as const,
      label: t('ports.portFilter.unexpected'),
      count: listenerCounts.unexpected,
      tone: listenerCounts.unexpected ? ('danger' as const) : undefined,
    },
    {
      value: 'sensitive' as const,
      label: t('ports.sensitiveShort'),
      count: listenerCounts.sensitive,
      tone: listenerCounts.sensitive ? ('warning' as const) : undefined,
    },
    {
      value: 'disposed' as const,
      label: t('ports.portFilter.disposed'),
      count: listenerCounts.disposed,
    },
  ];

  const procFilterOptions = [
    { value: 'all' as const, label: t('ports.processFilter.all'), count: processCounts.all },
    {
      value: 'high' as const,
      label: t('ports.processFilter.high'),
      count: processCounts.high,
      tone: processCounts.high ? ('danger' as const) : undefined,
    },
    {
      value: 'medium' as const,
      label: t('ports.processFilter.medium'),
      count: processCounts.medium,
      tone: processCounts.medium ? ('warning' as const) : undefined,
    },
    {
      value: 'low' as const,
      label: t('ports.processFilter.low'),
      count: processCounts.low,
    },
    {
      value: 'disposed' as const,
      label: t('ports.processFilter.disposed'),
      count: processCounts.disposed,
    },
  ];

  return (
    <PageShell
      title={t('ports.title')}
      subtitle={t('ports.subtitle')}
      className="ports-page"
      /* 来源说明挂在副标题旁：总览与单机都渲染同一行，切换时页签不会上下跳 */
      subtitleExtra={<ManagedSourcesHint />}
      actions={
        <div className="form-row">
          {view === 'host' && hostId ? (
            <AskAiButton hostId={hostId} question={t('ai.askFromPorts')} />
          ) : null}
          {canManage ? (
            <Button
              size="sm"
              variant="primary"
              icon={<IconShield size={14} />}
              loading={busy}
              onClick={() => void checkNow()}
              title={t('ports.checkNowTitle')}
            >
              {t('ports.checkNow')}
            </Button>
          ) : null}
          <Button
            size="sm"
            variant="ghost"
            icon={<IconRefresh size={14} />}
            loading={refreshing}
            disabled={view === 'host' && !hostId}
            title={view === 'host' && !hostId ? t('baseline.noHostAction') : undefined}
            onClick={refreshData}
          >
            {view === 'fleet' ? t('baseline.rescanAll') : t('ports.action.refresh')}
          </Button>
        </div>
      }
    >
      {/* 面板本机未导入时提示一次（来源说明已挪到页头副标题旁） */}
      <LocalHostNotice />

      {/* 视图切换是页签条：左侧总览 / 单机，右侧主机选择或态势一句话 */}
      <TabBar
        ariaLabel={t('ports.viewAria')}
        active={view}
        onChange={(next) => (next === 'fleet' ? showFleet() : openHost(hostParam))}
        items={[
          {
            key: 'fleet',
            label: t('baseline.fleetView'),
            icon: <IconGlobe size={14} />,
            /* 受管且启用的主机数：列表本来就随页面一起加载，切到单机视图时
               也能立刻给出；总览的 totals 只在总览视图里才算 */
            count: hosts.filter((host) => host.enabled).length,
            hint: t('ports.metric.hosts'),
          },
          {
            key: 'host',
            label: t('baseline.hostView'),
            icon: <IconServer size={14} />,
            count:
              report && report.host_id === hostId
                ? report.summary.unexpected + report.summary.suspicious
                : '—',
            countTone:
              report &&
              report.host_id === hostId &&
              report.summary.unexpected + report.summary.suspicious > 0
                ? 'warning'
                : undefined,
            hint: t('ports.tabPendingHint'),
          },
        ]}
        side={
          view === 'host' ? (
            <Select
              aria-label={t('baseline.selectHostAria')}
              value={hostId}
              placeholder={t('baseline.selectHostPlaceholder')}
              onChange={(event) => openHost(event.target.value)}
              options={
                hostOptions.length
                  ? hostOptions
                  : localUsable
                    ? [{ label: t('baseline.localOption'), value: 'local' }]
                    : []
              }
              style={{ maxWidth: 300 }}
              searchable
            />
          ) : overview ? (
            <span
              className={`ports-topbar-status ${
                attentionCount ? 'is-attention' : 'is-clear'
              }`}
            >
              <span className="ports-dot" aria-hidden="true" />
              {attentionCount
                ? t('ports.posture.attention', {
                    hosts: attentionHosts,
                    n: attentionCount,
                  })
                : t('ports.posture.clear')}
            </span>
          ) : null
        }
      />

      {view === 'fleet' ? (
        <>
          <section className="ports-panel ports-overview" aria-busy={liveScanning || undefined}>
            <StatBar items={fleetStats} ariaLabel={t('ports.title')} />
            <details
              className="ports-trend"
              open={trendOpen}
              onToggle={(event) => setTrendOpen(event.currentTarget.open)}
            >
              <summary>
                <span className="ports-trend-title">{t('ports.trendToggle')}</span>
                <span className="ports-trend-note">{t('ports.trendToggleHint')}</span>
                <span className="ports-trend-meta">
                  {overview
                    ? t('ports.checkedAt', { time: checkedAt })
                    : overviewQuery.isLoading
                      ? t('ports.scanningAll')
                      : null}
                  {rescanningAll ? (
                    <em className="is-live">
                      {scanProgress.total
                        ? t('trend.rescanning', {
                            done: scanProgress.done,
                            total: scanProgress.total,
                          })
                        : t('baseline.scanningAll')}
                    </em>
                  ) : liveScanning ? (
                    <em className="is-live">{t('ports.rescanningShort')}</em>
                  ) : null}
                </span>
                <IconChevronDown size={14} className="ports-trend-caret" />
              </summary>
              <div className="ports-trend-body">
                <div className="ports-trend-legend">
                  {PORTS_TREND_SERIES.map((series) => (
                    <span key={series.key} className="ports-legend-item">
                      <i
                        className={series.type === 'area' ? 'is-area' : 'is-line'}
                        style={{ color: series.color }}
                        aria-hidden="true"
                      />
                      {t(series.labelKey)}
                    </span>
                  ))}
                </div>
                <TrendCard
                  bare
                  height={150}
                  title={t('trend.portsTitle')}
                  trend={historyQuery.data}
                  series={PORTS_TREND_SERIES}
                  loading={historyQuery.isLoading}
                  error={historyQuery.isError ? historyQuery.error : undefined}
                />
              </div>
            </details>
          </section>

          <section className="ports-panel ports-fleet" aria-busy={liveScanning || undefined}>
            <div className="ports-panel-head">
              <h2 className="ports-panel-title">
                {t('ports.fleetPanelTitle')}
                {overview ? <span className="ports-count">{overview.hosts.length}</span> : null}
              </h2>
              <ChipTabs<FleetFilter>
                value={fleetFilter}
                onChange={setFleetFilter}
                ariaLabel={t('ports.fleetFilterAria')}
                options={fleetFilterOptions}
              />
              <div className="ports-tools">
                <div className="ports-search">
                  <Input
                    block={false}
                    value={fleetSearch}
                    prefix={<IconSearch size={14} />}
                    placeholder={t('ports.searchPlaceholder')}
                    aria-label={t('ports.searchPlaceholder')}
                    onChange={(event) => setFleetSearch(event.target.value)}
                  />
                </div>
                {!narrowTable ? (
                  <SegmentedControl<HostViewMode>
                    value={hostView}
                    onChange={setHostView}
                    ariaLabel={t('baseline.hostViewAria')}
                    options={[
                      { label: t('common.viewList'), value: 'list' },
                      { label: t('common.viewCards'), value: 'card' },
                    ]}
                  />
                ) : null}
              </div>
            </div>

            {overviewQuery.isError ? (
              <div className="ports-panel-body">
                <ErrorState
                  title={t('ports.checkFailed')}
                  message={errorMessage(overviewQuery.error)}
                  onRetry={() => void overviewQuery.refetch()}
                />
              </div>
            ) : overviewQuery.isLoading ||
              (rescanningAll && !(overview?.hosts.length ?? 0)) ? (
              <div className="ports-tablewrap">
                <Table
                  caption={t('ports.fleetCaption')}
                  rows={[]}
                  columns={hostColumns}
                  rowKey={(host) => host.host_id}
                  loading
                  dense
                  sort={hostSort}
                  onSortChange={setHostSort}
                />
              </div>
            ) : fleetVisible.length === 0 ? (
              <div className="ports-panel-body">
                {overview && overview.hosts.length ? (
                  <p className="ports-filter-empty">
                    {fleetSearch.trim()
                      ? t('ports.fleetSearchEmpty')
                      : t('ports.fleetFilterEmpty')}
                    <button
                      type="button"
                      className="ports-linkbtn"
                      onClick={() => {
                        setFleetFilter('all');
                        setFleetSearch('');
                      }}
                    >
                      {t('ports.fleetFilterReset')}
                    </button>
                  </p>
                ) : (
                  <EmptyState
                    title={t('ports.emptyFleetTitle')}
                    description={t('ports.emptyFleetDesc')}
                    icon={<IconServer size={26} />}
                  />
                )}
              </div>
            ) : hostView === 'card' || narrowTable ? (
              <div className="ports-tiles">
                {fleetVisible.map((host) => (
                  <HostTile
                    key={host.host_id}
                    host={host}
                    onOpen={openHost}
                    onScan={(id) => void scanHost(id)}
                    scanning={scanningId === host.host_id}
                  />
                ))}
              </div>
            ) : (
              <div className="ports-tablewrap">
                <Table
                  caption={t('ports.fleetCaption')}
                  className="ports-fleet-table"
                  rows={hostPage.rows}
                  columns={hostColumns}
                  rowKey={(host) => host.host_id}
                  dense
                  mobileCards={narrowTable}
                  sort={hostSort}
                  onSortChange={setHostSort}
                  onRowClick={(host) => openHost(host.host_id)}
                  rowTitle={(host) =>
                    t('ports.viewHostAria', { name: host.name || host.host_id })
                  }
                />
              </div>
            )}

            {!narrowTable && hostView === 'list' && fleetVisible.length > 0 ? (
              <PagerBar pager={hostPage} />
            ) : null}
          </section>
        </>
      ) : null}

      {view === 'host' ? (
        <>
          {!hostId ? (
            <section className="ports-panel">
              <div className="ports-panel-body">
                <EmptyState
                  title={t('baseline.noHostTitle')}
                  description={
                    hostOptions.length || hostsQuery.isLoading
                      ? t('ports.noHostHint')
                      : t('baseline.noHostOptions')
                  }
                  icon={<IconServer size={26} />}
                />
              </div>
            </section>
          ) : null}

          {reportQuery.isError ? (
            <section className="ports-panel">
              <div className="ports-panel-body">
                <ErrorState
                  title={t('ports.checkFailed')}
                  message={errorMessage(reportQuery.error)}
                  onRetry={() => void reportQuery.refetch()}
                />
              </div>
            </section>
          ) : null}

          {reportQuery.isLoading ? (
            <section className="ports-panel">
              <div className="ports-panel-body">
                <p className="ports-loading">{t('baseline.dataLoading')}</p>
              </div>
            </section>
          ) : null}

          {report ? (
            <>
              {/* 一台机器一条摘要：身份、系统、读数、防火墙、操作都在同一行 */}
              <section className="ports-panel ports-hostpanel">
                <div className="ports-hostbar">
                  <div className="ports-hostbar-id">
                    <span className={`ports-hostdot is-${verdict}`} aria-hidden="true" />
                    <div className="ports-hostbar-text">
                      <div className="ports-hostbar-name">
                        {report.name || report.host_id}
                        <span className="ports-hostbar-addr mono">
                          {report.local ? t('baseline.localPanelHost') : report.address}
                        </span>
                      </div>
                      <div className="ports-hostbar-meta">
                        <span>{report.os.distribution || '—'}</span>
                        <span className="mono">{report.os.kernel || '—'}</span>
                        {checkedAt ? (
                          <span>{t('ports.scanTime', { time: checkedAt })}</span>
                        ) : null}
                        {liveScanning ? (
                          <span className="is-live">{t('ports.rescanningShort')}</span>
                        ) : null}
                        {!report.ok ? (
                          <span className="is-negative">
                            {report.error || t('baseline.cannotConnectShort')}
                          </span>
                        ) : !report.summary.firewall_active ? (
                          <span className="is-negative">{t('ports.noActiveFirewall')}</span>
                        ) : null}
                      </div>
                    </div>
                  </div>

                  <div className="ports-hostbar-stats">
                    <span>
                      <b>{report.summary.listeners}</b>
                      <em>{t('ports.metric.listeners')}</em>
                    </span>
                    <span>
                      <b>{report.summary.exposed}</b>
                      <em>{t('ports.metric.exposed')}</em>
                    </span>
                    <span className={report.summary.unexpected ? 'is-warn' : ''}>
                      <b>{report.summary.unexpected}</b>
                      <em>{t('ports.metric.unexpected')}</em>
                    </span>
                    <span className={report.summary.suspicious ? 'is-danger' : ''}>
                      <b>{report.summary.suspicious}</b>
                      <em>{t('ports.metric.suspicious')}</em>
                    </span>
                    <span className="ports-hostbar-flags">
                      {report.summary.firewall_active ? (
                        <span className="ports-pill is-success">
                          <span className="ports-dot" aria-hidden="true" />
                          {t('ports.firewallWithManager', {
                            manager: report.firewall?.manager || t('ports.firewallEnabled'),
                          })}
                        </span>
                      ) : (
                        <span className="ports-pill is-danger">
                          <span className="ports-dot" aria-hidden="true" />
                          {t('ports.noFirewallBadge')}
                        </span>
                      )}
                      {!report.elevated ? (
                        <span className="ports-pill is-neutral" title={t('ports.readonlyTitle')}>
                          <span className="ports-dot" aria-hidden="true" />
                          {t('baseline.readonlyBadge')}
                        </span>
                      ) : null}
                    </span>
                  </div>

                  <div className="ports-hostbar-actions">
                    <button
                      type="button"
                      className="ports-scan"
                      disabled={scanningId === hostId}
                      onClick={() => void scanHost(hostId)}
                    >
                      {scanningId === hostId ? t('ports.scanning') : t('ports.rescan')}
                    </button>
                  </div>
                </div>

                {!report.ok ? (
                  <div className="ports-panel-body">
                    <Notice
                      tone="danger"
                      title={t('ports.unreachableTitle')}
                      icon={<IconAlert size={16} />}
                    >
                      {report.error || t('baseline.cannotConnectShort')}
                      {t('ports.unreachableTail')}
                    </Notice>
                  </div>
                ) : (
                  <>
                    <div className="ports-workbar">
                      <SegmentedControl<HostTab>
                        value={hostTab}
                        onChange={setHostTab}
                        ariaLabel={t('ports.detailTabsAria')}
                        options={[
                          {
                            label: (
                              <span className="ports-seg-label">
                                {t('ports.tabPorts')}
                                <em>{report.summary.listeners}</em>
                              </span>
                            ),
                            value: 'ports',
                          },
                          {
                            label: (
                              <span
                                className={[
                                  'ports-seg-label',
                                  hasSuspicious ? 'has-alert' : '',
                                ].join(' ')}
                              >
                                {t('ports.tabProcesses')}
                                <em className={hasSuspicious ? 'is-danger' : ''}>
                                  {report.summary.suspicious}
                                </em>
                              </span>
                            ),
                            value: 'processes',
                          },
                        ]}
                      />
                      <div className="ports-search">
                        <Input
                          block={false}
                          value={hostSearch}
                          prefix={<IconSearch size={14} />}
                          placeholder={t('ports.hostSearch')}
                          aria-label={t('ports.hostSearchAria')}
                          onChange={(event) => setHostSearch(event.target.value)}
                        />
                      </div>
                      {hostTab === 'ports' ? (
                        <ChipTabs<PortFilter>
                          value={portFilter}
                          onChange={setPortFilter}
                          ariaLabel={t('ports.portFilterAria')}
                          options={portFilterOptions}
                        />
                      ) : (
                        <ChipTabs<ProcFilter>
                          value={procFilter}
                          onChange={setProcFilter}
                          ariaLabel={t('ports.processFilterAria')}
                          options={procFilterOptions}
                        />
                      )}
                    </div>

                    {hostTab === 'ports' ? (
                      <div className="ports-tablewrap">
                        <Table<PortListener>
                          columns={listenerColumns}
                          rows={visibleListeners}
                          rowKey={(row) => `${row.proto}-${row.address}-${row.port}`}
                          caption={t('ports.listenersCaption')}
                          dense
                          mobileCards={narrowTable}
                          sort={portSort}
                          onSortChange={setPortSort}
                          onRowClick={(row) => {
                            const key = row.fingerprint || `port:${row.port}`;
                            setExpandedPort(expandedPort === key ? null : key);
                          }}
                          isRowSelected={(row) =>
                            expandedPort === (row.fingerprint || `port:${row.port}`)
                          }
                          isRowExpanded={(row) =>
                            expandedPort === (row.fingerprint || `port:${row.port}`)
                          }
                          renderExpanded={renderPortDetail}
                          rowTitle={(row) => {
                            const key = row.fingerprint || `port:${row.port}`;
                            return expandedPort === key
                              ? t('ports.detail.collapse')
                              : t('ports.detail.expand');
                          }}
                          emptyTitle={
                            listenerRows.length === 0
                              ? t('ports.listenersEmpty')
                              : hostSearch.trim()
                                ? t('ports.portSearchEmpty')
                                : t('ports.filterEmpty')
                          }
                          emptyDescription={
                            listenerRows.length > 0 ? t('ports.listEmptyHint') : undefined
                          }
                        />
                      </div>
                    ) : processRows.length === 0 ? (
                      <div className="ports-panel-body">
                        <p className="ports-clean">
                          <IconCheck size={14} aria-hidden="true" />
                          <span>{t('ports.noSuspiciousTitle')}</span>
                          <span className="ports-clean-note">{t('ports.noSuspiciousDesc')}</span>
                        </p>
                      </div>
                    ) : (
                      <div className="ports-tablewrap">
                        <Table<SuspiciousProcess>
                          columns={processColumns}
                          rows={visibleProcesses}
                          rowKey={(item) => String(item.pid)}
                          caption={t('ports.processTitle', { n: processRows.length })}
                          dense
                          mobileCards={narrowTable}
                          sort={procSort}
                          onSortChange={setProcSort}
                          onRowClick={(item) =>
                            setExpandedProc(expandedProc === item.pid ? null : item.pid)
                          }
                          isRowSelected={(item) => expandedProc === item.pid}
                          isRowExpanded={(item) => expandedProc === item.pid}
                          renderExpanded={renderProcessDetail}
                          rowTitle={(item) =>
                            expandedProc === item.pid
                              ? t('ports.detail.collapse')
                              : t('ports.detail.expand')
                          }
                          emptyTitle={
                            hostSearch.trim()
                              ? t('ports.processSearchEmpty')
                              : t('ports.filterEmpty')
                          }
                          emptyDescription={t('ports.listEmptyHint')}
                        />
                      </div>
                    )}
                  </>
                )}
              </section>

              {/* 策略 / 已处置 / 说明：都收在折叠区里，不抢正文 */}
              {report.ok ? (
                <section className="ports-panel ports-governance">
                  {showManagePanel ? (
                    <details className="ports-fold">
                      <summary>
                        <span className="ports-fold-title">{t('ports.policyTitle')}</span>
                        <span className="ports-fold-note">
                          {policyDraft.enabled
                            ? t('ports.policySummaryOn', {
                                ports: policyDraft.expected_ports.length,
                                rules: policyDraft.process_whitelist.length,
                              })
                            : t('ports.policySummaryOff')}
                        </span>
                        <IconChevronDown size={14} className="ports-fold-caret" />
                      </summary>
                      <div className="ports-policy">
                        <div className="ports-policy-switches">
                          <Switch
                            checked={policyDraft.enabled}
                            onChange={(value) =>
                              setPolicyDraft((prev) => ({ ...prev, enabled: value }))
                            }
                            label={t('ports.policyEnabled')}
                            hint={t('ports.policyEnabledHint')}
                          />
                          <Switch
                            checked={policyDraft.alert_open_ports}
                            onChange={(value) =>
                              setPolicyDraft((prev) => ({
                                ...prev,
                                alert_open_ports: value,
                              }))
                            }
                            label={t('ports.alertOpenPorts')}
                          />
                          <Switch
                            checked={policyDraft.alert_suspicious}
                            onChange={(value) =>
                              setPolicyDraft((prev) => ({
                                ...prev,
                                alert_suspicious: value,
                              }))
                            }
                            label={t('ports.alertSuspicious')}
                          />
                        </div>

                        <div className="ports-policy-grid">
                          <Input
                            label={t('ports.cooldown')}
                            type="number"
                            min={1}
                            max={1440}
                            value={policyDraft.cooldown_minutes}
                            onChange={(event) =>
                              setPolicyDraft((prev) => ({
                                ...prev,
                                cooldown_minutes: Number(event.target.value) || 60,
                              }))
                            }
                          />
                          <Input
                            label={t('sshConfig.notifyUser')}
                            value={policyDraft.notify_user}
                            placeholder={t('sshConfig.notifyUserHint')}
                            onChange={(event) =>
                              setPolicyDraft((prev) => ({
                                ...prev,
                                notify_user: event.target.value,
                              }))
                            }
                          />
                        </div>

                        <Textarea
                          label={t('ports.expectedPorts')}
                          hint={t('ports.expectedPortsHint')}
                          mono
                          rows={3}
                          value={expectedText}
                          onChange={(event) => setExpectedText(event.target.value)}
                        />
                        <Textarea
                          label={t('ports.processWhitelist')}
                          hint={t('ports.processWhitelistHint')}
                          mono
                          rows={3}
                          value={whitelistText}
                          onChange={(event) => setWhitelistText(event.target.value)}
                        />

                        <div className="ports-policy-foot">
                          <span className="ports-policy-note">{t('ports.policySubtitle')}</span>
                          <Button
                            size="sm"
                            variant="primary"
                            loading={savingPolicy}
                            onClick={() => void savePolicy()}
                          >
                            {t('ports.savePolicy')}
                          </Button>
                        </div>
                      </div>
                    </details>
                  ) : null}

                  {disposedItems.length ? (
                    <div className="ports-fold-body">
                      <div className="ports-fold-head">
                        <span className="ports-fold-title">
                          {t('ports.disposedTitle', { n: disposedItems.length })}
                        </span>
                        <span className="ports-fold-note">{t('ports.disposedSubtitle')}</span>
                      </div>
                      <ul className="ports-disposed">
                        {disposedItems.map((item: PortDispositionItem) => (
                          <li className="ports-disposed-item" key={item.fingerprint}>
                            <span className="ports-disposed-title">
                              {item.label || item.fingerprint}
                            </span>
                            <span
                              className={`ports-pill is-${
                                DISPOSITION_META[item.action].variant
                              }`}
                            >
                              {t(DISPOSITION_META[item.action].label)}
                            </span>
                            <span className="ports-disposed-meta">
                              {dispositionHint(item, t)}
                            </span>
                            {item.note ? (
                              <span className="ports-disposed-note">
                                {t('ports.noteLabel')}
                                {item.note}
                              </span>
                            ) : null}
                            <Button
                              size="sm"
                              variant="ghost"
                              loading={disposing === item.fingerprint}
                              onClick={() => void undoDisposition(item.fingerprint)}
                            >
                              {t('ports.undo')}
                            </Button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : null}

                  <div className="ports-foot">
                    <p className="ports-footnote">
                      <IconInfo size={13} aria-hidden="true" />
                      <span>{t('ports.heuristicShort')}</span>
                    </p>
                    <details className="ports-details">
                      <summary>{t('ports.heuristicsTitle')}</summary>
                      <div className="ports-details-body">
                        <p>
                          <strong>{t('ports.heurShellLabel')}</strong>
                          {t('ports.heurShell')}
                        </p>
                        <p>
                          <strong>{t('ports.heurCtxLabel')}</strong>
                          {t('ports.heurCtx')}
                        </p>
                        <p>
                          <strong>{t('ports.heurKnownLabel')}</strong>
                          {t('ports.heurKnown')}
                        </p>
                        <p>
                          <strong>{t('ports.heurPermLabel')}</strong>
                          {t('ports.heurPerm')}
                        </p>
                      </div>
                    </details>
                  </div>
                </section>
              ) : null}
            </>
          ) : null}
        </>
      ) : null}
    </PageShell>
  );
}
