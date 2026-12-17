/* ==========================================================================
   pvecenter — SSH 安全 · 主机与告警配置（模块二）

   SSH 安全是一个入口下的两个模块：顶部页签在「主机与告警配置 / 监测数据」
   之间切换，这是配置那一格（也是入口默认落点）。配置是偶尔改一次、改错代价
   很高的设置，与每天都要看的滚动数据分开，避免两张大表单把监测数据拖到几屏
   之外。

   这里管两件事：
   * **受管主机**：面板用来 SSH 连上去读日志、管 fail2ban 的凭据；
   * **异常登录告警策略**：阈值、冷却、通知人，对所有主机生效。

   桌面两侧并排（主机在左、策略在右），画布不足 1120px 时策略落到主机下方；
   手机端主机表折成卡片，完成度检查收成 2×2 的小格。
   ========================================================================== */

import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { lxcApi, sshApi, sshFleetApi, vmsApi } from '../api/endpoints';
import { ApiError, errorMessage } from '../api/client';
import { PageShell } from '../components/Layout';
import { SshModuleNav, SSH_MONITOR_PATH } from '../components/SshModuleNav';
import { SshChipTabs, SshStatBar } from '../components/SshChrome';
import { LocalHostCard, ManagedSourcesHint, useLocalHost } from '../components/LocalHostNotice';
import { PanelKeyCard } from '../components/PanelKeyCard';
import { Button } from '../components/ui/Button';
import { Field, Input, Select, Switch } from '../components/ui/Input';
import { Table, type Column } from '../components/ui/Table';
import { Notice } from '../components/ui/EmptyState';
import { Modal } from '../components/ui/Modal';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { UserSelect } from '../components/ui/UserSelect';
import { useColumnSettings } from '../components/ui/ColumnSettings';
import { PagerBar, usePaged } from '../hooks/usePaged';
import {
  IconAlert,
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconEdit,
  IconKey,
  IconLink,
  IconPlus,
  IconRefresh,
  IconSearch,
  IconShieldCheck,
  IconTrash,
  IconUser,
} from '../components/Icons';
import { formatRelative } from '../utils/format';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { useT, type MessageKey } from '../i18n';
import type { SshHost, SshPolicy } from '../api/types';

/* 本页样式随页面懒加载，不进首屏包 */
import '../styles/ssh-security.css';

/** 受管主机列表的视图：待确认指纹是巡检时最需要先处理的一批 */
type HostFilter = 'all' | 'enabled' | 'untrusted' | 'disabled';

const LOG_SOURCES: Array<{ label: MessageKey; value: string }> = [
  { label: 'sshConfig.logSourceAuto', value: 'auto' },
  { label: 'sshConfig.logSourceJournalctl', value: 'journalctl' },
  { label: 'sshConfig.logSourceSecure', value: 'secure' },
  { label: 'sshConfig.logSourceAuthlog', value: 'auth.log' },
];

/** 受管主机列表里的短标签（下拉用的完整文案在上面） */
const LOG_SOURCE_LABEL: Record<string, MessageKey> = {
  auto: 'sshConfig.logSourceAutoShort',
  journalctl: 'sshConfig.logSourceJournalctl',
  secure: 'sshConfig.logSourceSecure',
  'auth.log': 'sshConfig.logSourceAuthlog',
};

export function SshSecurityConfig() {
  const t = useT();
  const { hasPermission, isAdmin, user } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const canManage = hasPermission('ssh.manage');

  const [busy, setBusy] = useState(false);
  /** 主机清单的视图筛选与搜索：默认看全部，待确认指纹是一眼要处理的那批 */
  const [hostFilter, setHostFilter] = useState<HostFilter>('all');
  const [hostSearch, setHostSearch] = useState('');
  const [editingHost, setEditingHost] = useState<SshHost | null>(null);
  const [hostDraft, setHostDraft] = useState<Record<string, unknown> | null>(null);
  const [deleteHost, setDeleteHost] = useState<SshHost | null>(null);
  const [testResult, setTestResult] = useState<{
    name: string;
    text: string;
    host: SshHost;
    /** 本次自检发现指纹与记录不一致 → 提示里直接给出「重新信任」入口 */
    mismatch: boolean;
  } | null>(null);
  /* 指纹不一致的主机（id → 记录值 / 实际值）。
     只能靠自检发现：列表接口不连主机，判断不了当前指纹是什么。这里把结果留在
     页面上，用户看完审计、翻完记录回来，入口还在，不必再点一次测试。 */
  const [mismatch, setMismatch] = useState<
    Record<string, { expected: string; actual: string }>
  >({});
  const [retrustTarget, setRetrustTarget] = useState<SshHost | null>(null);
  /* 指派归属（管理员）：把存量主机交还给真正维护它的人 */
  const [ownerTarget, setOwnerTarget] = useState<SshHost | null>(null);
  const [ownerValue, setOwnerValue] = useState('');
  const [ownerBusy, setOwnerBusy] = useState(false);
  /* 从别人名下改派要确认两次：主机归属一改，四套安全数据的可见范围立刻跟着变，
     而覆盖式写入没有撤销 */
  const [ownerConfirming, setOwnerConfirming] = useState(false);
  /* 变更理由 / 工单号：只进审计 —— previous 回答「从谁到谁」，这个回答「为什么」 */
  const [ownerReason, setOwnerReason] = useState('');

  const hostsQuery = useQuery({
    queryKey: ['ssh', 'hosts'],
    queryFn: sshFleetApi.hosts,
    retry: false,
  });
  /* 告警策略单独走只读接口：只读账号（ssh.view）也需要看到当前策略值；
     本机日志报告等宿主机数据仍只在管理员专属的 /ssh/overview 里。 */
  const policyQuery = useQuery({
    queryKey: ['ssh', 'policy'],
    queryFn: () => sshApi.policy(),
    retry: false,
  });
  const policyError = policyQuery.error;
  const policyForbidden =
    policyError instanceof ApiError && policyError.status === 403;

  const hosts = hostsQuery.data ?? [];
  /* 「这台主机对应哪台虚拟机」的可选列表。
     认机器靠 vmid 而不是地址：地址会变、也会撞车（两台机器写反、同网段复用），
     而 vmid 在集群内唯一。面板下发的机器自带这个关联，不需要在这里选。 */
  const vmsQuery = useQuery({
    queryKey: ['vms', 'all'],
    queryFn: () => vmsApi.list(),
    staleTime: 60_000,
    retry: false,
  });
  const guests = useMemo(
    () => (vmsQuery.data ?? []).filter((vm) => !vm.template),
    [vmsQuery.data],
  );
  const guestOptions = useMemo(
    () => [
      { label: t('sshConfig.bindGuestNone'), value: '' },
      ...guests.map((vm) => ({
        label: `${vm.name || vm.vmid}（${vm.node}/${vm.vmid}）`,
        value: `${vm.node}/${vm.vmid}`,
      })),
    ],
    [guests, t],
  );
  /** 当前草稿绑的是哪台：Select 的 value 就是 `node/vmid` 这个组合键 */
  const guestValue = (() => {
    if (!hostDraft) return '';
    const vmid = hostDraft.vmid as number | null | undefined;
    return vmid ? `${String(hostDraft.node ?? '')}/${vmid}` : '';
  })();
  const policy = policyQuery.data?.policy ?? null;

  /* 页首状态带要读本机是否已导入；与下面的「面板本机」行共用同一条查询 */
  const localHostInfo = useLocalHost();
  const enabledHosts = hosts.filter((row) => row.enabled).length;
  const disabledHosts = hosts.length - enabledHosts;
  const policyOn = Boolean(policy?.enabled);
  const ovLoading = hostsQuery.isLoading || policyQuery.isLoading;
  /* 「就绪」只看两件必须做的事：有启用的受管主机、告警策略开着。
     本机导入是可选增强，未导入不该让整条状态带变成警告色。 */
  const ready = enabledHosts > 0 && policyOn;
  /* 已启用但还没确认指纹的主机：状态带直接点出来，省得用户逐行扫表格 */
  const untrusted = hosts.filter((row) => row.enabled && !row.known_host).length;

  /* 主机清单的过滤：与筛选片、搜索框同一口径；换筛选/关键词时回到第一页 */
  const hostKeyword = hostSearch.trim().toLowerCase();
  const filteredHosts = hosts.filter((row) => {
    if (hostFilter === 'enabled' && !row.enabled) return false;
    if (hostFilter === 'disabled' && row.enabled) return false;
    if (hostFilter === 'untrusted' && !(row.enabled && !row.known_host)) return false;
    if (!hostKeyword) return true;
    return (
      row.name.toLowerCase().includes(hostKeyword) ||
      row.host.toLowerCase().includes(hostKeyword) ||
      row.username.toLowerCase().includes(hostKeyword) ||
      (row.owner ?? '').toLowerCase().includes(hostKeyword) ||
      (row.vmid != null && String(row.vmid).includes(hostKeyword))
    );
  });
  const hostPage = usePaged(filteredHosts, `hosts:${hostFilter}:${hostKeyword}`);

  /** 状态带里的「下一步」跳到对应分节；两端页面都在同一个滚动容器里 */
  const scrollToSection = (id: string) => {
    document.getElementById(id)?.scrollIntoView({
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 'auto'
        : 'smooth',
      block: 'start',
    });
  };

  /** 改派判定：有原主、选了新的人、且不是同一个人（收回与首次指派不算） */
  const ownerNext = ownerValue.trim();
  const ownerCurrent = (ownerTarget?.owner ?? '').trim();
  const ownerIsTransfer =
    Boolean(ownerCurrent) && Boolean(ownerNext) && ownerNext !== ownerCurrent;

  /** 主机增删改后，两边页面共用 ['ssh'] 前缀，一次失效即可 */
  const refreshFleet = () => qc.invalidateQueries({ queryKey: ['ssh'] });

  /** 打开「添加主机」表单（标题栏按钮与空状态引导按钮共用一份默认值） */
  const saveOwner = async () => {
    const target = ownerTarget;
    if (!target) return;
    const next = ownerValue.trim();
    const current = (target.owner ?? '').trim();
    /* 只有「从一个已有主人转到另一个人名下」才拦：覆盖式写入没有撤销，
       第一次点击只是把按钮换成「确认改派」，第二次才真的发请求 */
    const isTransfer = Boolean(current) && Boolean(next) && next !== current;
    if (isTransfer && !ownerConfirming) {
      setOwnerConfirming(true);
      return;
    }
    setOwnerBusy(true);
    try {
      const res = await sshFleetApi.assignOwner(
        target.id,
        next,
        ownerReason.trim() || undefined,
      );
      /* 改派时把「原来归谁」写出来：覆盖式写入之后，这是唯一能说明
         「这台主机的安全数据刚才是谁在管」的地方 */
      const shifted =
        res.previous && res.previous !== res.owner
          ? ` (${t('sshConfig.ownerPrevious', { name: res.previous })})`
          : '';
      toast.success(
        res.owner ? t('sshConfig.ownerUpdated') : t('sshConfig.ownerCleared'),
        res.owner
          ? `${target.name} → ${res.owner}${shifted}`
          : t('sshConfig.ownerClearedDetail'),
      );
      setOwnerTarget(null);
      /* 主机列表（归属）与多机汇总都跟着变：归属影响普通用户能看到什么 */
      await qc.invalidateQueries({ queryKey: ['ssh'] });
    } catch (err) {
      toast.error(t('sshConfig.assignFailed'), errorMessage(err));
    } finally {
      setOwnerBusy(false);
    }
  };

  const startCreateHost = () => {
    setEditingHost(null);
    setHostDraft({
      name: '',
      host: '',
      port: 22,
      username: 'root',
      auth_type: 'key',
      secret: '',
      use_sudo: false,
      log_source: 'auto',
      enabled: true,
      node: '',
      vmid: null,
      conn_id: '',
    });
  };

  /** 还没关联虚拟机的手工主机 —— 自动关联只处理这批，面板下发的自带关联 */
  const bindable = hosts.filter((row) => row.origin !== 'panel' && !row.vmid);

  /**
   * 按地址自动关联「受管主机 → 虚拟机」。
   *
   * 只在**恰好一台** guest 的地址与该主机地址完全一致时才绑。两个候选说明地址
   * 重复了 —— 那就是赌，不是认，宁可跳过去让人看一眼。没候选就说明这台主机压根
   * 不在集群里（物理机、别的集群），同样跳过。
   *
   * 走的是平常的 PUT（同一套校验、同一份审计、同样要二次确认），不另开后端接口：
   * 一次性的数据整理不值得加一条只有它自己会用的端点。
   */
  const autoBindGuests = async () => {
    const pending = bindable;
    if (pending.length === 0) return;
    setBusy(true);
    try {
      /* 键与虚拟机 / 容器列表页一致：先去过那些页面的话，这份数据已经在缓存里 */
      const [vms, lxcs] = await Promise.all([
        qc.fetchQuery({
          queryKey: ['vms', 'with-ip', 'all'],
          queryFn: () => vmsApi.list(undefined, { withIp: true, type: 'qemu' }),
          staleTime: 60_000,
        }),
        qc.fetchQuery({
          queryKey: ['lxc', 'with-ip', 'all'],
          queryFn: () => lxcApi.list(undefined, { withIp: true }),
          staleTime: 60_000,
        }),
      ]);
      const guests = [...(vms ?? []), ...(lxcs ?? [])].filter((g) => !g.template);

      let bound = 0;
      const skipped: string[] = [];
      for (const host of pending) {
        const addr = String(host.host || '').trim();
        const hits = addr ? guests.filter((g) => String(g.ip || '').trim() === addr) : [];
        if (hits.length !== 1) {
          skipped.push(
            `${host.name}（${
              hits.length === 0
                ? t('sshConfig.autoBindNoMatch')
                : t('sshConfig.autoBindAmbiguous')
            }）`,
          );
          continue;
        }
        const hit = hits[0];
        await sshFleetApi.updateHost(host.id, {
          // secret 留空 = 沿用已存的凭据（后端按「空即保留」处理，绝不回传明文）
          ...host,
          secret: '',
          node: hit.node,
          vmid: hit.vmid,
          conn_id: hit.connection_id ?? '',
        });
        bound += 1;
      }

      await refreshFleet();
      toast.success(
        t('sshConfig.autoBindDone', { bound }),
        skipped.length
          ? t('sshConfig.autoBindSkipped', { list: skipped.join('、') })
          : t('sshConfig.autoBindAll'),
      );
    } catch (err) {
      toast.error(t('sshConfig.autoBindFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  /**
   * 绑定 / 解绑「这台主机对应哪台虚拟机」。
   *
   * 三个字段一起写：``conn_id`` 决定这台机器属于哪个 PVE 连接 —— 多台 PVE 时
   * vmid 是各自独立的，只给 vmid 有可能绑到另一台 PVE 的同号机器上。
   */
  const bindGuest = (value: string) => {
    if (!hostDraft) return;
    if (!value) {
      setHostDraft({ ...hostDraft, node: '', vmid: null, conn_id: '' });
      return;
    }
    const hit = guests.find((vm) => `${vm.node}/${vm.vmid}` === value);
    setHostDraft({
      ...hostDraft,
      node: hit?.node ?? '',
      vmid: hit?.vmid ?? null,
      conn_id: hit?.connection_id ?? '',
    });
  };

  const saveHost = async () => {
    if (!hostDraft) return;
    setBusy(true);
    try {
      if (editingHost) {
        await sshFleetApi.updateHost(editingHost.id, hostDraft);
      } else {
        await sshFleetApi.createHost(hostDraft);
      }
      toast.success(
        editingHost ? t('sshConfig.hostUpdated') : t('sshConfig.hostAdded'),
      );
      setEditingHost(null);
      setHostDraft(null);
      await refreshFleet();
    } catch (err) {
      toast.error(t('sshConfig.saveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const removeHost = async () => {
    if (!deleteHost) return;
    setBusy(true);
    try {
      await sshFleetApi.deleteHost(deleteHost.id);
      toast.success(t('sshConfig.hostRemoved', { name: deleteHost.name }));
      setDeleteHost(null);
      await refreshFleet();
    } catch (err) {
      toast.error(t('sshConfig.deleteFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const testHost = async (host: SshHost) => {
    setBusy(true);
    try {
      const res = await sshFleetApi.testHost(host.id);
      const r = res.result;
      const logSource = r.journal
        ? 'journalctl'
        : r.secure
          ? '/var/log/secure'
          : r.authlog
            ? '/var/log/auth.log'
            : t('sshConfig.notFound');
      setTestResult({
        name: host.name,
        host,
        mismatch: Boolean(r.mismatch),
        text: r.ok
          ? t('sshConfig.testOk', {
              host: r.hostname || host.host,
              user: r.user || '-',
            })
            + (r.fail2ban
              ? t('sshConfig.testFail2ban', { version: r.fail2ban.split('\n')[0] })
              : t('sshConfig.testNoFail2ban'))
            + t('sshConfig.testLogSource', { source: logSource })
            + (r.fingerprint ? t('sshConfig.testFingerprint', { fp: r.fingerprint }) : '')
          : r.detail,
      });
      setMismatch((prev) => {
        const next = { ...prev };
        if (r.mismatch) {
          next[host.id] = { expected: r.expected ?? '', actual: r.actual ?? '' };
        } else {
          /* 这次连得上、指纹也对上了 → 之前那条不一致记录已经过期，清掉 */
          delete next[host.id];
        }
        return next;
      });
      await hostsQuery.refetch();
    } catch (err) {
      toast.error(t('sshConfig.testFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  /**
   * 信任指纹。
   *
   * ``force = true`` 是「重新信任」：实际指纹与库里记录不一致时，用它把记录
   * 覆盖成当前实际值（后端会带上被覆盖的旧指纹，一并进审计日志）。
   */
  const trustHost = async (host: SshHost, force = false) => {
    setBusy(true);
    try {
      const res = await sshFleetApi.trustHost(host.id, force);
      toast.success(
        force
          ? t('sshConfig.retrustDone', { name: host.name })
          : t('sshConfig.trustDone', { name: host.name }),
        res.fingerprint,
      );
      setMismatch((prev) => {
        const next = { ...prev };
        delete next[host.id];
        return next;
      });
      setRetrustTarget(null);
      setTestResult(null);
      await refreshFleet();
    } catch (err) {
      toast.error(
        force ? t('sshConfig.retrustFailed') : t('sshConfig.trustFailed'),
        errorMessage(err),
      );
    } finally {
      setBusy(false);
    }
  };

  /** 打开某台主机的监测页：状态列左边的信息单元格都可以点 */
  const openMonitor = (row: SshHost) => {
    if (!row.enabled) return;
    navigate(`${SSH_MONITOR_PATH}?scope=${encodeURIComponent(row.id)}`);
  };

  /* 列序按「读一行要回答什么」排：这是哪台机器 → 怎么连的 / 通不通 → 开着没。
     日志来源与归属是偶尔核对一次的低频信息，单独占两列会把中间拉出一片空白，
     所以并进主机单元格第二行，让凭据紧挨着主机。 */
  const hostColumns: Array<Column<SshHost>> = [
    {
      key: 'name',
      header: t('sshConfig.colHost'),
      render: (row) => {
        /* 整格做成链接：点主机名 / 地址 / 空白处都能进它自己的监测页；
           停用主机没有可采集的数据，不给入口，也不摆一个点了没反应的链接。 */
        const content = (
          <>
            <div className="sshs-host-name">
              {/* 长主机名先省略，不能把地址挤到第三行 —— 两行式单元格靠这个撑住 */}
              <span className="sshs-host-title" title={row.name}>
                {row.name}
              </span>
              {row.enabled ? (
                <IconChevronRight
                  size={13}
                  className="sshs-host-caret"
                  aria-hidden="true"
                />
              ) : null}
              {/* 面板下发虚拟机时自动登记的主机：凭据是面板统一密钥对、首连自动
                  信任指纹，和用户手工添加的那几台不是一回事，标出来免得混淆。 */}
              {row.origin === 'panel' ? (
                <span className="sshs-tag is-muted">{t('sshConfig.originPanel')}</span>
              ) : null}
              {/* 绑定了虚拟机的（多半是手工添加后补的）：标出来让人一眼确认
                  「这台受管主机 = 那台机器」，否则只能靠地址猜。 */}
              {row.vmid ? (
                <span className="sshs-tag is-muted" title={t('sshConfig.boundGuestHint')}>
                  {row.node ? `${row.node}/${row.vmid}` : `#${row.vmid}`}
                </span>
              ) : null}
            </div>
            <div className="sshs-host-meta">
              <span className="sshs-addr mono">
                <span className="sshs-addr-user">
                  {row.username}@{row.host}
                </span>
                <span className="sshs-addr-port">:{row.port}</span>
              </span>
              {row.updated ? (
                <span className="sshs-meta-item" title={t('sshConfig.colUpdated')}>
                  {formatRelative(row.updated)}
                </span>
              ) : null}
              <span className="sshs-meta-item" title={t('sshConfig.colLogSource')}>
                {LOG_SOURCE_LABEL[row.log_source]
                  ? t(LOG_SOURCE_LABEL[row.log_source])
                  : row.log_source || '—'}
              </span>
              <span
                className="sshs-meta-item"
                title={
                  row.owner
                    ? t('sshConfig.ownerShort', { name: row.owner })
                    : t('sshConfig.adminOnlyTitle')
                }
              >
                {row.owner ? `@${row.owner}` : t('sshConfig.adminOnly')}
              </span>
            </div>
          </>
        );
        return <div className="sshs-host">{content}</div>;
      },
    },
    {
      key: 'credential',
      header: t('sshConfig.colAuth'),
      /* 两行内容里最长的是「未确认 + 信任指纹」，实测约 168px；
         给 184px 刚够，再多就会从主机列抢走地址需要的宽度。 */
      width: 184,
      render: (row) => {
        const bad = mismatch[row.id];
        return (
          <div className="sshs-authline">
            <div className="sshs-badges">
              {/* 正常情况下「私钥 / 口令」只是一条事实，不是需要被框出来的状态：
                  无框标记足够，边框留给异常。缺凭据才是真正的告警。 */}
              <span className="sshs-mark">
                <IconKey size={12} aria-hidden="true" />
                {row.auth_type === 'password'
                  ? t('sshConfig.authPassword')
                  : t('sshConfig.authKey')}
              </span>
              {row.secret_set ? null : (
                <span className="sshs-pill is-danger">
                  <IconAlert size={12} aria-hidden="true" />
                  {t('sshConfig.authMissing')}
                </span>
              )}
              {row.use_sudo ? <span className="sshs-pill is-quiet">sudo</span> : null}
            </div>
            <div className="sshs-badges">
              {bad ? (
                <span
                  className="sshs-pill is-danger"
                  title={t('sshConfig.fingerprintPair', {
                    expected: bad.expected || '—',
                    actual: bad.actual || '—',
                  })}
                >
                  <IconAlert size={12} aria-hidden="true" />
                  {t('sshConfig.fingerprintMismatch')}
                </span>
              ) : row.known_host ? (
                /* 指纹已确认是常态：一行里如果每行都有边框胶囊，整张表会显得像
                   一排按钮。常态用染色文字，只有异常才升格成胶囊。 */
                <span className="sshs-mark is-ok" title={row.known_host}>
                  <IconShieldCheck size={12} aria-hidden="true" />
                  {t('sshConfig.fingerprintVerified')}
                </span>
              ) : (
                <span className="sshs-pill is-warn">
                  <span className="sshs-state-dot" aria-hidden="true" />
                  {t('sshConfig.unconfirmed')}
                </span>
              )}
              {/* 修指纹的动作紧挨着「未确认 / 指纹不一致」出现：状态在哪儿，
                  补救入口就在哪儿，不必去行尾找。 */}
              {canManage && !bad && !row.known_host ? (
                <button
                  type="button"
                  className="sshs-inline-act"
                  disabled={busy}
                  onClick={() => void trustHost(row)}
                >
                  {t('sshConfig.trust')}
                </button>
              ) : null}
              {/* 指纹与记录不一致时「信任指纹」那条路走不通（后端会以「可能遭遇
                  中间人」拒绝），必须显式走重新信任 */}
              {canManage && bad ? (
                <button
                  type="button"
                  className="sshs-inline-act is-danger"
                  disabled={busy}
                  onClick={() => setRetrustTarget(row)}
                >
                  {t('sshConfig.retrust')}
                </button>
              ) : null}
            </div>
          </div>
        );
      },
    },
    {
      key: 'enabled',
      header: t('common.status'),
      width: 84,
      /* 状态列与操作列不参与整行跳转 */
      stopRowClick: true,
      /* 状态用状态灯 + 文字：绿色留给「指纹已确认」那类安全信号，
         否则一列全是彩色徽章，真正需要被看见的那条反而淹没在里面 */
      render: (row) => (
        <span className={`sshs-status${row.enabled ? '' : ' is-off'}`}>
          <span className="sshs-state-dot" aria-hidden="true" />
          {row.enabled ? t('common.enable') : t('sshConfig.disabled')}
        </span>
      ),
    },
    {
      key: 'ops',
      header: t('common.actions'),
      /* 「测试」+ 归属 / 编辑 / 移除三个图标：内容实测 164px，加上左右各 16px
         内边距需要 196px；给到 200px 留一点余量，避免最后一个图标被裁掉。 */
      width: 200,
      align: 'right',
      stopRowClick: true,
      render: (row) =>
        canManage ? (
          <span className="sshs-acts">
            <Button
              size="sm"
              variant="ghost"
              className="sshs-act-text"
              disabled={busy}
              onClick={() => void testHost(row)}
            >
              {t('sshConfig.test')}
            </Button>
            {/* 「信任指纹 / 重新信任」跟着指纹状态走，放在凭据列（见 credential）；
                这里只留与整台主机相关的低频动作，操作列的宽度才不会被行内容撑开。 */}
            {/* 归属 / 编辑 / 移除是低频动作，收成图标按钮，把横向空间留给
                主机名与指纹。每个都带 title 与 aria-label，图标不单独承担含义。 */}
            {isAdmin ? (
              <Button
                size="sm"
                variant="ghost"
                title={t('sshConfig.ownerBtnTitle')}
                aria-label={t('sshConfig.ownerBtnTitle')}
                icon={<IconUser size={14} />}
                onClick={() => {
                  setOwnerValue(row.owner ?? '');
                  setOwnerReason('');
                  setOwnerConfirming(false);
                  setOwnerTarget(row);
                }}
              />
            ) : null}
            <Button
              size="sm"
              variant="ghost"
              title={t('common.edit')}
              aria-label={t('common.edit')}
              icon={<IconEdit size={14} />}
              onClick={() => {
                setEditingHost(row);
                setHostDraft({ ...row, secret: '' });
              }}
            />
            <Button
              size="sm"
              variant="ghost"
              title={t('sshConfig.removeHostBtnTitle')}
              aria-label={t('sshConfig.removeHostBtnTitle')}
              icon={<IconTrash size={14} />}
              onClick={() => setDeleteHost(row)}
            />
          </span>
        ) : (
          <span className="sshs-muted">{t('sshConfig.readOnly')}</span>
        ),
    },
  ];

  /* 列宽与列序都按账号记在本机：拖表头右缘调宽、拖表头本身换顺序，
     刷新、切页、下次登录都会还原上一次的样子。
     列序变过（日志来源 / 归属并进主机单元格），旧顺序作废，否则老用户
     看不到新的默认排版 —— 隐藏偏好仍然保留。 */
  const hostCols = useColumnSettings(hostColumns, 'ssh-hosts', 1);
  const hostWidthKey = `${user?.username || 'anonymous'}:ssh-hosts`;

  const policyUnreadable = !ovLoading && !policy;
  const statusTone = ovLoading
    ? 'accent'
    : policyUnreadable && policyForbidden
      ? 'accent'
      : ready && untrusted === 0
        ? 'success'
        : 'warn';
  const statusTitle = ovLoading
    ? t('sshConfig.ovLoading')
    : policyUnreadable
      ? policyForbidden
        ? t('sshConfig.policyForbidden')
        : t('sshConfig.policyUnavailable')
      : ready
        ? t('sshConfig.ovReady')
        : t('sshConfig.ovPending');
  const statusText = ovLoading
    ? t('sshConfig.ovLoadingHint')
    : policyUnreadable
      ? policyForbidden
        ? t('sshConfig.policyForbiddenHint')
        : t('sshConfig.policyUnavailableHint')
      : ready
        ? t('sshConfig.ovReadyHint', { n: enabledHosts }) +
          (untrusted > 0 ? t('sshConfig.ovReadyWarn', { n: untrusted }) : '')
        : t('sshConfig.ovPendingHint');

  const resetHostFilter = () => {
    setHostFilter('all');
    setHostSearch('');
  };

  return (
    <PageShell
      className="sshs-page"
      title={t('ssh.pageTitle')}
      subtitle={t('ssh.pageSubtitle')}
      /* 来源说明挂在副标题旁：两个子页面都渲染同一行，切换时页签不会上下跳 */
      subtitleExtra={<ManagedSourcesHint />}
      actions={
        <div className="form-row">
          <Button
            size="sm"
            variant="ghost"
            icon={<IconRefresh size={14} />}
            onClick={() => {
              void policyQuery.refetch();
              void hostsQuery.refetch();
            }}
            loading={policyQuery.isFetching}
          >
            {t('common.refresh')}
          </Button>
        </div>
      }
    >
      {/* 模块切换 + 一句就绪状态：页签靠左，状态说明靠右，一条底线收口 */}
      <SshModuleNav
        active="config"
        side={
          <span className="sshs-topbar-note">
            <span
              className={
                statusTone === 'success'
                  ? 'is-ok'
                  : statusTone === 'warn'
                    ? 'is-warn'
                    : 'is-live'
              }
            >
              <span className="sshs-dot" aria-hidden="true" />
              {statusTitle}
            </span>
            {!ovLoading && enabledHosts > 0 ? (
              <span>{t('sshConfig.checkEnabled', { n: enabledHosts })}</span>
            ) : null}
            {!ovLoading && untrusted > 0 ? (
              <span className="is-warn">{t('sshConfig.ovUntrusted', { n: untrusted })}</span>
            ) : null}
          </span>
        }
      />

      {/* 读数带：主机、启用、待确认、告警、本机，一条看完 */}
      <SshStatBar
        ariaLabel={t('sshConfig.ovLabel')}
        items={[
          {
            key: 'hosts',
            label: t('sshConfig.ovHosts'),
            value: ovLoading ? '—' : hosts.length,
            hint: t('sshConfig.accessSectionHint'),
          },
          {
            key: 'enabled',
            label: t('sshConfig.ovEnabled'),
            value: ovLoading ? '—' : enabledHosts,
            hint: t('sshConfig.checkEnabled', { n: hosts.length }),
          },
          {
            key: 'untrusted',
            label: t('sshConfig.checkFingerprint'),
            value: ovLoading ? '—' : untrusted,
            hint:
              untrusted > 0
                ? t('sshConfig.checkFingerprintPending', { n: untrusted })
                : t('sshConfig.checkFingerprintAll'),
            tone: untrusted > 0 ? 'warning' : undefined,
          },
          {
            key: 'policy',
            label: t('sshConfig.checkAlert'),
            value: policy
              ? policyOn
                ? t('sshConfig.ovOn')
                : t('sshConfig.ovOff')
              : policyQuery.isLoading
                ? '—'
                : t('sshConfig.checkAlertUnknown'),
            hint: policy
              ? policyOn
                ? t('sshConfig.policyShort', {
                    n: policy.max_failures,
                    hours: policy.window_hours,
                  })
                : t('sshConfig.checkAlertOff')
              : policyForbidden
                ? t('sshConfig.policyForbidden')
                : t('sshConfig.policyUnavailable'),
            tone: policy
              ? policyOn
                ? undefined
                : 'warning'
              : policyQuery.isLoading || policyForbidden
                ? undefined
                : 'warning',
          },
          ...(isAdmin && !localHostInfo.container
            ? [
                {
                  key: 'local',
                  label: t('sshConfig.ovLocal'),
                  value: localHostInfo.state
                    ? localHostInfo.enabled
                      ? t('sshConfig.ovLocalOn')
                      : t('sshConfig.ovLocalOff')
                    : '—',
                  hint: t('sshConfig.checkLocalNote'),
                  tone: (localHostInfo.state && !localHostInfo.enabled
                    ? 'warning'
                    : undefined) as 'warning' | undefined,
                },
              ]
            : []),
        ]}
        note={<span>{t('sshConfig.hostsSubtitle')}</span>}
      />

      {/* 一句结论 + 一个下一步动作 */}
      <div className={`sshs-verdictbar is-${statusTone}`} role="status">
        <span className="sshs-verdictbar-icon" aria-hidden="true">
          {ovLoading ? (
            <IconRefresh size={14} />
          ) : statusTone === 'success' ? (
            <IconCheck size={14} />
          ) : (
            <IconAlert size={14} />
          )}
        </span>
        <b className="sshs-verdictbar-title">{statusTitle}</b>
        <span className="sshs-verdictbar-text">{statusText}</span>
        {!ovLoading && !policy && !policyForbidden ? (
          <span className="sshs-verdictbar-action">
            <Button
              size="sm"
              variant="secondary"
              onClick={() => void policyQuery.refetch()}
            >
              {t('common.retry')}
            </Button>
          </span>
        ) : !ovLoading && untrusted > 0 ? (
          <span className="sshs-verdictbar-action">
            <Button
              size="sm"
              variant="secondary"
              onClick={() => {
                setHostFilter('untrusted');
                scrollToSection('sshcfg-access-panel');
              }}
            >
              {t('sshConfig.actionUntrusted', { n: untrusted })}
            </Button>
          </span>
        ) : !ovLoading && policy && !policyOn ? (
          <span className="sshs-verdictbar-action">
            <Button
              size="sm"
              variant="secondary"
              onClick={() => scrollToSection('sshcfg-alert-panel')}
            >
              {t('sshConfig.ovNextPolicy')}
            </Button>
          </span>
        ) : !ovLoading && enabledHosts === 0 && canManage ? (
          <span className="sshs-verdictbar-action">
            <Button size="sm" variant="secondary" onClick={startCreateHost}>
              {t('sshConfig.ovNextHosts')}
            </Button>
          </span>
        ) : null}
      </div>

      {/* 接入与凭据：受管主机表 + 本机 + 公钥 + 接入步骤，同属一块面板 */}
      <section
        className="sshs-panel"
        id="sshcfg-access-panel"
        aria-labelledby="sshcfg-access-title"
      >
        <div className="sshs-panel-head sshs-access-head">
          <h2 className="sshs-panel-title" id="sshcfg-access-title">
            {t('sshConfig.accessSection')}
            <span className="sshs-count">{hosts.length}</span>
          </h2>
          <SshChipTabs<HostFilter>
            value={hostFilter}
            onChange={setHostFilter}
            ariaLabel={t('sshConfig.hostsFilterAria')}
            options={[
              { value: 'all', label: t('sshConfig.filterAll'), count: hosts.length },
              {
                value: 'enabled',
                label: t('sshConfig.filterEnabled'),
                count: enabledHosts,
              },
              {
                value: 'untrusted',
                label: t('sshConfig.filterUntrusted'),
                count: untrusted,
                tone: 'warning',
              },
              {
                value: 'disabled',
                label: t('sshConfig.filterDisabled'),
                count: disabledHosts,
              },
            ]}
          />
          <div className="sshs-tools">
            <div className="sshs-search">
              <Input
                block={false}
                value={hostSearch}
                prefix={<IconSearch size={14} />}
                placeholder={t('sshConfig.searchHosts')}
                aria-label={t('sshConfig.searchHosts')}
                onChange={(event) => setHostSearch(event.target.value)}
              />
            </div>
            {hostSearch ? (
              <button
                type="button"
                className="sshs-linkbtn"
                onClick={() => setHostSearch('')}
              >
                {t('ssh.filterReset')}
              </button>
            ) : null}
            {canManage && bindable.length > 0 ? (
              <Button
                size="sm"
                variant="ghost"
                loading={busy}
                onClick={() => void autoBindGuests()}
                title={t('sshConfig.autoBindHint')}
              >
                <IconLink size={14} /> {t('sshConfig.autoBind')}
              </Button>
            ) : null}
            {canManage ? (
              <Button size="sm" variant="primary" onClick={startCreateHost}>
                <IconPlus size={14} /> {t('sshConfig.addHost')}
              </Button>
            ) : null}
          </div>
        </div>

        {testResult ? (
          <div className="sshs-panel-body">
            <Notice
              tone={testResult.mismatch ? 'danger' : 'info'}
              title={t('sshConfig.testTitle', { name: testResult.name })}
              action={
                <span className="sshs-acts">
                  {testResult.mismatch ? (
                    <Button
                      size="sm"
                      variant="danger"
                      disabled={busy}
                      onClick={() => setRetrustTarget(testResult.host)}
                    >
                      {t('sshConfig.retrust')}
                    </Button>
                  ) : null}
                  <Button size="sm" variant="ghost" onClick={() => setTestResult(null)}>
                    {t('common.close')}
                  </Button>
                </span>
              }
            >
              {testResult.text}
            </Notice>
          </div>
        ) : null}

        {hostsQuery.isLoading ? (
          <div className="sshs-panel-body">
            <p className="sshs-loading">{t('common.loading')}</p>
          </div>
        ) : hosts.length === 0 ? (
          <div className="sshs-panel-body sshs-empty-block">
            <p className="sshs-empty">{t('sshConfig.emptyText')}</p>
            {canManage ? (
              <Button size="sm" variant="primary" onClick={startCreateHost}>
                <IconPlus size={14} /> {t('sshConfig.addFirstHost')}
              </Button>
            ) : null}
          </div>
        ) : filteredHosts.length === 0 ? (
          <div className="sshs-panel-body">
            <p className="sshs-filter-empty">
              {hostKeyword ? t('sshConfig.filterSearchEmpty') : t('sshConfig.filterEmpty')}
              <button type="button" className="sshs-linkbtn" onClick={resetHostFilter}>
                {t('ssh.filterReset')}
              </button>
            </p>
          </div>
        ) : (
          <>
            <div className="sshs-tablewrap">
              <Table
                caption={t('sshConfig.hostsSection')}
                className="sshs-hosts-table"
                rows={hostPage.rows}
                columns={hostCols.columns}
                rowKey={(row) => row.id}
                loading={hostsQuery.isLoading}
                mobileCards
                storageKey={hostWidthKey}
                onColumnMove={hostCols.move}
                onRowClick={openMonitor}
                isRowClickable={(row) => row.enabled}
                rowTitle={(row) =>
                  row.enabled
                    ? t('sshConfig.viewMonitorTitle', { name: row.name })
                    : t('sshConfig.hostDisabledHint')
                }
              />
            </div>
            {filteredHosts.length > hostPage.pageSize ? (
              <PagerBar pager={hostPage} />
            ) : null}
          </>
        )}

        {/* 本机与密钥：低频开关，收在表格下面，保持一条发丝线分隔 */}
        {isAdmin ? (
          <div className="sshs-panel-sub">
            <div className="sshs-sub-head">
              <h3 className="sshs-sub-title">{t('sshConfig.extrasTitle')}</h3>
              <span className="sshs-sub-note">{t('sshConfig.extrasHint')}</span>
            </div>
            {!localHostInfo.container ? <LocalHostCard /> : null}
            <PanelKeyCard />
            <details className="sshs-fold">
              <summary>
                <span className="sshs-fold-title">{t('sshConfig.guideTitle')}</span>
                <span className="sshs-fold-note">{t('sshConfig.guideNote')}</span>
                <IconChevronDown size={14} className="sshs-fold-caret" />
              </summary>
              <div className="sshs-fold-body">
                <ol className="sshs-guide">
                  <li>{t('sshConfig.guide1')}</li>
                  <li>{t('sshConfig.guide2')}</li>
                  <li>{t('sshConfig.guide3')}</li>
                </ol>
              </div>
            </details>
          </div>
        ) : null}
      </section>

      <PolicyPanel
        policy={policy}
        loading={policyQuery.isLoading}
        forbidden={policyForbidden}
        onRetry={() => void policyQuery.refetch()}
        canManage={canManage}
        onSave={async (next) => {
          try {
            await sshApi.savePolicy(next);
            toast.success(t('sshConfig.policySaved'));
            await Promise.all([
              qc.invalidateQueries({ queryKey: ['ssh', 'policy'] }),
              qc.invalidateQueries({ queryKey: ['ssh', 'overview'] }),
            ]);
          } catch (err) {
            toast.error(t('sshConfig.saveFailed'), errorMessage(err));
            throw err;
          }
        }}
      />

      {/* 归属改派：主机归属决定四套安全数据的可见范围，所以覆盖式写入要两次确认 */}
      <Modal
        open={Boolean(ownerTarget)}
        onClose={() => {
          setOwnerConfirming(false);
          setOwnerTarget(null);
        }}
        title={t('sshConfig.ownerModalTitle')}
        description={
          ownerTarget
            ? t('sshConfig.ownerModalDesc', {
                name: ownerTarget.name,
                host: ownerTarget.host,
              })
            : undefined
        }
        size="sm"
        footer={
          <>
            <Button
              variant="secondary"
              onClick={() => setOwnerTarget(null)}
              disabled={ownerBusy}
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="primary"
              loading={ownerBusy}
              onClick={() => void saveOwner()}
            >
              {ownerIsTransfer
                ? ownerConfirming
                  ? t('sshConfig.ownerTransferConfirm', { to: ownerNext })
                  : t('sshConfig.ownerTransferStart', { to: ownerNext })
                : t('common.save')}
            </Button>
          </>
        }
      >
        <UserSelect
          label={t('sshConfig.ownerField')}
          hint={t('sshConfig.ownerHint')}
          value={ownerValue}
          onChange={(next) => {
            setOwnerValue(next);
            setOwnerConfirming(false);
          }}
        />
        <Input
          label={t('sshConfig.ownerReason')}
          hint={t('sshConfig.ownerReasonHint')}
          placeholder={t('sshConfig.ownerReasonPlaceholder')}
          value={ownerReason}
          maxLength={120}
          onChange={(e) => setOwnerReason(e.target.value)}
        />
        {ownerIsTransfer ? (
          <Notice
            tone={ownerConfirming ? 'danger' : 'warning'}
            title={t('sshConfig.ownerTransferTitle', {
              from: ownerCurrent,
              to: ownerNext,
            })}
          >
            {ownerConfirming
              ? t('sshConfig.ownerTransferArmed', { from: ownerCurrent, to: ownerNext })
              : t('sshConfig.ownerTransferBody', { from: ownerCurrent, to: ownerNext })}
          </Notice>
        ) : null}
      </Modal>

      {/* 添加 / 编辑主机 */}
      {hostDraft ? (
        <Modal
          open
          onClose={() => {
            setHostDraft(null);
            setEditingHost(null);
          }}
          title={
            editingHost
              ? t('sshConfig.editHostTitle', { name: editingHost.name })
              : t('sshConfig.addHostTitle')
          }
          description={t('sshConfig.hostModalDesc')}
          footer={
            <>
              <Button
                variant="ghost"
                onClick={() => {
                  setHostDraft(null);
                  setEditingHost(null);
                }}
                disabled={busy}
              >
                {t('common.cancel')}
              </Button>
              <Button variant="primary" loading={busy} onClick={() => void saveHost()}>
                {t('common.save')}
              </Button>
            </>
          }
        >
          <div className="sshs-grid2">
            <Field label={t('common.name')} hint={t('sshConfig.nameHint')}>
              <Input
                value={String(hostDraft.name ?? '')}
                onChange={(e) => setHostDraft({ ...hostDraft, name: e.target.value })}
                placeholder="pve-1"
              />
            </Field>
            <Field label={t('sshConfig.fieldHost')} required>
              <Input
                value={String(hostDraft.host ?? '')}
                onChange={(e) => setHostDraft({ ...hostDraft, host: e.target.value })}
                placeholder="10.0.0.10"
                mono
              />
            </Field>
            <Field label={t('sshConfig.fieldPort')}>
              <Input
                type="number"
                min={1}
                max={65535}
                value={Number(hostDraft.port ?? 22)}
                onChange={(e) =>
                  setHostDraft({ ...hostDraft, port: Number(e.target.value) })
                }
              />
            </Field>
            <Field
              label={t('sshConfig.fieldGuest')}
              hint={
                editingHost?.origin === 'panel'
                  ? t('sshConfig.bindGuestPanelHint')
                  : t('sshConfig.bindGuestHint')
              }
            >
              <Select
                value={guestValue}
                onChange={(e) => bindGuest(e.target.value)}
                options={guestOptions}
                disabled={editingHost?.origin === 'panel' || vmsQuery.isLoading}
                searchable
              />
            </Field>
            <Field label={t('sshConfig.fieldUser')} required>
              <Input
                value={String(hostDraft.username ?? '')}
                onChange={(e) => setHostDraft({ ...hostDraft, username: e.target.value })}
                placeholder="root"
                mono
              />
            </Field>
            <Field label={t('sshConfig.fieldAuth')}>
              <Select
                value={String(hostDraft.auth_type ?? 'key')}
                onChange={(e) => setHostDraft({ ...hostDraft, auth_type: e.target.value })}
                options={[
                  { label: t('sshConfig.authKey'), value: 'key' },
                  { label: t('sshConfig.authPassword'), value: 'password' },
                ]}
              />
            </Field>
            <Field label={t('sshConfig.colLogSource')}>
              <Select
                value={String(hostDraft.log_source ?? 'auto')}
                onChange={(e) => setHostDraft({ ...hostDraft, log_source: e.target.value })}
                options={LOG_SOURCES.map((item) => ({
                  label: t(item.label),
                  value: item.value,
                }))}
              />
            </Field>
          </div>

          <Field
            label={
              hostDraft.auth_type === 'password'
                ? t('sshConfig.fieldPassword')
                : t('sshConfig.fieldPrivateKey')
            }
            required={!editingHost}
            hint={editingHost ? t('sshConfig.secretHint') : undefined}
          >
            <Input
              type={hostDraft.auth_type === 'password' ? 'password' : undefined}
              value={String(hostDraft.secret ?? '')}
              onChange={(e) => setHostDraft({ ...hostDraft, secret: e.target.value })}
              placeholder={
                hostDraft.auth_type === 'password'
                  ? '••••••••'
                  : '-----BEGIN OPENSSH PRIVATE KEY-----'
              }
              mono
            />
          </Field>

          <div className="form-row">
            <Switch
              checked={Boolean(hostDraft.use_sudo)}
              onChange={(v) => setHostDraft({ ...hostDraft, use_sudo: v })}
              label={t('sshConfig.sudoSwitch')}
              hint={t('sshConfig.sudoSwitchHint')}
            />
            <Switch
              checked={Boolean(hostDraft.enabled ?? true)}
              onChange={(v) => setHostDraft({ ...hostDraft, enabled: v })}
              label={t('sshConfig.enabledSwitch')}
            />
          </div>

          <Notice tone="info">{t('sshConfig.firstConnectNotice')}</Notice>
        </Modal>
      ) : null}

      <ConfirmDialog
        open={Boolean(deleteHost)}
        title={t('sshConfig.removeHostTitle')}
        message={t('sshConfig.removeHostMessage', { name: deleteHost?.name ?? '' })}
        danger
        loading={busy}
        onCancel={() => setDeleteHost(null)}
        onConfirm={() => void removeHost()}
      />

      <ConfirmDialog
        open={Boolean(retrustTarget)}
        title={t('sshConfig.retrustTitle', { name: retrustTarget?.name ?? '' })}
        message={t('sshConfig.retrustMessage', { name: retrustTarget?.name ?? '' })}
        danger
        loading={busy}
        confirmText={t('sshConfig.retrustConfirm')}
        onCancel={() => setRetrustTarget(null)}
        onConfirm={() => {
          if (retrustTarget) void trustHost(retrustTarget, true);
        }}
      >
        {retrustTarget ? (
          <div className="fp-compare">
            <div className="fp-compare-row">
              <span className="fp-compare-label">
                {t('sshConfig.fingerprintRecorded')}
              </span>
              <span className="fp-compare-value mono">
                {mismatch[retrustTarget.id]?.expected || retrustTarget.known_host || '—'}
              </span>
            </div>
            <div className="fp-compare-row">
              <span className="fp-compare-label">
                {t('sshConfig.fingerprintActual')}
              </span>
              <span className="fp-compare-value mono">
                {mismatch[retrustTarget.id]?.actual || '—'}
              </span>
            </div>
          </div>
        ) : null}
      </ConfirmDialog>
    </PageShell>
  );
}

/* -------------------------------------------------------------- 告警策略 */
function PolicyPanel({
  policy,
  loading = false,
  forbidden = false,
  onRetry,
  canManage,
  onSave,
}: {
  policy: SshPolicy | null;
  loading?: boolean;
  forbidden?: boolean;
  onRetry?: () => void;
  canManage: boolean;
  onSave: (next: SshPolicy) => Promise<void>;
}) {
  const t = useT();
  const [draft, setDraft] = useState<SshPolicy | null>(null);
  const [busy, setBusy] = useState(false);
  const value = policy ? draft ?? policy : null;
  const dirty =
    Boolean(draft && policy) && JSON.stringify(draft) !== JSON.stringify(policy);

  const save = async () => {
    if (!draft) return;
    setBusy(true);
    try {
      await onSave(draft);
      setDraft(null);
    } catch {
      /* 失败时保留草稿，方便直接重试 */
    } finally {
      setBusy(false);
    }
  };

  return (
    <section
      className="sshs-panel"
      id="sshcfg-alert-panel"
      aria-labelledby="sshcfg-alert-title"
    >
      <div className="sshs-panel-head">
        <h2 className="sshs-panel-title" id="sshcfg-alert-title">
          {t('sshConfig.alertingSection')}
        </h2>
        {value ? (
          <span className={`sshs-state${value.enabled ? ' is-ok' : ' is-off'}`}>
            <span className="sshs-state-dot" aria-hidden="true" />
            {value.enabled ? t('sshConfig.ovOn') : t('sshConfig.ovOff')}
          </span>
        ) : null}
        <span className="sshs-panel-note">{t('sshConfig.alertingSectionHint')}</span>
        {!canManage ? <span className="sshs-muted">{t('sshConfig.readOnly')}</span> : null}
      </div>

      {!value ? (
        <div className="sshs-panel-body">
          {loading ? (
            <p className="sshs-loading">{t('common.loading')}</p>
          ) : forbidden ? (
            <Notice
              tone="info"
              title={t('sshConfig.policyForbidden')}
            >
              {t('sshConfig.policyForbiddenHint')}
            </Notice>
          ) : (
            <Notice
              tone="warning"
              title={t('sshConfig.policyUnavailable')}
              action={
                onRetry ? (
                  <Button size="sm" variant="secondary" onClick={onRetry}>
                    {t('common.retry')}
                  </Button>
                ) : undefined
              }
            >
              {t('sshConfig.policyUnavailableHint')}
            </Notice>
          )}
        </div>
      ) : (
        <div className="sshs-panel-body">
          <div className="sshs-policy">
            <div className="sshs-policy-cell">
              <div className="sshs-policy-head">
                <span className="sshs-policy-title">
                  {t('sshConfig.policyToggleBand')}
                </span>
                <span className="sshs-policy-note" title={t('sshConfig.policySubtitle')}>
                  {value.enabled
                    ? t('sshConfig.policySummary', {
                        n: value.max_failures,
                        hours: value.window_hours,
                        cooldown: value.cooldown_minutes,
                      })
                    : t('sshConfig.policySummaryOff')}
                </span>
              </div>
              <div className="sshs-switchlist">
                <Switch
                  checked={value.enabled}
                  disabled={!canManage}
                  onChange={(v) => setDraft({ ...value, enabled: v })}
                  label={t('sshConfig.policyEnabled')}
                  hint={t('sshConfig.policyEnabledHint')}
                />
                <Switch
                  checked={value.alert_unknown_ip}
                  disabled={!canManage}
                  onChange={(v) => setDraft({ ...value, alert_unknown_ip: v })}
                  label={t('sshConfig.policyUnknownIp')}
                  hint={t('sshConfig.policyUnknownIpHint')}
                />
              </div>
            </div>

            <div className="sshs-policy-cell">
              <div className="sshs-policy-head">
                <span className="sshs-policy-title">
                  {t('sshConfig.policyThresholdBand')}
                </span>
                <span className="sshs-policy-note">{t('sshConfig.policySubtitle')}</span>
              </div>
              <div className="sshs-grid3">
                <Field label={t('sshConfig.maxFailures')} required>
                  <Input
                    type="number"
                    min={1}
                    max={10000}
                    aria-label={t('sshConfig.maxFailures')}
                    value={value.max_failures}
                    disabled={!canManage}
                    onChange={(event) =>
                      setDraft({ ...value, max_failures: Number(event.target.value) })
                    }
                  />
                </Field>
                <Field label={t('sshConfig.windowHours')} hint={t('sshConfig.windowHint')}>
                  <Input
                    type="number"
                    min={1}
                    max={168}
                    aria-label={t('sshConfig.windowHours')}
                    value={value.window_hours}
                    disabled={!canManage}
                    onChange={(event) =>
                      setDraft({ ...value, window_hours: Number(event.target.value) })
                    }
                  />
                </Field>
                <Field label={t('sshConfig.cooldown')}>
                  <Input
                    type="number"
                    min={1}
                    max={1440}
                    aria-label={t('sshConfig.cooldown')}
                    value={value.cooldown_minutes}
                    disabled={!canManage}
                    onChange={(event) =>
                      setDraft({ ...value, cooldown_minutes: Number(event.target.value) })
                    }
                  />
                </Field>
              </div>
            </div>

            <div className="sshs-policy-cell">
              <div className="sshs-policy-head">
                <span className="sshs-policy-title">
                  {t('sshConfig.policyNotifyBand')}
                </span>
              </div>
              <div className="sshs-grid2">
                <Field label={t('sshConfig.notifyUser')} hint={t('sshConfig.notifyUserHint')}>
                  <Input
                    value={value.notify_user}
                    aria-label={t('sshConfig.notifyUser')}
                    disabled={!canManage}
                    onChange={(event) =>
                      setDraft({ ...value, notify_user: event.target.value })
                    }
                    placeholder={t('sshConfig.notifyUserPlaceholder')}
                  />
                </Field>
                <Field label={t('sshConfig.ignoreIps')} hint={t('sshConfig.ignoreIpsHint')}>
                  <Input
                    value={value.ignore_ips}
                    aria-label={t('sshConfig.ignoreIps')}
                    disabled={!canManage}
                    onChange={(event) =>
                      setDraft({ ...value, ignore_ips: event.target.value })
                    }
                    placeholder="10.0.0.1,10.0.0.2"
                    mono
                  />
                </Field>
              </div>
              <p className="sshs-note">{t('sshConfig.remoteNotice')}</p>
            </div>
          </div>

          {canManage ? (
            <div className="sshs-policy-foot">
              <span className="sshs-note">
                {dirty ? (
                  <span className="sshs-dirty">{t('sshConfig.dirtyHint')}</span>
                ) : (
                  t('sshConfig.saveHint')
                )}
              </span>
              <span className="sshs-card-tools">
                {dirty ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => setDraft(null)}
                  >
                    {t('sshConfig.revert')}
                  </Button>
                ) : null}
                <Button
                  size="sm"
                  variant="primary"
                  loading={busy}
                  disabled={!dirty}
                  title={
                    dirty ? t('sshConfig.savePolicyTitle') : t('sshConfig.nothingToSave')
                  }
                  onClick={() => void save()}
                >
                  {t('sshConfig.savePolicy')}
                </Button>
              </span>
            </div>
          ) : null}
        </div>
      )}
    </section>
  );
}
