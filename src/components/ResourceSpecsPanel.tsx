/* ==========================================================================
   pvecenter — 资源规格（预设规格）与档位管理
   ==========================================================================

   管理员在这里定义「几核 / 几 G 内存 / 多大盘」，用户在下单页直接挑一个 ——
   不必再自己算资源，也不会出现「建到一半发现内存给多了」。

   几个刻意的取舍：

   * **内存用 GB 填**（后端与 PVE 用 MB）：日常说「2G、4G」，让人换算成 2048 会
     填错；允许小数（0.5 = 512 MB），容器的小规格也表达得了。
   * **整份覆盖保存**（与 IP 池同一契约）：本地随便改，点保存才落库；不合法的行
     由后端逐条丢弃，返回值才是真正生效的那份，保存后以返回值回显。
   * 规格**只是数字**，不参与配额判定（配额是「能下发几台」，见创建默认值那一节）。
   * **内置一组常用规格**（入门 / 通用 / 进阶 / 高配共 12 档，见后端 specs.py），
     「添加常用规格」把它们并进草稿：只并进草稿、点保存才落库，而且按
     核 / 内存 / 磁盘三元组去重，不会把手上的配置冲掉。
   * **档位也是配置**：下单页的分组带、筛选 chip 与配色都由这里决定。规则是
     「上限级联」—— 按顺序匹配，核数、内存与磁盘都不超过上限就归这一档，最后一档
     兜底。规格与档位一次保存，避免两份配置各存一半。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { configApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { Card, CardHeader } from './ui/Card';
import { Button, IconButton } from './ui/Button';
import { useT, type MessageKey, type TFunc } from '../i18n';
import { Input, Select } from './ui/Input';
import { Badge } from './ui/Badge';
import { Notice } from './ui/EmptyState';
import { ScrollArea } from './ui/ScrollArea';
import {
  IconChevronDown,
  IconChevronUp,
  IconCloud,
  IconCpu,
  IconLayers,
  IconPlus,
  IconRefresh,
  IconServer,
  IconSparkle,
  IconStorage,
  IconTrash,
} from './Icons';
import { useToast } from '../hooks/useToast';
import { useAuth } from '../hooks/useAuth';
import {
  DEFAULT_TIERS,
  TIER_ICONS,
  TIER_PALETTES,
  tierOf,
} from '../utils/specTier';
import type {
  ResourceSpec,
  SpecTier,
  SpecTierIcon,
  SpecTierPalette,
} from '../api/types';

/** 与后端 specs.MAX_TIERS 一致 */
const MAX_TIERS = 8;
/** 与后端 specs.MAX_DISK 一致（GB） */
const MAX_DISK = 65536;


/** 编辑用的行：内存按 GB 存（人填的单位），提交时换算成 MB */
interface SpecDraft {
  id: string;
  name: string;
  kind: 'vm' | 'lxc' | 'both';
  cores: string;
  memoryGb: string;
  disk: string;
  description: string;
}

/** 档位草稿：上限为空 = 不限（只有最后一档允许） */
interface TierDraft {
  id: string;
  label: string;
  maxCores: string;
  maxMemoryGb: string;
  maxDisk: string;
  palette: SpecTierPalette;
  icon: SpecTierIcon;
}

function toDraft(spec: ResourceSpec): SpecDraft {
  /* MB → GB：512 这种整数 MB 用 0.5 表示，别显示成 0.5000001 */
  const gb = spec.memory / 1024;
  return {
    id: spec.id,
    name: spec.name,
    kind: spec.kind ?? 'both',
    cores: String(spec.cores),
    memoryGb: String(Number(gb.toFixed(2))),
    disk: String(spec.disk),
    description: spec.description ?? '',
  };
}

/** 草稿 → 提交体。空/非数字的字段交给后端回落默认值，这里只做单位换算。 */
function toPayload(draft: SpecDraft): ResourceSpec {
  const gb = Number(draft.memoryGb);
  return {
    id: draft.id,
    name: draft.name.trim(),
    kind: draft.kind,
    cores: Number(draft.cores) || 0,
    memory: Math.round((Number.isFinite(gb) ? gb : 0) * 1024),
    disk: Number(draft.disk) || 0,
    description: draft.description.trim(),
  };
}

function tierToDraft(tier: SpecTier): TierDraft {
  const gb = tier.max_memory === null ? null : tier.max_memory / 1024;
  return {
    id: tier.id,
    label: tier.label,
    maxCores: tier.max_cores === null ? '' : String(tier.max_cores),
    maxMemoryGb:
      gb === null ? '' : String(Number(gb.toFixed(2))),
    maxDisk: tier.max_disk == null ? '' : String(tier.max_disk),
    palette: tier.palette,
    icon: tier.icon,
  };
}

/** 上限填空 = null（后端会强制把最后一档清成兜底） */
function tierDraftToSpec(draft: TierDraft, isLast: boolean): SpecTier {
  const cores = Number(draft.maxCores);
  const memoryGb = Number(draft.maxMemoryGb);
  const disk = Number(draft.maxDisk);
  return {
    id: draft.id,
    label: draft.label.trim(),
    max_cores:
      isLast || !Number.isFinite(cores) || cores <= 0
        ? null
        : Math.round(cores),
    max_memory:
      isLast || !Number.isFinite(memoryGb) || memoryGb <= 0
        ? null
        : Math.round(memoryGb * 1024),
    max_disk:
      isLast || !Number.isFinite(disk) || disk <= 0 ? null : Math.round(disk),
    palette: draft.palette,
    icon: draft.icon,
  };
}

/* 含中文，因此做成接收 t 的工厂（模块级常量会让文案停在首次加载时的语言） */
function kindOptions(
  t: TFunc,
): Array<{ value: SpecDraft['kind']; label: string }> {
  return [
    { value: 'both', label: t('spec.kindOptBoth') },
    { value: 'vm', label: t('spec.kindVm') },
    { value: 'lxc', label: t('spec.kindLxc') },
  ];
}

const TIER_ICON_GLYPH: Record<
  SpecTierIcon,
  (p: { size?: number }) => React.ReactElement
> = {
  layers: IconLayers,
  server: IconServer,
  cpu: IconCpu,
  sparkle: IconSparkle,
  database: IconStorage,
  cloud: IconCloud,
};

/* 设置页拿不到下单页的 `specPicker.tier.*`（词条按业务域分包，运行时才加载），
   所以内置档位名在这里单独映射一份，别让界面上露出原始键名。 */
const BUILTIN_TIER_NAME: Record<string, MessageKey> = {
  basic: 'spec.tierNameBasic',
  standard: 'spec.tierNameStandard',
  performance: 'spec.tierNamePerformance',
  ultra: 'spec.tierNameUltra',
};

/** 内置档位名；自定义档位回退 id；新建未保存的行（id 为空）返回 null */
function defaultTierName(id: string, t: TFunc): string | null {
  const key = BUILTIN_TIER_NAME[id];
  if (key) return t(key);
  return id || null;
}

/** 显示名：手填的优先，否则回退内置名 / id，都没有就叫「未命名档位」 */
function draftTierLabel(draft: TierDraft, t: TFunc): string {
  return (
    draft.label.trim() || defaultTierName(draft.id, t) || t('spec.tierUnnamed')
  );
}

/**
 * 保存前的结构校验：只拦最常见的两类错（漏填上限、上限没递增），
 * 其余交给后端（它还会卡 id、条数、兜底档）。前端先拦能少一次往返。
 */
function tierValidationError(list: TierDraft[], t: TFunc): string | null {
  if (list.length === 0) return t('spec.tierErrEmpty');
  for (let i = 0; i < list.length - 1; i += 1) {
    const cores = Number(list[i].maxCores);
    if (!Number.isFinite(cores) || cores <= 0) {
      return t('spec.tierErrCores', { n: i + 1 });
    }
    if (cores > 128) {
      return t('spec.tierErrCoresMax', { n: i + 1, max: 128 });
    }
    if (i > 0 && cores <= Number(list[i - 1].maxCores)) {
      return t('spec.tierErrOrder', { n: i + 1 });
    }
    const mem = list[i].maxMemoryGb.trim();
    if (mem && (!Number.isFinite(Number(mem)) || Number(mem) <= 0)) {
      return t('spec.tierErrMemory', { n: i + 1 });
    }
    if (mem && Number(mem) > 1024) {
      return t('spec.tierErrMemoryMax', { n: i + 1, max: 1024 });
    }
    const disk = list[i].maxDisk.trim();
    if (disk && (!Number.isFinite(Number(disk)) || Number(disk) <= 0)) {
      return t('spec.tierErrDisk', { n: i + 1 });
    }
    if (disk && Number(disk) > MAX_DISK) {
      return t('spec.tierErrDiskMax', { n: i + 1, max: MAX_DISK });
    }
  }
  return null;
}

export function ResourceSpecsPanel() {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { hasPermission } = useAuth();
  const canManage = hasPermission('settings.manage');

  const [drafts, setDrafts] = useState<SpecDraft[]>([]);
  const [tierDrafts, setTierDrafts] = useState<TierDraft[]>([]);
  const loadedRef = useRef(false);

  const query = useQuery({
    queryKey: ['config', 'specs'],
    queryFn: configApi.getSpecs,
    staleTime: 30_000,
    retry: false,
  });

  useEffect(() => {
    /* 只在首次拿到数据时灌进表单：之后用户改到一半被轮询覆盖会很难受 */
    if (!query.data || loadedRef.current) return;
    loadedRef.current = true;
    setDrafts(query.data.specs.map(toDraft));
    setTierDrafts(
      (query.data.tiers?.length ? query.data.tiers : DEFAULT_TIERS).map(
        tierToDraft,
      ),
    );
  }, [query.data]);

  const saved = useMemo(
    () => (query.data?.specs ?? []).map(toDraft),
    [query.data],
  );
  const savedTiers = useMemo(
    () =>
      (query.data?.tiers?.length ? query.data.tiers : DEFAULT_TIERS).map(
        tierToDraft,
      ),
    [query.data],
  );

  const dirty = useMemo(
    () =>
      JSON.stringify({ specs: drafts, tiers: tierDrafts }) !==
      JSON.stringify({ specs: saved, tiers: savedTiers }),
    [drafts, tierDrafts, saved, savedTiers],
  );

  const save = useMutation({
    mutationFn: (body: { specs: ResourceSpec[]; tiers: SpecTier[] }) =>
      configApi.saveSpecs(body),
    onSuccess: (result) => {
      /* 以服务端返回为准：不合法的行会被丢掉，直接回显这份才不会有落差 */
      setDrafts(result.specs.map(toDraft));
      setTierDrafts(
        (result.tiers?.length ? result.tiers : DEFAULT_TIERS).map(tierToDraft),
      );
      queryClient.setQueryData(['config', 'specs'], result);
      queryClient.invalidateQueries({ queryKey: ['config', 'specs'] });
      toast.success(
        t('spec.saved'),
        t('spec.savedDetail', { n: result.specs.length }),
      );
    },
    onError: (err) => toast.error(t('spec.saveFailed'), errorMessage(err)),
  });

  const update = (index: number, patch: Partial<SpecDraft>) =>
    setDrafts((list) =>
      list.map((item, i) => (i === index ? { ...item, ...patch } : item)),
    );

  const addRow = () =>
    setDrafts((list) => [
      ...list,
      {
        id: '',
        name: '',
        kind: 'both',
        cores: '2',
        memoryGb: '4',
        disk: '100',
        description: '',
      },
    ]);

  const removeRow = (index: number) =>
    setDrafts((list) => list.filter((_, i) => i !== index));

  /* --- 档位编辑 --- */

  const updateTier = (index: number, patch: Partial<TierDraft>) =>
    setTierDrafts((list) =>
      list.map((item, i) => (i === index ? { ...item, ...patch } : item)),
    );

  /* 新档位插在兜底档**之前**：直接追加的话旧兜底会变成中间档却没有上限，
     保存必然失败（后端要求除最后一档外都要有核数上限）。 */
  const addTier = () =>
    setTierDrafts((list) => {
      if (list.length >= MAX_TIERS) return list;
      const next: TierDraft = {
        id: '',
        label: '',
        maxCores: String(
          (list.length >= 2 ? Number(list[list.length - 2].maxCores) || 0 : 0) + 4,
        ),
        maxMemoryGb: '',
        maxDisk: '',
        palette: TIER_PALETTES[list.length % TIER_PALETTES.length],
        icon: TIER_ICONS[list.length % TIER_ICONS.length],
      };
      /* 读取失败或尚未载入时列表可能是空的：此时只放这一档，别下标越界 */
      if (list.length === 0) return [{ ...next, maxCores: '' }];
      return [...list.slice(0, -1), next, list[list.length - 1]];
    });

  const removeTier = (index: number) =>
    setTierDrafts((list) =>
      list.length <= 1 || index === list.length - 1
        ? list
        : list.filter((_, i) => i !== index),
    );

  const moveTier = (index: number, delta: -1 | 1) =>
    setTierDrafts((list) => {
      const target = index + delta;
      /* 兜底档固定留在最后：把它换上去会让中间档失去上限 */
      if (index >= list.length - 1 || target < 0 || target >= list.length - 1) {
        return list;
      }
      const next = [...list];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });

  const resetTiers = () => setTierDrafts(DEFAULT_TIERS.map(tierToDraft));

  /* 实时分布预览：用草稿里的规格 + 草稿档位算一遍，改完立刻看到后果 */
  const previewTiers = useMemo(
    () =>
      tierDrafts.map((draft, i) => ({
        ...tierDraftToSpec(draft, i === tierDrafts.length - 1),
        id: draft.id || `draft-${i}`,
      })),
    [tierDrafts],
  );

  const previewCounts = useMemo(
    () =>
      previewTiers.map(
        (tier) =>
          drafts.filter(
            (draft) =>
              tierOf(
                Number(draft.cores) || 0,
                Math.round((Number(draft.memoryGb) || 0) * 1024),
                Number(draft.disk) || 0,
                previewTiers,
              ).id === tier.id,
          ).length,
      ),
    [previewTiers, drafts],
  );

  /* 规格行上的档位标记：直接复用预览那份档位，改上限时标记会跟着变 */
  const tierOfDraft = (draft: SpecDraft): SpecTier =>
    tierOf(
      Number(draft.cores) || 0,
      Math.round((Number(draft.memoryGb) || 0) * 1024),
      Number(draft.disk) || 0,
      previewTiers,
    );

  const tierNameOf = (tier: SpecTier): string => {
    const index = previewTiers.indexOf(tier);
    return index >= 0 ? draftTierLabel(tierDrafts[index], t) : tier.id;
  };

  /* 渲染时就校验：提示占用固定位置（与说明同一行），保存失败不会让布局跳动。
     首次加载前列表是空的，此时不报「至少要保留一个档位」。 */
  const tierError = useMemo(
    () => (tierDrafts.length ? tierValidationError(tierDrafts, t) : null),
    [tierDrafts, t],
  );

  const submit = () => {
    const error = tierDrafts.length ? tierError : t('spec.tierErrEmpty');
    if (error) {
      toast.error(t('spec.saveFailed'), error);
      return;
    }
    save.mutate({
      specs: drafts.map(toPayload),
      tiers: tierDrafts.map((draft, i) =>
        tierDraftToSpec(draft, i === tierDrafts.length - 1),
      ),
    });
  };

  /* 判重键：核 / 内存 / 磁盘三元组。按三元组而不是按名字判 —— 管理员可能把
     4C8G 改名成「生产 A」，那仍是同一个资源组合，再加一遍没有意义。 */
  const comboKey = (draft: Pick<SpecDraft, 'cores' | 'memoryGb' | 'disk'>) =>
    `${Number(draft.cores) || 0}|${Number(draft.memoryGb) || 0}|${Number(draft.disk) || 0}`;

  /* 「添加常用规格」：把后端内置的那组并进草稿（只进草稿，点保存才落库）。
     为什么要这个入口：老部署早把规格存进 KV 了，内置表就只在「从未保存过」时
     才返回，新增的常用档位永远到不了这些实例 —— 而一条条手填十几行既慢又容易填错。 */
  const addPresets = useMutation({
    mutationFn: () => configApi.getSpecPresets(),
    onSuccess: (result) => {
      const existing = new Set(drafts.map(comboKey));
      const add = result.specs.map(toDraft).filter((d) => !existing.has(comboKey(d)));
      if (add.length === 0) {
        toast.info(t('spec.presetsNone'));
        return;
      }
      setDrafts((list) => [...list, ...add]);
      toast.success(
        t('spec.presetsAdded', { n: add.length }),
        t('spec.presetsAddedHint'),
      );
    },
    onError: (err) => toast.error(t('spec.presetsFailed'), errorMessage(err)),
  });

  const lastTierIndex = tierDrafts.length - 1;

  return (
    <Card>
      <CardHeader
        title={t('spec.title')}
        subtitle={t('spec.subtitle')}
        actions={
          canManage ? (
            <div className="flex items-center gap-8">
              <Button
                variant="secondary"
                icon={<IconRefresh size={14} />}
                disabled={!dirty || save.isPending}
                onClick={() => {
                  setDrafts(saved);
                  setTierDrafts(savedTiers);
                }}
              >
                {t('spec.discard')}
              </Button>
              <Button
                variant="primary"
                loading={save.isPending}
                disabled={!dirty || drafts.length === 0}
                onClick={submit}
              >
                {t('common.save')}
              </Button>
            </div>
          ) : undefined
        }
      />

      {query.isError ? (
        <Notice tone="warning" title={t('spec.loadFailed')}>
          {errorMessage(query.error)}
        </Notice>
      ) : null}

      {!canManage ? (
        <Notice tone="info" title={t('spec.readonly')}>
          {t('spec.readonlyBody')}
        </Notice>
      ) : null}

      {/* ================= 档位 ================= */}
      <section className="spec-block">
        <div className="spec-block-head">
          <div className="spec-block-title">
            <h3 className="spec-block-name">{t('spec.tierTitle')}</h3>
            <span className="spec-block-count">{tierDrafts.length}</span>
            <span className="spec-block-hint">{t('spec.tierHint')}</span>
          </div>
          {canManage ? (
            <div className="spec-block-tools">
              <Button
                size="sm"
                variant="secondary"
                icon={<IconPlus size={14} />}
                disabled={tierDrafts.length >= MAX_TIERS}
                title={
                  tierDrafts.length >= MAX_TIERS
                    ? t('spec.tierMax', { n: MAX_TIERS })
                    : undefined
                }
                onClick={addTier}
              >
                {t('spec.tierAdd')}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                icon={<IconRefresh size={14} />}
                onClick={resetTiers}
              >
                {t('spec.tierReset')}
              </Button>
            </div>
          ) : null}
        </div>

        <div className="tier-table">
          <div className="tier-head" aria-hidden="true">
            <span />
            <span>{t('spec.tierName')}</span>
            <span>{t('spec.tierCoresShort')}</span>
            <span>{t('spec.tierMemoryShort')}</span>
            <span>{t('spec.tierDiskShort')}</span>
            <span>{t('spec.tierPaletteAria')}</span>
            <span>{t('spec.tierIconAria')}</span>
            <span>{t('spec.tierCount')}</span>
            <span>{t('spec.tierActions')}</span>
          </div>

          {tierDrafts.map((draft, index) => {
            const isLast = index === lastTierIndex;
            const shown = draftTierLabel(draft, t);
            return (
              <div
                className={`tier-row${isLast ? ' is-last' : ''}`}
                key={draft.id || `new-tier-${index}`}
              >
                <span className="tier-order" aria-hidden="true">
                  {index + 1}
                </span>

                <div className="tier-cell tier-cell-name">
                  <Input
                    value={draft.label}
                    disabled={!canManage}
                    placeholder={
                      defaultTierName(draft.id, t) ??
                      t('spec.tierNamePlaceholder')
                    }
                    aria-label={t('spec.tierName')}
                    onChange={(e) =>
                      updateTier(index, { label: e.target.value })
                    }
                  />
                </div>

                <div className="tier-cell tier-cell-cores">
                  <span className="tier-mini-label">{t('spec.tierCoresShort')}</span>
                  <Input
                    value={draft.maxCores}
                    disabled={!canManage || isLast}
                    inputMode="numeric"
                    placeholder={isLast ? '∞' : '2'}
                    aria-label={t('spec.tierCores')}
                    onChange={(e) =>
                      updateTier(index, {
                        maxCores: e.target.value.replace(/[^\d]/g, ''),
                      })
                    }
                  />
                </div>

                <div className="tier-cell tier-cell-memory">
                  <span className="tier-mini-label">{t('spec.tierMemoryShort')}</span>
                  <Input
                    value={draft.maxMemoryGb}
                    disabled={!canManage || isLast}
                    inputMode="decimal"
                    placeholder={isLast ? '∞' : t('spec.tierUnlimited')}
                    aria-label={t('spec.tierMemory')}
                    onChange={(e) =>
                      updateTier(index, {
                        maxMemoryGb: e.target.value.replace(/[^\d.]/g, ''),
                      })
                    }
                  />
                </div>

                <div className="tier-cell tier-cell-disk">
                  <span className="tier-mini-label">{t('spec.tierDiskShort')}</span>
                  <Input
                    value={draft.maxDisk}
                    disabled={!canManage || isLast}
                    inputMode="numeric"
                    placeholder={isLast ? '∞' : t('spec.tierUnlimited')}
                    aria-label={t('spec.tierDisk')}
                    onChange={(e) =>
                      updateTier(index, {
                        maxDisk: e.target.value.replace(/[^\d]/g, ''),
                      })
                    }
                  />
                </div>

                <div className="tier-cell tier-cell-swatches">
                  <span className="tier-mini-label">
                    {t('spec.tierPaletteAria')}
                  </span>
                  <div
                    className="tier-palette-row"
                    role="group"
                    aria-label={t('spec.tierPaletteAria')}
                  >
                    {TIER_PALETTES.map((palette) => (
                      <button
                        key={palette}
                        type="button"
                        className={`tier-swatch${
                          draft.palette === palette ? ' is-on' : ''
                        }`}
                        data-palette={palette}
                        title={palette}
                        aria-label={`${t('spec.tierPaletteAria')} ${palette}`}
                        aria-pressed={draft.palette === palette}
                        disabled={!canManage}
                        onClick={() => updateTier(index, { palette })}
                      />
                    ))}
                  </div>
                </div>

                <div className="tier-cell tier-cell-icons">
                  <span className="tier-mini-label">
                    {t('spec.tierIconAria')}
                  </span>
                  <div
                    className="tier-icon-row"
                    role="group"
                    aria-label={t('spec.tierIconAria')}
                  >
                    {TIER_ICONS.map((icon) => {
                      const Glyph = TIER_ICON_GLYPH[icon];
                      return (
                        <button
                          key={icon}
                          type="button"
                          className={`tier-icon-btn${
                            draft.icon === icon ? ' is-on' : ''
                          }`}
                          title={icon}
                          aria-label={`${t('spec.tierIconAria')} ${icon}`}
                          aria-pressed={draft.icon === icon}
                          disabled={!canManage}
                          onClick={() => updateTier(index, { icon })}
                        >
                          <Glyph size={14} />
                        </button>
                      );
                    })}
                  </div>
                </div>

                <span
                  className={`tier-count${
                    previewCounts[index] === 0 ? ' is-empty' : ''
                  }`}
                  title={
                    previewCounts[index] === 0
                      ? t('spec.tierEmptyCount')
                      : undefined
                  }
                >
                  {previewCounts[index]}
                </span>

                <div className="tier-row-actions">
                  {isLast ? (
                    <Badge variant="accent" size="sm">
                      {t('spec.tierCatchAll')}
                    </Badge>
                  ) : null}
                  {canManage ? (
                    <>
                      <IconButton
                        label={t('spec.tierMoveUp')}
                        disabled={index === 0 || isLast || save.isPending}
                        onClick={() => moveTier(index, -1)}
                      >
                        <IconChevronUp size={14} />
                      </IconButton>
                      <IconButton
                        label={t('spec.tierMoveDown')}
                        disabled={
                          isLast ||
                          index >= lastTierIndex - 1 ||
                          save.isPending
                        }
                        onClick={() => moveTier(index, 1)}
                      >
                        <IconChevronDown size={14} />
                      </IconButton>
                      <IconButton
                        label={t('spec.tierDeleteAria', { name: shown })}
                        variant="danger"
                        disabled={isLast || save.isPending}
                        onClick={() => removeTier(index)}
                      >
                        <IconTrash size={14} />
                      </IconButton>
                    </>
                  ) : null}
                </div>
              </div>
            );
          })}
        </div>

        {/* 校验提示与说明共用一个位置：出错时不会把下面的内容顶下去 */}
        <p
          className={`spec-helper${tierError ? ' is-error' : ''}`}
          role={tierError ? 'alert' : undefined}
        >
          {tierError ?? t('spec.tierHelper')}
        </p>
      </section>

      {/* ================= 规格 ================= */}
      <section className="spec-block">
        <div className="spec-block-head">
          <div className="spec-block-title">
            <h3 className="spec-block-name">{t('spec.specsTitle')}</h3>
            <span className="spec-block-count">{drafts.length}</span>
          </div>
          {canManage ? (
            <div className="spec-block-tools">
              <Button
                size="sm"
                variant="secondary"
                icon={<IconPlus size={14} />}
                onClick={addRow}
              >
                {t('spec.addRow')}
              </Button>
              {/* 常用规格：入门 / 通用 / 进阶 / 高配共 12 档，只并进草稿，保存后才生效 */}
              <Button
                size="sm"
                variant="ghost"
                icon={<IconSparkle size={14} />}
                loading={addPresets.isPending}
                onClick={() => addPresets.mutate()}
              >
                {t('spec.presetsAdd')}
              </Button>
            </div>
          ) : null}
        </div>

        {/* 磁盘不只是个数字：小于模板所需容量时该规格会在下单页被禁用。 */}
        {canManage ? (
          <p className="spec-block-note">{t('spec.diskMatchHint')}</p>
        ) : null}

        {drafts.length === 0 && !query.isLoading ? (
          <Notice tone="info" title={t('spec.empty')}>
            {t('spec.emptyBody')}
          </Notice>
        ) : (
          <div className="spec-table">
            <div className="spec-head" aria-hidden="true">
              <span />
              <span>{t('spec.colTier')}</span>
              <span>{t('spec.colName')}</span>
              <span>{t('spec.colKind')}</span>
              <span>{t('spec.colCores')}</span>
              <span>{t('spec.colMemory')}</span>
              <span>{t('spec.colDisk')}</span>
              <span>{t('spec.colDesc')}</span>
              <span />
            </div>

            {/* 列表自带滚动：条数多时只在这里滚，上方表头保持不动。
                滚动条是鼠标移进来才淡入的那根（见 ui/ScrollArea）。 */}
            <ScrollArea className="spec-edit-list" label={t('spec.title')}>
              {drafts.map((draft, index) => {
                const tier = tierOfDraft(draft);
                const tierName = tierNameOf(tier);
                return (
                  <div className="spec-row" key={draft.id || `new-${index}`}>
                    <span className="spec-index" aria-hidden="true">
                      {index + 1}
                    </span>

                    <div className="spec-cell spec-cell-tier">
                      <span className="spec-mini-label">
                        {t('spec.colTier')}
                      </span>
                      <span
                        className="spec-tier-chip"
                        data-palette={tier.palette}
                        title={tierName}
                      >
                        <span className="spec-tier-name">{tierName}</span>
                      </span>
                    </div>

                    <div className="spec-cell spec-cell-name">
                      <span className="spec-mini-label">
                        {t('spec.colName')}
                      </span>
                      <Input
                        value={draft.name}
                        disabled={!canManage}
                        placeholder={t('spec.namePlaceholder')}
                        aria-label={t('spec.colName')}
                        onChange={(e) => update(index, { name: e.target.value })}
                      />
                    </div>

                    <div className="spec-cell spec-cell-kind">
                      <span className="spec-mini-label">
                        {t('spec.colKind')}
                      </span>
                      <Select
                        value={draft.kind}
                        disabled={!canManage}
                        options={kindOptions(t)}
                        aria-label={t('spec.colKind')}
                        onChange={(e) =>
                          update(index, {
                            kind: e.target.value as SpecDraft['kind'],
                          })
                        }
                      />
                    </div>

                    <div className="spec-cell spec-cell-num spec-cell-cores">
                      <span className="spec-mini-label">
                        {t('spec.colCores')}
                      </span>
                      <Input
                        value={draft.cores}
                        disabled={!canManage}
                        inputMode="numeric"
                        aria-label={t('spec.colCores')}
                        onChange={(e) =>
                          update(index, {
                            cores: e.target.value.replace(/[^\d]/g, ''),
                          })
                        }
                      />
                    </div>

                    <div className="spec-cell spec-cell-num spec-cell-memory">
                      <span className="spec-mini-label">
                        {t('spec.colMemory')}
                      </span>
                      <Input
                        value={draft.memoryGb}
                        disabled={!canManage}
                        inputMode="decimal"
                        aria-label={t('spec.colMemory')}
                        onChange={(e) =>
                          update(index, {
                            memoryGb: e.target.value.replace(/[^\d.]/g, ''),
                          })
                        }
                      />
                    </div>

                    <div className="spec-cell spec-cell-num spec-cell-disk">
                      <span className="spec-mini-label">
                        {t('spec.colDisk')}
                      </span>
                      <Input
                        value={draft.disk}
                        disabled={!canManage}
                        inputMode="numeric"
                        aria-label={t('spec.colDisk')}
                        onChange={(e) =>
                          update(index, {
                            disk: e.target.value.replace(/[^\d]/g, ''),
                          })
                        }
                      />
                    </div>

                    <div className="spec-cell spec-cell-desc">
                      <span className="spec-mini-label">
                        {t('spec.colDesc')}
                      </span>
                      <Input
                        value={draft.description}
                        disabled={!canManage}
                        placeholder={t('spec.descPlaceholder')}
                        aria-label={t('spec.colDesc')}
                        onChange={(e) =>
                          update(index, { description: e.target.value })
                        }
                      />
                    </div>

                    <div className="spec-row-actions">
                      {canManage ? (
                        <IconButton
                          label={t('spec.deleteAria', {
                            name: draft.name || index + 1,
                          })}
                          variant="danger"
                          onClick={() => removeRow(index)}
                        >
                          <IconTrash size={15} />
                        </IconButton>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </ScrollArea>
          </div>
        )}
      </section>
    </Card>
  );
}
