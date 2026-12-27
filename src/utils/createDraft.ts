/* ==========================================================================
   pvecenter — 创建页草稿（只在「去准备模板」这一趟往返里活着）
   --------------------------------------------------------------------------
   创建虚拟机 / 容器时如果一张模板都没有，唯一能往下走的一步是去「模板」页
   准备一张。而创建页整张单子（名称、位置、规格、网络……）只活在组件 state 里，
   一离开就没了 —— 用户好不容易挑好的规格，回来要重填一遍，第二次就没人愿意
   再走这条路了。

   所以离开前把表单存成一份草稿，回来时（`?resume=1`）原样落回表单：

     · **按类型各存一份**（qemu / lxc）：两个创建页可能前后脚开在同一趟里，
       合在一起会互相覆盖；
     · **只存本次会话**（sessionStorage）：它不是「跨天记住我填过什么」，
       而是「这一趟别丢」；关掉标签页就该忘掉；
     · **密码不落盘**：快照由调用方组装，两个向导都剔除了密码字段；
     · **30 分钟不用就作废**：久到用户已经忘了这回事的草稿，恢复出来更像惊吓。

   调用方传进来的 payload 是不透明的（每个向导自己的表单形状），这里只负责
   存取与校验外壳 —— 跨版本不保证兼容，读到形状不对就当没有。
   ========================================================================== */

export type CreateDraftKind = 'qemu' | 'lxc';
export type CreateDraftMode = 'quick' | 'custom';

export interface CreateDraft<T = unknown> {
  mode: CreateDraftMode;
  payload: T;
}

/**
 * 「自定义配置」向导的草稿外壳：整张表单 + 落点。
 *
 * 连接与区域不属于表单 state，但它们决定节点清单 —— 不一起存，回来时可能落到
 * 另一套 PVE 上，草稿里的节点名在那台主机上根本不存在。
 */
export interface CustomCreateDraft {
  form: unknown;
  targetConn: string;
  region: string;
}

/** 读自定义配置的草稿外壳：形状不对就当没有（旧版本 / 手改过的存储） */
export function readCustomDraft(payload: unknown): CustomCreateDraft | null {
  if (!payload || typeof payload !== 'object') return null;
  const raw = payload as Record<string, unknown>;
  if (!raw.form || typeof raw.form !== 'object') return null;
  return {
    form: raw.form,
    targetConn: typeof raw.targetConn === 'string' ? raw.targetConn : '',
    region: typeof raw.region === 'string' ? raw.region : '',
  };
}

const KEY_PREFIX = 'pve_create_draft:';
const VERSION = 1;
/** 草稿有效期：一次「去准备模板」的往返够用了 */
const TTL = 30 * 60_000;

interface Envelope {
  v: number;
  at: number;
  mode: CreateDraftMode;
  payload: unknown;
}

/** 存草稿。存不下（隐私模式 / 配额满）就当没存：这是增强，不该让创建页报错 */
export function saveCreateDraft(
  kind: CreateDraftKind,
  mode: CreateDraftMode,
  payload: unknown,
): void {
  /* 新草稿立刻让上一次「读」的缓存失效：同一趟里再出去一次，该读到新的 */
  takenCache.delete(kind);
  const envelope: Envelope = { v: VERSION, at: Date.now(), mode, payload };
  try {
    sessionStorage.setItem(KEY_PREFIX + kind, JSON.stringify(envelope));
  } catch {
    /* 忽略 */
  }
}

/**
 * 已取出的草稿。
 *
 * 取草稿发生在 `useState` 的初值函数里 —— 开发模式下 StrictMode 会把同一个
 * 挂载点渲染两遍，初值函数也就跑两遍；如果第二遍因为「第一遍已经删掉了」而
 * 读到 null，恢复出来的表单一闪就没了。这里把刚读到的那一份记一小会儿，
 * 让同一轮里的重复读取拿到同一个结果；下一次任务开始前就丢掉，不改变
 * 「读完即删、一次只服务一趟」的语义。
 */
const takenCache = new Map<CreateDraftKind, CreateDraft<unknown>>();

/**
 * 取草稿：**读完即删**。
 *
 * 一份草稿只服务一次返回：用户回到创建页之后又在表单里改了什么，那才是最新的
 * 意图；留着旧草稿，下一次刷新或再进来一次就会把它盖回去。
 */
export function takeCreateDraft<T = unknown>(
  kind: CreateDraftKind,
): CreateDraft<T> | null {
  const cached = takenCache.get(kind);
  if (cached) return cached as CreateDraft<T>;
  const key = KEY_PREFIX + kind;
  let raw: string | null = null;
  try {
    raw = sessionStorage.getItem(key);
    sessionStorage.removeItem(key);
  } catch {
    return null;
  }
  if (!raw) return null;
  let draft: CreateDraft<unknown> | null = null;
  try {
    const parsed = JSON.parse(raw) as Partial<Envelope> | null;
    if (
      parsed &&
      parsed.v === VERSION &&
      typeof parsed.at === 'number' &&
      Date.now() - parsed.at <= TTL &&
      (parsed.mode === 'quick' || parsed.mode === 'custom') &&
      typeof parsed.payload === 'object' &&
      parsed.payload !== null
    ) {
      draft = { mode: parsed.mode, payload: parsed.payload };
    }
  } catch {
    /* 形状不对就当没有 */
  }
  if (!draft) return null;
  takenCache.set(kind, draft);
  queueMicrotask(() => {
    if (takenCache.get(kind) === draft) takenCache.delete(kind);
  });
  return draft as CreateDraft<T>;
}

/**
 * 创建页的返回落点：去掉地址里的 `resume` 标记。
 *
 * 「去准备模板」是从带着 `resume=1` 的地址再出去的（用户可能连着来回两趟），
 * 回来时再叠一个 `resume=1` 只会越积越长。
 */
export function createReturnPath(pathname: string, search: string): string {
  const params = new URLSearchParams(search);
  params.delete('resume');
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

/** 去模板页准备镜像：带上返回地址与对应的类型标签页 */
export function templatesPath(from: string, kind: CreateDraftKind): string {
  const params = new URLSearchParams({ from, tab: kind });
  return `/templates?${params.toString()}`;
}

export interface ResumeExtra {
  /** 刚准备好的模板 volid：回到创建页后直接预选它 */
  template?: string;
  /** 模板所在节点（模板是节点级资源，必须一起带） */
  node?: string;
  /** 模板所在 PVE 连接 */
  connection?: string;
}

/** 从模板页回到创建页：带上 resume，让创建页去取草稿 */
export function resumePath(from: string, extra?: ResumeExtra): string {
  const [pathname, search = ''] = from.split('?');
  const params = new URLSearchParams(search);
  params.set('resume', '1');
  if (extra?.template) {
    params.set('template', extra.template);
    if (extra.node) params.set('node', extra.node);
    else params.delete('node');
    if (extra.connection) params.set('connection', extra.connection);
    else params.delete('connection');
  }
  return `${pathname}?${params.toString()}`;
}

/**
 * 模板页只认这两个落点：`from` 是地址栏里来的，别的地方（或手改的 URL）塞一个
 * 任意路径进来，点「返回创建页」就会跳去一个莫名其妙的页面。
 */
export function isCreatePath(value: string | null): value is string {
  if (!value) return false;
  return /^\/(vms|lxc)\/new(?:\?|$)/.test(value);
}
