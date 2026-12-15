/* ==========================================================================
   监控告警 — 消息模板子页面

   三栏工作台：
     * 左栏列出模板分类（按指标 / 资源域 / 来源族分组），搜索与筛选都在这里；
     * 中栏编辑标题与正文，常用变量常驻在输入框上方，底部固定保存条；
       实时预览就在正文旁边（宽度不够时落到正文下方），边改边对照；
     * 右栏是变量说明：变量带说明和示例值，点一下就插到光标处；
     * 未知变量会集中提示并标出输入框，但仍按后端口径原样发送，不拦截保存。
   ========================================================================== */

import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { Card, CardHeader } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button } from "../../components/ui/Button";
import { Field, Input, Switch, Textarea } from "../../components/ui/Input";
import { ConfirmDialog } from "../../components/ui/ConfirmDialog";
import {
  IconAlert,
  IconBackup,
  IconChat,
  IconCheck,
  IconChevronLeft,
  IconChevronRight,
  IconClose,
  IconCopy,
  IconCpu,
  IconDisk,
  IconEdit,
  IconEye,
  IconGlobe,
  IconInfo,
  IconLayers,
  IconMail,
  IconMemory,
  IconMonitor,
  IconMore,
  IconPhone,
  IconPlug,
  IconPlus,
  IconPower,
  IconRefresh,
  IconSave,
  IconSearch,
  IconShield,
  IconTrash,
} from "../../components/Icons";
import { useToast } from "../../hooks/useToast";
import type { MessageKey, TFunc } from "../../i18n";
import { useI18n } from "../../i18n";
import type {
  AlertTemplateLibraryEntry,
  AlertTemplateVariant,
} from "../../api/types";
import { alertsApi } from "../../api/endpoints";
import "../../styles/alerts-templates.css";
import { useAlertsPage } from "./context";
import {
  TPL_DOMAINS,
  TPL_FEISHU_GUIDE_KEYS,
  TPL_MAIL_GUIDE_KEYS,
  TPL_RECOVERY,
  TPL_SOURCE_FAMILIES,
  TPL_TAB_GROUPS,
  TPL_TAB_KEYS,
  tplSections,
  type TplTab,
} from "./shared";

type Channel = "mail" | "feishu";
type InsertTarget = "subject" | "channel";
type CategoryFilter = "all" | "custom" | "builtin";

const FILTER_OPTIONS: Array<{ id: CategoryFilter; labelKey: MessageKey }> = [
  { id: "all", labelKey: "alerts.tplFilterAll" },
  { id: "custom", labelKey: "alerts.tplFilterCustom" },
  { id: "builtin", labelKey: "alerts.tplFilterBuiltin" },
];

/** 指标分类的展示名与图标：分类列表、页签、预览标题共用一份。 */
const METRIC_LABEL_KEYS: Record<TplTab, MessageKey | ""> = {
  mem: "alerts.metric.mem",
  cpu: "alerts.metric.cpu",
  disk: "alerts.metric.disk",
  offline: "alerts.metric.offline",
  backup: "alerts.metric.backup",
  domain_availability: "alerts.metric.offline",
  domain_performance: "alerts.metric.cpu",
  domain_capacity: "alerts.metric.disk",
  domain_backup: "alerts.metric.backup",
  /* 来源族不是指标告警：真实投递里 {metric} 为空，预览也不能凭空给一个 */
  source_security: "",
  source_platform: "",
  source_quota: "",
  source_frp: "",
  recovery: "alerts.metric.cpu",
};

const METRIC_ICONS: Record<TplTab, ReactNode> = {
  mem: <IconMemory size={15} />,
  cpu: <IconCpu size={15} />,
  disk: <IconDisk size={15} />,
  offline: <IconPower size={15} />,
  backup: <IconBackup size={15} />,
  domain_availability: <IconPower size={15} />,
  domain_performance: <IconCpu size={15} />,
  domain_capacity: <IconDisk size={15} />,
  domain_backup: <IconBackup size={15} />,
  source_security: <IconShield size={15} />,
  source_platform: <IconBackup size={15} />,
  source_quota: <IconMemory size={15} />,
  source_frp: <IconGlobe size={15} />,
  recovery: <IconCheck size={15} />,
};

/** 每个页签用哪种指标的样例数据（状态型没有百分比）。 */
const TAB_SAMPLE_METRIC: Record<TplTab, string> = {
  mem: "mem",
  cpu: "cpu",
  disk: "disk",
  offline: "offline",
  backup: "backup",
  domain_availability: "offline",
  domain_performance: "cpu",
  domain_capacity: "disk",
  domain_backup: "backup",
  source_security: "offline",
  source_platform: "backup",
  source_quota: "offline",
  source_frp: "offline",
  recovery: "cpu",
};

const SAMPLE_RULE_KEYS: Record<TplTab, MessageKey> = {
  mem: "alerts.tplSampleRule.mem",
  cpu: "alerts.tplSampleRule.cpu",
  disk: "alerts.tplSampleRule.disk",
  offline: "alerts.tplSampleRule.offline",
  backup: "alerts.tplSampleRule.backup",
  domain_availability: "alerts.tplSampleRule.offline",
  domain_performance: "alerts.tplSampleRule.cpu",
  domain_capacity: "alerts.tplSampleRule.disk",
  domain_backup: "alerts.tplSampleRule.backup",
  source_security: "alerts.tplSampleRule.sourceSecurity",
  source_platform: "alerts.tplSampleRule.sourcePlatform",
  source_quota: "alerts.tplSampleRule.sourceQuota",
  source_frp: "alerts.tplSampleRule.sourceFrp",
  recovery: "alerts.tplSampleRule.recovery",
};

const SAMPLE_TEXT_KEYS: Record<TplTab, MessageKey> = {
  mem: "alerts.tplSampleText.mem",
  cpu: "alerts.tplSampleText.cpu",
  disk: "alerts.tplSampleText.disk",
  offline: "alerts.tplSampleText.offline",
  backup: "alerts.tplSampleText.backup",
  domain_availability: "alerts.tplSampleText.offline",
  domain_performance: "alerts.tplSampleText.cpu",
  domain_capacity: "alerts.tplSampleText.disk",
  domain_backup: "alerts.tplSampleText.backup",
  source_security: "alerts.tplSampleText.sourceSecurity",
  source_platform: "alerts.tplSampleText.sourcePlatform",
  source_quota: "alerts.tplSampleText.sourceQuota",
  source_frp: "alerts.tplSampleText.sourceFrp",
  recovery: "alerts.tplSampleText.recovery",
};

/** 命名模板库的「适用域」标签：只用于筛选与提示，不限制复用。 */
const LIBRARY_SCOPES: Array<{ id: string; labelKey: MessageKey }> = [
  { id: "all", labelKey: "alerts.tplScope.all" },
  ...TPL_DOMAINS.map((id) => ({ id, labelKey: TPL_TAB_KEYS[id] })),
  ...TPL_SOURCE_FAMILIES.map((id) => ({ id, labelKey: TPL_TAB_KEYS[id] })),
  { id: TPL_RECOVERY, labelKey: TPL_TAB_KEYS[TPL_RECOVERY] },
];

/** 变量按用途分组：17 个变量平铺成一排反而更难找。 */
const VAR_GROUPS: Array<{ label: MessageKey; vars: string[] }> = [
  {
    label: "alerts.tplVarGroup.core",
    vars: ["level", "severity", "title", "text", "rule", "kind", "target", "target_type"],
  },
  {
    label: "alerts.tplVarGroup.object",
    vars: ["node", "ip", "vmid"],
  },
  {
    label: "alerts.tplVarGroup.metric",
    vars: ["metric", "value", "threshold", "unit", "used", "total", "status", "headline", "advice"],
  },
  { label: "alerts.tplVarGroup.time", vars: ["time"] },
];

const VAR_LABEL_KEYS: Record<string, MessageKey> = {
  level: "alerts.tplVar.level",
  severity: "alerts.tplVar.severity",
  title: "alerts.tplVar.title",
  text: "alerts.tplVar.text",
  rule: "alerts.tplVar.rule",
  kind: "alerts.tplVar.kind",
  target: "alerts.tplVar.target",
  target_type: "alerts.tplVar.targetType",
  node: "alerts.tplVar.node",
  ip: "alerts.tplVar.ip",
  vmid: "alerts.tplVar.vmid",
  metric: "alerts.tplVar.metric",
  value: "alerts.tplVar.value",
  threshold: "alerts.tplVar.threshold",
  unit: "alerts.tplVar.unit",
  used: "alerts.tplVar.used",
  total: "alerts.tplVar.total",
  status: "alerts.tplVar.status",
  advice: "alerts.tplVar.advice",
  headline: "alerts.tplVar.headline",
  time: "alerts.tplVar.time",
};

const KNOWN_VARS = new Set(VAR_GROUPS.flatMap((group) => group.vars));

/** 编辑器上方常驻的一排：最常用到的变量，不必展开整份清单。 */
const QUICK_VARS = ["title", "target", "metric", "value", "node", "time"];

const VAR_PATTERN = /\{\s*([a-z_]+)\s*\}/g;

function collectVarNames(text: string): string[] {
  return [...new Set([...text.matchAll(VAR_PATTERN)].map((match) => match[1]))];
}

/** 字段提示 = 说明 + 字数 + 未知变量告警；未知变量按后端口径原样发送，不拦截保存。 */
function templateFieldHint(
  t: TFunc,
  availableVars: string[],
  labelKey: MessageKey,
  value: string,
  max: number,
  includeUnknown = true,
): string {
  const parts = [t(labelKey), t("alerts.tplCharCount", { n: value.length, max })];
  if (includeUnknown) {
    const unknown = collectVarNames(value).filter(
      (name) => !availableVars.includes(name),
    );
    if (unknown.length) {
      parts.push(
        t("alerts.tplUnknownVars", {
          names: unknown.map((name) => `{${name}}`).join("、"),
        }),
      );
    }
  }
  return parts.join(" · ");
}

/**
 * 与后端 :func:`alerting.render_alert_template` 同一口径：
 * 认识的变量替换成值，不认识的**原样保留**；一行里引用的已知变量全为空时整行省略。
 * 预览必须和真实投递一致，否则「看着好好的，发出去少一行」就成了先入为主。
 */
function renderTemplate(
  text: string,
  values: Record<string, string>,
): string {
  if (!text) return "";
  return text
    .split("\n")
    .filter((line) => {
      const keys = [...line.matchAll(/\{\s*([a-z_]+)\s*\}/g)]
        .map((match) => match[1])
        .filter((key) => key in values);
      return !(
        keys.length > 0 && keys.every((key) => !String(values[key] ?? "").trim())
      );
    })
    .map((line) =>
      line.replace(/\{\s*([a-z_]+)\s*\}/g, (match, key: string) =>
        key in values ? String(values[key] ?? "") : match,
      ),
    )
    .join("\n");
}

/** 飞书卡片的 lark_md 只用到 **加粗**、换行、分隔线与两列字段，够还原正文形态了。 */
function renderMarkdown(text: string): ReactNode {
  const lines = text.split("\n");
  const out: ReactNode[] = [];
  /* 连续若干行「键 :: 值」在飞书里会合并成一块两列字段
     （后端 alerting.CARD_FIELD_SEP 同口径）：预览要按同样的两列画，
     否则用户在编辑器里看到「服务端 :: xxx」，发出去却是对齐的两列。 */
  let pending: Array<{ name: string; value: string }> = [];
  const flushFields = () => {
    if (!pending.length) return;
    out.push(
      <div className="alert-tpl-md-fields" key={`f-${out.length}`}>
        {pending.map((field) => (
          <div className="alert-tpl-md-field" key={field.name}>
            <span className="alert-tpl-md-field-name">{field.name}</span>
            <span className="alert-tpl-md-field-value">{field.value}</span>
          </div>
        ))}
      </div>,
    );
    pending = [];
  };
  lines.forEach((line, lineIndex) => {
    if (line.trim() === "---") {
      flushFields();
      out.push(
        <div
          key={`hr-${lineIndex}`}
          className="alert-tpl-md-hr"
          role="separator"
          aria-hidden="true"
        />,
      );
      return;
    }
    const sep = line.indexOf("::");
    if (sep > 0) {
      const name = line.slice(0, sep).trim();
      const value = line.slice(sep + 2).trim();
      if (name && value) {
        pending.push({ name, value });
        return;
      }
    }
    flushFields();
    const nodes: ReactNode[] = [];
    const pattern = /\*\*([^*]+)\*\*/g;
    let last = 0;
    let match: RegExpExecArray | null;
    while ((match = pattern.exec(line)) !== null) {
      if (match.index > last) nodes.push(line.slice(last, match.index));
      nodes.push(<strong key={`b-${lineIndex}-${match.index}`}>{match[1]}</strong>);
      last = match.index + match[0].length;
    }
    if (last < line.length) nodes.push(line.slice(last));
    out.push(
      <div
        key={`l-${lineIndex}`}
        className={"alert-tpl-md-line" + (line.trim() ? "" : " is-blank")}
      >
        {nodes.length ? nodes : "\u00a0"}
      </div>,
    );
  });
  flushFields();
  return out;
}

function insertToken(value: string, token: string, caret: number): string {
  const pos = Math.max(0, Math.min(caret, value.length));
  return value.slice(0, pos) + token + value.slice(pos);
}

const LIBRARY_LANGS = [
  { id: "zh-CN", label: "中文" },
  { id: "en", label: "English" },
] as const;

function emptyVariant(): AlertTemplateVariant {
  return {
    subject: "",
    body: {},
    feishu: {},
    recovery_subject: "",
    recovery_body: "",
    recovery_feishu: "",
  };
}

function variantHasContent(variant?: AlertTemplateVariant): boolean {
  if (!variant) return false;
  return !!(
    variant.subject?.trim() ||
    variant.recovery_subject?.trim() ||
    variant.recovery_body?.trim() ||
    variant.recovery_feishu?.trim() ||
    Object.values(variant.body || {}).some((value) => String(value || "").trim()) ||
    Object.values(variant.feishu || {}).some((value) => String(value || "").trim())
  );
}

/**
 * 命名模板库：规则通过 template_id 引用，按收件人语言取对应变体。
 *
 * 与上面的「用户默认模板」分开：默认模板是每个人自己的偏好，命名模板库是
 * 可以被多条规则复用的「组织文案」。编辑时按当前指标页签写入，避免把一个
 * 页签的文案复制到所有指标上。
 */
function TemplateLibraryCard({
  sample,
  availableVars,
}: {
  sample: Record<string, string>;
  availableVars: string[];
}) {
  const s = useAlertsPage();
  const { t, query, canManage, tplMetric, busy } = s;
  const toast = useToast();
  const entries = query.data?.template_library ?? [];
  const [editing, setEditing] = useState<AlertTemplateLibraryEntry | null>(null);
  const [lang, setLang] = useState<string>("zh-CN");
  const [draftName, setDraftName] = useState("");
  const [nameTouched, setNameTouched] = useState(false);
  const [deleteId, setDeleteId] = useState<string | null>(null);
  const [previewId, setPreviewId] = useState<string | null>(null);
  /* 列表最后的行靠近视口底部：向下展开会被页面裁掉，改向上弹 */
  const [menuUpId, setMenuUpId] = useState<string | null>(null);
  const [prefilled, setPrefilled] = useState(false);
  const [libQuery, setLibQuery] = useState("");
  const [libFilter, setLibFilter] = useState<"all" | "on" | "off">("all");
  const editorRef = useRef<HTMLDivElement>(null);

  /* 编辑器在列表下方：从长列表里点「编辑」后不滚过去，会像是没反应 */
  useEffect(() => {
    if (!editing) return;
    editorRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [editing?.id]);

  const libText = libQuery.trim().toLowerCase();
  const visibleEntries = entries.filter((entry) => {
    if (libFilter === "on" && entry.enabled === false) return false;
    if (libFilter === "off" && entry.enabled !== false) return false;
    if (!libText) return true;
    const scopes = (entry.scopes ?? [])
      .map((scope) => {
        const option = LIBRARY_SCOPES.find((item) => item.id === scope);
        return option ? t(option.labelKey) : scope;
      })
      .join(" ");
    return `${entry.name} ${scopes}`.toLowerCase().includes(libText);
  });

  const variant = editing?.variants[lang] ?? emptyVariant();
  /* 恢复页签写恢复字段；其余页签写对应分节，避免把恢复措辞混进告警正文 */
  const recoveryTab = tplMetric === TPL_RECOVERY;
  const variantSubject = recoveryTab
    ? variant.recovery_subject || ""
    : variant.subject || "";
  const variantBody = recoveryTab
    ? variant.recovery_body || ""
    : tplSections(variant.body)[tplMetric] || "";
  const variantFeishu = recoveryTab
    ? variant.recovery_feishu || ""
    : tplSections(variant.feishu)[tplMetric] || "";

  /* 必填提示等用户动过这个字段再出现：一打开编辑器就红一片，像还没开始就填错了 */
  const nameError = !draftName.trim()
    ? nameTouched
      ? t("alerts.tplNameRequired")
      : ""
    : entries.some(
          (item) =>
            item.id !== editing?.id &&
            item.name.trim().toLowerCase() === draftName.trim().toLowerCase(),
        )
      ? t("alerts.tplNameDuplicate")
      : "";

  function newEntryId() {
    return `tpl-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
  }

  function beginNew(prefill = false) {
    const source = s.template;
    const seeded = emptyVariant();
    if (prefill && source) {
      seeded.subject = source.subject ?? "";
      seeded.body = { [tplMetric]: source.body?.[tplMetric] ?? "" };
      seeded.feishu = { [tplMetric]: source.feishu?.[tplMetric] ?? "" };
      seeded.recovery_subject = source.recovery_subject ?? "";
      seeded.recovery_body = source.recovery_body ?? "";
      seeded.recovery_feishu = source.recovery_feishu ?? "";
    }
    setEditing({
      id: newEntryId(),
      name: "",
      variants: { "zh-CN": seeded, en: emptyVariant() },
      scopes: [],
      enabled: true,
    });
    setDraftName("");
    setNameTouched(false);
    setLang("zh-CN");
    setPrefilled(prefill && !!source);
    setPreviewId(null);
  }

  function beginEdit(entry: AlertTemplateLibraryEntry) {
    setEditing(JSON.parse(JSON.stringify(entry)) as AlertTemplateLibraryEntry);
    setDraftName(entry.name);
    setNameTouched(false);
    setLang("zh-CN");
    setPrefilled(false);
    setPreviewId(null);
  }

  function patchVariant(patch: Partial<AlertTemplateVariant>) {
    setEditing((prev) =>
      prev
        ? {
            ...prev,
            variants: {
              ...prev.variants,
              [lang]: {
                ...emptyVariant(),
                ...(prev.variants[lang] || {}),
                ...patch,
              },
            },
          }
        : prev,
    );
  }

  function patchSubject(value: string) {
    patchVariant(
      recoveryTab
        ? { recovery_subject: value }
        : { subject: value },
    );
  }

  function patchSection(field: "body" | "feishu", value: string) {
    if (recoveryTab) {
      patchVariant(
        field === "body"
          ? { recovery_body: value }
          : { recovery_feishu: value },
      );
      return;
    }
    patchVariant({
      [field]: { ...tplSections(variant[field]), [tplMetric]: value },
    });
  }

  function toggleScope(id: string) {
    setEditing((prev) => {
      if (!prev) return prev;
      const current = prev.scopes ?? [];
      const selected = current.includes(id);
      let next: string[];
      if (selected) {
        next = current.filter((scope) => scope !== id);
      } else if (id === "all") {
        next = ["all"];
      } else {
        next = [...current.filter((scope) => scope !== "all"), id];
      }
      return { ...prev, scopes: next };
    });
  }

  async function persist(list: AlertTemplateLibraryEntry[], message: string) {
    return s.run(
      "template-library",
      () => alertsApi.saveTemplateLibrary(list),
      message,
    );
  }

  /** 两种语言都没有任何正文 / 主题 = 空模板，后端会直接丢弃 */
  function isEntryEmpty(entry: AlertTemplateLibraryEntry | null) {
    if (!entry) return false;
    return !Object.values(entry.variants ?? {}).some(
      (variant) =>
        !!(
          variant?.subject?.trim() ||
          variant?.recovery_subject?.trim() ||
          variant?.recovery_body?.trim() ||
          variant?.recovery_feishu?.trim() ||
          Object.values(tplSections(variant?.body)).some((text) => text.trim()) ||
          Object.values(tplSections(variant?.feishu)).some((text) => text.trim())
        ),
    );
  }

  async function save() {
    if (!editing) return;
    if (!draftName.trim()) {
      setNameTouched(true);
      return;
    }
    if (nameError) return;
    /* 后端会把空模板当脏数据丢掉：先在这里拦下，否则保存后编辑器关闭、
       刚填的内容一起消失，看起来像「保存成功但列表里没有」。 */
    if (isEntryEmpty(editing)) {
      toast.warning(t("alerts.tplContentRequired"));
      return;
    }
    const entry: AlertTemplateLibraryEntry = {
      ...editing,
      name: draftName.trim(),
      enabled: editing.enabled !== false,
      updated_at: Math.floor(Date.now() / 1000),
    };
    const list = entries.some((item) => item.id === entry.id)
      ? entries.map((item) => (item.id === entry.id ? entry : item))
      : [...entries, entry];
    if (!(await persist(list, t("alerts.sharedTemplateSaved")))) return;
    setEditing(null);
    setPrefilled(false);
  }

  async function remove(id: string) {
    const list = entries.filter((item) => item.id !== id);
    if (!(await persist(list, t("alerts.sharedTemplateDeleted")))) return;
    setDeleteId(null);
    if (previewId === id) setPreviewId(null);
  }

  /**
   * 复制：先落成编辑器里的一份草稿，改名后保存。
   *
   * 不再「复制即入库」—— 那样用户还得再点一次编辑才能改名，而入库那一瞬间
   * 列表里就多了一条同名模板，选模板时很容易挑错。
   */
  function duplicate(entry: AlertTemplateLibraryEntry) {
    const copy: AlertTemplateLibraryEntry = {
      ...(JSON.parse(JSON.stringify(entry)) as AlertTemplateLibraryEntry),
      id: newEntryId(),
      name: uniqueDraftName(entry.name),
      enabled: true,
      updated_at: Math.floor(Date.now() / 1000),
    };
    setEditing(copy);
    setDraftName(copy.name);
    setNameTouched(false);
    setLang("zh-CN");
    setPrefilled(false);
    setPreviewId(null);
    toast.success(t("alerts.tplCopyDraft"));
  }

  /** 副本名要唯一：否则保存时会被同名校验挡住，用户还得自己想一个名字。 */
  function uniqueDraftName(name: string): string {
    const stem = `${name} · ${t("alerts.sharedTemplateCopySuffix")}`.slice(0, 56);
    let candidate = stem;
    let n = 2;
    while (
      entries.some(
        (item) => item.name.trim().toLowerCase() === candidate.trim().toLowerCase(),
      )
    ) {
      candidate = `${stem} ${n}`.slice(0, 60);
      n += 1;
    }
    return candidate;
  }

  async function toggleEnabled(entry: AlertTemplateLibraryEntry) {
    const enabled = entry.enabled === false;
    const list = entries.map((item) =>
      item.id === entry.id
        ? { ...item, enabled, updated_at: Math.floor(Date.now() / 1000) }
        : item,
    );
    await persist(list, t("alerts.sharedTemplateSaved"));
  }

  function previewVariant(entry: AlertTemplateLibraryEntry) {
    return (
      entry.variants[lang] ??
      entry.variants["zh-CN"] ??
      entry.variants["en"] ??
      emptyVariant()
    );
  }

  return (
    <Card className="page-block alert-card alert-tpl-lib-card">
      <CardHeader
        title={t("alerts.sharedTemplatesTitle")}
        subtitle={t("alerts.sharedTemplatesSubtitle")}
        icon={<IconCopy size={16} />}
        actions={
          canManage ? (
            <div className="alert-tpl-lib-header-actions">
              <Button
                variant="secondary"
                size="sm"
                disabled={busy === "template-library"}
                onClick={() => beginNew(true)}
              >
                {t("alerts.sharedTemplateNewFromCurrent")}
              </Button>
              <Button
                variant="primary"
                size="sm"
                icon={<IconCopy size={14} />}
                disabled={busy === "template-library"}
                onClick={() => beginNew()}
              >
                {t("alerts.sharedTemplateNew")}
              </Button>
            </div>
          ) : null
        }
      />

      <div className="alert-tpl-lib-body">
        {entries.length ? (
          <div className="alert-tpl-lib-toolbar">
            <div className="alert-tpl-search alert-tpl-lib-search">
              <Input
                value={libQuery}
                onChange={(event) => setLibQuery(event.target.value)}
                placeholder={t("alerts.tplLibSearchPlaceholder")}
                prefix={<IconSearch size={14} />}
                suffix={
                  libQuery ? (
                    <button
                      type="button"
                      className="alert-tpl-search-clear"
                      aria-label={t("alerts.tplSearchClear")}
                      onClick={() => setLibQuery("")}
                    >
                      <IconClose size={13} />
                    </button>
                  ) : null
                }
                aria-label={t("alerts.tplLibSearchPlaceholder")}
              />
            </div>
            <div
              className="alert-tpl-filters"
              role="group"
              aria-label={t("alerts.tplFilterLabel")}
            >
              {(
                [
                  ["all", "alerts.tplFilterAll"],
                  ["on", "alerts.sharedTemplateEnabled"],
                  ["off", "alerts.sharedTemplateDisabled"],
                ] as const
              ).map(([id, labelKey]) => (
                <button
                  key={id}
                  type="button"
                  className={
                    "alert-tpl-filter" + (libFilter === id ? " is-active" : "")
                  }
                  aria-pressed={libFilter === id}
                  onClick={() => setLibFilter(id)}
                >
                  <span>{t(labelKey)}</span>
                </button>
              ))}
            </div>
            <span className="alert-tpl-lib-count">
              {t("alerts.tplLibCount", { n: visibleEntries.length })}
            </span>
          </div>
        ) : null}
        {visibleEntries.length ? (
          <ul className="alert-tpl-lib-list">
            {visibleEntries.map((entry) => (
              <li
                className={
                  "alert-tpl-lib-item" +
                  (entry.enabled === false ? " is-disabled" : "")
                }
                key={entry.id}
              >
                <div className="alert-tpl-lib-ident">
                  <div className="alert-tpl-lib-name">
                    <span
                      className={
                        "alert-tpl-lib-status" +
                        (entry.enabled === false ? "" : " is-on")
                      }
                      aria-hidden="true"
                    />
                    <strong>{entry.name}</strong>
                    <Badge
                      variant={entry.enabled === false ? "neutral" : "accent"}
                      size="sm"
                    >
                      {t(
                        entry.enabled === false
                          ? "alerts.sharedTemplateDisabled"
                          : "alerts.sharedTemplateEnabled",
                      )}
                    </Badge>
                  </div>
                  <span>
                    {LIBRARY_LANGS.filter((item) =>
                      variantHasContent(entry.variants[item.id]),
                    )
                      .map((item) => item.label)
                      .join(" / ") || t("alerts.sharedTemplateEmpty")}
                  </span>
                  {entry.scopes?.length ? (
                    <div className="alert-tpl-lib-scopes">
                      {entry.scopes.map((scope) => {
                        const option = LIBRARY_SCOPES.find(
                          (item) => item.id === scope,
                        );
                        return option ? (
                          <Badge key={scope} variant="neutral" size="sm">
                            {t(option.labelKey)}
                          </Badge>
                        ) : null;
                      })}
                    </div>
                  ) : null}
                </div>
                <div className="alert-tpl-lib-actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={<IconEye size={13} />}
                    aria-pressed={previewId === entry.id}
                    onClick={() =>
                      setPreviewId(previewId === entry.id ? null : entry.id)
                    }
                  >
                    {t("alerts.sharedTemplatePreview")}
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    icon={<IconEdit size={13} />}
                    disabled={!canManage}
                    onClick={() => beginEdit(entry)}
                  >
                    {t("common.edit")}
                  </Button>
                  {/* 破坏性操作收进菜单：和「编辑」「预览」并排，误点一次就删掉了 */}
                  <details
                    className="alert-tpl-lib-more"
                    name="alert-tpl-more"
                    onToggle={(event) => {
                      if (!event.currentTarget.open) return;
                      const rect = event.currentTarget.getBoundingClientRect();
                      setMenuUpId(
                        window.innerHeight - rect.bottom < 150 ? entry.id : null,
                      );
                    }}
                  >
                    <summary
                      className="alert-tpl-lib-more-toggle"
                      title={t("alerts.tplMoreActions")}
                      aria-label={t("alerts.tplMoreActions")}
                    >
                      <IconMore size={16} />
                    </summary>
                    <div
                      className={
                        "alert-tpl-lib-more-menu" +
                        (menuUpId === entry.id ? " is-up" : "")
                      }
                    >
                      <button
                        type="button"
                        disabled={!canManage}
                        onClick={(event) => {
                          event.currentTarget
                            .closest("details")
                            ?.removeAttribute("open");
                          duplicate(entry);
                        }}
                      >
                        <IconCopy size={13} />
                        {t("alerts.sharedTemplateDuplicate")}
                      </button>
                      <button
                        type="button"
                        disabled={!canManage || busy === "template-library"}
                        onClick={(event) => {
                          event.currentTarget
                            .closest("details")
                            ?.removeAttribute("open");
                          void toggleEnabled(entry);
                        }}
                      >
                        <IconPower size={13} />
                        {t(
                          entry.enabled === false
                            ? "alerts.sharedTemplateEnable"
                            : "alerts.sharedTemplateDisable",
                        )}
                      </button>
                      <button
                        type="button"
                        className="is-danger"
                        disabled={!canManage}
                        onClick={(event) => {
                          event.currentTarget
                            .closest("details")
                            ?.removeAttribute("open");
                          setDeleteId(entry.id);
                        }}
                      >
                        <IconTrash size={13} />
                        {t("common.delete")}
                      </button>
                    </div>
                  </details>
                </div>
                {previewId === entry.id ? (
                  <div className="alert-tpl-lib-preview">
                    <div className="alert-tpl-lib-preview-head">
                      <span>
                        {t("alerts.tplPreviewSample")} ·{" "}
                        {t(TPL_TAB_KEYS[tplMetric])}
                      </span>
                      <span>{LIBRARY_LANGS.find((item) => item.id === lang)?.label}</span>
                    </div>
                    <div className="alert-tpl-lib-preview-grid">
                      <div className="alert-tpl-lib-preview-cell">
                        <span className="alert-tpl-lib-preview-label">
                          <IconMail size={13} />
                          {t("alerts.tplPreviewMail")}
                        </span>
                        {previewVariant(entry).subject.trim() ||
                        previewVariant(entry).body[tplMetric]?.trim() ? (
                          <>
                            <strong>
                              {renderTemplate(
                                previewVariant(entry).subject || sample.title,
                                sample,
                              )}
                            </strong>
                            <div className="alert-tpl-lib-preview-body">
                              {renderTemplate(
                                previewVariant(entry).body[tplMetric] ?? "",
                                sample,
                              )
                                .split("\n")
                                .map((line, index) => (
                                  <p key={index}>{line || "\u00a0"}</p>
                                ))}
                            </div>
                          </>
                        ) : (
                          <p className="alert-tpl-lib-preview-empty">
                            {t("alerts.tplPreviewEmpty")}
                          </p>
                        )}
                      </div>
                      <div className="alert-tpl-lib-preview-cell">
                        <span className="alert-tpl-lib-preview-label">
                          <IconChat size={13} />
                          {t("alerts.tplPreviewFeishu")}
                        </span>
                        {previewVariant(entry).feishu[tplMetric]?.trim() ? (
                          <div className="alert-tpl-lib-preview-body">
                            {renderMarkdown(
                              renderTemplate(
                                previewVariant(entry).feishu[tplMetric] ?? "",
                                sample,
                              ),
                            )}
                          </div>
                        ) : (
                          <p className="alert-tpl-lib-preview-empty">
                            {t("alerts.tplPreviewEmpty")}
                          </p>
                        )}
                      </div>
                    </div>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>
        ) : entries.length ? (
          <div className="alert-tpl-empty">
            <span className="alert-tpl-empty-icon">
              <IconSearch size={18} />
            </span>
            <strong>{t("alerts.tplNoMatchTitle")}</strong>
            <span>{t("alerts.tplNoMatchHint")}</span>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setLibQuery("");
                setLibFilter("all");
              }}
            >
              {t("alerts.tplClearFilters")}
            </Button>
          </div>
        ) : editing ? null : (
          <div className="alert-tpl-lib-empty">
            <span className="alert-tpl-lib-empty-icon">
              <IconCopy size={18} />
            </span>
            <div className="alert-tpl-lib-empty-copy">
              <strong>{t("alerts.sharedTemplatesEmptyTitle")}</strong>
              <p>{t("alerts.sharedTemplatesEmpty")}</p>
            </div>
            {canManage ? (
              <div className="alert-tpl-lib-empty-actions">
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => beginNew(true)}
                >
                  {t("alerts.sharedTemplateNewFromCurrent")}
                </Button>
              </div>
            ) : null}
          </div>
        )}

        {editing ? (
          <div className="alert-tpl-lib-editor" ref={editorRef}>
            <div className="alert-tpl-lib-editor-titlebar">
              <strong>
                <IconEdit size={14} />
                {t(
                  entries.some((item) => item.id === editing.id)
                    ? "alerts.tplEditTitle"
                    : "alerts.tplNewTitle",
                )}
              </strong>
              <button
                type="button"
                className="alert-tpl-lib-editor-close"
                aria-label={t("common.cancel")}
                title={t("common.cancel")}
                onClick={() => {
                  setEditing(null);
                  setPrefilled(false);
                }}
              >
                <IconClose size={15} />
              </button>
            </div>
            <div className="alert-tpl-lib-editor-head">
              <Input
                label={t("alerts.sharedTemplateName")}
                required
                value={draftName}
                maxLength={60}
                error={nameError}
                hint={
                  prefilled ? t("alerts.sharedTemplatePrefilledHint") : undefined
                }
                onChange={(event) => setDraftName(event.target.value)}
                onBlur={() => setNameTouched(true)}
              />
              <div className="alert-tpl-lib-editor-tools">
                <div className="alert-tpl-lib-langs">
                  {LIBRARY_LANGS.map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      className={lang === item.id ? "is-active" : ""}
                      onClick={() => setLang(item.id)}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
                <div className="alert-tpl-lib-enabled">
                  <Switch
                    checked={editing.enabled !== false}
                    ariaLabel={t("alerts.templateEnable")}
                    disabled={!canManage}
                    onChange={(value) =>
                      setEditing((prev) =>
                        prev ? { ...prev, enabled: value } : prev,
                      )
                    }
                  />
                  <span>
                    {t(
                      editing.enabled === false
                        ? "alerts.sharedTemplateDisabled"
                        : "alerts.sharedTemplateEnabled",
                    )}
                  </span>
                </div>
              </div>
            </div>
            <div className="alert-tpl-lib-scope-picker">
              <span className="alert-tpl-lib-scope-label">
                {t("alerts.tplScopeLabel")}
              </span>
              <div className="alert-tpl-lib-scope-options">
                {LIBRARY_SCOPES.map((option) => {
                  const active = (editing.scopes ?? []).includes(option.id);
                  return (
                    <button
                      key={option.id}
                      type="button"
                      className={
                        "alert-tpl-lib-scope" + (active ? " is-active" : "")
                      }
                      aria-pressed={active}
                      onClick={() => toggleScope(option.id)}
                    >
                      {t(option.labelKey)}
                    </button>
                  );
                })}
              </div>
              <span className="alert-tpl-lib-scope-hint">
                {t("alerts.tplScopeHint")}
              </span>
            </div>
            <Input
              label={
                recoveryTab
                  ? t("alerts.templateRecoverySubject")
                  : t("alerts.templateSubject")
              }
              value={variantSubject}
              maxLength={200}
              hint={templateFieldHint(t, availableVars,
                recoveryTab
                  ? "alerts.templateRecoverySubjectHint"
                  : "alerts.templateSubjectHint",
                variantSubject,
                200,
              )}
              onChange={(event) => patchSubject(event.target.value)}
            />
            <Textarea
              label={`${t(
                recoveryTab ? "alerts.templateRecoveryBody" : "alerts.templateBody",
              )} · ${t(TPL_TAB_KEYS[tplMetric])}`}
              value={variantBody}
              rows={4}
              maxLength={4000}
              mono
              hint={templateFieldHint(t, availableVars,"alerts.templateBodyHint", variantBody, 4000)}
              onChange={(event) => patchSection("body", event.target.value)}
            />
            <Textarea
              label={`${t(
                recoveryTab ? "alerts.templateRecoveryFeishu" : "alerts.templateFeishu",
              )} · ${t(TPL_TAB_KEYS[tplMetric])}`}
              value={variantFeishu}
              rows={3}
              maxLength={4000}
              mono
              hint={templateFieldHint(t, availableVars,
                "alerts.templateFeishuHint",
                variantFeishu,
                4000,
              )}
              onChange={(event) => patchSection("feishu", event.target.value)}
            />
            <div className="alert-tpl-lib-editor-actions">
              <Button
                variant="secondary"
                onClick={() => {
                  setEditing(null);
                  setPrefilled(false);
                  setNameTouched(false);
                }}
              >
                {t("common.cancel")}
              </Button>
              <Button
                variant="primary"
                icon={<IconSave size={14} />}
                disabled={!canManage || !!nameError || busy === "template-library"}
                onClick={() => void save()}
              >
                {t("alerts.sharedTemplateSave")}
              </Button>
            </div>
          </div>
        ) : null}
      </div>

      <ConfirmDialog
        open={deleteId !== null}
        danger
        title={t("alerts.sharedTemplateDeleteTitle")}
        confirmText={t("common.delete")}
        message={t("alerts.tplDeleteNamed", {
          name: entries.find((item) => item.id === deleteId)?.name ?? "",
        })}
        onCancel={() => setDeleteId(null)}
        onConfirm={() => {
          if (deleteId) void remove(deleteId);
        }}
      />
    </Card>
  );
}

export function AlertTemplatesTab() {
  const s = useAlertsPage();
  const {
    t,
    query,
    canManage,
    busy,
    template,
    setTemplate,
    tplMetric,
    setTplMetric,
    saveTemplate,
    testTemplate,
    accountEmail,
    refreshAll,
  } = s;
  /* 界面语言单独取：命名模板卡片里另有一个「变体语言」，两回事 */
  const { lang: uiLang } = useI18n();
  const toast = useToast();

  /* 当前编辑的渠道；两个渠道共用同一个指标分类 */
  const [channel, setChannel] = useState<Channel>("mail");
  /* 渠道 → AlertTemplate 上的字段名（邮件是 body，飞书是 feishu） */
  const channelField: "body" | "feishu" =
    channel === "mail" ? "body" : "feishu";
  /* 输入框的身份：换分类 / 渠道就是另一个框，清空标记按它区分 */
  const channelFieldKey = `${channel}:${tplMetric}`;
  /* 变量插到哪里：最后获得焦点的那个字段 */
  const [insertTarget, setInsertTarget] = useState<InsertTarget>("channel");
  const [search, setSearch] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>("all");
  const [discardOpen, setDiscardOpen] = useState(false);
  /* 预览宽度：邮件在手机里常被压成一列，桌面 / 手机两种宽度都要能看 */
  const [previewDevice, setPreviewDevice] = useState<"desktop" | "mobile">(
    "desktop",
  );
  const [varsQuery, setVarsQuery] = useState("");
  /* 用户把内置文案整段删空后记一笔：不加这个标记，下一次渲染会把内置文案又
     顶回输入框，光标跟着跳，等于删不掉。换分类 / 渠道后自然失效。 */
  const [blankFieldKey, setBlankFieldKey] = useState<string | null>(null);
  const subjectRef = useRef<HTMLInputElement>(null);
  const bodyRef = useRef<HTMLTextAreaElement>(null);
  const caretRef = useRef(0);
  const pendingCaretRef = useRef<number | null>(null);

  /* 服务端那份模板：用于判断「未保存」，以及分类列表里的自定义标记。
     旧格式（整段字符串）同样先归一成分页签结构，比较的才是同一种东西。 */
  const serverTemplate = useMemo(() => {
    const tpl = query.data?.template;
    if (!tpl) return null;
    return {
      enabled: tpl.enabled,
      subject: tpl.subject,
      body: tplSections(tpl.body),
      feishu: tplSections(tpl.feishu),
      recovery_subject: tpl.recovery_subject ?? "",
      recovery_body: tpl.recovery_body ?? "",
      recovery_feishu: tpl.recovery_feishu ?? "",
    };
  }, [query.data?.template]);

  const dirty = useMemo(() => {
    if (!template || !serverTemplate) return false;
    return (
      JSON.stringify({
        enabled: template.enabled,
        subject: template.subject,
        body: template.body,
        feishu: template.feishu,
        recovery_subject: template.recovery_subject ?? "",
        recovery_body: template.recovery_body ?? "",
        recovery_feishu: template.recovery_feishu ?? "",
      }) !== JSON.stringify(serverTemplate)
    );
  }, [template, serverTemplate]);

  /* 预览用的样例数据与后端「发送测试」保持同一形状：状态型没有百分比，
     内存 / 磁盘多一行用量 —— 哪些行会被省略，直接看预览就知道。 */
  const sample = useMemo<Record<string, string>>(() => {
    const sampleMetric = TAB_SAMPLE_METRIC[tplMetric];
    const stateMetric = sampleMetric === "offline" || sampleMetric === "backup";
    const recovery = tplMetric === TPL_RECOVERY;
    const sourceTab = tplMetric.startsWith("source_");
    const sourceQuota = tplMetric === "source_quota";
    const sourceTitleKey: MessageKey | null =
      tplMetric === "source_security"
        ? "alerts.tplSampleTitleSourceSecurity"
        : tplMetric === "source_platform"
          ? "alerts.tplSampleTitleSourcePlatform"
          : sourceQuota
            ? "alerts.tplSampleTitleSourceQuota"
            : null;
    const metricLabelKey = METRIC_LABEL_KEYS[tplMetric];
    const base: Record<string, string> = {
      level: recovery ? "recovery" : "alarm",
      title: recovery
        ? t("alerts.tplSampleTitleRecovery", { target: "web-1" })
        : sourceTitleKey
          ? t(sourceTitleKey)
          : t("alerts.tplSampleTitle", { target: "web-1" }),
      severity: t("alerts.ruleLevel.critical"),
      text: t(SAMPLE_TEXT_KEYS[tplMetric]),
      rule: t(SAMPLE_RULE_KEYS[tplMetric]),
      kind: sourceTab
        ? t(sourceQuota ? "alerts.tplSampleUser" : "alerts.tplSampleHost")
        : t("alerts.tplSampleVm"),
      target: sourceTab ? (sourceQuota ? "alice" : "pve-1") : "web-1",
      target_type: "vm",
      metric: metricLabelKey ? t(metricLabelKey) : "",
      value: "",
      threshold: "",
      unit: "",
      used: "",
      total: "",
      node: "pve-1",
      ip: "10.0.0.50",
      vmid: "100",
      status: sourceTab
        ? t("alerts.tplSampleRunning")
        : stateMetric
          ? t("alerts.tplSampleStopped")
          : t("alerts.tplSampleRunning"),
      time: "2026-06-18 10:24:31",
    };
    if (sampleMetric === "mem") {
      Object.assign(base, {
        value: "88.0",
        threshold: "85",
        unit: "%",
        used: "12.3 GB",
        total: "16.0 GB",
      });
    } else if (sampleMetric === "cpu") {
      Object.assign(base, { value: "92.0", threshold: "70", unit: "%" });
    } else if (sampleMetric === "disk") {
      Object.assign(base, {
        value: "45.0",
        threshold: "80",
        unit: "%",
        used: "90.0 GB",
        total: "200.0 GB",
      });
    } else if (tplMetric === "source_frp") {
      /* frps 的正文模板要写「{headline}」和「{value}{unit}（阈值 {threshold}{unit}）」：
         样例不给值，那些行就被 renderTemplate 整行省略，页面上看不出模板
         原本长什么样 —— 用一条真实的流量突增做样例。 */
      Object.assign(base, {
        headline: t("alerts.tplSampleHeadline.sourceFrp"),
        value: "17.3 MB",
        threshold: "4.2 MB",
        unit: "/s",
        advice: t("alerts.tplSampleAdvice.sourceFrp"),
      });
    }
    return base;
  }, [tplMetric, t]);

  const availableVars = query.data?.template_placeholders ?? [];

  const varGroups = useMemo(() => {
    const groups = VAR_GROUPS.map((group) => ({
      label: group.label,
      vars: group.vars.filter((name) => availableVars.includes(name)),
    })).filter((group) => group.vars.length > 0);
    const extras = availableVars.filter((name) => !KNOWN_VARS.has(name));
    if (extras.length) {
      groups.push({ label: "alerts.tplVarGroup.other", vars: extras });
    }
    return groups;
  }, [availableVars]);

  /* 变量有近 20 个：搜索框按「变量名 / 中文说明」一起匹配，随手敲两个字就能缩小范围 */
  const varFilter = varsQuery.trim().toLowerCase();
  const visibleVarGroups = varGroups
    .map((group) => ({
      label: group.label,
      vars: group.vars.filter((name) => {
        if (!varFilter) return true;
        const labelKey = VAR_LABEL_KEYS[name];
        const label = labelKey ? t(labelKey) : name;
        const value = String(sample[name] ?? "").toLowerCase();
        return (
          name.includes(varFilter) ||
          label.toLowerCase().includes(varFilter) ||
          value.includes(varFilter)
        );
      }),
    }))
    .filter((group) => group.vars.length > 0);

  const recovery = tplMetric === TPL_RECOVERY;
  const subjectValue = recovery
    ? template?.recovery_subject ?? ""
    : template?.subject ?? "";
  const channelValue = recovery
    ? channel === "mail"
      ? template?.recovery_body ?? ""
      : template?.recovery_feishu ?? ""
    : template?.[channelField]?.[tplMetric] ?? "";
  const channelKey = recovery
    ? channel === "mail"
      ? "alerts.templateRecoveryBody"
      : "alerts.templateRecoveryFeishu"
    : channel === "mail"
      ? "alerts.templateBody"
      : "alerts.templateFeishu";
  const guideKey =
    channel === "mail"
      ? TPL_MAIL_GUIDE_KEYS[tplMetric]
      : TPL_FEISHU_GUIDE_KEYS[tplMetric];

  /* 光标位置在失焦后仍要保留：点变量按钮时输入框会先失焦 */
  useEffect(() => {
    const caret = pendingCaretRef.current;
    if (caret === null) return;
    const el = insertTarget === "subject" ? subjectRef.current : bodyRef.current;
    if (el) {
      el.focus();
      el.setSelectionRange(caret, caret);
    }
    caretRef.current = caret;
    pendingCaretRef.current = null;
  }, [template, insertTarget, channel]);

  /* 换分类 / 渠道就是另一段文案：上个框的「整段删空」不该跟着带过去 */
  useEffect(() => {
    setBlankFieldKey(null);
  }, [channelFieldKey]);

  /* 筛选与回退要在提前返回之前算：Hook 数量必须每次渲染一致，
     否则模板从 loading 变成已加载时会触发 React #310。 */
  const queryText = search.trim().toLowerCase();
  const tabSections = (tab: TplTab) =>
    tab === TPL_RECOVERY
      ? {
          body: template?.recovery_body ?? "",
          feishu: template?.recovery_feishu ?? "",
        }
      : {
          body: template?.body?.[tab] ?? "",
          feishu: template?.feishu?.[tab] ?? "",
        };
  /* 只看当前分类自己的字段：主题是全局的，不能拿它给每个分类都标「已自定义」 */
  const tabChannels = (tab: TplTab): Channel[] => {
    const sections = tabSections(tab);
    const list: Channel[] = [];
    if (sections.body.trim()) list.push("mail");
    if (sections.feishu.trim()) list.push("feishu");
    return list;
  };
  const tabIsCustom = (tab: TplTab) =>
    tab === TPL_RECOVERY
      ? !!(
          template?.recovery_subject?.trim() ||
          template?.recovery_body?.trim() ||
          template?.recovery_feishu?.trim()
        )
      : tabChannels(tab).length > 0;

  const filteredGroups = template
    ? TPL_TAB_GROUPS.map((group) => ({
        ...group,
        tabs: group.tabs.filter((tab) => {
          if (categoryFilter === "custom" && !tabIsCustom(tab)) return false;
          if (categoryFilter === "builtin" && tabIsCustom(tab)) return false;
          if (!queryText) return true;
          const sections = tabSections(tab);
          const channels = tabChannels(tab);
          const haystack = [
            t(TPL_TAB_KEYS[tab]),
            METRIC_LABEL_KEYS[tab] ? t(METRIC_LABEL_KEYS[tab] as MessageKey) : "",
            tab,
            sections.body,
            sections.feishu,
            ...channels.map((item) =>
              t(
                item === "mail" ? "alerts.channelEmail" : "alerts.channelFeishu",
              ),
            ),
            tabIsCustom(tab) ? t("alerts.tplCustomState") : "",
          ]
            .join(" ")
            .toLowerCase();
          return haystack.includes(queryText);
        }),
      })).filter((group) => group.tabs.length > 0)
    : [];
  const filteredCount = filteredGroups.reduce(
    (total, group) => total + group.tabs.length,
    0,
  );

  /* 筛选把当前分类排除掉时，自动落到第一个结果：否则右侧编辑的是
     导航里已经看不见的分类，用户会以为筛选没生效。 */
  useEffect(() => {
    if (!filteredCount) return;
    if (filteredGroups.some((group) => group.tabs.includes(tplMetric))) return;
    const first = filteredGroups[0]?.tabs[0];
    if (first) setTplMetric(first);
  }, [filteredCount, filteredGroups, tplMetric, setTplMetric]);

  if (!template) {
    if (query.isError) {
      return (
        <Card
          className="page-block alert-card alert-tpl-card"
          id="alert-templates"
        >
          <CardHeader
            title={t("alerts.templateTitle")}
            subtitle={t("alerts.templateSubtitle")}
            icon={<IconChat size={16} />}
          />
          <div className="alert-tpl-state is-error" role="alert">
            <span className="alert-tpl-state-icon">
              <IconAlert size={20} />
            </span>
            <div className="alert-tpl-state-copy">
              <strong>{t("alerts.tplLoadFailedTitle")}</strong>
              <p>{t("alerts.tplLoadFailedBody")}</p>
            </div>
            <Button
              variant="secondary"
              size="sm"
              icon={<IconRefresh size={14} />}
              onClick={refreshAll}
            >
              {t("common.retry")}
            </Button>
          </div>
        </Card>
      );
    }
    return (
      <Card className="page-block alert-card alert-tpl-card" id="alert-templates">
        <CardHeader
          title={t("alerts.templateTitle")}
          subtitle={t("alerts.templateSubtitle")}
          icon={<IconChat size={16} />}
        />
        <div
          className="alert-tpl-skeleton"
          aria-busy="true"
          aria-label={t("common.loading")}
        >
          <div className="alert-tpl-skeleton-rail">
            <span className="skeleton skeleton-text is-short" />
            <span className="skeleton alert-tpl-skeleton-search" />
            {Array.from({ length: 7 }, (_, index) => (
              <span
                className="skeleton alert-tpl-skeleton-row"
                key={index}
              />
            ))}
          </div>
          <div className="alert-tpl-skeleton-main">
            <span className="skeleton alert-tpl-skeleton-bar" />
            <span className="skeleton alert-tpl-skeleton-field" />
            <div className="alert-tpl-skeleton-split">
              <span className="skeleton alert-tpl-skeleton-pane" />
              <span className="skeleton alert-tpl-skeleton-pane" />
            </div>
          </div>
        </div>
      </Card>
    );
  }

  const allTabs = TPL_TAB_GROUPS.flatMap((group) => group.tabs);
  const tabCount = allTabs.length;
  const customCount = allTabs.filter(tabIsCustom).length;
  const activeGroup = TPL_TAB_GROUPS.find((group) =>
    group.tabs.includes(tplMetric),
  );

  function clearCategoryFilters() {
    setSearch("");
    setCategoryFilter("all");
  }

  /**
   * 切换渠道：主题只在邮件页出现，所以顺手把插入目标复位到正文 ——
   * 否则在飞书页点变量，会往已经隐藏的主题输入框里插。
   * 宽屏才抢焦点；窄屏会自动弹出软键盘，挡住刚切过去的预览。
   */
  function switchChannel(next: Channel) {
    setChannel(next);
    setInsertTarget("channel");
    if (window.matchMedia("(min-width: 901px)").matches) {
      window.requestAnimationFrame(() => bodyRef.current?.focus());
    }
  }

  /** 放弃未保存的修改：回到服务端那份，给「改乱了」留一条退路。 */
  function discardChanges() {
    const tpl = query.data?.template;
    setTemplate(
      tpl
        ? { ...tpl, body: tplSections(tpl.body), feishu: tplSections(tpl.feishu) }
        : { enabled: false, subject: "", body: {}, feishu: {} },
    );
    setBlankFieldKey(null);
    setDiscardOpen(false);
    toast.success(t("alerts.tplDiscardDone"));
  }

  /** 重置当前分类 / 渠道：清掉自定义内容，回到内置文案（保存后才落库）。 */
  function resetCurrentField() {
    clearChannel();
    toast.success(
      t(
        tplMetric === TPL_RECOVERY
          ? "alerts.tplResetInheritDone"
          : "alerts.tplResetDone",
      ),
    );
  }

  const subjectCustom = !!subjectValue.trim();
  const channelCustom = !!channelValue.trim();
  /* 恢复通知留空 = 沿用告警模板：预览必须按真实投递走这条继承，
     否则界面上看到内置文案，实际发出去却是告警页签的内容。 */
  const alertSectionValue = (field: "body" | "feishu") => {
    const sections = template?.[field] ?? {};
    return ["cpu", "domain_performance", "*"]
      .map((name) => sections[name] ?? "")
      .find((text) => text.trim()) ?? "";
  };
  const previewSubjectValue =
    recovery && !subjectCustom ? template?.subject ?? "" : subjectValue;
  const previewChannelValue =
    recovery && !channelCustom
      ? alertSectionValue(channelField)
      : channelValue;
  const previewChannelCustom = !!previewChannelValue.trim();
  /* 内置文案来自后端（与真实投递同一份），切界面语言时本地取另一份 */
  const builtinSections =
    query.data?.template_builtin?.[uiLang === "en" ? "en" : "zh"] ?? {};
  const builtinCopy = builtinSections[tplMetric];
  /* 内置文案直接铺进输入框：用户看到的就是默认会发出去的那段，可以就地改。
     恢复通知不铺 —— 它留空是「沿用告警模板」的一层继承，铺上就会把继承关系
     变成一段固定文案。 */
  const builtinFieldValue = recovery
    ? ""
    : builtinCopy?.[channelField] ?? "";
  const channelDisplayValue =
    blankFieldKey === channelFieldKey
      ? ""
      : channelValue || builtinFieldValue;
  const renderedSubject = previewSubjectValue.trim()
    ? renderTemplate(previewSubjectValue, sample) || sample.title
    : builtinCopy?.subject
      ? renderTemplate(builtinCopy.subject, sample) || sample.title
      : sample.title;
  /* 邮件：渲染结果为空时回落到内置正文；飞书：内置文案缺失时仍显示字段卡片，
     与「卡片没有正文」的真实投递保持一致。 */
  const renderedMailBody =
    channel === "mail" && previewChannelCustom
      ? renderTemplate(previewChannelValue, sample) || sample.text
      : channel === "mail"
        ? (builtinCopy?.body
            ? renderTemplate(builtinCopy.body, sample)
            : "") || sample.text
        : "";
  const renderedFeishuBody =
    channel === "feishu" && previewChannelCustom
      ? renderTemplate(previewChannelValue, sample)
      : channel === "feishu" && builtinCopy?.feishu
        ? renderTemplate(builtinCopy.feishu, sample)
        : "";

  /* 主题只在邮件页可编辑：飞书页即使上次停在主题，变量也只能进正文 */
  const subjectTarget = channel === "mail" && insertTarget === "subject";

  const targetFieldLabel = subjectTarget
      ? recovery
        ? t("alerts.templateRecoverySubject")
        : t("alerts.templateSubject")
      : channel === "mail"
        ? recovery
          ? t("alerts.templateRecoveryBody")
          : t("alerts.templateBody")
        : recovery
          ? t("alerts.templateRecoveryFeishu")
          : t("alerts.templateFeishu");

  const categoryLabel = t(TPL_TAB_KEYS[tplMetric]);
  const channelLabel =
    channel === "mail" ? t("alerts.channelEmail") : t("alerts.channelFeishu");

  /* 校验只看当前页签真正会发送的字段：飞书页不把邮件主题里的问题算进来 */
  const checkedTexts = channel === "mail" ? [subjectValue, channelValue] : [channelValue];
  const checkedVars = [...new Set(checkedTexts.flatMap(collectVarNames))];
  const unknownVars = checkedVars.filter((name) => !availableVars.includes(name));
  const usedVarCount = checkedVars.filter((name) => availableVars.includes(name)).length;
  const subjectHasUnknown = collectVarNames(subjectValue).some(
    (name) => !availableVars.includes(name),
  );
  const channelHasUnknown = collectVarNames(channelValue).some(
    (name) => !availableVars.includes(name),
  );
  const quickVars = QUICK_VARS.filter((name) => availableVars.includes(name));

  function scrollToVars() {
    document
      .getElementById("alert-tpl-vars-panel")
      ?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function rememberCaret(
    event: { currentTarget: HTMLInputElement | HTMLTextAreaElement },
  ) {
    caretRef.current = event.currentTarget.selectionStart ?? 0;
  }

  function insertVariable(name: string) {
    const token = `{${name}}`;
    const caret = caretRef.current;
    if (subjectTarget) {
      setTemplate((prev) => {
        if (!prev) return prev;
        if (recovery) {
          return {
            ...prev,
            recovery_subject: insertToken(
              prev.recovery_subject ?? "",
              token,
              caret,
            ),
          };
        }
        return {
          ...prev,
          subject: insertToken(prev.subject, token, caret),
        };
      });
    } else {
      setBlankFieldKey(null);
      setTemplate((prev) => {
        if (!prev) return prev;
        if (recovery) {
          const field = channel === "mail" ? "recovery_body" : "recovery_feishu";
          return {
            ...prev,
            [field]: insertToken(prev[field] ?? "", token, caret),
          };
        }
        const sections = prev[channelField] ?? {};
        return {
          ...prev,
          [channelField]: {
            ...sections,
            /* 输入框里可能是内置文案：变量要插进用户看到的那段里，插完就变成
               这个分类的自定义文案 */
            [tplMetric]: insertToken(channelDisplayValue, token, caret),
          },
        };
      });
    }
    pendingCaretRef.current = caret + token.length;
  }

  function setChannelValue(next: string) {
    setTemplate((prev) => {
      if (!prev) return prev;
      if (recovery) {
        const field = channel === "mail" ? "recovery_body" : "recovery_feishu";
        return { ...prev, [field]: next };
      }
      return {
        ...prev,
        [channelField]: {
          ...(prev[channelField] ?? {}),
          [tplMetric]: next,
        },
      };
    });
  }

  function loadExample() {
    setBlankFieldKey(null);
    setChannelValue(t(guideKey));
    toast.success(t("alerts.tplExampleLoaded"));
  }

  /* 清空的是「自定义内容」：清完回到内置文案，而不是留下一个空框 —— 与
     页签上的「内置文案」标记对得上。整段手删想留空的话，见 blankFieldKey。 */
  function clearChannel() {
    setChannelValue("");
    setBlankFieldKey(null);
  }

  /** 快速复用：邮件正文（纯文本）本来就是合法的飞书 markdown，直接搬过去。 */
  function reuseMailBody() {
    setBlankFieldKey(null);
    if (recovery) {
      const mail = template?.recovery_body?.trim() ?? "";
      if (!mail) return;
      setTemplate((prev) =>
        prev ? { ...prev, recovery_feishu: mail } : prev,
      );
      toast.success(t("alerts.tplReusedMail"));
      return;
    }
    const mail = template?.body?.[tplMetric]?.trim() ?? "";
    if (!mail) return;
    setTemplate((prev) =>
      prev
        ? {
            ...prev,
            feishu: { ...(prev.feishu ?? {}), [tplMetric]: mail },
          }
        : prev,
    );
    toast.success(t("alerts.tplReusedMail"));
  }

  /* 飞书预览：有正文就按模板渲染（frps 也一样，它的内置飞书文案非空），
     只有整段留空时才退回字段视图 —— 与后端 _apply_card_body 的「正文为空
     就不动卡片」保持一致。 */
  const feishuFields = [
    {
      name: t("alerts.colObject"),
      value: `${sample.kind} ${sample.target}`,
    },
    ...(sample.metric && sample.value
      ? [{ name: sample.metric, value: `${sample.value}%` }]
      : []),
    ...(sample.used
      ? [
          {
            name: t("alerts.tplUsage"),
            value: `${sample.used} / ${sample.total}`,
          },
        ]
      : []),
    { name: t("common.node"), value: sample.node },
    { name: t("common.status"), value: sample.status },
  ];

  return (
    <div className="alert-tpl-page">
      <div className="alert-tpl-shell">
      <aside className="alert-tpl-side" aria-label={t("alerts.tplListTitle")}>
          <div className="alert-tpl-side-head">
            <div className="alert-tpl-side-heading">
              <span className="alert-tpl-side-title">
                <span className="alert-tpl-zone-no" aria-hidden="true">1</span>
                {t("alerts.tplListTitle")}
              </span>
              <span className="alert-tpl-side-sub">
                {t("alerts.tplListSub")}
              </span>
            </div>
            <span className="alert-tpl-side-count" aria-hidden="true">
              {tabCount}
            </span>
          </div>

          <div
            className="alert-tpl-progress"
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={tabCount}
            aria-valuenow={customCount}
            aria-label={t("alerts.tplCustomSummary", {
              n: customCount,
              total: tabCount,
            })}
          >
            <span
              className="alert-tpl-progress-fill"
              style={{ width: `${tabCount ? (customCount / tabCount) * 100 : 0}%` }}
            />
          </div>
          <span className="alert-tpl-side-sum">
            {t("alerts.tplCustomSummary", {
              n: customCount,
              total: tabCount,
            })}
          </span>

          <div className="alert-tpl-search">
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={t("alerts.tplSearchPlaceholder")}
              prefix={<IconSearch size={14} />}
              suffix={
                search ? (
                  <button
                    type="button"
                    className="alert-tpl-search-clear"
                    aria-label={t("alerts.tplSearchClear")}
                    onClick={() => setSearch("")}
                  >
                    <IconClose size={13} />
                  </button>
                ) : null
              }
              aria-label={t("alerts.tplSearchPlaceholder")}
            />
          </div>

          <div
            className="alert-tpl-filters"
            role="group"
            aria-label={t("alerts.tplFilterLabel")}
          >
            {FILTER_OPTIONS.map((option) => (
              <button
                key={option.id}
                type="button"
                className={
                  "alert-tpl-filter" +
                  (categoryFilter === option.id ? " is-active" : "")
                }
                aria-pressed={categoryFilter === option.id}
                onClick={() => setCategoryFilter(option.id)}
              >
                <span>{t(option.labelKey)}</span>
              </button>
            ))}
          </div>

          <div
            className="alert-tpl-group-tabs"
            role="tablist"
            aria-label={t("alerts.tplGroupTabsLabel")}
          >
            {filteredGroups.map((group) => (
              <button
                key={group.id}
                type="button"
                role="tab"
                aria-selected={group.id === activeGroup?.id}
                className={
                  "alert-tpl-group-tab" +
                  (group.id === activeGroup?.id ? " is-active" : "")
                }
                onClick={() => {
                  const first = group.tabs[0];
                  if (first) setTplMetric(first);
                }}
              >
                <span>{t(group.labelKey)}</span>
                <span className="alert-tpl-group-tab-count">
                  {group.tabs.length}
                </span>
              </button>
            ))}
          </div>

          <div
            className="alert-tpl-nav"
            role="tablist"
            aria-orientation="vertical"
            aria-label={t("alerts.tplLibraryTitle")}
          >
            {filteredGroups.map((group) => (
              <div
                className={
                  "alert-tpl-nav-group" +
                  (group.id === activeGroup?.id ? " is-active" : "")
                }
                key={group.id}
                role="presentation"
              >
                <div className="alert-tpl-nav-group-head" role="presentation">
                  <span className="alert-tpl-nav-group-label">
                    {t(group.labelKey)}
                  </span>
                  <span className="alert-tpl-nav-group-count">
                    {group.tabs.length}
                  </span>
                </div>
                {group.tabs.map((tab) => {
                  const channels = tabChannels(tab);
                  const statusText = channels.length
                    ? channels
                        .map((item) =>
                          t(
                            item === "mail"
                              ? "alerts.channelEmail"
                              : "alerts.channelFeishu",
                          ),
                        )
                        .join(t("common.listSeparator"))
                    : tab === TPL_RECOVERY
                      ? t("alerts.tplInheritAlert")
                      : t("alerts.tplBuiltinState");
                  return (
                    <button
                      key={tab}
                      type="button"
                      role="tab"
                      aria-selected={tplMetric === tab}
                      title={statusText}
                      className={
                        "alert-tpl-nav-item" +
                        (tplMetric === tab ? " is-active" : "")
                      }
                      onClick={() => {
                        setTplMetric(tab);
                        setInsertTarget("channel");
                        if (window.matchMedia("(min-width: 901px)").matches) {
                          window.requestAnimationFrame(() =>
                            bodyRef.current?.focus(),
                          );
                        }
                      }}
                    >
                      <span className="alert-tpl-nav-icon">
                        {METRIC_ICONS[tab]}
                      </span>
                      <span className="alert-tpl-nav-label">
                        {t(TPL_TAB_KEYS[tab])}
                      </span>
                      <span className="alert-tpl-nav-meta">
                        {channels.length ? (
                          <>
                            <span
                              className="alert-tpl-nav-dot is-custom"
                              aria-hidden="true"
                            />
                            {channels.includes("mail") ? (
                              <IconMail size={11} aria-hidden="true" />
                            ) : null}
                            {channels.includes("feishu") ? (
                              <IconChat size={11} aria-hidden="true" />
                            ) : null}
                          </>
                        ) : tab === TPL_RECOVERY ? (
                          <span className="alert-tpl-nav-inherit">
                            {t("alerts.tplInheritShort")}
                          </span>
                        ) : null}
                        <span className="sr-only">{statusText}</span>
                      </span>
                    </button>
                  );
                })}
              </div>
            ))}
            {filteredGroups.length === 0 ? (
              <div className="alert-tpl-empty">
                <span className="alert-tpl-empty-icon">
                  <IconSearch size={20} />
                </span>
                <strong>{t("alerts.tplNoMatchTitle")}</strong>
                <span>{t("alerts.tplNoMatchHint")}</span>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={clearCategoryFilters}
                >
                  {t("alerts.tplClearFilters")}
                </Button>
              </div>
            ) : null}
          </div>

          <p className="alert-tpl-side-note">{t("alerts.templateScopeHint")}</p>
      </aside>

      <div className="alert-tpl-editor-col">
        <Card
          className="page-block alert-card alert-tpl-card alert-tpl-editor-card"
          id="alert-templates"
          collapsible={false}
        >
          <CardHeader
            title={
              <span className="alert-tpl-editor-title">
                <span className="alert-tpl-zone-no" aria-hidden="true">2</span>
                {t("alerts.tplEditorTitle")}
              </span>
            }
            subtitle={t("alerts.tplEditingNow", {
              tab: categoryLabel,
              channel: channelLabel,
            })}
            icon={<IconEdit size={16} />}
            actions={
              <div className="alert-tpl-actions">
                <div
                  className={
                    "alert-tpl-power" + (template.enabled ? " is-on" : "")
                  }
                >
                  <Switch
                    checked={template.enabled}
                    onChange={(v) =>
                      setTemplate((prev) =>
                        prev ? { ...prev, enabled: v } : prev,
                      )
                    }
                    disabled={!canManage}
                    ariaLabel={t("alerts.templateEnable")}
                  />
                  <span className="alert-tpl-power-text">
                    {template.enabled
                      ? t("alerts.stateEnabled")
                      : t("alerts.disabled")}
                  </span>
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconPlug size={14} />}
                  loading={busy === "tpltest"}
                  disabled={!canManage}
                  onClick={() => void testTemplate()}
                >
                  {t("alerts.templateTest")}
                </Button>
              </div>
            }
          />

          <section className="alert-tpl-main" role="tabpanel">
          <div className="alert-tpl-canvas">
            <div className="alert-tpl-bar">
              <div className="alert-tpl-bar-title">
                <span className="alert-tpl-bar-icon" aria-hidden="true">
                  {METRIC_ICONS[tplMetric]}
                </span>
                <span className="alert-tpl-bar-name">
                  {t(TPL_TAB_KEYS[tplMetric])}
                </span>
              </div>
              <div className="alert-tpl-bar-meta">
                {/* 两个渠道的当前状态一眼可见：不用切过去才知道哪一栏还是内置文案 */}
                <span
                  className={
                    "alert-tpl-state-pill" +
                    (tabSections(tplMetric).body.trim() ? " is-custom" : "")
                  }
                >
                  <IconMail size={12} aria-hidden="true" />
                  {t("alerts.channelEmail")}
                  <span className="alert-tpl-state-pill-hint">
                    {tabSections(tplMetric).body.trim()
                      ? t("alerts.tplCustomState")
                      : t("alerts.tplBuiltinState")}
                  </span>
                </span>
                <span
                  className={
                    "alert-tpl-state-pill" +
                    (tabSections(tplMetric).feishu.trim() ? " is-custom" : "")
                  }
                >
                  <IconChat size={12} aria-hidden="true" />
                  {t("alerts.channelFeishu")}
                  <span className="alert-tpl-state-pill-hint">
                    {tabSections(tplMetric).feishu.trim()
                      ? t("alerts.tplCustomState")
                      : t("alerts.tplBuiltinState")}
                  </span>
                </span>
                <span
                  className="alert-tpl-stepper"
                  role="group"
                  aria-label={t("alerts.tplStepLabel")}
                >
                  <button
                    type="button"
                    className="alert-tpl-step"
                    aria-label={t("alerts.tplPrevCategory")}
                    title={t("alerts.tplPrevCategory")}
                    disabled={allTabs.indexOf(tplMetric) <= 0}
                    onClick={() => {
                      const next = allTabs[allTabs.indexOf(tplMetric) - 1];
                      if (next) setTplMetric(next);
                    }}
                  >
                    <IconChevronLeft size={13} />
                  </button>
                  <span className="alert-tpl-step-count">
                    {allTabs.indexOf(tplMetric) + 1}/{tabCount}
                  </span>
                  <button
                    type="button"
                    className="alert-tpl-step"
                    aria-label={t("alerts.tplNextCategory")}
                    title={t("alerts.tplNextCategory")}
                    disabled={allTabs.indexOf(tplMetric) >= tabCount - 1}
                    onClick={() => {
                      const next = allTabs[allTabs.indexOf(tplMetric) + 1];
                      if (next) setTplMetric(next);
                    }}
                  >
                    <IconChevronRight size={13} />
                  </button>
                </span>
              </div>
            </div>

            <div
              className="alert-tpl-channel-switch"
              aria-label={t("alerts.templateTitle")}
            >
              <div
                className="alert-tpl-channel-tabs"
                role="tablist"
                aria-label={t("alerts.templateTitle")}
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={channel === "mail"}
                  className={
                    "alert-tpl-channel-btn" +
                    (channel === "mail" ? " is-active" : "")
                  }
                  onClick={() => switchChannel("mail")}
                >
                  <IconMail size={14} />
                  {t("alerts.channelEmail")}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={channel === "feishu"}
                  className={
                    "alert-tpl-channel-btn" +
                    (channel === "feishu" ? " is-active" : "")
                  }
                  onClick={() => switchChannel("feishu")}
                >
                  <IconChat size={14} />
                  {t("alerts.channelFeishu")}
                </button>
              </div>
              <span className="alert-tpl-insert-target">
                {t("alerts.tplInsertTarget", { field: targetFieldLabel })}
              </span>
            </div>

            <div className="alert-tpl-split">
              <div className="alert-tpl-compose">
                <div className="alert-tpl-pane-head">
                  <span className="alert-tpl-pane-title">
                    {t(channelKey)}
                    <Badge
                      variant={channelCustom ? "accent" : "neutral"}
                      size="sm"
                    >
                      {channelCustom
                        ? t("alerts.tplCustomState")
                        : recovery
                          ? t("alerts.tplInheritAlert")
                          : t("alerts.tplBuiltinState")}
                    </Badge>
                  </span>
                  <div className="alert-tpl-pane-actions">
                    {channel === "feishu" &&
                    tabSections(tplMetric).body.trim() ? (
                      <button
                        type="button"
                        className="alert-tpl-linkbtn"
                        onClick={reuseMailBody}
                      >
                        <IconCopy size={12} />
                        {t("alerts.tplReuseMail")}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="alert-tpl-linkbtn"
                      onClick={loadExample}
                    >
                      {t("alerts.tplLoadExample")}
                    </button>
                    <button
                      type="button"
                      className="alert-tpl-linkbtn"
                      onClick={clearChannel}
                      disabled={!channelCustom}
                    >
                      {t("alerts.tplClearField")}
                    </button>
                  </div>
                </div>

                <div className="alert-tpl-quickvars">
                  <span className="alert-tpl-quickvars-label">
                    <IconLayers size={13} aria-hidden="true" />
                    {t("alerts.tplQuickVars")}
                  </span>
                  <div className="alert-tpl-quickvars-list">
                    {quickVars.map((name) => {
                      const labelKey = VAR_LABEL_KEYS[name];
                      return (
                        <button
                          key={name}
                          type="button"
                          className="alert-tpl-var"
                          onMouseDown={(event) => event.preventDefault()}
                          onClick={() => insertVariable(name)}
                          aria-label={t("alerts.tplVarInsertAria", {
                            name: `{${name}}`,
                          })}
                          title={`${labelKey ? t(labelKey) : name} · {${name}} = ${
                            sample[name] || t("alerts.tplVarEmpty")
                          }`}
                        >
                          {`{${name}}`}
                        </button>
                      );
                    })}
                  </div>
                  <button
                    type="button"
                    className="alert-tpl-linkbtn alert-tpl-quickvars-all"
                    onClick={scrollToVars}
                  >
                    {t("alerts.tplAllVars")}
                    <IconChevronRight size={12} aria-hidden="true" />
                  </button>
                </div>

                {/* 主题只对邮件有意义：飞书页留着输入框，只会让人以为卡片标题也在这里改 */}
                {channel === "mail" ? (
                  <Field
                    className={"alert-tpl-subject" + (subjectHasUnknown ? " has-unknown" : "")}
                    label={
                      recovery
                        ? t("alerts.templateRecoverySubject")
                        : t("alerts.templateSubject")
                    }
                    labelExtra={
                      <span className="alert-tpl-scope-tag">
                        {t("alerts.tplSubjectScope")}
                      </span>
                    }
                    hint={templateFieldHint(
                      t,
                      availableVars,
                      recovery
                        ? "alerts.templateRecoverySubjectHint"
                        : "alerts.templateSubjectHint",
                      subjectValue,
                      200,
                      false,
                    )}
                  >
                    <Input
                      ref={subjectRef}
                      value={subjectValue}
                      maxLength={200}
                      onFocus={(e) => {
                        setInsertTarget("subject");
                        rememberCaret(e);
                      }}
                      onSelect={rememberCaret}
                      onChange={(e) => {
                        caretRef.current = e.currentTarget.selectionStart ?? 0;
                        setTemplate((prev) =>
                          prev
                            ? recovery
                              ? { ...prev, recovery_subject: e.target.value }
                              : { ...prev, subject: e.target.value }
                            : prev,
                        );
                      }}
                      placeholder={
                        previewSubjectValue.trim()
                          ? previewSubjectValue
                          : t("alerts.templateSubjectPlaceholder")
                      }
                    />
                  </Field>
                ) : null}

                {/* 高度由 CSS 的 field-sizing 跟着内容走；rows 只给不支持的浏览器回落，
                    5 行与 min-height 接近，避免一进来就是个 10 行的大空盒子 */}
                <Textarea
                  ref={bodyRef}
                  className={
                    "alert-tpl-textarea" + (channelHasUnknown ? " has-unknown" : "")
                  }
                  value={channelDisplayValue}
                  rows={5}
                  maxLength={4000}
                  mono
                  hint={templateFieldHint(
                    t,
                    availableVars,
                    channel === "mail"
                      ? "alerts.templateBodyHint"
                      : "alerts.templateFeishuHint",
                    channelDisplayValue,
                    4000,
                    false,
                  )}
                  onFocus={(e) => {
                    setInsertTarget("channel");
                    rememberCaret(e);
                  }}
                  onSelect={rememberCaret}
                  onChange={(e) => {
                    const next = e.target.value;
                    caretRef.current = e.currentTarget.selectionStart ?? 0;
                    setChannelValue(next);
                    /* 整段删空是用户的选择：记下来，别再让内置文案顶回去 */
                    setBlankFieldKey(next ? null : channelFieldKey);
                  }}
                  placeholder={previewChannelValue || t(guideKey)}
                />
              </div>

              <div className="alert-tpl-preview-pane">
                <div className="alert-tpl-preview-head">
                  <span className="alert-tpl-preview-title">
                    <IconEye size={14} aria-hidden="true" />
                    {t("alerts.tplRailPreview")}
                    {!previewChannelCustom ? (
                      <Badge variant="neutral" size="sm">
                        {t("alerts.tplPreviewBuiltin")}
                      </Badge>
                    ) : null}
                  </span>
                  <div className="alert-tpl-preview-tools">
                    <div
                      className="alert-tpl-device"
                      role="group"
                      aria-label={t("alerts.tplPreviewDeviceLabel")}
                    >
                      <button
                        type="button"
                        aria-pressed={previewDevice === "desktop"}
                        className={
                          previewDevice === "desktop" ? "is-active" : ""
                        }
                        title={t("alerts.tplPreviewDesktop")}
                        aria-label={t("alerts.tplPreviewDesktop")}
                        onClick={() => setPreviewDevice("desktop")}
                      >
                        <IconMonitor size={13} />
                      </button>
                      <button
                        type="button"
                        aria-pressed={previewDevice === "mobile"}
                        className={
                          previewDevice === "mobile" ? "is-active" : ""
                        }
                        title={t("alerts.tplPreviewMobile")}
                        aria-label={t("alerts.tplPreviewMobile")}
                        onClick={() => setPreviewDevice("mobile")}
                      >
                        <IconPhone size={13} />
                      </button>
                    </div>
                  </div>
                </div>

                <div
                  className={
                    "alert-tpl-preview-stage" +
                    (previewDevice === "mobile" ? " is-mobile" : "")
                  }
                  key={`${channel}-${tplMetric}`}
                >
                  {channel === "mail" ? (
                    <div className="alert-tpl-mail">
                      <div className="alert-tpl-mail-chrome">
                        <span
                          className="alert-tpl-mail-avatar"
                          aria-hidden="true"
                        >
                          P
                        </span>
                        <div className="alert-tpl-mail-chrome-text">
                          <div className="alert-tpl-mail-subject">
                            {renderedSubject}
                          </div>
                          <div className="alert-tpl-mail-meta">
                            {t("alerts.tplMailMeta", {
                              email:
                                accountEmail || t("alerts.tplPreviewNoEmail"),
                            })}
                          </div>
                        </div>
                        <span className="alert-tpl-mail-time">
                          {sample.time}
                        </span>
                      </div>
                      <div className="alert-tpl-mail-body">
                        <h2>{renderedSubject}</h2>
                        {renderedMailBody.split("\n").map((line, index) => (
                          <p
                            key={index}
                            className={
                              "alert-tpl-mail-line" +
                              (line.trim() ? "" : " is-blank")
                            }
                          >
                            {line || "\u00a0"}
                          </p>
                        ))}
                      </div>
                    </div>
                  ) : (
                    <div
                      className={
                        "alert-tpl-feishu" +
                        (sample.level === "recovery" ? " is-recovery" : "")
                      }
                    >
                      <div className="alert-tpl-feishu-head">
                        <div className="alert-tpl-feishu-title">
                          {sample.title}
                        </div>
                        <div className="alert-tpl-feishu-subtitle">
                          {sample.rule}
                        </div>
                      </div>
                      {renderedFeishuBody.trim() ? (
                        <div className="alert-tpl-feishu-body">
                          {renderMarkdown(renderedFeishuBody)}
                        </div>
                      ) : (
                        <div className="alert-tpl-feishu-fields">
                          {feishuFields.map((field) => (
                            <div
                              className="alert-tpl-feishu-field"
                              key={field.name}
                            >
                              <div className="alert-tpl-feishu-field-name">
                                {field.name}
                              </div>
                              <div className="alert-tpl-feishu-field-value">
                                {field.value}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                      <div className="alert-tpl-feishu-note">
                        {t("alerts.tplSampleNote", { time: sample.time })}
                      </div>
                    </div>
                  )}
                </div>
                {!previewChannelCustom ? (
                  <p className="alert-tpl-preview-fallback">
                    <IconInfo size={12} aria-hidden="true" />
                    {t("alerts.tplPreviewFallback")}
                  </p>
                ) : null}
              </div>
            </div>
            <div className="alert-tpl-editor-foot">
                {unknownVars.length ? (
                  <div className="alert-tpl-check is-warning" role="alert">
                    <span className="alert-tpl-check-icon" aria-hidden="true">
                      <IconAlert size={15} />
                    </span>
                    <div className="alert-tpl-check-copy">
                      <strong>
                        {t("alerts.tplValidationUnknown", { n: unknownVars.length })}
                      </strong>
                      <p>{t("alerts.tplValidationUnknownHint")}</p>
                      <div className="alert-tpl-check-tokens">
                        {unknownVars.map((name) => (
                          <code key={name}>{`{${name}}`}</code>
                        ))}
                      </div>
                    </div>
                  </div>
                ) : subjectValue.trim() || channelValue.trim() ? (
                  <div className="alert-tpl-check is-ok">
                    <span className="alert-tpl-check-icon" aria-hidden="true">
                      <IconCheck size={14} />
                    </span>
                    <div className="alert-tpl-check-copy">
                      <strong>{t("alerts.tplValidationOk")}</strong>
                      <p>{t("alerts.tplValidationUsed", { n: usedVarCount })}</p>
                    </div>
                  </div>
                ) : (
                  <div className="alert-tpl-check is-info">
                    <span className="alert-tpl-check-icon" aria-hidden="true">
                      <IconInfo size={14} />
                    </span>
                    <div className="alert-tpl-check-copy">
                      <strong>
                        {recovery
                          ? t("alerts.tplInheritAlert")
                          : t("alerts.tplBuiltinNoticeTitle")}
                      </strong>
                      <p>
                        {recovery
                          ? t("alerts.tplInheritNotice")
                          : t("alerts.tplBuiltinNotice")}
                      </p>
                    </div>
                  </div>
                )}

                <div className="alert-tpl-savebar">
                  <div className="alert-tpl-savebar-state">
                    <span
                      className={
                        "alert-tpl-savebar-status" +
                        (dirty ? " is-dirty" : " is-clean")
                      }
                      role="status"
                      aria-live="polite"
                    >
                      {dirty ? (
                        <span className="alert-tpl-sync-dot" aria-hidden="true" />
                      ) : (
                        <IconCheck size={13} aria-hidden="true" />
                      )}
                      {dirty ? t("alerts.tplUnsaved") : t("alerts.tplSaved")}
                    </span>
                    <span className="alert-tpl-savebar-hint">
                      {t("alerts.tplSaveHint")}
                    </span>
                  </div>
                  <div className="alert-tpl-savebar-actions">
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={!canManage || !channelCustom || busy === "tpl"}
                      title={t(
                        tplMetric === TPL_RECOVERY
                          ? "alerts.tplResetInheritHint"
                          : "alerts.tplResetHint",
                      )}
                      onClick={resetCurrentField}
                    >
                      {t("alerts.tplReset")}
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={!dirty || busy === "tpl"}
                      onClick={() => setDiscardOpen(true)}
                    >
                      {t("alerts.tplCancel")}
                    </Button>
                    <Button
                      variant="primary"
                      size="sm"
                      icon={<IconSave size={14} />}
                      loading={busy === "tpl"}
                      disabled={!canManage}
                      onClick={() => void saveTemplate()}
                    >
                      {t("common.save")}
                    </Button>
                  </div>
                </div>
              </div>

          </div>
          </section>
        </Card>

        <Card className="alert-tpl-tips-card" collapsible={false}>
          <div className="alert-tpl-tips-head">
            <IconInfo size={14} aria-hidden="true" />
            {t("alerts.tplTipsTitle")}
          </div>
          <ul className="alert-tpl-tips-list">
            <li>{t("alerts.tplTipVars")}</li>
            <li>{t("alerts.tplTipEmpty")}</li>
            <li>{t("alerts.tplTipTest")}</li>
          </ul>
        </Card>
      </div>

      <aside className="alert-tpl-rail" aria-label={t("alerts.tplVarsPanelTitle")}>
        <Card
          className="alert-tpl-rail-card alert-tpl-vars-card"
          padded={false}
          collapsible={false}
          id="alert-tpl-vars-panel"
        >
          <div className="alert-tpl-rail-head">
            <div className="alert-tpl-rail-heading">
              <span className="alert-tpl-rail-title">
                <span className="alert-tpl-zone-no" aria-hidden="true">3</span>
                <IconLayers size={14} aria-hidden="true" />
                {t("alerts.tplVarsPanelTitle")}
                <span className="alert-tpl-rail-count">
                  {availableVars.length}
                </span>
              </span>
              <span className="alert-tpl-rail-sub">
                {t("alerts.tplVarsPanelSub")}
              </span>
            </div>
          </div>
          <div className="alert-tpl-vars-body">
            <div className="alert-tpl-vars-search">
              <Input
                value={varsQuery}
                onChange={(event) => setVarsQuery(event.target.value)}
                placeholder={t("alerts.tplVarsSearch")}
                prefix={<IconSearch size={13} />}
                suffix={
                  varsQuery ? (
                    <button
                      type="button"
                      className="alert-tpl-search-clear"
                      aria-label={t("alerts.tplSearchClear")}
                      onClick={() => setVarsQuery("")}
                    >
                      <IconClose size={12} />
                    </button>
                  ) : null
                }
                aria-label={t("alerts.tplVarsSearch")}
              />
            </div>
            <div className="alert-tpl-vars-scroll">
              {visibleVarGroups.map((group) => (
                <div className="alert-tpl-var-group" key={group.label}>
                  <div className="alert-tpl-var-group-head">
                    <span>{t(group.label)}</span>
                    <span>{group.vars.length}</span>
                  </div>
                  {group.vars.map((name) => {
                    const labelKey = VAR_LABEL_KEYS[name];
                    const label = labelKey ? t(labelKey) : name;
                    const value = sample[name];
                    return (
                      <button
                        key={name}
                        type="button"
                        className="alert-tpl-var-row"
                        onMouseDown={(event) => event.preventDefault()}
                        onClick={() => insertVariable(name)}
                        aria-label={t("alerts.tplVarInsertAria", {
                          name: `{${name}}`,
                        })}
                      >
                        <code>{`{${name}}`}</code>
                        <span className="alert-tpl-var-row-main">
                          <span className="alert-tpl-var-row-label">{label}</span>
                          <span className="alert-tpl-var-row-sample">
                            {value || t("alerts.tplVarNoSample")}
                          </span>
                        </span>
                        <span className="alert-tpl-var-row-add" aria-hidden="true">
                          <IconPlus size={12} />
                        </span>
                      </button>
                    );
                  })}
                </div>
              ))}
              {visibleVarGroups.length === 0 ? (
                <span className="alert-tpl-vars-empty">
                  {t("alerts.tplVarsNoMatch")}
                </span>
              ) : null}
            </div>
            <p className="alert-tpl-vars-tip">{t("alerts.tplVarsTip")}</p>
          </div>
        </Card>

        <details className="alert-tpl-guide alert-tpl-rail-guide">
          <summary>
            <IconInfo size={13} aria-hidden="true" />
            {t("alerts.tplGuideTitle")}
          </summary>
          <p>{t("alerts.templateGuideNote")}</p>
        </details>
      </aside>
      </div>

      <TemplateLibraryCard sample={sample} availableVars={availableVars} />


      <ConfirmDialog
        open={discardOpen}
        danger
        title={t("alerts.tplDiscardTitle")}
        message={t("alerts.tplDiscardBody")}
        confirmText={t("alerts.tplDiscard")}
        onCancel={() => setDiscardOpen(false)}
        onConfirm={discardChanges}
      />
    </div>
  );
}
