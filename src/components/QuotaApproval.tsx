/* ==========================================================================
   pvecenter — 额度审批待办（工作台 + 租户页共用）

   额度申请提交后，审批人过去只能自己进「用户管理 → 租户 → 某个租户 → 额度申请」
   才能看到 —— 没有提醒、也没有待办，等于石沉大海。这一块把「待审批」做成一个
   可操作的收件箱：

   * 运行总览的工作台里直接列出待审批申请，通过 / 拒绝都在原地完成；
   * 租户页顶部有同一份数据的入口，列表行上还带每个租户的待批条数；
   * 两处共用 ``['quota-requests','pending']`` 这一份查询 —— 任何一边批完都会
     作废同一个前缀，另一边立刻跟着更新；未操作时按 45 秒轮询兜底。

   一条申请的阅读顺序：**谁 + 哪个租户 + 什么状态 → 为什么 → 要多少额度 →
   怎么处理**。对应三段固定排版：

   * 身份行：头像、用户名、租户中文名、状态徽章、申请方式徽章，时间贴右；
   * 说明行：原因（待批）或审批人 + 备注（已处理），最多两行，完整内容看 hover；
   * 额度明细：一行一个资源分组，组内按字段对齐成等宽格 —— 字段名在上、
     `+2 台`（申请量）与 `5 台 → 7 台`（申请前后）分两行，四个字段一列排开。
     比原来「分组名后面跟一长串数字」更容易竖着比对，也解释了每个数字是什么。

   状态统一走 Badge：待审批橙、已通过绿、已拒绝红，工作台、弹窗与历史里是
   同一套；工作台只是把同一种卡片压紧（``is-compact``），不再换一套排布。

   拒绝必须填理由（后端也强制）：理由就在行内展开，不另开一层弹窗。
   ========================================================================== */

import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { quotaApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import type {
  BadgeVariant,
  GuestQuotaLimits,
  QuotaLimits,
  QuotaRequestOut,
} from '../api/types';
import { invalidateQuota } from '../hooks/quotaCache';
import { useToast } from '../hooks/useToast';
import { useT, type MessageKey, type TFunc } from '../i18n';
import { formatDateTime, formatRelative } from '../utils/format';
import { Button } from './ui/Button';
import { Badge } from './ui/Badge';
import { Modal } from './ui/Modal';
import { Notice } from './ui/EmptyState';
import { SegmentedControl, Textarea } from './ui/Input';
import { IconCheck, IconClock } from './Icons';

/** 待审批申请的唯一 query key：工作台与租户页共用，批完即同步 */
export const QUOTA_APPROVALS_KEY = ['quota-requests', 'pending'] as const;

/** 审批相关查询的共同前缀：拒绝 / 通过后整组作废（待批 + 历史一起刷新） */
const QUOTA_REQUESTS_PREFIX = ['quota-requests'] as const;

type RequestStatus = QuotaRequestOut['status'];

/** 状态 → 外观。三种状态只有这一份定义，列表与历史不会各写一套颜色。 */
const STATUS_META: Record<
  RequestStatus,
  { variant: BadgeVariant; labelKey: MessageKey }
> = {
  pending: { variant: 'warning', labelKey: 'quotaApproval.statusPending' },
  approved: { variant: 'success', labelKey: 'quotaApproval.statusApproved' },
  rejected: { variant: 'danger', labelKey: 'quotaApproval.statusRejected' },
};

/**
 * 待审批列表的数据源。
 *
 * ``status`` 省略 = 全部（弹窗的「已处理」视图用）。可见范围与审批权限由后端
 * 决定，前端不做二次过滤 —— 否则「能批但列表是空」这类问题会在两边各出现一次。
 */
function useQuotaRequests(
  status: 'pending' | 'approved' | 'rejected' | undefined,
  enabled: boolean,
) {
  return useQuery({
    queryKey: ['quota-requests', status ?? 'all'],
    queryFn: () => quotaApi.requests(status),
    staleTime: 15_000,
    /* 别的审批人可能已经处理掉：45 秒兜底一次，切回标签页时 react-query
       还会自己重取。决策动作另走 invalidate，不需要等这个间隔。 */
    refetchInterval: enabled ? 45_000 : false,
    enabled,
  });
}

export function useQuotaApprovals(enabled: boolean) {
  return useQuotaRequests('pending', enabled);
}

/** 内存后端存 MB，界面上是 GB */
function gb(mb: number): string {
  const value = mb / 1024;
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

interface SpecPair {
  key: string;
  /** 字段名（「数量」「单台内存」），显示在数字上方 */
  label: string;
  /** 数值本体，单独加重显示 */
  value: string;
  /** 单位，用小一号的灰字跟在数字后面 */
  unit: string;
  /** 可选后缀（增量申请的「5 台 → 7 台」），单独一行跟在下面 */
  note?: string;
}

interface SpecGroup {
  key: string;
  label: string;
  pairs: SpecPair[];
}

/**
 * 把一份额度整理成「分组 + 数字串」。每个分组只保留数字与单位（`1 台 · 2 核 ·
 * 4 GB · 100 GB`），审批人扫一眼就能对上量级；完整字段名放在 hover 提示里。
 *
 * 只列申请人**明确填了**的项：留空 = 不限制、0 = 禁止，这两个语义在审批时最
 * 容易被看反；整组留空就不出现，而不是写一行「全部不限」。
 */
function quotaSpec(quota: QuotaLimits, t: TFunc): SpecGroup[] {
  const groups: SpecGroup[] = [];

  const guest = (key: 'vm' | 'ct', limits: GuestQuotaLimits) => {
    const pairs: SpecPair[] = [];
    if (limits.count !== null) {
      pairs.push({
        key: 'count',
        label: t('quota.count'),
        value: String(limits.count),
        unit: t('quota.unitGuest'),
      });
    }
    if (limits.cores !== null) {
      pairs.push({
        key: 'cores',
        label: t('quota.cores'),
        value: String(limits.cores),
        unit: t('quota.unitCores'),
      });
    }
    if (limits.memory_mb !== null) {
      pairs.push({
        key: 'memory',
        label: t('quota.memory'),
        value: gb(limits.memory_mb),
        unit: t('quota.unitGb'),
      });
    }
    if (limits.disk_gb !== null) {
      pairs.push({
        key: 'disk',
        label: t('quota.disk'),
        value: String(limits.disk_gb),
        unit: t('quota.unitGb'),
      });
    }
    /* 单台上限也属于这份申请：绝对值申请里同样可以改，不显示会被当成「没申请」 */
    if (limits.max_cores != null) {
      pairs.push({
        key: 'max_cores',
        label: t('quotaApproval.fieldMaxCores'),
        value: String(limits.max_cores),
        unit: t('quota.unitCores'),
      });
    }
    if (limits.max_memory_mb != null) {
      pairs.push({
        key: 'max_memory',
        label: t('quotaApproval.fieldMaxMemory'),
        value: gb(limits.max_memory_mb),
        unit: t('quota.unitGb'),
      });
    }
    if (limits.max_disk_gb != null) {
      pairs.push({
        key: 'max_disk',
        label: t('quotaApproval.fieldMaxDisk'),
        value: String(limits.max_disk_gb),
        unit: t('quota.unitGb'),
      });
    }
    if (pairs.length) {
      groups.push({
        key,
        label: key === 'vm' ? t('quota.groupVm') : t('quota.groupCt'),
        pairs,
      });
    }
  };

  guest('vm', quota.vm);
  guest('ct', quota.ct);

  const snapshot: SpecPair[] = [];
  if (quota.snapshot.count !== null) {
    snapshot.push({
      key: 'total',
      label: t('quota.snapshotTotal'),
      value: String(quota.snapshot.count),
      unit: t('quota.unitItem'),
    });
  }
  if (quota.snapshot.per_guest !== null) {
    snapshot.push({
      key: 'per-guest',
      label: t('quota.snapshotPerGuest'),
      value: String(quota.snapshot.per_guest),
      unit: t('quota.unitItem'),
    });
  }
  if (snapshot.length) {
    groups.push({ key: 'snapshot', label: t('quota.groupSnapshot'), pairs: snapshot });
  }

  if (quota.ip.count !== null) {
    groups.push({
      key: 'ip',
      label: t('quota.groupIp'),
      pairs: [
        {
          key: 'count',
          label: t('quota.count'),
          value: String(quota.ip.count),
          unit: t('quota.unitItem'),
        },
      ],
    });
  }

  return groups;
}

/** 增量申请里可以出现的字段；顺序与额度编辑器一致。 */
const DELTA_FIELDS: Array<{
  group: 'vm' | 'ct' | 'snapshot' | 'ip';
  field: string;
  labelKey: MessageKey;
}> = [
  { group: 'vm', field: 'count', labelKey: 'quota.count' },
  { group: 'vm', field: 'cores', labelKey: 'quota.cores' },
  { group: 'vm', field: 'memory_mb', labelKey: 'quota.memory' },
  { group: 'vm', field: 'disk_gb', labelKey: 'quota.disk' },
  { group: 'vm', field: 'max_cores', labelKey: 'quota.maxCores' },
  { group: 'vm', field: 'max_memory_mb', labelKey: 'quota.maxMemory' },
  { group: 'vm', field: 'max_disk_gb', labelKey: 'quota.maxDisk' },
  { group: 'ct', field: 'count', labelKey: 'quota.count' },
  { group: 'ct', field: 'cores', labelKey: 'quota.cores' },
  { group: 'ct', field: 'memory_mb', labelKey: 'quota.memory' },
  { group: 'ct', field: 'disk_gb', labelKey: 'quota.disk' },
  { group: 'ct', field: 'max_cores', labelKey: 'quota.maxCores' },
  { group: 'ct', field: 'max_memory_mb', labelKey: 'quota.maxMemory' },
  { group: 'ct', field: 'max_disk_gb', labelKey: 'quota.maxDisk' },
  { group: 'snapshot', field: 'count', labelKey: 'quota.snapshotTotal' },
  { group: 'snapshot', field: 'per_guest', labelKey: 'quota.snapshotPerGuest' },
  { group: 'ip', field: 'count', labelKey: 'quota.ipTotal' },
];

function groupLabel(group: 'vm' | 'ct' | 'snapshot' | 'ip', t: TFunc): string {
  if (group === 'vm') return t('quota.groupVm');
  if (group === 'ct') return t('quota.groupCt');
  if (group === 'snapshot') return t('quota.groupSnapshot');
  return t('quota.groupIp');
}

function deltaUnit(
  group: 'vm' | 'ct' | 'snapshot' | 'ip',
  field: string,
  t: TFunc,
): string {
  if (field.includes('cores')) return t('quota.unitCores');
  if (field.includes('memory') || field.includes('disk')) return t('quota.unitGb');
  return group === 'vm' || group === 'ct'
    ? t('quota.unitGuest')
    : t('quota.unitItem');
}

function deltaAmount(field: string, value: number): string {
  return field.includes('memory') ? gb(value) : String(value);
}

function limitsValue(
  limits: QuotaLimits | null | undefined,
  group: 'vm' | 'ct' | 'snapshot' | 'ip',
  field: string,
): number | null {
  const section = limits?.[group] as Record<string, number | null | undefined> | undefined;
  const value = section?.[field];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** 增量格子里的字段名：单台上限用短名，否则一行放不下四个格子。 */
function deltaLabel(field: string, labelKey: MessageKey, t: TFunc): string {
  if (field === 'max_cores') return t('quotaApproval.fieldMaxCores');
  if (field === 'max_memory_mb') return t('quotaApproval.fieldMaxMemory');
  if (field === 'max_disk_gb') return t('quotaApproval.fieldMaxDisk');
  return t(labelKey);
}

/**
 * 增量申请 → 「+2 台 / 5 台 → 7 台」。
 *
 * 审批人真正要判断的是「这次多给这些是否合理」，但也必须能一眼看到加完是
 * 多少；箭头两侧就是这两个数。基准优先用提交时的生效额度，结果优先用审批
 * 时重算的 ``result``（没有就回落提交时的预览 ``quota``）。
 */
function deltaSpec(item: QuotaRequestOut, t: TFunc): SpecGroup[] {
  const delta = item.delta;
  if (!delta) return [];
  const base = item.base ?? null;
  const target = item.result ?? item.quota;
  const groups: SpecGroup[] = [];
  for (const group of ['vm', 'ct', 'snapshot', 'ip'] as const) {
    const pairs: SpecPair[] = [];
    for (const itemField of DELTA_FIELDS) {
      if (itemField.group !== group) continue;
      const bucket = (delta as Record<string, Record<string, number> | undefined>)[group];
      const increment = bucket?.[itemField.field];
      if (!increment || increment <= 0) continue;
      const before = limitsValue(base, group, itemField.field);
      const after = limitsValue(target, group, itemField.field);
      const unit = deltaUnit(group, itemField.field, t);
      const beforeText =
        before === null
          ? t('quotaApproval.deltaUnlimited')
          : `${deltaAmount(itemField.field, before)}${unit}`;
      const afterText =
        after === null
          ? t('quotaApproval.deltaUnlimited')
          : `${deltaAmount(itemField.field, after)}${unit}`;
      pairs.push({
        key: itemField.field,
        label: deltaLabel(itemField.field, itemField.labelKey, t),
        value: `+${deltaAmount(itemField.field, increment)}`,
        unit,
        note: t('quotaApproval.deltaArrow', {
          before: beforeText,
          after: afterText,
        }),
      });
    }
    if (pairs.length) {
      groups.push({ key: group, label: groupLabel(group, t), pairs });
    }
  }
  return groups;
}

/** 用户名首字符做头像：比通用图标更容易在一列申请里认出「是谁」。 */
function initialOf(name: string): string {
  return (name.trim()[0] ?? '?').toUpperCase();
}export interface QuotaApprovalListProps {
  items: QuotaRequestOut[];
  /** 工作台里用紧凑版：单行规格、更小的间距，不带卡片外框 */
  compact?: boolean;
  /** 任一申请被处理后的回调（调用方一般只需要作废自己的缓存） */
  onDecided?: () => void;
}

/**
 * 申请列表。待审批的行走可操作形态；已通过 / 已拒绝的走只读形态（带处理人、
 * 时间与备注），两者共用同一套排版，历史里也能一眼看出状态。
 */
export function QuotaApprovalList({
  items,
  compact = false,
  onDecided,
}: QuotaApprovalListProps) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [rejectingId, setRejectingId] = useState<string | null>(null);
  const [note, setNote] = useState('');
  /* 用数组而不是单个 id：只锁正在提交的那一行，别的申请仍可处理；两条同时
     提交时也不会互相把对方的 loading 状态清掉。 */
  const [busyIds, setBusyIds] = useState<string[]>([]);

  const decide = async (item: QuotaRequestOut, approve: boolean) => {
    const reason = note.trim();
    if (!approve && !reason) {
      toast.error(t('quotaApproval.reasonRequired'));
      return;
    }
    setBusyIds((prev) => (prev.includes(item.id) ? prev : [...prev, item.id]));
    try {
      await quotaApi.decideRequest(item.id, {
        approve,
        note: approve ? undefined : reason,
      });
      toast.success(
        approve ? t('quotaApproval.approved') : t('quotaApproval.rejected'),
        item.username,
      );
      setRejectingId(null);
      setNote('');
      /* 前缀作废：待批列表、弹窗里的待批与历史一起刷新 */
      await queryClient.invalidateQueries({ queryKey: QUOTA_REQUESTS_PREFIX });
      await queryClient.invalidateQueries({
        queryKey: ['tenant-quota', item.tenant_id],
      });
      invalidateQuota(queryClient);
      onDecided?.();
    } catch (err) {
      toast.error(t('quotaApproval.failed'), errorMessage(err));
    } finally {
      setBusyIds((prev) => prev.filter((id) => id !== item.id));
    }
  };

  return (
    <ul className={`qa-list${compact ? ' is-compact' : ''}`}>
      {items.map((item) => {
        const rejecting = rejectingId === item.id;
        const busy = busyIds.includes(item.id);
        const pending = item.status === 'pending';
        const status = STATUS_META[item.status] ?? STATUS_META.pending;
        const isDelta = item.mode === 'delta' && Boolean(item.delta);
        const groups = isDelta ? deltaSpec(item, t) : quotaSpec(item.quota, t);
        /* 一条申请的阅读顺序：谁 + 哪个租户、什么状态 → 为什么 → 要多少 →（窄屏）怎么处理。
           历史行的时间取处理时间，待批行取提交时间。 */
        const timeAt = pending ? item.created : item.decided || item.created;
        const inlineNote = pending ? '' : item.note || item.reason;
        return (
          <li
            className={`qa-item qa-item--${item.status}${rejecting ? ' is-rejecting' : ''}`}
            key={item.id}
          >
            <div className="qa-main">
              <div className="qa-head">
                <span className="qa-avatar" aria-hidden="true">
                  {initialOf(item.username)}
                </span>
                <span className="qa-identity">
                  <span className="qa-user">{item.username}</span>
                  {/* 原来这里显示 internal_user 这类租户 id；现在优先显示租户中文名，
                      id 只留在 title 里备查。旧后端没有 tenant_name 时才回落。 */}
                  <span
                    className={`qa-tenant${item.tenant_name ? '' : ' mono'}`}
                    title={item.tenant_id}
                  >
                    {item.tenant_name || item.tenant_id}
                  </span>
                </span>
                <Badge variant={status.variant} size="sm" dot>
                  {t(status.labelKey)}
                </Badge>
                {/* 两种申请的口径完全不同（叠加 vs 整份替换），必须写在状态旁边 */}
                <Badge variant="neutral" size="sm">
                  {isDelta
                    ? t('quotaApproval.deltaSection')
                    : t('quotaApproval.absoluteSection')}
                </Badge>

                <span className="qa-time" title={formatDateTime(timeAt)}>
                  {formatRelative(timeAt)}
                </span>
              </div>

              {pending ? (
                item.reason ? (
                  <div className="qa-meta">
                    <span className="qa-meta-label">
                      {t('quotaApproval.reasonShort')}
                    </span>
                    <span className="qa-meta-text" title={item.reason}>
                      {item.reason}
                    </span>
                  </div>
                ) : null
              ) : item.decided_by || inlineNote ? (
                <div className="qa-meta">
                  {item.decided_by ? (
                    <span className="qa-decider">
                      {t('quotaApproval.decidedBy', { who: item.decided_by })}
                    </span>
                  ) : null}
                  {item.decided_by && inlineNote ? (
                    <span className="qa-meta-sep" aria-hidden="true">
                      ·
                    </span>
                  ) : null}
                  {inlineNote ? (
                    <>
                      <span className="qa-meta-label">
                        {item.note
                          ? t('quotaApproval.noteLabel')
                          : t('quotaApproval.reasonShort')}
                      </span>
                      <span className="qa-meta-text" title={inlineNote}>
                        {inlineNote}
                      </span>
                    </>
                  ) : null}
                </div>
              ) : null}

              {/* 额度明细：一行一个资源分组，组内按字段对齐成若干格（字段名 / 数量 /
                  「原值 → 申请后」），审批人扫一列就能对上量级，不用在长句里找逗号 */}
              <div className="qa-spec" role="group" aria-label={t('quotaApproval.specGroup')}>
                {groups.length === 0 ? (
                  <div className="qa-spec-row">
                    <span className="qa-spec-group">
                      {t('quotaApproval.specGroup')}
                    </span>
                    <span className="qa-spec-empty">
                      {t('quotaApproval.allUnlimited')}
                    </span>
                  </div>
                ) : (
                  groups.map((group) => (
                    <div className="qa-spec-row" key={group.key}>
                      <span className="qa-spec-group">{group.label}</span>
                      <div className="qa-spec-cells">
                        {group.pairs.map((pair) => (
                          <div className="qa-spec-cell" key={pair.key}>
                            <span className="qa-cell-head">
                              <span className="qa-cell-label">{pair.label}</span>
                              <span className="qa-cell-value">{pair.value}</span>
                              {pair.unit ? (
                                <span className="qa-cell-unit">{pair.unit}</span>
                              ) : null}
                            </span>
                            {pair.note ? (
                              <span className="qa-cell-note">{pair.note}</span>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>

            {pending ? (
              <div className="qa-actions">
                <Button
                  size="sm"
                  variant="primary"
                  disabled={busy}
                  loading={busy && !rejecting}
                  onClick={() => void decide(item, true)}
                >
                  {t('quotaApproval.approve')}
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={busy}
                  onClick={() => {
                    setRejectingId(rejecting ? null : item.id);
                    setNote('');
                  }}
                >
                  {t('quotaApproval.reject')}
                </Button>
              </div>
            ) : null}

            {rejecting ? (
              <div className="qa-reject">
                <div className="qa-reject-head">
                  <span className="qa-reject-title">
                    {t('quotaApproval.rejectTitle')}
                  </span>
                  <span className="qa-reject-hint">
                    {t('quotaApproval.rejectHint')}
                  </span>
                </div>
                <Textarea
                  rows={2}
                  value={note}
                  maxLength={200}
                  placeholder={t('quotaApproval.notePlaceholder')}
                  aria-label={t('quotaApproval.noteAria')}
                  disabled={busy}
                  onChange={(event) => setNote(event.target.value)}
                />
                <div className="qa-reject-actions">
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => {
                      setRejectingId(null);
                      setNote('');
                    }}
                  >
                    {t('common.cancel')}
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    loading={busy}
                    disabled={!note.trim()}
                    onClick={() => void decide(item, false)}
                  >
                    {t('quotaApproval.confirmReject')}
                  </Button>
                </div>
              </div>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}

export interface QuotaApprovalDialogProps {
  open: boolean;
  onClose: () => void;
}

type DialogTab = 'pending' | 'history';

/** 租户页顶部的「额度审批」入口：一份弹窗看完全部待批，并保留已处理记录 */
export function QuotaApprovalDialog({ open, onClose }: QuotaApprovalDialogProps) {
  const t = useT();
  const [tab, setTab] = useState<DialogTab>('pending');
  const query = useQuotaRequests(undefined, open);
  const items = useMemo(() => query.data?.items ?? [], [query.data]);

  const pending = useMemo(
    () => items.filter((item) => item.status === 'pending'),
    [items],
  );
  /* 历史按处理时间倒序：最近批的那条才是审批人想回看的 */
  const history = useMemo(
    () =>
      items
        .filter((item) => item.status !== 'pending')
        .sort((a, b) => (b.decided || b.created) - (a.decided || a.created)),
    [items],
  );

  const empty =
    tab === 'pending' ? (
      <div className="qa-empty">
        <span className="qa-empty-icon is-success" aria-hidden="true">
          <IconCheck size={16} />
        </span>
        <div>
          <div className="qa-empty-title">{t('quotaApproval.empty')}</div>
          <p className="qa-empty-desc">{t('quotaApproval.emptyHint')}</p>
        </div>
      </div>
    ) : (
      <div className="qa-empty">
        <span className="qa-empty-icon" aria-hidden="true">
          <IconClock size={16} />
        </span>
        <div>
          <div className="qa-empty-title">{t('quotaApproval.historyEmpty')}</div>
          <p className="qa-empty-desc">{t('quotaApproval.historyEmptyHint')}</p>
        </div>
      </div>
    );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('quotaApproval.title')}
      description={t('quotaApproval.hint')}
      size="lg"
      footer={
        <Button variant="secondary" onClick={onClose}>
          {t('common.close')}
        </Button>
      }
    >
      <div className="qa-panel">
        <div className="qa-toolbar">
          <SegmentedControl<DialogTab>
            value={tab}
            onChange={setTab}
            ariaLabel={t('quotaApproval.tabsAria')}
            options={[
              {
                value: 'pending',
                label: `${t('quotaApproval.tabPending')} · ${pending.length}`,
              },
              {
                value: 'history',
                label: `${t('quotaApproval.tabHistory')} · ${history.length}`,
              },
            ]}
          />
        </div>

        {query.isLoading ? (
          <div
            className="tenant-loading"
            role="status"
            aria-label={t('common.loading')}
          >
            {[0, 1, 2].map((i) => (
              <div key={i} className="skeleton skeleton-text tenant-loading-row" />
            ))}
          </div>
        ) : query.isError ? (
          <Notice tone="danger" title={t('quotaApproval.loadFailed')}>
            <div className="flex items-center gap-8 flex-wrap">
              <span>{errorMessage(query.error)}</span>
              <Button size="sm" variant="secondary" onClick={() => void query.refetch()}>
                {t('common.retry')}
              </Button>
            </div>
          </Notice>
        ) : tab === 'pending' ? (
          pending.length === 0 ? (
            empty
          ) : (
            <QuotaApprovalList items={pending} />
          )
        ) : history.length === 0 ? (
          empty
        ) : (
          <QuotaApprovalList items={history} />
        )}
      </div>
    </Modal>
  );
}

/** 待批条数（工作台标题、租户行徽标共用） */
export function usePendingCountByTenant(items: QuotaRequestOut[] | undefined) {
  return useMemo(() => {
    const map = new Map<string, number>();
    for (const item of items ?? []) {
      map.set(item.tenant_id, (map.get(item.tenant_id) ?? 0) + 1);
    }
    return map;
  }, [items]);
}
