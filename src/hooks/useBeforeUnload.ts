/* ==========================================================================
   pvecenter — 未保存修改的刷新 / 关闭保护

   为什么只做 `beforeunload`：面板用的是声明式 `<BrowserRouter>`，react-router 的
   `useBlocker` 只在 data router 下可用；为了这一个提示把整个路由迁移成
   `createBrowserRouter` 属于另一件事（所有路由守卫、懒加载都要重写）。所以当前
   先挡住「刷新 / 关标签页」这条最容易丢数据的路径；站内跳转的拦截等路由迁移后
   再补（见 docs/P2-规模化与体验.md 的实施进度）。

   用法：在页面里拿到「是否有未保存修改」的布尔值，调用一次即可。
   ========================================================================== */

import { useEffect } from 'react';

export function useBeforeUnload(dirty: boolean): void {
  useEffect(() => {
    if (!dirty) return;
    const handler = (event: BeforeUnloadEvent) => {
      // 现代浏览器忽略自定义文案，但 preventDefault + returnValue 仍会弹原生确认。
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, [dirty]);
}
