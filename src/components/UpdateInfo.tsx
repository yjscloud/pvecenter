/* ==========================================================================
   pvecenter — 更新信息的三块内容（版本对照 / 更新说明 / 手工命令）

   设置页的「面板版本与更新」卡片和顶栏那个弹窗要展示的是同一批东西。以前两边
   各写一遍，卡片里还额外套了一层「详情」组件，于是同一块内容在页面上重复渲染了
   两套（版本对照、为什么不能更新、更新说明、手工命令都出现两次）。

   现在拆成这三块 + 一个可折叠容器，两边各按自己的密度组合；长内容（Release 正文
   通常很长）默认收起，点开才看。
   ========================================================================== */

import { useState, type ReactNode } from 'react';
import { useT } from '../i18n';
import { Button } from './ui/Button';
import { Notice } from './ui/EmptyState';
import { IconChevronDown, IconCopy } from './Icons';
import { useToast } from '../hooks/useToast';
import { formatDateTime } from '../utils/format';

/** 这三块只依赖这几个字段（传完整的 UpdateStatus 也兼容） */
export interface UpdateInfo {
  current: string;
  latest: string;
  published_at: string;
  checked_at: number;
  notes: string;
  release_url: string;
  error: string;
  can_apply: boolean;
  reason: string;
  manual: string[];
  /** 条件都满足、只差「工作区干净」—— 只有这种时候文件名才值得列出来（见下） */
  can_apply_dirty?: boolean;
  /** 未提交改动涉及的文件名；列在「为什么不能一键更新」下面，给用户一个下一步 */
  dirty_paths?: string[];
}

/* -------------------------------------------------------------- 版本对照 */
export function UpdateVersionGrid({ status }: { status: UpdateInfo }) {
  const t = useT();
  return (
    <div className="set-info-grid">
      <div className="set-info-tile">
        <span className="set-info-label">{t('update.current')}</span>
        <span className="set-info-value mono">{status.current}</span>
      </div>
      <div className="set-info-tile">
        <span className="set-info-label">{t('update.latest')}</span>
        <span className="set-info-value mono">{status.latest || t('update.unknown')}</span>
      </div>
      <div className="set-info-tile">
        <span className="set-info-label">{t('update.published')}</span>
        <span className="set-info-value fs-sm">
          {status.published_at
            ? formatDateTime(status.published_at)
            : t('update.unknown')}
        </span>
      </div>
      <div className="set-info-tile">
        <span className="set-info-label">{t('update.checked')}</span>
        <span className="set-info-value fs-sm">
          {status.checked_at
            ? formatDateTime(status.checked_at)
            : t('update.never')}
        </span>
      </div>
    </div>
  );
}

/* ------------------------------------------------- 能不能一键更新（只一条） */
export function UpdateNoticeLine({ status }: { status: UpdateInfo }) {
  const t = useT();
  if (status.error) {
    return (
      <Notice tone="warning" title={t('update.checkFailed')}>
        {status.error}
      </Notice>
    );
  }
  if (status.can_apply) {
    return <Notice tone="info">{t('update.applyHint')}</Notice>;
  }
  /* 文件名只在「挡路的正是那处改动」时列出来。
     否则「正在更新中」「当前已是最新版本」这些理由下面也会挂着一行「未提交的改动」，
     看着像是它把更新挡住了 —— 实测就出现过：更新卡在「正在更新中」的那一屏底下
     挂着 package-lock.json，让人以为是锁文件的问题（它只是 npm install 顺手改的）。 */
  const dirtyPaths = status.can_apply_dirty ? status.dirty_paths ?? [] : [];
  return (
    <Notice tone="warning" title={t('update.reasonTitle')}>
      {status.reason}
      {/* 把「有 N 处改动」落成具体文件名：用户扫一眼就知道是不是自己改的。
          实测最常见的一处就是 package-lock.json —— 部署脚本跑 npm install 时
          被重写的，看一眼就能放心点「继续更新」。 */}
      {dirtyPaths.length ? (
        <div className="mt-8">
          <div className="fs-xs text-muted">{t('update.dirtyFiles')}</div>
          <div className="mono fs-xs" style={{ whiteSpace: 'pre-wrap' }}>
            {dirtyPaths.join('\n')}
          </div>
        </div>
      ) : null}
    </Notice>
  );
}

/* ---------------------------------------------------------------- 可折叠 */
export function Collapsible({
  label,
  defaultOpen = false,
  children,
}: {
  label: ReactNode;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const t = useT();
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="mt-16">
      <div className="flex items-center gap-8">
        <span className="set-info-label">{label}</span>
        <Button
          size="sm"
          variant="ghost"
          aria-expanded={open}
          iconRight={
            <span className={`bulk-caret ${open ? 'is-open' : ''}`}>
              <IconChevronDown size={13} />
            </span>
          }
          onClick={() => setOpen((value) => !value)}
        >
          {open ? t('update.collapse') : t('update.expand')}
        </Button>
      </div>
      {open ? <div className="mt-8">{children}</div> : null}
    </div>
  );
}

/* -------------------------------------------------------------- 更新说明 */

/** 标点符号统一替换为空格：更新说明区域只保留文字与层级，不显示任何标点。 */
function stripPunctuation(text: string, multiline = false): string {
  const cleaned = text.replace(/\p{P}+/gu, ' ');
  if (multiline) {
    return cleaned
      .split('\n')
      .map((line) => line.replace(/[ \t]+/g, ' ').trim())
      .join('\n')
      .trim();
  }
  return cleaned.replace(/\s+/g, ' ').trim();
}

/** 只允许 http(s)、站内绝对路径与锚点，避免 Release 正文里的 javascript 链接。 */
function safeHref(url: string): string | null {
  const value = url.trim();
  if (/^(?:https?:)?\/\//i.test(value) || value.startsWith('/') || value.startsWith('#')) {
    return value;
  }
  return null;
}

const INLINE_MARKDOWN =
  /`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^)\s]+)\)|\*([^*]+)\*/g;

function renderInlineMarkdown(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let lastIndex = 0;
  let index = 0;
  INLINE_MARKDOWN.lastIndex = 0;
  let match = INLINE_MARKDOWN.exec(text);
  while (match !== null) {
    if (match.index > lastIndex) {
      const plain = stripPunctuation(text.slice(lastIndex, match.index));
      if (plain) nodes.push(plain);
    }
    const key = `${keyPrefix}-${index}`;
    index += 1;
    const [, code, strong, linkText, linkUrl, emphasis] = match;
    if (code !== undefined) {
      const value = stripPunctuation(code);
      if (value) nodes.push(<code key={key}>{value}</code>);
    } else if (strong !== undefined) {
      const value = stripPunctuation(strong);
      if (value) nodes.push(<strong key={key}>{value}</strong>);
    } else if (linkText !== undefined && linkUrl !== undefined) {
      const value = stripPunctuation(linkText);
      const href = safeHref(linkUrl);
      if (value && href) {
        nodes.push(
          <a key={key} href={href} target="_blank" rel="noreferrer">
            {value}
          </a>,
        );
      } else if (value) {
        nodes.push(value);
      }
    } else if (emphasis !== undefined) {
      const value = stripPunctuation(emphasis);
      if (value) nodes.push(<em key={key}>{value}</em>);
    }
    lastIndex = INLINE_MARKDOWN.lastIndex;
    match = INLINE_MARKDOWN.exec(text);
  }
  if (lastIndex < text.length) {
    const plain = stripPunctuation(text.slice(lastIndex));
    if (plain) nodes.push(plain);
  }
  return nodes;
}

type ReleaseNoteBlock =
  | { kind: 'heading'; level: number; text: string }
  | { kind: 'paragraph'; text: string }
  | { kind: 'list'; ordered: boolean; items: Array<{ text: string; level: number }> }
  | { kind: 'code'; text: string }
  | { kind: 'quote'; text: string }
  | { kind: 'rule' };

const BLOCK_START =
  /^\s*(?:```|#{1,6}\s|>\s?|[-*+]\s+|\d+[.)]\s+|(?:---|\*\*\*|___)\s*$)/;

/** 只解析更新说明实际用到的 Markdown 子集：标题 / 列表 / 段落 / 代码 / 引用 / 分隔线。 */
function parseReleaseNotes(source: string): ReleaseNoteBlock[] {
  const lines = source.replace(/\r\n?/g, '\n').split('\n');
  const blocks: ReleaseNoteBlock[] = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }

    const fence = line.match(/^\s*```\s*([\w-]*)\s*$/);
    if (fence) {
      const code: string[] = [];
      index += 1;
      while (index < lines.length && !/^\s*```\s*$/.test(lines[index])) {
        code.push(lines[index]);
        index += 1;
      }
      index += 1;
      blocks.push({ kind: 'code', text: code.join('\n') });
      continue;
    }

    const heading = line.match(/^\s{0,3}(#{1,6})\s+(.*)$/);
    if (heading) {
      blocks.push({
        kind: 'heading',
        level: heading[1].length,
        text: heading[2].trim(),
      });
      index += 1;
      continue;
    }

    if (/^\s{0,3}(?:---|\*\*\*|___)\s*$/.test(line)) {
      blocks.push({ kind: 'rule' });
      index += 1;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const quote: string[] = [];
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) {
        quote.push(lines[index].replace(/^\s*>\s?/, ''));
        index += 1;
      }
      blocks.push({ kind: 'quote', text: quote.join(' ') });
      continue;
    }

    const list = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (list) {
      const ordered = /\d/.test(list[2]);
      const items: Array<{ text: string; level: number }> = [];
      while (index < lines.length) {
        const item = lines[index].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (!item) break;
        items.push({
          text: item[3].trim(),
          level: Math.floor(item[1].replace(/\t/g, '  ').length / 2),
        });
        index += 1;
      }
      blocks.push({ kind: 'list', ordered, items });
      continue;
    }

    const paragraph: string[] = [line.trim()];
    index += 1;
    while (index < lines.length && lines[index].trim() && !BLOCK_START.test(lines[index])) {
      paragraph.push(lines[index].trim());
      index += 1;
    }
    blocks.push({ kind: 'paragraph', text: paragraph.join(' ') });
  }

  return blocks;
}

function ReleaseNotesBody({ notes }: { notes: string }) {
  const blocks = parseReleaseNotes(notes);
  return (
    <div className="release-notes">
      {blocks.map((block, blockIndex) => {
        switch (block.kind) {
          case 'heading': {
            const Tag: 'h3' | 'h4' | 'h5' =
              block.level <= 2 ? 'h3' : block.level === 3 ? 'h4' : 'h5';
            return (
              <Tag key={blockIndex}>
                {renderInlineMarkdown(block.text, `h-${blockIndex}`)}
              </Tag>
            );
          }
          case 'list': {
            const ListTag: 'ul' | 'ol' = block.ordered ? 'ol' : 'ul';
            return (
              <ListTag key={blockIndex} className="release-notes-list">
                {block.items.map((item, itemIndex) => (
                  <li
                    key={`${blockIndex}-${itemIndex}`}
                    style={{ marginLeft: item.level * 14 }}
                  >
                    {renderInlineMarkdown(item.text, `li-${blockIndex}-${itemIndex}`)}
                  </li>
                ))}
              </ListTag>
            );
          }
          case 'code': {
            const code = stripPunctuation(block.text, true);
            if (!code) return null;
            return (
              <pre key={blockIndex} className="release-notes-code">
                <code>{code}</code>
              </pre>
            );
          }
          case 'quote': {
            const quote = renderInlineMarkdown(block.text, `q-${blockIndex}`);
            if (!quote.length) return null;
            return <blockquote key={blockIndex}>{quote}</blockquote>;
          }
          case 'rule':
            return <hr key={blockIndex} />;
          case 'paragraph':
          default: {
            const paragraph = renderInlineMarkdown(block.text, `p-${blockIndex}`);
            if (!paragraph.length) return null;
            return <p key={blockIndex}>{paragraph}</p>;
          }
        }
      })}
    </div>
  );
}

export function UpdateNotes({
  status,
  defaultOpen = false,
}: {
  status: UpdateInfo;
  defaultOpen?: boolean;
}) {
  const t = useT();
  const notes = (status.notes || '').trim();
  if (!notes) return null;
  return (
    <Collapsible label={t('update.notes')} defaultOpen={defaultOpen}>
      <ReleaseNotesBody notes={notes} />
      {status.release_url ? (
        <a className="link fs-sm" href={status.release_url} target="_blank" rel="noreferrer">
          {t('update.release')}
        </a>
      ) : null}
    </Collapsible>
  );
}

/* ---------------------------------------------------------- 手工升级命令 */
export function UpdateManualCommands({
  status,
  defaultOpen = false,
}: {
  status: UpdateInfo;
  defaultOpen?: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const [copied, setCopied] = useState(false);
  const lines = status.manual ?? [];
  if (!lines.length) return null;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(lines.join('\n'));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      toast.warning(t('update.copyFailed'));
    }
  };

  return (
    <Collapsible label={t('update.manualTitle')} defaultOpen={defaultOpen}>
      <pre className="mono fs-xs" style={{ margin: 0, whiteSpace: 'pre-wrap' }}>
        {lines.join('\n')}
      </pre>
      <div className="flex items-center gap-8 mt-8">
        <Button size="sm" variant="secondary" icon={<IconCopy size={14} />} onClick={() => void copy()}>
          {copied ? t('update.copied') : t('update.copy')}
        </Button>
      </div>
    </Collapsible>
  );
}
