/* ==========================================================================
   pvecenter — 资源规格的档位

   档位原本写死在 SpecPicker 里（核数 + 内存的 if-else），现在由管理员在设置页
   配置，前后端共用同一套「上限级联」规则：

     从第一档往下看，核数、内存与磁盘都不超过上限就归它；最后一档接住所有规格。

   这里放三样东西：默认档位（与后端 DEFAULT_TIERS 一致，用于降级与「恢复默认」）、
   分配函数、以及空 label 时的内置文案回退。
   ========================================================================== */
import type { MessageKey, TFunc } from '../i18n';
import type {
  ResourceSpec,
  SpecTier,
  SpecTierIcon,
  SpecTierPalette,
} from '../api/types';

export const TIER_PALETTES: SpecTierPalette[] = [
  'teal',
  'blue',
  'violet',
  'amber',
  'rose',
  'slate',
];

export const TIER_ICONS: SpecTierIcon[] = [
  'layers',
  'server',
  'cpu',
  'sparkle',
  'database',
  'cloud',
];

/**
 * 默认四档：必须与后端 `specs.DEFAULT_TIERS` 保持一致。
 * 用途有二：接口没返回 tiers 时降级；设置页「恢复默认档位」。
 */
export const DEFAULT_TIERS: SpecTier[] = [
  {
    id: 'basic',
    label: '',
    max_cores: 2,
    max_memory: 2048,
    max_disk: null,
    palette: 'teal',
    icon: 'layers',
  },
  {
    id: 'standard',
    label: '',
    max_cores: 4,
    max_memory: null,
    max_disk: null,
    palette: 'blue',
    icon: 'server',
  },
  {
    id: 'performance',
    label: '',
    max_cores: 16,
    max_memory: null,
    max_disk: null,
    palette: 'violet',
    icon: 'cpu',
  },
  {
    id: 'ultra',
    label: '',
    max_cores: null,
    max_memory: null,
    max_disk: null,
    palette: 'amber',
    icon: 'sparkle',
  },
];

const BUILTIN_LABEL: Record<string, MessageKey> = {
  basic: 'specPicker.tier.basic',
  standard: 'specPicker.tier.standard',
  performance: 'specPicker.tier.performance',
  ultra: 'specPicker.tier.ultra',
};

/**
 * 档位显示名：管理员填了就用原文（不翻译），否则四个默认 id 回退到内置文案，
 * 自定义 id 没填名字时直接显示 id —— 至少比空字符串可辨认。
 */
export function tierLabel(tier: SpecTier, t: TFunc): string {
  if (tier.label) return tier.label;
  const key = BUILTIN_LABEL[tier.id];
  return key ? t(key) : tier.id;
}

/** 上限级联；空配置回退默认档位，保证任何规格都有归属。 */
export function tierOf(
  cores: number,
  memoryMb: number,
  diskGb: number,
  tiers: SpecTier[] = DEFAULT_TIERS,
): SpecTier {
  const list = tiers.length ? tiers : DEFAULT_TIERS;
  for (const tier of list) {
    if (tier.max_cores !== null && cores > tier.max_cores) continue;
    if (tier.max_memory !== null && memoryMb > tier.max_memory) continue;
    if (tier.max_disk !== null && diskGb > tier.max_disk) continue;
    return tier;
  }
  return list[list.length - 1];
}

/** 按配置顺序分组，空档位不返回（下单页不铺只有标题没有行的分组）。 */
export function groupSpecsByTier(
  specs: ResourceSpec[],
  tiers: SpecTier[],
): Array<{ tier: SpecTier; items: ResourceSpec[] }> {
  const list = tiers.length ? tiers : DEFAULT_TIERS;
  const buckets = new Map<string, ResourceSpec[]>();
  for (const spec of specs) {
    const tier = tierOf(spec.cores, spec.memory, spec.disk, list);
    const bucket = buckets.get(tier.id);
    if (bucket) bucket.push(spec);
    else buckets.set(tier.id, [spec]);
  }
  return list
    .filter((tier) => buckets.has(tier.id))
    .map((tier) => ({ tier, items: buckets.get(tier.id) ?? [] }));
}
