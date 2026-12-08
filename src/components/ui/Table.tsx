/* ==========================================================================
   pvecenter — Table（斑马纹、排序、选择、空状态、列宽拖拽）
   ========================================================================== */

import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { TableSkeleton } from './Spinner';
import { EmptyState } from './EmptyState';
import { useT } from '../../i18n';

/** 拖拽列宽的下限，避免把列拖成看不见的一条缝 */
const MIN_COLUMN_WIDTH = 64;

/**
 * 列宽持久化的键前缀。
 *
 * 列宽是「这台机器上看得顺眼」的偏好，与列显隐（ColumnSettings 按账号隔离）
 * 同一性质：只存本机，不同步服务端。调用方把账号与表名拼进 storageKey，
 * 同一浏览器换人登录互不影响。
 */
const WIDTH_STORAGE_PREFIX = 'pve_table_widths:';

function widthStorageKey(storageKey?: string): string | null {
  return storageKey ? `${WIDTH_STORAGE_PREFIX}${storageKey}` : null;
}

/** 读回用户拖过的列宽；脏数据 / 隐私模式一律当「没存过」 */
function readStoredWidths(storageKey?: string): Record<string, number> | null {
  const key = widthStorageKey(storageKey);
  if (!key) return null;
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const next: Record<string, number> = {};
    for (const [columnKey, value] of Object.entries(
      parsed as Record<string, unknown>,
    )) {
      if (
        typeof value === 'number' &&
        Number.isFinite(value) &&
        value >= MIN_COLUMN_WIDTH
      ) {
        next[columnKey] = value;
      }
    }
    return Object.keys(next).length > 0 ? next : null;
  } catch {
    return null;
  }
}

function writeStoredWidths(
  storageKey: string | undefined,
  widths: Record<string, number> | null,
): void {
  const key = widthStorageKey(storageKey);
  if (!key) return;
  try {
    if (widths && Object.keys(widths).length > 0) {
      window.localStorage.setItem(key, JSON.stringify(widths));
    } else {
      // 全被双击恢复默认后清掉这条记录，下次读到的就是「没存过」
      window.localStorage.removeItem(key);
    }
  } catch {
    /* 隐私模式 / 禁用存储：本次拖拽仍然生效，只是不持久化 */
  }
}

export interface Column<T> {
  /** 列唯一 key */
  key: string;
  /** 表头 */
  header: ReactNode;
  /** 单元格渲染 */
  render: (row: T, index: number) => ReactNode;
  /** 列宽 */
  width?: number | string;
  /** 对齐 */
  align?: 'left' | 'center' | 'right';
  /** 是否显示为等宽字体 */
  mono?: boolean;
  /** 是否可排序 */
  sortable?: boolean;
  /** 排序取值函数（sortable 时使用）*/
  sortValue?: (row: T) => string | number;
  /** 表头补充说明 */
  title?: string;
  className?: string;
  /** 是否允许拖拽调整该列宽度（默认跟随表格的 resizable） */
  resizable?: boolean;
  /**
   * 列设置下拉里的显示名。表头是节点（如全选框）时菜单里念不出东西，
   * 必须显式给一个；其余情况缺省回落成 key。
   */
  label?: string;
  /**
   * 固定列：不可隐藏、也不参与拖动排序（选择框、操作列）。
   * 顺序由声明位置决定 —— 操作列被拖到中间会让人找不到「删除」。
   */
  locked?: boolean;
  /** 默认隐藏（用户仍可在列设置里打开）。宽度吃紧的次要列用它 */
  defaultHidden?: boolean;
  /**
   * 整行可点时，这一列不触发跳转（状态列 / 操作列）。
   * 该单元格会拦住 click 与回车，避免点按钮或看状态时顺带跳走。
   */
  stopRowClick?: boolean;
}

export type SortDirection = 'asc' | 'desc';

export interface SortState {
  key: string;
  direction: SortDirection;
}

/**
 * 按受控排序状态给**整份数据**排序。
 *
 * 抽出来是为了让「排序 + 分页」的列表能按正确顺序处理：前端分页是先切片的，
 * 若先切片再排序，排的只是当前这一页 —— 第 2 页里最大的那条照样留在第 2 页。
 * 所以分页的页面要先用它排完整份数据，再交给 usePaged 切片（见 GuestList）。
 * 表格内部也用它，两处规则完全一致：数字比大小，其余按中文 locale 比较。
 */
export function sortRows<T>(
  rows: T[],
  columns: Array<Column<T>>,
  sort: SortState | null | undefined,
): T[] {
  if (!sort) return rows;
  const col = columns.find((c) => c.key === sort.key);
  const value = col?.sortValue;
  if (!value) return rows;
  const dir = sort.direction === 'asc' ? 1 : -1;
  return [...rows].sort((a, b) => {
    const va = value(a);
    const vb = value(b);
    if (typeof va === 'number' && typeof vb === 'number') {
      return (va - vb) * dir;
    }
    return String(va).localeCompare(String(vb), 'zh-CN') * dir;
  });
}

interface TableBodyRowProps<T> {
  row: T;
  index: number;
  columns: Array<Column<T>>;
  selected: boolean;
  clickable: boolean;
  expanded: boolean;
  onRowClick?: (row: T) => void;
  onRowHover?: (row: T) => void;
  rowTitle?: (row: T) => string;
  renderExpanded?: (row: T) => ReactNode;
}

/**
 * 单行渲染，单独 memo。
 *
 * 表格每次**自身**状态变化（拖动列宽、切换排序、勾选一行）都会让 ``Table``
 * 重渲染，而绝大多数行的数据根本没变。抽成 memo 组件后，只要调用方传进来的
 * 回调是稳定引用（``useCallback``），这些行整行跳过 —— 省下的不只是 React
 * 的 diff，还有每行 ``render(row, index)`` 里那些格式化 / 小图标组件的创建。
 *
 * 注意：调用方若把 ``onRowClick`` 写成内联箭头函数，memo 不会生效（每次都是
 * 新引用），效果退化成和以前一样，不会更差。
 */
function TableBodyRowInner<T>({
  row,
  index,
  columns,
  selected,
  clickable,
  expanded,
  onRowClick,
  onRowHover,
  rowTitle,
  renderExpanded,
}: TableBodyRowProps<T>) {
  return (
    <Fragment>
      <tr
        className={`${selected ? 'is-selected' : ''} ${
          clickable ? 'is-clickable' : ''
        } ${expanded ? 'is-expanded' : ''}`}
        onClick={clickable ? () => onRowClick?.(row) : undefined}
        onMouseEnter={onRowHover ? () => onRowHover(row) : undefined}
        tabIndex={clickable ? 0 : undefined}
        onKeyDown={
          clickable
            ? (e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  onRowClick?.(row);
                }
              }
            : undefined
        }
        title={rowTitle?.(row)}
      >
        {columns.map((col) => (
          <td
            key={col.key}
            /* 列的稳定标识：窄屏卡片视图要靠它定位（列可显隐 / 拖动排序，
               按下标写 nth-child 会在用户调过列之后就错位），见 responsive.css
               里虚拟机 / 容器列表的重排。 */
            data-col={col.key}
            data-label={
              col.label ??
              (typeof col.header === 'string' ? col.header : '')
            }
            className={`${col.align ? `ta-${col.align}` : ''} ${
              col.mono ? 'mono' : ''
            } ${col.className ?? ''}`}
            onClick={
              col.stopRowClick ? (event) => event.stopPropagation() : undefined
            }
            onKeyDown={
              col.stopRowClick
                ? (event) => {
                    /* 行只响应回车；把回车/空格拦在单元格里，
                       点「编辑」「删除」时不会顺带跳到详情 */
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.stopPropagation();
                    }
                  }
                : undefined
            }
          >
            {col.render(row, index)}
          </td>
        ))}
      </tr>
      {expanded && renderExpanded ? (
        <tr className="table-expand-row">
          <td colSpan={columns.length}>{renderExpanded(row)}</td>
        </tr>
      ) : null}
    </Fragment>
  );
}

const TableBodyRow = memo(TableBodyRowInner) as typeof TableBodyRowInner;

export interface TableProps<T> {
  columns: Array<Column<T>>;
  rows: T[];
  /** 行唯一 key */
  rowKey: (row: T, index: number) => string | number;
  loading?: boolean;
  /** 无障碍表格标题（sr-only）*/
  caption: string;
  /** 空状态 */
  emptyTitle?: string;
  /** 空状态说明：可以是 ReactNode，便于把操作路径（如 PVE 菜单、CLI 命令）写成代码样式 */
  emptyDescription?: ReactNode;
  emptyAction?: ReactNode;
  onRowClick?: (row: T) => void;
  /**
   * 逐行决定是否可点。停用 / 占位行可以让 onRowClick 保持声明式，
   * 但不给指针、tabIndex 与回车跳转。
   */
  isRowClickable?: (row: T) => boolean;
  /** 行是否高亮选中 */
  isRowSelected?: (row: T) => boolean;
  /** 紧凑模式 */
  dense?: boolean;
  /** 排序状态（受控）*/
  sort?: SortState | null;
  onSortChange?: (sort: SortState | null) => void;
  /**
   * `rows` 已由调用方排好序，Table 不再重排。
   *
   * 给「排序不只是按字段比大小」的列表用 —— 例如虚拟机列表的置顶分区：
   * 置顶项固定在最前、其余按表头排序，这是一次**分区**，内部再排一遍会把
   * 分区打散（置顶项按字段回到原位，看起来就像置顶没生效）。
   *
   * 默认 false：分页页面已经把整份数据排好再切页传进来，内部重排当前页
   * 结果不变（只是保证两条路径同一套规则），保持原行为。
   */
  presorted?: boolean;
  className?: string;
  /** 行悬浮提示 */
  rowTitle?: (row: T) => string;
  /**
   * 行被指向时回调。给「点开这一行还要再拉一次接口」的列表用：鼠标移过去就开始
   * 预取，点下去时数据往往已经在路上了（存储内容页就是这么用的，那里的接口在
   * PVE 侧要真扫一遍目录，慢得肉眼可见）。
   * 调用方自己做防抖 —— 扫过十行不该是十次请求。
   */
  onRowHover?: (row: T) => void;
  /** 是否允许拖拽调整列宽（默认开启；双击把手可恢复该列默认宽度） */
  resizable?: boolean;
  /**
   * 列宽持久化的键（同一页面用同一个键，切页 / 刷新后宽度不变）。
   * 建议拼上账号与表名，例如 ``alice:vms``；不传则宽度只在本组件生命周期内有效。
   */
  storageKey?: string;
  /**
   * 表头拖动排序：把 ``from`` 列挪到 ``to`` 列的位置。
   *
   * 顺序的持久化不在这里做 —— 调用方接的是 useColumnSettings 的 ``move``，
   * 与「列设置」窗口里那份顺序、那份 localStorage 是同一条链路：
   * 两条入口各记一份的话，用户从表头拖完再从窗口里看，顺序会对不上。
   * 不传则表头不可拖动；``locked`` 列（选择框 / 操作列）始终不参与。
   */
  onColumnMove?: (from: string, to: string) => void;
  /**
   * 表格上方右对齐的列工具条（放「列设置」齿轮）。
   *
   * 刻意渲染在 `.table-container` **之外**：容器要横向滚动，overflow 会把
   * 绝对定位的下拉面板一起裁掉。需要时也可以把这个节点放到页面工具栏里，
   * 面板放哪儿都行，渲染位置由调用方决定。
   */
  columnMenu?: ReactNode;
  /**
   * 行内展开：命中 ``isRowExpanded`` 的行下面渲染一条跨全列的展开行，
   * 详情就地出现在这一行的正下方，而不是被推到表格外面。
   * 展开状态由调用方持有（受控），点行切换配合 ``onRowClick`` 使用。
   */
  isRowExpanded?: (row: T) => boolean;
  /** 展开行的内容（与 ``isRowExpanded`` 成对使用） */
  renderExpanded?: (row: T) => ReactNode;
  /** 窄屏（<768px）改为卡片列表：每行一张卡，单元格显示列名 */
  mobileCards?: boolean;
}

export function Table<T>({
  columns,
  rows,
  rowKey,
  loading = false,
  caption,
  emptyTitle,
  emptyDescription,
  emptyAction,
  onRowClick,
  isRowClickable,
  isRowSelected,
  dense = false,
  sort,
  onSortChange,
  presorted = false,
  className,
  rowTitle,
  onRowHover,
  resizable = true,
  storageKey,
  onColumnMove,
  columnMenu,
  isRowExpanded,
  renderExpanded,
  mobileCards = false,
}: TableProps<T>) {
  const t = useT();
  const tableRef = useRef<HTMLTableElement>(null);

  /* 用户拖拽后的列宽（像素）。null = 还没拖过，沿用各列自带的 width，
     此时表格仍是常规自适应布局，不受影响。传了 storageKey 时从 localStorage
     读回上次的宽度 —— 切到别的页面再回来不会重置。 */
  const [widths, setWidths] = useState<Record<string, number> | null>(() =>
    readStoredWidths(storageKey),
  );
  const [draggingKey, setDraggingKey] = useState<string | null>(null);
  const dragRef = useRef<{ key: string; startX: number; startW: number } | null>(
    null,
  );
  /* 表头拖动排序：正在拖的列。ref 与 state 各一份 —— dragEnter 回调里必须
     读到「刚按下的是哪一列」，而 state 在连续 dragEnter 之间可能还没更新。 */
  const [dragColumn, setDragColumn] = useState<string | null>(null);
  const dragColumnRef = useRef<string | null>(null);
  /* 拖拽结束（pointerup）时读的是最新宽度：回调闭包里的 widths 是旧的，
     用 ref 同步一份，避免把拖拽中途的值写进存储 */
  const widthsRef = useRef<Record<string, number> | null>(widths);
  useEffect(() => {
    widthsRef.current = widths;
  }, [widths]);
  /* 同一个表格被复用到另一个键上（换账号 / 换资源类型）时读回对应的宽度 */
  const lastStorageKeyRef = useRef(storageKey);
  useEffect(() => {
    if (lastStorageKeyRef.current === storageKey) return;
    lastStorageKeyRef.current = storageKey;
    setWidths(readStoredWidths(storageKey));
  }, [storageKey]);

  /* 首次拖拽时把每一列的实际渲染宽度固化成像素值。
     table-layout: fixed 下未指定宽度的列会平分剩余空间，若不固化，
     拖动一列会让其它列跟着抖动；固化后每列各自独立。 */
  const beginResize = useCallback(
    (event: React.PointerEvent<HTMLSpanElement>, col: Column<T>) => {
      const table = tableRef.current;
      if (!table) return;
      event.preventDefault();
      event.stopPropagation();

      const cells = Array.from(
        table.querySelectorAll<HTMLElement>('thead th'),
      );
      const base =
        widths ??
        Object.fromEntries(
          columns.map((c, i) => [
            c.key,
            cells[i]?.getBoundingClientRect().width ?? MIN_COLUMN_WIDTH,
          ]),
        );

      dragRef.current = {
        key: col.key,
        startX: event.clientX,
        startW: base[col.key] ?? MIN_COLUMN_WIDTH,
      };
      setWidths(base);
      setDraggingKey(col.key);
    },
    [columns, widths],
  );

  /* 拖拽期间监听全局指针移动：指针很容易滑出这个细窄的把手，
     挂在 window 上才不会中途丢失。 */
  useEffect(() => {
    if (!draggingKey) return;

    const onMove = (event: PointerEvent) => {
      const drag = dragRef.current;
      if (!drag) return;
      const next = Math.max(
        MIN_COLUMN_WIDTH,
        drag.startW + (event.clientX - drag.startX),
      );
      setWidths((prev) => (prev ? { ...prev, [drag.key]: next } : prev));
    };
    const onUp = () => {
      dragRef.current = null;
      setDraggingKey(null);
      // 松手才落盘：拖拽过程中每移动一像素都写一次没有意义
      writeStoredWidths(storageKey, widthsRef.current);
    };

    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    /* 拖拽时禁止选中文本，否则会拖出一片蓝色高亮 */
    document.body.classList.add('is-col-resizing');

    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      document.body.classList.remove('is-col-resizing');
    };
  }, [draggingKey, storageKey]);

  /* 双击把手：清掉这一列的覆盖宽度，恢复它原本的默认宽度 */
  const resetColumn = useCallback((key: string) => {
    setWidths((prev) => {
      if (!prev) return prev;
      const next = { ...prev };
      delete next[key];
      writeStoredWidths(storageKey, next);
      return next;
    });
  }, [storageKey]);

  /* 表宽只在「当前所有可见列都有一条像素宽度」时写死。若用户后来在列设置里
     新打开一列、而存储里没有它的宽度，就不设表宽 —— 固定布局会把剩余空间
     分给它，不会把它挤成一条缝。 */
  const totalWidth = useMemo(() => {
    if (!widths) return undefined;
    let sum = 0;
    for (const column of columns) {
      const width = widths[column.key];
      if (typeof width !== 'number') return undefined;
      sum += width;
    }
    return sum > 0 ? sum : undefined;
  }, [widths, columns]);

  /* ---- 排序处理 ----
     用的是与分页列表同一个 sortRows（见它的注释）：分页的页面已经先把整份数据
     排好、再切页传进来，这里重排当前这一页结果不变，只是保证两条路径的排序
     规则一模一样。

     `presorted` 例外：调用方的排序不是「按字段比大小」（虚拟机的置顶分区就是
     先分组再排），这里再排一遍会把分组打散 —— 置顶项按字段回到原位，看起来
     就像置顶根本没生效。 */
  const displayRows = useMemo(
    () => (presorted ? rows : sortRows(rows, columns, sort)),
    [rows, columns, sort, presorted],
  );

  const handleSortClick = (col: Column<T>) => {
    if (!col.sortable || !onSortChange) return;
    if (!sort || sort.key !== col.key) {
      onSortChange({ key: col.key, direction: 'asc' });
    } else if (sort.direction === 'asc') {
      onSortChange({ key: col.key, direction: 'desc' });
    } else {
      onSortChange(null);
    }
  };

  /* 列工具条在三种状态下都要在：加载中 / 空列表时也不能把齿轮弄丢，
     否则用户刚想调列就被藏了入口。 */
  const columnBar = columnMenu ? (
    <div className="table-colbar">{columnMenu}</div>
  ) : null;

  if (loading) {
    return (
      <>
        {columnBar}
        <div className={`table-container ${className ?? ''}`}>
          <TableSkeleton rows={6} cols={Math.min(columns.length, 7)} />
        </div>
      </>
    );
  }

  if (displayRows.length === 0) {
    return (
      <>
        {columnBar}
        <div className={`table-container table-container-empty ${className ?? ''}`}>
          <EmptyState
            title={emptyTitle ?? t('table.empty')}
            description={emptyDescription}
            action={emptyAction}
          />
        </div>
      </>
    );
  }

  return (
    <>
      {columnBar}
      <div className={`table-container ${className ?? ''}`}>
      <table
        ref={tableRef}
        className={`table ${dense ? 'table-dense' : ''} ${
          resizable ? 'table-resizable' : ''
        } ${mobileCards ? 'table-cards' : ''}`}
        /* 拖过列之后改用像素宽度，让各列严格等于用户设定的值；
           minWidth 保证窄表格仍能撑满容器 */
        style={totalWidth ? { width: totalWidth, minWidth: '100%' } : undefined}
      >
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr>
            {columns.map((col) => {
              const isSorted = sort?.key === col.key;
              const canResize = resizable && col.resizable !== false;
              const active = draggingKey === col.key;
              /* 锁定列（选择框 / 操作列）不参与拖动：操作列被拖到中间，
                 整张表就找不到「删除」在哪了。 */
              const canMove = Boolean(onColumnMove) && !col.locked;
              const isDragSource = dragColumn === col.key;
              return (
                <th
                  key={col.key}
                  scope="col"
                  className={`${col.align ? `ta-${col.align}` : ''} ${
                    col.sortable ? 'th-sortable' : ''
                  } ${isSorted ? 'is-sorted' : ''} ${
                    canMove ? 'th-movable' : ''
                  } ${isDragSource ? 'is-col-dragging' : ''} ${col.className ?? ''}`}
                  style={{
                    ...(col.width ? { width: col.width } : {}),
                    ...(widths?.[col.key]
                      ? { width: `${widths[col.key]}px` }
                      : {}),
                  }}
                  title={col.title ?? (canMove ? t('table.reorderColumnTitle') : undefined)}
                  draggable={canMove}
                  onDragStart={(event) => {
                    if (!canMove) return;
                    event.dataTransfer.effectAllowed = 'move';
                    // 必须写入数据，否则 Firefox 不认为这是一次合法拖拽
                    event.dataTransfer.setData('text/plain', col.key);
                    dragColumnRef.current = col.key;
                    setDragColumn(col.key);
                  }}
                  onDragOver={(event) => {
                    // 不 preventDefault 就不会触发 drop / 后续 dragEnter，
                    // 光标也一直是「禁止」形状。同列之间不算一次移动。
                    const from = dragColumnRef.current;
                    if (!canMove || !from || from === col.key) return;
                    event.preventDefault();
                    event.dataTransfer.dropEffect = 'move';
                  }}
                  onDragEnter={() => {
                    const from = dragColumnRef.current;
                    if (!canMove || !from || from === col.key) return;
                    onColumnMove?.(from, col.key);
                  }}
                  onDragEnd={() => {
                    dragColumnRef.current = null;
                    setDragColumn(null);
                  }}
                  aria-sort={
                    isSorted
                      ? sort.direction === 'asc'
                        ? 'ascending'
                        : 'descending'
                      : undefined
                  }
                >
                  {col.sortable ? (
                    <button
                      type="button"
                      className="th-sort-btn"
                      onClick={() => handleSortClick(col)}
                    >
                      <span>{col.header}</span>
                      <span className="th-sort-icon" aria-hidden="true">
                        {isSorted ? (
                          sort.direction === 'asc' ? (
                            <svg viewBox="0 0 24 24" width="12" height="12">
                              <path
                                d="m6 15 6-6 6 6"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2.2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                              />
                            </svg>
                          ) : (
                            <svg viewBox="0 0 24 24" width="12" height="12">
                              <path
                                d="m6 9 6 6 6-6"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2.2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                              />
                            </svg>
                          )
                        ) : (
                          <svg viewBox="0 0 24 24" width="12" height="12" opacity="0.35">
                            <path
                              d="m8 10 4-4 4 4M8 14l4 4 4-4"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="2"
                              strokeLinecap="round"
                              strokeLinejoin="round"
                            />
                          </svg>
                        )}
                      </span>
                    </button>
                  ) : (
                    col.header
                  )}
                  {canResize ? (
                    <span
                      className={`th-resizer ${active ? 'is-active' : ''}`}
                      onPointerDown={(e) => beginResize(e, col)}
                      onDoubleClick={() => resetColumn(col.key)}
                      role="separator"
                      aria-orientation="vertical"
                      aria-label={t('table.resizeColumnAria')}
                      title={t('table.resizeColumnTitle')}
                    />
                  ) : null}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {displayRows.map((row, index) => (
            <TableBodyRow
              key={rowKey(row, index)}
              row={row}
              index={index}
              columns={columns}
              selected={isRowSelected?.(row) ?? false}
              clickable={Boolean(onRowClick) && (isRowClickable?.(row) ?? true)}
              expanded={Boolean(isRowExpanded?.(row)) && Boolean(renderExpanded)}
              onRowClick={onRowClick}
              onRowHover={onRowHover}
              rowTitle={rowTitle}
              renderExpanded={renderExpanded}
            />
          ))}
        </tbody>
      </table>
    </div>
    </>
  );
}

/* ---------------------------------------------------------------------------
   分页
   --------------------------------------------------------------------------- */

export interface PaginationProps {
  page: number;
  pageSize: number;
  total: number;
  onChange: (page: number) => void;
  /**
   * 可选：每页条数的候选值。给了就在左侧多出一个「每页 N 条」下拉，
   * 并与 `onPageSizeChange` 成对使用。
   *
   * 注意它还会改变「只有一页时是否显示」的判定 —— 见下面 showBar 的注释。
   */
  pageSizeOptions?: number[];
  onPageSizeChange?: (size: number) => void;
  /** 可选：在右侧加一个「跳至 _ 页」输入框（长列表翻到中间某页时用） */
  jump?: boolean;
}

export function Pagination({
  page,
  pageSize,
  total,
  onChange,
  pageSizeOptions,
  onPageSizeChange,
  jump = false,
}: PaginationProps) {
  const t = useT();
  const [jumpValue, setJumpValue] = useState('');
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  /* 带「每页条数」时必须一直显示：否则把每页调大之后只剩一页，整条分页栏
     连同那个下拉一起消失，用户就再也改不回去了。 */
  const showBar = Boolean(pageSizeOptions?.length && onPageSizeChange) || totalPages > 1;
  if (!showBar) return null;

  const start = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const end = Math.min(page * pageSize, total);

  const gotoJump = () => {
    const raw = jumpValue.trim();
    if (!raw) return;
    const next = Number(raw);
    if (!Number.isFinite(next)) return;
    onChange(Math.min(totalPages, Math.max(1, Math.trunc(next))));
    setJumpValue('');
  };

  return (
    <nav className="pagination" aria-label={t('table.paginationAria')}>
      <div className="pagination-left">
        {pageSizeOptions?.length && onPageSizeChange ? (
          <label className="pagination-size">
            {t('table.pageSizePrefix')}
            <select
              className="pagination-size-select"
              value={String(pageSize)}
              onChange={(event) => onPageSizeChange(Number(event.target.value))}
            >
              {pageSizeOptions.map((size) => (
                <option key={size} value={String(size)}>
                  {t('table.pageSizeUnit', { size })}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <span className="pagination-info">
          {t('table.range', { start, end, total })}
        </span>
      </div>

      <div className="pagination-controls">
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          onClick={() => onChange(page - 1)}
          disabled={page <= 1}
        >
          {t('table.prev')}
        </button>
        <span className="pagination-page mono">
          {page} / {totalPages}
        </span>
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          onClick={() => onChange(page + 1)}
          disabled={page >= totalPages}
        >
          {t('table.next')}
        </button>

        {jump && totalPages > 1 ? (
          <span className="pagination-jump">
            {t('table.jumpTo')}
            <input
              type="number"
              className="pagination-jump-input"
              min={1}
              max={totalPages}
              value={jumpValue}
              placeholder={String(page)}
              onChange={(event) => setJumpValue(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') gotoJump();
              }}
              onBlur={gotoJump}
              aria-label={t('table.jumpAria', { totalPages })}
            />
            {t('table.pageUnit')}
          </span>
        ) : null}
      </div>
    </nav>
  );
}
