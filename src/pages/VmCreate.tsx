/* ==========================================================================
   pvecenter — 新建虚拟机（独立整页）
   --------------------------------------------------------------------------
   列表页的「创建虚拟机」、仪表盘工作台的快捷入口都落到这里（路由 /vms/new）。
   页面本身只管导航与返回：表单、校验、提交都在 VmCreateWizard 里，与列表页
   时期的弹窗共用同一套逻辑。

   创建成功后回到**列表**而不是详情页：建完一台接着往往还要再建一台，或者要
   对照着看新机器和旁边几台（命名、规格、IP 段），停在列表上比被带去某台机器
   的详情更顺手。结果本身不会丢 —— 逐台结论随导航 state 带到列表，显示在列表
   顶上的结果卡里（见 components/CreateResultNotice），形状与批量操作的结果
   提示一致。
   ========================================================================== */

import { useCallback, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router';
import { useQueryClient } from '@tanstack/react-query';
import { VmCreateWizard } from '../components/VmCreateWizard';
import {
  singleCreateResult,
  type CreateResultPayload,
} from '../utils/createResult';
import { takeCreateDraft } from '../utils/createDraft';
import type { DiskResult } from '../api/types';

export function VmCreate() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [params] = useSearchParams();
  /* 「去准备模板」回来时（?resume=1）取回那一趟留下的草稿：读完即删，
     所以只在挂载时取一次。表单怎么落回由向导负责（见 VmCreateWizard）。 */
  const [resume] = useState(() =>
    params.get('resume') === '1' ? takeCreateDraft('qemu') : null,
  );
  /* 成功后 onCreated 先跳列表、向导随后还会调 onClose：用这个标记把后一次
     跳转挡掉，否则会被换成一次不带结果卡的列表跳转。 */
  const doneRef = useRef(false);

  /* 从容器页切过来时会带 ?mode=，只在挂载时读一次；没带就交给向导自己判断
     （管理员没配规格时向导会退回自定义） */
  const initialModeRef = useRef<'quick' | 'custom' | undefined>(
    params.get('mode') === 'custom'
      ? 'custom'
      : params.get('mode') === 'quick'
        ? 'quick'
        : undefined,
  );

  /* 切到容器创建：把当前模式带过去，落地页不必再选一次 */
  const onSwitchKind = useCallback(
    (kind: 'qemu' | 'lxc', mode: 'quick' | 'custom') => {
      if (kind === 'lxc') navigate(`/lxc/new?mode=${mode}`);
    },
    [navigate],
  );

  /** 建完回到列表，并把结果卡带过去 */
  const backToCreateList = useCallback(
    (payload: CreateResultPayload) => {
      doneRef.current = true;
      navigate('/vms', {
        replace: true,
        state: { createResult: payload },
      });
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
      /* 勾了「接入安全管控」的机器在创建那一刻就登记成受管主机，而端口进程 /
         安全基线 / SSH 安全三页的总览都有几分钟缓存。原先这一步在列表页的
         创建回调里做，创建搬到独立页面后得跟着一起搬过来。 */
      void queryClient.invalidateQueries({ queryKey: ['ports'] });
      void queryClient.invalidateQueries({ queryKey: ['baseline'] });
      void queryClient.invalidateQueries({ queryKey: ['ssh'] });
      backToCreateList(
        singleCreateResult('qemu', vmid, node, name, warn, diskResults),
      );
    },
    [backToCreateList, queryClient],
  );

  /* 批量下发逐台落定：结果卡里是整批的逐台结论 */
  const onBatchFinished = useCallback(
    (payload: CreateResultPayload) => backToCreateList(payload),
    [backToCreateList],
  );

  const onClose = useCallback(() => {
    if (doneRef.current) return;
    navigate('/vms');
  }, [navigate]);

  return (
    <VmCreateWizard
      open
      onClose={onClose}
      onCreated={onCreated}
      onBatchFinished={onBatchFinished}
      initialMode={initialModeRef.current}
      onSwitchKind={onSwitchKind}
      resume={resume ?? undefined}
    />
  );
}
