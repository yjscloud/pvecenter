/* ==========================================================================
   pvecenter — 子页面切换条

   与「应急响应」页同一套页签：图标 + 名称 + 计数，当前项用品牌色下划线标出，
   整条底部一条发丝线与内容分开。

   两种用法：
     · 同一路由内的视图切换：传 onChange，渲染成 role="tab" 的按钮；
     · 两条真实路由：每项带 to，渲染成 <Link>，容器换成 <nav>，当前项用
       aria-current="page"（链接不是页签，不写 role="tablist"）。

   side 放右侧的主机选择 / 动作 / 状态注脚 —— 与页签同处一行，窄屏折到下一行。
   ========================================================================== */

import type { ReactNode } from 'react';
import { Link } from 'react-router';

export interface TabBarItem<K extends string> {
  key: K;
  label: ReactNode;
  icon?: ReactNode;
  /** 计数徽标；null / undefined 不显示（数据未到时可传 '—'） */
  count?: ReactNode;
  /** 计数需要提醒时上状态色；为 0 时不传，保持中性灰 */
  countTone?: 'warning' | 'danger';
  /** 悬停提示 */
  hint?: string;
  /** 有 to 就渲染成链接（真实路由），而不是按钮 */
  to?: string;
}

export function TabBar<K extends string>({
  items,
  active,
  ariaLabel,
  onChange,
  side,
}: {
  items: ReadonlyArray<TabBarItem<K>>;
  active: K;
  ariaLabel: string;
  onChange?: (key: K) => void;
  side?: ReactNode;
}) {
  const asLinks = items.length > 0 && items.every((item) => item.to != null);

  const tabs = items.map((item) => {
    const selected = item.key === active;
    const className = `tab${selected ? ' is-active' : ''}`;
    const body = (
      <>
        {item.icon ? (
          <span className="tab-icon" aria-hidden="true">
            {item.icon}
          </span>
        ) : null}
        {item.label}
        {item.count != null ? (
          <span
            className={`tab-count${item.countTone ? ` is-${item.countTone}` : ''}`}
            aria-hidden="true"
          >
            {item.count}
          </span>
        ) : null}
      </>
    );

    if (item.to != null) {
      return (
        <Link
          key={item.key}
          to={item.to}
          className={className}
          aria-current={selected ? 'page' : undefined}
          title={item.hint}
        >
          {body}
        </Link>
      );
    }

    return (
      <button
        key={item.key}
        type="button"
        role="tab"
        aria-selected={selected}
        className={className}
        title={item.hint}
        onClick={onChange ? () => onChange(item.key) : undefined}
      >
        {body}
      </button>
    );
  });

  return (
    <div className="tabbar">
      {asLinks ? (
        <nav className="tabs" aria-label={ariaLabel}>
          {tabs}
        </nav>
      ) : (
        <div className="tabs" role="tablist" aria-label={ariaLabel}>
          {tabs}
        </div>
      )}
      {side ? <div className="tabbar-side">{side}</div> : null}
    </div>
  );
}
