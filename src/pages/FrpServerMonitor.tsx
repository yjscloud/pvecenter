/* ==========================================================================
   pvecenter — 单台 frps 的运行监控页

   服务端列表只放基础读数（版本 / 客户端 / 代理 / 连接 / 流量），趋势曲线这类
   需要一整屏的内容放这里：从列表点节点名或「查看监控」进来，地址里带 serverId，
   可以直接收藏、分享，刷新后仍停在这台机器上。

   复用 FrpMonitor 的 lockedServerId 模式：只喂这一台服务端，隐藏总览与节点
   切换，其余指标、曲线、代理构成与总览页完全一致。

   地址末段的 :tab 决定看哪一类数据（流量 / 客户端 / 代理 / 健康与配置），
   各子页面共用同一份采样与明细请求，切页只是换一块内容，不重新拉数据。
   ========================================================================== */

import { useQuery } from '@tanstack/react-query';
import { Link, Navigate, useNavigate, useParams } from 'react-router';
import { errorMessage } from '../api/client';
import { frpApi } from '../api/endpoints';
import { FrpMonitor } from '../components/FrpMonitor';
import { FrpModuleNav, FRP_SERVERS_PATH } from '../components/FrpModuleNav';
import { PageShell } from '../components/Layout';
import { Button } from '../components/ui/Button';
import { Notice } from '../components/ui/EmptyState';
import { DetailSkeleton } from '../components/ui/Spinner';
import { useAuth } from '../hooks/useAuth';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useT } from '../i18n';
import { IconActivity, IconChevronLeft } from '../components/Icons';
import '../styles/frp.css';

export function FrpServerMonitor() {
  const t = useT();
  const navigate = useNavigate();
  const { serverId = '', tab } = useParams();
  const refresh = useRefreshInterval();
  const { hasPermission } = useAuth();
  const canManage = hasPermission('settings.manage');

  /* queryKey 与列表页一致：从列表点进来时直接命中缓存，不会先闪一帧空状态 */
  const serversQuery = useQuery({
    queryKey: ['frp', 'servers'],
    queryFn: frpApi.servers.list,
    refetchInterval: refresh,
  });
  const monitorsQuery = useQuery({
    queryKey: ['frp', 'gateway-monitors'],
    queryFn: frpApi.gateway.monitors,
    refetchInterval: refresh,
    enabled: canManage,
  });

  const servers = serversQuery.data?.servers ?? [];
  const server = servers.find((item) => item.id === serverId);
  const monitors = monitorsQuery.data?.monitors ?? {};
  const monitor = server ? monitors[server.id] : undefined;

  const back = (
    <Button
      variant="ghost"
      size="sm"
      icon={<IconChevronLeft size={14} />}
      onClick={() => navigate(FRP_SERVERS_PATH)}
    >
      {t('frp.monitorBack')}
    </Button>
  );

  if (serversQuery.isLoading) {
    return (
      <PageShell
        title={
          <>
            <IconActivity size={20} />
            {t('frp.monitorTitle')}
          </>
        }
        className="frp-page"
        actions={back}
      >
        <DetailSkeleton />
      </PageShell>
    );
  }

  /* 节点可能刚被删除，或者链接里的 id 已经失效：给一个能走回去的出口，
     而不是停在空白页上 */
  if (!server) {
    return (
      <PageShell
        title={
          <>
            <IconActivity size={20} />
            {t('frp.monitorTitle')}
          </>
        }
        className="frp-page"
        actions={back}
      >
        <Notice
          tone="warning"
          title={t('frp.monitorMissingTitle')}
        >
          <div>{t('frp.monitorMissingBody')}</div>
          {serversQuery.isError ? <div>{errorMessage(serversQuery.error)}</div> : null}
          <Link className="frp-text-link" to={FRP_SERVERS_PATH}>
            {t('frp.monitorBack')}
          </Link>
        </Notice>
      </PageShell>
    );
  }

  /* 没接过网关的服务端没有可看的采样：直接说明怎么接，不再渲染一整屏 ——
     否则离线提示会让人以为「网关挂了」，实际是还没装 */
  if (!server.gateway_set) {
    return (
      <PageShell
        title={
          <>
            <IconActivity size={20} />
            {server.name}
          </>
        }
        className="frp-page"
        actions={back}
      >
        <Notice tone="warning" title={t('frp.gatewayNotInstalled')}>
          <div>{t('frp.gatewayInstallHint')}</div>
          <Link className="frp-text-link" to={FRP_SERVERS_PATH}>
            {t('frp.monitorInstallLink')}
          </Link>
        </Notice>
      </PageShell>
    );
  }

  /* 合并前的两个地址（/monitor/availability、/monitor/gateway）都指到同一页，
     旧收藏与刚分享出去的链接不会掉回流量页 */
  if (tab === 'gateway' || tab === 'availability') {
    return <Navigate to={`/frp/servers/${server.id}/monitor/health`} replace />;
  }

  return (
    <PageShell
      title={
        <>
          <IconActivity size={20} />
          {server.name}
          <span className="frp-meta">{t('frp.monitorTitle')}</span>
        </>
      }
      subtitle={t('frp.monitorPageSubtitle', {
        addr: `${server.server_addr}:${server.server_port}`,
      })}
      className="frp-page"
      actions={back}
    >
      <FrpModuleNav
        active="servers"
        side={
          <span className="frp-nav-note">
            {monitorsQuery.isLoading
              ? t('frp.gatewayLoading')
              : monitor?.connected
                ? t('frp.gatewayConnected')
                : t('frp.gatewayOffline')}
          </span>
        }
      />

      <FrpMonitor
        servers={[server]}
        monitors={monitors}
        lockedServerId={server.id}
        tab={tab}
      />
    </PageShell>
  );
}
