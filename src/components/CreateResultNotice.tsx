/* ==========================================================================
   pvecenter — 创建结果提示卡（挂在列表页顶部）
   ==========================================================================

   创建向导提交成功后会跳回列表，这张卡说明「刚才建了什么、成没成」。它刻意
   与批量操作结果（components/BulkResultNotice）长得一样：

     * 位置一样：都在列表顶上、批量操作条上面，用户不需要找第二处；
     * 形状一样：一行结论 + 右侧「查看明细 / 关闭」，展开后是逐台表格；
     * 默认展开规则一样：**有失败才摊开**，全成功就收起成一行。

   与 BulkResultNotice 的差别只在「数据形状」：那边是批量动作的
   ``BulkResponse``，这边是创建结果 ``CreateResultPayload``（逐台阶段来自
   BatchCreateProgress 的轮询结论）。所以两处共用同一套 .bulk-detail 样式与
   batchCreate.* 徽标文案，不另起一套说法。
   ========================================================================== */

import { useState } from 'react';
import { Notice } from './ui/EmptyState';
import { Button } from './ui/Button';
import { Badge } from './ui/Badge';
import { IconChevronDown } from './Icons';
import { useT } from '../i18n';
import {
  CREATE_PHASE_META,
  createResultCounts,
  type CreateResultPayload,
} from '../utils/createResult';

export interface CreateResultNoticeProps {
  payload: CreateResultPayload;
  onClose: () => void;
}

export function CreateResultNotice({ payload, onClose }: CreateResultNoticeProps) {
  const t = useT();
  const { rows, kind } = payload;
  const { total, ok, warned, failed, skipped, unknown } = createResultCounts(rows);
  const target = kind === 'qemu' ? t('createResult.vm') : t('createResult.lxc');

  const hasFailure = failed + skipped > 0;
  /* 有失败就默认摊开：此刻唯一想知道的就是「哪台没建成、为什么」。
     全成功则收起，别为了一条「都成功了」再多占半屏。 */
  const [open, setOpen] = useState(hasFailure);

  const single = total === 1 ? rows[0] : null;
  /* 额外硬盘逐块结果：单台创建和批量创建都会带回来（没加盘时为空）。
     有失败的硬盘就默认把这块明细摊开 —— 用户最想知道的正是「哪块没加上」。 */
  const diskRows = rows.flatMap((row) =>
    (row.diskResults ?? []).map((disk) => ({
      ...disk,
      node: row.node,
      vmid: row.vmid,
      name: row.name,
    })),
  );
  const diskFailed = diskRows.filter((disk) => !disk.ok).length;
  const [diskOpen, setDiskOpen] = useState(diskFailed > 0);

  /* 机器都建成了、但某块额外盘没加上：不是失败，也不能报成干净的绿灯 */
  const diskWarning = !hasFailure && unknown === 0 && diskFailed > 0;
  const tone: 'success' | 'warning' | 'danger' = hasFailure
    ? 'danger'
    : unknown > 0 || diskWarning
      ? 'warning'
      : 'success';

  let title: string;
  if (single && !hasFailure && unknown === 0 && !diskWarning) {
    /* 建一台成功最常发生：标题直接点名「虚拟机创建完成」，不必报台数 */
    title = t('createResult.singleTitle', { target });
  } else if (diskWarning) {
    title = t('createResult.titleDiskPartial', { failed: diskFailed });
  } else if (ok === total) {
    title =
      warned > 0
        ? t('createResult.titleAllOkWarn', { ok, warn: warned })
        : t('createResult.titleAllOk', { ok });
  } else if (ok > 0 && hasFailure) {
    title = t('createResult.titlePartial', { ok, failed: failed + skipped });
  } else if (ok === 0 && hasFailure) {
    title = t('createResult.titleFailed', { failed: failed + skipped });
  } else {
    title = t('createResult.titleUnknown', { unknown });
  }

  /* 说明行：成功时告诉人去哪儿看，失败时把人指向明细里的原因。
     单台建成了但有警告（例如系统盘没到规格容量）时，把那条说明一起摆在
     这里 —— 单台没有明细表可展开，不写出来就再没地方能看到它。 */
  let body: string;
  if (single && hasFailure) {
    body = single.note || t('createResult.bodyFailed');
  } else if (single) {
    body = [
      t('createResult.bodyOk', {
        target: [`${single.node}/${single.vmid ?? '—'}`, single.name]
          .filter(Boolean)
          .join(' · '),
      }),
      single.note,
    ]
      .filter(Boolean)
      .join(' · ');
  } else if (hasFailure) {
    body = t('createResult.bodyPartial', { ok, failed: failed + skipped });
  } else {
    body = t('createResult.bodyBatchOk');
  }

  return (
    <Notice
      tone={tone}
      title={title}
      action={
        <div className="flex items-center gap-8">
          {diskRows.length ? (
            <Button
              size="sm"
              variant="secondary"
              iconRight={
                <span className={`bulk-caret ${diskOpen ? 'is-open' : ''}`}>
                  <IconChevronDown size={13} />
                </span>
              }
              aria-expanded={diskOpen}
              onClick={() => setDiskOpen((value) => !value)}
            >
              {diskOpen
                ? t('bulk.collapse')
                : t('createResult.diskExpand', { count: diskRows.length })}
            </Button>
          ) : null}
          {total > 1 ? (
            <Button
              size="sm"
              variant="secondary"
              iconRight={
                <span className={`bulk-caret ${open ? 'is-open' : ''}`}>
                  <IconChevronDown size={13} />
                </span>
              }
              aria-expanded={open}
              onClick={() => setOpen((value) => !value)}
            >
              {open ? t('bulk.collapse') : t('bulk.expand', { count: total })}
            </Button>
          ) : null}
          <Button size="sm" variant="ghost" onClick={onClose}>
            {t('common.close')}
          </Button>
        </div>
      }
    >
      <div className="flex flex-col gap-8">
        <span className="fs-sm text-secondary">{body}</span>
        {diskOpen && diskRows.length ? (
          <div className="bulk-detail-scroll">
            <table className="bulk-detail-table">
              <caption className="sr-only">
                {t('createResult.diskTableCaption')}
              </caption>
              <thead>
                <tr>
                  <th scope="col">{t('quickDeploy.diskColPurpose')}</th>
                  {total > 1 ? (
                    <th scope="col">{t('bulk.colTarget')}</th>
                  ) : null}
                  <th scope="col">{t('quickDeploy.diskColStorage')}</th>
                  <th scope="col">{t('quickDeploy.diskColSize')}</th>
                  <th scope="col">{t('bulk.colResult')}</th>
                  <th scope="col">{t('bulk.colNote')}</th>
                </tr>
              </thead>
              <tbody>
                {diskRows.map((disk) => (
                  <tr
                    key={`${disk.node}-${disk.vmid ?? 'x'}-${disk.index}`}
                    className={disk.ok ? '' : 'is-failed'}
                  >
                    <td className="fs-sm">
                      {t('quickDeploy.diskCardTitle', { n: disk.index + 1 })}
                    </td>
                    {total > 1 ? (
                      <td className="mono fs-sm">
                        {disk.node}/{disk.vmid ?? '—'}
                        {disk.name ? (
                          <span className="bulk-detail-name fs-xs text-muted">
                            {disk.name}
                          </span>
                        ) : null}
                      </td>
                    ) : null}
                    <td className="mono fs-sm">
                      {disk.storage || '—'}
                      {disk.mount ? ` · ${disk.mount}` : ''}
                      {disk.key ? (
                        <span className="fs-xs text-muted"> ({disk.key})</span>
                      ) : null}
                    </td>
                    <td className="fs-sm">{disk.size} GB</td>
                    <td>
                      <Badge
                        variant={disk.ok ? 'success' : 'danger'}
                        size="sm"
                        dot
                      >
                        {disk.ok
                          ? t('quickDeploy.batchAddResultOk')
                          : t('quickDeploy.batchAddResultFail')}
                      </Badge>
                    </td>
                    <td className="fs-xs text-muted bulk-detail-error">
                      {disk.error || '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
        {open && total > 1 ? (
          /* 台数上限 50（批量下发），表格自己滚，不把列表页顶下去 */
          <div className="bulk-detail-scroll">
            <table className="bulk-detail-table">
              <caption className="sr-only">
                {t('createResult.tableCaption', { target })}
              </caption>
              <thead>
                <tr>
                  <th scope="col">{t('bulk.colTarget')}</th>
                  <th scope="col">{t('bulk.colName')}</th>
                  <th scope="col">{t('bulk.colResult')}</th>
                  <th scope="col">{t('bulk.colNote')}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const meta = CREATE_PHASE_META[row.phase];
                  return (
                    <tr
                      key={`${row.node}-${row.vmid ?? 'x'}-${row.name ?? ''}`}
                      className={row.phase === 'failed' ? 'is-failed' : ''}
                    >
                      <td className="mono fs-sm">
                        {row.node}/{row.vmid ?? '—'}
                      </td>
                      <td className="fs-sm">
                        <span className="truncate bulk-detail-name">
                          {row.name || '—'}
                        </span>
                      </td>
                      <td>
                        <Badge variant={meta.variant} size="sm" dot>
                          {t(meta.key)}
                        </Badge>
                      </td>
                      <td className="fs-xs text-muted bulk-detail-error">
                        {row.note || '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
    </Notice>
  );
}
