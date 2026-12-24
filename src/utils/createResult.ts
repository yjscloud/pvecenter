/* ==========================================================================
   pvecenter — 创建结果（创建页 → 列表页）
   ==========================================================================

   创建是独立整页（/vms/new、/lxc/new），提交成功后要回到列表，并且要说明
   「刚才建了什么、成没成」。两件事都发生在一次导航里，所以结果直接挂在
   react-router 的 location.state 上：

     * 不需要给列表页加模块级单例或全局 store —— 它只是**这一次导航**的附带
       信息，前进 / 后退时每条历史记录各自带着自己那份，不会串；
     * 列表页读完即可清掉（见 GuestList），刷新后不会又弹一次。

   为什么阶段用 done / warning / failed / skipped / unknown 这套名字：它与
   components/BatchCreateProgress 的逐台判定完全同源 —— 那张进度表就是结果的
   来源，两边共用一套徽标与词条，用户不会在「创建中」和「回到列表后」看到
   两套叫法。``running`` 不在这里：能离开创建页时任务都已经有结论了。
   ========================================================================== */

import type { BadgeVariant, DiskResult } from '../api/types';
import type { MessageKey } from '../i18n';

export type CreatePhase = 'done' | 'warning' | 'failed' | 'skipped' | 'unknown';

/** 阶段 → 徽标与词条。与 BatchCreateProgress 共用，避免两处文案走偏。 */
export const CREATE_PHASE_META: Record<
  CreatePhase,
  { variant: BadgeVariant; key: MessageKey }
> = {
  done: { variant: 'success', key: 'batchCreate.doneOne' },
  warning: { variant: 'warning', key: 'batchCreate.warnOne' },
  failed: { variant: 'danger', key: 'batchCreate.failedOne' },
  skipped: { variant: 'neutral', key: 'batchCreate.skippedOne' },
  unknown: { variant: 'warning', key: 'batchCreate.unknownOne' },
};

/** 逐台结果的一行 */
export interface CreateResultRow {
  node: string;
  vmid?: number | null;
  name?: string;
  phase: CreatePhase;
  /** 失败原因 / 警告说明。没有就不显示连字符以外的内容 */
  note?: string;
  /** 额外数据盘 / 挂载点逐块处理结果（没有加盘时不带） */
  diskResults?: DiskResult[];
}

/** 随导航带过去的一整批创建结果 */
export interface CreateResultPayload {
  kind: 'qemu' | 'lxc';
  rows: CreateResultRow[];
}

/** 同一批的各档台数。列表页的标题只按这几档决定说法，不再重复判定。 */
export function createResultCounts(rows: CreateResultRow[]) {
  const count = (phase: CreatePhase) =>
    rows.filter((row) => row.phase === phase).length;
  const ok = count('done') + count('warning');
  return {
    total: rows.length,
    ok,
    warned: count('warning'),
    failed: count('failed'),
    skipped: count('skipped'),
    unknown: count('unknown'),
  };
}

/**
 * 单台创建的结果。页面拿到的只有 vmid / 节点 / 名称（批量才有逐台轮询表），
 * 这里补成和批量同一个形状，列表页因此只需要认识一种 payload。
 *
 * ``warn`` 是「建成了但有话说」（例如系统盘没扩到规格容量）：它能让人在列表
 * 顶上就看到这句，而不是回头去 PVE 里翻。
 */
export function singleCreateResult(
  kind: 'qemu' | 'lxc',
  vmid: number,
  node?: string,
  name?: string,
  warn?: string,
  diskResults?: DiskResult[],
): CreateResultPayload {
  return {
    kind,
    rows: [
      {
        node: node || '—',
        vmid,
        name,
        phase: warn ? 'warning' : 'done',
        note: warn,
        diskResults: diskResults?.length ? diskResults : undefined,
      },
    ],
  };
}

/**
 * 从导航 state 里取出创建结果。
 *
 * 路由 state 的类型是 ``any``：别处也可能往 state 里放东西（例如来源标记），
 * 所以这里做一次形状校验，拿不到就返回 null，列表页安静地不显示提示卡 ——
 * 不要为一个提示卡在主页面上抛错。
 */
export function readCreateResult(state: unknown): CreateResultPayload | null {
  if (!state || typeof state !== 'object') return null;
  const payload = (state as { createResult?: CreateResultPayload }).createResult;
  if (!payload || !Array.isArray(payload.rows) || payload.rows.length === 0) {
    return null;
  }
  return payload;
}
