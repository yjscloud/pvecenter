/* ==========================================================================
   监控告警 — 子页面共用的常量与纯函数

   指标、渠道、模板这些词条在多个子页面都要用（历史表、规则表、模板页），
   所以集中在这里：一处改动，四处同步。这里只放**不依赖组件状态**的东西，
   带 state 的逻辑留在各自的子页面里。
   ========================================================================== */

import {
  IconActivity,
  IconBackup,
  IconClock,
  IconCpu,
  IconDisk,
  IconLink,
  IconMemory,
  IconNetwork,
  IconPower,
  IconServer,
  IconShieldCheck,
  IconStorage,
  IconVm,
} from "../../components/Icons";
import { tStatic, type MessageKey, type TFunc } from "../../i18n";
import type { AlertRecord, AlertRule, AlertRuleChannelState } from "../../api/types";

/** 规则能指向的对象类型（与后端 alerting.RESOURCE_TYPES 同名） */
export type TargetType = "vm" | "node" | "storage" | "connection";
/** 指标取值形态：百分比 / 带单位数值 / 状态 */
export type MetricKind = "pct" | "num" | "state";
/** 数值单位：与后端 alertmetrics 的 unit 一一对应 */
export type MetricUnit = "pct" | "ratio" | "hours" | "mbps" | "days";

export interface MetricOption {
  value: string;
  label: string;
  icon: React.ReactNode;
  kind: MetricKind;
  unit: MetricUnit;
  /** 能挂这种指标的对象类型：存储池指标只能落在存储池上 */
  targets: TargetType[];
  /** 默认阈值与量纲范围：备份时效按小时、负载按倍率，不能一律 1..100 */
  default: number;
  lo: number;
  hi: number;
  step: number;
  /** 容量预测是「剩余天数低于阈值」，方向与其余指标相反 */
  direction: "above" | "below";
}

/**
 * 指标定义：label 在组件内取词（切语言即时生效），因此做成接收 t 的工厂函数，
 * 不能提到模块级常量（那会让文案停在首次加载时的语言上）。
 */
export function metricOptions(t: TFunc): MetricOption[] {
  const pct = { kind: "pct" as const, unit: "pct" as const, lo: 1, hi: 100, step: 1 };
  return [
    { value: "cpu", label: t("alerts.metric.cpu"), icon: <IconCpu size={14} />, targets: ["vm", "node"], default: 80, direction: "above", ...pct },
    { value: "mem", label: t("alerts.metric.mem"), icon: <IconMemory size={14} />, targets: ["vm", "node"], default: 85, direction: "above", ...pct },
    { value: "disk", label: t("alerts.metric.disk"), icon: <IconDisk size={14} />, targets: ["vm", "node"], default: 85, direction: "above", ...pct },
    { value: "swap", label: t("alerts.metric.swap"), icon: <IconActivity size={14} />, targets: ["node"], default: 50, direction: "above", ...pct },
    { value: "rootfs", label: t("alerts.metric.rootfs"), icon: <IconStorage size={14} />, targets: ["node"], default: 85, direction: "above", ...pct },
    { value: "storage", label: t("alerts.metric.storage"), icon: <IconStorage size={14} />, targets: ["storage"], default: 85, direction: "above", ...pct },
    { value: "load", label: t("alerts.metric.load"), icon: <IconActivity size={14} />, targets: ["node"], kind: "num", unit: "ratio", default: 2, lo: 0.1, hi: 64, step: 0.1, direction: "above" },
    { value: "backup_age", label: t("alerts.metric.backupAge"), icon: <IconClock size={14} />, targets: ["vm"], kind: "num", unit: "hours", default: 168, lo: 1, hi: 8760, step: 1, direction: "above" },
    { value: "net", label: t("alerts.metric.net"), icon: <IconNetwork size={14} />, targets: ["vm", "node"], kind: "num", unit: "mbps", default: 10, lo: 0.1, hi: 10000, step: 0.1, direction: "above" },
    { value: "io", label: t("alerts.metric.io"), icon: <IconDisk size={14} />, targets: ["vm"], kind: "num", unit: "mbps", default: 50, lo: 0.1, hi: 10000, step: 0.1, direction: "above" },
    { value: "forecast", label: t("alerts.metric.forecast"), icon: <IconClock size={14} />, targets: ["node"], kind: "num", unit: "days", default: 7, lo: 1, hi: 365, step: 1, direction: "below" },
    { value: "offline", label: t("alerts.metric.offline"), icon: <IconPower size={14} />, targets: ["vm", "node"], kind: "state", unit: "pct", default: 0, lo: 0, hi: 0, step: 1, direction: "above" },
    { value: "backup", label: t("alerts.metric.backup"), icon: <IconBackup size={14} />, targets: ["vm"], kind: "state", unit: "pct", default: 0, lo: 0, hi: 0, step: 1, direction: "above" },
    { value: "disk_health", label: t("alerts.metric.diskHealth"), icon: <IconShieldCheck size={14} />, targets: ["node"], kind: "state", unit: "pct", default: 0, lo: 0, hi: 0, step: 1, direction: "above" },
    { value: "agent", label: t("alerts.metric.agent"), icon: <IconVm size={14} />, targets: ["vm"], kind: "state", unit: "pct", default: 0, lo: 0, hi: 0, step: 1, direction: "above" },
    { value: "pve_link", label: t("alerts.metric.pveLink"), icon: <IconLink size={14} />, targets: ["connection"], kind: "state", unit: "pct", default: 0, lo: 0, hi: 0, step: 1, direction: "above" },
  ];
}

/** 指标在编辑器里的补充说明：只给「配了却不触发」时最需要解释的几项 */
export const METRIC_HINT_KEYS: Record<string, MessageKey> = {
  agent: "alerts.metricHint.agent",
  backup_age: "alerts.metricHint.backupAge",
  forecast: "alerts.metricHint.forecast",
};

/** 单位文案：历史、活动告警、阈值输入共用 */
export function metricUnitText(unit: MetricUnit, t: TFunc): string {
  switch (unit) {
    case "ratio":
      return "×";
    case "hours":
      return t("alerts.unitHours");
    case "mbps":
      return "MB/s";
    case "days":
      return t("alerts.unitDays");
    default:
      return "%";
  }
}

/** 带单位的取值文本；步骤与后端 alertmetrics.format_value 保持一致 */
export function formatMetricValue(metric: string, value: number, t: TFunc): string {
  const opt = metricOptions(t).find((m) => m.value === metric);
  if (!opt) return String(value);
  const digits = opt.unit === "pct" || opt.unit === "hours" || opt.unit === "days" ? 1 : opt.unit === "ratio" ? 2 : 1;
  return `${value.toFixed(digits)}${metricUnitText(opt.unit, t)}`;
}

export function metricOptionOf(metric: string, t: TFunc): MetricOption | undefined {
  return metricOptions(t).find((m) => m.value === metric);
}

/**
 * 状态型指标：它们不看阈值，只看「状态是否偏离预期」。
 * 配规则时应当隐藏阈值输入 —— 让用户填一个用不上的百分比只会造成困惑。
 */
export const STATE_METRICS = new Set([
  "offline",
  "backup",
  "disk_health",
  "agent",
  "pve_link",
  "backup_verify",
  "pbs_health",
]);

export const isStateMetric = (metric: string) => STATE_METRICS.has(metric);

/** 规则在列表里展示的严重级别：由指标类型与阈值推导，不落库 */
export type RuleLevel = "critical" | "major" | "info";

export const RULE_LEVEL_KEYS: Record<RuleLevel, MessageKey> = {
  critical: "alerts.ruleLevel.critical",
  major: "alerts.ruleLevel.major",
  info: "alerts.ruleLevel.info",
};

/** 排序 / 聚合计数的权重：数字小的更严重 */
export const RULE_LEVEL_RANK: Record<RuleLevel, number> = {
  critical: 0,
  major: 1,
  info: 2,
};

/**
 * 规则的严重级别（只用于界面展示与排序）。
 *
 * 后端的规则只有「指标 + 阈值」，没有独立的 severity 字段；这里按影响面做一次
 * 稳定推导：状态类指标（离线 / 备份失败 / 磁盘健康 / 连接不可达）直接影响可用性，
 * 记为「严重」；容量类指标按阈值分档；其余观测类指标记为「重要」。
 * 推导规则写在一处，列表、筛选与编辑器里的预览才不会各说各话。
 */
export function ruleLevelOf(
  rule: Pick<AlertRule, "metric" | "threshold" | "severity">,
): RuleLevel {
  // 显式级别优先：P3 的级别路由按它走，界面必须显示实际会用的那一级
  const explicit = String(rule.severity || "");
  if (explicit === "critical" || explicit === "major" || explicit === "info") {
    return explicit;
  }
  const metric = String(rule.metric || "");
  const threshold = Number(rule.threshold ?? 0);
  if (isStateMetric(metric)) return "critical";
  if (metric === "forecast") return threshold <= 3 ? "critical" : "major";
  if (metric === "backup_age") return threshold >= 336 ? "critical" : "major";
  if (metric === "load" || metric === "net" || metric === "io") return "major";
  if (threshold >= 90) return "critical";
  if (threshold >= 75) return "major";
  return "info";
}

/** 阈值文本：百分比取整，其余保留有效小数；单位跟着指标走 */
export function ruleThresholdText(
  metric: string,
  threshold: number,
  t: TFunc,
): string {
  const opt = metricOptionOf(metric, t);
  if (!opt) return String(threshold);
  const digits = opt.unit === "pct" || opt.unit === "hours" || opt.unit === "days" ? 0 : 2;
  const value = Number.isFinite(threshold) ? threshold : opt.default;
  const rounded =
    digits === 0 ? String(Math.round(value)) : String(Number(value.toFixed(digits)));
  return `${rounded}${metricUnitText(opt.unit, t)}`;
}

/** 触发条件的可读文本与拆分片段（列表只读展示、编辑器提示共用） */
export function ruleConditionOf(
  rule: Pick<AlertRule, "metric" | "threshold">,
  t: TFunc,
): { state: boolean; operator: string; value: string; text: string } {
  if (isStateMetric(String(rule.metric))) {
    return {
      state: true,
      operator: "",
      value: "",
      text: t("alerts.stateAlarm"),
    };
  }
  const opt = metricOptionOf(String(rule.metric), t);
  const operator = opt?.direction === "below" ? "≤" : "≥";
  const value = ruleThresholdText(String(rule.metric), Number(rule.threshold ?? 0), t);
  return { state: false, operator, value, text: `${operator} ${value}` };
}

export interface TargetTypeOption {
  value: TargetType;
  label: string;
  icon: React.ReactNode;
}

/** 对象类型的展示顺序与图标：筛选、编辑器、只读徽章共用同一份 */
export function targetTypeOptions(t: TFunc): TargetTypeOption[] {
  return [
    { value: "vm", label: t("alerts.targetVm"), icon: <IconVm size={14} /> },
    { value: "node", label: t("alerts.targetNode"), icon: <IconServer size={14} /> },
    {
      value: "storage",
      label: t("alerts.targetStorage"),
      icon: <IconStorage size={14} />,
    },
    {
      value: "connection",
      label: t("alerts.targetConnection"),
      icon: <IconLink size={14} />,
    },
  ];
}

export function targetTypeLabel(type: string, t: TFunc): string {
  return (
    targetTypeOptions(t).find((item) => item.value === type)?.label ?? type
  );
}

/**
 * **内置来源自建**、历史里会出现、但**不该出现在规则下拉里**的指标。
 *
 * 刻意与 :func:`metricOptions` 分开：那份是规则编辑器的可选项，而这些指标在
 * :func:`app.alerting.evaluate` 里根本不参与判定（额度预警由
 * :mod:`app.quotaalert` 单独算）。混进去的话，用户配出来的规则会在保存时被
 * ``normalise_rule`` 悄悄改回 cpu —— 界面上看不出任何异常，规则却永远不按
 * 额度判定。
 */
export const INTERNAL_METRIC_LABELS: Record<string, MessageKey> = {
  quota: "alerts.metric.quota",
  /* 端口 / SSH / 仲裁这些来源自建的指标不在规则下拉里，但历史摘要与详情
     必须能把它们翻成人话，否则一行只剩 port_exposure 这种内部字符串 */
  port_exposure: "alerts.metric.portExposure",
  susp_process: "alerts.metric.suspProcess",
  ssh_fail: "alerts.metric.sshFail",
  ssh_login: "alerts.metric.sshLogin",
  backup_integrity: "alerts.metric.backupIntegrity",
  quorum: "alerts.metric.quorum",
  /* PBS 校验失败由 app.verifyguard 自建状态写入；它同样不参与规则判定，
     但历史与活动告警里要能翻成人话 */
  backup_verify: "alerts.metric.backupVerify",
  /* PBS 的 GC / 磁盘巡检（app.pbsguard）同样自建状态，不进规则下拉 */
  pbs_health: "alerts.metric.pbsHealth",
  /* 备份盘容量越过 85 / 95 也由 pbsguard 写入，阈值固定、不可配置 */
  pbs_capacity: "alerts.metric.pbsCapacity",
  /* 证书事件由 certnotify 写入告警历史（只补历史、不重复站内信） */
  certificate: "alerts.metric.certificate",
};

/**
 * 投递渠道 id → 界面文案。id 与后端 `alerting.CHANNEL_IDS` 一一对应，
 * 后端只负责把「这封告警走过哪些渠道」记成 id，翻译放在这里（历史里可能
 * 出现旧版本没有的渠道，那种情况原样显示 id，不吞掉线索）。
 */
export const CHANNEL_LABELS: Record<string, MessageKey> = {
  feishu: "alerts.channelFeishu",
  email: "alerts.channelEmail",
  webhook: "alerts.channelWebhook",
  inbox: "alerts.channelInbox",
};

/** 规则可以单独控制的渠道（站内信是兜底，不允许规则关闭） */
export const RULE_CHANNEL_IDS = ["feishu", "email", "webhook"] as const;
export type RuleChannelId = (typeof RULE_CHANNEL_IDS)[number];

/** 三态默认值：全部 inherit = 与升级前完全一致 */
export function ruleChannelsOf(
  rule: Pick<AlertRule, "channels">,
): Record<RuleChannelId, AlertRuleChannelState> {
  const raw = rule.channels || ({} as Record<string, unknown>);
  return {
    feishu: (raw.feishu as AlertRuleChannelState) || "inherit",
    email: (raw.email as AlertRuleChannelState) || "inherit",
    webhook: (raw.webhook as AlertRuleChannelState) || "inherit",
  };
}

/** 列表里的一行摘要：哪些外部渠道会发 + 是否处于静默/维护 */
export function ruleChannelSummary(
  rule: Pick<AlertRule, "channels">,
  t: TFunc,
): string {
  const states = ruleChannelsOf(rule);
  const active = RULE_CHANNEL_IDS.filter((id) => states[id] !== "off").map((id) =>
    t(CHANNEL_LABELS[id]),
  );
  return active.length ? active.join(" / ") : t("alerts.ruleNotifyInboxOnly");
}

/** epoch 秒 → `<input type="datetime-local">` 的本地值 */
export function epochToInput(epoch?: number): string {
  const value = Number(epoch || 0);
  if (!value) return "";
  const date = new Date(value * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** datetime-local 的本地值 → epoch 秒；空串 = 0（未配置） */
export function inputToEpoch(value: string): number {
  if (!value) return 0;
  const parsed = new Date(value).getTime();
  return Number.isFinite(parsed) ? Math.floor(parsed / 1000) : 0;
}

/** 静默 / 维护的展示时间：只给到分钟，避免列表里一长串秒 */
export function epochText(epoch?: number): string {
  const value = Number(epoch || 0);
  if (!value) return "";
  const date = new Date(value * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** 历史行的 channel 列 → 渠道 id 数组（后端存的是逗号分隔的固定 id）。 */
export function channelIdsOf(raw: unknown): string[] {
  return String(raw ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

/**
 * 文案模板的指标页签：邮件正文与飞书卡片各按指标分五页（顺序与后端
 * TEMPLATE_METRICS 一致），哪条规则触发就用哪个页签渲染 —— CPU 页签的模板
 * 不会带出内存行，离线 / 备份页签也没有百分比可写。
 */
export const TPL_METRICS = ["mem", "cpu", "disk", "offline", "backup"] as const;
export type TplMetric = (typeof TPL_METRICS)[number];

/** 资源域页签：指标例外留空时按域回落，新增指标不必再加页签。 */
export const TPL_DOMAINS = [
  "domain_availability",
  "domain_performance",
  "domain_capacity",
  "domain_backup",
] as const;
export type TplDomain = (typeof TPL_DOMAINS)[number];

/** 非指标来源族：端口 / SSH、备份与平台、额度与根因、frps 网关。 */
export const TPL_SOURCE_FAMILIES = [
  "source_security",
  "source_platform",
  "source_quota",
  "source_frp",
] as const;
export type TplSourceFamily = (typeof TPL_SOURCE_FAMILIES)[number];

export const TPL_RECOVERY = "recovery" as const;
export type TplTab = TplMetric | TplDomain | TplSourceFamily | typeof TPL_RECOVERY;

/** 正文里实际存储的页签（含不展示的 "*" 兜底）。 */
export const TPL_SECTIONS = [
  ...TPL_METRICS,
  ...TPL_DOMAINS,
  ...TPL_SOURCE_FAMILIES,
  "*",
] as const;

/** 左侧分类：先推荐按域写，再按指标做例外，最后是其它来源与恢复通知。 */
export const TPL_TAB_GROUPS: Array<{
  id: string;
  labelKey: MessageKey;
  tabs: TplTab[];
}> = [
  {
    id: "domains",
    labelKey: "alerts.tplGroup.domains",
    tabs: [...TPL_DOMAINS],
  },
  {
    id: "metrics",
    labelKey: "alerts.tplGroup.metrics",
    tabs: [...TPL_METRICS],
  },
  {
    id: "sources",
    labelKey: "alerts.tplGroup.sources",
    tabs: [...TPL_SOURCE_FAMILIES],
  },
  {
    id: "recovery",
    labelKey: "alerts.tplGroup.recovery",
    tabs: [TPL_RECOVERY],
  },
];

/** 指标 → 资源域页签；与后端 RESOURCE_METRIC_DOMAINS 同一口径。 */
export const TPL_METRIC_DOMAINS: Record<string, TplDomain> = {
  offline: "domain_availability",
  agent: "domain_availability",
  pve_link: "domain_availability",
  disk_health: "domain_availability",
  cpu: "domain_performance",
  mem: "domain_performance",
  swap: "domain_performance",
  load: "domain_performance",
  net: "domain_performance",
  io: "domain_performance",
  disk: "domain_capacity",
  rootfs: "domain_capacity",
  storage: "domain_capacity",
  forecast: "domain_capacity",
  backup: "domain_backup",
  backup_age: "domain_backup",
};

/** 规则内联模板写到哪个页签：指标例外优先，其次是所属资源域，未知指标用 "*"。 */
export function tplSectionFor(metric: string): TplTab | "*" {
  if ((TPL_METRICS as readonly string[]).includes(metric)) {
    return metric as TplMetric;
  }
  return TPL_METRIC_DOMAINS[metric] ?? "*";
}

export const TPL_TAB_KEYS: Record<TplTab, MessageKey> = {  mem: "alerts.tplTab.mem",
  cpu: "alerts.tplTab.cpu",
  disk: "alerts.tplTab.disk",
  offline: "alerts.tplTab.offline",
  backup: "alerts.tplTab.backup",
  domain_availability: "alerts.tplTab.domainAvailability",
  domain_performance: "alerts.tplTab.domainPerformance",
  domain_capacity: "alerts.tplTab.domainCapacity",
  domain_backup: "alerts.tplTab.domainBackup",
  source_security: "alerts.tplTab.sourceSecurity",
  source_platform: "alerts.tplTab.sourcePlatform",
  source_quota: "alerts.tplTab.sourceQuota",
  source_frp: "alerts.tplTab.sourceFrp",
  recovery: "alerts.tplTab.recovery",
};
export const TPL_MAIL_GUIDE_KEYS: Record<TplTab, MessageKey> = {
  mem: "alerts.templateGuideMail.mem",
  cpu: "alerts.templateGuideMail.cpu",
  disk: "alerts.templateGuideMail.disk",
  offline: "alerts.templateGuideMail.offline",
  backup: "alerts.templateGuideMail.backup",
  domain_availability: "alerts.templateGuideMail.offline",
  domain_performance: "alerts.templateGuideMail.cpu",
  domain_capacity: "alerts.templateGuideMail.disk",
  domain_backup: "alerts.templateGuideMail.backup",
  source_security: "alerts.templateGuideMail.sourceSecurity",
  source_platform: "alerts.templateGuideMail.sourcePlatform",
  source_quota: "alerts.templateGuideMail.sourceQuota",
  source_frp: "alerts.templateGuideMail.sourceFrp",
  recovery: "alerts.templateGuideMail.recovery",
};
export const TPL_FEISHU_GUIDE_KEYS: Record<TplTab, MessageKey> = {
  mem: "alerts.templateGuideFeishu.mem",
  cpu: "alerts.templateGuideFeishu.cpu",
  disk: "alerts.templateGuideFeishu.disk",
  offline: "alerts.templateGuideFeishu.offline",
  backup: "alerts.templateGuideFeishu.backup",
  domain_availability: "alerts.templateGuideFeishu.offline",
  domain_performance: "alerts.templateGuideFeishu.cpu",
  domain_capacity: "alerts.templateGuideFeishu.disk",
  domain_backup: "alerts.templateGuideFeishu.backup",
  source_security: "alerts.templateGuideFeishu.sourceSecurity",
  source_platform: "alerts.templateGuideFeishu.sourcePlatform",
  source_quota: "alerts.templateGuideFeishu.sourceQuota",
  source_frp: "alerts.templateGuideFeishu.sourceFrp",
  recovery: "alerts.templateGuideFeishu.recovery",
};

/** 后端返回按页签分组的正文；兼容旧格式（整段字符串）与空值。 */
export function tplSections(value: unknown): Record<string, string> {
  if (typeof value === "string") {
    return Object.fromEntries(TPL_SECTIONS.map((m) => [m, value]));
  }
  if (value && typeof value === "object") {
    const out: Record<string, string> = {};
    for (const [key, val] of Object.entries(value as Record<string, unknown>)) {
      out[key] = typeof val === "string" ? val : "";
    }
    return out;
  }
  return {};
}

/**
 * 规则目标的对象 ref：`<连接>:<节点>:<VMID>`（宿主机为 `<连接>:<节点>`）。
 *
 * 与后端 `alerting.target_ref_of` 同一口径 —— 两处必须一致，否则「界面上选中的
 * 那台」和「后端认的那台」会对不上。VMID 只在**集群内**唯一，而这两份列表都是
 * 所有 PVE 连接合并的结果：只存 VMID 的话，另一套集群上同号的机器会顶替它。
 */
export function targetRef(connectionId: unknown, node: unknown, vmid?: unknown): string {
  const cid = String(connectionId || "-");
  const withVmid = vmid !== undefined && vmid !== null && String(vmid) !== "";
  return `${cid}:${node || ""}${withVmid ? `:${vmid}` : ""}`;
}

/**
 * 存储池的对象 ref：`<连接>:storage:<id>`（共享）/ `<连接>:storage:<id>@<节点>`（本地）。
 *
 * 共享存储在所有节点上是同一份容量，后端只保留一条并按 id 认对象；本地存储
 * 同名（每台机器各有一份 local）就必须带节点，否则两台机器的容量会互相覆盖。
 * 与后端 `alerting.target_ref_of` 必须完全一致。
 */
export function storageRef(
  connectionId: unknown,
  storage: string,
  shared: boolean,
  node: string,
): string {
  const cid = String(connectionId || "-");
  const tail = shared ? storage : `${storage}@${node}`;
  return `${cid}:storage:${tail}`;
}

/** PVE 连接的对象 ref：`<连接>:connection` */
export function connectionRef(connectionId: unknown): string {
  return `${String(connectionId || "-")}:connection`;
}

/**
 * 投递状态的四态：结果（送达 / 失败）× 类别（告警 / 恢复）。
 *
 * 排序也用它 —— 按「该不该先管」排：发送失败 > 恢复通知失败 > 新告警 > 已恢复。
 * 按文案字母排会把「已发送」顶到最前，恰好是最不需要先看的那批。
 *
 * 静默来源的记录在写入口就被整条丢掉了（见 alerting.record），所以这里只剩这四态。
 */
export function deliveryMeta(r: AlertRecord, t: TFunc) {
  const sent = r.result === "sent";
  const isRecovery = r.kind === "recovery";
  if (sent) {
    /* 「已恢复」是结案，不是当前告警：用中性徽章，把绿/蓝/红留给仍在发生的事 */
    return isRecovery
      ? { variant: "neutral" as const, label: t("alerts.badgeRecovered"), rank: 3 }
      : { variant: "success" as const, label: t("alerts.badgeSent"), rank: 2 };
  }
  return isRecovery
    ? { variant: "warning" as const, label: t("alerts.badgeRecoveryFailed"), rank: 1 }
    : { variant: "danger" as const, label: t("alerts.badgeSendFailed"), rank: 0 };
}

export function newRule(targetType: TargetType = "node"): AlertRule {
  /* 指标必须与对象类型配套：存储池只认存储用量的几条，连接只认可达性。
     配成 cpu 的话后端会把它归一到默认指标，界面上却仍显示 cpu —— 看着像
     「保存后自己变了」。 */
  const metric =
    targetType === "storage" ? "storage" : targetType === "connection" ? "pve_link" : "cpu";
  const threshold = targetType === "node" || targetType === "vm" ? 80 : 0;
  return {
    // 同一毫秒内连续新增两条会撞 id，加随机后缀避免被后端按 id 合并
    id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    name: tStatic("alerts.newRuleName"),
    target_type: targetType,
    target: "*",
    metric,
    threshold,
    enabled: true,
    severity: "",
    channels: { feishu: "inherit", email: "inherit", webhook: "inherit" },
    silence_until: 0,
    maintenance: { start: 0, end: 0 },
    template: { enabled: false, subject: "", body: {}, feishu: {} },
    template_id: "",
  };
}
