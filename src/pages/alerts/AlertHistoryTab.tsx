/* ==========================================================================
   监控告警 — 告警历史子页面

   上半部分是「现在哪里在响」的只读概览，下半部分是完整的历史记录。
   两者放在同一个页签里，是因为它们回答的是同一个问题：出了什么事、什么时候
   出的、通知有没有发出去。
   ========================================================================== */

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Card, CardHeader, StatCell, StatStrip } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button } from "../../components/ui/Button";
import { Input, Select } from "../../components/ui/Input";
import { ConfirmDialog } from "../../components/ui/ConfirmDialog";
import { Notice } from "../../components/ui/EmptyState";
import {
  IconAlert,
  IconBell,
  IconCheck,
  IconChevronDown,
  IconPlug,
  IconSearch,
  IconShieldCheck,
  IconTrash,
} from "../../components/Icons";
import { PagerBar, usePaged } from "../../hooks/usePaged";
import { formatDateTime, formatRelative, usageColor } from "../../utils/format";
import { ApiError } from "../../api/client";
import { alertsApi } from "../../api/endpoints";
import type { MessageKey } from "../../i18n";
import type { AlertRecord } from "../../api/types";
import { useAlertsPage } from "./context";
import {
  CHANNEL_LABELS,
  INTERNAL_METRIC_LABELS,
  RULE_LEVEL_KEYS,
  RULE_LEVEL_RANK,
  channelIdsOf,
  deliveryMeta,
  formatMetricValue,
  isStateMetric,
  metricOptionOf,
  metricOptions,
  metricUnitText,
  ruleLevelOf,
  type RuleLevel,
} from "./shared";
import "../../styles/alerts-history.css";

const SECTION_ID = "alert-history";

/**
 * 历史行的严重级别。
 *
 * 新记录直接带写入时的级别（规则改了级别也不影响历史）；升级前的记录没有这一列，
 * 用与规则列表同一套 ``ruleLevelOf`` 按指标推导。内置来源（端口 / SSH / 校验等）
 * 不在规则指标表里，按「影响面」补一张表 —— 否则它们会一律落成「提示」。
 */
const HISTORY_LEVEL_HINTS: Record<string, RuleLevel> = {
  port_exposure: "critical",
  susp_process: "critical",
  ssh_fail: "critical",
  ssh_login: "critical",
  backup_integrity: "critical",
  backup_verify: "major",
  pbs_health: "critical",
  pbs_capacity: "major",
  quorum: "critical",
  quota: "major",
  certificate: "major",
};

/** 对象类型的中文名词：历史里 host / ssh / cluster / user 都有，不能一律当虚拟机 */
const TARGET_TYPE_KEYS: Record<string, MessageKey> = {
  vm: "alerts.targetVm",
  lxc: "alerts.targetVm",
  node: "alerts.targetNode",
  storage: "alerts.targetStorage",
  connection: "alerts.targetConnection",
  cert: "alerts.targetCert",
  host: "alerts.targetHost",
  ssh: "alerts.targetHost",
  cluster: "alerts.targetCluster",
  user: "alerts.targetUser",
};

function historyLevelOf(r: AlertRecord): RuleLevel {
  const explicit = String(r.severity || "");
  if (explicit === "critical" || explicit === "major" || explicit === "info") {
    return explicit;
  }
  const hinted = HISTORY_LEVEL_HINTS[String(r.metric || "")];
  if (hinted) return hinted;
  /* 其余按与规则列表同一套推导，避免两处对「严重」的口径不一致 */
  return ruleLevelOf({
    metric: String(r.metric || ""),
    threshold: Number(r.threshold ?? 0),
  });
}

type TimeRange = "all" | "24h" | "7d" | "30d";
type KindFilter = "all" | "alarm" | "recovery";
type SortMode = "time-desc" | "time-asc" | "level" | "object";

const RANGE_SECONDS: Record<TimeRange, number> = {
  all: 0,
  "24h": 24 * 3600,
  "7d": 7 * 24 * 3600,
  "30d": 30 * 24 * 3600,
};

export function AlertHistoryTab() {
  const s = useAlertsPage();
  const {
    t,
    query,
    nowTick,
    isAdmin,
    searchInput,
    setSearchInput,
    search,
    tenantId,
    setTenantId,
    tenants,
    clearHistoryOpen,
    setClearHistoryOpen,
    clearHistory,
    busy,
  } = s;

  const metrics = useMemo(() => metricOptions(t), [t]);
  const metricMap = useMemo(
    () => Object.fromEntries(metrics.map((m) => [m.value, m])),
    [metrics],
  );

  /* 历史列表直接用服务端给的数据。
     来源被静默（停推）的告警不会再进这张表 —— 后端在写入口就整条丢弃了
     （见 alerting.record），所以这里既不需要过滤，也不用再解释「隐藏了几条」：
     静默期间就是干净的零条。 */
  const records = query.data?.history ?? [];
  const activeAlarms = query.data?.active ?? [];

  /* 四个计数塞进一次遍历：原先各扫一遍 records，而这一页每几秒就拉一次历史
     （规则多、记录多时一次上千行），四遍就是白扫三遍。 */
  const { recoveryCount, alarmCount, failCount, repeatCount } = useMemo(() => {
    let recovery = 0;
    let failed = 0;
    let repeated = 0;
    for (const r of records) {
      if (r.kind === "recovery") recovery += 1;
      if (r.result !== "sent") failed += 1;
      /* 同一事件的重复提醒：记录里要数出来，否则「告警 8 条」会被读成触发了 8 次 */
      if (Number(r.is_repeat) === 1) repeated += 1;
    }
    return {
      recoveryCount: recovery,
      alarmCount: records.length - recovery,
      failCount: failed,
      repeatCount: repeated,
    };
  }, [records]);

  /* 「正在告警」与「历史条数」是两个数，混着看必然误会（「50 条待处理」里有
     一大半是早就恢复了的旧记录）。所以副标题把两者并列写出来。 */
  const activeTargets = useMemo(
    () => new Set(activeAlarms.map((a) => String(a.target || "")).filter(Boolean)),
    [activeAlarms],
  );
  const activeTargetCount = activeTargets.size;
  /* 只读概览：按「最近一次提醒」由近到远排前 5。
     后端 active.ts 是冷却锚点 / 最近推送时间，不是首次告警时间 ——
     所以不能说「挂得最久」，也不能拿它当「告警开始时间」。 */
  const activeRows = useMemo(
    () =>
      [...activeAlarms]
        .sort((a, b) => Number(b.ts ?? 0) - Number(a.ts ?? 0))
        .slice(0, 5),
    [activeAlarms],
  );
  const hiddenActiveCount = Math.max(0, activeAlarms.length - activeRows.length);
  const historySubtitle = [
    activeTargets.size > 0 ? t("alerts.activeObjects", { n: activeTargets.size }) : "",
    records.length > 0 ? t("alerts.totalRecords", { n: records.length }) : "",
    records.length > 0 ? t("alerts.alarmCount", { n: alarmCount }) : "",
    records.length > 0 ? t("alerts.recoveryCount", { n: recoveryCount }) : "",
    repeatCount > 0 ? t("alerts.repeatCount", { n: repeatCount }) : "",
    failCount > 0 ? t("alerts.failedCount", { n: failCount }) : "",
  ]
    .filter(Boolean)
    .join(" · ");

  /* 概览 → 历史：把对象名带进历史搜索并滚过去。
     概览只给结论不给去处的话，运维还得自己在 80 条里重新找一遍。 */
  function viewInHistory(term: string) {
    setSearchInput(term);
    window.requestAnimationFrame(() => {
      const reduce = window.matchMedia?.(
        "(prefers-reduced-motion: reduce)",
      ).matches;
      document.getElementById(SECTION_ID)?.scrollIntoView({
        behavior: reduce ? "auto" : "smooth",
        block: "start",
      });
      /* 键盘用户点完链接后焦点仍停在概览；把焦点交到历史搜索框 */
      const box = document.getElementById("alert-history-search");
      if (box instanceof HTMLInputElement) box.focus({ preventScroll: true });
    });
  }

  /* 筛选与排序都在**整份**数据上做，再交给分页切片：
     顺序反了的话，第 2 页里时间最新的那条永远排不到最前。 */
  const [levelFilter, setLevelFilter] = useState<"all" | RuleLevel>("all");
  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [timeRange, setTimeRange] = useState<TimeRange>("all");
  const [sortMode, setSortMode] = useState<SortMode>("time-desc");
  const [openId, setOpenId] = useState<number | null>(null);

  /* 告警正文可能很长（自定义模板上限 4000 字），只在展开时按 id 取一条：
     总览每隔几十秒轮询一次，80 条正文每次都重传是纯浪费。 */
  const detailQuery = useQuery({
    /* 独立前缀：清空历史后 invalidate ["alerts"] 不会连带把已删除的单条再拉一次 */
    queryKey: ["alert-history-record", openId] as const,
    queryFn: () => alertsApi.historyRecord(Number(openId)),
    enabled: openId !== null,
    staleTime: 60_000,
    retry: false,
  });

  /* 记录被清空 / 越权时后端统一给 404：重试永远不会成功，别让用户对着
     「载入失败 + 重试」空转，直接说清这条已经没了。 */
  const detailGone =
    detailQuery.error instanceof ApiError && detailQuery.error.status === 404;

  const visibleRecords = useMemo(() => {
    const span = RANGE_SECONDS[timeRange];
    const cutoff = span > 0 ? nowTick / 1000 - span : 0;
    return records.filter((r) => {
      if (levelFilter !== "all" && historyLevelOf(r) !== levelFilter) return false;
      if (kindFilter !== "all" && (r.kind ?? "alarm") !== kindFilter) return false;
      if (cutoff > 0 && Number(r.ts ?? 0) < cutoff) return false;
      return true;
    });
  }, [records, levelFilter, kindFilter, timeRange, nowTick]);

  const sortedRecords = useMemo(() => {
    const list = [...visibleRecords];
    list.sort((a, b) => {
      switch (sortMode) {
        case "time-asc":
          return Number(a.ts ?? 0) - Number(b.ts ?? 0);
        case "level":
          return (
            RULE_LEVEL_RANK[historyLevelOf(a)] -
              RULE_LEVEL_RANK[historyLevelOf(b)] ||
            Number(b.ts ?? 0) - Number(a.ts ?? 0)
          );
        case "object":
          return (
            String(a.target ?? "").localeCompare(String(b.target ?? ""), "zh-CN") ||
            Number(b.ts ?? 0) - Number(a.ts ?? 0)
          );
        default:
          return Number(b.ts ?? 0) - Number(a.ts ?? 0);
      }
    });
    return list;
  }, [visibleRecords, sortMode]);

  /* 归属作用域 / 搜索 / 任一筛选变化都回第一页；越界由 hook 自己夹住 */
  const histPage = usePaged(
    sortedRecords,
    `${isAdmin}|${search}|${tenantId}|${levelFilter}|${kindFilter}|${timeRange}|${sortMode}`,
  );

  const filtersActive =
    levelFilter !== "all" || kindFilter !== "all" || timeRange !== "all";

  function resetFilters() {
    setLevelFilter("all");
    setKindFilter("all");
    setTimeRange("all");
    setSortMode("time-desc");
  }

  /* 级别与指标标签在行摘要和详情里都要用，抽成一次查找 */
  function metricLabelOf(metric: string): string {
    const internalKey = INTERNAL_METRIC_LABELS[metric];
    return (
      metricMap[metric]?.label ??
      (internalKey ? t(internalKey) : metric || "—")
    );
  }

  const activeTone =
    query.isError || !query.data
      ? "neutral"
      : activeTargetCount > 0
        ? "danger"
        : "success";

  return (
    <>
      {/* 四个数字把「现在 / 这段时间」的态势先说清楚，下面的表格再展开细节。
          用全站统一的连体统计条（StatStrip）：一个外框、内部发丝线分格，
          与审计日志 / 网络等页面保持同一种视觉，不再并排四张独立卡片。 */}
      <StatStrip columns={4} label={t("alerts.historyTitle")}>
        <StatCell
          label={t("alerts.statActive")}
          value={query.data ? activeTargetCount : "—"}
          hint={t("alerts.statActiveHint")}
          icon={<IconAlert size={18} />}
          tone={activeTargetCount > 0 ? "danger" : "success"}
          loading={query.isLoading}
        />
        <StatCell
          label={t("alerts.statAlarms")}
          value={alarmCount}
          hint={t("alerts.statAlarmsHint")}
          icon={<IconBell size={18} />}
          tone="accent"
          loading={query.isLoading}
        />
        <StatCell
          label={t("alerts.statRecovered")}
          value={recoveryCount}
          hint={t("alerts.statRecoveredHint")}
          icon={<IconCheck size={18} />}
          tone="success"
          loading={query.isLoading}
        />
        <StatCell
          label={t("alerts.statFailed")}
          value={failCount}
          hint={t("alerts.statFailedHint")}
          icon={<IconPlug size={18} />}
          tone={failCount > 0 ? "danger" : "neutral"}
          loading={query.isLoading}
        />
      </StatStrip>

      {/* 当前告警：只读概览，把「现在哪里在响」提到最前。
          不新增任何控件 —— 数据来自上面已经取回的 active 列表。 */}
      <Card className="page-block alert-card alert-active" collapsible={false}>
        <CardHeader
          title={t("alerts.currentTitle")}
          subtitle={t("alerts.currentSubtitle")}
          icon={<IconAlert size={16} />}
          actions={
            <>
              {/* 数据新鲜度用查询时间，而不是「最新一条告警的时间」：
                  后者在长时间无告警时会显示「更新于 3 天前」，看起来像面板卡死。 */}
              {query.dataUpdatedAt > 0 ? (
                <span className="alert-active-updated">
                  {t("alerts.updatedAt", {
                    time: formatRelative(query.dataUpdatedAt, nowTick),
                  })}
                </span>
              ) : null}
              <Badge variant={activeTone} size="sm" dot>
                {query.isError
                  ? t("alerts.currentUnknown")
                  : !query.data
                    ? t("alerts.currentLoading")
                    : activeTargetCount > 0
                      ? t("alerts.currentSummary", {
                          n: activeTargetCount,
                          m: activeAlarms.length,
                        })
                      : t("alerts.currentClear")}
              </Badge>
            </>
          }
        />

        {/* 四态：加载 / 失败且无缓存 / 失败但有缓存（保留最后已知 + 过期提示）/ 正常。
            绝不在「还不知道」时显示成「当前正常」。 */}
        {!query.data && query.isError ? (
          <p className="alert-active-empty" role="status">
            {t("alerts.currentError")}
          </p>
        ) : !query.data ? (
          <p className="alert-active-empty" role="status">
            {t("alerts.currentLoadingBody")}
          </p>
        ) : (
          <>
            {/* 断连时不要把最后已知的告警清空 —— 那是事故期间最需要看的东西 */}
            {query.isError ? (
              <Notice tone="warning" title={t("alerts.currentStaleTitle")}>
                {t("alerts.currentStale", {
                  time: formatRelative(query.dataUpdatedAt, nowTick),
                })}
              </Notice>
            ) : null}
            {activeRows.length === 0 ? (
              <div className="alert-clear" role="status">
                <span className="alert-clear-icon" aria-hidden="true">
                  <IconShieldCheck size={20} />
                </span>
                <div>
                  <div className="alert-clear-title">{t("alerts.currentEmpty")}</div>
                  <div className="alert-clear-hint">{t("alerts.currentEmptyHint")}</div>
                </div>
              </div>
            ) : (
              <>
                {/* 列头：四段内容靠位置记忆太累，给一排 12px 的轻列名即可 */}
                <div className="alert-active-columns" aria-hidden="true">
                  <span>{t("alerts.colObject")}</span>
                  <span>{t("alerts.colMetric")}</span>
                  <span>{t("alerts.colValue")}</span>
                  <span>{t("alerts.currentLastNotified")}</span>
                </div>
                <ul className="alert-active-list">
                  {activeRows.map((item) => {
                    const metric = String(item.metric ?? "");
                    const state = isStateMetric(metric);
                    const internalKey = INTERNAL_METRIC_LABELS[metric];
                    const metricLabel =
                      metricMap[metric]?.label ??
                      (internalKey ? t(internalKey) : metric || "—");
                    const vmId =
                      item.vmid != null && String(item.vmid) !== ""
                        ? String(item.vmid)
                        : "";
                    /* 兼容两种口径：正常是 VM 名；旧数据可能是 0:pve1:103 这种 ref。 */
                    const targetText = String(item.target ?? "");
                    const looksLikeRef = /^[^:]*:[^:]+:/.test(targetText);
                    const primary =
                      (!looksLikeRef && targetText) ||
                      (item.node && vmId
                        ? `${item.node} / VM ${vmId}`
                        : item.node || item.ip || targetText || "—");
                    /* 第二行给出节点与 VMID —— VM 名不再只藏在 hover 的 title 里 */
                    const metaParts: string[] = [];
                    if (item.node && item.node !== primary) metaParts.push(item.node);
                    if (vmId) metaParts.push(`VM ${vmId}`);
                    const meta = metaParts.join(" · ");
                    return (
                      <li className="alert-active-item" key={item.alarm_key}>
                        <span className="alert-active-target" title={meta || undefined}>
                          <span className="alert-active-target-line">
                            {/* 概览不能是死路：点对象名 → 带进历史搜索并滚过去。 */}
                            {!looksLikeRef && item.target ? (
                              <button
                                type="button"
                                className="alert-active-target-name alert-active-link"
                                onClick={() => viewInHistory(item.target!)}
                                title={t("alerts.currentViewHistory", { name: primary })}
                              >
                                {primary}
                              </button>
                            ) : (
                              <span className="alert-active-target-name">{primary}</span>
                            )}
                            {isAdmin && item.username ? (
                              <Badge variant="neutral" size="sm">
                                {item.username}
                              </Badge>
                            ) : null}
                          </span>
                          {meta ? (
                            <span className="alert-active-target-meta">{meta}</span>
                          ) : null}
                        </span>
                        <span className="alert-active-metric">{metricLabel}</span>
                        <span className="alert-active-value">
                          {state
                            ? t("alerts.stateAbnormal")
                            : formatMetricValue(String(item.metric || ""), Number(item.value ?? 0), t)}
                          {!state ? (
                            <span className="alert-active-threshold">
                              {t("alerts.threshold", {
                                n:
                                  metricOptionOf(String(item.metric || ""), t)?.unit === "pct"
                                    ? String(Math.round(Number(item.threshold ?? 0)))
                                    : Number(item.threshold ?? 0),
                                unit: metricUnitText(
                                  metricOptionOf(String(item.metric || ""), t)?.unit ?? "pct",
                                  t,
                                ),
                              })}
                            </span>
                          ) : null}
                        </span>
                        <span className="alert-active-time">
                          {formatRelative(item.ts, nowTick)}
                        </span>
                      </li>
                    );
                  })}
                </ul>
                <div className="alert-active-footer">
                  {hiddenActiveCount > 0 ? (
                    <span className="alert-active-more">
                      {t("alerts.currentMore", { n: hiddenActiveCount })}
                    </span>
                  ) : null}
                  <button
                    type="button"
                    className="alert-active-viewall"
                    onClick={() => viewInHistory("")}
                  >
                    {t("alerts.currentViewAll")}
                  </button>
                </div>
              </>
            )}
          </>
        )}
      </Card>

      <Card className="page-block alert-card" id={SECTION_ID}>
        <CardHeader
          title={t("alerts.historyTitle")}
          subtitle={historySubtitle || undefined}
          icon={<IconAlert size={16} />}
        />

        {/* 搜索、租户、四个筛选、计数与清空统一一行；窄屏才折行 */}
        <div
          className="alert-history-filters"
          role="group"
          aria-label={t("alerts.historyFilterLabel")}
        >
          {/* 管理员按租户筛：规则 / 历史 / 进行中告警一起收窄（后端同一份
              overview 返回）。 */}
          {isAdmin ? (
            <Select
              style={{ width: 120 }}
              value={tenantId}
              onChange={(e) => setTenantId(e.target.value)}
              options={[
                { label: t("alerts.tenantAll"), value: "" },
                ...(tenants ?? []).map((item) => ({
                  label: item.name || item.id,
                  value: item.id,
                })),
              ]}
              aria-label={t("alerts.fieldTenant")}
              title={t("alerts.tenantFilterHint")}
            />
          ) : null}
          <Input
            id="alert-history-search"
            style={{ width: 170 }}
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            prefix={<IconSearch size={14} />}
            placeholder={t("alerts.searchPlaceholder")}
            aria-label={t("alerts.searchPlaceholder")}
            block={false}
          />
          <Select
            value={levelFilter}
            onChange={(e) =>
              setLevelFilter(e.target.value as "all" | RuleLevel)
            }
            options={[
              { label: t("alerts.historyFilterAll"), value: "all" },
              ...(["critical", "major", "info"] as RuleLevel[]).map((level) => ({
                label: t(RULE_LEVEL_KEYS[level]),
                value: level,
              })),
            ]}
            aria-label={t("alerts.historyFilterLevel")}
          />
          <Select
            value={kindFilter}
            onChange={(e) => setKindFilter(e.target.value as KindFilter)}
            options={[
              { label: t("alerts.historyKindAll"), value: "all" },
              { label: t("alerts.historyKindAlarm"), value: "alarm" },
              { label: t("alerts.historyKindRecovery"), value: "recovery" },
            ]}
            aria-label={t("alerts.historyFilterKind")}
          />
          <Select
            value={timeRange}
            onChange={(e) => setTimeRange(e.target.value as TimeRange)}
            options={[
              { label: t("alerts.historyTimeAll"), value: "all" },
              { label: t("alerts.historyTime24h"), value: "24h" },
              { label: t("alerts.historyTime7d"), value: "7d" },
              { label: t("alerts.historyTime30d"), value: "30d" },
            ]}
            aria-label={t("alerts.historyFilterTime")}
          />
          <Select
            value={sortMode}
            onChange={(e) => setSortMode(e.target.value as SortMode)}
            options={[
              { label: t("alerts.historySortTimeDesc"), value: "time-desc" },
              { label: t("alerts.historySortTimeAsc"), value: "time-asc" },
              { label: t("alerts.historySortLevel"), value: "level" },
              { label: t("alerts.historySortObject"), value: "object" },
            ]}
            aria-label={t("alerts.historySortLabel")}
          />
          <span className="alert-history-count" aria-live="polite">
            {filtersActive
              ? t("alerts.historyFilteredCount", {
                  shown: sortedRecords.length,
                  total: records.length,
                })
              : t("alerts.totalRecords", { n: records.length })}
          </span>
          <Button
            variant="ghost"
            size="sm"
            className="alert-danger-action"
            icon={<IconTrash size={14} />}
            loading={busy === "clear"}
            /* 搜索时禁用：确认框里的条数用的是当前列表长度，筛选状态下
               那个数字与「将要删掉多少」对不上 */
            disabled={!!search || records.length === 0}
            title={search ? t("alerts.clearHistorySearching") : undefined}
            onClick={() => setClearHistoryOpen(true)}
          >
            {t("alerts.clearHistory")}
          </Button>
        </div>

        {query.isLoading && records.length === 0 ? (
          <ul className="alert-history-list" aria-busy="true">
            {Array.from({ length: 4 }, (_, index) => (
              <li className="alert-history-skeleton" key={index}>
                <span className="skeleton" />
              </li>
            ))}
          </ul>
        ) : sortedRecords.length === 0 ? (
          <div className="alert-history-empty">
            <span className="alert-history-empty-icon" aria-hidden="true">
              <IconSearch size={18} />
            </span>
            <strong>
              {records.length === 0
                ? search
                  ? t("alerts.historyEmptySearch", { q: search })
                  : t("alerts.historyEmpty")
                : t("alerts.historyNoMatchTitle")}
            </strong>
            <span>
              {records.length === 0
                ? search
                  ? ""
                  : t("alerts.historyEmptyHint")
                : t("alerts.historyNoMatchHint")}
            </span>
            {records.length > 0 && (filtersActive || search) ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  resetFilters();
                  setSearchInput("");
                }}
              >
                {t("alerts.historyResetFilters")}
              </Button>
            ) : null}
          </div>
        ) : (
          <>
            <div className="alert-history-head" aria-hidden="true">
              <span>{t("alerts.historyDetailLevel")}</span>
              <span>{t("alerts.historyDetailName")}</span>
              <span>{t("alerts.historyDetailObject")}</span>
              <span>{t("alerts.historyDetailMetric")}</span>
              <span>{t("alerts.colChannel")}</span>
              <span>{t("alerts.historyDetailDelivery")}</span>
              <span className="alert-history-time-head">
                {t("alerts.historyDetailTime")}
              </span>
              <span />
            </div>
            <ul className="alert-history-list">
              {histPage.rows.map((r) => {
              const level = historyLevelOf(r);
              const meta = deliveryMeta(r, t);
              const channels = channelIdsOf(r.channel);
              const metric = String(r.metric || "");
              const state = isStateMetric(metric);
              const value = Number(r.value ?? 0);
              const threshold = Number(r.threshold ?? 0);
              const opt = metricOptionOf(metric, t);
              const recovered = r.kind === "recovery";
              const valueText = state
                ? recovered
                  ? t("alerts.recoveredOk")
                  : t("alerts.stateAbnormal")
                : opt
                  ? formatMetricValue(metric, value, t)
                  : `${Number(value.toFixed(1))}${
                      metric === "pbs_capacity" ? "%" : ""
                    }`;
              const unit = opt ? metricUnitText(opt.unit, t) : "";
              /* 内置来源的阈值可能是 0（事件型指标），那种情况不摆「阈值 0」 */
              const hasThreshold = Boolean(opt) || threshold !== 0;
              const thresholdText = t("alerts.threshold", {
                n:
                  opt && opt.unit !== "pct"
                    ? threshold
                    : String(Math.round(threshold)),
                unit,
              });
              const typeKey = TARGET_TYPE_KEYS[r.target_type];
              const typeLabel = typeKey ? t(typeKey) : "";
              const targetName = String(r.target || "—");
              const open = openId === r.id;
              const detailId = `alert-history-detail-${r.id}`;
              const detail =
                detailQuery.data && detailQuery.data.id === r.id
                  ? detailQuery.data
                  : null;
              return (
                <li
                  key={r.id}
                  className={
                    "alert-history-item" + (open ? " is-open" : "")
                  }
                >
                  <button
                    type="button"
                    className="alert-history-row"
                    aria-expanded={open}
                    aria-controls={open ? detailId : undefined}
                    aria-label={`${
                      open ? t("alerts.historyCollapse") : t("alerts.historyExpand")
                    }：${t(RULE_LEVEL_KEYS[level])} · ${
                      r.rule_name || t("alerts.fallbackAlarm")
                    } · ${targetName}`}
                    onClick={() => setOpenId(open ? null : r.id)}
                  >
                    <span className={`alert-history-level is-${level}`}>
                      <span className="alert-history-level-dot" aria-hidden="true" />
                      {t(RULE_LEVEL_KEYS[level])}
                    </span>
                    <span className="alert-history-summary">
                      <span className="alert-history-name-row">
                        <span className="alert-history-name">
                          {r.rule_name || t("alerts.fallbackAlarm")}
                        </span>
                        {recovered ? (
                          <Badge variant="success" size="sm" dot>
                            {t("alerts.historyKindRecovery")}
                          </Badge>
                        ) : null}
                        {Number(r.is_repeat) === 1 ? (
                          <span className="alert-history-repeat">
                            {t("alerts.repeatNotice")}
                          </span>
                        ) : null}
                      </span>
                      <span className="alert-history-meta">
                        <span className="alert-history-object">
                          {typeLabel ? `${typeLabel} · ` : ""}
                          {targetName}
                        </span>
                        <span className="alert-history-metric">
                          {metricLabelOf(metric)}
                          <span className="alert-history-value">{valueText}</span>
                        </span>
                        {channels.length ? (
                          <span className="alert-history-channels">
                            {channels.map((id) => (
                              <Badge key={id} variant="neutral" size="sm">
                                {CHANNEL_LABELS[id] ? t(CHANNEL_LABELS[id]) : id}
                              </Badge>
                            ))}
                          </span>
                        ) : null}
                      </span>
                    </span>
                    <span className="alert-history-side">
                      <Badge variant={meta.variant} size="sm" dot>
                        {meta.label}
                      </Badge>
                      <span className="alert-history-time">
                        <span className="alert-history-abs">
                          {formatDateTime(r.ts)}
                        </span>
                        <span className="alert-history-rel">
                          {formatRelative(r.ts, nowTick)}
                        </span>
                      </span>
                    </span>
                    <span className="alert-history-chevron" aria-hidden="true">
                      <IconChevronDown size={14} />
                    </span>
                  </button>
                  {open ? (
                    <div
                      className="alert-history-detail"
                      id={detailId}
                      role="region"
                      aria-label={r.rule_name || t("alerts.fallbackAlarm")}
                    >
                      <dl className="alert-history-facts">
                        <div className="is-wide">
                          <dt>{t("alerts.historyDetailName")}</dt>
                          <dd className="alert-history-name-fact">
                            <strong>
                              {r.rule_name || t("alerts.fallbackAlarm")}
                            </strong>
                            {recovered ? (
                              <Badge variant="success" size="sm" dot>
                                {t("alerts.historyKindRecovery")}
                              </Badge>
                            ) : null}
                            {Number(r.is_repeat) === 1 ? (
                              <span className="alert-history-repeat">
                                {t("alerts.repeatNotice")}
                              </span>
                            ) : null}
                          </dd>
                        </div>
                        <div>
                          <dt>{t("alerts.historyDetailLevel")}</dt>
                          <dd>
                            <span className={`alert-history-level is-${level}`}>
                              <span
                                className="alert-history-level-dot"
                                aria-hidden="true"
                              />
                              {t(RULE_LEVEL_KEYS[level])}
                            </span>
                          </dd>
                        </div>
                        <div>
                          <dt>{t("alerts.historyDetailTime")}</dt>
                          <dd>
                            {formatDateTime(r.ts)}
                            <span className="alert-history-fact-sub">
                              {formatRelative(r.ts, nowTick)}
                            </span>
                          </dd>
                        </div>
                        <div>
                          <dt>{t("alerts.historyDetailObject")}</dt>
                          <dd>
                            {typeLabel ? `${typeLabel} · ` : ""}
                            {targetName}
                          </dd>
                        </div>
                        <div>
                          <dt>{t("alerts.colOwner")}</dt>
                          <dd>{r.username || "—"}</dd>
                        </div>
                        <div className="is-wide">
                          <dt>{t("alerts.historyDetailMetric")}</dt>
                          <dd className="alert-history-metric-fact">
                            <span>{metricLabelOf(metric)}</span>
                            <strong>{valueText}</strong>
                            {state || !hasThreshold ? null : (
                              <span className="alert-history-thr">
                                {thresholdText}
                              </span>
                            )}
                            {!state && opt?.unit === "pct" ? (
                              <span className="alert-history-bar" aria-hidden="true">
                                <span
                                  className="alert-history-bar-fill"
                                  style={{
                                    width: `${Math.min(100, Math.max(0, value))}%`,
                                    background: usageColor(value),
                                  }}
                                />
                                <span
                                  className="alert-history-bar-mark"
                                  style={{
                                    left: `${Math.min(100, Math.max(0, threshold))}%`,
                                  }}
                                />
                              </span>
                            ) : null}
                          </dd>
                        </div>
                        <div className="is-full">
                          <dt>{t("alerts.historyDetailDelivery")}</dt>
                          <dd className="alert-history-delivery">
                            <Badge variant={meta.variant} size="sm" dot>
                              {meta.label}
                            </Badge>
                            {channels.length ? (
                              <span className="alert-history-channels">
                                {channels.map((id) => (
                                  <Badge key={id} variant="neutral" size="sm">
                                    {CHANNEL_LABELS[id]
                                      ? t(CHANNEL_LABELS[id])
                                      : id}
                                  </Badge>
                                ))}
                              </span>
                            ) : null}
                            {r.detail ? (
                              <span className="alert-history-detail-text">
                                {r.detail}
                              </span>
                            ) : null}
                          </dd>
                        </div>
                      </dl>
                      <div className="alert-history-content">
                        <span className="alert-history-content-label">
                          {t("alerts.historyDetailContent")}
                        </span>
                        {detailGone ? (
                          <p className="is-muted">
                            {t("alerts.historyContentGone")}
                          </p>
                        ) : detailQuery.isError ? (
                          <p className="is-muted">
                            {t("alerts.historyContentError")}{" "}
                            <button
                              type="button"
                              className="alert-history-linkbtn"
                              onClick={() => void detailQuery.refetch()}
                            >
                              {t("common.retry")}
                            </button>
                          </p>
                        ) : !detail ? (
                          <p className="is-muted">
                            {t("alerts.historyContentLoading")}
                          </p>
                        ) : detail.message && detail.message.trim() ? (
                          <p>{detail.message}</p>
                        ) : (
                          <p className="is-muted">
                            {t("alerts.historyContentMissing")}
                          </p>
                        )}
                      </div>
                    </div>
                  ) : null}
                </li>
              );
              })}
            </ul>
          </>
        )}
        {sortedRecords.length > 0 ? <PagerBar pager={histPage} /> : null}
      </Card>

      <ConfirmDialog
        open={clearHistoryOpen}
        danger
        title={t("alerts.clearTitle")}
        confirmText={t("alerts.clearConfirm")}
        /* 历史只回最近 80 条，后端删的是全部：给一个具体条数会低报，改成不承诺数量 */
        message={t("alerts.clearMessageAll")}
        onCancel={() => setClearHistoryOpen(false)}
        onConfirm={() => void clearHistory()}
      />
    </>
  );
}
