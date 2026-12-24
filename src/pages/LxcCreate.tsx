/* ==========================================================================
   pvecenter — 新建容器（独立整页）
   --------------------------------------------------------------------------
   与虚拟机创建页平行（路由 /lxc/new）：容器走「系统模板 + rootfs」，不共用
   虚拟机那张表单，只共用页面骨架（见 components/CreatePageLayout）。

   「模板 → 系统模板」卡片上的「创建容器」跳过来时会带三个查询参数
   （template / node / connection）：模板是**节点级**资源，少了节点那一段，
   选中的 volid 不在当前节点的模板列表里，下拉会显示成空值。三个值只在页面
   首次挂载时落进表单，之后完全归用户。

   创建成功后与虚拟机一致：回**列表**并带上结果卡（见 CreateResultNotice），
   不直接跳详情。
   ========================================================================== */

import { useCallback, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router';
import { LxcCreateWizard } from '../components/LxcCreateWizard';
import {
  singleCreateResult,
  type CreateResultPayload,
} from '../utils/createResult';
import { takeCreateDraft } from '../utils/createDraft';
import type { DiskResult } from '../api/types';

export function LxcCreate() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  /* 「去准备模板」回来时（?resume=1）取回那一趟留下的草稿：读完即删，
     所以只在挂载时取一次。表单怎么落回由向导负责（见 LxcCreateWizard）。 */
  const [resume] = useState(() =>
    params.get('resume') === '1' ? takeCreateDraft('lxc') : null,
  );

  /* 只在挂载时读一次：之后地址栏再怎么变（用户手动改 URL）也不该把表单冲掉 */
  const presetRef = useRef({
    template: params.get('template') ?? undefined,
    node: params.get('node') ?? undefined,
    connection: params.get('connection') ?? undefined,
  });

  /* 从虚拟机页切过来时带 ?mode=，同样只在挂载时读一次 */
  const initialModeRef = useRef<'quick' | 'custom' | undefined>(
    params.get('mode') === 'custom'
      ? 'custom'
      : params.get('mode') === 'quick'
        ? 'quick'
        : undefined,
  );

  /* 切到虚拟机创建：把当前模式带过去，落地页不必再选一次 */
  const onSwitchKind = useCallback(
    (kind: 'qemu' | 'lxc', mode: 'quick' | 'custom') => {
      if (kind === 'qemu') navigate(`/vms/new?mode=${mode}`);
    },
    [navigate],
  );

  /* 成功后 onCreated 先跳列表、向导随后还会调 onClose：用这个标记把后一次
     跳转挡掉，否则会被换成一次不带结果卡的列表跳转。 */
  const doneRef = useRef(false);

  const backToCreateList = useCallback(
    (payload: CreateResultPayload) => {
      doneRef.current = true;
      navigate('/lxc', { replace: true, state: { createResult: payload } });
    },
    [navigate],
  );

  const onCreated = useCallback(
    (
      vmid: number,
      node?: string,
      name?: string,
      warn?: string,
      diskResults?: DiskResult[],
    ) => {
      backToCreateList(
        singleCreateResult('lxc', vmid, node, name, warn, diskResults),
      );
    },
    [backToCreateList],
  );

  const onBatchFinished = useCallback(
    (payload: CreateResultPayload) => backToCreateList(payload),
    [backToCreateList],
  );

  const onClose = useCallback(() => {
    if (doneRef.current) return;
    navigate('/lxc');
  }, [navigate]);

  return (
    <LxcCreateWizard
      open
      onClose={onClose}
      onCreated={onCreated}
      onBatchFinished={onBatchFinished}
      initialTemplate={presetRef.current.template}
      initialNode={presetRef.current.node}
      initialConnection={presetRef.current.connection}
      initialMode={initialModeRef.current}
      onSwitchKind={onSwitchKind}
      resume={resume ?? undefined}
    />
  );
}
