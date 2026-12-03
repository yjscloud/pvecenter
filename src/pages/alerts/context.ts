/* ==========================================================================
   监控告警 — 子页面共享的页面状态

   告警页拆成「历史 / 规则 / 渠道 / 模板」四个子页面后，四个页签共用同一份
   查询结果与同一批本地编辑状态（未保存的规则、通道配置、模板不能因为切个
   页签就丢掉）。状态统一由 Alerts 容器持有，通过这个 Context 下发，
   子页面只负责各自的展示与交互。
   ========================================================================== */

import { createContext, useContext, type Dispatch, type SetStateAction } from "react";
import type { UseQueryResult } from "@tanstack/react-query";

import type {
  AlertEmailConfig,
  AlertRule,
  AlertTemplate,
  AlertWebhookConfig,
  AlertsOverview,
  TenantOut,
} from "../../api/types";
import type { TFunc } from "../../i18n";
import type { TplTab } from "./shared";

export type AlertsTabKey = "history" | "rules" | "channels" | "templates";

export type AlertsMessage = { tone: "success" | "danger"; text: string };

export interface TargetOption {
  label: string;
  value: string;
}

export interface TargetOptions {
  node: TargetOption[];
  vm: TargetOption[];
  /* 存储池与 PVE 连接：这两类对象只对管理员有意义（配额 / 可达性是集群级监控） */
  storage: TargetOption[];
  connection: TargetOption[];
}

export interface LastDeletedRule {
  rule: AlertRule;
  index: number;
}

export interface AlertsPageState {
  tab: AlertsTabKey;
  setTab: (next: AlertsTabKey) => void;
  t: TFunc;

  query: UseQueryResult<AlertsOverview, Error>;
  isAdmin: boolean;
  canManage: boolean;
  nowTick: number;
  busy: string;
  msg: AlertsMessage | null;
  /** 跑一次保存 / 测试类动作，成功弹 toast，失败把原因留在页面顶部 */
  run: (key: string, fn: () => Promise<unknown>, ok: string) => Promise<boolean>;
  /** 刷新本页所有数据源（含规则目标用到的节点 / 虚拟机列表） */
  refreshAll: () => void;
  /** 立即执行一次告警检测 */
  checkNow: () => Promise<void>;

  /* ---- 告警规则 ---- */
  rules: AlertRule[] | null;
  setRules: Dispatch<SetStateAction<AlertRule[] | null>>;
  /** 本地规则与服务端是否已有差异（用于「未保存」提示） */
  rulesDirty: boolean;
  saveRules: () => Promise<void>;
  /** 当前用户的规则显示顺序（id 列表，跨会话保存在服务端） */
  ruleOrder: string[];
  /** 拖动 / 键盘调整后立即保存顺序；失败时回滚到上一份 */
  saveRuleOrder: (order: string[]) => Promise<void>;
  lastDeletedRule: LastDeletedRule | null;
  setLastDeletedRule: Dispatch<SetStateAction<LastDeletedRule | null>>;
  deleteRuleIndex: number | null;
  setDeleteRuleIndex: Dispatch<SetStateAction<number | null>>;
  ruleQueryInput: string;
  setRuleQueryInput: Dispatch<SetStateAction<string>>;
  hostListUnavailable: boolean;
  targetOptions: TargetOptions;
  ownUsername: string;

  /* ---- 通知渠道 ---- */
  feishu: Record<string, any> | null;
  setFeishu: Dispatch<SetStateAction<Record<string, any> | null>>;
  emailCfg: AlertEmailConfig | null;
  setEmailCfg: Dispatch<SetStateAction<AlertEmailConfig | null>>;
  hook: AlertWebhookConfig | null;
  setHook: Dispatch<SetStateAction<AlertWebhookConfig | null>>;
  webhookClear: boolean;
  setWebhookClear: Dispatch<SetStateAction<boolean>>;
  secretClear: boolean;
  setSecretClear: Dispatch<SetStateAction<boolean>>;
  hookWebhookClear: boolean;
  setHookWebhookClear: Dispatch<SetStateAction<boolean>>;
  hookSecretClear: boolean;
  setHookSecretClear: Dispatch<SetStateAction<boolean>>;
  hookSignSecretClear: boolean;
  setHookSignSecretClear: Dispatch<SetStateAction<boolean>>;
  saveFeishu: () => Promise<void>;
  saveEmail: () => Promise<void>;
  saveHook: () => Promise<void>;
  sendTest: () => Promise<void>;
  sendHookTest: () => Promise<void>;
  applyHookPreset: (key: string) => void;
  toggleNotifySource: (id: string, next: boolean) => Promise<void>;
  /** 通道状态：密钥是否已保存、全局 SMTP 是否就绪等 */
  webhookSet: boolean;
  webhookMasked: string;
  secretSet: boolean;
  hookSet: boolean;
  hookMasked: string;
  hookSecretSet: boolean;
  hookSignSecretSet: boolean;
  mailReady: boolean;
  accountEmail: string;

  /* ---- 通知模板 ---- */
  template: AlertTemplate | null;
  setTemplate: Dispatch<SetStateAction<AlertTemplate | null>>;
  tplMetric: TplTab;
  setTplMetric: Dispatch<SetStateAction<TplTab>>;
  saveTemplate: () => Promise<void>;
  testTemplate: () => Promise<void>;

  /* ---- 告警历史 ---- */
  searchInput: string;
  setSearchInput: Dispatch<SetStateAction<string>>;
  /** 防抖后的搜索词（真正参与查询的那个） */
  search: string;
  tenantId: string;
  setTenantId: Dispatch<SetStateAction<string>>;
  tenants: TenantOut[] | undefined;
  clearHistoryOpen: boolean;
  setClearHistoryOpen: Dispatch<SetStateAction<boolean>>;
  clearHistory: () => Promise<void>;
}

export const AlertsPageContext = createContext<AlertsPageState | null>(null);

export function useAlertsPage(): AlertsPageState {
  const ctx = useContext(AlertsPageContext);
  if (!ctx) {
    throw new Error("useAlertsPage must be used inside <AlertsPageContext.Provider>");
  }
  return ctx;
}
