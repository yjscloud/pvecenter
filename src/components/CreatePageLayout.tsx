/* ==========================================================================
   pvecenter — 创建页骨架（虚拟机 / 容器共用）
   --------------------------------------------------------------------------

   创建虚拟机、创建容器都是「一次填一整张单子」的流程，原先盖在列表上的弹窗
   装不下这么多分区：用户要来回翻步骤，确认页又看不到前面填了什么。这里把它
   摊成一张独立页面，沿用控制台式的两栏结构：

       页头（返回 + 标题 + 一句话说明）
       左栏：一整张连续纸面（分区标题 + 分隔线）
       右栏：配置清单 / 快速部署说明（随表单实时更新）+ 创建、取消

   不放吸顶分区导航：创建页本身就是一屏从上到下填的单子，一条吸顶导航会一直
   压着首屏，而两个模式的分区并不一样，切模式还要整条换掉。步骤改用页头里一条
   不吸顶的单行轨迹（CreateFlowTrail）：一屏内交代「这张单子有几段、现在在第几
   段」，滚走了就让它滚走，不抢正文的地方。

   右侧清单在窄屏下移到正文末尾，并由底部一条固定的操作条兜住「创建」按钮 ——
   长表单滚到底之前点不到按钮是很常见的一类挫败感。
   ========================================================================== */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { IconAlert, IconCheck, IconChevronLeft } from './Icons';
/* 创建页专属样式：只在进入 /vms/new、/lxc/new 时随页面加载，
   不占首屏 CSS 预算（见 styles/create-page.css 的文件头） */
import '../styles/create-page.css';

/**
 * 右栏的两个挂载点：清单区与操作区。
 *
 * 快速部署的额度/规格摘要和创建按钮由 QuickDeployForm 自己算、自己渲染，
 * 但它们要显示在右栏 —— 把节点通过 context 暴露给子树，表单用 portal 把
 * 内容送进来，就不必把 quantity / spec / 额度那一整套状态提升到页面层。
 * 状态为 null 的那一帧（ref 还没挂上）不渲染任何东西，随后立即重渲染。
 */
export interface CreateAsideSlots {
  summary: HTMLElement | null;
  actions: HTMLElement | null;
}

const CreateAsideSlotsContext = createContext<CreateAsideSlots>({
  summary: null,
  actions: null,
});

export function useCreateAsideSlots(): CreateAsideSlots {
  return useContext(CreateAsideSlotsContext);
}

export interface CreatePageShellProps {
  /** 页头左侧图标 */
  icon: ReactNode;
  title: string;
  description: string;
  /** 返回列表 */
  backLabel: string;
  onBack: () => void;
  /**
   * 创建类型开关（虚拟机 / 容器）。摆在标题右侧：类型是这页的上下文，
   * 不用每张模式卡都重复一遍「这是虚拟机还是容器」。
   */
  kindSwitch?: ReactNode;
  /** 「部署模式」这一组的标题（快速 / 自定义） */
  modeLabel: string;
  /** 快速 / 自定义这类模式开关 */
  modeSwitch: ReactNode;
  /** 「部署路径」这一组的标题；不传 flow 时右侧整块不渲染 */
  flowLabel?: string;
  /** 路径标题右侧的计数徽标（如「4 段」） */
  flowMeta?: ReactNode;
  /** 模式右侧的流程轨迹（CreateFlowTrail）：分几段、当前在哪段 */
  flow?: ReactNode;
  /** 右栏卡片标题（配置清单） */
  summaryTitle: string;
  /** 标题右侧的小徽标（虚拟机 / 容器） */
  summaryBadge?: ReactNode;
  /** 右栏清单内容；快速部署把摘要 portal 进挂载点，这里可以不传 */
  summary?: ReactNode;
  /** 清单下方的提示 / 校验汇总 */
  summaryFoot?: ReactNode;
  /** 取消 / 创建按钮。快速部署模式自带按钮，这里可以不传 */
  actions?: ReactNode;
  children: ReactNode;
}

export function CreatePageShell({
  icon,
  title,
  description,
  backLabel,
  onBack,
  kindSwitch,
  modeLabel,
  modeSwitch,
  flowLabel,
  flowMeta,
  flow,
  summaryTitle,
  summaryBadge,
  summary,
  summaryFoot,
  actions,
  children,
}: CreatePageShellProps) {
  const [summarySlot, setSummarySlot] = useState<HTMLDivElement | null>(null);
  const [actionsSlot, setActionsSlot] = useState<HTMLDivElement | null>(null);
  const slots = useMemo<CreateAsideSlots>(
    () => ({ summary: summarySlot, actions: actionsSlot }),
    [summarySlot, actionsSlot],
  );

  return (
    <CreateAsideSlotsContext.Provider value={slots}>
    <div
      className={`page create-page${actions ? ' has-page-actions' : ''}`}
    >
      <header className="create-page-head">
        <button type="button" className="create-back" onClick={onBack}>
          <IconChevronLeft size={14} />
          {backLabel}
        </button>

        {/* 选择区一张卡：左边选「怎么部署」，右边是这条路要走的几段。
            原先模式卡只有 560px 宽，右侧整片空着；现在信息分区各占一边，
            页头的宽度与下面的纸面对齐。 */}
        <div className="create-head-panel">
          <div className="create-head-intro">
            <span className="create-head-icon" aria-hidden="true">
              {icon}
            </span>
            <div className="create-head-text">
              <h1 className="create-head-title">{title}</h1>
              <p className="create-head-desc">{description}</p>
            </div>
            {kindSwitch ? (
              <div className="create-head-kind">{kindSwitch}</div>
            ) : null}
          </div>

          <div className={`create-head-body${flow ? '' : ' is-solo'}`}>
            <div className="create-choice">
              <div className="create-choice-head">
                <h2 className="create-choice-title">{modeLabel}</h2>
              </div>
              {modeSwitch}
            </div>

            {flow ? (
              <div className="create-path">
                <div className="create-path-head">
                  <h2 className="create-path-title">{flowLabel}</h2>
                  {flowMeta ? (
                    <span className="create-path-meta">{flowMeta}</span>
                  ) : null}
                </div>
                {flow}
              </div>
            ) : null}
          </div>
        </div>
      </header>

      <div className="create-page-grid">
        <div className="create-page-main">{children}</div>

        <aside className="create-page-aside">
          <div className="create-summary-card">
            <div className="create-summary-head">
              <span className="create-summary-title">{summaryTitle}</span>
              {summaryBadge ? (
                <span className="create-summary-badge">{summaryBadge}</span>
              ) : null}
            </div>
            <div className="create-summary-scroll">
              <div ref={setSummarySlot} className="create-aside-slot" />
              {summary}
            </div>
            {summaryFoot ? <div className="create-summary-foot">{summaryFoot}</div> : null}
            {/* 快速部署的创建按钮也由表单 portal 进来；空的时候不占位置 */}
            <div ref={setActionsSlot} className="create-summary-actions">
              {actions}
            </div>
          </div>
        </aside>
      </div>

      {/* 窄屏：清单在正文末尾，创建按钮单独钉在底部，滚到哪儿都点得到。
          与右栏是同一份按钮（同一次渲染的 ReactNode），不额外维护两套状态。 */}
      {actions ? <div className="create-page-mobile-actions">{actions}</div> : null}
    </div>
    </CreateAsideSlotsContext.Provider>
  );
}

/** 分区卡片顶部：序号 + 标题 + 一句话说明（右侧可带操作） */
export function CreateSectionHead({
  index,
  title,
  desc,
  actions,
}: {
  index: number;
  title: string;
  desc?: string;
  /** 右侧操作，如「添加网卡」；与标题同一行，放不下时整体折到下一行 */
  actions?: ReactNode;
}) {
  return (
    <div className="create-section-head">
      <span className="create-section-index" aria-hidden="true">
        {String(index).padStart(2, '0')}
      </span>
      <div className="create-section-heading">
        <h2 className="create-section-title">{title}</h2>
        {desc ? <p className="create-section-desc">{desc}</p> : null}
      </div>
      {actions ? <div className="create-section-actions">{actions}</div> : null}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   创建类型：虚拟机 / 容器
   ---------------------------------------------------------------------------
   分段控件而不是两张卡：类型是这页的上下文（标题、图标、右栏徽标都在说同一件
   事），真正要做的选择是下面的模式。做成小开关，一眼看清「现在在创建什么」，
   也能直接跳到另一种类型的创建页，不必退回列表再点一次。
   --------------------------------------------------------------------------- */

export interface CreateKindOption<V extends string> {
  value: V;
  label: string;
  /** 技术标识（QEMU / LXC），小字等宽体，帮老手确认底座 */
  tag?: string;
  icon: ReactNode;
  /** 无该类型的创建权限时置灰，原因写在 title 上 */
  disabled?: boolean;
  disabledHint?: string;
}

export function CreateKindTabs<V extends string>({
  label,
  value,
  options,
  onChange,
  ariaLabel,
}: {
  label: string;
  value: V;
  options: ReadonlyArray<CreateKindOption<V>>;
  onChange: (value: V) => void;
  ariaLabel: string;
}) {
  return (
    <div className="create-kind" role="group" aria-label={ariaLabel}>
      <span className="create-kind-label">{label}</span>
      <div className="create-kind-tabs">
        {options.map((option) => {
          const active = option.value === value;
          return (
            <button
              key={option.value}
              type="button"
              aria-pressed={active}
              disabled={option.disabled}
              title={option.disabled ? option.disabledHint : undefined}
              className={`create-kind-tab${active ? ' is-active' : ''}`}
              onClick={() => {
                if (active) return;
                onChange(option.value);
              }}
            >
              <span className="create-kind-tab-icon" aria-hidden="true">
                {option.icon}
              </span>
              <span className="create-kind-tab-label">{option.label}</span>
              {option.tag ? (
                <span className="create-kind-tab-tag">{option.tag}</span>
              ) : null}
            </button>
          );
        })}
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------------------
   部署模式：两张卡
   ---------------------------------------------------------------------------
   两种模式差的不是「顺序」，而是整条流程（快速是选规格，自定义是逐项填）。
   两张并排的卡各自说清「适合什么、要做什么」：标题 + 一句说明 + 三条要点，
   选中的那张描边点亮、图标块填成品牌蓝、右上角打勾。
   --------------------------------------------------------------------------- */

export interface CreateModeOption<V extends string> {
  value: V;
  label: string;
  desc: string;
  /** 角标，如「推荐」 */
  badge?: string;
  /** 卡头图标 */
  icon?: ReactNode;
  /** 卡底要点（3 条以内，短词，便于扫读） */
  points?: ReadonlyArray<string>;
}

export function CreateModeCards<V extends string>({
  value,
  options,
  onChange,
  ariaLabel,
}: {
  value: V;
  options: ReadonlyArray<CreateModeOption<V>>;
  onChange: (value: V) => void;
  ariaLabel: string;
}) {
  return (
    <div className="create-mode-cards" role="group" aria-label={ariaLabel}>
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            className={`create-mode-card${active ? ' is-active' : ''}`}
            onClick={() => onChange(option.value)}
          >
            <span className="create-mode-top">
              {option.icon ? (
                <span className="create-mode-icon" aria-hidden="true">
                  {option.icon}
                </span>
              ) : null}
              <span className="create-mode-body">
                <span className="create-mode-title">
                  {option.label}
                  {option.badge ? (
                    <span className="create-mode-badge">{option.badge}</span>
                  ) : null}
                </span>
                <span className="create-mode-desc">{option.desc}</span>
              </span>
              <span className="create-mode-radio" aria-hidden="true">
                {active ? <IconCheck size={10} /> : null}
              </span>
            </span>
            {option.points?.length ? (
              <span className="create-mode-points">
                {option.points.map((point) => (
                  <span key={point} className="create-mode-point">
                    {point}
                  </span>
                ))}
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}

/* ---------------------------------------------------------------------------
   模式切换：同一批字段怎么带过去
   ---------------------------------------------------------------------------
   快速部署与自定义部署是两个组件，状态各自持有。名称、标签、目标 PVE、区域、
   节点这五项在两边含义完全相同 —— 也正是最先填、最不想重打的东西。两个向导
   在切换时用这个结构互传，不必把整份表单状态提升到页面层。
   --------------------------------------------------------------------------- */

export interface CreateModeDraft {
  name: string;
  tags: string;
  /** 目标 PVE 连接 id，'' = 面板当前连接 */
  targetConn: string;
  /** 区域 / 机房标签，'' = 不筛选 */
  region: string;
  node: string;
}

export const EMPTY_MODE_DRAFT: CreateModeDraft = {
  name: '',
  tags: '',
  targetConn: '',
  region: '',
  node: '',
};

const DRAFT_KEYS = Object.keys(EMPTY_MODE_DRAFT) as (keyof CreateModeDraft)[];

/**
 * 把一边的草稿并入另一边的现有值：**那边填了就以那边为准，没填就保留这边**。
 *
 * 用户刚在源表单里改完就切了过来，源表单才是「最新意图」；但它为空的字段不该
 * 把目标表单里已有的值抹掉（那些是目标这边自己填的）。所以只搬非空值，空值一律
 * 让位。目标里已经有同值的也不算「带入」——提示里报的是真正发生变化的那几项。
 *
 * 返回实际带过去的项数：0 项时切换提示换一句普通的话，免得出现「已保留 0 项」。
 */
export function mergeDraft(
  draft: CreateModeDraft | null | undefined,
  target: CreateModeDraft,
): { next: CreateModeDraft; carried: number } {
  const next = { ...target };
  let carried = 0;
  if (!draft) return { next, carried };
  for (const key of DRAFT_KEYS) {
    const value = draft[key];
    if (!value || value === target[key]) continue;
    next[key] = value;
    carried += 1;
  }
  return { next, carried };
}

/** 草稿里已经填了几项（切换时用来报「带过去几项」） */
export function filledDraftCount(draft: CreateModeDraft): number {
  return DRAFT_KEYS.filter((key) => Boolean(draft[key])).length;
}

/**
 * 模式下方的行内提示：几秒后自己消失。
 *
 * 每次调用都生成一个新对象再存，所以「同一句话连点两次切换」也会重新计时 ——
 * 只存字符串时两次内容相同，state 不变，第二次的计时器根本不会挂上。
 */
export function useTransientNote(
  ttl = 6000,
): [string | null, (note: string | null) => void] {
  const [note, setNote] = useState<{ text: string; at: number } | null>(null);

  useEffect(() => {
    if (!note) return;
    const timer = window.setTimeout(() => setNote(null), ttl);
    return () => window.clearTimeout(timer);
  }, [note, ttl]);

  const notify = useCallback(
    (text: string | null) => setNote(text ? { text, at: Date.now() } : null),
    [],
  );

  return [note?.text ?? null, notify];
}

/** 模式卡下方的一行提示（切换后「已带入 N 项」） */
export function CreateModeNote({ note }: { note: string | null }) {
  if (!note) return null;
  return (
    <p className="create-mode-note" role="status">
      <IconCheck size={12} aria-hidden="true" />
      <span>{note}</span>
    </p>
  );
}

/* ---------------------------------------------------------------------------
   流程轨迹：这张单子分几段、现在在第几段
   ---------------------------------------------------------------------------
   不吸顶、不占正文：只在页头里占一行，点一下跳到对应分区。滚动位置由
   useCreateSectionTracker 跟着滚，当前段高亮成品牌蓝药丸 —— 长表单里
   「我填到哪了」比「标题写了什么」更容易丢失。
   --------------------------------------------------------------------------- */

export interface CreateFlowStep {
  id: string;
  label: string;
}

export function CreateFlowTrail({
  steps,
  activeId,
  onJump,
  ariaLabel,
}: {
  steps: ReadonlyArray<CreateFlowStep>;
  activeId?: string;
  onJump: (id: string) => void;
  ariaLabel: string;
}) {
  return (
    <nav className="create-flow" aria-label={ariaLabel}>
      <ol className="create-flow-list">
        {steps.map((step, index) => {
          const current = step.id === activeId;
          return (
            <li key={step.id} className="create-flow-item">
              <button
                type="button"
                className={`create-flow-step${current ? ' is-current' : ''}`}
                aria-current={current ? 'step' : undefined}
                onClick={() => onJump(step.id)}
              >
                <span className="create-flow-index" aria-hidden="true">
                  {String(index + 1).padStart(2, '0')}
                </span>
                <span className="create-flow-label">{step.label}</span>
              </button>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}

/** 分区顶边越过这条线就算「进入」（页头 + 一点余量） */
const FLOW_ENTER_OFFSET = 160;

/**
 * 跟踪当前滚到哪个分区，返回分区 id。
 *
 * 用 IntersectionObserver 也能做，但这里的分区高度差很大（初始化分区可能只有
 * 半屏），阈值不好统一；直接量各分区顶边、取最后一个越过参考线的，滚动时
 * 只读一次布局，结果也更贴近「眼睛看到的位置」。
 */
export function useCreateSectionTracker(ids: readonly string[]): string | undefined {
  /* 依赖用 id 串：调用方每次渲染都会 map 出新数组，用数组会让监听器反复重装 */
  const key = ids.join('|');
  const [active, setActive] = useState<string | undefined>(ids[0]);

  useEffect(() => {
    const list = key ? key.split('|') : [];
    if (list.length === 0) return;
    let frame = 0;

    const measure = () => {
      frame = 0;
      let current = list[0];
      for (const id of list) {
        const el = document.getElementById(id);
        if (el && el.getBoundingClientRect().top <= FLOW_ENTER_OFFSET) {
          current = id;
        }
      }
      setActive(current);
    };

    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(measure);
    };

    measure();
    /* 滚动事件不冒泡，但在 document 的捕获阶段能收到任意滚动容器的滚动 */
    document.addEventListener('scroll', schedule, true);
    window.addEventListener('resize', schedule);
    return () => {
      document.removeEventListener('scroll', schedule, true);
      window.removeEventListener('resize', schedule);
      if (frame) cancelAnimationFrame(frame);
    };
  }, [key]);

  return active;
}

/** 把第一处标红的字段带到眼前：校验失败与「定位到第一处问题」共用 */
export function scrollToFirstError() {
  document
    .querySelector<HTMLElement>('.create-page .field-error')
    ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

/* ---------------------------------------------------------------------------
   校验汇总：右栏清单底部
   ---------------------------------------------------------------------------
   没错误时只是那句「创建后作为后台任务执行」的常规说明；有错误时换成红条、
   数量，并给一个直接跳过去的按钮 —— 错误分散在整张长单里，只说「有 N 处」
   等于让用户从第一段开始翻。
   --------------------------------------------------------------------------- */

export function CreateValidationSummary({
  count,
  message,
  hint,
  jumpLabel,
  onJump,
}: {
  count: number;
  message: string;
  hint: ReactNode;
  jumpLabel: string;
  onJump: () => void;
}) {
  if (count <= 0) return <>{hint}</>;
  return (
    <div className="create-error-banner" role="alert">
      <IconAlert size={13} />
      <span>{message}</span>
      <button type="button" className="create-check-jump" onClick={onJump}>
        {jumpLabel}
      </button>
    </div>
  );
}
