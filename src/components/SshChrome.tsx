/* ==========================================================================
   pvecenter — SSH 安全两页共用的紧凑版式件

   与「端口进程」页同一套版式语言：
     · 读数带只占一条，数字在前、标签在后，不做大卡片；
     · 面板头部一行放齐标题、视图切换与筛选；
     · 筛选片适合 3–4 个互斥视图，计数直接跟在标签后。
   ========================================================================== */

import type { ReactNode } from 'react';

export type SshStatTone = 'accent' | 'warning' | 'danger' | 'success';

export interface SshStatItem {
  key: string;
  label: string;
  value: ReactNode;
  hint?: string;
  tone?: SshStatTone;
}

/** 页首读数带：只读数字，不加边框块、不换行堆高 */
export function SshStatBar({
  items,
  note,
  ariaLabel,
}: {
  items: SshStatItem[];
  note?: ReactNode;
  ariaLabel: string;
}) {
  return (
    <section className="sshs-statbar" aria-label={ariaLabel}>
      {items.map((item) => (
        <div
          key={item.key}
          className={`sshs-stat${item.tone ? ` is-${item.tone}` : ''}`}
          title={item.hint}
        >
          <span className="sshs-stat-value">{item.value}</span>
          <span className="sshs-stat-label">{item.label}</span>
        </div>
      ))}
      {note ? <div className="sshs-statbar-note">{note}</div> : null}
    </section>
  );
}

/** 计数型分段筛选：比 segmented 更轻，计数直接跟在标签后 */
export function SshChipTabs<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
}: {
  value: T;
  onChange: (value: T) => void;
  options: Array<{
    value: T;
    label: string;
    count?: number;
    tone?: 'danger' | 'warning' | 'success';
  }>;
  ariaLabel: string;
}) {
  return (
    <div className="sshs-chiptabs" role="tablist" aria-label={ariaLabel}>
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="tab"
            aria-selected={active}
            className={[
              'sshs-chiptab',
              active ? 'is-active' : '',
              option.tone ? `is-${option.tone}` : '',
            ]
              .filter(Boolean)
              .join(' ')}
            onClick={() => onChange(option.value)}
          >
            {option.label}
            {option.count != null ? <em>{option.count}</em> : null}
          </button>
        );
      })}
    </div>
  );
}
