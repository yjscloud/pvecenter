/* ==========================================================================
   pvecenter — 飞书机器人（在飞书里控制虚拟机）
   --------------------------------------------------------------------------
   整页收在一个连续面板里，不再用多张等重卡片把页面切成一条条横带：
     顶部  机器人身份 / 关键读数 / 启用开关
     左侧  应用凭据 → 事件订阅 → 访问控制 → 运行默认值
     右侧  测试消息与指令速查（窄屏落到主配置下方）
     底部  全页共用的保存条
   分区之间只用发丝线分隔，保持「同一份配置」的阅读连续性。
   ========================================================================== */

import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { connectionsApi, feishuApi } from "../api/endpoints";
import { PageShell } from "../components/Layout";
import { Badge } from "../components/ui/Badge";
import { Button } from "../components/ui/Button";
import { ErrorState, Notice } from "../components/ui/EmptyState";
import { Input, Select, Switch, Textarea } from "../components/ui/Input";
import {
  IconBox,
  IconChat,
  IconCheck,
  IconChevronRight,
  IconCopy,
  IconFeishu,
  IconInfo,
  IconKey,
  IconLink,
  IconSave,
  IconShield,
  IconTerminal,
} from "../components/Icons";
import { UnsavedChangesDialog, useUnsavedChanges } from "../hooks/useUnsavedChanges";
import { useToast } from "../hooks/useToast";
import { useAuth } from "../hooks/useAuth";
import { useT } from "../i18n";
import { copyText } from "../utils/clipboard";
import type { BotConfig } from "../api/types";
import "../styles/feishu.css";

const PLATFORM_URL = "https://open.feishu.cn/app";

/** 机器人依赖的权限与事件，照抄到开放平台即可 */
const SCOPES = [
  "im:message",
  "im:message:send_as_bot",
  "im.message.receive_v1",
  "card.action.trigger",
];

function errText(err: unknown): string {
  const detail = (err as any)?.response?.data?.detail;
  if (typeof detail === "string" && detail) return detail;
  return err instanceof Error ? err.message : String(err);
}

const EMPTY: BotConfig = {
  enabled: false,
  app_id: "",
  app_secret: "",
  verification_token: "",
  encrypt_key: "",
  allowed_chat_ids: [],
  allowed_user_ids: [],
  allow_write: true,
  allow_create: true,
  default_template_vmid: "",
  default_connection_id: "",
  default_node: "",
  default_storage: "",
  default_backup_storage: "",
  max_vms: 20,
};

/** 白名单按「一行一个」填写，空行不该算一条，也不该把 ["\n"] 存回后端 */
function lines(list: string[] | undefined): string[] {
  return (list ?? []).map((item) => item.trim()).filter(Boolean);
}

/** 只比较真正会提交的字段：首尾空白与空行不该让「保存」一直亮着 */
function normalize(cfg: BotConfig): BotConfig {
  return {
    ...cfg,
    allowed_chat_ids: lines(cfg.allowed_chat_ids),
    allowed_user_ids: lines(cfg.allowed_user_ids),
  };
}

export function FeishuBot() {
  const t = useT();
  const qc = useQueryClient();
  const toast = useToast();
  // 机器人是全局单例：这一页只对管理员开放（接口同样要求管理员）
  const { hasPermission } = useAuth();
  /* 飞书机器人是面板自身的配置：与后端 feishu.py 一致（settings.manage） */
  const canManage = hasPermission("settings.manage");

  const [form, setForm] = useState<BotConfig | null>(null);
  /** 上次保存（或服务端最新）的配置，用来判断「有没有未保存的修改」 */
  const [baseline, setBaseline] = useState<BotConfig | null>(null);
  const [busy, setBusy] = useState("");
  const [testChat, setTestChat] = useState("");
  /** 哪个复制按钮刚成功：url / scopes，1.6 秒后自动复位 */
  const [copied, setCopied] = useState("");

  const query = useQuery({ queryKey: ["feishu", "bot"], queryFn: feishuApi.get, retry: false });

  /* 连接列表：与顶栏作用域 / 连接管理共用同一份缓存（queryKey 一致） */
  const connectionsQuery = useQuery({
    queryKey: ["connections"],
    queryFn: connectionsApi.list,
    staleTime: 300_000,
    retry: false,
  });
  const conns = connectionsQuery.data ?? [];

  useEffect(() => {
    if (!query.data?.config) return;
    setForm((prev) => prev ?? normalize({ ...EMPTY, ...query.data!.config }));
    setBaseline((prev) => prev ?? normalize({ ...EMPTY, ...query.data!.config }));
  }, [query.data]);

  const dirty = useMemo(
    () =>
      Boolean(form && baseline) &&
      JSON.stringify(normalize(form as BotConfig)) !== JSON.stringify(baseline),
    [form, baseline],
  );
  const unsaved = useUnsavedChanges(dirty);

  const chats = useMemo(() => lines(form?.allowed_chat_ids), [form]);
  const users = useMemo(() => lines(form?.allowed_user_ids), [form]);
  const credentialsReady = Boolean(form?.app_id && (form.app_secret || form.app_secret_set));
  const eventUrl = query.data?.event_url || "";
  const commands = query.data?.commands ?? [];

  function adopt(cfg: BotConfig) {
    const next = normalize({ ...EMPTY, ...cfg });
    setForm(next);
    setBaseline(next);
  }

  function discard() {
    if (baseline) setForm(baseline);
  }

  function flashCopied(key: string) {
    setCopied(key);
    window.setTimeout(() => setCopied((prev) => (prev === key ? "" : prev)), 1600);
  }

  async function save() {
    if (!form) return;
    setBusy("save");
    try {
      const normalized = normalize(form);
      const res = await feishuApi.save({
        ...normalized,
        allowed_chat_ids: normalized.allowed_chat_ids.join("\n"),
        allowed_user_ids: normalized.allowed_user_ids.join("\n"),
      });
      /* 用服务端回显重建表单：App Secret 等密文不会回传，输入框要随之清空，
         否则刚输入的密钥会一直留在页面上 */
      if (res.config) adopt(res.config);
      await qc.invalidateQueries({ queryKey: ["feishu", "bot"] });
      toast.success(t("feishu.saveOk"), t("feishu.saveOkDetail"));
    } catch (err) {
      toast.error(t("common.opFailed"), errText(err));
    } finally {
      setBusy("");
    }
  }

  async function copyCallback() {
    if (!eventUrl) return;
    const ok = await copyText(eventUrl);
    /* 内网 http 访问时 Clipboard API 不可用：别再假装复制成功 */
    if (!ok) {
      toast.error(t("feishu.copyFailed"), eventUrl);
      return;
    }
    flashCopied("url");
    toast.success(t("feishu.copyCallbackOk"), eventUrl);
  }

  async function copyScopes() {
    const ok = await copyText(SCOPES.join("\n"));
    if (!ok) {
      toast.error(t("feishu.copyFailed"));
      return;
    }
    flashCopied("scopes");
    toast.success(t("feishu.scopesCopied"));
  }

  async function sendTest() {
    const chat = testChat.trim();
    if (!chat) return;
    setBusy("test");
    try {
      const res = await feishuApi.test(chat);
      toast.success(t("feishu.testSent"), res.detail || chat);
    } catch (err) {
      toast.error(t("common.opFailed"), errText(err));
    } finally {
      setBusy("");
    }
  }

  const hasAllowlist = chats.length + users.length > 0;
  const allowCount = hasAllowlist
    ? t("feishu.allowlistCount", { chats: chats.length, users: users.length })
    : t("feishu.allowlistNone");

  const testHint = !credentialsReady
    ? t("feishu.testNeedSave")
    : dirty
      ? t("feishu.testNeedCommit")
      : t("feishu.testInlineHint");
  const testReady = credentialsReady && !dirty && Boolean(testChat.trim());
  const canTest = canManage && testReady;

  return (
    <PageShell
      className="feishu-page"
      title={
        <>
          <IconFeishu size={20} className="fb-title-icon" />
          {t("feishu.title")}
        </>
      }
      subtitle={t("feishu.subtitle")}
      actions={
        <div className="fb-head-actions">
          {dirty ? (
            <Badge variant="warning" size="sm" dot>
              {t("feishu.unsaved")}
            </Badge>
          ) : null}
          {dirty ? (
            <Button variant="ghost" disabled={busy === "save"} onClick={discard}>
              {t("feishu.discard")}
            </Button>
          ) : null}
          <Button
            variant="primary"
            icon={<IconSave size={15} />}
            loading={busy === "save"}
            disabled={!canManage || !form || !dirty}
            onClick={() => void save()}
          >
            {t("common.save")}
          </Button>
        </div>
      }
    >
      {query.isError ? (
        <ErrorState
          title={t("state.loadFailed")}
          message={errText(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : !form ? (
        <div className="fb-loading">
          <div className="card fb-card">
            <div className="skeleton skeleton-text" style={{ width: 180 }} />
            <div className="skeleton skeleton-text" style={{ marginTop: 14, width: "72%" }} />
          </div>
          <div className="card fb-card">
            <div className="skeleton skeleton-text" style={{ width: 220 }} />
            <div className="skeleton skeleton-text" style={{ marginTop: 14, width: "58%" }} />
          </div>
        </div>
      ) : (
        <>
          {!canManage ? (
            <Notice tone="info" title={t("feishu.readOnlyTitle")}>
              {t("feishu.readOnly")}
            </Notice>
          ) : null}

          <section className="fb-console card">
            <header className="fb-console-head">
              <div className="fb-bot">
                <span className="fb-bot-mark" aria-hidden="true">
                  <IconFeishu size={24} />
                </span>
                <div className="fb-bot-copy">
                  <div className="fb-bot-name">
                    {t("feishu.heroBotName")}
                    <Badge
                      variant={form.enabled ? "success" : "neutral"}
                      size="sm"
                      dot
                      pulse={form.enabled}
                    >
                      {form.enabled ? t("feishu.statusEnabled") : t("feishu.statusDisabled")}
                    </Badge>
                  </div>
                  <div className="fb-bot-sub">
                    <code>{form.app_id || t("feishu.notConfigured")}</code>
                    <span className="fb-sep" aria-hidden="true" />
                    <span>{t("feishu.saveToApply")}</span>
                  </div>
                </div>
              </div>

              <dl className="fb-facts">
                <div className="fb-fact">
                  <dt>{t("feishu.factsCallback")}</dt>
                  <dd title={eventUrl || undefined}>
                    {eventUrl ? t("feishu.callbackReady") : t("feishu.notConfigured")}
                  </dd>
                </div>
                <div className="fb-fact">
                  <dt>{t("feishu.factsAllowlist")}</dt>
                  <dd>{allowCount}</dd>
                </div>
                <div className="fb-fact">
                  <dt>{t("feishu.factsTemplate")}</dt>
                  <dd className={form.default_template_vmid ? "mono" : undefined}>
                    {form.default_template_vmid || t("feishu.notConfigured")}
                  </dd>
                </div>
              </dl>

              <div className="fb-enable">
                <div className="fb-enable-text">
                  <span>{t("feishu.enableLabel")}</span>
                  <small>{t("feishu.enableHint")}</small>
                </div>
                <Switch
                  checked={form.enabled}
                  ariaLabel={t("feishu.enableLabel")}
                  disabled={!canManage}
                  onChange={(v) => setForm({ ...form, enabled: v })}
                />
              </div>
            </header>

            <div className="fb-console-body">
              <div className="fb-console-main">
                <section className="fb-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconKey size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.credentialsTitle")}</h3>
                      <p>{t("feishu.credentialsSubtitle")}</p>
                    </div>
                    <a
                      className="fb-link"
                      href={PLATFORM_URL}
                      target="_blank"
                      rel="noreferrer noopener"
                    >
                      {t("feishu.openPlatform")}
                      <IconChevronRight size={13} />
                    </a>
                  </div>
                  <div className="fb-form-grid">
                    <Input
                      label={t("feishu.appIdLabel")}
                      value={form.app_id}
                      placeholder="cli_xxxxxxxx"
                      mono
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, app_id: e.target.value })}
                    />
                    <Input
                      label={t("feishu.appSecretLabel")}
                      type="password"
                      value={form.app_secret}
                      placeholder={
                        form.app_secret_set
                          ? t("feishu.appSecretPlaceholderSet")
                          : t("feishu.appSecretPlaceholder")
                      }
                      hint={t("feishu.appSecretHint")}
                      autoComplete="new-password"
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, app_secret: e.target.value })}
                    />
                  </div>
                </section>

                <section className="fb-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconLink size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.eventsTitle")}</h3>
                      <p>{t("feishu.eventsSubtitle")}</p>
                    </div>
                  </div>

                  <div className="fb-callback">
                    <span className="fb-label">{t("feishu.callbackLabel")}</span>
                    <div className="fb-url-row">
                      <code className="fb-url wrap-anywhere" title={eventUrl || undefined}>
                        {eventUrl || "—"}
                      </code>
                      <button
                        type="button"
                        className="fb-copy-btn"
                        disabled={!eventUrl}
                        title={t("feishu.copyCallback")}
                        aria-label={t("feishu.copyCallback")}
                        onClick={() => void copyCallback()}
                      >
                        {copied === "url" ? <IconCheck size={15} /> : <IconCopy size={15} />}
                      </button>
                    </div>
                    <p className="fb-hint">{t("feishu.callbackHint")}</p>
                  </div>

                  <div className="fb-form-grid">
                    <Input
                      label={t("feishu.verifyTokenLabel")}
                      type="password"
                      value={form.verification_token}
                      placeholder={
                        form.verification_token_set
                          ? t("feishu.verifyTokenPlaceholderSet")
                          : t("feishu.verifyTokenPlaceholder")
                      }
                      hint={t("feishu.verifyTokenHint")}
                      autoComplete="off"
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, verification_token: e.target.value })}
                    />
                    <Input
                      label={t("feishu.encryptKeyLabel")}
                      value={form.encrypt_key}
                      placeholder={
                        form.encrypt_key_set
                          ? t("feishu.encryptKeyPlaceholderSet")
                          : t("feishu.encryptKeyPlaceholder")
                      }
                      hint={t("feishu.encryptKeyHint")}
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, encrypt_key: e.target.value })}
                    />
                  </div>

                  <div className="fb-scopes">
                    <div className="fb-scopes-head">
                      <span>{t("feishu.scopesLabel")}</span>
                      <button
                        type="button"
                        className="fb-text-btn"
                        onClick={() => void copyScopes()}
                      >
                        {copied === "scopes" ? t("feishu.scopesCopied") : t("feishu.scopesCopy")}
                      </button>
                    </div>
                    <div className="fb-scope-list">
                      {SCOPES.map((scope) => (
                        <code key={scope} className="fb-scope">
                          {scope}
                        </code>
                      ))}
                    </div>
                    <p className="fb-hint">{t("feishu.scopesHint")}</p>
                  </div>
                </section>

                <section className="fb-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconShield size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.accessTitle")}</h3>
                      <p>{t("feishu.accessSubtitle")}</p>
                    </div>
                    <span className="fb-count">{allowCount}</span>
                  </div>

                  <div className="fb-group">
                    <div className="fb-group-head">
                      <h4>{t("feishu.allowlistTitle")}</h4>
                      <p>{t("feishu.allowlistSubtitle")}</p>
                    </div>
                    <div className="fb-form-grid">
                      <Textarea
                        label={
                          <>
                            {t("feishu.chatIdsLabel")}
                            <span className="fb-count">
                              {t("feishu.countChats", { n: chats.length })}
                            </span>
                          </>
                        }
                        rows={3}
                        mono
                        value={form.allowed_chat_ids.join("\n")}
                        placeholder={t("feishu.chatIdsPlaceholder")}
                        hint={t("feishu.chatIdsHint")}
                        disabled={!canManage}
                        onChange={(e) =>
                          setForm({ ...form, allowed_chat_ids: e.target.value.split("\n") })
                        }
                      />
                      <Textarea
                        label={
                          <>
                            {t("feishu.userIdsLabel")}
                            <span className="fb-count">
                              {t("feishu.countUsers", { n: users.length })}
                            </span>
                          </>
                        }
                        rows={3}
                        mono
                        value={form.allowed_user_ids.join("\n")}
                        placeholder={t("feishu.userIdsPlaceholder")}
                        hint={t("feishu.userIdsHint")}
                        disabled={!canManage}
                        onChange={(e) =>
                          setForm({ ...form, allowed_user_ids: e.target.value.split("\n") })
                        }
                      />
                    </div>
                    {!hasAllowlist ? (
                      <div className="fb-notice">
                        <Notice tone="warning">{t("feishu.allowlistEmptyHint")}</Notice>
                      </div>
                    ) : (
                      <p className="fb-hint fb-allowlist-note">
                        {t("feishu.allowlistEmptyHint")}
                      </p>
                    )}
                  </div>

                  <div className="fb-group">
                    <div className="fb-group-head">
                      <h4>{t("feishu.runtimeTitle")}</h4>
                      <p>{t("feishu.runtimeSubtitle")}</p>
                    </div>
                    <div className="fb-switch-grid">
                      <div className="fb-switch-item">
                        <Switch
                          checked={form.allow_write}
                          label={t("feishu.allowWriteLabel")}
                          hint={t("feishu.allowWriteHint")}
                          ariaLabel={t("feishu.allowWriteLabel")}
                          disabled={!canManage}
                          onChange={(v) => setForm({ ...form, allow_write: v })}
                        />
                      </div>
                      <div className="fb-switch-item">
                        <Switch
                          checked={form.allow_create}
                          label={t("feishu.allowCreateLabel")}
                          hint={t("feishu.allowCreateHint")}
                          ariaLabel={t("feishu.allowCreateLabel")}
                          disabled={!canManage}
                          onChange={(v) => setForm({ ...form, allow_create: v })}
                        />
                      </div>
                    </div>
                  </div>
                </section>

                <section className="fb-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconBox size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.defaultsTitle")}</h3>
                      <p>{t("feishu.defaultsSubtitle")}</p>
                    </div>
                    <span className="fb-header-note">{t("feishu.defaultsAdvancedHint")}</span>
                  </div>
                  <div className="fb-form-grid fb-form-grid--3">
                    <Input
                      label={t("feishu.templateVmidLabel")}
                      value={form.default_template_vmid}
                      placeholder="100"
                      mono
                      disabled={!canManage}
                      hint={t("feishu.templateVmidHint")}
                      onChange={(e) =>
                        setForm({ ...form, default_template_vmid: e.target.value })
                      }
                    />
                    <Select
                      label={t("feishu.defaultConnectionLabel")}
                      value={form.default_connection_id ?? ""}
                      placeholder={t("feishu.defaultConnectionAuto")}
                      hint={t("feishu.defaultConnectionHint")}
                      disabled={!canManage}
                      options={(() => {
                        const opts = conns.map((c) => ({
                          value: c.id,
                          label: c.name || c.host || c.id,
                        }));
                        /* 存的连接已被删除时，别让下拉框悄悄显示成「自动」 */
                        const saved = form.default_connection_id;
                        if (saved && !conns.some((c) => c.id === saved)) {
                          opts.unshift({
                            value: saved,
                            label: `${saved}${t("feishu.defaultConnectionMissing")}`,
                          });
                        }
                        return opts;
                      })()}
                      onChange={(e) =>
                        setForm({ ...form, default_connection_id: e.target.value })
                      }
                    />
                    <Input
                      label={t("feishu.defaultNodeLabel")}
                      value={form.default_node}
                      placeholder="pve"
                      mono
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, default_node: e.target.value })}
                    />
                    <Input
                      label={t("feishu.defaultStorageLabel")}
                      value={form.default_storage}
                      placeholder="local-lvm"
                      mono
                      disabled={!canManage}
                      onChange={(e) => setForm({ ...form, default_storage: e.target.value })}
                    />
                    <Input
                      label={t("feishu.defaultBackupStorageLabel")}
                      value={form.default_backup_storage}
                      placeholder="local"
                      mono
                      disabled={!canManage}
                      hint={t("feishu.defaultBackupStorageHint")}
                      onChange={(e) =>
                        setForm({ ...form, default_backup_storage: e.target.value })
                      }
                    />
                  </div>
                </section>
              </div>

              <aside className="fb-console-side">
                <section className="fb-side-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconChat size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.testTitle")}</h3>
                      <p>{t("feishu.testSubtitle")}</p>
                    </div>
                  </div>
                  <div className="fb-test-body">
                    <Input
                      label={t("feishu.testChatLabel")}
                      value={testChat}
                      placeholder={t("feishu.testPlaceholder")}
                      mono
                      list="feishu-chat-options"
                      disabled={!canManage}
                      onChange={(e) => setTestChat(e.target.value)}
                    />
                    <datalist id="feishu-chat-options">
                      {chats.map((chat) => (
                        <option key={chat} value={chat} />
                      ))}
                    </datalist>
                    <Button
                      variant="secondary"
                      block
                      icon={testReady ? <IconChat size={15} /> : <IconInfo size={15} />}
                      loading={busy === "test"}
                      disabled={!canTest}
                      title={testHint}
                      onClick={() => void sendTest()}
                    >
                      {t("feishu.testSend")}
                    </Button>
                    <p className={`fb-test-hint${testReady ? " is-ready" : ""}`}>
                      {testReady ? <IconCheck size={13} /> : <IconInfo size={13} />}
                      <span>{testHint}</span>
                    </p>
                  </div>
                </section>

                <section className="fb-side-section">
                  <div className="fb-section-head">
                    <span className="fb-section-icon">
                      <IconTerminal size={16} />
                    </span>
                    <div className="fb-section-title">
                      <h3>{t("feishu.commandsTitle")}</h3>
                      <p>{t("feishu.commandsSubtitle")}</p>
                    </div>
                    <span className="fb-count">
                      {t("feishu.commandsCount", { n: commands.length })}
                    </span>
                  </div>
                  {commands.length ? (
                    <ul className="fb-cmd-list">
                      {commands.map((c) => (
                        <li className="fb-cmd" key={c.cmd}>
                          <code>{c.cmd}</code>
                          <span>{c.desc}</span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="fb-hint">{t("feishu.commandsEmpty")}</p>
                  )}
                  <p className="fb-cmd-foot">
                    <IconInfo size={14} />
                    <span>{t("feishu.commandsHint")}</span>
                  </p>
                </section>
              </aside>
            </div>

            <footer className="fb-console-foot">
              <span className={`fb-form-state${dirty ? " is-dirty" : ""}`} role="status">
                {dirty ? t("feishu.unsaved") : t("feishu.savedState")}
              </span>
              <div className="fb-form-buttons">
                {dirty ? (
                  <Button variant="ghost" disabled={busy === "save"} onClick={discard}>
                    {t("feishu.discard")}
                  </Button>
                ) : null}
                <Button
                  variant="primary"
                  icon={<IconSave size={15} />}
                  loading={busy === "save"}
                  disabled={!canManage || !dirty}
                  onClick={() => void save()}
                >
                  {t("common.save")}
                </Button>
              </div>
            </footer>
          </section>
        </>
      )}

      <UnsavedChangesDialog blocker={unsaved} />
    </PageShell>
  );
}
