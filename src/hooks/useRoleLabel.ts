/* ==========================================================================
   pvecenter — 角色名称（内置角色走 i18n，自定义角色取 /roles 的显示名）
   --------------------------------------------------------------------------
   用户表、租户成员、用户组成员都需要把角色 id 翻成用户看得懂的名字。
   放在一个 hook 里，避免每个表格各写一份映射、各漏一种角色。
   ========================================================================== */

import { useCallback } from 'react';
import { useQuery } from '@tanstack/react-query';
import { rolesApi } from '../api/endpoints';
import { useT } from '../i18n';
import { roleMeta } from '../utils/status';

export function useRoleLabel(): (role: string) => string {
  const t = useT();
  /* 与用户页顶部、角色页共用同一份缓存，不会为每个表格多发一次请求 */
  const rolesQuery = useQuery({
    queryKey: ['roles'],
    queryFn: () => rolesApi.list(),
    staleTime: 60_000,
    retry: false,
  });

  return useCallback(
    (role: string) => {
      const custom = (rolesQuery.data ?? []).find(
        (item) => !item.builtin && String(item.id) === role,
      );
      return custom?.name || roleMeta(role, t).label;
    },
    [rolesQuery.data, t],
  );
}
