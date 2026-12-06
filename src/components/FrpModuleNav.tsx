/* ==========================================================================
   pvecenter — 内网穿透的两个模块切换

   「frps 服务端」管基础设施（可配置多台），「frpc 客户端」看进程与建规则。
   两条都是真实路由，可直链、可前进后退；切换控件与「SSH 安全」「应急响应」
   同一套页签（图标 + 名称 + 下划线），右侧留给状态注脚。
   ========================================================================== */

import type { ReactNode } from 'react';
import { useT, type MessageKey } from '../i18n';
import { TabBar } from './ui/TabBar';
import { IconNetwork, IconServer } from './Icons';

export type FrpModuleKey = 'servers' | 'client';

export const FRP_SERVERS_PATH = '/frp/servers';
export const FRP_CLIENT_PATH = '/frp/client';

const MODULES: Array<{
  key: FrpModuleKey;
  to: string;
  titleKey: MessageKey;
  descKey: MessageKey;
  icon: ReactNode;
}> = [
  {
    key: 'servers',
    to: FRP_SERVERS_PATH,
    titleKey: 'frp.moduleServers',
    descKey: 'frp.moduleServersDesc',
    icon: <IconServer size={14} />,
  },
  {
    key: 'client',
    to: FRP_CLIENT_PATH,
    titleKey: 'frp.moduleClient',
    descKey: 'frp.moduleClientDesc',
    icon: <IconNetwork size={14} />,
  },
];

export function FrpModuleNav({
  active,
  side,
}: {
  active: FrpModuleKey;
  side?: ReactNode;
}) {
  const t = useT();

  return (
    <TabBar
      ariaLabel={t('frp.moduleNavAria')}
      active={active}
      items={MODULES.map((item) => ({
        key: item.key,
        label: t(item.titleKey),
        icon: item.icon,
        hint: t(item.descKey),
        to: item.to,
      }))}
      side={side}
    />
  );
}
