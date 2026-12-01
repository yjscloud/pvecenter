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

   交互：**不做弹窗**。点「添加硬盘」就在表格里追加一行，容量用「− / +」步进，
   存储、格式 / 挂载点都是行内控件，改完即生效；删除即移除该行。校验结果
   直接写在行下方（容量越界、存储已不可用、挂载点重复或超量），不阻断继续
   编辑，但会让下单按钮给出明确拦截。窄屏时表格折成两列，列名收进单元格上方。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import { Button, IconButton } from './ui/Button';
import {
  IconChevronDown,
  IconInfo,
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

  /* 新挂载点默认接着 /data 往后排，避免连着加两块时路径撞车 */
  const nextMount = () => {
    const used = new Set(disks.map((disk) => disk.mount));
    if (!used.has('/data')) return '/data';
    for (let index = 2; index <= MAX_DISKS + 1; index += 1) {
      const path = `/data-${index}`;
      if (!used.has(path)) return path;
    }
    return `/data-${disks.length + 1}`;
  };

  const addDisk = () => {
    if (disabled || !storages.length || disks.length >= MAX_DISKS) return;
    const storage = defaultFor(defaultStorage);
    const disk: ExtraDisk = {
      id: uid(),
      size: DEFAULT_SIZE_GB,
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

  return (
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
