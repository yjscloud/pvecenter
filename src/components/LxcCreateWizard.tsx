/* ==========================================================================
   pvecenter — 创建 LXC 容器（独立整页）
   ==========================================================================

与虚拟机向导刻意**分开**（而不是在 VmCreateWizard 里加分支）：两者的必填项
几乎不重叠 —— 容器要的是「系统模板 + rootfs 容量」而不是「ISO + 磁盘总线」，
初始化靠「root 口令 + SSH 公钥」而不是 cloud-init。硬塞进一个向导会让双方都
冒出一堆条件渲染，改哪边都容易碰坏另一边。

原先这是盖在列表上的三步弹窗，现在铺成独立页面（路由 /lxc/new）：三个分区
一次展开、右侧实时汇总、提交时统一校验并定位第一处错误。

同一个页面里还有一个「快速部署」模式（QuickDeployForm）：选规格 → 选位置 →
起名即可下发，适合标准容器。
*/

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  configApi,
  connectionsApi,
  ipPoolsApi,
  lxcApi,
  nodesApi,
  quotaApi,
} from '../api/endpoints';
import { errorMessage } from '../api/client';
import { getGlobalScope } from '../api/scope';
import { checkGuestSpec, remainingSummary } from '../utils/quotaSpec';
import { isValidGuestName, suggestGuestName } from '../utils/guestName';
import {
  CreateFlowTrail,
  CreateKindTabs,
  CreateModeCards,
  CreateModeNote,
  CreatePageShell,
  CreateSectionHead,
  CreateValidationSummary,
  EMPTY_MODE_DRAFT,
  mergeDraft,
  filledDraftCount,
  scrollToFirstError,
  useCreateSectionTracker,
  useTransientNote,
  type CreateModeDraft,
} from './CreatePageLayout';
import { Button } from './ui/Button';
import {
  Checkbox,
  Field,
  Input,
  Select,
  Switch,
  Textarea,
} from './ui/Input';
import { Notice } from './ui/EmptyState';
import { Spinner } from './ui/Spinner';
import { NodePicker } from './NodePicker';
import { QuickDeployForm, QUICK_SECTION_IDS, type QuickDeploySnapshot } from './QuickDeployForm';
import { QuotaAvailability } from './QuotaAvailability';
import { SystemTemplatePicker } from './SystemTemplatePicker';
import { NicSegmentFields, type IpMode, type SegmentValue } from './NicSegmentFields';
import { ctTemplatePickItems } from '../utils/templatePick';
import type { CreateResultPayload } from '../utils/createResult';
import {
  createReturnPath,
  readCustomDraft,
  saveCreateDraft,
  templatesPath,
  type CustomCreateDraft,
} from '../utils/createDraft';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { useNodeStorages } from '../hooks/useNodeStorages';
import { useNodeBridges } from '../hooks/useNodeBridges';
import { useTaskRunner } from '../hooks/useTaskRunner';
import { useT, type TFunc } from '../i18n';
import { IconBox, IconSparkle, IconVm, IconWrench } from './Icons';
import type { DiskResult, LxcCreateNetwork, LxcCreateRequest } from '../api/types';

type StepIndex = 0 | 1 | 2;

/** 两种下单方式：快速（选规格）与自定义（逐项填写） */
type CreateMode = 'quick' | 'custom';

/* 分区 DOM id：导航跳转与错误定位共用 */
const SECTION_IDS = ['lxc-create-basic', 'lxc-create-resource', 'lxc-create-network'] as const;

interface FormState {
  node: string;
  vmid: string;
  name: string;
  ostemplate: string;
  password: string;
  storage: string;
  rootfs: number;
  memory: number;
  swap: number;
  cores: number;
  unprivileged: boolean;
  features: string[];
  start: boolean;
  startOnBoot: boolean;
  bridge: string;
  /** 地址怎么来：静态（池子预填 / 手填）还是 DHCP —— 与快速部署同一个开关 */
  ipMode: IpMode;
  ip: string;
  gateway: string;
  /** 选中的网段（IP 池 id）：DHCP 时决定从哪个网段取地址 */
  poolId: string;
  ip6: string;
  vlanTag: string;
  firewall: boolean;
  sshKeys: string;
  nameserver: string;
  tags: string;
  description: string;
}

const INITIAL: FormState = {
  node: '',
  vmid: '',
  name: '',
  ostemplate: '',
  password: '',
  storage: '',
  rootfs: 8,
  memory: 512,
  swap: 512,
  cores: 1,
  unprivileged: true,
  features: [],
  start: true,
  startOnBoot: true,
  bridge: 'vmbr0',
  /* 与快速部署一致：默认静态、由 IP 池预填地址；一个池都匹配不上时
     NicSegmentFields 会自动退回 DHCP，没配池的环境行为不变。 */
  ipMode: 'static',
  ip: '',
  gateway: '',
  poolId: '',
  ip6: '',
  vlanTag: '',
  firewall: false,
  sshKeys: '',
  nameserver: '',
  tags: '',
  description: '',
};

type Errors = Partial<Record<string, string>>;

/**
 * 「去准备模板」带回来的草稿 → 表单（见 utils/createDraft）。
 *
 * 草稿是本页自己写的，JSON 往返类型不变，按字段合并即可；只确认数组字段仍是
 * 数组（旧版本或被手改过的存储不该让整页崩掉），密码一律清空 —— 本来就不写它。
 */
function formFromDraft(payload: unknown): FormState {
  if (!payload || typeof payload !== 'object') return INITIAL;
  const patch = payload as Partial<FormState>;
  return {
    ...INITIAL,
    ...patch,
    password: '',
    features: Array.isArray(patch.features) ? patch.features : INITIAL.features,
  };
}

function validate(step: StepIndex, f: FormState, t: TFunc): Errors {
  const e: Errors = {};
  if (step === 0) {
    if (!f.node) e.node = t('lxcWizard.errNode');
    if (!f.name.trim()) e.name = t('lxcWizard.errName');
    else if (f.name.length > 63) e.name = t('lxcWizard.errNameLength');
    else if (!isValidGuestName(f.name)) {
      e.name = t('lxcWizard.errNameInvalid', {
        name: f.name.trim(),
        suggestion: suggestGuestName(f.name, `ct-${f.vmid || 100}`),
      });
    }
    if (f.vmid && !/^\d+$/.test(f.vmid)) e.vmid = t('lxcWizard.errVmid');
    if (!f.ostemplate) e.ostemplate = t('lxcWizard.errTemplate');
  }
  if (step === 1) {
    if (!f.storage) e.storage = t('lxcWizard.errStorage');
    if (f.rootfs < 1) e.rootfs = t('lxcWizard.errRootfs');
    if (f.memory < 16) e.memory = t('lxcWizard.errMemory');
    if (f.cores < 1) e.cores = t('lxcWizard.errCores');
    if (f.swap < 0) e.swap = t('lxcWizard.errSwap');
  }
  if (step === 2) {
    if (!f.bridge) e.bridge = t('lxcWizard.errBridge');
    /* 只看静态：DHCP 时地址由池子/ DHCP 服务器给，输入框里的残留值不生效 */
    if (f.ipMode === 'static' && f.ip && f.ip !== 'manual' && !f.ip.includes('/')) {
      e.ip = t('lxcWizard.errIp');
    }
  }
  return e;
}

export interface LxcCreateWizardProps {
  /** 页面挂载中即开始取数；保留这个开关是为了让关闭后能停掉请求 */
  open: boolean;
  onClose: () => void;
  /** 第二参数是所在节点，第三是主机名，第四是警告说明（如系统盘容量未达规格），第五是额外挂载点逐块结果：创建成功后页面据此回报到列表顶上 */
  onCreated?: (
    vmid: number,
    node?: string,
    name?: string,
    warn?: string,
    diskResults?: DiskResult[],
  ) => void;
  /** 批量下发逐台落定后回调：页面据此跳回列表并带上结果提示卡 */
  onBatchFinished?: (payload: CreateResultPayload) => void;
  /**
   * 「模板 → 系统模板」卡片点「创建容器」进来时预选的模板 volid。
   * 只在**打开那一刻**生效：之后表单完全归用户，不会覆盖他的改动。
   */
  initialTemplate?: string;
  /**
   * 上面那个模板所在的节点。模板是**节点级**资源（存在该节点的存储上），
   * 少了它预选必然落空 —— 选中的 volid 不在当前节点的模板列表里。
   */
  initialNode?: string;
  /** 模板所在的 PVE 连接：与节点同理，不指定就会落到「当前连接」上 */
  initialConnection?: string;
  /** 首屏模式：从虚拟机页带着 ?mode= 切过来时沿用，默认交给下面的自动判断 */
  initialMode?: CreateMode;
  /** 切到虚拟机创建：把当前模式带过去，落地页少一次重新选择 */
  onSwitchKind?: (kind: 'qemu' | 'lxc', mode: CreateMode) => void;
  /**
   * 「去准备模板」回来时带上的草稿（见 utils/createDraft）。
   * 只在页面首次挂载时读：mode 由页面决定，payload 在这里落回表单。
   */
  resume?: { mode: CreateMode; payload: unknown };
}

export function LxcCreateWizard({
  open,
  onClose,
  onCreated,
  onBatchFinished,
  initialTemplate,
  initialNode,
  initialConnection,
  initialMode,
  onSwitchKind,
  resume,
}: LxcCreateWizardProps) {
  const t = useT();
  const toast = useToast();
  const { isAdmin, hasPermission } = useAuth();
  /* 管理员仍能看到已下线模板并选择；普通用户由后端过滤。 */
  const canSeeHiddenTemplates = hasPermission('template.manage');
  const runner = useTaskRunner();
  const queryClient = useQueryClient();

  /* 步骤名与容器特性：文案随语言走，因此在组件内构造 */
  const steps = useMemo(
    () => [
      t('lxcWizard.stepBasic'),
      t('lxcWizard.stepResource'),
      t('lxcWizard.stepNetwork'),
    ],
    [t],
  );
  const featureOptions = useMemo(
    () => [
      { value: 'nesting', label: t('lxcWizard.featNesting') },
      { value: 'keyctl', label: t('lxcWizard.featKeyctl') },
      { value: 'fuse', label: t('lxcWizard.featFuse') },
    ],
    [t],
  );

  const [form, setForm] = useState<FormState>(INITIAL);
  /* 「去准备模板」带回来的草稿：只在打开那一刻读一次（见下面的初始化效果）。 */
  const resumeRef = useRef(resume);
  /* 快速部署的快照只服务 QuickDeployForm 的挂载那一刻：来回切模式时它会重新挂载，
     不能把快照再盖回用户已经改过的表单，所以首帧之后就把 prop 撤掉。 */
  const [resumeQuick, setResumeQuick] = useState<QuickDeploySnapshot | undefined>(
    () =>
      resume?.mode === 'quick'
        ? (resume.payload as QuickDeploySnapshot)
        : undefined,
  );
  useEffect(() => {
    if (resumeQuick) setResumeQuick(undefined);
  }, [resumeQuick]);
  /* 草稿里的节点：换主机那条清理效果要认它，否则预选刚落就被抹掉（同 initialNode） */
  const resumeNodeRef = useRef<{ conn: string; node: string } | null>(null);
  const navigate = useNavigate();
  const location = useLocation();
  const [errors, setErrors] = useState<Errors>({});
  const [submitting, setSubmitting] = useState(false);
  /**
   * 目标 PVE 主机（必须落到一条具体连接的 id 上）。
   *
   * 这个向导原先没有「连接」概念，于是踩了一个坑：节点下拉来自 ``/api/nodes``，
   * 而那个接口**不带 X-PVE-Connection 时会把所有主机的节点合并返回** —— 用户能在
   * 下拉里选到 pve9；可读模板 / 读存储 / 读网桥 / 建容器这些接口不带连接时会落到
   * 「面板当前连接」（另一台 PVE），在那台主机上请求别人的节点名，PVE 直接回：
   *
   *     hostname lookup 'pve9' failed - failed to get address info for: pve9
   *
   * 所以流程跟虚拟机向导保持一致：先选主机，再选该主机的节点，全程带着连接。
   */
  const [targetConn, setTargetConn] = useState('');

  /**
   * 快速部署 / 自定义配置。默认快速：选规格、选位置、起名即可下单；需要
   * 自定义 rootfs / 网段 / 特性时再切到自定义。管理员一个规格都没定义时
   * 退回自定义 —— 否则一进来是个空的选择区。
   * 用户手动切过之后，就不再被自动判断改回去。
   */
  const [mode, setMode] = useState<CreateMode>(initialMode ?? 'quick');
  /* 带着 ?mode= 切过来算「已经选过」，别再被规格表的自动判断改回去 */
  const modeTouchedRef = useRef(Boolean(initialMode));

  /* 两种模式互传的那几项（名称 / 标签 / 位置），与虚拟机向导同一套做法 */
  const quickDraftRef = useRef<CreateModeDraft>(EMPTY_MODE_DRAFT);
  const [quickSeed, setQuickSeed] = useState<CreateModeDraft>(EMPTY_MODE_DRAFT);
  const [modeNote, notifyModeNote] = useTransientNote();
  const onQuickDraft = useCallback((next: CreateModeDraft) => {
    quickDraftRef.current = next;
  }, []);

  /* 规格表：只为「默认用哪种模式」而读，快速部署自己也用同一份缓存 */
  const specsQuery = useQuery({
    queryKey: ['config', 'specs'],
    queryFn: configApi.getSpecs,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  useEffect(() => {
    if (!open || modeTouchedRef.current || !specsQuery.data) return;
    const usable = specsQuery.data.specs.filter(
      (s) => s.kind === 'lxc' || s.kind === 'both',
    );
    setMode(usable.length > 0 ? 'quick' : 'custom');
  }, [open, specsQuery.data]);

  const update = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));

  /* 每次打开都从干净状态开始 */
  useEffect(() => {
    if (!open) {
      /* 关闭即作废：下次打开是一张新单子 */
      resumeRef.current = undefined;
      return;
    }
    /* 这里**不清** resumeRef：StrictMode 下同一个挂载点的效果会跑两遍，
       第一遍清掉之后第二遍就会把表单重置成默认值 —— 两次必须算出同一个结果。 */
    const draft = resumeRef.current;
    const custom = draft?.mode === 'custom' ? readCustomDraft(draft.payload) : null;
    const restored = custom ? formFromDraft(custom.form) : null;
    /* 从系统模板卡片进来时带上了目标节点与模板（见 props 注释）。
       三个值必须一起落：只给模板不给节点，选中的 volid 不在当前节点的模板
       列表里，下拉会显示成空值 —— 看着像预选失败。
       「去准备模板」回来的草稿优先：那一趟的目的就是接着填，不能被默认值抹掉。
       但若这一趟刚导入了一张新模板，回来地址会带 template（及其节点 / 连接）：
       草稿保留已填字段，模板与落点换成刚准备好的那一个。 */
    const pickedNode = initialTemplate && initialNode ? initialNode : undefined;
    const pickedConn =
      initialTemplate && initialConnection ? initialConnection : undefined;
    if (restored) {
      setForm({
        ...restored,
        ...(initialTemplate ? { ostemplate: initialTemplate } : {}),
        ...(pickedNode ? { node: pickedNode } : {}),
      });
    } else {
      setForm({
        ...INITIAL,
        ...(initialNode ? { node: initialNode } : {}),
        ...(initialTemplate ? { ostemplate: initialTemplate } : {}),
      });
    }
    resumeNodeRef.current = restored
      ? {
          conn: pickedConn ?? custom?.targetConn ?? '',
          node: pickedNode ?? restored.node,
        }
      : null;
    if (pickedConn) setTargetConn(pickedConn);
    else if (custom?.targetConn) setTargetConn(custom.targetConn);
    else if (initialConnection) setTargetConn(initialConnection);
    if (custom?.region) setRegion(custom.region);
    setErrors({});
    setMode(draft?.mode ?? 'quick');
    modeTouchedRef.current = Boolean(draft);
    /* 上一次留下的草稿与切换提示不能跨次生效 */
    quickDraftRef.current = EMPTY_MODE_DRAFT;
    setQuickSeed(EMPTY_MODE_DRAFT);
    notifyModeNote(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  /* ---- 基础数据 ---- */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    enabled: open,
    staleTime: 60_000,
  });

  /* 区域 / 机房：先选区域把目标主机与节点收窄到一个机房内（与虚拟机向导一致） */
  const [region, setRegion] = useState('');

  const regionOptions = useMemo(() => {
    const seen = new Set<string>();
    for (const item of connectionsQuery.data ?? []) {
      const label = (item.region ?? '').trim();
      if (label) seen.add(label);
    }
    return [
      { label: t('vmCreate.regionAll'), value: '' },
      ...[...seen].sort().map((label) => ({ label, value: label })),
    ];
  }, [connectionsQuery.data, t]);

  const scopedConnections = useMemo(() => {
    const list = connectionsQuery.data ?? [];
    if (!region) return list;
    return list.filter((c) => (c.region ?? '').trim() === region);
  }, [connectionsQuery.data, region]);

  /**
   * 切换创建方式：把两边同名的那几项（名称 / 标签 / 位置）带过去，并给一句
   * 「带过去几项」的行内提示（与虚拟机向导同一套规则：刚填完的那边为准，
   * 没填的字段不抹掉另一边已有的内容）。
   */
  const pickMode = (next: CreateMode) => {
    if (next === mode) return;
    modeTouchedRef.current = true;
    if (next === 'custom') {
      const { next: merged, carried } = mergeDraft(quickDraftRef.current, {
        name: form.name,
        tags: form.tags,
        targetConn,
        region,
        node: form.node,
      });
      if (carried > 0) {
        setForm((prev) => ({
          ...prev,
          name: merged.name,
          tags: merged.tags,
          node: merged.node,
        }));
        setTargetConn(merged.targetConn);
        setRegion(merged.region);
        /* 主机若也跟着换了，上面的节点会被「换主机就清节点」那个效果抹掉 ——
           旧节点属于旧主机，带过去本来也不成立，交给新主机的自动填充更稳妥。 */
      }
      notifyModeNote(
        carried > 0
          ? t('guestCreate.modeCarried', { count: carried })
          : t('guestCreate.modeToCustom'),
      );
    } else {
      const seed: CreateModeDraft = {
        name: form.name,
        tags: form.tags,
        targetConn,
        region,
        node: form.node,
      };
      setQuickSeed(seed);
      const carried = filledDraftCount(seed);
      notifyModeNote(
        carried > 0
          ? t('guestCreate.modeCarried', { count: carried })
          : t('guestCreate.modeToQuick'),
      );
    }
    setMode(next);
  };

  const connectionOptions = useMemo(
    () =>
      scopedConnections.map((c) => ({
        /* 标签里**不放主机地址**：普通用户不需要直接连这台 PVE，而「面板接了哪些
           主机、地址是什么」属于管理信息，不该从一个创建表单里漏出去 */
        label: `${c.name || c.host}${
          c.active ? t('lxcWizard.currentConn') : ''
        }`,
        value: c.id,
      })),
    [scopedConnections, t],
  );

  /* 打开时默认落在顶栏「集群作用域」选的那一套，其次是兜底连接（与虚拟机向导一致）。
     选了区域后候选集变化，原来那套不在里面就重新挑。 */
  useEffect(() => {
    if (!open) return;
    if (targetConn && scopedConnections.some((c) => c.id === targetConn)) return;
    const target =
      scopedConnections.find((c) => c.id === getGlobalScope()) ??
      scopedConnections.find((c) => c.active) ??
      scopedConnections[0];
    setTargetConn(target?.id ?? '');
  }, [open, targetConn, scopedConnections]);

  /* 换了主机，节点名不通用（每台 PVE 各有自己的节点），清掉让用户重选。
     例外：从系统模板卡片带进来的预选节点要留住 —— 这个 effect 会在
     targetConn 从空变成实际连接时跑一次，正好是预选刚落下的那一刻，
     无差别清空就等于把预选抹掉。
     「去准备模板」带回来的草稿同理：只在它对应的那套连接上有效，连接一定下来
     这条 ref 就作废，之后用户自己换主机照常清空。 */
  useEffect(() => {
    const keep = resumeNodeRef.current;
    if (keep) {
      if (!targetConn || targetConn === keep.conn) {
        if (targetConn) resumeNodeRef.current = null;
        return;
      }
      resumeNodeRef.current = null;
    }
    setForm((f) => (f.node && f.node !== initialNode ? { ...f, node: '' } : f));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targetConn]);

  const nodesQuery = useQuery({
    queryKey: ['nodes', targetConn],
    queryFn: () => nodesApi.list(targetConn),
    enabled: open && Boolean(targetConn),
    staleTime: 60_000,
  });

  /* 节点列表回来后默认选第一个，省掉一次必点的下拉 */
  useEffect(() => {
    if (!open || form.node) return;
    const first = (nodesQuery.data ?? [])[0]?.node;
    if (first) setForm((prev) => ({ ...prev, node: first }));
  }, [open, nodesQuery.data, form.node]);

  const templatesQuery = useQuery({
    queryKey: [
      'lxc-templates',
      targetConn,
      form.node,
      canSeeHiddenTemplates ? 'withHidden' : 'visible',
    ],
    queryFn: () =>
      lxcApi.templates(form.node, targetConn, canSeeHiddenTemplates),
    enabled: open && Boolean(targetConn) && Boolean(form.node),
    staleTime: 60_000,
  });

  /* 存储：只列**所选节点上**的存储池（含显式带连接，见 useNodeStorages） */
  const storagesQuery = useNodeStorages(form.node, targetConn, open && Boolean(targetConn));

  /* 网桥候选：与虚拟机新建 / 快速部署 / 重装共用一套筛选（含 OVS 桥）。
     静态地址与 DHCP 都用这块网卡，候选范围不随地址模式变化。 */
  const bridges = useNodeBridges(
    form.node,
    targetConn,
    open && Boolean(targetConn),
  );

  /* 网桥初始值是写死的 vmbr0，但节点上未必有它（只配了 OVS 桥的环境很常见）。
     清单回来后，当前值不在这台节点上就换成第一个真实网桥 —— 否则界面上那个框
     是空的、状态里却还留着 vmbr0，提交时按一个不存在的桥下发；池又按二层网络
     过滤，网桥对不上就一个网段都选不出来，静态地址自然没有回填。用户自己选过
     的值一定在候选里，不会被改掉。 */
  useEffect(() => {
    if (!open || bridges.options.length === 0) return;
    setForm((f) => {
      if (f.bridge && bridges.options.some((o) => o.value === f.bridge)) return f;
      const first =
        bridges.options.find((o) => o.value.startsWith('vmbr')) ?? bridges.options[0];
      return { ...f, bridge: first.value };
    });
  }, [open, bridges.options]);

  /* IP 地址池（可选）：网段选择与静态地址预填都用它，与快速部署同一个接口。
     staleTime 对齐后端的快照 TTL（app/ippool.py 的 SCAN_TTL_SECONDS = 10s）：
     比它短没有意义 —— 后端返回的仍是同一份快照；比它长则可能拿着一份过时的
     空闲清单去预填，别人刚占的地址会被填进来，提交时才撞车。 */
  const poolsQuery = useQuery({
    queryKey: ['ip-pools'],
    queryFn: ipPoolsApi.get,
    enabled: open,
    staleTime: 10_000,
    retry: false,
  });

  /** 网段编辑块的改动 → 表单（组件用 vlan，这里叫 vlanTag） */
  const patchSegment = (patch: Partial<SegmentValue>) =>
    setForm((f) => ({
      ...f,
      ...(patch.bridge !== undefined ? { bridge: patch.bridge } : {}),
      ...(patch.vlan !== undefined ? { vlanTag: patch.vlan } : {}),
      ...(patch.ipMode !== undefined ? { ipMode: patch.ipMode } : {}),
      ...(patch.ip !== undefined ? { ip: patch.ip } : {}),
      ...(patch.gateway !== undefined ? { gateway: patch.gateway } : {}),
      ...(patch.poolId !== undefined ? { poolId: patch.poolId } : {}),
    }));

  /** 下发额度：容器有**自己的一份**（与虚拟机额度互相独立），填了才显示 */
  const quotaQuery = useQuery({
    queryKey: ['lxc', 'quota'],
    queryFn: () => lxcApi.quota(),
    enabled: open,
    staleTime: 30_000,
    retry: false,
  });
  const quota = quotaQuery.data;

  /* 按人分配的额度（资源池）：核数 / 内存 / 磁盘也在这里把住 —— 上面那份只管台数 */
  const myQuotaQuery = useQuery({
    queryKey: ['quota', 'me'],
    queryFn: quotaApi.mine,
    enabled: open,
    staleTime: 30_000,
    retry: false,
  });
  const myGroup = myQuotaQuery.data?.groups.ct;
  const quotaOver = useMemo(
    () =>
      checkGuestSpec(myGroup, {
        count: 1,
        cores: form.cores || null,
        memory_mb: form.memory || null,
        disk_gb: form.rootfs || null,
      }),
    [myGroup, form.cores, form.memory, form.rootfs],
  );
  const mySummary = remainingSummary(
    myGroup,
    {
      count: t('quota.fieldLabel.count'),
      cores: t('quota.fieldLabel.cores'),
      memory: t('quota.fieldLabel.memory'),
      disk: t('quota.fieldLabel.disk'),
    },
    { count: t('quota.unitItem'), cores: t('quota.unitCore') },
  );

  /* 额度压成一行（与虚拟机创建页同一套写法）：台数 + 名下资源额度 + 读取失败 */
  const quotaParts = useMemo(() => {
    const parts: string[] = [];
    if (quota?.limited) {
      parts.push(
        quota.can_create
          ? t('lxcWizard.quotaRemaining', { n: quota.remaining ?? 0 })
          : isAdmin
            ? t('lxcWizard.quotaUsedUp', {
                quota: quota.quota ?? 0,
                used: quota.used,
              })
            : `${t('lxcWizard.quotaExhausted')} ${t('quota.askAdmin')}`,
      );
    }
    if (mySummary) {
      parts.push(
        t('lxcWizard.quotaSpecRemaining', { summary: mySummary }) +
          (quotaOver.length ? ` ${t('lxcWizard.quotaSpecOver')}` : ''),
      );
    }
    if (quota?.count_error) {
      parts.push(t('lxcWizard.quotaCountError', { err: quota.count_error }));
    }
    return parts;
  }, [quota, mySummary, quotaOver.length, isAdmin, t]);

  /* 额度用尽时直接禁掉最后一步：让用户先看到原因，而不是点完再被拒 */
  const blocked = Boolean(quota && !quota.can_create) || quotaOver.length > 0;

  /* 容器只能装在支持 rootdir 内容的存储上（通常是 local-lvm / local / zfspool） */
  const storageOptions = useMemo(() => {
    const items = (storagesQuery.data ?? []).filter((s) => {
      const content = (s.content ?? '').split(',').map((c) => c.trim());
      return content.includes('rootdir') || content.includes('images');
    });
    return items.map((s) => ({
      label: `${s.storage}（${s.type}）`,
      value: s.storage,
    }));
  }, [storagesQuery.data]);

  /* 系统模板：映射与快速部署共用（见 utils/templatePick），两处入口显示的
     名称、大小、存储才会是同一份 */
  const templatePickItems = useMemo(
    () => ctTemplatePickItems(templatesQuery.data ?? []),
    [templatesQuery.data],
  );

  /* 「去准备模板」：自定义配置的整张单子存成草稿，模板页顶上会挂返回条，
     回来自动落回这些值（密码不存）。 */
  const goPrepareTemplates = () => {
    saveCreateDraft('lxc', 'custom', {
      form: { ...form, password: '' },
      targetConn,
      region,
    } satisfies CustomCreateDraft);
    navigate(
      templatesPath(createReturnPath(location.pathname, location.search), 'lxc'),
    );
  };

  /* 这个节点上确实一张系统模板都没有：给一条去模板页准备的路（那边会说明
     用 pveam 下载的命令）。还没选节点时不显示 —— 那种情况该先选节点。 */
  const noTemplatesAnywhere =
    Boolean(form.node) &&
    !templatesQuery.isLoading &&
    !templatesQuery.isError &&
    templatePickItems.length === 0;

  const templateEmptyState = noTemplatesAnywhere
    ? {
        title: t('templatePicker.noneTitleCt'),
        actionLabel: t('templatePicker.prepareTemplates'),
        onAction: goPrepareTemplates,
      }
    : undefined;

  /* 节点（或主机）一换，模板列表就是另一份：原来选中的模板若不在新列表里就清掉
     —— 否则界面上一个都没选中，提交时却带着上一台节点的模板路径。

     另外要把「原始 volid」翻译成唯一值：从系统模板卡片跳进来时带的是 volid，
     而本地存储上两个节点可以各有一份同名文件（volid 完全相同），只能按 volid
     粗匹配 —— 优先取当前节点那一份，找不到再退回第一条。 */
  useEffect(() => {
    if (!open || !form.ostemplate || templatesQuery.isLoading) return;
    if (!templatePickItems.length) return;
    if (templatePickItems.some((item) => item.value === form.ostemplate)) return;
    const byRaw =
      templatePickItems.find(
        (item) =>
          item.raw === form.ostemplate && (!form.node || item.node === form.node),
      ) ?? templatePickItems.find((item) => item.raw === form.ostemplate);
    setForm((f) =>
      f.ostemplate === form.ostemplate
        ? { ...f, ostemplate: byRaw ? byRaw.value : '' }
        : f,
    );
  }, [open, form.ostemplate, form.node, templatePickItems, templatesQuery.isLoading]);

  /* 节点上读不到网桥时保留一个 vmbr0 兜底：不该让「读列表失败」把新建流程卡死 */
  const bridgeOptions = useMemo(
    () => [
      { label: t('lxcWizard.selectBridge'), value: '' },
      ...(bridges.options.length
        ? bridges.options
        : [{ label: 'vmbr0', value: 'vmbr0' }]),
    ],
    [bridges.options, t],
  );

  /* 一次校验全部分区后，把第一处标红的字段带到眼前 */
  useEffect(() => {
    if (Object.keys(errors).length === 0) return;
    scrollToFirstError();
  }, [errors]);

  /** 跳到某个分区（流程轨迹与校验定位共用） */
  const scrollToSection = useCallback((id: string) => {
    document.getElementById(id)?.scrollIntoView({
      behavior: 'smooth',
      block: 'start',
    });
  }, []);

  /* ---- 提交 ---- */
  const submit = async () => {
    const all: Errors = {
      ...validate(0, form, t),
      ...validate(1, form, t),
      ...validate(2, form, t),
    };
    setErrors(all);
    if (Object.keys(all).length > 0) {
      toast.error(t('lxcWizard.fixErrors'), t('lxcWizard.fixErrorsHint'));
      return;
    }

    /* 静态但地址空着（池子没配 / 用户清空）：退回 DHCP，别提交一个空 ip */
    const staticIp = form.ipMode === 'static' ? (form.ip || '').trim() : '';
    const network: LxcCreateNetwork = {
      bridge: form.bridge,
      name: 'eth0',
      ip: staticIp || 'dhcp',
      firewall: form.firewall,
    };
    if (staticIp && form.gateway) network.gateway = form.gateway;
    if (form.ip6) network.ip6 = form.ip6;
    if (form.vlanTag) network.vlan_tag = Number(form.vlanTag);
    /* 选了网段就带下去：DHCP 时后端只从这个池分配（与快速部署同一口径） */
    if (form.poolId) network.pool_id = form.poolId;

    const payload: LxcCreateRequest = {
      node: form.node,
      name: form.name.trim(),
      /* 选择值是唯一标识（连接|节点|volid），PVE 要的是 volid 本身。
         从模板页跳进来时 form 里可能还留着原始 volid，兜底原样提交。 */
      ostemplate:
        templatePickItems.find((item) => item.value === form.ostemplate)?.raw ??
        form.ostemplate,
      storage: form.storage,
      rootfs: form.rootfs,
      memory: form.memory,
      swap: form.swap,
      cores: form.cores,
      unprivileged: form.unprivileged,
      features: form.features,
      networks: [network],
      start_on_boot: form.startOnBoot,
      start: form.start,
    };
    if (form.vmid) payload.vmid = Number(form.vmid);
    if (form.tags.trim()) payload.tags = form.tags.trim();
    if (form.description.trim()) payload.description = form.description.trim();

    const setup: LxcCreateRequest['setup'] = {};
    if (form.password) setup.password = form.password;
    if (form.sshKeys.trim()) setup.ssh_keys = form.sshKeys.trim();
    if (form.nameserver.trim()) setup.nameserver = form.nameserver.trim();
    if (Object.keys(setup).length > 0) payload.setup = setup;

    setSubmitting(true);
    try {
      /* 先拿到创建结果（后端会回自动分配的 VMID），再交给 runner 等后台任务。
         必须带上目标连接：不带的话请求会落到「面板当前连接」，在别人的节点名上
         建容器 —— PVE 会回 hostname lookup 失败。 */
      const created = await lxcApi.create(payload, targetConn);
      await runner.run(Promise.resolve(created), {
        title: t('lxcWizard.createTask', { name: payload.name }),
        node: form.node,
        invalidate: [['vms'], ['lxc'], ['cluster'], ['quota']],
      });
      onCreated?.(
        created.vmid,
        form.node,
        payload.name,
        undefined,
        created.disk_results ?? [],
      );
      void queryClient.invalidateQueries({ queryKey: ['vms'] });
      /* 刚建出来一台，名下用量变了：额度胶囊带 30 秒 staleTime，
         不主动作废就会挂着创建前的已用数。 */
      void queryClient.invalidateQueries({ queryKey: ['quota'] });
      onClose();
    } catch {
      /* toast 已提示 */
    } finally {
      setSubmitting(false);
    }
  };

  const errorCount = Object.keys(errors).length;

  /* 流程轨迹：快速 4 段、自定义 3 段，切模式时整条换掉 */
  const customSteps = useMemo(
    () => [
      { id: SECTION_IDS[0], label: steps[0] },
      { id: SECTION_IDS[1], label: steps[1] },
      { id: SECTION_IDS[2], label: steps[2] },
    ],
    [steps],
  );

  const quickSteps = useMemo(
    () => [
      { id: QUICK_SECTION_IDS[0], label: t('quickDeploy.sectionNameLogin') },
      { id: QUICK_SECTION_IDS[1], label: t('quickDeploy.sectionLocation') },
      { id: QUICK_SECTION_IDS[2], label: t('quickDeploy.sectionSpecImage') },
      { id: QUICK_SECTION_IDS[3], label: t('quickDeploy.sectionNetwork') },
    ],
    [t],
  );

  const flowSteps = mode === 'quick' ? quickSteps : customSteps;
  const flowIds = useMemo(() => flowSteps.map((step) => step.id), [flowSteps]);
  const activeSection = useCreateSectionTracker(flowIds);

  /* 被挡住的原因有两种，出口也不同：额度超限要说清是「规格太大」，
     全局用尽则分身份说（管理员去设置里改，普通用户找管理员） */
  const blockedHint = blocked
    ? quotaOver.length
      ? t('lxcWizard.quotaSpecOver')
      : isAdmin
        ? t('lxcWizard.quotaExhausted')
        : t('quota.askAdmin')
    : undefined;

  /* 清单只放「下单前最该确认的」几行，完整配置留在表单本身 */
  const templateName =
    templatePickItems.find((item) => item.value === form.ostemplate)?.name ??
    t('guestCreate.notChosen');
  const connLabel =
    connectionOptions.find((item) => item.value === targetConn)?.label ?? '—';
  const staticIp =
    form.ipMode === 'static' && form.ip.trim() ? form.ip.trim() : 'DHCP';
  const setupOn = Boolean(
    form.password || form.sshKeys.trim() || form.nameserver.trim(),
  );

  const briefSummary = (
    <div className="summary-list">
      {/* 配置清单开头先看额度：本次这台容器占多少、下单后还剩多少 */}
      <QuotaAvailability
        quota={quotaQuery.data}
        group={myGroup}
        countUnit={t('quota.unitItem')}
        specOver={quotaOver.length > 0}
        loading={quotaQuery.isLoading || myQuotaQuery.isLoading}
        order={{
          count: 1,
          cores: form.cores || null,
          memory_mb: form.memory || null,
          disk_gb: form.rootfs || null,
        }}
      />
      <div className="summary-group">
        <div className="summary-group-title">{t('guestCreate.briefBasic')}</div>
        <SummaryRow label={t('lxcWizard.fieldName')} value={form.name || '—'} />
        <SummaryRow label="VMID" value={form.vmid || '—'} mono />
        <SummaryRow label={t('lxcWizard.fieldConn')} value={connLabel} />
        <SummaryRow label={t('lxcWizard.fieldNode')} value={form.node || '—'} mono />
      </div>
      <div className="summary-group">
        <div className="summary-group-title">{t('guestCreate.briefSpec')}</div>
        <SummaryRow label={t('guestCreate.briefTemplate')} value={templateName} />
        <SummaryRow
          label={t('lxcWizard.fieldStorage')}
          value={form.storage || '—'}
          mono
        />
        <SummaryRow
          label="rootfs"
          value={t('guestCreate.briefDiskValue', { size: form.rootfs })}
          mono
        />
        <SummaryRow
          label={t('lxcWizard.fieldMemory')}
          value={t('guestCreate.briefMemory', {
            mem: form.memory,
            swap: form.swap,
          })}
          mono
        />
        <SummaryRow
          label={t('lxcWizard.fieldCores')}
          value={String(form.cores)}
          mono
        />
      </div>
      <div className="summary-group">
        <div className="summary-group-title">{t('guestCreate.briefNetwork')}</div>
        <SummaryRow label={t('lxcWizard.fieldBridge')} value={form.bridge || '—'} mono />
        <SummaryRow
          label={t('guestCreate.briefAddress')}
          value={staticIp}
          mono
        />
        <SummaryRow
          label={t('guestCreate.briefInit')}
          value={setupOn ? t('guestCreate.initOn') : t('guestCreate.initOff')}
        />
      </div>
    </div>
  );

  /* 右栏操作区：创建 / 取消（窄屏底部条复用同一份节点）。
     校验汇总条放在清单底部（见 summaryFoot），不跟着按钮进底部条。 */
  const pageActions =
    mode === 'quick' ? undefined : (
      <>
        <Button
          variant="primary"
          onClick={submit}
          loading={submitting}
          disabled={blocked}
          title={blockedHint}
        >
          {t('lxcWizard.create')}
        </Button>
        <Button variant="secondary" onClick={onClose} disabled={submitting}>
          {t('common.cancel')}
        </Button>
      </>
    );

  const summaryFoot =
    mode === 'quick' ? undefined : (
      <CreateValidationSummary
        count={errorCount}
        message={t('guestCreate.errCount', { count: errorCount })}
        hint={t('guestCreate.summaryHint')}
        jumpLabel={t('guestCreate.checkJump')}
        onJump={scrollToFirstError}
      />
    );

  /* 快速模式自带下单摘要与按钮，侧栏改成「三级选择怎么做」的说明 +
     切到自定义的入口 —— 两栏都不会空着，也不重复一套按钮。 */
  return (
    <CreatePageShell
      icon={<IconBox size={22} />}
      title={t('lxcWizard.title')}
      description={t('lxcWizard.pageDesc')}
      backLabel={t('guestCreate.back')}
      onBack={onClose}
      kindSwitch={
        onSwitchKind ? (
          <CreateKindTabs<'qemu' | 'lxc'>
            label={t('guestCreate.kindLabel')}
            value="lxc"
            ariaLabel={t('guestCreate.kindAria')}
            onChange={(kind) => onSwitchKind(kind, mode)}
            options={[
              {
                value: 'qemu',
                label: t('guestCreate.kindVm'),
                tag: 'QEMU',
                icon: <IconVm size={13} />,
                disabled: !hasPermission('vm.create'),
                disabledHint: t('guestCreate.kindNoPerm', {
                  kind: t('guestCreate.kindVm'),
                }),
              },
              {
                value: 'lxc',
                label: t('guestCreate.kindLxc'),
                tag: 'LXC',
                icon: <IconBox size={13} />,
              },
            ]}
          />
        ) : undefined
      }
      modeLabel={t('guestCreate.modeLabel')}
      modeSwitch={
        <>
          <CreateModeCards<CreateMode>
            value={mode}
            onChange={pickMode}
            ariaLabel={t('lxcWizard.modeAria')}
            options={[
              {
                value: 'quick',
                label: t('lxcWizard.modeQuick'),
                desc: t('lxcWizard.modeQuickHint'),
                badge: t('guestCreate.modeRecommended'),
                icon: <IconSparkle size={16} />,
                points: [
                  t('lxcWizard.modeQuickPoint1'),
                  t('lxcWizard.modeQuickPoint2'),
                  t('lxcWizard.modeQuickPoint3'),
                ],
              },
              {
                value: 'custom',
                label: t('lxcWizard.modeCustom'),
                desc: t('lxcWizard.modeCustomDesc'),
                icon: <IconWrench size={16} />,
                points: [
                  t('lxcWizard.modeCustomPoint1'),
                  t('lxcWizard.modeCustomPoint2'),
                  t('lxcWizard.modeCustomPoint3'),
                ],
              },
            ]}
          />
          <CreateModeNote note={modeNote} />
        </>
      }
      flowLabel={t('guestCreate.pathLabel')}
      flowMeta={t('guestCreate.pathCount', { count: flowSteps.length })}
      flow={
        <CreateFlowTrail
          steps={flowSteps}
          activeId={activeSection}
          onJump={scrollToSection}
          ariaLabel={t('lxcWizard.stepsAria')}
        />
      }
      summaryTitle={
        mode === 'quick'
          ? t('guestCreate.orderSummaryTitle')
          : t('guestCreate.summaryTitle')
      }
      summaryBadge={mode === 'quick' ? null : t('guestCreate.lxcBadge')}
      summary={mode === 'quick' ? undefined : briefSummary}
      summaryFoot={summaryFoot}
      actions={pageActions}
    >
      {mode === 'quick' ? (
        /* 快速模式自带提交按钮（在表单末尾），右栏不再重复一套 */
        <QuickDeployForm
          open={open}
          kind="lxc"
          onCreated={onCreated}
          onBatchFinished={onBatchFinished}
          onClose={onClose}
          onSwitchToCustom={() => pickMode('custom')}
          draft={quickSeed}
          onDraftChange={onQuickDraft}
          resume={resumeQuick}
        />
      ) : (
        <div className="create-surface">
        {/* ================= 分区 1：基本信息 ================= */}
        <div className="wizard-section create-section" id={SECTION_IDS[0]}>
          <CreateSectionHead index={1} title={t('lxcWizard.stepBasic')} />

          {quotaParts.length > 0 ? (
            <p className={`create-quota${blocked ? ' is-warn' : ''}`}>
              {quotaParts.join(' · ')}
            </p>
          ) : null}

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionNodeName')}</h3>
            </div>
            <div className="create-row-3">
              {regionOptions.length > 1 ? (
                <Select
                  label={t('vmCreate.fieldRegion')}
                  value={region}
                  onChange={(e) => setRegion(e.target.value)}
                  options={regionOptions}
                />
              ) : null}
              <Select
                label={t('lxcWizard.fieldConn')}
                value={targetConn}
                onChange={(e) => setTargetConn(e.target.value)}
                options={connectionOptions}
              />
              <Field
                label={t('lxcWizard.fieldNode')}
                required
                error={errors.node}
                hint={nodesQuery.isError ? errorMessage(nodesQuery.error) : undefined}
              >
                <NodePicker
                  nodes={nodesQuery.data ?? []}
                  value={form.node}
                  onChange={(node) => update('node', node)}
                  loading={nodesQuery.isLoading}
                />
              </Field>
            </div>
            <div className="create-row-3">
              <Input
                label={t('lxcWizard.fieldName')}
                required
                placeholder={t('lxcWizard.namePlaceholder')}
                value={form.name}
                onChange={(e) => update('name', e.target.value)}
                error={errors.name}
              />
              <Input
                label={t('lxcWizard.fieldVmid')}
                hint={t('lxcWizard.fieldVmidHint')}
                value={form.vmid}
                onChange={(e) => update('vmid', e.target.value)}
                error={errors.vmid}
              />
              <Input
                label={t('lxcWizard.fieldPassword')}
                type="password"
                hint={t('lxcWizard.fieldPasswordHint')}
                value={form.password}
                onChange={(e) => update('password', e.target.value)}
              />
            </div>
          </div>

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionTemplate')}</h3>
            </div>
            {templatesQuery.isLoading ? (
              <div className="flex items-center gap-8 fs-sm text-muted">
                <Spinner size={16} label={t('lxcWizard.templatesLoading')} />
                {t('lxcWizard.templatesLoading')}
              </div>
            ) : null}
            {templatesQuery.isError ? (
              <Notice tone="danger" title={t('lxcWizard.templatesError')}>
                {errorMessage(templatesQuery.error)}
              </Notice>
            ) : null}
            {!templatesQuery.isLoading && templatePickItems.length === 0 ? (
              <Notice tone="warning" title={t('lxcWizard.templatesEmptyTitle')}>
                {t('lxcWizard.templatesEmptyPre')}
                <code> pveam update && pveam download local debian-12-standard</code>
              </Notice>
            ) : null}
            {/* 系统模板：少量模板直接平铺成行（一次点击选完），多了先给摘要卡
                再展开搜索/分类 —— 与重装选模板同一套交互（见 SystemTemplatePicker）。
                容器模板没有「默认值」：不预选，必须由用户自己确认装哪套系统。 */}
            <Field
              label={t('templatePicker.ctLabel')}
              required
              error={errors.ostemplate}
              hint={noTemplatesAnywhere ? undefined : t('templatePicker.ctHint')}
            >
              <SystemTemplatePicker
                kind="ct"
                items={templatePickItems}
                value={form.ostemplate}
                onChange={(next) => update('ostemplate', next)}
                emptyState={templateEmptyState}
              />
            </Field>
          </div>
        </div>

        {/* ================= 分区 2：资源 ================= */}
        <div className="wizard-section create-section" id={SECTION_IDS[1]}>
          <CreateSectionHead index={2} title={t('lxcWizard.stepResource')} />

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionDisk')}</h3>
            </div>
            <div className="create-field-grid">
              <Select
                label={t('lxcWizard.fieldStorage')}
                required
                value={form.storage}
                onChange={(e) => update('storage', e.target.value)}
                options={[
                  { label: t('lxcWizard.selectStorage'), value: '' },
                  ...storageOptions,
                ]}
                error={errors.storage}
              />
              <Input
                label={t('lxcWizard.fieldRootfs')}
                type="number"
                min={1}
                value={form.rootfs}
                onChange={(e) => update('rootfs', Number(e.target.value) || 0)}
                error={errors.rootfs}
              />
            </div>
          </div>

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionCompute')}</h3>
            </div>
            <div className="create-row-3-compact">
              <Input
                label={t('lxcWizard.fieldCores')}
                type="number"
                min={1}
                max={128}
                value={form.cores}
                onChange={(e) => update('cores', Number(e.target.value) || 0)}
                error={errors.cores}
              />
              <Input
                label={t('lxcWizard.fieldMemory')}
                type="number"
                min={16}
                step={128}
                value={form.memory}
                onChange={(e) => update('memory', Number(e.target.value) || 0)}
                error={errors.memory}
              />
              <Input
                label={t('lxcWizard.fieldSwap')}
                type="number"
                min={0}
                step={128}
                value={form.swap}
                onChange={(e) => update('swap', Number(e.target.value) || 0)}
                error={errors.swap}
              />
            </div>
          </div>

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionAttrs')}</h3>
            </div>
            <Switch
              checked={form.unprivileged}
              onChange={(v) => update('unprivileged', v)}
              label={t('lxcWizard.unprivileged')}
              hint={t('lxcWizard.unprivilegedHint')}
            />
            <div className="create-check-group">
              <span className="field-label">{t('lxcWizard.features')}</span>
              {featureOptions.map((opt) => (
                <Checkbox
                  key={opt.value}
                  label={opt.label}
                  checked={form.features.includes(opt.value)}
                  onChange={(e) =>
                    update(
                      'features',
                      e.target.checked
                        ? [...form.features, opt.value]
                        : form.features.filter((f) => f !== opt.value),
                    )
                  }
                />
              ))}
            </div>
          </div>
        </div>

        {/* ================= 分区 3：网络与初始化 ================= */}
        <div className="wizard-section create-section" id={SECTION_IDS[2]}>
          <CreateSectionHead index={3} title={t('lxcWizard.stepNetwork')} />

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionNetwork')}</h3>
            </div>
            <div className="create-row-3-compact">
              <Select
                label={t('lxcWizard.fieldBridge')}
                required
                value={form.bridge}
                onChange={(e) => update('bridge', e.target.value)}
                options={bridgeOptions}
                error={errors.bridge}
              />
              <Input
                label="IPv6"
                hint={t('lxcWizard.fieldIpv6Hint')}
                value={form.ip6}
                onChange={(e) => update('ip6', e.target.value)}
              />
              <Input
                label={t('lxcWizard.fieldVlan')}
                type="number"
                min={1}
                max={4094}
                value={form.vlanTag}
                onChange={(e) => update('vlanTag', e.target.value)}
              />
            </div>
            {/* IPv4 / 网段：与快速部署同一块界面（NicSegmentFields）。
                选网段会把网桥与 VLAN 一起对齐，静态地址由池子预填；DHCP 时
                随请求带上 pool_id，后端按该网段分配。IPv6 在上面的网格里。 */}
            <NicSegmentFields
              value={{
                bridge: form.bridge,
                vlan: form.vlanTag,
                ipMode: form.ipMode,
                ip: form.ip,
                gateway: form.gateway,
                poolId: form.poolId,
              }}
              onChange={patchSegment}
              node={form.node}
              connection={targetConn}
              pools={poolsQuery.data?.pools ?? []}
              /* 网桥清单没到之前先不做自动选择：此时 form.bridge 还是兜底的
                 vmbr0，池按它过滤可能一个都不匹配，会先把用户退回 DHCP；等真实
                 网桥拿到再判一次，结论才是对的。 */
              ready={Boolean(poolsQuery.data) && !bridges.isLoading}
              poolError={
                poolsQuery.isError ? errorMessage(poolsQuery.error) : undefined
              }
              ipError={errors.ip}
            />
            <Switch
              checked={form.firewall}
              onChange={(v) => update('firewall', v)}
              label={t('lxcWizard.enableFirewall')}
              hint={t('lxcWizard.enableFirewallHint')}
            />
          </div>

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionInit')}</h3>
            </div>
            <Notice tone="info" title={t('lxcWizard.noCloudInitTitle')}>
              {t('lxcWizard.noCloudInitPre')}
              <code> /root/.ssh/authorized_keys</code>
              {t('lxcWizard.noCloudInitPost')}
            </Notice>
            <Field
              label={t('lxcWizard.fieldSshKeys')}
              hint={t('lxcWizard.fieldSshKeysHint')}
            >
              <Textarea
                rows={4}
                placeholder="ssh-rsa AAAAB3NzaC1yc2E…"
                value={form.sshKeys}
                onChange={(e) => update('sshKeys', e.target.value)}
              />
            </Field>
            <div className="create-field-grid">
              <Input
                label="DNS"
                hint={t('lxcWizard.fieldDnsHint')}
                value={form.nameserver}
                onChange={(e) => update('nameserver', e.target.value)}
              />
              <Input
                label={t('lxcWizard.fieldTags')}
                hint={t('lxcWizard.fieldTagsHint')}
                value={form.tags}
                onChange={(e) => update('tags', e.target.value)}
              />
            </div>
            <Field label={t('lxcWizard.fieldDescription')}>
              <Textarea
                rows={2}
                value={form.description}
                onChange={(e) => update('description', e.target.value)}
              />
            </Field>
          </div>

          <div className="create-sub">
            <div className="create-sub-head">
              <h3 className="create-sub-title">{t('lxcWizard.sectionStart')}</h3>
            </div>
            <div className="create-switch-row">
              <Switch
                checked={form.startOnBoot}
                onChange={(v) => update('startOnBoot', v)}
                label={t('lxcWizard.startOnBoot')}
              />
              <Switch
                checked={form.start}
                onChange={(v) => update('start', v)}
                label={t('lxcWizard.startNow')}
              />
            </div>
          </div>
        </div>
        </div>
      )}
    </CreatePageShell>
  );
}

/* 汇总行：与虚拟机创建页同一个写法（键在左、值在右，等宽字体可选） */
function SummaryRow({
  label,
  value,
  mono = false,
}: {
  label: string;
  value: string;
  mono?: boolean;
}) {
  return (
    <div className="desc-item">
      <span className="desc-label">{label}</span>
      <span className={`desc-value ${mono ? 'mono' : ''}`}>{value}</span>
    </div>
  );
}
