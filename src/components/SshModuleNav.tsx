/* ==========================================================================
   pvecenter — SSH 安全的两个功能模块切换

   「主机与告警配置」与「监测数据」是同一件事的改与看：URL 仍是两条真实路由，
   可直链、可前进后退。切换控件与「应急响应」页同一套页签（下划线 + 图标），
   作用域选择与状态注脚走右侧，和「端口进程」「安全基线」保持同一种切换外观。
   ========================================================================== */

import type { ReactNode } from 'react';
import { useT, type MessageKey } from '../i18n';
import { TabBar } from './ui/TabBar';
import { IconActivity, IconSettings } from './Icons';

export type SshModuleKey = 'monitor' | 'config';

export const SSH_MONITOR_PATH = '/ssh-security/monitor';
export const SSH_CONFIG_PATH = '/ssh-security/config';

const MODULES: Array<{
  key: SshModuleKey;
  to: string;
  titleKey: MessageKey;
  descKey: MessageKey;
  icon: ReactNode;
}> = [
  {
    key: 'config',
    to: SSH_CONFIG_PATH,
    titleKey: 'sshConfig.title',
    descKey: 'ssh.module.configDesc',
    icon: <IconSettings size={14} />,
  },
  {
    key: 'monitor',
    to: SSH_MONITOR_PATH,
    titleKey: 'ssh.module.monitor',
    descKey: 'ssh.module.monitorDesc',
    icon: <IconActivity size={14} />,
  },
];

export function SshModuleNav({
  active,
  side,
}: {
  active: SshModuleKey;
  /** 右侧的作用域选择 / AI 入口 / 状态注脚 */
  side?: ReactNode;
}) {
  const t = useT();

  return (
    <TabBar
      ariaLabel={t('ssh.moduleNavAria')}
      active={active}
      /* 两条都是真实路由：渲染成链接，不写 role="tablist"，当前项用 aria-current */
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
