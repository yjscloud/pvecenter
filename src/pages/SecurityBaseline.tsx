/* ==========================================================================
   pvecenter — 安全基线（全平台服务器的体检与加固）

   信息架构分两层，默认停在第一层：

   * **全平台总览**：一条态势带（平均分 + 问题构成）与趋势合在同一张面板里，
     下面是服务器清单 —— 先回答「哪台机器有事」；
   * **单机详情**：一张「体检报告卡」—— 抬头是评分环 + 一句话结论 + 元信息 +
     通过率统计带 + 风险构成，下面只有「检查明细」一节：分类是手风琴，默认
     筛出待处理项并展开，点开就是实测值、期望值与逐项加固入口；评分口径收在
     末尾，不占正文。再回答「具体是什么事、怎么改」。

   版式上刻意少用卡片：总览只有两块通栏面板，详情只有一整张报告卡；卡片
   内部靠发丝线分节，检查项、分类与矩阵格子都是「行 / 格」而不是各自成盒。
   数据本身是版式，一叠同等重量的卡片只会把「先看什么」这件事抹平。

   体检对象是**整台服务器**：本机（面板所在主机）+ 「SSH 安全 → 受管主机」里
   启用的主机。两端在后端共用同一套判定逻辑，所以结论口径完全一致。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { baselineApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { AskAiButton } from '../components/AskAiButton';
import { LocalHostNotice, ManagedSourcesHint, useLocalHost } from '../components/LocalHostNotice';
import { PageShell } from '../components/Layout';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { SegmentedControl, Select } from '../components/ui/Input';
import { Table, sortRows } from '../components/ui/Table';
import type { Column, SortState } from '../components/ui/Table';
import { TabBar } from '../components/ui/TabBar';
import { EmptyState, ErrorState, Notice } from '../components/ui/EmptyState';
import {
  IconAlert,
  IconCheck,
  IconChevronDown,
  IconClock,
  IconCpu,
  IconGlobe,
  IconInfo,
  IconKey,
  IconLock,
  IconRefresh,
  IconServer,
  IconShield,
  IconTerminal,
  IconUser,
  IconWrench,
} from '../components/Icons';
import { useAuth } from '../hooks/useAuth';
import { useToast } from '../hooks/useToast';
import { PagerBar, usePaged } from '../hooks/usePaged';
import { formatDateTime } from '../utils/format';
import { TrendCard, BASELINE_TREND_SERIES } from '../components/TrendCard';
import { useT, type MessageKey, type TFunc } from '../i18n';
import type {
  BadgeVariant,
  BaselineCategory,
  BaselineCheck,
  BaselineFleetReport,
  BaselineHostSummary,
  BaselineIssue,
  BaselinePrivilege,
  BaselineReport,
  BaselineSeverity,
  BaselineStatus,
  BaselineSummary,
} from '../api/types';
import '../styles/baseline.css';

/**
 * 流式体检时把一台新到的结果并进总览缓存。
 *
 * 按 host_id 替换/追加（不重排）：排序由「done」事件给出的最终列表负责 ——
 * 中途重排会让条目在眼皮底下跳来跳去。
 */
function upsertFleetHost(
  prev: BaselineFleetReport | undefined,
  host: BaselineHostSummary,
): BaselineFleetReport {
  const hosts = prev?.hosts ?? [];
  const index = hosts.findIndex((item) => item.host_id === host.host_id);
  const next =
    index >= 0 ? hosts.map((h, i) => (i === index ? host : h)) : [...hosts, host];
  return {
    hosts: next,
    totals:
      prev?.totals ?? {
        hosts: 0,
        reachable: 0,
        unreachable: 0,
        fail: 0,
        warn: 0,
        fixable: 0,
        avg_score: 0,
        worst_score: 0,
        healthy: 0,
      },
    generated_at: prev?.generated_at ?? Math.floor(Date.now() / 1000),
  };
}

const SEV_META: Record<BaselineSeverity, MessageKey> = {
  high: 'baseline.sev.high',
  medium: 'baseline.sev.medium',
  low: 'baseline.sev.low',
};

/** 待处理清单的排序权重：高危在前，同档不合格优先 */
const SEV_WEIGHT: Record<BaselineSeverity, number> = {
  high: 3,
  medium: 2,
  low: 1,
};

/** 检查清单的筛选：默认只看待处理项 */
type CheckFilter = 'pending' | 'all' | BaselineStatus;

/** 一条分类/统计条的组成：通过 / 待改进 / 不合格 / 无法检测 */
function statusShare(summary: { total: number; pass: number; warn: number; fail: number; unknown?: number }) {
  const total = summary.total || 0;
  const share = (n: number) => (total ? `${Math.round((n / total) * 100)}%` : '0%');
  const unknown = summary.unknown ?? 0;
  return {
    pass: share(summary.pass),
    warn: share(summary.warn),
    fail: share(summary.fail),
    unknown: share(unknown),
  };
}

/** 分类色调：有不合格 → 红，有待改进 → 橙，否则绿 */
function categoryTone(category: BaselineCategory): 'danger' | 'warning' | 'success' {
  if (category.checks.some((c) => c.status === 'fail')) return 'danger';
  if (category.checks.some((c) => c.status === 'warn')) return 'warning';
  return 'success';
}

/* 分数自己说话：按分值着色，而不是「有不合格就整组红」—— 82 分不该和 40 分
   一个颜色。左色条仍按问题类型着色，两种编码各管一件事。 */
function scoreTone(score: number): 'danger' | 'warning' | 'success' {
  if (score >= 90) return 'success';
  if (score >= 70) return 'warning';
  return 'danger';
}


const GRADE_VARIANT: Record<string, BadgeVariant> = {
  A: 'success',
  B: 'accent',
  C: 'warning',
  D: 'danger',
};

/** root / sudo 是标识符本身，不用翻译；只有「无特权」需要本地化 */
function privilegeLabel(value: BaselinePrivilege, t: TFunc): string {
  return value === 'none' ? t('baseline.priv.none') : value;
}

/** 待处理 chip 的 tooltip 用：把状态翻成「不合格 / 待改进」，别把内部枚举甩给人看 */
const STATUS_KEY: Record<BaselineStatus, MessageKey> = {
  pass: 'baseline.status.pass',
  warn: 'baseline.status.warn',
  fail: 'baseline.status.fail',
  unknown: 'baseline.status.unknown',
};

/*
  体检结果的缓存时长。与「端口进程」同一条道理：总览和单机都不是读现成数据，
  而是**现场体检** —— 每台主机新建一条 SSH、跑一条合并的探测命令（最坏 45 秒
  超时）。缓存放长，别每次进这一页都重跑一轮：5 分钟内直接吃缓存、不发请求；
  超过 5 分钟也是先显示上次结果、后台静默重扫。要立刻要新数据用「重新体检」。
*/
const SCAN_STALE_TIME = 5 * 60_000;
const SCAN_GC_TIME = 30 * 60_000;

const CATEGORY_ICONS: Record<string, ReactNode> = {
  ssh: <IconTerminal size={15} />,
  password: <IconKey size={15} />,
  firewall: <IconLock size={15} />,
  ntp: <IconClock size={15} />,
  accounts: <IconUser size={15} />,
  kernel: <IconCpu size={15} />,
};

/* ---------------------------------------------------------------------------
   评分环：SVG 圆环 + 居中分数。颜色跟随等级（A 绿 / B 蓝 / C 橙 / D 红），
   拿不到成绩（未体检）时画灰环并用「—」占位。
   --------------------------------------------------------------------------- */

function ScoreRing({
  score,
  grade,
  ok = true,
  size = 132,
  stroke = 10,
}: {
  score: number;
  grade: string;
  ok?: boolean;
  size?: number;
  stroke?: number;
}) {
  const t = useT();
  const radius = (size - stroke) / 2;
  const circumference = 2 * Math.PI * radius;
  const ratio = ok ? Math.max(0, Math.min(100, score)) / 100 : 0;
  const level = ok && grade ? grade.toLowerCase() : 'none';

  return (
    <div
      className={`baseline-ring baseline-lvl-${level}${size >= 100 ? ' is-lg' : ''}`}
      style={{ width: size, height: size }}
      role="img"
      aria-label={
        ok
          ? t('baseline.ringAria', { score, grade: grade || t('baseline.ungraded') })
          : t('baseline.ringAriaNone')
      }
    >
      <svg width={size} height={size} aria-hidden="true">
        <circle
          className="baseline-ring-track"
          cx={size / 2}
          cy={size / 2}
          r={radius}
          strokeWidth={stroke}
        />
        <circle
          className="baseline-ring-value"
          cx={size / 2}
          cy={size / 2}
          r={radius}
          strokeWidth={stroke}
          strokeDasharray={circumference}
          strokeDashoffset={circumference * (1 - ratio)}
        />
      </svg>
      <span className="baseline-ring-text">
        <span className="baseline-ring-score" style={{ fontSize: size >= 100 ? 30 : 19 }}>
          {ok ? score : '—'}
        </span>
        <span className="baseline-ring-unit">
          {ok
            ? grade
              ? t('baseline.gradeSuffix', { grade })
              : ''
            : t('baseline.notScanned')}
        </span>
      </span>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   检查项：检查项 | 实测 | 期望 | 结论 · 操作。
   实测与期望是窄列、右对齐，数值纵向可比；结论做成一枚 chip，加固入口收在
   同一格右侧 —— 行尾不再排一列同等重量的按钮。说明默认只占一行摘要，真的
   被截断时才出现「详情」。
   --------------------------------------------------------------------------- */

function CheckRow({ item, action }: { item: BaselineCheck; action?: ReactNode }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  const noteRef = useRef<HTMLSpanElement>(null);
  const note = item.status === 'pass' ? item.detail : item.hint || item.detail;
  const rated = item.status === 'fail' || item.status === 'warn';

  /* 用实际溢出而不是字数猜：宽屏下一句话放得下，就不必多给一次点击。
     展开时保留上一次的结果，收起入口才不会突然消失。 */
  useEffect(() => {
    const node = noteRef.current;
    if (!node || open) return;
    const measure = () => setClipped(node.scrollHeight > node.clientHeight + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [note, open]);

  return (
    <div className={`bl-check is-${item.status}${open ? ' is-open' : ''}`}>
      <span className="bl-check-icon" aria-hidden="true">
        {item.status === 'pass' ? (
          <IconCheck size={14} />
        ) : item.status === 'unknown' ? (
          <IconInfo size={14} />
        ) : (
          <IconAlert size={14} />
        )}
      </span>

      <div className="bl-check-main">
        <span className="bl-check-title">{item.label}</span>
        {note ? (
          <span className="bl-check-note">
            <span className="bl-check-note-text" ref={noteRef}>
              {note}
            </span>
            {clipped ? (
              <button
                type="button"
                className="bl-note-toggle"
                aria-expanded={open}
                onClick={() => setOpen((value) => !value)}
              >
                {open ? t('baseline.noteLess') : t('baseline.noteMore')}
              </button>
            ) : null}
          </span>
        ) : null}
      </div>

      <span className="bl-check-values">
        <span className="bl-check-value is-actual">
          <i>{t('baseline.actual')}</i>
          {item.value || '—'}
        </span>

        <span className="bl-check-value is-expected">
          <i>{t('baseline.expected')}</i>
          {item.expected || '—'}
        </span>
      </span>

      <div className="bl-check-verdict">
        {rated ? (
          <span className={`bl-chip is-${item.status}`}>
            {t(STATUS_KEY[item.status])}
            <span className="bl-chip-sep" aria-hidden="true">
              ·
            </span>
            {t(SEV_META[item.severity])}
          </span>
        ) : (
          <span className={`bl-check-status is-${item.status}`}>
            {t(STATUS_KEY[item.status])}
          </span>
        )}
        {action ? <span className="bl-check-action">{action}</span> : null}
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   一个分类：一行标题，展开后检查项在行下方续排（手风琴，不是一张卡）。
   展开状态提到父级，方便「展开全部」「筛选」共享同一份状态。
   --------------------------------------------------------------------------- */

function CategoryRow({
  category,
  open,
  onToggle,
  filter,
  canFix,
  elevated,
  busyKey,
  onFix,
}: {
  category: BaselineCategory;
  open: boolean;
  onToggle: () => void;
  filter: CheckFilter;
  canFix: boolean;
  elevated: boolean;
  busyKey: string | null;
  onFix: (key: string, label: string) => void;
}) {
  const t = useT();
  const [showPassed, setShowPassed] = useState(false);
  const fail = category.checks.filter((c) => c.status === 'fail').length;
  const warn = category.checks.filter((c) => c.status === 'warn').length;
  const tone = categoryTone(category);
  const matched =
    filter === 'all'
      ? category.checks
      : filter === 'pending'
        ? category.checks.filter((item) => item.status === 'fail' || item.status === 'warn')
        : category.checks.filter((item) => item.status === filter);
  /* 待处理视图按严重度排：高危永远在最前，同档不合格优先 */
  const checks =
    filter === 'all'
      ? matched
      : [...matched].sort(
          (a, b) =>
            SEV_WEIGHT[b.severity] - SEV_WEIGHT[a.severity] ||
            (a.status === 'fail' ? -1 : 1) - (b.status === 'fail' ? -1 : 1),
        );
  const passed = checks.filter((item) => item.status === 'pass');
  const nonPass = checks.filter((item) => item.status !== 'pass');

  /* 「全部」里默认把已通过的项折成一行：要查细节时再展开，不让一片绿色
     把真正要处理的那几条淹没。 */
  useEffect(() => {
    setShowPassed(false);
  }, [filter]);

  const row = (item: BaselineCheck) => (
    <CheckRow
      key={item.key}
      item={item}
      action={
        canFix && item.status !== 'pass' && item.fixable ? (
          <Button
            size="sm"
            variant="ghost"
            icon={<IconWrench size={13} />}
            loading={busyKey === item.key}
            disabled={!elevated || (busyKey !== null && busyKey !== item.key)}
            aria-label={`${t('baseline.fix')} ${item.label}`}
            title={
              elevated ? t('baseline.fixOneTitle') : t('baseline.fixNoPermTitle')
            }
            onClick={() => onFix(item.key, item.label)}
          >
            {t('baseline.fix')}
          </Button>
        ) : null
      }
    />
  );

  return (
    <div
      className={`bl-acc is-${tone}${open ? ' is-open' : ''}`}
      id={`bl-cat-${category.key}`}
    >
      <button
        type="button"
        className="bl-acc-head"
        aria-expanded={open}
        onClick={onToggle}
      >
        <span className={`bl-acc-icon is-${tone}`} aria-hidden="true">
          {CATEGORY_ICONS[category.key] ?? <IconShield size={15} />}
        </span>
        <span className="bl-acc-text">
          <span className="bl-acc-title">{category.label}</span>
          <span className="bl-acc-sub">
            {fail && warn
              ? t('baseline.catSubtitleIssues', { fail, warn })
              : fail
                ? t('baseline.catSubtitleFail', { fail })
                : warn
                  ? t('baseline.catSubtitleWarn', { warn })
                  : t('baseline.catSubtitleOk', { total: category.checks.length })}
          </span>
          <span className={`bl-acc-score is-${scoreTone(category.score)}`}>
            {t('baseline.scoreValue', { n: category.score })}
          </span>
        </span>
        <span className="bl-acc-chevron" aria-hidden="true">
          <IconChevronDown size={15} />
        </span>
      </button>

      {open ? (
        <div className="bl-acc-body">
          {filter === 'all' ? (
            <>
              {nonPass.map(row)}
              {passed.length > 0 ? (
                <button
                  type="button"
                  className={`bl-pass-toggle${showPassed ? ' is-open' : ''}`}
                  aria-expanded={showPassed}
                  onClick={() => setShowPassed((value) => !value)}
                >
                  <IconCheck size={13} />
                  {showPassed
                    ? t('baseline.hidePassed', { n: passed.length })
                    : t('baseline.showPassed', { n: passed.length })}
                  <span className="bl-pass-chevron" aria-hidden="true">
                    <IconChevronDown size={13} />
                  </span>
                </button>
              ) : null}
              {showPassed ? passed.map(row) : null}
            </>
          ) : (
            checks.map(row)
          )}
        </div>
      ) : null}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   结论统计条：通过率 + 四色占比条 + 四个计数。
   数字与条形共用同一份比例，读「通过率 55%」时能立刻对上条子里最长的一段。
   --------------------------------------------------------------------------- */

function StatStrip({
  summary,
  onPolicy,
}: {
  summary: BaselineSummary;
  onPolicy?: () => void;
}) {
  const t = useT();
  const share = statusShare(summary);
  const rate = summary.total ? Math.round((summary.pass / summary.total) * 100) : 0;
  const unknown = summary.unknown ?? 0;
  const cells: Array<{ key: 'pass' | 'warn' | 'fail' | 'unknown'; n: number }> = [
    { key: 'pass', n: summary.pass },
    { key: 'warn', n: summary.warn },
    { key: 'fail', n: summary.fail },
    ...(unknown > 0 ? [{ key: 'unknown' as const, n: unknown }] : []),
  ];

  return (
    <div className="bl-stat">
      <div className="bl-stat-head">
        <span className="bl-stat-title">{t('baseline.progressTitle')}</span>
        {onPolicy ? (
          <button type="button" className="bl-link-btn" onClick={onPolicy}>
            {t('baseline.policyLink')}
          </button>
        ) : null}
        <span className="bl-stat-rate">
          <i>{t('baseline.passRate')}</i>
          <b>{rate}%</b>
        </span>
      </div>

      <div
        className="bl-stat-track"
        role="img"
        aria-label={t('baseline.barTitle', {
          pass: summary.pass,
          warn: summary.warn,
          fail: summary.fail,
        })}
      >
        <span className="is-pass" style={{ width: share.pass }} />
        <span className="is-warn" style={{ width: share.warn }} />
        <span className="is-fail" style={{ width: share.fail }} />
        {unknown > 0 ? <span className="is-unknown" style={{ width: share.unknown }} /> : null}
      </div>

      <div className="bl-stat-cells">
        {cells.map((cell) => (
          <div key={cell.key} className={`bl-stat-cell is-${cell.key}`}>
            <span className="bl-stat-num">{cell.n}</span>
            <span className="bl-stat-label">
              <i className="bl-dot" aria-hidden="true" />
              {t(`baseline.stat.${cell.key}` as MessageKey)}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   一台机器的待处理项（表格「待处理」列）。

   与「端口进程」页共用同一套 chip 视觉语言（横向 flow、按结论染色、超出折叠成
   `+N`）：两页回答的都是「哪台最该先看」，长得不一样就等于让人学两遍。

   颜色分工：**底色 = 这台机器的实际结果**（不合格 / 待改进），
   **圆点 = 检查项本身的严重度**。
   --------------------------------------------------------------------------- */

function HostFindings({ host, max = 4 }: { host: BaselineHostSummary; max?: number }) {
  const t = useT();

  /* 连不上：整行只有一句说明，没有条目可摊 */
  if (!host.ok) {
    return (
      <span className="baseline-note">
        <IconAlert size={12} aria-hidden="true" />
        {host.error || t('baseline.cannotConnectHost')}
      </span>
    );
  }

  const shown = host.issues.slice(0, max);
  const rest = host.issues.length - shown.length;
  const describe = (issue: BaselineIssue) =>
    `${issue.label} · ${t(STATUS_KEY[issue.status])}`;

  if (host.issues.length === 0) {
    return (
      <span className="fs-xs" style={{ color: 'var(--success)' }}>
        {t('baseline.allPassedShort', { n: host.summary.total })}
      </span>
    );
  }

  return (
    <span className="baseline-chips">
      {shown.map((issue) => (
        <span
          key={issue.key}
          className={`baseline-chip is-${issue.status}`}
          title={describe(issue)}
        >
          <span className={`baseline-dot is-${issue.severity}`} aria-hidden="true" />
          {issue.label}
        </span>
      ))}
      {rest > 0 ? (
        <span
          className="baseline-chip is-more"
          title={host.issues.slice(max).map(describe).join('\n')}
        >
          {t('baseline.moreIssues', { n: rest })}
        </span>
      ) : null}
    </span>
  );
}

/* ---------------------------------------------------------------------------
   说明与加固策略：与检查分类同一种手风琴，默认收起
   --------------------------------------------------------------------------- */

function PolicySection({
  open,
  onToggle,
}: {
  open: boolean;
  onToggle: () => void;
}) {
  const t = useT();

  return (
    <section className={`bl-sec bl-sec-policy${open ? ' is-open' : ''}`} id="bl-policy">
      <button
        type="button"
        className="bl-sec-head is-toggle"
        aria-expanded={open}
        onClick={onToggle}
      >
        <span className="bl-sec-title">
          {t('baseline.policyTitle')}
        </span>
        <span className="bl-sec-note">{t('baseline.policySubtitle')}</span>
        <span className="bl-sec-chevron" aria-hidden="true">
          <IconChevronDown size={15} />
        </span>
      </button>

      {open ? (
        <div className="bl-policy">
          <div>
            <strong>{t('baseline.policyScopeLabel')}</strong>
            {t('baseline.policyScope')}
          </div>
          <div>
            <strong>{t('baseline.policyScoreLabel')}</strong>
            {t('baseline.policyScore')}
          </div>
          <div>
            <strong>{t('baseline.policyWriteLabel')}</strong>
            {t('baseline.policyWriteA')}
            <span className="mono">/etc/ssh/sshd_config.d/99-panel-baseline.conf</span>
            {t('baseline.policyWriteB')}
            <span className="mono">/etc/sysctl.d/99-panel-baseline.conf</span>
            {t('baseline.policyWriteC')}
            <span className="mono">/etc/login.defs</span>
            {t('baseline.policyWriteD')}
            <span className="mono">sshd -t</span>
            {t('baseline.policyWriteE')}
            <span className="mono">/proc</span>
            {t('baseline.policyWriteF')}
            <strong>{t('baseline.policyWriteG')}</strong>
            {t('baseline.policyWriteH')}
          </div>
          <div>
            <strong>{t('baseline.policyNoAutoLabel')}</strong>
            {t('baseline.policyNoAuto')}
          </div>
          <div>
            <strong>{t('baseline.policyAuditLabel')}</strong>
            {t('baseline.policyAuditA')}
            <span className="mono">baseline.read</span>
            {t('baseline.policyAuditB')}
            <span className="mono">baseline.fleet_read</span>
            {t('baseline.policyAuditC')}
            <span className="mono">baseline.fix</span>
            {t('baseline.policyAuditD')}
            <span className="mono">baseline.fix_all</span>
            {t('baseline.policyAuditE')}
          </div>
        </div>
      ) : null}
    </section>
  );
}

/* ---------------------------------------------------------------------------
   主组件
   --------------------------------------------------------------------------- */

export function SecurityBaseline() {
  const t = useT();
  const { hasPermission, isAdmin } = useAuth();
  const toast = useToast();
  const queryClient = useQueryClient();
  const canManage = hasPermission('baseline.manage');

  /*
    列表 / 详情这两层状态放进 URL（?host=<id>）。
    不能只存在组件 state 里：左侧菜单是 <NavLink>，点一个「当前已经在的那个
    路由」只会重渲染、不会重新挂载组件，state 原样保留 —— 于是从详情视图点
    「安全基线」菜单回不到总览。URL 一变，这里就自然回到列表。
  */
  const [searchParams, setSearchParams] = useSearchParams();
  /* 面板本机是否已导入 —— 本机默认不管控，未导入时选项里不出现、也不回落过去 */
  const localHostInfo = useLocalHost();
  const localUsable = isAdmin && localHostInfo.enabled;
  const hostParam = searchParams.get('host') ?? '';
  /*
    单机详情不预选任何主机。以前这里没有 ?host= 就回落到 'local'，于是普通用户
    一点「单机详情」页面就替他去查「面板本机」—— 本机默认不管控、也不在他能看的
    范围里，拿回来一条报错，看起来像页面坏了。现在「进了单机视图但还没选主机」
    用 ?view=host 表示（地址里不带 host），谁都没选就什么都不查。
  */
  const view: 'fleet' | 'host' =
    hostParam || searchParams.get('view') === 'host' ? 'host' : 'fleet';
  /** 空串 = 还没选主机；所有单机请求都要求它非空 */
  const hostId = hostParam;
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [busyAll, setBusyAll] = useState(false);
  /* 正在单机扫描的 host_id：让「扫描」按钮就地转圈，不阻塞其它主机 */
  const [scanningId, setScanningId] = useState<string | null>(null);
  /* 单机详情里检查清单的筛选与展开状态：默认只看待处理项，
     分类、展开全部、筛选共用这一份 */
  const [checkFilter, setCheckFilter] = useState<CheckFilter>('pending');
  const [openCats, setOpenCats] = useState<Record<string, boolean>>({});
  const [policyOpen, setPolicyOpen] = useState(false);

  /* 换一台主机就回到「看待处理、默认展开有问题的分类」：否则上一台的展开/筛选
     会套到新机器上 */
  useEffect(() => {
    setCheckFilter('pending');
    setOpenCats({});
    setPolicyOpen(false);
  }, [hostId]);

  const targetsQuery = useQuery({
    queryKey: ['baseline', 'targets'],
    queryFn: baselineApi.targets,
    staleTime: 300_000,
    retry: false,
  });

  const fleetQuery = useQuery({
    queryKey: ['baseline', 'fleet'],
    /*
    走 stale 通路：有上次的结果就先显示、真扫丢给后台（顶部会显示采集时间，
    重扫期间还有一句「正在重新体检」）。不带这个参数的话，进来就要干等一轮
    SSH 巡检 —— 每台主机一条连接、单条最坏 45 秒。
    不会因此看到过时数据：加固 / 纳管这类会改变结论的写操作都会清掉后端缓存，
    那些路径下这一步拿不到旧值、照样真扫；「重新体检」按钮走 fleet(true)。
  */
    queryFn: () => baselineApi.fleet(false, true),
    enabled: view === 'fleet',
    staleTime: SCAN_STALE_TIME,
    gcTime: SCAN_GC_TIME,
    retry: false,
  });

  /* 趋势（按小时桶）：与总览分开取 —— 它不参与「扫描中」状态，也不会因为
     重新体检而立刻过时（下一轮落库后失效即可）。 */
  const historyQuery = useQuery({
    queryKey: ['baseline', 'history'],
    queryFn: () => baselineApi.history('', 30),
    enabled: view === 'fleet',
    staleTime: 10 * 60_000,
    retry: false,
  });

  const hostQuery = useQuery({
    queryKey: ['baseline', 'host', hostId],
    queryFn: () => baselineApi.host(hostId),
    /* 没选主机就不发请求：空 id 会落到后端的「本机」兜底，等于又替用户选了一次 */
    enabled: view === 'host' && Boolean(hostId),
    staleTime: SCAN_STALE_TIME,
    gcTime: SCAN_GC_TIME,
    retry: false,
  });

  const hosts = targetsQuery.data?.hosts ?? [];
  const fleet = fleetQuery.data;
  const report = hostQuery.data;

  const hostOptions = useMemo(
    () =>
      hosts.map((host) => {
        const base = host.local
          ? `${t('baseline.localOption')}（${host.name}）`
          : host.name || host.address;
        /* 面板下发的受管主机对应一台虚拟机：带上 VMID，选择器就能按它搜索 */
        return {
          label: host.vmid != null ? `${base}（VMID ${host.vmid}）` : base,
          value: host.id,
        };
      }),
    [hosts, t],
  );

  /* 加固后让总览与详情一起失效：改动会同时影响两边的评分 */
  const refreshAll = async () => {
    await queryClient.invalidateQueries({ queryKey: ['baseline'] });
  };

  /** 进单机详情；不带 id = 只切到单机视图，具体主机交给用户自己选 */
  const openHost = (id?: string) =>
    id ? setSearchParams({ host: id }) : setSearchParams({ view: 'host' });
  const showFleet = () => setSearchParams({});

  /* 单机扫描：只体检这一台，再把总览拉一遍。
     总览的汇总口径（问题排序、KPI 合计）在服务端算，这里不重复实现一份 ——
     否则后端改了 compaction，前端那份副本会悄悄跑偏。 */
  const scanHost = async (id: string) => {
    setScanningId(id);
    try {
      const fresh = await queryClient.fetchQuery({
        queryKey: ['baseline', 'host', id],
        /* 点了「扫描」就必须真跑一遍。两头都要让开：前端这层写 staleTime: 0，
           后端那层传 refresh —— 单机报告后端也有短 TTL 缓存，只让开前端的话，
           按钮转一圈，拿回来的仍是后端缓存里那份。 */
        queryFn: () => baselineApi.host(id, true),
        staleTime: 0,
      });
      await queryClient.invalidateQueries({ queryKey: ['baseline', 'fleet'] });
      toast.success(
        t('baseline.scannedToast', { name: fresh.name || id }),
        fresh.ok
          ? t('baseline.scannedDetail', {
              score: fresh.score,
              grade: fresh.grade_label,
              fail: fresh.summary.fail,
              warn: fresh.summary.warn,
            })
          : fresh.error || t('baseline.hostUnreachable'),
      );
    } catch (err) {
      toast.error(t('baseline.scanFailed'), errorMessage(err));
    } finally {
      setScanningId(null);
    }
  };

  /*
    服务器清单的列：卡片视图已收掉，统一用行来横向比对分数与问题构成。
    排序状态在这里，实际排序在下面「先排整份、再切页」那一步做（分页之后再排
    就只排得动当前页）。
  */
  const [hostSort, setHostSort] = useState<SortState | null>(null);
  const hostColumns = useMemo<Array<Column<BaselineHostSummary>>>(
    () => [
      {
        key: 'name',
        header: t('baseline.colHost'),
        /* 列宽用百分比：让六列按比例铺满整行，而不是把剩余宽度全灌给
           「待处理」一列 —— 那样 chip 只占左半截，右侧空出一大片。 */
        width: '18%',
        sortable: true,
        sortValue: (host) => host.name || host.host_id,
        render: (host) => (
          <div className="vm-name-cell">
            <span className="fw-500">{host.name || host.host_id}</span>
            <span className="fs-xs text-muted mono">
              {host.local ? t('baseline.localPanelHost') : host.host || host.host_id}
            </span>
          </div>
        ),
      },
      {
        key: 'score',
        header: t('baseline.colScore'),
        width: '8%',
        align: 'center',
        sortable: true,
        /* 连不上的排最后：它的问题不是分数低，是没分数 */
        sortValue: (host) => (host.ok ? host.score : -1),
        render: (host) =>
          host.ok ? (
            <span className="baseline-list-score">{host.score}</span>
          ) : (
            <span className="text-muted">—</span>
          ),
      },
      {
        key: 'grade',
        header: t('baseline.colGrade'),
        width: '10%',
        align: 'center',
        sortable: true,
        sortValue: (host) => (host.ok ? host.grade : ''),
        render: (host) => (
          <Badge variant={GRADE_VARIANT[host.grade] ?? 'neutral'} size="sm">
            {host.ok ? host.grade_label : t('baseline.notScanned')}
          </Badge>
        ),
      },
      {
        key: 'counts',
        header: t('baseline.colCounts'),
        width: '18%',
        align: 'center',
        sortable: true,
        title: t('baseline.sortByFail'),
        sortValue: (host) => (host.ok ? host.summary.fail : -1),
        render: (host) => {
          /* 连不上不是「分数低」，这一列给个破折号，理由写在「待处理」列 ——
             两列各写一遍错误原文会重复占地方 */
          if (!host.ok) return <span className="fs-xs text-muted">—</span>;
          const { total, pass, warn, fail } = host.summary;
          const width = (value: number) => (total ? `${(value / total) * 100}%` : '0%');
          return (
            <span className="baseline-list-counts-wrap">
              <span className="baseline-list-counts mono fs-sm">
                <span className="is-pass">{pass}</span>
                <span className="is-sep"> / </span>
                <span className="is-warn">{warn}</span>
                <span className="is-sep"> / </span>
                <span className="is-fail">{fail}</span>
              </span>
              {total > 0 ? (
                <span className="baseline-list-bar" aria-hidden="true">
                  <span className="is-pass" style={{ width: width(pass) }} />
                  <span className="is-warn" style={{ width: width(warn) }} />
                  <span className="is-fail" style={{ width: width(fail) }} />
                </span>
              ) : null}
            </span>
          );
        },
      },
      {
        key: 'issues',
        header: t('baseline.colPending'),
        width: '36%',
        align: 'center',
        render: (host) => <HostFindings host={host} />,
      },
      {
        key: 'actions',
        header: '',
        width: '10%',
        align: 'right',
        locked: true,
        label: t('common.actions'),
        render: (host) => (
          /* 整行可点进详情（见下面 Table 的 onRowClick）：这一格得把事件挡住 ——
             点「扫描」不该顺带跳走；onKeyDown 同样要挡，否则焦点落在按钮上按 Enter
             时 keydown 冒泡到 <tr>，会「既扫描又跳转」。 */
          <span
            className="form-row"
            style={{ justifyContent: 'flex-end' }}
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => event.stopPropagation()}
          >
            <button
              type="button"
              className="baseline-host-scan"
              disabled={scanningId === host.host_id}
              title={t('baseline.scanOneTitle', { name: host.name || host.host_id })}
              onClick={() => void scanHost(host.host_id)}
            >
              {scanningId === host.host_id ? t('baseline.scanning') : t('baseline.scan')}
            </button>
          </span>
        ),
      },
    ],
    [openHost, scanHost, scanningId, t],
  );

  /* 排序 + 分页：两步的**顺序不能反** —— 前端分页是切片，先切再排的话，排的只是
     当前这一页（第 2 页里不合格项最多的那台永远排不到前面来，翻页时排序看着像
     坏了）。排序规则与表格内部共用同一个 sortRows。 */
  const sortedHosts = useMemo(
    () => sortRows(fleet?.hosts ?? [], hostColumns, hostSort),
    [fleet, hostColumns, hostSort],
  );
  const hostPage = usePaged(sortedHosts, 'baseline-fleet');

  const runFix = async (key: string, label: string) => {
    setBusyKey(key);
    try {
      const result = await baselineApi.fix(key, hostId);
      toast.success(t('baseline.fixDone', { label }), result.detail);
      await refreshAll();
    } catch (err) {
      toast.error(t('baseline.fixFailed'), errorMessage(err));
    } finally {
      setBusyKey(null);
    }
  };

  const runFixAll = async () => {
    setBusyAll(true);
    try {
      const result = await baselineApi.fixAll(hostId);
      if (result.failed) {
        toast.warning(
          t('baseline.fixPartial'),
          t('baseline.fixPartialDetail', {
            fixed: result.fixed,
            failed: result.failed,
          }),
        );
      } else if (result.fixed) {
        toast.success(
          t('baseline.fixedN', { fixed: result.fixed }),
          t('baseline.fixedNDetail'),
        );
      } else {
        toast.info(t('baseline.nothingToFix'), t('baseline.nothingToFixDetail'));
      }
      await refreshAll();
    } catch (err) {
      toast.error(t('baseline.fixAllFailed'), errorMessage(err));
    } finally {
      setBusyAll(false);
    }
  };

  /*
    「重新体检全部」不能走 refetch()：后端的这份报告有一层 2 分钟缓存，
    普通 GET 会直接吃缓存，点了等于没点。这里显式带 refresh=1 重跑一轮，
    再把结果写回查询缓存（写回同时把本地缓存标成刚更新，不会紧接着又请求一次）。
    单机详情没有那层缓存，照旧 refetch。
  */
  const [rescanningAll, setRescanningAll] = useState(false);
  /* 流式体检进度：{done, total}。total 为 0 表示还没收到 start 事件。 */
  const [scanProgress, setScanProgress] = useState({ done: 0, total: 0 });

  const rescanAll = async () => {
    setRescanningAll(true);
    setScanProgress({ done: 0, total: 0 });
    try {
      /* 流式（SSE）：每台跑完就写进查询缓存，页面边到边渲染 —— 不必等整轮
         跑完（一轮要 SSH 每台主机，主机多时几十秒）。跑完后端照样落库，
         所以切走再回来读到的仍是快照。 */
      await baselineApi.fleetStream((event) => {
        if (event.type === 'start') {
          setScanProgress({ done: 0, total: event.total });
          // 重新体检：先把上一轮结果清空，避免新旧混在一起
          queryClient.setQueryData<BaselineFleetReport>(
            ['baseline', 'fleet'],
            (prev) => (prev ? { ...prev, hosts: [] } : prev),
          );
        } else if (event.type === 'host') {
          setScanProgress((p) => ({ ...p, done: event.done }));
          queryClient.setQueryData<BaselineFleetReport>(
            ['baseline', 'fleet'],
            (prev) => upsertFleetHost(prev, event.host),
          );
        } else {
          queryClient.setQueryData<BaselineFleetReport>(['baseline', 'fleet'], {
            hosts: event.hosts,
            totals: event.totals,
            generated_at: event.generated_at,
          });
          toast.success(
            t('baseline.rescannedAll'),
            t('baseline.rescannedAllDetail', {
              hosts: event.totals.hosts,
              avg: event.totals.avg_score,
              time: formatDateTime(event.generated_at),
            }),
          );
          // 新一轮结果已落库：趋势图跟着刷新
          void queryClient.invalidateQueries({ queryKey: ['baseline', 'history'] });
        }
      });
    } catch (err) {
      toast.error(t('baseline.checkFailed'), errorMessage(err));
    } finally {
      setRescanningAll(false);
      setScanProgress({ done: 0, total: 0 });
    }
  };

  const busy = view === 'fleet' ? rescanningAll : hostQuery.isFetching;
  /* 没选主机时「重新体检」无从下手：refetch() 对 disabled 的查询也会真发请求，
     那就会带着空 id 去查本机 —— 与「等用户主动选」相违背，直接挡住 */
  const refetch = () =>
    view === 'fleet'
      ? void rescanAll()
      : hostId
        ? void hostQuery.refetch()
        : undefined;

  /* 待处理项：按严重度从高到低排（同档不合格优先）。副标题一直写着「按严重
     程度排序」，这里把这件事真正做掉 —— 高危项永远排在最前面。 */
  const pending = report
    ? report.checks
        .filter((c) => c.status === 'fail' || c.status === 'warn')
        .sort(
          (a, b) =>
            SEV_WEIGHT[b.severity] - SEV_WEIGHT[a.severity] ||
            (a.status === 'fail' ? -1 : 1) - (b.status === 'fail' ? -1 : 1),
        )
    : [];
  /* 待处理项按严重度分布：结论带右侧那三个数字，回答「风险主要落在哪一档」 */
  const severityCounts: Record<BaselineSeverity, number> = {
    high: 0,
    medium: 0,
    low: 0,
  };
  for (const item of pending) severityCounts[item.severity] += 1;

  /* 检查清单的筛选：计数直接写进标签，扫一眼就知道各结论各有几项 */
  const filterOptions: Array<{ label: string; value: CheckFilter }> = [
    {
      value: 'pending',
      label: t('baseline.count.pending', {
        n: (report?.summary.fail ?? 0) + (report?.summary.warn ?? 0),
      }),
    },
    { value: 'all', label: `${t('baseline.filter.all')} ${report?.summary.total ?? 0}` },
    {
      value: 'fail',
      label: t('baseline.count.fail', { n: report?.summary.fail ?? 0 }),
    },
    {
      value: 'warn',
      label: t('baseline.count.warn', { n: report?.summary.warn ?? 0 }),
    },
    {
      value: 'pass',
      label: t('baseline.count.pass', { n: report?.summary.pass ?? 0 }),
    },
  ];
  if ((report?.summary.unknown ?? 0) > 0) {
    filterOptions.push({
      value: 'unknown',
      label: t('baseline.count.unknown', { n: report?.summary.unknown ?? 0 }),
    });
  }

  const matchesFilter = (item: BaselineCheck) =>
    checkFilter === 'all'
      ? true
      : checkFilter === 'pending'
        ? item.status === 'fail' || item.status === 'warn'
        : item.status === checkFilter;

  /* 有问题的分类排前面：打开页面先看到最该处理的那一组，
     分类内的顺序仍然沿用后端给的检查顺序（筛选时再按严重度排）。 */
  const categoryRank = (category: BaselineCategory) =>
    category.checks.some((c) => c.status === 'fail')
      ? 0
      : category.checks.some((c) => c.status === 'warn')
        ? 1
        : 2;
  const visibleCategories = (report?.categories ?? [])
    .filter((category) => category.checks.some(matchesFilter))
    .sort((a, b) => categoryRank(a) - categoryRank(b));
  const allOpen =
    visibleCategories.length > 0 &&
    visibleCategories.every((category) => openCats[category.key]);

  /* 切到某个筛选时，把有命中的分类自动展开 —— 否则用户还要再点六下才能看到
     刚筛出来的那几项。切回「全部」时保持当前展开状态。 */
  useEffect(() => {
    if (checkFilter === 'all') return;
    const categories = report?.categories ?? [];
    setOpenCats((prev) => {
      const next = { ...prev };
      for (const category of categories) {
        if (
          category.checks.some((item) =>
            checkFilter === 'pending'
              ? item.status === 'fail' || item.status === 'warn'
              : item.status === checkFilter,
          )
        ) {
          next[category.key] = true;
        }
      }
      return next;
    });
  }, [checkFilter, report]);

  /* 全部达标时「待处理」是空视图，直接切回全部检查，别让人对着空列表 */
  useEffect(() => {
    if (!report?.ok) return;
    if (checkFilter === 'pending' && report.summary.fail + report.summary.warn === 0) {
      setCheckFilter('all');
    }
  }, [report, checkFilter]);

  const toggleCat = (key: string) =>
    setOpenCats((prev) => ({ ...prev, [key]: !prev[key] }));

  const setAllOpen = (next: boolean) => {
    const map: Record<string, boolean> = {};
    for (const category of report?.categories ?? []) map[category.key] = next;
    setOpenCats(map);
  };

  const openPolicy = () => {
    setPolicyOpen(true);
    requestAnimationFrame(() => {
      document
        .getElementById('bl-policy')
        ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  };

  return (
    <PageShell
      className="baseline-page"
      title={t('baseline.title')}
      subtitle={
        view === 'host' ? t('baseline.hostSubtitle') : t('baseline.subtitle')
      }
      /* 来源说明挂在副标题旁：总览与单机都渲染同一行，切换时页签不会上下跳 */
      subtitleExtra={<ManagedSourcesHint />}
    >
      {/* 面板本机默认不管控；未导入时提示一次（已导入 / 非管理员不渲染）。
          来源说明已挪到页头副标题旁，正文不再占行。 */}
      <LocalHostNotice />

      {/* ---- 视图切换是页签条；主机选择与动作走右侧，一条底线收口 ---- */}
      <TabBar
        ariaLabel={t('baseline.viewAria')}
        active={view}
        onChange={(next) => (next === 'fleet' ? showFleet() : openHost(hostParam))}
        items={[
          {
            key: 'fleet',
            label: t('baseline.fleetView'),
            icon: <IconGlobe size={14} />,
            /* 受管且启用的主机数：目标列表随页面一起加载，切到单机视图时也能
               立刻给出；总览的 totals 只在总览视图里才算 */
            count: hosts.filter((host) => host.enabled).length,
            hint: t('baseline.kpi.hosts'),
          },
          {
            key: 'host',
            label: t('baseline.hostView'),
            icon: <IconServer size={14} />,
            count:
              report && report.host_id === hostId
                ? report.summary.fail + report.summary.warn
                : '—',
            countTone:
              report &&
              report.host_id === hostId &&
              report.summary.fail + report.summary.warn > 0
                ? 'warning'
                : undefined,
            hint: t('baseline.tabPendingHint'),
          },
        ]}
        side={
          <>
            <div className="bl-toolbar-nav">
              {view === 'host' ? (
                <Select
                  aria-label={t('baseline.selectHostAria')}
                  value={hostId}
                  /* 未选中时显示占位项，而不是让下拉框停在第一台上（那样看起来像
                     已经选好了） */
                  placeholder={t('baseline.selectHostPlaceholder')}
                  onChange={(event) => openHost(event.target.value)}
                  options={
                    hostOptions.length
                      ? hostOptions
                      : /* 兜底只给「已导入本机」的管理员：本机默认不管控，未导入时点了必 409 */
                        localUsable
                        ? [{ label: t('baseline.localOption'), value: 'local' }]
                        : []
                  }
                  searchable
                />
              ) : null}
            </div>

            <div className="bl-toolbar-actions">
              {/* 体检出问题之后，最自然的下一步是「让 AI 帮我看看」——
                  带着当前主机跳过去，问题也一并预填好 */}
              {view === 'host' && hostId ? (
                <AskAiButton hostId={hostId} question={t('ai.askFromBaseline')} />
              ) : null}
              <Button
                size="sm"
                variant="ghost"
                icon={<IconRefresh size={14} />}
                loading={busy}
                disabled={view === 'host' && !hostId}
                title={
                  view === 'host' && !hostId ? t('baseline.noHostAction') : undefined
                }
                onClick={refetch}
              >
                {view === 'fleet' ? t('baseline.rescanAll') : t('baseline.rescan')}
              </Button>
            </div>
          </>
        }
      />

      {/* ================================================== 全平台总览 */}
      {view === 'fleet' ? (
        <>
          {fleetQuery.isError ? (
            <section className="bl-panel">
              <div className="bl-band">
                <ErrorState
                  title={t('baseline.checkFailed')}
                  message={errorMessage(fleetQuery.error)}
                  onRetry={() => void fleetQuery.refetch()}
                />
              </div>
            </section>
          ) : (
            /* 态势 + 趋势合在同一边框里：先看「整体怎么样」，再看「在变好还是变坏」 */
            <section className="bl-panel">
              <div className="bl-summary">
                <div className="bl-summary-lead">
                  <div className="bl-summary-title">
                    {fleet
                      ? t('baseline.fleetTotals', {
                          n: fleet.totals.hosts,
                          score: fleet.totals.avg_score,
                        })
                      : t('baseline.loadingFleet')}
                  </div>
                  <div className="bl-summary-note">
                    {fleet ? (
                      <>
                        <span>
                          {t('baseline.kpi.worst', {
                            worst: fleet.totals.worst_score,
                            healthy: fleet.totals.healthy,
                          })}
                        </span>
                        <span>
                          {t('baseline.checkedAt', {
                            time: formatDateTime(fleet.generated_at),
                          })}
                        </span>
                        {fleetQuery.isFetching ? (
                          <span>{t('baseline.rescanningShort')}</span>
                        ) : null}
                      </>
                    ) : null}
                  </div>
                </div>

                <div className="bl-metrics">
                  <div
                    className={`bl-metric ${fleet?.totals.fail ? 'is-danger' : ''}`}
                  >
                    <span className="bl-metric-value">{fleet?.totals.fail ?? '—'}</span>
                    <span className="bl-metric-label">{t('baseline.kpi.fail')}</span>
                  </div>
                  <div
                    className={`bl-metric ${fleet?.totals.warn ? 'is-warning' : ''}`}
                  >
                    <span className="bl-metric-value">{fleet?.totals.warn ?? '—'}</span>
                    <span className="bl-metric-label">{t('baseline.kpi.warn')}</span>
                  </div>
                  <div
                    className={`bl-metric ${fleet?.totals.fixable ? '' : 'is-success'}`}
                  >
                    <span className="bl-metric-value">
                      {fleet?.totals.fixable ?? '—'}
                    </span>
                    <span className="bl-metric-label">{t('baseline.kpi.fixable')}</span>
                  </div>
                  <div
                    className={`bl-metric ${
                      fleet?.totals.unreachable ? 'is-danger' : 'is-success'
                    }`}
                  >
                    <span className="bl-metric-value">
                      {fleet?.totals.unreachable ?? '—'}
                    </span>
                    <span className="bl-metric-label">
                      {t('baseline.kpi.unreachable')}
                    </span>
                  </div>
                </div>
              </div>

              <div className="bl-band bl-trend">
                <div className="bl-band-head">
                  <span className="bl-band-title">{t('trend.baselineTitle')}</span>
                  <span className="bl-band-note">
                    {t('trend.baselineSubtitle', { days: 30 })}
                  </span>
                  {/* 三条曲线不给图例就只能靠悬停猜：颜色与形状直接对应曲线上的一条 */}
                  <span className="bl-legend">
                    {BASELINE_TREND_SERIES.map((s) => (
                      <span key={s.key} className="bl-legend-item">
                        <i
                          className={s.type === 'area' ? 'is-area' : 'is-line'}
                          style={{ color: s.color }}
                          aria-hidden="true"
                        />
                        {t(s.labelKey)}
                      </span>
                    ))}
                  </span>
                </div>
                <TrendCard
                  bare
                  height={150}
                  title={t('trend.baselineTitle')}
                  trend={historyQuery.data}
                  series={BASELINE_TREND_SERIES}
                  loading={historyQuery.isLoading}
                  error={historyQuery.isError ? historyQuery.error : undefined}
                />
              </div>
            </section>
          )}

          <section className="bl-panel">
            <div className="bl-panel-head">
              <h2 className="bl-panel-title">
                {t('baseline.hostsTitlePlain')}
                {fleet ? <span className="bl-count">{fleet.hosts.length}</span> : null}
              </h2>
              <span className="bl-panel-note">{t('baseline.hostsSubtitle')}</span>
            </div>

            {fleetQuery.isLoading ? (
              <div className="bl-band">
                <p className="fs-sm text-muted" style={{ margin: 0 }}>
                  {t('baseline.scanningAll')}
                </p>
                <Table
                  caption={t('baseline.tableCaption')}
                  rows={[]}
                  columns={hostColumns}
                  rowKey={(host) => host.host_id}
                  loading
                  dense
                  sort={hostSort}
                  onSortChange={setHostSort}
                />
              </div>
            ) : fleet && fleet.hosts.length ? (
              <div className="bl-table">
                {/* 流式体检时逐台落位，进度只在这一行里说，不打断清单本身 */}
                {rescanningAll ? (
                  <div className="bl-band" style={{ paddingBottom: 0 }}>
                    <p className="fs-sm text-muted" style={{ margin: 0 }}>
                      {scanProgress.total
                        ? t('trend.rescanning', {
                            done: scanProgress.done,
                            total: scanProgress.total,
                          })
                        : t('baseline.scanningAll')}
                    </p>
                  </div>
                ) : null}
                {/* 整行可点：横向比对时先认出「是哪台」，再点进去看细节，
                    不必每行都去够最右边那颗按钮。行内的「扫描」自己挡掉了冒泡。 */}
                <Table
                  caption={t('baseline.tableCaption')}
                  rows={hostPage.rows}
                  columns={hostColumns}
                  rowKey={(host) => host.host_id}
                  dense
                  sort={hostSort}
                  onSortChange={setHostSort}
                  onRowClick={(host) => openHost(host.host_id)}
                  rowTitle={(host) =>
                    t('baseline.viewHostAria', { name: host.name || host.host_id })
                  }
                />
                <PagerBar pager={hostPage} />
              </div>
            ) : rescanningAll ? (
              <div className="bl-band">
                <p className="fs-sm text-muted" style={{ margin: 0 }}>
                  {scanProgress.total
                    ? t('trend.rescanning', {
                        done: scanProgress.done,
                        total: scanProgress.total,
                      })
                    : t('baseline.scanningAll')}
                </p>
              </div>
            ) : (
              <div className="bl-band">
                <EmptyState
                  title={t('baseline.emptyFleetTitle')}
                  description={t('baseline.emptyFleetDesc')}
                  icon={<IconServer size={26} />}
                />
              </div>
            )}
          </section>
        </>
      ) : null}

      {/* ================================================== 单机详情 */}
      {view === 'host' ? (
        <>
          {/* 还没选主机：明确说清楚现在什么都没有做，别让人以为看的是某台机器 */}
          {!hostId ? (
            <section className="bl-panel">
              <div className="bl-band">
                <EmptyState
                  title={t('baseline.noHostTitle')}
                  description={
                    hostOptions.length || targetsQuery.isLoading
                      ? t('baseline.noHostHint')
                      : t('baseline.noHostOptions')
                  }
                  icon={<IconServer size={26} />}
                />
              </div>
            </section>
          ) : null}

          {hostQuery.isError ? (
            <section className="bl-panel">
              <div className="bl-band">
                <ErrorState
                  title={t('baseline.checkFailed')}
                  message={errorMessage(hostQuery.error)}
                  onRetry={() => void hostQuery.refetch()}
                />
              </div>
            </section>
          ) : null}

          {hostQuery.isLoading ? (
            <section className="bl-panel bl-report is-skeleton" aria-busy="true">
              <span className="sr-only">{t('baseline.dataLoading')}</span>
              <div className="bl-report-head">
                <div className="bl-masthead">
                  <span className="bl-skel is-ring" />
                  <span className="bl-skel-lines">
                    <span className="bl-skel is-title" />
                    <span className="bl-skel is-text" />
                    <span className="bl-skel is-meta" />
                  </span>
                  <span className="bl-skel-lines is-side">
                    <span className="bl-skel is-meta" />
                    <span className="bl-skel is-meta" />
                  </span>
                </div>
              </div>
              <div className="bl-skel-rows" aria-hidden="true">
                {[0, 1, 2, 3].map((row) => (
                  <span key={row} className="bl-skel is-row" />
                ))}
              </div>
            </section>
          ) : null}

          {report ? (
            /* ---- 一张报告卡：抬头给结论，下面只有「检查明细」一节。
                    分类既是概览也是明细，点开就是实测值与加固入口，同一批
                    检查不再拆成三份各说一遍 ---- */
            <section className="bl-panel bl-report">
              <div className="bl-report-head">
                <div className="bl-masthead">
                  <div className="bl-masthead-score">
                    <span className="bl-masthead-label">{t('baseline.overall')}</span>
                    <ScoreRing
                      score={report.score}
                      grade={report.grade}
                      ok={report.ok}
                      size={112}
                      stroke={8}
                    />
                  </div>

                  <div className="bl-masthead-main">
                    <div className="bl-host-title">
                      {report.name || report.host_id}
                      {report.local ? (
                        <Badge variant="accent" size="sm">
                          {t('baseline.localPanelHost')}
                        </Badge>
                      ) : null}
                      {report.ok && !report.elevated ? (
                        <Badge
                          variant="neutral"
                          size="sm"
                          title={t('baseline.readonlyHostTitle')}
                        >
                          {t('baseline.readonlyScan')}
                        </Badge>
                      ) : null}
                    </div>

                    <p className="bl-host-conclusion">{conclusionOf(report, t)}</p>

                    {/* 环境信息是一行规格：标签 11px 灰、值 12px，字段之间只隔
                        一段留白，不铺成四块空着的宽格子 */}
                    <div className="bl-env">
                      <span className="bl-env-item">
                        <i className="bl-env-label">{t('baseline.metaHostname')}</i>
                        <span className="bl-env-value mono">
                          {report.host || report.host_id}
                        </span>
                      </span>
                      <span className="bl-env-item">
                        <i className="bl-env-label">{t('baseline.metaOs')}</i>
                        <span className="bl-env-value">
                          {report.os.distribution || '—'}
                        </span>
                      </span>
                      <span className="bl-env-item">
                        <i className="bl-env-label">{t('baseline.metaKernel')}</i>
                        <span className="bl-env-value mono">
                          {report.os.kernel || '—'}
                        </span>
                      </span>
                      <span className="bl-env-item">
                        <i className="bl-env-label">{t('baseline.metaPrivilege')}</i>
                        <span className="bl-env-value">
                          {privilegeLabel(report.privilege, t)}
                        </span>
                      </span>
                    </div>
                  </div>

                  {/* 风险分布 + 体检时间：都挂在「这次体检的结论」上 */}
                  <div className="bl-masthead-side">
                    {report.ok ? (
                      <div className="bl-risk-group">
                        <span className="bl-side-label">{t('baseline.riskTitle')}</span>
                        <div className="bl-risk" aria-label={t('baseline.riskAria')}>
                          {(['high', 'medium', 'low'] as const).map((sev) => (
                            <div
                              key={sev}
                              className={`bl-risk-item is-${sev} ${
                                severityCounts[sev] ? 'has-value' : ''
                              }`}
                            >
                              <span className="bl-risk-value">{severityCounts[sev]}</span>
                              <span className="bl-risk-label">{t(SEV_META[sev])}</span>
                            </div>
                          ))}
                        </div>
                      </div>
                    ) : null}
                    {report.ok &&
                    canManage &&
                    report.elevated &&
                    report.summary.auto_fixable > 0 ? (
                      <Button
                        size="md"
                        variant="primary"
                        className="bl-masthead-cta"
                        icon={<IconShield size={14} />}
                        loading={busyAll}
                        onClick={() => void runFixAll()}
                        title={t('baseline.fixAllTitle')}
                      >
                        {t('baseline.fixAll', { n: report.summary.auto_fixable })}
                      </Button>
                    ) : null}
                    <div className="bl-masthead-meta">
                      <span className="bl-host-time">
                        {t('baseline.checkedAt', {
                          time: formatDateTime(report.checked_at),
                        })}
                        {hostQuery.isFetching ? ` · ${t('baseline.rescanningShort')}` : ''}
                      </span>
                    </div>
                  </div>
                </div>

                {report.ok ? (
                  <StatStrip summary={report.summary} onPolicy={openPolicy} />
                ) : null}

                {/* ---- 不可达 / 只读提示：结论的一部分，贴着评分带 ---- */}
                {!report.ok ? (
                  <div className="bl-report-notice">
                    <Notice
                      tone="danger"
                      title={t('baseline.unreachableTitle')}
                      icon={<IconAlert size={16} />}
                    >
                      {report.error || t('baseline.cannotConnectShort')}
                      {t('baseline.unreachableTail')}
                    </Notice>
                  </div>
                ) : null}

                {report.ok && !report.elevated ? (
                  <div className="bl-report-notice">
                    <Notice
                      tone="warning"
                      title={t('baseline.readonlyTitle')}
                      icon={<IconInfo size={16} />}
                    >
                      {report.local
                        ? t('baseline.readonlyLocal')
                        : t('baseline.readonlyRemote')}
                    </Notice>
                  </div>
                ) : null}
              </div>

              {/* ---- 检查明细：唯一一份检查列表。默认只看待处理项，
                      分类自动展开；切到「全部」就是逐项对照的参考手册 ---- */}
              {report.ok ? (
                <section className="bl-sec" aria-labelledby="bl-results-title">
                  <div className="bl-sec-head">
                    <h2 className="bl-sec-title" id="bl-results-title">
                      {t('baseline.resultsTitle')}
                    </h2>
                    <span className="bl-sec-note">
                      {t('baseline.resultsNote', {
                        total: report.summary.total,
                        n: pending.length,
                      })}
                    </span>
                  </div>

                  {pending.length === 0 ? (
                    <Notice
                      tone="success"
                      title={t('baseline.allPassTitle')}
                      icon={<IconCheck size={16} />}
                    >
                      {t('baseline.allPassBody', { n: report.summary.total })}
                    </Notice>
                  ) : null}

                  <div className="bl-filter">
                    <SegmentedControl
                      value={checkFilter}
                      onChange={setCheckFilter}
                      ariaLabel={t('baseline.filterAria')}
                      options={filterOptions}
                    />
                    <button
                      type="button"
                      className="bl-link-btn bl-filter-tool"
                      onClick={() => setAllOpen(!allOpen)}
                    >
                      {allOpen ? t('baseline.collapseAll') : t('baseline.expandAll')}
                    </button>
                  </div>

                  {visibleCategories.some((category) => openCats[category.key]) ? (
                    <div className="bl-check-head" aria-hidden="true">
                      <span />
                      <span>{t('baseline.colCheckItem')}</span>
                      <span>{t('baseline.colActual')}</span>
                      <span>{t('baseline.colExpected')}</span>
                      <span>{t('baseline.colVerdict')}</span>
                    </div>
                  ) : null}

                  <div className="bl-acc-list">
                    {visibleCategories.map((category) => (
                      <CategoryRow
                        key={category.key}
                        category={category}
                        open={Boolean(openCats[category.key])}
                        onToggle={() => toggleCat(category.key)}
                        filter={checkFilter}
                        canFix={canManage}
                        elevated={report.elevated}
                        busyKey={busyKey}
                        onFix={(key, label) => void runFix(key, label)}
                      />
                    ))}
                    {visibleCategories.length === 0 ? (
                      <p className="fs-sm text-muted" style={{ margin: 0 }}>
                        {t('baseline.noFilterMatch')}
                      </p>
                    ) : null}
                  </div>
                </section>
              ) : null}

              <PolicySection
                open={policyOpen}
                onToggle={() => setPolicyOpen((value) => !value)}
              />
            </section>
          ) : null}
        </>
      ) : null}
    </PageShell>
  );
}

/* ---------------------------------------------------------------------------
   一句话结论
   --------------------------------------------------------------------------- */

function conclusionOf(report: BaselineReport, t: TFunc): string {
  if (!report.ok) {
    return t('baseline.conclusionUnreachable');
  }
  const { fail, warn, total } = report.summary;
  if (!fail && !warn) {
    return t('baseline.conclusionAllPass', { total });
  }
  if (fail) {
    return t('baseline.conclusionFails', { fail, warn });
  }
  return t('baseline.conclusionWarns', { warn });
}
