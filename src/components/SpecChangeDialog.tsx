/* ==========================================================================
   pvecenter — 规格变更弹窗（虚拟机 / 容器）

   一台已经交付的机器要「长大一点」：2C4G100G → 4C8G100G，或者反过来降配。
   这件事有三个与创建时完全不同的约束，界面必须把它们摆在明面上：

   1. **磁盘只能增不能减**（PVE 不支持缩盘）。所以预设规格的盘比当前小时，卡片上
      写的是「系统盘保持 100G，仅调整为 2C4G」——行仍然可选，只是这次不改盘；
      自定义模式直接填一个更小的盘则直接拦下。
   2. **虚拟机的核数 / 内存要重启才生效**。配置会立刻写进 PVE，客户机里仍是
      旧值；这里提醒一次，并给一个显式的「变更后立即重启」勾选（停机的机器
      则是立即启动）。容器由 cgroup 热更新，不需要重启。
   3. **额度按「改完之后」的样子算一次**。降配不会退额度，但也不能靠降配把
      额度腾出来再涨回去 —— 判定在后端，这里只负责把目标值说清楚。

   预设规格列表直接复用创建向导的 SpecPicker（同一套档位分组 / 搜索 / 密集行），
   只额外给它 `notes`：把「磁盘保持」写进行内说明，而不是另起一套卡片。
   ========================================================================== */

import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { configApi, lxcApi, vmsApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { useAuth } from '../hooks/useAuth';
import { useTaskRunner } from '../hooks/useTaskRunner';
import { useT, type MessageKey } from '../i18n';
import { Button } from './ui/Button';
import { Checkbox, Field, Input, SegmentedControl } from './ui/Input';
import { Modal } from './ui/Modal';
import { Notice } from './ui/EmptyState';
import { SpecPicker } from './SpecPicker';
import { DiffTile, SpecDiffPanel, diffState } from './SpecDiff';
import { IconCpu, IconDisk, IconMemory } from './Icons';
import type {
  GuestSpecInfo,
  ResourceSpec,
  SpecChangeWarning,
} from '../api/types';

const gb = (mb: number) => Math.round(mb / 1024);

const WARN_KEYS: Record<string, MessageKey> = {
  reboot_required: 'specChange.warn.reboot_required',
  fs_grow_in_guest: 'specChange.warn.fs_grow_in_guest',
  memory_decrease_oom_risk: 'specChange.warn.memory_decrease_oom_risk',
  sockets_adjusted: 'specChange.warn.sockets_adjusted',
  balloon_clamped: 'specChange.warn.balloon_clamped',
  vcpus_clamped: 'specChange.warn.vcpus_clamped',
  disk_size_unknown: 'specChange.warn.disk_size_unknown',
  disk_not_found: 'specChange.warn.disk_not_found',
};

/** 提示文案由 code 决定；不认识的 code 不显示（后端可能比前端新） */
export function specWarningText(
  warning: SpecChangeWarning,
  t: (key: MessageKey) => string,
): string {
  const key = WARN_KEYS[warning.code];
  return key ? t(key) : '';
}

export interface SpecChangeDialogProps {
  open: boolean;
  onClose: () => void;
  /** qemu = 虚拟机（vm.* 接口），lxc = 容器（ct.* 接口） */
  kind: 'qemu' | 'lxc';
  node: string;
  vmid: number;
  /** 标题里用的机器名 */
  name: string;
  /** 成功后刷新详情 / 列表 */
  onDone?: () => void;
}

export function SpecChangeDialog({
  open,
  onClose,
  kind,
  node,
  vmid,
  name,
  onDone,
}: SpecChangeDialogProps) {
  const t = useT();
  const runner = useTaskRunner();
  const { hasPermission } = useAuth();
  const isVm = kind === 'qemu';
  /* 自定义值（手填核数 / 内存 / 磁盘）是独立权限：预设规格仍只要求「修改配置」，
     后端同样按 xxx.config.custom 把这一道关。 */
  const canCustom = hasPermission(
    isVm ? 'vm.config.custom' : 'ct.config.custom',
  );

  const infoQuery = useQuery({
    queryKey: ['guest-spec', isVm ? 'vm' : 'lxc', node, vmid],
    queryFn: () =>
      isVm ? vmsApi.getSpec(node, vmid) : lxcApi.getSpec(node, vmid),
    enabled: open,
    staleTime: 0,
    retry: false,
  });

  /* 预设规格目录与创建向导共用一份缓存（`['config','specs']`）—— 管理员刚在设置里
     改过，打开这个弹窗就该看到新值 */
  const catalogQuery = useQuery({
    queryKey: ['config', 'specs'],
    queryFn: configApi.getSpecs,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  const info: GuestSpecInfo | undefined = infoQuery.data;
  const specs = useMemo(
    () =>
      (catalogQuery.data?.specs ?? []).filter(
        (item) => item.kind === (isVm ? 'vm' : 'lxc') || item.kind === 'both',
      ),
    [catalogQuery.data, isVm],
  );

  const [mode, setMode] = useState<'spec' | 'custom'>('spec');
  const [specId, setSpecId] = useState('');
  const [cores, setCores] = useState('');
  const [memoryGb, setMemoryGb] = useState('');
  const [diskGb, setDiskGb] = useState('');
  const [restartAfter, setRestartAfter] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  /** 首次拿到读数时填初值；之后用户改过的值不覆盖 */
  const [seeded, setSeeded] = useState(false);

  useEffect(() => {
    if (!open) {
      setSeeded(false);
      setError('');
      setBusy(false);
      setRestartAfter(false);
      setMode('spec');
      return;
    }
    if (!info || seeded) return;
    setCores(String(info.current.cores));
    setMemoryGb(String(gb(info.current.memory_mb)));
    setDiskGb(info.current.disk_gb != null ? String(info.current.disk_gb) : '');
    /* 正好等于某个预设规格时预选它（那说明「不改」）；否则不预选 —— 改规格是
       有副作用的操作，至少让用户亲手点一下目标，而不是两次点击就改掉。 */
    setSpecId(info.matched_spec_id ?? '');
    setSeeded(true);
  }, [open, info, seeded]);

  /* 选中项对应的预设规格被管理员删掉时清空选择，不擅自换成另一条 */
  useEffect(() => {
    if (!open || !specId || !specs.length) return;
    if (!specs.some((item) => item.id === specId)) setSpecId('');
  }, [open, specs, specId]);

  const current = info?.current;
  const selectedSpec: ResourceSpec | undefined = specs.find((s) => s.id === specId);

  /** 预设规格的盘比当前盘小时保持原盘 —— 与后端 `_spec_target` 同一口径 */
  const specTargetDisk = (spec: ResourceSpec): number | null => {
    if (!current) return spec.disk;
    if (current.disk_gb == null) return spec.disk;
    return Math.max(current.disk_gb, spec.disk);
  };

  const notes = useMemo(() => {
    const out: Record<string, string> = {};
    if (!current || current.disk_gb == null) return out;
    for (const spec of specs) {
      if (spec.disk < current.disk_gb) {
        out[spec.id] = t('specChange.diskKept', {
          disk: current.disk_gb,
          cores: spec.cores,
          mem: gb(spec.memory),
        });
      } else if (spec.disk > current.disk_gb) {
        out[spec.id] = t('specChange.diskGrow', { disk: spec.disk });
      }
    }
    return out;
  }, [current, specs, t]);

  const customCores = Number(cores);
  const customMemoryMb =
    memoryGb.trim() === '' ? NaN : Math.round(Number(memoryGb) * 1024);
  const customDisk = diskGb.trim() === '' ? NaN : Number(diskGb);

  const customDiskError =
    current?.disk_gb != null &&
    Number.isFinite(customDisk) &&
    customDisk < current.disk_gb
      ? t('specChange.diskShrink', { n: current.disk_gb })
      : '';

  /* 系统盘容量读不到时允许留空（表示「不动盘」）；读得到时必须给一个
     不小于当前的值 —— 空着提交等于把「不改」和「填错」混成一件事。 */
  const customDiskValid =
    diskGb.trim() === ''
      ? current?.disk_gb == null
      : Number.isFinite(customDisk) && customDisk >= 1;

  const customError = !Number.isFinite(customCores) || customCores < 1
    ? t('specChange.badNumber')
    : !Number.isFinite(customMemoryMb) || customMemoryMb < 128
      ? t('specChange.badNumber')
      : !customDiskValid
        ? t('specChange.badNumber')
        : customDiskError;

  /** 目标三元组（预设规格 / 自定义），null 表示还算不出来 */
  const target = useMemo(() => {
    if (!current) return null;
    if (mode === 'spec') {
      if (!selectedSpec) return null;
      return {
        cores: selectedSpec.cores,
        memory_mb: selectedSpec.memory,
        disk_gb: specTargetDisk(selectedSpec),
      };
    }
    if (customError) return null;
    return {
      cores: customCores,
      memory_mb: customMemoryMb,
      disk_gb: Number.isFinite(customDisk) ? customDisk : null,
    };
  }, [current, mode, selectedSpec, customCores, customMemoryMb, customDisk, customError]);

  const changed = Boolean(
    current &&
      target &&
      (target.cores !== current.cores ||
        target.memory_mb !== current.memory_mb ||
        (current.disk_gb == null
          ? target.disk_gb != null
          : target.disk_gb !== current.disk_gb)),
  );

  /* 需要重启才生效的只有虚拟机；容器在线生效 */
  const needsReboot = isVm && changed;
  const blocked = Boolean(info?.template || info?.lock);

  /** 一项资源的「当前 → 变更后」：数值、方向、增减量一次算好 */
  const mkDiff = (from: number | null, to: number | null, unit: string) => {
    const state = diffState(from, to);
    const delta = from != null && to != null ? Math.abs(to - from) : 0;
    const chip =
      state === 'up'
        ? `+${delta}${unit}`
        : state === 'down'
          ? `−${delta}${unit}`
          : state === 'same'
            ? t('specChange.diffSame')
            : '—';
    return {
      state,
      chip,
      from: from != null ? `${from}${unit}` : '—',
      to: to != null ? `${to}${unit}` : '—',
    };
  };

  const diffRows =
    current && target
      ? {
          cpu: mkDiff(current.cores, target.cores, 'C'),
          mem: mkDiff(gb(current.memory_mb), gb(target.memory_mb), 'G'),
          disk: mkDiff(current.disk_gb, target.disk_gb, 'G'),
        }
      : null;

  /* 预设规格的盘比当前小 → 目标盘被保留：单独说明一句「为什么没变」 */
  const diskKept = Boolean(
    diffRows?.disk.state === 'same' &&
      mode === 'spec' &&
      selectedSpec &&
      current?.disk_gb != null &&
      selectedSpec.disk < current.disk_gb,
  );

  const submit = async () => {
    if (!target || !changed || blocked) return;
    setError('');
    setBusy(true);
    try {
      const body =
        mode === 'spec' && selectedSpec
          ? { spec_id: selectedSpec.id, restart_after: restartAfter }
          : {
              cores: target.cores,
              memory_mb: target.memory_mb,
              ...(current?.disk_gb == null
                ? { disk_gb: target.disk_gb ?? undefined }
                : target.disk_gb != null && target.disk_gb > current.disk_gb
                  ? { disk_gb: target.disk_gb }
                  : {}),
              restart_after: restartAfter,
            };
      await runner.run(
        isVm
          ? vmsApi.changeSpec(node, vmid, body)
          : lxcApi.changeSpec(node, vmid, body),
        {
          title: t('specChange.taskTitle', { name }),
          node,
          invalidate: [
            [isVm ? 'vm' : 'lxc', node, vmid],
            ['vms'],
            ['lxc'],
            ['cluster'],
          ],
        },
      );
      onDone?.();
      onClose();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('specChange.title')}
      description={name}
      size="lg"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={() => void submit()}
            loading={busy}
            disabled={
              !changed || (mode === 'custom' && Boolean(customError)) || blocked
            }
          >
            {t('specChange.confirm')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-16">
        {/* ---- 读不到现状：直接给错误，不摆一个填不了的表单 ---- */}
        {infoQuery.isError ? (
          <Notice tone="warning" title={t('specChange.failed')}>
            {errorMessage(infoQuery.error)}
          </Notice>
        ) : null}

        {info?.template ? (
          <Notice tone="warning" title={t('specChange.template')}>
            {t('specChange.templateHint')}
          </Notice>
        ) : null}
        {info?.lock ? (
          <Notice tone="warning" title={t('specChange.lockTitle')}>
            {t('specChange.lock', { lock: info.lock })}
          </Notice>
        ) : null}

        {current ? (
          <div className="card card-padded">
            <div className="flex items-center gap-12 flex-wrap">
              <span className="text-muted">{t('specChange.current')}</span>
              <strong className="mono">
                {current.cores}C / {gb(current.memory_mb)}G
              </strong>
              <span className="text-muted">·</span>
              <span className="mono">
                {current.disk_gb != null
                  ? `${current.disk_gb}G`
                  : t('specChange.diskUnknown')}
              </span>
            </div>
          </div>
        ) : null}

        {/* ---- 目标来源：预设规格 / 自定义（自定义需 xxx.config.custom 权限） ---- */}
        {canCustom ? (
          <SegmentedControl
            value={mode}
            onChange={(value) => setMode(value as 'spec' | 'custom')}
            options={[
              { label: t('specChange.modeSpec'), value: 'spec' },
              { label: t('specChange.modeCustom'), value: 'custom' },
            ]}
          />
        ) : null}

        {mode === 'spec' ? (
          specs.length ? (
            <SpecPicker
              specs={specs}
              value={specId}
              onChange={setSpecId}
              notes={notes}
            />
          ) : (
            <Notice tone="info" title={t('specChange.noSpecs')}>
              {t('specChange.noSpecsBody')}
            </Notice>
          )
        ) : (
          <div className="flex flex-col gap-12">
            <div className="flex gap-12 flex-wrap">
              <div className="flex-1" style={{ minWidth: 150 }}>
                <Field label={t('specChange.cores')}>
                  <Input
                    type="number"
                    min={1}
                    max={128}
                    value={cores}
                    onChange={(e) => setCores(e.target.value)}
                    mono
                  />
                </Field>
              </div>
              <div className="flex-1" style={{ minWidth: 150 }}>
                <Field label={t('specChange.memory')}>
                  <Input
                    type="number"
                    min={1}
                    max={1024}
                    value={memoryGb}
                    onChange={(e) => setMemoryGb(e.target.value)}
                    mono
                  />
                </Field>
              </div>
              <div className="flex-1" style={{ minWidth: 150 }}>
                <Field
                  label={t('specChange.disk')}
                  error={customDiskError || undefined}
                >
                  <Input
                    type="number"
                    min={1}
                    max={65536}
                    value={diskGb}
                    onChange={(e) => setDiskGb(e.target.value)}
                    mono
                  />
                </Field>
              </div>
            </div>
            <div className="text-muted fs-sm">{t('specChange.diskHint')}</div>
          </div>
        )}

        {/* ---- 变更前 → 变更后：三张对照卡，方向与增减量直接读出来 ---- */}
        {diffRows && current && target ? (
          <SpecDiffPanel title={t('specChange.diffTitle')}>
            <DiffTile
              icon={<IconCpu size={14} />}
              label={t('specChange.colCpu')}
              from={diffRows.cpu.from}
              to={diffRows.cpu.to}
              state={diffRows.cpu.state}
              chip={diffRows.cpu.chip}
              beforeLabel={t('specChange.current')}
              afterLabel={t('specChange.diffAfter')}
              aria={t('specChange.diffAria', {
                label: t('specChange.colCpu'),
                from: diffRows.cpu.from,
                to: diffRows.cpu.to,
                delta: diffRows.cpu.chip,
              })}
            />
            <DiffTile
              icon={<IconMemory size={14} />}
              label={t('specChange.colMem')}
              from={diffRows.mem.from}
              to={diffRows.mem.to}
              state={diffRows.mem.state}
              chip={diffRows.mem.chip}
              beforeLabel={t('specChange.current')}
              afterLabel={t('specChange.diffAfter')}
              aria={t('specChange.diffAria', {
                label: t('specChange.colMem'),
                from: diffRows.mem.from,
                to: diffRows.mem.to,
                delta: diffRows.mem.chip,
              })}
            />
            <DiffTile
              icon={<IconDisk size={14} />}
              label={t('specChange.colDisk')}
              from={diffRows.disk.from}
              to={diffRows.disk.to}
              state={diffRows.disk.state}
              chip={diffRows.disk.chip}
              note={diskKept ? t('specChange.diffKeptNote') : undefined}
              beforeLabel={t('specChange.current')}
              afterLabel={t('specChange.diffAfter')}
              aria={t('specChange.diffAria', {
                label: t('specChange.colDisk'),
                from: diffRows.disk.from,
                to: diffRows.disk.to,
                delta: diffRows.disk.chip,
              })}
            />
          </SpecDiffPanel>
        ) : null}

        {/* ---- 变更前就能预见的副作用（与后端返回的 warnings 同一套文案） ---- */}
        {target && current && target.memory_mb < current.memory_mb ? (
          <Notice tone="warning">
            {t('specChange.warn.memory_decrease_oom_risk')}
          </Notice>
        ) : null}
        {isVm &&
        target?.disk_gb != null &&
        current?.disk_gb != null &&
        target.disk_gb > current.disk_gb ? (
          <Notice tone="info">{t('specChange.warn.fs_grow_in_guest')}</Notice>
        ) : null}
        {current &&
        current.sockets > 1 &&
        target &&
        target.cores !== current.cores &&
        target.cores % current.sockets !== 0 ? (
          <Notice tone="warning">{t('specChange.warn.sockets_adjusted')}</Notice>
        ) : null}

        {/* ---- 重启提醒 + 显式勾选 ---- */}
        {needsReboot ? (
          <div className="flex flex-col gap-8">
            <Notice
              tone="warning"
              title={t('specChange.restartTitle')}
            >
              {t('specChange.restartVm')}
            </Notice>
            <Checkbox
              label={t(
                info?.running
                  ? 'specChange.restartAfter'
                  : 'specChange.restartAfterStopped',
              )}
              checked={restartAfter}
              onChange={(e) => setRestartAfter(e.target.checked)}
            />
          </div>
        ) : null}
        {!isVm ? (
          <div className="flex flex-col gap-8">
            <Notice tone="info" title={t('specChange.restartTitle')}>
              {t('specChange.restartCt')}
            </Notice>
            {changed ? (
              <Checkbox
                label={t(
                  info?.running
                    ? 'specChange.restartAfter'
                    : 'specChange.restartAfterStopped',
                )}
                checked={restartAfter}
                onChange={(e) => setRestartAfter(e.target.checked)}
              />
            ) : null}
          </div>
        ) : null}

        {!changed && target && !blocked ? (
          <div className="text-muted fs-sm">{t('specChange.noChange')}</div>
        ) : null}
        {error ? (
          <Notice tone="warning" title={t('specChange.failed')}>
            {error}
          </Notice>
        ) : null}
      </div>
    </Modal>
  );
}
