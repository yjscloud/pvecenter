/* ==========================================================================
   pvecenter — frps 运行监控面板

   数据分两层：
     · 实时读数来自 /frp/gateway/monitors（10 秒缓存），卡片上的数字用它；
     · 趋势来自 /frp/gateway/history（后端每分钟采样、查询时抽稀），曲线用它。
   曲线不拿实时读数在前端凑：页面一刷新就断档，而且累计流量是计数器，只有
   后端按固定周期差分才能得到稳定的速率。

   总览与单节点用同一份历史数据，切换节点不再发请求。单节点页按数据类型拆成
   几个子页面（流量 / 客户端 / 代理 / 健康与配置），页签是真实路由，可直链。
   ========================================================================== */

import { useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link } from 'react-router';
import {
  Area,
  AreaChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { errorMessage } from '../api/client';
import { frpApi } from '../api/endpoints';
import type {
  FrpGatewayDetail,
  FrpGatewayHistory,
  FrpGatewayMonitor,
  FrpGatewayPoint,
  FrpGatewayProxy,
  FrpGatewaySummary,
  FrpRule,
  FrpRuleMode,
  FrpServer,
} from '../api/types';
import { ChartCard, CHART_COLORS, DonutChart } from './MetricChart';
import type { DonutDatum } from './MetricChart';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import { TabBar } from './ui/TabBar';
import { FrpRuleDialog } from './FrpRuleDialog';
import { useAuth } from '../hooks/useAuth';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useT } from '../i18n';
import type { MessageKey } from '../i18n';
import {
  formatBytes,
  formatRate,
  formatTimeLabel,
  formatUptimeShort,
} from '../utils/format';
import { DOMAIN_TAKEOVER_TYPES, splitSubdomain } from '../utils/frpDomain';
import {
  IconActivity,
  IconAlert,
  IconChevronDown,
  IconChevronUp,
  IconClock,
  IconGlobe,
  IconInfo,
  IconNetwork,
  IconPlus,
  IconRefresh,
  IconServer,
  IconUsers,
} from './Icons';

const RANGES = [1, 6, 24, 168] as const;
type RangeHours = (typeof RANGES)[number];

const RULE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;

/** 与后端 frp._owner_slug 同口径，用来从代理名里还原当前用户自己的规则名。 */
function ownerSlug(username: string): string {
  return username
    .trim()
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 32);
}

/** frps 代理名（通常是「用户_规则名」）→ 候选规则名（始终满足前端 / 后端校验）。 */
function ruleNameFromProxy(proxyName: string, ownUsername: string): string {
  const raw = proxyName.trim();
  if (!raw) return '';
  const slug = ownerSlug(ownUsername);
  let candidate = raw;
  if (slug && raw.startsWith(`${slug}_`)) candidate = raw.slice(slug.length + 1);
  if (RULE_NAME_RE.test(candidate)) return candidate;
  let clean = candidate
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^[_-]+/, '')
    .replace(/_+$/, '')
    .slice(0, 64);
  if (!clean) return '';
  if (!/^[A-Za-z0-9]/.test(clean)) clean = `p_${clean}`.slice(0, 64);
  return RULE_NAME_RE.test(clean) ? clean : '';
}

/** frps 代理的 target：端口型是纯数字，域名型返回 null。 */
function parseProxyPort(target: string): number | null {
  const text = target.trim();
  if (!/^\d+$/.test(text)) return null;
  const port = Number(text);
  return port >= 1 && port <= 65535 ? port : null;
}

function nextRuleName(rules: Array<{ name: string }> | undefined): string {
  const used = new Set((rules ?? []).map((rule) => rule.name));
  for (let i = 1; i <= 999; i += 1) {
    const candidate = `tunnel-${i}`;
    if (!used.has(candidate)) return candidate;
  }
  return `tunnel-${Date.now()}`;
}

interface RegisterSeed {
  /** 把已登记（仅登记）规则改为面板接管时，对应要更新的规则 id */
  ruleId?: string;
  proxyName: string;
  proxyType: string;
  target: string;
  ruleName: string;
  localIp?: string;
  localPort?: number;
  remotePort?: number;
  owner: string;
  ownerMatched: boolean;
  /** 预选接管方式；登记未登记代理默认仅做登记，可切换为面板接管 */
  mode: FrpRuleMode;
  customDomains?: string[];
  subdomain?: string;
  /** 接管被锁定时说明原因（HTTP / HTTPS 普通用户域名不在服务端子域名后缀下等） */
  takeoverBlocked: boolean;
  takeoverBlockedHint?: string;
}

/** 从代理名里找已知归属用户（按渲染名 `<用户>_<规则名>` 反查）。 */
function inferProxyOwner(
  proxyName: string,
  ownUsername: string,
  knownOwners: string[],
): { owner: string; ruleName: string; matched: boolean } {
  const raw = proxyName.trim();
  if (!raw) return { owner: '', ruleName: '', matched: false };
  /* 长 slug 优先：alice_2 应匹配 alice_2_tunnel，而不是被前缀更短的 alice 抢先 */
  const candidates = [
    ...new Set([ownUsername, ...knownOwners].filter(Boolean)),
  ].sort((a, b) => ownerSlug(b).length - ownerSlug(a).length);
  for (const owner of candidates) {
    const slug = ownerSlug(owner);
    if (!slug || !raw.startsWith(`${slug}_`)) continue;
    const rest = raw.slice(slug.length + 1);
    if (RULE_NAME_RE.test(rest)) {
      return { owner, ruleName: rest, matched: true };
    }
  }
  return {
    owner: '',
    ruleName: ruleNameFromProxy(raw, ownUsername),
    matched: false,
  };
}

/** 代理类型的固定配色：同一类型在总览与单节点里颜色一致 */
const TYPE_COLORS = [
  CHART_COLORS.accent,
  CHART_COLORS.success,
  CHART_COLORS.cyan,
  CHART_COLORS.purple,
  CHART_COLORS.warning,
  CHART_COLORS.danger,
  CHART_COLORS.greyDeep,
  CHART_COLORS.grey,
];

interface ChartTooltipItem {
  name?: string | number;
  value?: number | string;
  color?: string;
  dataKey?: string | number;
}

function MonitorTooltip({
  active,
  payload,
  label,
  format,
  span,
}: {
  active?: boolean;
  payload?: ChartTooltipItem[];
  label?: number | string;
  format: (value: number) => string;
  span?: number;
}) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className="chart-tooltip">
      <div className="chart-tooltip-label">
        {formatTimeLabel(label ?? 0, span)}
      </div>
      {payload.map((item, index) => (
        <div className="chart-tooltip-row" key={`${item.dataKey ?? index}`}>
          <span
            className="chart-legend-swatch"
            style={{ background: item.color }}
            aria-hidden="true"
          />
          <span className="chart-tooltip-name">{item.name}</span>
          <span className="chart-tooltip-value mono">
            {format(Number(item.value ?? 0))}
          </span>
        </div>
      ))}
    </div>
  );
}

/** 把多台节点的速率按时间戳相加，得到「总览」曲线。 */
function mergeRates(
  seriesList: FrpGatewayPoint[][],
): Array<{ ts: number; in: number; out: number }> {
  const merged = new Map<number, { ts: number; in: number; out: number }>();
  for (const series of seriesList) {
    for (const point of series) {
      const item = merged.get(point.ts) ?? { ts: point.ts, in: 0, out: 0 };
      item.in += point.rate_in;
      item.out += point.rate_out;
      merged.set(point.ts, item);
    }
  }
  return [...merged.values()].sort((a, b) => a.ts - b.ts);
}

function uptimeSeconds(
  history: FrpGatewayHistory | undefined,
  serverId: string,
  now: number,
): number {
  const online = history?.online?.[serverId];
  if (!online?.connected || !online.since) return 0;
  return Math.max(1, now - online.since);
}

function proxyDonut(
  types: Record<string, number> | undefined,
  nameOf: (key: string) => string,
): DonutDatum[] {
  return Object.entries(types ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([key, count], index) => ({
      name: nameOf(key),
      value: count,
      color: TYPE_COLORS[index % TYPE_COLORS.length],
      id: key,
    }));
}

function Kpi({
  label,
  value,
  sub,
  tone,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: 'live' | 'warning' | 'danger' | 'muted';
}) {
  return (
    <div className={`frp-kpi${tone ? ` is-${tone}` : ''}`}>
      <span className="frp-kpi-label">{label}</span>
      <span className="frp-kpi-value">{value}</span>
      {sub ? <span className="frp-kpi-sub">{sub}</span> : null}
    </div>
  );
}

/** 明细面板里的一格读数：标签在上、数值在下，整行对齐便于横向比较 */
function DetailStat({
  label,
  value,
  sub,
  tone,
  hint,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: 'live' | 'warning' | 'danger' | 'muted';
  hint?: string;
}) {
  return (
    <div
      className={`frp-detail-stat${tone ? ` is-${tone}` : ''}`}
      title={hint}
    >
      <span className="frp-detail-stat-label">{label}</span>
      <strong className="frp-detail-stat-value">{value}</strong>
      {sub ? <span className="frp-detail-stat-sub">{sub}</span> : null}
    </div>
  );
}

/** system/info 里原样透传的配置字段：顺序固定，前端只做展示 */
/** 列表默认展示条数：其余收进「展开全部」，避免几十上百条把整页推长 */
const CLIENT_PREVIEW = 5;
const PROXY_PREVIEW = 8;
/** 与网关脚本 cert_healthy 的阈值一致：剩余不足 30 天，重跑命令就会自动重签 */
const CERT_RENEW_DAYS = 30;

const CONFIG_FIELDS = [
  'bindPort',
  'vhostHTTPPort',
  'vhostHTTPSPort',
  'tcpmuxHTTPConnectPort',
  'kcpBindPort',
  'quicBindPort',
  'subdomainHost',
  'maxPoolCount',
  'maxPortsPerClient',
  'heartbeatTimeout',
  'allowPortsStr',
  'tlsForce',
] as const;

/** 运行监控按数据类型拆成的子页面：顺序即页签顺序，第一项是默认页 */
const MONITOR_TABS = [
  'traffic',
  'clients',
  'proxies',
  'health',
] as const;
type MonitorTabKey = (typeof MONITOR_TABS)[number];

const isMonitorTab = (value: string | undefined): value is MonitorTabKey =>
  MONITOR_TABS.includes(value as MonitorTabKey);

const MONITOR_TAB_META: Record<
  MonitorTabKey,
  { labelKey: MessageKey; descKey: MessageKey; icon: ReactNode }
> = {
  traffic: {
    labelKey: 'frp.monitorTabTraffic',
    descKey: 'frp.monitorTabTrafficDesc',
    icon: <IconActivity size={14} />,
  },
  clients: {
    labelKey: 'frp.monitorTabClients',
    descKey: 'frp.monitorTabClientsDesc',
    icon: <IconUsers size={14} />,
  },
  proxies: {
    labelKey: 'frp.monitorTabProxies',
    descKey: 'frp.monitorTabProxiesDesc',
    icon: <IconNetwork size={14} />,
  },
  health: {
    labelKey: 'frp.monitorTabHealth',
    descKey: 'frp.monitorTabHealthDesc',
    icon: <IconServer size={14} />,
  },
};


export interface FrpMonitorProps {
  /** 已接入监控网关的服务端（gateway_set 为真） */
  servers: FrpServer[];
  /** 实时读数：未接入或首帧还没回来时可能缺项 */
  monitors: Record<string, FrpGatewayMonitor>;
  /**
   * 只监控这一台：隐藏「总览」与节点切换，直接进单节点视图。
   * 服务端列表点进来的独立监控页用它固定焦点；直接改 URL 换节点时也跟着切。
   */
  lockedServerId?: string;
  /** 当前数据子页面（路由段）；缺省或非法值落到「流量与连接」 */
  tab?: string;
}

export function FrpMonitor({
  servers,
  monitors,
  lockedServerId,
  tab,
}: FrpMonitorProps) {
  const t = useT();
  const qc = useQueryClient();
  const refresh = useRefreshInterval();
  const { hasPermission } = useAuth();
  const canManageRules = hasPermission('frp.manage');
  const [hours, setHours] = useState<RangeHours>(24);
  const [selected, setSelected] = useState<string>(lockedServerId ?? 'overview');
  /* 页签是真实路由，但组件也可能被内嵌使用（没有路由段），留一个本地状态兜底 */
  const [inlineTab, setInlineTab] = useState<MonitorTabKey>('traffic');
  /** 打开「登记代理」弹窗时的预填信息；null = 弹窗关闭 */
  const [registerSeed, setRegisterSeed] = useState<RegisterSeed | null>(null);

  /* 锁定节点随路由变化：从一台机器的监控页直接跳到另一台时，视图要跟过去，
     而不是停在上一台的读数上 */
  useEffect(() => {
    if (lockedServerId) setSelected(lockedServerId);
  }, [lockedServerId]);

  /* 历史 1 分钟才多一点，没必要跟着「数据刷新间隔」几秒一次地查库 */
  const historyInterval =
    refresh === false ? false : Math.max(Number(refresh), 30_000);
  const historyQuery = useQuery({
    queryKey: ['frp', 'gateway-history', hours],
    queryFn: () => frpApi.gateway.history(hours),
    refetchInterval: historyInterval,
    enabled: servers.length > 0,
  });
  const history = historyQuery.data;
  /* 「已连续在线 x 分钟」不依赖接口刷新：关掉自动刷新时也要继续走秒 */
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000));
  useEffect(() => {
    const timer = window.setInterval(
      () => setNow(Math.floor(Date.now() / 1000)),
      30_000,
    );
    return () => window.clearInterval(timer);
  }, []);

  /** 选中的节点可能刚被删除：回落到总览，而不是显示一个空面板 */
  const locked = Boolean(lockedServerId);
  const activeId = locked
    ? servers.some((server) => server.id === lockedServerId)
      ? (lockedServerId as string)
      : 'overview'
    : selected !== 'overview' && servers.some((server) => server.id === selected)
      ? selected
      : 'overview';
  /* 路由段决定当前看哪一类数据；非法段（旧链接、手改地址）退回流量页 */
  const activeTab: MonitorTabKey = locked
    ? isMonitorTab(tab)
      ? tab
      : 'traffic'
    : inlineTab;
  const activeTabMeta = MONITOR_TAB_META[activeTab];

  /* 明细（客户端 / 代理 / 进程指标）只在单节点视图里查：总览不需要，也不该为
     了总览把每台 frps 的三个接口都拉一遍。后端缓存 10 秒、采样 5 分钟，
     这里跟着「数据刷新间隔」走但没有意义地快于 60 秒。 */
  const detailInterval =
    refresh === false ? false : Math.max(Number(refresh), 60_000);
  const detailQuery = useQuery({
    queryKey: ['frp', 'gateway-detail', activeId],
    queryFn: () => frpApi.gateway.detail(activeId),
    refetchInterval: detailInterval,
    enabled:
      activeId !== 'overview' &&
      servers.some((server) => server.id === activeId && server.gateway_set),
  });

  /* 代理登记：只在单节点的「代理」页按需取规则清单（含可用服务端与归属用户），
     以及当前服务端的端口策略，用于校验与预填。规则清单同时给「代理（规则）」
     表格补本地 / 远程端口，所以只要进代理页就读（接口本身只需查看权限）。 */
  const activeServer = servers.find((server) => server.id === activeId);
  const registerRulesQuery = useQuery({
    queryKey: ['frp', 'rules'],
    queryFn: frpApi.rules.list,
    enabled: activeId !== 'overview' && activeTab === 'proxies',
    staleTime: 30_000,
  });
  const registerPolicyQuery = useQuery({
    queryKey: ['frp', 'policy', 'server', activeId],
    queryFn: () => frpApi.policy({ serverId: activeId }),
    enabled: canManageRules && activeId !== 'overview' && activeTab === 'proxies',
    staleTime: 60_000,
  });
  /* 管理员反查代理名归属用户：服务端列表接口带全平台用户名（仅管理员），
     与监控页父组件同一 queryKey，通常直接命中缓存。 */
  const registerUsersQuery = useQuery({
    queryKey: ['frp', 'servers'],
    queryFn: frpApi.servers.list,
    enabled:
      canManageRules &&
      activeId !== 'overview' &&
      activeTab === 'proxies' &&
      registerRulesQuery.data?.is_admin === true,
    staleTime: 60_000,
  });
  const registerRules = registerRulesQuery.data?.rules ?? [];
  const registerRuleById = useMemo(() => {
    const map = new Map<string, FrpRule>();
    for (const rule of registerRules) map.set(rule.id, rule);
    return map;
  }, [registerRules]);
  const registerServerList = registerRulesQuery.data?.servers ?? [];
  const registerRulesReady = registerRulesQuery.isSuccess;
  const activeServerAllowed = Boolean(
    activeId !== 'overview' &&
      registerServerList.some((server) => server.id === activeId),
  );
  const canOpenRegister = Boolean(
    canManageRules &&
      activeServer &&
      activeServer.gateway_set &&
      registerRulesReady &&
      activeServerAllowed,
  );
  const registerBlockedReason = !canManageRules
    ? ''
    : !registerRulesReady
      ? t('frp.registerLoading')
      : !activeServerAllowed
        ? t('frp.registerServerUnavailable')
        : '';

  function openRegister(proxy?: FrpGatewayProxy) {
    if (!canOpenRegister) return;
    const ownUsername = registerRulesQuery.data?.own_username ?? '';
    const knownOwners = [
      ...new Set([
        ...(registerUsersQuery.data?.users ?? []),
        ...registerRules
          .map((rule) => rule.username)
          .filter((name): name is string => Boolean(name)),
      ]),
    ];
    if (proxy) {
      const inferred = inferProxyOwner(proxy.name, ownUsername, knownOwners);
      const port = parseProxyPort(proxy.target);
      const proxyType = proxy.type.toLowerCase();
      const supported = DOMAIN_TAKEOVER_TYPES.includes(proxyType);
      const isAdmin = registerRulesQuery.data?.is_admin ?? false;
      /* 登记未登记代理默认只打「已登记」标签；需要面板接管时在弹窗里切换 */
      let mode: FrpRuleMode = 'record';
      let customDomains: string[] | undefined;
      let subdomain: string | undefined;
      let takeoverBlocked = !supported;
      let takeoverBlockedHint = '';
      if (supported && (proxyType === 'http' || proxyType === 'https')) {
        const domain = proxy.target.trim().toLowerCase();
        const host = (activeServer?.subdomain_host || '').trim().toLowerCase();
        const split = domain ? splitSubdomain(domain, host) : null;
        if (split) {
          subdomain = split;
        } else if (isAdmin) {
          if (domain) customDomains = [domain];
        } else if (!host) {
          /* 普通用户：服务端没配子域名后缀，无法接管 HTTP / HTTPS */
          takeoverBlocked = true;
          takeoverBlockedHint = t('frp.registerHttpNoHost');
          if (domain) customDomains = [domain];
        } else if (domain) {
          /* 普通用户：域名不在 subdomain_host 下，只能仅登记并保留观测域名 */
          takeoverBlocked = true;
          takeoverBlockedHint = t('frp.registerHttpDomainOutside', {
            domain,
            host,
          });
          customDomains = [domain];
        }
      }
      setRegisterSeed({
        proxyName: proxy.name,
        proxyType,
        target: proxy.target,
        ruleName: inferred.ruleName || nextRuleName(registerRules),
        remotePort: port ?? undefined,
        owner: inferred.owner,
        ownerMatched: inferred.matched,
        mode,
        customDomains,
        subdomain,
        takeoverBlocked,
        takeoverBlockedHint,
      });
      return;
    }
    setRegisterSeed({
      proxyName: '',
      proxyType: '',
      target: '',
      ruleName: nextRuleName(registerRules),
      owner: '',
      ownerMatched: false,
      mode: 'record',
      takeoverBlocked: false,
    });
  }

  /** 把已登记的仅登记代理改为由面板 frpc 接管（更新原规则，保存后进入穿透规则列表） */
  function openUpgrade(proxy: FrpGatewayProxy, rule: FrpRule) {
    if (!canOpenRegister) return;
    const proxyType = (rule.type || proxy.type || 'tcp').toLowerCase();
    const supported = DOMAIN_TAKEOVER_TYPES.includes(proxyType);
    const port = parseProxyPort(proxy.target);
    const host = (activeServer?.subdomain_host || '').trim().toLowerCase();
    const subdomain =
      (rule.subdomain || '').trim() ||
      (supported && (proxyType === 'http' || proxyType === 'https')
        ? splitSubdomain(proxy.target, host) || ''
        : '');
    setRegisterSeed({
      ruleId: rule.id,
      proxyName: proxy.name,
      proxyType,
      target: proxy.target,
      ruleName: rule.name,
      localIp: rule.local_ip || '',
      localPort: rule.local_port || undefined,
      remotePort: port ?? (rule.remote_port || undefined),
      owner: rule.username || '',
      ownerMatched: true,
      mode: 'takeover',
      customDomains:
        rule.custom_domains && rule.custom_domains.length > 0
          ? rule.custom_domains
          : undefined,
      subdomain: subdomain || undefined,
      takeoverBlocked: !supported,
      takeoverBlockedHint: !supported
        ? t('frp.recordTypeUnsupportedTakeover', {
            type: proxyType.toUpperCase(),
          })
        : '',
    });
  }

  /* 客户端 / 代理列表都可能上百条：默认只露前几条，展开后放进固定高度的内滚动
     区，页面高度不随列表长度增长；换节点时收回，避免把上一台的展开状态带过去。 */
  const [expandedLists, setExpandedLists] = useState<Record<string, boolean>>({});
  useEffect(() => {
    setExpandedLists({});
    setRegisterSeed(null);
  }, [activeId]);
  const listOpen = (key: 'clients' | 'proxies') => Boolean(expandedLists[key]);
  const toggleList = (key: 'clients' | 'proxies') =>
    setExpandedLists((prev) => ({ ...prev, [key]: !prev[key] }));

  const onlineCount = servers.filter(
    (server) => monitors[server.id]?.connected,
  ).length;
  const clientTotal = servers.reduce(
    (sum, server) => sum + (monitors[server.id]?.clients ?? 0),
    0,
  );
  const proxyTotal = servers.reduce(
    (sum, server) => sum + (monitors[server.id]?.proxies ?? 0),
    0,
  );
  const connTotal = servers.reduce(
    (sum, server) => sum + (monitors[server.id]?.connections ?? 0),
    0,
  );
  const trafficInTotal = servers.reduce(
    (sum, server) => sum + (monitors[server.id]?.traffic_in ?? 0),
    0,
  );
  const trafficOutTotal = servers.reduce(
    (sum, server) => sum + (monitors[server.id]?.traffic_out ?? 0),
    0,
  );

  const merged = useMemo(
    () =>
      mergeRates(
        servers.map((server) => history?.points?.[server.id] ?? []),
      ),
    [servers, history],
  );

  /* 卡片上的实时读数取「最近一个原始采样点」，不取曲线最后一点：
     7 天区间的最后一点是抽稀桶的平均值，拿它当「实时速率」会慢半小时。 */
  const livePoint = (serverId: string): FrpGatewayPoint | null => {
    const state = history?.online?.[serverId];
    if (state && !state.connected) return null;
    const point = history?.latest?.[serverId];
    return point?.connected ? point : null;
  };
  const liveRates = servers.map((server) => livePoint(server.id));
  const liveIn = liveRates.reduce((sum, point) => sum + (point?.rate_in ?? 0), 0);
  const liveOut = liveRates.reduce(
    (sum, point) => sum + (point?.rate_out ?? 0),
    0,
  );
  const hasLive = liveRates.some((point) => point !== null);
  const liveTotal = liveIn + liveOut;

  const activeMonitor = activeId === 'overview' ? undefined : monitors[activeId];
  const activePoints = activeId === 'overview' ? [] : history?.points?.[activeId] ?? [];
  const activeTraffic = activePoints.map((point) => ({
    ts: point.ts,
    in: point.rate_in,
    out: point.rate_out,
  }));
  const activeLoad = activePoints.map((point) => ({
    ts: point.ts,
    clients: point.clients,
    proxies: point.proxies,
    connections: point.connections,
  }));
  const activeLatest = activeId === 'overview' ? null : livePoint(activeId);
  const activeOnline = history?.online?.[activeId];
  const activeUptime = uptimeSeconds(history, activeId, now);
  const activeSince = activeOnline?.since
    ? new Date(activeOnline.since * 1000).toLocaleString()
    : '';

  /* ---- 明细与可用性（只有单节点视图用得到） ---- */
  const summary: FrpGatewaySummary | undefined =
    activeId === 'overview' ? undefined : history?.summary?.[activeId];
  const detail: FrpGatewayDetail | undefined =
    activeId === 'overview' ? undefined : detailQuery.data;
  const detailError = detailQuery.isError ? errorMessage(detailQuery.error) : '';
  const drift = detail?.drift;
  const driftMissing = drift?.missing ?? [];
  const driftUnknown = useMemo(
    () => new Set(drift?.unknown ?? []),
    [drift],
  );
  const spikes = detail?.spikes ?? [];
  /* 代理按今日流量降序：大流量规则排在最前，就是「TopN」 */
  const proxiesSorted = useMemo(
    () =>
      [...(detail?.proxies ?? [])].sort(
        (a, b) =>
          b.traffic_in + b.traffic_out - (a.traffic_in + a.traffic_out),
      ),
    [detail],
  );
  const clientsSorted = useMemo(
    () => [...(detail?.clients ?? [])].sort((a, b) => Number(b.online) - Number(a.online)),
    [detail],
  );
  const onlineProxyCount = detail
    ? proxiesSorted.filter((proxy) => proxy.online).length
    : null;
  const shownClients = listOpen('clients')
    ? clientsSorted
    : clientsSorted.slice(0, CLIENT_PREVIEW);
  const shownProxies = listOpen('proxies')
    ? proxiesSorted
    : proxiesSorted.slice(0, PROXY_PREVIEW);
  const metrics = detail?.metrics ?? {};
  const gatewayHealth = detail?.gateway ?? {};
  // 证书剩余天数来自登记时面板存下的那份证书：到期后接口会因 TLS 校验失败
  // 拿不到数据，这个数字仍能读到，正好用来提示怎么续期。
  const certDays = gatewayHealth.days;
  const certExpired = certDays !== undefined && certDays < 0;
  const certRenewDue = certDays !== undefined && certDays <= CERT_RENEW_DAYS;
  const configEntries = CONFIG_FIELDS.filter(
    (key) => detail?.config?.[key] !== undefined,
  );
  const availability = summary?.availability;
  const availabilityTone =
    availability === null || availability === undefined
      ? 'muted'
      : availability >= 99.5
        ? 'live'
        : availability >= 95
          ? 'warning'
          : 'danger';
  const staleSample = Boolean(
    summary &&
      summary.samples > 0 &&
      summary.sample_age > Math.max(history?.interval ?? 60, 60) * 3,
  );

  const overviewTypes = useMemo(() => {
    const sum: Record<string, number> = {};
    for (const server of servers) {
      for (const [key, value] of Object.entries(
        monitors[server.id]?.proxy_types ?? {},
      )) {
        sum[key] = (sum[key] ?? 0) + value;
      }
    }
    return sum;
  }, [servers, monitors]);

  const typeName = (key: string) => key.toUpperCase();
  const overviewTypeData = proxyDonut(overviewTypes, typeName);
  const activeTypeData = proxyDonut(activeMonitor?.proxy_types, typeName);

  /* 环形图不带 recharts 图例：类型名、数量和占比排成两列明细，
     不用悬停也能读全 */
  const typeLegend = (data: DonutDatum[]) => {
    if (data.length === 0) return null;
    const total = data.reduce((sum, item) => sum + item.value, 0);
    return (
      <div className="frp-type-list">
        {data.map((item) => (
          <span className="frp-type-item" key={item.id ?? item.name}>
            <i
              className="frp-type-swatch"
              style={{ background: item.color }}
              aria-hidden="true"
            />
            <span className="frp-type-name">{item.name}</span>
            <strong>{item.value}</strong>
            <em>{total > 0 ? `${((item.value / total) * 100).toFixed(0)}%` : ''}</em>
          </span>
        ))}
      </div>
    );
  };
  const rangeLabel = (value: RangeHours) =>
    value === 168
      ? t('frp.monitorRange7d')
      : value === 24
        ? t('frp.monitorRange24h')
        : value === 6
          ? t('frp.monitorRange6h')
          : t('frp.monitorRange1h');
  const spanOf = (points: Array<{ ts: number }>) =>
    points.length > 1 ? points[points.length - 1].ts - points[0].ts : undefined;

  /* 曲线只画趋势：实时速率在 KPI 里、区间总量在可用性卡里，图头再报一遍
     只会让人对着三个位置找同一个数字。 */
  const trafficChart = (data: Array<{ ts: number; in: number; out: number }>) => (
    <div className="frp-monitor-panel">
      <ChartCard
        title={t('frp.monitorTrafficTitle')}
        legend={[
          { label: t('frp.monitorSeriesIn'), color: CHART_COLORS.netIn },
          { label: t('frp.monitorSeriesOut'), color: CHART_COLORS.netOut },
        ]}
        loading={historyQuery.isLoading}
        empty={data.length < 2}
        height={260}
      >
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart
            data={data}
            margin={{ top: 6, right: 12, bottom: 0, left: -6 }}
          >
            <defs>
              <linearGradient id="gradFrpIn" x1="0" y1="0" x2="0" y2="1">
                <stop
                  offset="0%"
                  stopColor={CHART_COLORS.netIn}
                  stopOpacity={0.32}
                />
                <stop
                  offset="100%"
                  stopColor={CHART_COLORS.netIn}
                  stopOpacity={0.02}
                />
              </linearGradient>
              <linearGradient id="gradFrpOut" x1="0" y1="0" x2="0" y2="1">
                <stop
                  offset="0%"
                  stopColor={CHART_COLORS.netOut}
                  stopOpacity={0.32}
                />
                <stop
                  offset="100%"
                  stopColor={CHART_COLORS.netOut}
                  stopOpacity={0.02}
                />
              </linearGradient>
            </defs>
            <CartesianGrid
              vertical={false}
              stroke="rgba(0,0,0,0.07)"
              strokeDasharray="4 4"
            />
            <XAxis
              dataKey="ts"
              tickFormatter={(value: number) =>
                formatTimeLabel(value, spanOf(data))
              }
              minTickGap={44}
              stroke={CHART_COLORS.grey}
              fontSize={11}
            />
            <YAxis
              domain={[0, (dataMax: number) => Math.max(dataMax * 1.08, 1024)]}
              tickFormatter={(value: number) => `${formatBytes(value, 0)}/s`}
              width={78}
              stroke={CHART_COLORS.grey}
              fontSize={11}
            />
            <Tooltip
              content={
                <MonitorTooltip
                  format={(value) => formatRate(value)}
                  span={spanOf(data)}
                />
              }
            />
            <Area
              type="monotone"
              dataKey="in"
              name={t('frp.monitorSeriesIn')}
              stroke={CHART_COLORS.netIn}
              fill="url(#gradFrpIn)"
              strokeWidth={2.2}
              isAnimationActive={false}
            />
            <Area
              type="monotone"
              dataKey="out"
              name={t('frp.monitorSeriesOut')}
              stroke={CHART_COLORS.netOut}
              fill="url(#gradFrpOut)"
              strokeWidth={2.2}
              isAnimationActive={false}
            />
          </AreaChart>
        </ResponsiveContainer>
      </ChartCard>
    </div>
  );

  const loadChart = (
    <div className="frp-monitor-panel">
      <ChartCard
        title={t('frp.monitorLoadTitle')}
        legend={[
          {
            label: t('frp.monitorSeriesConns'),
            color: CHART_COLORS.accent,
          },
          {
            label: t('frp.monitorSeriesClients'),
            color: CHART_COLORS.cyan,
          },
          {
            label: t('frp.monitorSeriesProxies'),
            color: CHART_COLORS.purple,
          },
        ]}
        loading={historyQuery.isLoading}
        empty={activeLoad.length < 2}
        height={240}
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart
            data={activeLoad}
            margin={{ top: 6, right: 12, bottom: 0, left: -14 }}
          >
            <CartesianGrid
              vertical={false}
              stroke="rgba(0,0,0,0.07)"
              strokeDasharray="4 4"
            />
            <XAxis
              dataKey="ts"
              tickFormatter={(value: number) =>
                formatTimeLabel(value, spanOf(activeLoad))
              }
              minTickGap={44}
              stroke={CHART_COLORS.grey}
              fontSize={11}
            />
            <YAxis
              allowDecimals={false}
              width={42}
              stroke={CHART_COLORS.grey}
              fontSize={11}
            />
            <Tooltip
              content={
                <MonitorTooltip
                  format={(value) => String(Math.round(value))}
                  span={spanOf(activeLoad)}
                />
              }
            />
            <Line
              type="monotone"
              dataKey="connections"
              name={t('frp.monitorSeriesConns')}
              stroke={CHART_COLORS.accent}
              strokeWidth={2.2}
              dot={false}
              isAnimationActive={false}
            />
            <Line
              type="monotone"
              dataKey="clients"
              name={t('frp.monitorSeriesClients')}
              stroke={CHART_COLORS.cyan}
              strokeWidth={2}
              dot={false}
              isAnimationActive={false}
            />
            <Line
              type="monotone"
              dataKey="proxies"
              name={t('frp.monitorSeriesProxies')}
              stroke={CHART_COLORS.purple}
              strokeWidth={2}
              dot={false}
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      </ChartCard>
    </div>
  );

  /* 明细接口挂掉只影响客户端 / 代理 / 网关三页：提示跟着数据走，不挂在流量页上 */
  const detailErrorNotice = detailError ? (
    <Notice tone="warning" title={t('frp.monitorDetailErrorTitle')}>
      <div>{detailError}</div>
    </Notice>
  ) : null;

  const registerIsAdmin = registerRulesQuery.data?.is_admin ?? false;
  const registerInitialValues = registerSeed
    ? {
        server_id: activeId,
        ...(registerSeed.ruleName ? { name: registerSeed.ruleName } : {}),
        ...(registerSeed.localIp !== undefined
          ? { local_ip: registerSeed.localIp }
          : {}),
        ...(registerSeed.localPort !== undefined
          ? { local_port: registerSeed.localPort }
          : {}),
        ...(registerSeed.remotePort !== undefined
          ? { remote_port: registerSeed.remotePort }
          : {}),
        ...(registerSeed.proxyType ? { type: registerSeed.proxyType } : {}),
        ...(registerSeed.proxyName
          ? { source_proxy: registerSeed.proxyName }
          : {}),
        ...(registerSeed.customDomains && registerSeed.customDomains.length > 0
          ? { custom_domains: registerSeed.customDomains }
          : {}),
        ...(registerSeed.subdomain
          ? { subdomain: registerSeed.subdomain }
          : {}),
        mode: registerSeed.mode,
      }
    : undefined;
  const registerNotice = registerSeed ? (
    <div className="frp-register-notice">
      <Notice tone="info">
        {registerSeed.proxyName ? (
          <>
            <div className="frp-register-proxy-line">
              <code>{registerSeed.proxyName}</code>
              {registerSeed.proxyType ? (
                <span className="frp-pill">
                  {registerSeed.proxyType.toUpperCase()}
                </span>
              ) : null}
              {registerSeed.target ? (
                <span className="frp-detail-sub">{registerSeed.target}</span>
              ) : null}
            </div>
            {registerSeed.ruleId ? (
              <div>{t('frp.switchToTakeoverDesc', { name: registerSeed.proxyName })}</div>
            ) : (
              <div>{t('frp.registerProxyNotice')}</div>
            )}
          </>
        ) : (
          <div>{t('frp.registerGenericNotice')}</div>
        )}
      </Notice>
      {registerSeed.proxyType &&
      !DOMAIN_TAKEOVER_TYPES.includes(registerSeed.proxyType.toLowerCase()) ? (
        <Notice tone="warning">
          {t('frp.registerNonTcp', { type: registerSeed.proxyType.toUpperCase() })}
        </Notice>
      ) : null}
      {registerSeed.takeoverBlocked && registerSeed.takeoverBlockedHint ? (
        <Notice tone="warning">{registerSeed.takeoverBlockedHint}</Notice>
      ) : null}
      {registerSeed.proxyName ? (
        registerSeed.ownerMatched ? (
          <Notice tone="success">
            {t('frp.registerNameMatched', {
              proxy: registerSeed.proxyName,
              owner: registerSeed.owner,
              name: registerSeed.ruleName,
            })}
          </Notice>
        ) : (
          <Notice tone="warning">
            {t('frp.registerNameUnmatched', { proxy: registerSeed.proxyName })}
          </Notice>
        )
      ) : null}
      {registerSeed.target &&
      registerSeed.remotePort === undefined &&
      !['http', 'https'].includes(
        registerSeed.proxyType.toLowerCase(),
      ) ? (
        <Notice tone="warning">
          {t('frp.registerTargetUnknown', { target: registerSeed.target })}
        </Notice>
      ) : null}
    </div>
  ) : null;

  return (
    <section className="frp-block frp-monitor" aria-label={t('frp.monitorTitle')}>
      <header className="frp-monitor-head">
        <div className="frp-monitor-heading">
          <h2 className="frp-monitor-title">
            <IconActivity size={16} aria-hidden="true" />
            {t('frp.monitorTitle')}
            {locked ? null : (
              <span className="frp-meta">
                {t('frp.monitorOnlineNodes', {
                  online: onlineCount,
                  total: servers.length,
                })}
              </span>
            )}
          </h2>
          <p className="frp-monitor-desc">
            {activeId === 'overview'
              ? t('frp.monitorOverviewDesc')
              : t('frp.monitorNodeDesc')}
          </p>
        </div>
        <div className="frp-monitor-controls">
          {locked ? null : (
            <div
              className="frp-monitor-nodes"
              role="tablist"
              aria-label={t('frp.monitorTabLabel')}
            >
              <button
                type="button"
                role="tab"
                aria-selected={activeId === 'overview'}
                className={`frp-monitor-node${activeId === 'overview' ? ' is-active' : ''}`}
                onClick={() => setSelected('overview')}
              >
                {t('frp.monitorOverview')}
              </button>
              {servers.map((server) => {
                const monitor = monitors[server.id];
                const online = Boolean(monitor?.connected);
                return (
                  <button
                    key={server.id}
                    type="button"
                    role="tab"
                    aria-selected={activeId === server.id}
                    className={`frp-monitor-node${
                      activeId === server.id ? ' is-active' : ''
                    }`}
                    onClick={() => setSelected(server.id)}
                    title={`${server.name} · ${
                      online ? t('frp.gatewayConnected') : t('frp.gatewayOffline')
                    }`}
                  >
                    <span
                      className={`frp-dot${online ? ' is-live' : ''}`}
                      aria-hidden="true"
                    />
                    <span className="frp-monitor-node-name">{server.name}</span>
                  </button>
                );
              })}
            </div>
          )}
          <div
            className="frp-monitor-range"
            role="group"
            aria-label={t('frp.monitorRangeLabel')}
          >
            {RANGES.map((value) => (
              <button
                key={value}
                type="button"
                aria-pressed={hours === value}
                className={`frp-monitor-range-btn${hours === value ? ' is-active' : ''}`}
                onClick={() => setHours(value)}
              >
                {rangeLabel(value)}
              </button>
            ))}
          </div>
          <Button
            variant="ghost"
            size="sm"
            icon={<IconRefresh size={13} />}
            loading={historyQuery.isFetching}
            onClick={() => void qc.invalidateQueries({ queryKey: ['frp'] })}
          >
            {t('common.refresh')}
          </Button>
        </div>
      </header>

      <div className="frp-monitor-body">
        {activeId === 'overview' ? (
          <>
            <div className="frp-kpis">
              <Kpi
                label={t('frp.monitorOnlineNodesLabel')}
                value={`${onlineCount} / ${servers.length}`}
                sub={t('frp.monitorNodesCount', { n: servers.length })}
                tone={onlineCount === servers.length ? 'live' : 'warning'}
              />
              <Kpi
                label={t('frp.monitorClients')}
                value={clientTotal}
              />
              <Kpi
                label={t('frp.monitorProxies')}
                value={proxyTotal}
              />
              <Kpi
                label={t('frp.monitorConns')}
                value={connTotal}
              />
              <Kpi
                label={t('frp.monitorRateNow')}
                value={
                  hasLive
                    ? `${formatRate(liveIn)} ↓ / ${formatRate(liveOut)} ↑`
                    : '—'
                }
                sub={t('frp.monitorMergedNote')}
              />
              <Kpi
                label={t('frp.monitorCumulative')}
                value={`${formatBytes(trafficInTotal)} ↓ / ${formatBytes(trafficOutTotal)} ↑`}
              />
            </div>

            <div className="frp-monitor-charts is-overview">
              {trafficChart(merged)}
              <div className="frp-monitor-panel">
                <div className="frp-monitor-panel-head">
                  <h3>{t('frp.monitorProxyTypes')}</h3>
                  <span>{t('frp.monitorProxyTypesHint')}</span>
                </div>
                <DonutChart
                  data={overviewTypeData}
                  height={220}
                  centerLabel={t('frp.monitorProxies')}
                  centerValue={proxyTotal}
                  showLegend={false}
                />
                {typeLegend(overviewTypeData)}
              </div>
            </div>

            <div className="frp-nodes">
              {servers.map((server) => {
                const monitor = monitors[server.id];
                const online = Boolean(monitor?.connected);
                const latest = livePoint(server.id);
                const rateTotal =
                  (latest?.rate_in ?? 0) + (latest?.rate_out ?? 0);
                const share =
                  liveTotal > 0 ? (rateTotal / liveTotal) * 100 : 0;
                const uptime = uptimeSeconds(history, server.id, now);
                return (
                  <button
                    key={server.id}
                    type="button"
                    className="frp-node-card"
                    onClick={() => setSelected(server.id)}
                  >
                    <span className="frp-node-card-head">
                      <span
                        className={`frp-node-card-mark${online ? ' is-on' : ''}`}
                        aria-hidden="true"
                      >
                        <IconServer size={14} />
                      </span>
                      <span className="frp-node-card-name">{server.name}</span>
                      <span
                        className={`frp-tag${online ? ' is-success' : ' is-warning'}`}
                      >
                        <span className="frp-dot" aria-hidden="true" />
                        {online
                          ? t('frp.gatewayConnected')
                          : t('frp.gatewayOffline')}
                      </span>
                    </span>
                    <span className="frp-node-card-stats">
                      <span>
                        <em>{t('frp.monitorClients')}</em>
                        <strong>{online ? monitor?.clients ?? 0 : '—'}</strong>
                      </span>
                      <span>
                        <em>{t('frp.monitorProxies')}</em>
                        <strong>{online ? monitor?.proxies ?? 0 : '—'}</strong>
                      </span>
                      <span>
                        <em>{t('frp.monitorConns')}</em>
                        <strong>
                          {online ? monitor?.connections ?? 0 : '—'}
                        </strong>
                      </span>
                      <span>
                        <em>{t('frp.monitorOnline')}</em>
                        <strong>
                          {uptime > 0 ? formatUptimeShort(uptime) : '—'}
                        </strong>
                      </span>
                    </span>
                    <span className="frp-node-card-rate">
                      <span>
                        {t('frp.monitorRateNow')}{' '}
                        <strong>
                          {online
                            ? `${formatRate(latest?.rate_in ?? 0)} ↓ / ${formatRate(
                                latest?.rate_out ?? 0,
                              )} ↑`
                            : '—'}
                        </strong>
                      </span>
                    </span>
                    <span className="frp-node-card-share">
                      <span className="frp-node-card-share-bar" aria-hidden="true">
                        <span style={{ width: `${Math.min(100, share)}%` }} />
                      </span>
                      <em>{t('frp.monitorShare', { pct: share.toFixed(0) })}</em>
                    </span>
                  </button>
                );
              })}
            </div>

            {merged.length < 2 && !historyQuery.isLoading ? (
              <p className="frp-monitor-hint">
                <IconClock size={13} aria-hidden="true" />
                <span>{t('frp.monitorCollecting')}</span>
              </p>
            ) : null}
          </>
        ) : (
          <>
            <div className="frp-monitor-strip">
              <span
                className={`frp-tag${
                  activeMonitor?.connected ? ' is-success' : ' is-warning'
                }`}
              >
                <span className="frp-dot" aria-hidden="true" />
                {activeMonitor?.connected
                  ? t('frp.gatewayConnected')
                  : t('frp.gatewayOffline')}
              </span>
              <span className="frp-monitor-strip-item">
                <IconGlobe size={13} aria-hidden="true" />
                <code>{activeMonitor?.url || activeServer?.gateway_url || '—'}</code>
              </span>
              <span className="frp-monitor-strip-item">
                <IconClock size={13} aria-hidden="true" />
                {activeOnline?.connected
                  ? t('frp.monitorOnlineFor', {
                      duration: formatUptimeShort(activeUptime),
                    })
                  : t('frp.monitorOffline')}
              </span>
              {activeOnline?.last_seen ? (
                <span
                  className="frp-monitor-strip-item"
                  title={activeSince || undefined}
                >
                  {t('frp.monitorLastSample', {
                    time: formatTimeLabel(
                      activeOnline.last_seen,
                      Math.max(0, now - activeOnline.last_seen),
                    ),
                  })}
                </span>
              ) : null}
            </div>

            {!activeMonitor?.connected ? (
              <Notice
                tone="warning"
                title={t('frp.monitorOfflineTitle')}
              >
                <div>
                  {activeMonitor?.error ||
                    activeOnline?.error ||
                    t('frp.monitorOfflineHint')}
                </div>
              </Notice>
            ) : null}

            <div className="frp-kpis is-four">
              <Kpi
                label={t('frp.monitorClients')}
                value={activeMonitor?.connected ? activeMonitor.clients : '—'}
                tone={activeMonitor?.connected ? undefined : 'warning'}
              />
              <Kpi
                label={t('frp.monitorProxies')}
                value={activeMonitor?.connected ? activeMonitor.proxies : '—'}
                tone={activeMonitor?.connected ? undefined : 'warning'}
              />
              <Kpi
                label={t('frp.monitorConns')}
                value={
                  activeMonitor?.connected ? activeMonitor.connections : '—'
                }
                tone={activeMonitor?.connected ? undefined : 'warning'}
              />
              <Kpi
                label={t('frp.monitorTrafficNow')}
                value={
                  activeMonitor?.connected && activeLatest ? (
                    <span className="frp-kpi-dual">
                      <span>{formatRate(activeLatest.rate_in)} ↓</span>
                      <span>{formatRate(activeLatest.rate_out)} ↑</span>
                    </span>
                  ) : (
                    '—'
                  )
                }
                tone="live"
              />
            </div>

            {/* 页签就是子页面：每项指向一条真实路由，刷新、收藏、前进后退都停在
                同一类数据上；计数取实时读数，切页之前就能看到规模 */}
            <TabBar
              ariaLabel={t('frp.monitorTabAria')}
              active={activeTab}
              onChange={locked ? undefined : setInlineTab}
              items={MONITOR_TABS.map((key) => ({
                key,
                label: t(MONITOR_TAB_META[key].labelKey),
                icon: MONITOR_TAB_META[key].icon,
                hint: t(MONITOR_TAB_META[key].descKey),
                to: locked ? `/frp/servers/${activeId}/monitor/${key}` : undefined,
                count:
                  key === 'clients' || key === 'proxies'
                    ? activeMonitor?.connected
                      ? key === 'clients'
                        ? activeMonitor.clients
                        : activeMonitor.proxies
                      : '—'
                    : undefined,
              }))}
            />
            <p className="frp-monitor-tabdesc">
              <IconInfo size={13} aria-hidden="true" />
              <span>{t(activeTabMeta.descKey)}</span>
            </p>

            {activeTab === 'traffic' ? (
              <>
                <div className="frp-monitor-panel">
                  <div className="frp-monitor-panel-head">
                    <h3>{t('frp.monitorGroupTraffic')}</h3>
                    <span>{t('frp.monitorIntervalHint')}</span>
                  </div>
                  <div className="frp-detail-stats">
                    <DetailStat
                      label={t('frp.monitorIntervalIn')}
                      value={summary ? formatBytes(summary.traffic_in) : '—'}
                      sub={
                        summary
                          ? t('frp.monitorIntervalPeakAvg', {
                              peak: formatRate(summary.peak_in),
                              avg: formatRate(summary.avg_in),
                            })
                          : undefined
                      }
                    />
                    <DetailStat
                      label={t('frp.monitorIntervalOut')}
                      value={summary ? formatBytes(summary.traffic_out) : '—'}
                      sub={
                        summary
                          ? t('frp.monitorIntervalPeakAvg', {
                              peak: formatRate(summary.peak_out),
                              avg: formatRate(summary.avg_out),
                            })
                          : undefined
                      }
                    />
                  </div>
                  <p className="frp-cumulative-note">
                    {t('frp.monitorCumulativeNote', {
                      in: formatBytes(activeMonitor?.traffic_in ?? 0),
                      out: formatBytes(activeMonitor?.traffic_out ?? 0),
                    })}
                  </p>
                </div>

                <div className="frp-monitor-charts is-traffic">
                  {trafficChart(activeTraffic)}
                  {loadChart}
                  <div className="frp-monitor-panel">
                    <div className="frp-monitor-panel-head">
                      <h3>{t('frp.monitorProxyTypes')}</h3>
                      <span>{t('frp.monitorProxyTypesHint')}</span>
                    </div>
                    <DonutChart
                      data={activeTypeData}
                      height={200}
                      centerLabel={
                        onlineProxyCount === null
                          ? t('frp.monitorProxies')
                          : t('frp.monitorOnlineProxies')
                      }
                      centerValue={
                        onlineProxyCount === null
                          ? activeMonitor?.proxies ?? 0
                          : `${onlineProxyCount} / ${proxiesSorted.length}`
                      }
                      showLegend={false}
                    />
                    {typeLegend(activeTypeData)}
                  </div>
                </div>
              </>
            ) : null}

            {activeTab === 'clients' ? (
              <>
                {detailErrorNotice}
                <div className="frp-monitor-panel">
                  <div className="frp-monitor-panel-head">
                    <h3>{t('frp.monitorClientsTitle')}</h3>
                    <span>
                      {detail?.errors?.clients
                        ? t('frp.monitorClientsUnavailable')
                        : t('frp.monitorClientsHint')}
                    </span>
                  </div>
                  {clientsSorted.length === 0 ? (
                    <p className="frp-detail-empty">
                      {detailQuery.isLoading
                        ? t('frp.monitorDetailLoading')
                        : t('frp.monitorClientsEmpty')}
                    </p>
                  ) : (
                    <>
                      <div
                        className={`frp-table-wrap${
                          listOpen('clients') ? ' is-scroll' : ''
                        }`}
                      >
                        <table className="frp-detail-table">
                          <thead>
                            <tr>
                              <th>{t('frp.monitorClientHost')}</th>
                              <th className="is-num">{t('frp.monitorClientProxies')}</th>
                              <th>{t('frp.monitorClientConnected')}</th>
                              <th>{t('frp.monitorProxyStatus')}</th>
                            </tr>
                          </thead>
                          <tbody>
                            {shownClients.map((client) => (
                              <tr key={client.key}>
                                <td className="frp-detail-name">
                                  <span className="frp-detail-name-main">
                                    <code>{client.hostname || client.key}</code>
                                  </span>
                                  <span className="frp-detail-sub">
                                    {client.client_ip || '—'} · v
                                    {client.version || '—'}
                                  </span>
                                </td>
                                <td className="is-num mono">{client.proxy_count}</td>
                                <td className="mono">
                                  {client.last_connected_at
                                    ? new Date(
                                        client.last_connected_at * 1000,
                                      ).toLocaleString()
                                    : '—'}
                                </td>
                                <td>
                                  <span
                                    className={`frp-tag${
                                      client.online ? ' is-success' : ' is-warning'
                                    }`}
                                  >
                                    <span className="frp-dot" aria-hidden="true" />
                                    {client.online
                                      ? t('frp.monitorStatusOnline')
                                      : t('frp.monitorStatusOffline')}
                                  </span>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                      {clientsSorted.length > CLIENT_PREVIEW ? (
                        <button
                          type="button"
                          className="frp-list-toggle"
                          aria-expanded={listOpen('clients')}
                          onClick={() => toggleList('clients')}
                        >
                          {listOpen('clients') ? (
                            <IconChevronUp size={13} aria-hidden="true" />
                          ) : (
                            <IconChevronDown size={13} aria-hidden="true" />
                          )}
                          {listOpen('clients')
                            ? t('frp.monitorListCollapse')
                            : t('frp.monitorListExpand', {
                                n: clientsSorted.length,
                              })}
                        </button>
                      ) : null}
                    </>
                  )}
                </div>
              </>
            ) : null}

            {activeTab === 'health' ? (
              <>
                <div className="frp-monitor-panel">
                  <div className="frp-monitor-panel-head">
                    <h3>{t('frp.monitorAvailabilityTitle')}</h3>
                    <span>
                      {t('frp.monitorAvailabilityHint')}
                      {history?.interval
                        ? ` · ${t('frp.monitorSampleInterval', {
                            interval: history.interval,
                          })}`
                        : ''}
                    </span>
                  </div>
                  <div
                    className="frp-detail-stats"
                    role="group"
                    aria-label={t('frp.monitorGroupAvailability')}
                  >
                    <DetailStat
                      label={t('frp.monitorAvailability')}
                      value={
                        availability === null || availability === undefined
                          ? '—'
                          : `${availability}%`
                      }
                      tone={availabilityTone}
                    />
                    <DetailStat
                      label={t('frp.monitorOutages')}
                      value={summary ? summary.outages : '—'}
                      sub={
                        summary
                          ? t('frp.monitorBlips', { n: summary.blips })
                          : undefined
                      }
                      tone={
                        summary && summary.outages > 0 ? 'danger' : undefined
                      }
                    />
                    <DetailStat
                      label={t('frp.monitorOfflineTime')}
                      value={
                        summary && summary.offline_seconds > 0
                          ? formatUptimeShort(summary.offline_seconds)
                          : '—'
                      }
                    />
                    <DetailStat
                      label={t('frp.monitorLastOffline')}
                      value={
                        summary?.last_offline_at
                          ? new Date(
                              summary.last_offline_at * 1000,
                            ).toLocaleString()
                          : t('frp.monitorNever')
                      }
                    />
                    <DetailStat
                      label={t('frp.monitorSampleHealth')}
                      value={
                        summary
                          ? t('frp.monitorSamplePoints', {
                              samples: summary.samples,
                              expected: summary.expected,
                            })
                          : '—'
                      }
                      sub={
                        summary
                          ? summary.missing > 0
                            ? t('frp.monitorSampleMissing', {
                                n: summary.missing,
                                age: formatUptimeShort(
                                  Math.max(summary.sample_age, 1),
                                ),
                              })
                            : t('frp.monitorSampleOk', {
                                age: formatUptimeShort(
                                  Math.max(summary.sample_age, 1),
                                ),
                              })
                          : undefined
                      }
                      tone={staleSample ? 'warning' : undefined}
                    />
                  </div>
                </div>
                {detailErrorNotice}
                <div className="frp-monitor-insights">
                  <div className="frp-monitor-panel">
                    <div className="frp-monitor-panel-head">
                      <h3>{t('frp.monitorGatewayProcessTitle')}</h3>
                      <span>{t('frp.monitorGatewayProcessHint')}</span>
                    </div>
                    {certRenewDue ? (
                      <div className="frp-cert-renew">
                        <Notice
                          tone={certExpired ? 'danger' : 'warning'}
                          title={
                            certExpired
                              ? t('frp.monitorCertRenewExpiredTitle')
                              : t('frp.monitorCertRenewTitle')
                          }
                          action={
                            <Link
                              className="btn btn-secondary btn-sm"
                              to="/frp/servers"
                            >
                              {t('frp.monitorCertRenewAction')}
                            </Link>
                          }
                        >
                          <div>{t('frp.monitorCertRenewBody')}</div>
                        </Notice>
                      </div>
                    ) : null}
                    <div className="frp-detail-groups">
                      <div
                        className="frp-detail-group"
                        role="group"
                        aria-label={t('frp.monitorGatewayGroup')}
                      >
                        <div className="frp-detail-group-head">
                          <h4>{t('frp.monitorGatewayGroup')}</h4>
                          <span>{t('frp.monitorGatewayHint')}</span>
                        </div>
                        <div className="frp-detail-stats">
                          <DetailStat
                            label={t('frp.monitorGatewayLatency')}
                            value={
                              gatewayHealth.latency_ms !== undefined
                                ? `${gatewayHealth.latency_ms} ms`
                                : '—'
                            }
                          />
                          <DetailStat
                            label={t('frp.monitorGatewayCert')}
                            value={
                              certDays === undefined
                                ? t('frp.monitorGatewayCertUnknown')
                                : certExpired
                                  ? t('frp.monitorGatewayCertExpired')
                                  : t('frp.monitorGatewayCertDays', {
                                      n: certDays,
                                    })
                            }
                            sub={gatewayHealth.subject || undefined}
                            hint={t('frp.monitorCertRenewHint')}
                            tone={
                              certExpired
                                ? 'danger'
                                : certRenewDue
                                  ? 'warning'
                                  : undefined
                            }
                          />
                          <DetailStat
                            label={t('frp.monitorGatewayMetrics')}
                            value={
                              gatewayHealth.metrics_enabled
                                ? t('frp.monitorGatewayMetricsOn')
                                : t('frp.monitorGatewayMetricsOff')
                            }
                            tone={
                              gatewayHealth.metrics_enabled
                                ? undefined
                                : 'muted'
                            }
                          />
                          <DetailStat
                            label={t('frp.monitorGatewayVersion')}
                            value={
                              detail?.version || activeMonitor?.version
                                ? `v${detail?.version || activeMonitor?.version}`
                                : '—'
                            }
                          />
                        </div>
                      </div>

                      <div
                        className="frp-detail-group"
                        role="group"
                        aria-label={t('frp.monitorProcessGroup')}
                      >
                        <div className="frp-detail-group-head">
                          <h4>{t('frp.monitorProcessGroup')}</h4>
                          <span>{t('frp.monitorProcessHint')}</span>
                        </div>
                        {detail?.errors?.metrics ? (
                          <p className="frp-detail-empty">
                            {detail.errors.metrics}
                          </p>
                        ) : metrics.mem_bytes === undefined &&
                          metrics.goroutines === undefined ? (
                          <p className="frp-detail-empty">
                            {t('frp.monitorProcessEmpty')}
                          </p>
                        ) : (
                          <div className="frp-detail-stats">
                            <DetailStat
                              label={t('frp.monitorProcessCpu')}
                              value={`${metrics.cpu_percent ?? 0}%`}
                              sub={
                                metrics.sampled_at
                                  ? t('frp.monitorProcessSampled', {
                                      age: formatUptimeShort(
                                        Math.max(now - metrics.sampled_at, 1),
                                      ),
                                    })
                                  : undefined
                              }
                            />
                            <DetailStat
                              label={t('frp.monitorProcessMem')}
                              value={
                                metrics.mem_bytes !== undefined
                                  ? formatBytes(metrics.mem_bytes)
                                  : '—'
                              }
                            />
                            <DetailStat
                              label={t('frp.monitorProcessGoroutines')}
                              value={
                                metrics.goroutines !== undefined
                                  ? String(metrics.goroutines)
                                  : '—'
                              }
                            />
                            <DetailStat
                              label={t('frp.monitorProcessFds')}
                              value={
                                metrics.open_fds !== undefined
                                  ? metrics.max_fds
                                    ? `${metrics.open_fds} / ${metrics.max_fds}`
                                    : String(metrics.open_fds)
                                  : '—'
                              }
                            />
                          </div>
                        )}
                      </div>
                    </div>
                  </div>

                  <div className="frp-monitor-panel">
                    <div className="frp-monitor-panel-head">
                      <h3>{t('frp.monitorConfigTitle')}</h3>
                      <span>{t('frp.monitorConfigHint')}</span>
                    </div>
                    {configEntries.length === 0 ? (
                      <p className="frp-detail-empty">
                        {t('frp.monitorConfigEmpty')}
                      </p>
                    ) : (
                      <div className="frp-config-list">
                        {configEntries.map((key) => {
                          const value = detail?.config?.[key];
                          return (
                            <span className="frp-config-item" key={key}>
                              <em>{t(`frp.configField.${key}`)}</em>
                              <strong className="mono">
                                {typeof value === 'boolean'
                                  ? value
                                    ? t('common.yes')
                                    : t('common.no')
                                  : String(value)}
                              </strong>
                            </span>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </div>
              </>
            ) : null}


            {activeTab === 'proxies' ? (
              <>
                {detailErrorNotice}
                {driftMissing.length > 0 ? (
                  <Notice tone="warning" title={t('frp.monitorDriftTitle')}>
                    <div>
                      {t('frp.monitorDriftBody', {
                        missing: driftMissing.length,
                        expected: drift?.expected ?? 0,
                      })}
                    </div>
                    <div className="frp-drift-list">
                      {driftMissing.slice(0, 4).map((item) => (
                        <span className="frp-drift-item" key={item.rule_id}>
                          <code>{item.proxy || item.rule_name}</code>
                          <em>
                            {item.phase === 'missing'
                              ? t('frp.monitorDriftAbsent')
                              : t('frp.monitorDriftPhase', { phase: item.phase })}
                          </em>
                        </span>
                      ))}
                      {driftMissing.length > 4 ? (
                        <span className="frp-drift-more">
                          {t('frp.monitorDriftMore', { n: driftMissing.length - 4 })}
                        </span>
                      ) : null}
                    </div>
                  </Notice>
                ) : drift && drift.expected > 0 ? (
                  <p className="frp-monitor-hint">
                    <IconInfo size={13} aria-hidden="true" />
                    <span>{t('frp.monitorDriftOk', { n: drift.expected })}</span>
                  </p>
                ) : null}

                <div className="frp-monitor-panel">
                  <div className="frp-monitor-panel-head is-actions">
                    <h3>{t('frp.monitorProxiesTitle')}</h3>
                    <div className="frp-monitor-panel-side">
                      <span>{t('frp.monitorProxiesHint')}</span>
                      {canManageRules && activeId !== 'overview' ? (
                        <div className="frp-register-actions">
                          {!canOpenRegister && registerBlockedReason ? (
                            <span
                              className="frp-register-blocked"
                              role="status"
                            >
                              {registerBlockedReason}
                            </span>
                          ) : driftUnknown.size > 0 ? (
                            <span className="frp-register-count">
                              {t('frp.monitorProxyUnknownCount', {
                                n: driftUnknown.size,
                              })}
                            </span>
                          ) : null}
                          <Button
                            variant="primary"
                            size="sm"
                            icon={<IconPlus size={13} />}
                            disabled={!canOpenRegister}
                            onClick={() => openRegister()}
                          >
                            {t('frp.monitorRegisterAction')}
                          </Button>
                        </div>
                      ) : null}
                    </div>
                  </div>

                  {spikes.length > 0 ? (
                    <div className="frp-spike-list">
                      {spikes.map((item) => (
                        <span
                          className="frp-spike"
                          key={`${item.proxy}:${item.direction}`}
                        >
                          <IconAlert size={12} aria-hidden="true" />
                          <code>{item.proxy}</code>
                          <strong>
                            {item.direction === 'in'
                              ? t('frp.monitorSpikeIn')
                              : t('frp.monitorSpikeOut')}{' '}
                            {/* 倍数封顶：17024× 这种放大后的数字不该出现在界面上 */}
                            {item.ratio_overflow ? '≥100×' : `${item.ratio}×`}
                          </strong>
                          <em>
                            {t('frp.monitorSpikeDetail', {
                              rate: formatRate(item.rate),
                              baseline: formatRate(item.baseline),
                            })}
                          </em>
                        </span>
                      ))}
                    </div>
                  ) : null}

                  {proxiesSorted.length === 0 ? (
                    <p className="frp-detail-empty">
                      {detailQuery.isLoading
                        ? t('frp.monitorDetailLoading')
                        : t('frp.monitorProxiesEmpty')}
                    </p>
                  ) : (
                    <>
                      <div
                        className={`frp-table-wrap${
                          listOpen('proxies') ? ' is-scroll' : ''
                        }`}
                      >
                        <table className="frp-detail-table is-proxies">
                          <colgroup>
                            <col />
                            <col className="col-type" />
                            <col className="col-port" />
                            <col className="col-port" />
                            <col className="col-status" />
                            <col className="col-conns" />
                            <col className="col-today" />
                          </colgroup>
                          <thead>
                            <tr>
                              <th>{t('frp.monitorProxyName')}</th>
                              <th>{t('frp.monitorProxyType')}</th>
                              <th className="is-num">
                                {t('frp.monitorProxyLocalPort')}
                              </th>
                              <th className="is-num">
                                {t('frp.monitorProxyRemotePort')}
                              </th>
                              <th>{t('frp.monitorProxyStatus')}</th>
                              <th className="is-num">{t('frp.monitorProxyConns')}</th>
                              <th className="is-num">{t('frp.monitorProxyToday')}</th>
                            </tr>
                          </thead>
                          <tbody>
                            {shownProxies.map((proxy) => {
                              const reg = drift?.registered?.[proxy.name];
                              const isUnknown = driftUnknown.has(proxy.name);
                              const regRule = reg
                                ? registerRuleById.get(reg.rule_id)
                                : undefined;
                              /* 本地端口只有面板规则里才有；远程端口优先取
                                 frps 实际目标里的端口，其次才是规则记录值 */
                              const localPort = regRule?.local_port || null;
                              const remotePort =
                                parseProxyPort(proxy.target) ??
                                (regRule?.remote_port || null);
                              return (
                              <tr
                                key={proxy.name}
                                className={isUnknown ? 'is-unregistered' : undefined}
                              >
                                <td className="frp-detail-name">
                                  <span className="frp-detail-name-main">
                                    <code>{proxy.name}</code>
                                    {isUnknown ? (
                                      <span className="frp-tag is-muted">
                                        {t('frp.monitorProxyUnknown')}
                                      </span>
                                    ) : reg?.mode === 'record' ? (
                                      <span
                                        className="frp-tag is-record"
                                        title={t(
                                          'frp.monitorProxyRegisteredTitle',
                                        )}
                                      >
                                        {t('frp.monitorProxyRegistered')}
                                      </span>
                                    ) : reg?.mode === 'takeover' ? (
                                      <span
                                        className="frp-tag is-success"
                                        title={t('frp.monitorProxyPanelRuleTitle')}
                                      >
                                        {t('frp.monitorProxyPanelRule')}
                                      </span>
                                    ) : null}
                                    {isUnknown &&
                                    canManageRules &&
                                    activeId !== 'overview' &&
                                    canOpenRegister ? (
                                      <button
                                        type="button"
                                        className="frp-register-inline"
                                        title={t('frp.monitorRegisterProxyAria', {
                                          name: proxy.name,
                                        })}
                                        aria-label={t(
                                          'frp.monitorRegisterProxyAria',
                                          { name: proxy.name },
                                        )}
                                        onClick={() => openRegister(proxy)}
                                      >
                                        <IconPlus
                                          size={11}
                                          aria-hidden="true"
                                        />
                                        {t('frp.monitorRegisterInline')}
                                      </button>
                                    ) : null}
                                    {reg?.mode === 'record' &&
                                    regRule &&
                                    canManageRules &&
                                    activeId !== 'overview' &&
                                    canOpenRegister ? (
                                      <button
                                        type="button"
                                        className="frp-register-inline"
                                        title={t('frp.switchToTakeoverAria', {
                                          name: proxy.name,
                                        })}
                                        aria-label={t(
                                          'frp.switchToTakeoverAria',
                                          { name: proxy.name },
                                        )}
                                        onClick={() =>
                                          openUpgrade(proxy, regRule)
                                        }
                                      >
                                        {t('frp.switchToTakeover')}
                                      </button>
                                    ) : null}
                                  </span>
                                  {proxy.target ? (
                                    <span className="frp-detail-sub">
                                      {proxy.target}
                                    </span>
                                  ) : null}
                                </td>
                                <td>
                                  <span className="frp-pill">
                                    {proxy.type.toUpperCase()}
                                  </span>
                                </td>
                                <td className="is-num mono">
                                  {localPort ?? '—'}
                                </td>
                                <td className="is-num mono">
                                  {remotePort ?? '—'}
                                </td>
                                <td>
                                  <span
                                    className={`frp-tag${
                                      proxy.online ? ' is-success' : ' is-warning'
                                    }`}
                                  >
                                    <span className="frp-dot" aria-hidden="true" />
                                    {proxy.online
                                      ? t('frp.monitorStatusOnline')
                                      : proxy.phase === 'waiting'
                                        ? t('frp.monitorStatusWaiting')
                                        : proxy.phase || t('frp.monitorStatusOffline')}
                                  </span>
                                </td>
                                <td className="is-num mono">{proxy.cur_conns}</td>
                                <td className="is-num mono frp-traffic-cell">
                                  <span>{formatBytes(proxy.traffic_in)} ↓</span>
                                  <span>{formatBytes(proxy.traffic_out)} ↑</span>
                                </td>
                              </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                      {proxiesSorted.length > PROXY_PREVIEW ? (
                        <button
                          type="button"
                          className="frp-list-toggle"
                          aria-expanded={listOpen('proxies')}
                          onClick={() => toggleList('proxies')}
                        >
                          {listOpen('proxies') ? (
                            <IconChevronUp size={13} aria-hidden="true" />
                          ) : (
                            <IconChevronDown size={13} aria-hidden="true" />
                          )}
                          {listOpen('proxies')
                            ? t('frp.monitorListCollapse')
                            : t('frp.monitorListExpand', {
                                n: proxiesSorted.length,
                              })}
                        </button>
                      ) : null}
                    </>
                  )}
                </div>
              </>
            ) : null}

            {activeTab === 'traffic' &&
            activePoints.length < 2 &&
            !historyQuery.isLoading ? (
              <p className="frp-monitor-hint">
                <IconClock size={13} aria-hidden="true" />
                <span>{t('frp.monitorCollecting')}</span>
              </p>
            ) : null}
          </>
        )}
      </div>
      <FrpRuleDialog
        open={registerSeed !== null}
        initialValues={registerInitialValues}
        initialMode={registerSeed?.mode}
        excludeRuleId={registerSeed?.ruleId}
        servers={registerServerList}
        initialServerId={activeId}
        policy={registerPolicyQuery.data}
        title={
          registerSeed?.ruleId
            ? t('frp.switchToTakeover')
            : t('frp.registerDialogTitle')
        }
        description={
          registerSeed?.ruleId
            ? t('frp.switchToTakeoverDesc', { name: registerSeed.proxyName })
            : registerSeed?.proxyName
              ? t('frp.registerDialogDesc', { name: registerSeed.proxyName })
              : t('frp.registerDialogDescGeneric')
        }
        submitLabel={
          registerSeed?.ruleId
            ? t('frp.switchToTakeover')
            : t('frp.registerSubmit')
        }
        successTitle={
          registerSeed?.ruleId
            ? t('frp.modeTakenOverSuccess')
            : t('frp.registerSuccess')
        }
        successDetail={
          registerSeed?.ruleId
            ? t('frp.editSuccessDetail')
            : t('frp.registerSuccessDetail')
        }
        notice={registerNotice}
        allowOwner={registerIsAdmin && !registerSeed?.ruleId}
        initialOwner={registerSeed?.owner ?? ''}
        allowRecordOnly={!registerSeed?.ruleId}
        lockServer
        takeoverDisabled={Boolean(registerSeed?.takeoverBlocked)}
        takeoverDisabledHint={registerSeed?.takeoverBlockedHint || undefined}
        onClose={() => setRegisterSeed(null)}
        onSave={async (payload) => {
          if (registerSeed?.ruleId) {
            await frpApi.rules.update(registerSeed.ruleId, {
              name: payload.name,
              mode: payload.mode,
              type: payload.type,
              source_proxy: payload.source_proxy,
              local_ip: payload.local_ip,
              local_port: payload.local_port ?? null,
              remote_port: payload.remote_port ?? null,
              custom_domains: payload.custom_domains ?? [],
              subdomain: payload.subdomain ?? null,
              server_id: payload.server_id || activeId,
            });
          } else {
            await frpApi.rules.create(payload);
          }
          void qc.invalidateQueries({ queryKey: ['frp'] });
        }}
      />
    </section>
  );
}
