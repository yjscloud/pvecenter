/* ==========================================================================
   监控告警 — 告警历史子页面

   上半部分是「现在哪里在响」的只读概览，下半部分是完整的历史记录。
   两者放在同一个页签里，是因为它们回答的是同一个问题：出了什么事、什么时候
   出的、通知有没有发出去。
   ========================================================================== */

import { useMemo, useState } from "react";

import { Card, CardHeader, StatCell, StatStrip } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button } from "../../components/ui/Button";
import { Input, Select } from "../../components/ui/Input";
import { Table, sortRows, type Column, type SortState } from "../../components/ui/Table";
import { ConfirmDialog } from "../../components/ui/ConfirmDialog";
import { Notice } from "../../components/ui/EmptyState";
import {
  IconAlert,
  IconBell,
  IconCheck,
  IconClock,
  IconPlug,
  IconSearch,
  IconShieldCheck,
  IconTrash,
} from "../../components/Icons";
import { PagerBar, usePaged } from "../../hooks/usePaged";
import { formatDateTime, formatRelative, usageColor } from "../../utils/format";
import type { AlertRecord } from "../../api/types";
import { useAlertsPage } from "./context";
import {
  CHANNEL_LABELS,
  INTERNAL_METRIC_LABELS,
  channelIdsOf,
  deliveryMeta,
  isStateMetric,
  metricOptions,
} from "./shared";

const SECTION_ID = "alert-history";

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

  /* 告警历史的列宽。
     这里必须**每一列都给死宽度**，一个都不能漏。原因在 .table-resizable：
     它给全站表格加了 `table-layout: fixed` —— 定宽布局下浏览器严格按声明的
     宽度排，多出来的横向空间只会被「唯一没声明宽度的那一列」独吞。 */
  const histColumns = useMemo<Array<Column<AlertRecord>>>(
    () => [
      {
        key: "time",
        header: t("alerts.colTime"),
        width: 168,
        sortable: true,
        sortValue: (r) => Number(r.ts ?? 0),
        render: (r) => (
          /* 绝对时间必须常显：复盘时最常问的就是「这条到底哪一刻发的」，
             挂在 title 上等于藏起来（触屏设备连 hover 都没有）。 */
          <span className="alert-hist-time">
            <IconClock size={12} aria-hidden="true" />
            <span className="alert-hist-clock">
              <span className="alert-hist-abs">{formatDateTime(r.ts)}</span>
              <span className="alert-hist-rel">{formatRelative(r.ts)}</span>
            </span>
          </span>
        ),
      },
      {
        key: "status",
        header: t("alerts.colStatus"),
        width: 145,
        sortable: true,
        sortValue: (r) => deliveryMeta(r, t).rank,
        render: (r) => {
          const meta = deliveryMeta(r, t);
          return (
            <span className="alert-hist-status">
              <Badge variant={meta.variant} size="sm" dot>
                {meta.label}
              </Badge>
              {/* 每发一次通知就落一条，重复提醒要标出来：否则同一对象的三条
                  记录看着像「告警触发了三次」，而不是「提醒了三次」 */}
              {r.is_repeat ? (
                <span className="alert-hist-repeat">{t("alerts.repeatNotice")}</span>
              ) : null}
              {/* 失败原因不能只挂在 title 上：触屏没有 hover、键盘也读不到。 */}
              {r.result !== "sent" && r.detail ? (
                <span className="alert-hist-detail">{r.detail}</span>
              ) : null}
            </span>
          );
        },
      },
      {
        key: "channel",
        header: t("alerts.colChannel"),
        width: 160,
        sortable: true,
        sortValue: (r) => channelIdsOf(r.channel).join(","),
        render: (r) => {
          /* 渠道列回答的是「这条告警是从哪个渠道发出的」。记的是**尝试过**的
             渠道：邮件发失败了也要显示「邮件」，否则用户永远查不出「为什么
             收不到」。 */
          const ids = channelIdsOf(r.channel);
          if (ids.length === 0) {
            return <span className="text-muted">-</span>;
          }
          return (
            <span className="alert-hist-channels">
              {ids.map((id) => (
                <Badge key={id} variant="neutral" size="sm">
                  {CHANNEL_LABELS[id] ? t(CHANNEL_LABELS[id]) : id}
                </Badge>
              ))}
            </span>
          );
        },
      },
      {
        key: "rule",
        header: t("alerts.colRule"),
        width: 200,
        sortable: true,
        sortValue: (r) => r.rule_name || "",
        render: (r) => (
          <span className="alert-hist-rule">
            <span className="fw-500 truncate">{r.rule_name || t("alerts.fallbackAlarm")}</span>
            {isAdmin && r.username ? (
              <Badge variant="neutral" size="sm">
                {r.username}
              </Badge>
            ) : null}
          </span>
        ),
      },
      {
        key: "object",
        header: t("alerts.colObject"),
        width: 165,
        sortable: true,
        sortValue: (r) => `${r.target_type}:${r.target ?? ""}`,
        render: (r) => (
          <span className="truncate">
            {r.target_type === "node"
              ? t("alerts.targetNodePrefix")
              : r.target_type === "cert"
                ? t("alerts.targetCertPrefix")
                : t("alerts.targetVmPrefix")}
            {r.target ?? ""}
          </span>
        ),
      },
      {
        key: "metric",
        header: t("alerts.colMetric"),
        width: 130,
        sortable: true,
        sortValue: (r) => r.metric,
        render: (r) => {
          /* 指标列要同时认「规则可选的指标」和「内置来源自建的指标」。
             后者不能塞进 metricOptions —— 那是规则编辑器的可选项。 */
          const meta =
            metricMap[r.metric] ??
            (INTERNAL_METRIC_LABELS[r.metric]
              ? {
                  label: t(INTERNAL_METRIC_LABELS[r.metric]),
                  icon: <IconAlert size={14} />,
                }
              : { label: r.metric, icon: <IconAlert size={14} /> });
          return (
            <span className="alert-hist-metric">
              <span className="alert-hist-metric-icon" aria-hidden="true">
                {meta.icon}
              </span>
              {meta.label}
            </span>
          );
        },
      },
      {
        key: "value",
        header: t("alerts.colValue"),
        /* 条形 + 16px 间距 + 约 30px 数值 + 约 58px 阈值文案 + 20px 内边距 */
        width: 190,
        sortable: true,
        sortValue: (r) => Number(r.value ?? 0),
        render: (r) => {
          const value = Number(r.value ?? 0);
          const threshold = Number(r.threshold ?? 0);
          const pct = Math.min(100, Math.max(0, value));
          /* 状态型记录没有百分比：画条只会是一根 0% 的空槽，直接陈述结果更清楚 */
          if (isStateMetric(String(r.metric))) {
            const recovered = r.kind === "recovery";
            return (
              <span
                className="fw-600"
                style={{
                  color: recovered ? "var(--text-secondary)" : "var(--danger)",
                }}
              >
                {recovered ? t("alerts.recoveredOk") : t("alerts.stateAbnormal")}
              </span>
            );
          }
          return (
            <span className="alert-hist-value">
              <span
                className="alert-hist-bar"
                title={t("alerts.threshold", { n: threshold })}
              >
                {/* 与全站同一套分档（见 utils/format 的 usageColor） */}
                <span
                  className="alert-hist-bar-fill"
                  style={{ width: `${pct}%`, background: usageColor(value) }}
                />
                <span
                  className="alert-hist-bar-threshold"
                  style={{ left: `${Math.min(100, threshold)}%` }}
                />
              </span>
              <span className="alert-hist-num">{value}%</span>
              <span className="alert-hist-thr">
                {t("alerts.threshold", { n: threshold })}
              </span>
            </span>
          );
        },
      },
    ],
    [isAdmin, metricMap, t],
  );

  /* 排序必须在**整份**数据上做完再切页（顺序反了排的只是当前页 —— 第 2 页里时间
     最新的那条永远排不到最前，翻页时看着像坏了）。 */
  const [histSort, setHistSort] = useState<SortState | null>({
    key: "time",
    direction: "desc",
  });
  const sortedRecords = useMemo(
    () => sortRows(records as AlertRecord[], histColumns, histSort),
    [records, histColumns, histSort],
  );
  /* 归属作用域一变（管理员 ↔ 普通用户）就回第一页；条数不够时的越界由 hook 自己夹住 */
  const histPage = usePaged(sortedRecords, `${isAdmin}|${search}|${tenantId}`);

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
                            : `${Number(item.value ?? 0)}%`}
                          {!state ? (
                            <span className="alert-active-threshold">
                              {t("alerts.threshold", {
                                n: Number(item.threshold ?? 0),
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

        {/* 筛选与搜索放在标题栏下方的工具栏里：标题栏只负责「这张卡是什么」，
            控件集中在一条横线上，窄屏换行也不会把标题挤窄 */}
        <div className="alert-toolbar">
          {/* 管理员按租户筛：规则 / 历史 / 进行中告警一起收窄（后端同一份
              overview 返回）。 */}
          {isAdmin ? (
            <Select
              className="alert-toolbar-select"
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
          {/* 一个框同时匹配对象名称与规则名称 */}
          <Input
            id="alert-history-search"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            prefix={<IconSearch size={14} />}
            placeholder={t("alerts.searchPlaceholder")}
            aria-label={t("alerts.searchPlaceholder")}
            block={false}
          />
          <span className="alert-toolbar-spacer" />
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

        <Table<AlertRecord>
          caption={t("alerts.historyTitle")}
          columns={histColumns}
          rows={histPage.rows}
          rowKey={(r) => r.id}
          dense
          loading={query.isLoading}
          sort={histSort}
          onSortChange={setHistSort}
          emptyTitle={
            search
              ? t("alerts.historyEmptySearch", { q: search })
              : t("alerts.historyEmpty")
          }
          emptyDescription={
            search ? undefined : t("alerts.historyEmptyHint")
          }
          rowTitle={(r) => r.detail ?? ""}
        />
        {/* 分页条只在真有记录时出现：空列表上那个「每页 N 条」下拉会让人以为
            底下还有东西没露出来 */}
        {records.length > 0 ? <PagerBar pager={histPage} /> : null}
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
