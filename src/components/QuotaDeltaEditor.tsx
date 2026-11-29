/* ==========================================================================
   pvecenter — 额度增量编辑器（普通用户提交申请时使用）

   普通用户来申请额度时，脑子里想的是「我还差 2 台」，不是「我的总额度应该
   是 7 台」。这里只让他填「再加多少」：

   * 每格左边是字段名，输入框只填增量，下方注明「当前 / 已用 / 申请后」；
   * 当前已经不受限的项禁用输入 —— 「不限制 + 2」仍然是「不限制」，让他填
     只会得到一个批了也没用的申请；
   * 版式与「用户额度调整」页共用同一套卡片 / 网格 / 单台上限子面板，两处
     看起来是同一张表单，只是这里填增量、那里填总量。

   提交的是增量（后端按审批时的生效额度叠加），不是绝对值。只有管理员才在
   用户编辑里直接改总量。
   ========================================================================== */

import { type ReactNode } from 'react';
import { Input } from './ui/Input';
import { Badge } from './ui/Badge';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import {
  IconBox,
  IconInfo,
  IconLayers,
  IconNetwork,
  IconSnapshot,
  IconVm,
} from './Icons';
import { useT, type MessageKey } from '../i18n';
import type { MyQuotaReport, QuotaDelta, QuotaGroupReport } from '../api/types';

/** 输入框里的原始文本，键是 ``分组.字段``。空串 = 这一项不变。 */
export type QuotaDeltaInputs = Record<string, string>;

/** 增量输入的一个维度。``scale`` 把界面单位换算成后端单位（内存 GB → MB）。 */
interface DeltaField {
  group: 'vm' | 'ct' | 'snapshot' | 'ip';
  field: string;
  labelKey: MessageKey;
  unitKey: MessageKey;
  scale: number;
  /** 只有内存允许小数（以 0.5 GB 为步进） */
  decimal?: boolean;
}

/** 与 QuotaEditor 的字段口径保持一致；这里只列「可以增量」的维度。 */
const GUEST_TOTAL_FIELDS: DeltaField[] = [
  { group: 'vm', field: 'count', labelKey: 'quota.count', unitKey: 'quota.unitGuest', scale: 1 },
  { group: 'vm', field: 'cores', labelKey: 'quota.cores', unitKey: 'quota.unitCores', scale: 1 },
  {
    group: 'vm',
    field: 'memory_mb',
    labelKey: 'quota.memory',
    unitKey: 'quota.unitGb',
    scale: 1024,
    decimal: true,
  },
  { group: 'vm', field: 'disk_gb', labelKey: 'quota.disk', unitKey: 'quota.unitGb', scale: 1 },
];

const CT_TOTAL_FIELDS: DeltaField[] = GUEST_TOTAL_FIELDS.map((item) => ({
  ...item,
  group: 'ct',
}));

const GUEST_MAX_FIELDS: DeltaField[] = [
  {
    group: 'vm',
    field: 'max_cores',
    labelKey: 'quota.maxCores',
    unitKey: 'quota.unitCores',
    scale: 1,
  },
  {
    group: 'vm',
    field: 'max_memory_mb',
    labelKey: 'quota.maxMemory',
    unitKey: 'quota.unitGb',
    scale: 1024,
    decimal: true,
  },
  {
    group: 'vm',
    field: 'max_disk_gb',
    labelKey: 'quota.maxDisk',
    unitKey: 'quota.unitGb',
    scale: 1,
  },
];

const CT_MAX_FIELDS: DeltaField[] = GUEST_MAX_FIELDS.map((item) => ({
  ...item,
  group: 'ct',
}));

const SNAPSHOT_FIELDS: DeltaField[] = [
  {
    group: 'snapshot',
    field: 'count',
    labelKey: 'quota.snapshotTotal',
    unitKey: 'quota.unitItem',
    scale: 1,
  },
  {
    group: 'snapshot',
    field: 'per_guest',
    labelKey: 'quota.snapshotPerGuest',
    unitKey: 'quota.unitItem',
    scale: 1,
  },
];

const IP_FIELDS: DeltaField[] = [
  { group: 'ip', field: 'count', labelKey: 'quota.ipTotal', unitKey: 'quota.unitItem', scale: 1 },
];

const ALL_FIELDS: DeltaField[] = [
  ...GUEST_TOTAL_FIELDS,
  ...CT_TOTAL_FIELDS,
  ...GUEST_MAX_FIELDS,
  ...CT_MAX_FIELDS,
  ...SNAPSHOT_FIELDS,
  ...IP_FIELDS,
];

function keyOf(field: DeltaField): string {
  return `${field.group}.${field.field}`;
}

/** 至少有一项是受限的，才有「增量」可申请。全部不限时表单没有意义。 */
export function hasLimitedDimension(current: MyQuotaReport | null): boolean {
  return ALL_FIELDS.some(
    (field) => readLimit(current, field.group, field.field) !== null,
  );
}

function readLimit(
  current: MyQuotaReport | null,
  group: DeltaField['group'],
  field: string,
): number | null {
  const report: QuotaGroupReport | undefined = current?.groups?.[group];
  const value = report?.limits?.[field];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function readUsage(
  current: MyQuotaReport | null,
  group: DeltaField['group'],
  field: string,
): number | null {
  const report: QuotaGroupReport | undefined = current?.groups?.[group];
  const usage = report?.usage as Record<string, unknown> | null | undefined;
  const value = usage?.[field];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** 把后端单位换算成界面单位：内存 MB → GB，其余原样。 */
function toDisplay(value: number, scale: number): string {
  if (scale === 1024) {
    const gb = Math.round((value / scale) * 10) / 10;
    return String(gb);
  }
  return String(Math.round(value / scale));
}

/** 输入是否合法；空白与 0 都算「不变」，负数 / 非数字算错。 */
function isValidRaw(raw: string, decimal: boolean | undefined): boolean {
  const text = raw.trim();
  if (!text) return true;
  const value = Number(text);
  if (!Number.isFinite(value) || value < 0) return false;
  return decimal ? true : Number.isInteger(value);
}

function positiveOf(raw: string | undefined, decimal: boolean | undefined): number {
  const text = (raw ?? '').trim();
  if (!text) return 0;
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0) return 0;
  if (!decimal && !Number.isInteger(value)) return 0;
  return value;
}

/** 输入 → 提交给后端的增量；空 / 0 / 非法项都不进 payload。 */
export function deltaFromInputs(inputs: QuotaDeltaInputs): QuotaDelta {
  const buckets: Record<string, Record<string, number>> = {
    vm: {},
    ct: {},
    snapshot: {},
    ip: {},
  };
  for (const field of ALL_FIELDS) {
    const entered = positiveOf(inputs[keyOf(field)], field.decimal);
    if (entered <= 0) continue;
    const value = field.scale === 1024 ? Math.round(entered * 1024) : Math.round(entered);
    if (value <= 0) continue;
    buckets[field.group][field.field] = value;
  }
  return buckets as QuotaDelta;
}

/** 填了几项增量（不是「填了几格」：合法且大于 0 才算）。 */
export function countDeltaItems(delta: QuotaDelta): number {
  const countPositive = (bucket?: Record<string, number | undefined>) =>
    Object.values(bucket ?? {}).filter((value) => Number(value) > 0).length;
  return (
    countPositive(delta.vm as Record<string, number | undefined> | undefined) +
    countPositive(delta.ct as Record<string, number | undefined> | undefined) +
    countPositive(delta.snapshot as Record<string, number | undefined> | undefined) +
    countPositive(delta.ip as Record<string, number | undefined> | undefined)
  );
}

/** 有没有非法输入（负数 / 小数填在整数项上）。 */
export function hasDeltaError(inputs: QuotaDeltaInputs): boolean {
  return ALL_FIELDS.some(
    (field) => !isValidRaw(inputs[keyOf(field)] ?? '', field.decimal),
  );
}

/** 提交摘要里的一句话：把增量按分组写出来，审批前能再核对一遍。 */
export function deltaSummary(
  delta: QuotaDelta,
  t: (key: MessageKey, vars?: Record<string, string | number>) => string,
): string {
  const parts: string[] = [];
  const push = (fields: DeltaField[]) => {
    const items = fields
      .map((field) => {
        const bucket = (delta as Record<string, Record<string, number> | undefined>)[
          field.group
        ];
        const value = bucket?.[field.field];
        if (!value || value <= 0) return null;
        const unit = t(field.unitKey);
        const amount =
          field.scale === 1024 ? Math.round((value / 1024) * 10) / 10 : value;
        return `${t(field.labelKey)} +${amount} ${unit}`;
      })
      .filter((item): item is string => Boolean(item));
    if (items.length) parts.push(items.join(' · '));
  };
  push(GUEST_TOTAL_FIELDS);
  push(CT_TOTAL_FIELDS);
  push(GUEST_MAX_FIELDS);
  push(CT_MAX_FIELDS);
  push(SNAPSHOT_FIELDS);
  push(IP_FIELDS);
  return parts.join(' / ');
}

/** 一格：字段名 + 增量输入 + 「当前 / 已用 / 申请后」说明。 */
function DeltaCell({
  field,
  current,
  value,
  onChange,
  disabled,
}: {
  field: DeltaField;
  current: MyQuotaReport | null;
  value: string;
  onChange: (next: string) => void;
  disabled?: boolean;
}) {
  const t = useT();
  const limit = readLimit(current, field.group, field.field);
  const used = readUsage(current, field.group, field.field);
  const unit = t(field.unitKey);
  const unlimited = limit === null;
  const valid = isValidRaw(value, field.decimal);
  const entered = valid ? positiveOf(value, field.decimal) : 0;

  /* 单位与「用户额度调整」页同一口径：数字与单位之间留一个空格（「已用 8 GB」） */
  const parts: string[] = [];
  if (unlimited) {
    parts.push(t('quota.deltaNoLimitHint'));
  } else {
    parts.push(
      t('quota.deltaCurrent', {
        value: `${toDisplay(limit, field.scale)} ${unit}`,
      }),
    );
    if (used !== null) {
      parts.push(
        t('quota.deltaUsed', {
          value: `${toDisplay(used, field.scale)} ${unit}`,
        }),
      );
    }
    if (entered > 0) {
      parts.push(
        t('quota.deltaAfter', {
          value: `${toDisplay(limit + entered * field.scale, field.scale)} ${unit}`,
        }),
      );
    }
  }

  return (
    <Input
      label={t(field.labelKey)}
      type="number"
      min={0}
      step={field.decimal ? 0.5 : 1}
      inputMode={field.decimal ? 'decimal' : 'numeric'}
      autoComplete="off"
      value={value}
      placeholder={unlimited ? t('quota.unlimitedPlaceholder') : '0'}
      disabled={disabled || unlimited}
      prefix={
        unlimited ? undefined : (
          <span className="quota-delta-plus" aria-hidden="true">
            +
          </span>
        )
      }
      suffix={<span className="quota-unit">{unit}</span>}
      hint={parts.join(' · ')}
      aria-label={t('quota.deltaAria', { field: t(field.labelKey) })}
      error={
        valid
          ? undefined
          : t(field.decimal ? 'quota.errorNumber' : 'quota.errorInteger')
      }
      onChange={(event) => onChange(event.target.value)}
    />
  );
}

function filledIn(fields: DeltaField[], inputs: QuotaDeltaInputs): number {
  return fields.filter(
    (field) => positiveOf(inputs[keyOf(field)], field.decimal) > 0,
  ).length;
}

/** 资源卡片：与「用户额度调整」页同一套头部（图标 / 标题 / 口径 / 已填读数）。 */
function DeltaCard({
  icon,
  title,
  note,
  count,
  children,
}: {
  icon: ReactNode;
  title: string;
  note: string;
  count: number;
  children: ReactNode;
}) {
  const t = useT();
  return (
    <section className="quota-card">
      <header className="quota-card-head">
        <span className="quota-card-icon" aria-hidden="true">
          {icon}
        </span>
        <div className="quota-card-text">
          <h5 className="quota-card-title">{title}</h5>
          <p className="quota-card-desc">{note}</p>
        </div>
        <Badge variant={count > 0 ? 'accent' : 'neutral'} size="sm">
          {count > 0
            ? t('quota.deltaCardCount', { n: count })
            : t('quota.deltaCardZero')}
        </Badge>
      </header>
      {children}
    </section>
  );
}

export interface QuotaDeltaEditorProps {
  /** 当前生效额度与用量（``GET /api/quota/me``）；读不到时只提示、不让填 */
  current: MyQuotaReport | null;
  /** 当前页面是虚拟机还是容器列表 —— 决定哪一组排在最前面 */
  primary: 'vm' | 'ct';
  value: QuotaDeltaInputs;
  onChange: (next: QuotaDeltaInputs) => void;
  disabled?: boolean;
}

export function QuotaDeltaEditor({
  current,
  primary,
  value,
  onChange,
  disabled,
}: QuotaDeltaEditorProps) {
  const t = useT();
  const primaryFields = primary === 'vm' ? GUEST_TOTAL_FIELDS : CT_TOTAL_FIELDS;
  const primaryMax = primary === 'vm' ? GUEST_MAX_FIELDS : CT_MAX_FIELDS;
  const secondaryFields = primary === 'vm' ? CT_TOTAL_FIELDS : GUEST_TOTAL_FIELDS;
  const secondaryMax = primary === 'vm' ? CT_MAX_FIELDS : GUEST_MAX_FIELDS;
  const primaryTitle = primary === 'vm' ? t('quota.groupVm') : t('quota.groupCt');
  const secondaryTitle = primary === 'vm' ? t('quota.groupCt') : t('quota.groupVm');
  const primaryNote = primary === 'vm' ? t('quota.vmHint') : t('quota.ctHint');
  const secondaryNote = primary === 'vm' ? t('quota.ctHint') : t('quota.vmHint');

  const primaryCount = filledIn(primaryFields, value) + filledIn(primaryMax, value);
  const secondaryCount =
    filledIn(secondaryFields, value) + filledIn(secondaryMax, value);
  const snapshotCount = filledIn(SNAPSHOT_FIELDS, value);
  const ipCount = filledIn(IP_FIELDS, value);
  /* 「清空已填」看的是有没有输入，而不是有没有合法增量：填了 -1 也要能一键清掉 */
  const hasInput = ALL_FIELDS.some(
    (field) => (value[keyOf(field)] ?? '').trim() !== '',
  );

  const cellFor = (field: DeltaField) => (
    <DeltaCell
      key={keyOf(field)}
      field={field}
      current={current}
      value={value[keyOf(field)] ?? ''}
      onChange={(next) => onChange({ ...value, [keyOf(field)]: next })}
      disabled={disabled}
    />
  );

  if (!current) {
    return <Notice tone="info">{t('quota.deltaNoReadings')}</Notice>;
  }

  if (!hasLimitedDimension(current)) {
    return <Notice tone="info">{t('quota.deltaAllUnlimited')}</Notice>;
  }

  return (
    <div className="quota-editor quota-delta">
      <div className="quota-mode is-custom quota-delta-mode">
        <span className="quota-mode-icon" aria-hidden="true">
          <IconLayers size={16} />
        </span>
        <div className="quota-mode-text">
          <div className="quota-mode-title">{t('quota.requestModeTitle')}</div>
          <p className="quota-mode-desc">{t('quota.requestModeDesc')}</p>
        </div>
        <Badge variant="accent" size="sm">
          {t('quota.requestModeBadge')}
        </Badge>
      </div>

      <div className="quota-rulebar">
        <p className="quota-rule">{t('quota.requestRule')}</p>
        <Button
          size="sm"
          variant="ghost"
          disabled={disabled || !hasInput}
          onClick={() => onChange({})}
        >
          {t('quota.requestReset')}
        </Button>
      </div>

      <div className="quota-cards">
        <DeltaCard
          icon={primary === 'vm' ? <IconVm size={16} /> : <IconBox size={16} />}
          title={primaryTitle}
          note={primaryNote}
          count={primaryCount}
        >
          <div className="quota-grid">{primaryFields.map(cellFor)}</div>
          <div className="quota-subpanel">
            <div className="quota-subpanel-head">{t('quota.subLimit')}</div>
            <div className="quota-grid quota-grid--3">{primaryMax.map(cellFor)}</div>
          </div>
        </DeltaCard>

        <DeltaCard
          icon={primary === 'vm' ? <IconBox size={16} /> : <IconVm size={16} />}
          title={secondaryTitle}
          note={secondaryNote}
          count={secondaryCount}
        >
          <div className="quota-grid">{secondaryFields.map(cellFor)}</div>
          <div className="quota-subpanel">
            <div className="quota-subpanel-head">{t('quota.subLimit')}</div>
            <div className="quota-grid quota-grid--3">{secondaryMax.map(cellFor)}</div>
          </div>
        </DeltaCard>

        <div className="quota-card-row">
          <DeltaCard
            icon={<IconSnapshot size={16} />}
            title={t('quota.groupSnapshot')}
            note={t('quota.snapshotHint')}
            count={snapshotCount}
          >
            <div className="quota-grid quota-grid--2">
              {SNAPSHOT_FIELDS.map(cellFor)}
            </div>
          </DeltaCard>

          <DeltaCard
            icon={<IconNetwork size={16} />}
            title={t('quota.groupIp')}
            note={t('quota.ipHint')}
            count={ipCount}
          >
            <div className="quota-grid quota-grid--2">{IP_FIELDS.map(cellFor)}</div>
          </DeltaCard>
        </div>
      </div>

      <p className="quota-delta-basis">
        <IconInfo size={14} aria-hidden="true" />
        <span>{t('quota.deltaUsageBasis')}</span>
      </p>
    </div>
  );
}
