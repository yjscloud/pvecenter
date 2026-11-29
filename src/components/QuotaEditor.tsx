/* ==========================================================================
   pvecenter — 资源额度编辑器（用户级 / 角色默认 / 用户组共用）

   两层语义，界面必须表达清楚，否则管理员配完了不知道到底生效哪一份：

   * **继承**（``value === null``）：这一层不生效，往下看角色默认；角色也没配
     就是不限制。注意这与「自定义但每一项都留空」**不是**一回事 —— 后者是
     「显式不限制」，会盖掉角色默认的上限（后端 app/quota.py 的三层说明）。
   * **自定义**：整份生效，留空的项表示「这一项不限制」，填 0 表示「明确禁止」。

   视觉上分三段：顶部「生效方式」面板（模式 + 一句话解释）→ 规则条（整份生效的
   口径 + 回到继承的入口）→ 资源卡片（虚拟机 / 容器 / 快照 + 主 IP）。卡片头部
   带「已设 N 项」的读数，管理员不用逐格看就知道哪一类被限住了。

   单位：内存对外用 GB（后端存 MB），换算只在这一处做。
   ========================================================================== */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { Input, SegmentedControl } from './ui/Input';
import { Badge } from './ui/Badge';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import { IconBox, IconInfo, IconLayers, IconNetwork, IconSnapshot, IconVm } from './Icons';
import { useT, type MessageKey } from '../i18n';
import type {
  GuestQuotaLimits,
  IpQuotaLimits,
  QuotaLimits,
  QuotaUsage,
  SnapshotQuotaLimits,
} from '../api/types';

/** 一份「全都不限制」的额度（自定义模式的起点） */
export function emptyQuotaLimits(): QuotaLimits {
  const guest = (): GuestQuotaLimits => ({
    count: null,
    cores: null,
    memory_mb: null,
    disk_gb: null,
    max_cores: null,
    max_memory_mb: null,
    max_disk_gb: null,
  });
  return {
    vm: guest(),
    ct: guest(),
    snapshot: { count: null, per_guest: null },
    ip: { count: null },
  };
}

type GuestGroup = 'vm' | 'ct';

/**
 * 字段 → 词条键。写成显式映射而不是拼字符串：``t()`` 的入参是字面量联合类型，
 * 拼出来的 ``quota.field.xxx`` 过不了类型检查（也就不会有「拼错了静默回退中文」）。
 */
const FIELD_KEYS: Record<string, MessageKey> = {
  count: 'quota.field.count',
  cores: 'quota.field.cores',
  memory_mb: 'quota.field.memory_mb',
  disk_gb: 'quota.field.disk_gb',
  max_cores: 'quota.field.max_cores',
  max_memory_mb: 'quota.field.max_memory_mb',
  max_disk_gb: 'quota.field.max_disk_gb',
  per_guest: 'quota.field.per_guest',
};

/**
 * 从一份额度里按字段名取一个值。
 *
 * 分组之间字段不同（快照那组只有 count / per_guest），而这里要「按字段名扁平地
 * 遍历一遍」来生成摘要 —— 交给这一个函数做，别在每个调用点各写一次断言。
 */
function limitValue(limits: object, field: string): number | null {
  const raw = (limits as Record<string, number | null | undefined>)[field];
  return raw ?? null;
}

type QuotaGroup = 'vm' | 'ct' | 'snapshot' | 'ip';

const QUOTA_GROUPS: QuotaGroup[] = ['vm', 'ct', 'snapshot', 'ip'];

/** 这一份额度里有没有任何一项是限住的。 */
function anyLimited(limits: QuotaLimits | null | undefined): boolean {
  if (!limits) return false;
  return QUOTA_GROUPS.some((group) =>
    Object.keys(FIELD_KEYS).some((field) => limitValue(limits[group], field) !== null),
  );
}

/** 这一组里填了几项（卡片头部的读数，空 = 不限制，所以只数有值的） */
function countLimited(
  limits: GuestQuotaLimits | SnapshotQuotaLimits | IpQuotaLimits,
): number {
  return Object.values(limits).filter(
    (value) => value !== null && value !== undefined,
  ).length;
}

/** 整份额度里一共填了几项（申请弹窗的底部状态用） */
export function countQuotaLimited(limits: QuotaLimits): number {
  return QUOTA_GROUPS.reduce((sum, group) => sum + countLimited(limits[group]), 0);
}

/** 空的输入框 = 不限制；非法输入也按不限制处理（后端同样容忍坏值） */
function toNumber(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isFinite(value)) return null;
  return Math.max(0, Math.round(value));
}

/** 内存对外用 GB：后端是 MB，输入框里换算一次，别让每个调用点各算一遍 */
function toGb(mb: number | null): string {
  return mb === null || mb === undefined ? '' : String(mb / 1024);
}

function fromGb(raw: string): number | null {
  const gb = toNumber(raw);
  return gb === null ? null : Math.round((gb * 1024) / 1) || 0;
}

/** 空白合法（= 不限制）；其余必须是 >=0 的数字，按字段决定能否带小数。 */
function isValidRaw(raw: string, allowDecimal: boolean): boolean {
  const text = raw.trim();
  if (!text) return true;
  const value = Number(text);
  return (
    Number.isFinite(value) &&
    value >= 0 &&
    (allowDecimal || Number.isInteger(value))
  );
}

/** 数字输入格：留空 = 不限制；单位放在输入框右侧，用量挂在标签下方。 */
function NumberCell({
  fieldKey,
  label,
  value,
  used,
  unit,
  allowDecimal = false,
  onChange,
  onValidity,
  disabled,
}: {
  fieldKey: string;
  label: string;
  value: string;
  used?: number | null;
  unit?: string;
  allowDecimal?: boolean;
  onChange: (next: string) => void;
  onValidity: (fieldKey: string, valid: boolean) => void;
  disabled?: boolean;
}) {
  const t = useT();
  /* 本地保留原始输入：非法字符（"-"、"1.5" 填在整数项上）要当场显示错误，
     而不是被 toNumber 静默吞成「不限制」。只有合法值才回写父级。 */
  const [raw, setRaw] = useState(value);
  useEffect(() => {
    setRaw(value);
  }, [value]);

  const valid = isValidRaw(raw, allowDecimal);
  const error = valid
    ? undefined
    : t(allowDecimal ? 'quota.errorNumber' : 'quota.errorInteger');

  useEffect(() => {
    onValidity(fieldKey, valid);
    return () => onValidity(fieldKey, true);
  }, [fieldKey, valid, onValidity]);

  const usedHint =
    used === undefined || used === null
      ? undefined
      : t('quota.usedTag', { used, unit: unit ?? '' });

  return (
    <Input
      label={label}
      type="number"
      min={0}
      step={allowDecimal ? 0.5 : 1}
      inputMode={allowDecimal ? 'decimal' : 'numeric'}
      autoComplete="off"
      value={raw}
      placeholder={t('quota.unlimitedPlaceholder')}
      disabled={disabled}
      error={error}
      hint={usedHint}
      suffix={unit ? <span className="quota-unit">{unit}</span> : undefined}
      onChange={(e) => {
        const nextRaw = e.target.value;
        setRaw(nextRaw);
        if (isValidRaw(nextRaw, allowDecimal)) {
          onChange(nextRaw.trim() === '' ? '' : nextRaw);
        }
      }}
    />
  );
}

/** 一类资源的卡片：图标 + 标题 + 口径说明 + 已设项数 */
function QuotaCard({
  icon,
  title,
  note,
  limited,
  children,
}: {
  icon: ReactNode;
  title: string;
  note?: string;
  limited: number;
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
          {note ? <p className="quota-card-desc">{note}</p> : null}
        </div>
        <Badge variant={limited > 0 ? 'accent' : 'neutral'} size="sm">
          {limited > 0
            ? t('quota.cardLimited', { n: limited })
            : t('quota.cardUnlimited')}
        </Badge>
      </header>
      {children}
    </section>
  );
}

function GuestLimitsFields({
  group,
  limits,
  usage,
  onChange,
  onValidity,
  disabled,
}: {
  group: GuestGroup;
  limits: GuestQuotaLimits;
  usage?: QuotaUsage | null;
  onChange: (next: GuestQuotaLimits) => void;
  onValidity: (fieldKey: string, valid: boolean) => void;
  disabled?: boolean;
}) {
  const t = useT();
  const set = (patch: Partial<GuestQuotaLimits>) => onChange({ ...limits, ...patch });
  const prefix = group;

  return (
    <>
      <div className="quota-grid">
        <NumberCell
          fieldKey={`${prefix}.count`}
          label={t('quota.count')}
          value={limits.count === null ? '' : String(limits.count)}
          used={usage?.count}
          unit={t('quota.unitGuest')}
          disabled={disabled}
          onValidity={onValidity}
          onChange={(v) => set({ count: toNumber(v) })}
        />
        <NumberCell
          fieldKey={`${prefix}.cores`}
          label={t('quota.cores')}
          value={limits.cores === null ? '' : String(limits.cores)}
          used={usage?.cores}
          unit={t('quota.unitCores')}
          disabled={disabled}
          onValidity={onValidity}
          onChange={(v) => set({ cores: toNumber(v) })}
        />
        <NumberCell
          fieldKey={`${prefix}.memory`}
          label={t('quota.memory')}
          value={toGb(limits.memory_mb)}
          used={usage ? Math.round(usage.memory_mb / 1024) : undefined}
          unit={t('quota.unitGb')}
          allowDecimal
          disabled={disabled}
          onValidity={onValidity}
          onChange={(v) => set({ memory_mb: fromGb(v) })}
        />
        <NumberCell
          fieldKey={`${prefix}.disk`}
          label={t('quota.disk')}
          value={limits.disk_gb === null ? '' : String(limits.disk_gb)}
          used={usage?.disk_gb}
          unit={t('quota.unitGb')}
          disabled={disabled}
          onValidity={onValidity}
          onChange={(v) => set({ disk_gb: toNumber(v) })}
        />
      </div>

      {/* 单台上限是「总量」之外的第二个维度，缩进一层，避免与总量平权 */}
      <div className="quota-subpanel">
        <div className="quota-subpanel-head">{t('quota.subLimit')}</div>
        <div className="quota-grid quota-grid--3">
          <NumberCell
            fieldKey={`${prefix}.max_cores`}
            label={t('quota.maxCores')}
            value={limits.max_cores === null ? '' : String(limits.max_cores)}
            unit={t('quota.unitCores')}
            disabled={disabled}
            onValidity={onValidity}
            onChange={(v) => set({ max_cores: toNumber(v) })}
          />
          <NumberCell
            fieldKey={`${prefix}.max_memory`}
            label={t('quota.maxMemory')}
            value={toGb(limits.max_memory_mb)}
            unit={t('quota.unitGb')}
            allowDecimal
            disabled={disabled}
            onValidity={onValidity}
            onChange={(v) => set({ max_memory_mb: fromGb(v) })}
          />
          <NumberCell
            fieldKey={`${prefix}.max_disk`}
            label={t('quota.maxDisk')}
            value={limits.max_disk_gb === null ? '' : String(limits.max_disk_gb)}
            unit={t('quota.unitGb')}
            disabled={disabled}
            onValidity={onValidity}
            onChange={(v) => set({ max_disk_gb: toNumber(v) })}
          />
        </div>
      </div>
    </>
  );
}

export interface QuotaEditorProps {
  /** 这一层的配置；``null`` = 继承上一层 */
  value: QuotaLimits | null;
  onChange: (next: QuotaLimits | null) => void;
  /** 上一层（角色默认）的配置，用于说明「继承到手的是什么」 */
  inherited?: QuotaLimits | null;
  /** 该用户名下的实时用量（用户编辑器才有） */
  usage?: {
    vm?: QuotaUsage | null;
    ct?: QuotaUsage | null;
    /** 快照用量只统计「总数」（后端只在配了额度时才会去逐台枚举） */
    snapshot?: { count: number } | null;
    ip?: { count: number } | null;
  } | null;
  disabled?: boolean;
  /**
   * 「继承」模式下替换默认说明。用于上一层读不到的场景：租户管理员没有
   * ``users.view``，读不了角色默认额度 —— 此时若沿用默认文案，会误报
   * 「这个人的资源不受额度限制」。
   */
  inheritHint?: string;
  /** 任一字段有非法输入时为 false，供外层的保存按钮禁用 */
  onValidityChange?: (valid: boolean) => void;
}

export function QuotaEditor({
  value,
  onChange,
  inherited,
  usage,
  disabled,
  inheritHint,
  onValidityChange,
}: QuotaEditorProps) {
  const t = useT();
  const custom = value !== null;
  const invalidKeys = useRef<Set<string>>(new Set());

  const reportValidity = useCallback(
    (key: string, valid: boolean) => {
      if (valid) invalidKeys.current.delete(key);
      else invalidKeys.current.add(key);
      onValidityChange?.(invalidKeys.current.size === 0);
    },
    [onValidityChange],
  );

  useEffect(() => {
    if (custom) return;
    invalidKeys.current.clear();
    onValidityChange?.(true);
  }, [custom, onValidityChange]);

  /* 「继承」时把继承到的那份摘成一句人话：到底有哪些维度被限住了 */
  const inheritedText = useMemo(() => {
    if (!inherited) return inheritHint || t('quota.inheritNone');
    const parts: string[] = [];
    for (const [group, labelKey] of [
      ['vm', 'quota.groupVm'],
      ['ct', 'quota.groupCt'],
      ['snapshot', 'quota.groupSnapshot'],
    ] as const) {
      const limited = Object.keys(FIELD_KEYS)
        .map((field) => [field, limitValue(inherited[group], field)] as const)
        .filter(([, value]) => value !== null);
      if (limited.length) {
        const unitOf = (field: string) => {
          if (field.includes('cores')) return t('quota.unitCores');
          if (field.includes('memory') || field.includes('disk'))
            return t('quota.unitGb');
          return group === 'vm' || group === 'ct'
            ? t('quota.unitGuest')
            : t('quota.unitItem');
        };
        parts.push(
          `${t(labelKey)}：${limited
            .map(([field, value]) => `${t(FIELD_KEYS[field])} ${value}${unitOf(field)}`)
            .join('、')}`,
        );
      }
    }
    return parts.length ? parts.join('；') : t('quota.inheritAllUnlimited');
  }, [inherited, inheritHint, t]);

  return (
    <div className="quota-editor">
      <div className={`quota-mode${custom ? ' is-custom' : ''}`}>
        <span className="quota-mode-icon" aria-hidden="true">
          <IconLayers size={16} />
        </span>
        <div className="quota-mode-text">
          <div className="quota-mode-title">{t('quota.modeTitle')}</div>
          <p className="quota-mode-desc">
            {custom ? t('quota.modeCustomDesc') : t('quota.modeInheritDesc')}
          </p>
        </div>
        <SegmentedControl<'inherit' | 'custom'>
          className="quota-mode-switch"
          value={custom ? 'custom' : 'inherit'}
          onChange={(next) => onChange(next === 'custom' ? emptyQuotaLimits() : null)}
          options={[
            { label: t('quota.modeInherit'), value: 'inherit' },
            { label: t('quota.modeCustom'), value: 'custom' },
          ]}
          ariaLabel={t('quota.modeAria')}
        />
      </div>

      {custom ? (
        <>
          <div className="quota-rulebar">
            <p className="quota-rule">{t('quota.customNote')}</p>
            {/* 「重置」此前只能靠管理员自己想明白「继承」= 删除这一层的自定义，
                给一个明写着结果的按钮，代价只是一行 */}
            <Button
              size="sm"
              variant="ghost"
              disabled={disabled}
              onClick={() => onChange(null)}
              title={t('quota.resetToRoleHint')}
            >
              {t('quota.resetToRole')}
            </Button>
          </div>

          {/* 「自定义但一项都不填」= **显式不限制**，会盖掉角色默认 */}
          {!anyLimited(value) && anyLimited(inherited) ? (
            <Notice tone="warning">{t('quota.blankOverridesRole')}</Notice>
          ) : null}

          <div className="quota-cards">
            <QuotaCard
              icon={<IconVm size={16} />}
              title={t('quota.groupVm')}
              note={t('quota.vmHint')}
              limited={countLimited(value.vm)}
            >
              <GuestLimitsFields
                group="vm"
                limits={value.vm}
                usage={usage?.vm}
                disabled={disabled}
                onValidity={reportValidity}
                onChange={(next) => onChange({ ...value, vm: next })}
              />
            </QuotaCard>

            <QuotaCard
              icon={<IconBox size={16} />}
              title={t('quota.groupCt')}
              note={t('quota.ctHint')}
              limited={countLimited(value.ct)}
            >
              <GuestLimitsFields
                group="ct"
                limits={value.ct}
                usage={usage?.ct}
                disabled={disabled}
                onValidity={reportValidity}
                onChange={(next) => onChange({ ...value, ct: next })}
              />
            </QuotaCard>

            {/* 快照与主 IP 各只有一个字段，并排放在一行，避免右侧留一片空白 */}
            <div className="quota-card-row">
              <QuotaCard
                icon={<IconSnapshot size={16} />}
                title={t('quota.groupSnapshot')}
                note={t('quota.snapshotHint')}
                limited={countLimited(value.snapshot)}
              >
                <div className="quota-grid quota-grid--2">
                  <NumberCell
                    fieldKey="snapshot.count"
                    label={t('quota.snapshotTotal')}
                    value={
                      value.snapshot.count === null ? '' : String(value.snapshot.count)
                    }
                    used={usage?.snapshot?.count}
                    unit={t('quota.unitItem')}
                    disabled={disabled}
                    onValidity={reportValidity}
                    onChange={(v) =>
                      onChange({
                        ...value,
                        snapshot: {
                          ...value.snapshot,
                          count: toNumber(v),
                        } as SnapshotQuotaLimits,
                      })
                    }
                  />
                  <NumberCell
                    fieldKey="snapshot.per_guest"
                    label={t('quota.snapshotPerGuest')}
                    value={
                      value.snapshot.per_guest === null
                        ? ''
                        : String(value.snapshot.per_guest)
                    }
                    unit={t('quota.unitItem')}
                    disabled={disabled}
                    onValidity={reportValidity}
                    onChange={(v) =>
                      onChange({
                        ...value,
                        snapshot: {
                          ...value.snapshot,
                          per_guest: toNumber(v),
                        } as SnapshotQuotaLimits,
                      })
                    }
                  />
                </div>
              </QuotaCard>

              <QuotaCard
                icon={<IconNetwork size={16} />}
                title={t('quota.groupIp')}
                note={t('quota.ipHint')}
                limited={countLimited(value.ip)}
              >
                <div className="quota-grid quota-grid--2">
                  <NumberCell
                    fieldKey="ip.count"
                    label={t('quota.ipTotal')}
                    value={value.ip.count === null ? '' : String(value.ip.count)}
                    used={usage?.ip?.count}
                    unit={t('quota.unitItem')}
                    disabled={disabled}
                    onValidity={reportValidity}
                    onChange={(v) =>
                      onChange({
                        ...value,
                        ip: { count: toNumber(v) } as IpQuotaLimits,
                      })
                    }
                  />
                </div>
              </QuotaCard>
            </div>
          </div>
        </>
      ) : (
        <div className="quota-inherit">
          <span className="quota-inherit-icon" aria-hidden="true">
            <IconInfo size={16} />
          </span>
          <div className="quota-inherit-body">
            <div className="quota-inherit-title">{t('quota.inheritTitle')}</div>
            <p className="quota-inherit-text">{inheritedText}</p>
          </div>
        </div>
      )}
    </div>
  );
}
