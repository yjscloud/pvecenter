/* ==========================================================================
   节点补充信息：管理地址、PVE 版本、面板侧备注

   这些都不是 PVE 节点列表直接返回的字段：
   - 地址：来自 /nodes/{node}/network，取带网关的管理地址
   - 版本：来自 /nodes/{node}/status 的 pveversion
   - 备注：PVE 没有该字段，由面板自行存储（/api/node-notes）
   ========================================================================== */

import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { nodeNotesApi, nodesApi } from '../api/endpoints';
import { errorMessage } from '../api/client';
import { useToast } from '../hooks/useToast';
import { useAuth } from '../hooks/useAuth';
import { useT } from '../i18n';
import type { NetworkInterface } from '../api/types';

/** 从节点网卡列表中挑一个管理地址（优先带网关的） */
export function pickNodeAddress(ifaces?: NetworkInterface[]): string {
  if (!ifaces || ifaces.length === 0) return '';
  const withGateway = ifaces.find((i) => i.address && i.gateway);
  if (withGateway?.address) return withGateway.address;
  const any = ifaces.find(
    (i) => i.address && i.address !== '127.0.0.1' && !i.address.startsWith('169.254'),
  );
  return any?.address ?? '';
}

/** 节点备注（面板侧） */
export function useNodeNotes() {
  return useQuery({
    queryKey: ['node-notes'],
    queryFn: nodeNotesApi.get,
    staleTime: 60_000,
    retry: false,
  });
}

/** 按需拉取节点的地址与 PVE 版本（离线节点不查 status）。

 *  ``connectionId`` 必传于多台 PVE 合并展示的场景：不同主机的节点可能同名，
 *  不带连接标识就会取到「当前连接」那台的数据。
 */
export function useNodeMeta(node: string, online: boolean, connectionId?: string) {
  const statusQuery = useQuery({
    queryKey: ['nodes', connectionId ?? '', node, 'status'],
    queryFn: () => nodesApi.status(node, connectionId),
    enabled: online,
    staleTime: 120_000,
    retry: false,
  });
  const networkQuery = useQuery({
    queryKey: ['nodes', connectionId ?? '', node, 'network'],
    queryFn: () => nodesApi.network(node, connectionId),
    staleTime: 300_000,
    retry: false,
  });

  // pveversion 形如 "pve-manager/8.4.0/ec58e45e1bcdf2ac"，只取版本号部分
  const raw = statusQuery.data?.pveversion as string | undefined;
  const version = raw ? raw.split('/')[1] || raw : '';

  return {
    version,
    address: pickNodeAddress(networkQuery.data ?? undefined),
  };
}

/* ---------------------------------------------------------------------------
   备注编辑（失焦或回车保存）
   --------------------------------------------------------------------------- */

/**
 * 备注的存储键：``连接id|节点名``。
 *
 * 节点名在每套 PVE 上都是本地的，两台主机默认安装名都可能叫 ``pve1``：
 * 只按节点名存一份，编辑一边就会覆盖另一边。连接 id 为空（单连接部署）时
 * 键是 ``|pve1``，与旧版本只写 ``pve1`` 的键并存 —— 读的时候回落兼容。
 */
export function nodeNoteKey(
  connectionId: string | null | undefined,
  node: string,
): string {
  return `${connectionId ?? ''}|${node}`;
}

/** 读备注：新键优先，旧版本「只按节点名」的键回落（历史备注不丢）。 */
export function readNodeNote(
  notes: Record<string, string> | undefined,
  connectionId: string | null | undefined,
  node: string,
): string {
  if (!notes) return '';
  return notes[nodeNoteKey(connectionId, node)] ?? notes[node] ?? '';
}

export function NodeNoteField({
  node,
  connectionId,
  canEdit,
}: {
  node: string;
  /** 节点所属连接；多连接部署必须传，否则同名节点共用一条备注 */
  connectionId?: string;
  canEdit: boolean;
}) {
  const t = useT();
  const qc = useQueryClient();
  const toast = useToast();
  const notesQuery = useNodeNotes();
  const { hasPermission } = useAuth();
  /* 平台管理员默认写全局；只有租户设置权限的账号默认写本租户。 */
  const canWriteGlobal = hasPermission('settings.manage');
  const canWriteTenant = hasPermission('tenant.settings.manage');
  const [scope, setScope] = useState<'global' | 'tenant'>(
    canWriteGlobal ? 'global' : 'tenant',
  );
  /* 读到的是租户覆盖时，默认也写本租户：否则管理员改一条「看起来是本租户的」
     备注，实际写进全局，其它租户的显示会跟着变，而界面上没有任何提示。 */
  const source = notesQuery.data?.source ?? 'global';
  useEffect(() => {
    if (source === 'tenant' && canWriteTenant) setScope('tenant');
    else if (canWriteGlobal) setScope('global');
  }, [source, canWriteGlobal, canWriteTenant]);
  const saved = readNodeNote(notesQuery.data?.notes, connectionId, node);
  const [draft, setDraft] = useState(saved);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft(saved);
  }, [saved]);

  async function save() {
    if (draft === saved) return;
    setSaving(true);
    try {
      const next: Record<string, string> = {
        ...(notesQuery.data?.notes ?? {}),
        [nodeNoteKey(connectionId, node)]: draft,
      };
      /* 旧键（只有节点名）不再保留：留着会让「另一台同名节点」继续显示这份
         备注，看起来像拆开没生效。旧值已经迁移到当前连接这一条上了。 */
      if (notesQuery.data?.notes?.[node] !== undefined) delete next[node];
      await nodeNotesApi.save(next, scope);
      await qc.invalidateQueries({ queryKey: ['node-notes'] });
      toast.success(t('nodeMeta.saved'), t('nodeMeta.savedDetail', { node }));
    } catch (err) {
      toast.error(t('nodeMeta.saveFailed'), errorMessage(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      /* 卡片整体可点击跳转详情，这里阻止冒泡，避免点输入框被导航走 */
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
    >
      <div className="input-wrap">
        {canWriteGlobal && canWriteTenant ? (
          <select
            className="input"
            style={{ maxWidth: 92, marginRight: 6 }}
            aria-label={t('nodeMeta.scopeAria')}
            value={scope}
            disabled={saving}
            onChange={(e) => setScope(e.target.value as 'global' | 'tenant')}
          >
            <option value="global">{t('nodeMeta.scopeGlobal')}</option>
            <option value="tenant">{t('nodeMeta.scopeTenant')}</option>
          </select>
        ) : null}
        <input
          className="input"
          value={draft}
          disabled={!canEdit || saving}
          placeholder={
            canEdit
              ? t('nodeMeta.placeholderEdit')
              : t('nodeMeta.placeholderEmpty')
          }
          aria-label={t('nodeMeta.aria', { node })}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={() => void save()}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              (e.target as HTMLInputElement).blur();
            }
          }}
        />
      </div>
      {/* 生效来源：租户覆盖存在时显示的是本租户那一份，否则回落全局。
          不显示的话，「为什么另一台同名节点/别的租户看到的备注不一样」无从判断。 */}
      {notesQuery.data ? (
        <div
          className="fs-xs text-muted"
          style={{ marginTop: 2 }}
          title={t('nodeMeta.sourceHint')}
        >
          {source === 'tenant'
            ? t('nodeMeta.sourceTenant')
            : t('nodeMeta.sourceGlobal')}
        </div>
      ) : null}
    </div>
  );
}
