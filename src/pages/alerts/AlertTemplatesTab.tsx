/* ==========================================================================
   监控告警 — 消息模板子页面

   邮件主题 / 正文与飞书卡片正文都可以自己写：变量按后端注册的集合列出，
   点一下就插进当前那一格；右侧给一份能直接用的示例。留空的字段回落内置文案，
   所以只改邮件正文不会把飞书卡片一起改掉。
   ========================================================================== */

import { Card, CardHeader } from "../../components/ui/Card";
import { Badge } from "../../components/ui/Badge";
import { Button } from "../../components/ui/Button";
import { Field, Input, Switch, Textarea } from "../../components/ui/Input";
import {
  IconChat,
  IconCopy,
  IconPlug,
  IconSave,
} from "../../components/Icons";
import { useAlertsPage } from "./context";
import {
  TPL_FEISHU_GUIDE_KEYS,
  TPL_MAIL_GUIDE_KEYS,
  TPL_METRICS,
  TPL_TAB_KEYS,
} from "./shared";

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
    setTemplateField,
    saveTemplate,
    testTemplate,
    insertTemplateVar,
    copyTemplateGuide,
  } = s;

  return (
    <Card className="page-block alert-card alert-tpl-card" id="alert-templates">
      <CardHeader
        title={t("alerts.templateTitle")}
        subtitle={t("alerts.templateSubtitle")}
        icon={<IconChat size={16} />}
        actions={
          <div className="alert-channel-actions">
            {template && !template.enabled ? (
              <Badge variant="neutral" size="sm" dot>
                {t("alerts.templateOff")}
              </Badge>
            ) : null}
            {/* 测试用**编辑中**的模板发：改完不用先保存就能看到真实效果 */}
            <Button
              variant="secondary"
              size="sm"
              icon={<IconPlug size={14} />}
              loading={busy === "tpltest"}
              disabled={!template || !canManage}
              onClick={() => void testTemplate()}
            >
              {t("alerts.templateTest")}
            </Button>
            <Button
              variant="primary"
              size="sm"
              icon={<IconSave size={14} />}
              loading={busy === "tpl"}
              disabled={!template || !canManage}
              onClick={() => void saveTemplate()}
            >
              {t("common.save")}
            </Button>
          </div>
        }
      />

      {template ? (
        <div className="alert-tpl-form">
          <Switch
            checked={template.enabled}
            onChange={(v) => setTemplate({ ...template, enabled: v })}
            label={t("alerts.templateEnable")}
            hint={t("alerts.templateEnableHint")}
          />
          <Field
            label={t("alerts.templateSubject")}
            hint={t("alerts.templateSubjectHint")}
          >
            <Input
              value={template.subject}
              onFocus={() => setTemplateField("subject")}
              onChange={(e) =>
                setTemplate({ ...template, subject: e.target.value })
              }
              placeholder={t("alerts.templateSubjectPlaceholder")}
            />
          </Field>

          {/* 正文与样例**逐行并排**：左边写、右边照着抄，两块天然等高，
              不会有「右边短一截、底下空一块」的观感。指标页签横在上方，
              邮件与飞书共用同一个当前页签（切一处，两处与示例都跟着切）。 */}
          <div className="alert-tpl-tabs" role="tablist">
            {TPL_METRICS.map((m) => (
              <button
                key={m}
                type="button"
                role="tab"
                aria-selected={tplMetric === m}
                className={"alert-tpl-tab" + (tplMetric === m ? " is-active" : "")}
                onClick={() => setTplMetric(m)}
              >
                {t(TPL_TAB_KEYS[m])}
              </button>
            ))}
          </div>
          <div className="alert-tpl-pair">
            <Field
              label={t("alerts.templateBody")}
              hint={t("alerts.templateBodyHint")}
            >
              <Textarea
                value={template.body?.[tplMetric] ?? ""}
                rows={6}
                onFocus={() => setTemplateField("body")}
                onChange={(e) =>
                  setTemplate((prev) =>
                    prev
                      ? {
                          ...prev,
                          body: { ...prev.body, [tplMetric]: e.target.value },
                        }
                      : prev,
                  )
                }
                placeholder={t(TPL_MAIL_GUIDE_KEYS[tplMetric])}
              />
            </Field>
            <div className="alert-tpl-guide">
              <div className="field-label alert-tpl-guide-label">
                <span>{t("alerts.templateGuideMailLabel")}</span>
                <button
                  type="button"
                  className="alert-tpl-copy"
                  onClick={() => void copyTemplateGuide("mail")}
                >
                  <IconCopy size={12} />
                  {t("alerts.templateGuideCopy")}
                </button>
              </div>
              <pre className="alert-tpl-sample">
                {t(TPL_MAIL_GUIDE_KEYS[tplMetric])}
              </pre>
            </div>
          </div>

          <div className="alert-tpl-pair">
            <Field
              label={t("alerts.templateFeishu")}
              hint={t("alerts.templateFeishuHint")}
            >
              <Textarea
                value={template.feishu?.[tplMetric] ?? ""}
                rows={5}
                onFocus={() => setTemplateField("feishu")}
                onChange={(e) =>
                  setTemplate((prev) =>
                    prev
                      ? {
                          ...prev,
                          feishu: { ...prev.feishu, [tplMetric]: e.target.value },
                        }
                      : prev,
                  )
                }
                placeholder={t(TPL_FEISHU_GUIDE_KEYS[tplMetric])}
              />
            </Field>
            <div className="alert-tpl-guide">
              <div className="field-label alert-tpl-guide-label">
                <span>{t("alerts.templateGuideFeishuLabel")}</span>
                <button
                  type="button"
                  className="alert-tpl-copy"
                  onClick={() => void copyTemplateGuide("feishu")}
                >
                  <IconCopy size={12} />
                  {t("alerts.templateGuideCopy")}
                </button>
              </div>
              <pre className="alert-tpl-sample">
                {t(TPL_FEISHU_GUIDE_KEYS[tplMetric])}
              </pre>
            </div>
          </div>

          <div>
            <div className="fs-xs text-muted mb-8">
              {t("alerts.templateScopeHint")}
            </div>
            <div className="fs-xs text-muted mb-8">
              {t("alerts.templateVarsHint")}
            </div>
            <div className="alert-tpl-vars">
              {(query.data?.template_placeholders ?? []).map((name) => (
                <button
                  key={name}
                  type="button"
                  className="alert-tpl-var"
                  onClick={() => insertTemplateVar(name)}
                >
                  {`{${name}}`}
                </button>
              ))}
            </div>
          </div>
          <p className="alert-tpl-guide-note">{t("alerts.templateGuideNote")}</p>
        </div>
      ) : (
        <div className="skeleton skeleton-text" />
      )}
    </Card>
  );
}
