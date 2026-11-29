/* ==========================================================================
   pvecenter — 创建 LXC 容器向导
   ==========================================================================

与虚拟机向导刻意**分开**（而不是在 VmCreateWizard 里加分支）：两者的必填项
几乎不重叠 —— 容器要的是「系统模板 + rootfs 容量」而不是「ISO + 磁盘总线」，
初始化靠「root 口令 + SSH 公钥」而不是 cloud-init。硬塞进一个向导会让双方都
冒出一堆条件渲染，改哪边都容易碰坏另一边。

流程：基本信息 → 资源 → 网络与初始化 → 后台任务执行。

同一个弹窗里还有一个「快速部署」模式（QuickDeployForm）：选规格 → 选位置 →
起名即可下发，适合标准容器。两者用一个开关切换 —— 入口只有一个，用户不必
先想清楚「我该进哪个页面」。
*/

import { useEffect, useMemo, useRef, useState } from 'react';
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
import { Modal } from './ui/Modal';
import { Button } from './ui/Button';
import {
  Checkbox,
  Field,
  Input,
  SegmentedControl,
  Select,
  Switch,
  Textarea,
} from './ui/Input';
import { Notice } from './ui/EmptyState';
import { Spinner } from './ui/Spinner';
import { NodePicker } from './NodePicker';
import { QuickDeployForm } from './QuickDeployForm';
import { SystemTemplatePicker } from './SystemTemplatePicker';
import { NicSegmentFields, type IpMode, type SegmentValue } from './NicSegmentFields';
import { ctTemplatePickItems } from '../utils/templatePick';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { useNodeStorages } from '../hooks/useNodeStorages';
import { useNodeBridges } from '../hooks/useNodeBridges';
import { useTaskRunner } from '../hooks/useTaskRunner';
import { useT, type TFunc } from '../i18n';
import type { LxcCreateNetwork, LxcCreateRequest } from '../api/types';

type StepIndex = 0 | 1 | 2;

/** 两种下单方式：快速（选规格）与自定义（逐步填写） */
type CreateMode = 'quick' | 'custom';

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

function validate(step: StepIndex, f: FormState, t: TFunc): Errors {
  const e: Errors = {};
  if (step === 0) {
    if (!f.node) e.node = t('lxcWizard.errNode');
    if (!f.name.trim()) e.name = t('lxcWizard.errName');
    else if (f.name.length > 63) e.name = t('lxcWizard.errNameLength');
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
  open: boolean;
  onClose: () => void;
  onCreated?: (vmid: number) => void;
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
}

export function LxcCreateWizard({
  open,
  onClose,
  onCreated,
  initialTemplate,
  initialNode,
  initialConnection,
}: LxcCreateWizardProps) {
  const t = useT();
  const toast = useToast();
  const { isAdmin } = useAuth();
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

  const [step, setStep] = useState<StepIndex>(0);
  const [form, setForm] = useState<FormState>(INITIAL);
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
   * 快速部署 / 自定义部署。默认选快速 —— 绝大多数创建都是「标准机器」；
   * 管理员还没定义任何规格时退回自定义（否则一进来就是个空的选择区）。
   * 用户手动切过之后，就不再被自动改回去。
   */
  const [mode, setMode] = useState<CreateMode>('quick');
  const modeTouchedRef = useRef(false);
  /** 用户主动切换：记下来，别再被「有没有规格」的自动判断覆盖 */
  const pickMode = (next: CreateMode) => {
    modeTouchedRef.current = true;
    setMode(next);
  };

  const update = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));

  /* 每次打开都从干净状态开始 */
  useEffect(() => {
    if (!open) return;
    setStep(0);
    /* 从系统模板卡片进来时带上了目标节点与模板（见 props 注释）。
       三个值必须一起落：只给模板不给节点，选中的 volid 不在当前节点的模板
       列表里，下拉会显示成空值 —— 看着像预选失败。 */
    setForm({
      ...INITIAL,
      ...(initialNode ? { node: initialNode } : {}),
      ...(initialTemplate ? { ostemplate: initialTemplate } : {}),
    });
    if (initialConnection) setTargetConn(initialConnection);
    setErrors({});
    setMode('quick');
    modeTouchedRef.current = false;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  /* ---- 基础数据 ---- */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    enabled: open,
    staleTime: 60_000,
  });

  /* 规格表：只为「默认用哪种模式」而读。表单自己也读同一份，react-query 缓存
     共用，不会多一次请求 */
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
     无差别清空就等于把预选抹掉。 */
  useEffect(() => {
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
    queryKey: ['lxc-templates', targetConn, form.node],
    queryFn: () => lxcApi.templates(form.node, targetConn),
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

  /* ---- 步骤导航 ---- */
  const goNext = () => {
    const e = validate(step, form, t);
    setErrors(e);
    if (Object.keys(e).length > 0) return;
    if (step < 2) setStep((s) => (s + 1) as StepIndex);
  };

  const goPrev = () => {
    if (step > 0) setStep((s) => (s - 1) as StepIndex);
  };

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
      onCreated?.(created.vmid);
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

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('lxcWizard.title')}
      description={t('lxcWizard.desc')}
      size="lg"
      footer={
        /* 快速模式自带提交按钮（在表单末尾），这里不再重复一套 footer */
        mode === 'quick' ? undefined : (
        <div className="wizard-footer">
          {/* 左侧放进度：底部只有两个按钮时整条 footer 会显得很空，
              而「第几步 / 共几步」正是向导里最该一直看得见的信息 */}
          <span className="wizard-footer-step">
            {t('lxcWizard.footerStep', {
              n: step + 1,
              total: steps.length,
              label: steps[step],
            })}
          </span>
          <div className="wizard-footer-actions">
            <Button
              variant="secondary"
              onClick={step === 0 ? onClose : goPrev}
              disabled={submitting}
            >
              {step === 0 ? t('common.cancel') : t('lxcWizard.prev')}
            </Button>
            {step < 2 ? (
              <Button variant="primary" onClick={goNext}>
                {t('lxcWizard.next')}
              </Button>
            ) : (
              <Button
                variant="primary"
                onClick={submit}
                loading={submitting}
                disabled={blocked}
                /* 被挡住的原因有两种，出口也不同：额度超限要说清是「规格太大」，
                   全局用尽则分身份说（管理员去设置里改，普通用户找管理员） */
                title={
                  blocked
                    ? quotaOver.length
                      ? t('lxcWizard.quotaSpecOver')
                      : isAdmin
                        ? t('lxcWizard.quotaExhausted')
                        : t('quota.askAdmin')
                    : undefined
                }
              >
                {t('lxcWizard.create')}
              </Button>
            )}
          </div>
        </div>
        )
      }
    >
      {/* ---- 快速 / 自定义：入口只有一个，不必先想清楚该进哪个页面 ---- */}
      <div className="flex items-center gap-12 flex-wrap mb-16">
        <SegmentedControl<CreateMode>
          value={mode}
          onChange={pickMode}
          ariaLabel={t('lxcWizard.modeAria')}
          options={[
            { label: t('lxcWizard.modeQuick'), value: 'quick' },
            { label: t('lxcWizard.modeCustom'), value: 'custom' },
          ]}
        />
        <span className="fs-sm text-muted">
          {mode === 'quick'
            ? t('lxcWizard.modeQuickHint')
            : t('lxcWizard.modeCustomHint', { steps: steps.join(' → ') })}
        </span>
      </div>

      {mode === 'quick' ? (
        /* 快速模式自带提交按钮（在表单末尾），所以上面的 footer 让位 */
        <QuickDeployForm
          open={open}
          kind="lxc"
          onCreated={onCreated}
          onClose={onClose}
          onSwitchToCustom={() => pickMode('custom')}
        />
      ) : (
        <>
      {/* ---- 步骤条 ---- */}
      <div className="wizard-steps" role="list" aria-label={t('lxcWizard.stepsAria')}>
        {steps.map((label, i) => (
          <div
            key={label}
            role="listitem"
            className={`wizard-step ${i === step ? 'is-active' : ''} ${
              i < step ? 'is-done' : ''
            }`}
          >
            <span className="wizard-step-num" aria-hidden="true">
              {i + 1}
            </span>
            <span className="wizard-step-label">{label}</span>
            {i < steps.length - 1 ? (
              <span className={`wizard-connector ${i < step ? 'is-done' : ''}`} aria-hidden="true" />
            ) : null}
          </div>
        ))}
      </div>

      <div className="wizard-body">
        {/* ================= 第 1 步：基本信息 ================= */}
        {step === 0 ? (
          <div className="wizard-section">
            {/* 容器额度：只在管理员设了额度时出现，没设就是不限 */}
            {quota?.limited ? (
              <Notice
                tone={quota.can_create ? 'info' : 'warning'}
                title={
                  quota.can_create
                    ? t('lxcWizard.quotaRemaining', { n: quota.remaining ?? 0 })
                    : t('lxcWizard.quotaExhausted')
                }
              >
                {/* 用尽时的「总量 / 已用」只给管理员（同虚拟机向导） */}
                {quota.can_create
                  ? t('lxcWizard.quotaUsed', {
                      quota: quota.quota ?? 0,
                      used: quota.used,
                    })
                  : isAdmin
                    ? t('lxcWizard.quotaUsedUp', {
                        quota: quota.quota ?? 0,
                        used: quota.used,
                      })
                    : t('quota.askAdmin')}
                {/* 与虚拟机额度分开记账：说清楚，免得管理员以为被虚拟机占掉了 */}
                {t('lxcWizard.quotaIndependent')}
                {quota.count_error ? (
                  <>
                    {t('lxcWizard.quotaCountError', { err: quota.count_error })}
                  </>
                ) : null}
              </Notice>
            ) : null}

            {/* 按人分配的额度：与上面那份「全局台数上限」是两层，这里报的是「我名下」 */}
            {mySummary ? (
              <Notice tone={quotaOver.length ? 'warning' : 'info'}>
                {t('lxcWizard.quotaSpecRemaining', { summary: mySummary })}
                {quotaOver.length ? ` ${t('lxcWizard.quotaSpecOver')}` : ''}
              </Notice>
            ) : null}

            <div className="wizard-section-title">{t('lxcWizard.sectionNodeName')}</div>
            <div className="form-grid">
              {/* 限宽必须包在外层：给 Select 传 style 只会缩窄内层输入框，
                  箭头（相对外层容器定位）会飘到框外 */}
              {regionOptions.length > 1 ? (
                <div className="field-compact">
                  <Select
                    label={t('vmCreate.fieldRegion')}
                    value={region}
                    onChange={(e) => setRegion(e.target.value)}
                    options={regionOptions}
                    hint={t('vmCreate.fieldRegionHint')}
                  />
                </div>
              ) : null}
              <div className="field-compact">
                <Select
                  label={t('lxcWizard.fieldConn')}
                  value={targetConn}
                  onChange={(e) => setTargetConn(e.target.value)}
                  options={connectionOptions}
                  hint={t('lxcWizard.fieldConnHint')}
                />
              </div>
              <Field
                label={t('lxcWizard.fieldNode')}
                required
                error={errors.node}
                hint={
                  nodesQuery.isError
                    ? errorMessage(nodesQuery.error)
                    : t('lxcWizard.fieldNodeHint')
                }
              >
                <NodePicker
                  nodes={nodesQuery.data ?? []}
                  value={form.node}
                  onChange={(node) => update('node', node)}
                  loading={nodesQuery.isLoading}
                />
              </Field>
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

            <div className="wizard-section-title">{t('lxcWizard.sectionTemplate')}</div>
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
              hint={t('templatePicker.ctHint')}
            >
              <SystemTemplatePicker
                kind="ct"
                items={templatePickItems}
                value={form.ostemplate}
                onChange={(next) => update('ostemplate', next)}
              />
            </Field>
          </div>
        ) : null}

        {/* ================= 第 2 步：资源 ================= */}
        {step === 1 ? (
          <div className="wizard-section">
            <div className="wizard-section-title">{t('lxcWizard.sectionDisk')}</div>
            <div className="form-grid">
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

            <div className="wizard-section-title">{t('lxcWizard.sectionCompute')}</div>
            <div className="form-grid">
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
              <Input
                label={t('lxcWizard.fieldCores')}
                type="number"
                min={1}
                max={128}
                value={form.cores}
                onChange={(e) => update('cores', Number(e.target.value) || 0)}
                error={errors.cores}
              />
            </div>

            <div className="wizard-section-title">{t('lxcWizard.sectionAttrs')}</div>
            <Switch
              checked={form.unprivileged}
              onChange={(v) => update('unprivileged', v)}
              label={t('lxcWizard.unprivileged')}
              hint={t('lxcWizard.unprivilegedHint')}
            />
            <div className="mt-8">
              <div className="field-label">{t('lxcWizard.features')}</div>
              <div className="flex flex-col gap-4 mt-4">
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
        ) : null}

        {/* ================= 第 3 步：网络与初始化 ================= */}
        {step === 2 ? (
          <div className="wizard-section">
            <div className="wizard-section-title">{t('lxcWizard.sectionNetwork')}</div>
            <div className="form-grid">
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

            <div className="wizard-section-title">{t('lxcWizard.sectionInit')}</div>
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
            <Field label={t('lxcWizard.fieldDescription')}>
              <Textarea
                rows={2}
                value={form.description}
                onChange={(e) => update('description', e.target.value)}
              />
            </Field>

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
        ) : null}
      </div>

      <div className="mt-16 flex items-center gap-8">
        <span className="fs-sm text-muted">
          {t('lxcWizard.footerProgress', { n: step + 1, total: steps.length })}
        </span>
      </div>
        </>
      )}
    </Modal>
  );
}
