/* ==========================================================================
   监控告警 — 告警规则子页面

   规则表是内联编辑的：改完点「保存规则」才生效，删除也先只改本地并给一次撤销。
   这一页只放规则本身 —— 通知渠道与文案模板在各自页签里，避免「改一条规则要
   滚过三张通道配置卡」。
   ========================================================================== */

import { useMemo } from "react";

import { Card, CardHeader } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button, IconButton } from "../../components/ui/Button";
import { Input, SearchableSelect } from "../../components/ui/Input";
import { Notice } from "../../components/ui/EmptyState";
import { ConfirmDialog } from "../../components/ui/ConfirmDialog";
import {
  IconAlert,
  IconPlus,
  IconSave,
  IconSearch,
  IconTrash,
} from "../../components/Icons";
import { PagerBar, usePaged } from "../../hooks/usePaged";
import type { AlertRule } from "../../api/types";
import { useAlertsPage } from "./context";
import { isStateMetric, metricOptions, newRule } from "./shared";

export function AlertRulesTab() {
  const s = useAlertsPage();
  const {
    t,
    rules,
    setRules,
    rulesDirty,
    saveRules,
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

  const ruleList = rules ?? [];
  const ruleQuery = ruleQueryInput.trim().toLowerCase();

  /* 搜索后行序会变，分页 offset 不再等于全量下标；用对象引用反查全量下标，
     patch / delete 才不会改到别的规则。 */
  const filteredRules = useMemo(() => {
    if (!ruleQuery) return ruleList;
    return ruleList.filter((r) => {
      const hay = [
        r.name,
        r.target,
        r.username,
        r.target_type === "node" ? t("alerts.targetNode") : t("alerts.targetVm"),
        metricMap[r.metric]?.label,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(ruleQuery);
    });
  }, [ruleList, ruleQuery, t, metricMap]);
  const rulePage = usePaged(
    filteredRules,
    `${isAdmin}|${canManage}|${ruleQuery}`,
  );
  const editableRuleCount = ruleList.filter(
    (r) => canManage && !isForeign(r),
  ).length;
  const enabledCount = ruleList.filter((r) => r.enabled).length;

  /** 别人的规则：管理员可查看但只读（保存只会写回自己名下的规则） */
  function isForeign(rule: AlertRule): boolean {
    return isAdmin && !!rule.username && String(rule.username) !== ownUsername;
  }

  function patch(index: number, next: Partial<AlertRule>) {
    setRules((list) =>
      list ? list.map((r, i) => (i === index ? { ...r, ...next } : r)) : list,
    );
  }

  /* 批量启停：只动自己有权改的规则，别人的规则保持原样。
     和单条切换一样只改本地，保存后才生效。 */
  function setAllRulesEnabled(enabled: boolean) {
    setRules((list) =>
      list
        ? list.map((r) =>
            canManage && !isForeign(r) ? { ...r, enabled } : r,
          )
        : list,
    );
  }

  /**
   * 「目标」下拉的选项。历史规则里的目标可能已经不在当前列表中
   * （虚拟机被关机 / 删除），此时补一条「已不在列表」的选项，
   * 避免下拉框静默变成空白导致规则看起来无故失效。
   */
  const targetSelectCache = useMemo(() => {
    const cache = new Map<string, Array<{ label: string; value: string }>>();
    const build = (rule: AlertRule) => {
      const list = targetOptions[rule.target_type === "vm" ? "vm" : "node"];
      if (list.some((o) => o.value === rule.target)) return list;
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

  function targetSelectOptions(rule: AlertRule) {
    /* 对不上有两种原因，别混成一句：
       * 目标带连接前缀（新格式）却不在列表里 —— 机器被关机 / 删除了；
       * 目标没有连接前缀 —— 规则存的是升级前的旧写法（裸 VMID / 机器名），
         后端会尽量自动归一，这里也提示「重新选择」，选完保存就完成迁移。 */
    return targetSelectCache.get(`${rule.target_type}:${rule.target}`) ?? [];
  }

  return (
    <>
      <Card className="page-block alert-card alert-rules-card" id="alert-rules">
        <CardHeader
          title={t("alerts.rulesTitle")}
          subtitle={
            isAdmin ? t("alerts.rulesSubtitleAdmin") : t("alerts.rulesSubtitleUser")
          }
          icon={<IconAlert size={16} />}
          actions={
            <>
              <div className="alert-rules-tools">
                <Input
                  value={ruleQueryInput}
                  onChange={(e) => setRuleQueryInput(e.target.value)}
                  prefix={<IconSearch size={14} />}
                  placeholder={t("alerts.searchRulesPlaceholder")}
                  aria-label={t("alerts.searchRulesPlaceholder")}
                  block={false}
                />
                {editableRuleCount > 0 ? (
                  <>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setAllRulesEnabled(true)}
                    >
                      {t("alerts.enableAll")}
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setAllRulesEnabled(false)}
                    >
                      {t("alerts.disableAll")}
                    </Button>
                  </>
                ) : null}
              </div>
              <Button
                variant="ghost"
                size="sm"
                icon={<IconPlus size={14} />}
                disabled={!canManage}
                /* 普通用户没有「宿主机」这一档，就以「虚拟机」起步；管理员仍按
                   原来的默认（宿主机），只是列表读不到时也退回「虚拟机」，免得
                   先撞一次空下拉 */
                onClick={() => {
                  const next = [
                    ...(rules ?? []),
                    newRule(isAdmin && !hostListUnavailable ? "node" : "vm"),
                  ];
                  setRules(next);
                  /* 清掉搜索再翻页：新规则多半不匹配当前关键词，留着搜索会
                     让人以为「点了添加却没加上」 */
                  setRuleQueryInput("");
                  rulePage.setPage(Math.ceil(next.length / rulePage.pageSize));
                }}
              >
                {t("alerts.addRule")}
              </Button>
              <Button
                variant="primary"
                size="sm"
                icon={<IconSave size={14} />}
                loading={busy === "rules"}
                disabled={rules === null || !canManage}
                onClick={() => void saveRules()}
              >
                {t("alerts.saveRules")}
              </Button>
            </>
          }
        />

        {/* 一眼看清规模与是否有未保存修改：内联编辑最容易「改完忘了保存」 */}
        <div className="alert-rules-summary">
          <span>{t("alerts.rulesSummary", { total: ruleList.length, on: enabledCount })}</span>
          {rulesDirty ? (
            <Badge variant="warning" size="sm" dot>
              {t("alerts.unsavedChanges")}
            </Badge>
          ) : null}
        </div>

        {/* 宿主机列表读不到（PVE 连不上）时，「宿主机」这一档选不出具体主机。
            原先只是静默空着，看起来像功能坏了；这里把原因写明。 */}
        {hostListUnavailable ? (
          <Notice tone="info" title={t("alerts.nodesUnavailableTitle")}>
            {t("alerts.nodesUnavailable")}
          </Notice>
        ) : null}
        {/* 删除只改本地，保存前都能反悔：给一次显式的撤销，比让用户刷新页面强 */}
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
          <div className="skeleton skeleton-text" />
        ) : rules.length > 0 ? (
          filteredRules.length > 0 ? (
            <>
              <div className="table-container">
                <table className="table table-dense alert-rules-table">
                  <caption className="sr-only">{t("alerts.rulesTitle")}</caption>
                  <thead>
                    <tr>
                      {isAdmin ? <th scope="col">{t("alerts.colOwner")}</th> : null}
                      <th scope="col">{t("alerts.colRuleName")}</th>
                      <th scope="col">{t("alerts.colTargetType")}</th>
                      <th scope="col">{t("alerts.colTarget")}</th>
                      <th scope="col">{t("alerts.colMetric")}</th>
                      <th scope="col">{t("alerts.colThreshold")}</th>
                      <th scope="col">{t("alerts.colEnabled")}</th>
                      <th scope="col">
                        <span className="sr-only">{t("alerts.colActions")}</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {rulePage.rows.map((r, i) => {
                      /* 搜索 / 分页后行序会变：用对象引用反查全量下标，
                         patch / filter 都作用在完整的 rules 上 */
                      const index = ruleList.indexOf(r);
                      const readonly = isForeign(r) || !canManage;
                      return (
                        <tr key={r.id}>
                          {isAdmin ? (
                            <td data-label={t("alerts.colOwner")}>
                              <Badge variant={readonly ? "neutral" : "success"} size="sm">
                                {r.username || ownUsername || "-"}
                              </Badge>
                            </td>
                          ) : null}
                          <td data-label={t("alerts.colRuleName")}>
                            <div className="input-wrap">
                              <input
                                className="input"
                                value={r.name}
                                disabled={readonly}
                                aria-label={`${t("alerts.colRuleName")} ${i + 1}`}
                                onChange={(e) => patch(index, { name: e.target.value })}
                              />
                            </div>
                          </td>
                          <td data-label={t("alerts.colTargetType")}>
                            <select
                              className="select"
                              value={r.target_type}
                              disabled={readonly}
                              aria-label={`${t("alerts.colTargetType")} ${i + 1}`}
                              onChange={(e) =>
                                // 切换对象类型后原目标不再适用，重置为「全部」
                                patch(index, { target_type: e.target.value, target: "*" })
                              }
                            >
                              {/* 「宿主机」是集群基础设施的监控，只对管理员开放：普通
                                  用户的下拉里不出现这一档。历史遗留的 node 规则仍要如实
                                  显示（补一个禁用的当前项），不能让它悄悄变成「虚拟机」
                                  而误导人。 */}
                              {isAdmin || r.target_type === "node" ? (
                                <option value="node" disabled={!isAdmin}>
                                  {t("alerts.targetNode")}
                                </option>
                              ) : null}
                              <option value="vm">{t("alerts.targetVm")}</option>
                            </select>
                          </td>
                          <td data-label={t("alerts.colTarget")}>
                            {/* 规则目标可能是几十上百台机器里的一台：原生 select 只能
                                逐项按键跳，这里换成可搜索下拉（按名称 / VMID 输入即筛） */}
                            <SearchableSelect
                              bare
                              value={r.target}
                              disabled={readonly}
                              aria-label={`${t("alerts.colTarget")} ${i + 1}`}
                              onChange={(e) => patch(index, { target: e.target.value })}
                              options={targetSelectOptions(r)}
                            />
                          </td>
                          <td data-label={t("alerts.colMetric")}>
                            <select
                              className="select"
                              value={r.metric}
                              disabled={readonly}
                              aria-label={`${t("alerts.colMetric")} ${i + 1}`}
                              onChange={(e) => patch(index, { metric: e.target.value })}
                            >
                              {metrics.map((m) => (
                                <option key={m.value} value={m.value}>
                                  {m.label}
                                </option>
                              ))}
                            </select>
                          </td>
                          <td data-label={t("alerts.colThreshold")}>
                            {isStateMetric(r.metric) ? (
                              /* 状态型指标不看阈值：这里给一句语义说明，
                                 而不是一个填了也没有任何作用的数字框 */
                              <span className="fs-xs text-muted">{t("alerts.stateAlarm")}</span>
                            ) : (
                              <div className="input-wrap">
                                <input
                                  className="input"
                                  type="number"
                                  value={r.threshold}
                                  disabled={readonly}
                                  aria-label={`${t("alerts.colThreshold")} ${i + 1}`}
                                  onChange={(e) =>
                                    patch(index, { threshold: Number(e.target.value) })
                                  }
                                />
                              </div>
                            )}
                            {/* 虚拟机的磁盘已用量只能从客户机取：没有 agent 就没有数据，
                                规则会一直静默。这句话就是用来解释「配了却不触发」的。 */}
                            {r.target_type === "vm" && r.metric === "disk" ? (
                              <div
                                className="fs-xs text-muted alert-rule-hint"
                                style={{ marginTop: 4 }}
                              >
                                {t("alerts.vmDiskAgentHint")}
                              </div>
                            ) : null}
                          </td>
                          <td data-label={t("alerts.colEnabled")}>
                            <input
                              type="checkbox"
                              checked={r.enabled}
                              disabled={readonly}
                              aria-label={`${t("alerts.colEnabled")} ${i + 1}`}
                              onChange={(e) => patch(index, { enabled: e.target.checked })}
                            />
                          </td>
                          <td data-label={t("alerts.colActions")}>
                            <IconButton
                              label={
                                readonly
                                  ? t("alerts.deleteRuleReadonly")
                                  : t("alerts.deleteRule")
                              }
                              variant="danger"
                              disabled={readonly}
                              onClick={() => setDeleteRuleIndex(index)}
                            >
                              <IconTrash size={15} />
                            </IconButton>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              {/* 带「每页 N 条」的分页条：7 条时也显示「第 1-7 条，共 7 条」，
                  不必等超过一页才出现（见 Pagination 的 showBar 说明） */}
              <PagerBar pager={rulePage} />
            </>
          ) : (
            <div className="text-secondary fs-sm">
              {t("alerts.rulesEmptySearch", { q: ruleQueryInput.trim() })}
            </div>
          )
        ) : (
          <div className="text-secondary fs-sm">{t("alerts.rulesEmpty")}</div>
        )}
      </Card>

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
