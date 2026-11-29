/* ==========================================================================
   pvecenter — 应用入口
   ========================================================================== */

import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { RouterProvider, createBrowserRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App } from './App';
import { ToastProvider } from './hooks/useToast';
import { ReinstallWatcher } from './components/ReinstallWatcher';
import { GuestLiveWatcher } from './components/GuestLiveWatcher';
import { AuthProvider } from './hooks/useAuth';
import { StepUpProvider } from './hooks/useStepUp';
import { ErrorBoundary } from './components/ErrorBoundary';
import { LanguageCacheReset } from './components/LanguageCacheReset';
import { I18nProvider, detectLang, preloadLang } from './i18n';
import { applyTheme } from './utils/theme';

import './styles/theme.css';
import './styles/global.css';
import './styles/components.css';
import './styles/layout.css';
import './styles/charts.css';
import './styles/settings.css';
/* 证书工作流（workflow.css）与产品官网（landing*.css）只被各自的懒加载页面
   使用，样式跟着页面走：首屏不再为一个没打开的页面下载 120KB+ 的规则。
   级联顺序在那两个页面内部维持原样（landing 四块：令牌 → 骨架 → 首屏 → 后段）。 */
/* 移动端适配放最后：它要在既有规则之上做窄屏覆盖 */
import './styles/responsive.css';

/* ---------------------------------------------------------------------------
   React Query 配置
   --------------------------------------------------------------------------- */

/* 挂载前先把主题偏好贴上 <html>：避免首屏先闪一下浅色再切深色。
   放在等待语言包之前 —— 拉英文词典要发请求，不能让它把主题延后。 */
applyTheme();

/* 英文界面：先把英文词典拉下来再挂载，避免首屏先闪一下中文再切成英文。
   中文界面（默认）这里是一次同步返回，不产生任何请求。 */
await preloadLang(detectLang());

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // 运维面板数据变化快，默认缓存 30 秒
      staleTime: 30_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: (failureCount, error) => {
        // 401 / 501 不重试
        if (error && typeof error === 'object' && 'status' in error) {
          const status = (error as { status: number }).status;
          if (status === 401 || status === 403 || status === 501) return false;
          // 428 = 前提未满足（还没配置 Proxmox 连接）。重试不会让它变成已配置，
          // 只会把报错晚几秒才显示出来，所以直接放弃。
          if (status === 428) return false;
          // 502 / 503 / 504 来自 nginx：面板正在重启，或后端暂时不可用。
          // 重启通常十几秒，多试几次就能自己接上 —— 用户不必看到报错、
          // 更不必手动刷新（默认那 2 次、1s+2s 的退避是盖不住重启的）
          if (status === 502 || status === 503 || status === 504) {
            return failureCount < 5;
          }
          /* 网络层错误（status 0）：后端还没起来 / 正在重启。刚跑完 deploy.sh
             的第一次登录、或点完「一键更新」之后的那十几秒都属于这种，多等几轮
             它自己就接上了 —— 默认那 2 次退避盖不住重启，用户第一眼看到的就是
             一句「无法加载集群数据，请确认后端服务已启动」。 */
          if (status === 0) return failureCount < 5;
        }
        return failureCount < 2;
      },
      retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 5000),
    },
    mutations: {
      retry: false,
    },
  },
});

/* ---------------------------------------------------------------------------
   路由挂载（data router）
   ---------------------------------------------------------------------------
   为什么不是 `<BrowserRouter>`：只有 data router 才提供 `useBlocker`，而未保存
   修改的站内跳转拦截依赖它。这里用一条 splat 路由渲染原来的 `<App/>`（内部仍是
   `<Routes>`），所以所有既有的路由守卫、懒加载、404 兜底都原样生效。
   --------------------------------------------------------------------------- */

const router = createBrowserRouter([
  {
    path: '*',
    element: (
      <ToastProvider>
        <AuthProvider>
          {/* 必须在 AuthProvider 内层：二次确认要按当前用户判断有没有开 2FA */}
          <StepUpProvider>
            <App />
            {/* 后台重装作业的通知器（没有界面）：只负责在作业结束 / 失败时
                弹出提示与日志。挂在这里而不是向导里 —— 向导早被关掉了。 */}
            <ReinstallWatcher />
            {/* 客户机状态实时监听（没有界面）：实时流里状态 / 锁一变，
                就把列表与详情页的查询作废，让页面自己刷新 —— 不必在
                启动、重装之后手动刷新浏览器。 */}
            <GuestLiveWatcher />
          </StepUpProvider>
        </AuthProvider>
      </ToastProvider>
    ),
  },
]);

/* ---------------------------------------------------------------------------
   挂载
   --------------------------------------------------------------------------- */

const container = document.getElementById('root');
if (!container) {
  throw new Error('未找到 #root 挂载点');
}

createRoot(container).render(
  <StrictMode>
    {/* I18nProvider 必须在 ErrorBoundary **外**：兜底 UI（ErrorFallback）自己要取词，
        放在里面会在崩溃时二次抛错（useI18n 找不到 Provider），把整棵树连兜底页一起
        抹成白屏，原始错误也被盖掉。 */}
    <I18nProvider>
      <ErrorBoundary>
        <QueryClientProvider client={queryClient}>
          {/* 后端按 Accept-Language 本地化的接口（作业名、权限目录、角色名…）
              其 queryKey 不含语言，切语言后必须重取，否则一直显示旧语言 */}
          <LanguageCacheReset />
          <RouterProvider router={router} />
        </QueryClientProvider>
      </ErrorBoundary>
    </I18nProvider>
  </StrictMode>,
);
