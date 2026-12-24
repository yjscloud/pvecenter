/* ==========================================================================
   pvecenter — 快速部署：额外硬盘（「存储」区块）

   为什么单列一个区块：
   规格里的磁盘是**系统盘**，只能装系统；数据库、备份、媒体库这类数据盘在
   快速部署里以前无处可填，用户建完还得进详情页手工加盘。这里把它做成选定
   规格与镜像后的第三步：加几块、多大、落在哪个存储，一并随实例创建。

   两类客户机的差别在界面上就地说明，不藏到文档里：
   * 虚拟机：额外盘是裸数据盘，开机后自己分区格式化，槽位由后端在克隆完成
     后自动挑第一个空闲的 scsiN（模板可能已经有多块盘，前端不硬编码槽号）。
   * 容器：额外盘是挂载点（mpN），必须给容器内路径，建好即可直接写入。

   交互：
   * 单块添加：点「添加硬盘」就在表格里追加一行，容量用「− / +」步进，
     存储、格式 / 挂载点都是行内控件，改完即生效；删除即移除该行。
   * 批量添加：点「批量添加」打开弹窗，一次配置 1~剩余槽位数块硬盘，每块可
     分别填容量（存储、格式 / 挂载点也可逐块调整）。确认时逐块校验、逐块
     加入列表，并在弹窗里逐块给出「已添加 / 未添加 + 原因」的结果反馈；有
     失败项时可以只带着失败行返回修改，不影响已经添加的硬盘。
   校验结果直接写在行下方（容量越界、存储已不可用、挂载点重复或超量），不
   阻断继续编辑，但会让下单按钮给出明确拦截。窄屏时表格折成两列，列名收进
   单元格上方。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import { Button, IconButton } from './ui/Button';
import { Field } from './ui/Input';
import { Modal } from './ui/Modal';
import { Notice } from './ui/EmptyState';
import {
  IconCheck,
  IconChevronDown,
  IconClose,
  IconInfo,
  IconLayers,
  IconPlus,
  IconStorage,
  IconTrash,
} from './Icons';
import { useT } from '../i18n';
import { formatBytes } from '../utils/format';
import type { Storage } from '../api/types';

/** 一次下单里最多加几块盘：再多就该用自定义部署了 */
const MAX_DISKS = 8;
/** 单块盘容量上限（GB）—— 与 PVE 单盘上限同量级，只挡明显的手误 */
const MAX_SIZE_GB = 65536;
/** 「− / +」每次调整的 GB 数 */
const SIZE_STEP = 10;
/** 新增硬盘的默认容量：与云厂商控制台的常用起量一致 */
const DEFAULT_SIZE_GB = 50;

/* 允许 format= 的文件级存储；块存储只能用 raw（与后端 vmconfig 同源） */
const FILE_STORAGE_TYPES = ['dir', 'nfs', 'cifs', 'glusterfs', 'btrfs'];

const FORMAT_OPTIONS = ['raw', 'qcow2'];

export interface ExtraDisk {
  id: string;
  /** 容量，GB；0 表示还没填 */
  size: number;
  storage: string;
  /** 虚拟机磁盘格式：raw / qcow2；容器不用 */
  format: string;
  /** 容器挂载点，如 /data；虚拟机为空 */
  mount: string;
}

/** 批量添加弹窗里的一行草稿：容量先按字符串保留，才能如实提示「没填 / 非整数」 */
interface BatchDiskRow {
  key: string;
  size: string;
  storage: string;
  format: string;
  mount: string;
}

/** 批量添加完成后逐块反馈 */
interface BatchDiskResult {
  /** 在本次批量里的序号（从 0 开始） */
  index: number;
  size: number;
  storage: string;
  mount: string;
  ok: boolean;
  error: string;
}

interface ExtraDiskSectionProps {
  kind: 'qemu' | 'lxc';
  storages: Storage[];
  disks: ExtraDisk[];
  onChange: (next: ExtraDisk[]) => void;
  /** 本批台数：容量警示要按「每台一份」累加 */
  guestCount: number;
  /** 规格里的系统盘落在哪个存储：新增数据盘时默认跟着它 */
  defaultStorage: string;
  /** 位置是否已经选到节点：没选节点时存储清单本来就是空的，别报「没有存储」 */
  nodeReady: boolean;
  disabled?: boolean;
}

/** 一行的校验结果：field 决定哪一格标红，error 拦下单，warn 只提示 */
interface RowIssue {
  field: '' | 'size' | 'storage' | 'mount';
  error: string;
  warn: string;
}

const uid = () =>
  typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `d${Date.now()}${Math.random().toString(16).slice(2)}`;

/** 容量输入解析：只接受 1 ~ MAX_SIZE_GB 的整数字符串，其余返回 null */
function parseSizeInput(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const value = Number(trimmed);
  if (!Number.isInteger(value) || value < 1 || value > MAX_SIZE_GB) return null;
  return value;
}

function formatForStorage(storage: Storage | undefined, current: string) {
  const canFormat = storage
    ? FILE_STORAGE_TYPES.includes(storage.type)
    : false;
  if (!canFormat) return 'raw';
  /* 文件级存储保留用户已选的格式（raw 也合法）；只有空值 / 不认识的值给默认 qcow2 */
  return current === 'raw' || current === 'qcow2' ? current : 'qcow2';
}

export function ExtraDiskSection({
  kind,
  storages,
  disks,
  onChange,
  guestCount,
  defaultStorage,
  nodeReady,
  disabled,
}: ExtraDiskSectionProps) {
  const t = useT();
  const isVm = kind === 'qemu';

  /* 新加的那一行自动聚焦容量框：列表长了以后不用自己往下找 */
  const [focusId, setFocusId] = useState<string | null>(null);
  const sizeInputRef = useRef<HTMLInputElement>(null);
  /* 已加入列表的硬盘统一容量：多块时一次改齐，仍可逐块再调 */
  const [listBulkSize, setListBulkSize] = useState(String(DEFAULT_SIZE_GB));

  /* 批量添加弹窗 */
  const [batchOpen, setBatchOpen] = useState(false);
  const [batchRows, setBatchRows] = useState<BatchDiskRow[]>([]);
  const [batchCount, setBatchCount] = useState('1');
  /* 「统一容量」：填一次后应用到弹窗里全部硬盘，省得逐块手填 */
  const [batchBulkSize, setBatchBulkSize] = useState(String(DEFAULT_SIZE_GB));
  const [batchResults, setBatchResults] = useState<BatchDiskResult[] | null>(
    null,
  );

  useEffect(() => {
    if (!focusId) return;
    sizeInputRef.current?.focus();
    sizeInputRef.current?.select();
    setFocusId(null);
  }, [focusId]);

  const storageOf = (name: string) =>
    storages.find((item) => item.storage === name);

  const defaultFor = (name?: string) =>
    name && storages.some((item) => item.storage === name)
      ? name
      : (storages[0]?.storage ?? '');

  const patch = (id: string, next: Partial<ExtraDisk>) => {
    onChange(disks.map((disk) => (disk.id === id ? { ...disk, ...next } : disk)));
  };

  const remove = (id: string) => {
    onChange(disks.filter((disk) => disk.id !== id));
  };

  /* 取下一个没被占用的 /data、/data-2…；传进来的 used 会就地记上结果 */
  const takeMount = (used: Set<string>) => {
    if (!used.has('/data')) {
      used.add('/data');
      return '/data';
    }
    for (let index = 2; index <= MAX_DISKS + 1; index += 1) {
      const path = `/data-${index}`;
      if (!used.has(path)) {
        used.add(path);
        return path;
      }
    }
    let index = used.size + 1;
    let path = `/data-${index}`;
    while (used.has(path)) {
      index += 1;
      path = `/data-${index}`;
    }
    used.add(path);
    return path;
  };

  /* 新挂载点默认接着 /data 往后排，避免连着加两块时路径撞车 */
  const nextMount = () => {
    const used = new Set(disks.map((disk) => disk.mount));
    return takeMount(used);
  };

  const addDisk = () => {
    if (disabled || !storages.length || disks.length >= MAX_DISKS) return;
    const storage = defaultFor(defaultStorage);
    const disk: ExtraDisk = {
      id: uid(),
      size: parseSizeInput(listBulkSize) ?? DEFAULT_SIZE_GB,
      storage,
      format: isVm ? formatForStorage(storageOf(storage), '') : '',
      mount: isVm ? '' : nextMount(),
    };
    onChange([...disks, disk]);
    setFocusId(disk.id);
  };

  const adjust = (disk: ExtraDisk, delta: number) => {
    const base = disk.size > 0 ? disk.size : DEFAULT_SIZE_GB;
    const next = Math.min(MAX_SIZE_GB, Math.max(1, base + delta));
    patch(disk.id, { size: next });
  };

  const totalGb = disks.reduce((sum, disk) => sum + disk.size, 0);
  const remainingSlots = Math.max(0, MAX_DISKS - disks.length);

  const listBulkValue = parseSizeInput(listBulkSize);
  const listBulkError = listBulkValue
    ? ''
    : t('quickDeploy.diskErrSize', { max: MAX_SIZE_GB });

  const syncListSizes = (next: string) => {
    setListBulkSize(next);
    const parsed = parseSizeInput(next);
    if (parsed === null) return;
    onChange(disks.map((disk) => ({ ...disk, size: parsed })));
  };

  const stepListBulkSize = (delta: number) => {
    const base = listBulkValue ?? DEFAULT_SIZE_GB;
    syncListSizes(String(Math.min(MAX_SIZE_GB, Math.max(1, base + delta))));
  };

  /* 同一个存储上的数据盘合起来算：单看一块没超、三块加起来超了也是问题 */
  const usedByStorage = useMemo(() => {
    const map = new Map<string, number>();
    for (const disk of disks) {
      map.set(disk.storage, (map.get(disk.storage) ?? 0) + disk.size);
    }
    return map;
  }, [disks]);

  const issueOf = (disk: ExtraDisk): RowIssue => {
    if (!Number.isInteger(disk.size) || disk.size < 1 || disk.size > MAX_SIZE_GB) {
      return {
        field: 'size',
        error: t('quickDeploy.diskErrSize', { max: MAX_SIZE_GB }),
        warn: '',
      };
    }
    const storage = storageOf(disk.storage);
    if (!storage) {
      return {
        field: 'storage',
        error: t('quickDeploy.diskErrStorageMissing'),
        warn: '',
      };
    }
    if (!isVm) {
      const mount = disk.mount.trim();
      if (!mount.startsWith('/') || mount.length < 2 || /\s/.test(mount)) {
        return { field: 'mount', error: t('quickDeploy.diskErrMount'), warn: '' };
      }
      const dup = disks.some(
        (item) => item.id !== disk.id && item.mount.trim() === mount,
      );
      if (dup) {
        return {
          field: 'mount',
          error: t('quickDeploy.diskErrMountDup', { mount }),
          warn: '',
        };
      }
    }
    const subtotal = usedByStorage.get(disk.storage) ?? disk.size;
    if (subtotal * Math.max(1, guestCount) * 1024 ** 3 > storage.avail) {
      return {
        field: '',
        error: '',
        warn:
          guestCount > 1
            ? t('quickDeploy.diskWarnBatch', {
                n: guestCount,
                size: `${subtotal} GB`,
                avail: formatBytes(storage.avail, 0),
              })
            : t('quickDeploy.diskWarnAvail', {
                avail: formatBytes(storage.avail, 0),
              }),
      };
    }
    return { field: '', error: '', warn: '' };
  };

  const issues = disks.map(issueOf);

  const storageChoices = (disk: ExtraDisk) => {
    const missing = !storageOf(disk.storage);
    return [
      ...(missing
        ? [
            {
              label: t('quickDeploy.diskStorageMissingOpt', {
                name: disk.storage,
              }),
              value: disk.storage,
            },
          ]
        : []),
      ...storages.map((item) => ({
        label: `${item.storage}（${item.type}，${formatBytes(item.avail, 0)}）`,
        value: item.storage,
      })),
    ];
  };

  /* ---- 批量添加弹窗 ---- */

  const makeBatchRow = (
    used: Set<string>,
    size = DEFAULT_SIZE_GB,
  ): BatchDiskRow => {
    const storage = defaultFor(defaultStorage);
    return {
      key: uid(),
      size: String(size),
      storage,
      format: isVm ? formatForStorage(storageOf(storage), '') : '',
      mount: isVm ? '' : takeMount(used),
    };
  };

  const resizeBatchRows = (
    prev: BatchDiskRow[],
    next: number,
  ): BatchDiskRow[] => {
    if (next <= prev.length) return prev.slice(0, next);
    const used = new Set<string>(
      disks.map((disk) => disk.mount.trim()).filter(Boolean),
    );
    for (const row of prev) {
      const mount = row.mount.trim();
      if (mount) used.add(mount);
    }
    /* 新加的行沿用当前统一容量；统一容量留空时退回默认容量 */
    const newRowSize = parseSizeInput(batchBulkSize) ?? DEFAULT_SIZE_GB;
    const out = [...prev];
    while (out.length < next) out.push(makeBatchRow(used, newRowSize));
    return out;
  };

  const openBatch = () => {
    if (disabled || !storages.length || remainingSlots <= 0) return;
    const initial = Math.min(2, remainingSlots);
    const used = new Set<string>(
      disks.map((disk) => disk.mount.trim()).filter(Boolean),
    );
    const rows = Array.from({ length: initial }, () => makeBatchRow(used));
    setBatchRows(rows);
    setBatchCount(String(initial));
    setBatchBulkSize(String(DEFAULT_SIZE_GB));
    setBatchResults(null);
    setBatchOpen(true);
  };

  const closeBatch = () => {
    setBatchOpen(false);
    setBatchRows([]);
    setBatchResults(null);
  };

  const countTrimmed = batchCount.trim();
  const countValue = Number(countTrimmed);
  const countValid =
    /^\d+$/.test(countTrimmed) &&
    countValue >= 1 &&
    countValue <= remainingSlots;
  const countError = !countValid
    ? t('quickDeploy.batchAddCountErr', { max: remainingSlots })
    : '';

  const onBatchCountInput = (raw: string) => {
    setBatchCount(raw);
    const parsed = Number(raw);
    if (
      /^\d+$/.test(raw.trim()) &&
      parsed >= 1 &&
      parsed <= remainingSlots
    ) {
      setBatchRows((prev) => resizeBatchRows(prev, parsed));
    }
  };

  const stepBatchCount = (delta: number) => {
    const base = countValid ? countValue : batchRows.length;
    const next = Math.max(1, Math.min(remainingSlots, base + delta));
    setBatchCount(String(next));
    setBatchRows((prev) => resizeBatchRows(prev, next));
  };

  const onBatchCountBlur = () => {
    if (!countValid) setBatchCount(String(batchRows.length || 1));
  };

  const patchBatchRow = (key: string, next: Partial<BatchDiskRow>) => {
    setBatchRows((prev) =>
      prev.map((row) => (row.key === key ? { ...row, ...next } : row)),
    );
  };

  const removeBatchRow = (key: string) => {
    const next = batchRows.filter((row) => row.key !== key);
    if (!next.length) return;
    setBatchRows(next);
    setBatchCount(String(next.length));
  };

  const bulkSizeValue = parseSizeInput(batchBulkSize);
  const bulkSizeError = bulkSizeValue
    ? ''
    : t('quickDeploy.diskErrSize', { max: MAX_SIZE_GB });

  /* 统一容量：改一次就把当前所有行同步成同一容量，之后仍可逐块改。
     输入不合法时只提示、不覆盖各行已有的容量。 */
  const syncBatchSizes = (next: string) => {
    setBatchRows((prev) => prev.map((row) => ({ ...row, size: next })));
  };

  const onBatchBulkSizeInput = (raw: string) => {
    setBatchBulkSize(raw);
    const parsed = parseSizeInput(raw);
    if (parsed !== null) syncBatchSizes(String(parsed));
  };

  const stepBatchBulkSize = (delta: number) => {
    const base = bulkSizeValue ?? DEFAULT_SIZE_GB;
    const next = Math.min(MAX_SIZE_GB, Math.max(1, base + delta));
    setBatchBulkSize(String(next));
    syncBatchSizes(String(next));
  };

  const batchStorageChoices = (current: string) => {
    const missing = !storageOf(current);
    return [
      ...(missing
        ? [
            {
              label: t('quickDeploy.diskStorageMissingOpt', {
                name: current || '—',
              }),
              value: current,
            },
          ]
        : []),
      ...storages.map((item) => ({
        label: `${item.storage}（${item.type}，${formatBytes(item.avail, 0)}）`,
        value: item.storage,
      })),
    ];
  };

  /* 批量里的容量警示要连已有硬盘一起算：同存储的总量可能被这次批量顶超 */
  const batchStorageTotals = useMemo(() => {
    const map = new Map(usedByStorage);
    for (const row of batchRows) {
      const raw = row.size.trim();
      const size = Number(raw);
      if (
        !/^\d+$/.test(raw) ||
        !Number.isInteger(size) ||
        size < 1 ||
        size > MAX_SIZE_GB
      ) {
        continue;
      }
      if (!row.storage) continue;
      map.set(row.storage, (map.get(row.storage) ?? 0) + size);
    }
    return map;
  }, [batchRows, usedByStorage]);

  const batchIssueOf = (row: BatchDiskRow, index: number): RowIssue => {
    const raw = row.size.trim();
    const size = Number(raw);
    if (
      !/^\d+$/.test(raw) ||
      !Number.isInteger(size) ||
      size < 1 ||
      size > MAX_SIZE_GB
    ) {
      return {
        field: 'size',
        error: t('quickDeploy.diskErrSize', { max: MAX_SIZE_GB }),
        warn: '',
      };
    }
    const storage = storageOf(row.storage);
    if (!storage) {
      return {
        field: 'storage',
        error: t('quickDeploy.diskErrStorageMissing'),
        warn: '',
      };
    }
    if (!isVm) {
      const mount = row.mount.trim();
      if (!mount.startsWith('/') || mount.length < 2 || /\s/.test(mount)) {
        return { field: 'mount', error: t('quickDeploy.diskErrMount'), warn: '' };
      }
      const dup =
        disks.some((disk) => disk.mount.trim() === mount) ||
        batchRows.some(
          (item, i) => i !== index && item.mount.trim() === mount,
        );
      if (dup) {
        return {
          field: 'mount',
          error: t('quickDeploy.diskErrMountDup', { mount }),
          warn: '',
        };
      }
    }
    const subtotal = batchStorageTotals.get(row.storage) ?? size;
    if (subtotal * Math.max(1, guestCount) * 1024 ** 3 > storage.avail) {
      return {
        field: '',
        error: '',
        warn:
          guestCount > 1
            ? t('quickDeploy.diskWarnBatch', {
                n: guestCount,
                size: `${subtotal} GB`,
                avail: formatBytes(storage.avail, 0),
              })
            : t('quickDeploy.diskWarnAvail', {
                avail: formatBytes(storage.avail, 0),
              }),
      };
    }
    return { field: '', error: '', warn: '' };
  };

  const batchIssues = batchRows.map(batchIssueOf);

  /* 确认批量添加：逐块校验并逐块落结果 —— 合法的先加入列表，不合法的
     写明原因留在结果里，不连坐其它块（与全站批量操作同一套语义）。 */
  const submitBatch = () => {
    if (!countValid || !batchRows.length) return;
    const added: ExtraDisk[] = [];
    const results: BatchDiskResult[] = [];
    let slotsLeft = remainingSlots;
    batchRows.forEach((row, index) => {
      const issue = batchIssues[index];
      const size = Number(row.size.trim());
      const base = {
        index,
        size: Number.isFinite(size) ? Math.floor(size) : 0,
        storage: row.storage,
        mount: isVm ? '' : row.mount.trim(),
      };
      if (issue.error) {
        results.push({ ...base, ok: false, error: issue.error });
        return;
      }
      if (slotsLeft <= 0) {
        results.push({
          ...base,
          ok: false,
          error: t('quickDeploy.diskErrMax', { max: MAX_DISKS }),
        });
        return;
      }
      const disk: ExtraDisk = {
        id: uid(),
        size: Math.floor(size),
        storage: row.storage,
        format: isVm ? formatForStorage(storageOf(row.storage), row.format) : '',
        mount: isVm ? '' : row.mount.trim(),
      };
      added.push(disk);
      slotsLeft -= 1;
      results.push({ ...base, ok: true, error: '' });
    });
    if (added.length) onChange([...disks, ...added]);
    setBatchResults(results);
  };

  const backToBatchEdit = () => {
    if (!batchResults) return;
    const failed = batchRows.filter((_, index) => !batchResults[index]?.ok);
    const nextRows = failed.length ? failed : batchRows;
    setBatchRows(nextRows);
    setBatchCount(String(nextRows.length));
    setBatchResults(null);
  };

  const batchOkCount = batchResults?.filter((item) => item.ok).length ?? 0;
  const batchFailCount = (batchResults?.length ?? 0) - batchOkCount;
  const batchResultTitle = !batchFailCount
    ? t('quickDeploy.batchAddResultAllOk', { ok: batchOkCount })
    : t('quickDeploy.batchAddResultSummary', {
        ok: batchOkCount,
        failed: batchFailCount,
      });

  return (
    <>
      <div className="quick-focus quick-disk-block">
        <div className="quick-subhead">
          <span className="quick-subhead-title">
            <span className="quick-subhead-icon" aria-hidden="true">
              <IconStorage size={13} />
            </span>
            {t('quickDeploy.storageTitle')}
            <span className="quick-disk-optional">
              {t('quickDeploy.storageOptional')}
            </span>
          </span>
          <span className="quick-subhead-side">
            {disks.length ? (
              <span className="quick-subhead-note">
                {t('quickDeploy.diskTotalMeta', {
                  n: disks.length,
                  size: totalGb,
                })}
              </span>
            ) : null}
            <Button
              size="sm"
              variant="secondary"
              icon={<IconLayers size={13} />}
              onClick={openBatch}
              disabled={
                disabled || !storages.length || remainingSlots <= 0
              }
            >
              {t('quickDeploy.batchAddDisk')}
            </Button>
            <Button
              size="sm"
              variant="secondary"
              icon={<IconPlus size={13} />}
              onClick={addDisk}
              disabled={disabled || !storages.length || disks.length >= MAX_DISKS}
            >
              {t('quickDeploy.addDisk')}
            </Button>
          </span>
        </div>

        {!nodeReady ? (
          <div className="quick-disk-note is-muted">
            <IconInfo size={13} />
            {t('quickDeploy.diskNeedNode')}
          </div>
        ) : !storages.length ? (
          <div className="quick-disk-note is-muted">
            <IconInfo size={13} />
            {t('quickDeploy.diskNoStorage')}
          </div>
        ) : disks.length ? (
          <>
          {disks.length > 1 ? (
            <div className="quick-disk-list-bulk">
              <div
                className={`quick-disk-stepper quick-disk-list-bulk-input${
                  listBulkError ? ' is-invalid' : ''
                }`}
              >
                <button
                  type="button"
                  className="quick-disk-step"
                  aria-label={t('quickDeploy.batchAddBulkMinus', {
                    step: SIZE_STEP,
                  })}
                  disabled={disabled || !listBulkValue || listBulkValue <= 1}
                  onClick={() => stepListBulkSize(-SIZE_STEP)}
                >
                  −
                </button>
                <input
                  className="input quick-disk-size-input"
                  type="number"
                  min={1}
                  max={MAX_SIZE_GB}
                  disabled={disabled}
                  value={listBulkSize}
                  aria-label={t('quickDeploy.listBulkSize')}
                  onChange={(e) => syncListSizes(e.target.value)}
                />
                <span className="quick-disk-unit">GB</span>
                <button
                  type="button"
                  className="quick-disk-step"
                  aria-label={t('quickDeploy.batchAddBulkPlus', {
                    step: SIZE_STEP,
                  })}
                  disabled={
                    disabled ||
                    (listBulkValue !== null && listBulkValue >= MAX_SIZE_GB)
                  }
                  onClick={() => stepListBulkSize(SIZE_STEP)}
                >
                  +
                </button>
              </div>
              <span className="quick-disk-list-bulk-hint">
                {listBulkError || t('quickDeploy.listBulkHint')}
              </span>
            </div>
          ) : null}
          <div className="quick-disk-table">
            <div className="quick-disk-thead" aria-hidden="true">
              <span>{t('quickDeploy.diskColPurpose')}</span>
              <span>{t('quickDeploy.diskColStorage')}</span>
              <span>{t('quickDeploy.diskColSize')}</span>
              <span>
                {isVm
                  ? t('quickDeploy.diskColFormat')
                  : t('quickDeploy.diskColMount')}
              </span>
              <span className="quick-disk-col-actions">
                {t('quickDeploy.diskColActions')}
              </span>
            </div>

            {disks.map((disk, index) => {
              const storage = storageOf(disk.storage);
              const issue = issues[index];
              const canFormat = storage
                ? FILE_STORAGE_TYPES.includes(storage.type)
                : false;
              return (
                <div
                  key={disk.id}
                  className={`quick-disk-row${
                    issue.error ? ' is-error' : issue.warn ? ' is-warn' : ''
                  }`}
                >
                  <div className="quick-disk-purpose">
                    <span className="quick-disk-mark" aria-hidden="true">
                      <IconStorage size={14} />
                    </span>
                    <span className="quick-disk-purpose-text">
                      <span className="quick-disk-purpose-name">
                        {t('quickDeploy.diskCardTitle', { n: index + 1 })}
                      </span>
                      <span className="quick-disk-purpose-meta">
                        {isVm
                          ? t('quickDeploy.diskAutoSlot')
                          : t('quickDeploy.diskMountPurpose')}
                      </span>
                    </span>
                  </div>

                  <div
                    className="quick-disk-cell is-storage"
                    data-label={t('quickDeploy.diskColStorage')}
                  >
                    <div className="select-wrap">
                      <select
                        className={`select quick-disk-select${
                          issue.field === 'storage' ? ' is-invalid' : ''
                        }`}
                        value={disk.storage}
                        disabled={disabled}
                        aria-label={t('quickDeploy.diskColStorage')}
                        onChange={(e) =>
                          patch(disk.id, {
                            storage: e.target.value,
                            format: isVm
                              ? formatForStorage(
                                  storageOf(e.target.value),
                                  disk.format,
                                )
                              : '',
                          })
                        }
                      >
                        {storageChoices(disk).map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                      <span className="select-arrow" aria-hidden="true">
                        <IconChevronDown size={14} />
                      </span>
                    </div>
                  </div>

                  <div
                    className="quick-disk-cell is-size"
                    data-label={t('quickDeploy.diskColSize')}
                  >
                    <div
                      className={`quick-disk-stepper${
                        issue.field === 'size' ? ' is-invalid' : ''
                      }`}
                    >
                      <button
                        type="button"
                        className="quick-disk-step"
                        aria-label={t('quickDeploy.diskSizeMinus')}
                        disabled={disabled || disk.size <= 1}
                        onClick={() => adjust(disk, -SIZE_STEP)}
                      >
                        −
                      </button>
                      <input
                        ref={disk.id === focusId ? sizeInputRef : undefined}
                        className="input quick-disk-size-input"
                        type="number"
                        min={1}
                        max={MAX_SIZE_GB}
                        value={disk.size > 0 ? disk.size : ''}
                        disabled={disabled}
                        aria-label={t('quickDeploy.diskColSize')}
                        onChange={(e) => {
                          const next = Number(e.target.value);
                          patch(disk.id, {
                            size: Number.isFinite(next) ? Math.floor(next) : 0,
                          });
                        }}
                      />
                      <span className="quick-disk-unit">GB</span>
                      <button
                        type="button"
                        className="quick-disk-step"
                        aria-label={t('quickDeploy.diskSizePlus')}
                        disabled={disabled || disk.size >= MAX_SIZE_GB}
                        onClick={() => adjust(disk, SIZE_STEP)}
                      >
                        +
                      </button>
                    </div>
                  </div>

                  <div
                    className="quick-disk-cell is-extra"
                    data-label={
                      isVm
                        ? t('quickDeploy.diskColFormat')
                        : t('quickDeploy.diskColMount')
                    }
                  >
                    {isVm ? (
                      <div className="select-wrap">
                        <select
                          className="select quick-disk-select"
                          value={formatForStorage(storage, disk.format)}
                          disabled={disabled || !canFormat}
                          title={
                            canFormat
                              ? undefined
                              : t('quickDeploy.diskFormatHint')
                          }
                          aria-label={t('quickDeploy.diskColFormat')}
                          onChange={(e) =>
                            patch(disk.id, { format: e.target.value })
                          }
                        >
                          {FORMAT_OPTIONS.map((format) => (
                            <option key={format} value={format}>
                              {format}
                            </option>
                          ))}
                        </select>
                        <span className="select-arrow" aria-hidden="true">
                          <IconChevronDown size={14} />
                        </span>
                      </div>
                    ) : (
                      <input
                        className={`input mono quick-disk-mount${
                          issue.field === 'mount' ? ' is-invalid' : ''
                        }`}
                        value={disk.mount}
                        disabled={disabled}
                        placeholder="/data"
                        aria-label={t('quickDeploy.diskColMount')}
                        onChange={(e) =>
                          patch(disk.id, { mount: e.target.value })
                        }
                      />
                    )}
                  </div>

                  <div className="quick-disk-cell is-actions">
                    <IconButton
                      label={t('common.delete')}
                      onClick={() => remove(disk.id)}
                      disabled={disabled}
                    >
                      <IconTrash size={14} />
                    </IconButton>
                  </div>

                  {issue.error || issue.warn ? (
                    <div
                      className={`quick-disk-row-msg${
                        issue.error ? ' is-error' : ' is-warn'
                      }`}
                      role={issue.error ? 'alert' : undefined}
                    >
                      <IconInfo size={12} />
                      <span>{issue.error || issue.warn}</span>
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
          </>
        ) : (
          <button
            type="button"
            className="quick-disk-empty"
            onClick={addDisk}
            disabled={disabled || !storages.length}
          >
            <span className="quick-disk-empty-icon" aria-hidden="true">
              <IconPlus size={16} />
            </span>
            <span className="quick-disk-empty-text">
              <b>{t('quickDeploy.diskEmptyTitle')}</b>
              <span>{t('quickDeploy.diskEmptyBody')}</span>
            </span>
          </button>
        )}

        {guestCount > 1 && disks.length ? (
          <div className="quick-disk-note is-muted">
            <IconInfo size={12} />
            {t('quickDeploy.diskBatchMeta', { n: guestCount })}
          </div>
        ) : null}
      </div>

      <Modal
        open={batchOpen}
        onClose={closeBatch}
        title={t('quickDeploy.batchAddTitle')}
        description={
          isVm
            ? t('quickDeploy.batchAddDescVm')
            : t('quickDeploy.batchAddDescLxc')
        }
        size="lg"
        footer={
          batchResults ? (
            <>
              {batchFailCount > 0 ? (
                <Button variant="secondary" onClick={backToBatchEdit}>
                  {t('quickDeploy.batchAddBack')}
                </Button>
              ) : null}
              <Button variant="primary" onClick={closeBatch}>
                {t('quickDeploy.batchAddDone')}
              </Button>
            </>
          ) : (
            <>
              <Button
                variant="secondary"
                onClick={closeBatch}
                disabled={disabled}
              >
                {t('common.cancel')}
              </Button>
              <Button
                variant="primary"
                onClick={submitBatch}
                disabled={!countValid || batchRows.length === 0}
              >
                {t('quickDeploy.batchAddSubmit', { n: batchRows.length })}
              </Button>
            </>
          )
        }
      >
        {batchResults ? (
          <div className="quick-disk-batch-results">
            <Notice
              tone={
                batchFailCount === 0
                  ? 'success'
                  : batchOkCount === 0
                    ? 'danger'
                    : 'warning'
              }
              title={batchResultTitle}
            >
              <div className="quick-disk-batch-result-list">
                {batchResults.map((result) => (
                  <div
                    key={result.index}
                    className={`quick-disk-batch-result${
                      result.ok ? ' is-ok' : ' is-error'
                    }`}
                  >
                    <span
                      className="quick-disk-batch-result-icon"
                      aria-hidden="true"
                    >
                      {result.ok ? (
                        <IconCheck size={13} />
                      ) : (
                        <IconClose size={13} />
                      )}
                    </span>
                    <span className="quick-disk-batch-result-text">
                      <b>
                        {t('quickDeploy.diskCardTitle', {
                          n: result.index + 1,
                        })}
                      </b>
                      <span>
                        {result.size > 0 ? `${result.size} GB · ` : ''}
                        {result.storage || '—'}
                        {!isVm && result.mount ? ` · ${result.mount}` : ''}
                      </span>
                    </span>
                    <span
                      className={`quick-disk-batch-result-state${
                        result.ok ? ' is-ok' : ' is-error'
                      }`}
                    >
                      {result.ok
                        ? t('quickDeploy.batchAddResultOk')
                        : t('quickDeploy.batchAddResultFail')}
                    </span>
                    {result.error ? (
                      <span className="quick-disk-batch-result-reason">
                        {result.error}
                      </span>
                    ) : null}
                  </div>
                ))}
              </div>
            </Notice>
          </div>
        ) : (
          <div className="quick-disk-batch">
            <div className="quick-disk-batch-top">
              <Field
                label={t('quickDeploy.batchAddCount')}
                htmlFor="quick-disk-batch-count"
                error={countError || undefined}
                hint={t('quickDeploy.batchAddRemaining', {
                  max: remainingSlots,
                })}
              >
                <div className="quick-disk-stepper quick-disk-batch-count">
                  <button
                    type="button"
                    className="quick-disk-step"
                    aria-label={t('quickDeploy.batchAddCountMinus')}
                    disabled={batchRows.length <= 1}
                    onClick={() => stepBatchCount(-1)}
                  >
                    −
                  </button>
                  <input
                    id="quick-disk-batch-count"
                    className="input quick-disk-size-input"
                    type="number"
                    min={1}
                    max={remainingSlots}
                    value={batchCount}
                    aria-label={t('quickDeploy.batchAddCount')}
                    onChange={(e) => onBatchCountInput(e.target.value)}
                    onBlur={onBatchCountBlur}
                  />
                  <button
                    type="button"
                    className="quick-disk-step"
                    aria-label={t('quickDeploy.batchAddCountPlus')}
                    disabled={
                      countValid
                        ? countValue >= remainingSlots
                        : batchRows.length >= remainingSlots
                    }
                    onClick={() => stepBatchCount(1)}
                  >
                    +
                  </button>
                </div>
              </Field>

              <Field
                label={t('quickDeploy.batchAddBulkSize')}
                htmlFor="quick-disk-batch-bulk-size"
                error={bulkSizeError || undefined}
                hint={t('quickDeploy.batchAddBulkHint')}
              >
                <div className="quick-disk-batch-bulk">
                  <div
                    className={`quick-disk-stepper quick-disk-batch-bulk-input${
                      bulkSizeError ? ' is-invalid' : ''
                    }`}
                  >
                    <button
                      type="button"
                      className="quick-disk-step"
                      aria-label={t('quickDeploy.batchAddBulkMinus', {
                        step: SIZE_STEP,
                      })}
                      disabled={!bulkSizeValue || bulkSizeValue <= 1}
                      onClick={() => stepBatchBulkSize(-SIZE_STEP)}
                    >
                      −
                    </button>
                    <input
                      id="quick-disk-batch-bulk-size"
                      className="input quick-disk-size-input"
                      type="number"
                      min={1}
                      max={MAX_SIZE_GB}
                      value={batchBulkSize}
                      aria-label={t('quickDeploy.batchAddBulkSize')}
                      onChange={(e) => onBatchBulkSizeInput(e.target.value)}
                    />
                    <span className="quick-disk-unit">GB</span>
                    <button
                      type="button"
                      className="quick-disk-step"
                      aria-label={t('quickDeploy.batchAddBulkPlus', {
                        step: SIZE_STEP,
                      })}
                      disabled={
                        bulkSizeValue !== null && bulkSizeValue >= MAX_SIZE_GB
                      }
                      onClick={() => stepBatchBulkSize(SIZE_STEP)}
                    >
                      +
                    </button>
                  </div>
                </div>
              </Field>

              <p className="quick-disk-batch-hint">
                {t('quickDeploy.batchAddHint')}
              </p>
            </div>

            <div className="quick-disk-table quick-disk-batch-table">
              <div className="quick-disk-thead" aria-hidden="true">
                <span>{t('quickDeploy.diskColPurpose')}</span>
                <span>{t('quickDeploy.diskColStorage')}</span>
                <span>{t('quickDeploy.diskColSize')}</span>
                <span>
                  {isVm
                    ? t('quickDeploy.diskColFormat')
                    : t('quickDeploy.diskColMount')}
                </span>
                <span className="quick-disk-col-actions">
                  {t('quickDeploy.diskColActions')}
                </span>
              </div>

              {batchRows.map((row, index) => {
                const issue = batchIssues[index];
                const storage = storageOf(row.storage);
                const canFormat = storage
                  ? FILE_STORAGE_TYPES.includes(storage.type)
                  : false;
                return (
                  <div
                    key={row.key}
                    className={`quick-disk-row quick-disk-batch-row${
                      issue.error ? ' is-error' : issue.warn ? ' is-warn' : ''
                    }`}
                  >
                    <div className="quick-disk-purpose">
                      <span className="quick-disk-mark" aria-hidden="true">
                        <IconStorage size={14} />
                      </span>
                      <span className="quick-disk-purpose-text">
                        <span className="quick-disk-purpose-name">
                          {t('quickDeploy.diskCardTitle', { n: index + 1 })}
                        </span>
                      </span>
                    </div>

                    <div
                      className="quick-disk-cell"
                      data-label={t('quickDeploy.diskColStorage')}
                    >
                      <div className="select-wrap">
                        <select
                          className={`select quick-disk-select${
                            issue.field === 'storage' ? ' is-invalid' : ''
                          }`}
                          value={row.storage}
                          aria-label={t('quickDeploy.diskColStorage')}
                          onChange={(e) =>
                            patchBatchRow(row.key, {
                              storage: e.target.value,
                              format: isVm
                                ? formatForStorage(
                                    storageOf(e.target.value),
                                    row.format,
                                  )
                                : '',
                            })
                          }
                        >
                          {batchStorageChoices(row.storage).map((option) => (
                            <option key={option.value} value={option.value}>
                              {option.label}
                            </option>
                          ))}
                        </select>
                        <span className="select-arrow" aria-hidden="true">
                          <IconChevronDown size={14} />
                        </span>
                      </div>
                    </div>

                    <div
                      className="quick-disk-cell"
                      data-label={t('quickDeploy.diskColSize')}
                    >
                      <div
                        className={`quick-disk-stepper${
                          issue.field === 'size' ? ' is-invalid' : ''
                        }`}
                      >
                        <input
                          className="input quick-disk-size-input"
                          type="number"
                          min={1}
                          max={MAX_SIZE_GB}
                          value={row.size}
                          aria-label={t('quickDeploy.diskColSize')}
                          onChange={(e) =>
                            patchBatchRow(row.key, { size: e.target.value })
                          }
                        />
                        <span className="quick-disk-unit">GB</span>
                      </div>
                    </div>

                    <div
                      className="quick-disk-cell"
                      data-label={
                        isVm
                          ? t('quickDeploy.diskColFormat')
                          : t('quickDeploy.diskColMount')
                      }
                    >
                      {isVm ? (
                        <div className="select-wrap">
                          <select
                            className="select quick-disk-select"
                            value={formatForStorage(storage, row.format)}
                            disabled={!canFormat}
                            title={
                              canFormat
                                ? undefined
                                : t('quickDeploy.diskFormatHint')
                            }
                            aria-label={t('quickDeploy.diskColFormat')}
                            onChange={(e) =>
                              patchBatchRow(row.key, { format: e.target.value })
                            }
                          >
                            {FORMAT_OPTIONS.map((format) => (
                              <option key={format} value={format}>
                                {format}
                              </option>
                            ))}
                          </select>
                          <span className="select-arrow" aria-hidden="true">
                            <IconChevronDown size={14} />
                          </span>
                        </div>
                      ) : (
                        <input
                          className={`input mono quick-disk-mount${
                            issue.field === 'mount' ? ' is-invalid' : ''
                          }`}
                          value={row.mount}
                          placeholder="/data"
                          aria-label={t('quickDeploy.diskColMount')}
                          onChange={(e) =>
                            patchBatchRow(row.key, { mount: e.target.value })
                          }
                        />
                      )}
                    </div>

                    <div
                      className="quick-disk-cell is-actions quick-disk-batch-remove"
                    >
                      <IconButton
                        label={t('common.delete')}
                        onClick={() => removeBatchRow(row.key)}
                        disabled={batchRows.length <= 1}
                      >
                        <IconTrash size={14} />
                      </IconButton>
                    </div>

                    {issue.error || issue.warn ? (
                      <div
                        className={`quick-disk-row-msg${
                          issue.error ? ' is-error' : ' is-warn'
                        }`}
                        role={issue.error ? 'alert' : undefined}
                      >
                        <IconInfo size={12} />
                        <span>{issue.error || issue.warn}</span>
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </Modal>
    </>
  );
}

/** 供上层拼请求体 / 表单校验用：磁盘落在「当前节点已经不存在」的存储上 */
export function diskStorageMissing(
  disks: ExtraDisk[],
  storages: Storage[],
): boolean {
  const names = new Set(storages.map((item) => item.storage));
  return disks.some((disk) => !names.has(disk.storage));
}

/** 有没有填错 / 没填完的盘（容量、存储、容器挂载点）：下单前由上层统一拦截 */
export function extraDiskInvalid(
  disks: ExtraDisk[],
  kind: 'qemu' | 'lxc',
): boolean {
  const mounts = new Set<string>();
  for (const disk of disks) {
    if (
      !Number.isInteger(disk.size) ||
      disk.size < 1 ||
      disk.size > MAX_SIZE_GB ||
      !disk.storage
    ) {
      return true;
    }
    if (kind === 'lxc') {
      const mount = disk.mount.trim();
      if (!mount.startsWith('/') || mount.length < 2 || /\s/.test(mount)) {
        return true;
      }
      if (mounts.has(mount)) return true;
      mounts.add(mount);
    }
  }
  return false;
}
