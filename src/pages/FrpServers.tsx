/* ==========================================================================
   pvecenter — 内网穿透 / frps 服务端子页面

   这里管的是基础设施：可添加多台 frps，每台独立配置地址 / 端口 / token /
   对外访问地址。规则在「frpc 客户端」子页面创建时选择其中一台（server_id）。
   运行时每台服务端各起一个 frpc 进程（见后端 frp._server_paths），所以列表
   里逐台显示运行状态、规则数，并可单独启停。
   ========================================================================== */

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { Link } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { frpApi, type FrpServerInput } from '../api/endpoints';
import { errorMessage } from '../api/client';
import type { FrpGatewayAutoEnrollment, FrpServer } from '../api/types';
import { PageShell } from '../components/Layout';
import { FrpModuleNav, FRP_CLIENT_PATH } from '../components/FrpModuleNav';
import { Button, IconButton } from '../components/ui/Button';
import { Input, Switch } from '../components/ui/Input';
import { Modal } from '../components/ui/Modal';
import { SearchMultiSelect } from '../components/ui/SearchMultiSelect';
import { useConfirm } from '../components/ui/ConfirmDialog';
import { Notice } from '../components/ui/EmptyState';
import { useAuth } from '../hooks/useAuth';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useToast } from '../hooks/useToast';
import { useT } from '../i18n';
import { formatBytes, formatDate, formatDateTime, formatUptimeShort } from '../utils/format';
import {
  IconActivity,
  IconCheck,
  IconChevronRight,
  IconClock,
  IconCopy,
  IconDownload,
  IconEdit,
  IconFrp,
  IconInfo,
  IconPlus,
  IconPlay,
  IconRefresh,
  IconServer,
  IconShieldCheck,
  IconStop,
  IconTerminal,
  IconTrash,
  IconUsers,
} from '../components/Icons';
import { copyText } from '../utils/clipboard';
import { isValidDomain } from '../utils/frpDomain';
import '../styles/frp.css';

type ServerDraft = {
  name: string;
  server_addr: string;
  server_port: number;
  public_addr: string;
  subdomain_host: string;
  vhost_http_port: string;
  vhost_https_port: string;
  token: string;
  token_clear: boolean;
  open_to_all: boolean;
  allowed_users: string[];
  allowed_tenants: string[];
};

/** 节点开放范围：全部用户 / 指定用户 / 指定租户（数据上用户与租户是并集） */
type AccessMode = 'all' | 'users' | 'tenants';

const EMPTY_DRAFT: ServerDraft = {
  name: '',
  server_addr: '',
  server_port: 7000,
  public_addr: '',
  subdomain_host: '',
  vhost_http_port: '',
  vhost_https_port: '',
  token: '',
  token_clear: false,
  open_to_all: true,
  allowed_users: [],
  allowed_tenants: [],
};

/** 地址类字段只收主机名（域名 / IPv4 / IPv6），不收 URL 与端口。 */
const HOST_LIKE = /^[A-Za-z0-9._:[\]-]+$/;
function isHostLike(value: string): boolean {
  const text = value.trim();
  return text.length > 0 && HOST_LIKE.test(text) && !text.includes('//');
}

/** 与网关脚本 cert_healthy 一致：剩余不足 30 天，重跑网关命令就会自动重签 */
const CERT_RENEW_DAYS = 30;

/** 网关实时读数的一格：标签在上、数值在下，比值先读到数 */
function LiveMetric({
  label,
  value,
  tone,
  mono,
}: {
  label: string;
  value: ReactNode;
  tone?: 'in' | 'out';
  mono?: boolean;
}) {
  return (
    <div className={`frp-band-cell${tone ? ` is-${tone}` : ''}`}>
      <span className="frp-band-label">{label}</span>
      <span className={`frp-band-value${mono ? ' is-mono' : ''}`}>{value}</span>
    </div>
  );
}

export function FrpServers() {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const { hasPermission, user } = useAuth();
  const canManage = hasPermission('settings.manage');
  const me = user?.username ?? '';
  const meTenant = user?.tenant_id ?? 'default';
  const refresh = useRefreshInterval();
  const [editing, setEditing] = useState<FrpServer | null>(null);
  const [creating, setCreating] = useState(false);
  const [busyId, setBusyId] = useState('');
  const [gatewayBusyId, setGatewayBusyId] = useState('');
  const [confirmEl, confirm] = useConfirm();

  const serversQuery = useQuery({
    queryKey: ['frp', 'servers'],
    queryFn: frpApi.servers.list,
    refetchInterval: refresh,
  });
  /* 网关概览：只有管理员看得到，也只有接入过网关的服务端会出现条目。
     后端缓存 10 秒，这里跟服务端列表用同一个刷新间隔即可。 */
  const monitorsQuery = useQuery({
    queryKey: ['frp', 'gateway-monitors'],
    queryFn: frpApi.gateway.monitors,
    refetchInterval: refresh,
    enabled: canManage,
  });
  const monitors = monitorsQuery.data?.monitors ?? {};
  const servers = serversQuery.data?.servers ?? [];
  const users = serversQuery.data?.users ?? [];
  const tenants = serversQuery.data?.tenants ?? [];
  const tenantName = (id: string) =>
    tenants.find((tenant) => tenant.id === id)?.name ?? id;
  const available = serversQuery.data?.available ?? false;
  const runningCount = servers.filter((server) => server.running).length;

  async function toggle(server: FrpServer) {
    setBusyId(server.id);
    try {
      if (server.running) {
        await frpApi.servers.stop(server.id);
        toast.success(t('frp.serverStopped'), t('frp.stoppedDetail'));
      } else {
        await frpApi.servers.start(server.id);
        toast.success(t('frp.serverStarted'));
      }
      void qc.invalidateQueries({ queryKey: ['frp'] });
    } catch (err) {
      toast.error(t('common.opFailed'), errorMessage(err));
    } finally {
      setBusyId('');
    }
  }

  async function remove(server: FrpServer) {
    const ok = await confirm({
      title: t('frp.confirmDeleteServerTitle'),
      message: t('frp.confirmDeleteServerBody', { name: server.name }),
      confirmText: t('common.delete'),
      danger: true,
    });
    if (!ok) return;
    setBusyId(server.id);
    try {
      await frpApi.servers.remove(server.id);
      toast.success(t('frp.serverDeleted'));
      void qc.invalidateQueries({ queryKey: ['frp'] });
    } catch (err) {
      toast.error(t('frp.deleteFailed'), errorMessage(err));
    } finally {
      setBusyId('');
    }
  }

  /* 「安装监控网关」：面板为这一台 frps 签一张 15 分钟登记码，脚本装完网关后
     自动回调登记。命令里不含任何口令 —— 脚本在 frps 主机上直接读 frps.toml。 */
  async function copyGatewayCommand(server: FrpServer) {
    if (gatewayBusyId) return;
    setGatewayBusyId(server.id);
    try {
      const info = await frpApi.gateway.enroll(server.id);
      if (await copyText(info.command)) {
        toast.success(t('frp.gatewayCopied'), t('frp.gatewayCopiedHint'));
      } else {
        toast.error(t('common.copyFailed'), t('common.clipboardDenied'));
      }
    } catch (err) {
      toast.error(t('frp.gatewayCopyFailed'), errorMessage(err));
    } finally {
      setGatewayBusyId('');
    }
  }

  return (
    <PageShell
      title={
        <>
          <IconFrp size={20} />
          {t('frp.title')}
        </>
      }
      subtitle={t('frp.subtitle')}
      className="frp-page"
      actions={
        canManage ? (
          <Button
            variant="primary"
            icon={<IconPlus size={15} />}
            disabled={serversQuery.isLoading}
            onClick={() => setCreating(true)}
          >
            {t('frp.newServer')}
          </Button>
        ) : undefined
      }
    >
      <FrpModuleNav active="servers" />

      <section className="frp-block">
        {servers.length === 0 ? (
          <div className={`frp-onboard${canManage ? '' : ' is-single'}`}>
            <div className="frp-onboard-intro">
              <span className="frp-onboard-icon" aria-hidden="true">
                <IconServer size={22} />
              </span>
              <h2 className="frp-onboard-title">{t('frp.noServersTitle')}</h2>
              <p className="frp-onboard-desc">
                {canManage ? t('frp.noServersAdmin') : t('frp.noServersUser')}
              </p>
              {canManage ? (
                <Button
                  variant="primary"
                  icon={<IconPlus size={15} />}
                  onClick={() => setCreating(true)}
                >
                  {t('frp.newServer')}
                </Button>
              ) : null}
            </div>
            {canManage ? (
              <ol className="frp-steps">
                <li className="frp-step">
                  <span className="frp-step-no" aria-hidden="true">
                    1
                  </span>
                  <div className="frp-step-body">
                    <strong>{t('frp.fieldServerAddr')}</strong>
                    <p>{t('frp.serverAddrHint')}</p>
                  </div>
                </li>
                <li className="frp-step">
                  <span className="frp-step-no" aria-hidden="true">
                    2
                  </span>
                  <div className="frp-step-body">
                    <strong>{t('frp.fieldPublicAddr')}</strong>
                    <p>{t('frp.publicAddrHint')}</p>
                  </div>
                </li>
                <li className="frp-step">
                  <span className="frp-step-no" aria-hidden="true">
                    3
                  </span>
                  <div className="frp-step-body">
                    <strong>{t('frp.fieldToken')}</strong>
                    <p>{t('frp.tokenHintUnset')}</p>
                  </div>
                </li>
              </ol>
            ) : null}
          </div>
        ) : (
          <>
            <div className="frp-board-head">
              <div className="frp-board-heading">
                <h2 className="frp-board-title">
                  {t('frp.serverTitle')}
                  <span className="frp-meta">
                    {t('frp.serverMeta', {
                      n: servers.length,
                      running: runningCount,
                    })}
                  </span>
                </h2>
                <p className="frp-board-desc">
                  {canManage
                    ? t('frp.serverListDescAdmin')
                    : t('frp.serverListDescUser')}
                </p>
              </div>
              {canManage ? (
                <div className="frp-board-actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={<IconRefresh size={14} />}
                    loading={serversQuery.isFetching}
                    onClick={() => void serversQuery.refetch()}
                  >
                    {t('common.refresh')}
                  </Button>
                </div>
              ) : null}
            </div>

            <div className="frp-serverlist" role="list">
              {servers.map((server) => {
                const allowedUsers = server.allowed_users ?? [];
                const allowedTenants = server.allowed_tenants ?? [];
                const accessNames = [
                  ...allowedUsers,
                  ...allowedTenants.map(tenantName),
                ];
                const usedPorts = server.used_ports ?? [];
                /* 端口占用显示「已占 / 区间容量」：区间全平台一份，容量就是
                    区间宽度；写成主数值的台数只会让每台看着都装了 10001 个端口 */
                const portCapacity =
                  server.port_min && server.port_max
                    ? server.port_max - server.port_min + 1
                    : 0;
                const portRange =
                  server.port_min && server.port_max
                    ? `${server.port_min}–${server.port_max}`
                    : '';
                /* 最近一次错误只在一行里显示，超长交给 CSS 省略号：卡片不该被
                   一段报错撑成两行高 */
                const lastError = server.last_error ?? '';
                const monitor = monitors[server.id];
                /* 接过网关的服务端才有运行监控：节点名与「查看监控」都指到
                   同一页，路由是真实地址，可收藏、可直链 */
                const monitorPath = `/frp/servers/${server.id}/monitor`;
                const monitorLinkable = canManage && server.gateway_set;
                /* 添加日期：旧数据（created_at=0）显示占位，不拿网关登记时间
                   之类的近似值冒充创建时间 */
                const addedAt = server.created_at
                  ? formatDate(server.created_at)
                  : '—';
                const addedFull = server.created_at
                  ? formatDateTime(server.created_at)
                  : undefined;
                /* 网关证书：后端按登记时存下的那份算剩余天数，连不上时也有值，
                    所以节点行里能直接提示「该续期了」，不用点进监控页 */
                const certDays = monitor?.cert?.days;
                const certExpired = certDays !== undefined && certDays < 0;
                const certDue =
                  certDays !== undefined && certDays <= CERT_RENEW_DAYS;
                const ident = (
                  <>
                    <span
                      className={`frp-server-mark${server.running ? ' is-on' : ''}`}
                      aria-hidden="true"
                    >
                      <IconServer size={16} />
                    </span>
                    <div className="frp-server-main">
                      <div className="frp-server-title">
                        <span className="frp-server-name">{server.name}</span>
                        {monitorLinkable ? (
                          <IconChevronRight
                            size={12}
                            className="frp-server-name-go"
                            aria-hidden="true"
                          />
                        ) : null}
                        <span
                          className={`frp-tag${
                            server.running ? ' is-success' : ' is-muted'
                          }`}
                          role="status"
                          aria-live="polite"
                        >
                          <span className="frp-dot" aria-hidden="true" />
                          {server.running ? t('frp.running') : t('frp.stoppedState')}
                        </span>
                        {canManage && server.open_to_all === false ? (
                          <span
                            className="frp-tag is-warning"
                            title={accessNames.join('、')}
                          >
                            <IconUsers size={12} aria-hidden="true" />
                            {allowedTenants.length > 0
                              ? t('frp.accessTenantBadge', {
                                  n: allowedTenants.length,
                                })
                              : t('frp.accessSomeBadge', {
                                  n: allowedUsers.length,
                                })}
                          </span>
                        ) : null}
                        <code className="frp-server-addr">
                          {server.server_addr}:{server.server_port}
                        </code>
                        {certDue ? (
                          <span
                            className={`frp-cert-tag${certExpired ? ' is-danger' : ''}`}
                            title={
                              certExpired
                                ? t('frp.certTagExpiredHint')
                                : t('frp.certTagDueHint', { n: certDays ?? 0 })
                            }
                          >
                            <IconClock size={11} aria-hidden="true" />
                            {certExpired
                              ? t('frp.certTagExpired')
                              : t('frp.certTagDue', { n: certDays ?? 0 })}
                          </span>
                        ) : null}
                      </div>
                    </div>
                  </>
                );
                return (
                  <div className="frp-server" role="listitem" key={server.id}>
                    <div className="frp-server-head">
                      {monitorLinkable ? (
                        <Link
                          className="frp-server-ident frp-server-ident-link"
                          to={monitorPath}
                          title={t('frp.monitorOpenFor', { name: server.name })}
                        >
                          {ident}
                        </Link>
                      ) : (
                        <div className="frp-server-ident">{ident}</div>
                      )}
                      {canManage ? (
                        <div className="frp-server-actions">
                          {monitorLinkable ? (
                            <Link className="btn btn-ghost btn-sm" to={monitorPath}>
                              <span className="btn-icon">
                                <IconActivity size={13} aria-hidden="true" />
                              </span>
                              <span className="btn-label">{t('frp.monitorOpen')}</span>
                            </Link>
                          ) : null}
                          <Button
                            variant={server.running ? 'ghost' : 'secondary'}
                            size="sm"
                            icon={
                              server.running ? (
                                <IconStop size={13} />
                              ) : (
                                <IconPlay size={13} />
                              )
                            }
                            loading={busyId === server.id}
                            disabled={!available || Boolean(busyId && busyId !== server.id)}
                            onClick={() => void toggle(server)}
                          >
                            {server.running ? t('frp.stopServer') : t('frp.startServer')}
                          </Button>
                          <IconButton
                            label={t('frp.editServer', { name: server.name })}
                            disabled={Boolean(busyId)}
                            onClick={() => setEditing(server)}
                          >
                            <IconEdit size={15} />
                          </IconButton>
                          <IconButton
                            label={t('frp.deleteServerAction', { name: server.name })}
                            variant="danger"
                            disabled={Boolean(busyId)}
                            onClick={() => void remove(server)}
                          >
                            <IconTrash size={15} />
                          </IconButton>
                        </div>
                      ) : null}
                    </div>
                    {/* 一行读完：左边是网关实时读数，右边是接入 / 运行配置。
                        窄屏才换行，不再为每组数据各占一整块高度 */}
                    <div className="frp-server-band">
                      {canManage ? (
                        <div className="frp-band-group is-metrics">
                          {server.gateway_set ? (
                            <>
                              <LiveMetric
                                label={t('frp.gatewayVersion')}
                                value={
                                  monitor?.connected && monitor.version
                                    ? `v${monitor.version}`
                                    : '—'
                                }
                                mono
                              />
                              <LiveMetric
                                label={t('frp.gatewayClients')}
                                value={
                                  monitor?.connected ? monitor.clients : '—'
                                }
                              />
                              <LiveMetric
                                label={t('frp.gatewayProxies')}
                                value={
                                  monitor?.connected ? monitor.proxies : '—'
                                }
                              />
                              <LiveMetric
                                label={t('frp.gatewayConns')}
                                value={
                                  monitor?.connected ? monitor.connections : '—'
                                }
                              />
                              <LiveMetric
                                label={t('frp.monitorSeriesIn')}
                                value={
                                  monitor?.connected
                                    ? `↓ ${formatBytes(monitor.traffic_in)}`
                                    : '—'
                                }
                                tone="in"
                              />
                              <LiveMetric
                                label={t('frp.monitorSeriesOut')}
                                value={
                                  monitor?.connected
                                    ? `↑ ${formatBytes(monitor.traffic_out)}`
                                    : '—'
                                }
                                tone="out"
                              />
                            </>
                          ) : (
                            <div className="frp-band-empty">
                              <IconActivity size={13} aria-hidden="true" />
                              <span>{t('frp.liveNotConnected')}</span>
                            </div>
                          )}
                        </div>
                      ) : null}

                      <div className="frp-band-group is-details">
                        <div className="frp-band-cell is-wide">
                          <span className="frp-band-label">
                            {t('frp.statPublicAddr')}
                          </span>
                          <span
                            className={`frp-band-value${
                              server.public_addr ? ' is-mono' : ' is-muted'
                            }`}
                            title={server.public_addr || undefined}
                          >
                            {server.public_addr || t('frp.followServerAddr')}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">
                            {t('frp.fieldSubdomainHost')}
                          </span>
                          <span
                            className={`frp-band-value${
                              server.subdomain_host ? ' is-mono' : ' is-muted'
                            }`}
                            title={server.subdomain_host || undefined}
                          >
                            {server.subdomain_host || t('frp.advancedUnset')}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">
                            {t('frp.fieldVhostHttpPort')}
                          </span>
                          <span
                            className={`frp-band-value${
                              server.vhost_http_port ? '' : ' is-muted'
                            }`}
                          >
                            {server.vhost_http_port || t('frp.advancedUnset')}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">
                            {t('frp.fieldVhostHttpsPort')}
                          </span>
                          <span
                            className={`frp-band-value${
                              server.vhost_https_port ? '' : ' is-muted'
                            }`}
                          >
                            {server.vhost_https_port || t('frp.advancedUnset')}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">{t('frp.fieldToken')}</span>
                          <span
                            className={`frp-tag${server.token_set ? ' is-success' : ' is-muted'}`}
                          >
                            <span className="frp-dot" aria-hidden="true" />
                            {server.token_set ? t('frp.tokenSet') : t('frp.tokenUnset')}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">{t('frp.addedAt')}</span>
                          <span
                            className={`frp-band-value${
                              server.created_at ? '' : ' is-muted'
                            }`}
                            title={addedFull ?? t('frp.addedAtUnknown')}
                          >
                            {addedAt}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">{t('frp.rulesShort')}</span>
                          <span className="frp-band-value">
                            {t('frp.ruleCount', { n: server.rule_count ?? 0 })}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">
                            {t('frp.portUsageShort')}
                          </span>
                          <span
                            className={`frp-band-value${
                              usedPorts.length ? '' : ' is-muted'
                            }`}
                            title={
                              usedPorts.length
                                ? `${t('frp.portUsageInUse')}: ${usedPorts.join(', ')}${portRange ? ` · ${portRange}` : ''}`
                                : t('frp.portUsageNone')
                            }
                          >
                            {portCapacity
                              ? `${usedPorts.length} / ${portCapacity}`
                              : '—'}
                          </span>
                        </div>
                        <div className="frp-band-cell">
                          <span className="frp-band-label">{t('frp.uptimeShort')}</span>
                          <span
                            className={`frp-band-value${
                              server.uptime_seconds ? '' : ' is-muted'
                            }`}
                          >
                            {server.uptime_seconds
                              ? formatUptimeShort(server.uptime_seconds)
                              : '—'}
                            {canManage && server.restarts_today ? (
                              <em
                                className="frp-band-warn"
                                title={t('frp.restartsTodayHint')}
                              >
                                {' · '}
                                {t('frp.restartTimes', {
                                  n: server.restarts_today,
                                })}
                              </em>
                            ) : null}
                          </span>
                        </div>
                      </div>
                    </div>
                    {canManage && lastError ? (
                      <p className="frp-server-issue" title={lastError}>
                        <IconInfo size={12} aria-hidden="true" />
                        <span>{lastError}</span>
                      </p>
                    ) : null}
                    {canManage ? (
                      <div className="frp-gateway">
                        <div className="frp-gateway-head">
                          {monitor?.connected ? (
                            <span className="frp-tag is-success">
                              <span className="frp-dot" aria-hidden="true" />
                              {t('frp.gatewayConnected')}
                            </span>
                          ) : server.gateway_set ? (
                            <span className="frp-tag is-warning">
                              <span className="frp-dot" aria-hidden="true" />
                              {t('frp.gatewayOffline')}
                            </span>
                          ) : (
                            <span className="frp-tag is-muted">
                              {t('frp.gatewayNotInstalled')}
                            </span>
                          )}
                          <code className="frp-gateway-url">
                            {monitor?.url || server.gateway_url || '—'}
                          </code>
                          <Button
                            variant="ghost"
                            size="sm"
                            icon={<IconCopy size={13} />}
                            loading={gatewayBusyId === server.id}
                            disabled={Boolean(busyId)}
                            onClick={() => void copyGatewayCommand(server)}
                          >
                            {server.gateway_set
                              ? t('frp.gatewayReinstall')
                              : t('frp.gatewayInstall')}
                          </Button>
                        </div>
                        {!monitor?.connected ? (
                          <p
                            className={`frp-gateway-hint${
                              monitor?.error ? ' is-error' : ''
                            }`}
                            title={monitor?.error || undefined}
                          >
                            {monitor?.error ||
                              (server.gateway_set
                                ? t('frp.gatewayLoading')
                                : t('frp.gatewayInstallHint'))}
                          </p>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>

            {canManage && !available ? (
              <div className="frp-board-body">
                <Notice tone="warning" title={t('frp.notInstalledTitle')}>
                  <div>{t('frp.installHintOnServers')}</div>
                  <Link className="frp-text-link" to={FRP_CLIENT_PATH}>
                    {t('frp.goClient')}
                  </Link>
                </Notice>
              </div>
            ) : null}

            <p className="frp-board-foot">
              <IconInfo size={13} aria-hidden="true" />
              <span>{t('frp.serverListFoot')}</span>
            </p>
          </>
        )}
      </section>

      <ServerDialog
        open={creating}
        server={null}
        users={users}
        tenants={tenants}
        me={me}
        meTenant={meTenant}
        onClose={() => setCreating(false)}
      />
      <ServerDialog
        open={editing !== null}
        server={editing}
        users={users}
        tenants={tenants}
        me={me}
        meTenant={meTenant}
        onClose={() => setEditing(null)}
      />
      {confirmEl}
    </PageShell>
  );
}

/* ---------------------------------------------------------------------------
   新增 / 编辑服务端弹窗

   token 明文不会从接口回显：编辑时留空 = 保持原值，勾选「清空」才复位。
   --------------------------------------------------------------------------- */
function ServerDialog({
  open,
  server,
  users,
  tenants,
  me,
  meTenant,
  onClose,
}: {
  open: boolean;
  server: FrpServer | null;
  /** 管理员：可授权的用户名（来自 /frp/servers 的 users） */
  users: string[];
  /** 管理员：可授权的租户（来自 /frp/servers 的 tenants） */
  tenants: Array<{ id: string; name: string }>;
  /** 当前管理员自己的用户名：切到「指定用户」时默认带上，免得自己也被挡在门外 */
  me: string;
  /** 当前管理员所属租户：切到「指定租户」时默认带上，理由同上 */
  meTenant: string;
  onClose: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const [draft, setDraft] = useState<ServerDraft>(EMPTY_DRAFT);
  const [mode, setMode] = useState<AccessMode>('all');
  const [attempted, setAttempted] = useState(false);
  const [touched, setTouched] = useState<Partial<Record<keyof ServerDraft, boolean>>>({});
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    const allowedUsers = server?.allowed_users ? [...server.allowed_users] : [];
    const allowedTenants = server?.allowed_tenants ? [...server.allowed_tenants] : [];
    const openAll = server ? server.open_to_all !== false : true;
    setDraft({
      name: server?.name ?? '',
      server_addr: server?.server_addr ?? '',
      server_port: server?.server_port ?? 7000,
      public_addr: server?.public_addr ?? '',
      subdomain_host: server?.subdomain_host ?? '',
      vhost_http_port: server?.vhost_http_port
        ? String(server.vhost_http_port)
        : '',
      vhost_https_port: server?.vhost_https_port
        ? String(server.vhost_https_port)
        : '',
      token: '',
      token_clear: false,
      open_to_all: openAll,
      allowed_users: allowedUsers,
      allowed_tenants: allowedTenants,
    });
    // 弹性兼容旧数据：同时存在两份名单时按租户列表回显（新数据只会有一份）
    setMode(openAll ? 'all' : allowedTenants.length > 0 ? 'tenants' : 'users');
    setAttempted(false);
    setTouched({});
    setBusy(false);
  }, [open, server]);

  const errors = useMemo(() => {
    const out: Partial<Record<keyof ServerDraft, string>> = {};
    const addr = draft.server_addr.trim();
    if (!addr) out.server_addr = t('frp.errAddrRequired');
    else if (!isHostLike(addr)) out.server_addr = t('frp.errAddrShape');
    if (!draft.server_port) out.server_port = t('frp.errPortRequired');
    else if (
      !Number.isInteger(draft.server_port) ||
      draft.server_port < 1 ||
      draft.server_port > 65535
    ) {
      out.server_port = t('frp.errPortRange');
    }
    const pub = draft.public_addr.trim();
    if (pub && !isHostLike(pub)) out.public_addr = t('frp.errAddrShape');
    const host = draft.subdomain_host.trim();
    if (host && !isValidDomain(host)) out.subdomain_host = t('frp.errDomainShape');
    for (const key of ['vhost_http_port', 'vhost_https_port'] as const) {
      const raw = draft[key].trim();
      if (!raw) continue;
      const port = Number(raw);
      if (!/^\d+$/.test(raw) || port < 0 || port > 65535) {
        out[key] = t('frp.errVhostPortRange');
      }
    }
    return out;
  }, [draft, t]);

  const errorFor = (field: keyof ServerDraft) =>
    attempted || touched[field] ? errors[field] : undefined;
  const touch = (field: keyof ServerDraft) =>
    setTouched((prev) => (prev[field] ? prev : { ...prev, [field]: true }));

  async function submit() {
    if (busy) return;
    const first = Object.keys(errors)[0] as keyof ServerDraft | undefined;
    if (first) {
      setAttempted(true);
      toast.error(t('frp.fixErrorsFirst'), errors[first]);
      return;
    }
    setBusy(true);
    try {
      const payload: FrpServerInput = {
        name: draft.name.trim(),
        server_addr: draft.server_addr.trim(),
        server_port: draft.server_port,
        public_addr: draft.public_addr.trim(),
        subdomain_host: draft.subdomain_host.trim(),
        vhost_http_port: draft.vhost_http_port.trim()
          ? Number(draft.vhost_http_port.trim())
          : 0,
        vhost_https_port: draft.vhost_https_port.trim()
          ? Number(draft.vhost_https_port.trim())
          : 0,
        open_to_all: mode === 'all',
        // 未选中的那一种名单清空：数据层虽然取并集，界面一次只表达一种授权，
        // 留着上一模式的名单会让「切到指定租户」之后用户名单仍然生效。
        allowed_users: mode === 'tenants' ? [] : draft.allowed_users,
        allowed_tenants: mode === 'users' ? [] : draft.allowed_tenants,
      };
      if (draft.token) payload.token = draft.token;
      else if (server && draft.token_clear) payload.token_clear = true;
      if (server) {
        const result = await frpApi.servers.update(server.id, payload);
        if (result.restart_error) {
          toast.warning(
            t('frp.savedTitle'),
            t('frp.savedRestartFailedDetail', { error: result.restart_error }),
          );
        } else {
          toast.success(t('frp.serverUpdated'));
        }
      } else {
        await frpApi.servers.create(payload);
        toast.success(t('frp.serverCreated'));
      }
      void qc.invalidateQueries({ queryKey: ['frp'] });
      onClose();
    } catch (err) {
      toast.error(t('frp.saveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={server ? t('frp.editServerTitle') : t('frp.newServerTitle')}
      description={t('frp.serverDialogDesc')}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            icon={<IconCheck size={14} />}
            loading={busy}
            onClick={() => void submit()}
          >
            {t('common.save')}
          </Button>
        </>
      }
    >
      <form
        className="flex flex-col gap-16"
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        {!server ? <AutoServerSetup key={open ? 'open' : 'closed'} /> : null}
        {!server ? (
          <div className="frp-auto-divider">
            <span>{t('frp.autoSetupManual')}</span>
          </div>
        ) : null}
        <section className="frp-form-section">
          <div className="frp-form-section-head">
            <span className="frp-form-section-title">{t('frp.formSectionConn')}</span>
            <span className="frp-form-section-hint">{t('frp.formSectionConnHint')}</span>
          </div>
          <div className="frp-form-grid">
            <Input
              label={t('frp.fieldServerName')}
              value={draft.name}
              placeholder={t('frp.serverNamePlaceholder')}
              hint={t('frp.serverNameHint')}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            />
            <Input
              label={t('frp.fieldServerAddr')}
              required
              className="mono"
              value={draft.server_addr}
              placeholder={t('frp.serverAddrPlaceholder')}
              error={errorFor('server_addr')}
              hint={t('frp.serverAddrHint')}
              onChange={(e) => {
                setDraft({ ...draft, server_addr: e.target.value });
                touch('server_addr');
              }}
            />
            <Input
              label={t('frp.fieldServerPort')}
              required
              type="number"
              inputMode="numeric"
              min={1}
              max={65535}
              value={String(draft.server_port || '')}
              error={errorFor('server_port')}
              hint={t('frp.serverPortHint')}
              onChange={(e) => {
                setDraft({ ...draft, server_port: Number(e.target.value) });
                touch('server_port');
              }}
            />
            <Input
              label={t('frp.fieldPublicAddr')}
              className="mono"
              value={draft.public_addr}
              placeholder={t('frp.publicAddrPlaceholder')}
              error={errorFor('public_addr')}
              hint={t('frp.publicAddrHint')}
              onChange={(e) => {
                setDraft({ ...draft, public_addr: e.target.value });
                touch('public_addr');
              }}
            />
          </div>
        </section>
        <section className="frp-form-section">
          <div className="frp-form-section-head">
            <span className="frp-form-section-title">{t('frp.formSectionAuth')}</span>
            <span className="frp-form-section-hint">{t('frp.formSectionAuthHint')}</span>
          </div>
          <Input
            label={t('frp.fieldToken')}
            type="password"
            autoComplete="new-password"
            className="mono"
            value={draft.token}
            placeholder={
              server?.token_set ? t('frp.tokenPlaceholder') : t('frp.tokenPlaceholderNew')
            }
            hint={server ? t('frp.tokenHintSet') : t('frp.tokenHintUnset')}
            onChange={(e) => setDraft({ ...draft, token: e.target.value })}
          />
          {server?.token_set && !draft.token ? (
            <label className="frp-token-clear">
              <input
                type="checkbox"
                checked={draft.token_clear}
                onChange={(e) => setDraft({ ...draft, token_clear: e.target.checked })}
              />
              {t('frp.clearTokenCheck')}
            </label>
          ) : null}
        </section>
        <section className="frp-form-section">
          <div className="frp-form-section-head">
            <span className="frp-form-section-title">{t('frp.sectionAdvanced')}</span>
            <span className="frp-form-section-hint">{t('frp.sectionAdvancedHint')}</span>
          </div>
          <div className="frp-form-grid">
            <Input
              label={t('frp.fieldSubdomainHost')}
              className="mono"
              value={draft.subdomain_host}
              placeholder={t('frp.subdomainHostPlaceholder')}
              error={errorFor('subdomain_host')}
              hint={t('frp.subdomainHostHint')}
              onChange={(e) => {
                setDraft({ ...draft, subdomain_host: e.target.value });
                touch('subdomain_host');
              }}
            />
            <Input
              label={t('frp.fieldVhostHttpPort')}
              type="number"
              inputMode="numeric"
              min={0}
              max={65535}
              value={draft.vhost_http_port}
              placeholder={t('frp.vhostPortPlaceholder')}
              error={errorFor('vhost_http_port')}
              hint={t('frp.vhostHttpPortHint')}
              onChange={(e) => {
                setDraft({ ...draft, vhost_http_port: e.target.value });
                touch('vhost_http_port');
              }}
            />
            <Input
              label={t('frp.fieldVhostHttpsPort')}
              type="number"
              inputMode="numeric"
              min={0}
              max={65535}
              value={draft.vhost_https_port}
              placeholder={t('frp.vhostPortPlaceholder')}
              error={errorFor('vhost_https_port')}
              hint={t('frp.vhostHttpsPortHint')}
              onChange={(e) => {
                setDraft({ ...draft, vhost_https_port: e.target.value });
                touch('vhost_https_port');
              }}
            />
          </div>
        </section>
        <section className="frp-form-section">
          <div className="frp-form-section-head">
            <span className="frp-form-section-title">{t('frp.accessTitle')}</span>
          </div>
          <div className="frp-access-field">
            <div
              className="frp-access-modes"
              role="radiogroup"
              aria-label={t('frp.accessTitle')}
            >
              <button
                type="button"
                role="radio"
                aria-checked={mode === 'all'}
                className={`frp-access-mode${mode === 'all' ? ' is-active' : ''}`}
                onClick={() => setMode('all')}
              >
                {t('frp.accessAll')}
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={mode === 'users'}
                className={`frp-access-mode${mode === 'users' ? ' is-active' : ''}`}
                onClick={() => {
                  setMode('users');
                  setDraft((prev) => ({
                    ...prev,
                    // 第一次切到「指定用户」时带上自己，管理员不会顺手把自己锁在门外；
                    // 之后清空就是明确的「谁都不开放」。
                    allowed_users:
                      prev.allowed_users.length === 0 && me ? [me] : prev.allowed_users,
                  }));
                }}
              >
                {t('frp.accessSome')}
                {mode === 'users' && draft.allowed_users.length > 0 ? (
                  <span className="frp-access-mode-count">
                    {t('frp.accessSelected', { n: draft.allowed_users.length })}
                  </span>
                ) : null}
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={mode === 'tenants'}
                className={`frp-access-mode${mode === 'tenants' ? ' is-active' : ''}`}
                onClick={() => {
                  setMode('tenants');
                  setDraft((prev) => ({
                    ...prev,
                    allowed_tenants:
                      prev.allowed_tenants.length === 0 && meTenant
                        ? [meTenant]
                        : prev.allowed_tenants,
                  }));
                }}
              >
                {t('frp.accessTenants')}
                {mode === 'tenants' && draft.allowed_tenants.length > 0 ? (
                  <span className="frp-access-mode-count">
                    {t('frp.accessTenantSelected', {
                      n: draft.allowed_tenants.length,
                    })}
                  </span>
                ) : null}
              </button>
            </div>
            <p className="frp-access-hint">
              {mode === 'all'
                ? t('frp.accessAllHint')
                : mode === 'users'
                  ? draft.allowed_users.length > 0
                    ? t('frp.accessSomeHint')
                    : t('frp.accessEmptyHint')
                  : draft.allowed_tenants.length > 0
                    ? t('frp.accessTenantHint')
                    : t('frp.accessTenantEmptyHint')}
            </p>
            {mode === 'users' ? (
              <SearchMultiSelect
                values={draft.allowed_users}
                onChange={(allowed_users) =>
                  setDraft((prev) => ({ ...prev, allowed_users }))
                }
                options={users.map((name) => ({ value: name, label: name }))}
                ariaLabel={t('frp.accessUsersLabel')}
                placeholder={t('frp.accessUserSearch')}
                emptyText={t('frp.accessNoUsers')}
              />
            ) : mode === 'tenants' ? (
              <SearchMultiSelect
                values={draft.allowed_tenants}
                onChange={(allowed_tenants) =>
                  setDraft((prev) => ({ ...prev, allowed_tenants }))
                }
                options={tenants.map((tenant) => ({
                  value: tenant.id,
                  label: tenant.name,
                  hint: tenant.id,
                }))}
                ariaLabel={t('frp.accessTenantsLabel')}
                placeholder={t('frp.accessTenantSearch')}
                emptyText={t('frp.accessNoTenants')}
              />
            ) : null}
          </div>
        </section>
        <button type="submit" className="sr-only" tabIndex={-1} aria-hidden="true" />
      </form>
    </Modal>
  );
}

/* 「零输入添加服务端」：面板签一张建机券，命令在 frps 主机上跑完，脚本把
   地址 / 端口 / auth.token / 网关信息一并报上来，服务端记录自己出现。
   这里只负责取命令与复制 —— 手填表单仍然是同级入口。
   另有「自动安装 / 更新 frps」开关：打开后命令多带 --install-frps，脚本会先
   比对 GitHub 最新版本再决定安装、升级还是跳过；关掉时完全不碰 frps。 */
function AutoServerSetup() {
  const t = useT();
  const toast = useToast();
  const [info, setInfo] = useState<FrpGatewayAutoEnrollment | null>(null);
  const [installFrps, setInstallFrps] = useState(false);
  /** 生成当前这条命令时开关的取值，用来区分「开关被改了」和「后端没照做」 */
  const [asked, setAsked] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);

  /* 命令里的选项由后端拼好：明明要求安装却没带 --install-frps，说明面板后端还是
     旧版本（或请求被旧逻辑忽略），这时只提示重新生成是治不好的，要单独说清。 */
  const unsupported = asked === true && info !== null && info.install_frps !== true;
  const stale = info !== null && !unsupported && Boolean(info.install_frps) !== installFrps;

  async function generate() {
    if (busy) return;
    setBusy(true);
    try {
      const next = await frpApi.gateway.autoEnroll(installFrps);
      setInfo(next);
      setAsked(installFrps);
    } catch (err) {
      toast.error(t('frp.autoSetupFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    if (!info) return;
    if (await copyText(info.command)) {
      toast.success(t('frp.gatewayCopied'), t('frp.gatewayCopiedHint'));
    } else {
      toast.error(t('common.copyFailed'), t('common.clipboardDenied'));
    }
  }

  return (
    <div className="frp-auto-setup">
      <div className="frp-auto-head">
        <span className="frp-auto-title">
          <IconFrp size={14} aria-hidden="true" />
          {t('frp.autoSetupTitle')}
        </span>
        <span className="frp-auto-desc">{t('frp.autoSetupDesc')}</span>
      </div>

      <div className={`frp-auto-install${installFrps ? ' is-on' : ''}`}>
        <div className="frp-auto-install-body">
          <span className="frp-auto-install-title">
            <IconDownload size={14} aria-hidden="true" />
            {t('frp.autoInstallTitle')}
            <span className="frp-auto-install-tag">{t('frp.autoInstallOptional')}</span>
          </span>
          <p className="frp-auto-install-desc">{t('frp.autoInstallDesc')}</p>
          {installFrps ? (
            <ul className="frp-auto-steps">
              <li>{t('frp.autoInstallStep1')}</li>
              <li>{t('frp.autoInstallStep2')}</li>
              <li>{t('frp.autoInstallStep3')}</li>
            </ul>
          ) : (
            <p className="frp-auto-install-hint">{t('frp.autoInstallOffHint')}</p>
          )}
        </div>
        <Switch
          className="frp-auto-install-switch"
          checked={installFrps}
          onChange={setInstallFrps}
          ariaLabel={t('frp.autoInstallTitle')}
        />
      </div>

      {installFrps ? (
        <p className="frp-auto-safe">
          <IconShieldCheck size={13} aria-hidden="true" />
          <span>{t('frp.autoInstallSafe')}</span>
        </p>
      ) : null}

      {info ? (
        <>
          <div className="frp-auto-cmd-head">
            <span className={`frp-auto-chip${info.install_frps ? ' is-on' : ''}`}>
              {info.install_frps
                ? t('frp.autoInstallChipOn')
                : t('frp.autoInstallChipOff')}
            </span>
            {unsupported ? (
              <span className="frp-auto-stale">
                <IconInfo size={12} aria-hidden="true" />
                {t('frp.autoInstallNotApplied')}
              </span>
            ) : stale ? (
              <span className="frp-auto-stale">
                <IconInfo size={12} aria-hidden="true" />
                {t('frp.autoSetupStale')}
              </span>
            ) : null}
          </div>
          <pre className="frp-auto-cmd">
            <code>{info.command}</code>
          </pre>
          <div className="frp-auto-actions">
            <Button
              size="sm"
              variant={stale ? 'ghost' : 'primary'}
              icon={<IconCopy size={13} />}
              onClick={() => void copy()}
            >
              {t('frp.autoSetupCopy')}
            </Button>
            <Button
              size="sm"
              variant={stale ? 'primary' : 'ghost'}
              icon={<IconRefresh size={13} />}
              loading={busy}
              onClick={() => void generate()}
            >
              {t('frp.autoSetupRegen')}
            </Button>
          </div>
          <p className="frp-auto-hint">{t('frp.autoSetupHint')}</p>
        </>
      ) : (
        <Button
          size="sm"
          variant="primary"
          icon={<IconTerminal size={13} />}
          loading={busy}
          onClick={() => void generate()}
        >
          {t('frp.autoSetupGenerate')}
        </Button>
      )}
    </div>
  );
}
