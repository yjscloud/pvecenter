/* ==========================================================================
   pvecenter — 内网穿透 / frpc 客户端子页面
   --------------------------------------------------------------------------
   服务端配置单独一页（见 FrpServers.tsx，可配多台 frps）；本页负责：
   · 每台服务端的 frpc 进程状态与启停；
   · 穿透规则（每条选择自己连哪台服务端，按 username 归属）；
   · 用户授权与运行日志。
   每台 frps 各自一份 frpc.toml / 日志 / PID（见后端 frp._server_paths）。
   ========================================================================== */

import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
} from "react";
import { Link } from "react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { frpApi } from "../api/endpoints";
import { errorMessage } from "../api/client";
import { PageShell } from "../components/Layout";
import { FrpModuleNav } from "../components/FrpModuleNav";
import { Button, IconButton } from "../components/ui/Button";
import { Notice } from "../components/ui/EmptyState";
import { Input, Select, Switch } from "../components/ui/Input";
import { TargetSelect, type TargetChoice } from "../components/ui/TargetSelect";
import { Modal } from "../components/ui/Modal";
import { useConfirm } from "../components/ui/ConfirmDialog";
import {
  IconNetwork,
  /* 页面标题用与侧边栏同一枚隧道字形：同一个功能在导航与页头是同一个标志 */
  IconFrp,
  IconPlay,
  IconStop,
  IconPause,
  IconPlus,
  IconTrash,
  IconRefresh,
  IconDownload,
  IconCopy,
  IconCheck,
  IconChevronDown,
  IconUsers,
  IconLayers,
  IconTerminal,
  IconShield,
  IconSettings,
  IconInfo,
  IconFlow,
} from "../components/Icons";
import type {
  FrpGrant,
  FrpPolicy,
  FrpRule,
  FrpRuleInput,
  FrpRulePatch,
  FrpServer,
} from "../api/types";
import { useAuth } from "../hooks/useAuth";
import { PagerBar, usePaged } from "../hooks/usePaged";
import { useRefreshInterval } from "../hooks/useRefreshInterval";
import { useToast } from "../hooks/useToast";
import { UnsavedChangesDialog, useUnsavedChanges } from "../hooks/useUnsavedChanges";
import { useT } from "../i18n";
import { copyText } from "../utils/clipboard";
import { formatDateTime } from "../utils/format";
import "../styles/frp.css";

export function FrpClient() {
  const t = useT();
  const { isAdmin, hasPermission } = useAuth();
  const canManage = hasPermission("settings.manage");
  const refresh = useRefreshInterval();
  /* 子页签上的计数：服务端配了几台，进这一页就能看见（与 SSH 模块页一致） */
  const serversQuery = useQuery({
    queryKey: ["frp", "servers"],
    queryFn: frpApi.servers.list,
    refetchInterval: refresh,
  });
  const serverCount = serversQuery.data?.servers.length ?? 0;

  return (
    <PageShell
      title={
        <>
          <IconFrp size={20} />
          {t('frp.title')}
        </>
      }
      subtitle={t('frp.subtitle')}
      actions={<HeaderActions />}
      className="frp-page"
    >
      <FrpModuleNav
        active="client"
        side={
          <span className="frp-nav-note">
            {t('frp.navServerCount', { n: serverCount })}
          </span>
        }
      />
      <div className="frp-stack">
        {/* 运行概况与用户授权同处一屏：概况回答「隧道现在怎么样」，授权回答
            「谁能连哪台节点」，是管理员每天都要对看的两个视角。 */}
        <div className={`frp-duo${canManage ? '' : ' is-solo'}`}>
          <StatusSection />
          {canManage ? <GrantsSection /> : null}
        </div>
        <RulesSection />
        {/* frpc 进程日志**仅超级管理员**可见：日志里带着 frps 地址、连接失败的真实
            原因和每条代理的起停顺序，普通用户需要的信息（我这条隧道通不通）在规则
            列表与生效配置里已经足够。后端 /api/frp/logs 同样是 require_admin，
            这里不渲染分区，顺带省掉一个必然 403 的轮询。 */}
        {isAdmin ? <LogSection /> : null}
      </div>
    </PageShell>
  );
}

/* ---------------------------------------------------------------------------
   页头右侧动作：手动启停 frpc
   --------------------------------------------------------------------------- */
function HeaderActions() {
  const t = useT();
  const { hasPermission } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  /* 轮询间隔跟「设置 → 面板设置 → 数据刷新间隔」走（见 useRefreshInterval） */
  const refresh = useRefreshInterval();
  const [busy, setBusy] = useState(false);

  const statusQuery = useQuery({
    queryKey: ["frp", "status"],
    queryFn: frpApi.status,
    refetchInterval: refresh,
  });
  const running = statusQuery.data?.running ?? false;
  const hasServers = (statusQuery.data?.servers?.length ?? 0) > 0;
  const canManage = hasPermission("settings.manage");
  const blockedHint = !canManage
    ? t('frp.noPermissionDetail')
    : !running && !hasServers
      ? t('frp.noServerToPick')
      : undefined;

  return (
    <>
      {/* 禁用的 <button> 不触发鼠标事件，直接挂在按钮上的 title 不会显示；
          套一层 span 承接悬停，普通用户才能看到「为什么点不动」 */}
      <span className="frp-header-action" title={blockedHint}>
        <Button
          variant={running ? "danger" : "primary"}
          icon={running ? <IconStop size={15} /> : <IconPlay size={15} />}
          loading={busy}
          disabled={!canManage || statusQuery.isLoading || (!running && !hasServers)}
          aria-describedby={canManage ? undefined : "frp-start-permission"}
          onClick={async () => {
            if (!canManage) {
              toast.error(t('frp.noPermission'), t('frp.noPermissionDetail'));
              return;
            }
            setBusy(true);
            try {
              if (running) {
                await frpApi.server.stop();
                toast.success(t('frp.stopped'), t('frp.stoppedDetail'));
              } else {
                await frpApi.server.start();
                toast.success(t('frp.started'));
              }
              void qc.invalidateQueries({ queryKey: ["frp"] });
            } catch (err) {
              toast.error(t('common.opFailed'), errorMessage(err));
            } finally {
              setBusy(false);
            }
          }}
        >
          {/* 点击后按钮只是转圈，文字仍写着「启动穿透」；补上进行时文案，
              用户才知道请求已经发出、正在等 frpc 起来 */}
          {busy
            ? running
              ? t('frp.stopping')
              : t('frp.starting')
            : running
              ? t('frp.stopTunnel')
              : t('frp.startTunnel')}
        </Button>
      </span>
      {canManage ? null : (
        <span id="frp-start-permission" className="sr-only">
          {t('frp.noPermissionDetail')}
        </span>
      )}
    </>
  );
}

/* ---------------------------------------------------------------------------
   分区标题：整页共用一套，标题、补充值、说明、右侧操作四件事的位置固定
   ---------------------------------------------------------------------------
   可折叠的分区（目前只有「frps 服务端」）把标题本身做成开关：点标题就能收放，
   不需要再为它单独放一个「展开 / 收起」按钮。 */
function SectionHead({
  icon,
  title,
  meta,
  desc,
  actions,
  expanded,
  onToggle,
}: {
  /** 分区标志：与正文标题同高，让「这是哪一段」一眼可辨 */
  icon?: ReactNode;
  title: ReactNode;
  /** 标题右侧的补充值：计数、当前地址之类的「读一眼」信息 */
  meta?: ReactNode;
  desc?: ReactNode;
  actions?: ReactNode;
  expanded?: boolean;
  onToggle?: () => void;
}) {
  return (
    <div className="frp-board-head">
      <div className="frp-board-heading">
        <h2 className="frp-board-title">
          {icon ? (
            <span className="frp-board-icon" aria-hidden="true">
              {icon}
            </span>
          ) : null}
          {onToggle ? (
            <button
              type="button"
              className="frp-board-toggle"
              aria-expanded={expanded}
              onClick={onToggle}
            >
              <span className="frp-chevron" aria-hidden="true">
                <IconChevronDown size={15} />
              </span>
              {title}
            </button>
          ) : (
            title
          )}
          {meta ? <span className="frp-meta">{meta}</span> : null}
        </h2>
        {desc ? <p className="frp-board-desc">{desc}</p> : null}
      </div>
      {actions ? <div className="frp-board-actions">{actions}</div> : null}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   一、运行状态：这台机器上的 frpc 现在在做什么
   ---------------------------------------------------------------------------
   进程 / 版本 / 连接目标 / 公网入口 / 端口占用 / 规则数 —— 六项都是「一眼读数」，
   所以做成一条读数带：标签在上、值在下，格与格之间一条细线，不再各挂一枚徽章。
   --------------------------------------------------------------------------- */
function StatusSection() {
  const t = useT();
  const { hasPermission } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  const refresh = useRefreshInterval();
  const statusQuery = useQuery({
    queryKey: ["frp", "status"],
    queryFn: frpApi.status,
    refetchInterval: refresh,
  });
  const policyQuery = useQuery({
    queryKey: ["frp", "policy"],
    queryFn: () => frpApi.policy(),
    refetchInterval: refresh,
  });

  const available = statusQuery.data?.available ?? false;
  /* 装的是哪一版，取自二进制本身（后端跑一次 frpc -v 并缓存） */
  const version = (statusQuery.data?.version ?? "").trim();
  /* 已加载 = 各台 frpc 当前配置里真正渲染出来的代理数（失效规则不算），
     和规则列表的条数可能不同，所以单独取 status.proxy_count */
  const loadedCount = statusQuery.data?.proxy_count ?? 0;
  const serverRows = statusQuery.data?.servers ?? [];
  const canManage = hasPermission("settings.manage");
  const autoRestart = statusQuery.data?.auto_restart ?? false;
  const [busyId, setBusyId] = useState("");

  const portMin = policyQuery.data?.remote_port_min ?? 0;
  const portMax = policyQuery.data?.remote_port_max ?? 0;
  /* 端口占用取全局口径（后端按「服务端 + 端口」逐台累加）：只看单台的话，
     两台各占 40000 会被并成 1 个端口，多服务端下这个读数就永远偏小 */
  const portUsage = policyQuery.data?.port_usage;
  const usedPorts =
    portUsage?.used ?? policyQuery.data?.used_remote_ports.length ?? 0;
  const usedCapacity = portUsage?.capacity ?? 0;
  const capacityServers = portUsage?.servers ?? 0;
  /* 区间容量按台数倍增（每台区间一致），所以多台时要把台数写出来，
     否则「2 / 20004」看着像区间算错了 */
  const portCapacity =
    usedCapacity > 0
      ? usedCapacity
      : portMin && portMax
        ? portMax - portMin + 1
        : 0;
  const runningPeers = serverRows.filter((row) => row.running).length;
  const serversTotal = serverRows.length;
  /* 页头状态按逐台结果算，而不是用接口顶层的 running —— 那是「任意一台在跑」
     （见 backend 的 _status_payload），拿它当页头状态会把「另一台已经停了」
     盖成一片绿色。全部 / 部分 / 全停才算说清了现在怎么样。 */
  const allRunning = serversTotal > 0 && runningPeers === serversTotal;
  const anyRunning = runningPeers > 0;
  const stoppedNames = serverRows
    .filter((row) => !row.running)
    .map((row) => row.name);
  const publicHost = policyQuery.data?.public_host ?? "";

  return (
    <section className="frp-block frp-overview">
      <SectionHead
        icon={<IconNetwork size={16} />}
        title={t('frp.overviewTitle')}
        desc={t('frp.overviewDesc')}
        actions={
          canManage ? (
            <Link className="frp-text-link" to="/frp/servers">
              {t('frp.goServers')}
            </Link>
          ) : undefined
        }
      />

      <div className="frp-overview-body">
        <div
          className={`frp-hero${
            allRunning ? ' is-on' : anyRunning ? ' is-partial' : ''
          }`}
        >
          <span className="frp-hero-mark" aria-hidden="true">
            <IconNetwork size={21} />
          </span>
          <div className="frp-hero-body">
            <div className="frp-hero-top">
              <span
                className={`frp-state ${
                  allRunning ? 'is-on' : anyRunning ? 'is-partial' : 'is-off'
                }`}
                role="status"
                aria-live="polite"
              >
                <span className="frp-dot" aria-hidden="true" />
                {allRunning
                  ? t('frp.running')
                  : anyRunning
                    ? t('frp.statePartial')
                    : t('frp.stoppedState')}
              </span>
            </div>
            {/* 连接目标：一台时就是「连的是它」；多台时逐台列出，每台带自己的
                状态 —— 停掉的那台不能被另一台在跑盖掉 */}
            <div className="frp-hero-target">
              {serversTotal === 0 ? (
                <span className="frp-hero-idle">{t('frp.notConfigured')}</span>
              ) : serversTotal === 1 ? (
                serverRows[0].running ? (
                  <>
                    <span>{t('frp.statTarget')}</span>
                    <strong>{serverRows[0].name}</strong>
                    {serverRows[0].server_addr ? (
                      <code>
                        {`${serverRows[0].server_addr}:${serverRows[0].server_port}`}
                      </code>
                    ) : null}
                  </>
                ) : (
                  <span className="frp-hero-idle">{t('frp.stoppedState')}</span>
                )
              ) : (
                <>
                  <span>{t('frp.statTargetCount', { n: serversTotal })}</span>
                  <ul className="frp-targets">
                    {serverRows.map((row) => (
                      <li
                        key={row.id}
                        className={`frp-target${row.running ? ' is-on' : ''}`}
                        title={
                          row.server_addr
                            ? `${row.name} · ${row.server_addr}:${row.server_port}`
                            : row.name
                        }
                      >
                        <span className="frp-dot" aria-hidden="true" />
                        <strong>{row.name}</strong>
                        {row.server_addr ? (
                          <code>{`${row.server_addr}:${row.server_port}`}</code>
                        ) : null}
                        {/* 在跑的那台用圆点表示就够了；停掉的一定要写出字来，
                            否则只能靠颜色分辨 */}
                        <span
                          className={row.running ? 'sr-only' : 'frp-target-state'}
                        >
                          {row.running
                            ? t('frp.running')
                            : t('frp.stoppedState')}
                        </span>
                      </li>
                    ))}
                  </ul>
                </>
              )}
            </div>
            {!available ? null : serversTotal === 0 ? (
              <p className="frp-hero-hint">
                {t('frp.noServerGuide')}{' '}
                {canManage ? <Link to="/frp/servers">{t('frp.goServers')}</Link> : null}
              </p>
            ) : allRunning ? null : anyRunning ? (
              <p className="frp-hero-hint">
                {t('frp.partialHint', {
                  names: stoppedNames.join(t('common.listSeparator')),
                })}
              </p>
            ) : (
              <p className="frp-hero-hint">{t('frp.stoppedGuide')}</p>
            )}
          </div>
        </div>

        <div className="frp-kpis">
          <Kpi
            label={t('frp.statServers')}
            value={t('frp.serverCount', { n: serversTotal })}
            sub={`${runningPeers} ${t('frp.running')}`}
          />
          <Kpi
            label={t('frp.statRules')}
            value={t('frp.ruleCount', { n: loadedCount })}
          />
          <Kpi
            label={t('frp.statPublicAddr')}
            value={publicHost || '—'}
            mono
            muted={!publicHost}
          />
          <Kpi
            label={t('frp.statPortUsage')}
            value={portCapacity ? `${usedPorts} / ${portCapacity}` : '—'}
            mono
            sub={
              portCapacity
                ? capacityServers > 1
                  ? t('frp.portUsageRangeMulti', {
                      min: portMin,
                      max: portMax,
                      n: capacityServers,
                    })
                  : `${portMin}–${portMax}`
                : undefined
            }
          />
          <Kpi
            label={t('frp.statVersion')}
            value={
              available
                ? version
                  ? `v${version}`
                  : t('frp.installed')
                : t('frp.notInstalled')
            }
            mono={Boolean(version)}
            text={!version}
            tone={available ? undefined : 'warning'}
          />
          {policyQuery.data ? (
            <Kpi
              label={t('frp.statPolicy')}
              value={
                policyQuery.data.block_panel_subnet
                  ? t('frp.policyBlockPanelOn')
                  : t('frp.policyBlockPanelOff')
              }
              text
              tone={policyQuery.data.block_panel_subnet ? undefined : 'warning'}
            />
          ) : null}
        </div>

        {!available ? (
          <div className="frp-overview-notice">
            <Notice tone="warning" title={t('frp.notInstalledTitle')}>
              <div>{t('frp.notInstalledBody')}</div>
              {canManage ? (
                <>
                  <div className="frp-notice-next">{t('frp.installNextStep')}</div>
                  <Button
                    variant="primary"
                    size="sm"
                    icon={<IconDownload size={14} />}
                    loading={busyId === "install"}
                    onClick={async () => {
                      setBusyId("install");
                      try {
                        const res = await frpApi.server.install();
                        toast.success(t('frp.installDone'), res.binary);
                        void qc.invalidateQueries({ queryKey: ["frp"] });
                      } catch (err) {
                        toast.error(t('frp.installFailed'), errorMessage(err));
                      } finally {
                        setBusyId("");
                      }
                    }}
                  >
                    {t('frp.installBtn')}
                  </Button>
                </>
              ) : null}
            </Notice>
          </div>
        ) : null}

        {canManage ? (
          <div className="frp-switch-row">
            <div className="frp-switch-main">
              <Switch
                checked={autoRestart}
                disabled={busyId !== "" || statusQuery.isLoading || !available}
                ariaLabel={t('frp.autoRestartAria')}
                onChange={async (next) => {
                  setBusyId("auto");
                  try {
                    const res = await frpApi.server.autoRestart(next);
                    if (res.start_error) {
                      toast.warning(
                        t('frp.autoRestartOn'),
                        t('frp.autoRestartStartFailed', { error: res.start_error }),
                      );
                    } else if (res.started && res.started.length) {
                      toast.success(t('frp.autoRestartOn'), t('frp.autoRestartStarted'));
                    } else {
                      toast.success(
                        next ? t('frp.autoRestartOn') : t('frp.autoRestartOff'),
                        next ? t('frp.autoRestartOnDetail') : undefined,
                      );
                    }
                    void qc.invalidateQueries({ queryKey: ["frp"] });
                  } catch (err) {
                    toast.error(t('common.opFailed'), errorMessage(err));
                  } finally {
                    setBusyId("");
                  }
                }}
              />
              <div className="frp-switch-text">
                <span className="frp-switch-label">{t('frp.autoRestartLabel')}</span>
                <p className="frp-switch-hint">{t('frp.autoRestartHint')}</p>
              </div>
            </div>
          </div>
        ) : null}
      </div>
    </section>
  );
}

/** 读数格：标签在上，数值在中，补充说明在下。 */
function Kpi({
  label,
  value,
  sub,
  mono = false,
  text = false,
  muted = false,
  tone,
}: {
  label: ReactNode;
  value: ReactNode;
  sub?: ReactNode;
  mono?: boolean;
  /** 文字型读数（策略名之类）：字号降一档，避免比数字更抢眼 */
  text?: boolean;
  muted?: boolean;
  tone?: 'warning';
}) {
  const classes = [
    'frp-kpi',
    mono ? 'is-mono' : '',
    text ? 'is-text' : '',
    muted ? 'is-muted' : '',
    tone === 'warning' ? 'is-warning' : '',
  ]
    .filter(Boolean)
    .join(' ');
  return (
    <div className={classes}>
      <span className="frp-kpi-label">{label}</span>
      <span className="frp-kpi-value">{value}</span>
      {sub ? <span className="frp-kpi-sub">{sub}</span> : null}
    </div>
  );
}

const EMPTY_RULE: FrpRuleInput = {
  name: "tunnel",
  type: "tcp",
  local_ip: "",
  local_port: 8080,
  remote_port: 40000,
};

/** 拼「公网地址:端口」。IPv6 必须加方括号，否则 host:port 会被当成别的东西。 */
function endpoint(host: string, port: number): string {
  const text = (host || "").trim();
  if (!text) return "";
  const hostPart = text.startsWith("[") || !text.includes(":") ? text : `[${text}]`;
  return `${hostPart}:${port}`;
}

function RulesSection() {
  const t = useT();
  const { hasPermission } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  const canManage = hasPermission("frp.manage");
  /** 策略类设置（面板网段拦截）与规则增删是两种权限：前者 settings.manage */
  const canAdmin = hasPermission("settings.manage");
  const refresh = useRefreshInterval();
  /** 新建规则走弹窗，填完再保存 —— 避免先落库一条空规则再反复重启 frpc */
  const [creating, setCreating] = useState(false);
  const [blockBusy, setBlockBusy] = useState(false);
  /** 存量规则补关联（管理员动作，逐人解析 PVE 地址，可能慢一点） */
  const [relinking, setRelinking] = useState(false);
  const [confirmEl, confirm] = useConfirm();

  const listQuery = useQuery({
    queryKey: ["frp", "rules"],
    queryFn: frpApi.rules.list,
    refetchInterval: refresh,
  });
  const effectiveQuery = useQuery({
    queryKey: ["frp", "effective"],
    queryFn: frpApi.effective,
    refetchInterval: refresh,
  });
  /* 策略快照：允许的目标 / 端口区间 / 已占用端口。
     刻意**不轮询** —— 算一次要逐条连接读 PVE 的客户机清单，按页面刷新间隔
     反复跑等于把 PVE 当数据库用。它只在进入页面（且已过期）与规则增删改后
     （invalidateQueries）重新取一次，足够跟上「新建虚机 / 别人占了端口」。 */
  const policyQuery = useQuery({
    queryKey: ["frp", "policy"],
    queryFn: () => frpApi.policy(),
    staleTime: 60_000,
  });
  const policy = policyQuery.data;
  /* 规则列表自带已配置的服务端清单：新建弹窗只能从这里选，不能手输 id。 */
  const servers = listQuery.data?.servers ?? [];
  /* 用户访问穿透服务的地址（public_host:remote_port）：多服务端下每台不同，
     逐条规则自带 public_host；这一份只在「列表接口还没到」时兜底。 */
  const fallbackHost = listQuery.data?.public_host || policy?.public_host || "";

  const rules = listQuery.data?.rules ?? [];
  const isAdmin = listQuery.data?.is_admin ?? false;
  const ownUsername = listQuery.data?.own_username ?? "";
  /* 公网入口按规则各自的服务端算；列表还没到时拿策略接口的地址兜底 */
  const hasPublicHost = rules.length
    ? rules.some((r) => Boolean(r.public_host))
    : Boolean(fallbackHost);

  /* 当前生效（合并后）的代理名集合 —— 用于标记「已生效 / 未应用」。
     比的是**渲染名**（proxy_name，带归属前缀），不是规则名：合并后的 frpc
     配置里每条代理都叫 `<用户>_<规则名>`，用规则名永远对不上。 */
  const effectiveNames = useMemo(() => {
    const set = new Set<string>();
    for (const r of effectiveQuery.data?.config.proxies ?? []) set.add(r.name);
    /* 每台服务端各有自己的一份配置：代理名在各自进程里生效，按台取并集 */
    for (const group of effectiveQuery.data?.servers ?? []) {
      for (const r of group.config.proxies ?? []) set.add(r.name);
    }
    return set;
  }, [effectiveQuery.data]);

  const effectiveCount = useMemo(
    () => rules.filter((r) => effectiveNames.has(r.proxy_name ?? r.name)).length,
    [rules, effectiveNames],
  );

  /* 同一个人名下的重名规则。跨用户同名不算问题：渲染时名字带归属前缀
     （alice_tunnel-1 / bob_tunnel-1），所以这里按「用户名 + 规则名」成对去重；
     同人重名则会被自动加序号，提示用户改名是为了让隧道名字可预期。 */
  const dupNames = useMemo(() => {
    const seen = new Set<string>();
    const dups = new Set<string>();
    for (const r of rules) {
      /* 不同服务端允许同名：各自的 frpc 配置互相独立 */
      const key = (r.server_id ?? "") + ":" + r.username + ":" + r.name;
      if (seen.has(key)) dups.add(r.name);
      else seen.add(key);
    }
    return [...dups];
  }, [rules]);

  /* 目标机器已不归规则作者的条数：规则本身还在，只是不进转发配置
     （判定见后端 frp.annotate_rules）。管理员视角是「有多少条被暂停」，
     用户视角是「我的哪几条为什么不通」。 */
  const staleCount = useMemo(() => rules.filter((r) => r.stale).length, [rules]);

  /* 规则会越积越多（每台内网服务一条），和管理员那边其它列表一样分页。
     用统一的分页 hook：页码越界自动夹回最后一页，并提供「每页 N 条」下拉。
     resetKey 取「看的范围」（管理员看全部 / 用户看自己的）—— 这一页没有筛选框，
     换个范围才是真的换了一份列表，那时该回到第 1 页。 */
  const rulePage = usePaged(rules, isAdmin ? 'all' : ownUsername || 'self');

  /* 公网地址列按「最长的那条地址」定宽：整列只有一个宽度，短地址不会缩成
     一小截，每行的地址框都对齐右缘。取**全部规则**而不是当前页 —— 只按当页算
     的话，翻页时列宽会跟着跳一下。先按字符数挑出候选，再由下面的探针量出它的
     实际像素宽度（域名与 IP 混排时字宽不同，不能直接按字符数估）。 */
  const longestEndpoint = useMemo(() => {
    let best = "";
    for (const r of rules) {
      const host = r.public_host || fallbackHost;
      if (!host) continue;
      const text = endpoint(host, r.remote_port);
      if (text.length > best.length) best = text;
    }
    return best;
  }, [rules, fallbackHost]);

  const boardRef = useRef<HTMLDivElement | null>(null);
  const probeRef = useRef<HTMLDivElement | null>(null);
  /* 把量出的宽度写到面板上，表头与每条规则共用同一份 --frp-cols 自然就跟着变。
     用 useLayoutEffect 是为了在首帧绘制前就把宽度定好，避免地址框先缩后跳。 */
  useLayoutEffect(() => {
    const board = boardRef.current;
    const probe = probeRef.current;
    if (!board || !probe || !longestEndpoint) return;
    const apply = () => {
      const width = probe.getBoundingClientRect().width;
      if (width > 0) board.style.setProperty("--frp-public-w", `${Math.ceil(width)}px`);
    };
    apply();
    /* 字体加载完成、或字号随断点变化时，探针宽度会变，跟着重量一次 */
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(apply);
    observer.observe(probe);
    return () => observer.disconnect();
  }, [longestEndpoint]);

  async function create(payload: FrpRuleInput) {
    await frpApi.rules.create(payload);
  }

  /**
   * 给升级前创建的规则补上「指向哪台机器」。
   *
   * 补上之后它们才会被改派复核覆盖；补不上的（拿不到机器地址）逐条返回，
   * 由用户自己把目标改成名下地址。只补空字段，不覆盖已有值。
   */
  async function relink() {
    setRelinking(true);
    try {
      const res = await frpApi.rules.relink();
      const rest = res.unlinked.length
        ? t('frp.relinkUnlinked', { n: res.unlinked.length })
        : undefined;
      if (res.linked) {
        toast.success(t('frp.relinkDone', { n: res.linked }), rest);
      } else if (rest) {
        toast.error(t('frp.relinkNone'), rest);
      } else {
        toast.success(t('frp.relinkNone'));
      }
      void qc.invalidateQueries({ queryKey: ["frp"] });
    } catch (err) {
      toast.error(t('frp.relinkFailed'), errorMessage(err));
    } finally {
      setRelinking(false);
    }
  }

  async function update(id: string, payload: FrpRulePatch) {
    await frpApi.rules.update(id, payload);
  }

  async function remove(id: string) {
    await frpApi.rules.remove(id);
  }

  function nextName(): string {
    const used = new Set(rules.map((r) => r.name));
    for (let i = 1; i <= 999; i += 1) {
      const candidate = `tunnel-${i}`;
      if (!used.has(candidate)) return candidate;
    }
    return `tunnel-${Date.now()}`;
  }

  /** 开关「阻止把穿透目标指向面板所在网段」。关掉会放大攻击面，用 warning
     级 toast 把风险说清楚；失败时重取一次策略，让开关回到真实状态。 */
  async function toggleBlockPanelSubnet(next: boolean) {
    setBlockBusy(true);
    try {
      await frpApi.setBlockPanelSubnet(next);
      await qc.invalidateQueries({ queryKey: ["frp"] });
      if (next) {
        toast.success(t('frp.blockPanelOn'));
      } else {
        toast.warning(t('frp.blockPanelOff'), t('frp.blockPanelOffDetail'));
      }
    } catch (err) {
      toast.error(t('frp.blockPanelToggleFailed'), errorMessage(err));
      void qc.invalidateQueries({ queryKey: ["frp"] });
    } finally {
      setBlockBusy(false);
    }
  }

  return (
    <section className="frp-block is-rules">
      <SectionHead
        icon={<IconLayers size={16} />}
        title={t('frp.rulesTitle')}
        meta={
          rules.length > 0
            ? t('frp.rulesMeta', { n: rules.length, active: effectiveCount })
            : undefined
        }
        desc={
          isAdmin
            ? t('frp.rulesSubtitleAdmin')
            : t('frp.rulesSubtitleUser', { user: ownUsername || t('frp.currentUser') })
        }
        actions={
          canManage || canAdmin ? (
            <>
              {/* 存量规则补关联：只有补上 guest_ref，改派复核才管得到它们 */}
              {canAdmin ? (
                <Button
                  variant="ghost"
                  size="sm"
                  icon={<IconRefresh size={14} />}
                  loading={relinking}
                  title={t('frp.relinkHint')}
                  onClick={() => void relink()}
                >
                  {t('frp.relink')}
                </Button>
              ) : null}
              {canManage ? (
                <Button
                  variant="primary"
                  size="sm"
                  icon={<IconPlus size={14} />}
                  /* 没有服务端可选时新建只会得到一条永远不生效的规则 */
                  disabled={servers.length === 0}
                  title={servers.length === 0 ? t('frp.noServerToPick') : undefined}
                  onClick={() => setCreating(true)}
                >
                  {t('frp.newRule')}
                </Button>
              ) : null}
            </>
          ) : null
        }
      />

      {policy ? (
        canAdmin ? (
          /* 管理员：端口区间与网段拦截是「能建什么样的规则」的前提，
             收进「策略设置」一块独立面板，不与规则行混在一起 */
          <div className="frp-policy-panel">
            <div className="frp-policy-head">
              <span className="frp-policy-head-icon" aria-hidden="true">
                <IconSettings size={13} />
              </span>
              <span className="frp-policy-head-title">{t('frp.policyPanelTitle')}</span>
              <span className="frp-policy-head-chip">{t('frp.policyAdminTarget')}</span>
            </div>
            <div className="frp-policybar">
              <PortRangeEditor policy={policy} />
              <div className="frp-policy-item">
                <div className="frp-policy-line">
                  <span className="frp-policy-label">{t('frp.blockPanelLabel')}</span>
                  <Switch
                    checked={policy.block_panel_subnet ?? true}
                    disabled={blockBusy}
                    ariaLabel={t('frp.blockPanelLabel')}
                    onChange={(next) => void toggleBlockPanelSubnet(next)}
                  />
                </div>
                <p className="frp-policy-hint">{t('frp.blockPanelHint')}</p>
              </div>
            </div>
          </div>
        ) : (
          <ScopeLine policy={policy} />
        )
      ) : null}

      {/* 异常状态合并成一条通栏提醒区：各自单独成块会把规则列表推得太远 */}
      {!hasPublicHost || servers.length === 0 || dupNames.length > 0 || staleCount > 0 ? (
        <div className="frp-notices">
          {servers.length === 0 ? (
            <Notice tone="warning" title={t('frp.noServersTitle')}>
              {isAdmin ? t('frp.noServersAdmin') : t('frp.noServersUser')}
            </Notice>
          ) : null}
          {!hasPublicHost ? (
            <Notice tone="info" title={t('frp.publicNotConfiguredTitle')}>
              {isAdmin
                ? t('frp.publicNotConfiguredAdmin')
                : t('frp.publicNotConfiguredUser')}
            </Notice>
          ) : null}
          {dupNames.length > 0 ? (
            <Notice tone="danger" title={t('frp.dupTitle')}>
              {t('frp.dupBody', {
                names: dupNames.join(t('incident.evidenceSeparator')),
              })}
            </Notice>
          ) : null}
          {/* 目标机器改派 / 收回后规则会自动失效：这条提示就是「你的隧道怎么不通了」
              的答案。机器回到原主人名下会自动恢复，所以措辞是「失效」而不是「出错」。 */}
          {staleCount > 0 ? (
            <Notice tone="warning" title={t('frp.staleBadge')}>
              {isAdmin
                ? t('frp.staleNoticeAdmin', { n: staleCount })
                : t('frp.staleNotice', { n: staleCount })}
            </Notice>
          ) : null}
        </div>
      ) : null}

      {rules.length === 0 ? (
        <div className="frp-rulebox">
          <div className="frp-board-body">
            <div className="frp-empty">
              <span className="frp-empty-icon" aria-hidden="true">
                <IconFlow size={18} />
              </span>
              <div className="frp-empty-text">
                <p className="frp-empty-title">{t('frp.noRulesTitle')}</p>
                <p className="frp-hint">{t('frp.noRules')}</p>
              </div>
              {canManage ? (
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconPlus size={14} />}
                  disabled={servers.length === 0}
                  title={servers.length === 0 ? t('frp.noServerToPick') : undefined}
                  onClick={() => setCreating(true)}
                >
                  {t('frp.newRule')}
                </Button>
              ) : null}
            </div>
          </div>
        </div>
      ) : (
        <>
          <div className={`frp-ruleboard${isAdmin ? ' is-owner' : ''}`} ref={boardRef}>
            {/* 宽度探针：以本页最长的那条地址为内容，量出地址框该有多宽。
                不可见、不占位，只为让整列共用一个宽度 */}
            <div className="frp-copy is-probe" ref={probeRef} aria-hidden="true">
              <span className="frp-copy-text">{longestEndpoint || "0.0.0.0:00000"}</span>
              <span className="frp-copy-sizer" />
            </div>
            {/* 表头：宽屏下每条规则只留值，字段名统一放在这一行 */}
            <div className="frp-rulehead" aria-hidden="true">
              {isAdmin ? (
                <span className="frp-rulehead-owner">{t('frp.colOwner')}</span>
              ) : null}
              <span className="frp-rulehead-name">{t('frp.colName')}</span>
              <span className="frp-rulehead-server">{t('frp.colServer')}</span>
              <span className="frp-rulehead-ip">{t('frp.colLocalIp')}</span>
              <span className="frp-rulehead-lport">{t('frp.colLocalPort')}</span>
              <span className="frp-rulehead-rport">{t('frp.colRemotePort')}</span>
              <span className="frp-rulehead-public">{t('frp.colPublic')}</span>
              <span className="frp-rulehead-created">{t('frp.colCreated')}</span>
              <span className="frp-rulehead-status">{t('common.status')}</span>
              <span className="frp-rulehead-actions" />
            </div>
            <div
              className="frp-rulelist"
              role="list"
              aria-label={t('frp.rulesTableAria')}
            >
              {rulePage.rows.map((r) => (
                <RuleRow
                  key={r.id}
                  rule={r}
                  showOwner={isAdmin}
                  serverName={r.server_name || t('frp.unknownServer')}
                  serverOptions={servers}
                  publicHost={r.public_host || fallbackHost}
                  portMin={policy?.remote_port_min}
                  portMax={policy?.remote_port_max}
                  canManageRow={canManage && (isAdmin || r.username === ownUsername)}
                  isEffective={effectiveNames.has(r.proxy_name ?? r.name)}
                  onUpdate={async (patch) => {
                    try {
                      await update(r.id, { ...patch, server_id: patch.server_id || r.server_id });
                      void qc.invalidateQueries({ queryKey: ["frp"] });
                    } catch (err) {
                      toast.error(t('frp.saveFailed'), errorMessage(err));
                    }
                  }}
                  onSetEnabled={async (enabled) => {
                    try {
                      const res = await frpApi.rules.setEnabled(r.id, enabled);
                      const title = enabled
                        ? t('frp.resumedToast')
                        : t('frp.pausedToast');
                      /* 规则已落库、但 frpc 没重载成功：隧道实际状态还没变，
                         必须说清楚，不能让用户以为已经断开了 */
                      if (res.restart_error) {
                        toast.warning(
                          title,
                          t('frp.reloadFailedDetail', { error: res.restart_error }),
                        );
                      } else {
                        toast.success(title, t('frp.ruleCreatedDetail'));
                      }
                      /* 等列表刷新完再结束行内「切换中」态，避免旧状态先闪回来 */
                      await qc.invalidateQueries({ queryKey: ["frp"] }).catch(() => undefined);
                    } catch (err) {
                      toast.error(
                        enabled ? t('frp.resumeFailed') : t('frp.pauseFailed'),
                        errorMessage(err),
                      );
                    }
                  }}
                  onDelete={async () => {
                    /* 删除即断开公网连接、且没有撤销入口：之前的行内红色图标
                       点一下就没，误触成本太高，先确认一次 */
                    const ok = await confirm({
                      title: t('frp.confirmDeleteTitle'),
                      message: t('frp.confirmDeleteBody', { name: r.name }),
                      danger: true,
                    });
                    if (!ok) return;
                    try {
                      await remove(r.id);
                      void qc.invalidateQueries({ queryKey: ["frp"] });
                      toast.success(t('frp.deleted'));
                    } catch (err) {
                      toast.error(t('frp.deleteFailed'), errorMessage(err));
                    }
                  }}
                />
              ))}
            </div>
            <PagerBar pager={rulePage} />
          </div>
        </>
      )}

      <RuleDialog
        open={creating}
        initialName={nextName()}
        servers={servers}
        policy={policy}
        onClose={() => setCreating(false)}
        onSave={async (payload) => {
          await create(payload);
          void qc.invalidateQueries({ queryKey: ["frp"] });
        }}
      />
      {confirmEl}
    </section>
  );
}

/* ---------------------------------------------------------------------------
   普通用户的可见范围：能指向谁、端口只能用哪一段
   —— 这些限制以前只体现在后端校验的报错里，用户要先撞一次墙才知道。
   压成一条通栏说明：左边是地址 chip，右边是端口区间，读完一行就够。
   --------------------------------------------------------------------------- */
function ScopeLine({ policy }: { policy: FrpPolicy }) {
  const t = useT();
  const portRange = t('frp.policyPortRange', {
    min: policy.remote_port_min,
    max: policy.remote_port_max,
  });

  if (!policy.restricted) {
    return (
      <div className="frp-scope">
        <span className="frp-scope-icon" aria-hidden="true">
          <IconShield size={14} />
        </span>
        <span className="frp-scope-label">{t('frp.policyAdminTarget')}</span>
        <span className="frp-scope-sep" aria-hidden="true" />
        <span className="frp-scope-range">{portRange}</span>
      </div>
    );
  }

  const noTarget = policy.own_ips.length === 0 && policy.granted.length === 0;

  return (
    <div className="frp-scope">
      <span className="frp-scope-icon" aria-hidden="true">
        <IconShield size={14} />
      </span>
      {noTarget ? (
        <>
          <span className="frp-scope-label">{t('frp.policyNoTargetTitle')}</span>
          <span className="frp-scope-sep" aria-hidden="true" />
          <span className="frp-scope-range">{portRange}</span>
          <span className="frp-scope-hint">
            {policy.allow_cidrs.length > 0
              ? t('frp.policyNoTargetWithCidrs', {
                  cidrs: policy.allow_cidrs.join('、'),
                })
              : t('frp.policyNoTargetBody')}
          </span>
          {policy.own_ips_error ? (
            <span className="frp-scope-hint is-error">
              {t('frp.policyTargetLookupFailed', { error: policy.own_ips_error })}
            </span>
          ) : null}
        </>
      ) : (
        <>
          {policy.own_ips.length > 0 ? (
            <>
              <span className="frp-scope-label">{t('frp.scopeOwn')}</span>
              {policy.own_ips.slice(0, 6).map((ip) => (
                <span className="frp-scope-chip" key={ip}>
                  {ip}
                </span>
              ))}
              {policy.own_ips.length > 6 ? (
                <span className="frp-scope-label">
                  {t('frp.policyMoreIps', { n: policy.own_ips.length - 6 })}
                </span>
              ) : null}
            </>
          ) : null}
          {policy.granted.length > 0 ? (
            <>
              {policy.own_ips.length > 0 ? (
                <span className="frp-scope-sep" aria-hidden="true" />
              ) : null}
              <span className="frp-scope-label">{t('frp.policyGranted')}</span>
              {policy.granted.map((value) => (
                <span className="frp-scope-chip is-granted" key={value}>
                  {value}
                </span>
              ))}
            </>
          ) : null}
          <span className="frp-scope-sep" aria-hidden="true" />
          <span className="frp-scope-range">{portRange}</span>
          {/* 机器不在下拉里时，用户最需要的是「为什么没有、该找谁」；
              有名下机器时这句话只是噪音，所以只在没机器时出现 */}
          {policy.own_ips.length === 0 ? (
            <span className="frp-scope-hint">{t('frp.targetIpHint')}</span>
          ) : null}
        </>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   公网端口区间（仅管理员）：原先写死 40000–50000。frps 前面有 NAT / 云安全组
   时，能映射出去的往往只有很窄的一段端口，写死的区间会让规则「建得出来但
   连不上」。这里让管理员按实际可用范围设定，普通用户建规则时只能填这一段。

   关键端口黑名单与区间无关、始终生效（区间放到 1–65535 也不会放出 22 / 80 /
   443 / 8006）。收窄区间不会让已有规则失效，只是它们下次修改时必须落到
   区间内 —— 保存后把这类端口列出来提醒。
   --------------------------------------------------------------------------- */
function PortRangeEditor({ policy }: { policy: FrpPolicy }) {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const [low, setLow] = useState(String(policy.remote_port_min));
  const [high, setHigh] = useState(String(policy.remote_port_max));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  /* 策略快照不轮询，只在保存成功 / 别处改动后重取；那时把输入框同步成服务端值。
     草稿由用户主动编辑，不会被这条同步冲掉。 */
  useEffect(() => {
    setLow(String(policy.remote_port_min));
    setHigh(String(policy.remote_port_max));
  }, [policy.remote_port_min, policy.remote_port_max]);

  const min = Number(low);
  const max = Number(high);
  const valid =
    Number.isInteger(min) &&
    Number.isInteger(max) &&
    min >= 1 &&
    max <= 65535 &&
    min <= max;
  const dirty = min !== policy.remote_port_min || max !== policy.remote_port_max;

  async function save() {
    if (!valid) {
      setError(t('frp.portRangeInvalid'));
      return;
    }
    setError("");
    setBusy(true);
    try {
      const res = await frpApi.setPortRange(min, max);
      await qc.invalidateQueries({ queryKey: ["frp"] });
      if (res.out_of_range_ports.length > 0) {
        toast.warning(
          t('frp.portRangeSaved'),
          t('frp.portRangeOutOfRange', {
            ports: res.out_of_range_ports.join('、'),
          }),
        );
      } else {
        toast.success(t('frp.portRangeSaved'));
      }
    } catch (err) {
      toast.error(t('frp.portRangeSaveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="frp-policy-item">
      <div className="frp-policy-line">
        <span className="frp-policy-label">{t('frp.portRangeLabel')}</span>
        <div className="frp-range-control">
          {/* 起止端口收在同一个框里：一眼就是「一个区间」，不是两个无关的字段 */}
          <div className={`frp-range${error ? ' is-invalid' : ''}`}>
            <input
              type="number"
              inputMode="numeric"
              min={1}
              max={65535}
              value={low}
              disabled={busy}
              aria-label={t('frp.portRangeMinLabel')}
              onChange={(e) => {
                setLow(e.target.value);
                setError("");
              }}
            />
            <span className="frp-range-sep" aria-hidden="true">
              –
            </span>
            <input
              type="number"
              inputMode="numeric"
              min={1}
              max={65535}
              value={high}
              disabled={busy}
              aria-label={t('frp.portRangeMaxLabel')}
              onChange={(e) => {
                setHigh(e.target.value);
                setError("");
              }}
            />
          </div>
          {/* 没有改动时退成次级按钮：一个常亮的蓝色主按钮放在这里是纯噪音 */}
          <Button
            size="sm"
            variant={dirty ? "primary" : "secondary"}
            loading={busy}
            disabled={!dirty}
            title={dirty ? undefined : t('frp.portRangeUnchanged')}
            onClick={() => void save()}
          >
            {t('frp.portRangeSave')}
          </Button>
        </div>
      </div>
      <p className="frp-policy-hint">{t('frp.portRangeHint')}</p>
      {error ? (
        <span className="frp-range-error" role="alert">
          {error}
        </span>
      ) : null}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   前端侧的轻量校验（权威判定在后端：归属要查 PVE、白名单是管理员配置）
   --------------------------------------------------------------------------- */
function isIpLiteral(value: string): boolean {
  const text = value.trim().replace(/^\[/, "").replace(/\]$/, "");
  if (!text) return false;
  if (text.includes(":")) {
    // IPv6 只做「字符合法 + 至少两段」的粗判，具体由后端 ipaddress 校验
    return /^[0-9A-Fa-f:.]+$/.test(text) && text.split(":").length >= 3;
  }
  return text.split(".").length === 4 && text.split(".").every(
    (part) => /^\d{1,3}$/.test(part) && Number(part) <= 255,
  );
}

function ipv4ToInt(ip: string): number | null {
  const parts = ip.trim().split(".");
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
  const [base, bitsRaw] = cidr.trim().split("/");
  const target = ipv4ToInt(ip);
  const network = ipv4ToInt(base);
  if (target === null || network === null) return false;
  const bits = bitsRaw === undefined || bitsRaw === "" ? 32 : Number(bitsRaw);
  if (!Number.isInteger(bits) || bits < 0 || bits > 32) return false;
  if (bits === 0) return true;
  const mask = bits === 32 ? 0xffffffff : (0xffffffff << (32 - bits)) >>> 0;
  return ((target & mask) >>> 0) === ((network & mask) >>> 0);
}

/* ---------------------------------------------------------------------------
   新建规则弹窗：填完再保存
   —— 原先是「点一下就落库一条空规则」，随后每次失焦又各触发一次 frpc 重启，
   既容易卡顿，也会把没填完的规则写进配置。
   --------------------------------------------------------------------------- */
function RuleDialog({
  open,
  initialName,
  servers,
  policy,
  onClose,
  onSave,
}: {
  open: boolean;
  initialName: string;
  /** 已配置的服务端；规则必须从中选一个 */
  servers: FrpServer[];
  policy?: FrpPolicy;
  onClose: () => void;
  onSave: (payload: FrpRuleInput) => Promise<void>;
}) {
  const t = useT();
  const toast = useToast();
  const [form, setForm] = useState<FrpRuleInput>({
    ...EMPTY_RULE,
    name: initialName,
    server_id: "",
  });
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const formRef = useRef<HTMLFormElement>(null);

  /* 端口占用按「选中的服务端」算：不同 frps 的公网端口互不冲突。 */
  const serverId = form.server_id ?? "";
  const scopedPolicyQuery = useQuery({
    queryKey: ["frp", "policy", "server", serverId],
    queryFn: () => frpApi.policy({ serverId }),
    enabled: open && Boolean(serverId),
    staleTime: 60_000,
  });
  const portPolicy = scopedPolicyQuery.data ?? policy;

  /* 普通用户的目标只能从「自己名下的虚机 / 容器 + 管理员授权给他的地址」里
     选：下拉的选项就是 /api/frp/policy 的 targets / granted，后端用同一份清单
     判定 —— 界面上根本没有「填一个别人的 IP 试试」这条路。只有放行过网段时，
     才多给一个手动输入的入口（输入后仍然按网段校验）。 */
  const restricted = policy?.restricted ?? false;
  /* 管理员的可选目标要逐条连接读 PVE（离线连接会一直等到超时），所以不跟页面
     一起拉：只在弹窗打开时单独请求一次。普通用户那份随 policy 一起到 —— 他们
     名下没有归属机器时后端根本不会碰 PVE，很便宜。 */
  const targetsQuery = useQuery({
    queryKey: ["frp", "policy", "targets", serverId],
    queryFn: () => frpApi.policy({ withTargets: true, serverId }),
    enabled: open && !restricted,
    staleTime: 60_000,
  });
  const targets = restricted
    ? policy?.targets ?? []
    : targetsQuery.data?.targets ?? [];
  /* 读 PVE 失败（连接不通等）：下拉里只剩「自定义」，得说清为什么 */
  const targetsError = restricted ? "" : targetsQuery.data?.own_ips_error ?? "";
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
  const noTarget = restricted && choices.length === 0 && !allowManual;

  /* 策略与默认名每秒都在轮询 / 重算，如果它们进了依赖，弹窗开着的时候也会
     把用户正在填的内容冲掉。只在「打开」这一刻取一次初值。 */
  const policyRef = useRef(policy);
  policyRef.current = policy;
  const serversRef = useRef(servers);
  serversRef.current = servers;
  const initialNameRef = useRef(initialName);
  initialNameRef.current = initialName;

  useEffect(() => {
    if (!open) return;
    const current = policyRef.current;
    const candidates = current?.targets ?? [];
    const firstGranted = (current?.granted ?? []).find(
      (item) => !item.includes('/'),
    );
    setForm({
      ...EMPTY_RULE,
      name: initialNameRef.current,
      /* 默认选第一台：用户不必为了「随便连哪台」先做一次选择 */
      server_id: serversRef.current[0]?.id ?? "",
      /* 普通用户只有「自己名下」这一小组地址，直接选中第一个省一次点击；
         管理员面对的是全平台清单（见 /api/frp/policy 的 targets），预选第一个
         等于替他把公网端口指向一台随机的机器 —— 留空让他自己选。 */
      local_ip: current?.restricted ? candidates[0]?.ip ?? firstGranted ?? "" : "",
      remote_port: current?.default_remote_port ?? EMPTY_RULE.remote_port,
    });
    setManual(false);
    setErrors({});
    setBusy(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  function patch<K extends keyof FrpRuleInput>(key: K, value: FrpRuleInput[K]) {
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

  function validate(): boolean {
    const next: Record<string, string> = {};
    if (!serverId) next.server_id = t('frp.serverRequired');
    const name = form.name.trim();
    if (!name) next.name = t('frp.ruleNameRequired');
    else if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(name))
      next.name = t('frp.ruleNameInvalid');

    const localIp = (form.local_ip ?? "").trim();
    if (!localIp) {
      next.local_ip = t('frp.localIpRequired');
    } else if (!isIpLiteral(localIp)) {
      next.local_ip = t('frp.localIpInvalid');
    } else if (restricted) {
      /* 后端才是权威（归属 / 白名单要查 PVE），这里先按同一份候选拦一遍：
         下拉本来选不出别人的地址，只有「手动输入」那条路需要这一层。 */
      const own =
        targets.some((item) => item.ip === localIp) || grantedIps.includes(localIp);
      const allowed =
        manual && manualCidrs.some((cidr) => cidrContains(cidr, localIp));
      if (!own && !allowed) next.local_ip = t('frp.localIpNotAllowed');
    }

    if (!(form.local_port > 0 && form.local_port <= 65535))
      next.local_port = t('frp.portRange');

    const min = portPolicy?.remote_port_min ?? 40000;
    const max = portPolicy?.remote_port_max ?? 50000;
    if (!(form.remote_port >= min && form.remote_port <= max)) {
      next.remote_port = t('frp.policyPortRange', { min, max });
    } else if (portPolicy?.forbidden_ports.includes(form.remote_port)) {
      next.remote_port = t('frp.policyForbiddenPort', { port: form.remote_port });
    } else if (portPolicy?.used_remote_ports.includes(form.remote_port)) {
      next.remote_port = t('frp.policyPortInUse', { port: form.remote_port });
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
      await onSave({ ...form, name: form.name.trim() });
      toast.success(t('frp.ruleCreated'), t('frp.ruleCreatedDetail'));
      onClose();
    } catch (err) {
      toast.error(t('frp.createFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('frp.dialogTitle')}
      description={t('frp.dialogDesc')}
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
            {t('common.save')}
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
      <Select
        label={t('frp.fieldServer')}
        required
        value={serverId}
        options={servers.map((server) => ({
          value: server.id,
          label: `${server.name}（${server.server_addr}:${server.server_port}）`,
        }))}
        placeholder={t('frp.serverSelectPlaceholder')}
        error={errors.server_id}
        hint={t('frp.serverSelectHint')}
        onChange={(event) => patch("server_id", event.target.value)}
      />
      <Input
        label={t('frp.fieldRuleName')}
        required
        value={form.name}
        error={errors.name}
        hint={t('frp.ruleNameHint')}
        onChange={(e) => patch("name", e.target.value)}
      />
      {restricted ? (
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
                    patch('local_ip', text);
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
              hint={t('frp.policyAllowCidrs', { cidrs: manualCidrs.join('、') })}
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
              patch('local_ip', text);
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
      <div className="form-grid-2">
        <Input
          label={t('frp.fieldLocalPort')}
          type="number"
          inputMode="numeric"
          min={1}
          max={65535}
          value={String(form.local_port || "")}
          error={errors.local_port}
          onChange={(e) => patch("local_port", Number(e.target.value))}
        />
        <Input
          label={t('frp.fieldRemotePort')}
          type="number"
          inputMode="numeric"
          min={portPolicy?.remote_port_min ?? 40000}
          max={portPolicy?.remote_port_max ?? 50000}
          value={String(form.remote_port || "")}
          error={errors.remote_port}
          hint={t('frp.remotePortHint', {
            min: portPolicy?.remote_port_min ?? 40000,
            max: portPolicy?.remote_port_max ?? 50000,
          })}
          onChange={(e) => patch("remote_port", Number(e.target.value))}
        />
      </div>
      {/* 隐含提交按钮：没有它，输入框里按回车不一定会触发表单提交。
          sr-only 不占视觉位置，tabIndex=-1 避免多一个看不见的 Tab 停留点 */}
      <button type="submit" className="sr-only" tabIndex={-1} aria-hidden="true" />
      </form>
    </Modal>
  );
}

function RuleRow({
  rule,
  showOwner,
  serverName,
  serverOptions,
  publicHost,
  portMin,
  portMax,
  canManageRow,
  isEffective,
  onUpdate,
  onSetEnabled,
  onDelete,
}: {
  rule: FrpRule;
  /** 是否展示「归属」列：普通用户看到的全是自己的规则，那一列只会重复自己的名字 */
  showOwner: boolean;
  /** 规则所属服务端的显示名 */
  serverName: string;
  /** 可切换到的服务端（行内编辑用） */
  serverOptions: FrpServer[];
  /** 公网访问地址（空串 = 管理员还没配，显示占位） */
  publicHost: string;
  /** 当前生效的公网端口区间（管理员可调），用于输入框提示与校验范围 */
  portMin?: number;
  portMax?: number;
  canManageRow: boolean;
  isEffective: boolean;
  onUpdate: (patch: FrpRulePatch) => Promise<void>;
  /** 设置启用状态（false = 暂停，true = 恢复）；只改 enabled 一个字段 */
  onSetEnabled: (enabled: boolean) => Promise<void>;
  onDelete: () => Promise<void>;
}) {
  const t = useT();
  const toast = useToast();
  const [draft, setDraft] = useState(rule);
  const [busy, setBusy] = useState(false);
  /** 暂停 / 恢复请求进行中：按钮转圈、整行进入等待过渡态 */
  const [toggling, setToggling] = useState(false);
  /** 首次操作后才播放图标切换动画，避免页面初次渲染时整列图标一起闪动 */
  const [toggledOnce, setToggledOnce] = useState(false);
  /** 复制成功的短暂反馈：按钮图标换成对勾，1.5 秒后还原 */
  const [copied, setCopied] = useState(false);
  const isDirty = JSON.stringify(draft) !== JSON.stringify(rule);
  const unsaved = useUnsavedChanges(isDirty);
  /* 用户主动暂停：与 stale 正交 —— stale 是系统按归属 / 节点授权判定的，
     enabled 是用户自己的意图。旧规则没有这个字段，读出来按启用处理。 */
  const enabled = rule.enabled !== false;
  const paused = !enabled;

  /* 这条规则连往的那台 frps 的 frpc 是否在跑：行里「已生效 / 未应用」讲的是
     规则自己，服务端停着时隧道根本不通，多台时很容易看漏，所以单独标出来。
     只在接口明确回了 false 时才算（没带这个字段就按未知处理）。 */
  const ruleServer = serverOptions.find(
    (server) => server.id === (draft.server_id || rule.server_id),
  );
  const ruleServerDown = ruleServer?.running === false;

  /* 只在服务端值真的变化时才同步草稿：列表每 8 秒轮询一次，
     不能因为拿到新对象就把用户正在输入的内容覆盖掉 */
  useEffect(() => {
    setDraft(rule);
  }, [
    rule.id,
    rule.name,
    rule.local_ip,
    rule.local_port,
    rule.remote_port,
    rule.server_id,
    /* 暂停 / 恢复也会从别处（管理员、另一个标签页）改到这一行；
       不跟着同步的话草稿会瞬间变成「未保存」 */
    rule.enabled,
  ]);

  /* 行内保存前先按同一份规则自查一遍：端口清空 / 超范围这类问题后端也会拒，
     但报错要等一次往返，且 toast 里只有一句笼统的「保存失败」。先拦住，
     错误文案直接说清是哪个字段的问题。 */
  function validateDraft(): string | null {
    if (!draft.name.trim()) return t('frp.ruleNameRequired');
    if (!isIpLiteral(draft.local_ip.trim())) return t('frp.localIpInvalid');
    if (!(draft.local_port >= 1 && draft.local_port <= 65535)) {
      return t('frp.portRange');
    }
    const min = portMin ?? 40000;
    const max = portMax ?? 50000;
    if (!(draft.remote_port >= min && draft.remote_port <= max)) {
      return t('frp.policyPortRange', { min, max });
    }
    return null;
  }

  /* 显式保存：一次改动只提交一次请求，也就只重启一次 frpc。
     失败（例如把目标改成了不属于自己的 IP、端口撞车）要当场说出来，
     否则行内编辑看起来「点了没反应」。 */
  async function save() {
    if (!isDirty) return;
    const problem = validateDraft();
    if (problem) {
      toast.error(t('frp.saveFailed'), problem);
      return;
    }
    setBusy(true);
    try {
      await onUpdate({
        name: draft.name,
        local_ip: draft.local_ip,
        local_port: draft.local_port,
        remote_port: draft.remote_port,
        server_id: draft.server_id || rule.server_id,
      });
    } catch (err) {
      toast.error(t('frp.saveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  /* 暂停 / 恢复只改 enabled 一个字段：不校验、不提交行内草稿。
     草稿未保存时禁用 —— 否则暂停的是库里那条，屏幕上还显示着改过的值。
     提交的是**目标状态**：现在启用 → 传 false（暂停）；现在暂停 → 传 true。 */
  async function toggleEnabled() {
    if (isDirty || busy) return;
    setBusy(true);
    setToggling(true);
    setToggledOnce(true);
    try {
      await onSetEnabled(!enabled);
    } finally {
      setToggling(false);
      setBusy(false);
    }
  }

  async function remove() {
    try {
      await onDelete();
    } catch (err) {
      toast.error(t('frp.deleteFailed'), errorMessage(err));
    }
  }

  /** 一行的四个输入框共用：回车保存、Esc 撤销。
      表格里逐格改完再去右上角找保存图标，是这一页最别扭的一段路。 */
  function onCellKeyDown(event: ReactKeyboardEvent<HTMLInputElement>) {
    /* 中文输入法选词时的回车不是「提交」 */
    if (event.nativeEvent.isComposing) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      if (isDirty) void save();
      return;
    }
    if (event.key === 'Escape' && isDirty) {
      event.preventDefault();
      setDraft(rule);
    }
  }

  /** 公网地址是给人拿去连的，能一键复制比手抄靠谱（IPv6 尤其）。 */
  async function copyEndpoint() {
    /* 走 copyText 而不是 navigator.clipboard：面板常以 http://<内网 IP> 部署，
       那种上下文里 clipboard API 不存在，直接用会永远「复制失败」 */
    const ok = await copyText(endpoint(publicHost, draft.remote_port));
    if (!ok) {
      toast.error(t('common.copyFailed'), t('common.clipboardDenied'));
      return;
    }
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
    toast.success(t('common.copied'));
  }

  /* 节点被管理员收回后规则暂停：除了删除，其余字段都不再可改 —— 改完也仍然
     不会生效，让人白填一遍表单。 */
  const accessBlocked = rule.stale_kind === 'access';
  const locked = !canManageRow || busy || accessBlocked;
  const publicEndpoint = publicHost ? endpoint(publicHost, draft.remote_port) : '';
  /* 管理员替别人暂停时把操作者说出来；自己停的自己知道，不再重复一遍 */
  const pausedByOther =
    paused && Boolean(rule.paused_by) && rule.paused_by !== rule.username;
  /* 状态灯优先级：失效（系统排除）→ 暂停（用户主动）→ 已生效 / 未应用 */
  const indicator = rule.stale
    ? 'is-stale'
    : paused
      ? 'is-paused'
      : isEffective
        ? 'is-on'
        : 'is-off';

  return (
    <div
      className={`frp-rule${rule.stale ? ' is-stale' : ''}${
        paused ? ' is-paused' : ''
      }${isDirty ? ' is-dirty' : ''}${toggling ? ' is-toggling' : ''}`}
      role="listitem"
      aria-busy={toggling || undefined}
    >
      <UnsavedChangesDialog blocker={unsaved} />
      <div className="frp-rule-head">
        <span className={`frp-rule-indicator ${indicator}`} aria-hidden="true" />
        <div className="frp-rule-id">
          <input
            className="frp-rule-name"
            value={draft.name}
            disabled={locked}
            aria-label={t('frp.colName')}
            autoComplete="off"
            spellCheck={false}
            onKeyDown={onCellKeyDown}
            onChange={(e) => setDraft({ ...draft, name: e.target.value })}
          />
          <div className="frp-rule-sub">
            {showOwner ? (
              <>
                <span className={`frp-owner${rule.username ? '' : ' is-none'}`}>
                  {rule.username || t('frp.ownerless')}
                </span>
                <span className="frp-rule-sep" aria-hidden="true">
                  ·
                </span>
              </>
            ) : null}
            <div className="frp-rule-status">
              {/* 失效优先于「暂停 / 已生效 / 未应用」：它不是「还没应用」，
                  而是被系统主动排除；暂停则叠加显示，两种原因各自看得见 */}
              {rule.stale ? (
                <>
                  <span className="frp-tag is-warning">
                    <span className="frp-dot" aria-hidden="true" />
                    {accessBlocked ? t('frp.accessBlockedTag') : t('frp.staleBadge')}
                  </span>
                  {paused ? (
                    <span className="frp-tag is-paused" title={t('frp.pausedNote')}>
                      <span className="frp-dot" aria-hidden="true" />
                      {t('frp.pausedBadge')}
                    </span>
                  ) : null}
                </>
              ) : paused ? (
                <span className="frp-tag is-paused" title={t('frp.pausedNote')}>
                  <span className="frp-dot" aria-hidden="true" />
                  {t('frp.pausedBadge')}
                </span>
              ) : (
                <span className={`frp-tag${isEffective ? ' is-success' : ' is-muted'}`}>
                  <span className="frp-dot" aria-hidden="true" />
                  {isEffective ? t('frp.effective') : t('frp.notApplied')}
                </span>
              )}
              {isDirty ? (
                <span className="frp-tag is-plain">
                  {busy ? t('frp.saving') : t('frp.unsaved')}
                </span>
              ) : null}
            </div>
          </div>
        </div>
        <div className="frp-rule-actions">
          {/* 暂停 / 恢复：只改 enabled，不提交行内草稿。草稿未保存时禁用，
              避免用户以为暂停了屏幕上改过的版本 */}
          {canManageRow ? (
            <span
              className="frp-toggle-wrap"
              /* 禁用按钮本身收不到鼠标事件，提示挂在包一层的 span 上 */
              title={
                isDirty
                  ? t('frp.pauseBlockedDirty')
                  : paused
                    ? t('frp.resumeHint')
                    : t('frp.pauseHint')
              }
            >
              <Button
                variant="ghost"
                size="sm"
                className={`frp-toggle-btn ${paused ? 'is-resume' : 'is-pause'}${
                  toggling ? ' is-pending' : ''
                }`}
                icon={
                  <span
                    key={paused ? 'resume' : 'pause'}
                    className={`frp-toggle-icon${toggledOnce ? ' is-animated' : ''}`}
                    aria-hidden="true"
                  >
                    {paused ? <IconPlay size={13} /> : <IconPause size={13} />}
                  </span>
                }
                loading={toggling}
                disabled={busy || isDirty}
                aria-label={
                  toggling
                    ? t(paused ? 'frp.resumingRule' : 'frp.pausingRule', { name: rule.name })
                    : paused
                      ? t('frp.resumeRule', { name: rule.name })
                      : t('frp.pauseRule', { name: rule.name })
                }
                aria-busy={toggling || undefined}
                onClick={() => void toggleEnabled()}
              >
                {paused ? t('frp.resumeAction') : t('frp.pauseAction')}
              </Button>
            </span>
          ) : null}
          {isDirty ? (
            <>
              <IconButton
                label={t('frp.saveRow')}
                variant="primary"
                disabled={busy}
                onClick={() => void save()}
              >
                <IconCheck size={15} />
              </IconButton>
              <IconButton label={t('frp.revertRow')} disabled={busy} onClick={() => setDraft(rule)}>
                <IconRefresh size={15} />
              </IconButton>
            </>
          ) : (
            <IconButton
              label={t('frp.deleteRule', { name: rule.name })}
              variant="danger"
              disabled={busy}
              onClick={() => void remove()}
            >
              <IconTrash size={15} />
            </IconButton>
          )}
        </div>
      </div>

      <div className="frp-rule-flow">
        <div className="frp-flow-group is-server">
          <span className="frp-flow-label">{t('frp.colServer')}</span>
          {canManageRow && !accessBlocked && serverOptions.length > 0 ? (
            <Select
              aria-label={t('frp.colServer')}
              className="frp-flow-select"
              value={draft.server_id ?? ""}
              disabled={busy}
              options={serverOptions.map((server) => ({
                value: server.id,
                /* 停着的那台在选项里就标出来，选之前就知道它现在连不上 */
                label:
                  server.running === false
                    ? t('frp.serverOptionStopped', { name: server.name })
                    : server.name,
              }))}
              onChange={(e) => setDraft({ ...draft, server_id: e.target.value })}
            />
          ) : (
            <span
              className={`frp-server-chip${draft.server_id ? '' : ' is-none'}${
                ruleServerDown ? ' is-down' : ''
              }`}
              title={ruleServerDown ? t('frp.ruleServerDown') : serverName}
            >
              {serverName}
            </span>
          )}
        </div>

        <div className="frp-flow-group is-target">
          <span className="frp-flow-label">{t('frp.localTarget')}</span>
          <div className="frp-flow-pair">
            <input
              className="frp-inline mono"
              value={draft.local_ip}
              disabled={locked}
              aria-label={t('frp.colLocalIp')}
              autoComplete="off"
              spellCheck={false}
              onKeyDown={onCellKeyDown}
              onChange={(e) => setDraft({ ...draft, local_ip: e.target.value })}
            />
            <span className="frp-flow-colon" aria-hidden="true">
              :
            </span>
            <input
              className="frp-inline is-port"
              type="number"
              inputMode="numeric"
              /* 0 显示成空串：用户清空输入框时不该留下一个「0」，
                 否则得先选中它才能接着输 */
              value={draft.local_port || ""}
              disabled={locked}
              aria-label={t('frp.colLocalPort')}
              onKeyDown={onCellKeyDown}
              onChange={(e) => setDraft({ ...draft, local_port: Number(e.target.value) })}
            />
          </div>
        </div>

        <div className="frp-flow-group is-port is-remote">
          <span className="frp-flow-label">{t('frp.colRemotePort')}</span>
          <input
            className="frp-inline is-port"
            type="number"
            inputMode="numeric"
            min={portMin ?? 40000}
            max={portMax ?? 50000}
            value={draft.remote_port || ""}
            disabled={locked}
            aria-label={t('frp.colRemotePort')}
            title={t('frp.remotePortHint', {
              min: portMin ?? 40000,
              max: portMax ?? 50000,
            })}
            onKeyDown={onCellKeyDown}
            onChange={(e) => setDraft({ ...draft, remote_port: Number(e.target.value) })}
          />
        </div>

        <div className="frp-flow-group is-public">
          <span className="frp-flow-label">{t('frp.colPublic')}</span>
          {publicHost ? (
            <div className="frp-copy">
              {/* 地址在窄屏会被省略号截断：完整地址挂 title，且双击即可复制 */}
              <span
                className="frp-copy-text"
                title={publicEndpoint}
                onDoubleClick={() => void copyEndpoint()}
              >
                {publicEndpoint}
              </span>
              <IconButton
                label={t('frp.copyPublic', { addr: publicEndpoint })}
                onClick={() => void copyEndpoint()}
              >
                {copied ? <IconCheck size={14} /> : <IconCopy size={14} />}
              </IconButton>
            </div>
          ) : (
            <span className="frp-cell-muted">{t('frp.publicUnknown')}</span>
          )}
        </div>

        {/* 创建时间放在公网地址之后：宽屏独占一列，与其它字段一起由表头说明 */}
        <div className="frp-flow-group is-created">
          <span className="frp-flow-label">{t('frp.colCreated')}</span>
          {/* 0 会被 formatDateTime 当成 1970 年：旧规则没有记录，明确显示「—」 */}
          <span
            className="frp-created"
            title={rule.created_at ? formatDateTime(rule.created_at) : undefined}
          >
            {rule.created_at ? formatDateTime(rule.created_at) : '—'}
          </span>
        </div>
      </div>

      {/* 暂停状态由标签本身表达，下面不再追加说明。这里只在有失效原因、
          或需要说明「谁替你暂停的」时才占一行。 */}
      {rule.stale || (paused && pausedByOther) ? (
        <p className={`frp-rule-note${paused && !rule.stale ? ' is-paused' : ''}`}>
          {rule.stale
            ? accessBlocked
              ? t('frp.staleAccessNote', { name: serverName })
              : rule.stale_owner
                ? t('frp.staleAssignedTo', { name: rule.stale_owner })
                : t('frp.staleUnowned')
            : null}
          {paused ? (
            <>
              {rule.stale ? ` · ${t('frp.pausedStaleNote')}` : null}
              {pausedByOther ? (
                <>
                  {rule.stale ? ' ' : ''}
                  {t('frp.pausedBy', { name: rule.paused_by ?? '' })}
                </>
              ) : null}
            </>
          ) : null}
        </p>
      ) : null}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   四、用户授权（仅管理员）：给某个用户额外放行可穿透的目标 IP / 网段
   —— 「自己名下虚机」拿不到 IP 时（没装 Guest Agent / 没开机 / 没静态地址），
   用户并不是无路可走：管理员在这里按人放行一两个具体地址即可。比在全球
   配置里开一整个网段精确得多，改完立刻反映到对方的「目标地址」下拉里。

   交互：添加区是「选人 → 填目标 → 添加」一行，回车就能提交，还能一次粘贴
   多个目标；列表按用户分组，每个人的授权是一组可单条撤销的 chip。
   --------------------------------------------------------------------------- */

/** 一次可以粘贴多个目标：逗号 / 分号 / 空白（含换行）都当分隔符。 */
function splitGrantInput(raw: string): string[] {
  return raw
    .split(/[\s,，;；]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/**
 * ``frpguard.parse_grant`` 的轻量镜像：只看形状（IP / 网段）。
 * 保留地址、面板自身地址这些判定仍以后端为准。
 */
function grantKind(value: string): 'ip' | 'cidr' | null {
  const text = value.trim();
  if (!text) return null;
  if (!text.includes('/')) return isIpLiteral(text) ? 'ip' : null;
  const [base, bitsRaw] = text.split('/');
  if (!isIpLiteral(base)) return null;
  const bits = Number(bitsRaw);
  const max = base.includes(':') ? 128 : 32;
  /* /0 等于关掉这道门，后端同样拒绝 —— 这里先挡一次，省得白跑一趟 */
  if (!Number.isInteger(bits) || bits < 1 || bits > max) return null;
  return 'cidr';
}

function GrantsSection() {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();
  const { hasPermission } = useAuth();
  const canManage = hasPermission("settings.manage");
  const query = useQuery({
    queryKey: ["frp", "grants"],
    queryFn: frpApi.grants.list,
    enabled: canManage,
  });

  const [username, setUsername] = useState("");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState("");
  /* 两个字段各自的错误：把「没选用户」显示在用户框下，
     「目标格式不对」显示在目标框下，比在同一个位置轮流报错更好找 */
  const [userError, setUserError] = useState("");
  const [valueError, setValueError] = useState("");
  /** 最近一次成功添加：留在表单里做一次可见的回执，改动任何字段即消失 */
  const [lastAdded, setLastAdded] = useState<{ user: string; n: number } | null>(
    null,
  );

  const users = query.data?.users ?? [];
  const items = query.data?.items ?? [];

  /* 按用户分组：同一个人的多条授权收成一组。 */
  const groups = useMemo(() => {
    const map = new Map<string, FrpGrant[]>();
    for (const item of items) {
      const list = map.get(item.username) ?? [];
      list.push(item);
      map.set(item.username, list);
    }
    return [...map.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [items]);

  const tokens = useMemo(() => splitGrantInput(value), [value]);
  /* 预览按去重后的结果展示：粘贴里重复的地址不该算成两条 */
  const previewTokens = useMemo(() => [...new Set(tokens)], [tokens]);
  const invalidTokens = useMemo(
    () => previewTokens.filter((token) => grantKind(token) === null),
    [previewTokens],
  );

  if (!canManage) return null;

  async function add() {
    const targetUser = username.trim();
    if (!targetUser) {
      setUserError(t('frp.grantUserRequired'));
      return;
    }
    const wanted = [...new Set(tokens)];
    if (wanted.length === 0) {
      setValueError(t('frp.grantValueRequired'));
      return;
    }
    if (invalidTokens.length > 0) {
      setValueError(t('frp.grantInvalid', { values: invalidTokens.join('、') }));
      return;
    }

    setUserError("");
    setValueError("");
    setBusy(true);
    let ok = 0;
    let firstError = "";
    try {
      /* 逐条提交：授权接口要二次确认，串行能保证只弹一次框，也便于汇总失败项 */
      for (const token of wanted) {
        try {
          await frpApi.grants.add(targetUser, token);
          ok += 1;
        } catch (err) {
          firstError = firstError || errorMessage(err);
        }
      }
      await qc.invalidateQueries({ queryKey: ["frp"] });
      if (ok > 0) {
        setValue("");
        setLastAdded({ user: targetUser, n: ok });
      }
      if (ok > 0 && !firstError) {
        toast.success(
          t('frp.grantAdded'),
          wanted.length > 1
            ? t('frp.grantAddedCount', { n: ok, user: targetUser })
            : t('frp.grantAddedDetail', { user: targetUser }),
        );
      } else if (ok > 0) {
        toast.warning(
          t('frp.grantAddPartial', { ok, failed: wanted.length - ok }),
          firstError,
        );
      } else {
        toast.error(t('frp.grantAddFailed'), firstError);
      }
    } finally {
      setBusy(false);
    }
  }

  async function remove(item: FrpGrant) {
    const key = `${item.username}:${item.value}`;
    setRemoving(key);
    try {
      await frpApi.grants.remove(item.username, item.value);
      await qc.invalidateQueries({ queryKey: ["frp"] });
      toast.success(
        t('frp.grantRemoved'),
        t('frp.grantRemovedDetail', { value: item.value }),
      );
    } catch (err) {
      toast.error(t('frp.grantRemoveFailed'), errorMessage(err));
    } finally {
      setRemoving("");
    }
  }

  /* 授权表是「读 → 改 → 写」的整份 JSON：增删并发会互相覆盖，所以任何一次
     写操作进行中，另一侧的按钮都先禁用 */
  const locked = busy || Boolean(removing);
  const canSubmit =
    !locked && Boolean(username) && previewTokens.length > 0 && invalidTokens.length === 0;

  return (
    <section className="frp-block">
      <SectionHead
        icon={<IconUsers size={16} />}
        title={t('frp.grantsTitle')}
        meta={
          items.length > 0
            ? t('frp.grantsMeta', { users: groups.length, targets: items.length })
            : undefined
        }
        desc={t('frp.grantsSubtitle')}
      />
      <div className="frp-board-body">
        <div className="frp-grants-grid">
          {/* 新增授权：一个独立底色的操作块，选人 → 填目标 → 添加，
              填的过程中就把「将添加哪些目标」摊开给人看 */}
          <div className="frp-composer">
          <div className="frp-composer-head">
            <span className="frp-composer-icon" aria-hidden="true">
              <IconShield size={15} />
            </span>
            <div className="frp-composer-heading">
              <h3 className="frp-composer-title">{t('frp.grantComposerTitle')}</h3>
              <p className="frp-composer-desc">{t('frp.grantComposerDesc')}</p>
            </div>
          </div>

          <div className="frp-composer-form">
            <Select
              label={t('frp.grantUser')}
              value={username}
              searchable
              searchPlaceholder={
                users.length === 0
                  ? t('frp.grantNoUsers')
                  : t('frp.grantUserSearch')
              }
              placeholder={
                users.length === 0
                  ? t('frp.grantNoUsers')
                  : t('frp.grantUserPlaceholder')
              }
              options={users.map((name) => ({ value: name, label: name }))}
              disabled={locked || users.length === 0}
              error={userError || undefined}
              onChange={(e) => {
                setUsername(e.target.value);
                setUserError("");
                setLastAdded(null);
              }}
            />
            <Input
              label={t('frp.grantValue')}
              className="mono"
              placeholder={t('frp.grantValuePlaceholder')}
              value={value}
              error={valueError || undefined}
              hint={t('frp.grantValueHint')}
              disabled={busy}
              onChange={(e) => {
                setValue(e.target.value);
                setValueError("");
                setLastAdded(null);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  if (!locked) void add();
                }
              }}
            />
          </div>

          {/* 输入即预览：先看清会加哪些、哪些格式不对，再点按钮 */}
          {previewTokens.length > 0 ? (
            <div className="frp-parse" aria-live="polite">
              <div className="frp-parse-head">
                <span className="frp-parse-label">
                  {t('frp.grantParseLabel', { n: previewTokens.length })}
                </span>
                {invalidTokens.length > 0 ? (
                  <span className="frp-parse-warn">
                    {t('frp.grantParseInvalid', { n: invalidTokens.length })}
                  </span>
                ) : null}
              </div>
              <div className="frp-parse-chips">
                {previewTokens.map((token) => {
                  const kind = grantKind(token);
                  return (
                    <span
                      key={token}
                      className={`frp-parse-chip${kind ? '' : ' is-invalid'}`}
                    >
                      {token}
                      <em>
                        {kind === 'cidr'
                          ? t('frp.grantKindCidr')
                          : kind === 'ip'
                            ? t('frp.grantKindIp')
                            : t('frp.grantKindBad')}
                      </em>
                    </span>
                  );
                })}
              </div>
            </div>
          ) : null}

          <div className="frp-composer-actions">
            <span className="frp-composer-status">
              {users.length === 0
                ? t('frp.grantNoUsers')
                : !username
                  ? t('frp.grantHintSelectUser')
                  : previewTokens.length === 0
                    ? t('frp.grantHintInputValue')
                    : invalidTokens.length > 0
                      ? t('frp.grantHintFixInvalid')
                      : t('frp.grantHintReady', { user: username })}
            </span>
            <Button
              variant="primary"
              icon={<IconPlus size={14} />}
              loading={busy}
              disabled={!canSubmit}
              onClick={() => void add()}
            >
              {t('frp.grantAdd')}
            </Button>
          </div>

          {lastAdded ? (
            <div className="frp-inline-ok" role="status">
              <IconCheck size={14} aria-hidden="true" />
              <span>
                {t('frp.grantAddedInline', {
                  user: lastAdded.user,
                  n: lastAdded.n,
                })}
              </span>
            </div>
          ) : null}
        </div>

        {/* 已授权：先按人分组，再逐条列出目标；谁能穿透什么一眼可查 */}
        <div className="frp-grants-list">
          <div className="frp-grants-list-head">
            <h3 className="frp-grants-list-title">{t('frp.grantListTitle')}</h3>
            <span className="frp-grants-list-hint">{t('frp.grantListHint')}</span>
          </div>

          {groups.length === 0 ? (
            <div className="frp-grants-empty">
              <span className="frp-grants-empty-icon" aria-hidden="true">
                <IconUsers size={18} />
              </span>
              <p className="frp-grants-empty-title">{t('frp.grantsEmpty')}</p>
              <p className="frp-grants-empty-desc">{t('frp.grantsEmptyHint')}</p>
              <ul className="frp-grants-tips">
                <li>{t('frp.grantsTip1')}</li>
                <li>{t('frp.grantsTip2')}</li>
              </ul>
            </div>
          ) : (
            <div className="frp-grant-groups">
              {groups.map(([name, list]) => (
                <div className="frp-grant-group" key={name}>
                  <div className="frp-grant-user">
                    <span className="frp-avatar" aria-hidden="true">
                      {name.slice(0, 1).toUpperCase()}
                    </span>
                    <span className="frp-grant-name">{name}</span>
                    <span className="frp-grant-count">
                      {t('frp.grantGroupCount', { n: list.length })}
                    </span>
                  </div>
                  <div className="frp-grant-chips">
                    {list.map((item) => {
                      const key = `${item.username}:${item.value}`;
                      return (
                        <span
                          key={key}
                          className={`frp-chip${removing === key ? ' is-busy' : ''}`}
                        >
                          {item.value}
                          <span className="frp-chip-kind">
                            {item.kind === 'cidr'
                              ? t('frp.grantKindCidr')
                              : t('frp.grantKindIp')}
                          </span>
                          <button
                            type="button"
                            className="frp-chip-x"
                            title={t('frp.grantRemove', { value: item.value })}
                            aria-label={t('frp.grantRemove', { value: item.value })}
                            disabled={locked}
                            onClick={() => void remove(item)}
                          >
                            ×
                          </button>
                        </span>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
          </div>
        </div>

        <p className="frp-grants-note">
          <IconInfo size={13} aria-hidden="true" />
          <span>{t('frp.grantsNote')}</span>
        </p>
      </div>
    </section>
  );
}

/* ---------------------------------------------------------------------------
   五、运行日志
   --------------------------------------------------------------------------- */
function LogSection() {
  const t = useT();
  const refresh = useRefreshInterval();
  /* 日志默认收起：它是排障时才看的东西，平时摊在页面最底部只会把页面拉长。
     收起时标题右侧仍显示行数，扫一眼就知道「有没有输出」，不用展开再确认。 */
  const [open, setOpen] = useState(false);
  const [serverId, setServerId] = useState("");
  const logRef = useRef<HTMLDivElement>(null);
  /* 每台服务端各有自己的日志：下拉切换，默认第一台。列表也带状态，
     与 StatusSection 共用同一个 queryKey，不会多发请求。 */
  const serversQuery = useQuery({
    queryKey: ["frp", "servers"],
    queryFn: frpApi.servers.list,
    refetchInterval: refresh,
  });
  const servers = serversQuery.data?.servers ?? [];
  const selected = serverId || servers[0]?.id || "";
  const logsQuery = useQuery({
    queryKey: ["frp", "logs", selected],
    queryFn: () => frpApi.logs(selected || undefined),
    refetchInterval: refresh,
  });
  const logs = logsQuery.data?.logs ?? [];

  /* 日志是追加写的：展开后停在顶部，看到的是启动那几行，最新的错误在下面。
     每次展开 / 行数增长都滚到底，省掉「先往下拖」这一步。 */
  useEffect(() => {
    if (!open) return;
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [open, logs.length]);

  return (
    <section className="frp-block">
      <SectionHead
        icon={<IconTerminal size={16} />}
        title={t('frp.logsTitle')}
        meta={logs.length > 0 ? t('frp.logsMeta', { n: logs.length }) : undefined}
        expanded={open}
        onToggle={() => setOpen((value) => !value)}
        actions={
          <>
            {servers.length > 0 ? (
              <Select
                aria-label={t('frp.logServerLabel')}
                className="frp-log-server"
                value={selected}
                options={servers.map((server) => ({
                  value: server.id,
                  label: server.name,
                }))}
                onChange={(event) => setServerId(event.target.value)}
              />
            ) : null}
            {/* 收起时不显示刷新：内容都没展开，刷新的结果也看不见 */}
            {open ? (
              <Button
                variant="ghost"
                size="sm"
                icon={<IconRefresh size={14} />}
                onClick={() => void logsQuery.refetch()}
              >
                {t('frp.refreshLogs')}
              </Button>
            ) : null}
          </>
        }
      />
      {open ? (
        <div className="frp-board-body">
          {logs.length > 0 ? (
            <div
              className="frp-log"
              ref={logRef}
              /* 日志块自己带滚动条：可聚焦后键盘用户能用方向键翻看 */
              role="region"
              aria-label={t('frp.logsTitle')}
              tabIndex={0}
            >
              {logs.map((line, i) => (
                <div className="frp-log-line" key={i}>
                  <span className="frp-log-no">{i + 1}</span>
                  <span className="frp-log-text">{line}</span>
                </div>
              ))}
            </div>
          ) : (
            <p className="frp-hint">{t('frp.noLogs')}</p>
          )}
        </div>
      ) : null}
    </section>
  );
}