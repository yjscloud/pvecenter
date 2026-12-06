/* ==========================================================================
   pvecenter — 面板本机（导入 / 移出）+ 主机来源说明
   ==========================================================================

   「SSH 安全 / 安全基线 / 端口进程 / 登录审计」四个功能除了受管主机，还能管
   **面板自己所在那台服务器**：直读 /var/log 与 /proc、跑 `ss` / `last`、改 sshd
   配置与 fail2ban 策略。但它默认**不管控**，理由见后端 `app/localhost.py`：

     * 那一串动作都要相当高的权限，用户没明确要就不该默认打开；
     * 容器化部署下面板读不到宿主机的日志与 /proc，默认开着只会给出一堆
       「取不到数据」的假象，反而让人以为功能坏了。

   于是这里提供统一的入口：未导入时四个页面顶部提示一次，管理员点一下就能导入。
   导入只是打开开关，**不涉及任何凭据** —— 本机不走 SSH，直接读文件。

   状态查询（`GET /api/ssh/local`）特意不要求已导入，否则未导入时连「该不该
   显示这个按钮」都问不出来。

   ---------------------------------------------------------------------------
   顺带承担第二件事：一句「这些主机是从哪来的」。

   四个页面都会列出主机，但没人告诉他们**面板下发的机器是可以自动纳管的** ——
   不写这一句，用户只会看到「又得手工添加一台」。这段说明由
   `ManagedSourcesHint` 提供：页头副标题旁的一枚小胶囊，说明在浮层里，不占高度，
   也不会在切换子页面时把下面的页签顶下去。悬停即可看一眼，点击则把浮层钉住。
   ========================================================================== */

import { useEffect, useId, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import { sshLocalApi } from '../api/endpoints';
import type { LocalHostState } from '../api/types';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { useT } from '../i18n';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import { IconInfo, IconServer } from './Icons';
import { formatDateTime } from '../utils/format';

export interface LocalHostInfo {
  /** 当前用户是不是管理员（本机只有管理员能看、能导入） */
  isAdmin: boolean;
  /** 后端返回的原始状态；还没拿到时为 undefined */
  state?: LocalHostState;
  /** 是否已导入 —— 四个页面据此决定要不要提供「本机」这一项 */
  enabled: boolean;
  /** 面板是否跑在容器里 —— 容器里不提示导入本机（读到的不是宿主机数据） */
  container: boolean;
  /** 展示名（形如 `pve01（面板本机）`） */
  name: string;
}

/**
 * 读面板本机的管控状态。四个安全页面都用它来决定「本机」这一项在不在。
 *
 * 普通用户查了也是 403，所以直接不发请求（`enabled: isAdmin`）。
 */
export function useLocalHost(): LocalHostInfo {
  const { isAdmin } = useAuth();
  const query = useQuery({
    queryKey: ['ssh', 'local'],
    queryFn: sshLocalApi.state,
    enabled: isAdmin,
    retry: false,
    /* 这是个低频开关，一分钟内不必重复问后端 */
    staleTime: 60_000,
  });
  return {
    isAdmin,
    state: query.data,
    enabled: Boolean(query.data?.enabled),
    container: Boolean(query.data?.container),
    name: query.data?.name ?? '',
  };
}

/**
 * 页面顶部的一小块：始终显示「主机来源」一句话，未导入本机时再追加提示条。
 *
 * 提示条三种情况不渲染 —— 不是管理员、状态还没拿到、已经导入过了。
 */
/**
 * 「面板本机」一行，放在「SSH 安全 → 配置」的接入与凭据面板里。
 *
 * 为什么不把它做成受管主机表里的一行：本机**不是** `ssh_hosts` 的记录 ——
 * 它没有凭据、不走 SSH，是直接读本机文件。而 `GET /api/ssh/hosts` 的返回会被
 * fleet 那条「逐台连上去采集」的路径消费；往里塞一个连不上的假主机，只会让
 * 采集流程多出无意义的失败。所以它在表格下方单独占一行，不套一张卡。
 *
 * 未导入时也渲染（并给出导入入口）：配置页是用户会来「把安全开起来」的地方，
 * 只把入口留在监测页的提示条里，等于让人猜。容器部署下本机没有意义，不渲染。
 */
export function LocalHostCard() {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const local = useLocalHost();
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);

  if (!local.isAdmin || local.container) return null;

  const when = local.state?.at ? formatDateTime(local.state.at) : '';
  const enabled = local.enabled;
  /* 状态还没回来时不要先摆出「未导入 + 导入按钮」：那会让人在已导入的部署上
     再点一次导入。按钮先禁用，读数先显示占位。 */
  const loading = !local.state;

  const remove = async () => {
    if (!armed) {
      setArmed(true);
      return;
    }
    setBusy(true);
    try {
      await sshLocalApi.removeLocal();
      toast.success(t('localHost.removed'), t('localHost.removedHint'));
      await qc.invalidateQueries();
    } catch {
      toast.error(t('localHost.removeFailed'), t('localHost.removeFailedHint'));
    } finally {
      setBusy(false);
      setArmed(false);
    }
  };

  const importLocal = async () => {
    setBusy(true);
    try {
      await sshLocalApi.importLocal();
      toast.success(t('localHost.imported'), t('localHost.importedHint'));
      await qc.invalidateQueries();
    } catch {
      toast.error(t('localHost.importFailed'), t('localHost.importFailedHint'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="sshcfg-row">
      <span className="sshcfg-row-icon" aria-hidden="true">
        <IconServer size={15} />
      </span>
      <div className="sshcfg-row-text">
        <div className="sshcfg-row-title">
          {local.name || t('sshConfig.localPanelName')}
          <span className={`sshcfg-state${enabled ? ' is-ok' : ' is-off'}`}>
            <span className="sshcfg-state-dot" aria-hidden="true" />
            {loading
              ? '—'
              : enabled
                ? t('sshConfig.localActive')
                : t('sshConfig.ovLocalOff')}
          </span>
        </div>
        <p className="sshcfg-row-desc">
          {loading
            ? t('common.loading')
            : enabled
              ? t('sshConfig.localImportedBy', {
                  by: local.state?.by || t('common.unknown'),
                  when: when || '—',
                })
              : t('sshConfig.localNotImportedBody')}
        </p>
      </div>
      <div className="sshcfg-row-actions">
        {enabled ? (
          <Button
            size="sm"
            variant={armed ? 'danger' : 'ghost'}
            loading={busy}
            disabled={loading}
            onClick={() => void remove()}
          >
            {armed ? t('sshConfig.localRemoveConfirm') : t('sshConfig.localRemove')}
          </Button>
        ) : (
          <Button
            size="sm"
            variant="primary"
            loading={busy}
            disabled={loading}
            onClick={() => void importLocal()}
          >
            {t('localHost.importAction')}
          </Button>
        )}
      </div>
    </div>
  );
}

/**
 * 「主机来源与纳管方式」：副标题后的一枚小胶囊，悬停或点击都能看到浮层说明卡。
 *
 * 单独导出是为了放进 `PageShell` 的 `subtitleExtra` —— 与副标题同一行。
 * 说明放在浮层里而不是就地展开：就地展开会把页头撑高，带子页面切换的页面
 * 一切换页签，下面的内容就跟着上下跳。
 *
 * 悬停与点击分开记：悬停只是「临时看一眼」，移开就收；点击才把浮层钉住，
 * 鼠标移开也不消失，直到再次点击 / 点外面 / Esc。
 */
export function ManagedSourcesHint() {
  const t = useT();
  const local = useLocalHost();
  /** 点击钉住的浮层（键盘、触屏、点击都靠它） */
  const [open, setOpen] = useState(false);
  /** 鼠标悬停的临时展开 —— 不改 open，移开就收起 */
  const [hovered, setHovered] = useState(false);
  /** 悬停收起的宽限定时器（见 onPointerLeave） */
  const closeTimer = useRef<number | undefined>(undefined);
  const rootRef = useRef<HTMLSpanElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const popId = useId();
  const shown = open || hovered;

  const cancelClose = () => {
    if (closeTimer.current === undefined) return;
    window.clearTimeout(closeTimer.current);
    closeTimer.current = undefined;
  };

  useEffect(() => cancelClose, []);

  /* 点外面 / 滚动 / 改窗口大小 / Esc 都收起 —— 与额度胶囊、KPI 明细浮层同一套处理
     （浮层是绝对定位的，页面一滚位置就歪了） */
  useEffect(() => {
    if (!shown) return;
    const close = () => {
      setOpen(false);
      setHovered(false);
    };
    /* 点击打开时把焦点送进浮层，让读屏软件念出说明；悬停展开不抢焦点 ——
       鼠标只是路过胶囊，焦点被拽走会打断键盘用户。preventScroll 必须带上：
       焦点滚进视口会触发全局 scroll 监听，浮层会在打开的一瞬间被自己关上 */
    if (open) popRef.current?.focus({ preventScroll: true });
    const onDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) close();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      close();
      triggerRef.current?.focus();
    };
    const onScroll = () => {
      setOpen(false);
      setHovered(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', onScroll);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', onScroll);
    };
  }, [shown, open]);

  return (
    <span
      className="sources-link"
      ref={rootRef}
      /* 只认鼠标：触屏点按会先发一次 pointerenter，若也当成悬停，浮层就永远关不掉 */
      onPointerEnter={(event) => {
        if (event.pointerType !== 'mouse') return;
        cancelClose();
        setHovered(true);
      }}
      onPointerLeave={(event) => {
        if (event.pointerType !== 'mouse') return;
        cancelClose();
        /* 胶囊与浮层之间有 10px 空隙，指针横穿时会先 leave 再进入浮层：
           留一小段宽限，等它落进浮层（进入后 onPointerEnter 会取消这次收起） */
        closeTimer.current = window.setTimeout(() => {
          closeTimer.current = undefined;
          setHovered(false);
        }, 160);
      }}
    >
      <button
        ref={triggerRef}
        type="button"
        className="sources-trigger"
        aria-expanded={shown}
        aria-haspopup="dialog"
        aria-controls={popId}
        onClick={() => {
          /* 悬停已展开时，第一下点击是「钉住」（鼠标移开也不收）；已钉住时再点
             才收起。同时清掉 hovered，否则鼠标还停在胶囊上，浮层会「点不掉」 */
          setOpen(!open);
          setHovered(false);
        }}
      >
        {/* 图标脱离文档流（见 .sources-icon）：作为 flex 项时，按钮的基线会落在
            图标底边上，胶囊里的文字就会比副标题高出一两像素 */}
        <span className="sources-icon" aria-hidden="true">
          <IconInfo size={13} />
        </span>
        {t('managedSources.trigger')}
      </button>

      {shown ? (
        <div
          id={popId}
          ref={popRef}
          className="sources-pop"
          role="dialog"
          aria-label={t('managedSources.title')}
          tabIndex={-1}
        >
          <div className="sources-pop-title">{t('managedSources.title')}</div>
          <ul className="sources-pop-list">
            <li>{t('managedSources.manual')}</li>
            <li>{t('managedSources.auto')}</li>
            <li>
              {local.container
                ? t('managedSources.localContainer')
                : t('managedSources.local')}
            </li>
          </ul>
        </div>
      ) : null}
    </span>
  );
}

/**
 * 页顶的一条「面板本机尚未纳入安全管控」提示：管理员、未导入、且不是容器部署
 * 时才渲染，点一下就能导入。
 *
 * 来源说明不在这里 —— 各页把它做成页头副标题旁的 `ManagedSourcesHint` 胶囊，
 * 正文里这一块只留导入入口。
 */
export function LocalHostNotice() {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const local = useLocalHost();
  const [busy, setBusy] = useState(false);

  /* 容器部署不提示导入本机：容器里读到的 /var/log、/proc 是容器自己的，
     把它们端上来只会让人误会面板坏了。 */
  const showImport =
    local.isAdmin && Boolean(local.state) && !local.enabled && !local.container;

  const doImport = async () => {
    setBusy(true);
    try {
      await sshLocalApi.importLocal();
      toast.success(t('localHost.imported'), t('localHost.importedHint'));
      /* 导入之后「本机」才会出现在各页面的作用域里，把所有查询重取一遍 */
      await qc.invalidateQueries();
    } catch {
      toast.error(t('localHost.importFailed'), t('localHost.importFailedHint'));
    } finally {
      setBusy(false);
    }
  };

  return showImport ? (
    <Notice
      tone="info"
      title={t('localHost.noticeTitle')}
      action={
        <Button size="sm" loading={busy} onClick={() => void doImport()}>
          {t('localHost.importAction')}
        </Button>
      }
    >
      <span className="fs-sm">{t('localHost.noticeBody')}</span>
    </Notice>
  ) : null;
}
