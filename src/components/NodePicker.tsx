/* ==========================================================================
   pvecenter — 节点下拉选择（创建虚拟机 / 容器时用）
   ==========================================================================

   操作方式跟表单里其它 Select 一致：点一下展开、上下键移动、回车选中、Esc 关闭、
   点外面收起。但下拉项是**富行** —— 除了节点名，还带 CPU 负载、内存使用率、
   磁盘使用率。挑节点真正要看的是「这台还剩多少资源」，原来一行
   「8 核 · 负载 12%」看不出磁盘快满了，往往等创建到一半报「存储不足」才发现。

   为什么不用原生 Select：``<option>`` 里只能放纯文本，塞不进进度条与配色。
   所以自己实现一个 listbox：样式沿用 .input-wrap / .colset-panel 那一套，
   键盘与外部点击的行为和其它下拉保持一致（role="listbox" + aria-selected）。

   离线节点不可选：PVE 本来也不允许在离线节点上创建，与其选了再报错，不如在
   这里就禁掉并说明原因。
   ========================================================================== */

import { useEffect, useRef, useState } from 'react';
import type {
  KeyboardEvent as ReactKeyboardEvent,
  ReactNode,
} from 'react';
import type { NodeInfo } from '../api/types';
import { formatBytes, toPercent, usageColor } from '../utils/format';
import {
  IconCheck,
  IconChevronDown,
  IconCpu,
  IconMemory,
  IconStorage,
} from './Icons';
import { Badge } from './ui/Badge';
import { useT } from '../i18n';

/** 三条指标的百分比。口径与节点页一致：cpu 是 0~1 的使用率，内存 / 磁盘按已用 / 总量。 */
function usageOf(node: NodeInfo) {
  return {
    offline: node.status !== 'online',
    cpu: toPercent(node.cpu),
    mem: (node.maxmem ?? 0) > 0 ? ((node.mem ?? 0) / (node.maxmem ?? 0)) * 100 : 0,
    disk: (node.maxdisk ?? 0) > 0 ? ((node.disk ?? 0) / (node.maxdisk ?? 0)) * 100 : 0,
  };
}

function pctText(percent: number, offline: boolean) {
  return offline ? '—' : `${percent.toFixed(0)}%`;
}

/**
 * 「这台节点还剩多少」：百分比与绝对值一起算好。
 *
 * 只给百分比回答不了「够不够用」，所以内存 / 磁盘另外带上可用字节数 ——
 * 悬浮提示里直接说「可用 6.2 GB / 16 GB」，比 45% 好懂得多。
 * 读不到总量的指标返回 null（不再假装是 0%）。
 */
function freeUsageOf(node: NodeInfo) {
  const ratioFree = (used: number, total?: number) =>
    total && total > 0
      ? Math.round(Math.max(0, Math.min(100, 100 - (used / total) * 100)))
      : null;
  const bytesLeft = (used?: number, total?: number) =>
    total && total > 0 ? Math.max(0, total - (used ?? 0)) : null;
  return {
    offline: node.status !== 'online',
    cpu:
      typeof node.cpu === 'number'
        ? Math.round(Math.max(0, Math.min(100, (1 - Math.min(1, Math.max(0, node.cpu))) * 100)))
        : null,
    mem: ratioFree(node.mem ?? 0, node.maxmem),
    disk: ratioFree(node.disk ?? 0, node.maxdisk),
    memFree: bytesLeft(node.mem, node.maxmem),
    diskFree: bytesLeft(node.disk, node.maxdisk),
    memTotal: node.maxmem ?? null,
    diskTotal: node.maxdisk ?? null,
    cores: node.maxcpu ?? null,
  };
}

/** 下拉项里的一条指标：名称 + 百分比（不显示总量之类，只看用了多少） */
function UsageText({
  label,
  percent,
  offline,
}: {
  label: string;
  percent: number;
  offline: boolean;
}) {
  return (
    <span className="node-select-usage">
      {label}
      <b className="mono" style={{ color: offline ? 'var(--text-muted)' : usageColor(percent) }}>
        {pctText(percent, offline)}
      </b>
    </span>
  );
}

export function NodePicker({
  nodes,
  value,
  onChange,
  loading = false,
  disabled = false,
  emptyHint,
  recommendedValue,
  freeUsage = false,
}: {
  nodes: NodeInfo[];
  value: string;
  onChange: (node: string) => void;
  loading?: boolean;
  disabled?: boolean;
  emptyHint?: string;
  /**
   * 由资源空闲度算出的推荐节点。
   *
   * 只加一个「推荐」标记，不替用户选中 —— 下拉里的排序、可选项与原来完全一致，
   * 用户想换哪台都行。快速部署在选定集群后会默认落到这台（见 QuickDeployForm），
   * 这里把「为什么是它」标出来。
   */
  recommendedValue?: string;
  /**
   * 触发器里的三条读数按**空闲**口径显示（默认是按使用率）。
   *
   * 挑节点时真正要回答的是「这台还剩多少」，快速部署的节点框旁边本来就该直接
   * 摆着这三个数；而虚拟机 / 容器向导沿用「负载 / 内存 / 磁盘」的使用率口径，
   * 两边不互相牵动。用 ``freeUsage`` 而不是第二个组件：下拉面板、键盘交互、
   * 离线判断都只有一份实现。
   */
  freeUsage?: boolean;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);

  /* 点外面 / 按 Esc 收起：与其它下拉（列设置、通知铃）同一套行为 */
  useEffect(() => {
    if (!open) return;
    const onClick = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onClick);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onClick);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const selected = nodes.find((n) => n.node === value) ?? null;
  const selectedUsage = selected ? usageOf(selected) : null;

  /* ---- 触发器里的「剩余资源」读数 ----
     三枚「图标 + 剩余百分比」，最紧的一项加粗、其余压成次级色：一眼先落在
     瓶颈上。悬浮提示补上绝对值（可用 GB / 总量），回答「具体还剩多少」。
     磁盘用圆筒（IconStorage）而不是 IconDisk：后者 12px 下缩成「圆圈 + 斜线」，
     看着像放大镜。 */
  const free = selected && freeUsage ? freeUsageOf(selected) : null;
  const freeItems: Array<{
    key: string;
    free: number;
    icon: ReactNode;
    title: string;
  }> = [];
  if (free && !free.offline) {
    if (free.cpu !== null) {
      freeItems.push({
        key: 'cpu',
        free: free.cpu,
        icon: <IconCpu size={12} />,
        title: t('nodePicker.freeCpuTitle', {
          cores: free.cores ?? '—',
          free: free.cpu,
          used: 100 - free.cpu,
        }),
      });
    }
    if (free.mem !== null) {
      freeItems.push({
        key: 'mem',
        free: free.mem,
        icon: <IconMemory size={12} />,
        title: t('nodePicker.freeMemTitle', {
          free: formatBytes(free.memFree),
          total: formatBytes(free.memTotal),
          percent: free.mem,
        }),
      });
    }
    if (free.disk !== null) {
      freeItems.push({
        key: 'disk',
        free: free.disk,
        icon: <IconStorage size={12} />,
        title: t('nodePicker.freeDiskTitle', {
          free: formatBytes(free.diskFree),
          total: formatBytes(free.diskTotal),
          percent: free.disk,
        }),
      });
    }
  }
  /* 最紧的那一项（剩余最少的）—— 只给它加粗，其余保持次级色 */
  const tightKey = freeItems.length
    ? freeItems.reduce((a, b) => (b.free < a.free ? b : a)).key
    : '';
  /* 剩余量阈值：<10% 红、<25% 黄，其余中性。按「剩余」定阈值，
     避免 45% 剩余就被染成告警色。 */
  const freeTone = (percent: number) =>
    percent < 10 ? 'is-low' : percent < 25 ? 'is-warn' : '';

  const firstUsable = () => {
    const index = nodes.findIndex((n) => n.status === 'online');
    return index >= 0 ? index : 0;
  };

  const openPanel = () => {
    const index = nodes.findIndex((n) => n.node === value);
    setActive(index >= 0 ? index : firstUsable());
    setOpen(true);
  };

  const pick = (node: NodeInfo) => {
    if (node.status !== 'online') return;
    onChange(node.node);
    setOpen(false);
  };

  const onPanelKey = (event: ReactKeyboardEvent) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive((i) => Math.min(i + 1, nodes.length - 1));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      const node = nodes[active];
      if (node) pick(node);
    }
  };

  return (
    <div className="node-select" ref={rootRef}>
      <button
        type="button"
        className="node-select-trigger"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => (open ? setOpen(false) : openPanel())}
        onKeyDown={(e) => {
          if (!open && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
            e.preventDefault();
            openPanel();
          }
        }}
      >
        {selected && selectedUsage ? (
          <>
            <span className="node-select-name truncate">{selected.node}</span>
            {recommendedValue === selected.node ? (
              <Badge variant="accent" size="sm">
                {t('nodePicker.recommended')}
              </Badge>
            ) : null}
            <span
              className="node-select-inline"
              aria-label={
                freeUsage ? t('nodePicker.freeResources') : undefined
              }
            >
              {freeUsage ? (
                <>
                  {free?.offline ? (
                    <span className="node-select-offline">
                      {t('nodePicker.offline')}
                    </span>
                  ) : (
                    freeItems.map((item) => (
                      <span
                        key={item.key}
                        className={
                          'node-select-free' +
                          (item.key === tightKey ? ' is-tight' : '') +
                          (freeTone(item.free) ? ` ${freeTone(item.free)}` : '')
                        }
                        title={item.title}
                      >
                        {item.icon}
                        <b>{item.free}%</b>
                      </span>
                    ))
                  )}
                </>
              ) : (
                <>
                  <span>
                    {t('nodePicker.load')}{' '}
                    {pctText(selectedUsage.cpu, selectedUsage.offline)}
                  </span>
                  <span>
                    {t('nodePicker.mem')}{' '}
                    {pctText(selectedUsage.mem, selectedUsage.offline)}
                  </span>
                  <span>
                    {t('nodePicker.disk')}{' '}
                    {pctText(selectedUsage.disk, selectedUsage.offline)}
                  </span>
                </>
              )}
            </span>
          </>
        ) : (
          <span className="node-select-placeholder">
            {loading ? t('nodePicker.loading') : t('nodePicker.placeholder')}
          </span>
        )}
        <span className={`node-select-caret ${open ? 'is-open' : ''}`}>
          <IconChevronDown size={14} />
        </span>
      </button>

      {open ? (
        <div
          className="node-select-panel"
          role="listbox"
          aria-label={t('nodePicker.aria')}
          tabIndex={-1}
          onKeyDown={onPanelKey}
        >
          {nodes.length === 0 ? (
            <div className="node-select-empty">
              {emptyHint ?? t('nodePicker.emptyHint')}
            </div>
          ) : (
            nodes.map((node, index) => {
              const usage = usageOf(node);
              const isSelected = node.node === value;
              return (
                <div
                  key={node.node}
                  role="option"
                  aria-selected={isSelected}
                  aria-disabled={usage.offline}
                  title={usage.offline ? t('nodePicker.offlineTitle') : undefined}
                  className={
                    'node-select-option' +
                    (isSelected ? ' is-selected' : '') +
                    (usage.offline ? ' is-offline' : '') +
                    (index === active ? ' is-active' : '')
                  }
                  onMouseEnter={() => setActive(index)}
                  onClick={() => pick(node)}
                >
                  <div className="node-select-option-head">
                    <span className="node-select-option-name truncate">
                      {node.node}
                    </span>
                    {node.node === recommendedValue ? (
                      <Badge variant="accent" size="sm">
                        {t('nodePicker.recommended')}
                      </Badge>
                    ) : null}
                    <span className="node-select-option-spacer" />
                    {isSelected ? (
                      <IconCheck size={14} className="node-select-check" />
                    ) : null}
                    <Badge
                      variant={usage.offline ? 'neutral' : 'success'}
                      size="sm"
                      dot
                      pulse={!usage.offline}
                    >
                      {usage.offline
                        ? t('nodePicker.offline')
                        : t('nodePicker.online')}
                    </Badge>
                  </div>
                  <div className="node-select-usages">
                    <UsageText label="CPU" percent={usage.cpu} offline={usage.offline} />
                    <UsageText
                      label={t('nodePicker.mem')}
                      percent={usage.mem}
                      offline={usage.offline}
                    />
                    <UsageText
                      label={t('nodePicker.disk')}
                      percent={usage.disk}
                      offline={usage.offline}
                    />
                  </div>
                </div>
              );
            })
          )}
        </div>
      ) : null}
    </div>
  );
}
