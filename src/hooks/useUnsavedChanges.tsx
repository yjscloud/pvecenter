/* ==========================================================================
   pvecenter — 未保存修改保护（站内跳转 + 刷新 / 关标签页）

   为什么现在能做了：面板已从声明式 `<BrowserRouter>` 迁到 data router
   （`createBrowserRouter` + `RouterProvider`），`useBlocker` 才可用。拦截范围
   只覆盖「有未保存修改」的页面，且只在路径或查询串变化时触发 —— 同一页里切
   Tab（`?tab=`）也算离开，因为那往往会重建表单。

   为什么没有自动草稿：草稿要回答「存哪些字段、敏感值怎么剔除、多标签页谁覆盖
   谁」，做错比不做更危险（密码 / Token 落进 sessionStorage 是实质泄露）。当前
   先用「拦一下 + 明确二选一」挡住最常见的丢数据路径，草稿单独立项。
   ========================================================================== */

import { useCallback, useEffect } from 'react';
import { useBlocker, type Blocker } from 'react-router';

import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { useT } from '../i18n';

/** 刷新 / 关标签页的保护（不依赖路由）。 */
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

/**
 * 站内跳转 + 刷新的统一保护。返回的 blocker 交给 `<UnsavedChangesDialog>` 渲染；
 * 页面不渲染对话框的话，导航会一直停在 blocked 状态。
 */
export function useUnsavedChanges(dirty: boolean): Blocker {
  useBeforeUnload(dirty);
  const shouldBlock = useCallback(
    ({ currentLocation, nextLocation }: { currentLocation: { pathname: string; search: string }; nextLocation: { pathname: string; search: string } }) =>
      dirty &&
      (currentLocation.pathname !== nextLocation.pathname ||
        currentLocation.search !== nextLocation.search),
    [dirty],
  );
  return useBlocker(shouldBlock);
}

export function UnsavedChangesDialog({ blocker }: { blocker: Blocker }) {
  const t = useT();
  if (blocker.state !== 'blocked') return null;
  return (
    <ConfirmDialog
      open
      title={t('unsaved.title')}
      message={t('unsaved.body')}
      confirmText={t('unsaved.discard')}
      cancelText={t('unsaved.stay')}
      danger
      irreversible={false}
      onConfirm={() => blocker.proceed()}
      onCancel={() => blocker.reset()}
    />
  );
}
