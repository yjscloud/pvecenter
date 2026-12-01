/* ==========================================================================
   pvecenter — 创建页右栏「用户可用下发额度」

   创建页有两套额度读数，口径不同，这里只把它们摆在一起、不改写任何判定：
     * quota：/vms/quota 或 /lxc/quota —— 「还能下发几台」，全局护栏与个人
       额度取最严，can_create 是提交按钮的唯一判据；
     * group：/quota/me 的 vm / ct 组 —— 名下的核数 / 内存 / 磁盘还剩多少。
   本次占用由调用方按当前表单计算（数量 × 规格），超出与否沿用 checkGuestSpec
   的结果。额度读数不可信（error）时只显示「读取中 / —」，不替后端下结论。
   ========================================================================== */

import { useMemo } from 'react';
import type { QuotaGroupReport, VmQuotaInfo } from '../api/types';
import { useT } from '../i18n';
import { formatNumber } from '../utils/format';

export interface QuotaOrderSpec {
  /** 本次要下发几台 */
  count: number;
  /**
   * 本次下单的资源总需求（单台规格 × 台数），不是单台值。
   * 核数 / 内存(MB) / 磁盘(GB) 拿不到的维度不显示、也不因此判定超额。
   */
  cores?: number | null;
  memory_mb?: number | null;
  disk_gb?: number | null;
}

export function QuotaAvailability({
  quota,
  group,
  order,
  countUnit,
  specOver = false,
  loading = false,
  compact = false,
}: {
  quota?: VmQuotaInfo | null;
  group?: QuotaGroupReport | null;
  order: QuotaOrderSpec;
  countUnit: string;
  /** 调用方用 checkGuestSpec 算出的规格越界 */
  specOver?: boolean;
  loading?: boolean;
  /** 下单摘要那一栏更窄，行距与说明压一档 */
  compact?: boolean;
}) {
  const t = useT();

  const remaining = quota?.limited ? quota.remaining : null;
  const unlimited = remaining === null;
  const readable = !loading && Boolean(quota);
  const countShort = !unlimited && remaining !== null && order.count > remaining;

  /* 扣减后的实际剩余：组额度是「当前已用」口径，下单时要把整单需求减掉，
     否则摘要会显示 300 GB 可剩、实际下单后只有 90 GB。读数不可信或某个维度
     不限时不动那个数字 —— 与 checkGuestSpec 的两条纪律一致。 */
  const netResources = useMemo(() => {
    if (!group || group.error || !group.remaining) return null;
    const net: Record<string, number> = {};
    const needs: Array<[string, number | null | undefined]> = [
      ['cores', order.cores],
      ['memory_mb', order.memory_mb],
      ['disk_gb', order.disk_gb],
    ];
    for (const [field, need] of needs) {
      const left = group.remaining[field];
      if (typeof left !== 'number' || !Number.isFinite(left) || need == null) {
        continue;
      }
      net[field] = left - need;
    }
    return net;
  }, [group, order.cores, order.memory_mb, order.disk_gb]);

  const resourceOver =
    specOver ||
    Boolean(netResources && Object.values(netResources).some((v) => v < 0)) ||
    Boolean(
      group &&
        !group.error &&
        group.remaining &&
        Object.values(group.remaining).some((v) => v !== null && v < 0),
    );
  const short = countShort || resourceOver || Boolean(quota && !quota.can_create);

  /* 本次占用展示的是整单总量：单台规格 × 台数，由调用方算好后传进来 */
  const orderText = [
    `${formatNumber(order.count)} ${countUnit}`,
    order.cores != null
      ? `${formatNumber(order.cores)} ${t('quota.unitCore')}`
      : '',
    order.memory_mb != null
      ? `${formatNumber(order.memory_mb / 1024, order.memory_mb % 1024 ? 1 : 0)} ${t('quota.unitGb')}`
      : '',
    order.disk_gb != null
      ? `${formatNumber(order.disk_gb)} ${t('quota.unitGb')}`
      : '',
  ]
    .filter(Boolean)
    .join(' · ');

  /* 只列被限制且能算出扣减值的维度；统计出错时一个数字都不报 */
  const resourceText = useMemo(() => {
    if (!netResources) return '';
    const parts = [
      netResources.cores !== undefined
        ? `${formatNumber(netResources.cores)} ${t('quota.unitCore')}`
        : '',
      netResources.memory_mb !== undefined
        ? `${formatNumber(netResources.memory_mb / 1024, netResources.memory_mb % 1024 ? 1 : 0)} ${t('quota.unitGb')}`
        : '',
      netResources.disk_gb !== undefined
        ? `${formatNumber(netResources.disk_gb)} ${t('quota.unitGb')}`
        : '',
    ].filter(Boolean);
    return parts.join(' · ');
  }, [netResources, t]);

  const badge = !readable
    ? t('quota.availableLoading')
    : unlimited
      ? t('quota.unlimitedShort')
      : short
        ? t('quota.availableShort')
        : t('quota.availableEnough');

  return (
    <div
      className={`quota-avail${compact ? ' is-compact' : ''}${short ? ' is-short' : ''}`}
    >
      <div className="quota-avail-head">
        <span className="quota-avail-title">{t('quota.availableTitle')}</span>
        <span className="quota-avail-badge">{badge}</span>
      </div>

      <div className="quota-avail-main">
        <span className="quota-avail-figure">
          <strong>
            {!readable
              ? '—'
              : unlimited
                ? t('quota.unlimitedShort')
                : formatNumber(Math.max(0, remaining ?? 0))}
          </strong>
          {readable && !unlimited ? (
            <span className="quota-avail-unit">{countUnit}</span>
          ) : null}
        </span>
        <span className="quota-avail-caption">{t('quota.availableCount')}</span>
      </div>

      <div className="quota-avail-rows">
        <div className="quota-avail-row">
          <span>{t('quota.availableOrder')}</span>
          <b title={orderText}>{orderText}</b>
        </div>
        <div className="quota-avail-row">
          <span>{t('quota.availableAfter')}</span>
          <b>
            {!readable || unlimited
              ? t('quota.unlimitedShort')
              : `${formatNumber(Math.max(0, (remaining ?? 0) - order.count))} ${countUnit}`}
          </b>
        </div>
      </div>

      {resourceText ? (
        <>
          <p className="quota-avail-resources" title={resourceText}>
            <span>{t('quota.availableResources')}</span>
            {resourceText}
          </p>
          <p className="quota-avail-formula">
            {t('quota.availableResourcesFormula')}
          </p>
        </>
      ) : null}

      {readable && short ? (
        <p className="quota-avail-warn">
          {countShort
            ? t('quota.availableNeedMore', {
                n: formatNumber(Math.max(0, order.count - (remaining ?? 0))),
                unit: countUnit,
              })
            : resourceOver
              ? t('quota.availableSpecOver')
              : `${t('quota.usedUp')} ${t('quota.askAdmin')}`}
        </p>
      ) : null}
    </div>
  );
}
