/* ==========================================================================
   监控告警 — 页面容器

   这一页按功能拆成四个子页面（页签）：
     * 告警历史 —— 当前告警概览 + 历史记录
     * 告警规则 —— 规则的增删改与启停
     * 通知渠道 —— 推送来源开关与飞书 / Webhook / 邮件配置
     * 消息模板 —— 邮件与飞书卡片的自定义文案

   容器只负责：页面外壳、页签导航、共享查询、以及需要跨页签保留的本地编辑
   状态。具体界面在各子页面里，见 ./alerts/ 目录。
   ========================================================================== */

import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import {
  alertsApi,
  connectionsApi,
  exportUrl,
  nodesApi,
  storagesApi,
  tenantsApi,
  vmsApi,
} from "../api/endpoints";
import { PageShell } from "../components/Layout";
import { Button } from "../components/ui/Button";
import { Notice } from "../components/ui/EmptyState";
import { IconAlert, IconDownload, IconRefresh } from "../components/Icons";
import { useToast } from "../hooks/useToast";
import { useAuth } from "../hooks/useAuth";
import { useRefreshInterval } from "../hooks/useRefreshInterval";
import { useT } from "../i18n";
import { isRunning } from "../utils/status";
import type {
  AlertEmailConfig,
  AlertRule,
  AlertTemplate,
  AlertWebhookConfig,
} from "../api/types";
import {
  AlertsPageContext,
  type AlertsMessage,
  type AlertsPageState,
  type AlertsTabKey,
  type LastDeletedRule,
} from "./alerts/context";
import {
  connectionRef,
  storageRef,
  targetRef,
  tplSections,
  type TplTab,
} from "./alerts/shared";
import { AlertHistoryTab } from "./alerts/AlertHistoryTab";
import { AlertRulesTab } from "./alerts/AlertRulesTab";
import { AlertChannelsTab } from "./alerts/AlertChannelsTab";
import { AlertTemplatesTab } from "./alerts/AlertTemplatesTab";

export function Alerts() {
  const t = useT();
  const toast = useToast();
  const qc = useQueryClient();

  /* 相对时间自己走：刷新间隔可能被设成「关闭」，那时没有重渲染，
     「更新于 刚刚」会永久冻住。 */
  const [nowTick, setNowTick] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNowTick(Date.now()), 15_000);
    return () => window.clearInterval(id);
  }, []);

  const [rules, setRules] = useState<AlertRule[] | null>(null);
  /* 规则的自定义顺序：拖动后先改本地再落库，null 表示沿用服务端返回的顺序 */
  const [ruleOrder, setRuleOrder] = useState<string[] | null>(null);
  const [feishu, setFeishu] = useState<Record<string, any> | null>(null);
  const [emailCfg, setEmailCfg] = useState<AlertEmailConfig | null>(null);
  const [hook, setHook] = useState<AlertWebhookConfig | null>(null);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState<AlertsMessage | null>(null);
  // 输入框留空表示"不修改"，因此清除动作需要显式标记
  const [webhookClear, setWebhookClear] = useState(false);
  const [secretClear, setSecretClear] = useState(false);
  // 通用 Webhook 的清除标记，与飞书的相互独立（两个通道各存各的）
  const [hookWebhookClear, setHookWebhookClear] = useState(false);
  const [hookSecretClear, setHookSecretClear] = useState(false);
  const [hookSignSecretClear, setHookSignSecretClear] = useState(false);
  const [clearHistoryOpen, setClearHistoryOpen] = useState(false);
  /* 规则删除：先确认，再给一次撤销 —— 删除只改本地，保存前都还能反悔 */
  const [deleteRuleIndex, setDeleteRuleIndex] = useState<number | null>(null);
  const [lastDeletedRule, setLastDeletedRule] = useState<LastDeletedRule | null>(null);
  /* 历史搜索：一个框同时匹配对象名称与规则名称。
     必须交给服务端筛 —— 历史只回最近 80 条，在前端过滤的话，上周那条永远搜不到。
     300ms 防抖：别让每个按键都打一次接口。 */
  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");
  /* 管理员按租户筛：服务端把规则 / 历史 / 进行中告警一起收窄到该租户成员。
     租户管理员与普通成员传了也不生效，所以下拉只给管理员。 */
  const [tenantId, setTenantId] = useState("");
  /* 规则搜索在本地做：规则本来就整份在内存里，不必为它再打一次接口 */
  const [ruleQueryInput, setRuleQueryInput] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(searchInput.trim()), 300);
    return () => clearTimeout(timer);
  }, [searchInput]);
  /* 通知文案模板：本地副本 + 显式保存，与其它通道配置同一套交互 */
  const [template, setTemplate] = useState<AlertTemplate | null>(null);
  /* 模板当前停留在哪个指标页签：邮件正文 / 飞书卡片 / 预览跟着一起切 */
  const [tplMetric, setTplMetric] = useState<TplTab>("mem");

  /* ---- 页签：写进 URL（?tab=rules），刷新、分享、后退都能回到同一视图 ---- */
  const [searchParams, setSearchParams] = useSearchParams();
  const tabParam = searchParams.get("tab");
  const allowedTab = (value: string | null): value is AlertsTabKey =>
    value === "rules" || value === "channels" || value === "templates";
  const tab: AlertsTabKey = allowedTab(tabParam) ? tabParam : "history";
  const setTab = (next: AlertsTabKey) => {
    const params = new URLSearchParams(searchParams);
    if (next === "history") params.delete("tab");
    else params.set("tab", next);
    setSearchParams(params);
  };

  /* 轮询间隔跟「设置 → 面板设置 → 数据刷新间隔」走（见 useRefreshInterval） */
  const refresh = useRefreshInterval();
  const query = useQuery({
    /* 没筛选时用 ["alerts"]，与首页工作台共用同一份缓存（它也要 active 那份）；
       带搜索词或租户筛选才另开一条 key。 */
    queryKey:
      !search && !tenantId ? ["alerts"] : ["alerts", search, tenantId],
    queryFn: () => alertsApi.get(search, tenantId),
    /* 换搜索词会换 queryKey：不给上一份数据的话，首屏概览会跟着历史搜索
       闪一次「正在读取告警数据…」—— 浏览动作不该影响告警结论。 */
    placeholderData: keepPreviousData,
    refetchInterval: refresh,
    retry: false,
  });

  /* 「告警按用户隔离，管理员额外能看到全部」—— 这个判断要早于下面的节点查询，
     所以放在这里。 */
  const isAdmin = !!query.data?.is_admin;
  /* 能不能改（alert.manage）。新建账号默认角色是 viewer，只有 alert.view ——
     以前界面不看这个标志，规则照常可编辑、可保存，点保存才拿到 403，而那份
     没落库的规则还留在页面上，用户以为配好了，实际一条都不存在。 */
  const canManage = !!query.data?.can_manage;
  /* 身份之外还要对应权限：管理员带用户级权限覆盖时可能没有 tenant.view /
     node.view，再发这两路只会换回 403（下拉里本来也拿不到候选值）。 */
  const { hasPermission } = useAuth();
  const canTenantFilter = hasPermission("tenant.view");
  const canNodeFilter = hasPermission("node.view");
  /* 租户下拉的候选值：仅管理员需要，普通用户看不到这个筛选框 */
  const tenantsQuery = useQuery({
    queryKey: ["tenants"],
    queryFn: tenantsApi.list,
    staleTime: 60_000,
    enabled: isAdmin && canTenantFilter,
  });
  /* 节点清单只给管理员拉：「告警对象」里的「宿主机」那一档只对管理员开放
     （普通用户的下拉里根本没有它），所以没必要替他请求一次注定用不上的列表。 */
  const nodesQuery = useQuery({
    queryKey: ["nodes"],
    queryFn: nodesApi.list,
    staleTime: 60_000,
    enabled: isAdmin && canNodeFilter,
  });
  /* 管理员也可能读不到 —— PVE 全掉线时就是。这时要说一句，否则「宿主机」那一档
     下面只剩一个「全部」，看起来像功能坏了。 */
  const hostListUnavailable = isAdmin && canNodeFilter && nodesQuery.isError;

  const vmsQuery = useQuery({
    queryKey: ["vms", "all"],
    queryFn: () => vmsApi.list(),
    refetchInterval: refresh,
  });

  /* 存储池与 PVE 连接只给管理员拉：这两类目标只出现在管理员能配的规则里 */
  const storagesQuery = useQuery({
    queryKey: ["storages"],
    queryFn: () => storagesApi.list(),
    staleTime: 60_000,
    enabled: isAdmin,
  });
  const connectionsQuery = useQuery({
    queryKey: ["connections"],
    queryFn: () => connectionsApi.list(),
    staleTime: 60_000,
    enabled: isAdmin,
  });

  /* 面板名称：告警卡片标题留空时用它（见后端 alerting.resolve_title_brand），
     具体预览在「通知渠道」页里算，容器不参与展示。 */

  /* 目标下拉选项的取值是**对象 ref**：`<连接>:<节点>:<VMID>`（宿主机为
     `<连接>:<节点>`），与后端 alerting.target_ref_of 同一口径。

     为什么不能只存 VMID：VMID 只在**集群内**唯一，而这两份列表都是「所有 PVE
     连接合并」的结果（见 /vms、/nodes）。只存 103 的话，另一套集群上同号的机器
     会跟它抢同一个目标 —— 规则配的是这台，告警推的却是那台，另一台反倒永远
     不响。连接进 ref 之后，每台机器都是独立的选项，也永远不会串。

     「全部」仍然是 `*`，表示监控所有对象。 */
  const targetOptions = useMemo(() => {
    const all = [{ label: t("alerts.all"), value: "*" }];
    const hostLabel = (n: { node: string; connection_name?: string }) =>
      n.connection_name ? `${n.node}（${n.connection_name}）` : n.node;
    /* 共享存储在每个节点都有一行、容量完全相同：只保留一条，否则同一个池会在
       下拉里出现 N 次（选哪条后端都归到同一个 ref，看着像是选项重复了）。
       本地存储（shared=false）按 id@节点 区分 —— 与后端 ref 口径一致。 */
    const seenShared = new Set<string>();
    const storageOptions = (storagesQuery.data ?? [])
      .filter((s) => {
        if (!s.shared) return true;
        const key = `${s.connection_id ?? ""}|${s.storage}`;
        if (seenShared.has(key)) return false;
        seenShared.add(key);
        return true;
      })
      .map((s) => ({
        label: s.shared
          ? `${s.storage}（${s.type}）`
          : `${s.storage}@${s.node}（${s.type}）`,
        value: storageRef(s.connection_id, s.storage, s.shared, s.node),
      }));
    return {
      node: [
        ...all,
        ...(nodesQuery.data ?? []).map((n) => ({
          label: hostLabel(n),
          value: targetRef(n.connection_id, n.node),
        })),
      ],
      vm: [
        ...all,
        ...(vmsQuery.data ?? [])
          .filter((vm) => isRunning(vm.status) && !vm.template)
          .map((vm) => ({
            label: `${vm.name}（VMID ${vm.vmid}${
              vm.connection_name ? ` · ${vm.connection_name}` : ""
            }）`,
            value: targetRef(vm.connection_id, vm.node, vm.vmid),
          })),
      ],
      storage: [...all, ...storageOptions],
      connection: [
        ...all,
        ...(connectionsQuery.data ?? []).map((c) => ({
          label: c.name || c.id,
          value: connectionRef(c.id),
        })),
      ],
    };
  }, [
    nodesQuery.data,
    vmsQuery.data,
    storagesQuery.data,
    connectionsQuery.data,
    t,
  ]);

  useEffect(() => {
    if (!query.data) return;
    if (rules === null) setRules(query.data.rules ?? []);
    if (feishu === null) setFeishu(query.data.feishu ?? {});
    if (emailCfg === null) {
      setEmailCfg(
        query.data.email ?? {
          enabled: false,
          recipients: '',
          interval: 1800,
          max_repeats: 3,
        },
      );
    }
    if (hook === null) {
      setHook(
        query.data.hook ?? {
          enabled: false,
          cooldown: 600,
          template: '',
          headers: '',
        },
      );
    }
    if (template === null) {
      const tpl = query.data.template;
      setTemplate(
        tpl
          ? { ...tpl, body: tplSections(tpl.body), feishu: tplSections(tpl.feishu) }
          : { enabled: false, subject: '', body: {}, feishu: {} },
      );
    }
  }, [query.data, rules, feishu, emailCfg, hook, template]);

  /**
   * 跑一次保存 / 测试类的操作，只报「成没成」。
   *
   * 这一层是**动作的反馈**，不是结果展示：后端返回的往往是配置对象、统计数字、
   * 一串布尔，把它们塞进提示里，用户看到的就是「保存成功：{"enabled":true,…}」——
   * 除了添堵没有别的用处。成功就报成功（带上「哪个设置保存了」，见 ok 文案），
   * 失败才把原因留在页面顶端那条内联提示里：那是唯一能拿到的诊断线索。
   *
   * 提示走 toast 而不只是顶部那条内联提示：告警页很长，邮件通道那张卡在页面
   * 下半截，用户点完保存人还停在原处，写在顶部的提示在屏幕之外 —— 看起来就是
   * 「点了保存，什么也没发生」。
   */
  async function run(key: string, fn: () => Promise<unknown>, ok: string): Promise<boolean> {
    setBusy(key);
    setMsg(null);
    try {
      await fn();
      await qc.invalidateQueries({ queryKey: ["alerts"] });
      toast.success(ok);
      return true;
    } catch (err) {
      const detail = (err as any)?.response?.data?.detail;
      setMsg({
        tone: "danger",
        text: detail ? String(detail) : t("common.opFailed"),
      });
      toast.error(t("common.opFailed"));
      return false;
    } finally {
      setBusy("");
    }
  }

  async function saveFeishu() {
    if (!feishu) return;
    const ok = await run(
      "fs",
      () =>
        alertsApi.saveFeishu({
          ...feishu,
          webhook_clear: webhookClear,
          secret_clear: secretClear,
        }),
      t("alerts.notifySaved"),
    );
    if (!ok) return;
    setWebhookClear(false);
    setSecretClear(false);
    setFeishu((f) => (f ? { ...f, webhook: "", secret: "" } : f));
  }

  async function saveEmail() {
    if (!emailCfg) return;
    await run(
      "mail",
      () => alertsApi.saveEmail(emailCfg),
      t("alerts.emailSaved"),
    );
  }

  async function saveTemplate() {
    if (!template) return;
    await run(
      "tpl",
      () => alertsApi.saveTemplate(template),
      t("alerts.templateSaved"),
    );
  }

  async function saveRules() {
    if (!rules) return;
    const ok = await run(
      "rules",
      async () => {
        const res = await alertsApi.saveRules(rules);
        // 后端会按 id 去重、认领归属，用返回结果刷新本地列表，
        // 否则保存后界面仍显示旧数据（含历史重复项）
        setRules(res.rules ?? []);
        setLastDeletedRule(null);
      },
      t("alerts.rulesSaved"),
    );
    if (!ok) {
      // 保存失败（权限不足 / 后端拒绝）：把本地那份「看起来已经
      // 配好了」的编辑丢掉，回到服务端的真实状态。留着它，用户会
      // 以为规则已经生效，实际一条都没落库。
      setRules(query.data?.rules ?? []);
      /* 本地列表已被服务端数据覆盖：撤销条也要一起收掉，
         否则撤销会把同 id 的规则再插回服务端列表，出现重复行 */
      setLastDeletedRule(null);
    }
  }

  /**
   * 规则排序是「视图偏好」，和规则内容不同步保存：拖完立即写库，
   * 不弹成功提示（拖动本身就是反馈），失败才回滚并报错。
   */
  async function saveRuleOrder(order: string[]) {
    const previous = ruleOrder;
    setRuleOrder(order);
    try {
      await alertsApi.saveRuleOrder(order);
    } catch {
      setRuleOrder((current) => (current === order ? previous : current));
      toast.error(t("alerts.rulesOrderSaveFailed"));
    }
  }

  /** 用编辑中的模板真发一条样例通知（不保存也能测，方便边改边看）。 */
  async function testTemplate() {
    if (!template) return;
    /* 停在哪个页签就测哪个指标：样例数据也换成那个指标的形状 */
    await run(
      "tpltest",
      // 用户明确点了「测试」，传 false 才会真实投递；默认 dry_run 只渲染。
      () => alertsApi.testTemplate({ ...template, section: tplMetric }, false),
      t("alerts.templateTestSent"),
    );
  }

  async function sendTest() {
    await run(
      "test",
      async () => {
        await alertsApi.test("feishu", false);
        return t("alerts.testPushed");
      },
      t("alerts.sent"),
    );
  }

  async function saveHook() {
    if (!hook) return;
    const ok = await run(
      "hook",
      () =>
        alertsApi.saveWebhook({
          ...hook,
          webhook_clear: hookWebhookClear,
          secret_clear: hookSecretClear,
          sign_secret_clear: hookSignSecretClear,
        }),
      t("alerts.hookSaved"),
    );
    if (!ok) return;
    setHookWebhookClear(false);
    setHookSecretClear(false);
    setHookSignSecretClear(false);
    // 保存成功后清空输入框：地址与密钥只在填写时上送，后端不会回显
    setHook((h) => (h ? { ...h, webhook: "", secret: "", sign_secret: "" } : h));
  }

  async function sendHookTest() {
    await run(
      "hooktest",
      async () => {
        await alertsApi.test("webhook", false);
        return t("alerts.testRequestSent");
      },
      t("alerts.sent"),
    );
  }

  /** 一键套用预设请求体（企业微信 / 钉钉 / Slack / 通用 JSON） */
  function applyHookPreset(key: string) {
    const preset = query.data?.hook_presets?.[key];
    if (!preset || !hook) return;
    setHook({ ...hook, template: preset.template, headers: preset.headers });
  }

  async function clearHistory() {
    const ok = await run(
      "clear",
      async () => (await alertsApi.clearHistory()).detail,
      t("alerts.historyCleared"),
    );
    if (ok) setClearHistoryOpen(false);
  }

  /* ---- 推送来源开关（全局，管理员）----
     直接读查询结果，不另开一份本地 state：开关是「点一下立即生效」的动作，
     本地副本只会多出一份可能与服务端不一致的真相。 */
  const notifySources = query.data?.notify_sources ?? [];
  const notifyEnabled = query.data?.notify_enabled ?? {};
  const mutedSources = notifySources.filter(
    (item) => notifyEnabled[item.id] === false,
  );

  async function toggleNotifySource(id: string, next: boolean) {
    const label = notifySources.find((item) => item.id === id)?.label ?? id;
    setBusy(`notify:${id}`);
    setMsg(null);
    try {
      await alertsApi.saveNotifySources({ [id]: next });
      await qc.invalidateQueries({ queryKey: ["alerts"] });
      setMsg({
        tone: "success",
        text: next
          ? t("alerts.notifyResumed", { label })
          : t("alerts.notifyMuted", { label }),
      });
    } catch (err) {
      const detail = (err as any)?.response?.data?.detail;
      setMsg({ tone: "danger", text: detail ? String(detail) : String(err) });
    } finally {
      setBusy("");
    }
  }

  async function checkNow() {
    await run(
      "check",
      async () => {
        const r = await alertsApi.check();
        return t("alerts.checkDoneCount", { n: r.count });
      },
      t("alerts.checkDone"),
    );
  }

  function refreshAll() {
    /* 这一页除了告警列表，还拿节点与虚拟机当规则目标 —— 只刷列表的话，
       那两个下拉会停在旧值 */
    void query.refetch();
    void qc.invalidateQueries({ queryKey: ["nodes"] });
    void qc.invalidateQueries({ queryKey: ["vms"] });
  }

  /* 本地规则与服务端是否已有差异：用于在保存按钮旁提示「未保存」。
     只在规则页面用得到，但放在容器里算一次就够。 */
  const rulesDirty = useMemo(() => {
    if (rules === null) return false;
    return JSON.stringify(rules) !== JSON.stringify(query.data?.rules ?? []);
  }, [rules, query.data?.rules]);

  /* 拖动过就用本地那份；否则用服务端保存的顺序。 */
  const effectiveRuleOrder = ruleOrder ?? query.data?.rule_order ?? [];

  /* 租户筛选只放在历史页的工具栏里；切到别的页签后它仍在生效（服务端同一份
     overview），必须在这里显式说明，否则规则页会「莫名只剩一个租户的规则」。 */
  const activeTenantName =
    (tenantsQuery.data ?? []).find((item) => item.id === tenantId)?.name || tenantId;

  const tabs: Array<{ key: AlertsTabKey; label: string; count?: number }> = [    {
      key: "history",
      label: t("alerts.tabs.history"),
      count: query.data?.active?.length || undefined,
    },
    {
      key: "rules",
      label: t("alerts.tabs.rules"),
      count: rules?.length || undefined,
    },
    { key: "channels", label: t("alerts.tabs.channels") },
    { key: "templates", label: t("alerts.tabs.templates") },
  ];

  const state: AlertsPageState = {
    tab,
    setTab,
    t,
    query,
    isAdmin,
    canManage,
    nowTick,
    busy,
    msg,
    run,
    refreshAll,
    checkNow,
    rules,
    setRules,
    rulesDirty,
    saveRules,
    ruleOrder: effectiveRuleOrder,
    saveRuleOrder,
    lastDeletedRule,
    setLastDeletedRule,
    deleteRuleIndex,
    setDeleteRuleIndex,
    ruleQueryInput,
    setRuleQueryInput,
    hostListUnavailable,
    targetOptions,
    ownUsername: String(query.data?.own_username ?? ""),
    feishu,
    setFeishu,
    emailCfg,
    setEmailCfg,
    hook,
    setHook,
    webhookClear,
    setWebhookClear,
    secretClear,
    setSecretClear,
    hookWebhookClear,
    setHookWebhookClear,
    hookSecretClear,
    setHookSecretClear,
    hookSignSecretClear,
    setHookSignSecretClear,
    saveFeishu,
    saveEmail,
    saveHook,
    sendTest,
    sendHookTest,
    applyHookPreset,
    toggleNotifySource,
    webhookSet: !!query.data?.webhook_set,
    webhookMasked: String(query.data?.webhook_masked ?? ""),
    secretSet: !!query.data?.secret_set,
    hookSet: !!query.data?.hook_set,
    hookMasked: String(query.data?.hook_masked ?? ""),
    hookSecretSet: !!query.data?.hook_secret_set,
    hookSignSecretSet: !!query.data?.hook_sign_secret_set,
    mailReady: !!query.data?.mail_ready,
    accountEmail: String(query.data?.account_email ?? ""),
    template,
    setTemplate,
    tplMetric,
    setTplMetric,
    saveTemplate,
    testTemplate,
    searchInput,
    setSearchInput,
    search,
    tenantId,
    setTenantId,
    tenants: tenantsQuery.data,
    clearHistoryOpen,
    setClearHistoryOpen,
    clearHistory,
  };

  return (
    <AlertsPageContext.Provider value={state}>
      <PageShell
        className="page-alerts"
        title={t("alerts.title")}
        subtitle={t("alerts.subtitle")}
        actions={
          <>
            {/* 导出走服务端流式 CSV：本页只展示最近 80 条，导出取全量历史。
                归属隔离与页面一致 —— 普通用户只会导出自己名下的告警。 */}
            {tab === "history" ? (
              <Button
                variant="secondary"
                icon={<IconDownload size={15} />}
                onClick={() =>
                  window.open(
                    exportUrl(
                      "alerts",
                      tenantId ? { tenant_id: tenantId } : undefined,
                    ),
                    "_blank",
                  )
                }
                title={t("alerts.exportTitle")}
              >
                {t("alerts.exportHistory")}
              </Button>
            ) : null}
            <Button
              variant="secondary"
              icon={<IconRefresh size={15} />}
              loading={query.isFetching}
              onClick={refreshAll}
            >
              {t("common.refresh")}
            </Button>
            {tab === "history" || tab === "rules" ? (
              <Button
                variant="primary"
                icon={<IconAlert size={15} />}
                loading={busy === "check"}
                disabled={!canManage}
                title={canManage ? undefined : t("alerts.manageForbiddenTitle")}
                onClick={() => void checkNow()}
              >
                {t("alerts.checkNow")}
              </Button>
            ) : null}
          </>
        }
      >
        {/* 动作结果：失败原因要留在页面上，toast 会消失 */}
        {msg ? (
          <Notice
            tone={msg.tone === "danger" ? "danger" : "success"}
            title={
              msg.tone === "danger"
                ? t("common.opFailed")
                : t("alerts.opSuccess")
            }
          >
            {msg.text}
          </Notice>
        ) : null}

        {/* 首次加载就失败：三个配置页签都只会剩骨架，必须在页面上说清楚，
            而不是让用户对着一片空白等它自己出现 */}
        {query.isError && !query.data ? (
          <Notice tone="danger" title={t("common.opFailed")}>
            {t("alerts.currentError")}
          </Notice>
        ) : null}

        {/* 停推是最危险的静默失败：出事了却没人收到通知。所以在页面顶端持续提醒，
            而不是只让开关自己显示成灰色 —— 那张卡可能在另一个页签里。
            措辞要说全「也不记录」：否则用户会以为历史里还能翻到，实际上这些告警
            连库都不会进（见 alerting.record），事后是真的查不到。

            **只给管理员看**（is_admin ⇔ 那几个开关可点，后端 PUT /notify-sources
            同样要求 settings.manage） */}
        {isAdmin && mutedSources.length > 0 ? (
          <Notice tone="warning" title={t("alerts.partialMuted")}>
            {t("alerts.mutedNotice", {
              sources: mutedSources.map((item) => item.label).join("、"),
            })}
          </Notice>
        ) : null}

        {/* 只能看、不能改：常见于「新建的账号默认是只读角色」。必须说全
            「配置也保存不了」并给出去处，否则用户会在页面上配一遍规则、点保存失败，
            然后断定「告警系统坏了 / 我配的规则不生效」。 */}
        {!canManage ? (
          <Notice tone="info" title={t("alerts.manageForbiddenTitle")}>
            {t("alerts.manageForbidden")}
          </Notice>
        ) : null}

        {/* 租户筛选只在历史页有下拉；切到别的页签时把「仍在生效」说出来，
            并给一个就地清除的出口 */}
        {tenantId && tab !== "history" ? (
          <div className="alert-scope-strip">
            <span>{t("alerts.tenantFilterActive", { name: activeTenantName })}</span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setTenantId("")}
            >
              {t("alerts.tenantFilterClear")}
            </Button>
          </div>
        ) : null}

        <div className="tabs page-tabs" role="tablist" aria-label={t("alerts.tabs.aria")}>
          {tabs.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={tab === item.key}
              className={`tab ${tab === item.key ? "is-active" : ""}`}
              onClick={() => setTab(item.key)}
            >
              {item.label}
              {item.count ? (
                <span className="tab-count" aria-hidden="true">
                  {item.count}
                </span>
              ) : null}
            </button>
          ))}
        </div>

        <div className="tab-panel">
          {tab === "history" ? <AlertHistoryTab /> : null}
          {tab === "rules" ? <AlertRulesTab /> : null}
          {tab === "channels" ? <AlertChannelsTab /> : null}
          {tab === "templates" ? <AlertTemplatesTab /> : null}
        </div>
      </PageShell>
    </AlertsPageContext.Provider>
  );
}
