/* ==========================================================================
   pvecenter — 模板管理
   ========================================================================== */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  clusterApi,
  configApi,
  connectionsApi,
  lxcApi,
  nodesApi,
  storagesApi,
  templatesApi,
  vmsApi,
} from '../api/endpoints';
import { errorMessage } from '../api/client';
import { getGlobalScope } from '../api/scope';
import { PageShell } from '../components/Layout';
import { Card } from '../components/ui/Card';
import { Badge, TagList } from '../components/ui/Badge';
import { Table } from '../components/ui/Table';
import type { Column } from '../components/ui/Table';
import { Button, IconButton } from '../components/ui/Button';
import {
  Checkbox,
  Input,
  SegmentedControl,
  Select,
  Switch,
  Textarea,
} from '../components/ui/Input';
import { Modal } from '../components/ui/Modal';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { CardSkeleton } from '../components/ui/Spinner';
import { ProgressBar } from '../components/ui/ProgressBar';
import { CollapsibleCard, EmptyState, Notice } from '../components/ui/EmptyState';
import { PveQueryError } from '../components/SetupRequired';
import { usePveReady } from '../hooks/usePveStatus';
import { useUiPrefs } from '../hooks/useUiPrefs';
import { LXC_NAV_PATH, isPathDisabled } from '../components/Sidebar';
import {
  IconTemplate,
  IconCopy,
  IconTrash,
  IconEye,
  IconPlus,
  IconRefresh,
  IconCloud,
  IconVm,
  IconDisk,
  IconDownload,
  IconChevronDown,
  IconChevronRight,
  IconFilter,
  IconStar,
  IconEyeOff,
  IconExpand,
} from '../components/Icons';
import { OsLogo } from '../components/OsLogo';
import { formatBytes, formatUptime, parseTags } from '../utils/format';
import {
  featuredTemplateIdentity,
  vmTemplateDiskText,
} from '../utils/templatePick';
import { isCreatePath, resumePath } from '../utils/createDraft';
import { isTaskSuccess, ostypeLabel } from '../utils/status'
import {
  groupTagged,
  osFamilyLabel,
  tagFamilies,
  templateFamily,
  type FamilyTagged,
  type OsFamily,
  type OsFamilyKey,
} from '../utils/osFamily';
import { useT } from '../i18n';
import { ostypeOptions, cpuTypeOptions } from '../utils/status';
import { useTaskRunner } from '../hooks/useTaskRunner';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useToast } from '../hooks/useToast';
import { useAuth } from '../hooks/useAuth';
import { useNodeStorages } from '../hooks/useNodeStorages';
import type {
  CtSystemTemplate,
  FeaturedTemplate,
  StorageDownloadResult,
  TemplateItem,
  TemplateVisibilityEntry,
  VmSummary,
} from '../api/types';

/** 配置未加载时的稳定空数组：避免每次渲染新建一份，连带重算键集合 */
const EMPTY_FEATURED: FeaturedTemplate[] = [];

/** 默认镜像条目的身份：qemu 用 VMID，lxc 用 volid（vztmpl 文件没有 VMID） */
function featuredIdentity(entry: FeaturedTemplate): string {
  return featuredTemplateIdentity(entry);
}

function ctFeaturedIdentity(tpl: CtSystemTemplate): string {
  return featuredTemplateIdentity(tpl);
}

/** 模板类型标签页：虚拟机模板与容器模板分开看，混在一屏里不好区分 */
type TemplateTab = 'qemu' | 'lxc';

/** 展示方式（与节点页保持一致的叫法） */
type ViewMode = 'cards' | 'list';

/** 按家族收窄：'all' 时原样返回（同一个函数给卡片与列表用，两边结果必然一致） */
function scopeByFamily<T>(
  entries: Array<FamilyTagged<T>>,
  key: OsFamilyKey | 'all',
): Array<FamilyTagged<T>> {
  return key === 'all' ? entries : entries.filter((entry) => entry.family.key === key);
}

export function Templates() {
  const t = useT();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const runner = useTaskRunner();
  const toast = useToast();
  const { hasPermission } = useAuth();
  /* 模板页有两种写操作，权限不同：
       * 克隆（用模板建机器）→ `template.clone`
       * 制作 / 导入 / 转换 / 删除模板 → `template.manage`
     原先统一用 canWrite（按角色名粗判），自定义角色即使勾了也点不动。 */
  const canClone = hasPermission('template.clone');
  const canManage = hasPermission('template.manage');
  /* 用系统模板新建容器走的是 /lxc 那条创建链，要的是 ct.create —— 与「克隆模板」
     是两把不同的钥匙，不能拿 canClone 顶替 */
  const canCreateCt = hasPermission('ct.create');

  const [searchParams] = useSearchParams();
  /* 从创建页的「去准备模板」过来时带了 from（创建页地址）与 tab（该看哪一类）：
     顶上加一条返回条，回去时创建页会把那一趟的草稿落回表单。 */
  const fromParam = searchParams.get('from');
  const fromCreate = isCreatePath(fromParam) ? fromParam : null;
  const returnToCreate = () => {
    if (!fromCreate) return;
    /* 刚做好的模板要让创建页立刻看到：两页共用同一份 react-query 缓存，
       模板查询有 30s staleTime，不标脏的话回去读到的还是那一份空列表。 */
    void queryClient.invalidateQueries({ queryKey: ['templates'] });
    void queryClient.invalidateQueries({ queryKey: ['lxc', 'templates'] });
    navigate(resumePath(fromCreate));
  };

  const [search, setSearch] = useState('');
  const [wizardOpen, setWizardOpen] = useState(false);
  const [cloneTarget, setCloneTarget] = useState<TemplateItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TemplateItem | null>(null);
  /* 待确认下线的模板。下线会让普通用户在列表和创建入口都看不到它，属于
     「影响面看得见、但可随时撤回」的动作：弹一次确认，别让它和「查看详情」
     这种纯跳转混在一起被误点。 */
  const [offlineTarget, setOfflineTarget] = useState<
    | { kind: 'vm'; template: TemplateItem }
    | { kind: 'ct'; template: CtSystemTemplate }
    | null
  >(null);
  const [convertOpen, setConvertOpen] = useState(false);
  /* 用系统模板新建容器：带着「模板 + 节点 + 连接」跳到容器创建页（/lxc/new）。
     模板是节点级资源，三个值必须一起给 —— 少了连接或节点，选中的 volid 不在
     当前节点的模板列表里，下拉会显示成空值。 */
  const goCreateCt = (tpl: CtSystemTemplate) => {
    const params = new URLSearchParams({ template: tpl.volid, node: tpl.node });
    if (tpl.connection_id) params.set('connection', String(tpl.connection_id));
    navigate(`/lxc/new?${params.toString()}`);
  };
  const [busy, setBusy] = useState(false);
  /** 快速部署默认镜像保存中：勾选会整份替换，连续点不能各写各的 */
  const [featuredBusy, setFeaturedBusy] = useState(false);
  /** 模板上下线保存中：同一时间只允许一个开关落库 */
  const [visibilityBusy, setVisibilityBusy] = useState(false);
  /** 只看已下线：管理员核对「哪些模板没放给用户」时的快捷筛选 */
  const [offlineOnly, setOfflineOnly] = useState(false);
  /* 从创建页过来时直接落在对应类型上：容器模板与虚拟机模板在不同的标签页，
     让人落地后再自己切一次没有道理。 */
  const [tab, setTab] = useState<TemplateTab>(
    searchParams.get('tab') === 'lxc' ? 'lxc' : 'qemu',
  );
  const [view, setView] = useState<ViewMode>('cards');
  /* 分类筛选：'all' 或某个操作系统家族。卡片与列表**共用这一份** ——
     两个视图各记一份状态，切一次视图筛选条件就丢，看着像自己跳回去了。 */
  const [familyFilter, setFamilyFilter] = useState<OsFamilyKey | 'all'>('all');
  /* 操作系统分类的折叠状态：机器模板与容器系统模板各一份，互不联动 */
  const vmGroups = useCollapsedOs();
  const ctGroups = useCollapsedOs();

  /* 模板列表走专用接口 /api/templates：模板是共享资源，普通用户也必须能看到
     并用于部署。原先前端是用 /api/vms 自己筛 template，而该接口对普通用户按
     归属过滤，模板都归属管理员 → 普通用户看到的是空列表。 */
  /* 未配置连接时后端对每个请求都回 428，轮询没有意义（配好后自动恢复） */
  const pveReady = usePveReady();
  /* 轮询间隔跟「设置 → 面板设置 → 数据刷新间隔」走（见 useRefreshInterval） */
  const refresh = useRefreshInterval();

  /* 「容器」在「设置 → 导航栏功能开关」里被关掉后，这一页不该再留一个进得去的
     容器入口 —— 与侧边栏、路由拦截、AskAiButton 用同一份判据（isPathDisabled），
     路径也只写一遍（LXC_NAV_PATH）。

     必须提到两个 query **之前**：下面的 vztmpl 查询要靠它决定要不要发。 */
  const ctNavOff = isPathDisabled(LXC_NAV_PATH, useUiPrefs().nav_disabled);

  const templatesQuery = useQuery({
    // 管理员需要看到已下线模板并做上下线；普通用户只拿可见项。query key 带上
    // 可见性口径，避免管理员的「全量」缓存被创建向导的「仅可见」请求复用。
    queryKey: ['templates', 'all', canManage ? 'withHidden' : 'visible'],
    queryFn: () => templatesApi.list(undefined, undefined, canManage),
    enabled: pveReady,
    refetchInterval: pveReady ? refresh : false,
  });

  /* 快速部署默认镜像：与模板列表分开取。
     列表可能几十张、还要逐台读 config；这份配置只有一个 settings 键，普通
     用户也要读（快速部署按它决定首屏显示哪些卡）。 */
  const featuredQuery = useQuery({
    queryKey: ['templates', 'featured', 'qemu', canManage ? 'withHidden' : 'visible'],
    queryFn: () => templatesApi.featured('qemu', canManage),
    enabled: pveReady,
    staleTime: 30_000,
    retry: false,
  });

  /* 容器系统模板（vztmpl）的默认镜像：与虚拟机模板分开一份配置。
     容器模板页签可能关掉，但配置仍要在快速部署里读，所以这里不按 ctNavOff 禁用。 */
  const lxcFeaturedQuery = useQuery({
    queryKey: ['templates', 'featured', 'lxc', canManage ? 'withHidden' : 'visible'],
    queryFn: () => templatesApi.featured('lxc', canManage),
    enabled: pveReady,
    staleTime: 30_000,
    retry: false,
  });

  /* 容器**系统模板**（vztmpl 文件）。
     和上面那份不是一回事：那份是「被转成模板的机器」（有 VMID，用来克隆），
     这份是存储里的模板**文件**（没有 VMID，用来新建容器时选操作系统）。
     PVE 里两者都叫「模板」—— 页面此前只统计前者，于是明明有系统模板却显示 0。
     这就是「容器模板数量为零」的直接原因（见 templatesApi.vztmpl）。

     容器关掉时**不去取**：这个接口要逐节点问「节点列表 → 存储列表 → 存储内容」
     三跳，是一个负载不轻的轮询，而结果一个字节都不会被渲染。 */
  const vztmplQuery = useQuery({
    queryKey: ['templates', 'vztmpl', canManage ? 'withHidden' : 'visible'],
    queryFn: () => templatesApi.vztmpl({ includeHidden: canManage }),
    enabled: pveReady && !ctNavOff,
    refetchInterval: pveReady && !ctNavOff ? refresh : false,
  });

  const templates = useMemo(() => {
    const list = templatesQuery.data ?? [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (v) =>
        v.name?.toLowerCase().includes(q) ||
        String(v.vmid).includes(q) ||
        v.node.toLowerCase().includes(q) ||
        (v.tags ?? '').toLowerCase().includes(q),
    );
  }, [templatesQuery.data, search]);

  /* 两类模板分开统计：标签页上直接带数量，切换前就知道另一边有几个 */
  const vmTemplates = useMemo(
    () => templates.filter((t) => (t.guest_type ?? 'qemu') !== 'lxc'),
    [templates],
  );
  /* 未受搜索 / 分类筛选影响的虚拟机模板。默认镜像按具体模板（连接 + 节点 +
     VMID）识别；同名但 VMID 不同的两张模板是两张镜像，不能互相点亮。 */
  const allVmTemplates = useMemo(
    () =>
      (templatesQuery.data ?? []).filter(
        (tpl) => (tpl.guest_type ?? 'qemu') !== 'lxc',
      ),
    [templatesQuery.data],
  );

  const featuredEntries = featuredQuery.data?.templates ?? EMPTY_FEATURED;
  const featuredKeys = useMemo(
    () => new Set(featuredEntries.map((entry) => entry.key).filter(Boolean)),
    [featuredEntries],
  );
  const featuredIdentities = useMemo(
    () => new Set(featuredEntries.map(featuredIdentity)),
    [featuredEntries],
  );
  const liveFeaturedKeys = useMemo(
    () => new Set(allVmTemplates.map(featuredTemplateIdentity)),
    [allVmTemplates],
  );
  const liveFeaturedIdentities = useMemo(
    () => new Set(allVmTemplates.map(featuredTemplateIdentity)),
    [allVmTemplates],
  );

  const isTemplateFeatured = useCallback(
    (tpl: TemplateItem) => {
      const identity = featuredTemplateIdentity(tpl);
      return featuredKeys.has(identity) || featuredIdentities.has(identity);
    },
    [featuredIdentities, featuredKeys],
  );

  /* 配置里有、当前模板列表里已找不到的条目：模板删除 / 改名后会出现。
     不要在拉取列表时自动删 —— 节点临时离线也会让列表变空，一次抖动就清掉
     管理员的推荐是不可接受的。 */
  const staleFeatured = useMemo(() => {
    if (!featuredQuery.data || !templatesQuery.data) return [];
    return featuredEntries.filter(
      (entry) =>
        !liveFeaturedKeys.has(entry.key) &&
        !liveFeaturedIdentities.has(featuredIdentity(entry)),
    );
  }, [
    featuredEntries,
    featuredQuery.data,
    liveFeaturedIdentities,
    liveFeaturedKeys,
    templatesQuery.data,
  ]);
  /* ---- 容器系统模板的默认镜像 ----
     vztmpl 是文件：身份用 volid + 节点 + 连接。名称只用于展示，同名模板互不串台。 */
  const allCtSystemRaw = vztmplQuery.data ?? [];
  const ctFeaturedEntries = lxcFeaturedQuery.data?.templates ?? EMPTY_FEATURED;
  const ctFeaturedKeys = useMemo(
    () => new Set(ctFeaturedEntries.map((entry) => entry.key).filter(Boolean)),
    [ctFeaturedEntries],
  );
  const ctFeaturedIdentities = useMemo(
    () => new Set(ctFeaturedEntries.map(featuredIdentity)),
    [ctFeaturedEntries],
  );
  const ctLiveKeys = useMemo(
    () => new Set(allCtSystemRaw.map(ctFeaturedIdentity)),
    [allCtSystemRaw],
  );
  const ctLiveIdentities = useMemo(
    () => new Set(allCtSystemRaw.map(ctFeaturedIdentity)),
    [allCtSystemRaw],
  );

  const isCtFeatured = useCallback(
    (tpl: CtSystemTemplate) => {
      const identity = ctFeaturedIdentity(tpl);
      return ctFeaturedKeys.has(identity) || ctFeaturedIdentities.has(identity);
    },
    [ctFeaturedIdentities, ctFeaturedKeys],
  );

  const staleCtFeatured = useMemo(() => {
    if (!lxcFeaturedQuery.data || !vztmplQuery.data) return [];
    return ctFeaturedEntries.filter(
      (entry) =>
        !ctLiveKeys.has(entry.key) &&
        !ctLiveIdentities.has(featuredIdentity(entry)),
    );
  }, [
    ctFeaturedEntries,
    ctLiveIdentities,
    ctLiveKeys,
    lxcFeaturedQuery.data,
    vztmplQuery.data,
  ]);

  /* 「已转为模板的容器」：这一类是机器，能克隆 */
  const ctTemplates = useMemo(
    () => templates.filter((t) => t.guest_type === 'lxc'),
    [templates],
  );
  /* 「容器系统模板」：这一类是文件，用来新建容器 */
  const ctSystem = useMemo(() => {
    const list = vztmplQuery.data ?? [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (v) =>
        v.name?.toLowerCase().includes(q) ||
        v.storage.toLowerCase().includes(q) ||
        v.node.toLowerCase().includes(q),
    );
  }, [vztmplQuery.data, search]);
  /* 实际生效的标签页。开关一关，无论 state 停在哪儿都按虚拟机页渲染 ——
     用**派生值**而不是 useEffect 往回改：派生不会先渲染出一帧已经不该存在的
     容器视图，也不会让下面那几处 `=== 'lxc'` 各写一遍（见 ctSystemShown）。 */
  const activeTab: TemplateTab = ctNavOff ? 'qemu' : tab;

  /* 已下线清单：管理员用它做「失效记录清理」。列表接口本身已经带 hidden
     标记，这里单独取一份是为了拿到 PVE 里已经删掉、列表里不再出现的条目。 */
  const visibilityQuery = useQuery({
    queryKey: ['templates', 'visibility', activeTab],
    queryFn: () => templatesApi.visibility(activeTab),
    enabled: pveReady && canManage,
    staleTime: 30_000,
    retry: false,
  });

  const shownAll = activeTab === 'lxc' ? ctTemplates : vmTemplates;
  const ctSystemAll = activeTab === 'lxc' ? ctSystem : [];
  /* 管理员可以切到「只看已下线」；普通用户没有这个入口，也不会有 hidden 项。 */
  const shown = offlineOnly ? shownAll.filter((tpl) => tpl.hidden) : shownAll;
  /* 标签页上的数字必须把两类都算上，否则又会回到「我有 2 个却显示 0」 */
  const ctCount = ctTemplates.length + ctSystem.length;
  /* 系统模板**只在「容器模板」标签页**露面。
     它是容器的东西（vztmpl 文件），放到虚拟机模板页上不对题，而且会把那一页
     整个搞乱：虚拟机模板会被打上「已转为模板的容器」的分组标题，空态也不再
     触发（条件里算了系统模板）。

     下面是**唯一**的 tab 出口，渲染和判断都只看这一份 —— 分散着各写一遍
     `tab === 'lxc'`，漏掉任何一处都会重演这个 bug。 */
  const ctSystemShown = offlineOnly
    ? ctSystemAll.filter((tpl) => tpl.hidden)
    : ctSystemAll;

  /* 当前页签下已下线的模板数量：工具栏据此决定要不要摆「只看已下线」 */
  const hiddenCount = useMemo(() => {
    const list = activeTab === 'lxc' ? [...ctTemplates, ...ctSystem] : vmTemplates;
    return list.filter((tpl) => tpl.hidden).length;
  }, [activeTab, ctTemplates, ctSystem, vmTemplates]);

  /* 已下线但 PVE 里已经找不到的记录（模板删除 / 连接删除）。模板页提供
     清理入口；节点临时离线时列表可能变空，不能自动删 —— 一次抖动就清掉
     管理员的配置是不可接受的。 */
  const staleVisibility = useMemo(() => {
    if (!canManage) return [];
    const machines = new Set(
      (templatesQuery.data ?? []).map(
        (tpl) => `${tpl.connection_id ?? ''}|${tpl.node}|${tpl.vmid}`,
      ),
    );
    const files = vztmplQuery.data ?? [];
    return (visibilityQuery.data?.templates ?? []).filter((entry) => {
      if (entry.vmid) {
        return !machines.has(
          `${entry.connection_id}|${entry.node}|${entry.vmid}`,
        );
      }
      return !files.some(
        (file) =>
          (file.connection_id ?? '') === entry.connection_id &&
          file.volid === entry.volid &&
          (entry.node === '' || file.node === entry.node),
      );
    });
  }, [
    canManage,
    templatesQuery.data,
    vztmplQuery.data,
    visibilityQuery.data,
  ]);

  /* 分类：先打标（名称 → 家族）再筛选、分组。分组只收实际存在的系统，
     搜索过滤后空组自然消失；表格视图保持平铺（分组表头会打断列对齐），
     但行序按家族排，同类自然连在一起，另有一列「系统」直接标明类别。 */
  const taggedVm = useMemo(() => tagFamilies(shown), [shown]);
  const taggedCt = useMemo(() => tagFamilies(ctSystemShown), [ctSystemShown]);

  /* 筛选条上的分类：按家族聚合数量，只列**当前真的有模板**的系统。
     容器系统模板与已转模板的容器同属一个标签页，两者一起计数 ——
     分开数会让筛选条的总数跟下面的列表对不上。 */
  const familyChips = useMemo(() => {
    const counts = new Map<OsFamilyKey, { family: OsFamily; count: number }>();
    for (const { family } of [...taggedVm, ...taggedCt]) {
      const hit = counts.get(family.key);
      if (hit) hit.count += 1;
      else counts.set(family.key, { family, count: 1 });
    }
    return [...counts.values()].sort((a, b) => a.family.rank - b.family.rank);
  }, [taggedVm, taggedCt]);

  /* 切页签 / 搜索后，选中的系统可能一个都不剩：这时按「全部」渲染，
     而不是让人对着一屏空白以为模板没了。选择本身保留，切回来还在。 */
  const activeFamily: OsFamilyKey | 'all' =
    familyFilter === 'all' ||
    familyChips.some((chip) => chip.family.key === familyFilter)
      ? familyFilter
      : 'all';

  /* 只有一个系统时不摆筛选条：点它不会让列表有任何变化，纯噪音 */
  const showChips = familyChips.length > 1;

  const visibleVm = useMemo(
    () => scopeByFamily(taggedVm, activeFamily),
    [taggedVm, activeFamily],
  );
  const visibleCt = useMemo(
    () => scopeByFamily(taggedCt, activeFamily),
    [taggedCt, activeFamily],
  );

  const groupedTemplates = useMemo(() => groupTagged(visibleVm), [visibleVm]);
  const groupedCtSystem = useMemo(() => groupTagged(visibleCt), [visibleCt]);

  /* 列表视图的行序与卡片分组一致：同一系统连着排，跨类扫读不跳 */
  const listRows = useMemo(
    () => groupedTemplates.flatMap((group) => group.items),
    [groupedTemplates],
  );
  const ctListRows = useMemo(
    () => groupedCtSystem.flatMap((group) => group.items),
    [groupedCtSystem],
  );

  /* 「从现有虚拟机转换为模板」需要虚拟机列表，且只在要用到时才拉取 ——
     转换弹窗和创建向导里都有这一个页签，两个开关都要算进去。
     普通用户在这里只会看到自己名下的虚拟机（这正是期望的范围）。 */
  const convertCandidatesNeeded = convertOpen || wizardOpen;
  const vmsQuery = useQuery({
    queryKey: ['vms', 'all'],
    queryFn: () => vmsApi.list(),
    enabled: convertCandidatesNeeded,
    staleTime: 30_000,
  });

  /* 容器同样能转模板（PVE 的 pct template），所以候选里也要有容器。
     容器关掉时不拉：转出来的「已转模板的容器」在这一页已经没有位置了
     （容器模板页签被隐去），这个列表纯粹是白跑一趟。 */
  const lxcQuery = useQuery({
    queryKey: ['lxc', 'all'],
    queryFn: () => lxcApi.list(),
    enabled: convertCandidatesNeeded && !ctNavOff,
    staleTime: 30_000,
  });

  /* 转换候选 = 非模板的虚拟机 + 非模板的容器（容器关掉时只有前者）。
     否则「从现有机器转换」的下拉里还留着容器，转出来的模板却无处可看 ——
     与页签隐去是同一件事的两半。 */
  const nonTemplates = useMemo(
    () =>
      [...(vmsQuery.data ?? []), ...(ctNavOff ? [] : (lxcQuery.data ?? []))].filter(
        (v) => !v.template,
      ),
    [vmsQuery.data, lxcQuery.data, ctNavOff],
  );

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['vms'] });
    void queryClient.invalidateQueries({ queryKey: ['lxc'] });
    void queryClient.invalidateQueries({ queryKey: ['templates'] });
    void queryClient.invalidateQueries({ queryKey: ['cluster'] });
  };

  /* ---- 快速部署默认镜像：整份替换 ------------------------------------------
     勾选一张镜像时把它在各个节点 / 连接上的副本一起写入，而不是只写当前这一
     份 —— 快速部署换到另一台节点时，匹配的就是同一张镜像的另一份副本。 */
  const saveFeatured = useCallback(
    async (next: FeaturedTemplate[], message: string) => {
      setFeaturedBusy(true);
      try {
        await templatesApi.setFeatured(next);
        await queryClient.invalidateQueries({
          queryKey: ['templates', 'featured'],
        });
        toast.success(message);
      } catch (err) {
        toast.error(t('templates.featuredSaveFailed'), errorMessage(err));
      } finally {
        setFeaturedBusy(false);
      }
    },
    [queryClient, t, toast],
  );

  const toggleFeatured = useCallback(
    (tpl: TemplateItem) => {
      if (!canManage || featuredBusy) return;
      const identity = featuredTemplateIdentity(tpl);
      const on = featuredKeys.has(identity) || featuredIdentities.has(identity);
      /* 只按具体身份增删：同名但 VMID 不同的另一张模板不能跟着切换。 */
      const withoutThis = (entry: FeaturedTemplate) =>
        featuredIdentity(entry) !== identity && entry.key !== identity;

      if (on) {
        void saveFeatured(
          featuredEntries.filter(withoutThis),
          t('templates.featuredSaved'),
        );
        return;
      }

      void saveFeatured(
        [
          ...featuredEntries.filter(withoutThis),
          {
            connection_id: tpl.connection_id ?? '',
            node: tpl.node,
            vmid: tpl.vmid,
            name: tpl.name,
            rootfs_gb: tpl.rootfs_gb ?? null,
            key: identity,
          },
        ],
        t('templates.featuredSaved'),
      );
    },
    [
      canManage,
      featuredBusy,
      featuredEntries,
      featuredIdentities,
      featuredKeys,
      saveFeatured,
      t,
    ],
  );

  const clearFeatured = useCallback(() => {
    if (!canManage || featuredBusy) return;
    void saveFeatured([], t('templates.featuredCleared'));
  }, [canManage, featuredBusy, saveFeatured, t]);

  const pruneFeatured = useCallback(() => {
    if (!canManage || featuredBusy) return;
    void saveFeatured(
      featuredEntries.filter(
        (entry) =>
          liveFeaturedKeys.has(entry.key) ||
          liveFeaturedIdentities.has(featuredIdentity(entry)),
      ),
      t('templates.featuredPruned'),
    );
  }, [
    canManage,
    featuredBusy,
    featuredEntries,
    liveFeaturedIdentities,
    liveFeaturedKeys,
    saveFeatured,
    t,
  ]);

  const saveCtFeatured = useCallback(
    async (next: FeaturedTemplate[], message: string) => {
      setFeaturedBusy(true);
      try {
        await templatesApi.setFeatured(next, 'lxc');
        await queryClient.invalidateQueries({
          queryKey: ['templates', 'featured'],
        });
        toast.success(message);
      } catch (err) {
        toast.error(t('templates.featuredSaveFailed'), errorMessage(err));
      } finally {
        setFeaturedBusy(false);
      }
    },
    [queryClient, t, toast],
  );

  const toggleCtFeatured = useCallback(
    (tpl: CtSystemTemplate) => {
      if (!canManage || featuredBusy) return;
      const identity = ctFeaturedIdentity(tpl);
      const on =
        ctFeaturedKeys.has(identity) || ctFeaturedIdentities.has(identity);
      /* vztmpl 同名文件按 volid + 节点区分，切一张不影响另一张。 */
      const withoutThis = (entry: FeaturedTemplate) =>
        featuredIdentity(entry) !== identity && entry.key !== identity;

      if (on) {
        void saveCtFeatured(
          ctFeaturedEntries.filter(withoutThis),
          t('templates.featuredSaved'),
        );
        return;
      }

      void saveCtFeatured(
        [
          ...ctFeaturedEntries.filter(withoutThis),
          {
            connection_id: tpl.connection_id ?? '',
            node: tpl.node,
            volid: tpl.volid,
            name: tpl.name,
            size: tpl.size ?? null,
            key: identity,
          },
        ],
        t('templates.featuredSaved'),
      );
    },
    [
      canManage,
      ctFeaturedEntries,
      ctFeaturedIdentities,
      ctFeaturedKeys,
      featuredBusy,
      saveCtFeatured,
      t,
    ],
  );

  const clearCtFeatured = useCallback(() => {
    if (!canManage || featuredBusy) return;
    void saveCtFeatured([], t('templates.featuredCleared'));
  }, [canManage, featuredBusy, saveCtFeatured, t]);

  const pruneCtFeatured = useCallback(() => {
    if (!canManage || featuredBusy) return;
    void saveCtFeatured(
      ctFeaturedEntries.filter(
        (entry) =>
          ctLiveKeys.has(entry.key) ||
          ctLiveIdentities.has(featuredIdentity(entry)),
      ),
      t('templates.featuredPruned'),
    );
  }, [
    canManage,
    ctFeaturedEntries,
    ctLiveIdentities,
    ctLiveKeys,
    featuredBusy,
    saveCtFeatured,
    t,
  ]);

  /* ---- 模板上下线 -------------------------------------------------------
     只改面板侧可见性：不删除 PVE 模板、不影响已创建的机器。管理员仍能
     看到并选择已下线模板，普通用户在列表与创建入口都看不到。 */
  const saveVisibility = useCallback(
    async (entries: TemplateVisibilityEntry[], message: string) => {
      setVisibilityBusy(true);
      try {
        await templatesApi.setVisibility(entries);
        /* 模板列表、容器模板、快速部署推荐都要跟着变；visibility 清单也
           在 ['templates'] 前缀下，一并失效。 */
        await queryClient.invalidateQueries({ queryKey: ['templates'] });
        await queryClient.invalidateQueries({ queryKey: ['lxc-templates'] });
        await queryClient.invalidateQueries({ queryKey: ['lxc', 'templates'] });
        toast.success(message);
      } catch (err) {
        toast.error(t('templates.offlineSaveFailed'), errorMessage(err));
      } finally {
        setVisibilityBusy(false);
      }
    },
    [queryClient, t, toast],
  );

  const toggleVmOffline = useCallback(
    (tpl: TemplateItem, hidden: boolean) => {
      if (!canManage || visibilityBusy) return;
      const entry: TemplateVisibilityEntry = {
        guest_type: (tpl.guest_type ?? 'qemu') as 'qemu' | 'lxc',
        connection_id: tpl.connection_id ?? '',
        node: tpl.node,
        vmid: tpl.vmid,
        volid: '',
        name: tpl.name,
        ostype: tpl.ostype ?? '',
        hidden,
      };
      return saveVisibility(
        [entry],
        hidden ? t('templates.offlineSaved') : t('templates.onlineSaved'),
      );
    },
    [canManage, saveVisibility, t, visibilityBusy],
  );

  const toggleCtOffline = useCallback(
    (tpl: CtSystemTemplate, hidden: boolean) => {
      if (!canManage || visibilityBusy) return;
      const entry: TemplateVisibilityEntry = {
        guest_type: 'lxc',
        connection_id: tpl.connection_id ?? '',
        // 共享存储后端会按通配存，这里把 shared 一起带上，节点只作展示
        node: tpl.shared ? '' : tpl.node,
        volid: tpl.volid,
        name: tpl.name,
        shared: Boolean(tpl.shared),
        hidden,
      };
      return saveVisibility(
        [entry],
        hidden ? t('templates.offlineSaved') : t('templates.onlineSaved'),
      );
    },
    [canManage, saveVisibility, t, visibilityBusy],
  );

  /* 下线要先过一道确认：它不删东西、也随时能撤回，但会让普通用户瞬间
     失去这张模板（列表、快速部署、创建向导同时消失）。上线是恢复操作，
     直接执行即可，不必再确认。 */
  const confirmOffline = useCallback(async () => {
    const target = offlineTarget;
    if (!target) return;
    if (target.kind === 'vm') await toggleVmOffline(target.template, true);
    else await toggleCtOffline(target.template, true);
    setOfflineTarget(null);
  }, [offlineTarget, toggleCtOffline, toggleVmOffline]);

  const pruneVisibility = useCallback(() => {
    if (!canManage || visibilityBusy || !staleVisibility.length) return;
    const entries: TemplateVisibilityEntry[] = staleVisibility.map((entry) => ({
      ...entry,
      hidden: false,
    }));
    void saveVisibility(entries, t('templates.offlinePruned'));
  }, [canManage, saveVisibility, staleVisibility, t, visibilityBusy]);

  /* 把一台非模板机器转成模板。
     转换弹窗与创建向导里的那个页签共用这一份 —— 两条路径的行为、报错和刷新
     必须一致，各写一份迟早会分叉。
     注意：机器必须先关机，后端对运行中的机器直接回 409。 */
  const convertToTemplate = async (vm: VmSummary) => {
    setBusy(true);
    try {
      await runner.run(
        /* 容器走 /lxc 那条（PVE 的 pct template），虚拟机走 /vms 那条 */
        vm.type === 'lxc'
          ? lxcApi.toTemplate(vm.node, vm.vmid, vm.connection_id)
          : vmsApi.toTemplate(vm.node, vm.vmid, vm.connection_id),
        {
          title: t('templates.convertTask', { name: vm.name || vm.vmid }),
          node: vm.node,
          invalidate: [['vms'], ['lxc'], ['templates'], ['cluster']],
        },
      );
      /* 两个入口都关掉：不管用户是从哪个弹窗点的，转换完都不该再留着它 */
      setConvertOpen(false);
      setWizardOpen(false);
      invalidate();
    } finally {
      setBusy(false);
    }
  };

  /* 列表视图：与卡片同信息量，操作列锁在最后（顺序不能让用户拖走） */
  /* 系统模板（vztmpl）的列。刻意比模板机少几列：它是个**文件**，
     没有 CPU/内存/运行时长这些「机器」才有的属性，摆上来只会是一排「—」。 */
  const ctSystemColumns = useMemo<Array<Column<CtSystemTemplate>>>(
    () => [
      {
        key: 'name',
        header: t('templates.colName'),
        width: 260,
        render: (tpl) => (
          <span className="flex items-center gap-8" title={tpl.volid}>
            <IconDisk size={15} aria-hidden="true" />
            <span className="truncate">{tpl.name}</span>
            {tpl.hidden ? (
              <Badge
                variant="warning"
                size="sm"
                title={t('templates.offlineHint')}
              >
                {t('templates.offlineBadge')}
              </Badge>
            ) : null}
          </span>
        ),
      },
      {
        key: 'os',
        header: t('templates.colOs'),
        width: 130,
        /* vztmpl 是一份文件，PVE 不提供 ostype —— 只能按文件名判断家族 */
        render: (tpl) => <OsTag family={templateFamily({ name: tpl.name })} />,
      },
      {
        key: 'storage',
        header: t('templates.colStorage'),
        width: 140,
        render: (tpl) => <code className="fs-xs">{tpl.storage}</code>,
      },
      {
        key: 'node',
        header: t('templates.colNode'),
        width: 140,
        render: (tpl) => (
          <span className="flex items-center gap-6">
            {/* 共享存储给徽章而不是节点名：模板在这台集群的任意节点都能用，
                写死一个节点等于凭空给用户加了一条限制（见 ctShared） */}
            {tpl.shared ? (
              <Badge variant="neutral" size="sm" title={t('templates.ctSharedHint')}>
                {t('templates.ctShared')}
              </Badge>
            ) : (
              tpl.node
            )}
            {tpl.connection_name ? (
              <Badge variant="neutral" size="sm">
                {tpl.connection_name}
              </Badge>
            ) : null}
          </span>
        ),
      },
      {
        key: 'size',
        header: t('templates.colSize'),
        width: 100,
        render: (tpl) => <span className="mono">{formatBytes(tpl.size, 0)}</span>,
      },
      /* 单独成列：这是每行最重要的配置动作，混在操作列里会被「创建 / 下线」
         挤成一个小图标。160px 足够放下胶囊（英文 Quick Deploy 也放得下） */
      ...(canManage
        ? [
            {
              key: 'featured',
              header: t('templates.colFeatured'),
              width: 160,
              render: (tpl: CtSystemTemplate) => (
                <FeaturedToggle
                  on={isCtFeatured(tpl)}
                  disabled={featuredBusy}
                  onToggle={() => toggleCtFeatured(tpl)}
                />
              ),
            } satisfies Column<CtSystemTemplate>,
          ]
        : []),
      {
        key: 'actions',
        header: '',
        width: 190,
        align: 'right',
        locked: true,
        label: t('common.actions'),
        render: (tpl) => (
          <span className="row-actions tpl-actions">
            <Button
              size="sm"
              variant="ghost"
              disabled={!canCreateCt}
              onClick={() => goCreateCt(tpl)}
            >
              {t('templates.ctCreate')}
            </Button>
            {/* 下线是「影响所有普通用户」的动作，和常规操作隔开一段：文字 +
                警示色 + 独立分组，扫读时不会和旁边的创建 / 星标混成一片 */}
            {canManage ? (
              <span className="row-actions-split">
                <Button
                  size="sm"
                  variant={tpl.hidden ? 'warning' : 'secondary'}
                  icon={tpl.hidden ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                  title={
                    tpl.hidden
                      ? t('templates.onlineAction')
                      : t('templates.offlineAction')
                  }
                  aria-label={
                    tpl.hidden
                      ? t('templates.onlineAction')
                      : t('templates.offlineAction')
                  }
                  disabled={visibilityBusy}
                  onClick={() =>
                    tpl.hidden
                      ? toggleCtOffline(tpl, false)
                      : setOfflineTarget({ kind: 'ct', template: tpl })
                  }
                >
                  {tpl.hidden
                    ? t('templates.onlineActionShort')
                    : t('templates.offlineActionShort')}
                </Button>
              </span>
            ) : null}
          </span>
        ),
      },
    ],
    [
      canCreateCt,
      canManage,
      featuredBusy,
      isCtFeatured,
      t,
      toggleCtFeatured,
      toggleCtOffline,
      visibilityBusy,
    ],
  );

  const templateColumns = useMemo<Array<Column<TemplateItem>>>(
    () => [
      {
        key: 'name',
        header: t('templates.colName'),
        width: 200,
        render: (tpl) => (
          <span className="flex items-center gap-8" title={tpl.name}>
            <span className="fw-600">
              {tpl.name || `${activeTab === 'lxc' ? 'CT' : 'VM'} ${tpl.vmid}`}
            </span>
            {tpl.hidden ? (
              <Badge
                variant="warning"
                size="sm"
                title={t('templates.offlineHint')}
              >
                {t('templates.offlineBadge')}
              </Badge>
            ) : null}
          </span>
        ),
      },
      {
        key: 'os',
        header: t('templates.colOs'),
        width: 130,
        render: (tpl) => (
          <OsTag family={templateFamily({ name: tpl.name, ostype: tpl.ostype })} />
        ),
      },
      {
        key: 'vmid',
        header: 'VMID',
        width: 90,
        mono: true,
        render: (tpl) => tpl.vmid,
      },
      {
        key: 'node',
        header: t('common.node'),
        width: 150,
        render: (tpl) => (
          <span>
            {tpl.node}
            {tpl.connection_name ? (
              <span className="text-muted"> · {tpl.connection_name}</span>
            ) : null}
          </span>
        ),
      },
      {
        key: 'cpu',
        header: 'CPU',
        width: 80,
        render: (tpl) => t('templates.coresValue', { count: tpl.maxcpu ?? '—' }),
      },
      {
        key: 'mem',
        header: t('templates.colMem'),
        width: 100,
        render: (tpl) => formatBytes(tpl.maxmem, 0),
      },
      {
        key: 'disk',
        header: t('templates.colDisk'),
        width: 100,
        /* 系统盘容量与创建向导同源（rootfs_gb，读不到才退回 maxdisk）：
           以前这里只读 maxdisk，同一个模板在模板页与下发页会出现两个数。 */
        render: (tpl) => vmTemplateDiskText(tpl),
      },
      {
        key: 'tags',
        header: t('templates.colTags'),
        width: 160,
        render: (tpl) =>
          parseTags(tpl.tags).length ? (
            <TagList tags={parseTags(tpl.tags)} max={2} />
          ) : (
            <span className="text-muted">—</span>
          ),
      },
      /* 「快速部署」独立成列：它决定普通用户首屏看到什么，是本页最重要的配置
         动作。挤在操作列里会和「查看详情」等按钮抢宽度，也显不出主次。
         容器模板页签没有这一项（快速部署只按 vztmpl 配） */
      ...(activeTab === 'qemu' && canManage
        ? [
            {
              key: 'featured',
              header: t('templates.colFeatured'),
              width: 160,
              render: (tpl: TemplateItem) => (
                <FeaturedToggle
                  on={isTemplateFeatured(tpl)}
                  disabled={featuredBusy}
                  onToggle={() => toggleFeatured(tpl)}
                />
              ),
            } satisfies Column<TemplateItem>,
          ]
        : []),
      {
        key: 'actions',
        header: t('templates.colActions'),
        /* 320px：中文一行放得下，英文（View details / Take offline）也有余量，
           不再靠换行硬塞 */
        width: 320,
        align: 'right',
        locked: true,
        label: t('templates.colActions'),
        render: (tpl) => (
          /* row-actions：与列表页一致的操作单元格（右对齐）；tpl-actions 把
             间距放宽到 6px —— 这几个按钮一个是跳转、一个是影响全员的下线，
             挤在 2px 里最容易点错 */
          <span className="row-actions tpl-actions">
            {/* 克隆是常规动作：主按钮让给「快速部署」，这里降为次要按钮 */}
            <Button
              size="sm"
              variant="secondary"
              onClick={() => setCloneTarget(tpl)}
              disabled={!canClone}
            >
              {t('templates.clone')}
            </Button>
            {/* 模板详情 = 那台模板虚拟机自己的页面（控制台 / 电源 / 配置）。
                模板机通常归 root 或管理员，普通用户点进去只会被归属校验挡成
                404（"该虚拟机接口暂不可用"）。模板对普通用户唯一有意义的动作是
                克隆，所以这个入口只留给有 template.manage 的账号。
                中性次要样式 + 与其它动作同高：纯跳转，不该和「下线」抢视觉权重。 */}
            {canManage ? (
              <Button
                size="sm"
                variant="secondary"
                icon={<IconExpand size={14} />}
                title={t('templates.viewDetail')}
                onClick={() =>
                  navigate(
                    tpl.guest_type === 'lxc'
                      ? `/lxc/${tpl.node}/${tpl.vmid}`
                      : `/vms/${tpl.node}/${tpl.vmid}`,
                  )
                }
              >
                {t('templates.viewDetail')}
              </Button>
            ) : null}
            {/* 下线：影响所有普通用户的可见性，独立分组 + 警示色。
                上线只是恢复，用中性按钮且不再二次确认。 */}
            {canManage ? (
              <span className="row-actions-split">
                <Button
                  size="sm"
                  variant={tpl.hidden ? 'warning' : 'secondary'}
                  icon={tpl.hidden ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                  title={
                    tpl.hidden
                      ? t('templates.onlineAction')
                      : t('templates.offlineAction')
                  }
                  aria-label={
                    tpl.hidden
                      ? t('templates.onlineAction')
                      : t('templates.offlineAction')
                  }
                  disabled={visibilityBusy}
                  onClick={() =>
                    tpl.hidden
                      ? toggleVmOffline(tpl, false)
                      : setOfflineTarget({ kind: 'vm', template: tpl })
                  }
                >
                  {tpl.hidden
                    ? t('templates.onlineActionShort')
                    : t('templates.offlineActionShort')}
                </Button>
              </span>
            ) : null}
            {canManage ? (
              <IconButton
                label={t('templates.deleteAria', { name: tpl.name })}
                variant="danger"
                onClick={() => setDeleteTarget(tpl)}
              >
                <IconTrash size={15} />
              </IconButton>
            ) : null}
          </span>
        ),
      },
    ],
    [
      canClone,
      canManage,
      navigate,
      activeTab,
      t,
      featuredBusy,
      isTemplateFeatured,
      toggleFeatured,
      toggleVmOffline,
      visibilityBusy,
    ],
  );

  return (
    <PageShell
      title={
        <>
          <IconTemplate size={20} />
          {t('templates.title')}
        </>
      }
      /* 总数与容器数都要算上系统模板，否则会出现「共 4 个模板（容器 0）」
         而标签页上写着「容器模板（5）」的自相矛盾 —— 同一屏里两个数字对不上，
         比数字本身错更让人不敢信。 */
      subtitle={t('templates.subtitle', {
        total: templates.length + ctSystem.length,
        vm: vmTemplates.length,
        ct: ctCount,
      })}
      actions={
        <>
          <Button
            variant="secondary"
            icon={<IconRefresh size={15} />}
            onClick={() => void templatesQuery.refetch()}
            loading={templatesQuery.isFetching && !templatesQuery.isLoading}
          >
            {t('templates.refresh')}
          </Button>
          {canManage ? (
            <>
              {/* 「从现有机器转换」必须常驻在页头。以前它只出现在列表为空的
                  空状态里，于是模板库一旦有东西，用户就再也找不到这个入口了。 */}
              <Button
                variant="secondary"
                icon={<IconVm size={15} />}
                onClick={() => setConvertOpen(true)}
                title={t('templates.convertDesc')}
              >
                {t('templates.convertFromVm')}
              </Button>
              <Button
                variant="primary"
                icon={<IconPlus size={15} />}
                onClick={() => setWizardOpen(true)}
              >
                {t('templates.create')}
              </Button>
            </>
          ) : null}
        </>
      }
    >
      {/* 从创建页的「去准备模板」过来：把「回去接着填」摆在第一屏，
          别让人准备好模板后又在侧边栏里找创建入口。 */}
      {fromCreate ? (
        <Notice
          tone="info"
          title={t('templates.fromCreateTitle')}
          action={
            <Button size="sm" variant="primary" onClick={returnToCreate}>
              {t('templates.fromCreateAction')}
            </Button>
          }
        >
          {t('templates.fromCreateBody')}
        </Notice>
      ) : null}

      {/* ---- 最佳实践说明 ---- */}
      <CollapsibleCard
        title={t('templates.bestPractice')}
        icon={<IconCloud size={16} />}
      >
        <ul>
          <li>
            <strong>{t('templates.bpImage')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpImageBody')}
          </li>
          <li>
            <strong>{t('templates.bpBus')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpBusBody')}
          </li>
          <li>
            <strong>{t('templates.bpFirmware')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpFirmwareBody')}
          </li>
          <li>
            <strong>{t('templates.bpCiDriver')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpCiDriverBody')}
          </li>
          <li>
            <strong>{t('templates.bpDefaultUser')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpDefaultUserBody')}
          </li>
          <li>
            <strong>{t('templates.bpNetwork')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpNetworkBody')}
          </li>
          <li>
            <strong>{t('templates.bpMemory')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpMemoryBody')}
          </li>
          <li>
            <strong>{t('templates.bpCleanup')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpCleanupBody')}
          </li>
          <li>
            <strong>{t('templates.bpTags')}</strong>
            {t('templates.bpColon')}
            {t('templates.bpTagsBody')}
          </li>
        </ul>
      </CollapsibleCard>

      {/* ---- 工具栏：类型页签 + 按系统筛选 + 默认镜像 + 搜索 + 展示方式 ----
          原先「VM / 容器」与「按系统」是两条独立白条，页面顶上并排出现两块
          卡片，看着像两组同级的页签。现在合成一条：左边是「看哪一类 → 看哪个
          系统 → 默认镜像」这一条连续的选择链（细竖线分隔），右边是搜索与展示方式。 */}
      <div
        className={`toolbar tpl-toolbar${view === 'cards' || showChips ? ' is-standalone' : ''}`}
      >
        <div className="toolbar-left tpl-toolbar-main">
          <SegmentedControl<TemplateTab>
            value={activeTab}
            onChange={setTab}
            ariaLabel={t('templates.tabTypeAria')}
            options={
              ctNavOff
                ? /* 容器被导航栏功能开关关掉：这个页签整项隐去。留着它等于给了一个
                     点进去也会被路由弹回来的死入口（/lxc 已被 Layout 拦截）。 */
                  [{ label: t('templates.tabVm', { count: vmTemplates.length }), value: 'qemu' }]
                : [
                    {
                      label: t('templates.tabVm', { count: vmTemplates.length }),
                      value: 'qemu',
                    },
                    {
                      /* 两类都算上：已转为模板的容器 + 系统模板文件。
                         只数前者正是「明明有 2 个容器模板却显示 0」的原因。 */
                      label: t('templates.tabCt', { count: ctCount }),
                      value: 'lxc',
                    },
                  ]
            }
          />
          {/* 分类筛选：卡片与列表**共用**。只在真的有两类以上系统时出现 ——
              全是一个系统时点它不会让列表有任何变化，纯属噪音。 */}
          {showChips ? (
            <>
              <span className="tpl-toolbar-sep" aria-hidden="true" />
              <div
                className="os-filter"
                role="group"
                aria-label={t('templates.filterAria')}
              >
                <span className="os-filter-label">
                  <IconFilter size={13} aria-hidden="true" />
                  {t('templates.filterLabel')}
                </span>
                <button
                  type="button"
                  className={`os-chip${activeFamily === 'all' ? ' is-on' : ''}`}
                  aria-pressed={activeFamily === 'all'}
                  onClick={() => setFamilyFilter('all')}
                >
                  {t('templates.filterAll')}
                  <span className="os-chip-count">
                    {familyChips.reduce((sum, chip) => sum + chip.count, 0)}
                  </span>
                </button>
                {familyChips.map((chip) => (
                  <button
                    type="button"
                    key={chip.family.key}
                    className={`os-chip${activeFamily === chip.family.key ? ' is-on' : ''}`}
                    data-os={chip.family.key}
                    aria-pressed={activeFamily === chip.family.key}
                    onClick={() => setFamilyFilter(chip.family.key)}
                  >
                    <OsLogo family={chip.family} size="chip" />
                    {osFamilyLabel(chip.family, t)}
                    <span className="os-chip-count">{chip.count}</span>
                  </button>
                ))}
              </div>
            </>
          ) : null}

          {/* 已下线：管理员核对「哪些模板没放给用户」的入口。没有已下线模板
              时整块不出现，避免工具栏多一个永远为 0 的筛选。 */}
          {canManage && (hiddenCount > 0 || offlineOnly) ? (
            <>
              <span className="tpl-toolbar-sep" aria-hidden="true" />
              <div
                className="tpl-featured-inline"
                title={t('templates.offlineFilterHint')}
              >
                <span
                  className={`tpl-featured-mark${hiddenCount ? ' is-on' : ''}`}
                  aria-hidden="true"
                >
                  <IconEyeOff size={14} />
                </span>
                <button
                  type="button"
                  className={`os-chip${offlineOnly ? ' is-on' : ''}`}
                  aria-pressed={offlineOnly}
                  onClick={() => setOfflineOnly((value) => !value)}
                >
                  {t('templates.offlineFilter', { n: hiddenCount })}
                </button>
                {staleVisibility.length ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={visibilityBusy}
                    onClick={pruneVisibility}
                  >
                    {t('templates.offlinePrune', {
                      n: staleVisibility.length,
                    })}
                  </Button>
                ) : null}
              </div>
            </>
          ) : null}

          {/* 快速部署默认镜像：排在「按系统」之后，作为筛选链末端的配置入口。
              完整规则说明放 title，避免把工具栏撑成第二行；星标散在每张卡片上，
              这里只留总量与两个出口。虚拟机与容器各有一份配置，按页签切换。 */}
          {canManage ? (
            <>
              <span className="tpl-toolbar-sep" aria-hidden="true" />
              <div
                className="tpl-featured-inline"
                title={
                  activeTab === 'qemu'
                    ? t('templates.featuredHint')
                    : t('templates.featuredHintLxc')
                }
              >
                <span
                  className={`tpl-featured-mark${
                    (activeTab === 'qemu'
                      ? featuredEntries.length
                      : ctFeaturedEntries.length)
                      ? ' is-on'
                      : ''
                  }`}
                  aria-hidden="true"
                >
                  <IconStar size={14} />
                </span>
                <span className="tpl-featured-title">
                  {activeTab === 'qemu'
                    ? featuredEntries.length
                      ? t('templates.featuredCount', {
                          n: featuredEntries.length,
                        })
                      : t('templates.featuredEmpty')
                    : ctFeaturedEntries.length
                      ? t('templates.featuredCountLxc', {
                          n: ctFeaturedEntries.length,
                        })
                      : t('templates.featuredEmptyLxc')}
                </span>
                {(activeTab === 'qemu'
                  ? staleFeatured.length
                  : staleCtFeatured.length) ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={featuredBusy}
                    onClick={
                      activeTab === 'qemu' ? pruneFeatured : pruneCtFeatured
                    }
                  >
                    {t('templates.featuredPrune', {
                      n:
                        activeTab === 'qemu'
                          ? staleFeatured.length
                          : staleCtFeatured.length,
                    })}
                  </Button>
                ) : null}
                {(activeTab === 'qemu'
                  ? featuredEntries.length
                  : ctFeaturedEntries.length) ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={featuredBusy}
                    onClick={
                      activeTab === 'qemu' ? clearFeatured : clearCtFeatured
                    }
                  >
                    {t('templates.featuredClear')}
                  </Button>
                ) : null}
              </div>
            </>
          ) : null}
        </div>
        <div className="toolbar-right">
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('templates.searchPlaceholder')}
            block={false}
            aria-label={t('templates.searchAria')}
          />
          <SegmentedControl<ViewMode>
            value={view}
            onChange={setView}
            ariaLabel={t('templates.viewAria')}
            options={[
              { label: t('templates.viewCards'), value: 'cards' },
              { label: t('templates.viewList'), value: 'list' },
            ]}
          />
          <span className="fs-sm text-muted">
            {t('templates.totalShown', { count: shown.length })}
          </span>
        </div>
      </div>

      {/* ---- 模板列表：卡片网格 或 表格 ---- */}
      {templatesQuery.isLoading ? (
        <CardSkeleton count={4} height={200} />
      ) : !pveReady || templatesQuery.isError ? (
        <PveQueryError
          title={t('templates.loadFailed')}
          error={templatesQuery.error}
          onRetry={() => void templatesQuery.refetch()}
        />
      ) : shown.length === 0 && ctSystemShown.length === 0 ? (
        <Card>
          <EmptyState
            title={
              search
                ? t('templates.emptySearch')
                : activeTab === 'lxc'
                  ? t('templates.emptyCt')
                  : t('templates.emptyVm')
            }
            description={
              search ? (
                t('templates.emptySearchDesc')
              ) : (
                <>
                  {t('templates.emptyDesc')}
                  {/* 向导能覆盖绝大多数场景，但批量/自动化场景直接给命令更快，
                      省得用户去翻 PVE 文档 */}
                  <span className="empty-cli">
                    {t('templates.emptyCli')}
                    <code className="mono">{t('templates.emptyCliImport')}</code>
                    {t('templates.emptyCliTail')}
                    <code className="mono">
                      {t('templates.emptyCliTemplate')}
                    </code>
                  </span>
                </>
              )
            }
            icon={<IconTemplate size={30} />}
            action={
              canManage && !search ? (
                <div className="flex gap-8">
                  <Button
                    variant="primary"
                    icon={<IconCloud size={15} />}
                    onClick={() => setWizardOpen(true)}
                  >
                    {t('templates.createFromImage')}
                  </Button>
                  <Button
                    variant="secondary"
                    icon={<IconVm size={15} />}
                    onClick={() => setConvertOpen(true)}
                  >
                    {t('templates.convertFromVm')}
                  </Button>
                </div>
              ) : undefined
            }
          />
        </Card>
      ) : (
        <>
          {/* 容器系统模板（vztmpl 文件）：用来**新建**容器，不是拿来克隆的机器。
              两类在 PVE 里都叫「模板」，这里分开列并各自标名 —— 混成一个列表
              会让人以为点「克隆」就能用这些文件建出机器来。
              只在「容器模板」标签页出现（见 ctSystemShown）。 */}
          {visibleCt.length > 0 ? (
            <section className="mb-20">
              <div className="flex items-center gap-8 flex-wrap mb-10">
                <h3 className="card-title">{t('templates.ctSystemTitle')}</h3>
                <span className="fs-xs text-muted">
                  {t('templates.ctSystemHint')}
                </span>
              </div>
              {view === 'cards' ? (
                <div className="os-groups">
                  {groupedCtSystem.map((group) => {
                    const folded = ctGroups.collapsed.has(group.family.key);
                    return (
                      <section className="os-group" key={group.family.key}>
                        <OsGroupHead
                          family={group.family}
                          count={group.items.length}
                          folded={folded}
                          onToggle={() => ctGroups.toggle(group.family.key)}
                        />
                        {folded ? null : (
                          <div className="tpl-grid">
                            {group.items.map((tpl) => (
                              <CtSystemTemplateCard
                                key={`${tpl.connection_id}/${tpl.node}/${tpl.volid}`}
                                template={tpl}
                                family={group.family}
                                canCreate={canCreateCt}
                                onCreate={() => goCreateCt(tpl)}
                                featured={isCtFeatured(tpl)}
                                featuredBusy={featuredBusy}
                                onToggleFeatured={
                                  canManage
                                    ? () => toggleCtFeatured(tpl)
                                    : undefined
                                }
                                offline={Boolean(tpl.hidden)}
                                offlineBusy={visibilityBusy}
                                onToggleOffline={
                                  canManage
                                    ? () =>
                                        tpl.hidden
                                          ? toggleCtOffline(tpl, false)
                                          : setOfflineTarget({
                                              kind: 'ct',
                                              template: tpl,
                                            })
                                    : undefined
                                }
                              />
                            ))}
                          </div>
                        )}
                      </section>
                    );
                  })}
                </div>
              ) : (
                <Table<CtSystemTemplate>
                  columns={ctSystemColumns}
                  rows={ctListRows}
                  rowKey={(tpl) => `${tpl.connection_id}/${tpl.node}/${tpl.volid}`}
                  caption={t('templates.ctSystemCaption')}
                />
              )}
            </section>
          ) : null}

          {visibleVm.length > 0 ? (
            <section>
              {/* 只有「容器模板」页上两类同时在列时才要这个小标题：只有一类时
                  不加，免得凭空多一层。用 ctSystemShown 而不是 ctSystem ——
                  否则在虚拟机模板页上，这一页的虚拟机模板会被打上
                  「已转为模板的容器」的标题。 */}
              {visibleCt.length > 0 ? (
                <h3 className="card-title mb-10">
                  {t('templates.ctConvertedTitle')}
                </h3>
              ) : null}
              {view === 'cards' ? (
                <div className="os-groups">
                  {groupedTemplates.map((group) => {
                    const folded = vmGroups.collapsed.has(group.family.key);
                    return (
                      <section className="os-group" key={group.family.key}>
                        <OsGroupHead
                          family={group.family}
                          count={group.items.length}
                          folded={folded}
                          onToggle={() => vmGroups.toggle(group.family.key)}
                        />
                        {folded ? null : (
                          <div className="tpl-grid">
                            {group.items.map((tpl) => (
                              <TemplateCard
                                key={`${tpl.connection_id}/${tpl.node}/${tpl.vmid}`}
                                template={tpl}
                                family={group.family}
                                canClone={canClone}
                                canManage={canManage}
                                onClone={() => setCloneTarget(tpl)}
                                onDelete={() => setDeleteTarget(tpl)}
                                onOpen={() =>
                                  navigate(
                                    tpl.guest_type === 'lxc'
                                      ? `/lxc/${tpl.node}/${tpl.vmid}`
                                      : `/vms/${tpl.node}/${tpl.vmid}`,
                                  )
                                }
                                featured={
                                  activeTab === 'qemu' &&
                                  isTemplateFeatured(tpl)
                                }
                                featuredBusy={featuredBusy}
                                onToggleFeatured={
                                  activeTab === 'qemu' && canManage
                                    ? () => toggleFeatured(tpl)
                                    : undefined
                                }
                                offline={Boolean(tpl.hidden)}
                                offlineBusy={visibilityBusy}
                                onToggleOffline={
                                  canManage
                                    ? () =>
                                        tpl.hidden
                                          ? toggleVmOffline(tpl, false)
                                          : setOfflineTarget({
                                              kind: 'vm',
                                              template: tpl,
                                            })
                                    : undefined
                                }
                              />
                            ))}
                          </div>
                        )}
                      </section>
                    );
                  })}
                </div>
              ) : (
                <Table<TemplateItem>
                  columns={templateColumns}
                  rows={listRows}
                  rowKey={(tpl) => `${tpl.connection_id}/${tpl.node}/${tpl.vmid}`}
                  caption={t('templates.tableCaption', {
                    kind:
                      activeTab === 'lxc'
                        ? t('templates.kindCt')
                        : t('templates.kindVm'),
                  })}
                />
              )}
            </section>
          ) : null}
        </>
      )}

      {/* ---- 创建模板向导 ---- */}
      <TemplateCreateWizard
        open={wizardOpen}
        onClose={() => setWizardOpen(false)}
        onCreated={invalidate}
        candidates={nonTemplates}
        busy={busy}
        onConvert={convertToTemplate}
      />

      {/* ---- 从现有 VM 转换 ---- */}
      <Modal
        open={convertOpen}
        onClose={() => setConvertOpen(false)}
        title={t('templates.convertTitle')}
        description={t('templates.convertDesc')}
        size="sm"
        footer={
          <>
            <Button variant="secondary" onClick={() => setConvertOpen(false)}>
              {t('common.cancel')}
            </Button>
          </>
        }
      >
        <ConvertForm
          vms={nonTemplates}
          busy={busy}
          onSubmit={convertToTemplate}
        />
      </Modal>

      {/* ---- 克隆 ---- */}
      <CloneTemplateDialog
        template={cloneTarget}
        onClose={() => setCloneTarget(null)}
        onDone={() => {
          invalidate();
          setCloneTarget(null);
        }}
      />

      {/* ---- 用系统模板新建容器 ----
          入口在卡片 / 表格行上（goCreateCt），跳去 /lxc/new 并预选节点与模板；
          模板页本身不再挂创建向导。 */}

      {/* ---- 下线确认 ----
          下线不删模板、随时可撤回，但会让普通用户在列表与创建入口同时失去它。
          只做一次「看清影响」的确认：按钮用警示色而不是删除红，避免把可逆动作
          和不可逆的删除混为一谈。 */}
      <ConfirmDialog
        open={Boolean(offlineTarget)}
        onCancel={() => setOfflineTarget(null)}
        onConfirm={confirmOffline}
        title={t('templates.offlineConfirmTitle')}
        confirmVariant="warning"
        confirmText={t('templates.offlineConfirmOk')}
        message={
          <Notice tone="warning">
            {t('templates.offlineConfirmBody', {
              name: offlineTarget
                ? offlineTarget.template.name ||
                  ('vmid' in offlineTarget.template
                    ? String(offlineTarget.template.vmid)
                    : offlineTarget.template.volid)
                : '',
            })}
          </Notice>
        }
      />

      {/* ---- 删除 ---- */}
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onCancel={() => setDeleteTarget(null)}
        onConfirm={async () => {
          if (!deleteTarget) return;
          setBusy(true);
          try {
            /* 容器模板走容器接口：/vms 那套删不掉 lxc（端点不同） */
            await runner.run(
              deleteTarget.guest_type === 'lxc'
                ? lxcApi.delete(
                    deleteTarget.node,
                    deleteTarget.vmid,
                    true,
                    false,
                    deleteTarget.connection_id,
                  )
                : vmsApi.delete(
                    deleteTarget.node,
                    deleteTarget.vmid,
                    true,
                    deleteTarget.connection_id,
                  ),
              {
                title: t('templates.deleteTask', {
                  name: deleteTarget.name || deleteTarget.vmid,
                }),
                node: deleteTarget.node,
                invalidate: [['vms'], ['templates'], ['cluster'], ['storages']],
              },
            );
            setDeleteTarget(null);
            invalidate();
          } finally {
            setBusy(false);
          }
        }}
        title={t('templates.deleteTitle')}
        danger
        confirmText={t('common.delete')}
        loading={busy}
        requireText={deleteTarget?.name || String(deleteTarget?.vmid ?? '')}
        message={
          <>
            {t('templates.deleteBodyPre')}
            <strong>
              {deleteTarget?.name || `VM ${deleteTarget?.vmid}`}
            </strong>
            {t('templates.deleteBodyTail', { vmid: deleteTarget?.vmid })}
          </>
        }
      />
    </PageShell>
  );
}

/* ---------------------------------------------------------------------------
   模板卡片
   --------------------------------------------------------------------------- */

/**
 * 分类分组头：家族色点 + 名称 + 数量，右侧一条渐隐细线把标题与内容隔开。
 *
 * 卡片与列表两种视图共用同一个头 —— 折叠状态由调用方各自持有（虚拟机模板与
 * 容器系统模板互不联动，见 useCollapsedOs）。
 */
function OsGroupHead({
  family,
  count,
  folded,
  onToggle,
}: {
  family: OsFamily;
  count: number;
  folded: boolean;
  onToggle: () => void;
}) {
  const t = useT();
  const name = osFamilyLabel(family, t);
  return (
    <button
      type="button"
      className="os-group-head"
      data-os={family.key}
      onClick={onToggle}
      aria-expanded={!folded}
      aria-label={t('templates.groupToggleAria', { name, count })}
    >
      <IconChevronDown
        size={14}
        className={`os-chevron${folded ? ' is-folded' : ''}`}
        aria-hidden="true"
      />
      <OsLogo family={family} size="group" />
      <span className="os-group-name">{name}</span>
      <span className="os-group-count">{count}</span>
      <span className="os-group-rule" aria-hidden="true" />
    </button>
  );
}

/** 列表里的「系统」单元格：与卡片头像同一套家族色，扫读时两处颜色对得上 */
function OsTag({ family }: { family: OsFamily }) {
  const t = useT();
  return (
    <span className="os-tag" data-os={family.key}>
      <span className="os-tag-mark">
        <OsLogo family={family} size="table" />
      </span>
      <span className="os-tag-name">{osFamilyLabel(family, t)}</span>
    </span>
  );
}

/**
 * 一个容器**系统模板**（vztmpl 文件）。与 :func:`TemplateCard` 并列但不同源：
 * 那边是「被转成模板的机器」（有 VMID、能克隆），这边是存储里的一个文件，
 * 只能拿来**新建**容器。所以这里不摆 CPU / 内存 / 运行时长 —— 文件没有这些，
 * 摆上来只会是一排「—」。
 */
function CtSystemTemplateCard({
  template,
  family,
  canCreate,
  onCreate,
  featured = false,
  featuredBusy = false,
  onToggleFeatured,
  offline = false,
  offlineBusy = false,
  onToggleOffline,
}: {
  template: CtSystemTemplate;
  /** 分组时算好的家族：卡片头像、左侧色条都用它，不再自己判一遍 */
  family: OsFamily;
  canCreate: boolean;
  onCreate: () => void;
  /** 是否已勾选为容器快速部署默认镜像 */
  featured?: boolean;
  featuredBusy?: boolean;
  /** 不传 = 不显示星标（普通用户） */
  onToggleFeatured?: () => void;
  /** 是否已下线（管理员列表里才会出现） */
  offline?: boolean;
  offlineBusy?: boolean;
  /** 不传 = 不显示上下线开关 */
  onToggleOffline?: () => void;
}) {
  const t = useT();
  return (
    <article className="tpl-card" data-os={family.key}>
      <div className="tpl-card-head">
        <span className="tpl-os-mark">
          <OsLogo family={family} />
        </span>
        <div className="tpl-card-id">
          <span className="tpl-card-name" title={template.volid}>
            {template.name}
          </span>
          {/* 共享存储上的模板集群内任意节点都能用，写一个节点名会暗示「它属于
              那一台」（cephfs 上的模板因此看着像绑在 node02 上）。 */}
          <span
            className="tpl-card-meta"
            title={`${template.storage} · ${
              template.shared ? t('templates.ctShared') : template.node
            }${template.connection_name ? ` · ${template.connection_name}` : ''}`}
          >
            {template.storage} ·{' '}
            {template.shared ? t('templates.ctShared') : template.node}
            {template.connection_name ? ` · ${template.connection_name}` : ''}
          </span>
        </div>
        {offline ? (
          <Badge variant="warning" size="sm" title={t('templates.offlineHint')}>
            {t('templates.offlineBadge')}
          </Badge>
        ) : null}
        <Badge variant="neutral" size="sm">
          {t('templates.ctSystemBadge')}
        </Badge>
      </div>

      <div className="tpl-card-specs">
        <div className="tpl-spec">
          <span className="tpl-spec-label">{t('templates.colSize')}</span>
          <span className="tpl-spec-value">{formatBytes(template.size, 0)}</span>
        </div>
      </div>

      <div className="tpl-card-path" title={template.volid}>
        {template.volid}
      </div>

      {/* 单行动作区：主操作胶囊 + 图标动作（创建 / 下线），危险动作靠右。
          普通用户没有上下线开关时，创建保留文字按钮，不至于只剩一个图标。 */}
      <div className="tpl-card-foot">
        {onToggleFeatured ? (
          <FeaturedToggle
            on={featured}
            disabled={featuredBusy}
            onToggle={onToggleFeatured}
            emphasis
          />
        ) : null}
        {onToggleFeatured || onToggleOffline ? (
          <IconButton
            label={
              canCreate
                ? t('templates.ctCreate')
                : t('templates.ctCreateNeedsPermission')
            }
            onClick={onCreate}
            disabled={!canCreate}
          >
            <IconPlus size={15} />
          </IconButton>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            icon={<IconPlus size={14} />}
            disabled={!canCreate}
            title={canCreate ? undefined : t('templates.ctCreateNeedsPermission')}
            onClick={onCreate}
          >
            {t('templates.ctCreate')}
          </Button>
        )}
        {onToggleOffline ? (
          <div className="tpl-card-danger">
            {/* 未下线 = 中性灰片（常规动作），已下线 = 琥珀底实心片
                （异常状态要抢眼，和名称旁的「已下线」徽标同色） */}
            <IconButton
              label={
                offline
                  ? t('templates.onlineAction')
                  : t('templates.offlineAction')
              }
              variant={offline ? 'warning' : 'secondary'}
              disabled={offlineBusy}
              onClick={onToggleOffline}
            >
              {offline ? <IconEyeOff size={15} /> : <IconEye size={15} />}
            </IconButton>
          </div>
        ) : null}
      </div>
    </article>
  );
}

/**
 * 快速部署默认镜像开关：卡片与列表共用。
 *
 * 它是「状态 + 切换」，不是卡片的主按钮：做成一枚小胶囊，未加入时是灰色
 * 描边，加入后点亮为强调色（星标实心）。完整动作说明放在 title / aria-label，
 * 可见文字只留「快速部署」，不跟克隆、下线这些动作抢注意力。
 */
function FeaturedToggle({
  on,
  disabled,
  onToggle,
  emphasis = false,
}: {
  on: boolean;
  disabled?: boolean;
  onToggle: () => void;
  /** 卡片里作为主操作：实心强调色；列表里保持低调胶囊 */
  emphasis?: boolean;
}) {
  const t = useT();
  const label = on ? t('templates.featuredRemove') : t('templates.featuredAdd');
  return (
    <button
      type="button"
      className={`tpl-featured-toggle${emphasis ? ' is-emphasis' : ''}${
        on ? ' is-on' : ''
      }`}
      aria-pressed={on}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={onToggle}
    >
      {/* 卡片里不放星标：一行五个动作的宽度很紧（英文标签更长），
          20px 的图标省下来给「查看详情」等动作；状态仍由实心 / 浅底区分 */}
      {emphasis ? null : <IconStar size={12} filled={on} />}
      <span>{t('templates.colFeatured')}</span>
    </button>
  );
}

function TemplateCard({
  template,
  family,
  canClone,
  canManage,
  onClone,
  onDelete,
  onOpen,
  featured = false,
  featuredBusy = false,
  onToggleFeatured,
  offline = false,
  offlineBusy = false,
  onToggleOffline,
}: {
  template: TemplateItem;
  /** 分组时算好的家族：卡片头像、家族色条都用它 */
  family: OsFamily;
  canClone: boolean;
  canManage: boolean;
  onClone: () => void;
  onDelete: () => void;
  onOpen: () => void;
  /** 是否已勾选为快速部署默认镜像 */
  featured?: boolean;
  featuredBusy?: boolean;
  /** 不传 = 不显示星标（普通用户 / 容器模板） */
  onToggleFeatured?: () => void;
  /** 是否已下线（管理员列表里才会出现） */
  offline?: boolean;
  offlineBusy?: boolean;
  /** 不传 = 不显示上下线开关 */
  onToggleOffline?: () => void;
}) {
  const t = useT();
  const tags = parseTags(template.tags);
  /* 方形卡片里这行放不下时会省略，所以拼成一条完整的字符串同时喂给 title */
  const metaText = [
    `VMID ${template.vmid}`,
    template.node,
    template.connection_name ?? '',
    /* 模板机常常没有 ostype（PVE 只给 l26 / win11 这类代号），有才追加 */
    template.type ? ostypeLabel(template.type, t) : '',
  ]
    .filter(Boolean)
    .join(' · ');
  return (
    <article className="tpl-card" data-os={family.key}>
      <div className="tpl-card-head">
        <span className="tpl-os-mark">
          <OsLogo family={family} />
        </span>
        <div className="tpl-card-id">
          <span className="tpl-card-name" title={template.name}>
            {template.name || `VM ${template.vmid}`}
          </span>
          <span className="tpl-card-meta" title={metaText}>
            {metaText}
          </span>
        </div>
        {offline ? (
          <Badge variant="warning" size="sm" title={t('templates.offlineHint')}>
            {t('templates.offlineBadge')}
          </Badge>
        ) : null}
        {/* 类型由标签页区分，卡片上只标「模板」 */}
        <Badge variant="accent" size="sm">
          {t('templates.badge')}
        </Badge>
      </div>

      <div className="tpl-card-specs">
        <div className="tpl-spec">
          <span className="tpl-spec-label">CPU</span>
          <span className="tpl-spec-value">
            {t('templates.coresValue', { count: template.maxcpu ?? '—' })}
          </span>
        </div>
        <div className="tpl-spec">
          <span className="tpl-spec-label">{t('templates.colMem')}</span>
          <span className="tpl-spec-value">
            {formatBytes(template.maxmem, 0)}
          </span>
        </div>
        <div className="tpl-spec">
          <span className="tpl-spec-label">{t('templates.colDisk')}</span>
          <span className="tpl-spec-value">
            {vmTemplateDiskText(template)}
          </span>
        </div>
      </div>

      {tags.length > 0 ? <TagList tags={tags} max={4} /> : null}

      {/* 单行动作区：主操作「快速部署」是唯一的文字胶囊（实心强调色），
          其余四个动作收成图标按钮 —— 五个动作才能排进一行。
          图标都带 title / aria-label；危险动作（下线 / 删除）用颜色 + 靠右区分。
          普通用户只有克隆一个动作，此时保留文字按钮，免得只剩一个孤零零的图标。 */}
      <div className="tpl-card-foot">
        {onToggleFeatured ? (
          <FeaturedToggle
            on={featured}
            disabled={featuredBusy}
            onToggle={onToggleFeatured}
            emphasis
          />
        ) : null}
        {canManage || onToggleFeatured ? (
          <IconButton
            label={t('templates.clone')}
            onClick={onClone}
            disabled={!canClone}
          >
            <IconCopy size={15} />
          </IconButton>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            icon={<IconCopy size={14} />}
            onClick={onClone}
            disabled={!canClone}
          >
            {t('templates.clone')}
          </Button>
        )}
        {/* 模板详情是模板虚拟机自身页面，普通用户点开只会 404 */}
        {canManage ? (
          <IconButton label={t('templates.viewDetail')} onClick={onOpen}>
            <IconChevronRight size={16} />
          </IconButton>
        ) : null}
        {onToggleOffline || canManage ? (
          <div className="tpl-card-danger">
            {onToggleOffline ? (
              <IconButton
                label={
                  offline
                    ? t('templates.onlineAction')
                    : t('templates.offlineAction')
                }
                variant={offline ? 'warning' : 'secondary'}
                disabled={offlineBusy}
                onClick={onToggleOffline}
              >
                {offline ? <IconEyeOff size={15} /> : <IconEye size={15} />}
              </IconButton>
            ) : null}
            {canManage ? (
              <IconButton
                label={t('templates.deleteAria', { name: template.name })}
                variant="danger"
                onClick={onDelete}
              >
                <IconTrash size={15} />
              </IconButton>
            ) : null}
          </div>
        ) : null}
      </div>
    </article>
  );
}

/* ---------------------------------------------------------------------------
   从现有虚拟机 / 容器转换表单
   --------------------------------------------------------------------------- */

function ConvertForm({
  vms,
  busy,
  onSubmit,
}: {
  vms: VmSummary[];
  busy: boolean;
  onSubmit: (vm: VmSummary) => void | Promise<void>;
}) {
  const t = useT();
  const [selected, setSelected] = useState('');

  const options = [
    { label: t('templates.convertPick'), value: '' },
    ...vms.map((v) => ({
      label: `${v.name || `${v.type === 'lxc' ? 'CT' : 'VM'} ${v.vmid}`} · ${
        v.vmid
      } @ ${v.node} (${v.status})`,
      value: `${v.node}:${v.vmid}:${v.type ?? 'qemu'}`,
    })),
  ];

  const target = useMemo(() => {
    if (!selected) return undefined;
    const [node, idStr, type] = selected.split(':');
    const vmid = Number(idStr);
    return vms.find(
      (v) => v.node === node && v.vmid === vmid && (v.type ?? 'qemu') === type,
    );
  }, [selected, vms]);

  return (
    <div className="flex flex-col gap-16">
      <Select
        label={t('templates.convertTarget')}
        required
        value={selected}
        onChange={(e) => setSelected(e.target.value)}
        options={options}
        hint={
          vms.length === 0
            ? t('templates.convertNone')
            : t('templates.convertHint')
        }
      />

      <Notice tone="warning" title={t('templates.convertNoticeTitle')}>
        {t('templates.convertNoticeBody')}
      </Notice>

      <Button
        variant="danger"
        onClick={() => target && void onSubmit(target)}
        disabled={!target || busy}
        loading={busy}
        block
      >
        {t('templates.convertSubmit')}
      </Button>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   模板克隆对话框
   --------------------------------------------------------------------------- */

function CloneTemplateDialog({
  template,
  onClose,
  onDone,
}: {
  template: TemplateItem | null;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const runner = useTaskRunner();
  const { hasPermission } = useAuth();
  /* 这个对话框做的是「把机器转成模板」—— 属于模板管理 */
  const canManage = hasPermission('template.manage');

  const [name, setName] = useState('');
  /** 默认链接克隆：以模板磁盘为 backing file，秒级完成且几乎不占空间 */
  const [full, setFull] = useState(false);
  const [targetStorage, setTargetStorage] = useState('');
  const [targetNode, setTargetNode] = useState('');
  const [description, setDescription] = useState('');
  /** 内存气球的最低保留量（MB）。空 = 不下发（沿用模板的值） */
  const [balloon, setBalloon] = useState('');
  const [busy, setBusy] = useState(false);

  /* 容器模板与虚拟机模板的克隆参数不同：容器没有链接克隆，且占用 rootdir 存储 */
  const isLxc = template?.guest_type === 'lxc';

  const nodesQuery = useQuery({
    queryKey: ['nodes', template?.connection_id ?? ''],
    queryFn: () => nodesApi.list(template?.connection_id),
    enabled: Boolean(template),
    staleTime: 60_000,
  });

  /* 存储 / 节点都取自模板所在的那台 PVE，且只列**目标节点上**的存储池
     （见 useNodeStorages：它会带上该节点的连接，避免被页面级连接带偏） */
  const storagesQuery = useNodeStorages(
    targetNode || template?.node || '',
    template?.connection_id,
    Boolean(template),
  );

  /* 面板默认 DNS：本对话框不单独填 DNS，由后端套用默认值，这里只做告知 */
  const vmDefaultsQuery = useQuery({
    queryKey: ['config', 'vm-defaults'],
    queryFn: configApi.getVmDefaults,
    enabled: Boolean(template),
    staleTime: 60_000,
    retry: false,
  });

  useEffect(() => {
    if (template) {
      setName(`${template.name || `vm-${template.vmid}`}-clone`);
      setTargetNode('');
      setTargetStorage('');
      setDescription('');
      setBalloon('');
      setFull(false);
    }
  }, [template]);

  /* 按面板默认克隆方式预选（「设置 → 创建默认值 → 默认克隆方式」）。只在每次打开
     后第一次拿到默认值时填一次：用户勾过之后再回填，等于顶掉他的选择。
     容器模板没有这个勾选项（PVE 的 pct clone 只有全量），预填对它无影响。 */
  const fullPrefillRef = useRef(false);
  useEffect(() => {
    if (!template) {
      fullPrefillRef.current = false;
      return;
    }
    const defaults = vmDefaultsQuery.data;
    if (fullPrefillRef.current || !defaults) return;
    fullPrefillRef.current = true;
    setFull(Boolean(defaults.full_clone));
  }, [template, vmDefaultsQuery.data]);



  /* 虚拟机占 images 存储、容器占 rootdir 存储 —— 别把放不下的选项列给用户挑 */
  const storageContent = isLxc ? 'rootdir' : 'images';
  const storageOptions = [
    { label: t('templates.storageInherit'), value: '' },
    ...(storagesQuery.data ?? [])
      .filter(
        (s) =>
          s.active &&
          s.content.split(/[,;]/).some((c) => c.trim() === storageContent),
      )
      .map((s) => ({
        label: t('templates.storageAvail', {
          storage: s.storage,
          avail: formatBytes(s.avail),
        }),
        value: s.storage,
      })),
  ];

  const submit = async () => {
    if (!template || !canManage) return;
    setBusy(true);
    try {
      if (isLxc) {
        /* 容器模板走容器克隆接口：它会算容器额度、审计为 ct.clone。
           注意容器没有链接克隆（PVE 的 pct clone 只有全量），所以不传 full。 */
        await runner.run(
          lxcApi.clone(
            template.node,
            template.vmid,
            {
              hostname: name || `ct-${template.vmid}-clone`,
              target_storage: targetStorage || undefined,
              target_node: targetNode || undefined,
              description: description || undefined,
              confirm: true,
            },
            template.connection_id,
          ),
          {
            title: t('guestList.cloneTask', { name: name || template.name || template.vmid }),
            node: template.node,
            invalidate: [['vms'], ['lxc'], ['templates'], ['cluster'], ['storages']],
          },
        );
      } else {
        await runner.run(
          /* 走模板专用接口：模板属于共享资源、没有归属记录，用 /vms 的克隆接口
             会被归属校验拒绝 403；连接必须是模板所在的那台 PVE。 */
          templatesApi.clone(
            {
              source_node: template.node,
              source_vmid: template.vmid,
              /* 后端该字段必填，缺省时给一个与表单一致的兜底名 */
              name: name || `vm-${template.vmid}-clone`,
              full,
              storage: targetStorage || undefined,
              target_node: targetNode || undefined,
              /* 内存气球：覆盖模板自带的值（模板不带就是「整份内存不回收」） */
              balloon: balloon.trim() ? Number(balloon) : undefined,
              description: description || undefined,
              /* 与旧行为保持一致：克隆完不自动开机 */
              start: false,
            },
            template.connection_id,
          ),
          {
            title: t('guestList.cloneTask', { name: name || template.name || template.vmid }),
            node: template.node,
            invalidate: [['vms'], ['templates'], ['cluster'], ['storages']],
          },
        );
      }
      onDone();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={Boolean(template)}
      onClose={onClose}
      title={isLxc ? t('templates.cloneCtTitle') : t('templates.cloneVmTitle')}
      description={
        template
          ? t('templates.cloneFrom', {
              name: template.name || `${isLxc ? 'CT' : 'VM'} ${template.vmid}`,
              meta: `${template.connection_name ? `${template.connection_name} · ` : ''}${template.node}`,
            })
          : undefined
      }
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={submit}
            loading={busy}
          >
            {t('templates.cloneStart')}
          </Button>
        </>
      }
    >
      <div className="form-grid-2">
        <Input
          label={
            isLxc ? t('templates.cloneNewHostname') : t('templates.cloneNewName')
          }
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={
            isLxc
              ? t('templates.cloneHostnamePlaceholder')
              : t('templates.cloneNamePlaceholder')
          }
        />
        <Select
          label={t('templates.cloneTargetNode')}
          value={targetNode}
          onChange={(e) => setTargetNode(e.target.value)}
          options={[
            { label: t('templates.cloneSameNode'), value: '' },
            ...(nodesQuery.data ?? []).map((n) => ({
              label: n.node,
              value: n.node,
            })),
          ]}
        />
        {/* 内存气球：模板不带这个值时 PVE 按整份内存算，克隆体在宿主机上收不回内存 */}
        {isLxc ? null : (
          <Input
            label={t('templates.cloneBalloon')}
            type="number"
            min={0}
            step={256}
            value={balloon}
            onChange={(e) => setBalloon(e.target.value)}
            hint={t('templates.cloneBalloonHint')}
          />
        )}
        <Select
          label={t('templates.cloneTargetStorage')}
          value={targetStorage}
          onChange={(e) => setTargetStorage(e.target.value)}
          options={storageOptions}
          hint={t('templates.cloneStorageHint')}
        />
      </div>

      <div className="mt-16">
        {isLxc ? (
          <div className="field-message">{t('templates.cloneCtFullNotice')}</div>
        ) : (
          <>
            <Checkbox
              checked={full}
              onChange={(e) => setFull(e.target.checked)}
              label={t('templates.cloneFullCheck')}
            />
            <div className="field-message">
              {t('templates.cloneLinkedNotice')}
            </div>
          </>
        )}
      </div>

      <div className="mt-16">
        <Textarea
          label={t('common.description')}
          rows={2}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder={t('templates.cloneDescPlaceholder')}
        />
        <div className="field-message">
          {vmDefaultsQuery.data?.dns ? (
            <>
              {t('templates.cloneDnsDefault', {
                dns: vmDefaultsQuery.data.dns,
              })}
            </>
          ) : (
            <>{t('templates.cloneDnsNone')}</>
          )}
        </div>
      </div>

      {!isLxc && !full ? (
        <div className="mt-16">
          <Notice tone="warning" title={t('templates.cloneLinkedTitle')}>
            {t('templates.cloneLinkedBody')}
          </Notice>
        </div>
      ) : null}
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   创建模板向导（模式 A / 模式 B）
   --------------------------------------------------------------------------- */

type CreateMode = 'image' | 'convert';

function TemplateCreateWizard({
  open,
  onClose,
  onCreated,
  candidates,
  busy,
  onConvert,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => void;
  /** 「从现有 VM 转换」页签的候选：非模板的虚拟机与容器 */
  candidates: VmSummary[];
  busy: boolean;
  onConvert: (vm: VmSummary) => void | Promise<void>;
}) {
  const t = useT();
  const toast = useToast();
  const runner = useTaskRunner();
  const { hasPermission } = useAuth();
  /* 新建 / 导入模板属于模板管理 */
  const canManage = hasPermission('template.manage');
  /* 「从链接下载镜像」会往存储里写文件，要的是 storage.manage（另一把钥匙） */
  const canManageStorage = hasPermission('storage.manage');

  const [mode, setMode] = useState<CreateMode>('image');

  /* 关掉时回到默认页签。向导的主线是「从镜像生成」，转换另有页头那个入口；
     不复位的话，上次从「从现有 VM 转换」页签离开，下次打开就会停在那儿。 */
  useEffect(() => {
    if (!open) setMode('image');
  }, [open]);

  /* 模式 A 表单 */
  /* 先选目标 PVE 集群，再选节点：节点名只在一台 PVE 上有意义，跨连接混在一起的下拉
     会让用户在一台机器的节点名上建另一台机器的模板（hostname lookup 失败）。 */
  const [targetConn, setTargetConn] = useState('');
  const [node, setNode] = useState('');
  const [vmid, setVmid] = useState('');
  const [name, setName] = useState('');
  const [ostype, setOstype] = useState('l26');
  const [cpuType, setCpuType] = useState('host');
  const [cores, setCores] = useState(2);
  const [memory, setMemory] = useState(2048);
  /** 内存气球的最低保留量（MB）。空 = 不下发（PVE 默认按整份内存，不回收） */
  const [balloon, setBalloon] = useState('');
  const [diskStorage, setDiskStorage] = useState('');
  const [diskSize, setDiskSize] = useState(20);
  const [bridge, setBridge] = useState('vmbr0');
  const [ciUser, setCiUser] = useState('ubuntu');
  const [sshKey, setSshKey] = useState('');
  const [imageVolId, setImageVolId] = useState('');
  /** 从链接下载镜像：链接、落点存储（只列 import 内容的池）、下载中 */
  const [dlUrl, setDlUrl] = useState('');
  const [dlStorage, setDlStorage] = useState('');
  const [dlBusy, setDlBusy] = useState(false);
  /** 下载开始的时刻与已用秒数：拿不到百分比时，这是唯一诚实的「还在动」证据 */
  const [dlStarted, setDlStarted] = useState<number | null>(null);
  const [dlElapsed, setDlElapsed] = useState(0);
  const [ciEnabled, setCiEnabled] = useState(true);
  const [tags, setTags] = useState('template');
  const [submitting, setSubmitting] = useState(false);

  /* 可选的 PVE 集群（「目标 PVE 集群」下拉） */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  const connectionOptions = useMemo(
    () =>
      (connectionsQuery.data ?? []).map((c) => ({
        /* 标签只给连接名（未命名时退回主机名）：普通用户不需要知道地址 */
        label: `${c.name || c.host}${c.active ? t('vmCreate.connCurrentTag') : ''}`,
        value: c.id,
      })),
    [connectionsQuery.data, t],
  );

  /* 节点列表只取**当前连接**下的节点。取号与创建也一律带上 targetConn：
     不带就会落到「面板当前连接」（或后端兜底的那台），在别的集群的节点名上
     建机会直接 hostname lookup 失败，VMID 也可能与那台上的机器撞号
     （每台 PVE 的 VMID 空间各自独立）。 */
  const nodesQuery = useQuery({
    queryKey: ['nodes', targetConn],
    queryFn: () => nodesApi.list(targetConn),
    enabled: open && Boolean(targetConn),
    staleTime: 60_000,
  });

  const nextIdQuery = useQuery({
    queryKey: ['cluster', 'nextid', targetConn],
    queryFn: () => clusterApi.nextId(targetConn),
    enabled: open && Boolean(targetConn),
    retry: false,
    staleTime: 0,
  });

  /* 默认落在顶栏「集群作用域」选的那一套连接上；作用域是「全部集群」时回落到
     兜底连接，与创建虚拟机向导保持一致。 */
  useEffect(() => {
    if (!open) return;
    const list = connectionsQuery.data ?? [];
    if (!list.length) return;
    if (targetConn && list.some((c) => c.id === targetConn)) return;
    const target =
      list.find((c) => c.id === getGlobalScope()) ??
      list.find((c) => c.active) ??
      list[0];
    setTargetConn(target?.id ?? '');
  }, [open, targetConn, connectionsQuery.data]);

  /* 换连接 = 换一台独立的 PVE：节点、VMID 空间、存储、镜像都不通用，全部清空，
     由下面按新连接取回的数据重新填充。 */
  useEffect(() => {
    setNode('');
    setVmid('');
    setDiskStorage('');
    setImageVolId('');
    setDlStorage('');
  }, [targetConn]);

  /* 磁盘存储池：只列**所选节点上**的池子，并带上该节点所属连接 —— 这台主机上
     可能挂着别的 PVE 的节点，只按名字查会被页面级连接带到别处（见 useNodeStorages）。
     目标 PVE 集群由上面的下拉显式给出，不再按节点名反查。 */
  const storagesQuery = useNodeStorages(node, targetConn, open);

  /* 可作模板系统盘来源的镜像。
     这件事交给后端（/api/templates/images）：它要同时扫 import 与 iso 两种
     存储内容，还得知道每种内容里 PVE 认哪些扩展名 —— 前端自己扫容易漏，
     之前就漏掉了 import 目录，导致 .qcow2 永远选不到。 */
  const imagesQuery = useQuery({
    queryKey: ['templates', 'images', targetConn, node],
    queryFn: () => templatesApi.images(node, targetConn),
    enabled: open && Boolean(node),
    retry: false,
  });

  /* 选中的镜像扩展名不在 PVE 会解析的清单里（典型：Ubuntu 官方的 *.img，
     内容其实是 qcow2）。这种文件 PVE 会按裸盘整块复制，系统盘第一扇区就没有
     引导签名 —— 模板建得出来，开机永远停在 Boot failed: not a bootable disk。
     判断在后端算好了（import_risk），这里只负责把话说在点「创建」之前。 */
  const pickedImage = useMemo(
    () => (imagesQuery.data ?? []).find((img) => img.volid === imageVolId),
    [imagesQuery.data, imageVolId],
  );

  const bridgesQuery = useQuery({
    queryKey: ['nodes', targetConn, node, 'network'],
    queryFn: () => nodesApi.network(node, targetConn),
    enabled: open && Boolean(node),
    retry: false,
    staleTime: 60_000,
  });

  /* 初始化默认值 */
  useEffect(() => {
    if (!open) return;
    setMode('image');
    setSubmitting(false);
    setNode('');
    setVmid('');
    setName('');
    setDiskStorage('');
    setImageVolId('');
    setSshKey('');
    setDlUrl('');
    setDlStorage('');
    setDlBusy(false);
    setDlStarted(null);
    setDlElapsed(0);
  }, [open]);

  /* 下载计时：PVE 的 download-url 是 wget 在跑，进度只写在 wget 自己的 stderr 里，
     任务状态与任务日志都拿不到百分比（见 ProgressBar 的 indeterminate 注释）。
     所以这里只数已用时间，界面不编造完成度。 */
  useEffect(() => {
    if (!dlStarted) return undefined;
    const timer = window.setInterval(() => {
      setDlElapsed(Math.floor((Date.now() - dlStarted) / 1000));
    }, 1_000);
    return () => window.clearInterval(timer);
  }, [dlStarted]);

  useEffect(() => {
    if (!open) return;
    setVmid((v) => v || (nextIdQuery.data ? String(nextIdQuery.data.vmid) : ''));
    setNode((n) => {
      if (n) return n;
      const list = nodesQuery.data ?? [];
      const online = list.find((x) => x.status === 'online');
      return online?.node ?? list[0]?.node ?? '';
    });
  }, [open, nextIdQuery.data, nodesQuery.data]);

  const diskStorageOptions = useMemo(
    () => [
      { label: t('templates.wizStoragePlaceholder'), value: '' },
      ...(storagesQuery.data ?? [])
        .filter(
          (s) =>
            s.active && s.content.split(/[,;]/).some((c) => c.trim() === 'images'),
        )
        .map((s) => ({
          label: t('templates.storageAvail', {
            storage: s.storage,
            avail: formatBytes(s.avail),
          }),
          value: s.storage,
        })),
    ],
    [storagesQuery.data, t],
  );

  /* 下载镜像的落点：必须是**这个节点上**内容含 import 的存储。
     不放 iso 目录 —— 磁盘镜像放在那里时 PVE 不解析容器（Ubuntu 官方的 .img
     其实是 qcow2），会被按裸盘整块复制，建出来的模板开不了机。 */
  const importStorageOptions = useMemo(
    () => [
      { label: t('templates.wizStoragePlaceholder'), value: '' },
      ...(storagesQuery.data ?? [])
        .filter(
          (s) =>
            s.active && s.content.split(/[,;]/).some((c) => c.trim() === 'import'),
        )
        .map((s) => ({
          label: t('templates.storageAvail', {
            storage: s.storage,
            avail: formatBytes(s.avail),
          }),
          value: s.storage,
        })),
    ],
    [storagesQuery.data, t],
  );

  const bridgeOptions = useMemo(() => {
    const ifaces = bridgesQuery.data ?? [];
    const bridges = ifaces.filter(
      (i) => i.type === 'bridge' || i.type === 'OVSBridge',
    );
    const list = bridges.length > 0 ? bridges : ifaces;
    return [
      { label: t('templates.wizBridgePlaceholder'), value: '' },
      ...list.map((i) => ({ label: i.iface, value: i.iface })),
    ];
  }, [bridgesQuery.data, t]);

  const idNum = Number(vmid);
  const idError =
    vmid && (!Number.isInteger(idNum) || idNum < 100 || idNum > 999999999)
      ? t('templates.vmidRule')
      : undefined;

  const canSubmit =
    canManage &&
    Boolean(node) &&
    Boolean(name.trim()) &&
    !idError &&
    Boolean(vmid) &&
    Boolean(diskStorage) &&
    memory >= 512 &&
    cores >= 1 &&
    /* 内存气球：留空 = 不回收；填了就必须低于内存上限 */
    (!balloon.trim() || (Number(balloon) >= 128 && Number(balloon) < memory));

  /* ---- 从链接下载镜像 ----
     让 PVE 自己去拉（download-url），面板只等 UPID：几十 GB 的镜像走面板转发
     既占内存又容易在反向代理那层超时。下完直接把 volid 选进「镜像来源」，
     省掉「传完再回来找一遍」这一步。 */
  const downloadImage = async () => {
    const url = dlUrl.trim();
    if (!node || !dlStorage || !url || dlBusy) return;
    setDlBusy(true);
    setDlStarted(Date.now());
    setDlElapsed(0);
    /* runner 只回报任务，拿不到接口返回值 —— 用一个 holder 把响应带出来 */
    const holder: { res: StorageDownloadResult | null } = { res: null };
    try {
      const task = await runner.run(
        storagesApi
          /* 带上「目标 PVE 集群」选中的那套：下载任务由 PVE 发起，节点名在那台机器上
         才有效。不带就会落到「面板当前连接」，PVE 把别人的节点名当主机名
         去解析，回一句 hostname lookup 'node02' failed */
          .downloadUrl({ node, storage: dlStorage, url, content: 'import' }, targetConn)
          .then((res) => {
            holder.res = res;
            return res;
          }),
        {
          title: t('templates.dlTask', {
            name: url.split('/').pop() || url,
          }),
          node,
          /* 云镜像几百 MB 起，慢链路上十几分钟很正常 */
          timeout: 1_800_000,
          invalidate: [
            /* 新文件要立刻出现在「镜像来源」下拉里 */
            ['templates', 'images', targetConn, node],
            ['storages', targetConn || '', node],
          ],
        },
      );
      /* WARNINGS 也代表下载任务已完成（例如存储回执里有告警），不能拦下后续
         的 volid 回填 —— 那是「任务成功但带告警」而不是失败 */
      if (task && isTaskSuccess(task) && holder.res) {
        const done = holder.res;
        setImageVolId(done.volid);
        setDlUrl('');
        if (done.renamed_to) {
          toast.info(
            t('templates.dlRenamed'),
            t('templates.dlRenamedDetail', { name: done.renamed_to }),
          );
        }
      }
    } finally {
      setDlBusy(false);
      setDlStarted(null);
    }
  };

  /* ---- 提交（模式 A） ---- */
  const submitImage = async () => {
    if (!canSubmit) {
      toast.warning(
        t('templates.wizIncomplete'),
        t('templates.wizIncompleteHint'),
      );
      return;
    }
    setSubmitting(true);
    try {
      /* 创建请求同样带着「目标 PVE 集群」选中的那套：节点名只在那台 PVE 上有效，
         不带会落到面板当前连接，报 hostname lookup 失败 */
      const res = await vmsApi.create(
        {
          node,
          vmid: idNum,
          name: name.trim(),
          memory,
          cores,
          sockets: 1,
          /* 模板上的气球会被每个克隆继承 —— 想让克隆机能被宿主机回收内存就设它 */
          balloon: balloon.trim() ? Number(balloon) : undefined,
          cpu_type: cpuType,
          ostype,
          disks: [
            { storage: diskStorage, size: diskSize, interface: 'scsi0', format: 'qcow2' },
          ],
          networks: [
            { bridge, model: 'virtio', firewall: true },
          ],
          scsi_hw: 'virtio-scsi-single',
          bios: 'seabios',
          machine: 'pc',
          start_on_boot: false,
          tags: tags || undefined,
          description: t('templates.wizDesc'),
          source_image: imageVolId || undefined,
          target_storage: diskStorage,
          templateMode: true,
          cloudinit: ciEnabled
            ? {
                enabled: true,
                user: ciUser || undefined,
                ssh_keys: sshKey || undefined,
                ip_configs: [{ ip: 'dhcp', gateway: '' }],
              }
            : undefined,
        },
        targetConn || undefined,
      );

      toast.success(
        t('templates.wizSubmitted'),
        t('templates.wizSubmittedDesc', { vmid: res.vmid ?? vmid }),
      );
      /* 后端在「任务成功但结果注定不可用」时回一条警告（目前只有镜像格式
         与扩展名对不上这一种）。此时模板已经建出来了，再不让用户看到，
         就只能等开机停在 not a bootable disk 时回来猜。 */
      if (res.warnings?.length) {
        toast.warning(t('templates.wizImageRisk'), res.warnings[0]);
      }
      onCreated();
      onClose();
    } catch (err) {
      toast.error(t('templates.wizFailed'), errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('templates.createTitle')}
      description={t('templates.createDesc')}
      size="lg"
      footer={
        mode === 'image' ? (
          <>
            <Button variant="secondary" onClick={onClose} disabled={submitting}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="primary"
              onClick={submitImage}
              loading={submitting}
              disabled={!canSubmit}
            >
              {t('templates.create')}
            </Button>
          </>
        ) : (
          <Button variant="secondary" onClick={onClose}>
            {t('templates.close')}
          </Button>
        )
      }
    >
      {/* 模式切换 */}
      <div className="mb-24">
        <SegmentedControl<CreateMode>
          value={mode}
          onChange={setMode}
          ariaLabel={t('templates.modeAria')}
          options={[
            {
              label: (
                <span className="flex items-center gap-6">
                  <IconCloud size={14} />
                  {t('templates.modeFromImage')}
                </span>
              ),
              value: 'image',
            },
            {
              label: (
                <span className="flex items-center gap-6">
                  <IconVm size={14} />
                  {t('templates.modeFromVm')}
                </span>
              ),
              value: 'convert',
            },
          ]}
        />
      </div>

      {mode === 'image' ? (
        <div className="wizard-section">
          <Notice tone="info" title={t('templates.pipelineTitle')}>
            {t('templates.pipelineBody')}
          </Notice>

          <div className="form-grid">
            {/* 先选目标 PVE 集群，再选节点：节点列表按它收窄，取号与创建也都落在这一套
                连接上 —— 否则会在别的集群的同名节点上建模板。 */}
            <Select
              label={t('templates.fieldConnection')}
              required
              value={targetConn}
              onChange={(e) => setTargetConn(e.target.value)}
              options={
                connectionOptions.length
                  ? connectionOptions
                  : [{ label: t('templates.fieldConnectionEmpty'), value: '' }]
              }
              hint={
                nodesQuery.isError
                  ? errorMessage(nodesQuery.error)
                  : t('templates.fieldConnectionHint')
              }
            />
            <Select
              label={t('common.node')}
              required
              value={node}
              onChange={(e) => setNode(e.target.value)}
              options={[
                { label: t('templates.nodePlaceholder'), value: '' },
                ...(nodesQuery.data ?? []).map((n) => ({
                  label: `${n.node}${
                    n.status !== 'online' ? t('templates.nodeOffline') : ''
                  }`,
                  value: n.node,
                })),
              ]}
              hint={!targetConn ? t('templates.fieldNodePickConn') : undefined}
            />
            <Input
              label={t('common.name')}
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={t('templates.fieldNamePlaceholder')}
            />
            <Input
              label="VMID"
              required
              value={vmid}
              onChange={(e) => setVmid(e.target.value.replace(/\D/g, ''))}
              error={idError}
              hint={
                nextIdQuery.data
                  ? t('templates.cloneSuggested', { vmid: nextIdQuery.data.vmid })
                  : undefined
              }
            />
            <Input
              label={t('templates.colTags')}
              value={tags}
              onChange={(e) => setTags(e.target.value)}
              placeholder="template;os:ubuntu"
            />
          </div>

          <div className="wizard-section-title">{t('templates.secSourceImage')}</div>
          <Select
            label={t('templates.fieldImage')}
            value={imageVolId}
            onChange={(e) => setImageVolId(e.target.value)}
            options={[
              { label: t('templates.fieldImageNone'), value: '' },
              ...(imagesQuery.data ?? []).map((img) => ({
                label: `${img.volid}（${formatBytes(img.size)}, ${img.storage}）`,
                value: img.volid,
              })),
              /* 刚下载完、镜像列表还没刷新回来时，先把选中的那一卷补进选项 ——
                 受控 Select 的 value 不在 options 里会显示成空白，看起来像
                 「下载了却没被自动选上」。列表刷新后这条自动消失。 */
              ...(imageVolId &&
              !(imagesQuery.data ?? []).some((img) => img.volid === imageVolId)
                ? [{ label: imageVolId, value: imageVolId }]
                : []),
            ]}
            hint={
              pickedImage?.import_risk
                ? t('templates.fieldImageRisk')
                : !node
                  ? t('templates.fieldImagePickNode')
                  : imagesQuery.isLoading
                    ? t('templates.fieldImageScanning')
                    : (imagesQuery.data ?? []).length === 0
                      ? t('templates.fieldImageNoneFound')
                      : t('templates.fieldImageHint')
            }
          />

          {/* 直接从这个节点的存储里「拉」一个镜像：PVE 下载，面板只等任务。
              下完自动选进上面的「镜像来源」，不用再回列表里翻。
              下载接口要 storage.manage（等价于「往这台存储写文件」），没这权限
              就别把按钮摆出来 —— 点了也是 403。 */}
          {canManageStorage ? (
            <>
              <div className="form-grid mt-12">
                <Input
                  label={t('templates.fieldDlUrl')}
                  value={dlUrl}
                  onChange={(e) => setDlUrl(e.target.value)}
                  placeholder="https://cloud-images.ubuntu.com/minimal/releases/noble/release/ubuntu-24.04-minimal-cloudimg-amd64.img"
                  hint={t('templates.fieldDlUrlHint')}
                />
                <Select
                  label={t('templates.fieldDlStorage')}
                  value={dlStorage}
                  onChange={(e) => setDlStorage(e.target.value)}
                  options={importStorageOptions}
                  hint={
                    importStorageOptions.length <= 1
                      ? t('templates.dlNoImportStorage')
                      : t('templates.fieldDlStorageHint')
                  }
                />
              </div>
              <div className="flex gap-8 mt-8">
                <Button
                  variant="secondary"
                  icon={<IconDownload size={15} />}
                  loading={dlBusy}
                  disabled={!node || !dlStorage || !dlUrl.trim() || dlBusy}
                  onClick={() => void downloadImage()}
                >
                  {t('templates.dlStart')}
                </Button>
              </div>

              {/* 进度条：PVE 的 download-url 不回报百分比，所以画的是不确定态
                  + 已用时间。别改成按时间猜的百分比 —— 200M 和 3G 的镜像速度
                  完全两回事，猜出来的数字只会在「卡住了」和「快完了」之间说谎。 */}
              {dlBusy ? (
                <div className="mt-8">
                  <ProgressBar
                    value={0}
                    indeterminate
                    height={6}
                    label={t('templates.dlRunning', {
                      time: formatUptime(dlElapsed),
                    })}
                  />
                  <div
                    className="text-muted mt-8"
                    style={{ fontSize: 'var(--font-size-sm)' }}
                  >
                    {t('templates.dlNoPercent')}
                  </div>
                </div>
              ) : null}
            </>
          ) : null}

          <div className="wizard-section-title">{t('templates.secSpecs')}</div>
          <div className="form-grid">
            <Select
              label={t('templates.fieldOstype')}
              value={ostype}
              onChange={(e) => setOstype(e.target.value)}
              options={ostypeOptions(t).map((o) => ({
                label: o.label,
                value: o.value,
              }))}
            />
            <Select
              label={t('vmDetail.hwCpuType')}
              value={cpuType}
              onChange={(e) => setCpuType(e.target.value)}
              options={cpuTypeOptions(t).map((o) => ({
                label: o.label,
                value: o.value,
              }))}
            />
            <Input
              label={t('vmDetail.cfgCores')}
              type="number"
              min={1}
              max={128}
              value={cores}
              onChange={(e) => setCores(Number(e.target.value) || 0)}
            />
            <Input
              label={t('vmDetail.cfgMemory')}
              type="number"
              min={512}
              step={512}
              value={memory}
              onChange={(e) => setMemory(Number(e.target.value) || 0)}
              hint={t('vmCreate.approxSize', {
                size: formatBytes(memory * 1024 ** 2),
              })}
            />
            {/* 模板的气球值会被每个克隆继承；不设则等于「整份内存不回收」 */}
            <Input
              label={t('templates.fieldBalloon')}
              type="number"
              min={0}
              step={256}
              value={balloon}
              onChange={(e) => setBalloon(e.target.value)}
              error={
                balloon.trim() && Number(balloon) >= memory
                  ? t('templates.balloonTooLarge')
                  : undefined
              }
              hint={t('templates.fieldBalloonHint')}
            />
            <Select
              label={t('templates.fieldDiskStorage')}
              required
              value={diskStorage}
              onChange={(e) => setDiskStorage(e.target.value)}
              options={diskStorageOptions}
            />
            <Input
              label={t('templates.fieldDiskSize')}
              type="number"
              min={1}
              value={diskSize}
              onChange={(e) => setDiskSize(Number(e.target.value) || 0)}
            />
            <Select
              label={t('templates.fieldBridge')}
              required
              value={bridge}
              onChange={(e) => setBridge(e.target.value)}
              options={bridgeOptions.length > 1 ? bridgeOptions : [{ label: 'vmbr0', value: 'vmbr0' }, ...bridgeOptions.filter((o) => o.value !== 'vmbr0')]}
              hint={
                bridgesQuery.isError
                  ? t('templates.bridgeLoadFailed')
                  : undefined
              }
            />
          </div>

          <div className="wizard-section-title">{t('templates.secCiDefaults')}</div>
          <Switch
            checked={ciEnabled}
            onChange={setCiEnabled}
            label={t('templates.fieldCiEnable')}
            hint={t('templates.fieldCiEnableHint')}
          />
          {ciEnabled ? (
            <div className="form-grid-2">
              <Input
                label={t('vmCreate.ciUser')}
                value={ciUser}
                onChange={(e) => setCiUser(e.target.value)}
                placeholder="ubuntu"
              />
              <Input
                label={t('templates.fieldNetwork')}
                value="dhcp"
                disabled
                hint={t('templates.fieldNetworkHint')}
              />
            </div>
          ) : null}
          {ciEnabled ? (
            <Textarea
              label={t('vmCreate.ciSshKeys')}
              mono
              rows={3}
              value={sshKey}
              onChange={(e) => setSshKey(e.target.value)}
              placeholder="ssh-ed25519 AAAA... user@host"
              hint={t('templates.fieldSshKeysHint')}
            />
          ) : null}
        </div>
      ) : (
        <div className="wizard-section">
          {/* 转换就是「选一台机器 → 关机 → 转模板」，没有别的参数，所以直接
              复用同一个表单 —— 它自带「会先强制关机、转完无法再启动」的警告。
              这里以前传的是空数组加一个不做事的 onSubmit，用户能看到的只有
              一个选不出东西的下拉。 */}
          <ConvertForm vms={candidates} busy={busy} onSubmit={onConvert} />
        </div>
      )}
    </Modal>
  );
}

/**
 * 分类折叠状态：Set 里存的是**被折叠起来**的系统。
 *
 * 用「折叠集合」而不是「展开集合」：默认全展开是更常见的第一步（分类刚出来时
 * 用户想先看到全貌），存折叠项意味着默认值就是一个空 Set，不必预先塞进所有 key。
 */
function useCollapsedOs() {
  const [collapsed, setCollapsed] = useState<Set<OsFamilyKey>>(new Set());
  const toggle = (key: OsFamilyKey) =>
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  return { collapsed, toggle };
}
