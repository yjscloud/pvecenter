/* ==========================================================================
   pvecenter — 规格变更的资源对照 / 目标预览

   单台弹窗回答的是「这台从什么变成什么」：每项资源一张卡，写当前值、变更后
   值与增减量（+2C / −4G），方向决定卡片底色（增绿 / 减橙）。

   批量弹窗回答的是另一个问题 ——「这一批会变成什么」。每台机器的当前值不同，
   所以「当前」一侧给的是区间（如 2–8C），右侧是统一目标；方向由 chip 里的
   台数分布说清楚（8 台提升 / 2 台降低 / 2 台不变），整批只升或只降时卡片
   仍按单台的绿 / 橙底色呈现。系统盘在虚拟机上读不到可靠容量，只写「只增不减」
   的规则与目标下限。
   ========================================================================== */

import type { ReactNode } from 'react';
import { IconArrowDown, IconArrowUp } from './Icons';

/** 单项资源的变更方向：none 表示有一边读不到（例如系统盘容量未知） */
export type DiffState = 'up' | 'down' | 'same' | 'none';

export function diffState(from: number | null, to: number | null): DiffState {
  if (from == null || to == null) return 'none';
  if (to > from) return 'up';
  if (to < from) return 'down';
  return 'same';
}

/** 三张卡共用的外框：标题 + 等宽三列（窄屏单列） */
export function SpecDiffPanel({
  title,
  bulk = false,
  note,
  children,
}: {
  title: string;
  /** 批量预览的 chip 更多，收窄得比单台更早切单列 */
  bulk?: boolean;
  /** 卡外的补充说明（批量：系统盘只增不减的规则），避免只有一张卡被撑高 */
  note?: string;
  children: ReactNode;
}) {
  return (
    <div className={`spec-diff${bulk ? ' is-bulk' : ''}`}>
      <span className="spec-diff-title">{title}</span>
      <div className="spec-diff-grid">{children}</div>
      {note ? <p className="spec-diff-foot">{note}</p> : null}
    </div>
  );
}

/** 单台：一项资源的对照卡，左侧当前值、右侧变更后值，右上角标出增减量 */
export function DiffTile({
  icon,
  label,
  from,
  to,
  state,
  chip,
  note,
  beforeLabel,
  afterLabel,
  aria,
}: {
  icon: ReactNode;
  label: string;
  from: string;
  to: string;
  state: DiffState;
  chip: string;
  note?: string;
  beforeLabel: string;
  afterLabel: string;
  aria: string;
}) {
  return (
    <div className={`spec-diff-tile is-${state}`} role="group" aria-label={aria}>
      <div className="spec-diff-tile-head">
        <span className="spec-diff-label">
          {icon}
          {label}
        </span>
        <span className="spec-diff-chip">
          {state === 'up' ? <IconArrowUp size={11} /> : null}
          {state === 'down' ? <IconArrowDown size={11} /> : null}
          {chip}
        </span>
      </div>
      <div className="spec-diff-move">
        <div className="spec-diff-cell">
          <span className="spec-diff-num mono">{from}</span>
          <span className="spec-diff-cap">{beforeLabel}</span>
        </div>
        <span className="spec-diff-sep" aria-hidden="true">
          →
        </span>
        <div className="spec-diff-cell">
          <span className="spec-diff-num mono is-to">{to}</span>
          <span className="spec-diff-cap">{afterLabel}</span>
        </div>
      </div>
      {note ? <span className="spec-diff-note">{note}</span> : null}
    </div>
  );
}

/** 批量：一项资源在整批里的增减分布 */
export interface BulkTally {
  up: number;
  down: number;
  same: number;
}

/** 批量卡片右上角的标签：方向统计 / 规则说明 */
export interface BulkChip {
  tone: 'up' | 'down' | 'same' | 'rule';
  text: string;
}

/** 批量：一项资源的汇总卡。当前值是一段区间（各机不同），右侧是统一目标 */
export function BulkTile({
  icon,
  label,
  from,
  to,
  beforeLabel,
  afterLabel,
  tone,
  chips,
  aria,
}: {
  icon: ReactNode;
  label: string;
  from: string;
  to: string;
  beforeLabel: string;
  afterLabel: string;
  tone: 'up' | 'down' | 'mixed' | 'same';
  chips: BulkChip[];
  aria: string;
}) {
  return (
    <div className={`spec-diff-tile is-${tone}`} role="group" aria-label={aria}>
      <div className="spec-diff-tile-head">
        <span className="spec-diff-label">
          {icon}
          {label}
        </span>
        <span className="spec-diff-chips">
          {chips.map((chip) => (
            <span className={`spec-diff-chip is-${chip.tone}`} key={chip.text}>
              {chip.text}
            </span>
          ))}
        </span>
      </div>
      <div className="spec-diff-move">
        <div className="spec-diff-cell">
          <span className="spec-diff-num mono">{from}</span>
          <span className="spec-diff-cap">{beforeLabel}</span>
        </div>
        <span className="spec-diff-sep" aria-hidden="true">
          →
        </span>
        <div className="spec-diff-cell">
          <span className="spec-diff-num mono is-to">{to}</span>
          <span className="spec-diff-cap">{afterLabel}</span>
        </div>
      </div>
    </div>
  );
}
