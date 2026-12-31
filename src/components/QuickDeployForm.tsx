/* ==========================================================================
   pvecenter — 快速部署表单

   原来这是一个独立页面（/deploy，侧边栏「快速部署」）。但「部署」和「创建」
   本来就是同一件事的两种做法：一页下单适合标准机器，六步向导适合要调 NUMA /
   PCI 直通 / 多网卡多磁盘的机器。做成两个入口后，用户得先想清楚「我该进哪个
   页面」—— 而这个问题本身就不该存在。

   现在它内嵌在「新建虚拟机」（/vms/new）与「新建容器」（/lxc/new）的同一个
   页面里，顶部一个「快速部署 / 自定义配置」开关切换，入口只有一个。两者共用
   同一张连续纸面（.create-surface）与同一套分区标题，不再各自成卡片。

   部署位置是**三级联动**：区域 / 机房 → 目标 PVE 集群 → 节点。选定集群后按
   各节点的内存 / CPU / 磁盘空闲度打分，自动落到较宽裕的一台；用户手动选过
   之后不再覆盖（见下面的推荐与 pickNode）。位置收在**一行摘要 + 可展开**里，
   网络那块系统会自动选网段，地址默认由 DHCP 下发；切到静态时预填空闲地址，
   **单台时地址仍可手改**（就摆在结果条里的地址卡上，与多台的逐台地址同一套
   卡片，只是只有一张）；镜像之后紧跟一块「存储」（可选的额外数据盘，见
   ExtraDiskSection），登录信息独立成块再放其后
   （用户名随系统确定，密码在此设置）；完整克隆的开关放在镜像区标题栏右上角，
   打开后存储下拉直接出现在镜像下方，不再有「高级选项」折叠。

   规格首屏按容器宽度自适应：先每档一张入口，再补上各档的下一档，张数正好铺满
   一行（最多 8 张），标题栏「查看更多规格」再打开完整选择器；镜像快捷卡**只排
   一行**，显示哪些由管理员在系统模板页勾选的默认镜像决定，一行能放几张由容器
   实际宽度算（ResizeObserver），放不下的从行尾「更多模板」进入完整列表。同一
   镜像的多个节点副本只占一张；配置态下不再按发行版去重（管理员选了两版就都
   显示），未配置时回退到原规则。镜像**不沿用上次的选择**：每次打开都是未选
   状态，由用户自己确认。

   顺序按运维的实际填写习惯排：**先起名，再选规格与位置，最后选镜像与网络**。
   规格由管理员在「设置 → 资源规格」里定义，用户不必自己算核数与内存。

   两个刻意的固定做法：

   * **克隆方式**：初值取「设置 → 创建默认值」里的面板默认（未配置即链接克隆），
     「系统镜像」卡里那个开关紧挨着模板选择器 —— 它决定的正是「这个模板怎么
     变成一台机器」，与模板本就是一回事。存储下拉框只在「磁盘真要落到某个
     存储上」时出现：链接克隆不写任何存储（磁盘留在模板所在存储），摆一个
     必填的下拉框只会让人以为必须选。
   * **DHCP 优先**：默认由所选网段的 DHCP 服务器下发地址，不占用「网络 → IP 地址池」
     里的静态地址。需要固定地址时切到静态，系统从池里自动挑一个空闲地址（可改）；
     一个可用池都没有时静态无从选起，会自动留在 DHCP。

   下单走两条路，但只有一层业务逻辑：数量 1 仍发 POST /api/vms / /api/lxc；
   数量 > 1 发 POST /api/vms/batch / /api/lxc/batch。后端批量入口只在外面加
   「总量配额预检 + VMID 分配 + 逐台结果」，每台仍调用与单台相同的创建主体，
   归属、创建时间、审计、通知不会分成两套实现。

   客户机类型（虚拟机 / 容器）由外层向导决定，本组件不再自选 —— 用户点的就是
   「创建虚拟机」或「创建容器」。
   ========================================================================== */

import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLocation, useNavigate } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  configApi,
  connectionsApi,
  ipPoolsApi,
  lxcApi,
  nodesApi,
  quotaApi,
  templatesApi,
  vmsApi,
} from '../api/endpoints';
import { errorMessage } from '../api/client';
import { invalidateQuota } from '../hooks/quotaCache';
import { getGlobalScope } from '../api/scope';
import { checkGuestSpec, remainingSummary, type QuotaViolation } from '../utils/quotaSpec';
import { isValidGuestName, suggestGuestName } from '../utils/guestName';
import { Button, IconButton } from './ui/Button';
import { Field, Input, Select, Switch } from './ui/Input';
import { Notice } from './ui/EmptyState';
import { Spinner } from './ui/Spinner';
import { NodePicker } from './NodePicker';
import { CreateSectionHead, useCreateAsideSlots, type CreateModeDraft } from './CreatePageLayout';
import { QuotaAvailability } from './QuotaAvailability';
import { SystemTemplatePicker } from './SystemTemplatePicker';
import { SpecPicker, specTierGlyph } from './SpecPicker';
import {
  ExtraDiskSection,
  diskStorageMissing,
  extraDiskInvalid,
  type ExtraDisk,
} from './ExtraDiskSection';
import {
  clonePlacement,
  clusterTemplateItems,
  ctTemplatePickItems,
  elsewhereTemplatesHint,
  featuredTemplateIdentity,
  type TemplateCluster,
  vmTemplatePickItems,
} from '../utils/templatePick';
import { isPathDisabled, SSH_SECURITY_NAV_PATH } from './Sidebar';
import {
  createReturnPath,
  saveCreateDraft,
  templatesPath,
} from '../utils/createDraft';
import {
  IconCheck,
  IconChevronDown,
  IconCloud,
  IconCpu,
  IconEye,
  IconEyeOff,
  IconKey,
  IconLayers,
  IconMinus,
  IconNetwork,
  IconPlus,
  IconStorage,
} from './Icons';
import { OsLogo } from './OsLogo';
import { osFamilyLabel, templateFamily } from '../utils/osFamily';
import { useNodeBridges } from '../hooks/useNodeBridges';
import { useToast } from '../hooks/useToast';
import { useUiPrefs } from '../hooks/useUiPrefs';
import { useAuth } from '../hooks/useAuth';
import { useNodeStorages } from '../hooks/useNodeStorages';
import { useT, type MessageKey } from '../i18n';
import {
  DEFAULT_TIERS,
  specPreviewPicks,
  tierLabel,
  tierOf,
} from '../utils/specTier';
import { ipv4InCidr, isIpv4 } from '../utils/ippool';
import { formatBytes, normalizeSizeText } from '../utils/format';
import { parseVlan } from '../utils/vlan';
import { BatchCreateProgress } from './BatchCreateProgress';
import type { CreateResultPayload } from '../utils/createResult';
import { NicSegmentFields, type IpMode } from './NicSegmentFields';
import type {
  BatchCreateResponse,
  DiskResult,
  LxcCreateRequest,
  NodeInfo,
  VmCreateRequest,
} from '../api/types';

/** 客户机类型：与向导的 kind 对齐（qemu = 虚拟机，lxc = 容器） */
export type QuickDeployKind = 'qemu' | 'lxc';

/**
 * 快速部署各分区的 DOM id。
 *
 * 创建页的吸顶导航按这些 id 跳转、校验失败按 .field-error 定位；抽成常量与
 * 渲染处共用，改名时不会漏掉导航那一半。导出给向导拼 navItems。
 */
export const QUICK_SECTION_IDS = [
  'qd-name',
  'qd-location',
  'qd-config',
  'qd-network',
] as const;

/**
 * 分区内部的字段锚点（名称 / 密码 / 数量）。
 *
 * 校验失败要「定位到具体字段」而不是只滚到分区顶部：名称与密码同在一个
 * 分区里，只滚到分区开头时密码框可能还在折叠区外，用户仍要自己找。
 * 与 QUICK_SECTION_IDS 一样导出给向导复用。
 */
export const QUICK_FIELD_IDS = {
  name: 'qd-field-name',
  quantity: 'qd-field-quantity',
  password: 'qd-field-password',
} as const;

/** GB → MB（规格里存 MB，界面上说 GB） */
const gb = (mb: number) => Math.round(mb / 1024);

/** 首屏最多铺几张规格卡（容器再宽也不超过；其余走「查看更多规格」）。 */
const SPEC_PREVIEW_MAX = 8;

/** 首屏一张规格卡的合理最小宽度与卡间距：用来按容器宽度算出「这一行能放几张」，
    宁可估窄一点 —— 卡片不参与收缩，估宽了只会让最后一张被滚动容器切开。 */
const SPEC_CARD_MIN_WIDTH = 172;
const SPEC_CARD_GAP = 8;

/** 镜像快捷卡不设「最多几张」：显示哪些由系统模板页的默认镜像决定，
 *  一行能放几张由容器实际宽度算（见 quickTemplateCards）。 */

/** 镜像行的固定顺序：实时系统盘容量从小到大，读不到垫底，同容量按名称稳定排 */
function clusterByDisk(a: TemplateCluster, b: TemplateCluster): number {
  return (
    (a.representative.capacityBytes ?? Infinity) -
      (b.representative.capacityBytes ?? Infinity) ||
    a.name.localeCompare(b.name, undefined, { numeric: true })
  );
}

/** 镜像卡里「非文字」部分的宽度：左右内边距 22 + 边框 2 + 图标 34 + 图文间距 10 */
const IMAGE_CARD_CHROME = 68;

/** 选中时名称后的勾选圆点：15px 圆点 + 6px 间距（估算卡宽时预留） */
const IMAGE_CARD_CHECK = 21;

/** 名称 / 读数文字列的宽度上限：再长就让名称省略、读数折成两行，卡片不无限变宽 */
const IMAGE_TEXT_MAX = 190;

/** 卡片间距 */
const IMAGE_GAP = 8;

/** 「更多模板」卡的最小宽度：比文字宽一点，和旁边的镜像卡才成比例（与 CSS 同值） */
const IMAGE_MORE_MIN_WIDTH = 132;

/** 卡片宽度按文字实际宽度算，用 canvas 量最省事；没有 canvas 时按字符数粗估 */
let measureCanvas: CanvasRenderingContext2D | null | undefined;
function textWidth(text: string, font: string): number {
  if (measureCanvas === undefined) {
    measureCanvas =
      typeof document === 'undefined'
        ? null
        : document.createElement('canvas').getContext('2d');
  }
  if (!measureCanvas) return text.length * 7;
  measureCanvas.font = font;
  return measureCanvas.measureText(text).width;
}

/**
 * 越界维度 → 界面词条。
 *
 * 单台封顶（``max_*``）与对应的总量维度并成一项：用户能做的动作都是「把这一项
 * 调小」，分开列只会让提示变长。额度被顶掉时必须说清是**哪一项** —— 只说
 * 「超出额度」的话，用户还得自己拿规格去对剩余读数。
 */
const QUOTA_FIELD_LABEL: Record<QuotaViolation, MessageKey> = {
  count: 'quota.fieldLabel.count',
  cores: 'quota.fieldLabel.cores',
  max_cores: 'quota.fieldLabel.cores',
  memory_mb: 'quota.fieldLabel.memory',
  max_memory_mb: 'quota.fieldLabel.memory',
  disk_gb: 'quota.fieldLabel.disk',
  max_disk_gb: 'quota.fieldLabel.disk',
};

/**
 * 快速部署的一张网卡。
 *
 * 主网卡（列表第一张）额外走「IP 池自动挑地址」那套，附加网卡手填即可 ——
 * 快速部署要的是「少填几个空就下单」，不是把自定义向导整个搬过来。
 */
interface QuickNic {
  id: string;
  bridge: string;
  /** VLAN 标签（PVE 的 tag）；'' = 不划 VLAN */
  vlan: string;
  /** 速率上限（MB/s）；'' = 不限速 */
  rate: string;
  ipMode: IpMode;
  ip: string;
  gateway: string;
  /** 选中的 IP 池（只有主网卡用） */
  poolId: string;
}

let nicSeq = 0;

function blankNic(ipMode: IpMode = 'dhcp'): QuickNic {
  nicSeq += 1;
  return {
    id: `nic-${nicSeq}`,
    bridge: '',
    vlan: '',
    rate: '',
    ipMode,
    ip: '',
    gateway: '',
    poolId: '',
  };
}

/** 批量命名的序号从 1 开始；``[i:02]`` 表示至少两位、不足补零。
    界面提示写的是方括号，模板默认值和旧草稿用的是花括号，两种都认：
    只认一种会让照着提示输入的用户拿到带括号的字面名称。 */
function expandName(pattern: string, base: string, index: number): string {
  return pattern
    .replace(/[\{\[]name[}\]]/g, base)
    .replace(
      /[\{\[]i(?::(\d+))?[}\]]/g,
      (_match, width: string | undefined) => {
        const digits = Number(width || 0);
        return digits > 0 ? String(index).padStart(digits, '0') : String(index);
      },
    )
    .trim();
}

export interface QuickDeployFormProps {
  /** 创建页是否处于激活状态：关闭时停掉所有取数，激活时把表单重置为干净状态 */
  open: boolean;
  /** 由外层向导决定，本组件不再自选类型 */
  kind: QuickDeployKind;
  /** 创建成功（拿得到 VMID 时带上；第二参数是落点节点，第三是机器名，第四是
   *  「建成了但有警告」的说明，第五是额外硬盘逐块结果，供列表页的结果卡
   *  如实标注每块硬盘是否加上） */
  onCreated?: (
    vmid: number,
    node?: string,
    name?: string,
    warn?: string,
    diskResults?: DiskResult[],
  ) => void;
  /**
   * 批量下发的每一台都落定后回调一次。创建页据此跳回列表，并把逐台结果作为
   * 提示卡带过去（见 BatchCreateProgress.onSettled）。
   */
  onBatchFinished?: (payload: CreateResultPayload) => void;
  /** 取消 / 返回列表 */
  onClose: () => void;
  /** 没有可用规格时，提示里引导到同页的自定义配置（摘要里不再放这个入口） */
  onSwitchToCustom: () => void;
  /**
   * 从自定义配置切过来时，那边已经填好的同一批字段（名称 / 标签 / 位置）。
   * 只在**打开那一刻**当初值用，之后表单完全归用户。
   */
  draft?: CreateModeDraft;
  /**
   * 用户在本表单里改了上面那批字段。外层只把它记进 ref（不进 state），
   * 切到自定义配置时据此回填 —— 所以这里不要求调用方做防抖。
   */
  onDraftChange?: (draft: CreateModeDraft) => void;
  /**
   * 上次「去准备模板」之前留下的整份表单（见 utils/createDraft）。
   * 只在**打开那一刻**当初值用；密码不在快照里，所以也要重新填。
   */
  resume?: QuickDeploySnapshot;
}

/**
 * 快速部署的整份表单快照。
 *
 * 没有模板时，用户唯一能走的一步是去模板页准备一张；那一趟回来不该把已经
 * 填好的东西重打一遍。这里刻意**不含密码**：草稿进 sessionStorage，而密码是
 * 用完就该消失的东西，为了省一次输入把它写进浏览器存储不值。
 */
export interface QuickDeploySnapshot {
  name: string;
  quantity: number;
  namePattern: string;
  tags: string;
  specId: string;
  targetConn: string;
  region: string;
  node: string;
  storage: string;
  fullClone: boolean;
  ciUser: string;
  manage: boolean;
  nics: QuickNic[];
  extraDisks: ExtraDisk[];
}

export function QuickDeployForm({
  open,
  kind,
  onCreated,
  onBatchFinished,
  onClose,
  onSwitchToCustom,
  draft,
  onDraftChange,
  resume,
}: QuickDeployFormProps) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { hasPermission, isAdmin } = useAuth();
  /* 管理员仍能看到已下线模板并选择；普通用户由后端过滤。 */
  const canSeeHiddenTemplates = hasPermission('template.manage');
  const asideSlots = useCreateAsideSlots();
  const isVm = kind === 'qemu';
  /* 建机权限随类型走：虚拟机 vm.create、容器 ct.create */
  const canCreate = hasPermission(isVm ? 'vm.create' : 'ct.create');
  const navigate = useNavigate();
  const location = useLocation();

  /* ---- 选择项 ---- */
  const [name, setName] = useState('');
  /* 批量下发：1 = 保持原来的单台表单与单台接口；>1 才走 /vms/batch。
     命名模板只在前端展开，后端收到的仍是完整、互不相同的 name。 */
  const [quantity, setQuantity] = useState(1);
  const [namePattern, setNamePattern] = useState('{name}-{i:02}');
  const [batchResult, setBatchResult] = useState<BatchCreateResponse | null>(null);
  const [tags, setTags] = useState('');
  const [specId, setSpecId] = useState('');
  const [targetConn, setTargetConn] = useState('');
  /* 三级位置选择：区域 / 机房 → 目标 PVE 集群 → 节点。
     区域只是连接上的一个标签，先选它把集群与节点收窄到一个机房内。 */
  const [region, setRegion] = useState('');
  const [node, setNode] = useState('');
  const [templateRef, setTemplateRef] = useState(''); // "node:vmid"
  const [osTemplate, setOsTemplate] = useState('');
  const [storage, setStorage] = useState('');
  /* 完整克隆：关 = 链接克隆（秒级完成、不额外占空间，但磁盘依赖模板）。
     开启后把模板磁盘整份复制到所选存储 —— 创建慢一些、多占一份空间，换来的是
     这台机器与模板彻底脱钩（模板删改都不影响它）。与自定义部署是同一件事。
     初值不是写死的 false：打开时按面板默认（见下面的预填效果）落一次。 */
  const [fullClone, setFullClone] = useState(false);
  /* 额外数据盘：规格里的磁盘是系统盘，这里加的是随实例一起建的数据盘 */
  const [extraDisks, setExtraDisks] = useState<ExtraDisk[]>([]);
  /* 默认 DHCP：地址由所选网段的 DHCP 服务器下发；要固定地址再切静态，
     网段与地址由下面的 effect 自动挑 */
  const [nics, setNics] = useState<QuickNic[]>(() => [blankNic()]);
  const [ciUser, setCiUser] = useState('root');
  const [password, setPassword] = useState('');
  /* 密码默认遮住；合并到「实例名称与登录」后它是这一段里唯一需要核对的
     敏感值，给一个显隐按钮比让人盲打好 */
  const [showPassword, setShowPassword] = useState(false);
  /* 自动生成一个强随机初始密码。去掉 0/O/1/l/I 这类易混字符；生成后直接
     亮出明文 —— 密码看不见的话，用户没法抄下来，也判断不了它够不够强。 */
  const generatePassword = () => {
    const alphabet =
      'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%^&*';
    const bytes = new Uint32Array(16);
    crypto.getRandomValues(bytes);
    setPassword(
      Array.from(bytes, (n) => alphabet[n % alphabet.length]).join(''),
    );
    setShowPassword(true);
  };
  /* 「初始登录」子块的组标签 id：视觉上是子块，语义上也得是一个命名的 group */
  const loginGroupId = useId();
  /* 接入安全管控：把面板公钥写进 cloud-init，机器起来后自动登记为受管主机。
     与「自定义部署」向导里的那个开关同一套后端能力。 */
  const [manage, setManage] = useState(false);
  const [busy, setBusy] = useState(false);

  /* 「SSH 安全」入口被面板级开关关掉时，「接入安全管控」整个收起来（见下面的
     渲染）：勾了它机器会被登记成受管主机，而看这些主机的地方（SSH 安全 /
     登录审计 / 端口进程 / 安全基线）都进不去了 —— 留一个「勾了没处看」的
     开关只会让人困惑。
     取值一并钉住：先勾上、之后入口被关掉时，不会把 true 悄悄提交上去。 */
  const navDisabled = useUiPrefs().nav_disabled;
  const sshNavOff = isPathDisabled(SSH_SECURITY_NAV_PATH, navDisabled);
  const manageOn = manage && !sshNavOff;

  /** 用户自己点过 IP 获取方式：之后不再被「有没有可用网段」的自动判断覆盖 */

  /** 已经按面板默认值预选过克隆方式：每次打开只填一次，不覆盖用户的选择 */
  const cloneDefaultRef = useRef(false);

  /** 已经按面板默认值预选过「接入安全管控」：同样每次打开只填一次 */
  const manageDefaultRef = useRef(false);

  /* 用户手动选过节点：之后不再被「按资源空闲度推荐」的自动选择覆盖。
     换集群时复位（新集群的节点是另一批，推荐也该重算）。 */
  const nodeTouchedRef = useRef(false);

  /* 位置与镜像可以收起；**规格区不行**：默认就以卡片常驻展示，
     想看得更全再点「查看更多规格」展开完整列表。 */
  const [placeOpen, setPlaceOpen] = useState(true);
  /* 规格：默认只摆几张预设卡，点「查看更多规格」展开完整列表 */
  const [specAllOpen, setSpecAllOpen] = useState(false);
  /* 镜像：未选中时先给 4 张快捷卡，点「查看全部」再打开完整模板列表 */
  const [imageOpen, setImageOpen] = useState(false);

  /** 主网卡：IP 池自动挑地址那套只作用于它 */
  const primaryNic = nics[0];

  /* 批量下发：N 台共用同一份网络配置，静态地址会让它们撞在同一个 IP 上 */
  const batchMode = quantity > 1;

  const updateNic = (index: number, patch: Partial<QuickNic>) => {
    setNics((prev) => prev.map((n, i) => (i === index ? { ...n, ...patch } : n)));
  };


  /* 自定义部署那边带过来的初值：只在打开那一刻读。放 ref 是为了不让 draft 的
     后续变化重跑下面的重置效果 —— 用户之后再在那边改了什么，切回来时会重新
     挂载，那时读到的自然是新值。 */
  const draftSeedRef = useRef<CreateModeDraft | undefined>(draft);
  draftSeedRef.current = draft;
  /* 带过来的节点要单独排队落：位置这块有两条效果会动它（换主机时清空、没有
     手选时按空闲度推荐），在重置效果里直接 setNode 会被它们接着覆盖掉。
     这两个 ref 记录「还欠一个节点没落」，由下面那个效果在主机定下来后落。 */
  const seedNodeRef = useRef('');
  const seedConnRef = useRef('');
  /* 「去准备模板」带回来的整份快照：只在打开那一刻读（见下面的重置效果），
     由外层负责「只传一次」，切模式重新挂载时不会再把旧值盖回来。 */
  const resumeSeedRef = useRef<QuickDeploySnapshot | undefined>(resume);
  resumeSeedRef.current = resume;
  /* 快照里的存储要等节点落定之后再放：换节点那条效果会把存储清空，
     早一步放上去等于白放。 */
  const resumeStorageRef = useRef<{ node: string; storage: string } | null>(null);

  /* 「去准备模板」：把整张单子存成草稿再跳模板页。模板页顶上挂着一条返回条，
     回来自动落回这些值（见 utils/createDraft 与 Templates 页）。 */
  const goPrepareTemplates = () => {
    const snapshot: QuickDeploySnapshot = {
      name,
      quantity,
      namePattern,
      tags,
      specId,
      targetConn,
      region,
      node,
      storage,
      fullClone,
      ciUser,
      manage: manageOn,
      nics,
      extraDisks,
    };
    saveCreateDraft(isVm ? 'qemu' : 'lxc', 'quick', snapshot);
    navigate(
      templatesPath(
        createReturnPath(location.pathname, location.search),
        isVm ? 'qemu' : 'lxc',
      ),
    );
  };

  /* 每次打开都从干净状态开始：弹窗关闭时组件并没有卸载，残留的字段会带到下一台。
     名称 / 标签 / 主机与区域若换了模式带过来（draft），就落在初值上而不是空串：
     用户刚在自定义那边填好的东西，切过来还要重打一遍是最没道理的。 */
  useEffect(() => {
    if (!open) return;
    const seed = draftSeedRef.current;
    /* 整份快照优先于「换模式带过来的那几个字段」：它才是用户上一次的完整意图。
       这里**不清** ref：StrictMode 下同一个挂载点的效果会跑两遍，清掉之后第二遍
       就会把表单重置成默认值；一次性由外层负责（首帧之后不再传 resume）。 */
    const snapshot = resumeSeedRef.current;
    setName(snapshot?.name ?? seed?.name ?? '');
    setQuantity(snapshot?.quantity ?? 1);
    setNamePattern(snapshot?.namePattern ?? '{name}-{i:02}');
    setBatchResult(null);
    setTags(snapshot?.tags ?? seed?.tags ?? '');
    setSpecId(snapshot?.specId ?? '');
    setNode('');
    seedNodeRef.current = snapshot?.node ?? seed?.node ?? '';
    seedConnRef.current = snapshot?.targetConn ?? seed?.targetConn ?? '';
    setTemplateRef('');
    setOsTemplate('');
    setStorage(snapshot?.storage ?? '');
    resumeStorageRef.current =
      snapshot?.node && snapshot.storage
        ? { node: snapshot.node, storage: snapshot.storage }
        : null;
    setExtraDisks(snapshot?.extraDisks ?? []);
    setNics(snapshot?.nics?.length ? snapshot.nics : [blankNic()]);
    setCiUser(snapshot?.ciUser ?? 'root');
    setPassword('');
    setManage(snapshot?.manage ?? false);
    /* 克隆方式回到面板默认值（下面那个效果会按「设置 → 创建默认值」预选）；
       先落回链接克隆是为了「默认值还没取回来」时不残留上一次的选择 ——
       上一次开了完整克隆就悄悄沿用下去，等于替用户改了磁盘语义 */
    setFullClone(snapshot?.fullClone ?? false);
    /* 有快照时不再套面板默认值：恢复出来的是用户自己确认过的组合，
       再让默认值盖一遍，等于把他挑的完整克隆 / 接入管控悄悄改回去。 */
    cloneDefaultRef.current = Boolean(snapshot);
    /* 接入安全管控先落回关闭，再等默认值回来预选：理由同上，别把上一台的勾选
       悄悄带到下一台（默认值还没取回来时也以「关」为准）。 */
    manageDefaultRef.current = Boolean(snapshot);
    nodeTouchedRef.current = false;
    setPlaceOpen(true);
    setSpecAllOpen(false);
    setImageOpen(false);
    /* targetConn / region 不清：保留上次选的主机（多台 PVE 时省一次选择），
       下面那个 effect 只在它为空或不在当前区域里时兜底重选。
       从自定义切过来时以那边的选择为准（非空才覆盖，'全部区域' 不覆盖）。 */
    if (seed?.targetConn) setTargetConn(seed.targetConn);
    if (seed?.region) setRegion(seed.region);
  }, [open]);

  /* 把这批共享字段交回外层：切到自定义部署时，外层据此回填名称 / 标签 / 位置。
     外层只是写一个 ref，不触发重渲染，所以这里不必防抖。 */
  useEffect(() => {
    if (!open || !onDraftChange) return;
    onDraftChange({ name, tags, targetConn, region, node });
  }, [open, onDraftChange, name, tags, targetConn, region, node]);

  /* ---- 数据 ---- */
  const specsQuery = useQuery({
    queryKey: ['config', 'specs'],
    queryFn: configApi.getSpecs,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  /* 面板默认克隆方式（服务端设置，见「设置 → 创建默认值」）。这里只当**初值** */
  const vmDefaultsQuery = useQuery({
    queryKey: ['config', 'vm-defaults'],
    queryFn: configApi.getVmDefaults,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  /* 按面板默认值预选克隆方式。只在每次打开后**第一次**拿到默认值时填一次：
     用户点过那个开关之后再回填，等于把他刚改的选择顶掉。 */
  useEffect(() => {
    if (!open || cloneDefaultRef.current || !vmDefaultsQuery.data) return;
    cloneDefaultRef.current = true;
    setFullClone(Boolean(vmDefaultsQuery.data.full_clone));
  }, [open, vmDefaultsQuery.data]);

  /* 按面板默认值预选「接入安全管控」。同样只填一次；用户在下单页改过之后
     不再回填，默认值只是初值。入口被面板关掉时下面渲染里根本不显示这个开关，
     这里填什么都不会提交上去（提交用的是 manageOn）。 */
  useEffect(() => {
    if (!open || manageDefaultRef.current || !vmDefaultsQuery.data) return;
    manageDefaultRef.current = true;
    setManage(Boolean(vmDefaultsQuery.data.manage));
  }, [open, vmDefaultsQuery.data]);

  /* 目标主机列表只有管理员拿得到（/connections 需要 settings.manage）；
     普通用户用面板当前连接 —— 单台 PVE 的面板上本来就该是这样 */
  const connectionsQuery = useQuery({
    queryKey: ['connections'],
    queryFn: connectionsApi.list,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  const nodesQuery = useQuery({
    queryKey: ['nodes', targetConn],
    queryFn: () => nodesApi.list(targetConn),
    enabled: open,
    staleTime: 60_000,
  });

  /* 两处需要选存储：容器建 rootfs；虚拟机开了「完整克隆」时磁盘要有落点。
     虚拟机那条**即使链接克隆也要读**：候选模板里可能有别的节点上、盘在共享存储
     的模板，要不要让它跨过来，取决于所选节点有没有挂载那块存储（见
     utils/templatePick 的 clonePlacement）。多一次请求换「共享存储模板看不见」
     这个坑，值得。
     候选只列**所选节点上**的存储池（含显式带连接，见 useNodeStorages）。 */
  const storagesQuery = useNodeStorages(node, targetConn, open);

  /* 网桥候选：与新建虚拟机 / 新建容器 / 重装共用同一套筛选（见 useNodeBridges）。
     静态地址与 DHCP 都用这块网卡，所以两种模式下候选完全相同。 */
  const bridges = useNodeBridges(node, targetConn, open && Boolean(node));

  /* 只列虚拟机模板：快速部署固定「从模板克隆」（容器走系统模板） */
  const templatesQuery = useQuery({
    queryKey: [
      'templates',
      'all',
      targetConn,
      canSeeHiddenTemplates ? 'withHidden' : 'visible',
    ],
    queryFn: () =>
      templatesApi.list(targetConn, 'qemu', canSeeHiddenTemplates),
    enabled: open && isVm,
    staleTime: 30_000,
  });

  /* 管理员在系统模板页勾选的默认镜像。读不到 / 没配置就回退到全部模板，
     这份配置只影响首屏显示哪些卡，不该让整个创建页因为一次读失败而空掉。 */
  const featuredQuery = useQuery({
    queryKey: [
      'templates',
      'featured',
      'qemu',
      canSeeHiddenTemplates ? 'withHidden' : 'visible',
    ],
    queryFn: () => templatesApi.featured('qemu', canSeeHiddenTemplates),
    enabled: open && isVm,
    staleTime: 30_000,
    retry: false,
  });

  /* 容器快速部署的默认镜像（vztmpl 文件）：与虚拟机模板分开一份配置。 */
  const lxcFeaturedQuery = useQuery({
    queryKey: [
      'templates',
      'featured',
      'lxc',
      canSeeHiddenTemplates ? 'withHidden' : 'visible',
    ],
    queryFn: () => templatesApi.featured('lxc', canSeeHiddenTemplates),
    enabled: open && !isVm,
    staleTime: 30_000,
    retry: false,
  });

  const osTemplatesQuery = useQuery({
    queryKey: [
      'lxc',
      'templates',
      targetConn,
      node,
      canSeeHiddenTemplates ? 'withHidden' : 'visible',
    ],
    queryFn: () =>
      lxcApi.templates(node, targetConn, canSeeHiddenTemplates),
    enabled: open && !isVm && Boolean(node),
    staleTime: 60_000,
    retry: false,
  });

  const poolsQuery = useQuery({
    queryKey: ['ip-pools'],
    queryFn: ipPoolsApi.get,
    /* 静态与 DHCP 都要读：静态按池分配地址；DHCP 用池来确定「接入哪个网段」
       （池记着它的网桥与 VLAN），选完把网卡对齐过去，DHCP 请求就从那条二层
       网络出去。之前这里卡了 ipMode === 'static'，DHCP 模式下连池都不拉，
       界面上自然没有任何网段可选。 */
    enabled: open,
    /* 与后端快照 TTL（10s）对齐：更短拿到的是同一份快照，更长就可能预填一个
       刚被占用的地址，见 app/ippool.py 的 SCAN_TTL_SECONDS。 */
    staleTime: 10_000,
    retry: false,
  });

  const quotaQuery = useQuery({
    queryKey: [isVm ? 'vms' : 'lxc', 'quota'],
    queryFn: isVm ? vmsApi.quota : lxcApi.quota,
    enabled: open,
  });

  /* ---- 派生 ---- */
  const specs = useMemo(
    () =>
      (specsQuery.data?.specs ?? []).filter(
        (s) => s.kind === (isVm ? 'vm' : 'lxc') || s.kind === 'both',
      ),
    [specsQuery.data, isVm],
  );
  const spec = specs.find((s) => s.id === specId);

  /* 第一级：区域 / 机房。标签来自连接上的 region；普通用户拿不到连接列表时
     只剩「全部区域」一项，三级结构仍按同一套渲染，不会缺一级。 */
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

  /* 第二级：区域内的 PVE 集群（一条连接 = 一套 PVE） */
  const scopedConnections = useMemo(() => {
    const list = connectionsQuery.data ?? [];
    if (!region) return list;
    return list.filter((c) => (c.region ?? '').trim() === region);
  }, [connectionsQuery.data, region]);

  const connectionOptions = useMemo(
    () =>
      scopedConnections.map((c) => ({
        /* 标签里**不放主机地址**：普通用户不需要直接连这台 PVE，而「面板接了哪些
           主机、地址是什么」属于管理信息，不该从一个创建表单里漏出去。连接名在
           创建时默认就是主机地址，够认得出是哪台了。 */
        label: `${c.name || c.host}${
          c.active ? t('quickDeploy.currentConn') : ''
        }`,
        value: c.id,
      })),
    [scopedConnections, t],
  );

  /* 默认落在顶栏「集群作用域」选的那一套，其次是兜底连接。
     不指定连接时后端会把所有 PVE 的节点合并返回 —— 那个列表在创建表单里没法用。
     先看作用域：用户刚把作用域切到 B，进向导却默认在 A，多半不是他想要的。
     区域一换，原集群可能不在新范围里，这里会一起重选；节点由下一个 effect 清空重算。 */
  useEffect(() => {
    if (!open) return;
    if (targetConn && scopedConnections.some((c) => c.id === targetConn)) return;
    /* 从自定义部署带过来的主机优先：它是用户刚选定的那一套，不该在这里被
       作用域兜底换掉。清单还没回来时先等 —— 空清单不代表那套主机不存在。
       那套主机确实不在当前区域里，才连同节点一起放弃，回落到默认。 */
    if (seedConnRef.current) {
      if (scopedConnections.length === 0) return;
      if (scopedConnections.some((c) => c.id === seedConnRef.current)) {
        setTargetConn(seedConnRef.current);
        return;
      }
      seedConnRef.current = '';
      seedNodeRef.current = '';
    }
    const target =
      scopedConnections.find((c) => c.id === getGlobalScope()) ??
      scopedConnections.find((c) => c.active) ??
      scopedConnections[0];
    setTargetConn(target?.id ?? '');
  }, [open, targetConn, scopedConnections]);

  /* 换主机：节点、存储、模板都不通用，全部清掉重选。模板本来就要求用户自己确认，
     清掉之后停在「可选模板列表」上，正好是他该做的那一步。
     手动选过节点的标记也一起复位：新集群的节点是另一批，推荐要按新清单重算。 */
  useEffect(() => {
    setNode('');
    setStorage('');
    setTemplateRef('');
    setOsTemplate('');
    nodeTouchedRef.current = false;
  }, [targetConn]);

  /* 第三级：节点。按「内存空闲 55% + CPU 空闲 30% + 磁盘空闲 15%」打分，
     取在线节点里分数最高的一台 —— 内存是建机最常见的瓶颈，权重最高；磁盘
     只作弱参考（快速部署默认链接克隆，几乎不额外占空间）。 */
  const recommendedNode = useMemo(() => {
    const online = (nodesQuery.data ?? []).filter((n) => n.status === 'online');
    if (!online.length) return null;
    const score = (n: NodeInfo) => {
      const memFree =
        (n.maxmem ?? 0) > 0 ? 1 - (n.mem ?? 0) / (n.maxmem ?? 0) : 0;
      const cpuFree = 1 - Math.min(1, Math.max(0, n.cpu ?? 0));
      const diskFree =
        (n.maxdisk ?? 0) > 0 ? 1 - (n.disk ?? 0) / (n.maxdisk ?? 0) : 0;
      return memFree * 0.55 + cpuFree * 0.3 + diskFree * 0.15;
    };
    return [...online].sort((a, b) => score(b) - score(a))[0] ?? null;
  }, [nodesQuery.data]);

  /* 进集群后默认落到推荐节点（节点清单是异步的，等它回来再落一次）。
     用户手动选过之后不再覆盖 —— 「推荐」只是默认值，不是替他做决定。 */
  useEffect(() => {
    if (!open || node || nodeTouchedRef.current) return;
    if (recommendedNode) setNode(recommendedNode.node);
  }, [open, node, recommendedNode]);

  /* 从自定义部署带过来的节点：**放在上面两条之后**落，因为它们会先清空 / 重推
     一台节点，谁最后写谁生效。等主机落到带过来的那一套再落 —— 主机还没定时落
     下去，紧接着的清理效果会把它抹掉；落完标成「手选过」，推荐逻辑不再换它。 */
  useEffect(() => {
    if (!open) return;
    const want = seedNodeRef.current;
    if (!want) return;
    if (seedConnRef.current && targetConn !== seedConnRef.current) return;
    seedNodeRef.current = '';
    seedConnRef.current = '';
    setNode(want);
    nodeTouchedRef.current = true;
  }, [open, targetConn]);

  /** 手动选节点：记下来，别再被推荐逻辑改回去 */
  const pickNode = (next: string) => {
    nodeTouchedRef.current = true;
    setNode(next);
  };

  /* 换节点：节点名不通用，存储与模板也跟着变。模板列表现在按节点收窄了（见
     vmPickItems），旧的那个选中值已经不在候选里 —— 不清掉的话，界面上显示的是
     A 节点的模板、提交出去的却是 B 节点的 node:vmid。 */
  useEffect(() => {
    setStorage('');
    setOsTemplate('');
    setTemplateRef('');
  }, [node]);

  /* 恢复快照里的存储：上面那条「换节点清空」会在节点落定时把 storage 抹掉，
     所以等节点与快照里的一致之后再放回去 —— 放早了就被它清掉。 */
  useEffect(() => {
    const want = resumeStorageRef.current;
    if (!open || !want || node !== want.node) return;
    resumeStorageRef.current = null;
    setStorage(want.storage);
  }, [open, node]);

  /* 网桥默认取节点上的第一个（通常是 vmbr0），所有还没选网桥的网卡一起填上。
     与地址模式无关：先选 DHCP 再切静态、或反过来，这个默认值都留在原地。 */
  useEffect(() => {
    const first =
      bridges.options.find((o) => o.value.startsWith('vmbr')) ?? bridges.options[0];
    const iface = first?.value;
    if (!iface) return;
    setNics((prev) =>
      prev.some((n) => !n.bridge)
        ? prev.map((n) => (n.bridge ? n : { ...n, bridge: iface }))
        : prev,
    );
  }, [bridges.options]);

  /* 存储默认：容器建 rootfs 要 rootdir 存储 */
  useEffect(() => {
    if (isVm || storage) return;
    const first = (storagesQuery.data ?? []).find(
      (s) => s.active && s.content.split(/[,;]/).some((c) => c.trim() === 'rootdir'),
    );
    if (first) setStorage(first.storage);
  }, [storage, storagesQuery.data, isVm]);

  /* 网段 / 地址的判定与联动整块都在 NicSegmentFields 里（与自定义部署共用同一
     份实现）：池的适用范围、选网段对齐网桥与 VLAN、没池时退回 DHCP，一处实现，
     三个入口不会各说各话。这里只负责把池清单与当前网卡值喂给它。 */



  /* 批量下发时每台拿到的是同一份网络配置。主网卡可以静态，但地址必须由 IP 池
     按台分配；附加网卡没有第二套池可用，统一走 DHCP —— 否则 N 台会在第二张
     网卡上撞同一个地址。 */
  useEffect(() => {
    if (!open || !batchMode) return;
    setNics((prev) => {
      const next = prev.map((nic, index) =>
        index > 0 && nic.ipMode !== 'dhcp'
          ? { ...nic, ipMode: 'dhcp' as IpMode }
          : nic,
      );
      return next.some((nic, index) => nic !== prev[index]) ? next : prev;
    });
  }, [open, batchMode]);

  /* 批量静态：N 台要 N 个不同地址，默认从所选网段的空闲表里按台序预填前 N 个。
     用户可以逐台改（池子里没有他要的地址、或想留一段给别的用途），所以真正
     下发的是「预填 + 覆盖表」，表单里那个 IP 输入框这时不参与下发（见 nicIp）。 */
  const batchPool =
    batchMode && primaryNic?.ipMode === 'static'
      ? (poolsQuery.data?.pools ?? []).find((p) => p.id === primaryNic.poolId)
      : undefined;
  const batchIps = batchPool ? batchPool.free.slice(0, quantity) : [];
  /** 批量静态：结果卡改成「本批共享配置 + 逐台地址卡」，不再展示单个 IP */
  const batchStatic = batchMode && primaryNic?.ipMode === 'static';

  /** 逐台手改的地址：只记被改过的那几台，没改的继续用池子预填 */
  const [batchIpEdits, setBatchIpEdits] = useState<Record<number, string>>({});

  /* 换网段：旧地址多半不属于新网段，整份丢掉重新预填 */
  useEffect(() => {
    setBatchIpEdits((prev) => (Object.keys(prev).length ? {} : prev));
  }, [primaryNic?.poolId]);

  /* 改数量：只保留还在范围内的手改值 —— 3 台减到 2 台不该把前两台的修改
     一起清掉，加台时新行自动用池子的预填值 */
  useEffect(() => {
    setBatchIpEdits((prev) => {
      const kept = Object.fromEntries(
        Object.entries(prev).filter(([key]) => Number(key) < quantity),
      );
      return Object.keys(kept).length === Object.keys(prev).length ? prev : kept;
    });
  }, [quantity]);

  /** 某一台最终用的地址（未 trim，输入框要按用户敲的原样显示） */
  const batchIpRaw = (index: number) => batchIpEdits[index] ?? batchIps[index] ?? '';

  /** 主网卡选中的网段（结果卡与地址校验都用这一份） */
  const primaryPool = (poolsQuery.data?.pools ?? []).find(
    (pool) => pool.id === primaryNic?.poolId,
  );

  /* 单台静态地址现在由用户在结果条里直接改：格式 / 撞网关 / 越界就地判定。
     空地址不在这里报（池子预填与提交校验各管一段），只在填了东西但不对时
     提示到地址卡上；批量走逐台地址表，由 batchIpRowError 统一管。 */
  function singleIpProblem(rawValue: string): string | null {
    const raw = rawValue.trim();
    if (!raw) return null;
    const ip = raw.split('/')[0].trim();
    if (!isIpv4(ip)) return t('quickDeploy.errStaticIpInvalid');
    if (primaryPool) {
      if (primaryPool.gateway && ip === primaryPool.gateway.trim()) {
        return t('quickDeploy.errStaticIpGateway');
      }
      /* 池子的网段写法不规范时判不了，跳过这一层，不误伤正常地址 */
      if (ipv4InCidr(ip, primaryPool.subnet) === false) {
        return t('quickDeploy.errStaticIpOutside');
      }
    }
    return null;
  }
  const staticIpError =
    !batchMode && primaryNic?.ipMode === 'static'
      ? (singleIpProblem(primaryNic.ip) ?? undefined)
      : undefined;

  /** 单台静态：结果条里摆一张地址卡，与多台的「逐台地址」同一套样式 */
  const singleStatic = !batchMode && primaryNic?.ipMode === 'static';
  /* 空地址只有「确实该有地址却空着」时才算错：池子清单还没到、网段还没自动
     选中（节点没定 / 刚换节点）、或池子里还有空号（预填马上就到）都算
     「还在路上」，别在第一帧就闪一个红框 */
  const singleIpPending =
    !poolsQuery.data ||
    bridges.isLoading ||
    !primaryNic?.poolId ||
    Boolean(primaryPool && primaryPool.free.length > 0);
  const singleIpInvalid =
    Boolean(staticIpError) ||
    Boolean(singleStatic && !(primaryNic?.ip ?? '').trim() && !singleIpPending);
  const singleIpMsg =
    staticIpError ??
    (singleIpInvalid ? t('quickDeploy.batchIpEmptyRow') : undefined);
  /** 地址已不是池子预填的那一个：卡头给「重新按空闲地址填充」留个入口 */
  const singleIpEdited =
    Boolean(singleStatic) &&
    Boolean((primaryNic?.ip ?? '').trim()) &&
    (primaryNic?.ip ?? '').trim() !== (primaryPool?.free?.[0] ?? '');

  const quota = quotaQuery.data;

  /* 按人分配的额度（资源池）：与上面那份全局台数上限是两层。
     快速部署也要按选中的规格判一次，否则它会绕过自定义向导里的那套预检
     （后端仍然会拒，但用户该在提交前就看到原因）。 */
  const myQuotaQuery = useQuery({
    queryKey: ['quota', 'me'],
    queryFn: quotaApi.mine,
    enabled: open,
    staleTime: 30_000,
    retry: false,
  });
  const myGroup = myQuotaQuery.data?.groups[isVm ? 'vm' : 'ct'];
  const extraDiskGb = extraDisks.reduce((sum, disk) => sum + disk.size, 0);

  /* 单台规格：规格卡上的封顶判断按一台算（与后端 max_* 同口径） */
  const quotaOver = useMemo(
    () =>
      checkGuestSpec(myGroup, {
        count: 1,
        cores: spec?.cores ?? null,
        memory_mb: spec?.memory ?? null,
        disk_gb: spec?.disk ?? null,
      }),
    [myGroup, spec?.cores, spec?.memory, spec?.disk],
  );

  /* 整单资源需求：单台规格 × 台数，额外数据盘也并进单台磁盘。
     后端 check_batch_limits 同样是「封顶逐台看、总量看整批之和」；封顶已由
     上面的 quotaOver 判过，这里只留总量维度，避免把 3 台 × 5 核误判成超
     单台 8 核的封顶。 */
  const perGuestDiskGb =
    spec?.disk != null ? spec.disk + extraDiskGb : extraDiskGb || null;
  const orderCores = spec?.cores != null ? spec.cores * quantity : null;
  const orderMemoryMb = spec?.memory != null ? spec.memory * quantity : null;
  const orderDiskGb = perGuestDiskGb !== null ? perGuestDiskGb * quantity : null;
  const quotaTotalOver = useMemo(
    () =>
      checkGuestSpec(myGroup, {
        count: quantity,
        cores: orderCores,
        memory_mb: orderMemoryMb,
        disk_gb: orderDiskGb,
      }).filter((field) => !field.startsWith('max_')),
    [myGroup, quantity, orderCores, orderMemoryMb, orderDiskGb],
  );

  /* 哪一项超了：同维度去重（核数同时踩上「总量」和「单台上限」时只报一次） */
  const quotaOverLabels = useMemo(
    () =>
      Array.from(
        new Set(
          [...quotaOver, ...quotaTotalOver].map(
            (field) => t(QUOTA_FIELD_LABEL[field]),
          ),
        ),
      ).join(' / '),
    [quotaOver, quotaTotalOver, t],
  );
  /* 我名下还剩多少：与两个创建向导共用 remainingSummary，两处口径一致 */
  const mySummary = remainingSummary(
    myGroup,
    {
      count: t('quota.fieldLabel.count'),
      cores: t('quota.fieldLabel.cores'),
      memory: t('quota.fieldLabel.memory'),
      disk: t('quota.fieldLabel.disk'),
    },
    {
      count: isVm ? t('quota.unitGuest') : t('quota.unitItem'),
      cores: t('quota.unitCore'),
    },
  );
  /* 两层额度：全局台数上限（管理员在「设置 → 创建默认值」里配的）与按人分配的
     资源池。要分别报，各报各的数字 —— 混成一条会把「个人额度超了」说成
     「全局额度已用尽」，数字还是全局那份，用户看着只有困惑。 */
  const globalQuotaBlocked = Boolean(quota && !quota.can_create);
  const quotaBlocked =
    globalQuotaBlocked || quotaOver.length > 0 || quotaTotalOver.length > 0;

  /* 当前额度下建不了的规格：卡片上标「超出额度」，让人在挑的时候就看得见，
     不必点进去、再被下面那条警告顶回来。读数不可信时（error）不下结论 ——
     与 checkGuestSpec 的纪律一致：不替后端猜，也不给人错误的灰名单。 */
  const blockedSpecIds = useMemo(() => {
    const out = new Set<string>();
    if (!myGroup || myGroup.error) return out;
    for (const item of specs) {
      if (
        checkGuestSpec(myGroup, {
          count: 1,
          cores: item.cores,
          memory_mb: item.memory,
          disk_gb: item.disk,
        }).length > 0
      ) {
        out.add(item.id);
      }
    }
    return out;
  }, [specs, myGroup]);

  /* 规格一览：升序排（同档内从小往大），界面上就是一条自然的阶梯 */
  const orderedSpecs = useMemo(
    () =>
      [...specs].sort(
        (a, b) => a.cores - b.cores || a.memory - b.memory || a.disk - b.disk,
      ),
    [specs],
  );

  /* 档位配置：卡片左侧的图标与色块按档位取（与完整列表的分组同一套） */
  const tierConfig = useMemo(
    () => (specsQuery.data?.tiers?.length ? specsQuery.data.tiers : DEFAULT_TIERS),
    [specsQuery.data],
  );

  /* 首屏规格卡：先每档一张入口，再按容器宽度补上各档的下一档 —— 宽屏多铺几张，
     窄屏少铺几张，始终只占一行（张数 = 一行放得下的张数，见 SPEC_CARD_MIN_WIDTH）。
     已选规格一定会出现在首屏（从完整列表挑的档不能被藏起来）。 */
  const [specRowEl, setSpecRowEl] = useState<HTMLDivElement | null>(null);
  const [specFit, setSpecFit] = useState(4);
  useEffect(() => {
    if (!specRowEl) return;
    const measure = () => {
      const width = specRowEl.clientWidth - 4; /* 去掉容器左右各 2px 内边距 */
      const fit = Math.max(
        1,
        Math.min(
          SPEC_PREVIEW_MAX,
          Math.floor((width + SPEC_CARD_GAP) / (SPEC_CARD_MIN_WIDTH + SPEC_CARD_GAP)),
        ),
      );
      /* 窄屏只算得出一两张时反而更难挑：退回 4 张、横向滚动（与移动端原来的
         手感一致），而不是让一张卡把整行占满。 */
      setSpecFit((prev) => {
        const next = fit < 3 ? 4 : fit;
        return prev === next ? prev : next;
      });
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(specRowEl);
    return () => observer.disconnect();
  }, [specRowEl]);

  const quickSpecPicks = useMemo(
    () => specPreviewPicks(orderedSpecs, tierConfig, spec?.id, specFit),
    [orderedSpecs, tierConfig, spec?.id, specFit],
  );

  /* 模板选择器的候选：只有「属于当前连接」这一层过滤是快速部署自己的业务，
     其余映射（名称 / 两列容量 / 标签 / 摘要说明）与自定义部署共用同一份
     （见 utils/templatePick）。

     原来这里还要求「模板必须与目标节点同节点」—— 理由是模板的盘在模板那台机器
     上。这对本地存储成立，但**共享存储上的模板本来就能跨节点克隆**（PVE 的 clone
     接口带 target 即可），一视同仁地挡掉，就变成「模板明明在 Ceph 上、却提示这个
     节点没有模板」。现在按盘判定：别节点的模板，只要磁盘全在共享存储上、且本节点
     挂得到，就允许选（克隆体落到本节点）。 */
  const placementStorages = useMemo(
    () => (storagesQuery.isLoading || storagesQuery.error ? undefined : storagesQuery.data),
    [storagesQuery.isLoading, storagesQuery.error, storagesQuery.data],
  );

  const vmPickItems = useMemo(
    () =>
      vmTemplatePickItems(
        (templatesQuery.data ?? []).filter(
          (tpl) =>
            (!targetConn ||
              !tpl.connection_id ||
              tpl.connection_id === targetConn) &&
            (!node || clonePlacement(tpl, node, placementStorages).kind !== 'blocked'),
        ),
        t,
        node,
      ),
    [templatesQuery.data, targetConn, node, t, placementStorages],
  );

  /* 当前模板的系统盘容量（GB）：规格的硬盘不得小于它。
     模板的分区表是按这块盘记录的，缩盘会把分区截断（机器停在 "Boot failed"）；
     而静默按模板建又会让规格、额度同时失真。null = 后端读不到，按未知放行。 */
  const requiredDiskGb = useMemo(() => {
    if (!isVm || !templateRef) return null;
    return vmPickItems.find((item) => item.value === templateRef)?.minDiskGb ?? null;
  }, [isVm, templateRef, vmPickItems]);

  /* 装不下当前模板的规格：卡片置灰 + 角标「磁盘不足」，原因写在 title 里。 */
  const diskUnfitReasons = useMemo(() => {
    const out: Record<string, string> = {};
    if (!requiredDiskGb) return out;
    for (const item of specs) {
      if (item.disk < requiredDiskGb) {
        out[item.id] = t('quickDeploy.specDiskTooSmallHint', {
          required: requiredDiskGb,
        });
      }
    }
    return out;
  }, [requiredDiskGb, specs, t]);

  /* 换模板后已选规格装不下：自动切到「满足条件里最小的一档」，别让用户停在
     一个建不出来的组合上。一档都没有时清空，由下面的 validate 说清怎么办。 */
  useEffect(() => {
    if (!open || !isVm || !requiredDiskGb || !specId) return;
    const current = specs.find((item) => item.id === specId);
    if (current && current.disk >= requiredDiskGb) return;
    const fit = specs
      .filter((item) => item.disk >= requiredDiskGb)
      .sort((a, b) => a.cores - b.cores || a.memory - b.memory || a.disk - b.disk)[0];
    if (!fit) {
      setSpecId('');
      return;
    }
    setSpecId(fit.id);
    toast.info(t('quickDeploy.specAutoSwitched', { name: fit.name }));
  }, [open, isVm, requiredDiskGb, specId, specs, t, toast]);

  /* 规格盘 > 模板盘时要不要完整克隆，交给用户自己拨 —— 这里不自动改开关，
     也不拦提交。链接克隆扩不动时后端会在 disk_note 里说明。 */

  /* 别的节点上有什么、为什么用不了 —— 只用于把话说清楚，不进候选。
     「缺共享存储」与「本地盘」是两种修法，必须分开讲（见 elsewhereTemplatesHint）。 */
  const vmTemplatesElsewhere = useMemo(() => {
    const list = (templatesQuery.data ?? []).filter(
      (tpl) =>
        (!targetConn ||
          !tpl.connection_id ||
          tpl.connection_id === targetConn) &&
        Boolean(node) &&
        tpl.node !== node,
    );
    const nodes = Array.from(new Set(list.map((tpl) => tpl.node)));
    const missing: string[] = [];
    const local: string[] = [];
    let blocked = 0;
    for (const tpl of list) {
      const placement = clonePlacement(tpl, node, placementStorages);
      if (placement.kind !== 'blocked') continue;
      blocked += 1;
      for (const name of placement.missing) {
        if (!missing.includes(name)) missing.push(name);
      }
      for (const name of placement.local) {
        if (!local.includes(name)) local.push(name);
      }
    }
    return { count: list.length, nodes, blocked, missing, local };
  }, [templatesQuery.data, targetConn, node, placementStorages]);

  const ctPickItems = useMemo(
    () => ctTemplatePickItems(osTemplatesQuery.data ?? []),
    [osTemplatesQuery.data],
  );

  /* 当前选中的模板（还没选时 undefined）：提交摘要里那块「模板信息」用它。
     直接取选择器的候选 —— 摘要显示的名称 / 内存 / 磁盘必须与选择器逐字一致，
     再回原接口记录里拼一份，迟早会长出两种写法（见 utils/templatePick 文件头）。 */
  /* 镜像按装机盘从小到大排：小盘通常是轻量发行版（Alpine / Rocky 这类），
     先摆小盘，再往后是大盘的系统，顺序稳定、读起来就是一条从小到大的阶梯。
     同容量保持接口原序，读不到容量的垫底（不去猜它是大是小）。 */
  const tplItems = useMemo(() => {
    const list = isVm ? vmPickItems : ctPickItems;
    return [...list].sort(
      (a, b) => (a.capacityBytes ?? Infinity) - (b.capacityBytes ?? Infinity),
    );
  }, [isVm, vmPickItems, ctPickItems]);

  const templateValue = isVm ? templateRef : osTemplate;
  const pickTemplate = (value: string) => {
    if (isVm) setTemplateRef(value);
    else setOsTemplate(value);
    setImageOpen(false);
  };

  const selectedTemplate = useMemo(() => {
    const value = isVm ? templateRef : osTemplate;
    if (!value) return undefined;
    return (isVm ? vmPickItems : ctPickItems).find((item) => item.value === value);
  }, [isVm, templateRef, osTemplate, vmPickItems, ctPickItems]);

  /** 当前客户机类型对应的默认镜像配置：虚拟机模板与容器系统模板各存一份 */
  const activeFeaturedQuery = isVm ? featuredQuery : lxcFeaturedQuery;

  /* 同一张镜像的多个节点 / 连接副本聚成一行。排序**始终**按实时系统盘容量
     升序：默认镜像配置只决定集合，不决定顺序。读不到容量的排最后，同容量按
     名称稳定排序，避免同一批模板每次渲染换位置。 */
  const allQuickClusters = useMemo(() => {
    const clusters = clusterTemplateItems(tplItems, node);
    return clusters.sort(clusterByDisk);
  }, [tplItems, node]);

  /* 配置态：只按具体身份（连接 + 节点 + VMID / volid）命中。旧配置把
     「家族|名称」写进 key，用 key 匹配会让两张同名模板一起被选中；身份匹配
     同时兼容改名后的旧条目。配置里的镜像在当前节点一份都不可用时回退显示
     全部可用模板，并给一条提示 —— 静默空白会让人以为模板列表坏了。 */
  const { quickTemplateClusters, featuredUnavailable } = useMemo(() => {
    const featured = activeFeaturedQuery.data?.templates ?? [];
    const selectedCluster = allQuickClusters.find((cluster) =>
      cluster.variants.some((variant) => variant.value === templateValue),
    );
    /* 从「更多模板」里选了一张没有勾进默认集合的镜像：它必须留在这一行里，
       否则用户选完看不到自己选的是哪张。插回去后仍按容量升序排。 */
    const withSelected = (list: TemplateCluster[]) => {
      if (!selectedCluster || list.includes(selectedCluster)) return list;
      return [...list, selectedCluster].sort(clusterByDisk);
    };

    if (!featured.length || !allQuickClusters.length) {
      return {
        quickTemplateClusters: allQuickClusters,
        featuredUnavailable: false,
      };
    }
    const copies = new Set(featured.map(featuredTemplateIdentity));
    const hit = allQuickClusters.filter((cluster) =>
      cluster.variants.some((variant) => copies.has(variant.value)),
    );
    if (hit.length) {
      return {
        quickTemplateClusters: withSelected(hit),
        featuredUnavailable: false,
      };
    }
    return {
      quickTemplateClusters: allQuickClusters,
      featuredUnavailable: true,
    };
  }, [allQuickClusters, activeFeaturedQuery.data, templateValue]);

  /** 是否处于「管理员配置的默认镜像」生效态：决定要不要按发行版去重 */
  const featuredActive =
    (activeFeaturedQuery.data?.templates.length ?? 0) > 0 && !featuredUnavailable;

  /* 镜像区提示语：错误 / 默认镜像不可用 / 本节点没有可用模板 / 有模板。
     原先直接写在 Field 的 hint 里，现在还要决定空态说什么，抽出来共用一份判断。 */
  const imageHint = isVm
    ? templatesQuery.isError
      ? errorMessage(templatesQuery.error)
      : featuredUnavailable
        ? t('quickDeploy.featuredUnavailable')
        : vmPickItems.length
          ? t('templatePicker.vmHint')
          : /* 这台节点没有可用模板时，点名「哪台节点上有几个、为什么用不了」：
               用户刚在截图里见过 ubuntu24，不点名他会以为列表坏了；
               共享存储没挂到本节点与「模板盘在本地」是两种不同的修法。 */
            (elsewhereTemplatesHint(t, node, vmTemplatesElsewhere) ??
            t('templatePicker.vmEmptyHint'))
    : osTemplatesQuery.isError
      ? errorMessage(osTemplatesQuery.error)
      : featuredUnavailable
        ? t('quickDeploy.featuredUnavailable')
        : ctPickItems.length || !node
          ? t('templatePicker.ctHint')
          : t('templatePicker.ctEmptyOnNode', { node });

  /* 整个 PVE / 这个节点上确实一张模板都没有：这才是创建页走到头的死胡同，
     给一条去模板页准备镜像的路。模板在别的节点上时不给 —— 那种修法叫换节点，
     原来的 hint 已经点名了是哪台节点、为什么用不了。
     （容器模板是节点级资源，只能看这个节点有没有。） */
  const noTemplatesAnywhere = isVm
    ? !templatesQuery.isLoading &&
      !templatesQuery.isError &&
      (templatesQuery.data ?? []).length === 0
    : Boolean(node) &&
      !osTemplatesQuery.isLoading &&
      !osTemplatesQuery.isError &&
      ctPickItems.length === 0;

  const templateEmptyState = noTemplatesAnywhere
    ? {
        title: t(isVm ? 'templatePicker.noneTitleVm' : 'templatePicker.noneTitleCt'),
        body: t(isVm ? 'templatePicker.noneBodyVm' : 'templatePicker.noneBodyCt'),
        actionLabel: t('templatePicker.prepareTemplates'),
        onAction: goPrepareTemplates,
      }
    : undefined;
  const [imageRowEl, setImageRowEl] = useState<HTMLDivElement | null>(null);
  const [imageRowWidth, setImageRowWidth] = useState(0);
  useLayoutEffect(() => {
    if (!imageRowEl) return;
    const measure = () => setImageRowWidth(imageRowEl.clientWidth);
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(imageRowEl);
    return () => observer.disconnect();
  }, [imageRowEl]);

  /* 卡片宽度靠 canvas 量出的文字宽度估算，字体取主题里的 --font-sans（与卡片一致） */
  const uiFont = useMemo(
    () =>
      (typeof document === 'undefined'
        ? ''
        : getComputedStyle(document.documentElement)
            .getPropertyValue('--font-sans')
            .trim()) || 'sans-serif',
    [],
  );

  /* 快捷卡这一行是镜像区的常驻形态：每张卡的宽度由内容决定（名称、读数有多长
     就多宽），张数由行宽决定 —— 不再把每张卡拉成等宽，短镜像卡右侧不会空出
     一大片。同一张镜像只占一张（多节点副本合成一行）。配置态下同发行版可以
     同时出现（管理员选了两版就都显示），未配置时仍按发行版去重；选中哪张都
     只就地打勾，**不重排**。 */
  const quickImageOptions = useMemo(() => {
    return quickTemplateClusters.map((cluster) => {
      const item = cluster.representative;
      const family = cluster.family;
      const meta = isVm ? item.metaText : item.sizeText;
      const nodes = new Set(
        cluster.variants
          .map((variant) => variant.node)
          .filter((value): value is string => Boolean(value)),
      );
      const copies = cluster.variants.length;
      const copyTag =
        copies > 1
          ? nodes.size > 1
            ? t('templatePicker.clusterNodes', { n: nodes.size })
            : t('templatePicker.clusterCopies', { n: copies })
          : '';
      const metaLine = `${osFamilyLabel(family, t)}${
        meta ? ` · ${normalizeSizeText(meta)}` : ''
      }${copyTag ? ` · ${copyTag}` : ''}`;
      const nameW = textWidth(item.name, `600 13px ${uiFont}`);
      const metaW = textWidth(metaLine, `400 12px ${uiFont}`);
      /* 读数折两行，所以只比一行；名称后的勾选圆点只在选中时占位 —— 只有
         「名称+圆点比读数还宽」的那张卡会因此变宽，估宽按实际状态算。 */
      const selected = cluster.variants.some(
        (variant) => variant.value === templateValue,
      );
      const textW = Math.min(
        IMAGE_TEXT_MAX,
        Math.max(nameW + (selected ? IMAGE_CARD_CHECK : 0), metaW),
      );
      return {
        cluster,
        item,
        family,
        metaLine,
        selected,
        familyKey:
          family.key === 'other' ? `other:${cluster.key}` : family.key,
        width: Math.ceil(IMAGE_CARD_CHROME + textW),
      };
    });
  }, [quickTemplateClusters, templateValue, isVm, t, uiFont]);

  /* 按行宽挑出这一屏的卡：宽度 = 各自内容宽度之和，放不下就少一张。
     **只排一行**（容器是 nowrap），张数完全由容器实际宽度决定；不再有「最多
     5 张」这种业务上限。行尾还要留「更多模板」那一格，放不下就让出最后一张。
     配置态不做「同发行版只出一张」去重 —— 管理员明确选了两版就都该显示。 */
  const quickTemplateCards = useMemo(() => {
    /* 去掉容器左右各 2px 内边距，再留 2px 余量吸收文字测量的误差 */
    const budget =
      imageRowWidth > 0 ? imageRowWidth - 6 : Number.POSITIVE_INFINITY;
    const widthOf = (list: typeof quickImageOptions) =>
      list.reduce((sum, opt, index) => sum + opt.width + (index ? IMAGE_GAP : 0), 0);
    const picked: typeof quickImageOptions = [];
    const seenFamilies = new Set<string>();
    /* 回退态仍按发行版去重：没有管理员配置时，保持原来的「每类先给一张」，
       否则宽屏会一次铺出同一发行版的全部版本。 */
    const dedupeFamily = !featuredActive;
    for (const opt of quickImageOptions) {
      /* 认不出的系统都归在 other：它们之间没有「同系列」关系，不该互相挤掉 */
      if (dedupeFamily && seenFamilies.has(opt.familyKey)) continue;
      if (widthOf([...picked, opt]) > budget) break;
      seenFamilies.add(opt.familyKey);
      picked.push(opt);
    }
    /* 「更多模板」是打开完整列表的唯一入口，只要列表里有镜像就必须在 —— 不能
       因为这一屏正好放得下所有卡就把入口省掉，否则用户再也打不开完整列表。 */
    if (tplItems.length > 1) {
      const moreW = Math.max(
        IMAGE_MORE_MIN_WIDTH,
        Math.ceil(
          textWidth(t('quickDeploy.moreTemplates'), `400 12px ${uiFont}`),
        ) + 48,
      );
      while (picked.length > 1 && widthOf(picked) + IMAGE_GAP + moreW > budget) {
        picked.pop();
      }
    }
    /* 容器窄到一张都放不下时也至少留一张（这一行本来就能横向滚动） */
    if (!picked.length && quickImageOptions.length) {
      picked.push(quickImageOptions[0]);
    }
    return picked;
  }, [
    quickImageOptions,
    imageRowWidth,
    tplItems.length,
    t,
    uiFont,
    featuredActive,
  ]);

  /* 模板**不预选**：装哪套系统是要用户自己确认的决定，替他选第一张等于把
     「随机的默认值」当成答案 —— 选错了要到开机才发现。所以打开时模板为空，
     选择器直接铺出可选列表（见 SystemTemplatePicker：没选中值时列表常驻）。 */

  /* 数据盘可用的存储：与系统盘 / 根盘同一份筛选（images / rootdir）。
     额外硬盘的下拉与容量校验都用这一份，两处不会各说各话。 */
  const diskStorages = useMemo(() => {
    const want = isVm ? 'images' : 'rootdir';
    return (storagesQuery.data ?? []).filter(
      (s) =>
        s.active &&
        s.content.split(/[,;]/).some((c) => c.trim() === want),
    );
  }, [storagesQuery.data, isVm]);

  const storageOptions = useMemo(() => {
    return [
      { label: t('quickDeploy.selectStorage'), value: '' },
      ...diskStorages.map((s) => ({
        label: t('quickDeploy.storageOption', {
          name: s.storage,
          type: s.type,
          avail: formatBytes(s.avail, 0),
        }),
        value: s.storage,
      })),
    ];
  }, [diskStorages, t]);


  /* 什么时候要选存储：容器建 rootfs，或**虚拟机开了完整克隆**（磁盘要复制到
     某个存储上）。链接克隆不往任何存储写数据（磁盘留在模板所在存储），
     所以那条路不出现存储下拉 —— 摆一个必填框只会让人以为必须选。 */
  const storageNeeded = !isVm || fullClone;


  /* 批量命名的展开结果：数量为 1 时保持原名称，不强迫用户理解模板 */
  const batchNames = useMemo(() => {
    const base = name.trim();
    const count = Math.max(1, Math.floor(Number(quantity) || 1));
    if (count <= 1) return [base];
    return Array.from({ length: count }, (_, index) =>
      expandName(namePattern, base, index + 1),
    );
  }, [name, quantity, namePattern]);

  /** 这一台的地址是不是用户手改过的（与池子预填值不同） */
  function batchIpEdited(index: number): boolean {
    const manual = batchIpEdits[index];
    return manual !== undefined && manual !== batchIps[index];
  }

  /**
   * 逐台地址的即时校验：空 / 格式 / 与网关冲突 / 不在网段 / 与其他台重复。
   * 返回 null 表示这一台可以下发；提交前的整单校验也复用这一份，避免
   * 界面上不报错、提交时才被后端打回。
   */
  function batchIpRowError(index: number): string | null {
    const raw = batchIpRaw(index).trim();
    if (!raw) return t('quickDeploy.batchIpEmptyRow');
    const ip = raw.split('/')[0].trim();
    if (!isIpv4(ip)) return t('quickDeploy.batchIpInvalidRow');
    if (batchPool) {
      if (batchPool.gateway && ip === batchPool.gateway.trim()) {
        return t('quickDeploy.batchIpGatewayRow');
      }
      /* 池子的网段写法不规范时返回 null：判不了就跳过，不误伤正常地址 */
      if (ipv4InCidr(ip, batchPool.subnet) === false) {
        return t('quickDeploy.batchIpOutsideRow');
      }
    }
    for (let i = 0; i < quantity; i += 1) {
      if (i === index) continue;
      const other = batchIpRaw(i).trim().split('/')[0].trim();
      if (isIpv4(other) && other === ip) return t('quickDeploy.batchIpDupRow');
    }
    return null;
  }

  /* 表格实际渲染多少行：数量输入可能是空的 / 小数，按有效台数展示（上限与
     后端一致，50 台）。 */
  const batchRowCount = Math.min(
    50,
    Math.max(1, Math.floor(Number(quantity) || 1)),
  );
  /* 这批里能直接下发的台数：空地址、越界、撞网关、与别台重复都不算 */
  const batchIpReady = batchStatic
    ? Array.from({ length: batchRowCount }, (_, index) =>
        batchIpRowError(index),
      ).filter((problem) => !problem).length
    : 0;
  /** 有没有哪台被手改过：有才需要「重新按空闲地址填充」这个回头路 */
  const hasBatchIpEdits = Object.keys(batchIpEdits).length > 0;

  /* ---- 必填校验 ----
     一次收集**全部**缺失项，而不是遇到第一条就返回。
     以前的写法只给出第一条错误：用户填了名称再点，才被告知还缺密码；补上密码
     再点，才轮到规格；规格选完还要再点一次才知道镜像没选 —— 四次点击、四次
     打回，每次还要自己在长表单里找是哪一项。

     现在一次列全，并且每一项都带「锚点」（对应字段 / 分区）与「怎么补」的
     引导，前端在提交时用它做逐项高亮与定位（见 submit 与 missing 渲染）。 */
  type MissingField = {
    /** 稳定键：只用于 React list 与高亮判定 */
    key:
      | 'name'
      | 'password'
      | 'spec'
      | 'image'
      | 'node'
      | 'storage'
      | 'ip'
      | 'disk'
      | 'quota'
      | 'quantity';
    /** 给人看的字段名（「实例名称」「初始密码」…） */
    label: string;
    /** 具体怎么补 */
    message: string;
    /** 要定位 / 高亮的 DOM 锚点：字段 id 或分区 id */
    anchor: string;
  };

  const missingFields = useMemo<MissingField[]>(() => {
    const items: MissingField[] = [];

    /* 名称：批量时名称是模板，展开后逐台的最终名单也要有值 */
    if (!name.trim()) {
      items.push({
        key: 'name',
        label: t('quickDeploy.labelName'),
        message: t('quickDeploy.missName'),
        anchor: QUICK_FIELD_IDS.name,
      });
    } else if (quantity > 1 && batchNames.some((item) => !item)) {
      /* 模板把唯一的 {i}/{name} 占位符都写掉了，展开出来是空名字 */
      items.push({
        key: 'name',
        label: t('quickDeploy.labelName'),
        message: t('quickDeploy.missNamePattern'),
        anchor: QUICK_FIELD_IDS.name,
      });
    } else {
      /* PVE 按 DNS 名称校验：空格 / 下划线 / 中文 / 首尾连字符等会被直接拒绝，
         批量展开后的每一台都要合法（只报第一台有问题的） */
      const badName = batchNames.find((item) => item && !isValidGuestName(item));
      if (badName) {
        items.push({
          key: 'name',
          label: t('quickDeploy.labelName'),
          message: t('quickDeploy.missNameInvalid', {
            name: badName,
            suggestion: suggestGuestName(badName, `${isVm ? 'vm' : 'ct'}-100`),
          }),
          anchor: QUICK_FIELD_IDS.name,
        });
      }
    }

    /* 初始密码：不给密码就建出来的机器，用户拿不到任何登录方式 */
    if (!password.trim()) {
      items.push({
        key: 'password',
        label: isVm
          ? t('quickDeploy.labelPassword')
          : t('quickDeploy.labelRootPassword'),
        message: isVm
          ? t('quickDeploy.missPasswordVm')
          : t('quickDeploy.missPasswordCt'),
        anchor: QUICK_FIELD_IDS.password,
      });
    }

    /* 资源规格：没选模板就不存在「装不下」的问题，先只报「没选」 */
    if (!spec) {
      items.push({
        key: 'spec',
        label: t('quickDeploy.summarySpecKey'),
        message: t('quickDeploy.missSpec'),
        anchor: QUICK_SECTION_IDS[2],
      });
    } else if (isVm && requiredDiskGb && spec.disk < requiredDiskGb) {
      items.push({
        key: 'spec',
        label: t('quickDeploy.summarySpecKey'),
        message: t('quickDeploy.errSpecDiskSmall', {
          required: requiredDiskGb,
          selected: spec.disk,
        }),
        anchor: QUICK_SECTION_IDS[2],
      });
    }

    /* 系统镜像：虚拟机是模板，容器是系统模板 —— 两者是同一个位置的两套来源 */
    if (isVm && !templateRef) {
      items.push({
        key: 'image',
        label: t('quickDeploy.sectionImage'),
        message: t('quickDeploy.missImageVm'),
        anchor: QUICK_SECTION_IDS[2],
      });
    }
    if (!isVm && !osTemplate) {
      items.push({
        key: 'image',
        label: t('quickDeploy.sectionImage'),
        message: t('quickDeploy.missImageCt'),
        anchor: QUICK_SECTION_IDS[2],
      });
    }

    /* 部署位置 */
    if (!node) {
      items.push({
        key: 'node',
        label: t('quickDeploy.labelNode'),
        message: t('quickDeploy.missNode'),
        anchor: QUICK_SECTION_IDS[1],
      });
    }

    if (storageNeeded && !storage) {
      items.push({
        key: 'storage',
        label: t('quickDeploy.labelStorage'),
        message: t('quickDeploy.missStorage'),
        anchor: QUICK_SECTION_IDS[2],
      });
    }

    /* 数据盘填了一半（容量空着、挂载点不合法 / 重复）：先拦，别把 0G 的盘
       发给后端。换节点后原来的存储可能不在新节点上，同样当场拦下。 */
    if (diskStorageMissing(extraDisks, diskStorages)) {
      items.push({
        key: 'disk',
        label: t('quickDeploy.summaryDisks'),
        message: t('quickDeploy.errDiskStorage'),
        anchor: QUICK_SECTION_IDS[2],
      });
    } else if (extraDiskInvalid(extraDisks, isVm ? 'qemu' : 'lxc')) {
      items.push({
        key: 'disk',
        label: t('quickDeploy.summaryDisks'),
        message: t('quickDeploy.errDiskInvalid'),
        anchor: QUICK_SECTION_IDS[2],
      });
    }

    /* 数量本身不合法时，后面的「逐台地址」「额度」判断都没有意义 */
    if (!Number.isInteger(quantity) || quantity < 1 || quantity > 50) {
      items.push({
        key: 'quantity',
        label: t('batchCreate.quantity'),
        message: t('batchCreate.errQuantity'),
        anchor: QUICK_FIELD_IDS.quantity,
      });
      return items;
    }

    /* 批量命名展开后的名字必须互不相同，否则 PVE 侧会撞名 */
    if (
      quantity > 1 &&
      new Set(batchNames).size !== batchNames.length
    ) {
      items.push({
        key: 'name',
        label: t('quickDeploy.labelName'),
        message: t('batchCreate.errPattern'),
        anchor: QUICK_FIELD_IDS.name,
      });
    }

    /* 静态地址：批量逐台校验，单台看主网卡那一个 */
    if (quantity > 1 && primaryNic?.ipMode === 'static') {
      if (!primaryNic.poolId) {
        items.push({
          key: 'ip',
          label: t('quickDeploy.sectionNetwork'),
          message: t('quickDeploy.errBatchPool'),
          anchor: QUICK_SECTION_IDS[3],
        });
      } else {
        for (let i = 0; i < quantity; i += 1) {
          const problem = batchIpRowError(i);
          if (problem) {
            const who =
              batchNames[i] || t('quickDeploy.batchIpGuest', { n: i + 1 });
            items.push({
              key: 'ip',
              label: t('quickDeploy.sectionNetwork'),
              message: t('quickDeploy.batchIpErrorFor', { who, problem }),
              anchor: QUICK_SECTION_IDS[3],
            });
            break;
          }
        }
      }
    } else if (!batchStatic && primaryNic?.ipMode === 'static') {
      if (!primaryNic.ip.trim()) {
        items.push({
          key: 'ip',
          label: t('quickDeploy.sectionNetwork'),
          message: t('quickDeploy.errStaticIpUnavailable'),
          anchor: QUICK_SECTION_IDS[3],
        });
      } else {
        const problem = singleIpProblem(primaryNic.ip);
        if (problem) {
          items.push({
            key: 'ip',
            label: t('quickDeploy.sectionNetwork'),
            message: problem,
            anchor: QUICK_SECTION_IDS[3],
          });
        }
      }
    }

    /* 额度：台数超了与规格超了是两种不同的补救动作，分开说 */
    const remaining = quota?.remaining;
    if (quantity > 1 && remaining !== null && remaining !== undefined && quantity > remaining) {
      items.push({
        key: 'quota',
        label: t('quickDeploy.labelQuantityQuota'),
        message: t('batchCreate.errQuota', { n: remaining }),
        anchor: QUICK_FIELD_IDS.quantity,
      });
    }
    if (quotaBlocked) {
      items.push({
        key: 'quota',
        label: t('quickDeploy.summarySpecKey'),
        message: quotaOver.length
          ? t('quickDeploy.errQuotaSpec')
          : t('quickDeploy.errQuota', {
              label: quota?.label ?? t('quickDeploy.quotaFallback'),
            }),
        anchor: QUICK_SECTION_IDS[2],
      });
    }

    return items;
  }, [
    name,
    password,
    isVm,
    quantity,
    namePattern,
    batchNames,
    spec,
    nics,
    node,
    requiredDiskGb,
    templateRef,
    osTemplate,
    storageNeeded,
    storage,
    extraDisks,
    diskStorages,
    quotaBlocked,
    quota,
    /* 批量静态的最终名单参与校验：换网段、改数量、手改地址都要重算 */
    primaryNic,
    /* 单台静态地址的网段 / 网关判定要用池子 */
    primaryPool,
    batchPool,
    batchIps.length,
    batchIpEdits,
    t,
  ]);

  /** 提交过一次之后才高亮：一开始就把所有必填项标红，像在指责用户没填 */
  const [showMissing, setShowMissing] = useState(false);
  /** 被点开的缺失项（点清单里的某一项时高亮对应字段） */
  const missingKeys = useMemo(
    () => new Set(missingFields.map((item) => item.key)),
    [missingFields],
  );
  /** 当前被清单点中的那一项：只高亮它一个，避免整页到处闪 */
  const [focusedMissing, setFocusedMissing] = useState<string>('');

  /**
   * 滚到某个缺失项并短暂高亮它。
   *
   * 两件事一起做，用户在长表单里才不会「被丢在页面顶部自己找」：
   *   1. `scrollIntoView` 把它带到视野中央；
   *   2. 加一个短暂的 `is-attention` class（见 create-page.css），2 秒后摘掉 ——
   *      只靠滚动不足以让人认出是哪一个，尤其是名称、密码这种同一分区里的
   *      相邻字段。
   */
  const focusMissing = useCallback((field: MissingField) => {
    setFocusedMissing(field.key);
    const node = document.getElementById(field.anchor);
    if (!node) return;
    /* 收起的分区会先展开（调用方已 setPlaceOpen），等一帧再滚，否则滚的是
       展开前的高度 */
    window.requestAnimationFrame(() => {
      const target = document.getElementById(field.anchor);
      if (!target) return;
      target.scrollIntoView({ behavior: 'smooth', block: 'center' });
      target.classList.add('is-attention');
      window.setTimeout(() => target.classList.remove('is-attention'), 2000);
      /* 能聚焦的就聚焦：键盘用户可以直接开始输入 */
      const input = target.matches('input, select, textarea')
        ? target
        : target.querySelector<HTMLElement>('input, select, textarea');
      input?.focus({ preventScroll: true });
    });
  }, []);

  const submit = async () => {
    if (!canCreate) return;
    /* 校验没过：把这次要补的项摆出来，再滚到第一项并高亮。
       以前这里只 setPlaceOpen(true) 就返回 —— 「按钮就在眼前、点了却什么也
       没发生」，而且不说是哪一项没填。 */
    if (missingFields.length) {
      setShowMissing(true);
      setPlaceOpen(true);
      focusMissing(missingFields[0]);
      return;
    }
    /* 上面已保证没有缺失项（缺规格 / 缺镜像都在 missingFields 里），这里只是
       让类型收窄：spec 在整段 payload 组装里都要用。 */
    if (!spec) return;
    setBusy(true);
    try {
      /* 静态时补 /24（云镜像默认掩码），网关留空就交给 DHCP/RA —— 后端对空
         网关不下发 gw=，与面板其它地方一致。

         批量时的主网卡不能用表单里那一个地址（N 台会撞车），改成「这台该拿的
         那个」：池子空闲表里的第 batchIndex 个，网关默认取池子的，用户手填的
         优先。附加网卡没有第二套池，effect 已把它们固定在 DHCP。 */
      const nicIp = (nic: QuickNic, nicIndex: number, batchIndex: number) => {
        if (nic.ipMode !== 'static') return { ip: 'dhcp', gateway: '' };
        /* 批量的网关固定取池子里那一份：这时网关输入框是收起的，沿用上一次
           单台填过的值会让整批静默走错网关，而用户看不到、也改不了 */
        if (batchMode && nicIndex === 0) {
          const ip = batchIpRaw(batchIndex) || nic.ip;
          return {
            ip: ip.includes('/') ? ip : `${ip}/24`,
            gateway: batchPool?.gateway ?? '',
          };
        }
        return {
          ip: nic.ip.includes('/') ? nic.ip : `${nic.ip}/24`,
          gateway: nic.gateway || '',
        };
      };

      const nicRate = (nic: QuickNic) =>
        nic.rate.trim() ? Number(nic.rate) : undefined;

      /* 选择器里存的是**唯一值**（连接|节点|VMID），提交要的是 `node:vmid`。
         必须回候选表里按值取回原始标识：不同 PVE 上节点名与 VMID 都可能重复，
         直接 split 会把「另一个连接上的同名模板」当成克隆源。 */
      const pickedVmTpl = vmPickItems.find((item) => item.value === templateRef);
      const [tplNode, tplVmid] = (pickedVmTpl?.raw ?? '').split(':');

      const buildVmPayload = (
        instanceName: string,
        batchIndex: number,
      ): VmCreateRequest => ({
        node,
        /* 0 = 交给后端取下一个可用 VMID（PVE 的 VMID 空间每台主机各自独立） */
        vmid: 0,
        name: instanceName,
        memory: spec.memory,
        cores: spec.cores,
        sockets: 1,
        /* 额外数据盘：克隆只带模板自带的磁盘，这些由后端在克隆完成后按存储
           类型逐个分配（槽位自动取第一个空闲 scsiN，见 _create_from_clone） */
        disks: extraDisks.map((disk, index) => ({
          storage: disk.storage,
          size: disk.size,
          /* 全新创建（非克隆）时按顺序落槽；克隆路径以后端自动槽位为准 */
          interface: `scsi${index + 1}`,
          format: disk.format,
        })),
        networks: nics.map((nic) => ({
          bridge: nic.bridge,
          model: 'virtio',
          /* 留空 = 不划 VLAN。克隆后由后端把 net0/net1… 整体重写成
             bridge=…,tag=…,rate=…（见 vmconfig.format_network_spec） */
          vlan_tag: parseVlan(nic.vlan) ?? null,
          rate: nicRate(nic),
          /* DHCP 模式下用户选的网段（池）：后端据此只从这个池分配，而不是按
             bridge + VLAN 自然排序取第一个（多个池共享同一网段时靠它区分）。 */
          pool_id: nic.poolId || null,
        })),
        tags: tags || undefined,
        cloudinit: {
          enabled: true,
          user: ciUser || 'root',
          password: password || undefined,
          ip_configs: nics.map((nic, nicIndex) => nicIp(nic, nicIndex, batchIndex)),
        },
        manage: manageOn,
        clone_from: {
          node: tplNode,
          vmid: Number(tplVmid),
          /* 克隆方式由「系统镜像」卡里的开关决定：
             链接克隆（默认）：磁盘留在模板所在存储，秒级完成、不额外占空间；
             完整克隆：整份复制到所选存储（要带 target_storage），创建慢、
             多占一份空间，换来的是这台机器与模板彻底脱钩。 */
          full: fullClone,
          target_storage: fullClone ? storage : undefined,
          /* 模板在别的节点（盘在共享存储上）时必须显式给落点，否则后端只能按
             `node`（模板那台）落点，克隆体会悄悄建到模板所在节点上。 */
          target_node: tplNode && tplNode !== node ? node : undefined,
          /* 规格里的磁盘是给新机器用的：模板盘更小时由后端扩容系统盘 */
          disk_size: spec.disk > 0 ? spec.disk : undefined,
        },
      });

      const buildLxcPayload = (
        instanceName: string,
        batchIndex: number,
      ): LxcCreateRequest => ({
        node,
        /* 选择值是唯一标识（连接|节点|volid），PVE 要的是 volid 本身 */
        ostemplate:
          ctPickItems.find((item) => item.value === osTemplate)?.raw ??
          osTemplate,
        storage,
        name: instanceName,
        rootfs: spec.disk,
        memory: spec.memory,
        /* 交换分区沿用后端默认量级：容器很少需要单独调它 */
        swap: 512,
        cores: spec.cores,
        unprivileged: true,
        start: true,
        /* 额外数据盘在容器里就是挂载点（mpN），建好即可写入 */
        mounts: extraDisks.map((disk) => ({
          storage: disk.storage,
          size: disk.size,
          mp: disk.mount,
        })),
        tags: tags || undefined,
        networks: nics.map((nic, nicIndex) => {
          const addr = nicIp(nic, nicIndex, batchIndex);
          return {
            name: `eth${nicIndex}`,
            bridge: nic.bridge,
            ip: addr.ip,
            gateway:
              nic.ipMode === 'static' ? addr.gateway || undefined : undefined,
            firewall: true,
            /* 容器同样支持 VLAN 标签（后端 LxcNetworkSpec.vlan_tag → tag=） */
            vlan_tag: parseVlan(nic.vlan) ?? null,
            rate: nicRate(nic),
            /* DHCP 模式下用户选的网段（池）：后端只从这个池分配 */
            pool_id: nic.poolId || null,
          };
        }),
        setup: {
          password: password || undefined,
        },
      });

      /* 批量：一次请求交给后端做总量预检与 VMID 分配，返回逐台 UPID；
         表单留在原地，由 BatchCreateProgress 继续轮询每台任务（方案 A）。
         stop_on_error=false：单台失败（命名冲突、某一节点存储不足等）不应
         连坐后面的机器；结果页会按「部分成功」展示，剩余台数照常尝试。 */
      if (quantity > 1) {
        const batchId =
          typeof crypto !== 'undefined' && 'randomUUID' in crypto
            ? crypto.randomUUID().replace(/-/g, '')
            : `batch${Date.now()}`;
        const result = isVm
          ? await vmsApi.createBatch(
              {
                items: batchNames.map((item, index) => buildVmPayload(item, index)),
                batch_id: batchId,
                stop_on_error: false,
              },
              targetConn,
            )
          : await lxcApi.createBatch(
              {
                items: batchNames.map((item, index) => buildLxcPayload(item, index)),
                batch_id: batchId,
                stop_on_error: false,
              },
              targetConn,
            );
        setBatchResult(result);
        queryClient.invalidateQueries({ queryKey: [isVm ? 'vms' : 'lxc'] });
        invalidateQuota(queryClient);
        toast.success(
          t('batchCreate.toastAccepted', { n: result.total }),
          t('batchCreate.toastAcceptedHint'),
        );
        return;
      }

      if (isVm) {
        const result = await vmsApi.create(
          buildVmPayload(name.trim(), 0),
          targetConn,
        );
        const diskResults = result.disk_results ?? [];
        const diskFailed = diskResults.filter((item) => !item.ok).length;
        /* 扩容结果如实带出来：「模板盘 20G ≥ 规格 20G」和「已扩到 100G」
           必须让人看到，否则规格是否生效只能靠猜。disk_ok=false 时说明机器
           建出来了、但系统盘没达到规格容量，不能报成一次干净的创建。 */
        const createdHint = result.disk_note
          ? `${t('quickDeploy.createdVmHint', { vmid: result.vmid ?? '-' })} · ${result.disk_note}`
          : t('quickDeploy.createdVmHint', { vmid: result.vmid ?? '-' });
        if (result.disk_ok === false) {
          toast.info(t('quickDeploy.createdDiskMismatch'), createdHint);
        } else if (diskFailed > 0) {
          toast.warning(
            t('quickDeploy.createdDiskPartial'),
            t('quickDeploy.diskAddPartial', { failed: diskFailed }),
          );
        } else {
          toast.success(t('quickDeploy.created'), createdHint);
        }
        queryClient.invalidateQueries({ queryKey: ['vms'] });
        /* 多了一台机器 = 名下用量变了。额度读数有**好几份**（我的额度、平台台数、
           用户/角色额度…），只刷 ['quota'] 会漏掉其余几份 —— 统一走 invalidateQuota。 */
        invalidateQuota(queryClient);
        /* 第四参数是「建成了但有话说」（系统盘没到规格容量）：列表页的结果卡
           据此标成「有警告」，而不是一律绿灯；第五参数是额外硬盘逐块结果 */
        onCreated?.(
          result.vmid ?? 0,
          node,
          name.trim(),
          result.disk_ok === false ? (result.disk_note ?? undefined) : undefined,
          diskResults,
        );
        onClose();
      } else {
        const result = await lxcApi.create(
          buildLxcPayload(name.trim(), 0),
          targetConn,
        );
        const diskResults = result.disk_results ?? [];
        const diskFailed = diskResults.filter((item) => !item.ok).length;
        if (diskFailed > 0) {
          toast.warning(
            t('quickDeploy.createdDiskPartial'),
            t('quickDeploy.diskAddPartial', { failed: diskFailed }),
          );
        } else {
          toast.success(
            t('quickDeploy.created'),
            t('quickDeploy.createdLxcHint', { vmid: result.vmid ?? '-' }),
          );
        }
        queryClient.invalidateQueries({ queryKey: ['lxc'] });
        /* 同虚拟机那条 */
        invalidateQuota(queryClient);
        onCreated?.(result.vmid ?? 0, node, name.trim(), undefined, diskResults);
        onClose();
      }
    } catch (err) {
      toast.error(t('quickDeploy.createFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  /* ---- 提交摘要：额度（还能建几台）× 规格（每台多大） ----
     这两件事原来被塞在按钮右边同一行灰字里，用「·」连着，还夹着一个空数字
     （quota 为 null = 这一层没设台数上限时，会把 null 直接插成「已用 3 / ，还剩 台」）。
     现在拆成两行两列：左侧固定标签、右侧数值，规格与额度不再混成一句话。 */
  const unit = isVm ? t('quota.unitGuest') : t('quota.unitItem');

  /* 台数不够：表单已经据此禁用提交，这里把话说满（还差多少） */
  const quotaShort = Boolean(
    quota?.limited &&
      quota.remaining !== null &&
      quantity > quota.remaining,
  );

  /* 额度占用比例：只用来画进度条，不参与任何判定 —— 能不能建仍由后端额度
     与 quotaShort 决定。80% 起转琥珀、放不下时转红，与额度徽标的配色一致。 */
  const quotaPct = useMemo(() => {
    const cap = quota?.quota ?? 0;
    if (!quota?.limited || cap <= 0) return 0;
    return Math.min(100, Math.round((quota.used / cap) * 100));
  }, [quota]);
  const quotaTone = quotaShort ? 'is-danger' : quotaPct >= 80 ? 'is-warn' : '';

  /* ---- 右栏下单摘要 ----
     额度、规格、镜像都在右侧常驻小窗里：表单本身只留要填的字段，下单前
     要核对的信息一直在视线内。宽屏两栏、窄屏在正文末尾。
     内容由本组件自己算（quantity / spec / 额度都在这里），用 portal 送进
     页面骨架的右栏挂载点，不把这些状态提升到页面层。 */
  const quotaLabel =
    quota?.scope === 'global'
      ? t('quota.platformLabel')
      : t('quickDeploy.quotaKindLabel', {
          label: quota?.label ?? t('quickDeploy.quotaFallback'),
        });
  /* 容器的系统模板不在 selectedTemplate 里（那份只映射虚拟机模板） */
  const selectedOs = isVm
    ? undefined
    : ctPickItems.find((item) => item.value === osTemplate);
  const imageName = isVm ? selectedTemplate?.name : selectedOs?.name;
  const clusterLabel =
    connectionOptions.find((item) => item.value === targetConn)?.label ??
    t('quickDeploy.currentClusterOnly');
  /* 网络摘要要报「实际会怎样」，不能把静态但还没填地址的状态说成「待分配」：
     有池且有空闲 → 从池子分配；池子空 → 明说没地址；没有池 → 明说未填写。
     DHCP 则直接说 DHCP。 */
  const bridgeLabel = primaryNic?.bridge || t('quickDeploy.bridgeMissing');
  const primaryIp = (primaryNic?.ip ?? '').trim();
  /* 摘要报当前模式下的实际地址；静态却挑不出地址时明说，不再假装是 DHCP */
  /* 静态且没有地址：只有「连可分配的池都没有」才警示；
     池里有空闲但预填还没跑完的那一帧不误报。批量时地址分散在逐台表里，
     这张卡的结论是「共几台」，不能因为第一台没拿到就把整块转成警示色。 */
  const netMissing =
    !batchStatic &&
    primaryNic?.ipMode === 'static' &&
    !primaryIp &&
    !(primaryPool && primaryPool.free.length > 0);
  const netAddress =
    primaryNic?.ipMode === 'dhcp'
      ? t('quickDeploy.ipDhcp')
      : primaryIp
        ? primaryIp
        : primaryPool && primaryPool.free.length > 0
          ? t('quickDeploy.ipPoolAssign')
          : t('quickDeploy.ipNoStatic');
  /* 结果卡上的地址：只有真拿到一个地址时才用等宽大字；「从地址池分配」
     「DHCP 自动获取」这类说明按普通文案排，免得一长串汉字被当成 IP 读 */
  const netAddressIsIp =
    primaryNic?.ipMode === 'static' && Boolean(primaryIp);
  /* 结果卡上的事实项：DHCP 的地址与网关都由服务器下发、池子也不预留，
     所以只有静态模式才把它们当成确定值展示，其余情况照实写「—」 */
  const netVlan = (primaryNic?.vlan ?? '').trim();
  const netGateway =
    primaryNic?.ipMode === 'dhcp'
      ? t('quickDeploy.ipDhcp')
      : primaryPool?.gateway || primaryNic?.gateway || '—';
  const netFree = primaryPool ? String(primaryPool.free_count) : '—';

  /* 摘要里镜像那一行：系统家族 + 磁盘/大小 + 克隆方式，名称里通常已带版本 */
  const summaryImageMeta = selectedTemplate
    ? [
        osFamilyLabel(templateFamily(selectedTemplate), t),
        normalizeSizeText(
          isVm ? selectedTemplate.metaText : selectedTemplate.sizeText,
        ),
        isVm
          ? fullClone
            ? t('vmCreate.cloneFull')
            : t('vmCreate.cloneLinked')
          : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : '';
  /* 摘要卡上的两个标识：规格用档位图形（与规格卡同一套 palette 配色），
     镜像用系统官方 logo（与镜像卡同一份资源），下单前一眼认出选了什么。
     两者都取不到时退回通用图标，不留空位。 */
  const summaryTier = spec
    ? tierOf(spec.cores, spec.memory, spec.disk, tierConfig)
    : null;
  const SummaryGlyph = summaryTier ? specTierGlyph(summaryTier.icon) : null;
  const summaryFamily = selectedTemplate
    ? templateFamily(selectedTemplate)
    : null;
  const orderSummary = (
    <div className="quick-order">
      {/* 两项核心选择：规格与镜像。做成两张卡，数字/名称给到最大字号 */}
      <div className="quick-order-core">
        <div className="quick-core-card">
          <div className="quick-core-head">
            <span
              className="quick-core-icon"
              data-palette={summaryTier?.palette}
              aria-hidden="true"
            >
              {SummaryGlyph ? <SummaryGlyph size={13} /> : <IconCpu size={13} />}
            </span>
            <span className="quick-core-label">
              {t('quickDeploy.summarySpecKey')}
            </span>
            {spec ? (
              <span className="quick-core-sub" title={spec.name}>
                {spec.name}
              </span>
            ) : null}
            {quantity > 1 ? (
              <span className="quick-core-qty">
                {t('quickDeploy.specTimes', { qty: quantity, unit })}
              </span>
            ) : null}
          </div>
          {spec ? (
            <div className="quick-core-metrics">
              <span className="quick-core-metric">
                <b>{spec.cores}</b>
                <i>{t('quickDeploy.specUnitCores')}</i>
              </span>
              <span className="quick-core-metric">
                <b>{gb(spec.memory)}</b>
                <i>{t('quickDeploy.specUnitMem')}</i>
              </span>
              <span className="quick-core-metric">
                <b>{spec.disk}</b>
                <i>{t('quickDeploy.specUnitDisk')}</i>
              </span>
            </div>
          ) : (
            <div className="quick-core-empty">
              {t('guestCreate.notChosen')}
            </div>
          )}
        </div>

        {/* 额外数据盘：跟在规格之后、系统镜像之前 —— 它和规格卡里的「磁盘」
           是两件事（系统盘 / 加的数据盘），挨着才分得清；没加盘时整块不出现。
           is-aux 是单行卡，视觉上比两张核心卡轻一级，不抢重心。 */}
        {extraDisks.length ? (
          <div className="quick-core-card is-aux">
            <span className="quick-core-icon" aria-hidden="true">
              <IconStorage size={13} />
            </span>
            <span className="quick-core-label">
              {t('quickDeploy.summaryDisks')}
            </span>
            <span className="quick-core-aux-value">
              {t('quickDeploy.diskTotalMeta', {
                n: extraDisks.length,
                size: extraDiskGb,
              })}
              {quantity > 1 ? (
                <span className="quick-order-times">
                  {t('quickDeploy.diskBatchTimes', { n: quantity })}
                </span>
              ) : null}
            </span>
          </div>
        ) : null}

        {/* 系统镜像：左侧只有「图标 + 标签」，右侧把镜像名与说明叠成一列右对齐
            —— 两行都贴着右边，右侧不再留半张空白，也和下面「标签左 / 值右」
            的位置行同一个节奏。 */}
        <div className="quick-core-card is-compact">
          <span
            className={`quick-core-icon${summaryFamily ? ' is-os' : ''}`}
            aria-hidden="true"
          >
            {summaryFamily ? (
              <OsLogo family={summaryFamily} size="group" />
            ) : (
              <IconLayers size={13} />
            )}
          </span>
          <span className="quick-core-label">
            {t('quickDeploy.sectionImage')}
          </span>
          <span className="quick-core-side">
            <span
              className="quick-core-inline-name"
              title={imageName ?? undefined}
            >
              {imageName ?? t('guestCreate.notChosen')}
            </span>
            {summaryImageMeta ? (
              <span className="quick-core-meta">{summaryImageMeta}</span>
            ) : null}
          </span>
        </div>
      </div>

      {/* 额度：次一级的状态信息，放在核心选择之后 */}
      <div className="quick-order-quota-card">
        <div className="quick-order-quota-head">
          <span className="quick-order-key">{quotaLabel}</span>
          {!quota ? (
            <span className="quick-order-loading">
              <Spinner size={12} /> {t('quickDeploy.loadingQuota')}
            </span>
          ) : !quota.limited ? (
            <span className="quick-order-quota-num">
              {t('quickDeploy.quotaUnlimitedUsed', {
                used: quota.used,
                unit,
              })}
            </span>
          ) : quota.quota === null ? (
            <span className="quick-order-quota-num">
              {t('quickDeploy.quotaNoCapUsed', {
                used: quota.used,
                unit,
              })}
            </span>
          ) : (
            <span className="quick-order-quota-num">
              {t('quickDeploy.quotaUsedOf', {
                used: quota.used,
                quota: quota.quota,
                unit,
              })}
            </span>
          )}
        </div>
        {quota?.limited && quota.quota !== null ? (
          <>
            <span className={`quick-order-bar ${quotaTone}`} aria-hidden="true">
              <span style={{ width: `${quotaPct}%` }} />
            </span>
            <div className="quick-order-note">
              {quantity > 1 ? (
                <span className="deploy-chip">
                  {t('quickDeploy.quotaThisBatch', {
                    qty: quantity,
                    unit,
                  })}
                </span>
              ) : null}
              {quotaShort ? (
                <span className="quick-order-warn">
                  {t('quickDeploy.quotaShortLeft', {
                    n: quota.remaining,
                    unit,
                  })}
                  {t('quickDeploy.quotaShortNeed', {
                    qty: quantity,
                    unit,
                  })}
                </span>
              ) : (
                <span>
                  {t('quickDeploy.quotaAfter', {
                    n: (quota.remaining ?? 0) - quantity,
                    unit,
                  })}
                </span>
              )}
            </div>
          </>
        ) : null}

        {/* 用户可用下发额度：台数是主数字，本次占用与资源剩余压成次级行。
            这里的 quantity / 规格就是真正会提交的那份，不需要再推断一次。 */}
        <QuotaAvailability
          quota={quota}
          group={myGroup}
          countUnit={unit}
          specOver={quotaOver.length > 0 || quotaTotalOver.length > 0}
          loading={quotaQuery.isLoading || myQuotaQuery.isLoading}
          compact
          order={{
            count: quantity,
            cores: orderCores,
            memory_mb: orderMemoryMb,
            disk_gb: orderDiskGb,
          }}
        />
      </div>

      {/* 其余：名称、部署位置与初始登录，一行一项即可 */}
      <dl className="quick-order-list">
        {/* 名称原先只在左侧表单里，右栏核对时看不到：合并后补一行，
            批量时直接报命名模板与台数 */}
        <div className="quick-order-item">
          <dt>{t('quickDeploy.labelName')}</dt>
          <dd
            title={
              quantity > 1
                ? namePattern || name
                : name || undefined
            }
          >
            {quantity > 1 ? (
              t('quickDeploy.nameBatchSummary', {
                name: namePattern.trim() || name,
                n: quantity,
              })
            ) : (
              <span className={name.trim() ? undefined : 'quick-place-missing'}>
                {name.trim() || t('guestCreate.notChosen')}
              </span>
            )}
          </dd>
        </div>

        {/* 位置按「区域 → 集群 → 节点」逐级写明：右栏只报一个节点时，
            用户看不出它属于哪个机房、哪套 PVE，核对时还得回去翻表单。 */}
        <div className="quick-order-item">
          <dt>{t('quickDeploy.placeRegion')}</dt>
          <dd>{region || t('vmCreate.regionAll')}</dd>
        </div>

        <div className="quick-order-item">
          <dt>{t('quickDeploy.placeCluster')}</dt>
          <dd title={clusterLabel || undefined}>{clusterLabel}</dd>
        </div>

        <div className="quick-order-item">
          <dt>{t('quickDeploy.labelNode')}</dt>
          <dd>
            <span className={node ? undefined : 'quick-place-missing'}>
              {node || t('guestCreate.notChosen')}
            </span>
            {node && recommendedNode?.node === node ? (
              <span className="quick-place-tag">
                {t('nodePicker.recommended')}
              </span>
            ) : null}
          </dd>
        </div>

        <div className="quick-order-item">
          <dt>{t('quickDeploy.loginBlockTitle')}</dt>
          <dd>
            {isVm ? ciUser || 'root' : 'root'} ·{' '}
            {/* 密码是必填项：没填时用警示色，别让汇总看起来「一切就绪」 */}
            <span className={password ? undefined : 'quick-place-missing'}>
              {password
                ? t('vmCreate.ciPasswordSet')
                : t('quickDeploy.pwStateMissingRequired')}
            </span>
          </dd>
        </div>
      </dl>
    </div>
  );

  const orderActions = (
    <>
      {/* 校验清单：点过「创建」才出现，一次列全所有还缺的必填项。
          每条都能点 —— 点了滚到对应字段并高亮，用户不必自己在长表单里找。
          只显示第一条（旧行为）时，用户要「补一项 → 再点 → 再被打回」来回
          好几轮，每次都还得自己定位。 */}
      {showMissing && missingFields.length ? (
        <div className="quick-missing" role="alert">
          <div className="quick-missing-title">
            {t('quickDeploy.missingTitle', { n: missingFields.length })}
          </div>
          <ul className="quick-missing-list">
            {missingFields.map((field) => (
              <li key={`${field.key}-${field.label}`}>
                <button
                  type="button"
                  className={`quick-missing-item${
                    focusedMissing === field.key ? ' is-focus' : ''
                  }`}
                  onClick={() => focusMissing(field)}
                  /* 让「点它做什么」可被读屏念出来 */
                  title={t('quickDeploy.missingJump')}
                >
                  <span className="quick-missing-label">{field.label}</span>
                  <span className="quick-missing-text">{field.message}</span>
                  <span className="quick-missing-jump" aria-hidden="true">
                    {t('quickDeploy.missingJumpAction')}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <Button
        variant="primary"
        icon={<IconCloud size={15} />}
        loading={busy}
        disabled={!canCreate}
        onClick={() => void submit()}
      >
        {isVm ? t('quickDeploy.createVm') : t('quickDeploy.createLxc')}
      </Button>
      <Button variant="secondary" onClick={onClose} disabled={busy}>
        {t('common.cancel')}
      </Button>
    </>
  );

  /* 批量提交后不再显示表单：保留结果页，让每台的 PVE 任务在这里跑完。
     跑完之后创建页会自己被叫走（onSettled → 跳列表 + 结果提示卡），所以这里
     的「完成」只负责「提前离开」—— 不把还没落定的批次当成成功带回列表。 */
  if (batchResult) {
    return (
      <>
        <BatchCreateProgress
          response={batchResult}
          /* 这批任务是在哪条连接上发起的：轮询任务与回查列表都要带上，
             否则多连接部署里普通用户会被当成「这不是你的任务」 */
          connectionId={targetConn}
          onSettled={(rows) =>
            onBatchFinished?.({ kind: isVm ? 'qemu' : 'lxc', rows })
          }
          onClose={() => {
            setBatchResult(null);
            onClose();
          }}
        />
        {/* 结果页仍然把下单摘要留在右栏（按钮由结果页自己管），
            避免整块右栏空着 */}
        {asideSlots.summary
          ? createPortal(orderSummary, asideSlots.summary)
          : null}
      </>
    );
  }

  return (
    <>
      <div className="create-surface">
      {/* 权限 / 额度 / 无规格的提示：整页级提示，放在纸面顶部而不是塞进某个分区 */}
      <div className="create-notices">
        {!canCreate ? (
          <Notice tone="warning" title={t('quickDeploy.noPermTitle')}>
            {t('quickDeploy.noPermBody')}
          </Notice>
        ) : null}

        {/* 全局台数上限用尽。管理员要「已用 / 上限」和去哪儿改（就是他配的那一份）；
            普通用户看了这两个数字只会困惑 —— 设置页是管理员的，他也改不了，
            所以只留一句「找管理员」。 */}
        {globalQuotaBlocked ? (
          <Notice
            tone="warning"
            title={t('quickDeploy.quotaBlockedTitle', {
              label: quota?.label ?? '',
            })}
          >
            {isAdmin
              ? t('quickDeploy.quotaBlockedBody', {
                  used: quota?.used,
                  quota: quota?.quota,
                })
              : t('quota.askAdmin')}
          </Notice>
        ) : null}

        {/* 按人分配的额度超了：说清超的是哪一项、名下还剩多少。出口与上面那条
            不同 —— 这不是用户在「设置」里能改的东西，得找管理员调额度。 */}
        {quotaOver.length > 0 ? (
          <Notice
            tone="warning"
            title={t('quickDeploy.quotaSpecTitle', {
              label: quota?.label ?? t('quickDeploy.quotaFallback'),
            })}
          >
            {t('quickDeploy.quotaSpecBody', {
              over: quotaOverLabels,
              summary: mySummary,
            })}
          </Notice>
        ) : null}

        {!specsQuery.isLoading && specs.length === 0 ? (
          <Notice tone="info" title={t('quickDeploy.noSpecTitle')}>
            {t('quickDeploy.noSpecPre')}{' '}
            <button type="button" className="link-button" onClick={onSwitchToCustom}>
              {t('quickDeploy.noSpecCustom')}
            </button>
            {t('quickDeploy.noSpecPost')}
          </Notice>
        ) : null}

      </div>

        {/* ---- 1. 实例名称与登录 ----
            名称、数量、初始凭据都是「整批共用」的属性：这批机器叫什么、用
            什么密码，在这里一次定完。原先登录单独占一段，只有一两个输入框，
            夹在表单里像一段没收尾的内容。 */}
        <section
          className="create-section quick-identity-section"
          id={QUICK_SECTION_IDS[0]}
        >
          <CreateSectionHead
            index={1}
            title={t('quickDeploy.sectionNameLogin')}
          />
          {/* 这一列里分两组：左边「叫什么」（名称 / 数量，命名模板 / 标签），
              右边「怎么登」（初始凭据）。够宽时两组左右并排（见
              create-page.css 的 @container quick-identity），窄屏才上下叠。 */}
          <div className="quick-identity">
            <div className="quick-identity-main">
              {/* 名称 / 数量同一行：数量决定批量命名 */}
              <div className="quick-name-row">
                <Input
                  label={t('quickDeploy.labelName')}
                  required
                  id={QUICK_FIELD_IDS.name}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  /* 点过创建之后才报：见 showMissing 的说明 */
                  error={
                    showMissing && missingKeys.has('name')
                      ? t('quickDeploy.missName')
                      : undefined
                  }
                  placeholder={
                    isVm
                      ? t('quickDeploy.namePlaceholderVm')
                      : t('quickDeploy.namePlaceholderLxc')
                  }
                />
                <Input
                  label={t('batchCreate.quantity')}
                  id={QUICK_FIELD_IDS.quantity}
                  type="number"
                  min={1}
                  max={50}
                  value={quantity}
                  error={
                    showMissing && missingKeys.has('quantity')
                      ? t('batchCreate.errQuantity')
                      : undefined
                  }
                  onChange={(e) => {
                    const next = Number(e.target.value);
                    setQuantity(Number.isFinite(next) ? Math.floor(next) : 1);
                  }}
                  /* 加减步进：触屏上比原生的两个小箭头好按，也让这一行有个
                     看得出来的「可调」控件；直接输入仍然照常可用 */
                  className="quick-qty-input"
                  prefix={
                    <IconButton
                      className="quick-qty-btn"
                      label={t('quickDeploy.qtyDecrease')}
                      disabled={quantity <= 1}
                      onClick={() => setQuantity((n) => Math.max(1, n - 1))}
                    >
                      <IconMinus size={13} />
                    </IconButton>
                  }
                  suffix={
                    <IconButton
                      className="quick-qty-btn"
                      label={t('quickDeploy.qtyIncrease')}
                      disabled={quantity >= 50}
                      onClick={() => setQuantity((n) => Math.min(50, n + 1))}
                    >
                      <IconPlus size={13} />
                    </IconButton>
                  }
                />
              </div>
              {/* 命名模板与标签同一行：数量 > 1 时模板排在标签前面；
                  单台部署时这一行只剩标签 */}
              <div className="quick-name-foot">
                {quantity > 1 ? (
                  <Input
                    label={t('batchCreate.pattern')}
                    value={namePattern}
                    onChange={(e) => setNamePattern(e.target.value)}
                    hint={t('batchCreate.patternHint')}
                  />
                ) : null}
                <Input
                  label={t('quickDeploy.labelTags')}
                  value={tags}
                  onChange={(e) => setTags(e.target.value)}
                  placeholder={t('quickDeploy.tagsPlaceholder')}
                />
                {quantity > 1 ? (
                  <div className="quick-batch-preview">
                    {t('batchCreate.preview', {
                      names: batchNames.join(', '),
                    })}
                  </div>
                ) : null}
              </div>
            </div>

            {/* 登录凭据：与名称同一列里的第二组 —— 浅底一张面板，标题行说明
                「写到哪里」，说明文字统一收在字段下方一行（原先挂在密码框上，
                用户名那一列下面空一截，两列底边对不齐）。 */}
            <div
              className="quick-login"
              role="group"
              aria-labelledby={`${loginGroupId}-title`}
            >
              <div className="quick-login-head">
                <span className="quick-login-icon" aria-hidden="true">
                  <IconKey size={13} />
                </span>
                <span className="quick-login-title" id={`${loginGroupId}-title`}>
                  {t('quickDeploy.loginBlockTitle')}
                </span>
                {/* 状态跟着输入框实时变：不填密码时也能一眼确认「这一步可以跳过」 */}
                <span
                  className={`quick-login-state${password ? ' is-set' : ''}`}
                  aria-live="polite"
                >
                  {password
                    ? t('quickDeploy.pwStateSet')
                    : t('quickDeploy.pwStateNone')}
                </span>
                {isVm ? (
                  <span className="quick-login-note">
                    {t('quickDeploy.loginSubtitleVm')}
                  </span>
                ) : null}
              </div>
              <div className="quick-login-fields">
                {isVm ? (
                  <Input
                    label={t('quickDeploy.labelUser')}
                    value={ciUser}
                    onChange={(e) => setCiUser(e.target.value)}
                    placeholder="root"
                  />
                ) : null}
                <Input
                  label={
                    isVm
                      ? t('quickDeploy.labelPassword')
                      : t('quickDeploy.labelRootPassword')
                  }
                  required
                  id={QUICK_FIELD_IDS.password}
                  labelExtra={
                    <button
                      type="button"
                      className="quick-login-generate"
                      onClick={generatePassword}
                    >
                      {t('quickDeploy.generatePassword')}
                    </button>
                  }
                  type={showPassword ? 'text' : 'password'}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="new-password"
                  placeholder={t('quickDeploy.passwordPlaceholder')}
                  /* 错误优先于 hint：两者同时显示会让这段变两行，且
                     aria-describedby 指向两个 id 时读屏会重复念 */
                  error={
                    showMissing && missingKeys.has('password')
                      ? isVm
                        ? t('quickDeploy.missPasswordVm')
                        : t('quickDeploy.missPasswordCt')
                      : undefined
                  }
                  aria-describedby={
                    showMissing && missingKeys.has('password')
                      ? undefined
                      : `${loginGroupId}-hint`
                  }
                  suffix={
                    <IconButton
                      label={
                        showPassword
                          ? t('quickDeploy.hidePassword')
                          : t('quickDeploy.showPassword')
                      }
                      onClick={() => setShowPassword((v) => !v)}
                    >
                      {showPassword ? (
                        <IconEyeOff size={15} />
                      ) : (
                        <IconEye size={15} />
                      )}
                    </IconButton>
                  }
                />
              </div>
              <p className="quick-login-hint" id={`${loginGroupId}-hint`}>
                {[
                  t('quickDeploy.passwordHint'),
                  quantity > 1
                    ? t('quickDeploy.loginBatchShared', { n: quantity })
                    : '',
                ]
                  .filter(Boolean)
                  .join(' · ')}
              </p>
            </div>
          </div>
        </section>

        {/* ---- 2. 部署位置：区域 → 集群 → 节点 ----
            三级依次收窄：先定机房，再定那一套 PVE，最后是节点。选了集群后
            自动落到资源最宽裕的一台（只作默认值，用户随时可以换）。 */}
        <section className="create-section" id={QUICK_SECTION_IDS[1]}>
          <CreateSectionHead
            index={2}
            title={t('quickDeploy.sectionLocation')}
            actions={
              placeOpen ? (
                <button
                  type="button"
                  className="link-button"
                  onClick={() => setPlaceOpen(false)}
                >
                  {t('quickDeploy.collapse')}
                </button>
              ) : null
            }
          />
          {placeOpen ? (
            <>
              <div className="create-place-chain">
                <Select
                  label={t('vmCreate.fieldRegion')}
                  value={region}
                  onChange={(e) => setRegion(e.target.value)}
                  options={regionOptions}
                />
                <span className="create-place-arrow" aria-hidden="true">
                  ›
                </span>
                <Select
                  label={t('quickDeploy.labelConn')}
                  value={targetConn}
                  onChange={(e) => setTargetConn(e.target.value)}
                  options={
                    connectionOptions.length
                      ? connectionOptions
                      : [
                          {
                            label: t('quickDeploy.currentClusterOnly'),
                            value: '',
                          },
                        ]
                  }
                />
                <span className="create-place-arrow" aria-hidden="true">
                  ›
                </span>
                <Field
                  label={t('quickDeploy.labelNode')}
                  required
                  /* 口径放在标签行右侧：框里只留三个数字，既省宽度，
                     也避免「90% 到底是剩的还是用的」这种误读 */
                  labelExtra={
                    <span className="create-node-free-label-extra">
                      {t('nodePicker.freeResources')}
                    </span>
                  }
                  error={
                    nodesQuery.isError ? t('quickDeploy.nodeError') : undefined
                  }
                  hint={
                    nodesQuery.isError
                      ? errorMessage(nodesQuery.error)
                      : undefined
                  }
                >
                  <NodePicker
                    nodes={nodesQuery.data ?? []}
                    value={node}
                    onChange={pickNode}
                    loading={nodesQuery.isLoading}
                    recommendedValue={recommendedNode?.node}
                    freeUsage
                  />
                </Field>
              </div>
            </>
          ) : (
            /* 收起态：一行说明当前落点，点「更换」再展开三级选择 */
            <div className="quick-summary-row">
              <span className="quick-summary-label">
                {t('quickDeploy.labelLocation')}
              </span>
              <span
                className={`quick-summary-text${node ? '' : ' is-missing'}`}
              >
                {region || t('vmCreate.regionAll')} / {clusterLabel} /{' '}
                {node || t('guestCreate.notChosen')}
                {node && recommendedNode?.node === node
                  ? ` · ${t('nodePicker.recommended')}`
                  : ''}
              </span>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => setPlaceOpen(true)}
              >
                {t('quickDeploy.change')}
              </Button>
            </div>
          )}
        </section>

        {/* ---- 3. 规格与镜像 ----
            规格先定大小、镜像定装什么系统。规格区常驻展开，但首屏只摆几张
            预设卡（名称 + 用途，不堆核数/内存/磁盘读数）；要看全部点
            「查看更多规格」，展开成与向导同一套的完整列表。 */}
        <section className="create-section" id={QUICK_SECTION_IDS[2]}>
          <CreateSectionHead
            index={3}
            title={t('quickDeploy.sectionSpecImage')}
            actions={
              <div className="quick-head-actions">
                {/* 克隆方式做成「链接 / 完整」二选一：单靠一个开关，
                    关掉代表什么、开完会多出什么，都得用户自己猜 */}
                {isVm ? (
                  <div
                    className="quick-clone-mode"
                    data-full={fullClone}
                    role="radiogroup"
                    aria-label={t('quickDeploy.cloneMode')}
                  >
                    {/* 滑块跟着选中项走，切换时是「移过去」而不是「闪一下」 */}
                    <span className="quick-clone-thumb" aria-hidden="true" />
                    <button
                      type="button"
                      role="radio"
                      aria-checked={!fullClone}
                      className={`quick-clone-option${fullClone ? '' : ' is-on'}`}
                      onClick={() => setFullClone(false)}
                    >
                      {t('quickDeploy.linkedClone')}
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={fullClone}
                      className={`quick-clone-option${fullClone ? ' is-on' : ''}`}
                      onClick={() => setFullClone(true)}
                    >
                      {t('quickDeploy.fullClone')}
                    </button>
                  </div>
                ) : null}
                {/* 存储落点在控件下方单独一行出现：位置固定，
                    不会把上面的克隆方式挤来挤去 */}
                {storageNeeded ? (
                  <span
                    className="quick-head-storage"
                    title={
                      isVm
                        ? t('quickDeploy.storageHintVm')
                        : t('quickDeploy.storageHint')
                    }
                  >
                    <Select
                      label={t('quickDeploy.labelStorage')}
                      required
                      value={storage}
                      onChange={(e) => setStorage(e.target.value)}
                      options={storageOptions}
                    />
                  </span>
                ) : null}
              </div>
            }
          />

          <div className="quick-focus">
          <div className="quick-subhead">
            <span className="quick-subhead-title">
              <span className="quick-subhead-icon" aria-hidden="true">
                <IconCpu size={13} />
              </span>
              {t('quickDeploy.sectionSpec')}
            </span>
            <span className="quick-subhead-side">
              {specs.length && !specAllOpen ? (
                <span className="quick-subhead-note">
                  {t('specPicker.count', { n: specs.length })}
                </span>
              ) : null}
              {specs.length > quickSpecPicks.length || specAllOpen ? (
                <button
                  type="button"
                  className="quick-subhead-link"
                  data-open={specAllOpen}
                  aria-expanded={specAllOpen}
                  onClick={() => setSpecAllOpen((prev) => !prev)}
                >
                  {specAllOpen
                    ? t('quickDeploy.collapse')
                    : t('quickDeploy.allSpecs')}
                </button>
              ) : null}
            </span>
          </div>

          {specsQuery.isLoading ? (
            <Spinner />
          ) : specs.length === 0 ? (
            /* 空态已在上面用 Notice 说明；这里不重复占位 */
            null
          ) : specAllOpen ? (
            /* 完整列表：与「系统镜像」同一套密集行，可搜索 / 按档位筛选 */
            <SpecPicker
              specs={specs}
              value={specId}
              onChange={setSpecId}
              blockedIds={blockedSpecIds}
              tiers={specsQuery.data?.tiers}
              /* 装不下模板系统盘的档位：禁用 + 行内写明差多少 */
              unfitReasons={diskUnfitReasons}
              disabled={!canCreate}
            />
          ) : (
            /* 预设卡片：每档先给一张入口，再按一行放得下的张数补上后面的档；
               卡片上写「档位 · 共 N 档」，整排始终只有一行，读数的完整比较
               留给标题栏的「查看更多规格」。 */
            <>
              <div
                className="quick-spec-cards"
                ref={setSpecRowEl}
                role="radiogroup"
                aria-label={t('quickDeploy.sectionSpec')}
              >
                {quickSpecPicks.map(({ spec: item, tier, tierCount }) => {
                  const blocked = blockedSpecIds.has(item.id);
                  const unfit = diskUnfitReasons[item.id];
                  const selected = item.id === specId;
                  const Glyph = specTierGlyph(tier.icon);
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      className={`quick-spec-card${selected ? ' is-on' : ''}${
                        blocked || unfit ? ' is-off' : ''
                      }`}
                      disabled={Boolean(unfit) || !canCreate}
                      title={
                        unfit ??
                        (blocked ? t('vmCreate.quotaSpecOver') : item.description)
                      }
                      onClick={() => setSpecId(item.id)}
                    >
                      {/* 档位图标：左边一块浅色方块，卡片因此有视觉锚点，
                          也与「全部规格」里按档位分组的那套图形一致 */}
                      <span
                        className="quick-spec-card-mark"
                        data-palette={tier.palette}
                        aria-hidden="true"
                      >
                        <Glyph size={16} />
                      </span>
                      <span className="quick-spec-card-body">
                        <span className="quick-spec-card-head">
                          <span className="quick-spec-card-name">{item.name}</span>
                          {selected ? (
                            <span
                              className="quick-spec-card-check"
                              aria-hidden="true"
                            >
                              <IconCheck size={9} />
                            </span>
                          ) : null}
                          {unfit ? (
                            <span className="quick-spec-card-flag is-warn">
                              {t('specPicker.diskTooSmall')}
                            </span>
                          ) : blocked ? (
                            <span className="quick-spec-card-flag is-warn">
                              {t('specPicker.overQuota')}
                            </span>
                          ) : null}
                        </span>
                        <span className="quick-spec-card-desc">
                          {unfit ??
                            t('quickDeploy.specTierMeta', {
                              tier: tierLabel(tier, t),
                              n: tierCount,
                            })}
                        </span>
                      </span>
                    </button>
                  );
                })}
              </div>
            </>
          )}

          </div>

          <div className="quick-focus">
          <div className="quick-subhead">
            <span className="quick-subhead-title">
              <span className="quick-subhead-icon" aria-hidden="true">
                <IconLayers size={13} />
              </span>
              {t('quickDeploy.sectionImage')}
            </span>
            {imageOpen ? (
              <button
                type="button"
                className="quick-subhead-link"
                data-open
                aria-expanded
                onClick={() => setImageOpen(false)}
              >
                {t('quickDeploy.collapse')}
              </button>
            ) : null}
          </div>
          <Field hint={noTemplatesAnywhere ? undefined : imageHint}>
            {imageOpen || !tplItems.length ? (
              <SystemTemplatePicker
                kind={isVm ? 'vm' : 'ct'}
                items={tplItems}
                value={templateValue}
                /* 同一张镜像的多个副本默认选中目标节点上的那份 */
                preferredNode={node}
                /* 点「更多模板」要直接看到完整列表，而不是先收成摘要卡 */
                initialListOpen
                /* 完整列表是「更多模板」展开的临时视图：选完就回到快捷卡这一行 */
                collapseOnSelect
                onChange={pickTemplate}
                emptyState={templateEmptyState}
              />
            ) : (
              /* 快捷卡这一行是镜像区的常驻形态：没选时四张入口，选中后就地打勾
                 （与规格卡同一套选中样式），不再收成「将使用此模板」摘要卡 ——
                 换一张只要点旁边的卡，不必先把已选的收起来。 */
              <div
                className="quick-image-cards"
                ref={setImageRowEl}
                role="radiogroup"
                aria-label={t('quickDeploy.sectionImage')}
              >
                {quickTemplateCards.map(
                  ({ cluster, item, family, metaLine, selected }) => (
                    <button
                      key={cluster.key}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      className={`quick-image-card${selected ? ' is-on' : ''}`}
                      data-os={family.key}
                      title={item.name}
                      onClick={() => pickTemplate(item.value)}
                    >
                      <span className="quick-image-logo" aria-hidden="true">
                        <OsLogo family={family} />
                      </span>
                      <span className="quick-image-text">
                        <span className="quick-image-head">
                          <span className="quick-image-name">{item.name}</span>
                          {item.hidden ? (
                            <span
                              className="quick-image-offline"
                              title={t('templatePicker.offlineHint')}
                            >
                              {t('templatePicker.offlineBadge')}
                            </span>
                          ) : null}
                          {selected ? (
                            <span className="quick-image-check" aria-hidden="true">
                              <IconCheck size={9} />
                            </span>
                          ) : null}
                        </span>
                        <span className="quick-image-meta">{metaLine}</span>
                      </span>
                    </button>
                  ),
                )}
                {tplItems.length > 1 ? (
                  <button
                    type="button"
                    className="quick-image-more"
                    onClick={() => setImageOpen(true)}
                  >
                    <span>{t('quickDeploy.moreTemplates')}</span>
                    <span className="quick-image-more-icon" aria-hidden="true">
                      <IconChevronDown size={12} />
                    </span>
                  </button>
                ) : null}
              </div>
            )}
          </Field>
          </div>

          {/* 存储：镜像下方，可选。系统盘由规格决定，这里加的是额外数据盘；
              虚拟机是裸盘（自动分配 SCSI 槽位），容器是挂载点。 */}
          <ExtraDiskSection
            kind={isVm ? 'qemu' : 'lxc'}
            storages={diskStorages}
            disks={extraDisks}
            onChange={setExtraDisks}
            guestCount={quantity}
            defaultStorage={storage}
            nodeReady={Boolean(node)}
            disabled={!canCreate}
          />
        </section>

        {/* ---- 4. 网络 ----
            快速部署默认 DHCP：地址由所选网段的 DHCP 服务器下发。需要固定地址
            可切到静态，由系统从空闲地址池分配；没有可用网段（或池已满）时
            静态自动退回 DHCP。界面只留下「怎么拿地址」两个选项，结果由下面
            的结果条直说。 */}
        <section className="create-section" id={QUICK_SECTION_IDS[3]}>
          <CreateSectionHead
            index={4}
            title={t('quickDeploy.sectionNetwork')}
            actions={
              isVm && !sshNavOff ? (
                /* 接入安全管控：开关放标题栏，长说明挂在悬停提示上，
                   不再折进「高级选项」里多一次点击 */
                <span
                  className="quick-head-switch"
                  title={
                    primaryNic?.ipMode === 'static'
                      ? t('vmCreate.ciManageHint')
                      : t('vmCreate.ciManageDhcpHint')
                  }
                >
                  <Switch
                    label={
                      <>
                        {t('vmCreate.ciManage')}
                        {vmDefaultsQuery.data ? (
                          <span className="create-default-tag">
                            {vmDefaultsQuery.data.manage
                              ? t('vmCreate.ciManageDefaultOn')
                              : t('vmCreate.ciManageDefaultOff')}
                          </span>
                        ) : null}
                      </>
                    }
                    checked={manageOn}
                    onChange={setManage}
                  />
                </span>
              ) : undefined
            }
          />
          {/* 网络块分两层：上面一行两列设置（左「获取方式」、右「网段」），
              下面一张结果条 —— 单台时里面是「当前配置 + 一条地址卡」，多台时
              是「本批网络配置 + 逐台地址卡」，两种台数看到的是同一张卡、
              同一套地址卡样式，只是卡里的条数不同。 */}
          <div className="quick-net">
            <div className="quick-net-form">
              <NicSegmentFields
                /* 地址框统一由下面的结果条渲染（与逐台地址同一套卡片）：
                   预填仍由组件按池子做，只是不在这里出输入框 */
                hideAddress
                autoAssignAddress
                allSegments
                autoFallbackDhcpOnFull
                /* 快速部署里这块就是主决定：用带说明的卡片，而不是两个
                   需要用户猜含义的分段按钮 */
                modeVariant="cards"
                modeHints={{
                  static: t('quickDeploy.ipModeStaticDesc'),
                  dhcp: t('quickDeploy.ipModeDhcpDesc'),
                }}
                staticHint={t('quickDeploy.staticSegmentHint')}
                value={{
                  bridge: primaryNic?.bridge ?? '',
                  vlan: primaryNic?.vlan ?? '',
                  ipMode: primaryNic?.ipMode ?? 'dhcp',
                  ip: primaryNic?.ip ?? '',
                  gateway: primaryNic?.gateway ?? '',
                  poolId: primaryNic?.poolId ?? '',
                }}
                onChange={(patch) => updateNic(0, patch)}
                node={node}
                connection={targetConn}
                pools={poolsQuery.data?.pools ?? []}
                ready={Boolean(poolsQuery.data) && !bridges.isLoading}
                poolError={
                  poolsQuery.isError ? errorMessage(poolsQuery.error) : undefined
                }
              />
            </div>

            {/* 结果条：单台时地址是主角；批量静态时换成两层 —— 上面是本批共享
                的网络配置（模式 / 网段 / 网桥 / VLAN / 网关 / 空闲 / 台数），
                下面是逐台地址卡。批量真会下发 N 个不同地址，把其中第一个放大
                当「当前配置」会让人以为只有这一台有地址。
                单台的地址框也走同一套「地址卡」：一张卡、一条地址，读起来与
                多台完全一致。 */}
            <div
              className={`quick-net-result${netMissing ? ' is-missing' : ''}`}
            >
              <div className="quick-net-result-main">
                <div className="quick-net-hero">
                  <span className="quick-net-hero-icon" aria-hidden="true">
                    <IconNetwork size={18} />
                  </span>
                  <span className="quick-net-hero-text">
                    <span className="quick-net-hero-label">
                      {batchStatic
                        ? t('quickDeploy.batchNetTitle')
                        : t('quickDeploy.currentConfig')}
                      <span className="quick-net-result-mode">
                        {primaryNic?.ipMode === 'dhcp'
                          ? 'DHCP'
                          : t('quickDeploy.ipModeStatic')}
                      </span>
                    </span>
                    <span
                      className={`quick-net-hero-ip${
                        batchStatic || !netAddressIsIp ? ' is-text' : ''
                      }`}
                    >
                      {batchStatic
                        ? t('quickDeploy.batchNetCount', {
                            n: batchRowCount,
                          })
                        : netAddress}
                    </span>
                    <span className="quick-net-hero-sub">
                      {primaryPool
                        ? `${primaryPool.name} · ${primaryPool.subnet}`
                        : t('quickDeploy.noPoolSelected')}
                    </span>
                  </span>
                </div>

                <dl className="quick-net-facts">
                  <div className="quick-net-fact">
                    <dt>{t('quickDeploy.netBridge')}</dt>
                    <dd>{bridgeLabel}</dd>
                  </div>
                  <div className="quick-net-fact">
                    <dt>{t('quickDeploy.netVlan')}</dt>
                    <dd>{netVlan || '—'}</dd>
                  </div>
                  <div className="quick-net-fact">
                    <dt>{t('quickDeploy.netGateway')}</dt>
                    <dd>{netGateway}</dd>
                  </div>
                  {primaryNic?.ipMode === 'static' ? (
                    <div className="quick-net-fact">
                      <dt>{t('quickDeploy.netFree')}</dt>
                      <dd>{netFree}</dd>
                    </div>
                  ) : null}
                </dl>
              </div>

              {/* 单台静态：和多台的「逐台地址」同一套卡片 —— 一张地址卡、
                  一条地址，卡头同样说明预填来源，地址框同样可以改 */}
              {singleStatic ? (
                <div className="quick-ip-table">
                  <div className="quick-ip-table-head">
                    <span className="quick-ip-table-title">
                      {t('quickDeploy.singleIpTitle')}
                    </span>
                    <span className="quick-ip-table-side">
                      <span
                        className={`quick-ip-count${
                          singleIpInvalid ? ' is-partial' : ''
                        }`}
                      >
                        {t('quickDeploy.batchIpAssigned', {
                          done: singleIpInvalid ? 0 : 1,
                          total: 1,
                        })}
                      </span>
                      {singleIpEdited && primaryPool?.free?.length ? (
                        <Button
                          variant="ghost"
                          size="sm"
                          className="quick-ip-refill"
                          onClick={() =>
                            updateNic(0, { ip: primaryPool.free?.[0] ?? '' })
                          }
                        >
                          {t('quickDeploy.batchIpRefill')}
                        </Button>
                      ) : null}
                    </span>
                  </div>
                  {primaryPool ? (
                    <p className="quick-ip-table-hint">
                      {t('quickDeploy.singleIpHint')}
                    </p>
                  ) : null}

                  <ul className="quick-ip-rows is-single">
                    <li
                      className={`quick-ip-row${
                        singleIpInvalid ? ' has-error' : ''
                      }`}
                    >
                      <span className="quick-ip-index">1</span>
                      <span
                        className="quick-ip-name"
                        title={name.trim() || undefined}
                      >
                        {name.trim() || t('quickDeploy.singleIpGuest')}
                      </span>
                      <Input
                        mono
                        block
                        value={primaryNic?.ip ?? ''}
                        onChange={(e) => updateNic(0, { ip: e.target.value })}
                        placeholder={t('quickDeploy.ipPlaceholder')}
                        aria-label={t('quickDeploy.labelIp')}
                        className="quick-ip-input"
                        autoComplete="off"
                        spellCheck={false}
                      />
                      <span
                        className={`quick-ip-state${
                          singleIpInvalid
                            ? ' is-error'
                            : singleIpEdited
                              ? ' is-manual'
                              : ''
                        }`}
                      >
                        {singleIpInvalid
                          ? t('quickDeploy.batchIpStateError')
                          : singleIpEdited
                            ? t('quickDeploy.batchIpStateManual')
                            : t('quickDeploy.batchIpStateAuto')}
                      </span>
                      {singleIpMsg ? (
                        <span className="quick-ip-msg" role="alert">
                          {singleIpMsg}
                        </span>
                      ) : null}
                    </li>
                  </ul>
                </div>
              ) : null}

              {batchStatic ? (
                batchPool ? (
                  <div className="quick-ip-table">
                    <div className="quick-ip-table-head">
                      <span className="quick-ip-table-title">
                        {t('quickDeploy.batchIpTableTitle')}
                      </span>
                      <span className="quick-ip-table-side">
                        <span
                          className={`quick-ip-count${
                            batchIpReady < batchRowCount ? ' is-partial' : ''
                          }`}
                        >
                          {t('quickDeploy.batchIpAssigned', {
                            done: batchIpReady,
                            total: batchRowCount,
                          })}
                        </span>
                        {hasBatchIpEdits ? (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="quick-ip-refill"
                            onClick={() => setBatchIpEdits({})}
                          >
                            {t('quickDeploy.batchIpRefill')}
                          </Button>
                        ) : null}
                      </span>
                    </div>
                    {batchIps.length ? (
                      <p className="quick-ip-table-hint">
                        {t('quickDeploy.batchIpHint')}
                      </p>
                    ) : null}

                    <ul className="quick-ip-rows">
                      {Array.from({ length: batchRowCount }, (_, index) => {
                        const problem = batchIpRowError(index);
                        const edited = batchIpEdited(index);
                        return (
                          <li
                            key={index}
                            className={`quick-ip-row${problem ? ' has-error' : ''}`}
                          >
                            <span className="quick-ip-index">{index + 1}</span>
                            <span
                              className="quick-ip-name"
                              title={batchNames[index] || undefined}
                            >
                              {batchNames[index] ||
                                t('quickDeploy.batchIpGuest', { n: index + 1 })}
                            </span>
                            <Input
                              mono
                              block
                              value={batchIpRaw(index)}
                              onChange={(e) => {
                                const value = e.target.value;
                                setBatchIpEdits((prev) => ({
                                  ...prev,
                                  [index]: value,
                                }));
                              }}
                              placeholder={t('quickDeploy.ipPlaceholder')}
                              aria-label={t('quickDeploy.batchIpInput', {
                                n: index + 1,
                              })}
                              className="quick-ip-input"
                              autoComplete="off"
                              spellCheck={false}
                            />
                            <span
                              className={`quick-ip-state${
                                problem
                                  ? ' is-error'
                                  : edited
                                    ? ' is-manual'
                                    : ''
                              }`}
                            >
                              {problem
                                ? t('quickDeploy.batchIpStateError')
                                : edited
                                  ? t('quickDeploy.batchIpStateManual')
                                  : t('quickDeploy.batchIpStateAuto')}
                            </span>
                            {problem ? (
                              <span className="quick-ip-msg" role="alert">
                                {problem}
                              </span>
                            ) : null}
                          </li>
                        );
                      })}
                    </ul>

                    {batchIps.length < batchRowCount ? (
                      <p className="quick-ip-warn">
                        {t('quickDeploy.batchIpScarce', {
                          n: batchIps.length,
                          need: batchRowCount,
                        })}
                      </p>
                    ) : null}
                  </div>
                ) : (
                  /* 没选网段时列空表格只会看到一列「请填写地址」；先说清下一步 */
                  <p className="quick-ip-empty">
                    {t('quickDeploy.batchIpPickPool', {
                      count: batchRowCount,
                    })}
                  </p>
                )
              ) : null}
            </div>
          </div>
        </section>
      </div>
      {asideSlots.summary
        ? createPortal(orderSummary, asideSlots.summary)
        : null}
      {asideSlots.actions
        ? createPortal(orderActions, asideSlots.actions)
        : null}
    </>
  );
}
