/* ==========================================================================
   监控告警 — 子页面共用的常量与纯函数

   指标、渠道、模板这些词条在多个子页面都要用（历史表、规则表、模板页），
   所以集中在这里：一处改动，四处同步。这里只放**不依赖组件状态**的东西，
   带 state 的逻辑留在各自的子页面里。
   ========================================================================== */

import {
  IconBackup,
  IconCpu,
  IconDisk,
  IconMemory,
  IconPower,
} from "../../components/Icons";
import { tStatic, type MessageKey, type TFunc } from "../../i18n";
import type { AlertRecord, AlertRule } from "../../api/types";

/**
 * 指标定义：label 在组件内取词（切语言即时生效），因此做成接收 t 的工厂函数，
 * 不能提到模块级常量（那会让文案停在首次加载时的语言上）。
 */
export function metricOptions(t: TFunc) {
  return [
    { value: "cpu", label: t("alerts.metric.cpu"), icon: <IconCpu size={14} /> },
    { value: "mem", label: t("alerts.metric.mem"), icon: <IconMemory size={14} /> },
    { value: "disk", label: t("alerts.metric.disk"), icon: <IconDisk size={14} /> },
    { value: "offline", label: t("alerts.metric.offline"), icon: <IconPower size={14} /> },
    { value: "backup", label: t("alerts.metric.backup"), icon: <IconBackup size={14} /> },
  ];
}

/**
 * 状态型指标：它们不看阈值，只看「状态是否偏离预期」。
 * 配规则时应当隐藏阈值输入 —— 让用户填一个用不上的百分比只会造成困惑。
 */
export const STATE_METRICS = new Set([
  "offline",
  "backup",
  "backup_verify",
  "pbs_health",
]);

export const isStateMetric = (metric: string) => STATE_METRICS.has(metric);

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

export const TPL_TAB_KEYS: Record<TplMetric, MessageKey> = {
  mem: "alerts.tplTab.mem",
  cpu: "alerts.tplTab.cpu",
  disk: "alerts.tplTab.disk",
  offline: "alerts.tplTab.offline",
  backup: "alerts.tplTab.backup",
};
export const TPL_MAIL_GUIDE_KEYS: Record<TplMetric, MessageKey> = {
  mem: "alerts.templateGuideMail.mem",
  cpu: "alerts.templateGuideMail.cpu",
  disk: "alerts.templateGuideMail.disk",
  offline: "alerts.templateGuideMail.offline",
  backup: "alerts.templateGuideMail.backup",
};
export const TPL_FEISHU_GUIDE_KEYS: Record<TplMetric, MessageKey> = {
  mem: "alerts.templateGuideFeishu.mem",
  cpu: "alerts.templateGuideFeishu.cpu",
  disk: "alerts.templateGuideFeishu.disk",
  offline: "alerts.templateGuideFeishu.offline",
  backup: "alerts.templateGuideFeishu.backup",
};

/** 后端返回按指标分页签的正文；兼容旧格式（整段字符串）与空值。 */
export function tplSections(value: unknown): Record<string, string> {
  if (typeof value === "string") {
    return Object.fromEntries([...TPL_METRICS, "*"].map((m) => [m, value]));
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

export function newRule(targetType: "node" | "vm" = "node"): AlertRule {
  return {
    // 同一毫秒内连续新增两条会撞 id，加随机后缀避免被后端按 id 合并
    id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    name: tStatic("alerts.newRuleName"),
    target_type: targetType,
    target: "*",
    metric: "cpu",
    threshold: 80,
    enabled: true,
  };
}
