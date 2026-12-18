/* ==========================================================================
   pvecenter — 穿透规则新建 / 编辑 / 登记弹窗

   客户端规则页（Frp.tsx）与 frps 监控页的「代理（规则）」面板共用这一个弹窗：
   两边提交的都是同一条 POST /api/frp/rules，校验、目标选择与端口策略完全一致。

   两种接管方式：
     · 面板 frpc 接管（takeover）：写进 frpc 配置并自动重载，TCP 需要内网目标
       与公网端口，HTTP / HTTPS 需要内网目标与域名；
     · 仅做登记（record）：只记录规则，不改 frpc 配置、不重启 frpc；内网目标
       与端口可留空。该方式只在监控页登记 frps 代理时可选，客户端规则页固定
       为「面板 frpc 接管」。
   监控页通过 initialValues / lockServer 预填代理信息并固定当前服务端。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { errorMessage } from '../api/client';
import { frpApi } from '../api/endpoints';
import type {
  FrpPolicy,
  FrpRuleInput,
  FrpRuleMode,
  FrpServer,
} from '../api/types';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import { Input, Select } from './ui/Input';
import { TargetSelect, type TargetChoice } from './ui/TargetSelect';
import { Modal } from './ui/Modal';
import { IconCheck } from './Icons';
import { useToast } from '../hooks/useToast';
import { useT } from '../i18n';
import {
  DOMAIN_TAKEOVER_TYPES,
  isValidDomain,
  isValidSubdomain,
  normaliseDomain,
  normaliseSubdomain,
  parseDomainList,
} from '../utils/frpDomain';

export const EMPTY_RULE: FrpRuleInput = {
  mode: 'takeover',
  name: 'tunnel',
  type: 'tcp',
  local_ip: '',
  local_port: 8080,
  remote_port: 40000,
  custom_domains: [],
};

/* ---------------------------------------------------------------------------
   前端侧的轻量校验（权威判定在后端：归属要查 PVE、白名单是管理员配置）
   --------------------------------------------------------------------------- */
export function isIpLiteral(value: string): boolean {
  const text = value.trim().replace(/^\[/, '').replace(/\]$/, '');
  if (!text) return false;
  if (text.includes(':')) {
    // IPv6 只做「字符合法 + 至少两段」的粗判，具体由后端 ipaddress 校验
    return /^[0-9A-Fa-f:.]+$/.test(text) && text.split(':').length >= 3;
  }
  return (
    text.split('.').length === 4 &&
    text
      .split('.')
      .every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255)
  );
}

function ipv4ToInt(ip: string): number | null {
  const parts = ip.trim().split('.');
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const octet = Number(part);
    if (octet > 255) return null;
    value = value * 256 + octet;
  }
  return value;
}

/** ``cidr`` 是否覆盖 ``ip``（只处理 IPv4；其余交给后端判定）。 */
function cidrContains(cidr: string, ip: string): boolean {
  const [base, bitsRaw] = cidr.trim().split('/');
  const target = ipv4ToInt(ip);
  const network = ipv4ToInt(base);
  if (target === null || network === null) return false;
  const bits = bitsRaw === undefined || bitsRaw === '' ? 32 : Number(bitsRaw);
  if (!Number.isInteger(bits) || bits < 0 || bits > 32) return false;
  if (bits === 0) return true;
  const mask = bits === 32 ? 0xffffffff : (0xffffffff << (32 - bits)) >>> 0;
  return ((target & mask) >>> 0) === ((network & mask) >>> 0);
}

const PROXY_TYPE_RE = /^[a-z][a-z0-9_-]{0,15}$/;
const SOURCE_PROXY_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;

type DomainMode = 'subdomain' | 'custom';

interface RuleForm {
  name: string;
  type: string;
  source_proxy: string;
  local_ip: string;
  local_port: number;
  remote_port: number;
  custom_domains: string;
  subdomain: string;
  domain_mode: DomainMode;
  server_id: string;
}

export interface FrpRuleDialogProps {
  open: boolean;
  initialName?: string;
  /** 预填字段（登记 frps 上未登记的代理 / 编辑规则时带上来）；只影响打开那一刻的初值 */
  initialValues?: Partial<FrpRuleInput>;
  /** 已配置的服务端；规则必须从中选一个 */
  servers: FrpServer[];
  /** 预设选中的服务端 id（登记时固定当前监控节点） */
  initialServerId?: string;
  policy?: FrpPolicy;
  /** 覆盖弹窗标题 / 描述 / 提交按钮 / 成功提示（登记或编辑流程用） */
  title?: string;
  description?: string;
  submitLabel?: string;
  successTitle?: string;
  successDetail?: string;
  /** 保存失败时的 toast 标题（默认「创建失败」，编辑流程传「保存失败」） */
  submitErrorTitle?: string;
  /** 表单顶部的补充提示（例如登记代理的来源说明） */
  notice?: ReactNode;
  /** 管理员登记代理时可代填归属用户（对应创建接口的 username） */
  allowOwner?: boolean;
  initialOwner?: string;
  /** 服务端固定为当前这一台（登记代理时不允许切到别的节点） */
  lockServer?: boolean;
  /** 禁止选择「面板 frpc 接管」（例如代理类型不是 TCP / HTTP / HTTPS） */
  takeoverDisabled?: boolean;
  /** 禁止接管时展示的具体原因；不传则按「不支持的类型」给默认文案 */
  takeoverDisabledHint?: string;
  /** 是否允许选择「仅做登记」；规则页新建 / 编辑固定为接管，只有监控页登记代理才为 true */
  allowRecordOnly?: boolean;
  /** 打开弹窗时默认选中的接管方式；缺省从 initialValues.mode 读取 */
  initialMode?: FrpRuleMode;
  /** 编辑已有规则时传规则 id：策略快照会排除它自己占用的公网端口，避免自冲突 */
  excludeRuleId?: string;
  onClose: () => void;
  onSave: (payload: FrpRuleInput & { username?: string }) => Promise<void>;
}

export function FrpRuleDialog({
  open,
  initialName = '',
  initialValues,
  servers,
  initialServerId,
  policy,
  title,
  description,
  submitLabel,
  successTitle,
  successDetail,
  submitErrorTitle,
  notice,
  allowOwner = false,
  initialOwner = '',
  lockServer = false,
  takeoverDisabled = false,
  takeoverDisabledHint,
  allowRecordOnly = true,
  initialMode,
  excludeRuleId,
  onClose,
  onSave,
}: FrpRuleDialogProps) {
  const t = useT();
  const toast = useToast();
  const [mode, setMode] = useState<FrpRuleMode>('takeover');
  const [form, setForm] = useState<RuleForm>({
    name: initialName,
    type: 'tcp',
    source_proxy: '',
    local_ip: '',
    local_port: 8080,
    remote_port: 40000,
    custom_domains: '',
    subdomain: '',
    domain_mode: 'subdomain',
    server_id: '',
  });
  const [owner, setOwner] = useState(initialOwner);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const formRef = useRef<HTMLFormElement>(null);

  /* 端口占用按「选中的服务端」算：不同 frps 的公网端口互不冲突。 */
  const serverId = form.server_id ?? '';
  const scopedPolicyQuery = useQuery({
    queryKey: ['frp', 'policy', 'server', serverId, excludeRuleId ?? ''],
    queryFn: () => frpApi.policy({ serverId, excludeRuleId }),
    enabled: open && Boolean(serverId),
    staleTime: 60_000,
  });
  const portPolicy = scopedPolicyQuery.data ?? policy;
  /* 编辑规则时策略查询还没回来，父级快照里仍包含这条规则自己占用的端口：
     先把它摘掉，否则打开弹窗立刻保存会被误报「公网端口已被占用」。 */
  const usedRemotePorts = (portPolicy?.used_remote_ports ?? []).filter(
    (port) => !(excludeRuleId && port === initialValues?.remote_port),
  );
  const selectedServer = servers.find((server) => server.id === serverId);
  const subdomainHost = (
    selectedServer?.subdomain_host ??
    (portPolicy?.server_id === serverId ? portPolicy?.subdomain_host : '') ??
    ''
  )
    .trim()
    .toLowerCase();

  /* 普通用户的目标只能从「自己名下的虚机 / 容器 + 管理员授权给他的地址」里
     选：下拉的选项就是 /api/frp/policy 的 targets / granted，后端用同一份清单
     判定 —— 界面上根本没有「填一个别人的 IP 试试」这条路。只有放行过网段时，
     才多给一个手动输入的入口（输入后仍然按网段校验）。 */
  const restricted = policy?.restricted ?? false;
  /* 管理员的可选目标要逐条连接读 PVE（离线连接会一直等到超时），所以不跟页面
     一起拉：只在弹窗打开时单独请求一次。普通用户那份随 policy 一起到 —— 他们
     名下没有归属机器时后端根本不会碰 PVE，很便宜。 */
  const targetsQuery = useQuery({
    queryKey: ['frp', 'policy', 'targets', serverId, excludeRuleId ?? ''],
    queryFn: () => frpApi.policy({ withTargets: true, serverId, excludeRuleId }),
    enabled: open && mode === 'takeover' && !restricted,
    staleTime: 60_000,
  });
  const targets = restricted
    ? policy?.targets ?? []
    : targetsQuery.data?.targets ?? [];
  /* 读 PVE 失败（连接不通等）：下拉里只剩「自定义」，得说清为什么 */
  const targetsError = restricted ? '' : targetsQuery.data?.own_ips_error ?? '';
  const targetsLoading = !restricted && targetsQuery.isLoading;
  const granted = policy?.granted ?? [];
  const grantedIps = granted.filter((item) => !item.includes('/'));
  const grantedCidrs = granted.filter((item) => item.includes('/'));
  const manualCidrs = [...(policy?.allow_cidrs ?? []), ...grantedCidrs];
  const allowManual = restricted && manualCidrs.length > 0;
  /* 下拉的候选：虚机 / 容器（带主机名、VMID）+ 管理员单独放行的 IP（没有主机名，
     只标一句「管理员授权」）。两种都支持按主机名 / IP / VMID 搜索。 */
  const choices = useMemo<TargetChoice[]>(() => {
    const guests: TargetChoice[] = targets.map((item) => ({
      ip: item.ip,
      name: item.name,
      vmid: item.vmid,
      node: item.node,
      type: item.type,
    }));
    const grantedOnly: TargetChoice[] = grantedIps
      .filter((ip) => !targets.some((item) => item.ip === ip))
      .map((ip) => ({ ip, note: t('frp.targetGrantedName') }));
    return [...guests, ...grantedOnly];
  }, [targets, grantedIps, t]);
  const [manual, setManual] = useState(false);
  /* 普通用户编辑一条「管理员放行网段内、手动填写」的规则时，重新打开弹窗
     要回到手动模式：否则界面上既看不到原地址，保存也会被前端校验拦截。 */
  const restrictedManualTarget = useMemo(() => {
    if (!open || mode !== 'takeover' || !restricted || !allowManual) return false;
    const ip = form.local_ip.trim();
    if (!ip) return false;
    if (targets.some((item) => item.ip === ip) || grantedIps.includes(ip)) {
      return false;
    }
    return manualCidrs.some((cidr) => cidrContains(cidr, ip));
  }, [
    open,
    mode,
    restricted,
    allowManual,
    form.local_ip,
    targets,
    grantedIps,
    manualCidrs,
  ]);
  useEffect(() => {
    if (restrictedManualTarget && !manual) setManual(true);
  }, [restrictedManualTarget, manual]);
  const noTarget =
    mode === 'takeover' && restricted && choices.length === 0 && !allowManual;

  const proxyType = form.type.trim().toLowerCase() || 'tcp';
  const takeoverSupported = DOMAIN_TAKEOVER_TYPES.includes(proxyType);
  /* 只有面板 frpc 能接管的类型（TCP / HTTP / HTTPS）才允许选接管模式 */
  const takeoverBlocked =
    takeoverDisabled || (mode === 'record' && !takeoverSupported);
  const blockedHint =
    takeoverDisabledHint ||
    t('frp.recordTypeUnsupportedTakeover', { type: proxyType.toUpperCase() });

  /* 普通用户编辑管理员设了自定义域名的接管规则：域名只读保留，改了后端会拒绝 */
  const initialModeResolved: FrpRuleMode =
    initialValues?.mode === 'record' ? 'record' : 'takeover';
  const lockedCustomDomains =
    restricted &&
    initialModeResolved === 'takeover' &&
    (initialValues?.custom_domains?.length ?? 0) > 0;

  /* 策略与默认名每秒都在轮询 / 重算，如果它们进了依赖，弹窗开着的时候也会
     把用户正在填的内容冲掉。只在「打开」这一刻取一次初值。 */
  const policyRef = useRef(policy);
  policyRef.current = policy;
  const serversRef = useRef(servers);
  serversRef.current = servers;
  const initialNameRef = useRef(initialName);
  initialNameRef.current = initialName;
  const initialValuesRef = useRef(initialValues);
  initialValuesRef.current = initialValues;
  const initialOwnerRef = useRef(initialOwner);
  initialOwnerRef.current = initialOwner;
  const initialModeRef = useRef(initialMode);
  initialModeRef.current = initialMode;
  const initialServerIdRef = useRef(initialServerId);
  initialServerIdRef.current = initialServerId;

  useEffect(() => {
    if (!open) return;
    const current = policyRef.current;
    const seeded = initialValuesRef.current ?? {};
    const candidates = current?.targets ?? [];
    const firstGranted = (current?.granted ?? []).find(
      (item) => !item.includes('/'),
    );
    const seededMode: FrpRuleMode =
      initialModeRef.current ??
      (seeded.mode === 'record' ? 'record' : 'takeover');
    const nextMode = takeoverDisabled
      ? 'record'
      : allowRecordOnly
        ? seededMode
        : 'takeover';
    const rawType = String(seeded.type ?? EMPTY_RULE.type ?? 'tcp')
      .trim()
      .toLowerCase() || 'tcp';
    const nextType =
      nextMode === 'takeover' && !DOMAIN_TAKEOVER_TYPES.includes(rawType)
        ? 'tcp'
        : rawType;
    const seededCustom = seeded.custom_domains ?? [];
    const seededDomainMode: DomainMode =
      seededCustom.length > 0 ? 'custom' : 'subdomain';
    setMode(nextMode);
    setForm({
      name: seeded.name ?? initialNameRef.current ?? EMPTY_RULE.name,
      type: nextType,
      source_proxy: seeded.source_proxy ?? '',
      /* 默认选第一台：用户不必为了「随便连哪台」先做一次选择 */
      server_id:
        seeded.server_id ??
        initialServerIdRef.current ??
        serversRef.current[0]?.id ??
        '',
      /* 普通用户只有「自己名下」这一小组地址，直接选中第一个省一次点击；
         管理员面对的是全平台清单（见 /api/frp/policy 的 targets），预选第一个
         等于替他把公网端口指向一台随机的机器 —— 留空让他自己选。
         登记流程可以带自己的预填值（例如代理的公网端口），优先用它。 */
      local_ip:
        seeded.local_ip ??
        (nextMode === 'takeover' && current?.restricted
          ? candidates[0]?.ip ?? firstGranted ?? ''
          : ''),
      local_port:
        nextMode === 'record'
          ? seeded.local_port && seeded.local_port > 0
            ? seeded.local_port
            : 0
          : seeded.local_port && seeded.local_port > 0
            ? seeded.local_port
            : EMPTY_RULE.local_port ?? 8080,
      remote_port:
        nextMode === 'record'
          ? seeded.remote_port && seeded.remote_port > 0
            ? seeded.remote_port
            : 0
          : nextType === 'http' || nextType === 'https'
            ? 0
            : seeded.remote_port && seeded.remote_port > 0
              ? seeded.remote_port
              : current?.default_remote_port ??
                EMPTY_RULE.remote_port ??
                40000,
      custom_domains: seededCustom.join(', '),
      subdomain: seeded.subdomain ?? '',
      domain_mode: seededDomainMode,
    });
    setOwner(initialOwnerRef.current ?? '');
    setManual(false);
    setErrors({});
    setBusy(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  function patch<K extends keyof RuleForm>(key: K, value: RuleForm[K]) {
    setForm((prev) => ({ ...prev, [key]: value }));
    /* 字段一改就把它的旧报错撤掉：报错挂着不走，用户会以为「改了也没用」 */
    const field = key as string;
    setErrors((prev) => {
      if (!prev[field]) return prev;
      const next = { ...prev };
      delete next[field];
      return next;
    });
  }

  function changeMode(next: FrpRuleMode) {
    if (next === 'takeover' && takeoverBlocked) return;
    setMode(next);
    setErrors({});
    if (next === 'takeover') {
      /* 从仅登记切回接管：保留能接管的类型（TCP / HTTP / HTTPS），
         把缺失的默认值补齐，接管模式必须填满 */
      setForm((prev) => {
        const currentType = prev.type.trim().toLowerCase();
        const type = DOMAIN_TAKEOVER_TYPES.includes(currentType)
          ? currentType
          : 'tcp';
        return {
          ...prev,
          type,
          local_port:
            prev.local_port > 0 ? prev.local_port : EMPTY_RULE.local_port ?? 8080,
          remote_port:
            type === 'http' || type === 'https'
              ? 0
              : prev.remote_port > 0
                ? prev.remote_port
                : portPolicy?.default_remote_port ??
                  EMPTY_RULE.remote_port ??
                  40000,
        };
      });
      if (restricted && form.local_ip) {
        const known =
          targets.some((item) => item.ip === form.local_ip) ||
          grantedIps.includes(form.local_ip) ||
          (allowManual && manualCidrs.some((cidr) => cidrContains(cidr, form.local_ip)));
        setManual(!known);
      }
    }
  }

  function changeProxyType(nextType: string) {
    setErrors((prev) => {
      if (!prev.type) return prev;
      const next = { ...prev };
      delete next.type;
      return next;
    });
    setForm((prev) => {
      if (nextType === 'tcp') {
        return {
          ...prev,
          type: nextType,
          remote_port:
            prev.remote_port > 0
              ? prev.remote_port
              : portPolicy?.default_remote_port ??
                EMPTY_RULE.remote_port ??
                40000,
        };
      }
      return {
        ...prev,
        type: nextType,
        remote_port: 0,
      };
    });
  }

  function validate(): boolean {
    const next: Record<string, string> = {};
    if (!serverId) next.server_id = t('frp.serverRequired');
    const name = form.name.trim();
    if (!name) next.name = t('frp.ruleNameRequired');
    else if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(name))
      next.name = t('frp.ruleNameInvalid');

    const ownerText = owner.trim();
    if (allowOwner && ownerText.length > 64) {
      next.owner = t('frp.ownerTooLong');
    }

    if (mode === 'record') {
      const typeText = form.type.trim().toLowerCase();
      if (!typeText || !PROXY_TYPE_RE.test(typeText)) {
        next.type = t('frp.recordProxyTypeInvalid');
      }
      const source = form.source_proxy.trim();
      if (source && !SOURCE_PROXY_RE.test(source)) {
        next.source_proxy = t('frp.recordProxyNameInvalid');
      }
      const localIp = form.local_ip.trim();
      if (localIp && !isIpLiteral(localIp)) {
        next.local_ip = t('frp.localIpInvalid');
      }
      if (form.local_port !== 0 && !(form.local_port >= 1 && form.local_port <= 65535)) {
        next.local_port = t('frp.recordPortInvalid');
      }
      if (form.remote_port !== 0 && !(form.remote_port >= 1 && form.remote_port <= 65535)) {
        next.remote_port = t('frp.recordPortInvalid');
      }
      if (typeText === 'http' || typeText === 'https') {
        const domains = parseDomainList(form.custom_domains);
        if (domains.some((domain) => !isValidDomain(domain))) {
          next.custom_domains = t('frp.customDomainsInvalid');
        }
        const sub = form.subdomain.trim();
        if (sub && !isValidSubdomain(sub)) {
          next.subdomain = t('frp.subdomainInvalid');
        }
      }
      setErrors(next);
      if (Object.keys(next).length > 0) {
        window.setTimeout(() => {
          formRef.current
            ?.querySelector<HTMLElement>('[aria-invalid="true"]')
            ?.focus();
        }, 0);
      }
      return Object.keys(next).length === 0;
    }

    const localIp = form.local_ip.trim();
    if (!localIp) {
      next.local_ip = t('frp.localIpRequired');
    } else if (!isIpLiteral(localIp)) {
      next.local_ip = t('frp.localIpInvalid');
    } else if (restricted) {
      /* 后端才是权威（归属 / 白名单要查 PVE），这里先按同一份候选拦一遍：
         下拉本来选不出别人的地址，只有「手动输入」那条路需要这一层。 */
      const own =
        targets.some((item) => item.ip === localIp) ||
        grantedIps.includes(localIp);
      const allowed =
        manual && manualCidrs.some((cidr) => cidrContains(cidr, localIp));
      if (!own && !allowed) next.local_ip = t('frp.localIpNotAllowed');
    }

    if (!(form.local_port > 0 && form.local_port <= 65535))
      next.local_port = t('frp.portRange');

    if (proxyType === 'http' || proxyType === 'https') {
      if (!lockedCustomDomains) {
        const useCustom = !restricted && form.domain_mode === 'custom';
        if (useCustom) {
          const domains = parseDomainList(form.custom_domains);
          if (domains.length === 0) {
            next.custom_domains = t('frp.customDomainsRequired');
          } else if (domains.length > 20) {
            next.custom_domains = t('frp.customDomainsTooMany');
          } else if (domains.some((domain) => !isValidDomain(domain))) {
            next.custom_domains = t('frp.customDomainsInvalid');
          }
        } else {
          const sub = form.subdomain.trim();
          if (!sub) {
            next.subdomain = t('frp.subdomainRequired');
          } else if (!isValidSubdomain(sub)) {
            next.subdomain = t('frp.subdomainInvalid');
          } else if (!subdomainHost) {
            next.subdomain = t('frp.serverNoSubdomainHost');
          }
        }
      }
    } else {
      const min = portPolicy?.remote_port_min ?? 40000;
      const max = portPolicy?.remote_port_max ?? 50000;
      if (!(form.remote_port >= min && form.remote_port <= max)) {
        next.remote_port = t('frp.policyPortRange', { min, max });
      } else if (portPolicy?.forbidden_ports.includes(form.remote_port)) {
        next.remote_port = t('frp.policyForbiddenPort', {
          port: form.remote_port,
        });
      } else if (usedRemotePorts.includes(form.remote_port)) {
        next.remote_port = t('frp.policyPortInUse', { port: form.remote_port });
      }
    }

    setErrors(next);
    /* 报错在弹窗里可能落在折叠区之外、也可能在下方：把焦点送到第一个
       标红的字段，键盘和读屏用户不用自己一路 Tab 去找 */
    if (Object.keys(next).length > 0) {
      window.setTimeout(() => {
        formRef.current
          ?.querySelector<HTMLElement>('[aria-invalid="true"]')
          ?.focus();
      }, 0);
    }
    return Object.keys(next).length === 0;
  }

  async function submit() {
    /* 回车可能连按：请求在飞的时候再提交一次，会多建一条同名规则 */
    if (busy) return;
    if (!validate()) return;
    setBusy(true);
    try {
      const ownerName = allowOwner ? owner.trim() : '';
      const base = {
        mode,
        name: form.name.trim(),
        server_id: form.server_id,
        ...(ownerName ? { username: ownerName } : {}),
      };
      let payload: FrpRuleInput & { username?: string };
      if (mode === 'record') {
        const localIp = form.local_ip.trim();
        const source = form.source_proxy.trim();
        const isDomainType =
          proxyType === 'http' || proxyType === 'https';
        const customDomains = isDomainType
          ? parseDomainList(form.custom_domains)
              .map((domain) => normaliseDomain(domain) || domain)
          : [];
        const subdomain = isDomainType
          ? normaliseSubdomain(form.subdomain) || null
          : null;
        payload = {
          ...base,
          type: proxyType,
          source_proxy: source,
          local_ip: localIp,
          local_port: form.local_port > 0 ? form.local_port : null,
          remote_port: form.remote_port > 0 ? form.remote_port : null,
          custom_domains: customDomains,
          subdomain,
        };
      } else if (proxyType === 'http' || proxyType === 'https') {
        let customDomains: string[] = [];
        let subdomain: string | null = null;
        if (lockedCustomDomains) {
          customDomains = initialValues?.custom_domains ?? [];
        } else if (restricted || form.domain_mode !== 'custom') {
          subdomain = normaliseSubdomain(form.subdomain) || null;
        } else {
          customDomains = parseDomainList(form.custom_domains).map(
            (domain) => normaliseDomain(domain) || domain,
          );
        }
        payload = {
          ...base,
          type: proxyType,
          local_ip: form.local_ip.trim(),
          local_port: form.local_port,
          remote_port: null,
          custom_domains: customDomains,
          subdomain,
        };
      } else {
        payload = {
          ...base,
          type: 'tcp',
          local_ip: form.local_ip.trim(),
          local_port: form.local_port,
          remote_port: form.remote_port,
          custom_domains: [],
          subdomain: null,
        };
      }
      /* 接管模式一律补齐目标与端口 / 域名；仅登记模式按传来的值（可清空）保存 */

      await onSave(payload);
      toast.success(
        successTitle || t('frp.ruleCreated'),
        payload.mode === 'record'
          ? t('frp.modeRecordSuccessDetail')
          : successDetail || t('frp.ruleCreatedDetail'),
      );
      onClose();
    } catch (err) {
      toast.error(
        submitErrorTitle || t('frp.createFailed'),
        errorMessage(err),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={title || t('frp.dialogTitle')}
      description={description || t('frp.dialogDesc')}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            icon={<IconCheck size={14} />}
            loading={busy}
            /* 没有任何可指向的目标时，保存按钮直接不可用 —— 让用户先看到
               「去准备虚机 / 找管理员」这句，而不是点一下吃一个 403。 */
            disabled={noTarget || servers.length === 0}
            onClick={() => void submit()}
          >
            {submitLabel || t('common.save')}
          </Button>
        </>
      }
    >
      {/* .modal-body 本身不带子元素间距（见 components.css 的说明），
          这个弹窗叠了多个字段 + 提示条，统一在这里隔开 —— 否则上一个字段的
          说明文字会和下一个字段的标签粘在一起，整张表看着又挤又密。 */}
      <form
        ref={formRef}
        className="flex flex-col gap-16"
        /* 手动校验：沿用组件自己的错误文案，不让浏览器弹原生气泡 */
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        {notice}
        <Select
          label={t('frp.fieldServer')}
          required
          value={serverId}
          disabled={lockServer}
          options={servers.map((server) => ({
            value: server.id,
            label: `${server.name}（${server.server_addr}:${server.server_port}）`,
          }))}
          placeholder={t('frp.serverSelectPlaceholder')}
          error={errors.server_id}
          hint={lockServer ? t('frp.registerServerFixed') : t('frp.serverSelectHint')}
          onChange={(event) => patch('server_id', event.target.value)}
        />

        {/* 接管方式：两张可点的卡片（触屏 / 键盘都能操作），下方一条实时状态
            提示说明当前选择的后果，用户一眼能分清改不改 frpc 配置。 */}
        {allowRecordOnly ? (
          <div className="frp-mode-section">
            <div className="field-label">
              {t('frp.fieldMode')}
            </div>
            <div
              className="frp-mode-picker"
              role="radiogroup"
              aria-label={t('frp.fieldMode')}
            >
              <label
                className={`frp-mode-option${mode === 'takeover' ? ' is-active' : ''}${
                  takeoverBlocked ? ' is-disabled' : ''
                }`}
              >
                <input
                  type="radio"
                  name="frp-rule-mode"
                  value="takeover"
                  checked={mode === 'takeover'}
                  disabled={takeoverBlocked}
                  onChange={() => changeMode('takeover')}
                />
                <span className="frp-mode-radio" aria-hidden="true">
                  {mode === 'takeover' ? <IconCheck size={11} /> : null}
                </span>
                <span className="frp-mode-body">
                  <span className="frp-mode-title">
                    {t('frp.modeTakeover')}
                  </span>
                  <span className="frp-mode-hint">
                    {takeoverBlocked
                      ? blockedHint
                      : t('frp.modeTakeoverHint')}
                  </span>
                </span>
              </label>
              <label
                className={`frp-mode-option${mode === 'record' ? ' is-active' : ''}`}
              >
                <input
                  type="radio"
                  name="frp-rule-mode"
                  value="record"
                  checked={mode === 'record'}
                  onChange={() => changeMode('record')}
                />
                <span className="frp-mode-radio" aria-hidden="true">
                  {mode === 'record' ? <IconCheck size={11} /> : null}
                </span>
                <span className="frp-mode-body">
                  <span className="frp-mode-title">
                    {t('frp.modeRecord')}
                  </span>
                  <span className="frp-mode-hint">
                    {t('frp.modeRecordHint')}
                  </span>
                </span>
              </label>
            </div>
            <div
              className={`frp-mode-status is-${mode}`}
              role="status"
              aria-live="polite"
            >
              <span className="frp-mode-status-dot" aria-hidden="true" />
              <span>
                {takeoverBlocked && mode === 'record'
                  ? blockedHint
                  : mode === 'takeover'
                    ? t('frp.modeStatusTakeover')
                    : t('frp.modeStatusRecord')}
              </span>
            </div>
          </div>
        ) : null}

        <Input
          label={t('frp.fieldRuleName')}
          required
          value={form.name}
          error={errors.name}
          hint={t('frp.ruleNameHint')}
          onChange={(e) => patch('name', e.target.value)}
        />
        {allowOwner ? (
          <Input
            label={t('frp.fieldOwner')}
            value={owner}
            error={errors.owner}
            hint={t('frp.ownerHint')}
            placeholder={t('frp.ownerPlaceholder')}
            onChange={(e) => {
              setOwner(e.target.value);
              setErrors((prev) => {
                if (!prev.owner) return prev;
                const next = { ...prev };
                delete next.owner;
                return next;
              });
            }}
          />
        ) : null}

        {mode === 'takeover' ? (
          <Select
            label={t('frp.fieldProxyType')}
            required
            value={proxyType}
            options={[
              { value: 'tcp', label: 'TCP' },
              { value: 'http', label: 'HTTP' },
              { value: 'https', label: 'HTTPS' },
            ]}
            hint={t('frp.proxyTypeHint')}
            error={errors.type}
            onChange={(e) => changeProxyType(e.target.value)}
          />
        ) : null}

        {mode === 'record' ? (
          <>
            <div className="form-grid-2">
              <Input
                label={t('frp.recordProxyType')}
                required
                className="mono"
                value={form.type}
                error={errors.type}
                hint={t('frp.recordProxyTypeHint')}
                placeholder="tcp / http / https"
                onChange={(e) => {
                  patch('type', e.target.value);
                  setErrors((prev) => {
                    if (!prev.type) return prev;
                    const next = { ...prev };
                    delete next.type;
                    return next;
                  });
                }}
              />
              <Input
                label={t('frp.recordProxyName')}
                className="mono"
                value={form.source_proxy}
                error={errors.source_proxy}
                hint={t('frp.recordProxyNameHint')}
                placeholder={t('frp.recordProxyNamePlaceholder')}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => patch('source_proxy', e.target.value)}
              />
            </div>
            <div className="frp-mode-fields">
              <Input
                label={t('frp.recordLocalTargetOptional')}
                className="mono"
                placeholder={t('frp.localIpPlaceholder')}
                value={form.local_ip}
                error={errors.local_ip}
                hint={t('frp.recordLocalTargetHint')}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => patch('local_ip', e.target.value)}
              />
              <Input
                label={t('frp.fieldLocalPort')}
                type="number"
                inputMode="numeric"
                min={1}
                max={65535}
                value={form.local_port ? String(form.local_port) : ''}
                error={errors.local_port}
                onChange={(e) =>
                  patch('local_port', Number(e.target.value) || 0)
                }
              />
              <Input
                label={t('frp.recordPortOptional')}
                type="number"
                inputMode="numeric"
                min={1}
                max={65535}
                value={form.remote_port ? String(form.remote_port) : ''}
                error={errors.remote_port}
                hint={t('frp.recordPortHint')}
                onChange={(e) =>
                  patch('remote_port', Number(e.target.value) || 0)
                }
              />
            </div>
            {proxyType === 'http' || proxyType === 'https' ? (
              <div className="frp-mode-fields">
                <Input
                  label={t('frp.recordCustomDomainsOptional')}
                  className="mono"
                  placeholder="app.example.com"
                  value={form.custom_domains}
                  error={errors.custom_domains}
                  hint={t('frp.recordDomainsHint')}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={(e) => patch('custom_domains', e.target.value)}
                />
                <Input
                  label={t('frp.recordSubdomainOptional')}
                  className="mono"
                  placeholder="app"
                  value={form.subdomain}
                  error={errors.subdomain}
                  hint={t('frp.recordSubdomainHint')}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={(e) => patch('subdomain', e.target.value)}
                />
              </div>
            ) : null}
          </>
        ) : restricted ? (
          <>
            {/* 普通用户：目标只能从自己名下虚机 / 容器的地址里选。选项由后端按
                归属 + PVE 实况算出（/api/frp/policy 的 targets），不是前端自己
                拼的列表 —— 列表和判定永远一致。机器多了就在框里搜（主机名 / IP /
                VMID），规则见 utils/targetSearch.ts。 */}
            <TargetSelect
              label={t('frp.fieldLocalIp')}
              required
              choices={choices}
              value={manual ? '' : form.local_ip}
              manual={manual}
              manualLabel={t('frp.targetManualOption')}
              onSelect={(choice) => {
                setManual(false);
                patch('local_ip', choice.ip);
              }}
              onManual={
                allowManual
                  ? (text) => {
                      setManual(true);
                      if (text || !manual) patch('local_ip', text);
                    }
                  : undefined
              }
              disabled={noTarget}
              placeholder={
                noTarget
                  ? t('frp.targetSelectEmpty')
                  : t('frp.targetSearchPlaceholder')
              }
              error={manual ? undefined : errors.local_ip}
              hint={
                noTarget
                  ? undefined
                  : allowManual
                    ? t('frp.targetSelectHintManual', {
                        cidrs: manualCidrs.join('、'),
                      })
                    : t('frp.targetSelectHint', { n: choices.length })
              }
            />
            {manual ? (
              <Input
                label={t('frp.fieldLocalIpManual')}
                className="mono"
                required
                autoFocus
                placeholder={t('frp.localIpPlaceholder')}
                value={form.local_ip}
                error={manual ? errors.local_ip : undefined}
                hint={t('frp.policyAllowCidrs', {
                  cidrs: manualCidrs.join('、'),
                })}
                onChange={(e) => patch('local_ip', e.target.value)}
              />
            ) : null}
            {noTarget ? (
              <Notice tone="warning" title={t('frp.policyNoTargetTitle')}>
                {t('frp.policyNoTargetBody')}
              </Notice>
            ) : null}
          </>
        ) : (
          <>
            {/* 管理员不受目标白名单限制，所以这个选择器只是「预设地址」的快捷入口 ——
                候选是 /api/frp/policy 的 targets（全部虚机 / 容器的地址，与普通用户
                那份同一套生成逻辑），列表末尾单独一行切到「自定义 IP」手动填写。
                默认不预选：这份清单是全平台的，预选第一个等于替他把公网端口指向
                一台随机的机器，让他自己选（或切到自定义）。 */}
            <TargetSelect
              label={t('frp.fieldLocalIp')}
              required
              choices={choices}
              value={manual ? '' : form.local_ip}
              manual={manual}
              manualLabel={t('frp.targetManualOptionAdmin')}
              onSelect={(choice) => {
                setManual(false);
                patch('local_ip', choice.ip);
              }}
              onManual={(text) => {
                setManual(true);
                if (text || !manual) patch('local_ip', text);
              }}
              loading={targetsLoading}
              placeholder={t('frp.targetSearchPlaceholder')}
              error={manual ? undefined : errors.local_ip}
              hint={
                manual
                  ? undefined
                  : targetsLoading
                    ? t('frp.targetSelectLoading')
                    : targetsError
                      ? t('frp.policyTargetLookupFailed', { error: targetsError })
                      : choices.length > 0
                        ? t('frp.targetSelectHintAdmin', { n: choices.length })
                        : t('frp.targetSelectAdminNoPreset')
              }
            />
            {manual ? (
              <Input
                label={t('frp.fieldLocalIpManualAdmin')}
                className="mono"
                required
                autoFocus
                placeholder={t('frp.localIpPlaceholder')}
                value={form.local_ip}
                error={manual ? errors.local_ip : undefined}
                hint={t('frp.localIpHint')}
                onChange={(e) => patch('local_ip', e.target.value)}
              />
            ) : null}
          </>
        )}

        {mode === 'takeover' ? (
          proxyType === 'tcp' ? (
            <div className="form-grid-2">
              <Input
                label={t('frp.fieldLocalPort')}
                type="number"
                inputMode="numeric"
                min={1}
                max={65535}
                value={String(form.local_port || '')}
                error={errors.local_port}
                onChange={(e) => patch('local_port', Number(e.target.value))}
              />
              <Input
                label={t('frp.fieldRemotePort')}
                type="number"
                inputMode="numeric"
                min={portPolicy?.remote_port_min ?? 40000}
                max={portPolicy?.remote_port_max ?? 50000}
                value={String(form.remote_port || '')}
                error={errors.remote_port}
                hint={t('frp.remotePortHint', {
                  min: portPolicy?.remote_port_min ?? 40000,
                  max: portPolicy?.remote_port_max ?? 50000,
                })}
                onChange={(e) => patch('remote_port', Number(e.target.value))}
              />
            </div>
          ) : (
            <>
              <Input
                label={t('frp.fieldLocalPort')}
                type="number"
                inputMode="numeric"
                min={1}
                max={65535}
                value={String(form.local_port || '')}
                error={errors.local_port}
                onChange={(e) => patch('local_port', Number(e.target.value))}
              />
              {lockedCustomDomains ? (
                <Input
                  label={t('frp.fieldCustomDomains')}
                  className="mono"
                  value={(initialValues?.custom_domains ?? []).join(', ')}
                  disabled
                  readOnly
                  hint={t('frp.customDomainsLockedHint')}
                />
              ) : restricted ? (
                <Input
                  label={t('frp.fieldSubdomain')}
                  required
                  className="mono"
                  value={form.subdomain}
                  suffix={
                    subdomainHost ? (
                      <span className="mono">.{subdomainHost}</span>
                    ) : undefined
                  }
                  placeholder={t('frp.subdomainPlaceholder')}
                  error={errors.subdomain}
                  hint={
                    subdomainHost
                      ? t('frp.subdomainHint')
                      : t('frp.serverNoSubdomainHostHint')
                  }
                  autoComplete="off"
                  spellCheck={false}
                  onChange={(e) => patch('subdomain', e.target.value)}
                />
              ) : (
                <>
                  <Select
                    label={t('frp.fieldDomainMode')}
                    value={form.domain_mode}
                    options={[
                      { value: 'subdomain', label: t('frp.domainModeSubdomain') },
                      { value: 'custom', label: t('frp.domainModeCustom') },
                    ]}
                    hint={t('frp.domainModeHint')}
                    onChange={(e) =>
                      patch('domain_mode', e.target.value as DomainMode)
                    }
                  />
                  {form.domain_mode === 'custom' ? (
                    <Input
                      label={t('frp.fieldCustomDomains')}
                      required
                      className="mono"
                      value={form.custom_domains}
                      placeholder="app.example.com, api.example.com"
                      error={errors.custom_domains}
                      hint={t('frp.customDomainsHint')}
                      autoComplete="off"
                      spellCheck={false}
                      onChange={(e) => patch('custom_domains', e.target.value)}
                    />
                  ) : (
                    <Input
                      label={t('frp.fieldSubdomain')}
                      required
                      className="mono"
                      value={form.subdomain}
                      suffix={
                        subdomainHost ? (
                          <span className="mono">.{subdomainHost}</span>
                        ) : undefined
                      }
                      placeholder={t('frp.subdomainPlaceholder')}
                      error={errors.subdomain}
                      hint={
                        subdomainHost
                          ? t('frp.subdomainHint')
                          : t('frp.serverNoSubdomainHostHint')
                      }
                      autoComplete="off"
                      spellCheck={false}
                      onChange={(e) => patch('subdomain', e.target.value)}
                    />
                  )}
                </>
              )}
              {proxyType === 'https' ? (
                <Notice tone="info">{t('frp.httpsSniHint')}</Notice>
              ) : proxyType === 'http' ? (
                <Notice tone="info">{t('frp.httpBrowserHint')}</Notice>
              ) : null}
            </>
          )
        ) : null}
        {/* 隐含提交按钮：没有它，输入框里按回车不一定会触发表单提交。
            sr-only 不占视觉位置，tabIndex=-1 避免多一个看不见的 Tab 停留点 */}
        <button
          type="submit"
          className="sr-only"
          tabIndex={-1}
          aria-hidden="true"
        />
      </form>
    </Modal>
  );
}
