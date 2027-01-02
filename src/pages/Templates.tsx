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
import { guestsApi } from '../api/guests';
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
  Textarea,
} from '../components/ui/Input';
import { Modal } from '../components/ui/Modal';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { CardSkeleton, Spinner } from '../components/ui/Spinner';
import { ProgressBar } from '../components/ui/ProgressBar';
import { EmptyState, Notice } from '../components/ui/EmptyState';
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
  IconCheck,
  IconClose,
  IconClock,
  IconAlert,
  IconSparkle,
  IconEdit,
  IconStop,
  IconUpload,
  IconChevronLeft,
  IconGlobe,
  IconTasks,
  IconStorage,
  IconSearch,
  IconLink,
  IconInfo,
} from '../components/Icons';
import { OsLogo } from '../components/OsLogo';
import { CloudGuideModal } from '../components/CloudGuideModal';
import {
  CLOUD_IMAGES,
  guessCiUser,
  pickSource,
  readChannelPref,
  type CloudChannelPref,
  type CloudImageEntry,
  type CloudImageSource,
} from '../utils/cloudImages';
import '../styles/cloud-images.css';
import '../styles/template-build.css';
import { formatBytes, formatDateTime, formatUptime, parseTags } from '../utils/format';
import {
  featuredTemplateIdentity,
  vmTemplateDiskText,
} from '../utils/templatePick';
import { isCreatePath, resumePath } from '../utils/createDraft';
import { classifyTaskExit, ostypeLabel } from '../utils/status';
import { isValidGuestName, suggestGuestName } from '../utils/guestName';
import {
  groupTagged,
  osFamilyLabel,
  tagFamilies,
  templateFamily,
  type FamilyTagged,
  type OsFamily,
  type OsFamilyKey,
} from '../utils/osFamily';
import { useT, type MessageKey, type TFunc } from '../i18n';
import { ostypeOptions, cpuTypeOptions } from '../utils/status';
import { TaskWaitError, useTaskRunner, waitForTask } from '../hooks/useTaskRunner';
import { useRefreshInterval } from '../hooks/useRefreshInterval';
import { useToast } from '../hooks/useToast';
import { useAuth } from '../hooks/useAuth';
import { useNodeStorages } from '../hooks/useNodeStorages';
import type {
  AplInfoItem,
  CtCatalogItem,
  CtSystemTemplate,
  FeaturedTemplate,
  TemplateBuildJob,
  TemplateBuildPlanStep,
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

/** 容器模板（vztmpl）允许的扩展名；与后端 _VZTMPL_SUFFIX 保持一致 */
const VZTMPL_ACCEPT = '.tar.gz,.tar.xz,.tar.zst,.tar.bz2,.tgz';
const VZTMPL_NAME_RE = /\.(tar\.gz|tar\.xz|tar\.zst|tar\.bz2|tgz)$/i;

/** PVE 的 normalize_content_filename 会把 + 换成 _，前端先做同样的归一化 */
function normalizeVztmplName(name: string): string {
  return name.trim().replace(/\+/g, '_');
}

/** 从下载链接推断文件名（取路径最后一段并解码） */
function inferUrlFilename(raw: string): string {
  try {
    const pathname = new URL(raw).pathname;
    return decodeURIComponent(pathname.split('/').pop() || '');
  } catch {
    return '';
  }
}

/** 按校验值长度猜算法（用户没显式选时用） */
function inferChecksumAlgorithm(checksum: string): string {
  const len = checksum.trim().length;
  if (len === 32) return 'md5';
  if (len === 40) return 'sha1';
  if (len === 56) return 'sha224';
  if (len === 64) return 'sha256';
  if (len === 96) return 'sha384';
  if (len === 128) return 'sha512';
  return '';
}

/** 读文件头判断是不是 tar 压缩包（gzip / xz / zstd / bzip2） */
async function hasArchiveMagic(file: File): Promise<boolean> {
  try {
    const buf = new Uint8Array(await file.slice(0, 8).arrayBuffer());
    if (buf.length >= 2 && buf[0] === 0x1f && buf[1] === 0x8b) return true;
    if (
      buf.length >= 6 &&
      buf[0] === 0xfd &&
      buf[1] === 0x37 &&
      buf[2] === 0x7a &&
      buf[3] === 0x58 &&
      buf[4] === 0x5a &&
      buf[5] === 0x00
    )
      return true;
    if (
      buf.length >= 4 &&
      buf[0] === 0x28 &&
      buf[1] === 0xb5 &&
      buf[2] === 0x2f &&
      buf[3] === 0xfd
    )
      return true;
    if (buf.length >= 3 && buf[0] === 0x42 && buf[1] === 0x5a && buf[2] === 0x68)
      return true;
    return false;
  } catch {
    return false;
  }
}

/** 导入成功后的结果：用来高亮新模板、带着它回创建页 / 立即新建容器 */
interface CtImportResult {
  name: string;
  volid: string;
  node: string;
  storage: string;
  connection_id: string;
  osName?: string;
}

/** 导入来源的展示元数据：卡片式来源选择器用（图标 / 标题 / 一句说明） */
const CT_IMPORT_SOURCES: Array<{
  value: 'distro' | 'catalog' | 'url' | 'upload';
  icon: typeof IconGlobe;
}> = [
  { value: 'distro', icon: IconGlobe },
  { value: 'catalog', icon: IconTemplate },
  { value: 'url', icon: IconLink },
  { value: 'upload', icon: IconUpload },
];

/** 各系统官方模板目录里 os 字段（Ubuntu / Almalinux / Rockylinux …）→ 模板家族 */
function distroCatalogFamily(osName: string): OsFamily | null {
  return templateFamily({ name: osName });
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
  /* 从最佳实践卡片「填入下载」会打开向导的下载区，需要往存储写文件（storage.manage） */
  const canManageStorage = hasPermission('storage.manage');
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
  /* 最佳实践与官方镜像地址弹窗：内容较多，不再常驻页面占用纵向空间 */
  const [guideOpen, setGuideOpen] = useState(false);
  const [wizardOpen, setWizardOpen] = useState(false);
  /* 从最佳实践卡片「填入下载」带进向导的镜像；open 时消费一次即清空，
     避免关掉重开后还带着上一次的选择。 */
  const [wizardPreset, setWizardPreset] = useState<{
    entry: CloudImageEntry;
    source: CloudImageSource;
  } | null>(null);
  const openWizardWithPreset = (
    entry: CloudImageEntry,
    source: CloudImageSource,
  ) => {
    setWizardPreset({ entry, source });
    setWizardOpen(true);
  };
  /* 稳定引用：向导的 preset effect 依赖它，内联箭头函数会让 effect 每次重跑 */
  const consumeWizardPreset = useCallback(() => setWizardPreset(null), []);
  /* 自动制作模板作业：进度面板直接常驻在模板页顶部，不依赖弹窗或任务队列 */
  const [buildJobId, setBuildJobId] = useState('');
  const [buildJob, setBuildJob] = useState<TemplateBuildJob | null>(null);
  const [buildDismissed, setBuildDismissed] = useState<Set<string>>(() => new Set());
  /* 已经做过「作业收尾 → 刷新模板列表」的作业 id：轮询会在多个 effect 里
     反复拿到同一个终态对象，不记一下的话每次重渲染都会再触发一轮刷新。 */
  const buildSettledRef = useRef<Set<string>>(new Set());
  /* 制作记录（含已完成 / 失败 / 已停止的历史作业）：统一收进一个「制作记录」弹窗 */
  const [buildHistoryOpen, setBuildHistoryOpen] = useState(false);
  const [buildStopBusy, setBuildStopBusy] = useState(false);
  const [buildStopTarget, setBuildStopTarget] = useState<TemplateBuildJob | null>(null);
  const [cloneTarget, setCloneTarget] = useState<TemplateItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TemplateItem | null>(null);
  /* 卡片上就地改名：模板名就是 guest 的 name（虚拟机）/ hostname（容器）。
     只提交这一个字段，走 /vms 或 /lxc 的 config 接口。 */
  const [renameTarget, setRenameTarget] = useState<TemplateItem | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [renameBusy, setRenameBusy] = useState(false);
  /* 待确认下线的模板。下线会让普通用户在列表和创建入口都看不到它，属于
     「影响面看得见、但可随时撤回」的动作：弹一次确认，别让它和「查看详情」
     这种纯跳转混在一起被误点。 */
  const [offlineTarget, setOfflineTarget] = useState<
    | { kind: 'vm'; template: TemplateItem }
    | { kind: 'ct'; template: CtSystemTemplate }
    | null
  >(null);
  /* 容器模板导入弹窗（vztmpl 文件） */
  const [ctImportOpen, setCtImportOpen] = useState(false);
  /* 刚导入成功的容器模板：卡片/列表里高亮一下，方便确认它确实进来了 */
  const [recentCtKey, setRecentCtKey] = useState('');
  const [ctDeleteTarget, setCtDeleteTarget] = useState<CtSystemTemplate | null>(
    null,
  );
  const [ctDeleteBusy, setCtDeleteBusy] = useState(false);
  const ctKeyOf = (tpl: CtSystemTemplate) =>
    `${tpl.connection_id ?? ''}/${tpl.node}/${tpl.volid}`;
  useEffect(() => {
    if (!recentCtKey) return;
    const timer = window.setTimeout(() => setRecentCtKey(''), 12_000);
    return () => window.clearTimeout(timer);
  }, [recentCtKey]);
  const fromCreateTarget = useMemo(() => {
    if (!fromCreate) return { node: '', connection: '' };
    const q = fromCreate.split('?')[1] ?? '';
    const p = new URLSearchParams(q);
    return {
      node: p.get('node') ?? '',
      connection: p.get('connection') ?? '',
    };
  }, [fromCreate]);
  const returnToCreateWith = (result: CtImportResult) => {
    if (!fromCreate) return;
    void queryClient.invalidateQueries({ queryKey: ['templates'] });
    void queryClient.invalidateQueries({ queryKey: ['lxc', 'templates'] });
    void queryClient.invalidateQueries({ queryKey: ['lxc-templates'] });
    navigate(
      resumePath(fromCreate, {
        template: result.volid,
        node: result.node,
        connection: result.connection_id,
      }),
    );
  };
  const confirmDeleteCt = async () => {
    const tpl = ctDeleteTarget;
    if (!tpl) return;
    setCtDeleteBusy(true);
    try {
      await storagesApi.deleteContent(
        { node: tpl.node, storage: tpl.storage, volid: tpl.volid },
        tpl.connection_id,
      );
      toast.success(t('templates.ctDeleteDone'), tpl.name);
      if (recentCtKey === ctKeyOf(tpl)) setRecentCtKey('');
      setCtDeleteTarget(null);
      void refreshCtTemplates();
    } catch (err) {
      toast.error(t('common.opFailed'), errorMessage(err));
    } finally {
      setCtDeleteBusy(false);
    }
  };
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

  /* 各系统官方模板目录（Linux Containers 镜像索引，约 1.2MB）：以前只在打开
     导入弹窗时才发起请求，每次都要现场等上游索引下载。这里进模板页（且账号
     能打开容器模板导入、导航未关闭容器入口）就提前预取进 react-query 缓存，
     弹窗打开时通常直接有数据；后端也会在启动时预热并把索引落盘。 */
  const ctCatalogReady = canManageStorage && !ctNavOff;
  useEffect(() => {
    if (!pveReady || !ctCatalogReady) return;
    void queryClient.prefetchQuery({
      queryKey: ['storages', 'ct-catalog'],
      queryFn: () => storagesApi.ctCatalog(),
      staleTime: 10 * 60_000,
    });
  }, [pveReady, ctCatalogReady, queryClient]);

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

  /* ---- 导入 / 删除容器模板后的立即刷新 ----
     后端 /templates/vztmpl 有 60 秒缓存（外层 + 逐存储两层），下载任务提交时
     作废过一次，但任务期间的一次普通轮询会把旧列表重新写回缓存。这里显式带
     fresh=1 重新扫描并把结果直接写回查询缓存。

     「立即」还有一层：fresh 扫描要逐个节点 / 存储问 PVE，节点多时可能要几秒，
     而 PVE 列出刚下载完的文件也可能有极短的延迟。所以导入成功时先用结果做
     **乐观插入**（卡片立刻出现），再带 ``ensure`` 轮询几次 fresh 扫描，直到
     新模板确实出现在存储清单里（或缺席时兜底保留那一条）。 */
  const refreshCtTemplates = useCallback(
    async (ensure?: CtImportResult) => {
      const key = ['templates', 'vztmpl', canManage ? 'withHidden' : 'visible'];
      let fresh: CtSystemTemplate[] | null = null;
      try {
        for (let attempt = 0; attempt < 4; attempt += 1) {
          fresh = await templatesApi.vztmpl({
            includeHidden: canManage,
            fresh: true,
          });
          if (!ensure) break;
          const hit = fresh.some(
            (item) =>
              item.volid === ensure.volid &&
              item.node === ensure.node &&
              (item.connection_id ?? '') === (ensure.connection_id ?? ''),
          );
          if (hit) break;
          await new Promise((resolve) => window.setTimeout(resolve, 1200));
        }
      } catch {
        fresh = null;
      }
      if (fresh) {
        let next = fresh;
        if (ensure) {
          const hit = fresh.some(
            (item) =>
              item.volid === ensure.volid &&
              item.node === ensure.node &&
              (item.connection_id ?? '') === (ensure.connection_id ?? ''),
          );
          if (!hit) {
            /* 存储清单还没列出它（或扫描某个节点慢）：保留乐观插入的那条 */
            const fallback: CtSystemTemplate = {
              node: ensure.node,
              storage: ensure.storage,
              volid: ensure.volid,
              name: ensure.name,
              shared: false,
              connection_id: ensure.connection_id,
              hidden: false,
            };
            next = [fallback, ...fresh];
          }
        }
        queryClient.setQueryData<CtSystemTemplate[]>(key, (prev) => {
          if (!ensure || !prev) return next;
          /* 与当前缓存做并集：只补上「新导入的那一条」，不复活已删除的旧项 */
          const ids = new Set(next.map((i) => `${i.connection_id}/${i.node}/${i.volid}`));
          const extra = prev.filter(
            (i) => i.volid === ensure.volid && !ids.has(`${i.connection_id}/${i.node}/${i.volid}`),
          );
          return extra.length ? [...extra, ...next] : next;
        });
      } else if (ensure) {
        /* 扫描失败也把新模板先放进列表，用户能立刻看到 */
        queryClient.setQueryData<CtSystemTemplate[]>(key, (prev) => {
          const list = prev ?? [];
          if (
            list.some(
              (item) =>
                item.volid === ensure.volid &&
                item.node === ensure.node &&
                (item.connection_id ?? '') === (ensure.connection_id ?? ''),
            )
          ) {
            return list;
          }
          return [
            {
              node: ensure.node,
              storage: ensure.storage,
              volid: ensure.volid,
              name: ensure.name,
              shared: false,
              connection_id: ensure.connection_id,
              hidden: false,
            },
            ...list,
          ];
        });
      }
      /* 不再立刻 invalidate ['templates','vztmpl']：那会马上发一次不带 fresh 的
         普通查询，若后端缓存还没更新就会把刚才写好的结果盖回旧列表 ——
         这正是「导入后要等很久才显示」的最后一环。fresh 结果已经 setQueryData，
         下一次定时轮询自然会以它为准。 */
      void queryClient.invalidateQueries({ queryKey: ['lxc-templates'] });
      /* 只作废「模板机」列表（['templates','all']），不能写 ['templates'] ——
         前缀匹配会连带作废 vztmpl 并立刻发普通查询，又把旧列表盖回来 */
      void queryClient.invalidateQueries({ queryKey: ['templates', 'all'] });
      void queryClient.invalidateQueries({ queryKey: ['lxc'] });
      void queryClient.invalidateQueries({ queryKey: ['cluster'] });
      void queryClient.invalidateQueries({ queryKey: ['vms'] });
    },
    [canManage, queryClient],
  );

  /* 自动制作模板作业列表：用来提示进度与完成/失败，也用于在页头重新打开进度 */
  const buildJobsQuery = useQuery({
    queryKey: ['templates', 'auto-build-jobs'],
    queryFn: () => templatesApi.autoBuildJobs(),
    enabled: pveReady && canManage,
    refetchInterval: (q) => {
      const jobs = q.state.data?.jobs ?? [];
      return jobs.some((j) => j.status === 'running') ? 3000 : false;
    },
    refetchIntervalInBackground: false,
    retry: false,
  });

  const buildJobs = buildJobsQuery.data?.jobs ?? [];
  const buildRunningCount = useMemo(
    () => buildJobs.filter((j) => j.status === 'running').length,
    [buildJobs],
  );

  /* ---- 自动制作作业成功后的「立即显示」----
     PVE 的 /cluster/resources 有延迟：转模板任务结束、config 已写入 template=1
     之后，列表接口仍可能几秒内看不到这张新模板。作业完成时只做一次普通失效，
     很容易刷到旧列表，用户只好手动再点刷新。

     所以成功时按「导入容器模板」同一套思路：先用作业里的 node / vmid / name /
     ostype 把新模板**乐观插入**列表缓存（卡片当场出现），再持续短轮询 /templates
     直到服务端列表里确实包含它（或重试次数耗尽，乐观项保留，交给下一次轮询）。
     失败 / 停止不插入任何东西，只做一次定向刷新。

     每次轮询都重新读 queryClient 持有的缓存：用户中途切走连接作用域 / 权限
     变化后 queryKey 会变，固定用触发那一刻的 key 会把数据写进过期的那一份。 */
  const refreshAfterBuild = useCallback(
    async (job: TemplateBuildJob, succeeded: boolean) => {
      if (!succeeded) {
        void queryClient.invalidateQueries({
          queryKey: ['templates', 'all'],
        });
        return;
      }
      const identity = (tpl: { connection_id?: string; node: string; vmid: number }) =>
        `${tpl.connection_id ?? ''}/${tpl.node}/${tpl.vmid}`;
      /* 乐观插入：先让用户看到新模板（只补齐界面上已有的字段，不伪造统计数） */
      const optimistic: TemplateItem = {
        node: job.node,
        vmid: job.vmid,
        name: job.name,
        status: 'stopped',
        template: true,
        guest_type: 'qemu',
        ostype: job.ostype || 'l26',
        connection_id: job.connection || '',
        tags: job.tags || '',
        hidden: false,
      };
      const cacheKeys = () =>
        queryClient
          .getQueryCache()
          .findAll({ queryKey: ['templates', 'all'] })
          .map((q) => q.queryKey);
      const applyToKeys = (mapper: (prev: TemplateItem[] | undefined) => TemplateItem[]) => {
        for (const key of cacheKeys()) {
          queryClient.setQueryData<TemplateItem[]>(key, mapper);
        }
      };
      applyToKeys((prev) => {
        const list = prev ?? [];
        if (list.some((item) => identity(item) === identity(optimistic))) {
          return list;
        }
        return [optimistic, ...list];
      });
      /* 短轮询直到 PVE 列表里能看到它：最多约 9 秒（3 次 × 3 秒），拿到即停 */
      for (let attempt = 0; attempt < 3; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 3000));
        try {
          const fresh = await templatesApi.list(undefined, undefined, canManage);
          const hit = fresh.some((item) => identity(item) === identity(optimistic));
          if (hit) {
            applyToKeys(() => fresh);
            break;
          }
          if (attempt === 2) {
            /* 还没出现：保留乐观项，再用一次定向失效让下一次轮询自动纠正 */
            void queryClient.invalidateQueries({ queryKey: ['templates', 'all'] });
          }
        } catch {
          /* 列表接口暂时读失败：保留乐观项，下次轮询自然会纠正 */
          break;
        }
      }
      void queryClient.invalidateQueries({ queryKey: ['vms'] });
      void queryClient.invalidateQueries({ queryKey: ['cluster'] });
    },
    [canManage, queryClient],
  );

  /* 有作业在跑时，3 秒拉一次详情（含步骤与 root 密码），完成后刷新模板列表 */
  const buildJobQuery = useQuery({
    queryKey: ['templates', 'auto-build-job', buildJobId],
    queryFn: async () => {
      const res = await templatesApi.autoBuildJob(buildJobId);
      return res.job;
    },
    enabled: Boolean(buildJobId),
    refetchInterval: (q) => {
      const job = q.state.data;
      return job && job.status !== 'running' ? false : 3000;
    },
    refetchIntervalInBackground: false,
    retry: false,
  });

  useEffect(() => {
    if (!buildJobQuery.data) return;
    const next = buildJobQuery.data;
    setBuildJob(next);
    if (next.status !== 'running' && !buildSettledRef.current.has(next.id)) {
      buildSettledRef.current.add(next.id);
      const succeeded = next.status === 'success';
      void refreshAfterBuild(next, succeeded);
      if (succeeded) {
        toast.success(
          t('templates.autoBuildDone'),
          t('templates.autoBuildDoneDesc', { name: next.name }),
        );
      }
    }
  }, [buildJobQuery.data, refreshAfterBuild, t, toast]);

  useEffect(() => {
    const jobs = buildJobsQuery.data?.jobs ?? [];
    /* 有作业正在执行就自动显示它（用户刷新页面或切回来也能直接看到进度） */
    const running = jobs.find(
      (j) => j.status === 'running' && !buildDismissed.has(j.id),
    );
    if (running && buildJobId !== running.id) {
      setBuildJobId(running.id);
      setBuildJob((prev) => (prev?.id === running.id ? prev : running));
      return;
    }
    if (!buildJobId) return;
    const item = jobs.find((j) => j.id === buildJobId);
    if (item) {
      if (
        item.status !== 'running' &&
        !buildDismissed.has(item.id) &&
        !buildSettledRef.current.has(item.id)
      ) {
        buildSettledRef.current.add(item.id);
        void refreshAfterBuild(item, item.status === 'success');
      }
      /* 制作结束（成功 / 失败 / 已停止）都不自动收起，由用户点「关闭」收起。 */
      setBuildJob(item);
    }
  }, [buildJobsQuery.data, buildJobId, buildDismissed, refreshAfterBuild]);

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

  /* 从创建页「去准备模板」过来且落在容器页签时，直接把导入弹窗打开 ——
     用户那一趟的目的就是准备一张模板，少一次点击。只在首次打开一次。 */
  const ctImportAutoRef = useRef(false);
  useEffect(() => {
    if (ctImportAutoRef.current) return;
    if (!fromCreate || activeTab !== 'lxc' || !canManageStorage) return;
    ctImportAutoRef.current = true;
    setCtImportOpen(true);
  }, [fromCreate, activeTab, canManageStorage]);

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

  /* 转换候选 = 非模板的虚拟机（qemu）。容器不再走这里：容器模板另走
     「容器模板」页签的导入 / 新建流程，转换弹窗只保留虚拟机。 */
  const nonTemplates = useMemo(
    () =>
      (vmsQuery.data ?? []).filter(
        (v) => !v.template && (v.type ?? 'qemu') === 'qemu',
      ),
    [vmsQuery.data],
  );

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['vms'] });
    void queryClient.invalidateQueries({ queryKey: ['lxc'] });
    void queryClient.invalidateQueries({ queryKey: ['templates'] });
    void queryClient.invalidateQueries({ queryKey: ['cluster'] });
  };

  /* ---- 模板改名 ------------------------------------------------------------
     模板名就是 guest 的 name（虚拟机）/ hostname（容器），改法与列表页一致：
     先按 DNS 名称规则在前端挡住并给出可照改的示例，再走 config 接口只提交
     名字这一个字段（增量语义，不会动其它配置）。虚拟机改名后端还会同步受管
     主机名，所以得一起作废 SSH 安全 / 端口进程 / 安全基线 / 登录审计查询。 */
  const openRename = useCallback((tpl: TemplateItem) => {
    setRenameTarget(tpl);
    setRenameDraft(tpl.name ?? '');
  }, []);

  const renameNameError = (value: string): string => {
    const name = value.trim();
    if (!name || isValidGuestName(name)) return '';
    const isLxcTpl = renameTarget?.guest_type === 'lxc';
    return t('guestList.nameInvalidInline', {
      name,
      suggestion: suggestGuestName(
        name,
        `${isLxcTpl ? 'ct' : 'vm'}-${renameTarget?.vmid ?? ''}`,
      ),
    });
  };

  const saveRename = async () => {
    const tpl = renameTarget;
    if (!tpl) return;
    const name = renameDraft.trim();
    const isLxcTpl = tpl.guest_type === 'lxc';
    const fallback = `${isLxcTpl ? 'ct' : 'vm'}-${tpl.vmid}`;
    if (!name) {
      toast.warning(
        t('guestList.nameRequired'),
        t('guestList.nameRequiredHint', {
          code: isLxcTpl ? 'CT' : 'VM',
          vmid: tpl.vmid,
        }),
      );
      return;
    }
    if (name.length > 63) {
      toast.warning(t('guestList.nameTooLong'), t('guestList.nameTooLongHint'));
      return;
    }
    if (!isValidGuestName(name)) {
      const suggestion = suggestGuestName(name, fallback);
      toast.warning(
        t('guestList.nameInvalid'),
        t('guestList.nameInvalidHint', { name, suggestion }),
      );
      setRenameDraft(suggestion);
      return;
    }
    if (name === (tpl.name ?? '')) {
      setRenameTarget(null);
      return;
    }
    setRenameBusy(true);
    try {
      await runner.run(
        guestsApi.rename(
          {
            node: tpl.node,
            vmid: tpl.vmid,
            type: tpl.guest_type,
            connection_id: tpl.connection_id,
          },
          name,
        ),
        {
          title: t('templates.renameTask', { name }),
          node: tpl.node,
          invalidate: [
            ['vms'],
            ['lxc'],
            ['templates'],
            ['cluster'],
            ...(isLxcTpl
              ? []
              : [['ssh'], ['ports'], ['baseline'], ['host-audit']]),
          ],
        },
      );
      setRenameTarget(null);
      invalidate();
    } catch {
      /* toast 已提示 */
    } finally {
      setRenameBusy(false);
    }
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
            {canManageStorage ? (
              <IconButton
                label={t('templates.ctDeleteAria', { name: tpl.name })}
                variant="danger"
                onClick={() => setCtDeleteTarget(tpl)}
              >
                <IconTrash size={15} />
              </IconButton>
            ) : null}
          </span>
        ),
      },
    ],
    [
      canCreateCt,
      canManage,
      canManageStorage,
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
            {canManage ? (
              <IconButton
                label={t('templates.renameAria', {
                  name: tpl.name || tpl.vmid,
                })}
                className="tpl-rename-inline"
                onClick={() => openRename(tpl)}
              >
                <IconEdit size={13} />
              </IconButton>
            ) : null}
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
      openRename,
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
            icon={<IconCloud size={15} />}
            onClick={() => setGuideOpen(true)}
            title={t('templates.guideHint')}
          >
            {t('templates.guideOpen')}
          </Button>
          <Button
            variant="secondary"
            icon={<IconRefresh size={15} />}
            onClick={() => void templatesQuery.refetch()}
            loading={templatesQuery.isFetching && !templatesQuery.isLoading}
          >
            {t('templates.refresh')}
          </Button>
          {/* 制作记录统一收进一个按钮：历史作业不再一个个平铺在页头和面板里。
              有作业在跑时按钮带数量提示，点开即可查看进度 / 历史。 */}
          {canManage && buildJobs.length > 0 ? (
            <Button
              variant="secondary"
              icon={<IconClock size={15} />}
              onClick={() => setBuildHistoryOpen(true)}
            >
              {buildRunningCount > 0
                ? t('templates.autoBuildHistoryRunning', {
                    count: buildJobs.length,
                    running: buildRunningCount,
                  })
                : t('templates.autoBuildHistory')}
            </Button>
          ) : null}
          {canManage ? (
            <>
              {/* 虚拟机相关入口只在虚拟机模板页签出现：切换到容器模板页签时
                  只保留「导入容器模板」，避免把虚拟机转换 / 创建混进容器视图。 */}
              {activeTab === 'qemu' ? (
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
          ) : null}
          {/* 容器模板导入：只往存储写 vztmpl 文件，权限按 storage.manage 判 */}
          {activeTab === 'lxc' && canManageStorage ? (
            <Button
              variant="primary"
              icon={<IconUpload size={15} />}
              onClick={() => setCtImportOpen(true)}
              title={t('templates.ctImportHint')}
            >
              {t('templates.ctImport')}
            </Button>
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

      {/* ---- 自动制作模板进度弹窗（与「导入容器模板」同一套弹窗交互） ---- */}
      <TemplateBuildDialog
        job={buildJob}
        stopBusy={buildStopBusy}
        onOpenHistory={() => setBuildHistoryOpen(true)}
        onStop={() => {
          if (buildJob) setBuildStopTarget(buildJob);
        }}
        onClose={() => {
          setBuildDismissed((prev) => {
            const next = new Set(prev);
            if (buildJobId) next.add(buildJobId);
            return next;
          });
          setBuildJobId('');
          setBuildJob(null);
        }}
      />

      {/* ---- 模板制作记录（所有作业统一归档在这里） ---- */}
      <TemplateBuildHistoryModal
        open={buildHistoryOpen}
        jobs={buildJobs}
        activeJobId={buildJob?.id ?? ''}
        onClose={() => setBuildHistoryOpen(false)}
        onSelect={(id) => {
          const item = buildJobs.find((j) => j.id === id);
          setBuildDismissed((prev) => {
            const next = new Set(prev);
            next.delete(id);
            return next;
          });
          setBuildJobId(id);
          setBuildJob((prev) => (prev?.id === id ? prev : item ? { ...item } : null));
          setBuildHistoryOpen(false);
        }}
        onStop={(job) => {
          setBuildHistoryOpen(false);
          setBuildStopTarget(job);
        }}
      />

      {/* ---- 停止制作确认 ---- */}
      <ConfirmDialog
        open={Boolean(buildStopTarget)}
        onCancel={() => {
          if (!buildStopBusy) setBuildStopTarget(null);
        }}
        onConfirm={async () => {
          if (!buildStopTarget) return;
          setBuildStopBusy(true);
          try {
            await templatesApi.cancelAutoBuild(buildStopTarget.id);
            toast.success(
              t('templates.autoBuildStopRequested'),
              t('templates.autoBuildStopRequestedDesc'),
            );
            setBuildStopTarget(null);
            void queryClient.invalidateQueries({ queryKey: ['templates', 'auto-build-jobs'] });
            if (buildJobId) {
              void queryClient.invalidateQueries({
                queryKey: ['templates', 'auto-build-job', buildJobId],
              });
            }
          } catch (err) {
            toast.error(t('templates.autoBuildStopFailed'), errorMessage(err));
          } finally {
            setBuildStopBusy(false);
          }
        }}
        title={t('templates.autoBuildStopTitle')}
        confirmVariant="warning"
        confirmText={t('templates.autoBuildStopConfirm')}
        loading={buildStopBusy}
        message={
          <Notice tone="warning">
            {t('templates.autoBuildStopBody', {
              name: buildStopTarget?.name ?? '',
            })}
          </Notice>
        }
      />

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
              !search && activeTab === 'lxc' && canManageStorage ? (
                <div className="flex gap-8 flex-wrap">
                  <Button
                    variant="primary"
                    icon={<IconUpload size={15} />}
                    onClick={() => setCtImportOpen(true)}
                  >
                    {t('templates.ctImport')}
                  </Button>
                </div>
              ) : canManage && !search ? (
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
                {canManageStorage ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    icon={<IconUpload size={14} />}
                    onClick={() => setCtImportOpen(true)}
                    title={t('templates.ctImportHint')}
                  >
                    {t('templates.ctImport')}
                  </Button>
                ) : null}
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
                                canDelete={canManageStorage}
                                onDelete={() => setCtDeleteTarget(tpl)}
                                highlight={recentCtKey === ctKeyOf(tpl)}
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
                  isRowSelected={(tpl) => recentCtKey === ctKeyOf(tpl)}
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
                                onRename={
                                  canManage ? () => openRename(tpl) : undefined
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
        preset={wizardPreset}
        onPresetConsumed={consumeWizardPreset}
        onAutoBuild={(job) => {
          setBuildDismissed((prev) => {
            const next = new Set(prev);
            next.delete(job.id);
            return next;
          });
          setBuildJob(job);
          setBuildJobId(job.id);
        }}
      />

      {/* ---- 最佳实践与官方镜像地址（弹窗） ---- */}
      <CloudGuideModal
        open={guideOpen}
        onClose={() => setGuideOpen(false)}
        canUseDownload={canManage && canManageStorage}
        onUseDownload={(entry, source) => {
          setGuideOpen(false);
          openWizardWithPreset(entry, source);
        }}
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

      {/* ---- 导入容器模板 ---- */}
      <CtImportDialog
        open={ctImportOpen}
        onClose={() => setCtImportOpen(false)}
        initialConnection={fromCreateTarget.connection}
        initialNode={fromCreateTarget.node}
        existing={vztmplQuery.data ?? []}
        canCreateCt={canCreateCt}
        onImported={(result) => {
          setTab('lxc');
          setRecentCtKey(
            `${result.connection_id ?? ''}/${result.node}/${result.volid}`,
          );
          setSearch('');
          setFamilyFilter('all');
          setOfflineOnly(false);
          /* 乐观插入：卡片在导入成功的一瞬间就出现，不等 fresh 扫描 */
          const key = [
            'templates',
            'vztmpl',
            canManage ? 'withHidden' : 'visible',
          ];
          queryClient.setQueryData<CtSystemTemplate[]>(key, (prev) => {
            const list = prev ?? [];
            const exists = list.some(
              (item) =>
                item.volid === result.volid &&
                item.node === result.node &&
                (item.connection_id ?? '') === (result.connection_id ?? ''),
            );
            if (exists) return list;
            const row: CtSystemTemplate = {
              node: result.node,
              storage: result.storage,
              volid: result.volid,
              name: result.name,
              shared: false,
              connection_id: result.connection_id,
              hidden: false,
            };
            return [row, ...list];
          });
          void refreshCtTemplates(result);
        }}
        onCreate={(result) => {
          setCtImportOpen(false);
          goCreateCt({
            volid: result.volid,
            node: result.node,
            connection_id: result.connection_id,
          } as CtSystemTemplate);
        }}
        onReturnCreate={
          fromCreate ? (result) => {
            setCtImportOpen(false);
            returnToCreateWith(result);
          } : undefined
        }
      />

      {/* ---- 删除容器系统模板（vztmpl 文件） ---- */}
      <ConfirmDialog
        open={Boolean(ctDeleteTarget)}
        onCancel={() => {
          if (!ctDeleteBusy) setCtDeleteTarget(null);
        }}
        onConfirm={confirmDeleteCt}
        title={t('templates.ctDeleteTitle')}
        danger
        confirmText={t('common.delete')}
        loading={ctDeleteBusy}
        requireText={ctDeleteTarget?.name}
        message={t('templates.ctDeleteBody', {
          name: ctDeleteTarget?.name ?? '',
          volid: ctDeleteTarget?.volid ?? '',
        })}
      />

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

      {/* ---- 改名 ----
          和列表页同一套：模板名 = guest 的 name / hostname，按 DNS 名称规则
          先在前端挡住并给可照改的示例；只提交这一个字段。 */}
      <Modal
        open={Boolean(renameTarget)}
        onClose={() => {
          if (!renameBusy) setRenameTarget(null);
        }}
        title={t('templates.renameTitle')}
        description={
          renameTarget
            ? `${renameTarget.guest_type === 'lxc' ? 'CT' : 'VM'} ${renameTarget.vmid} · ${renameTarget.node}`
            : undefined
        }
        size="sm"
        closeOnEsc={!renameBusy}
        closeOnOverlay={!renameBusy}
        footer={
          <>
            <Button
              variant="secondary"
              onClick={() => setRenameTarget(null)}
              disabled={renameBusy}
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="primary"
              onClick={() => void saveRename()}
              loading={renameBusy}
            >
              {t('common.save')}
            </Button>
          </>
        }
      >
        <Input
          label={
            renameTarget?.guest_type === 'lxc'
              ? t('guestList.hostname')
              : t('guestList.name')
          }
          value={renameDraft}
          onChange={(e) => setRenameDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !renameBusy) void saveRename();
          }}
          placeholder={`${renameTarget?.guest_type === 'lxc' ? 'CT' : 'VM'} ${
            renameTarget?.vmid ?? ''
          }`}
          maxLength={63}
          autoFocus
          disabled={renameBusy}
          error={renameNameError(renameDraft)}
          hint={
            renameTarget?.guest_type === 'lxc'
              ? t('guestList.renameCtHint', {
                  name: renameTarget?.name || t('guestList.unset'),
                })
              : t('guestList.renameVmHint', {
                  name: renameTarget?.name || t('guestList.unset'),
                })
          }
        />
      </Modal>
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
  canDelete = false,
  onDelete,
  highlight = false,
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
  /** 删除 vztmpl 文件需要 storage.manage */
  canDelete?: boolean;
  onDelete?: () => void;
  /** 刚导入成功：短暂高亮，便于确认新文件已经出现 */
  highlight?: boolean;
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
    <article
      className={`tpl-card${highlight ? ' is-recent' : ''}`}
      data-os={family.key}
    >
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
        {onToggleOffline || (canDelete && onDelete) ? (
          <div className="tpl-card-danger">
            {/* 未下线 = 中性灰片（常规动作），已下线 = 琥珀底实心片
                （异常状态要抢眼，和名称旁的「已下线」徽标同色） */}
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
            {canDelete && onDelete ? (
              <IconButton
                label={t('templates.ctDeleteAria', { name: template.name })}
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
  onRename,
}: {
  template: TemplateItem;
  /** 分组时算好的家族：卡片头像、家族色条都用它 */
  family: OsFamily;
  canClone: boolean;
  canManage: boolean;
  onClone: () => void;
  onDelete: () => void;
  onOpen: () => void;
  /** 不传 = 不显示改名按钮（无管理权限） */
  onRename?: () => void;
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
          {/* 名称与改名按钮单独包一行：tpl-card-id 是纵向布局，按钮直接放进去
              会掉到第二行，看起来像在修饰下面的元信息而不是名字。 */}
          <div className="tpl-card-name-row">
            <span className="tpl-card-name" title={template.name}>
              {template.name || `VM ${template.vmid}`}
            </span>
            {onRename ? (
              <IconButton
                label={t('templates.renameAria', {
                  name: template.name || template.vmid,
                })}
                className="tpl-card-rename"
                onClick={onRename}
              >
                <IconEdit size={13} />
              </IconButton>
            ) : null}
          </div>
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

/**
 * 导入容器模板（vztmpl 文件）弹窗。
 *
 * 容器模板跟「创建模板向导」是两个东西：向导做的是虚拟机云镜像（下载 → 建机 →
 * 装 Guest Agent → 云模板初始化 → 转模板），而这边只是把一个现成的 tar 压缩包
 * 传进存储的 vztmpl 目录（或让 PVE 从链接 / 官方目录下载），做完即可在新建
 * 容器时选到。所以它是独立的小弹窗，不复用向导。
 */
function CtImportDialog({
  open,
  onClose,
  initialConnection,
  initialNode,
  existing,
  canCreateCt,
  onImported,
  onCreate,
  onReturnCreate,
}: {
  open: boolean;
  onClose: () => void;
  /** 从创建页带过来的连接 / 节点：弹窗一打开就落在这里 */
  initialConnection?: string;
  initialNode?: string;
  /** 当前已知的 vztmpl 列表：用来判断同名冲突 */
  existing: CtSystemTemplate[];
  canCreateCt: boolean;
  onImported: (result: CtImportResult) => void;
  onCreate: (result: CtImportResult) => void;
  /** 从创建页过来时：导入成功后可带着新模板直接回去 */
  onReturnCreate?: (result: CtImportResult) => void;
}) {
  const t = useT();
  const toast = useToast();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  /* 手动刷新目录（带 fresh=true 强制后端重拉上游索引）时的本地忙碌标记 */
  const [distroReloading, setDistroReloading] = useState(false);
  const [targetConn, setTargetConn] = useState('');
  const [node, setNode] = useState('');
  const [storage, setStorage] = useState('');
  const [source, setSource] = useState<
    'upload' | 'url' | 'catalog' | 'distro'
  >('distro');
  const [file, setFile] = useState<File | null>(null);
  const [dragover, setDragover] = useState(false);
  const [fileError, setFileError] = useState('');
  const [progress, setProgress] = useState(0);
  const [url, setUrl] = useState('');
  const [urlName, setUrlName] = useState('');
  const [checksum, setChecksum] = useState('');
  const [checksumAlgo, setChecksumAlgo] = useState('');
  const [urlError, setUrlError] = useState('');
  const [phase, setPhase] = useState<'idle' | 'working' | 'done' | 'error'>('idle');
  const [statusText, setStatusText] = useState('');
  const [error, setError] = useState('');
  const [errorIsTimeout, setErrorIsTimeout] = useState(false);
  const [errorHint, setErrorHint] = useState('');
  const [result, setResult] = useState<CtImportResult | null>(null);
  const [resultRenamedFrom, setResultRenamedFrom] = useState('');
  const [resultSize, setResultSize] = useState(0);
  const [elapsed, setElapsed] = useState(0);
  const [stage, setStage] = useState<
    'idle' | 'submit' | 'upload' | 'download' | 'wait' | 'verify' | 'ready' | 'error'
  >('idle');
  const [taskLog, setTaskLog] = useState('');
  const [conflictName, setConflictName] = useState('');
  const [catalogSearch, setCatalogSearch] = useState('');
  const [distroSearch, setDistroSearch] = useState('');
  const [distroOs, setDistroOs] = useState('');
  const [distroDefaultOnly, setDistroDefaultOnly] = useState(true);
  /* 目录里的「当前选中项」：点行选中，底部主按钮一次导入 */
  const [pickedDistro, setPickedDistro] = useState('');
  const [pickedCatalog, setPickedCatalog] = useState('');
  const fileRef = useRef<HTMLInputElement>(null);
  /* 冲突确认后要重放的那次导入（上传 / 链接下载 / 官方目录共用），
     避免这里再各自拼一套参数（官方目录根本没有 url 输入框） */
  const overwriteRunRef = useRef<(() => void) | null>(null);
  /* 失败后「重试导入」用：记录上一次真正发起的那次导入（含覆盖确认后的参数） */
  const retryActionRef = useRef<(() => void) | null>(null);
  /* 弹窗每次打开重置一次；关闭时的清理在 onClose 调用方做，这里只处理 open 变 true */
  const wasOpenRef = useRef(false);
  useEffect(() => {
    if (open && !wasOpenRef.current) {
      setTargetConn(initialConnection ?? '');
      setNode(initialNode ?? '');
      setStorage('');
      setSource('distro');
      setFile(null);
      setFileError('');
      setProgress(0);
      setUrl('');
      setUrlName('');
      setChecksum('');
      setChecksumAlgo('');
      setUrlError('');
      setPhase('idle');
      setStatusText('');
      setError('');
      setErrorIsTimeout(false);
      setErrorHint('');
      setResult(null);
      setResultRenamedFrom('');
      setResultSize(0);
      setElapsed(0);
      setStage('idle');
      setTaskLog('');
      setConflictName('');
      retryActionRef.current = null;
      setCatalogSearch('');
      setDistroSearch('');
      setDistroOs('');
      setDistroDefaultOnly(true);
      setPickedDistro('');
      setPickedCatalog('');
      overwriteRunRef.current = null;
    }
    wasOpenRef.current = open;
  }, [open, initialConnection, initialNode]);

  /* 计时器：进行中每 4 秒刷新一次「已用时」，让长任务有活着的感觉 */
  useEffect(() => {
    if (phase !== 'working') return;
    const startedAt = Date.now();
    setElapsed(0);
    const timer = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - startedAt) / 1000));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [phase]);

  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  /* 默认落在顶栏作用域 / 生效连接 / 第一条（与创建向导同一套规则） */
  useEffect(() => {
    if (!open) return;
    const list = connectionsQuery.data ?? [];
    if (!list.length) return;
    if (targetConn && list.some((c) => c.id === targetConn)) return;
    const pick =
      list.find((c) => c.id === getGlobalScope()) ??
      list.find((c) => c.active) ??
      list[0];
    setTargetConn(pick?.id ?? '');
  }, [open, targetConn, connectionsQuery.data]);

  const nodesQuery = useQuery({
    queryKey: ['nodes', targetConn],
    queryFn: () => nodesApi.list(targetConn),
    enabled: open && Boolean(targetConn),
    staleTime: 60_000,
    retry: false,
  });

  /* 节点列表回来后默认选一个：只有从创建页带过来的节点有效时才保留 */
  useEffect(() => {
    if (!open || !targetConn) return;
    const list = nodesQuery.data ?? [];
    if (!list.length) return;
    if (node && list.some((n) => n.node === node)) return;
    const online = list.find((n) => n.status === 'online') ?? list[0];
    setNode(online?.node ?? '');
  }, [open, targetConn, node, nodesQuery.data]);

  const storagesQuery = useNodeStorages(node, targetConn, open && Boolean(node));

  /* 只列内容含 vztmpl 且 active 的存储，并带上剩余空间 */
  const vzStorages = useMemo(
    () =>
      (storagesQuery.data ?? []).filter(
        (item) =>
          item.active &&
          item.content.split(/[,;]/).some((part) => part.trim() === 'vztmpl'),
      ),
    [storagesQuery.data],
  );
  const storageOptions = useMemo(
    () => [
      { label: t('templates.ctImportStoragePick'), value: '' },
      ...vzStorages.map((item) => ({
        label: t('templates.ctImportStorageAvail', {
          storage: item.storage,
          avail: formatBytes(item.avail, 0),
        }),
        value: item.storage,
      })),
    ],
    [vzStorages, t],
  );

  /* 换节点 / 存储列表变化时若选中的存储不在列表里就重置 */
  useEffect(() => {
    if (!open || !node) return;
    if (storagesQuery.isLoading) return;
    if (storage && storagesQuery.data.some((s) => s.storage === storage)) {
      return;
    }
    setStorage(vzStorages[0]?.storage ?? '');
  }, [open, node, storage, storagesQuery.data, storagesQuery.isLoading, vzStorages]);

  const catalogQuery = useQuery({
    queryKey: ['storages', 'aplinfo', targetConn, node],
    queryFn: () => storagesApi.aplinfo(node, targetConn),
    enabled: open && source === 'catalog' && Boolean(node) && Boolean(targetConn),
    staleTime: 5 * 60_000,
    retry: false,
  });
  const catalogRows = useMemo(() => {
    const q = catalogSearch.trim().toLowerCase();
    const list = catalogQuery.data ?? [];
    if (!q) return list;
    return list.filter(
      (item) =>
        item.template.toLowerCase().includes(q) ||
        item.os.toLowerCase().includes(q) ||
        item.version.toLowerCase().includes(q) ||
        item.section.toLowerCase().includes(q),
    );
  }, [catalogQuery.data, catalogSearch]);

  /* 各系统官方模板目录（Linux Containers 官方镜像索引，跨节点共享，不带连接）。
     与页面级预取共用同一个 query key：进页面时已预热，打开弹窗大多直接命中缓存。
     点「刷新目录」传 fresh=true 强制后端绕过缓存重拉上游索引。 */
  const distroQuery = useQuery({
    queryKey: ['storages', 'ct-catalog'],
    queryFn: () => storagesApi.ctCatalog(),
    enabled: open && source === 'distro',
    staleTime: 10 * 60_000,
    gcTime: 30 * 60_000,
    retry: false,
  });
  /* 「刷新目录」：强制后端绕过缓存重拉上游索引，并把结果写回共享的查询缓存。
     普通 refetch 只会拿到后端缓存里的旧结果，用户感受不到「刷新」的意义。 */
  const reloadDistroCatalog = async () => {
    if (distroReloading) return;
    setDistroReloading(true);
    try {
      const rows = await storagesApi.ctCatalog(true);
      queryClient.setQueryData<CtCatalogItem[]>(
        ['storages', 'ct-catalog'],
        rows,
      );
    } catch (err) {
      toast.error(t('templates.ctImportFailed'), errorMessage(err));
    } finally {
      setDistroReloading(false);
    }
  };
  const distroOsOptions = useMemo(() => {
    const names = Array.from(
      new Set((distroQuery.data ?? []).map((item) => item.os).filter(Boolean)),
    ).sort((a, b) => a.localeCompare(b));
    return [
      { label: t('templates.ctImportDistroOsAll'), value: '' },
      ...names.map((name) => ({ label: name, value: name })),
    ];
  }, [distroQuery.data, t]);
  const distroRows = useMemo(() => {
    const q = distroSearch.trim().toLowerCase();
    return (distroQuery.data ?? []).filter((item) => {
      if (distroDefaultOnly && item.variant !== 'default') return false;
      if (distroOs && item.os !== distroOs) return false;
      if (!q) return true;
      return (
        item.os.toLowerCase().includes(q) ||
        item.release.toLowerCase().includes(q) ||
        item.version_label.toLowerCase().includes(q) ||
        item.variant.toLowerCase().includes(q) ||
        item.file.toLowerCase().includes(q)
      );
    });
  }, [distroQuery.data, distroSearch, distroOs, distroDefaultOnly]);

  const targetStorage = storagesQuery.data.find((s) => s.storage === storage);
  const targetStorageShared = Boolean(targetStorage?.shared);

  /** 现有列表里是否已有同名模板（同连接 + 同存储 + 同节点或共享） */
  const findConflict = useCallback(
    (name: string) =>
      existing.find(
        (item) =>
          item.name === name &&
          item.storage === storage &&
          ((item.connection_id ?? '') === (targetConn ?? '') ||
            !item.connection_id) &&
          (item.shared ||
            targetStorageShared ||
            item.node === node),
      ),
    [existing, storage, targetConn, node, targetStorageShared],
  );

  const normalizedUrlName = useMemo(() => {
    const raw = (urlName || inferUrlFilename(url)).trim();
    return normalizeVztmplName(raw);
  }, [url, urlName]);

  const resetErrors = () => {
    setFileError('');
    setUrlError('');
    setError('');
    setErrorIsTimeout(false);
    setErrorHint('');
    setConflictName('');
  };

  const finishSuccess = (
    res: CtImportResult,
    renamedFrom?: string,
    size?: number,
  ) => {
    setResult(res);
    setResultRenamedFrom(renamedFrom ?? '');
    setResultSize(size ?? 0);
    setPhase('done');
    setStage('ready');
    setStatusText('');
    setError('');
    setErrorIsTimeout(false);
    setErrorHint('');
    setConflictName('');
    onImported(res);
    toast.success(
      t('templates.ctImportSuccess'),
      t('templates.ctImportSuccessDesc', { name: res.name, storage: res.storage }),
    );
    if (renamedFrom && renamedFrom !== res.name) {
      toast.info(
        t('templates.ctImportRenamed'),
        t('templates.ctImportRenamedDesc', { name: res.name }),
      );
    }
  };

  /** 任务状态里的最后一条日志（失败时告诉用户 PVE 说了什么） */
  const lastLogLine = (task: unknown): string => {
    const log = (task as { log?: Array<{ t?: string }> } | null)?.log;
    if (!Array.isArray(log) || !log.length) return '';
    for (let i = log.length - 1; i >= 0; i -= 1) {
      const text = String(log[i]?.t ?? '').trim();
      if (text) return text.slice(0, 300);
    }
    return '';
  };

  /** 等 PVE 任务结束；超时/失联与任务失败分开报，界面给不同引导 */
  const waitTask = async (upid: string) => {
    try {
      const task = await waitForTask(upid, node, {
        connectionId: targetConn || undefined,
        interval: 1_500,
        timeout: 20 * 60_000,
      });
      const outcome = classifyTaskExit(task.status, task.exitstatus);
      if (outcome !== 'ok' && outcome !== 'warning') {
        const logLine = lastLogLine(task);
        if (logLine) setTaskLog(logLine);
        const err = new Error(task.exitstatus || logLine || t('task.interrupted'));
        (err as Error & { kind?: string }).kind = 'task-failed';
        throw err;
      }
      return task;
    } catch (err) {
      if (err instanceof TaskWaitError) {
        const wrapped = new Error(
          err.message ||
            (err.kind === 'timeout' ? t('templates.ctImportTimeoutHint') : t('common.opFailed')),
        );
        (wrapped as Error & { kind?: string }).kind = err.kind;
        throw wrapped;
      }
      throw err;
    }
  };

  const failImport = (err: unknown) => {
    const msg = errorMessage(err);
    const kind = (err as { kind?: string } | null)?.kind;
    const timeout = kind === 'timeout';
    setError(msg);
    setErrorIsTimeout(timeout);
    setErrorHint(
      timeout
        ? t('templates.ctImportTimeoutHint')
        : kind === 'missing'
          ? t('templates.ctImportTimeoutHint')
          : '',
    );
    setPhase('error');
    setStage('error');
    setStatusText('');
    toast.error(t('templates.ctImportFailed'), msg);
  };

  const doUpload = async (overwrite: boolean) => {
    if (!file || !targetConn || !node || !storage) return;
    const finalName = normalizeVztmplName(file.name);
    const conflict = findConflict(finalName);
    if (conflict && !overwrite) {
      overwriteRunRef.current = () => void doUpload(true);
      setConflictName(finalName);
      return;
    }
    resetErrors();
    setTaskLog('');
    retryActionRef.current = () => void doUpload(overwrite);
    setPhase('working');
    setProgress(0);
    setStage('upload');
    setStatusText(t('templates.ctImportUploading', { name: finalName }));
    try {
      const res = await storagesApi.upload(
        { node, storage, content: 'vztmpl' },
        /* 文件名先归一化：PVE 会把 + 换成 _，上传后返回的 filename 必须与列表对得上 */
        file.name === finalName
          ? file
          : new File([file], finalName, { type: file.type || 'application/octet-stream' }),
        (percent) => {
          setProgress(percent);
          if (percent >= 100) {
            setStage('wait');
            setStatusText(t('templates.ctImportWaiting'));
          }
        },
        targetConn,
      );
      if (res.task) {
        setStage('wait');
        setStatusText(t('templates.ctImportWaiting'));
        await waitTask(res.task);
      }
      setStage('verify');
      const savedName = res.filename || finalName;
      finishSuccess(
        {
          name: savedName,
          volid: `${storage}:vztmpl/${savedName}`,
          node,
          storage,
          connection_id: targetConn,
        },
        file.name,
        file.size,
      );
    } catch (err) {
      failImport(err);
    }
  };

  const doDownload = async (
    params: {
      url: string;
      filename: string;
      checksum?: string;
      checksum_algorithm?: string;
      displayName: string;
      size?: number;
    },
    overwrite: boolean,
  ) => {
    const finalName = normalizeVztmplName(params.filename);
    if (!targetConn || !node || !storage) return;
    const conflict = findConflict(finalName);
    if (conflict && !overwrite) {
      overwriteRunRef.current = () => void doDownload(params, true);
      setConflictName(finalName);
      return;
    }
    resetErrors();
    setTaskLog('');
    retryActionRef.current = () => void doDownload(params, overwrite);
    setPhase('working');
    setProgress(0);
    setStage('submit');
    setStatusText(t('templates.ctImportSubmitting'));
    try {
      const res = await storagesApi.downloadUrl(
        {
          node,
          storage,
          content: 'vztmpl',
          url: params.url,
          filename: finalName,
          checksum: params.checksum || undefined,
          checksum_algorithm: params.checksum_algorithm || undefined,
        },
        targetConn,
      );
      if (res.task) {
        setStage('download');
        setStatusText(t('templates.ctImportDownloading', { name: finalName }));
        await waitTask(res.task);
      }
      setStage('verify');
      const savedName = res.filename || finalName;
      finishSuccess(
        {
          name: savedName,
          volid: res.volid || `${storage}:vztmpl/${savedName}`,
          node,
          storage,
          connection_id: targetConn,
        },
        params.displayName,
        params.size,
      );
    } catch (err) {
      failImport(err);
    }
  };

  const pickFile = async (f: File | null | undefined) => {
    if (!f) return;
    resetErrors();
    if (f.size === 0) {
      setFileError(t('templates.ctImportFileEmpty'));
      return;
    }
    if (!VZTMPL_NAME_RE.test(f.name)) {
      setFileError(
        t('templates.ctImportExtRejectedBody', {
          name: f.name,
          accept: VZTMPL_ACCEPT,
        }),
      );
      return;
    }
    const ok = await hasArchiveMagic(f);
    if (!ok) {
      setFileError(t('templates.ctImportNotTarz'));
      return;
    }
    setFile(f);
    setProgress(0);
    setConflictName('');
    setError('');
  };

  const submit = () => {
    resetErrors();
    if (!targetConn || !node || !storage) {
      setError(t('templates.ctImportRequired'));
      return;
    }
    if (source === 'upload') {
      if (!file) {
        setFileError(t('templates.ctImportRequired'));
        return;
      }
      void doUpload(false);
      return;
    }
    if (source === 'url') {
      const text = url.trim();
      if (!text) {
        setUrlError(t('templates.ctImportUrlRequired'));
        return;
      }
      let parsed: URL;
      try {
        parsed = new URL(text);
      } catch {
        setUrlError(t('templates.ctImportUrlInvalid'));
        return;
      }
      if (!/^https?:$/i.test(parsed.protocol) || !parsed.hostname) {
        setUrlError(t('templates.ctImportUrlInvalid'));
        return;
      }
      const name = normalizedUrlName;
      if (!name) {
        setUrlError(t('templates.ctImportUrlInvalid'));
        return;
      }
      if (!VZTMPL_NAME_RE.test(name)) {
        setUrlError(t('templates.ctImportUrlExt', { accept: VZTMPL_ACCEPT }));
        return;
      }
      const cs = checksum.trim();
      const algo = checksumAlgo || (cs ? inferChecksumAlgorithm(cs) : '');
      void doDownload(
        {
          url: text,
          filename: name,
          checksum: cs,
          checksum_algorithm: cs ? algo : undefined,
          displayName: name,
        },
        false,
      );
      return;
    }
    if (source === 'catalog') {
      if (!pickedCatalogItem) {
        setError(t('templates.ctImportPickOne'));
        return;
      }
      importCatalogItem(pickedCatalogItem);
      return;
    }
    if (source === 'distro') {
      if (!pickedDistroItem) {
        setError(t('templates.ctImportPickOne'));
        return;
      }
      importDistroItem(pickedDistroItem);
      return;
    }
  };

  const importCatalogItem = (item: AplInfoItem) => {
    if (!targetConn || !node || !storage) {
      setError(t('templates.ctImportRequired'));
      return;
    }
    const name = normalizeVztmplName(item.template);
    if (!name || !VZTMPL_NAME_RE.test(name)) {
      setFileError(t('templates.ctImportUrlExt', { accept: VZTMPL_ACCEPT }));
      return;
    }
    void doDownload(
      {
        url: item.location,
        filename: name,
        checksum: item.sha512sum || item.md5sum || undefined,
        checksum_algorithm: item.sha512sum
          ? 'sha512'
          : item.md5sum
            ? 'md5'
            : undefined,
        displayName: name,
      },
      false,
    );
  };

  const importDistroItem = (item: CtCatalogItem) => {
    if (!targetConn || !node || !storage) {
      setError(t('templates.ctImportRequired'));
      return;
    }
    const name = normalizeVztmplName(item.file);
    if (!name || !VZTMPL_NAME_RE.test(name)) {
      setFileError(t('templates.ctImportUrlExt', { accept: VZTMPL_ACCEPT }));
      return;
    }
    void doDownload(
      {
        url: item.url,
        filename: name,
        checksum: item.sha256 || undefined,
        checksum_algorithm: item.sha256 ? 'sha256' : undefined,
        displayName: name,
        size: item.size || 0,
      },
      false,
    );
  };

  const pickedDistroItem = useMemo(
    () => (distroQuery.data ?? []).find((item) => item.id === pickedDistro),
    [distroQuery.data, pickedDistro],
  );
  const pickedCatalogItem = useMemo(
    () => (catalogQuery.data ?? []).find((item) => item.template === pickedCatalog),
    [catalogQuery.data, pickedCatalog],
  );

  const working = phase === 'working';
  const done = phase === 'done' && result !== null;
  const conflictVisible = Boolean(conflictName) && !working;
  const handleClose = () => {
    if (working) return;
    onClose();
  };

  const connOptions = useMemo(
    () =>
      (connectionsQuery.data ?? []).map((c) => ({
        label: `${c.name || c.host}${c.active ? t('vmCreate.connCurrentTag') : ''}`,
        value: c.id,
      })),
    [connectionsQuery.data, t],
  );
  const nodeOptions = useMemo(
    () => [
      { label: t('templates.nodePlaceholder'), value: '' },
      ...(nodesQuery.data ?? []).map((n) => ({
        label: `${n.node}${n.status !== 'online' ? t('templates.nodeOffline') : ''}`,
        value: n.node,
      })),
    ],
    [nodesQuery.data, t],
  );

  const connLabel =
    (connectionsQuery.data ?? []).find((c) => c.id === targetConn)?.name ||
    (connectionsQuery.data ?? []).find((c) => c.id === targetConn)?.host ||
    '';
  const targetReady = Boolean(targetConn && node && storage);

  const sourceOptions: Array<{
    value: 'distro' | 'catalog' | 'url' | 'upload';
    label: string;
    desc: string;
  }> = [
    {
      value: 'distro',
      label: t('templates.ctImportSourceDistro'),
      desc: t('templates.ctImportSourceDistroDesc'),
    },
    {
      value: 'catalog',
      label: t('templates.ctImportSourceCatalog'),
      desc: t('templates.ctImportSourceCatalogDesc'),
    },
    {
      value: 'url',
      label: t('templates.ctImportSourceUrl'),
      desc: t('templates.ctImportSourceUrlDesc'),
    },
    {
      value: 'upload',
      label: t('templates.ctImportSourceUpload'),
      desc: t('templates.ctImportSourceUploadDesc'),
    },
  ];

  const elapsedText = useMemo(() => {
    const total = Math.max(0, elapsed);
    const mm = String(Math.floor(total / 60)).padStart(2, '0');
    const ss = String(total % 60).padStart(2, '0');
    return `${mm}:${ss}`;
  }, [elapsed]);

  const workingStageList = useMemo(() => {
    const isUpload = source === 'upload';
    const order = isUpload
      ? (['upload', 'wait', 'verify'] as const)
      : (['submit', 'download', 'wait', 'verify'] as const);
    const labels: Record<string, string> = {
      submit: t('templates.ctImportStageSubmit'),
      upload: t('templates.ctImportStageUpload'),
      download: t('templates.ctImportStageDownload'),
      wait: t('templates.ctImportStageWait'),
      verify: t('templates.ctImportStageVerify'),
      ready: t('templates.ctImportStageReady'),
    };
    const currentIndex = order.indexOf(stage as never);
    return order.map((key, idx) => ({
      key,
      label: labels[key],
      state:
        currentIndex < 0
          ? stage === 'ready'
            ? 'done'
            : 'pending'
          : idx < currentIndex
            ? 'done'
            : idx === currentIndex
              ? 'active'
              : 'pending',
    }));
  }, [source, stage, t]);

  const resetForAnother = () => {
    setPhase('idle');
    setStage('idle');
    setProgress(0);
    setStatusText('');
    setError('');
    setErrorIsTimeout(false);
    setErrorHint('');
    setTaskLog('');
    setElapsed(0);
    setResult(null);
    setResultRenamedFrom('');
    setResultSize(0);
    setPickedDistro('');
    setPickedCatalog('');
    setFile(null);
    setUrl('');
    setUrlName('');
    setChecksum('');
    setChecksumAlgo('');
    setFileError('');
    setUrlError('');
    setConflictName('');
    retryActionRef.current = null;
  };

  const renderDistroRows = () => (
    <ul className="ct-imp-list" role="listbox" aria-label={t('templates.ctImportDistroAria')}>
      {distroRows.map((item) => {
        const family = distroCatalogFamily(item.os);
        const selected = pickedDistro === item.id;
        return (
          <li key={item.id}>
            <button
              type="button"
              role="option"
              aria-selected={selected}
              className={`ct-imp-row${selected ? ' is-selected' : ''}`}
              disabled={working}
              onClick={() => {
                setPickedDistro(item.id);
                setError('');
              }}
              onDoubleClick={() => {
                if (!working && targetReady) {
                  setPickedDistro(item.id);
                  importDistroItem(item);
                }
              }}
              title={item.file}
            >
              <span className="ct-imp-row-mark" aria-hidden="true">
                {family ? <OsLogo family={family} size="table" /> : <IconGlobe size={16} />}
              </span>
              <span className="ct-imp-row-main">
                <span className="ct-imp-row-title">
                  {item.os}
                  <span className="ct-imp-row-ver">
                    {item.version_label || item.release}
                  </span>
                  {item.variant !== 'default' ? (
                    <span className="ct-imp-row-tag">{item.variant}</span>
                  ) : null}
                </span>
                <span className="ct-imp-row-sub mono">{item.file}</span>
              </span>
              <span className="ct-imp-row-side">
                <span className="ct-imp-row-size mono">
                  {item.size ? formatBytes(item.size, 0) : '—'}
                </span>
                <span className={`ct-imp-row-radio${selected ? ' is-on' : ''}`} aria-hidden="true">
                  {selected ? <IconCheck size={11} /> : null}
                </span>
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );

  const renderCatalogRows = () => (
    <ul className="ct-imp-list" role="listbox" aria-label={t('templates.ctImportCatalogAria')}>
      {catalogRows.map((item) => {
        const selected = pickedCatalog === item.template;
        const family = distroCatalogFamily(item.os || item.template);
        return (
          <li key={item.template}>
            <button
              type="button"
              role="option"
              aria-selected={selected}
              className={`ct-imp-row${selected ? ' is-selected' : ''}`}
              disabled={working}
              onClick={() => {
                setPickedCatalog(item.template);
                setError('');
              }}
              onDoubleClick={() => {
                if (!working && targetReady) {
                  setPickedCatalog(item.template);
                  importCatalogItem(item);
                }
              }}
              title={item.template}
            >
              <span className="ct-imp-row-mark" aria-hidden="true">
                {family ? <OsLogo family={family} size="table" /> : <IconTemplate size={16} />}
              </span>
              <span className="ct-imp-row-main">
                <span className="ct-imp-row-title">
                  {item.os || item.template}
                  <span className="ct-imp-row-ver">{item.version || '—'}</span>
                  {item.section ? (
                    <span className="ct-imp-row-tag">{item.section}</span>
                  ) : null}
                </span>
                <span className="ct-imp-row-sub mono">{item.template}</span>
              </span>
              <span className="ct-imp-row-side">
                <span className="ct-imp-row-size">sha512</span>
                <span className={`ct-imp-row-radio${selected ? ' is-on' : ''}`} aria-hidden="true">
                  {selected ? <IconCheck size={11} /> : null}
                </span>
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title={
        <span className="ct-imp-title">
          <span className="ct-imp-title-icon" aria-hidden="true">
            <IconUpload size={17} />
          </span>
          {t('templates.ctImportTitle')}
        </span>
      }
      description={t('templates.ctImportDesc')}
      size="lg"
      className="ct-imp-modal"
      closeOnOverlay={!working}
      closeOnEsc={!working}
      hideClose={working}
      footer={
        done ? (
          <div className="ct-imp-footer">
            <div className="ct-imp-footer-info">
              <span className="ct-imp-footer-dot is-done" aria-hidden="true" />
              <span className="ct-imp-footer-text">
                {t('templates.ctImportResultReady')} · {result?.name}
              </span>
            </div>
            <div className="ct-imp-done-actions">
              <Button
                variant="secondary"
                icon={<IconRefresh size={14} />}
                onClick={resetForAnother}
              >
                {t('templates.ctImportDoneAgain')}
              </Button>
              {onReturnCreate ? (
                <Button
                  variant="primary"
                  icon={<IconChevronLeft size={14} />}
                  onClick={() => onReturnCreate(result)}
                >
                  {t('templates.ctImportReturnCreate')}
                </Button>
              ) : null}
              {canCreateCt ? (
                <Button
                  variant={onReturnCreate ? 'secondary' : 'primary'}
                  icon={<IconPlus size={14} />}
                  onClick={() => onCreate(result)}
                >
                  {t('templates.ctImportGoCreate')}
                </Button>
              ) : null}
              <Button variant="secondary" onClick={onClose}>
                {t('templates.ctImportClose')}
              </Button>
            </div>
          </div>
        ) : error ? (
          <div className="ct-imp-footer">
            <div className="ct-imp-footer-info">
              <span className="ct-imp-footer-dot is-error" aria-hidden="true" />
              <span className="ct-imp-footer-text">
                {t('templates.ctImportFailedTitle')}
              </span>
            </div>
            <div className="ct-imp-footer-actions">
              <Button variant="secondary" onClick={handleClose}>
                {t('templates.ctImportClose')}
              </Button>
              <Button
                variant="primary"
                icon={<IconRefresh size={14} />}
                onClick={() => {
                  const retry = retryActionRef.current;
                  if (retry) retry();
                }}
                disabled={working || !retryActionRef.current}
              >
                {t('templates.ctImportRetry')}
              </Button>
            </div>
          </div>
        ) : (
          <div className="ct-imp-footer">
            <div className="ct-imp-footer-info">
              <span
                className={`ct-imp-footer-dot${targetReady ? ' is-ok' : ''}`}
                aria-hidden="true"
              />
              <span className="ct-imp-footer-text">
                {targetReady
                  ? t('templates.ctImportTargetSummary', {
                      node,
                      storage,
                    })
                  : t('templates.ctImportTargetMissing')}
              </span>
            </div>
            <div className="ct-imp-footer-actions">
              <Button variant="secondary" onClick={handleClose} disabled={working}>
                {t('common.cancel')}
              </Button>
              <Button
                variant="primary"
                icon={<IconUpload size={14} />}
                onClick={submit}
                loading={working}
                disabled={
                  working ||
                  !targetConn ||
                  !node ||
                  !storage ||
                  (source === 'distro' && !pickedDistro) ||
                  (source === 'catalog' && !pickedCatalog) ||
                  (source === 'upload' && !file) ||
                  (source === 'url' && !url.trim())
                }
              >
                {working
                  ? t('templates.ctImportBusy')
                  : source === 'distro' || source === 'catalog'
                    ? t('templates.ctImportImportSelected')
                    : t('templates.ctImportStart')}
              </Button>
            </div>
          </div>
        )
      }
    >
      <div className="ct-imp-body">
        {/* 顶部几步提示：让第一次用的人知道「先选存储 → 选来源 → 导入」 */}
        {!done ? (
          <ol className="ct-imp-steps">
            <li className={`ct-imp-step${targetReady ? ' is-done' : ' is-current'}`}>
              <span className="ct-imp-step-num" aria-hidden="true">
                {targetReady ? <IconCheck size={11} /> : 1}
              </span>
              <span className="ct-imp-step-text">
                {targetReady
                  ? t('templates.ctImportTargetReady', {
                      conn: connLabel || targetConn,
                      node,
                      storage,
                    })
                  : t('templates.ctImportStepTarget')}
              </span>
            </li>
            <li
              className={`ct-imp-step${
                working ? ' is-current' : targetReady ? ' is-current' : ''
              }`}
            >
              <span className="ct-imp-step-num" aria-hidden="true">
                {working ? <IconCheck size={11} /> : 2}
              </span>
              <span className="ct-imp-step-text">
                {working
                  ? stage === 'upload'
                    ? t('templates.ctImportStageUpload')
                    : t('templates.ctImportStageDownload')
                  : t('templates.ctImportStepSource')}
              </span>
            </li>
          </ol>
        ) : null}

        {done && result ? (
          <div className="ct-imp-success" role="status" aria-live="polite">
            <div className="ct-imp-success-head">
              <span className="ct-imp-success-mark" aria-hidden="true">
                <IconCheck size={22} />
              </span>
              <div className="ct-imp-success-text">
                <div className="ct-imp-success-title">
                  {t('templates.ctImportDoneTitle', { name: result.name })}
                </div>
                <div className="ct-imp-success-sub">
                  {t('templates.ctImportDoneTag')}
                </div>
              </div>
              <Badge variant="success" size="sm">
                {t('templates.ctImportDoneBadge')}
              </Badge>
            </div>
            <dl className="ct-imp-success-meta">
              <div>
                <dt>{t('templates.ctImportTarget')}</dt>
                <dd className="mono">
                  {resultSize
                    ? t('templates.ctImportDoneMeta', {
                        node: result.node,
                        storage: result.storage,
                        size: formatBytes(resultSize, 0),
                      })
                    : t('templates.ctImportTargetSummary', {
                        node: result.node,
                        storage: result.storage,
                      })}
                </dd>
              </div>
              <div>
                <dt>{t('templates.ctImportStorage')}</dt>
                <dd className="mono" title={result.volid}>
                  {result.volid}
                </dd>
              </div>
            </dl>
            {resultRenamedFrom && resultRenamedFrom !== result.name ? (
              <Notice tone="info" title={t('templates.ctImportRenamed')}>
                {t('templates.ctImportRenamedDesc', { name: result.name })}
              </Notice>
            ) : null}
            <div className="ct-imp-success-foot">
              <IconInfo size={12} aria-hidden="true" />
              <span>{t('templates.ctImportDoneView')}</span>
            </div>
          </div>
        ) : null}

        {error && !done ? (
          <section className="ct-imp-error-panel" role="alert">
            <Notice tone="danger" title={t('templates.ctImportFailedTitle')}>
              <div className="ct-imp-error-body">
                <div className="fw-600">{error}</div>
                {taskLog && taskLog !== error ? (
                  <div className="ct-imp-error-log mono">{taskLog}</div>
                ) : null}
                {errorIsTimeout ? (
                  <div className="ct-imp-error-timeout">
                    {t('templates.ctImportTimeoutHint')}
                  </div>
                ) : errorHint ? (
                  <div className="ct-imp-error-hint">{errorHint}</div>
                ) : null}
              </div>
              <div className="ct-imp-error-actions">
                <Button
                  size="sm"
                  variant="ghost"
                  icon={<IconTasks size={13} />}
                  onClick={() => {
                    onClose();
                    navigate('/tasks');
                  }}
                >
                  {t('templates.ctImportOpenTasks')}
                </Button>
              </div>
            </Notice>
          </section>
        ) : null}

        {conflictVisible ? (
          <Notice
            tone="warning"
            title={t('templates.ctImportOverwriteTitle')}
            action={
              <Button
                size="sm"
                variant="warning"
                onClick={() => {
                  const retry = overwriteRunRef.current;
                  overwriteRunRef.current = null;
                  setConflictName('');
                  retry?.();
                }}
              >
                {t('templates.ctImportOverwriteConfirm')}
              </Button>
            }
          >
            {t('templates.ctImportOverwriteBody', {
              storage,
              name: conflictName,
            })}
          </Notice>
        ) : null}

        {working ? (
          <section className="ct-imp-progress-panel" aria-live="polite">
            <div className="ct-imp-progress">
              <div className="ct-imp-progress-head">
                <span className="ct-imp-progress-label">
                  {statusText || t('templates.ctImportBusy')}
                </span>
                <span className="ct-imp-progress-elapsed mono">
                  {t('templates.ctImportElapsed', { time: elapsedText })}
                </span>
              </div>
              <ProgressBar
                value={progress}
                showValue={source === 'upload'}
                indeterminate={source !== 'upload' || progress >= 100}
                height={7}
                color={progress >= 100 ? 'var(--success)' : 'var(--accent)'}
              />
              <ol className="ct-imp-stage-list">
                {workingStageList.map((item) => (
                  <li key={item.key} className={`ct-imp-stage is-${item.state}`}>
                    <span className="ct-imp-stage-dot" aria-hidden="true">
                      {item.state === 'done' ? (
                        <IconCheck size={10} />
                      ) : item.state === 'active' ? (
                        <span className="ct-imp-stage-spin" />
                      ) : null}
                    </span>
                    <span className="ct-imp-stage-text">{item.label}</span>
                    <span className="ct-imp-stage-status">
                      {item.state === 'done'
                        ? t('templates.ctImportStepStatusDone')
                        : item.state === 'active'
                          ? t('templates.ctImportStepStatusActive')
                          : t('templates.ctImportStepStatusPending')}
                    </span>
                  </li>
                ))}
              </ol>
              <div className="ct-imp-hint">
                <IconInfo size={12} aria-hidden="true" />
                <span>{t('templates.ctImportSlowHint')}</span>
              </div>
            </div>
            <div className="ct-imp-working-target">
              <IconStorage size={13} aria-hidden="true" />
              <span>
                {t('templates.ctImportTargetSummary', { node, storage })}
              </span>
            </div>
          </section>
        ) : null}

        {!done && !working ? (
          <>
        {/* ---- 01 目标位置：一行三格，紧凑不占地方 ---- */}
        <section className="ct-imp-sec">
          <div className="ct-imp-sec-head">
            <span className="ct-imp-sec-title">{t('templates.ctImportTarget')}</span>
            <span className="ct-imp-sec-hint">
              {t('templates.ctImportStorageHint')}
            </span>
          </div>
          <div className="ct-imp-grid">
            <Select
              id="ct-imp-conn"
              label={t('templates.ctImportConn')}
              value={targetConn}
              disabled={working}
              onChange={(e) => {
                setTargetConn(e.target.value);
                setNode('');
                setStorage('');
                setConflictName('');
              }}
              options={
                connOptions.length
                  ? connOptions
                  : [{ label: t('templates.ctImportNoConn'), value: '' }]
              }
            />
            <Select
              id="ct-imp-node"
              label={t('templates.ctImportNode')}
              value={node}
              disabled={working || !targetConn || nodesQuery.isLoading}
              onChange={(e) => {
                setNode(e.target.value);
                setStorage('');
                setConflictName('');
              }}
              options={nodeOptions}
            />
            <Select
              id="ct-imp-storage"
              label={t('templates.ctImportStorage')}
              required
              value={storage}
              disabled={working || !node || storagesQuery.isLoading}
              onChange={(e) => {
                setStorage(e.target.value);
                setConflictName('');
              }}
              options={storageOptions}
              hint={
                storagesQuery.isLoading
                  ? t('templates.ctImportStorageLoading')
                  : vzStorages.length === 0
                    ? t('templates.ctImportStorageNone')
                    : undefined
              }
            />
          </div>
        </section>

        {/* ---- 02 来源：四张卡片一次说明白（步骤条已写明，这里不再重复标题） ---- */}
        <section className="ct-imp-sec">
          <div
            className="ct-imp-sources"
            role="tablist"
            aria-label={t('templates.ctImportSourceAria')}
          >
            {sourceOptions.map((opt) => {
              const iconInfo = CT_IMPORT_SOURCES.find((s) => s.value === opt.value);
              const Icon = iconInfo?.icon ?? IconUpload;
              const active = source === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  disabled={working}
                  className={`ct-imp-source-card${active ? ' is-active' : ''}`}
                  onClick={() => {
                    setSource(opt.value);
                    resetErrors();
                  }}
                >
                  <span className="ct-imp-source-card-icon" aria-hidden="true">
                    <Icon size={16} />
                  </span>
                  <span className="ct-imp-source-card-text">
                    <span className="ct-imp-source-card-title">{opt.label}</span>
                    <span className="ct-imp-source-card-desc">{opt.desc}</span>
                  </span>
                </button>
              );
            })}
          </div>

          {source === 'distro' ? (
            <div className="ct-imp-source">
              <div className="ct-imp-catalog-bar">
                <div className="ct-imp-search">
                  <IconSearch size={14} aria-hidden="true" />
                  <input
                    value={distroSearch}
                    onChange={(e) => setDistroSearch(e.target.value)}
                    placeholder={t('templates.ctImportDistroSearch')}
                    aria-label={t('templates.ctImportDistroSearch')}
                    disabled={working}
                  />
                </div>
                <Select
                  value={distroOs}
                  onChange={(e) => setDistroOs(e.target.value)}
                  options={distroOsOptions}
                  aria-label={t('templates.ctImportDistroOsAll')}
                  disabled={working}
                  style={{ maxWidth: 150 }}
                />
                <Button
                  variant="secondary"
                  icon={<IconRefresh size={14} />}
                  onClick={() => void reloadDistroCatalog()}
                  loading={
                    distroReloading ||
                    (distroQuery.isFetching && !distroQuery.isLoading)
                  }
                  disabled={working}
                  title={t('templates.ctImportDistroReloadHint')}
                >
                  {t('templates.ctImportDistroReload')}
                </Button>
              </div>
              <div className="ct-imp-distro-bar">
                <Checkbox
                  checked={distroDefaultOnly}
                  onChange={(e) => setDistroDefaultOnly(e.target.checked)}
                  label={t('templates.ctImportDistroDefaultOnly')}
                  disabled={working}
                />
                <span className="fs-xs text-muted">
                  {t('templates.ctImportDistroCount', { count: distroRows.length })}
                </span>
              </div>
              <div className="ct-imp-hint">
                <IconInfo size={13} aria-hidden="true" />
                <span>{t('templates.ctImportDistroHint')}</span>
              </div>
              {distroQuery.isError ? (
                <Notice tone="danger" title={t('templates.ctImportFailed')}>
                  {errorMessage(distroQuery.error)}
                </Notice>
              ) : distroQuery.isLoading ? (
                <div
                  className="ct-imp-catalog-loading"
                  role="status"
                  aria-live="polite"
                >
                  <span className="ct-imp-catalog-spinner" aria-hidden="true">
                    <Spinner size={18} />
                  </span>
                  <div className="ct-imp-catalog-loading-text">
                    <div className="ct-imp-catalog-loading-title">
                      {t('templates.ctImportDistroLoading')}
                    </div>
                    <div className="ct-imp-catalog-loading-hint">
                      {t('templates.ctImportDistroLoadingHint')}
                    </div>
                  </div>
                  <ul className="ct-imp-catalog-skeleton" aria-hidden="true">
                    {[0, 1, 2, 3, 4].map((row) => (
                      <li key={row} className="ct-imp-catalog-skeleton-row">
                        <span className="ct-imp-catalog-skeleton-mark" />
                        <span className="ct-imp-catalog-skeleton-lines">
                          <span className="ct-imp-catalog-skeleton-line is-title" />
                          <span className="ct-imp-catalog-skeleton-line" />
                        </span>
                        <span className="ct-imp-catalog-skeleton-size" />
                      </li>
                    ))}
                  </ul>
                </div>
              ) : distroRows.length === 0 ? (
                <div className="ct-imp-catalog-empty">
                  <div>{t('templates.ctImportDistroEmpty')}</div>
                  <div className="fs-xs text-muted mt-8">
                    {t('templates.ctImportDistroEmptyHint')}
                  </div>
                </div>
              ) : (
                <div className="ct-imp-list-wrap">
                  {renderDistroRows()}
                  <div className="ct-imp-list-foot">
                    <IconInfo size={12} aria-hidden="true" />
                    <span>{t('templates.ctImportPickHint')}</span>
                  </div>
                </div>
              )}
            </div>
          ) : null}

          {source === 'catalog' ? (
            <div className="ct-imp-source">
              <div className="ct-imp-catalog-bar">
                <div className="ct-imp-search">
                  <IconSearch size={14} aria-hidden="true" />
                  <input
                    value={catalogSearch}
                    onChange={(e) => setCatalogSearch(e.target.value)}
                    placeholder={t('templates.ctImportCatalogSearch')}
                    aria-label={t('templates.ctImportCatalogSearch')}
                    disabled={working}
                  />
                </div>
                <Button
                  variant="secondary"
                  icon={<IconRefresh size={14} />}
                  onClick={() => void catalogQuery.refetch()}
                  loading={catalogQuery.isFetching && !catalogQuery.isLoading}
                  disabled={!node || working}
                >
                  {t('templates.ctImportCatalogLoad')}
                </Button>
              </div>
              <div className="ct-imp-hint">
                <IconInfo size={13} aria-hidden="true" />
                <span>{t('templates.ctImportCatalogHint')}</span>
              </div>
              {catalogQuery.isError ? (
                <Notice tone="danger" title={t('templates.ctImportFailed')}>
                  {errorMessage(catalogQuery.error)}
                </Notice>
              ) : catalogQuery.isLoading ? (
                <div className="ct-imp-catalog-empty">
                  {t('templates.ctImportCatalogLoading')}
                </div>
              ) : catalogRows.length === 0 ? (
                <div className="ct-imp-catalog-empty">
                  <div>{t('templates.ctImportCatalogEmpty')}</div>
                  <div className="fs-xs text-muted mt-8">
                    {t('templates.ctImportCatalogEmptyHint')}
                  </div>
                </div>
              ) : (
                <div className="ct-imp-list-wrap">
                  {renderCatalogRows()}
                  <div className="ct-imp-list-foot">
                    <IconInfo size={12} aria-hidden="true" />
                    <span>{t('templates.ctImportPickHint')}</span>
                  </div>
                </div>
              )}
            </div>
          ) : null}

          {source === 'url' ? (
            <div className="ct-imp-source">
              <Input
                id="ct-imp-url"
                label={t('templates.ctImportUrl')}
                required
                value={url}
                disabled={working}
                onChange={(e) => {
                  setUrl(e.target.value);
                  setUrlName('');
                  setUrlError('');
                }}
                placeholder={t('templates.ctImportUrlPlaceholder')}
                hint={t('templates.ctImportUrlHint')}
                error={urlError || undefined}
              />
              <div className="ct-imp-grid is-2">
                <Input
                  id="ct-imp-filename"
                  label={t('templates.ctImportFilename')}
                  value={urlName}
                  disabled={working}
                  onChange={(e) => setUrlName(e.target.value)}
                  placeholder={
                    normalizedUrlName || t('templates.ctImportFilenamePlaceholder')
                  }
                  hint={t('templates.ctImportFilenameHint')}
                />
                <div className="ct-imp-checksum">
                  <Input
                    id="ct-imp-checksum"
                    label={t('templates.ctImportChecksum')}
                    value={checksum}
                    disabled={working}
                    mono
                    onChange={(e) => setChecksum(e.target.value)}
                  />
                  <Select
                    id="ct-imp-checksum-algo"
                    label={t('templates.ctImportChecksumAlgorithm')}
                    value={checksumAlgo}
                    disabled={working || !checksum.trim()}
                    onChange={(e) => setChecksumAlgo(e.target.value)}
                    options={[
                      { label: t('templates.ctImportChecksumAlgoAuto'), value: '' },
                      { label: 'md5', value: 'md5' },
                      { label: 'sha1', value: 'sha1' },
                      { label: 'sha256', value: 'sha256' },
                      { label: 'sha512', value: 'sha512' },
                    ]}
                  />
                </div>
              </div>
            </div>
          ) : null}

          {source === 'upload' ? (
            <div className="ct-imp-source">
              <div
                className={`ct-imp-drop${dragover ? ' is-dragover' : ''}${working ? ' is-disabled' : ''}${file ? ' has-file' : ''}`}
                onClick={() => {
                  if (!working) fileRef.current?.click();
                }}
                onDragOver={(e) => {
                  e.preventDefault();
                  if (!working) setDragover(true);
                }}
                onDragLeave={() => setDragover(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setDragover(false);
                  if (!working) void pickFile(e.dataTransfer.files?.[0]);
                }}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    if (!working) fileRef.current?.click();
                  }
                }}
                aria-label={t('templates.ctImportPickFileAria')}
              >
                <span className="ct-imp-drop-icon" aria-hidden="true">
                  {file ? <IconCheck size={22} /> : <IconUpload size={22} />}
                </span>
                <div className="ct-imp-drop-text">
                  {file ? (
                    <>
                      <div className="ct-imp-drop-name">{file.name}</div>
                      <div className="ct-imp-drop-meta">
                        {formatBytes(file.size)} ·{' '}
                        {t('templates.ctImportDrop')}
                      </div>
                    </>
                  ) : (
                    <>
                      <div className="ct-imp-drop-title">
                        {t('templates.ctImportDrop')}
                      </div>
                      <div className="ct-imp-drop-meta">
                        {t('templates.ctImportFormats', {
                          formats: VZTMPL_ACCEPT,
                        })}
                      </div>
                    </>
                  )}
                </div>
                <span className="ct-imp-drop-action">
                  {t('templates.ctImportPickFileAria')}
                </span>
                <input
                  ref={fileRef}
                  type="file"
                  hidden
                  accept={VZTMPL_ACCEPT}
                  disabled={working}
                  onChange={(e) => void pickFile(e.target.files?.[0])}
                />
              </div>
              {fileError ? (
                <div className="field-message field-message-error" role="alert">
                  {fileError}
                </div>
              ) : null}
              {file && file.size > 4 * 1024 ** 3 ? (
                <Notice tone="warning">
                  {t('templates.ctImportFileTooBig', {
                    size: formatBytes(file.size),
                  })}
                </Notice>
              ) : null}
            </div>
          ) : null}

        </section>
          </>
        ) : null}
      </div>
    </Modal>
  );
}

function ConvertForm({
  vms,
  busy,
  onSubmit,
  selected: controlledSelected,
  onSelect,
  showSubmit = true,
}: {
  vms: VmSummary[];
  busy: boolean;
  onSubmit: (vm: VmSummary) => void | Promise<void>;
  /** 受控选中值（形如 node:vmid:type）。不传则由表单自己维护 */
  selected?: string;
  onSelect?: (value: string) => void;
  /** 是否在表单内渲染提交按钮（向导里提交放到弹窗底部操作区） */
  showSubmit?: boolean;
}) {
  const t = useT();
  const [innerSelected, setInnerSelected] = useState('');
  const selected = controlledSelected ?? innerSelected;
  const setSelected = onSelect ?? setInnerSelected;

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
        error={
          !target && selected && vms.length > 0
            ? t('templates.convertTargetGone')
            : undefined
        }
        hint={
          vms.length === 0
            ? t('templates.convertNone')
            : t('templates.convertHint')
        }
      />

      <Notice tone="warning" title={t('templates.convertNoticeTitle')}>
        {t('templates.convertNoticeBody')}
      </Notice>

      {showSubmit ? (
        <Button
          variant="danger"
          onClick={() => target && void onSubmit(target)}
          disabled={!target || busy}
          loading={busy}
          block
        >
          {t('templates.convertSubmit')}
        </Button>
      ) : null}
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
   自动制作模板：步骤进度面板（常驻模板页顶部）
   --------------------------------------------------------------------------- */

const BUILD_STEP_LABEL: Record<string, MessageKey> = {
  image: 'templates.buildStep.image',
  download: 'templates.buildStep.download',
  create: 'templates.buildStep.create',
  resize: 'templates.buildStep.resize',
  start: 'templates.buildStep.start',
  ready: 'templates.buildStep.ready',
  agent: 'templates.buildStep.agent',
  init: 'templates.buildStep.init',
  verify: 'templates.buildStep.verify',
  cleanup: 'templates.buildStep.cleanup',
  template: 'templates.buildStep.template',
  delete_image: 'templates.buildStep.delete_image',
};

function buildStepLabel(t: TFunc, item: TemplateBuildPlanStep): string {
  const key = BUILD_STEP_LABEL[item.key];
  return key ? t(key) : item.step;
}

function buildStatusLabel(t: TFunc, job: TemplateBuildJob): string {
  if (job.status === 'success') return t('templates.autoBuildSuccess');
  if (job.status === 'failed') return t('templates.autoBuildFailed');
  if (job.status === 'cancelled') return t('templates.autoBuildCancelled');
  if (job.cancel_requested) return t('templates.autoBuildStopping');
  const running = (job.plan ?? []).find((item) => item.status === 'running');
  return (
    (running && buildStepLabel(t, running)) ||
    job.stage ||
    t('templates.autoBuildRunning')
  );
}

function TemplateBuildDialog({
  job,
  stopBusy,
  onOpenHistory,
  onStop,
  onClose,
}: {
  job: TemplateBuildJob | null;
  stopBusy: boolean;
  onOpenHistory: () => void;
  onStop: () => void;
  onClose: () => void;
}) {
  const t = useT();
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!job || job.status !== 'running') return undefined;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [job?.id, job?.status]);
  if (!job) return null;
  const elapsed = Math.max(
    0,
    (job.finished || now) - (job.started_at || job.created),
  );
  const plan: TemplateBuildPlanStep[] = job.plan ?? [];
  const total = plan.length;
  const settled = plan.filter((item) =>
    ['done', 'warn', 'failed', 'skipped', 'cancelled'].includes(item.status),
  ).length;
  const pct = total ? Math.round((settled / total) * 100) : 0;
  const failed = plan.find((item) => item.status === 'failed');
  const statusText = buildStatusLabel(t, job);
  return (
    <Modal
      open={Boolean(job)}
      onClose={onClose}
      title={
        <span className="ct-imp-title">
          <span className="ct-imp-title-icon" aria-hidden="true">
            <IconTemplate size={17} />
          </span>
          {t('templates.autoBuildProgress')}
        </span>
      }
      description={t('templates.autoBuildDialogDesc', {
        name: job.name,
        vmid: String(job.vmid || '—'),
        node: job.node,
        storage: job.storage,
      })}
      size="lg"
      className="ct-imp-modal tpl-build-modal"
      footer={
        <div className="ct-imp-footer">
          <div className="ct-imp-footer-info">
            <span
              className={`ct-imp-footer-dot${
                job.status === 'success'
                  ? ' is-done'
                  : job.status === 'failed' || job.status === 'cancelled'
                    ? ' is-error'
                    : ''
              }`}
              aria-hidden="true"
            />
            <span className="ct-imp-footer-text">
              {statusText} · {t('templates.autoBuildElapsed', { time: formatUptime(elapsed) })}
            </span>
          </div>
          <div className="ct-imp-footer-actions">
            <Button
              variant="secondary"
              icon={<IconClock size={14} />}
              onClick={onOpenHistory}
            >
              {t('templates.autoBuildHistory')}
            </Button>
            {job.status === 'running' ? (
              <Button
                variant="danger"
                icon={<IconStop size={14} />}
                onClick={onStop}
                loading={stopBusy || Boolean(job.cancel_requested)}
                disabled={stopBusy || Boolean(job.cancel_requested)}
              >
                {job.cancel_requested
                  ? t('templates.autoBuildStopping')
                  : t('templates.autoBuildStop')}
              </Button>
            ) : null}
            <Button variant="secondary" onClick={onClose}>
              {t('templates.autoBuildDismiss')}
            </Button>
          </div>
        </div>
      }
    >
      <div className="tpl-build-modal-body">
        <section
          className={`tpl-build${job.status === 'failed' ? ' is-failed' : ''}${
            job.status === 'cancelled' ? ' is-cancelled' : ''
          }`}
        >
          <div className="tpl-build-sub">
            <span className={`tpl-build-status is-${job.status}`}>
              {statusText}
            </span>
            {job.status === 'running'
              ? t('templates.autoBuildJobDesc', { done: settled, total })
              : t('templates.autoBuildJob', { name: job.name })}
            <span className="tpl-build-elapsed">
              <IconClock size={12} aria-hidden="true" />
              {t('templates.autoBuildElapsed', { time: formatUptime(elapsed) })}
            </span>
          </div>

          {/* 进度条只读作业状态：成功=绿、失败=红、进行中=主题色（不用使用率取色，
              否则 100% 反而会被渲染成红色） */}
          <ProgressBar
            value={job.status === 'success' ? 100 : pct}
            height={6}
            color={
              job.status === 'failed'
                ? 'var(--danger)'
                : job.status === 'success'
                  ? 'var(--success)'
                  : job.status === 'cancelled'
                    ? 'var(--text-muted)'
                    : 'var(--accent)'
            }
            showValue={job.status !== 'failed' && job.status !== 'cancelled'}
            label={
              job.status === 'failed'
                ? failed
                  ? `${buildStepLabel(t, failed)} · ${t('templates.autoBuildStepFailed')}`
                  : t('templates.autoBuildFailed')
                : job.status === 'cancelled'
                  ? t('templates.autoBuildCancelled')
                  : undefined
            }
          />

          {job.status === 'failed' && job.detail ? (
            <Notice tone="danger" title={t('templates.autoBuildFailed')}>
              {job.detail}
            </Notice>
          ) : null}

          <ol className="tpl-build-steps">
            {plan.map((item) => {
              const label = buildStepLabel(t, item);
              const statusLabel =
                item.status === 'running'
                  ? t('templates.autoBuildStepRunning')
                  : item.status === 'done'
                    ? t('templates.autoBuildStepDone')
                    : item.status === 'failed'
                      ? t('templates.autoBuildStepFailed')
                      : item.status === 'cancelled'
                        ? t('templates.autoBuildStepCancelled')
                        : item.status === 'skipped'
                          ? t('templates.autoBuildStepSkipped')
                          : item.status === 'warn'
                            ? t('templates.autoBuildStepWarn')
                            : t('templates.autoBuildStepPending');
              return (
                <li
                  key={item.key}
                  className={`tpl-build-step is-${item.status}`}
                  aria-current={item.status === 'running' ? 'step' : undefined}
                >
                  <span className="tpl-build-step-icon" aria-hidden="true">
                    {item.status === 'done' ? (
                      <IconCheck size={13} />
                    ) : item.status === 'failed' ? (
                      <IconClose size={13} />
                    ) : item.status === 'cancelled' ? (
                      <IconStop size={11} />
                    ) : item.status === 'running' ? (
                      <span className="tpl-build-spin" />
                    ) : item.status === 'warn' ? (
                      <IconAlert size={13} />
                    ) : (
                      <span className="tpl-build-dot" />
                    )}
                  </span>
                  <span className="tpl-build-step-name">{label}</span>
                  <span className="tpl-build-step-status">{statusLabel}</span>
                  <span className="tpl-build-step-detail" title={item.detail || ''}>
                    {item.detail || ''}
                  </span>
                </li>
              );
            })}
          </ol>

          {!plan.length ? (
            <div className="fs-xs text-muted">{t('templates.autoBuildNoSteps')}</div>
          ) : null}
        </section>
      </div>
    </Modal>
  );
}

/* 模板制作记录弹窗：所有作业统一收在这里（运行中 / 已完成 / 失败 / 已停止） */
function TemplateBuildHistoryModal({
  open,
  jobs,
  activeJobId,
  onClose,
  onSelect,
  onStop,
}: {
  open: boolean;
  jobs: TemplateBuildJob[];
  activeJobId: string;
  onClose: () => void;
  onSelect: (id: string) => void;
  onStop: (job: TemplateBuildJob) => void;
}) {
  const t = useT();
  const [filter, setFilter] = useState<'all' | 'running' | 'finished'>('all');
  const rows = useMemo(() => {
    if (filter === 'running') return jobs.filter((j) => j.status === 'running');
    if (filter === 'finished') return jobs.filter((j) => j.status !== 'running');
    return jobs;
  }, [jobs, filter]);
  const runningCount = jobs.filter((j) => j.status === 'running').length;
  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('templates.autoBuildHistoryTitle')}
      description={t('templates.autoBuildHistoryDesc', { count: jobs.length })}
      size="lg"
      className="tpl-history-modal"
      footer={
        <Button variant="secondary" onClick={onClose}>
          {t('templates.close')}
        </Button>
      }
    >
      <div className="tpl-history-toolbar">
        <SegmentedControl<'all' | 'running' | 'finished'>
          value={filter}
          onChange={setFilter}
          ariaLabel={t('templates.autoBuildHistoryFilterAria')}
          options={[
            {
              label: t('templates.autoBuildHistoryAll', { count: jobs.length }),
              value: 'all',
            },
            {
              label: t('templates.autoBuildHistoryRunningTab', {
                count: runningCount,
              }),
              value: 'running',
            },
            {
              label: t('templates.autoBuildHistoryFinishedTab', {
                count: jobs.length - runningCount,
              }),
              value: 'finished',
            },
          ]}
        />
      </div>
      {rows.length === 0 ? (
        <EmptyState
          icon={<IconClock size={22} />}
          title={t('templates.autoBuildHistoryEmpty')}
          description={t('templates.autoBuildHistoryEmptyDesc')}
        />
      ) : (
        <ul className="tpl-history-list">
          {rows.map((item) => {
            const plan = item.plan ?? [];
            const done = plan.filter((p) =>
              ['done', 'warn'].includes(p.status),
            ).length;
            const started = item.started_at || item.created;
            const duration = Math.max(
              0,
              (item.finished || Date.now() / 1000) - started,
            );
            const isRunning = item.status === 'running';
            return (
              <li
                key={item.id}
                className={`tpl-history-item is-${item.status}${
                  item.id === activeJobId ? ' is-active' : ''
                }`}
              >
                <div className="tpl-history-main">
                  <div className="tpl-history-title">
                    <span className="tpl-history-name">{item.name}</span>
                    <span className={`tpl-build-status is-${item.status}`}>
                      {buildStatusLabel(t, item)}
                    </span>
                  </div>
                  <div className="tpl-history-meta">
                    <span>VMID {item.vmid || '—'}</span>
                    <span>
                      {item.node}/{item.storage}
                    </span>
                    <span>
                      {t('templates.autoBuildJobDesc', {
                        done,
                        total: plan.length,
                      })}
                    </span>
                    <span>
                      {formatDateTime(started)}
                    </span>
                    <span>
                      {t('templates.autoBuildElapsed', {
                        time: formatUptime(duration),
                      })}
                    </span>
                  </div>
                  {item.detail ? (
                    <div className="tpl-history-detail">{item.detail}</div>
                  ) : null}
                </div>
                <div className="tpl-history-actions">
                  {isRunning ? (
                    <Button
                      size="sm"
                      variant="danger"
                      icon={<IconStop size={13} />}
                      onClick={() => onStop(item)}
                    >
                      {t('templates.autoBuildStop')}
                    </Button>
                  ) : null}
                  <Button
                    size="sm"
                    variant={item.id === activeJobId ? 'primary' : 'secondary'}
                    onClick={() => onSelect(item.id)}
                  >
                    {t('templates.autoBuildHistoryView')}
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   创建模板向导（模式 A / 模式 B）

   弹窗结构固定为三段：标题区（Modal 头部）→ 表单内容区（可滚动）→ 操作区
   （底部粘性页脚）。内容区按「模式 → 基础信息 → 镜像来源 → 规格 →
   Cloud-Init」分区，每区带序号与标题；字段统一走两列 / 三列网格，窄屏收起
   为单列。
   --------------------------------------------------------------------------- */

type CreateMode = 'image' | 'convert';
type ImageSource = 'existing' | 'download';

function TemplateCreateWizard({
  open,
  onClose,
  onCreated,
  candidates,
  busy,
  onConvert,
  preset,
  onPresetConsumed,
  onAutoBuild,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => void;
  /** 「从现有 VM 转换」页签的候选：非模板的虚拟机与容器 */
  candidates: VmSummary[];
  busy: boolean;
  onConvert: (vm: VmSummary) => void | Promise<void>;
  /** 从最佳实践卡片带进来的镜像与通道：打开时填进下载地址并建议名称 / 默认用户 */
  preset?: { entry: CloudImageEntry; source: CloudImageSource } | null;
  onPresetConsumed?: () => void;
  /** 自动制作模板作业已提交：交给父级展示进度 */
  onAutoBuild?: (job: TemplateBuildJob) => void;
}) {
  const t = useT();
  const toast = useToast();
  const { hasPermission } = useAuth();
  /* 新建 / 导入模板属于模板管理 */
  const canManage = hasPermission('template.manage');
  /* 「从链接下载镜像」会往存储里写文件，要的是 storage.manage（另一把钥匙） */
  const canManageStorage = hasPermission('storage.manage');

  const [mode, setMode] = useState<CreateMode>('image');
  /* 默认「从链接下载镜像」；没有 storage.manage 权限的账号看不到这个页签，回落到已有镜像 */
  const [source, setSource] = useState<ImageSource>(
    canManageStorage ? 'download' : 'existing',
  );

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
  /** 用户是否手改过 VMID：没改过就只是向导预填的建议号，后端可在占用时自动换号 */
  const [vmidEdited, setVmidEdited] = useState(false);
  const [name, setName] = useState('');
  const [ostype, setOstype] = useState('l26');
  const [cpuType, setCpuType] = useState('host');
  const [cores, setCores] = useState(1);
  const [memory, setMemory] = useState(2048);
  /** 内存气球的最低保留量（MB）。空 = 不下发（PVE 默认按整份内存，不回收） */
  const [balloon, setBalloon] = useState('');
  const [diskStorage, setDiskStorage] = useState('');
  const [diskSize, setDiskSize] = useState(20);
  const [bridge, setBridge] = useState('vmbr0');
  const [ciUser, setCiUser] = useState('');
  /** 用户手动改过默认用户名后，不再按所选镜像自动覆盖 */
  const [ciUserEdited, setCiUserEdited] = useState(false);
  const [sshKey, setSshKey] = useState('');
  const [imageVolId, setImageVolId] = useState('');
  /** 从链接下载镜像：链接、落点存储（只列 import 内容的池） */
  const [dlUrl, setDlUrl] = useState('');
  /** 「常用官方镜像」当前选中的条目 id；手改地址后回到空（不再是原样预设） */
  const [presetId, setPresetId] = useState('');
  const [dlStorage, setDlStorage] = useState('');
  const [deleteImage, setDeleteImage] = useState(false);
  const [autoBuilding, setAutoBuilding] = useState(false);
  const [tags, setTags] = useState('template');
  /** 转换页签的选中项 */
  const [convertSel, setConvertSel] = useState('');
  /** 点过提交后展开全部校验；字段失焦后只露出该字段的错误 */
  const [attempted, setAttempted] = useState(false);
  const [touched, setTouched] = useState<Record<string, boolean>>({});
  const [submitError, setSubmitError] = useState('');

  /* 向导里的预设下拉同样按全局通道偏好取链接（与「最佳实践」弹窗一致） */
  const [channelPref] = useState<CloudChannelPref>(() => readChannelPref());
  const [presetSourceLabel, setPresetSourceLabel] = useState('');

  const applyCloudPreset = (id: string) => {
    setPresetId(id);
    const entry = CLOUD_IMAGES.find((item) => item.id === id);
    if (!entry) return;
    const source = pickSource(entry, channelPref);
    setPresetSourceLabel(source.label);
    setDlUrl(source.url);
    setName((current) => current.trim() || `tmpl-${entry.id}`);
    if (!ciUserEdited) setCiUser(entry.ciUser);
    setDeleteImage(true);
  };

  const touch = (key: string) =>
    setTouched((prev) => (prev[key] ? prev : { ...prev, [key]: true }));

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
    setVmidEdited(false);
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
    enabled: open && Boolean(node) && source === 'existing',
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

  /* 初始化默认值：每次打开都是一张干净的表单，不残留上次填写的内容 */
  useEffect(() => {
    if (!open) return;
    setMode('image');
    setSource(canManageStorage ? 'download' : 'existing');
    setNode('');
    setVmid('');
    setVmidEdited(false);
    setName('');
    setOstype('l26');
    setCpuType('host');
    setCores(1);
    setMemory(2048);
    setBalloon('');
    setDiskStorage('');
    setDiskSize(20);
    setBridge('vmbr0');
    setImageVolId('');
    setSshKey('');
    setDlUrl('');
    setPresetId('');
    setDlStorage('');
    setDeleteImage(false);
    setTags('template');
    setCiUser('');
    setCiUserEdited(false);
    setConvertSel('');
    setAttempted(false);
    setTouched({});
    setSubmitError('');
    setAutoBuilding(false);
  }, [open]);

  /* 应用预置的官方镜像：只在向导打开且带了 preset 时执行一次。
     名称 / 默认用户只在用户还没改过（等于默认值或空）时填入，避免覆盖手填内容。 */
  useEffect(() => {
    if (!open || !preset) return;
    setMode('image');
    setSource('download');
    setDlUrl(preset.source.url);
    setPresetSourceLabel(preset.source.label);
    setPresetId(preset.entry.id);
    setName((current) => current.trim() || `tmpl-${preset.entry.id}`);
    if (!ciUserEdited) setCiUser(preset.entry.ciUser);
    setDeleteImage(true);
    onPresetConsumed?.();
  }, [open, preset, onPresetConsumed]);

  /* 选已有镜像或手贴下载地址时，按镜像名推断默认用户名；官方预设下拉有更准确
     的 ciUser 字段，由 applyCloudPreset 直接写入。用户手动改过之后不再自动覆盖。 */
  useEffect(() => {
    if (!open || ciUserEdited) return;
    const candidate =
      source === 'existing'
        ? imageVolId
        : presetId
          ? (CLOUD_IMAGES.find((item) => item.id === presetId)?.ciUser ?? '')
          : dlUrl;
    if (!candidate) return;
    const guessed = guessCiUser(candidate);
    if (guessed) setCiUser(guessed);
  }, [open, source, imageVolId, dlUrl, presetId, ciUserEdited]);

  useEffect(() => {
    if (!open) return;
    /* 建议号只在用户没手改时跟着刷新：nextid 查询缓存里可能还是上一次的号，
       重开向导时会先回显旧值再拿到新值，不能因为「已经有值」就不更新。 */
    if (!vmidEdited && nextIdQuery.data) {
      setVmid(String(nextIdQuery.data.vmid));
    }
    setNode((n) => {
      if (n) return n;
      const list = nodesQuery.data ?? [];
      const online = list.find((x) => x.status === 'online');
      return online?.node ?? list[0]?.node ?? '';
    });
  }, [open, nextIdQuery.data, nodesQuery.data, vmidEdited]);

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

  /* 选定节点后帮用户预选第一块可用存储（只做一次，用户手动清空后不再抢回来） */
  const autoStorageFor = useRef('');
  useEffect(() => {
    if (!open || !node) return;
    const key = `${targetConn}/${node}`;
    if (autoStorageFor.current === key) return;
    const hasDisk = diskStorageOptions.length > 1;
    const hasImport = importStorageOptions.length > 1;
    if (!hasDisk && !hasImport) return;
    if (hasDisk && !diskStorage) setDiskStorage(diskStorageOptions[1].value);
    if (hasImport && !dlStorage) setDlStorage(importStorageOptions[1].value);
    autoStorageFor.current = key;
  }, [
    open,
    node,
    targetConn,
    diskStorage,
    dlStorage,
    diskStorageOptions,
    importStorageOptions,
  ]);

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

  /* ---- 校验：一个字段一个错误文案，失焦 / 提交后再展示，不在打开时就满屏红字 ---- */
  const trimmedName = name.trim();
  const idNum = Number(vmid);
  const vmidError = !vmid
    ? t('templates.wizVmidRequired')
    : !Number.isInteger(idNum) || idNum < 100 || idNum > 999999999
      ? t('templates.vmidRule')
      : undefined;
  const nameError = !trimmedName
    ? t('templates.wizNameRequired')
    : !isValidGuestName(trimmedName)
      ? t('templates.wizNameInvalid', {
          name: trimmedName,
          suggestion: suggestGuestName(trimmedName, `tmpl-${idNum || 100}`),
        })
      : undefined;
  const coresError =
    !Number.isInteger(cores) || cores < 1 || cores > 128
      ? t('templates.wizCoresRule')
      : undefined;
  const memoryError =
    !Number.isInteger(memory) || memory < 512
      ? t('templates.wizMemoryRule')
      : undefined;
  const balloonNum = Number(balloon);
  const balloonError = balloon.trim()
    ? !Number.isInteger(balloonNum) ||
      balloonNum < 128 ||
      balloonNum >= memory
      ? t('templates.wizBalloonRule')
      : undefined
    : undefined;
  const diskSizeError =
    !Number.isInteger(diskSize) || diskSize < 1 || diskSize > 4096
      ? t('templates.wizDiskSizeRule')
      : undefined;
  const ciUserError =
    !ciUser.trim() || !/^[a-z_][a-z0-9_-]{0,31}$/.test(ciUser.trim())
      ? t('templates.wizCiUserRule')
      : undefined;

  const urlText = dlUrl.trim();
  let urlError: string | undefined;
  if (source === 'download') {
    if (!urlText) {
      urlError = t('templates.wizUrlRequired');
    } else if (!/^https?:\/\//i.test(urlText)) {
      urlError = t('templates.wizUrlInvalid');
    } else {
      let file = '';
      try {
        file = decodeURIComponent(
          new URL(urlText).pathname.split('/').pop() || '',
        ).toLowerCase();
      } catch {
        file = '';
      }
      if (!file) {
        urlError = t('templates.wizUrlInvalid');
      } else if (/\.(gz|xz|bz2|zip|zst|7z|tar)$/.test(file)) {
        urlError = t('templates.wizUrlArchive');
      } else if (
        !/\.(qcow2|qed|raw|vmdk|vdi|vpc|img|ova)$/.test(file)
      ) {
        urlError = t('templates.wizUrlExt');
      }
    }
  }

  const errors = {
    conn: targetConn ? undefined : t('templates.wizConnRequired'),
    node: node ? undefined : t('templates.wizNodeRequired'),
    name: nameError,
    vmid: vmidError,
    image:
      source === 'existing' && !imageVolId
        ? t('templates.wizImageRequired')
        : undefined,
    dlStorage:
      source === 'download' && !dlStorage
        ? t('templates.wizDlStorageRequired')
        : undefined,
    dlUrl: source === 'download' ? urlError : undefined,
    cores: coresError,
    memory: memoryError,
    balloon: balloonError,
    diskStorage: diskStorage ? undefined : t('templates.wizDiskStorageRequired'),
    diskSize: diskSizeError,
    bridge: bridge ? undefined : t('templates.wizBridgeRequired'),
    ciUser: ciUserError,
  };
  const errorOrder: Array<keyof typeof errors> = [
    'conn',
    'node',
    'name',
    'vmid',
    'image',
    'dlUrl',
    'dlStorage',
    'cores',
    'memory',
    'balloon',
    'diskStorage',
    'diskSize',
    'bridge',
    'ciUser',
  ];
  const firstError = errorOrder.find((key) => errors[key]);
  const errorCount = errorOrder.filter((key) => errors[key]).length;
  /* 某个字段此刻是否展示它的错误：失焦过 / 点过提交 */
  const showFieldError = (key: keyof typeof errors): string | undefined =>
    attempted || touched[key] ? errors[key] : undefined;

  /* 转换页签的目标与校验 */
  const convertTarget = useMemo(() => {
    if (!convertSel) return undefined;
    const [nodeName, idText, type] = convertSel.split(':');
    const id = Number(idText);
    return candidates.find(
      (v) => v.node === nodeName && v.vmid === id && (v.type ?? 'qemu') === type,
    );
  }, [convertSel, candidates]);

  /* 提交期间禁止关闭（避免用户以为已经取消，后台作业却仍在执行） */
  const submitting = autoBuilding || busy;
  const handleClose = () => {
    if (submitting) return;
    onClose();
  };

  /* ---- 自动制作：一条后台作业走完全流程，进度面板在模板页顶部 ---- */
  const submitAutoBuild = async () => {
    if (submitting) return;
    setAttempted(true);
    setSubmitError('');
    if (firstError) {
      toast.warning(
        t('templates.wizIncomplete'),
        t('templates.wizFixErrors', { count: errorCount }),
      );
      window.requestAnimationFrame(() => {
        const el = document.getElementById(`tpl-wiz-${firstError}`);
        if (el) {
          el.scrollIntoView({ block: 'center', behavior: 'smooth' });
          (el as HTMLElement).focus({ preventScroll: true });
        }
      });
      return;
    }
    setAutoBuilding(true);
    try {
      const res = await templatesApi.autoBuild({
        node,
        vmid: idNum,
        vmid_auto: !vmidEdited,
        name: trimmedName,
        storage: diskStorage,
        image_storage: source === 'download' ? dlStorage : undefined,
        image: source === 'existing' ? imageVolId : undefined,
        url: source === 'download' ? urlText : undefined,
        disk_size: diskSize,
        cores,
        memory,
        ostype,
        cpu_type: cpuType,
        balloon: balloon.trim() ? balloonNum : undefined,
        bridge,
        ci_user: ciUser.trim(),
        ssh_keys: sshKey.trim() || undefined,
        tags: tags.trim() || undefined,
        description: t('templates.wizDesc'),
        deleteImage: source === 'download' ? deleteImage : false,
      });
      onAutoBuild?.(res.job);
      onCreated();
      onClose();
      toast.success(
        t('templates.autoBuildStarted'),
        t('templates.autoBuildStartedDesc'),
      );
    } catch (err) {
      const msg = errorMessage(err);
      setSubmitError(msg);
      toast.error(t('templates.autoBuildFailed'), msg);
    } finally {
      setAutoBuilding(false);
    }
  };

  const submitConvert = async () => {
    if (submitting || !convertTarget) return;
    await onConvert(convertTarget);
  };

  const submitDisabled = submitting || !canManage;

  const summary = (
    <div className="tpl-wiz-summary" aria-live="polite">
      {mode === 'image' ? (
        <>
          <span className="tpl-wiz-summary-chip">
            <IconCloud size={12} aria-hidden="true" />
            {node || t('templates.wizSummaryNoNode')}
          </span>
          <span className="tpl-wiz-summary-chip">
            VMID {vmid || '—'}
          </span>
          <span className="tpl-wiz-summary-chip">
            {trimmedName || t('templates.wizSummaryNoName')}
          </span>
          {source === 'download' ? (
            <span className="tpl-wiz-summary-chip is-accent">
              <IconDownload size={12} aria-hidden="true" />
              {t('templates.wizSourceDownload')}
            </span>
          ) : null}
        </>
      ) : (
        <span className="tpl-wiz-summary-chip">
          <IconVm size={12} aria-hidden="true" />
          {convertTarget
            ? `${convertTarget.name || convertTarget.vmid} · ${convertTarget.vmid} @ ${convertTarget.node}`
            : t('templates.convertPick')}
        </span>
      )}
    </div>
  );

  return (
    <Modal
      open={open}
      onClose={handleClose}
      className="tpl-wiz-modal"
      closeOnEsc={!submitting}
      closeOnOverlay={!submitting}
      title={
        <span className="tpl-wiz-title">
          <span className="tpl-wiz-title-icon" aria-hidden="true">
            <IconTemplate size={18} />
          </span>
          {t('templates.createTitle')}
        </span>
      }
      description={t('templates.createDesc')}
      size="xl"
      footer={
        <div className="tpl-wiz-footer">
          {summary}
          <div className="tpl-wiz-actions">
            <Button
              variant="secondary"
              onClick={handleClose}
              disabled={submitting}
            >
              {t('common.cancel')}
            </Button>
            {mode === 'image' ? (
              <Button
                variant="primary"
                icon={<IconSparkle size={15} />}
                onClick={() => void submitAutoBuild()}
                loading={autoBuilding}
                disabled={submitDisabled}
                title={t('templates.autoBuildHint')}
              >
                {autoBuilding
                  ? t('templates.wizSubmitting')
                  : t('templates.autoBuildStart')}
              </Button>
            ) : (
              <Button
                variant="danger"
                onClick={() => void submitConvert()}
                loading={busy}
                disabled={!convertTarget || busy}
                title={t('templates.convertHint')}
              >
                {t('templates.convertSubmit')}
              </Button>
            )}
          </div>
        </div>
      }
    >
      <div className="tpl-wiz-body">
        {!canManage ? (
          <div className="tpl-wiz-strip">
            <Notice tone="warning" title={t('templates.wizNoPermTitle')}>
              {t('templates.wizNoPermBody')}
            </Notice>
          </div>
        ) : null}

        {/* 模式切换：两张卡片，各自带一句说明 */}
        <div
          className="tpl-wiz-modes"
          role="tablist"
          aria-label={t('templates.modeAria')}
        >
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'image'}
            className={`tpl-wiz-mode${mode === 'image' ? ' is-active' : ''}`}
            onClick={() => setMode('image')}
          >
            <span className="tpl-wiz-mode-icon" aria-hidden="true">
              <IconCloud size={16} />
            </span>
            <span className="tpl-wiz-mode-text">
              <span className="tpl-wiz-mode-title">
                {t('templates.modeFromImage')}
              </span>
              <span className="tpl-wiz-mode-desc">
                {t('templates.wizModeImageDesc')}
              </span>
            </span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'convert'}
            className={`tpl-wiz-mode${mode === 'convert' ? ' is-active' : ''}`}
            onClick={() => setMode('convert')}
          >
            <span className="tpl-wiz-mode-icon" aria-hidden="true">
              <IconVm size={16} />
            </span>
            <span className="tpl-wiz-mode-text">
              <span className="tpl-wiz-mode-title">
                {t('templates.modeFromVm')}
              </span>
              <span className="tpl-wiz-mode-desc">
                {t('templates.wizModeConvertDesc')}
              </span>
            </span>
          </button>
        </div>

        {mode === 'image' ? (
          <>
            {submitError ? (
              <div className="tpl-wiz-strip">
                <Notice tone="danger" title={t('templates.autoBuildFailed')}>
                  {submitError}
                </Notice>
              </div>
            ) : null}

            <div className="tpl-wiz-strip">
              <Notice tone="info" title={t('templates.pipelineTitle')}>
                {t('templates.pipelineBody')}
              </Notice>
            </div>

            {/* ---- 01 基础信息 ---- */}
            <section className="tpl-wiz-sec" aria-labelledby="tpl-wiz-sec-basic">
              <div className="tpl-wiz-sec-head">
                <span className="tpl-wiz-sec-index">01</span>
                <h3 className="tpl-wiz-sec-title" id="tpl-wiz-sec-basic">
                  {t('templates.wizSecBasic')}
                </h3>
                <span className="tpl-wiz-sec-desc">
                  {t('templates.wizSecBasicDesc')}
                </span>
              </div>
              <div className="tpl-wiz-grid is-3">
                <Select
                  id="tpl-wiz-conn"
                  label={t('templates.fieldConnection')}
                  required
                  value={targetConn}
                  onChange={(e) => setTargetConn(e.target.value)}
                  onBlur={() => touch('conn')}
                  error={showFieldError('conn')}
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
                  id="tpl-wiz-node"
                  label={t('common.node')}
                  required
                  value={node}
                  onChange={(e) => setNode(e.target.value)}
                  onBlur={() => touch('node')}
                  error={showFieldError('node')}
                  disabled={!targetConn || nodesQuery.isLoading}
                  options={[
                    { label: t('templates.nodePlaceholder'), value: '' },
                    ...(nodesQuery.data ?? []).map((n) => ({
                      label: `${n.node}${
                        n.status !== 'online' ? t('templates.nodeOffline') : ''
                      }`,
                      value: n.node,
                    })),
                  ]}
                  hint={
                    nodesQuery.isLoading
                      ? t('templates.wizNodesLoading')
                      : !targetConn
                        ? t('templates.fieldNodePickConn')
                        : undefined
                  }
                />
                <Input
                  id="tpl-wiz-name"
                  label={t('common.name')}
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  onBlur={() => touch('name')}
                  error={showFieldError('name')}
                  placeholder={t('templates.fieldNamePlaceholder')}
                  maxLength={63}
                  hint={t('templates.wizNameHint')}
                />
                <Input
                  id="tpl-wiz-vmid"
                  label="VMID"
                  required
                  value={vmid}
                  onChange={(e) => {
                    setVmid(e.target.value.replace(/\D/g, ''));
                    setVmidEdited(true);
                  }}
                  onBlur={() => touch('vmid')}
                  error={showFieldError('vmid')}
                  inputMode="numeric"
                  hint={
                    nextIdQuery.data
                      ? t('templates.cloneSuggested', { vmid: nextIdQuery.data.vmid })
                      : t('templates.wizVmidHint')
                  }
                />
                <Input
                  id="tpl-wiz-tags"
                  label={t('templates.colTags')}
                  value={tags}
                  onChange={(e) => setTags(e.target.value)}
                  placeholder="template;os:ubuntu"
                  hint={t('templates.wizTagsHint')}
                />
              </div>
            </section>

            {/* ---- 02 镜像来源 ---- */}
            <section className="tpl-wiz-sec" aria-labelledby="tpl-wiz-sec-source">
              <div className="tpl-wiz-sec-head">
                <span className="tpl-wiz-sec-index">02</span>
                <h3 className="tpl-wiz-sec-title" id="tpl-wiz-sec-source">
                  {t('templates.secSourceImage')}
                </h3>
                <span className="tpl-wiz-sec-desc">
                  {t('templates.wizSecSourceDesc')}
                </span>
              </div>
              <div className="tpl-wiz-source-tabs" role="tablist" aria-label={t('templates.secSourceImage')}>
                {canManageStorage ? (
                  <button
                    type="button"
                    role="tab"
                    aria-selected={source === 'download'}
                    className={`tpl-wiz-source-tab${source === 'download' ? ' is-active' : ''}`}
                    onClick={() => setSource('download')}
                  >
                    <IconDownload size={13} aria-hidden="true" />
                    {t('templates.wizSourceDownload')}
                  </button>
                ) : null}
                <button
                  type="button"
                  role="tab"
                  aria-selected={source === 'existing'}
                  className={`tpl-wiz-source-tab${source === 'existing' ? ' is-active' : ''}`}
                  onClick={() => setSource('existing')}
                >
                  <IconDisk size={13} aria-hidden="true" />
                  {t('templates.wizSourceExisting')}
                </button>
              </div>

              {source === 'existing' ? (
                <>
                  <Select
                    id="tpl-wiz-image"
                    label={t('templates.fieldImage')}
                    required
                    searchable
                    value={imageVolId}
                    onChange={(e) => setImageVolId(e.target.value)}
                    onBlur={() => touch('image')}
                    error={showFieldError('image')}
                    disabled={!node}
                    options={[
                      ...(imagesQuery.data ?? []).map((img) => ({
                        label: `${img.volid}（${formatBytes(img.size)}, ${img.storage}）`,
                        value: img.volid,
                      })),
                      /* 镜像列表还没刷新回来时，先把选中的那一卷补进选项：
                         受控 Select 的 value 不在 options 里会显示成空白 */
                      ...(imageVolId &&
                      !(imagesQuery.data ?? []).some((img) => img.volid === imageVolId)
                        ? [{ label: imageVolId, value: imageVolId }]
                        : []),
                    ]}
                    placeholder={
                      imagesQuery.isLoading
                        ? t('templates.fieldImageScanning')
                        : t('templates.wizImagePlaceholder')
                    }
                    hint={
                      !node
                        ? t('templates.fieldImagePickNode')
                        : imagesQuery.isLoading
                          ? t('templates.fieldImageScanning')
                          : (imagesQuery.data ?? []).length === 0
                            ? t('templates.fieldImageNoneFound')
                            : t('templates.fieldImageHint')
                    }
                  />
                  {pickedImage?.import_risk ? (
                    <Notice tone="warning" title={t('templates.wizImageRisk')}>
                      {t('templates.fieldImageRisk')}
                    </Notice>
                  ) : null}
                </>
              ) : (
                <>
                  <div className="tpl-wiz-grid is-3">
                    <Select
                      id="tpl-wiz-preset"
                      label={t('templates.dlPreset')}
                      value={presetId}
                      onChange={(e) => applyCloudPreset(e.target.value)}
                      options={[
                        { label: t('templates.dlPresetPlaceholder'), value: '' },
                        ...CLOUD_IMAGES.map((entry) => {
                          const source = pickSource(entry, channelPref);
                          return {
                            label: t('templates.ciPresetSource', {
                              distro: entry.distro,
                              release: entry.release,
                              arch: entry.arch,
                              source: source.label,
                            }),
                            value: entry.id,
                          };
                        }),
                      ]}
                      hint={
                        presetSourceLabel
                          ? `${t('templates.dlPresetHint')} · ${presetSourceLabel}`
                          : t('templates.dlPresetHint')
                      }
                    />
                    <Select
                      id="tpl-wiz-dlStorage"
                      label={t('templates.fieldDlStorage')}
                      required
                      value={dlStorage}
                      onChange={(e) => setDlStorage(e.target.value)}
                      onBlur={() => touch('dlStorage')}
                      error={showFieldError('dlStorage')}
                      disabled={!node || storagesQuery.isLoading}
                      options={importStorageOptions}
                      hint={
                        storagesQuery.isLoading
                          ? t('templates.wizStorageLoading')
                          : importStorageOptions.length <= 1
                            ? t('templates.dlNoImportStorage')
                            : t('templates.fieldDlStorageHint')
                      }
                    />
                    <div className="tpl-wiz-span-all">
                      <Input
                        id="tpl-wiz-dlUrl"
                        label={t('templates.fieldDlUrl')}
                        required
                        value={dlUrl}
                        onChange={(e) => {
                          setDlUrl(e.target.value);
                          setPresetId('');
                        }}
                        onBlur={() => touch('dlUrl')}
                        error={showFieldError('dlUrl')}
                        placeholder="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
                        hint={t('templates.fieldDlUrlHint')}
                      />
                    </div>
                  </div>
                  <Checkbox
                    checked={deleteImage}
                    onChange={(e) => setDeleteImage(e.target.checked)}
                    label={t('templates.autoBuildDeleteImage')}
                  />
                </>
              )}
            </section>

            {/* ---- 03 硬件规格 ---- */}
            <section className="tpl-wiz-sec" aria-labelledby="tpl-wiz-sec-spec">
              <div className="tpl-wiz-sec-head">
                <span className="tpl-wiz-sec-index">03</span>
                <h3 className="tpl-wiz-sec-title" id="tpl-wiz-sec-spec">
                  {t('templates.secSpecs')}
                </h3>
                <span className="tpl-wiz-sec-desc">
                  {t('templates.wizSecSpecsDesc')}
                </span>
              </div>
              <div className="tpl-wiz-grid is-3">
                <Select
                  id="tpl-wiz-ostype"
                  label={t('templates.fieldOstype')}
                  value={ostype}
                  onChange={(e) => setOstype(e.target.value)}
                  options={ostypeOptions(t).map((o) => ({
                    label: o.label,
                    value: o.value,
                  }))}
                />
                <Select
                  id="tpl-wiz-cpuType"
                  label={t('vmDetail.hwCpuType')}
                  value={cpuType}
                  onChange={(e) => setCpuType(e.target.value)}
                  options={cpuTypeOptions(t).map((o) => ({
                    label: o.label,
                    value: o.value,
                  }))}
                />
                <Input
                  id="tpl-wiz-bridge"
                  label={t('templates.fieldBridge')}
                  required
                  value={bridge}
                  onChange={(e) => setBridge(e.target.value)}
                  onBlur={() => touch('bridge')}
                  error={showFieldError('bridge')}
                  hint={bridgesQuery.isError ? t('templates.bridgeLoadFailed') : undefined}
                  list="tpl-wiz-bridge-list"
                />
                <datalist id="tpl-wiz-bridge-list">
                  {bridgeOptions
                    .filter((o) => o.value)
                    .map((o) => (
                      <option key={o.value} value={o.value} />
                    ))}
                </datalist>
                <Input
                  id="tpl-wiz-cores"
                  label={t('vmDetail.cfgCores')}
                  type="number"
                  min={1}
                  max={128}
                  value={cores}
                  onChange={(e) => setCores(Number(e.target.value) || 0)}
                  onBlur={() => touch('cores')}
                  error={showFieldError('cores')}
                  suffix="vCPU"
                />
                <Input
                  id="tpl-wiz-memory"
                  label={t('vmDetail.cfgMemory')}
                  required
                  type="number"
                  min={512}
                  step={512}
                  value={memory}
                  onChange={(e) => setMemory(Number(e.target.value) || 0)}
                  onBlur={() => touch('memory')}
                  error={showFieldError('memory')}
                  hint={t('vmCreate.approxSize', {
                    size: formatBytes(memory * 1024 ** 2),
                  })}
                />
                {/* 模板的气球值会被每个克隆继承；不设则等于「整份内存不回收」 */}
                <Input
                  id="tpl-wiz-balloon"
                  label={t('templates.fieldBalloon')}
                  type="number"
                  min={0}
                  step={256}
                  value={balloon}
                  onChange={(e) => setBalloon(e.target.value)}
                  onBlur={() => touch('balloon')}
                  error={showFieldError('balloon')}
                  hint={t('templates.fieldBalloonHint')}
                />
                <Select
                  id="tpl-wiz-diskStorage"
                  label={t('templates.fieldDiskStorage')}
                  required
                  value={diskStorage}
                  onChange={(e) => setDiskStorage(e.target.value)}
                  onBlur={() => touch('diskStorage')}
                  error={showFieldError('diskStorage')}
                  disabled={!node || storagesQuery.isLoading}
                  options={diskStorageOptions}
                  hint={
                    storagesQuery.isLoading
                      ? t('templates.wizStorageLoading')
                      : undefined
                  }
                />
                <Input
                  id="tpl-wiz-diskSize"
                  label={t('templates.fieldDiskSize')}
                  required
                  type="number"
                  min={1}
                  max={4096}
                  value={diskSize}
                  onChange={(e) => setDiskSize(Number(e.target.value) || 0)}
                  onBlur={() => touch('diskSize')}
                  error={showFieldError('diskSize')}
                />
              </div>
            </section>

            {/* ---- 04 Cloud-Init ---- */}
            <section className="tpl-wiz-sec" aria-labelledby="tpl-wiz-sec-ci">
              <div className="tpl-wiz-sec-head">
                <span className="tpl-wiz-sec-index">04</span>
                <h3 className="tpl-wiz-sec-title" id="tpl-wiz-sec-ci">
                  {t('templates.secCiDefaults')}
                </h3>
                <span className="tpl-wiz-sec-desc">
                  {t('templates.wizSecCiDesc')}
                </span>
              </div>
              <Notice tone="info">{t('templates.wizCiFixed')}</Notice>
              <div className="tpl-wiz-grid">
                <Input
                  id="tpl-wiz-ciUser"
                  label={t('vmCreate.ciUser')}
                  required
                  value={ciUser}
                  onChange={(e) => {
                    setCiUser(e.target.value);
                    setCiUserEdited(true);
                  }}
                  onBlur={() => touch('ciUser')}
                  error={showFieldError('ciUser')}
                  placeholder={t('templates.ciUserPlaceholder')}
                  hint={t('templates.fieldCiEnableHint')}
                />
                <Input
                  label={t('templates.fieldNetwork')}
                  value="dhcp"
                  disabled
                  hint={t('templates.fieldNetworkHint')}
                />
                <div className="tpl-wiz-span-all">
                  <Textarea
                    label={t('vmCreate.ciSshKeys')}
                    mono
                    rows={3}
                    value={sshKey}
                    onChange={(e) => setSshKey(e.target.value)}
                    placeholder="ssh-ed25519 AAAA... user@host"
                    hint={t('templates.fieldSshKeysHint')}
                  />
                </div>
              </div>
            </section>
          </>
        ) : (
          <div className="tpl-wiz-sec">
            {/* 转换就是「选一台机器 → 关机 → 转模板」，没有别的参数，所以直接
                复用同一个表单 —— 它自带「会先强制关机、转完无法再启动」的警告。 */}
            <ConvertForm
              vms={candidates}
              busy={busy}
              onSubmit={onConvert}
              selected={convertSel}
              onSelect={setConvertSel}
              showSubmit={false}
            />
          </div>
        )}
      </div>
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
