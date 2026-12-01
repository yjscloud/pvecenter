/* ==========================================================================
   监控告警 — 通知渠道子页面

   两件事：哪些来源允许推送（全局开关），以及往哪儿推（飞书 / 通用 Webhook /
   邮件）。三个投递通道各占一张卡 —— 它们是**互相独立**的三条链路，可以只开
   一条，也可以都开；分成三张卡后，每条通道的配置、状态与测试按钮都在自己的
   标题栏里，不会再连成一大片。
   ========================================================================== */

import { Card, CardHeader, StatCell, StatStrip } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button, IconButton } from "../../components/ui/Button";
import { Field, Input, Switch, Textarea } from "../../components/ui/Input";
import { EmptyState, Notice } from "../../components/ui/EmptyState";
import {
  IconArrowDown,
  IconBell,
  IconChat,
  IconMail,
  IconPlug,
  IconSave,
  IconTrash,
} from "../../components/Icons";
import { useSiteInfo } from "../../hooks/useSiteInfo";
import { useAlertsPage } from "./context";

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

  /* 面板名称：告警卡片标题留空时用它（见后端 alerting.resolve_title_brand），
     这里只拿来当输入框的 placeholder，让人一眼看到「不填会是什么」 */
  const site = useSiteInfo();
  /* 标题预览：与后端同一口径 —— 填了用填的，留空用面板名称 */
  const titleBrand = String(feishu?.title || "").trim() || site.name;

  const notifySources = query.data?.notify_sources ?? [];
  const notifyEnabled = query.data?.notify_enabled ?? {};
  const mutedSourceCount = notifySources.filter(
    (item) => notifyEnabled[item.id] === false,
  ).length;
  const enabledSourceCount = notifySources.length - mutedSourceCount;
  /* 三条投递通道的「可用」判定：配置齐全且开关打开才算真正会投递 */
  const hookUsable = hookSet && !!hook?.enabled;
  const emailUsable = mailReady && !!emailCfg?.enabled;

  /* 统计条 → 配置卡：概览给的是结论，点一下直接落到要改的那张卡，
     省掉「看到未配置，再自己往下找是哪张卡」这一步。 */
  const jumpTo = (id: string) => {
    const el = document.getElementById(id);
    if (!el) return;
    const reduce = window.matchMedia?.(
      "(prefers-reduced-motion: reduce)",
    ).matches;
    el.scrollIntoView({
      behavior: reduce ? "auto" : "smooth",
      block: "start",
    });
    el.classList.remove("is-jump-target");
    /* 重启动画：同一次停留里连点两次也要再闪一下 */
    void el.offsetWidth;
    el.classList.add("is-jump-target");
    window.setTimeout(() => el.classList.remove("is-jump-target"), 1600);
  };

  const jumpHint = (label: string) => t("alerts.jumpToConfigAria", { label });

  return (
    <>
      {/* 与历史页同一套连体统计条：两个页签切换时首屏节奏一致，
          区别只在统计的内容（那边是告警态势，这边是通道健康度） */}
      <StatStrip columns={4} label={t("alerts.channelsTitle")}>
        <StatCell
          label={t("alerts.kpiSources")}
          value={
            notifySources.length > 0
              ? `${enabledSourceCount}/${notifySources.length}`
              : "—"
          }
          hint={
            mutedSourceCount > 0
              ? t("alerts.kpiSourcesMuted", { n: mutedSourceCount })
              : t("alerts.kpiSourcesAll")
          }
          icon={<IconBell size={18} />}
          tone={mutedSourceCount > 0 ? "warning" : "success"}
          loading={query.isLoading}
          onClick={() => jumpTo("alert-notify")}
          title={t("alerts.jumpToConfig")}
          ariaLabel={jumpHint(t("alerts.notifyTitle"))}
          className="alert-kpi-jump"
        >
          <span className="alert-kpi-jump-icon" aria-hidden="true">
            <IconArrowDown size={14} />
          </span>
        </StatCell>
        <StatCell
          label={t("alerts.kpiFeishu")}
          value={
            webhookSet ? t("alerts.stateConfigured") : t("alerts.stateUnset")
          }
          hint={
            webhookSet
              ? secretSet
                ? t("alerts.signatureSet")
                : t("alerts.signatureUnset")
              : t("alerts.feishuWebhookHint")
          }
          icon={<IconChat size={18} />}
          tone={webhookSet ? "success" : "neutral"}
          loading={query.isLoading}
          onClick={() => jumpTo("alert-feishu")}
          title={t("alerts.jumpToConfig")}
          ariaLabel={jumpHint(t("alerts.kpiFeishu"))}
          className="alert-kpi-jump"
        >
          <span className="alert-kpi-jump-icon" aria-hidden="true">
            <IconArrowDown size={14} />
          </span>
        </StatCell>
        <StatCell
          label={t("alerts.kpiHook")}
          value={
            !hookSet
              ? t("alerts.stateUnset")
              : hook?.enabled
                ? t("alerts.stateEnabled")
                : t("alerts.disabled")
          }
          hint={
            !hookSet
              ? t("alerts.hookAddressUnset")
              : hookSecretSet
                ? t("alerts.signatureSet")
                : t("alerts.signatureUnset")
          }
          icon={<IconPlug size={18} />}
          tone={hookUsable ? "success" : hookSet ? "warning" : "neutral"}
          loading={query.isLoading}
          onClick={() => jumpTo("alert-webhook")}
          title={t("alerts.jumpToConfig")}
          ariaLabel={jumpHint(t("alerts.kpiHook"))}
          className="alert-kpi-jump"
        >
          <span className="alert-kpi-jump-icon" aria-hidden="true">
            <IconArrowDown size={14} />
          </span>
        </StatCell>
        <StatCell
          label={t("alerts.kpiEmail")}
          value={
            !mailReady
              ? t("alerts.stateUnavailable")
              : emailCfg?.enabled
                ? t("alerts.stateEnabled")
                : t("alerts.disabled")
          }
          hint={
            !mailReady
              ? t("alerts.smtpUnset")
              : emailCfg?.recipients?.trim() || accountEmail || t("alerts.mailNoAddress")
          }
          icon={<IconMail size={18} />}
          tone={emailUsable ? "success" : mailReady ? "neutral" : "warning"}
          loading={query.isLoading}
          onClick={() => jumpTo("alert-email")}
          title={t("alerts.jumpToConfig")}
          ariaLabel={jumpHint(t("alerts.kpiEmail"))}
          className="alert-kpi-jump"
        >
          <span className="alert-kpi-jump-icon" aria-hidden="true">
            <IconArrowDown size={14} />
          </span>
        </StatCell>
      </StatStrip>

      {/* 推送来源开关：管「发不发」，与下面几张通道卡（管「往哪发」）正交 */}
      <Card className="page-block alert-card" id="alert-notify">
        <CardHeader
          title={t("alerts.notifyTitle")}
          subtitle={t("alerts.notifySubtitle")}
          icon={<IconBell size={16} />}
        />
        {notifySources.length > 0 ? (
          <div className="alert-switch-grid">
            {notifySources.map((item) => {
              const on = notifyEnabled[item.id] !== false;
              return (
                <Switch
                  key={item.id}
                  checked={on}
                  disabled={!isAdmin || busy === `notify:${item.id}`}
                  onChange={(value) => void toggleNotifySource(item.id, value)}
                  label={item.label}
                  hint={
                    on
                      ? item.description
                      : t("alerts.mutedSuffix", { desc: item.description })
                  }
                />
              );
            })}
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
          <Notice tone="info" title={t("alerts.readonly")}>
            {t("alerts.readonlyNotice")}
          </Notice>
        ) : null}
      </Card>

      {/* ---- 飞书 Bot ---- */}
      <Card
        className="page-block alert-card alc-channels alert-channel-card"
        id="alert-feishu"
      >
        <CardHeader
          title={t("alerts.feishuBot")}
          subtitle={t("alerts.feishuCardSubtitle")}
          icon={<IconChat size={16} />}
          actions={
            <div className="alert-channel-actions">
              <Button
                variant="ghost"
                size="sm"
                loading={busy === "test"}
                disabled={!canManage}
                onClick={() => void sendTest()}
              >
                {t("alerts.sendTest")}
              </Button>
              <Button
                variant="primary"
                size="sm"
                icon={<IconSave size={14} />}
                loading={busy === "fs"}
                disabled={feishu === null || !canManage}
                onClick={() => void saveFeishu()}
              >
                {t("common.save")}
              </Button>
            </div>
          }
        />

        {/* 状态带：三条渠道卡统一把状态放在标题栏下方，与历史表的
            「圆点 + 文案」徽章同一读法 */}
        <div className="alert-card-status">
          <Badge
            variant={feishu && !feishu.enabled ? "warning" : "success"}
            size="sm"
            dot
          >
            {feishu && !feishu.enabled
              ? t("alerts.disabled")
              : t("alerts.stateEnabled")}
          </Badge>
          <Badge variant={webhookSet ? "success" : "neutral"} size="sm" dot>
            {webhookSet ? t("alerts.webhookSaved") : t("alerts.webhookUnset")}
          </Badge>
          <Badge variant={secretSet ? "success" : "neutral"} size="sm" dot>
            {secretSet ? t("alerts.signatureSet") : t("alerts.signatureUnset")}
          </Badge>
        </div>

        {feishu ? (
          <div className="alert-form-grid">
            <div className="field field-span-2">
              <label className="field-label">{t("alerts.feishuWebhookLabel")}</label>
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
                    setFeishu({ ...feishu, webhook: e.target.value });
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
                  <span className="text-danger">{t("alerts.clearWebhookWarn")}</span>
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
              <label className="field-label">{t("alerts.secretLabel")}</label>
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
                    setFeishu({ ...feishu, secret: e.target.value });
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
              <label className="field-label">{t("alerts.cooldownLabel")}</label>
              <div className="input-wrap">
                <input
                  className="input"
                  type="number"
                  value={feishu.cooldown || 600}
                  onChange={(e) =>
                    setFeishu({ ...feishu, cooldown: Number(e.target.value) })
                  }
                />
              </div>
            </div>
            {/* 卡片大标题默认写死产品名，这里让用户换成自己的叫法 */}
            <div className="field field-span-2">
              <label className="field-label">{t("alerts.titleLabel")}</label>
              <div className="input-wrap">
                <input
                  className="input"
                  value={feishu.title || ""}
                  placeholder={site.name}
                  maxLength={32}
                  autoComplete="off"
                  onChange={(e) =>
                    setFeishu({ ...feishu, title: e.target.value })
                  }
                />
              </div>
              <div className="field-message">
                {t("alerts.titleHint", { brand: titleBrand })}
              </div>
            </div>
          </div>
        ) : (
          <div className="skeleton skeleton-text" />
        )}
      </Card>

      {/* ---- 通用 Webhook：一个通道覆盖企业微信 / 钉钉 / Slack / 自建接收端 ---- */}
      <Card
        className="page-block alert-card alc-channels alert-channel-card"
        id="alert-webhook"
      >
        <CardHeader
          title={t("alerts.hookName")}
          subtitle={t("alerts.hookCardSubtitle")}
          icon={<IconPlug size={16} />}
          actions={
            <div className="alert-channel-actions">
              <Button
                variant="ghost"
                size="sm"
                loading={busy === "hooktest"}
                disabled={!hook?.enabled || !canManage}
                onClick={() => void sendHookTest()}
              >
                {t("alerts.sendTest")}
              </Button>
              <Button
                variant="primary"
                size="sm"
                icon={<IconSave size={14} />}
                loading={busy === "hook"}
                disabled={hook === null || !canManage}
                onClick={() => void saveHook()}
              >
                {t("common.save")}
              </Button>
            </div>
          }
        />

        <div className="alert-card-status">
          <Badge
            variant={!hookSet ? "neutral" : hook && !hook.enabled ? "warning" : "success"}
            size="sm"
            dot
          >
            {!hookSet
              ? t("alerts.stateUnset")
              : hook && !hook.enabled
                ? t("alerts.disabled")
                : t("alerts.stateEnabled")}
          </Badge>
          <Badge variant={hookSet ? "success" : "neutral"} size="sm" dot>
            {hookSet ? t("alerts.hookAddressSaved") : t("alerts.hookAddressUnset")}
          </Badge>
          <Badge variant={hookSecretSet ? "success" : "neutral"} size="sm" dot>
            {hookSecretSet ? t("alerts.signatureSet") : t("alerts.signatureUnset")}
          </Badge>
          {hookSignSecretSet ? (
            <Badge variant="success" size="sm" dot>
              {t("alerts.dingtalkSignSecretSet")}
            </Badge>
          ) : null}
        </div>

        {hook ? (
          <>
            <div className="alert-switch-row">
              <Switch
                checked={hook.enabled}
                onChange={(v) => setHook({ ...hook, enabled: v })}
                label={t("alerts.enableHook")}
                hint={t("alerts.enableHookHint")}
              />
            </div>

            <div className="alert-form-grid">
              <div className="field field-span-2">
                <label className="field-label">{t("alerts.hookAddressLabel")}</label>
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
                      setHook({ ...hook, webhook: e.target.value });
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
                    <span className="text-danger">{t("alerts.clearHookAddressWarn")}</span>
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
                <label className="field-label">{t("alerts.secretLabel")}</label>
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
                      setHook({ ...hook, secret: e.target.value });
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
                  {hookSecretClear ? (
                    t("alerts.clearSecretWarn")
                  ) : hookSecretSet ? (
                    t("alerts.secretHidden")
                  ) : (
                    t("alerts.hookSignatureHint")
                  )}
                </div>
              </div>

              <div className="field">
                <label className="field-label">{t("alerts.dingtalkSignSecret")}</label>
                <div className="input-with-suffix">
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
                      setHook({ ...hook, sign_secret: e.target.value });
                    }}
                  />
                  {hookSignSecretSet && !hookSignSecretClear ? (
                    <span className="input-suffix">
                      <IconButton
                        label={t("alerts.clearSecret")}
                        variant="danger"
                        onClick={() => {
                          setHookSignSecretClear(true);
                          setHook({ ...hook, sign_secret: "" });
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
                <label className="field-label">{t("alerts.cooldownLabel")}</label>
                <div className="input-wrap">
                  <input
                    className="input"
                    type="number"
                    value={hook.cooldown || 600}
                    onChange={(e) =>
                      setHook({ ...hook, cooldown: Number(e.target.value) })
                    }
                  />
                </div>
              </div>
            </div>

            {/* 请求体模板与额外请求头并排：一个决定 body，一个决定 headers，
                是同一条 HTTP 请求的两半，摆在一行才好对照着改。 */}
            <div className="mt-16 alc-hook-split">
              <div className="alc-hook-col">
                <div className="alc-hook-col-head">
                  <span className="fs-sm fw-500">{t("alerts.templateLabel")}</span>
                  {Object.entries(query.data?.hook_presets ?? {}).map(([key, preset]) => (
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
                <Textarea
                  value={hook.template}
                  rows={5}
                  mono
                  placeholder='{"msgtype":"markdown","markdown":{"content":"**{{title}}**\n{{text}}"}}'
                  onChange={(e) => setHook({ ...hook, template: e.target.value })}
                />
                <div className="field-message">
                  <div>{t("alerts.templateHint1")}</div>
                  <div className="mt-4">
                    {t("alerts.placeholders")}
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
                      <span
                        key={name}
                        className="mono fs-xs"
                        style={{ marginRight: 8 }}
                      >
                        {`{{${name}}}`}
                      </span>
                    ))}
                  </div>
                </div>
              </div>

              <div className="alc-hook-col">
                <div className="alc-hook-col-head">
                  <span className="fs-sm fw-500">{t("alerts.extraHeaders")}</span>
                </div>
                <Textarea
                  value={hook.headers}
                  rows={5}
                  mono
                  placeholder='{"Authorization": "Bearer ..."}'
                  onChange={(e) => setHook({ ...hook, headers: e.target.value })}
                />
                <div className="field-message">{t("alerts.extraHeadersHint")}</div>
              </div>
            </div>

            <div className="mt-12">
              <Notice tone="info" title={t("alerts.aboutSignature")}>
                {t("alerts.sigIntro")}
                <strong>{t("alerts.sigDingtalkStrong")}</strong>
                {t("alerts.sigOutro")}
              </Notice>
            </div>
          </>
        ) : (
          <div className="skeleton skeleton-text" />
        )}
      </Card>

      {/* ---- 邮件：第三条投递路径。收件人按用户各自配置（留空 = 用账号邮箱），
             重复提醒的节奏也各配一份 ---- */}
      <Card
        className="page-block alert-card alc-channels alert-channel-card"
        id="alert-email"
      >
        <CardHeader
          title={t("alerts.emailTitle")}
          subtitle={t("alerts.emailSubtitle")}
          icon={<IconMail size={16} />}
          actions={
            <div className="alert-channel-actions">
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
            </div>
          }
        />

        <div className="alert-card-status">
          <Badge variant={mailReady ? "success" : "warning"} size="sm" dot>
            {mailReady ? t("alerts.smtpReady") : t("alerts.smtpUnset")}
          </Badge>
          <Badge
            variant={emailCfg?.enabled ? "success" : "neutral"}
            size="sm"
            dot
          >
            {emailCfg?.enabled ? t("alerts.stateEnabled") : t("alerts.disabled")}
          </Badge>
        </div>

        {!mailReady ? (
          <div className="mb-16">
            <Notice tone="warning" title={t("alerts.smtpMissingTitle")}>
              {t("alerts.smtpMissingBody")}
            </Notice>
          </div>
        ) : null}

        {emailCfg ? (
          <>
            <div className="alert-switch-row">
              <Switch
                checked={emailCfg.enabled}
                onChange={(v) => setEmailCfg({ ...emailCfg, enabled: v })}
                label={t("alerts.enableEmail")}
                hint={t("alerts.enableEmailHint")}
              />
              {/* 当前**实际**会发到哪里。这一行解释「我的邮箱明明是好的，为什么
                  收不到告警」：收件人留空时用账号邮箱，开关关着时两边都白搭。 */}
              <div className="alert-switch-note">
                {emailCfg.enabled
                  ? emailCfg.recipients.trim()
                    ? t("alerts.mailEffectiveTo", { to: emailCfg.recipients })
                    : accountEmail
                      ? t("alerts.mailEffectiveAccount", { email: accountEmail })
                      : t("alerts.mailNoAddress")
                  : t("alerts.mailDisabledNow")}
              </div>
            </div>
            <div className="alert-form-grid">
              <Field
                className="field-span-2"
                label={t("alerts.recipientsLabel")}
                hint={
                  accountEmail
                    ? t("alerts.recipientsHintAccount", { email: accountEmail })
                    : t("alerts.recipientsHintNoAccount")
                }
              >
                <Input
                  value={emailCfg.recipients}
                  onChange={(e) =>
                    setEmailCfg({ ...emailCfg, recipients: e.target.value })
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
          </>
        ) : (
          <div className="skeleton skeleton-text" />
        )}
      </Card>
    </>
  );
}
