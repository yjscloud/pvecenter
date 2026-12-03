/* ==========================================================================
   pvecenter — 资源规格的档位

   档位原本写死在 SpecPicker 里（核数 + 内存的 if-else），现在由管理员在设置页
   配置，前后端共用同一套「上限级联」规则：

     从第一档往下看，核数、内存与磁盘都不超过上限就归它；最后一档接住所有规格。

   **中间的空档位不参与级联**：三项上界都为空的档位等于「什么都收」，放在中间会
   把后面每一档都变成永远走不到的死档（界面上的表现就是「所有规格都挤在一档」）。
   这种档位只在它本身就是最后一档时作为兜底，见 tierOf。

   这里放四样东西：默认档位（与后端 DEFAULT_TIERS 一致，用于降级与「恢复默认」）、
   分配函数、首屏代表规格的选取、以及空 label 时的内置文案回退。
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

/** 三项上界都为空 = 这一档没有划出任何边界，不能当成「中间的一层」 */
function unbounded(tier: SpecTier): boolean {
  return (
    tier.max_cores === null && tier.max_memory === null && tier.max_disk === null
  );
}

/** 上限级联；空配置回退默认档位，保证任何规格都有归属。 */
export function tierOf(
  cores: number,
  memoryMb: number,
  diskGb: number,
  tiers: SpecTier[] = DEFAULT_TIERS,
): SpecTier {
  const list = tiers.length ? tiers : DEFAULT_TIERS;
  const last = list[list.length - 1];
  for (const tier of list) {
    /* 中间的无界档会吞掉它后面所有档位，直接跳过；最后一项仍作为兜底。 */
    if (tier !== last && unbounded(tier)) continue;
    if (tier.max_cores !== null && cores > tier.max_cores) continue;
    if (tier.max_memory !== null && memoryMb > tier.max_memory) continue;
    if (tier.max_disk !== null && diskGb > tier.max_disk) continue;
    return tier;
  }
  return last;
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

/** 首屏卡片的一项：规格本身 + 它所属档位 + 该档共有几档（卡片上写「本档 N 个」） */
export interface SpecPreviewPick {
  spec: ResourceSpec;
  tier: SpecTier;
  tierCount: number;
}

const bySize = (a: ResourceSpec, b: ResourceSpec) =>
  a.cores - b.cores || a.memory - b.memory || a.disk - b.disk;

/**
 * 首屏摆哪几张规格卡。
 *
 * 规格一多，按大小取前 N 个只会看到最小的一截 —— 用户因此以为「只有这几个」。
 * 这里先**每个档位取一张代表**（档内最小的一档），再逐轮补上各档的下一档，
 * 直到 `max` 张：`max` 由调用方按首屏宽度能放下几张算出来（见 QuickDeployForm），
 * 于是宽屏多铺几张、窄屏少铺几张，始终只占一行。每张卡自带「本档 N 个」，
 * 标题栏的「查看更多规格」再把总量与剩余规格接上。
 *
 * 已选规格不在首屏时替换掉最后一张：用户从完整列表挑的档必须能在首屏看到。
 * 规格总数不超过 `max` 时全铺，不做取舍。
 */
export function specPreviewPicks(
  specs: ResourceSpec[],
  tiers: SpecTier[],
  selectedId?: string,
  max = 8,
): SpecPreviewPick[] {
  const list = tiers.length ? tiers : DEFAULT_TIERS;
  const sorted = [...specs].sort(bySize);
  const groups = groupSpecsByTier(sorted, list);
  const pick = (spec: ResourceSpec, group: { tier: SpecTier; items: ResourceSpec[] }) => ({
    spec,
    tier: group.tier,
    tierCount: group.items.length,
  });

  /* 全部放得下就不做取舍（少规格的集群不需要「代表」这一层） */
  if (sorted.length <= max) {
    return groups.flatMap((group) => group.items.map((spec) => pick(spec, group)));
  }

  const picks: SpecPreviewPick[] = [];
  const seen = new Set<string>();
  const take = (spec: ResourceSpec, group: { tier: SpecTier; items: ResourceSpec[] }) => {
    if (picks.length >= max || seen.has(spec.id)) return;
    seen.add(spec.id);
    picks.push(pick(spec, group));
  };

  /* 第一轮：每档一个入口（最小的一档），档位再多也只是一行横向滚动。 */
  for (const group of groups) take(group.items[0], group);

  /* 之后逐轮补：一行放得下更多时，把各档的第二、第三档依次铺出来。 */
  for (let depth = 1; picks.length < max; depth += 1) {
    let added = false;
    for (const group of groups) {
      const spec = group.items[depth];
      if (!spec) continue;
      added = true;
      take(spec, group);
      if (picks.length >= max) break;
    }
    if (!added) break;
  }

  if (selectedId && !seen.has(selectedId)) {
    const group = groups.find((entry) =>
      entry.items.some((spec) => spec.id === selectedId),
    );
    const spec = group?.items.find((item) => item.id === selectedId);
    if (group && spec) {
      if (picks.length >= max) picks.pop();
      take(spec, group);
    }
  }

  return picks.slice(0, max).sort((a, b) => bySize(a.spec, b.spec));
}
