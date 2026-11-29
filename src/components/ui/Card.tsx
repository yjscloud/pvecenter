/* ==========================================================================
   pvecenter — Card / Panel
   ========================================================================== */

import { createContext, useContext, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { IconChevronDown } from '../Icons';
import { useT } from '../../i18n';
import { Sparkline } from './Sparkline';

/**
 * 折叠状态经 Context 下传给 CardHeader：卡片可折叠时，按钮要渲染在标题栏
 * 右侧（那里才有位置，也符合「标题即开关」的直觉），而状态归 Card 管。
 */
interface CardCollapse {
  open: boolean;
  toggle: () => void;
}

const CardCollapseContext = createContext<CardCollapse | null>(null);

export interface CardProps {
  children: ReactNode;
  className?: string;
  /** DOM id：页内区块导航的锚点目标（见 layout.css 的 .page-block） */
  id?: string;
  /** 内边距，默认 true */
  padded?: boolean;
  /** 悬浮高亮（可点击卡片）*/
  interactive?: boolean;
  onClick?: () => void;
  /** 无障碍：点击卡的描述 */
  ariaLabel?: string;
  /**
   * 标题栏是否显示折叠按钮（默认开启）。
   * 没有 CardHeader 的卡片自然不会有按钮 —— 没有标题栏就没地方放。
   */
  collapsible?: boolean;
  /** 初始是否展开，默认 true */
  defaultOpen?: boolean;
}

export function Card({
  children,
  className,
  id,
  padded = true,
  interactive = false,
  onClick,
  ariaLabel,
  collapsible = true,
  defaultOpen = true,
}: CardProps) {
  const [open, setOpen] = useState(defaultOpen);

  const collapse = useMemo<CardCollapse | null>(
    () =>
      collapsible
        ? { open, toggle: () => setOpen((value) => !value) }
        : null,
    [collapsible, open],
  );

  const classes = [
    'card',
    padded ? 'card-padded' : '',
    interactive ? 'card-interactive' : '',
    collapsible ? 'card-collapsible' : '',
    collapsible && !open ? 'is-collapsed' : '',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ');

  /* 收起时隐藏标题栏以外的一切，由 .card.is-collapsed 的 CSS 负责；
     这里只保证 Context 能到达 CardHeader。 */
  const content = (
    <CardCollapseContext.Provider value={collapse}>
      {children}
    </CardCollapseContext.Provider>
  );

  if (interactive || onClick) {
    return (
      <div
        className={classes}
        id={id}
        onClick={onClick}
        role="button"
        tabIndex={0}
        aria-label={ariaLabel}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onClick?.();
          }
        }}
      >
        {content}
      </div>
    );
  }

  return (
    <div className={classes} id={id}>
      {content}
    </div>
  );
}

/* --------------------------------------------------------------------------- */

export interface CardHeaderProps {
  title: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  icon?: ReactNode;
}

export function CardHeader({ title, subtitle, actions, icon }: CardHeaderProps) {
  const t = useT();
  const collapse = useContext(CardCollapseContext);

  return (
    <div
      className={`card-header ${collapse ? 'card-header-collapsible' : ''}`}
      /* 整条标题栏都是开关，不必非去瞄准右侧那个小按钮。
         刻意不加 role="button"：标题栏里已经有标题、操作按钮等可交互元素，
         再声明一次按钮会造成嵌套交互，反而干扰读屏。
         键盘与屏幕阅读器依旧走那个带 aria-expanded 的折叠按钮。 */
      onClick={collapse ? collapse.toggle : undefined}
    >
      <div className="card-header-main">
        {icon ? <span className="card-header-icon">{icon}</span> : null}
        <div className="card-header-text">
          <h3 className="card-title">{title}</h3>
          {subtitle ? <div className="card-subtitle">{subtitle}</div> : null}
        </div>
      </div>
      {actions || collapse ? (
        <div
          className="card-header-actions"
          /* 保存 / 刷新这类操作不该顺带把卡片折叠掉 */
          onClick={(event) => event.stopPropagation()}
        >
          {actions}
          {collapse ? (
            <button
              type="button"
              className="card-collapse-btn"
              aria-expanded={collapse.open}
              aria-label={collapse.open ? t('card.collapseAria') : t('card.expandAria')}
              title={collapse.open ? t('card.collapse') : t('card.expand')}
              onClick={(event) => {
                /* 阻止冒泡，否则会连同标题栏的点击一起触发，等于点了两次 */
                event.stopPropagation();
                collapse.toggle();
              }}
            >
              <IconChevronDown size={16} />
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/* --------------------------------------------------------------------------- */

export function CardBody({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return <div className={`card-body ${className ?? ''}`}>{children}</div>;
}

/* ---------------------------------------------------------------------------
   键值对展示（详情页常用）
   --------------------------------------------------------------------------- */

export function InfoRow({
  label,
  value,
  mono = false,
  className,
  title,
}: {
  label: ReactNode;
  value: ReactNode;
  mono?: boolean;
  className?: string;
  /** 整行的悬停说明：用来交代这个值是怎么来的、有什么前提 */
  title?: string;
}) {
  return (
    <div className={`info-row ${className ?? ''}`} title={title}>
      <span className="info-label">{label}</span>
      <span className={`info-value ${mono ? 'mono' : ''}`}>{value}</span>
    </div>
  );
}

export function InfoGrid({ children }: { children: ReactNode }) {
  return <div className="info-grid">{children}</div>;
}

/* ---------------------------------------------------------------------------
   KPI 卡片
   --------------------------------------------------------------------------- */

export type KpiTone = 'accent' | 'success' | 'warning' | 'danger' | 'neutral';

export interface KpiCardProps {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  icon?: ReactNode;
  tone?: KpiTone;
  /** 底部进度条（0~100） */
  progress?: number;
  /** 进度条颜色覆盖 */
  progressColor?: string;
  loading?: boolean;
  /**
   * 传了就把整张卡渲染成按钮（用于「点开看明细」这类卡片，如用户页的「总计」）。
   * 只换了宿主元素，外观与普通卡完全一致（按钮默认样式的重置见 CSS 的
   * ``button.kpi-card``）。
   */
  onClick?: () => void;
  /** 可点时的悬停说明 */
  title?: string;
  /**
   * 主指标卡（视觉焦点）。
   *
   * 一排 KPI 里只应有一张带这个标记：它把「这个集群现在怎么样」这一条结论
   * 放大，其余卡降级为支撑读数。样式差异见 CSS `.kpi-card.is-featured`。
   */
  featured?: boolean;
  /** 最近若干采样值（时间先后），有 2 个以上时画一条迷你趋势线 */
  trend?: number[];
}

export function KpiCard({
  label,
  value,
  hint,
  icon,
  tone = 'accent',
  progress,
  progressColor,
  loading = false,
  onClick,
  title,
  featured = false,
  trend,
}: KpiCardProps) {
  const t = useT();
  const featureClass = featured ? ' is-featured' : '';
  const trendColor = progressColor ?? `var(--${tone === 'neutral' ? 'accent' : tone})`;

  if (loading) {
    return (
      <div
        className={`kpi-card${featureClass}`}
        role="status"
        aria-label={t('common.loading')}
      >
        <div className="skeleton skeleton-text" style={{ width: '40%' }} />
        <div
          className="skeleton skeleton-text"
          style={{ width: '60%', height: 26, marginTop: 10 }}
        />
        <div
          className="skeleton skeleton-text"
          style={{ width: '80%', marginTop: 12 }}
        />
      </div>
    );
  }

  const body = (
    <>
      <div className="kpi-top">
        <span className="kpi-label">{label}</span>
        {icon ? (
          <span className={`kpi-icon kpi-icon-${tone}`} aria-hidden="true">
            {icon}
          </span>
        ) : null}
      </div>
      <div className="kpi-value">{value}</div>
      {hint ? <div className="kpi-hint">{hint}</div> : null}
      {trend && trend.length > 2 ? (
        <div className="kpi-spark">
          <Sparkline points={trend} color={trendColor} width={112} height={26} />
        </div>
      ) : null}
      {progress !== undefined ? (
        <div className="kpi-progress" role="presentation">
          <div
            className="kpi-progress-fill"
            /* 进度条做成实心色块，不再加外发光：一排五张卡同时发光时，
               反倒是「哪里有问题」这个信息被淹掉了（浅色主题下尤其明显）。
               纹理兜底：中高占用时叠一层斜纹，弱色觉用户不必只靠蓝/橙/红。 */
            style={{
              width: `${Math.min(100, Math.max(0, progress))}%`,
              background: progressColor ?? `var(--${tone === 'neutral' ? 'accent' : tone})`,
              backgroundImage:
                progress >= 50
                  ? 'repeating-linear-gradient(45deg, rgba(255,255,255,.4) 0 2px, transparent 2px 5px)'
                  : undefined,
            }}
          />
        </div>
      ) : null}
    </>
  );

  /* 可点的那张换成 <button>：键盘（Enter / 空格）与焦点圈都是白拿的，
     而点击语义本来就该由按钮承担（div + onClick 是「能点但读屏不知道」） */
  if (onClick) {
    return (
      <button
        type="button"
        className={`kpi-card kpi-${tone} is-clickable${featureClass}`}
        onClick={onClick}
        title={title}
      >
        {body}
      </button>
    );
  }

  return <div className={`kpi-card kpi-${tone}${featureClass}`}>{body}</div>;
}

/* ---------------------------------------------------------------------------
   连体统计条：一排指标共用一张外框，内部用发丝线分格。

   与 KpiCard 的区别只在容器：单张卡有自己的边框 / 阴影，四张并排会让页面
   出现四块同等重量的「盒子」，标题区被读成一排卡片；连体条只保留一个外框，
   数字、标签、说明仍按格排列，视线沿一条横线扫读。
   --------------------------------------------------------------------------- */

export interface StatStripProps {
  children: ReactNode;
  /** 桌面列数；窄屏由 CSS 统一折成 2 列 / 1 列 */
  columns?: 2 | 3 | 4 | 5;
  /** 无障碍分组名（可选） */
  label?: string;
  /** flush：嵌在已有卡片里，去掉外框与阴影，只保留格间分隔 */
  variant?: 'page' | 'flush';
  /** sm：更紧凑的字体与内边距（用于弹窗 / 详情面板内部） */
  size?: 'md' | 'sm';
  className?: string;
}

export function StatStrip({
  children,
  columns = 4,
  label,
  variant = 'page',
  size = 'md',
  className,
}: StatStripProps) {
  return (
    <div
      className={[
        'stat-strip',
        variant === 'flush' ? 'stat-strip--flush' : '',
        size === 'sm' ? 'stat-strip--sm' : '',
        className ?? '',
      ]
        .filter(Boolean)
        .join(' ')}
      data-cols={columns}
      role={label ? 'group' : undefined}
      aria-label={label}
    >
      {children}
    </div>
  );
}

export interface StatCellProps {
  label: ReactNode;
  value: ReactNode;
  hint?: ReactNode;
  icon?: ReactNode;
  tone?: KpiTone;
  /** 底部进度条（0~100） */
  progress?: number;
  progressColor?: string;
  /** 最近若干采样值（时间先后），有 2 个以上时画一条迷你趋势线 */
  trend?: number[];
  loading?: boolean;
  /** 可点整格（覆盖一层透明按钮，键盘可达） */
  onClick?: () => void;
  title?: string;
  /** 可点格的读屏名称 */
  ariaLabel?: string;
  /** 配合 onClick 的展开态（用户页「用户总数」） */
  expanded?: boolean;
  /** 格内附加内容（例如明细浮层） */
  children?: ReactNode;
  className?: string;
}

export function StatCell({
  label,
  value,
  hint,
  icon,
  tone = 'accent',
  progress,
  progressColor,
  trend,
  loading = false,
  onClick,
  title,
  ariaLabel,
  expanded,
  children,
  className,
}: StatCellProps) {
  const t = useT();
  const interactive = Boolean(onClick);
  const trendColor = progressColor ?? `var(--${tone === 'neutral' ? 'accent' : tone})`;

  return (
    <div
      className={[
        'stat-cell',
        `stat-tone-${tone}`,
        interactive ? 'is-interactive' : '',
        loading ? 'is-loading' : '',
        className ?? '',
      ]
        .filter(Boolean)
        .join(' ')}
      title={interactive ? title : undefined}
      role={loading ? 'status' : undefined}
      aria-label={loading ? t('common.loading') : undefined}
      aria-busy={loading || undefined}
    >
      {interactive ? (
        <button
          type="button"
          className="stat-cell-hit"
          aria-label={
            ariaLabel ??
            (typeof label === 'string' ? label : t('common.details'))
          }
          aria-expanded={expanded}
          aria-haspopup={expanded === undefined ? undefined : 'dialog'}
          onClick={onClick}
        />
      ) : null}

      {icon ? (
        <span className="stat-cell-icon" aria-hidden="true">
          {icon}
        </span>
      ) : null}

      <div className="stat-cell-body">
        {loading ? (
          <>
            <div
              className="skeleton skeleton-text"
              style={{ width: '38%', height: 22, marginBottom: 8 }}
            />
            <div className="skeleton skeleton-text" style={{ width: '56%' }} />
            <div
              className="skeleton skeleton-text"
              style={{ width: '78%', marginTop: 7 }}
            />
          </>
        ) : (
          <>
            <div className="stat-cell-value">{value}</div>
            <div className="stat-cell-label">{label}</div>
            {hint ? (
              <div
                className="stat-cell-hint"
                title={typeof hint === 'string' ? hint : undefined}
              >
                {hint}
              </div>
            ) : null}
            {trend && trend.length > 1 ? (
              <div className="stat-cell-spark" aria-hidden="true">
                <Sparkline points={trend} color={trendColor} width={112} height={22} />
              </div>
            ) : null}
            {progress !== undefined ? (
              <div className="stat-cell-progress" role="presentation">
                <div
                  className="stat-cell-progress-fill"
                  style={{
                    width: `${Math.min(100, Math.max(0, progress))}%`,
                    background: trendColor,
                  }}
                />
              </div>
            ) : null}
          </>
        )}
      </div>

      {children}
    </div>
  );
}
