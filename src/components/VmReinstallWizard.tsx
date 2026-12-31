/* ==========================================================================
   pvecenter — 重装系统（用 Cloud-Init 模板重建系统盘）

   为什么不是「删了重建」：重装要保住机器身份 —— VMID、网卡与 MAC、CPU 内存、
   磁盘拓扑都不动，只把系统盘的内容换掉。后端做到的正是这件事：先把模板的系统盘
   复制成一块新盘（此时旧盘原封不动），再一次性把新盘接到原系统盘位上。
   所以这里要用户填的，实际上是「新系统起来之后该是什么样」：主机名、账号、网络。

   两个必须说清的取舍：
   * 整个流水线在一个请求里跑完（复制大磁盘可能几分钟），所以 UI 只能显示
     「进行中」而不能给百分比 —— PVE 的 import-from 任务是黑盒；
   * 删旧盘是既定行为（省一半空间），没有「保留旧盘」的开关 —— 想回滚就再做一次
     重装；留一块旧盘在机器上，只会悄悄吃掉空间；
   * 网络默认**沿用原系统在用的地址**（见下面 netQuery），不默认 DHCP：重装最气人的
    结果不是装失败，而是装完机器换了个 IP，用户按记忆里的地址连不上；
   * 模板默认**选中与当前系统同名的那张**，目标存储也默认落在它所在的存储上
     （同存储才能链接克隆，秒级完成）。换系统是显式动作：模板选择器默认收起，
     用户点「更换系统」才看到其他模板 —— 默认路径上不给他误选的机会。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNodeBridges } from '../hooks/useNodeBridges';
import {
  ipPoolsApi,
  storagesApi,
  vmMetaApi,
  vmMetaEntryOf,
  vmReinstallApi,
} from '../api/endpoints';
import { fitsPools } from '../utils/ippool';
import { errorMessage } from '../api/client';
import { isValidGuestName, suggestGuestName } from '../utils/guestName';
import { useToast } from '../hooks/useToast';
import { useT } from '../i18n';
import { Button } from './ui/Button';
import { Modal } from './ui/Modal';
import { ConfirmDialog } from './ui/ConfirmDialog';
import { Field, Input, SegmentedControl, Select, Switch, Textarea } from './ui/Input';
import { Notice } from './ui/EmptyState';
import { IconAlert } from './Icons';
import { ReinstallTemplatePicker } from './ReinstallTemplatePicker';
import { formatBytes } from '../utils/format';
import {
  familyByKey,
  findOriginalTemplate,
  osFamilyOf,
  recommendTemplate,
  samePlatform,
  templateFamily,
} from '../utils/osFamily';
/**
 * 重装弹窗真正读取的那几项。
 *
 * 不复用 ``VmSummary``：这个菜单有两个入口（虚拟机列表行的「更多操作」、详情页
 * 标题栏的「更多操作」），两边交上来的对象来源不同 —— 列表是列表接口的行，详情页
 * 是详情接口现拼的一份。用宽类型时，「详情页少交 source_template / maxdisk /
 * connection_id」能悄悄通过类型检查，表现就是同一个弹窗在两个入口里「当前系统」、
 * 「系统盘容量」、「网桥候选」都不是一回事。字段在这里列全，少一个编译期就报。
 */
export interface VmReinstallTarget {
  node: string;
  vmid: number;
  name: string;
  /** 机器当前电源状态：不是 stopped 时正文给出「先关机」的提示并禁用开始按钮 */
  status: string;
  /**
   * 这条虚拟机属于哪套 PVE 连接。多连接部署里节点名与 VMID 都可能重名：
   * 少了它，网桥、地址池、面板侧手动 IP 都会查到别的主机上。
   */
  connection_id: string | undefined;
  /** 系统盘容量：「重装不会缩小系统盘」那句提示要用 */
  maxdisk: number | undefined;
  /** 来源模板：决定「当前系统」卡片、默认模板与同平台过滤；没有来源就是 null */
  source_template: { node: string; vmid: number; name: string } | null | undefined;
}

/**
 * 从列表行 / 详情对象里挑出与重装有关的那几项 —— 两个入口都走这一份映射，
 * 不允许各自手拼一个对象（那样两边的字段迟早会漂）。
 */
export function reinstallTargetOf(
  vm:
    | {
        node: string;
        vmid: number;
        name: string;
        status: string;
        connection_id?: string;
        maxdisk?: number;
        source_template?: { node: string; vmid: number; name: string } | null;
      }
    | null
    | undefined,
): VmReinstallTarget | null {
  if (!vm) return null;
  return {
    node: vm.node,
    vmid: vm.vmid,
    name: vm.name,
    status: vm.status,
    connection_id: vm.connection_id,
    maxdisk: vm.maxdisk,
    source_template: vm.source_template ?? null,
  };
}

export interface VmReinstallWizardProps {
  open: boolean;
  vm: VmReinstallTarget | null;
  onClose: () => void;
  onDone: () => void;
}

/** 接口给的字段可能缺键（老后端 / 各字段可选），赋进表单后就是 ``undefined``。
    提交前统一兜成字符串再 trim —— 不能让一个缺字段把整次提交打崩，前端只会在
    界面上显示一句看不懂的 ``Cannot read properties of undefined``。 */
function cleanText(value: string | null | undefined): string {
  return (value ?? '').trim();
}

export function VmReinstallWizard({ open, vm, onClose, onDone }: VmReinstallWizardProps) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();

  const [templateId, setTemplateId] = useState('');
  const [storage, setStorage] = useState('');
  const [hostname, setHostname] = useState('');
  const [ciUser, setCiUser] = useState('root');
  const [ciPassword, setCiPassword] = useState('');
  const [sshKeys, setSshKeys] = useState('');
  /* 只显示与原系统同平台的模板（Windows ↔ Linux 是硬边界）。原系统认不出、
     或一张同平台模板都没有时，这个开关不出现，直接列全部。 */
  const [compatibleOnly, setCompatibleOnly] = useState(true);
  const [ipMode, setIpMode] = useState<'dhcp' | 'static'>('dhcp');
  /* 静态地址时可选「网段」（IP 地址池）：选中后从该池取一个空闲地址填进 IP/网关。
     与新建 / 快速部署 / 导入共用同一套池筛选，不新增接口。 */
  const [poolId, setPoolId] = useState('');
  const [ip, setIp] = useState('');
  const [gateway, setGateway] = useState('');
  const [dns, setDns] = useState('');
  /* 网卡接到哪个网桥：空串 = 沿用原机器所在的那个。
     静态与 DHCP 是**同一块网卡**的两种地址来源，所以这一项不随 ipMode 出现/消失。 */
  const [bridge, setBridge] = useState('');
  const [startAfter, setStartAfter] = useState(true);
  /* 数据盘默认一起删：重装的语义是「这台机器回到干净状态」。要留数据的用户
     取消勾选即可 —— 所以默认开着，而不是默认关着让人自己去发现。 */
  const [wipeDisks, setWipeDisks] = useState(true);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  /* 网络字段是否已被「沿用原系统」自动填过 / 被用户自己动过。两者任一成立就不再
     自动覆盖：预填是异步到的，用户可能已经在自己填了。 */
  const networkAuto = useRef(false);
  const networkTouched = useRef(false);
  /* 用户是不是自己挑过模板。挑过就不再按「与原系统匹配」覆盖他的选择 */
  const templateTouched = useRef(false);
  /* 用户是不是自己挑过目标存储。挑过就不再跟着模板的存储自动改 */
  const storageTouched = useRef(false);

  const node = vm?.node ?? '';
  const stopped = (vm?.status ?? '') === 'stopped';

  const templatesQuery = useQuery({
    queryKey: ['reinstall-templates', node],
    queryFn: () => vmReinstallApi.templates(node),
    enabled: open && Boolean(node),
    staleTime: 30_000,
    retry: false,
  });
  const storagesQuery = useQuery({
    queryKey: ['storages', 'list', node],
    queryFn: () => storagesApi.list(node),
    enabled: open && Boolean(node),
    staleTime: 60_000,
    retry: false,
  });
  const metaQuery = useQuery({
    queryKey: ['vm-meta'],
    queryFn: vmMetaApi.list,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });
  /* 原系统在用的网络配置（后端从 PVE 的 ipconfigN 读回来）—— 重装的默认值来源 */
  const netQuery = useQuery({
    queryKey: ['reinstall-network', vm?.connection_id, node, vm?.vmid],
    queryFn: () => vmReinstallApi.network(vm?.node ?? '', vm?.vmid ?? 0),
    enabled: open && Boolean(node) && Boolean(vm),
    staleTime: 10_000,
    retry: false,
  });

  /* 可选网桥：与新建 / 快速部署 / 容器用同一套筛选（含 OVS 桥） */
  const bridges = useNodeBridges(node, vm?.connection_id, open && Boolean(node));

  /* 静态地址时可选的网段（IP 地址池）：只列「网桥 + 节点 + PVE 连接」都对得上的，
     与新建 / 快速部署 / 导入共用同一套判定（utils/ippool），没有新增接口。 */
  const poolsQuery = useQuery({
    queryKey: ['ip-pools'],
    queryFn: ipPoolsApi.get,
    enabled: open && ipMode === 'static',
    staleTime: 30_000,
  });
  const usablePools = useMemo(() => {
    /* 网桥可能是空的（沿用原网桥）：这时用原机器所在的那个桥来过筛，
       否则会把属于另一张网的池也列出来，选中后地址根本不通。 */
    const targetBridge = bridge || netQuery.data?.bridge || '';
    return fitsPools(poolsQuery.data?.pools ?? [], {
      bridge: targetBridge,
      node,
      connection: vm?.connection_id ?? '',
    });
  }, [poolsQuery.data, bridge, netQuery.data?.bridge, node, vm?.connection_id]);

  /* 换了网桥 / 节点后，之前选中的池可能不再适用：清掉选择，别让下拉停在一个
     已经不存在的选项上（IP 保留，用户可以继续手改）。 */
  useEffect(() => {
    if (!poolId || !poolsQuery.isSuccess) return;
    if (usablePools.some((item) => item.id === poolId)) return;
    setPoolId('');
  }, [poolId, poolsQuery.isSuccess, usablePools]);

  const templates = useMemo(
    () => templatesQuery.data?.templates ?? [],
    [templatesQuery.data],
  );
  const targets = useMemo(
    () =>
      (storagesQuery.data ?? []).filter((item) =>
        String(item.content ?? '')
          .split(',')
          .some((c) => c === 'images' || c === 'rootdir'),
      ),
    [storagesQuery.data],
  );

  /* 当前选中的模板；它的系统盘存储决定「新盘放哪」与是否链接克隆 */
  const selected = templates.find((item) => String(item.vmid) === templateId);
  const templateStorage = selected?.disk ? String(selected.disk).split(':')[0] : '';

  /* 原机器是什么系统，按可信度从高到低：
     1. 面板侧人工标注（``vm_meta.os``）—— 运维确认过，最可信；
     2. 来源模板名（重装 / 克隆时记下来的）；
     3. 机器名；
     4. PVE 的 ostype —— 对 Linux 一律 l26，导入 / 手工建的机器还可能停在 win*。 */
  const originalFamily = useMemo(() => {
    const recorded = vm
      ? familyByKey(
          vmMetaEntryOf(
            metaQuery.data?.items,
            vm.connection_id,
            vm.node,
            vm.vmid,
          )?.os,
        )
      : null;
    return (
      recorded ??
      osFamilyOf([vm?.source_template?.name, vm?.name], netQuery.data?.ostype)
    );
  }, [
    metaQuery.data,
    vm,
    vm?.source_template?.name,
    vm?.name,
    netQuery.data?.ostype,
  ]);

  /* 同平台模板：Windows 与 Linux 不能互相重装；发行版之间都属于 Linux，可以换 */
  const compatibleTemplates = useMemo(() => {
    if (originalFamily.key === 'other') return templates;
    const same = templates.filter((item) =>
      samePlatform(originalFamily, templateFamily(item)),
    );
    /* 一张同平台的都没有（原系统是 Windows、节点上全是 Linux 模板）：再过滤就是
       空下拉，放开全部并由下面的提示说明现状，别让人对着选不出东西的框发呆 */
    return same.length ? same : templates;
  }, [templates, originalFamily]);

  /* 有异平台的模板才需要开关；否则开了也没东西可过滤 */
  const filterable =
    originalFamily.key !== 'other' && compatibleTemplates.length < templates.length;
  const noPlatformMatch =
    originalFamily.key !== 'other' &&
    templates.length > 0 &&
    !templates.some((item) => samePlatform(originalFamily, templateFamily(item)));

  const visibleTemplates = compatibleOnly ? compatibleTemplates : templates;
  /* 「当前系统模板」的证据，从强到弱：
     1. 来源模板的 node+vmid —— 模板改名也认得出来；
     2. 与来源模板 / 机器名同名（忽略大小写与分隔符）—— 模板重建过（vmid 变了）时用；
     3. 都没有就退到同系列推荐，但那时界面上不会写「当前系统」。 */
  const originalTemplate = useMemo(() => {
    const ref = vm?.source_template;
    if (ref) {
      const byId = templates.find(
        (item) => item.vmid === ref.vmid && item.node === ref.node,
      );
      if (byId) return byId;
    }
    return findOriginalTemplate(templates, [ref?.name, vm?.name]);
  }, [templates, vm?.source_template, vm?.name]);
  const recommendedTemplate = useMemo(
    () =>
      recommendTemplate(
        visibleTemplates,
        [vm?.source_template?.name, vm?.name],
        netQuery.data?.ostype,
        originalFamily,
      ),
    [
      visibleTemplates,
      vm?.source_template?.name,
      vm?.name,
      netQuery.data?.ostype,
      originalFamily,
    ],
  );
  /* 面板侧记录的手动 IP：**只在 PVE 里读不到网络配置时**才拿它兜底 ——
     它是人手填的，可能带掩码也可能不带，不如 ipconfigN 可靠。 */
  const metaIp = vm
    ? vmMetaEntryOf(
        metaQuery.data?.items,
        vm.connection_id,
        vm.node,
        vm.vmid,
      )?.ip ?? ''
    : '';

  /* 打开时重置成「一次干净的重装」 */
  useEffect(() => {
    if (!open || !vm) return;
    setHostname(vm.name || '');
    setCiPassword('');
    setSshKeys('');
    setIpMode('dhcp');
    setPoolId('');
    setIp('');
    setGateway('');
    setDns('');
    setBridge('');
    setStorage('');
    setStartAfter(true);
    setWipeDisks(true);
    setBusy(false);
    setConfirmOpen(false);
    setCompatibleOnly(true);
    networkAuto.current = false;
    networkTouched.current = false;
    templateTouched.current = false;
    storageTouched.current = false;
  }, [open, vm?.node, vm?.vmid]);

  /* 默认选中「与当前系统同名的那张模板」，其余配置跟着它预置。
     这样打开弹窗就是「原样重装一次」，用户什么都不用改就能直接开始；要看别的
     系统必须自己点「更换系统」（见 ReinstallTemplatePicker 的收起态）。
     切换兼容开关后，用户选的模板若已不在可见列表里，回到默认项。 */
  useEffect(() => {
    if (!open) return;
    if (!visibleTemplates.length) return;
    const keeps = visibleTemplates.some((item) => String(item.vmid) === templateId);
    if (templateTouched.current && keeps) return;
    const preferred =
      originalTemplate &&
      visibleTemplates.some((item) => item.vmid === originalTemplate.vmid)
        ? originalTemplate
        : recommendedTemplate ?? visibleTemplates[0];
    if (preferred) setTemplateId(String(preferred.vmid));
  }, [open, visibleTemplates, recommendedTemplate, originalTemplate, templateId]);

  /* 新盘默认落在模板自己所在的存储：同存储才能链接克隆（秒级完成），换存储就是
     整盘复制（几分钟）。用户自己动过存储就不再自动改 —— 预置的是「省事的默认」，
     不是替他做决定。 */
  useEffect(() => {
    if (!open || storageTouched.current) return;
    const preferred =
      templateStorage && targets.some((item) => item.storage === templateStorage)
        ? templateStorage
        : targets[0]?.storage ?? '';
    if (preferred) setStorage(preferred);
  }, [open, templateStorage, targets]);

  /* 默认「沿用原系统在用的地址」。
     重装最气人的结果不是装失败，而是装完机器换了个 IP —— 用户按记忆里的地址连不上，
     进控制台一看是 DHCP 新拿的。地址写在 PVE 的 ipconfigN 里，机器关着也读得到，
     所以这台机器关机（重装的必要条件）丝毫不影响把它填回来。 */
  useEffect(() => {
    if (!open || networkAuto.current || networkTouched.current) return;
    if (!netQuery.isSuccess) return;
    /* 拿面板记录兜底之前，要确认「确实没记录」而不是「还没查到」，否则会把用户
       已有的手动 IP 当成没有，直接落到 DHCP。 */
    if (!metaQuery.isSuccess && !metaQuery.isError) return;
    const net = netQuery.data;
    if (!net) return;
    networkAuto.current = true;
    /* 网桥跟着原机器走：不填就是「沿用原来的桥」，与下面选静态还是 DHCP 无关 */
    if (net.bridge) setBridge(net.bridge);
    if (net.mode === 'static' && net.ip) {
      setIpMode('static');
      setIp(net.ip);
      /* 老后端 / 缺 nameserver 时响应里可能没有 dns 键：先兜成空串，
         否则 state 变成 undefined，提交时的 trim 直接抛 TypeError。 */
      setGateway(net.gateway ?? '');
      setDns(net.dns ?? '');
      return;
    }
    /* 原系统就是 DHCP 的，维持 DHCP；没配过 cloud-init 网络的，退回面板记录 */
    if (net.mode !== 'dhcp' && metaIp) {
      setIpMode('static');
      setIp(metaIp);
    }
  }, [open, netQuery.isSuccess, netQuery.data, metaQuery.isSuccess, metaQuery.isError, metaIp]);

  /* 提示当前这次重装会用什么网络 —— 它随用户切换模式而变，不能只报「原配置是什么」 */
  const netHint = (() => {
    const net = netQuery.data;
    if (!netQuery.isSuccess || !net) return '';
    if (net.mode === 'static') {
      return ipMode === 'static'
        ? t('vmReinstall.netFromConfig', { ip: net.ip })
        : t('vmReinstall.netLeaveStatic', { ip: net.ip });
    }
    if (net.mode === 'dhcp') {
      return ipMode === 'dhcp'
        ? t('vmReinstall.netFromDhcp')
        : t('vmReinstall.netOverDhcp');
    }
    return metaIp ? t('vmReinstall.ipFromMeta', { ip: metaIp }) : '';
  })();

  /* 链接克隆靠 backing file 指向母盘，**必须同存储** —— 换存储就只能整盘复制。
     把这件事在选存储时就说明白，别等重装完才发现慢了几分钟。 */
  const linked = Boolean(templateStorage) && templateStorage === storage;

  const submit = async () => {
    if (!vm || !selected) return;
    const rawHostname = cleanText(hostname);
    /* hostname 会写成虚拟机的 name（PVE 按 DNS 名称校验），留空沿用原名 */
    if (rawHostname && !isValidGuestName(rawHostname)) {
      const suggestion = suggestGuestName(rawHostname, `vm-${vm.vmid}`);
      toast.warning(
        t('vmCreate.vNameInvalid', { name: rawHostname, suggestion }),
      );
      setHostname(suggestion);
      return;
    }
    setBusy(true);
    try {
      /* 提交即返回：接口只做「能不能开始」的校验，复制系统盘那几分钟在服务端跑。
         所以这里不再等结果 —— 弹窗直接关掉，成功或失败由 ReinstallWatcher 通知。 */
      await vmReinstallApi.run(vm.node, vm.vmid, {
        template_node: selected.node,
        template_vmid: selected.vmid,
        target_storage: storage,
        hostname: cleanText(hostname),
        ci_user: cleanText(ciUser),
        ci_password: ciPassword,
        ssh_keys: sshKeys,
        ip_mode: ipMode,
        ip: ipMode === 'static' ? cleanText(ip) : '',
        gateway: ipMode === 'static' ? cleanText(gateway) : '',
        dns: cleanText(dns),
        /* 空串 = 沿用原网桥；静态与 DHCP 都会带上它 */
        bridge: cleanText(bridge),
        start: startAfter,
        wipe_data_disks: wipeDisks,
      });
      setConfirmOpen(false);
      toast.success(t('vmReinstall.queued'), t('vmReinstall.queuedBody', { name: vm.name }));
      /* 作业已经排队：机器马上会被停掉、锁住、再重建系统盘。这三份读数都过时了，
         立刻作废一次 —— 只弹一句「已排队」而列表纹丝不动，用户会以为没提交上。
         之后的每一步由实时流（GuestLiveWatcher）与作业轮询（ReinstallWatcher）
         继续跟，不必在这里轮询。 */
      void queryClient.invalidateQueries({ queryKey: ['reinstall-jobs'] });
      void queryClient.invalidateQueries({ queryKey: ['vms'] });
      void queryClient.invalidateQueries({ queryKey: ['vm', vm.node, vm.vmid] });
      onDone();
      onClose();
    } catch (err) {
      setConfirmOpen(false);
      toast.error(t('vmReinstall.failed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  /* selected 也要算进来：模板列表刷新后原来的 vmid 可能已经不在里面，
     这时按钮不该亮着却点了没反应（submit 里会直接 return） */
  const blocked = !stopped || !templates.length || !selected || !storage;

  return (
    <>
      <Modal
        open={open}
        onClose={busy ? () => undefined : onClose}
        title={t('vmReinstall.title', { name: vm?.name ?? '' })}
        description={t('vmReinstall.subtitle')}
        /* 模板列表是「名字 / 版本 / 场景 / 系统盘 / 已用」五列对齐的密集行：
           md（640px）塞不下这五列，要么把场景挤成省略号，要么把容量折行 ——
           而这两列正是用来比较的。 */
        size="lg"
        closeOnOverlay={!busy}
        hideClose={busy}
        footer={
          <>
            <Button variant="secondary" onClick={onClose} disabled={busy}>
              {t('common.close')}
            </Button>
            <Button
              variant="danger"
              icon={<IconAlert size={15} />}
              onClick={() => setConfirmOpen(true)}
              loading={busy}
              disabled={blocked || busy}
            >
              {busy ? t('vmReinstall.running') : t('vmReinstall.start')}
            </Button>
          </>
        }
      >
        <div className="dyn-list">
          {!stopped ? (
            <Notice tone="warning" title={t('vmReinstall.needStoppedTitle')}>
              {t('vmReinstall.needStoppedBody')}
            </Notice>
          ) : null}

          {/* 这是一次不可逆的数据删除，不是「改个配置」：把话摆在最显眼的位置，
              而不是只藏在确认框的小字里 —— 用户往往在填参数时就已经决定了要不要做。 */}
          <Notice tone="danger" title={t('vmReinstall.irreversibleTitle')}>
            {t('vmReinstall.irreversibleBody')}
          </Notice>

          {templatesQuery.isError ? (
            <Notice tone="danger" title={t('vmReinstall.loadFailed')}>
              {errorMessage(templatesQuery.error)}
            </Notice>
          ) : !templates.length && !templatesQuery.isLoading ? (
            <Notice tone="warning" title={t('vmReinstall.noTemplate')}>
              {t('vmReinstall.noTemplateBody')}
            </Notice>
          ) : null}

          {/* 来源模板：分类 + 密集行（见 ReinstallTemplatePicker）。
              「原系统 / 已隐藏 N 个 / 只显示兼容模板」这些判断依据全在组件内部 ——
              它们只在选模板时才有意义，散落在向导正文里会被当成页面说明。 */}
          <ReinstallTemplatePicker
            templates={templates}
            compatible={compatibleTemplates}
            originalFamily={originalFamily}
            value={templateId}
            onChange={(vmid) => {
              templateTouched.current = true;
              setTemplateId(vmid);
            }}
            recommendedVmid={recommendedTemplate?.vmid}
            /* 有同名模板时，选择器默认收起成一张「当前系统」卡片：
               其余系统要用户自己点「更换系统」才展开，默认流程只有一步 */
            currentVmid={originalTemplate?.vmid}
            filterable={filterable}
            compatibleOnly={compatibleOnly}
            onCompatibleOnlyChange={setCompatibleOnly}
            noPlatformMatch={noPlatformMatch}
            disabled={busy}
          />

          {/* 同名模板被删掉或改名了：默认仍给了同系列推荐，但不能假装是「当前系统」 */}
          {!originalTemplate && templates.length && vm?.source_template?.name ? (
            <div className="fs-xs text-muted">{t('vmReinstall.originalMissing')}</div>
          ) : null}

          <div className="field-row">
            <Field
              label={t('vmReinstall.targetStorage')}
              hint={
                templateStorage
                  ? linked
                    ? t('vmReinstall.storageLinkedHint')
                    : t('vmReinstall.storageCopyHint', { storage: templateStorage })
                  : t('vmReinstall.targetStorageHint')
              }
            >
              <Select
                value={storage}
                onChange={(e) => {
                  storageTouched.current = true;
                  setStorage(e.target.value);
                }}
                options={targets.map((item) => ({
                  label: `${item.storage}（${item.type}）`,
                  value: item.storage,
                }))}
              />
            </Field>
            <Field label={t('vmReinstall.hostname')} hint={t('vmReinstall.hostnameHint')}>
              <Input
                value={hostname}
                onChange={(e) => setHostname(e.target.value)}
                mono
                error={
                  cleanText(hostname) && !isValidGuestName(cleanText(hostname))
                    ? t('vmCreate.vNameInvalid', {
                        name: cleanText(hostname),
                        suggestion: suggestGuestName(
                          cleanText(hostname),
                          `vm-${vm?.vmid ?? 100}`,
                        ),
                      })
                    : undefined
                }
              />
            </Field>
          </div>

          <div className="section-label">{t('vmReinstall.account')}</div>
          <div className="field-row">
            <Field label={t('vmReinstall.ciUser')}>
              <Input value={ciUser} onChange={(e) => setCiUser(e.target.value)} mono />
            </Field>
            <Field label={t('vmReinstall.ciPassword')}>
              <Input
                type="password"
                value={ciPassword}
                onChange={(e) => setCiPassword(e.target.value)}
                autoComplete="new-password"
              />
            </Field>
          </div>
          <Field label={t('vmReinstall.sshKeys')} hint={t('vmReinstall.sshKeysHint')}>
            <Textarea
              rows={3}
              value={sshKeys}
              onChange={(e) => setSshKeys(e.target.value)}
              placeholder="ssh-ed25519 AAAA… user@host"
              mono
            />
          </Field>

          <div className="section-label">{t('vmReinstall.network')}</div>
          {/* 网桥与地址模式并列，不随 ipMode 显隐：DHCP 也要能指定请求从哪个桥出去 */}
          <Select
            label={t('vmReinstall.bridge')}
            value={bridge}
            onChange={(e) => {
              networkTouched.current = true;
              setBridge(e.target.value);
            }}
            options={[
              { label: t('vmReinstall.bridgeKeep'), value: '' },
              ...(bridges.options.length
                ? bridges.options
                : [{ label: 'vmbr0', value: 'vmbr0' }]),
            ]}
            hint={
              bridges.isError
                ? t('vmReinstall.bridgeLoadFailed')
                : t('vmReinstall.bridgeHint')
            }
          />
          <SegmentedControl<'dhcp' | 'static'>
            value={ipMode}
            onChange={(value) => {
              networkTouched.current = true;
              setIpMode(value);
              /* 切回静态时把地址补上：原配置优先（连掩码一起，拿来就能用），
                 其次才是面板记录。用户自己填过就不动他的。 */
              if (value !== 'static' || ip) return;
              const net = netQuery.data;
              if (net?.mode === 'static' && net.ip) {
                setIp(net.ip);
                if (!gateway) setGateway(net.gateway ?? '');
                if (!dns) setDns(net.dns ?? '');
              } else if (metaIp) {
                setIp(metaIp);
              }
            }}
            options={[
              { label: t('vmReinstall.ipModeDhcp'), value: 'dhcp' },
              { label: t('vmReinstall.ipModeStatic'), value: 'static' },
            ]}
          />
          {ipMode === 'static' ? (
            <>
              <Select
                label={t('vmCreate.nicPool')}
                hint={t('vmCreate.poolHint')}
                value={poolId}
                onChange={(e) => {
                  networkTouched.current = true;
                  const id = e.target.value;
                  setPoolId(id);
                  const pool = usablePools.find((item) => item.id === id);
                  if (!pool) return;
                  /* 选中网段 = 换一个网段：从池里取一个空闲地址填进去。
                     池的掩码藏在 subnet 的前缀里（free[] 是裸 IP），不补上
                     会被 PVE 当成 /32，机器拿不到网络。 */
                  const next = pool.free?.[0];
                  if (next) {
                    const prefix = (pool.subnet || '').split('/')[1] || '24';
                    setIp(`${next}/${prefix}`);
                  }
                  if (pool.gateway) setGateway(pool.gateway);
                  if (pool.dns) setDns(pool.dns);
                }}
                options={[
                  { label: t('vmCreate.poolManual'), value: '' },
                  ...usablePools.map((item) => ({
                    /* 与快速部署 / 导入同一口径：池标了 VLAN 就一起显示，
                       否则同网桥下的多个网段看起来像重复的池 */
                    label: `${item.name || item.subnet} · ${item.subnet}（${t(
                      'ippool.freeCount',
                      { n: item.free_count },
                    )}）${
                      item.vlan != null
                        ? ` · ${t('ippool.colVlan')} ${item.vlan}`
                        : ''
                    }`,
                    value: item.id,
                  })),
                ]}
                disabled={busy || poolsQuery.isLoading}
              />
              {!poolsQuery.isLoading && !usablePools.length ? (
                <Notice tone="warning">{t('vmCreate.poolHintEmpty')}</Notice>
              ) : null}
              {poolId &&
              !(usablePools.find((item) => item.id === poolId)?.free?.length ?? 0) ? (
                <Notice tone="warning">{t('vmCreate.poolEmpty')}</Notice>
              ) : null}
              <div className="field-row">
                <Field label={t('vmReinstall.ip')} required>
                  <Input
                    value={ip}
                    onChange={(e) => {
                      networkTouched.current = true;
                      setIp(e.target.value);
                    }}
                    placeholder="10.0.0.10/24"
                    mono
                  />
                </Field>
                <Field label={t('vmReinstall.gateway')}>
                  <Input
                    value={gateway}
                    onChange={(e) => {
                      networkTouched.current = true;
                      setGateway(e.target.value);
                    }}
                    placeholder="10.0.0.1"
                    mono
                  />
                </Field>
                <Field label={t('vmReinstall.dns')}>
                  <Input
                    value={dns}
                    onChange={(e) => {
                      networkTouched.current = true;
                      setDns(e.target.value);
                    }}
                    placeholder="223.5.5.5"
                    mono
                  />
                </Field>
              </div>
            </>
          ) : null}
          {netHint ? <div className="fs-xs text-muted">{netHint}</div> : null}

          {/* 系统盘容量：模板通常只有 20G，而重装是整块换盘 —— 不说清楚的话，
              用户会以为「重装」把机器缩回了模板尺寸（那确实曾是它的行为）。 */}
          {vm?.maxdisk ? (
            <div className="fs-xs text-muted">
              {t('vmReinstall.diskKept', { size: formatBytes(vm.maxdisk) })}
            </div>
          ) : null}

          <div className="section-label">{t('vmReinstall.options')}</div>
          <Switch
            checked={wipeDisks}
            onChange={setWipeDisks}
            label={t('vmReinstall.wipeDisks')}
            hint={t('vmReinstall.wipeDisksHint')}
          />
          <Switch
            checked={startAfter}
            onChange={setStartAfter}
            label={t('vmReinstall.startAfter')}
          />

          {/* 说清「点完就可以走」：以前这里是个同步接口，用户被弹窗卡着不敢关 */}
          <div className="fs-xs text-muted">{t('vmReinstall.backgroundHint')}</div>
        </div>
      </Modal>

      {/* 强确认：重装会不可逆地抹掉系统盘，让用户手打机器名再放行 */}
      <ConfirmDialog
        open={confirmOpen}
        danger
        title={t('vmReinstall.confirmTitle')}
        message={t('vmReinstall.confirmMessage', {
          name: vm?.name ?? '',
          template: selected?.name ?? '',
        })}
        requireText={vm?.name ?? ''}
        confirmText={t('vmReinstall.confirmText')}
        loading={busy}
        onCancel={() => setConfirmOpen(false)}
        onConfirm={() => void submit()}
      />
    </>
  );
}
