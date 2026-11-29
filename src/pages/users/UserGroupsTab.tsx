/* ==========================================================================
   pvecenter — 用户组页签（/users?tab=groups）
   --------------------------------------------------------------------------
   「一组人」是归属与授权的中间层：机器可以归给组，权限也可以按组描述。
   组不跨租户 —— 成员必须与组同租户（后端在 app.usergroups.add_member 里
   再校验一次，界面这层只是提前把不合格的人过滤掉）。

   交互与租户页签保持一致：概览带 + 列表，点击某一行打开操作弹窗，
   弹窗内用页签分开「成员」与「设置」。列表本身不承载详情，页面始终干净。
   ========================================================================== */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { nodeScopeApi, nodesApi, tenantsApi, userGroupsApi, usersApi } from '../../api/endpoints';
import { errorMessage } from '../../api/client';
import type { QuotaLimits, TenantOut, UserGroupMember, UserGroupOut, UserOut } from '../../api/types';
import { invalidateQuota } from '../../hooks/quotaCache';
import { useAuth } from '../../hooks/useAuth';
import { useToast } from '../../hooks/useToast';
import { useRoleLabel } from '../../hooks/useRoleLabel';
import { useT } from '../../i18n';
import { formatDateTime } from '../../utils/format';
import { roleMeta } from '../../utils/status';
import { QuotaEditor } from '../../components/QuotaEditor';
import { Badge } from '../../components/ui/Badge';
import { Button, IconButton } from '../../components/ui/Button';
import { Card, CardHeader } from '../../components/ui/Card';
import { Modal } from '../../components/ui/Modal';
import { ConfirmDialog } from '../../components/ui/ConfirmDialog';
import { Field, Input, SegmentedControl, Select, Switch, Textarea } from '../../components/ui/Input';
import { EmptyState, ErrorState, Notice } from '../../components/ui/EmptyState';
import { UserPickerDialog } from './UserPickerDialog';
import {
  IconCheck,
  IconChevronRight,
  IconEdit,
  IconEyeOff,
  IconFolder,
  IconPlus,
  IconSearch,
  IconShield,
  IconTrash,
  IconUsers,
} from '../../components/Icons';

export interface UserGroupsTabProps {
  /** 当前打开的组（来自 ?group=） */
  selectedId: string;
  onSelect: (groupId: string) => void;
  /** 当前租户筛选（来自 ?tenant=） */
  tenantFilter: string;
  onTenantFilter: (tenantId: string) => void;
}

export function UserGroupsTab({
  selectedId,
  onSelect,
  tenantFilter,
  onTenantFilter,
}: UserGroupsTabProps) {
  const t = useT();
  const queryClient = useQueryClient();
  const { isAdmin, user } = useAuth();

  const groupsQuery = useQuery({
    queryKey: ['user-groups', tenantFilter],
    queryFn: () => userGroupsApi.list(tenantFilter || undefined),
    staleTime: 30_000,
  });
  const groups = useMemo(() => groupsQuery.data ?? [], [groupsQuery.data]);
  const selectedGroup =
    groups.find((item) => item.id === selectedId) ?? null;

  const tenantsQuery = useQuery({
    queryKey: ['tenants'],
    queryFn: tenantsApi.list,
    staleTime: 60_000,
    enabled: isAdmin,
  });
  const tenants = useMemo(() => tenantsQuery.data ?? [], [tenantsQuery.data]);
  const tenantName = (tenantId: string) =>
    tenants.find((item) => item.id === tenantId)?.name || tenantId;

  const [search, setSearch] = useState('');
  const [createOpen, setCreateOpen] = useState(false);
  const [openTab, setOpenTab] = useState<'members' | 'settings'>('members');

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return groups;
    return groups.filter(
      (item) =>
        item.name.toLowerCase().includes(q) ||
        (item.description ?? '').toLowerCase().includes(q) ||
        item.id.toLowerCase().includes(q),
    );
  }, [groups, search]);

  const stats = useMemo(
    () => ({
      total: groups.length,
      members: groups.reduce((sum, item) => sum + (item.member_count || 0), 0),
      tenants: new Set(groups.map((item) => item.tenant_id)).size,
      empty: groups.filter((item) => (item.member_count || 0) === 0).length,
    }),
    [groups],
  );

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['user-groups'] });
    /* 组的成员数 / 数量会出现在租户页与账号列表里 */
    void queryClient.invalidateQueries({ queryKey: ['tenants'] });
    void queryClient.invalidateQueries({ queryKey: ['users'] });
    invalidateQuota(queryClient);
  };

  const openGroup = (group: UserGroupOut, tab: 'members' | 'settings') => {
    setOpenTab(tab);
    onSelect(group.id);
  };

  const filtersActive = Boolean(search || tenantFilter);
  const clearFilters = () => {
    setSearch('');
    onTenantFilter('');
  };

  return (
    <>
      {/* 与租户页共用一套外壳样式：概览带 → 列表 → 操作弹窗 */}
      <div className="tenant-overview" role="group" aria-label={t('groups.overviewAria')}>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon is-accent" aria-hidden="true">
            <IconUsers size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {groupsQuery.isLoading ? '—' : stats.total}
            </div>
            <div className="tenant-overview-label">{t('groups.kpiTotal')}</div>
            <div className="tenant-overview-hint">{t('groups.kpiTotalHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon is-success" aria-hidden="true">
            <IconUsers size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {groupsQuery.isLoading ? '—' : stats.members}
            </div>
            <div className="tenant-overview-label">{t('groups.kpiMembers')}</div>
            <div className="tenant-overview-hint">{t('groups.kpiMembersHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon" aria-hidden="true">
            <IconFolder size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {groupsQuery.isLoading ? '—' : stats.tenants}
            </div>
            <div className="tenant-overview-label">{t('groups.kpiTenants')}</div>
            <div className="tenant-overview-hint">{t('groups.kpiTenantsHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span
            className={`tenant-overview-icon${stats.empty > 0 ? ' is-warning' : ''}`}
            aria-hidden="true"
          >
            <IconEyeOff size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {groupsQuery.isLoading ? '—' : stats.empty}
            </div>
            <div className="tenant-overview-label">{t('groups.kpiEmpty')}</div>
            <div className="tenant-overview-hint">{t('groups.kpiEmptyHint')}</div>
          </div>
        </div>
      </div>

      <Card className="page-block tenant-card">
        <CardHeader
          title={t('groups.title')}
          subtitle={t('groups.subtitle')}
          icon={<IconUsers size={17} />}
          actions={
            <Button
              variant="primary"
              size="sm"
              icon={<IconPlus size={14} />}
              onClick={() => setCreateOpen(true)}
            >
              {t('groups.new')}
            </Button>
          }
        />

        <div className="toolbar">
          <div className="toolbar-left">
            <Input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder={t('groups.searchPlaceholder')}
              prefix={<IconSearch size={15} />}
              block={false}
              aria-label={t('groups.searchAria')}
            />
            {isAdmin && tenants.length > 1 ? (
              <Select
                value={tenantFilter}
                onChange={(event) => onTenantFilter(event.target.value)}
                options={[
                  { label: t('groups.filterAllTenants'), value: '' },
                  ...tenants.map((item: TenantOut) => ({
                    label: item.name || item.id,
                    value: item.id,
                  })),
                ]}
                aria-label={t('groups.filterTenantAria')}
              />
            ) : null}
          </div>
          <div className="toolbar-right">
            {filtersActive ? (
              <Button variant="ghost" size="sm" onClick={clearFilters}>
                {t('groups.clearFilters')}
              </Button>
            ) : null}
          </div>
        </div>

        {groupsQuery.isError ? (
          <div className="tenant-state">
            <ErrorState
              title={t('groups.loadFailed')}
              message={errorMessage(groupsQuery.error)}
              onRetry={() => void groupsQuery.refetch()}
            />
          </div>
        ) : groupsQuery.isLoading ? (
          <div className="tenant-list" role="status" aria-label={t('common.loading')}>
            {[0, 1, 2].map((i) => (
              <div className="tenant-item tenant-item-skeleton" key={i}>
                <div className="skeleton skeleton-text" style={{ width: '34%', height: 16 }} />
                <div
                  className="skeleton skeleton-text"
                  style={{ width: '58%', height: 12, marginTop: 8 }}
                />
              </div>
            ))}
          </div>
        ) : filtered.length === 0 ? (
          <div className="tenant-state">
            <EmptyState
              icon={<IconUsers size={30} />}
              title={filtersActive ? t('groups.emptySearch') : t('groups.empty')}
              description={filtersActive ? undefined : t('groups.emptyDesc')}
              action={
                filtersActive ? (
                  <Button variant="secondary" size="sm" onClick={clearFilters}>
                    {t('groups.clearFilters')}
                  </Button>
                ) : (
                  <Button
                    variant="primary"
                    size="sm"
                    icon={<IconPlus size={14} />}
                    onClick={() => setCreateOpen(true)}
                  >
                    {t('groups.new')}
                  </Button>
                )
              }
            />
          </div>
        ) : (
          <div className="tenant-list">
            {filtered.map((item) => (
              <article key={item.id} className="tenant-item">
                <div className="tenant-item-head">
                  <button
                    type="button"
                    className="tenant-item-toggle"
                    aria-haspopup="dialog"
                    aria-label={t('groups.openPanelAria', { name: item.name })}
                    onClick={() => openGroup(item, 'members')}
                  >
                    <span className="tenant-item-icon" aria-hidden="true">
                      <IconUsers size={17} />
                    </span>
                    <span className="tenant-item-main">
                      <span className="tenant-item-title">
                        {item.name}
                        {item.member_count === 0 ? (
                          <Badge variant="neutral" size="sm">
                            {t('groups.emptyBadge')}
                          </Badge>
                        ) : null}
                      </span>
                      <span className="tenant-item-sub">
                        <span className="mono">{item.id}</span>
                        {isAdmin ? (
                          <span className="tenant-meta-text">{tenantName(item.tenant_id)}</span>
                        ) : null}
                        {item.description ? (
                          <span className="tenant-item-desc">{item.description}</span>
                        ) : null}
                      </span>
                    </span>
                    <span className="tenant-item-meta">
                      <span className="tenant-meta-text">
                        {t('groups.membersCount', { n: item.member_count })}
                      </span>
                    </span>
                    <IconChevronRight
                      size={16}
                      className="tenant-item-chevron"
                      aria-hidden="true"
                    />
                  </button>
                  <div className="tenant-item-actions">
                    <IconButton
                      label={t('groups.editAria', { name: item.name })}
                      onClick={(event) => {
                        event.stopPropagation();
                        openGroup(item, 'settings');
                      }}
                    >
                      <IconEdit size={15} />
                    </IconButton>
                  </div>
                </div>
              </article>
            ))}
          </div>
        )}

        <div className="tenant-list-foot">
          <span>
            {t('groups.showing', { n: filtered.length })}
            {filtersActive ? ` · ${t('groups.filteredHint')}` : ''}
          </span>
          <span>{t('groups.rowHint')}</span>
        </div>
      </Card>

      {selectedGroup ? (
        <GroupDetail
          key={`${selectedGroup.id}:${openTab}`}
          group={selectedGroup}
          tenantName={tenantName(selectedGroup.tenant_id)}
          showTenant={isAdmin}
          initialTab={openTab}
          onClose={() => onSelect('')}
          onChanged={invalidate}
          onDeleted={() => {
            onSelect('');
            invalidate();
          }}
        />
      ) : null}

      <GroupEditor
        open={createOpen}
        tenants={tenants}
        isAdmin={isAdmin}
        defaultTenant={tenantFilter || tenants[0]?.id || user?.tenant_id || 'default'}
        onClose={() => setCreateOpen(false)}
        onDone={() => {
          setCreateOpen(false);
          invalidate();
        }}
      />
    </>
  );
}

/* ---------------------------------------------------------------------------
   操作弹窗：成员 / 设置
   --------------------------------------------------------------------------- */

function GroupDetail({
  group,
  tenantName,
  showTenant,
  initialTab,
  onClose,
  onChanged,
  onDeleted,
}: {
  group: UserGroupOut;
  tenantName: string;
  showTenant: boolean;
  initialTab: 'members' | 'settings';
  onClose: () => void;
  onChanged: () => void;
  onDeleted: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { hasPermission } = useAuth();
  /** 组额度属于「额度管理」：只有发过 tenant.quota.manage 的人能改 */
  const canQuota = hasPermission('tenant.quota.manage');

  const [tab, setTab] = useState<'members' | 'settings'>(initialTab);
  const [addOpen, setAddOpen] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<UserGroupMember | null>(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [scopeOpen, setScopeOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState(group.name);
  const [description, setDescription] = useState(group.description ?? '');
  /** 组额度草稿：``null`` = 这一层不生效（成员继续继承） */
  const [quotaDraft, setQuotaDraft] = useState<QuotaLimits | null>(null);
  const [quotaDirty, setQuotaDirty] = useState(false);
  const [quotaBusy, setQuotaBusy] = useState(false);
  /** 任一字段非法时禁止保存，并在保存栏说明原因 */
  const [quotaValid, setQuotaValid] = useState(true);
  /** 刚保存成功的一小段窗口：按钮显示「已保存」，随后回到常态 */
  const [quotaSaved, setQuotaSaved] = useState(false);
  const [quotaError, setQuotaError] = useState('');
  const savedTimer = useRef<number | null>(null);
  const clearSavedTimer = useCallback(() => {
    if (savedTimer.current !== null) {
      window.clearTimeout(savedTimer.current);
      savedTimer.current = null;
    }
  }, []);
  useEffect(() => clearSavedTimer, [clearSavedTimer]);

  const quotaQuery = useQuery({
    queryKey: ['group-quota', group.id],
    queryFn: () => userGroupsApi.getQuota(group.id),
    /* 只在「组详情 → 设置」页签按需读：成员页不需要额度读数 */
    enabled: canQuota && tab === 'settings',
    staleTime: 30_000,
    retry: false,
  });
  useEffect(() => {
    if (!quotaQuery.data) return;
    setQuotaDraft(quotaQuery.data.configured ? quotaQuery.data.quota : null);
    setQuotaDirty(false);
    setQuotaValid(true);
    setQuotaError('');
    /* 不在这里重置 quotaSaved：保存成功后 invalidate 会重新取一次数据，
       顺序可能晚于「已保存」状态写入，把成功提示当场抹掉。 */
  }, [quotaQuery.data]);

  const saveGroupQuota = async () => {
    setQuotaBusy(true);
    setQuotaError('');
    try {
      await userGroupsApi.saveQuota(group.id, quotaDraft);
      await queryClient.invalidateQueries({
        queryKey: ['group-quota', group.id],
      });
      /* 组额度改变的是成员「没配个人额度时」的生效值，用户侧读数一起作废 */
      invalidateQuota(queryClient);
      setQuotaDirty(false);
      setQuotaSaved(true);
      clearSavedTimer();
      savedTimer.current = window.setTimeout(() => setQuotaSaved(false), 2600);
      toast.success(t('groups.quotaSaved'));
    } catch (err) {
      const message = errorMessage(err);
      setQuotaError(message || t('groups.quotaStatusError'));
      toast.error(t('groups.quotaFailed'), message);
    } finally {
      setQuotaBusy(false);
    }
  };

  const quotaState = quotaBusy
    ? 'saving'
    : !quotaValid
      ? 'invalid'
      : quotaError
        ? 'error'
        : quotaDirty
          ? 'dirty'
          : quotaSaved
            ? 'saved'
            : 'clean';
  const quotaStatus =
    quotaState === 'saving'
      ? t('groups.quotaStatusSaving')
      : quotaState === 'invalid'
        ? t('groups.quotaStatusInvalid')
        : quotaState === 'error'
          ? t('groups.quotaStatusError')
          : quotaState === 'dirty'
            ? t('groups.unsaved')
            : quotaState === 'saved'
              ? t('groups.quotaStatusSaved')
              : t('groups.savedHint');
  const quotaSaveDisabled = quotaBusy || !quotaDirty || !quotaValid;
  const quotaSaveLabel = quotaBusy
    ? t('common.saving')
    : !quotaDirty && quotaSaved
      ? t('groups.quotaStatusSaved')
      : quotaDirty
        ? t('groups.quotaSaveChanges')
        : t('groups.quotaSave');

  useEffect(() => {
    setName(group.name);
    setDescription(group.description ?? '');
  }, [group.id, group.name, group.description]);

  const membersQuery = useQuery({
    queryKey: ['user-groups', group.id, 'members'],
    queryFn: () => userGroupsApi.members(group.id),
    staleTime: 20_000,
  });
  const members = useMemo(() => membersQuery.data ?? [], [membersQuery.data]);
  const roleLabel = useRoleLabel();

  /* 组成员表只返回用户名与加入时间，角色要回账号列表查一次（同租户） */
  const usersQuery = useQuery({
    queryKey: ['users', group.tenant_id],
    queryFn: () => usersApi.list({ tenant_id: group.tenant_id }),
    staleTime: 20_000,
    retry: false,
  });
  const roleByUsername = useMemo(() => {
    const map = new Map<string, string>();
    (usersQuery.data ?? []).forEach((item: UserOut) => {
      map.set(item.username, item.role || '');
    });
    return map;
  }, [usersQuery.data]);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['user-groups'] });
    onChanged();
  };

  const dirty =
    name.trim() !== group.name ||
    description.trim() !== (group.description ?? '');

  const save = async () => {
    if (!name.trim()) {
      toast.error(t('groups.nameRequired'));
      return;
    }
    setBusy(true);
    try {
      await userGroupsApi.update(group.id, {
        name: name.trim(),
        description: description.trim(),
      });
      toast.success(t('groups.updatedToast'));
      refresh();
    } catch (err) {
      toast.error(t('groups.updateFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      size="xl"
      /* 页签吸顶：正文的上内边距交给页签（见 styles 里的 .modal-detail-tabs），
         否则滚动内容会从页签上方那条缝里透出来 */
      className="modal-detail-tabs"
      closeOnEsc={!addOpen && !removeTarget && !deleteOpen}
      title={
        <span className="tenant-modal-title">
          {group.name}
          {showTenant ? (
            <Badge
              variant={group.tenant_id === 'default' ? 'neutral' : 'accent'}
              size="sm"
            >
              {tenantName}
            </Badge>
          ) : null}
          {group.member_count === 0 ? (
            <Badge variant="neutral" size="sm">
              {t('groups.emptyBadge')}
            </Badge>
          ) : null}
        </span>
      }
      description={
        <span className="tenant-modal-desc">
          <span className="mono">{group.id}</span>
          <span aria-hidden="true">·</span>
          <span>{t('groups.membersCount', { n: group.member_count })}</span>
          {showTenant ? (
            <>
              <span aria-hidden="true">·</span>
              <span>{tenantName}</span>
            </>
          ) : null}
        </span>
      }
      footer={
        <div className="tenant-modal-foot">
          {tab === 'settings' && canQuota && !quotaQuery.isLoading && !quotaQuery.isError ? (
            <div className={`quota-savebar quota-savebar--dock is-${quotaState}`}>
              <div
                className="quota-save-status"
                aria-live="polite"
                title={quotaState === 'error' ? quotaError : undefined}
              >
                <span className="quota-save-dot" aria-hidden="true" />
                <span>{quotaStatus}</span>
              </div>
              <Button
                className="quota-save-btn"
                variant="primary"
                size="md"
                disabled={quotaSaveDisabled}
                loading={quotaBusy}
                icon={
                  quotaSaved && !quotaDirty ? <IconCheck size={15} /> : undefined
                }
                onClick={() => void saveGroupQuota()}
              >
                {quotaSaveLabel}
              </Button>
            </div>
          ) : null}
          <div className="tenant-modal-foot-actions">
            <Button variant="secondary" size="sm" onClick={onClose}>
              {t('common.close')}
            </Button>
          </div>
        </div>
      }
    >
      {/* 备注在「设置」页里就是那个输入框，别在正文再贴一遍 */}
      {tab === 'members' && group.description ? (
        <p className="tenant-modal-note">{group.description}</p>
      ) : null}

      <div className="tenant-detail-bar">
        <SegmentedControl
          value={tab}
          onChange={setTab}
          ariaLabel={t('groups.detailTabsAria')}
          options={[
            {
              value: 'members',
              label: t('groups.tabMembers', { n: group.member_count }),
            },
            { value: 'settings', label: t('groups.tabSettings') },
          ]}
        />
        <div className="tenant-detail-actions">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setScopeOpen(true)}
          >
            {t('groups.nodeScope')}
          </Button>
          {tab === 'members' ? (
            <Button
              variant="secondary"
              size="sm"
              icon={<IconPlus size={14} />}
              onClick={() => setAddOpen(true)}
            >
              {t('groups.addMember')}
            </Button>
          ) : null}
        </div>
      </div>

      {tab === 'members' ? (
        membersQuery.isLoading ? (
          <div className="tenant-loading" role="status" aria-label={t('common.loading')}>
            {[0, 1, 2].map((i) => (
              <div key={i} className="skeleton skeleton-text tenant-loading-row" />
            ))}
          </div>
        ) : members.length === 0 ? (
          <EmptyState
            compact
            title={t('groups.membersEmpty')}
            description={t('groups.membersEmptyDesc')}
          />
        ) : (
          <div className="table-container tenant-member-scroll">
            <table className="table table-dense">
              <thead>
                <tr>
                  <th>{t('users.colUsername')}</th>
                  <th>{t('users.colRole')}</th>
                  <th>{t('groups.memberJoined')}</th>
                  <th style={{ width: 56 }} />
                </tr>
              </thead>
              <tbody>
                {members.map((member) => {
                  const role = roleByUsername.get(member.username) || '';
                  return (
                    <tr key={member.username}>
                      <td>
                        <span className="tenant-member-cell">
                          <span className="user-avatar tenant-member-avatar" aria-hidden="true">
                            {member.username.slice(0, 1).toUpperCase()}
                          </span>
                          <span className="fw-500">{member.username}</span>
                        </span>
                      </td>
                      <td>
                        {role ? (
                          <Badge
                            variant={roleMeta(role, t).variant}
                            dot
                            size="sm"
                            title={`${roleLabel(role)} · ${role}`}
                          >
                            {roleLabel(role)}
                          </Badge>
                        ) : (
                          <span className="fs-xs text-muted">—</span>
                        )}
                      </td>
                      <td className="fs-sm text-muted">
                        {member.added ? formatDateTime(member.added) : '—'}
                      </td>
                      <td className="ta-right">
                        <IconButton
                          label={t('groups.removeMemberAria', { name: member.username })}
                          onClick={() => setRemoveTarget(member)}
                        >
                          <IconTrash size={14} />
                        </IconButton>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )
      ) : (
        <div className="tenant-form">
          <section className="settings-card">
            <header className="settings-card-head">
              <div className="settings-card-heading">
                <h4 className="settings-card-title">{t('groups.basicInfo')}</h4>
                <p className="settings-card-desc">{t('groups.basicInfoHint')}</p>
              </div>
              <div className="settings-card-actions">
                {dirty ? (
                  <span className="settings-card-state">{t('groups.infoDirty')}</span>
                ) : null}
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={!dirty || busy}
                  loading={busy}
                  onClick={() => void save()}
                >
                  {t('groups.saveInfo')}
                </Button>
              </div>
            </header>
            <div className="settings-card-body">
              <Field label={t('groups.fieldName')} required hint={t('groups.fieldNameHint')}>
                <Input
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  maxLength={64}
                />
              </Field>
              <Field label={t('groups.fieldDescription')}>
                <Textarea
                  value={description}
                  onChange={(event) => setDescription(event.target.value)}
                  rows={2}
                  maxLength={255}
                />
              </Field>
            </div>
          </section>

          {/* 归属只读：组不跨租户，创建后也不能改，单独提出来比塞进表单更清楚 */}
          <div className="settings-inline">
            <span className="settings-inline-label">{t('groups.fieldTenant')}</span>
            <span className="settings-inline-value">{tenantName}</span>
            <Badge
              variant={group.tenant_id === 'default' ? 'neutral' : 'accent'}
              size="sm"
            >
              {group.tenant_id}
            </Badge>
            <span className="settings-inline-note">{t('groups.scopeNotice')}</span>
          </div>

          <section className="quota-section">
            <div className="quota-section-head">
              <span className="quota-section-icon" aria-hidden="true">
                <IconShield size={16} />
              </span>
              <div className="quota-section-heading">
                <h4 className="quota-section-title">{t('groups.quotaTitle')}</h4>
                <p className="quota-section-desc">{t('groups.quotaHint')}</p>
              </div>
            </div>

            {canQuota ? (
              quotaQuery.isLoading ? (
                <div className="quota-skeleton" role="status" aria-label={t('common.loading')}>
                  <div className="skeleton skeleton-text" style={{ height: 56 }} />
                  <div className="skeleton skeleton-text" style={{ height: 120 }} />
                </div>
              ) : quotaQuery.isError ? (
                <Notice tone="danger" title={t('groups.quotaLoadFailed')}>
                  <div className="flex items-center gap-8 flex-wrap">
                    <span>{errorMessage(quotaQuery.error)}</span>
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => void quotaQuery.refetch()}
                    >
                      {t('common.retry')}
                    </Button>
                  </div>
                </Notice>
              ) : (
                <QuotaEditor
                  value={quotaDraft}
                  onChange={(next) => {
                    setQuotaDraft(next);
                    setQuotaDirty(true);
                    setQuotaSaved(false);
                    setQuotaError('');
                    clearSavedTimer();
                  }}
                  onValidityChange={setQuotaValid}
                  inheritHint={t('groups.quotaInheritHint')}
                  disabled={quotaBusy}
                />
              )
            ) : (
              <div className="fs-sm text-muted">{t('groups.quotaNoPermission')}</div>
            )}
          </section>

          <section className="settings-card settings-card--danger">
            <div className="settings-card-body settings-card-body--split">
              <div className="settings-card-heading">
                <h4 className="settings-card-title is-danger">{t('groups.delete')}</h4>
                <p className="settings-card-desc">{t('groups.deleteHint')}</p>
              </div>
              <Button
                variant="danger"
                size="sm"
                icon={<IconTrash size={14} />}
                disabled={busy}
                onClick={() => setDeleteOpen(true)}
              >
                {t('groups.delete')}
              </Button>
            </div>
          </section>

          <div className="tenant-settings-meta fs-xs text-muted">
            {t('groups.createdAtBy', {
              at: group.created ? formatDateTime(group.created) : '—',
              who: group.created_by || '—',
            })}
          </div>
        </div>
      )}

      <AddMemberDialog
        open={addOpen}
        group={group}
        existing={members}
        onClose={() => setAddOpen(false)}
        onDone={() => {
          setAddOpen(false);
          refresh();
        }}
      />

      <ConfirmDialog
        open={Boolean(removeTarget)}
        onCancel={() => setRemoveTarget(null)}
        onConfirm={async () => {
          if (!removeTarget) return;
          setBusy(true);
          try {
            await userGroupsApi.removeMember(group.id, removeTarget.username);
            toast.success(
              t('groups.memberRemovedToast', { name: removeTarget.username }),
            );
            setRemoveTarget(null);
            refresh();
          } catch (err) {
            toast.error(t('groups.memberRemoveFailed'), errorMessage(err));
          } finally {
            setBusy(false);
          }
        }}
        title={t('groups.memberRemoveTitle')}
        message={t('groups.memberRemoveBody', {
          name: removeTarget?.username || '',
          group: group.name,
        })}
        confirmText={t('groups.memberRemoveConfirm')}
        danger
        loading={busy}
      />

      <ConfirmDialog
        open={deleteOpen}
        onCancel={() => setDeleteOpen(false)}
        onConfirm={async () => {
          setBusy(true);
          try {
            await userGroupsApi.remove(group.id);
            toast.success(t('groups.deletedToast', { name: group.name }));
            setDeleteOpen(false);
            onDeleted();
          } catch (err) {
            toast.error(t('groups.deleteFailed'), errorMessage(err));
          } finally {
            setBusy(false);
          }
        }}
        title={t('groups.deleteTitle')}
        message={t('groups.deleteBody', { name: group.name })}
        confirmText={t('groups.deleteConfirm')}
        danger
        loading={busy}
      />

      <GroupNodeScopeDialog
        open={scopeOpen}
        group={group}
        onClose={() => setScopeOpen(false)}
      />
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   组的节点授权（复用 /api/node-scope 的 group 主体）
   --------------------------------------------------------------------------- */

function GroupNodeScopeDialog({
  open,
  group,
  onClose,
}: {
  open: boolean;
  group: UserGroupOut;
  onClose: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [target, setTarget] = useState('');
  const [allowed, setAllowed] = useState(true);
  const [busy, setBusy] = useState(false);

  const scopeQuery = useQuery({
    queryKey: ['node-scope'],
    queryFn: () => nodeScopeApi.list(),
    enabled: open,
    staleTime: 10_000,
    retry: false,
  });
  const nodesQuery = useQuery({
    queryKey: ['nodes'],
    queryFn: () => nodesApi.list(),
    enabled: open,
    staleTime: 60_000,
    retry: false,
  });

  const rows = (scopeQuery.data?.items ?? []).filter(
    (item) => item.subject_type === 'group' && item.subject === group.id,
  );
  const nodeOptions = [
    { label: t('groups.nodeScopePick'), value: '' },
    ...(nodesQuery.data ?? []).map((item) => ({
      label: `${item.node}${item.connection_name ? `（${item.connection_name}）` : ''}`,
      value: `${item.connection_id || ''}|${item.node}`,
    })),
  ];

  const save = async () => {
    if (!target) return;
    const [connectionId, node] = target.split('|');
    setBusy(true);
    try {
      await nodeScopeApi.save({
        connection_id: connectionId,
        node,
        subject_type: 'group',
        subject: group.id,
        allowed,
      });
      await queryClient.invalidateQueries({ queryKey: ['node-scope'] });
      await queryClient.invalidateQueries({ queryKey: ['nodes'] });
      setTarget('');
      toast.success(t('nodes.scopeUpdated'));
    } catch (err) {
      toast.error(t('nodes.scopeUpdateFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const remove = async (connectionId: string, node: string) => {
    setBusy(true);
    try {
      await nodeScopeApi.remove({
        connection_id: connectionId,
        node,
        subject_type: 'group',
        subject: group.id,
      });
      await queryClient.invalidateQueries({ queryKey: ['node-scope'] });
      await queryClient.invalidateQueries({ queryKey: ['nodes'] });
    } catch (err) {
      toast.error(t('nodes.scopeUpdateFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      size="md"
      title={t('groups.nodeScopeTitle', { name: group.name })}
      description={t('groups.nodeScopeHint')}
      footer={
        <Button variant="secondary" onClick={onClose} disabled={busy}>
          {t('common.close')}
        </Button>
      }
    >
      <div className="dyn-list">
        <Field label={t('groups.nodeScopeAdd')}>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <Select
              value={target}
              onChange={(e) => setTarget(e.target.value)}
              options={nodeOptions}
            />
            <Switch
              checked={allowed}
              onChange={setAllowed}
              label={allowed ? t('groups.nodeScopeAllowed') : t('groups.nodeScopeDenied')}
            />
            <Button
              variant="primary"
              disabled={!target || busy}
              onClick={() => void save()}
            >
              {t('common.save')}
            </Button>
          </div>
        </Field>
        {rows.length === 0 ? (
          <div className="fs-sm text-muted">{t('groups.nodeScopeEmpty')}</div>
        ) : (
          <div className="fs-sm">
            {rows.map((item) => (
              <div
                key={`${item.connection_id}:${item.node}:${item.allowed}`}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  gap: 8,
                  padding: '6px 0',
                }}
              >
                <span>
                  {item.node}
                  {item.allowed ? '' : `（${t('groups.nodeScopeDenied')}）`}
                </span>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => void remove(item.connection_id, item.node)}
                >
                  {t('common.delete')}
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   加人
   --------------------------------------------------------------------------- */

function AddMemberDialog({
  open,
  group,
  existing,
  onClose,
  onDone,
}: {
  open: boolean;
  group: UserGroupOut;
  existing: UserGroupMember[];
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [busy, setBusy] = useState(false);

  const usersQuery = useQuery({
    queryKey: ['users', group.tenant_id],
    queryFn: () => usersApi.list({ tenant_id: group.tenant_id }),
    enabled: open,
    staleTime: 20_000,
    retry: false,
  });
  const candidates = useMemo(() => {
    const joined = new Set(existing.map((item) => item.username));
    return (usersQuery.data ?? []).filter(
      (item: UserOut) =>
        (item.tenant_id || 'default') === group.tenant_id &&
        !joined.has(item.username),
    );
  }, [usersQuery.data, existing, group.tenant_id]);

  const submit = async (usernames: string[]) => {
    if (usernames.length === 0) return;
    setBusy(true);
    const results = await Promise.allSettled(
      usernames.map((username) => userGroupsApi.addMember(group.id, username)),
    );
    setBusy(false);
    const ok = results.filter((item) => item.status === 'fulfilled').length;
    const failed = results.length - ok;
    if (failed === 0) {
      toast.success(t('groups.membersAddedToast', { n: ok }));
    } else if (ok === 0) {
      toast.error(t('groups.memberAddFailed'));
    } else {
      toast.warning(t('groups.membersAddedPartial', { ok, failed }));
    }
    onDone();
  };

  return (
    <UserPickerDialog
      open={open}
      onClose={onClose}
      title={t('groups.addMemberTitle')}
      description={t('groups.addMemberHint')}
      users={candidates}
      loading={usersQuery.isLoading}
      busy={busy}
      emptyText={t('groups.addMemberEmpty')}
      noMatchText={t('userPicker.noMatch')}
      searchPlaceholder={t('groups.addMemberSearch')}
      selectAllLabel={t('userPicker.selectAll')}
      submitText={(n) =>
        n > 0 ? t('groups.addMembersAction', { n }) : t('groups.addMember')
      }
      meta={(item) => item.email || item.role}
      onSubmit={(usernames) => void submit(usernames)}
    />
  );
}

/* ---------------------------------------------------------------------------
   新建
   --------------------------------------------------------------------------- */

function GroupEditor({
  open,
  tenants,
  isAdmin,
  defaultTenant,
  onClose,
  onDone,
}: {
  open: boolean;
  tenants: TenantOut[];
  isAdmin: boolean;
  defaultTenant: string;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [tenantId, setTenantId] = useState(defaultTenant);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setName('');
    setDescription('');
    setTenantId(defaultTenant);
  }, [open, defaultTenant]);

  const submit = async () => {
    if (!name.trim()) {
      toast.error(t('groups.nameRequired'));
      return;
    }
    if (isAdmin && !tenantId) {
      toast.error(t('groups.tenantRequired'));
      return;
    }
    setBusy(true);
    try {
      await userGroupsApi.create({
        name: name.trim(),
        description: description.trim(),
        ...(isAdmin && tenantId ? { tenant_id: tenantId } : {}),
      });
      toast.success(t('groups.createdToast'));
      onDone();
    } catch (err) {
      toast.error(t('groups.createFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('groups.newTitle')}
      size="md"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button variant="primary" onClick={() => void submit()} loading={busy}>
            {t('groups.create')}
          </Button>
        </>
      }
    >
      <div className="tenant-form">
        <section className="tenant-form-section">
          <Field label={t('groups.fieldName')} required hint={t('groups.fieldNameHint')}>
            <Input
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={64}
            />
          </Field>
          <Field
            label={t('groups.fieldTenant')}
            required
            hint={t('groups.fieldTenantHint')}
          >
            <Select
              value={tenantId}
              onChange={(event) => setTenantId(event.target.value)}
              disabled={!isAdmin}
              options={
                tenants.length > 0
                  ? tenants.map((item) => ({
                      label: item.name || item.id,
                      value: item.id,
                    }))
                  : [{ label: defaultTenant, value: defaultTenant }]
              }
            />
          </Field>
          <Field label={t('groups.fieldDescription')}>
            <Textarea
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              rows={2}
              maxLength={255}
            />
          </Field>
        </section>
      </div>
    </Modal>
  );
}
