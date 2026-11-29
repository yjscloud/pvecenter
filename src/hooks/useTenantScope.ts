/* ==========================================================================
   pvecenter — 管理员「租户作用域」

   只过滤**管理面**（用户 / 用户组 / 租户 / 配额 / 用量），不改变资源可见性：
   资源仍由归属判定，避免「切一个下拉就变成别人」。选择存 localStorage，
   同标签页内通过自定义事件广播，列表可以立即跟着收窄。
   ========================================================================== */

import { useEffect, useState } from 'react';

const KEY = 'pve_tenant_scope';
const EVENT = 'pve-tenant-scope';

export function getTenantScope(): string {
  try {
    return localStorage.getItem(KEY) ?? '';
  } catch {
    return '';
  }
}

export function setTenantScope(tenantId: string): void {
  try {
    localStorage.setItem(KEY, tenantId);
  } catch {
    /* 隐私模式：仍广播，只是刷新后不保留 */
  }
  window.dispatchEvent(new CustomEvent(EVENT, { detail: tenantId }));
}

export function useTenantScope(): [string, (tenantId: string) => void] {
  const [scope, setScope] = useState(getTenantScope);
  useEffect(() => {
    const handler = (event: Event) => {
      setScope(String((event as CustomEvent).detail ?? ''));
    };
    window.addEventListener(EVENT, handler);
    return () => window.removeEventListener(EVENT, handler);
  }, []);
  return [scope, setTenantScope];
}
