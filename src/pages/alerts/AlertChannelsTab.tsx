/* ==========================================================================
   监控告警 — 通知渠道子页面

   一个整合面板按「先定策略、再配通道」的顺序承载三件事：
     * 告警推送开关：按来源决定发不发，放在最前，先圈定可以推送的范围。
     * 规则级通知策略：按级别收窄渠道，跟在开关之后，作为更细的一层控制。
     * 投递通道（飞书 / 通用 Webhook / 邮件）：左侧是带状态的通道导航，
       右侧是当前通道的配置；三条链路仍是各自独立保存，但视觉上属于同一块
       工作区，不再是一摞互不相干的卡片。放在最后，策略定完再填具体地址。
   状态会同步汇总到面板标题栏，停推时不用翻到最底部才发现。
   ========================================================================== */

import { useState, type ReactNode } from "react";

import { Card, CardHeader } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button, IconButton } from "../../components/ui/Button";
import { Field, Input, Switch, Textarea } from "../../components/ui/Input";
import { EmptyState, Notice } from "../../components/ui/EmptyState";
import {
  IconBell,
  IconChat,
  IconCheck,
  IconClose,
  IconFlow,
  IconMail,
  IconPlug,
  IconSave,
  IconShield,
  IconTrash,
} from "../../components/Icons";
import { useSiteInfo } from "../../hooks/useSiteInfo";
import type {
  AlertNotifySource,
  AlertSeverity,
  AlertSeverityRouting,
} from "../../api/types";
import { alertsApi } from "../../api/endpoints";
import "../../styles/alerts-channels.css";
import { useAlertsPage } from "./context";

type ChannelKey = "feishu" | "hook" | "email";
type ChannelStatus = "ready" | "setup" | "off" | "unavailable";

const ROUTE_SEVERITIES: AlertSeverity[] = ["critical", "major", "info"];
const ROUTE_CHANNELS = ["feishu", "email", "webhook"] as const;
const ROUTE_CHANNEL_LABELS = {
  feishu: "alerts.channelFeishu",
  email: "alerts.channelEmail",
  webhook: "alerts.channelWebhook",
} as const;

export function AlertChannelsTab() {
  const s = useAlertsPage();
  const {
    t,
    query,
    isAdmin,
    canManage,
    busy,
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
    webhookSet,
    webhookMasked,
    secretSet,
    hookSet,
    hookMasked,
    hookSecretSet,
    hookSignSecretSet,
    mailReady,
    accountEmail,
  } = s;

  /** 当前展开的通道：默认飞书，点左侧导航切换，未保存的编辑留在各自的本地副本里 */
  const [active, setActive] = useState<ChannelKey>("feishu");
  /** 级别路由的本地副本：查询刷新前先显示刚点的结果 */
  const [routingDraft, setRoutingDraft] = useState<AlertSeverityRouting | null>(
    null,
  );

  const overridesEnabled = query.data?.rule_overrides_enabled !== false;
  const severityRouting =
    routingDraft ?? query.data?.severity_routing ?? null;
  /* 已停发的组合数：让「当前收窄到什么程度」不用逐格数开关 */
  const mutedRouteCount = severityRouting
    ? ROUTE_SEVERITIES.reduce(
        (total, severity) =>
          total +
          ROUTE_CHANNELS.filter(
            (channel) => severityRouting[severity]?.[channel] === false,
          ).length,
        0,
      )
    : 0;

  async function toggleOverrides(next: boolean) {
    await s.run(
      "rule-overrides",
      () => alertsApi.saveRuleOverrides(next),
      next ? t("alerts.overridesEnabledSaved") : t("alerts.overridesDisabledSaved"),
    );
  }

  async function toggleRoute(severity: AlertSeverity, channel: (typeof ROUTE_CHANNELS)[number]) {
    if (!severityRouting) return;
    const next: AlertSeverityRouting = {
      ...severityRouting,
      [severity]: {
        ...severityRouting[severity],
        [channel]: !severityRouting[severity][channel],
      },
    };
    setRoutingDraft(next);
    const ok = await s.run(
      "severity-routing",
      () => alertsApi.saveSeverityRouting(next),
      t("alerts.routingSaved"),
    );
    // 保存失败时撤掉乐观更新：界面不能显示一个根本没落库的勾
    if (!ok) setRoutingDraft(null);
  }

  /* 面板名称：告警卡片标题留空时用它（见后端 alerting.resolve_title_brand），
     这里只拿来当输入框的 placeholder，让人一眼看到「不填会是什么」 */
  const site = useSiteInfo();
  /* 标题预览：与后端同一口径 —— 填了用填的，留空用面板名称 */
  const titleBrand = String(feishu?.title || "").trim() || site.name;

  const notifySources = query.data?.notify_sources ?? [];
  const notifyEnabled = query.data?.notify_enabled ?? {};
  /* 资源告警是「父开关 + 四个子域」：父开关关掉时子域即使存的是开也视为停推，
     头部的「N 个来源推送中」必须按生效状态数，否则会虚报。 */
  const resourceSources = notifySources.filter(
    (item) => item.group === "resource",
  );
  const resourceMaster = resourceSources.find((item) => item.id === "resource");
  const resourceDomains = resourceSources.filter(
    (item) => item.id !== "resource",
  );
  const otherSources = notifySources.filter((item) => item.group !== "resource");
  const resourceGroupOn = notifyEnabled["resource"] !== false;
  const sourceIsOn = (item: AlertNotifySource) =>
    notifyEnabled[item.id] !== false &&
    (item.group !== "resource" || item.id === "resource" || resourceGroupOn);
  const mutedSourceCount = notifySources.filter(
    (item) => !sourceIsOn(item),
  ).length;
  const enabledSourceCount = notifySources.length - mutedSourceCount;

  function renderNotifySource(item: AlertNotifySource, disabled = false) {
    const on = notifyEnabled[item.id] !== false;
    return (
      <Switch
        key={item.id}
        checked={on}
        disabled={!isAdmin || busy === `notify:${item.id}` || disabled}
        onChange={(value) => void toggleNotifySource(item.id, value)}
        label={item.label}
        hint={
          on
            ? item.description
            : t("alerts.mutedSuffix", {
                desc: item.description,
              })
        }
      />
    );
  }
  /* 三条投递通道的「可用」判定：配置齐全且开关打开才算真正会投递 */
  const hookUsable = hookSet && !!hook?.enabled;
  const emailUsable = mailReady && !!emailCfg?.enabled;
  const feishuUsable = webhookSet && !!feishu?.enabled;
  const readyCount = [feishuUsable, hookUsable, emailUsable].filter(Boolean).length;

  const statusMeta: Record<
    ChannelStatus,
    { label: string; tone: "success" | "warning" | "neutral" }
  > = {
    ready: { label: t("alerts.chStatusReady"), tone: "success" },
    setup: { label: t("alerts.chStatusNeedsSetup"), tone: "warning" },
    off: { label: t("alerts.chStatusOff"), tone: "neutral" },
    unavailable: { label: t("alerts.chStatusUnavailable"), tone: "warning" },
  };

  const feishuStatus: ChannelStatus = !feishu?.enabled
    ? "off"
    : webhookSet
      ? "ready"
      : "setup";
  const hookStatus: ChannelStatus = !hook?.enabled
    ? "off"
    : hookSet
      ? "ready"
      : "setup";
  const emailStatus: ChannelStatus = !mailReady
    ? "unavailable"
    : emailCfg?.enabled
      ? "ready"
      : "off";

  const channels: Array<{
    key: ChannelKey;
    title: string;
    subtitle: string;
    desc: string;
    icon: ReactNode;
    status: ChannelStatus;
  }> = [
    {
      key: "feishu",
      title: t("alerts.feishuBot"),
      subtitle: t("alerts.feishuCardSubtitle"),
      desc: webhookSet ? t("alerts.webhookSaved") : t("alerts.webhookUnset"),
      icon: <IconChat size={17} />,
      status: feishuStatus,
    },
    {
      key: "hook",
      title: t("alerts.hookName"),
      subtitle: t("alerts.hookCardSubtitle"),
      desc: hookSet
        ? t("alerts.hookAddressSaved")
        : t("alerts.hookAddressUnset"),
      icon: <IconPlug size={17} />,
      status: hookStatus,
    },
    {
      key: "email",
      title: t("alerts.emailTitle"),
      subtitle: t("alerts.chEmailSubtitle"),
      desc: !mailReady
        ? t("alerts.smtpUnset")
        : emailCfg?.recipients?.trim() ||
          accountEmail ||
          t("alerts.chEmailNoAddress"),
      icon: <IconMail size={17} />,
      status: emailStatus,
    },
  ];

  const activeChannel = channels.find((item) => item.key === active) ?? channels[0];
  const activeStatus = statusMeta[activeChannel.status];
  const activeEnabled =
    active === "feishu"
      ? !!feishu?.enabled
      : active === "hook"
        ? !!hook?.enabled
        : !!emailCfg?.enabled;
  const activeReady =
    active === "feishu" ? !!feishu : active === "hook" ? !!hook : !!emailCfg;

  function toggleActive(next: boolean) {
    if (active === "feishu" && feishu) {
      setFeishu({ ...feishu, enabled: next });
    } else if (active === "hook" && hook) {
      setHook({ ...hook, enabled: next });
    } else if (active === "email" && emailCfg) {
      setEmailCfg({ ...emailCfg, enabled: next });
    }
  }

  /* 邮件「实际会发到哪里」：收件人留空时用账号邮箱，通道关着时两边都不生效 */
  const emailTarget = emailCfg?.enabled
    ? emailCfg.recipients.trim()
      ? t("alerts.mailEffectiveTo", { to: emailCfg.recipients })
      : accountEmail
        ? t("alerts.mailEffectiveAccount", { email: accountEmail })
        : t("alerts.mailNoAddress")
    : t("alerts.mailDisabledNow");
  const emailTargetTone = !emailCfg?.enabled
    ? "off"
    : emailCfg.recipients.trim() || accountEmail
      ? "ok"
      : "warn";

  return (
    <Card
      className="page-block alert-card alert-channel-card alert-ch-hub"
      id="alert-channels"
    >
      <CardHeader
        title={t("alerts.channelsTitle")}
        subtitle={t("alerts.channelsSubtitle")}
        icon={<IconBell size={16} />}
        actions={
          <div className="alert-ch-summary">
            {notifySources.length > 0 ? (
              <Badge
                variant={mutedSourceCount > 0 ? "warning" : "success"}
                size="sm"
                dot
              >
                {t("alerts.chSourcesCount", {
                  on: enabledSourceCount,
                  total: notifySources.length,
                })}
              </Badge>
            ) : null}
            <Badge
              variant={
                readyCount === 3
                  ? "success"
                  : readyCount > 0
                    ? "warning"
                    : "neutral"
              }
              size="sm"
              dot
            >
              {t("alerts.chReadyCount", { ready: readyCount, total: 3 })}
            </Badge>
            {severityRouting ? (
              <Badge
                variant={mutedRouteCount > 0 ? "warning" : "success"}
                size="sm"
                dot
              >
                {mutedRouteCount > 0
                  ? t("alerts.routingMutedCount", { n: mutedRouteCount })
                  : t("alerts.routingAllOpen")}
              </Badge>
            ) : null}
          </div>
        }
      />

      <div className="alert-ch-body">
        {/* ---- 推送来源：全局策略，决定哪些来源允许推送 ---- */}
        <section className="alert-ch-section">
          <div className="alert-ch-section-head">
            <div className="alert-ch-section-title">
              <span className="alert-ch-section-icon">
                <IconBell size={14} />
              </span>
              <h3>{t("alerts.notifyTitle")}</h3>
              {notifySources.length > 0 ? (
                <Badge
                  variant={mutedSourceCount > 0 ? "warning" : "success"}
                  size="sm"
                  dot
                >
                  {mutedSourceCount > 0
                    ? t("alerts.kpiSourcesMuted", { n: mutedSourceCount })
                    : t("alerts.kpiSourcesAll")}
                </Badge>
              ) : null}
            </div>
            <p className="alert-ch-section-desc">
              {t("alerts.notifySubtitle")}
            </p>
          </div>

          {notifySources.length > 0 ? (
            <div className="alert-source-groups">
              {resourceMaster ? (
                <div
                  className={`alert-resource-group ${
                    resourceGroupOn ? "" : "is-off"
                  }`}
                >
                  <div className="alert-resource-group-head">
                    <span className="alert-resource-group-title">
                      {t("alerts.notifyResourceGroup")}
                    </span>
                    <span className="alert-resource-group-hint">
                      {t("alerts.notifyResourceGroupHint")}
                    </span>
                  </div>
                  <div className="alert-switch-grid is-master">
                    {renderNotifySource(resourceMaster)}
                  </div>
                  {resourceDomains.length > 0 ? (
                    <div className="alert-switch-grid is-compact">
                      {resourceDomains.map((item) =>
                        renderNotifySource(item, !resourceGroupOn),
                      )}
                    </div>
                  ) : null}
                  {!resourceGroupOn ? (
                    <p className="alert-resource-off-hint">
                      {t("alerts.notifyGroupOffHint")}
                    </p>
                  ) : null}
                </div>
              ) : null}

              {otherSources.length > 0 ? (
                <div className="alert-source-others">
                  <div className="alert-source-others-title">
                    {t("alerts.notifyOtherGroup")}
                  </div>
                  <div className="alert-switch-grid">
                    {otherSources.map((item) => renderNotifySource(item))}
                  </div>
                </div>
              ) : null}
            </div>
          ) : query.isLoading ? (
            <div className="skeleton skeleton-text" />
          ) : (
            <EmptyState
              compact
              icon={<IconBell size={24} />}
              title={t("alerts.notifyEmpty")}
              description={t("alerts.notifyEmptyHint")}
            />
          )}

          {!isAdmin ? (
            <div className="mt-12">
              <Notice tone="info" title={t("alerts.readonly")}>
                {t("alerts.readonlyNotice")}
              </Notice>
            </div>
          ) : null}
        </section>

        {/* ---- 规则级通知策略：总开关（回滚）+ 按级别收窄 ---- */}
        <section className="alert-ch-section">
          <div className="alert-ch-section-head alert-ch-section-head--policy">
            <div className="alert-ch-section-head-main">
              <div className="alert-ch-section-title">
                <span className="alert-ch-section-icon">
                  <IconShield size={14} />
                </span>
                <h3>{t("alerts.policyTitle")}</h3>
                <Badge
                  variant={overridesEnabled ? "success" : "neutral"}
                  size="sm"
                  dot
                >
                  {overridesEnabled
                    ? t("alerts.policyOn")
                    : t("alerts.policyRolledBack")}
                </Badge>
              </div>
              <p className="alert-ch-section-desc">
                {overridesEnabled
                  ? t("alerts.policySubtitle")
                  : t("alerts.overridesRolledBackHint")}
              </p>
            </div>
            <div
              className="alert-policy-toggle"
              title={
                overridesEnabled
                  ? t("alerts.overridesHint")
                  : t("alerts.overridesRolledBackHint")
              }
            >
              <Switch
                checked={overridesEnabled}
                disabled={!isAdmin || busy === "rule-overrides"}
                onChange={(value) => void toggleOverrides(value)}
                label={t("alerts.overridesLabel")}
              />
            </div>
          </div>

          <div className="alert-policy">
            <div className="alert-routing-block">
              <div className="alert-routing-title">
                <div className="alert-routing-heading">
                  <strong>{t("alerts.routingTitle")}</strong>
                  <span>{t("alerts.routingSubtitle")}</span>
                </div>
                <span
                  className={`alert-routing-count ${
                    mutedRouteCount > 0 ? "" : "is-clear"
                  }`}
                >
                  {mutedRouteCount > 0
                    ? t("alerts.routingMutedCount", { n: mutedRouteCount })
                    : t("alerts.routingAllOpen")}
                </span>
              </div>
              <div
                className="alert-routing-grid"
                role="table"
                aria-label={t("alerts.routingTitle")}
              >
                <div className="alert-routing-head" role="row">
                  <span role="columnheader">{t("alerts.rulesColLevel")}</span>
                  {ROUTE_CHANNELS.map((channel) => (
                    <span role="columnheader" key={channel}>
                      {t(ROUTE_CHANNEL_LABELS[channel])}
                    </span>
                  ))}
                </div>
                {ROUTE_SEVERITIES.map((severity) => {
                  const levelLabel = t(
                    severity === "critical"
                      ? "alerts.ruleLevel.critical"
                      : severity === "major"
                        ? "alerts.ruleLevel.major"
                        : "alerts.ruleLevel.info",
                  );
                  return (
                    <div className="alert-routing-row" role="row" key={severity}>
                      <span
                        role="rowheader"
                        className="alert-routing-level"
                        data-severity={severity}
                      >
                        {levelLabel}
                      </span>
                      {ROUTE_CHANNELS.map((channel) => {
                        const on = !!severityRouting?.[severity]?.[channel];
                        return (
                          <span role="cell" key={channel}>
                            <button
                              type="button"
                              role="switch"
                              aria-checked={on}
                              aria-label={`${levelLabel} · ${t(
                                ROUTE_CHANNEL_LABELS[channel],
                              )}`}
                              className={`alert-route-cell ${
                                on ? "is-on" : "is-off"
                              }`}
                              disabled={
                                !canManage || busy === "severity-routing"
                              }
                              onClick={() =>
                                void toggleRoute(severity, channel)
                              }
                            >
                              {on ? (
                                <IconCheck size={13} aria-hidden="true" />
                              ) : (
                                <IconClose size={11} aria-hidden="true" />
                              )}
                              <span>
                                {on
                                  ? t("alerts.routeOn")
                                  : t("alerts.routeOff")}
                              </span>
                            </button>
                          </span>
                        );
                      })}
                    </div>
                  );
                })}
              </div>
              <div className="alert-routing-hint">
                {t("alerts.routingHint")}
              </div>
            </div>

            <div className="alert-policy-guard">
              <div className="alert-policy-guard-title">
                {t("alerts.policyGuardTitle")}
              </div>
              <ul>
                {[
                  t("alerts.policyGuardGlobal"),
                  t("alerts.policyGuardAccount"),
                  t("alerts.policyGuardInbox"),
                ].map((item) => (
                  <li key={item}>
                    <IconCheck size={12} aria-hidden="true" />
                    <span>{item}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        </section>

        {/* ---- 投递通道：一条导航 + 一块配置区，属于同一个工作区 ---- */}
        <section className="alert-ch-section">
          <div className="alert-ch-section-head">
            <div className="alert-ch-section-title">
              <span className="alert-ch-section-icon">
                <IconFlow size={14} />
              </span>
              <h3>{t("alerts.chSectionDelivery")}</h3>
              <span className="alert-ch-section-note">
                {t("alerts.chSectionDeliveryHint")}
              </span>
            </div>
          </div>

          <div className="alert-ch-grid">
            <div
              className="alert-ch-rail"
              role="tablist"
              aria-orientation="vertical"
              aria-label={t("alerts.chSectionDelivery")}
            >
              {channels.map((item) => {
                const status = statusMeta[item.status];
                return (
                  <button
                    key={item.key}
                    type="button"
                    role="tab"
                    aria-selected={active === item.key}
                    data-channel={item.key}
                    className={
                      "alert-ch-rail-item" +
                      (active === item.key ? " is-active" : "")
                    }
                    onClick={() => setActive(item.key)}
                  >
                    <span
                      className="alert-ch-icon"
                      data-channel={item.key}
                      aria-hidden="true"
                    >
                      {item.icon}
                    </span>
                    <span className="alert-ch-rail-text">
                      <span className="alert-ch-rail-top">
                        <span className="alert-ch-rail-name">{item.title}</span>
                        <Badge variant={status.tone} size="sm" dot>
                          {status.label}
                        </Badge>
                      </span>
                      <span className="alert-ch-rail-desc" title={item.desc}>
                        {item.desc}
                      </span>
                    </span>
                  </button>
                );
              })}
            </div>

            <div
              className="alert-ch-panel"
              role="tabpanel"
              aria-label={activeChannel.title}
            >
              <div className="alert-ch-panel-head">
                <div className="alert-ch-panel-title">
                  <span
                    className="alert-ch-icon alert-ch-icon-lg"
                    data-channel={active}
                    aria-hidden="true"
                  >
                    {activeChannel.icon}
                  </span>
                  <div className="alert-ch-panel-heading">
                    <div className="alert-ch-panel-name-row">
                      <h4 className="alert-ch-panel-name">
                        {activeChannel.title}
                      </h4>
                      <Badge variant={activeStatus.tone} size="sm" dot>
                        {activeStatus.label}
                      </Badge>
                      <div className="alert-ch-panel-meta">
                        {active === "feishu" ? (
                          <>
                            <Badge
                              variant={webhookSet ? "success" : "neutral"}
                              size="sm"
                              dot
                            >
                              {webhookSet
                                ? t("alerts.webhookSaved")
                                : t("alerts.webhookUnset")}
                            </Badge>
                            <Badge
                              variant={secretSet ? "success" : "neutral"}
                              size="sm"
                              dot
                            >
                              {secretSet
                                ? t("alerts.signatureSet")
                                : t("alerts.signatureUnset")}
                            </Badge>
                          </>
                        ) : null}
                        {active === "hook" ? (
                          <>
                            <Badge
                              variant={hookSet ? "success" : "neutral"}
                              size="sm"
                              dot
                            >
                              {hookSet
                                ? t("alerts.hookAddressSaved")
                                : t("alerts.hookAddressUnset")}
                            </Badge>
                            <Badge
                              variant={hookSecretSet ? "success" : "neutral"}
                              size="sm"
                              dot
                            >
                              {hookSecretSet
                                ? t("alerts.signatureSet")
                                : t("alerts.signatureUnset")}
                            </Badge>
                            {hookSignSecretSet ? (
                              <Badge variant="success" size="sm" dot>
                                {t("alerts.dingtalkSignSecretSet")}
                              </Badge>
                            ) : null}
                          </>
                        ) : null}
                        {active === "email" ? (
                          <Badge
                            variant={mailReady ? "success" : "warning"}
                            size="sm"
                            dot
                          >
                            {mailReady ? t("alerts.smtpReady") : t("alerts.smtpUnset")}
                          </Badge>
                        ) : null}
                      </div>
                    </div>
                    <p className="alert-ch-panel-sub">
                      {activeChannel.subtitle}
                    </p>
                  </div>
                </div>
                <div className="alert-ch-panel-actions">
                  <div
                    className={
                      "alert-ch-power" + (activeEnabled ? " is-on" : "")
                    }
                  >
                    <Switch
                      checked={activeEnabled}
                      onChange={toggleActive}
                      disabled={!canManage || !activeReady}
                      ariaLabel={activeChannel.title}
                    />
                    <span className="alert-ch-power-text">
                      {activeEnabled
                        ? t("alerts.stateEnabled")
                        : t("alerts.disabled")}
                    </span>
                  </div>
                  {active === "feishu" ? (
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={busy === "test"}
                      disabled={!canManage}
                      onClick={() => void sendTest()}
                    >
                      {t("alerts.sendTest")}
                    </Button>
                  ) : null}
                  {active === "hook" ? (
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={busy === "hooktest"}
                      disabled={!hook?.enabled || !canManage}
                      onClick={() => void sendHookTest()}
                    >
                      {t("alerts.sendTest")}
                    </Button>
                  ) : null}
                  {active === "feishu" ? (
                    <Button
                      variant="primary"
                      size="sm"
                      icon={<IconSave size={14} />}
                      loading={busy === "fs"}
                      disabled={!feishu || !canManage}
                      onClick={() => void saveFeishu()}
                    >
                      {t("common.save")}
                    </Button>
                  ) : null}
                  {active === "hook" ? (
                    <Button
                      variant="primary"
                      size="sm"
                      icon={<IconSave size={14} />}
                      loading={busy === "hook"}
                      disabled={!hook || !canManage}
                      onClick={() => void saveHook()}
                    >
                      {t("common.save")}
                    </Button>
                  ) : null}
                  {active === "email" ? (
                    <Button
                      variant="primary"
                      size="sm"
                      icon={<IconSave size={14} />}
                      loading={busy === "mail"}
                      disabled={!emailCfg || !canManage}
                      onClick={() => void saveEmail()}
                    >
                      {t("common.save")}
                    </Button>
                  ) : null}
                </div>
              </div>

              <div className="alert-ch-panel-body">
                {active === "feishu" ? (
                  feishu ? (
                    <>
                      <div className="alert-ch-group">
                        <div className="alert-ch-group-head">
                          <span className="alert-ch-group-title">
                            {t("alerts.chGroupBasic")}
                          </span>
                        </div>
                        <div className="alert-form-grid">
                          <div className="field field-span-2">
                            <label className="field-label">
                              {t("alerts.feishuWebhookLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                value={feishu.webhook || ""}
                                placeholder={
                                  webhookSet
                                    ? t("alerts.keepAddress")
                                    : "https://open.feishu.cn/open-apis/bot/v2/hook/..."
                                }
                                onChange={(e) => {
                                  setWebhookClear(false);
                                  setFeishu({
                                    ...feishu,
                                    webhook: e.target.value,
                                  });
                                }}
                              />
                              {webhookSet && !webhookClear ? (
                                <span className="input-suffix">
                                  <IconButton
                                    label={t("alerts.clearWebhook")}
                                    variant="danger"
                                    onClick={() => {
                                      setWebhookClear(true);
                                      setFeishu({ ...feishu, webhook: "" });
                                    }}
                                  >
                                    <IconTrash size={14} />
                                  </IconButton>
                                </span>
                              ) : null}
                            </div>
                            <div className="field-message">
                              {webhookClear ? (
                                <span className="text-danger">
                                  {t("alerts.clearWebhookWarn")}
                                </span>
                              ) : webhookSet ? (
                                <>
                                  {t("alerts.storedCurrent")}
                                  <span className="mono">{webhookMasked}</span>
                                </>
                              ) : (
                                t("alerts.feishuWebhookHint")
                              )}
                            </div>
                          </div>
                          <div className="field">
                            <label className="field-label">
                              {t("alerts.secretLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                type="password"
                                value={feishu.secret || ""}
                                placeholder={
                                  secretSet
                                    ? t("alerts.secretPlaceholderSet")
                                    : t("alerts.secretPlaceholderFeishu")
                                }
                                onChange={(e) => {
                                  setSecretClear(false);
                                  setFeishu({
                                    ...feishu,
                                    secret: e.target.value,
                                  });
                                }}
                              />
                              {secretSet && !secretClear ? (
                                <span className="input-suffix">
                                  <IconButton
                                    label={t("alerts.clearSecret")}
                                    variant="danger"
                                    onClick={() => {
                                      setSecretClear(true);
                                      setFeishu({ ...feishu, secret: "" });
                                    }}
                                  >
                                    <IconTrash size={14} />
                                  </IconButton>
                                </span>
                              ) : null}
                            </div>
                            <div className="field-message">
                              {secretClear
                                ? t("alerts.clearSecretWarn")
                                : secretSet
                                  ? t("alerts.secretHidden")
                                  : t("alerts.secretFeishuHint")}
                            </div>
                          </div>
                          <div className="field">
                            <label className="field-label">
                              {t("alerts.cooldownLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                type="number"
                                value={feishu.cooldown || 600}
                                onChange={(e) =>
                                  setFeishu({
                                    ...feishu,
                                    cooldown: Number(e.target.value),
                                  })
                                }
                              />
                            </div>
                            <div className="field-message">
                              {t("alerts.chFeishuCooldownHint")}
                            </div>
                          </div>
                        </div>
                      </div>

                      {/* 卡片大标题默认写死产品名，这里让用户换成自己的叫法 */}
                      <div className="alert-ch-group">
                        <div className="alert-ch-group-head">
                          <span className="alert-ch-group-title">
                            {t("alerts.chGroupContent")}
                          </span>
                        </div>
                        <div className="field">
                          <label className="field-label">
                            {t("alerts.titleLabel")}
                          </label>
                          <div className="input-wrap">
                            <input
                              className="input"
                              value={feishu.title || ""}
                              placeholder={site.name}
                              maxLength={32}
                              autoComplete="off"
                              onChange={(e) =>
                                setFeishu({
                                  ...feishu,
                                  title: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="field-message">
                            {t("alerts.titleHint", { brand: titleBrand })}
                          </div>
                        </div>
                      </div>
                    </>
                  ) : (
                    <div className="skeleton skeleton-text" />
                  )
                ) : null}

                {active === "hook" ? (
                  hook ? (
                    <>
                      <div className="alert-ch-group">
                        <div className="alert-ch-group-head">
                          <span className="alert-ch-group-title">
                            {t("alerts.chGroupBasic")}
                          </span>
                        </div>
                        <div className="alert-form-grid alert-form-grid--hook">
                          <div className="field field-span-2">
                            <label className="field-label">
                              {t("alerts.hookAddressLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                value={hook.webhook || ""}
                                placeholder={
                                  hookSet
                                    ? t("alerts.keepAddress")
                                    : "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."
                                }
                                onChange={(e) => {
                                  setHookWebhookClear(false);
                                  setHook({
                                    ...hook,
                                    webhook: e.target.value,
                                  });
                                }}
                              />
                              {hookSet && !hookWebhookClear ? (
                                <span className="input-suffix">
                                  <IconButton
                                    label={t("alerts.clearHookAddress")}
                                    variant="danger"
                                    onClick={() => {
                                      setHookWebhookClear(true);
                                      setHook({ ...hook, webhook: "" });
                                    }}
                                  >
                                    <IconTrash size={14} />
                                  </IconButton>
                                </span>
                              ) : null}
                            </div>
                            <div className="field-message">
                              {hookWebhookClear ? (
                                <span className="text-danger">
                                  {t("alerts.clearHookAddressWarn")}
                                </span>
                              ) : hookSet ? (
                                <>
                                  {t("alerts.storedCurrent")}
                                  <span className="mono">{hookMasked}</span>
                                </>
                              ) : (
                                t("alerts.hookAddressHint")
                              )}
                            </div>
                          </div>

                          <div className="field">
                            <label className="field-label">
                              {t("alerts.secretLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                type="password"
                                value={hook.secret || ""}
                                placeholder={
                                  hookSecretSet
                                    ? t("alerts.secretPlaceholderSet")
                                    : t("alerts.secretPlaceholderHook")
                                }
                                onChange={(e) => {
                                  setHookSecretClear(false);
                                  setHook({
                                    ...hook,
                                    secret: e.target.value,
                                  });
                                }}
                              />
                              {hookSecretSet && !hookSecretClear ? (
                                <span className="input-suffix">
                                  <IconButton
                                    label={t("alerts.clearSecret")}
                                    variant="danger"
                                    onClick={() => {
                                      setHookSecretClear(true);
                                      setHook({ ...hook, secret: "" });
                                    }}
                                  >
                                    <IconTrash size={14} />
                                  </IconButton>
                                </span>
                              ) : null}
                            </div>
                            <div className="field-message">
                              {hookSecretClear
                                ? t("alerts.clearSecretWarn")
                                : hookSecretSet
                                  ? t("alerts.secretHidden")
                                  : t("alerts.hookSignatureHint")}
                            </div>
                          </div>

                          <div className="field">
                            <label className="field-label">
                              {t("alerts.dingtalkSignSecret")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                type="password"
                                value={hook.sign_secret || ""}
                                placeholder={
                                  hookSignSecretSet
                                    ? t("alerts.secretPlaceholderSet")
                                    : t("alerts.dingtalkSignSecretHint")
                                }
                                onChange={(e) => {
                                  setHookSignSecretClear(false);
                                  setHook({
                                    ...hook,
                                    sign_secret: e.target.value,
                                  });
                                }}
                              />
                              {hookSignSecretSet && !hookSignSecretClear ? (
                                <span className="input-suffix">
                                  <IconButton
                                    label={t("alerts.clearSecret")}
                                    variant="danger"
                                    onClick={() => {
                                      setHookSignSecretClear(true);
                                      setHook({
                                        ...hook,
                                        sign_secret: "",
                                      });
                                    }}
                                  >
                                    <IconTrash size={14} />
                                  </IconButton>
                                </span>
                              ) : null}
                            </div>
                            <div className="field-message">
                              {hookSignSecretClear
                                ? t("alerts.clearSecretWarn")
                                : hookSignSecretSet
                                  ? t("alerts.secretHidden")
                                  : t("alerts.dingtalkSignSecretHint")}
                            </div>
                          </div>

                          <div className="field">
                            <label className="field-label">
                              {t("alerts.cooldownLabel")}
                            </label>
                            <div className="input-wrap">
                              <input
                                className="input"
                                type="number"
                                value={hook.cooldown || 600}
                                onChange={(e) =>
                                  setHook({
                                    ...hook,
                                    cooldown: Number(e.target.value),
                                  })
                                }
                              />
                            </div>
                            <div className="field-message">
                              {t("alerts.chHookCooldownHint")}
                            </div>
                          </div>
                        </div>
                      </div>

                      {/* 请求体模板与额外请求头并排：一个决定 body，一个决定 headers，
                          是同一条 HTTP 请求的两半，摆在一行才好对照着改。 */}
                      <div className="alert-ch-group">
                        <div className="alert-ch-group-head">
                          <span className="alert-ch-group-title">
                            {t("alerts.chGroupPayload")}
                          </span>
                          <div className="alert-ch-presets">
                            {Object.entries(
                              query.data?.hook_presets ?? {},
                            ).map(([key, preset]) => (
                              <Button
                                key={key}
                                variant="secondary"
                                size="sm"
                                onClick={() => applyHookPreset(key)}
                              >
                                {preset.label}
                              </Button>
                            ))}
                          </div>
                        </div>

                        <div className="alc-hook-split">
                          <div className="alc-hook-col">
                            <div className="alc-hook-col-head">
                              <span className="fs-sm fw-500">
                                {t("alerts.templateLabel")}
                              </span>
                            </div>
                            <Textarea
                              value={hook.template}
                              rows={5}
                              mono
                              placeholder='{"msgtype":"markdown","markdown":{"content":"**{{title}}**\n{{text}}"}}'
                              onChange={(e) =>
                                setHook({
                                  ...hook,
                                  template: e.target.value,
                                })
                              }
                            />
                            <div className="field-message">
                              <div>{t("alerts.templateHint1")}</div>
                              <div className="alert-ch-placeholders">
                                <span className="alert-ch-placeholders-label">
                                  {t("alerts.placeholders")}
                                </span>
                                {(
                                  query.data?.hook_placeholders ?? [
                                    "title",
                                    "text",
                                    "level",
                                    "target",
                                    "metric",
                                    "value",
                                    "threshold",
                                    "time",
                                  ]
                                ).map((name) => (
                                  <code
                                    key={name}
                                    className="alert-ch-placeholder"
                                  >
                                    {`{{${name}}}`}
                                  </code>
                                ))}
                              </div>
                            </div>
                          </div>

                          <div className="alc-hook-col">
                            <div className="alc-hook-col-head">
                              <span className="fs-sm fw-500">
                                {t("alerts.extraHeaders")}
                              </span>
                            </div>
                            <Textarea
                              value={hook.headers}
                              rows={5}
                              mono
                              placeholder='{"Authorization": "Bearer ..."}'
                              onChange={(e) =>
                                setHook({
                                  ...hook,
                                  headers: e.target.value,
                                })
                              }
                            />
                            <div className="field-message">
                              {t("alerts.extraHeadersHint")}
                            </div>
                          </div>
                        </div>
                      </div>

                      <details className="alert-ch-details">
                        <summary>{t("alerts.aboutSignature")}</summary>
                        <p>
                          {t("alerts.sigIntro")}
                          <strong>{t("alerts.sigDingtalkStrong")}</strong>
                          {t("alerts.sigOutro")}
                        </p>
                      </details>
                    </>
                  ) : (
                    <div className="skeleton skeleton-text" />
                  )
                ) : null}

                {active === "email" ? (
                  emailCfg ? (
                    <div className="alert-ch-group">
                      <div className="alert-ch-group-head">
                        <span className="alert-ch-group-title">
                          {t("alerts.chGroupRecipients")}
                        </span>
                      </div>

                      {!mailReady ? (
                        <Notice
                          tone="warning"
                          title={t("alerts.smtpMissingTitle")}
                        >
                          {t("alerts.smtpMissingBody")}
                        </Notice>
                      ) : null}

                      <div
                        className={
                          "alert-ch-effective is-" + emailTargetTone
                        }
                      >
                        {emailTarget}
                      </div>

                      <div className="alert-form-grid alert-form-grid--email">
                        <Field
                          label={t("alerts.recipientsLabel")}
                          hint={
                            accountEmail
                              ? t("alerts.recipientsHintAccount", {
                                  email: accountEmail,
                                })
                              : t("alerts.recipientsHintNoAccount")
                          }
                        >
                          <Input
                            value={emailCfg.recipients}
                            onChange={(e) =>
                              setEmailCfg({
                                ...emailCfg,
                                recipients: e.target.value,
                              })
                            }
                            placeholder={t("alerts.recipientsPlaceholder")}
                            mono
                          />
                        </Field>
                        <Field
                          label={t("alerts.mailIntervalLabel")}
                          hint={t("alerts.mailIntervalHint")}
                        >
                          <Input
                            type="number"
                            min={0}
                            value={emailCfg.interval}
                            onChange={(e) =>
                              setEmailCfg({
                                ...emailCfg,
                                interval: Number(e.target.value) || 0,
                              })
                            }
                          />
                        </Field>
                        <Field
                          label={t("alerts.mailMaxRepeatsLabel")}
                          hint={t("alerts.mailMaxRepeatsHint")}
                        >
                          <Input
                            type="number"
                            min={0}
                            value={emailCfg.max_repeats}
                            onChange={(e) =>
                              setEmailCfg({
                                ...emailCfg,
                                max_repeats: Number(e.target.value) || 0,
                              })
                            }
                          />
                        </Field>
                      </div>
                    </div>
                  ) : (
                    <div className="skeleton skeleton-text" />
                  )
                ) : null}
              </div>
            </div>
          </div>
        </section>
      </div>
    </Card>
  );
}
