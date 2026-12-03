/* ==========================================================================
   监控告警 — 告警规则子页面

   规则是「本地草稿 + 显式保存」：新建、编辑、启停都先改本地，点「保存规则」
   才写回服务端，删除还能撤销一次。页面因此分成三层：

     1. 统计条 —— 先回答「一共多少、几条在跑、几条高风险」；
     2. 工具栏 —— 搜索 + 状态 / 对象 / 级别筛选 + 排序，快速收窄到目标；
     3. 规则列表 —— 每条规则一行，关键信息一屏可读；复杂编辑放进右侧抽屉，
        避免把表格变成一张到处是输入框的表单。

   未保存的改动在统计条下方常驻提示，并逐行标出「新增 / 未保存」。
   ========================================================================== */

import {
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";

import { Card, CardHeader, StatCell, StatStrip } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button, IconButton } from "../../components/ui/Button";
import {
  Input,
  SearchableSelect,
  Select,
  Switch,
  Textarea,
} from "../../components/ui/Input";
import { Drawer } from "../../components/ui/Modal";
import { EmptyState, Notice } from "../../components/ui/EmptyState";
import { ConfirmDialog } from "../../components/ui/ConfirmDialog";
import {
  IconAlert,
  IconChat,
  IconCheck,
  IconClose,
  IconEdit,
  IconFilter,
  IconGrip,
  IconInfo,
  IconPause,
  IconPlay,
  IconPlus,
  IconSave,
  IconSearch,
  IconShield,
  IconTrash,
  IconUser,
} from "../../components/Icons";
import { PagerBar, usePaged } from "../../hooks/usePaged";
import type { AlertRule, AlertRuleChannelState } from "../../api/types";
import { alertsApi } from "../../api/endpoints";
import { useAlertsPage } from "./context";
import {
  CHANNEL_LABELS,
  METRIC_HINT_KEYS,
  RULE_CHANNEL_IDS,
  RULE_LEVEL_KEYS,
  RULE_LEVEL_RANK,
  epochToInput,
  inputToEpoch,
  isStateMetric,
  metricOptionOf,
  metricOptions,
  metricUnitText,
  newRule,
  ruleChannelSummary,
  ruleChannelsOf,
  ruleConditionOf,
  ruleLevelOf,
  targetTypeLabel,
  targetTypeOptions,
  tplSections,
  tplSectionFor,
  type RuleLevel,
  type TargetType,
} from "./shared";
import "../../styles/alerts-rules.css";

type StatusFilter = "all" | "on" | "off";
type RuleSort = "default" | "name" | "level" | "status" | "metric";

interface RuleDraft {
  rule: AlertRule;
  isNew: boolean;
}

/** 严重级别的徽章样式：严重 = 红，重要 = 橙，提示 = 中性 */
const LEVEL_VARIANT: Record<RuleLevel, "danger" | "warning" | "neutral"> = {
  critical: "danger",
  major: "warning",
  info: "neutral",
};

/** 只比较真正会落库、会影响判定的字段，避免 username 之类的差异误报「未保存」 */
function ruleFingerprint(rule: AlertRule): string {
  return JSON.stringify([
    rule.name,
    rule.target_type,
    rule.target,
    rule.metric,
    Number(rule.threshold),
    !!rule.enabled,
    rule.severity || "",
    rule.channels || null,
    Number(rule.silence_until || 0),
    rule.maintenance || null,
    rule.template || null,
    rule.template_id || "",
  ]);
}

export function AlertRulesTab() {
  const s = useAlertsPage();
  const {
    t,
    query,
    rules,
    setRules,
    rulesDirty,
    saveRules,
    ruleOrder,
    saveRuleOrder,
    lastDeletedRule,
    setLastDeletedRule,
    deleteRuleIndex,
    setDeleteRuleIndex,
    ruleQueryInput,
    setRuleQueryInput,
    hostListUnavailable,
    isAdmin,
    canManage,
    busy,
    ownUsername,
    targetOptions,
  } = s;

  const metrics = useMemo(() => metricOptions(t), [t]);
  const metricMap = useMemo(
    () => Object.fromEntries(metrics.map((m) => [m.value, m])),
    [metrics],
  );
  const types = useMemo(() => targetTypeOptions(t), [t]);
  const typeMeta = useMemo(
    () => Object.fromEntries(types.map((item) => [item.value, item])),
    [types],
  );

  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [typeFilter, setTypeFilter] = useState<"all" | TargetType>("all");
  const [levelFilter, setLevelFilter] = useState<"all" | RuleLevel>("all");
  const [sort, setSort] = useState<RuleSort>("default");
  const [draft, setDraft] = useState<RuleDraft | null>(null);
  const [discardOpen, setDiscardOpen] = useState(false);
  const [preview, setPreview] = useState<{
    subject: string;
    text: string;
    feishu: string;
  } | null>(null);

  const ruleList = useMemo(() => rules ?? [], [rules]);

  /* ---- 拖动排序：用户自己排的顺序存在服务端，换设备 / 刷新后仍然有效 ---- */
  const [dragId, setDragId] = useState<string | null>(null);
  const [dropHint, setDropHint] = useState<{ id: string; after: boolean } | null>(
    null,
  );
  /* 落点也用 ref 存一份：合成事件里 move 与 up 可能在同一帧，up 读不到刚
     set 的 state；真人拖动时两者通常跨帧，但这里留一份更稳。 */
  const dropHintRef = useRef<{ id: string; after: boolean } | null>(null);
  const dragRef = useRef<{
    id: string;
    startY: number;
    active: boolean;
    pointerId: number;
  } | null>(null);

  const orderRank = useMemo(() => {
    const map = new Map<string, number>();
    ruleOrder.forEach((id, index) => {
      if (!map.has(id)) map.set(id, index);
    });
    return map;
  }, [ruleOrder]);

  /**
   * 按自定义顺序重排规则。
   * 没出现在顺序里的规则（刚新建的 / 别处刚加的）保持彼此的服务端顺序并排在
   * 末尾 —— 否则新规则会莫名插进列表中间，看起来像「排序坏了」。
   */
  const orderedRules = useMemo(() => {
    if (orderRank.size === 0) return ruleList;
    return ruleList
      .map((rule, index) => ({ rule, index }))
      .sort((a, b) => {
        const ra = orderRank.get(a.rule.id);
        const rb = orderRank.get(b.rule.id);
        if (ra === undefined && rb === undefined) return a.index - b.index;
        if (ra === undefined) return 1;
        if (rb === undefined) return -1;
        return ra - rb;
      })
      .map((item) => item.rule);
  }, [ruleList, orderRank]);

  /** 该对象类型能用的指标：存储池只认容量、连接只认可达性 */
  function metricsFor(targetType: string) {
    return metrics.filter((m) => m.targets.includes(targetType as TargetType));
  }

  /** 别人的规则：管理员可查看但只读（保存只会写回自己名下的规则） */
  function isForeign(rule: AlertRule): boolean {
    return isAdmin && !!rule.username && String(rule.username) !== ownUsername;
  }

  /* 服务端当前版本的指纹：逐行判断「新增 / 未保存」，也让「共有几处改动」能报准 */
  const serverRules = useMemo(() => query.data?.rules ?? [], [query.data?.rules]);
  const serverFingerprint = useMemo(() => {
    const map = new Map<string, string>();
    for (const rule of serverRules) map.set(rule.id, ruleFingerprint(rule));
    return map;
  }, [serverRules]);

  const dirtyCount = useMemo(() => {
    if (rules === null) return 0;
    let count = 0;
    const localIds = new Set<string>();
    for (const rule of ruleList) {
      localIds.add(rule.id);
      const base = serverFingerprint.get(rule.id);
      if (base === undefined || base !== ruleFingerprint(rule)) count += 1;
    }
    for (const rule of serverRules) {
      if (!localIds.has(rule.id)) count += 1;
    }
    return count;
  }, [rules, ruleList, serverFingerprint, serverRules]);

  function ruleEditState(rule: AlertRule): "" | "new" | "edited" {
    if (rules === null) return "";
    const base = serverFingerprint.get(rule.id);
    if (base === undefined) return "new";
    return base === ruleFingerprint(rule) ? "" : "edited";
  }

  const enabledCount = useMemo(
    () => ruleList.filter((rule) => rule.enabled).length,
    [ruleList],
  );
  const criticalCount = useMemo(
    () => ruleList.filter((rule) => ruleLevelOf(rule) === "critical").length,
    [ruleList],
  );
  const editableRuleCount = useMemo(
    () => ruleList.filter((rule) => canManage && !isForeign(rule)).length,
    [ruleList, canManage, isAdmin, ownUsername],
  );
  /* 所有规则都归同一个人时（管理员查看自己的规则），每行再挂一个归属徽章只是
     噪音；只有存在多个归属者时才显示，用来区分「谁配的」 */
  const showOwner = useMemo(() => {
    if (!isAdmin) return false;
    const owners = new Set(
      ruleList.map((rule) => rule.username || ownUsername).filter(Boolean),
    );
    return owners.size > 1;
  }, [ruleList, isAdmin, ownUsername]);

  /**
   * 「目标」下拉与只读展示共用的选项缓存。
   *
   * 历史规则的目标可能已经不在当前列表中（虚拟机被关机 / 删除），此时补一条
   * 「已不在列表」的选项，避免列表里只剩一个看不懂的 ref。
   */
  const targetSelectCache = useMemo(() => {
    const cache = new Map<string, Array<{ label: string; value: string }>>();
    const build = (rule: AlertRule) => {
      const list =
        targetOptions[(rule.target_type as keyof typeof targetOptions) ?? "node"] ??
        targetOptions.node;
      if (list.some((option) => option.value === rule.target)) return list;
      const legacy = !String(rule.target || "").includes(":");
      return [
        {
          label: legacy
            ? t("alerts.legacyTarget", { name: rule.target })
            : t("alerts.notInList", { name: rule.target }),
          value: rule.target,
        },
        ...list,
      ];
    };
    for (const rule of rules ?? []) {
      cache.set(`${rule.target_type}:${rule.target}`, build(rule));
    }
    return cache;
  }, [rules, targetOptions, t]);

  function targetLabelOf(rule: AlertRule): string {
    if (rule.target === "*") return t("alerts.rulesTargetAll");
    const options = targetSelectCache.get(`${rule.target_type}:${rule.target}`) ?? [];
    const matched = options.find((option) => option.value === rule.target);
    return matched?.label ?? rule.target;
  }

  /* ---- 筛选 + 排序：先收窄，再排序，最后交给分页切片 ---- */
  const ruleQuery = ruleQueryInput.trim().toLowerCase();
  const filteredRules = useMemo(() => {
    return orderedRules.filter((rule) => {
      if (statusFilter === "on" && !rule.enabled) return false;
      if (statusFilter === "off" && rule.enabled) return false;
      if (typeFilter !== "all" && rule.target_type !== typeFilter) return false;
      if (levelFilter !== "all" && ruleLevelOf(rule) !== levelFilter) return false;
      if (!ruleQuery) return true;
      const level = ruleLevelOf(rule);
      const hay = [
        rule.name,
        targetLabelOf(rule),
        rule.target,
        rule.username,
        targetTypeLabel(rule.target_type, t),
        metricMap[rule.metric]?.label,
        ruleConditionOf(rule, t).text,
        t(RULE_LEVEL_KEYS[level]),
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(ruleQuery);
    });
  }, [
    orderedRules,
    statusFilter,
    typeFilter,
    levelFilter,
    ruleQuery,
    metricMap,
    t,
    targetSelectCache,
  ]);

  const sortedRules = useMemo(() => {
    if (sort === "default") return filteredRules;
    const byName = (a: AlertRule, b: AlertRule) =>
      (a.name || "").localeCompare(b.name || "", "zh-CN");
    const rows = [...filteredRules];
    rows.sort((a, b) => {
      if (sort === "name") return byName(a, b);
      if (sort === "level") {
        const diff = RULE_LEVEL_RANK[ruleLevelOf(a)] - RULE_LEVEL_RANK[ruleLevelOf(b)];
        return diff || byName(a, b);
      }
      if (sort === "status") {
        const diff = Number(b.enabled) - Number(a.enabled);
        return diff || byName(a, b);
      }
      if (sort === "metric") {
        const diff = (metricMap[a.metric]?.label ?? a.metric).localeCompare(
          metricMap[b.metric]?.label ?? b.metric,
          "zh-CN",
        );
        return diff || byName(a, b);
      }
      return 0;
    });
    return rows;
  }, [filteredRules, sort, metricMap]);

  const rulePage = usePaged(
    sortedRules,
    `${isAdmin}|${canManage}|${ruleQuery}|${statusFilter}|${typeFilter}|${levelFilter}|${sort}`,
  );

  /* 只有「自定义顺序」下拖动才有意义：按名称 / 级别排序时，拖完的位置
     立刻会被排序器覆盖，用户会以为拖动没生效。 */
  const canReorder = sort === "default" && ruleList.length > 1;

  function applyMove(draggedId: string, targetId: string, after: boolean) {
    if (draggedId === targetId) return;
    const ids = orderedRules.map((rule) => rule.id);
    const from = ids.indexOf(draggedId);
    if (from < 0) return;
    ids.splice(from, 1);
    const at = ids.indexOf(targetId);
    if (at < 0) return;
    ids.splice(after ? at + 1 : at, 0, draggedId);
    void saveRuleOrder(ids);
  }

  /** 键盘替代：手柄聚焦时按 ↑ / ↓ 上移或下移一位 */
  function moveByStep(ruleId: string, delta: number) {
    const ids = orderedRules.map((rule) => rule.id);
    const from = ids.indexOf(ruleId);
    const to = from + delta;
    if (from < 0 || to < 0 || to >= ids.length) return;
    ids.splice(from, 1);
    ids.splice(to, 0, ruleId);
    void saveRuleOrder(ids);
  }

  function resetDrag() {
    dragRef.current = null;
    dropHintRef.current = null;
    setDragId(null);
    setDropHint(null);
    document.body.classList.remove("is-rule-dragging");
  }

  function onDragPointerDown(
    event: ReactPointerEvent<HTMLButtonElement>,
    ruleId: string,
  ) {
    if (!canReorder || event.button > 0) return;
    /* 合成事件（自动化测试 / 键盘触发）没有活动指针，capture 会抛错；
       真实鼠标 / 触摸下一定成功，这里失败也不影响后面按元素定位。 */
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      /* 忽略：没有捕获时仍可通过指针下的行判断落点 */
    }
    dragRef.current = {
      id: ruleId,
      startY: event.clientY,
      active: false,
      pointerId: event.pointerId,
    };
  }

  function onDragPointerMove(event: ReactPointerEvent<HTMLButtonElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (!drag.active) {
      /* 4px 死区：轻轻点一下手柄不该把行「拎起来」 */
      if (Math.abs(event.clientY - drag.startY) < 4) return;
      drag.active = true;
      setDragId(drag.id);
      document.body.classList.add("is-rule-dragging");
    }
    const node = document.elementFromPoint(event.clientX, event.clientY);
    const row =
      node instanceof Element
        ? node.closest<HTMLElement>("li[data-rule-id]")
        : null;
    const targetId = row?.dataset.ruleId;
    if (!row || !targetId || targetId === drag.id) {
      dropHintRef.current = null;
      setDropHint(null);
    } else {
      const rect = row.getBoundingClientRect();
      const after = event.clientY > rect.top + rect.height / 2;
      const current = dropHintRef.current;
      const next =
        current && current.id === targetId && current.after === after
          ? current
          : { id: targetId, after };
      dropHintRef.current = next;
      setDropHint(next);
    }
    /* 靠近页面上下边缘时带着滚，不用先松手再滚一屏 */
    const scroller = document.querySelector(".app-content");
    if (scroller) {
      const box = scroller.getBoundingClientRect();
      if (event.clientY < box.top + 56) scroller.scrollTop -= 18;
      else if (event.clientY > box.bottom - 56) scroller.scrollTop += 18;
    }
  }

  function onDragPointerUp(event: ReactPointerEvent<HTMLButtonElement>) {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const hint = dropHintRef.current;
    if (drag.active && hint) applyMove(drag.id, hint.id, hint.after);
    resetDrag();
  }

  function onHandleKeyDown(
    event: ReactKeyboardEvent<HTMLButtonElement>,
    ruleId: string,
  ) {
    if (!canReorder) return;
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    moveByStep(ruleId, event.key === "ArrowUp" ? -1 : 1);
  }

  const filtersActive =
    !!ruleQueryInput.trim() ||
    statusFilter !== "all" ||
    typeFilter !== "all" ||
    levelFilter !== "all" ||
    sort !== "default";

  function resetFilters() {
    setRuleQueryInput("");
    setStatusFilter("all");
    setTypeFilter("all");
    setLevelFilter("all");
    setSort("default");
  }

  function pickStatus(next: StatusFilter) {
    setStatusFilter(next);
    /* 点的是「全部」时也把级别收回来，避免出现「全部 + 高级别」这种互相
       矛盾的组合，让统计条上的数字和列表对不上 */
    if (next === "all") setLevelFilter("all");
  }

  function pickLevel(next: RuleLevel) {
    setLevelFilter((current) => (current === next ? "all" : next));
    setStatusFilter("all");
  }

  function patch(rule: AlertRule, next: Partial<AlertRule>) {
    setRules((list) =>
      list ? list.map((item) => (item.id === rule.id ? { ...item, ...next } : item)) : list,
    );
  }

  /* 批量启停：只动自己有权改的规则，别人的规则保持原样。
     和单条切换一样只改本地，保存后才生效。 */
  function setAllRulesEnabled(enabled: boolean) {
    setRules((list) =>
      list
        ? list.map((rule) =>
            canManage && !isForeign(rule) ? { ...rule, enabled } : rule,
          )
        : list,
    );
  }

  function discardChanges() {
    setRules(query.data?.rules ?? []);
    setLastDeletedRule(null);
    setDiscardOpen(false);
  }

  /* ---- 草稿（新建 / 编辑）---- */
  function openCreate() {
    if (!canManage) return;
    const type: TargetType = isAdmin && !hostListUnavailable ? "node" : "vm";
    setDraft({ rule: newRule(type), isNew: true });
  }

  function openEdit(rule: AlertRule) {
    if (!canManage || isForeign(rule)) return;
    setPreview(null);
    setDraft({ rule: { ...rule }, isNew: false });
  }

  async function previewDraft() {
    if (!draft) return;
    await s.run(
      "rule-preview",
      async () => {
        setPreview(await alertsApi.previewRule(draft.rule));
      },
      t("alerts.rulePreviewReady"),
    );
  }

  function updateDraft(next: Partial<AlertRule>) {
    setPreview(null);
    setDraft((current) =>
      current ? { ...current, rule: { ...current.rule, ...next } } : current,
    );
  }

  /** 切换对象类型：目标作废，指标也必须换成新类型支持的 */
  function draftChangeTargetType(nextType: string) {
    if (!draft) return;
    const allowed = metricsFor(nextType);
    const current = allowed.find((metric) => metric.value === draft.rule.metric);
    const metric = current?.value ?? allowed[0]?.value ?? "cpu";
    const spec = allowed.find((item) => item.value === metric);
    updateDraft({
      target_type: nextType,
      target: "*",
      metric,
      threshold: spec && spec.kind !== "state" ? spec.default : 0,
    });
  }

  /** 切换指标：阈值按新指标的量纲重设（168 小时不能当成 168%） */
  function draftChangeMetric(nextMetric: string) {
    const spec = metricOptionOf(nextMetric, t);
    updateDraft({
      metric: nextMetric,
      threshold: spec && spec.kind !== "state" ? spec.default : 0,
    });
  }

  function applyDraft() {
    if (!draft || !canManage) return;
    const name = draft.rule.name.trim();
    if (!name) return;
    const spec = metricOptionOf(draft.rule.metric, t);
    const rawThreshold = Number(draft.rule.threshold);
    const threshold =
      spec && spec.kind !== "state"
        ? Math.min(spec.hi, Math.max(spec.lo, Number.isFinite(rawThreshold) ? rawThreshold : spec.default))
        : 0;
    const next: AlertRule = { ...draft.rule, name, threshold };

    if (draft.isNew) {
      setRules((list) => [next, ...(list ?? [])]);
      /* 清掉筛选再回第一页：新规则多半不匹配当前关键词，留着会让人以为
         「点了添加却没加上」 */
      resetFilters();
      rulePage.setPage(1);
    } else {
      setRules((list) =>
        list ? list.map((rule) => (rule.id === next.id ? next : rule)) : list,
      );
    }
    setDraft(null);
  }

  /* 抽屉里的目标下拉：当前目标可能已不在列表里，补一条说明项 */
  const draftTargetOptions = useMemo(() => {
    if (!draft) return [];
    const list =
      targetOptions[(draft.rule.target_type as keyof typeof targetOptions) ?? "node"] ??
      targetOptions.node;
    if (list.some((option) => option.value === draft.rule.target)) return list;
    const legacy = !String(draft.rule.target || "").includes(":");
    return [
      {
        label: legacy
          ? t("alerts.legacyTarget", { name: draft.rule.target })
          : t("alerts.notInList", { name: draft.rule.target }),
        value: draft.rule.target,
      },
      ...list,
    ];
  }, [draft?.rule.target_type, draft?.rule.target, targetOptions, t]);

  const draftMetrics = draft
    ? metrics.filter((metric) =>
        metric.targets.includes(draft.rule.target_type as TargetType),
      )
    : [];
  const draftSpec = draft ? metricOptionOf(draft.rule.metric, t) : undefined;
  const draftCondition = draft ? ruleConditionOf(draft.rule, t) : null;
  const draftLevel = draft ? ruleLevelOf(draft.rule) : null;
  const overridesEnabled = query.data?.rule_overrides_enabled !== false;
  /* 模板页签：指标例外优先，其次所属资源域；未知指标仍用 "*" 兜底 */
  const tplSection = draft ? tplSectionFor(draft.rule.metric) : "*";
  const draftNameMissing = !!draft && !draft.rule.name.trim();

  return (
    <>
      {/* ---- 概览：数字本身就是筛选入口 ---- */}
      <StatStrip columns={4} label={t("alerts.rulesTitle")}>
        <StatCell
          label={t("alerts.rulesStatTotal")}
          value={rules === null ? "—" : ruleList.length}
          hint={t("alerts.rulesStatTotalHint")}
          icon={<IconAlert size={18} />}
          tone="accent"
          loading={rules === null}
          onClick={resetFilters}
          expanded={!filtersActive}
        />
        <StatCell
          label={t("alerts.rulesStatEnabled")}
          value={rules === null ? "—" : enabledCount}
          hint={t("alerts.rulesStatEnabledHint")}
          icon={<IconPlay size={18} />}
          tone="success"
          loading={rules === null}
          onClick={() => pickStatus("on")}
          expanded={statusFilter === "on"}
        />
        <StatCell
          label={t("alerts.rulesStatDisabled")}
          value={rules === null ? "—" : ruleList.length - enabledCount}
          hint={t("alerts.rulesStatDisabledHint")}
          icon={<IconPause size={18} />}
          tone={ruleList.length - enabledCount > 0 ? "warning" : "neutral"}
          loading={rules === null}
          onClick={() => pickStatus("off")}
          expanded={statusFilter === "off"}
        />
        <StatCell
          label={t("alerts.rulesStatCritical")}
          value={rules === null ? "—" : criticalCount}
          hint={t("alerts.rulesStatCriticalHint")}
          icon={<IconShield size={18} />}
          tone={criticalCount > 0 ? "danger" : "neutral"}
          loading={rules === null}
          onClick={() => pickLevel("critical")}
          expanded={levelFilter === "critical"}
        />
      </StatStrip>

      <Card className="page-block alert-card alert-rules-card" id="alert-rules">
        <CardHeader
          title={t("alerts.rulesCardTitle")}
          subtitle={
            isAdmin ? t("alerts.rulesSubtitleAdmin") : t("alerts.rulesSubtitleUser")
          }
          icon={<IconAlert size={16} />}
          actions={
            <>
              <Button
                variant="secondary"
                size="sm"
                icon={<IconPlus size={14} />}
                disabled={!canManage}
                onClick={openCreate}
              >
                {t("alerts.addRule")}
              </Button>
              {/* 没有改动时按钮直接显示「已保存」并禁用：蓝色主按钮一直亮着，
                  会让人以为还有东西没提交 */}
              <Button
                variant={rulesDirty ? "primary" : "secondary"}
                size="sm"
                icon={rulesDirty ? <IconSave size={14} /> : <IconCheck size={14} />}
                loading={busy === "rules"}
                disabled={!canManage || !rulesDirty}
                title={rulesDirty ? undefined : t("alerts.rulesNoChanges")}
                onClick={() => void saveRules()}
              >
                {rules === null
                  ? t("alerts.saveRules")
                  : rulesDirty
                    ? t("alerts.saveRules")
                    : t("alerts.rulesSavedState")}
              </Button>
            </>
          }
        />

        {/* 筛选与搜索：控件集中一条横线，窄屏自动换行 */}
        <div className="alert-rules-toolbar">
          <Input
            value={ruleQueryInput}
            onChange={(event) => setRuleQueryInput(event.target.value)}
            prefix={<IconSearch size={14} />}
            suffix={
              ruleQueryInput ? (
                <button
                  type="button"
                  className="alert-rules-search-clear"
                  aria-label={t("alerts.rulesSearchClear")}
                  onClick={() => setRuleQueryInput("")}
                >
                  <IconClose size={13} />
                </button>
              ) : null
            }
            placeholder={t("alerts.searchRulesPlaceholder")}
            aria-label={t("alerts.searchRulesPlaceholder")}
            block={false}
            className="alert-rules-search"
          />
          <Select
            className="alert-rules-filter"
            value={statusFilter}
            onChange={(event) => pickStatus(event.target.value as StatusFilter)}
            options={[
              { label: t("alerts.rulesFilterStatusAll"), value: "all" },
              { label: t("alerts.stateEnabled"), value: "on" },
              { label: t("alerts.chStatusOff"), value: "off" },
            ]}
            aria-label={t("alerts.rulesFilterStatus")}
          />
          <Select
            className="alert-rules-filter"
            value={typeFilter}
            onChange={(event) =>
              setTypeFilter(event.target.value as "all" | TargetType)
            }
            options={[
              { label: t("alerts.rulesFilterTypeAll"), value: "all" },
              ...types.map((item) => ({ label: item.label, value: item.value })),
            ]}
            aria-label={t("alerts.rulesFilterType")}
          />
          <Select
            className="alert-rules-filter"
            value={levelFilter}
            onChange={(event) => setLevelFilter(event.target.value as "all" | RuleLevel)}
            options={[
              { label: t("alerts.rulesFilterLevelAll"), value: "all" },
              { label: t("alerts.ruleLevel.critical"), value: "critical" },
              { label: t("alerts.ruleLevel.major"), value: "major" },
              { label: t("alerts.ruleLevel.info"), value: "info" },
            ]}
            aria-label={t("alerts.rulesFilterLevel")}
          />
          <Select
            className="alert-rules-filter alert-rules-sort"
            value={sort}
            onChange={(event) => setSort(event.target.value as RuleSort)}
            options={[
              { label: `${t("alerts.rulesSort")}：${t("alerts.rulesSortDefault")}`, value: "default" },
              { label: `${t("alerts.rulesSort")}：${t("alerts.rulesSortName")}`, value: "name" },
              { label: `${t("alerts.rulesSort")}：${t("alerts.rulesSortLevel")}`, value: "level" },
              { label: `${t("alerts.rulesSort")}：${t("alerts.rulesSortStatus")}`, value: "status" },
              { label: `${t("alerts.rulesSort")}：${t("alerts.rulesSortMetric")}`, value: "metric" },
            ]}
            aria-label={t("alerts.rulesSort")}
          />
          {filtersActive ? (
            <Button
              variant="ghost"
              size="sm"
              icon={<IconFilter size={14} />}
              onClick={resetFilters}
            >
              {t("alerts.rulesFilterReset")}
            </Button>
          ) : null}
        </div>

        <div className="alert-rules-subbar">
          <span className="alert-rules-subbar-text">
            {t("alerts.rulesSummary", {
              total: ruleList.length,
              on: enabledCount,
            })}
            {filteredRules.length !== ruleList.length ? (
              <span className="alert-rules-filtered">
                {t("alerts.rulesFiltered", { n: filteredRules.length })}
              </span>
            ) : null}
          </span>
          {editableRuleCount > 0 ? (
            <span className="alert-rules-bulk" title={t("alerts.rulesBulkHint")}>
              <Button
                variant="ghost"
                size="sm"
                icon={<IconCheck size={14} />}
                onClick={() => setAllRulesEnabled(true)}
              >
                {t("alerts.enableAll")}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                icon={<IconPause size={14} />}
                onClick={() => setAllRulesEnabled(false)}
              >
                {t("alerts.disableAll")}
              </Button>
            </span>
          ) : null}
        </div>

        {/* 未保存提醒：整页最显眼的一条反馈，附撤销出口 */}
        {rulesDirty ? (
          <div className="alert-rules-dirty" role="status">
            <span className="alert-rules-dirty-icon" aria-hidden="true">
              <IconAlert size={16} />
            </span>
            <div className="alert-rules-dirty-text">
              <strong>{t("alerts.rulesDirtyTitle")}</strong>
              <span>{t("alerts.rulesDirtyBody", { n: dirtyCount || 1 })}</span>
            </div>
            <div className="alert-rules-dirty-actions">
              <Button
                variant="ghost"
                size="sm"
                disabled={busy === "rules"}
                onClick={() => setDiscardOpen(true)}
              >
                {t("alerts.rulesDirtyDiscard")}
              </Button>
              <Button
                variant="primary"
                size="sm"
                icon={<IconSave size={14} />}
                loading={busy === "rules"}
                onClick={() => void saveRules()}
              >
                {t("alerts.saveRules")}
              </Button>
            </div>
          </div>
        ) : null}

        {/* 宿主机列表读不到（PVE 连不上）时，「宿主机」这一档选不出具体主机 */}
        {hostListUnavailable ? (
          <Notice tone="info" title={t("alerts.nodesUnavailableTitle")}>
            {t("alerts.nodesUnavailable")}
          </Notice>
        ) : null}

        {/* 删除只改本地，保存前都能反悔 */}
        {lastDeletedRule ? (
          <Notice tone="info" title={t("alerts.ruleRemovedTitle")}>
            <span className="alert-undo-row">
              <span>
                {t("alerts.ruleRemoved", {
                  name: lastDeletedRule.rule.name || t("alerts.fallbackAlarm"),
                })}
              </span>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  setRules((list) => {
                    if (!list) return list;
                    const next = [...list];
                    next.splice(lastDeletedRule.index, 0, lastDeletedRule.rule);
                    return next;
                  });
                  setLastDeletedRule(null);
                }}
              >
                {t("alerts.undoRemove")}
              </Button>
            </span>
          </Notice>
        ) : null}

        {rules === null ? (
          <div className="alert-rules-skeleton" aria-hidden="true">
            {[0, 1, 2, 3].map((row) => (
              <div className="alert-rules-skeleton-row" key={row}>
                <span className="skeleton skeleton-text" />
                <span className="skeleton skeleton-text" />
                <span className="skeleton skeleton-text" />
              </div>
            ))}
          </div>
        ) : ruleList.length === 0 ? (
          <EmptyState
            icon={<IconAlert size={32} />}
            title={t("alerts.rulesEmptyTitle")}
            description={t("alerts.rulesEmptyHint")}
            action={
              canManage ? (
                <Button
                  variant="primary"
                  size="sm"
                  icon={<IconPlus size={14} />}
                  onClick={openCreate}
                >
                  {t("alerts.addRule")}
                </Button>
              ) : undefined
            }
          />
        ) : filteredRules.length === 0 ? (
          <EmptyState
            icon={<IconSearch size={32} />}
            title={t("alerts.rulesNoMatchTitle")}
            description={t("alerts.rulesNoMatchHint")}
            action={
              <Button variant="secondary" size="sm" onClick={resetFilters}>
                {t("alerts.rulesFilterReset")}
              </Button>
            }
          />
        ) : (
          <>
            <div className="alert-rules-list">
              <div className="alert-rules-list-head" aria-hidden="true">
                <span>{t("alerts.rulesColRule")}</span>
                <span>{t("alerts.rulesColMetric")}</span>
                <span>{t("alerts.rulesColCondition")}</span>
                <span>{t("alerts.rulesColLevel")}</span>
                <span>{t("alerts.rulesColStatus")}</span>
                <span className="alert-rules-col-actions">
                  {t("alerts.colActions")}
                </span>
              </div>
              <ul className="alert-rules-rows">
                {rulePage.rows.map((rule) => {
                  const index = ruleList.indexOf(rule);
                  const readonly = isForeign(rule) || !canManage;
                  const level = ruleLevelOf(rule);
                  const condition = ruleConditionOf(rule, t);
                  const metric = metricMap[rule.metric];
                  const type = typeMeta[rule.target_type];
                  const editState = ruleEditState(rule);
                  const targetText = targetLabelOf(rule);
                  const nowSec = Date.now() / 1000;
                  const window = rule.maintenance;
                  const maintenanceActive =
                    !!window &&
                    window.start > 0 &&
                    window.end > window.start &&
                    window.start <= nowSec &&
                    nowSec < window.end;
                  const silenced =
                    Number(rule.silence_until || 0) > nowSec || maintenanceActive;
                  return (
                    <li
                      className={[
                        "alert-rules-row",
                        rule.enabled ? "" : "is-off",
                        readonly ? "is-readonly" : "",
                        editState ? `is-${editState}` : "",
                        dragId === rule.id ? "is-dragging" : "",
                        dropHint?.id === rule.id
                          ? dropHint.after
                            ? "is-drop-after"
                            : "is-drop-before"
                          : "",
                      ]
                        .filter(Boolean)
                        .join(" ")}
                      key={rule.id}
                      data-rule-id={rule.id}
                    >
                      <button
                        type="button"
                        className={
                          "alert-rules-drag" +
                          (canReorder ? "" : " is-locked")
                        }
                        aria-label={`${t("alerts.rulesDragHandle")}：${
                          rule.name || t("alerts.fallbackAlarm")
                        }`}
                        aria-disabled={!canReorder}
                        title={
                          canReorder
                            ? t("alerts.rulesDragHint")
                            : t("alerts.rulesDragLocked")
                        }
                        onPointerDown={(event) =>
                          onDragPointerDown(event, rule.id)
                        }
                        onPointerMove={onDragPointerMove}
                        onPointerUp={onDragPointerUp}
                        onPointerCancel={resetDrag}
                        onKeyDown={(event) => onHandleKeyDown(event, rule.id)}
                      >
                        <IconGrip size={14} />
                      </button>
                      <div className="alert-rules-ident">
                        <div className="alert-rules-name-line">
                          <button
                            type="button"
                            className="alert-rules-name"
                            disabled={readonly}
                            title={
                              readonly
                                ? t("alerts.readonly")
                                : t("alerts.rulesOpenEditor")
                            }
                            onClick={() => openEdit(rule)}
                          >
                            {rule.name || t("alerts.fallbackAlarm")}
                          </button>
                          {editState === "new" ? (
                            <Badge variant="accent" size="sm">
                              {t("alerts.rulesNewBadge")}
                            </Badge>
                          ) : null}
                          {editState === "edited" ? (
                            <Badge variant="warning" size="sm" dot>
                              {t("alerts.rulesEditedBadge")}
                            </Badge>
                          ) : null}
                          {isForeign(rule) ? (
                            <Badge variant="neutral" size="sm">
                              {t("alerts.readonly")}
                            </Badge>
                          ) : null}
                          {silenced ? (
                            <Badge variant="warning" size="sm" dot>
                              {t("alerts.ruleSilencedBadge")}
                            </Badge>
                          ) : null}
                        </div>
                        <div className="alert-rules-meta">
                          <span className="alert-rules-type">
                            {type?.icon}
                            {type?.label ?? rule.target_type}
                          </span>
                          <span className="alert-rules-target" title={targetText}>
                            {targetText}
                          </span>
                          <span className="alert-rules-notify">
                            <IconChat size={12} />
                            {ruleChannelSummary(rule, t)}
                          </span>
                          {showOwner ? (
                            <span className="alert-rules-owner">
                              <IconUser size={12} />
                              {rule.username || ownUsername || "-"}
                            </span>
                          ) : null}
                        </div>
                      </div>

                      <div
                        className="alert-rules-metric"
                        data-label={t("alerts.rulesColMetric")}
                      >
                        <span className="alert-rules-metric-icon" aria-hidden="true">
                          {metric?.icon ?? <IconAlert size={14} />}
                        </span>
                        <span className="alert-rules-metric-label">
                          {metric?.label ?? rule.metric}
                        </span>
                      </div>

                      <div
                        className="alert-rules-condition"
                        data-label={t("alerts.rulesColCondition")}
                        title={condition.text}
                      >
                        {condition.state ? (
                          <span className="alert-rules-cond-state">
                            {condition.text}
                          </span>
                        ) : (
                          <>
                            <span className="alert-rules-op">
                              {condition.operator}
                            </span>
                            <span className="alert-rules-cond-value">
                              {condition.value}
                            </span>
                          </>
                        )}
                      </div>

                      <div
                        className="alert-rules-level"
                        data-label={t("alerts.rulesColLevel")}
                      >
                        <Badge
                          variant={LEVEL_VARIANT[level]}
                          size="sm"
                          dot
                          title={t("alerts.rulesLevelHint")}
                        >
                          {t(RULE_LEVEL_KEYS[level])}
                        </Badge>
                      </div>

                      <div
                        className="alert-rules-state"
                        data-label={t("alerts.rulesColStatus")}
                      >
                        <span className="alert-rules-state-inner">
                          <Switch
                            checked={rule.enabled}
                            disabled={readonly}
                            ariaLabel={`${t("alerts.rulesEnableLabel")} ${
                              rule.name || t("alerts.fallbackAlarm")
                            }`}
                            onChange={(next) => patch(rule, { enabled: next })}
                          />
                          <span className="alert-rules-state-text">
                            {rule.enabled
                              ? t("alerts.stateEnabled")
                              : t("alerts.chStatusOff")}
                          </span>
                        </span>
                      </div>

                      <div className="alert-rules-actions">
                        <IconButton
                          label={
                            readonly
                              ? t("alerts.readonly")
                              : t("alerts.rulesOpenEditor")
                          }
                          disabled={readonly}
                          onClick={() => openEdit(rule)}
                        >
                          <IconEdit size={15} />
                        </IconButton>
                        <IconButton
                          label={
                            readonly
                              ? t("alerts.deleteRuleReadonly")
                              : t("alerts.deleteRule")
                          }
                          className="alert-rules-delete"
                          disabled={readonly}
                          onClick={() => setDeleteRuleIndex(index)}
                        >
                          <IconTrash size={15} />
                        </IconButton>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
            <PagerBar pager={rulePage} />
          </>
        )}
      </Card>

      {/* ---- 规则编辑器（右侧抽屉） ---- */}
      <Drawer
        open={!!draft}
        onClose={() => setDraft(null)}
        title={
          draft?.isNew
            ? t("alerts.rulesCreateTitle")
            : t("alerts.rulesEditTitle")
        }
        subtitle={t("alerts.rulesEditorSubtitle")}
        width={560}
        footer={
          <div className="alert-rules-editor-footer">
            <Button variant="secondary" onClick={() => setDraft(null)}>
              {t("common.cancel")}
            </Button>
            <Button
              variant="primary"
              icon={draft?.isNew ? <IconPlus size={14} /> : <IconCheck size={14} />}
              disabled={!canManage || draftNameMissing}
              onClick={applyDraft}
            >
              {draft?.isNew
                ? t("alerts.rulesApplyCreate")
                : t("alerts.rulesApplyEdit")}
            </Button>
          </div>
        }
      >
        {draft ? (
          <div className="alert-rules-editor">
            <Input
              label={t("alerts.rulesNameLabel")}
              value={draft.rule.name}
              maxLength={80}
              autoFocus
              placeholder={t("alerts.rulesNamePlaceholder")}
              error={draftNameMissing ? t("alerts.rulesNameRequired") : undefined}
              onChange={(event) => updateDraft({ name: event.target.value })}
            />

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesTargetTypeLabel")}
              </div>
              <div
                className="alert-rules-type-grid"
                role="radiogroup"
                aria-label={t("alerts.rulesTargetTypeLabel")}
              >
                {types.map((item) => {
                  const selected = draft.rule.target_type === item.value;
                  const blocked =
                    !isAdmin && item.value !== "vm" && !selected;
                  return (
                    <button
                      key={item.value}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      className={`alert-rules-type-option ${
                        selected ? "is-selected" : ""
                      }`}
                      disabled={blocked}
                      onClick={() => draftChangeTargetType(item.value)}
                    >
                      <span className="alert-rules-type-icon" aria-hidden="true">
                        {item.icon}
                      </span>
                      <span>{item.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            <SearchableSelect
              label={t("alerts.rulesTargetLabel")}
              value={draft.rule.target}
              options={draftTargetOptions}
              hint={t("alerts.rulesTargetHint")}
              onChange={(event) => updateDraft({ target: event.target.value })}
            />

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesMetricLabel")}
              </div>
              <div
                className="alert-rules-metric-grid"
                role="radiogroup"
                aria-label={t("alerts.rulesMetricLabel")}
              >
                {draftMetrics.map((metric) => {
                  const selected = draft.rule.metric === metric.value;
                  return (
                    <button
                      key={metric.value}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      className={`alert-rules-metric-option ${
                        selected ? "is-selected" : ""
                      }`}
                      onClick={() => draftChangeMetric(metric.value)}
                    >
                      <span className="alert-rules-metric-icon" aria-hidden="true">
                        {metric.icon}
                      </span>
                      <span className="alert-rules-metric-option-label">
                        {metric.label}
                      </span>
                    </button>
                  );
                })}
              </div>
              {METRIC_HINT_KEYS[draft.rule.metric] ? (
                <div className="alert-rules-editor-hint">
                  {t(METRIC_HINT_KEYS[draft.rule.metric])}
                </div>
              ) : draft.rule.target_type === "vm" && draft.rule.metric === "disk" ? (
                <div className="alert-rules-editor-hint">
                  {t("alerts.vmDiskAgentHint")}
                </div>
              ) : null}
            </div>

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesConditionLabel")}
              </div>
              {isStateMetric(draft.rule.metric) ? (
                <div className="alert-rules-state-box">
                  <IconInfo size={16} aria-hidden="true" />
                  <div>
                    <strong>{t("alerts.rulesConditionState")}</strong>
                    <span>{t("alerts.stateAlarm")}</span>
                  </div>
                </div>
              ) : (
                <>
                  <div className="alert-rules-condition-editor">
                    <span className="alert-rules-op" aria-hidden="true">
                      {draftCondition?.operator}
                    </span>
                    <div className="input-wrap alert-rules-threshold-field">
                      <input
                        className="input"
                        type="number"
                        value={draft.rule.threshold}
                        min={draftSpec?.lo}
                        max={draftSpec?.hi}
                        step={draftSpec?.step ?? 1}
                        aria-label={t("alerts.rulesThresholdLabel")}
                        onChange={(event) =>
                          updateDraft({ threshold: Number(event.target.value) })
                        }
                      />
                    </div>
                    <span className="alert-rules-condition-unit">
                      {metricUnitText(draftSpec?.unit ?? "pct", t)}
                    </span>
                  </div>
                  <div className="alert-rules-editor-hint">
                    {draftSpec?.direction === "below"
                      ? t("alerts.rulesConditionBelow")
                      : t("alerts.rulesConditionAbove")}
                    {draftSpec
                      ? ` · ${t("alerts.rulesThresholdRange", {
                          lo: draftSpec.lo,
                          hi: draftSpec.hi,
                          unit: metricUnitText(draftSpec.unit, t),
                        })}`
                      : ""}
                  </div>
                </>
              )}
            </div>

            <div className="alert-rules-level-preview">
              <div className="alert-rules-level-preview-text">
                <div className="alert-rules-level-preview-label">
                  {t("alerts.rulesLevelLabel")}
                </div>
                <div className="alert-rules-level-preview-hint">
                  {t("alerts.rulesLevelHint")}
                </div>
              </div>
              {draftLevel ? (
                <Badge variant={LEVEL_VARIANT[draftLevel]} size="sm" dot>
                  {t(RULE_LEVEL_KEYS[draftLevel])}
                </Badge>
              ) : null}
            </div>

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesSeverityLabel")}
              </div>
              <Select
                value={draft.rule.severity || ""}
                options={[
                  { value: "", label: t("alerts.rulesSeverityAuto") },
                  ...(["critical", "major", "info"] as RuleLevel[]).map((level) => ({
                    value: level,
                    label: t(RULE_LEVEL_KEYS[level]),
                  })),
                ]}
                onChange={(event) =>
                  updateDraft({
                    severity: event.target.value as AlertRule["severity"],
                  })
                }
              />
              <div className="alert-rules-editor-hint">
                {t("alerts.rulesSeverityHint")}
              </div>
            </div>

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesNotifyChannelsLabel")}
              </div>
              {!overridesEnabled ? (
                <Notice tone="warning">{t("alerts.rulesOverridesOff")}</Notice>
              ) : null}
              <div className="alert-rules-channel-grid">
                {RULE_CHANNEL_IDS.map((channel) => (
                  <div className="alert-rules-channel-row" key={channel}>
                    <span className="alert-rules-channel-name">
                      {t(CHANNEL_LABELS[channel])}
                    </span>
                    <Select
                      value={ruleChannelsOf(draft.rule)[channel]}
                      options={[
                        {
                          value: "inherit",
                          label: t("alerts.ruleChannelInherit"),
                        },
                        { value: "on", label: t("alerts.ruleChannelOn") },
                        { value: "off", label: t("alerts.ruleChannelOff") },
                      ]}
                      onChange={(event) =>
                        updateDraft({
                          channels: {
                            ...ruleChannelsOf(draft.rule),
                            [channel]: event.target
                              .value as AlertRuleChannelState,
                          },
                        })
                      }
                    />
                  </div>
                ))}
              </div>
              <div className="alert-rules-editor-hint">
                {t("alerts.rulesNotifyChannelsHint")}
              </div>
            </div>

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesSilenceLabel")}
              </div>
              <Input
                type="datetime-local"
                value={epochToInput(draft.rule.silence_until)}
                onChange={(event) =>
                  updateDraft({ silence_until: inputToEpoch(event.target.value) })
                }
              />
              <div className="alert-rules-editor-hint">
                {t("alerts.rulesSilenceHint")}
              </div>
              <div className="alert-rules-inline-fields">
                <Input
                  type="datetime-local"
                  label={t("alerts.rulesMaintenanceStart")}
                  value={epochToInput(draft.rule.maintenance?.start)}
                  onChange={(event) =>
                    updateDraft({
                      maintenance: {
                        start: inputToEpoch(event.target.value),
                        end: draft.rule.maintenance?.end || 0,
                      },
                    })
                  }
                />
                <Input
                  type="datetime-local"
                  label={t("alerts.rulesMaintenanceEnd")}
                  value={epochToInput(draft.rule.maintenance?.end)}
                  onChange={(event) =>
                    updateDraft({
                      maintenance: {
                        start: draft.rule.maintenance?.start || 0,
                        end: inputToEpoch(event.target.value),
                      },
                    })
                  }
                />
              </div>
              <div className="alert-rules-editor-hint">
                {t("alerts.rulesMaintenanceHint")}
              </div>
            </div>

            <div className="alert-rules-editor-block">
              <div className="alert-rules-editor-label">
                {t("alerts.rulesTemplateLabel")}
              </div>
              <Select
                value={draft.rule.template_id || ""}
                options={[
                  { value: "", label: t("alerts.ruleTemplateNone") },
                  ...(query.data?.template_library ?? [])
                    .filter(
                      (entry) =>
                        entry.enabled !== false ||
                        draft.rule.template_id === entry.id,
                    )
                    .map((entry) => ({
                      value: entry.id,
                      label:
                        entry.enabled === false
                          ? `${entry.name} · ${t("alerts.sharedTemplateDisabled")}`
                          : entry.name,
                    })),
                ]}
                onChange={(event) =>
                  updateDraft({ template_id: event.target.value })
                }
              />
              <div className="alert-rules-editor-hint">
                {t("alerts.ruleTemplateLibraryHint")}
              </div>
              <div className="alert-rules-enable-row alert-rules-template-toggle">
                <div>
                  <div className="alert-rules-enable-label">
                    {t("alerts.ruleTemplateInline")}
                  </div>
                  <div className="alert-rules-enable-hint">
                    {t("alerts.ruleTemplateInlineHint")}
                  </div>
                </div>
                <Switch
                  checked={!!draft.rule.template?.enabled}
                  ariaLabel={t("alerts.ruleTemplateInline")}
                  onChange={(enabled) =>
                    updateDraft({
                      template: {
                        ...(draft.rule.template ?? {
                          subject: "",
                          body: {},
                          feishu: {},
                        }),
                        enabled,
                      },
                    })
                  }
                />
              </div>
              {draft.rule.template?.enabled ? (
                <div className="alert-rules-template-fields">
                  <Input
                    label={t("alerts.templateSubject")}
                    value={draft.rule.template.subject || ""}
                    maxLength={200}
                    placeholder={t("alerts.templateSubjectPlaceholder")}
                    onChange={(event) =>
                      updateDraft({
                        template: {
                          ...(draft.rule.template!),
                          subject: event.target.value,
                        },
                      })
                    }
                  />
                  <Textarea
                    label={t("alerts.templateBody")}
                    value={tplSections(draft.rule.template?.body)[tplSection] || ""}
                    rows={4}
                    maxLength={4000}
                    onChange={(event) =>
                      updateDraft({
                        template: {
                          ...(draft.rule.template!),
                          body: {
                            ...tplSections(draft.rule.template?.body),
                            [tplSection]: event.target.value,
                          },
                        },
                      })
                    }
                  />
                  <Textarea
                    label={t("alerts.templateFeishu")}
                    value={tplSections(draft.rule.template?.feishu)[tplSection] || ""}
                    rows={3}
                    maxLength={4000}
                    onChange={(event) =>
                      updateDraft({
                        template: {
                          ...(draft.rule.template!),
                          feishu: {
                            ...tplSections(draft.rule.template?.feishu),
                            [tplSection]: event.target.value,
                          },
                        },
                      })
                    }
                  />
                  <div className="alert-rules-preview-actions">
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={busy === "rule-preview"}
                      onClick={previewDraft}
                    >
                      {t("alerts.rulePreview")}
                    </Button>
                    <span className="alert-rules-editor-hint">
                      {t("alerts.rulePreviewHint")}
                    </span>
                  </div>
                  {preview ? (
                    <div className="alert-rules-preview">
                      <div className="alert-rules-preview-row">
                        <span>{t("alerts.templateSubject")}</span>
                        <strong>{preview.subject}</strong>
                      </div>
                      <pre>{preview.text}</pre>
                      {preview.feishu ? <pre>{preview.feishu}</pre> : null}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>

            <div className="alert-rules-enable-row">
              <div>
                <div className="alert-rules-enable-label">
                  {t("alerts.rulesEnableLabel")}
                </div>
                <div className="alert-rules-enable-hint">
                  {draft.rule.enabled
                    ? t("alerts.rulesEnableHint")
                    : t("alerts.rulesDisableHint")}
                </div>
              </div>
              <Switch
                checked={draft.rule.enabled}
                ariaLabel={t("alerts.rulesEnableLabel")}
                onChange={(enabled) => updateDraft({ enabled })}
              />
            </div>

            <Notice tone="info">{t("alerts.rulesEditorLocalHint")}</Notice>
          </div>
        ) : null}
      </Drawer>

      <ConfirmDialog
        open={discardOpen}
        danger
        irreversible={false}
        title={t("alerts.rulesDirtyDiscardTitle")}
        confirmText={t("alerts.rulesDirtyDiscard")}
        message={t("alerts.rulesDirtyDiscardBody")}
        onCancel={() => setDiscardOpen(false)}
        onConfirm={discardChanges}
      />

      <ConfirmDialog
        open={deleteRuleIndex !== null}
        danger
        irreversible={false}
        title={t("alerts.deleteRuleTitle")}
        confirmText={t("alerts.deleteRuleConfirm")}
        message={t("alerts.deleteRuleMessage", {
          name:
            deleteRuleIndex !== null
              ? rules?.[deleteRuleIndex]?.name || t("alerts.fallbackAlarm")
              : "",
        })}
        onCancel={() => setDeleteRuleIndex(null)}
        onConfirm={() => {
          if (deleteRuleIndex === null || !rules) return;
          const removed = rules[deleteRuleIndex];
          /* 列表在确认期间可能被保存 / 刷新改掉，越界时直接关掉，别塞 undefined */
          if (!removed) {
            setDeleteRuleIndex(null);
            return;
          }
          setLastDeletedRule({ rule: removed, index: deleteRuleIndex });
          setRules(rules.filter((_, k) => k !== deleteRuleIndex));
          setDeleteRuleIndex(null);
        }}
      />
    </>
  );
}
