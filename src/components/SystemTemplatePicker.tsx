/* ==========================================================================
   pvecenter — 创建流程里的系统模板快速选择器

   场景：创建虚拟机（克隆源）与创建容器（系统模板）时选一张模板。与重装
   （ReinstallTemplatePicker）的差别在于「没有原系统可比」，相同的是两个
   决定性的约束：

   1. 模板可能很多（几十上百张），也可能只有两三张；
   2. 选模板是创建流程里唯一需要「看清楚再决定」的一步 —— 名字、发行版、
      容量、落点都要能横向比较。

   所以这里不是重装那套的复制品，而是按规模自适应：

   · **模板少（≤ inlineMax，默认 4 张）**：直接平铺成行，没有搜索、没有分类
     chip、没有分组头、没有「更换」这一步 —— 一共四行，多一次点击都是浪费。
   · **模板多**：同样直接把可选列表铺出来（搜索 / 分类 chip / 分组 / 折叠行），
     与重装选模板完全同一套视觉语言，用户不用学第二遍。

   **不预选、不替用户决定装哪套系统。** 调用方不会给默认值，所以这里也没有
   「已选」态可言：没选中值时列表常驻，选中一行之后才收成一张摘要卡（系统、
   版本、容量、节点/存储），并留一条「更换模板」把它重新展开 —— 收起只是把
   占位还给表单，不是把决定权收回去。选错的代价要到开机才看得见，所以这一步
   必须是用户亲自点的。

   列表细节沿用重装那套密集行：一行 38px、字段横向对齐、内部滚动封顶、
   每个分组默认铺 5 行、搜索/选分类时自动全展开。**同一个镜像在多个节点 /
   多个存储上的副本聚合成一行**（行上写节点数，展开再按节点挑），否则本地存储
   上同一张模板会在列表里出现好几次，看起来像「同系列镜像重复了」。
   选择结果只回传 value：虚拟机是 `node:vmid`，容器是 `volid`，本组件不引入
   第二套标识。
   ========================================================================== */

import { Fragment, useEffect, useId, useMemo, useRef, useState } from 'react';
import { Button } from './ui/Button';
import { Input } from './ui/Input';
import {
  IconCheck,
  IconChevronRight,
  IconChevronUp,
  IconSearch,
} from './Icons';
import { OsLogo } from './OsLogo';
import { normalizeSizeText } from '../utils/format';
import { useT } from '../i18n';
import {
  osFamilyLabel,
  osFamilyScene,
  templateFamily,
  type OsFamily,
  type OsFamilyKey,
} from '../utils/osFamily';
import {
  clusterTemplateItems,
  type TemplateCluster,
  type TemplatePickItem,
} from '../utils/templatePick';

export interface SystemTemplatePickerProps {
  /**
   * 候选来自哪种模板：只影响右侧两列的列名（内存 / 磁盘 vs 大小 / 存储）。
   * 由组件自己决定文案，而不是让调用方传字符串 —— 四个入口（快速部署 / 自定义
   * 部署 × 虚拟机 / 容器）传进来的必须一模一样，否则又会长出两套说法。
   */
  kind: 'vm' | 'ct';
  items: TemplatePickItem[];
  value: string;
  onChange: (value: string) => void;
  /** 不超过这个数量时直接平铺，不做摘要卡 */
  inlineMax?: number;
  disabled?: boolean;
  /**
   * 选中一行后立刻收成「将使用此模板」摘要卡。
   *
   * 默认 false：模板选择器在重装 / 自定义配置里是「挑一个再核对」，让用户
   * 停在列表里确认更稳。快速部署要的是少一步，传 true。
   */
  collapseOnSelect?: boolean;
  /**
   * 挂载时就把完整列表铺开（即使已经有选中值）。
   *
   * 快速部署的「更多模板」要的是那份完整列表：用户点它是为了「再挑一张」，
   * 先给一张「将使用此模板」摘要卡再让他点「更换模板」，等于白点一次。
   * 默认 false，其他入口（重装 / 自定义配置）维持「先看已选、再决定换不换」。
   */
  initialListOpen?: boolean;
  /**
   * 目标节点：同一张镜像在多个节点各有一份时，聚合行默认选中这一节点上的副本。
   * 不传则按接口原序取第一份。
   */
  preferredNode?: string;
  /**
   * **一张候选都没有**时的空态与出路。
   *
   * 不传则整块不渲染（旧行为：由调用方的 hint 交代原因）。传了就把话说全：
   * 「这里确实一张都没得选」与「筛选后为空」是两件完全不同的事 —— 后者清一下
   * 筛选就回来了，前者再清也还是空的，得去「模板」页准备一张。
   *
   * 调用方知道得比本组件多（模板可能在别的节点、可能还没选节点），所以标题 /
   * 说明都由调用方给，组件不猜。
   */
  emptyState?: {
    title: string;
    /** 一句为什么 / 怎么办；不传就只有标题 */
    body?: string;
    /** 主按钮文案与动作；不传则只有说明（例如修法是换节点，不是新建模板） */
    actionLabel?: string;
    onAction?: () => void;
  };
}

/** 每个分组默认铺几行（聚合后「一行 = 一张镜像」，5 行已能覆盖一个家族的常见版本） */
const GROUP_PREVIEW = 5;

/** 名称里的第一段数字：`ubuntu-24.04` → 24.04、`centos7` → 7 */
function versionOf(name: string): string {
  const hit = /\d+(?:\.\d+)*/.exec(String(name ?? ''));
  return hit ? hit[0] : '';
}

export function SystemTemplatePicker({
  kind,
  items,
  value,
  onChange,
  inlineMax = 4,
  disabled = false,
  collapseOnSelect = false,
  initialListOpen = false,
  preferredNode,
  emptyState,
}: SystemTemplatePickerProps) {
  const t = useT();
  const sizeLabel =
    kind === 'vm' ? t('templatePicker.colMem') : t('templatePicker.colSize');
  const metaLabel =
    kind === 'vm' ? t('templatePicker.colDisk') : t('templatePicker.colStorage');
  /* 虚拟机模板不报内存：模板自带的 maxmem 只是「当时建模板那台机器」的数值，
     创建时的内存由规格决定（下一行「单台」写的就是它），两处都写反而要互相
     校对。容器没有这一项（它的 sizeText 是压缩包大小，要留着）。 */
  const showSize = kind !== 'vm';
  const groupName = `template-pick-${useId().replace(/:/g, '')}`;
  const [search, setSearch] = useState('');
  const [familyFilter, setFamilyFilter] = useState<OsFamilyKey | 'all'>('all');
  const [collapsed, setCollapsed] = useState<Set<OsFamilyKey>>(() => new Set());
  const [expanded, setExpanded] = useState<Set<OsFamilyKey>>(() => new Set());
  /** 已展开副本的聚合行（默认收成一行，只在用户要挑节点/存储时铺开） */
  const [openClusters, setOpenClusters] = useState<Set<string>>(() => new Set());
  /** 用户手动收起的聚合行：即使里面有一份被选中，也尊重「收起」这个动作 */
  const [closedClusters, setClosedClusters] = useState<Set<string>>(() => new Set());
  /** 多模板场景下是否展开完整列表（没选中时无论如何都会展开，见 showList） */
  const [listOpen, setListOpen] = useState(initialListOpen);
  const listRef = useRef<HTMLDivElement>(null);

  /* 候选集整个换掉（切主机 / 切节点）时把筛选状态清干净：上一台的搜索词或
     分类在整个新集合里可能一条都匹配不上，留下来的只有一屏空白。 */
  const signature = items.map((item) => item.value).join('|');
  const lastSignature = useRef(signature);
  useEffect(() => {
    if (lastSignature.current === signature) return;
    lastSignature.current = signature;
    setSearch('');
    setFamilyFilter('all');
    setCollapsed(new Set());
    setExpanded(new Set());
    setOpenClusters(new Set());
    setClosedClusters(new Set());
    setListOpen(false);
  }, [signature]);

  /* 列表按「一张镜像一行」聚合：同一个模板在多个节点 / 多个存储上的副本只占
     一行，行上写副本数，展开再挑。聚合在搜索**之后**做 —— 搜节点名时只剩命中的
     那一份，不会又把整张镜像的所有副本铺出来。 */
  const clusters = useMemo(() => {
    const q = search.trim().toLowerCase();
    const source = q
      ? items.filter((item) =>
          `${item.name} ${item.keywords ?? ''}`.toLowerCase().includes(q),
        )
      : items;
    return clusterTemplateItems(source, preferredNode);
  }, [items, search, preferredNode]);

  const families = useMemo(() => {
    const counts = new Map<OsFamilyKey, { family: OsFamily; count: number }>();
    for (const cluster of clusters) {
      const hit = counts.get(cluster.family.key);
      const n = cluster.variants.length;
      if (hit) hit.count += n;
      else counts.set(cluster.family.key, { family: cluster.family, count: n });
    }
    return [...counts.values()].sort((a, b) => a.family.rank - b.family.rank);
  }, [clusters]);

  /* 选中的分类在搜索后可能一张都不剩：按「全部」渲染，别给一屏空白 */
  const activeFamily: OsFamilyKey | 'all' =
    familyFilter === 'all' || families.some((entry) => entry.family.key === familyFilter)
      ? familyFilter
      : 'all';

  const scoped = useMemo(
    () =>
      activeFamily === 'all'
        ? clusters
        : clusters.filter((cluster) => cluster.family.key === activeFamily),
    [clusters, activeFamily],
  );

  /** 计数按「份」而不是按行：同一张镜像有 3 份时，说 3 个模板仍然是对的 */
  const countOf = (list: TemplateCluster[]) =>
    list.reduce((n, cluster) => n + cluster.variants.length, 0);
  const matchedCount = countOf(clusters);
  const scopedCount = countOf(scoped);

  const groups = useMemo(() => {
    const buckets = new Map<
      OsFamilyKey,
      { family: OsFamily; clusters: TemplateCluster[] }
    >();
    for (const cluster of scoped) {
      const hit = buckets.get(cluster.family.key);
      if (hit) hit.clusters.push(cluster);
      else buckets.set(cluster.family.key, { family: cluster.family, clusters: [cluster] });
    }
    for (const group of buckets.values()) {
      group.clusters.sort((a, b) =>
        a.name.localeCompare(b.name, undefined, { numeric: true }),
      );
    }
    return [...buckets.values()].sort((a, b) => a.family.rank - b.family.rank);
  }, [scoped]);

  /* 模板很少时直接平铺：按家族排好序，但不显示分组头（四行分三组只会更乱） */
  const inline = items.length <= inlineMax;
  const flat = useMemo(
    () => groups.flatMap((group) => group.clusters),
    [groups],
  );

  /* 摘要读全集：模板被当前筛选藏起来时，用户仍要看到自己选的是哪一张 */
  const selected = items.find((item) => item.value === value);
  const showList = inline || listOpen || !selected;
  const narrowing = search.trim().length > 0 || activeFamily !== 'all';

  /* 列表出现时把选中的行滚进可视区（默认选中的那张常在第三、四个分组） */
  useEffect(() => {
    if (!showList) return;
    const list = listRef.current;
    const input = list?.querySelector<HTMLInputElement>('input[type="radio"]:checked');
    const row = input?.closest('label');
    if (!list || !row) return;
    const top = (row as HTMLElement).offsetTop;
    const rowH = (row as HTMLElement).offsetHeight;
    /* 只滚到「刚好露出」而不是居中：居中会把上方两组分类推进吸顶区，
       一打开列表就看到两个分组头贴在一起，像两个空分类。 */
    if (top + rowH > list.clientHeight - 8) {
      list.scrollTop = Math.max(0, top - list.clientHeight + rowH + 40);
    }
  }, [showList]);

  const toggleCollapsed = (key: OsFamilyKey) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  /* ---- 一张候选都没有：说清「这里没有」，并给出唯一能往下走的一步 ----
     注意与下面的「筛选后为空」分开：那边清一下筛选就回来了，这边再清也还是空的。 */
  if (!items.length) {
    if (!emptyState) return null;
    return (
      <div className="os-pick-empty">
        <div>
          <div className="os-pick-empty-title">{emptyState.title}</div>
          {emptyState.body ? (
            <div className="os-pick-empty-body">{emptyState.body}</div>
          ) : null}
        </div>
        {emptyState.actionLabel && emptyState.onAction ? (
          <Button size="sm" variant="primary" onClick={emptyState.onAction}>
            {emptyState.actionLabel}
          </Button>
        ) : null}
      </div>
    );
  }

  /* ---- 已选态：一张「将使用此模板」摘要卡（选中并收起列表之后才出现） ---- */
  if (!showList && selected) {
    const family = templateFamily(selected);
    const version = versionOf(selected.name);
    return (
      <div className="os-current-wrap">
        <div className="os-current" data-os={family.key}>
          <span className="tpl-os-mark">
            <OsLogo family={family} />
          </span>

          <div className="os-current-text">
            <div className="os-current-line">
              <span className="os-current-kicker">
                {t('templatePicker.selectedKicker')}
              </span>
              <strong className="os-current-name" title={selected.name}>
                {selected.name}
              </strong>
              {version ? <span className="os-current-ver">v{version}</span> : null}
              {selected.hidden ? (
                <span
                  className="os-row-tag is-warn"
                  title={t('templatePicker.offlineHint')}
                >
                  {t('templatePicker.offlineBadge')}
                </span>
              ) : null}
            </div>
            <div className="os-current-meta">
              {osFamilyLabel(family, t)}
              {showSize && selected.sizeText
                ? ` · ${sizeLabel} ${normalizeSizeText(selected.sizeText)}`
                : ''}
              {selected.metaText
                ? ` · ${metaLabel} ${normalizeSizeText(selected.metaText)}`
                : ''}
            </div>
            <div className="os-current-scene">
              {selected.note ?? osFamilyScene(family, t)}
            </div>
          </div>

          <div className="os-current-actions">
            <Button
              size="sm"
              variant="secondary"
              iconRight={<IconChevronRight size={14} />}
              onClick={() => setListOpen(true)}
              disabled={disabled}
            >
              {t('templatePicker.change')}
            </Button>
          </div>
        </div>

        <div className="os-current-note">{t('templatePicker.note')}</div>
      </div>
    );
  }

  const renderRow = (
    item: TemplatePickItem,
    options?: { variant?: boolean; clusterTag?: string },
  ) => {
    const family = templateFamily(item);
    const checked = item.value === value;
    const variant = options?.variant ?? false;
    const clusterTag = options?.clusterTag;
    /* 展开副本后每行都是同一张镜像：第三列改放「在哪」，否则一列同名行
       靠右侧的容量去猜节点。 */
    const scene = variant
      ? item.node
        ? t('templatePicker.variantNode', { node: item.node })
        : item.metaText ?? '—'
      : osFamilyScene(family, t);
    return (
      <label
        key={item.value}
        className={`os-row${checked ? ' is-on' : ''}${
          disabled ? ' is-disabled' : ''
        }`}
        data-os={family.key}
      >
        <input
          type="radio"
          className="os-row-input"
          name={groupName}
          value={item.value}
          checked={checked}
          disabled={disabled}
          onChange={() => {
            /* 默认点完不收，展开态交给用户（右上角的「收起」）：从一堆里挑一个
               的动线不该在点中的瞬间被打断。快速部署另说 —— 它要的是少一步。 */
            setListOpen(!collapseOnSelect);
            onChange(item.value);
          }}
        />

        <span className="os-row-radio" aria-hidden="true" />
        <span className="os-row-logo">
          <OsLogo family={family} size="table" />
        </span>
        <span className="os-row-name os-row-name-flex" title={item.name}>
          <span className="os-row-name-text">
            {item.name}
            {/* 窄屏（≤840px）第三列会整列收起：副本行不能因此变成两行一模一样的
                名字，节点跟在名称后面；宽屏由「适用场景」那一列显示，不再重复。 */}
            {variant && item.node ? (
              <span className="os-row-variant-node"> · {item.node}</span>
            ) : null}
          </span>
          {/* 已下线：管理员仍可选择，但必须一眼看出它不会出现在普通用户那边。
              徽标贴着名称（与已选摘要卡一致），不放在行尾标签列 —— 那一列是
              VMID / 标签，离名称隔了两列，扫读时对不上号。 */}
          {item.hidden ? (
            <span
              className="os-row-tag is-warn"
              title={t('templatePicker.offlineHint')}
            >
              {t('templatePicker.offlineBadge')}
            </span>
          ) : null}
        </span>
        {/* 版本列已去掉：名字里本来就有 v11 / v24，再列一列只是把同一句话写两遍 */}
        <span className="os-row-scene" title={scene}>
          {scene}
        </span>
        {showSize ? (
          <span className="os-row-disk">{normalizeSizeText(item.sizeText)}</span>
        ) : null}
        <span className="os-row-used">{normalizeSizeText(item.metaText)}</span>
        <span className="os-row-tags">
          {/* 聚合行代表多份副本：VMID 是每份各自的坐标，只写其中一个会误导，
              也会把 76px 的标签列挤爆 —— 副本的 VMID 留到展开后的行尾。 */}
          {clusterTag ? (
            <span className="os-row-tag is-accent">{clusterTag}</span>
          ) : (
            (item.tags ?? []).map((tag) => (
              <span className="os-row-tag" key={tag}>
                {tag}
              </span>
            ))
          )}
        </span>
      </label>
    );
  };

  const toggleCluster = (key: string, open: boolean) => {
    setOpenClusters((prev) => {
      const next = new Set(prev);
      if (open) next.delete(key);
      else next.add(key);
      return next;
    });
    setClosedClusters((prev) => {
      const next = new Set(prev);
      if (open) next.add(key);
      else next.delete(key);
      return next;
    });
  };

  /* 选中的副本在聚合行里时默认展开：否则「已选 X」在下面，行却被收成另一份，
     用户会以为自己选的东西不见了。但用户手动点过「收起到一张」之后要听他的。 */
  const isClusterOpen = (cluster: TemplateCluster) =>
    !closedClusters.has(cluster.key) &&
    (openClusters.has(cluster.key) ||
      cluster.variants.some((item) => item.value === value));

  const renderCluster = (cluster: TemplateCluster) => {
    const open = isClusterOpen(cluster);
    const hasCopies = cluster.variants.length > 1;
    const nodes = new Set(
      cluster.variants
        .map((item) => item.node)
        .filter((node): node is string => Boolean(node)),
    );
    const clusterTag = !hasCopies
      ? undefined
      : nodes.size > 1
        ? t('templatePicker.clusterNodes', { n: nodes.size })
        : t('templatePicker.clusterCopies', { n: cluster.variants.length });
    return (
      <Fragment key={cluster.key}>
        {open
          ? cluster.variants.map((item) => renderRow(item, { variant: true }))
          : renderRow(cluster.representative, { clusterTag })}
        {hasCopies ? (
          <button
            type="button"
            className="os-pick-more os-cluster-more"
            aria-expanded={open}
            onClick={() => toggleCluster(cluster.key, open)}
          >
            {open
              ? t('templatePicker.clusterCollapse')
              : t('templatePicker.clusterExpand', { n: cluster.variants.length })}
          </button>
        ) : null}
      </Fragment>
    );
  };

  return (
    // is-tpl：本选择器的列模板（7 列，无版本列）只在它身上生效 ——
    // 重装 / 更换模板两个选择器仍是 8 列，共用 .os-pick-list 但不能跟着变。
    // is-tpl-vm：虚拟机模板少一列内存（见 showSize），列模板要跟着少一列，
    // 否则表头与数据行各自算一次网格，后面的列会整体错位。
    <div className={`os-pick is-compact is-tpl${showSize ? '' : ' is-tpl-vm'}`}>
      {/* ---- 工具条：平铺态只留标题与总数，多模板时才给搜索与收起 ---- */}
      <div className="os-pick-bar">
        <span className="os-pick-title">{t('templatePicker.listTitle')}</span>
        <span className="os-pick-count">
          {t('templatePicker.count', { n: scopedCount })}
        </span>
        {!inline ? (
          <>
            <div className="os-pick-search">
              <Input
                prefix={<IconSearch size={14} />}
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value);
                  if (e.target.value.trim()) setCollapsed(new Set());
                }}
                placeholder={t('templatePicker.search')}
                aria-label={t('templatePicker.searchAria')}
              />
            </div>
            {selected ? (
              <button
                type="button"
                className="os-pick-collapse"
                onClick={() => setListOpen(false)}
                aria-label={t('templatePicker.collapse')}
                title={t('templatePicker.collapse')}
              >
                <IconChevronUp size={14} />
              </button>
            ) : null}
          </>
        ) : null}
      </div>

      {/* ---- 分类 chip：只有一个系统时不铺（点了也不会有任何变化） ---- */}
      {!inline && families.length > 1 ? (
        <div
          className="os-pick-chips"
          role="group"
          aria-label={t('templatePicker.filterAria')}
        >
          <button
            type="button"
            className={`os-chip${activeFamily === 'all' ? ' is-on' : ''}`}
            aria-pressed={activeFamily === 'all'}
            disabled={disabled}
            onClick={() => {
              setFamilyFilter('all');
              setCollapsed(new Set());
            }}
          >
            {t('templatePicker.filterAll')}
            <span className="os-chip-count">{matchedCount}</span>
          </button>
          {families.map((entry) => (
            <button
              type="button"
              key={entry.family.key}
              className={`os-chip${activeFamily === entry.family.key ? ' is-on' : ''}`}
              data-os={entry.family.key}
              aria-pressed={activeFamily === entry.family.key}
              disabled={disabled}
              onClick={() => {
                setFamilyFilter(entry.family.key);
                setCollapsed(new Set());
              }}
            >
              <OsLogo family={entry.family} size="chip" />
              {osFamilyLabel(entry.family, t)}
              <span className="os-chip-count">{entry.count}</span>
            </button>
          ))}
        </div>
      ) : null}

      {/* ---- 列表 ---- */}
      {scoped.length ? (
        <div
          className="os-pick-list"
          ref={listRef}
          role="group"
          aria-label={t('templatePicker.listAria')}
        >
          <div className="os-pick-colhead" aria-hidden="true">
            <span />
            <span />
            <span>{t('templatePicker.colName')}</span>
            <span className="is-scene">{t('templatePicker.colScene')}</span>
            {showSize ? <span className="is-disk">{sizeLabel}</span> : null}
            <span className="is-used">{metaLabel}</span>
            <span />
          </div>

          {inline
            ? flat.map(renderCluster)
            : groups.map((group) => {
                const isCollapsed = collapsed.has(group.family.key);
                const containsSelected = group.clusters.some((cluster) =>
                  cluster.variants.some((item) => item.value === value),
                );
                const showAll =
                  narrowing ||
                  containsSelected ||
                  expanded.has(group.family.key) ||
                  group.clusters.length <= GROUP_PREVIEW;
                const rows = showAll
                  ? group.clusters
                  : group.clusters.slice(0, GROUP_PREVIEW);
                const hiddenRows = group.clusters.length - rows.length;

                return (
                  <section className="os-pick-group" key={group.family.key}>
                    <button
                      type="button"
                      className="os-pick-group-head"
                      data-os={group.family.key}
                      aria-expanded={!isCollapsed}
                      onClick={() => toggleCollapsed(group.family.key)}
                    >
                      <span className="os-pick-caret" aria-hidden="true">
                        <IconChevronRight size={12} />
                      </span>
                      <OsLogo family={group.family} size="group" />
                      <span className="os-pick-group-name">
                        {osFamilyLabel(group.family, t)}
                      </span>
                      {/* 分组计数去掉了：标题旁、chip 上已经各有一遍，第三遍只添噪音 */}
                      <span className="os-pick-group-rule" aria-hidden="true" />
                    </button>

                    {isCollapsed ? null : (
                      <div className="os-pick-rows">
                        {rows.map(renderCluster)}
                        {hiddenRows > 0 ? (
                          <button
                            type="button"
                            className="os-pick-more"
                            onClick={() =>
                              setExpanded((prev) => {
                                const next = new Set(prev);
                                next.add(group.family.key);
                                return next;
                              })
                            }
                          >
                            {t('templatePicker.expand', { n: hiddenRows })}
                          </button>
                        ) : null}
                      </div>
                    )}
                  </section>
                );
              })}
        </div>
      ) : (
        <div className="os-pick-empty">
          <div>
            <div className="os-pick-empty-title">
              {t('templatePicker.emptyTitle')}
            </div>
            <div className="os-pick-empty-body">
              {t('templatePicker.emptyBody')}
            </div>
          </div>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => {
              setSearch('');
              setFamilyFilter('all');
            }}
          >
            {t('templatePicker.clearFilter')}
          </Button>
        </div>
      )}

      {/* ---- 已选摘要：滚出视野也能确认选的是哪一张 ----
          平铺态（模板很少）整列都在视野里，这行只是重复，省掉 */}
      {selected && !inline ? (
        <div className="os-pick-foot" role="status">
          <span className="os-pick-foot-icon" aria-hidden="true">
            <IconCheck size={10} />
          </span>
          <span>{t('templatePicker.selected')}</span>
          <strong>{selected.name}</strong>
          <span className="os-pick-foot-meta">
            {osFamilyLabel(templateFamily(selected), t)}
            {showSize && selected.sizeText
              ? ` · ${sizeLabel} ${normalizeSizeText(selected.sizeText)}`
              : ''}
            {selected.metaText
              ? ` · ${metaLabel} ${normalizeSizeText(selected.metaText)}`
              : ''}
          </span>
        </div>
      ) : null}
    </div>
  );
}
