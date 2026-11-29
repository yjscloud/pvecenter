/* ==========================================================================
   pvecenter — 租户页签（/users?tab=tenants）
   --------------------------------------------------------------------------
   租户 = 账号之间的边界，本身不能登录。这里管四件事：边界（名称/状态/可见性）、
   成员（复用 /users 的 tenant_id 与 set_tenant，不另造一套成员接口）、配额、
   以及删除前的保护。

   布局：一条概览带 + 租户列表。列表只负责浏览与定位；点击某个租户后打开
   「操作弹窗」，成员 / 额度 / 设置以页签分开。这样页面本身永远只有一份列表，
   不会出现左右两栏的空白，也不会把详情堆到页面另一头。
   ========================================================================== */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { tenantsApi, usersApi } from '../../api/endpoints';
import { errorMessage } from '../../api/client';
import type { QuotaLimits, TenantOut, UserOut } from '../../api/types';
import { invalidateQuota } from '../../hooks/quotaCache';
import { useAuth } from '../../hooks/useAuth';
import { useToast } from '../../hooks/useToast';
import { useRoleLabel } from '../../hooks/useRoleLabel';
import { useT } from '../../i18n';
import { formatDateTime } from '../../utils/format';
import { roleMeta } from '../../utils/status';
import { Badge } from '../../components/ui/Badge';
import { Button, IconButton } from '../../components/ui/Button';
import { Card, CardHeader } from '../../components/ui/Card';
import { Modal } from '../../components/ui/Modal';
import { ConfirmDialog } from '../../components/ui/ConfirmDialog';
import { Field, Input, SegmentedControl, Select, Switch, Textarea } from '../../components/ui/Input';
import { EmptyState, ErrorState, Notice } from '../../components/ui/EmptyState';
import { QuotaEditor } from '../../components/QuotaEditor';
import {
  QuotaApprovalDialog,
  QuotaApprovalList,
  usePendingCountByTenant,
  useQuotaApprovals,
} from '../../components/QuotaApproval';
import { UserPickerDialog } from './UserPickerDialog';
import { TenantUsagePanel } from './TenantUsagePanel';
import {
  IconCheck,
  IconChevronRight,
  IconEdit,
  IconEyeOff,
  IconFolder,
  IconLogout,
  IconPlus,
  IconSearch,
  IconShieldCheck,
  IconTrash,
  IconUsers,
} from '../../components/Icons';

export interface TenantsTabProps {
  /** 当前选中的租户（来自 ?tenant=） */
  selectedId: string;
  /** 顶栏租户作用域：非空时列表只列这一个租户（R-1 的「管理面收窄」） */
  tenantFilter?: string;
  onSelect: (tenantId: string) => void;
  /** 跳到用户页签并按该租户筛选 */
  onOpenUsers: (tenantId: string) => void;
}

export function TenantsTab({
  selectedId,
  tenantFilter = '',
  onSelect,
  onOpenUsers,
}: TenantsTabProps) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { isAdmin, hasPermission } = useAuth();
  const canEditSettings = hasPermission('tenant.settings.manage');
  const canQuota = hasPermission('tenant.quota.manage');
  /* 审批入口的可见范围跟后端一致：租户管理员、tenant.quota.manage，以及
     users.manage / settings.manage（这两者后端也允许审批）。 */
  const canApproveQuota =
    isAdmin ||
    canQuota ||
    hasPermission('users.manage') ||
    hasPermission('settings.manage');

  const tenantsQuery = useQuery({
    queryKey: ['tenants'],
    queryFn: tenantsApi.list,
    staleTime: 60_000,
  });
  const tenants = useMemo(() => tenantsQuery.data ?? [], [tenantsQuery.data]);
  const selectedTenant = tenants.find((item) => item.id === selectedId) ?? null;

  /* 待审批申请：与运行总览的工作台共用一份查询，任何一边批完都会同步。 */
  const approvalsQuery = useQuotaApprovals(canApproveQuota);
  const approvals = approvalsQuery.data?.items ?? [];
  const pendingByTenant = usePendingCountByTenant(approvalsQuery.data?.items);
  const [approvalOpen, setApprovalOpen] = useState(false);

  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [visibilityFilter, setVisibilityFilter] = useState('');
  const [editorOpen, setEditorOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<TenantOut | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TenantOut | null>(null);
  const [busy, setBusy] = useState(false);

  /** 顶栏作用域收窄后的租户集合：列表、概览都只看这一份 */
  const scoped = useMemo(
    () =>
      tenantFilter
        ? tenants.filter((item) => item.id === tenantFilter)
        : tenants,
    [tenants, tenantFilter],
  );

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return scoped.filter((item) => {
      if (statusFilter && item.status !== statusFilter) return false;
      if (visibilityFilter && item.internal_visibility !== visibilityFilter) return false;
      if (!q) return true;
      return (
        item.id.toLowerCase().includes(q) ||
        item.name.toLowerCase().includes(q) ||
        (item.description ?? '').toLowerCase().includes(q)
      );
    });
  }, [scoped, search, statusFilter, visibilityFilter]);

  const stats = useMemo(
    () => ({
      total: scoped.length,
      active: scoped.filter((item) => item.status === 'active').length,
      disabled: scoped.filter((item) => item.status === 'disabled').length,
      members: scoped.reduce((sum, item) => sum + (item.member_count || 0), 0),
    }),
    [scoped],
  );

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['tenants'] });
    /* 停用 / 删除 / 迁成员都会改变账号的可见范围与列表，账号那份一起失效 */
    void queryClient.invalidateQueries({ queryKey: ['users'] });
    invalidateQuota(queryClient);
  };

  const closeEditor = () => {
    setEditorOpen(false);
    setEditTarget(null);
  };

  const openNew = () => {
    setEditTarget(null);
    setEditorOpen(true);
  };

  const filtersActive = Boolean(search || statusFilter || visibilityFilter);
  const clearFilters = () => {
    setSearch('');
    setStatusFilter('');
    setVisibilityFilter('');
  };

  return (
    <>
      {/* 概览压成一条：四张 KPI 大卡在只有几个租户时会显得比内容还重 */}
      <div className="tenant-overview" role="group" aria-label={t('tenants.overviewAria')}>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon is-accent" aria-hidden="true">
            <IconFolder size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {tenantsQuery.isLoading ? '—' : stats.total}
            </div>
            <div className="tenant-overview-label">{t('tenants.kpiTotal')}</div>
            <div className="tenant-overview-hint">{t('tenants.kpiTotalHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon is-success" aria-hidden="true">
            <IconShieldCheck size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {tenantsQuery.isLoading ? '—' : stats.active}
            </div>
            <div className="tenant-overview-label">{t('tenants.kpiActive')}</div>
            <div className="tenant-overview-hint">{t('tenants.kpiActiveHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span
            className={`tenant-overview-icon${stats.disabled > 0 ? ' is-warning' : ''}`}
            aria-hidden="true"
          >
            <IconEyeOff size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {tenantsQuery.isLoading ? '—' : stats.disabled}
            </div>
            <div className="tenant-overview-label">{t('tenants.kpiDisabled')}</div>
            <div className="tenant-overview-hint">{t('tenants.kpiDisabledHint')}</div>
          </div>
        </div>
        <div className="tenant-overview-item">
          <span className="tenant-overview-icon" aria-hidden="true">
            <IconUsers size={17} />
          </span>
          <div className="tenant-overview-body">
            <div className="tenant-overview-value">
              {tenantsQuery.isLoading ? '—' : stats.members}
            </div>
            <div className="tenant-overview-label">{t('tenants.kpiMembers')}</div>
            <div className="tenant-overview-hint">{t('tenants.kpiMembersHint')}</div>
          </div>
        </div>
      </div>

      <Card className="page-block tenant-card">
        <CardHeader
          title={t('tenants.title')}
          subtitle={t('tenants.subtitle')}
          icon={<IconFolder size={17} />}
          actions={
            <div className="tenant-card-actions">
              {/* 审批入口放在列表顶部：不用先展开某个租户、再切到「额度申请」页签 */}
              {canApproveQuota ? (
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<IconShieldCheck size={14} />}
                  onClick={() => setApprovalOpen(true)}
                >
                  {t('quotaApproval.entry')}
                  {approvals.length > 0 ? (
                    <span className="qa-entry-count">{approvals.length}</span>
                  ) : null}
                </Button>
              ) : null}
              {isAdmin ? (
                <Button
                  variant="primary"
                  size="sm"
                  icon={<IconPlus size={14} />}
                  onClick={openNew}
                >
                  {t('tenants.new')}
                </Button>
              ) : null}
            </div>
          }
        />

        <div className="toolbar">
          <div className="toolbar-left">
            <Input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder={t('tenants.searchPlaceholder')}
              prefix={<IconSearch size={15} />}
              block={false}
              aria-label={t('tenants.searchAria')}
            />
            <Select
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value)}
              options={[
                { label: t('tenants.filterAllStatus'), value: '' },
                { label: t('tenants.statusActive'), value: 'active' },
                { label: t('tenants.statusDisabled'), value: 'disabled' },
              ]}
              aria-label={t('tenants.filterStatusAria')}
            />
            <Select
              value={visibilityFilter}
              onChange={(event) => setVisibilityFilter(event.target.value)}
              options={[
                { label: t('tenants.filterAllVisibility'), value: '' },
                { label: t('tenants.visibilityIsolated'), value: 'isolated' },
                { label: t('tenants.visibilityShared'), value: 'shared' },
              ]}
              aria-label={t('tenants.filterVisibilityAria')}
            />
          </div>
          <div className="toolbar-right">
            {filtersActive ? (
              <Button variant="ghost" size="sm" onClick={clearFilters}>
                {t('tenants.clearFilters')}
              </Button>
            ) : null}
          </div>
        </div>

        {tenantsQuery.isError ? (
          <div className="tenant-state">
            <ErrorState
              title={t('tenants.loadFailed')}
              message={errorMessage(tenantsQuery.error)}
              onRetry={() => void tenantsQuery.refetch()}
            />
          </div>
        ) : tenantsQuery.isLoading ? (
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
              icon={<IconFolder size={30} />}
              title={filtersActive ? t('tenants.emptySearch') : t('tenants.empty')}
              description={filtersActive ? undefined : t('tenants.emptyDesc')}
              action={
                filtersActive ? (
                  <Button variant="secondary" size="sm" onClick={clearFilters}>
                    {t('tenants.clearFilters')}
                  </Button>
                ) : isAdmin ? (
                  <Button
                    variant="primary"
                    size="sm"
                    icon={<IconPlus size={14} />}
                    onClick={openNew}
                  >
                    {t('tenants.new')}
                  </Button>
                ) : undefined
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
                    aria-label={t('tenants.openPanelAria', { name: item.name || item.id })}
                    onClick={() => onSelect(item.id)}
                  >
                    <span className="tenant-item-icon" aria-hidden="true">
                      <IconFolder size={17} />
                    </span>
                    <span className="tenant-item-main">
                      <span className="tenant-item-title">
                        {item.name || item.id}
                        {item.id === 'default' ? (
                          <Badge variant="neutral" size="sm">
                            {t('tenants.defaultBadge')}
                          </Badge>
                        ) : null}
                      </span>
                      <span className="tenant-item-sub">
                        <span className="mono">{item.id}</span>
                        {item.description ? (
                          <span className="tenant-item-desc">{item.description}</span>
                        ) : null}
                      </span>
                    </span>
                    <span className="tenant-item-meta">
                      {(pendingByTenant.get(item.id) ?? 0) > 0 ? (
                        <Badge variant="warning" size="sm">
                          {t('tenants.pendingBadge', {
                            n: pendingByTenant.get(item.id) ?? 0,
                          })}
                        </Badge>
                      ) : null}
                      {item.status === 'active' ? (
                        <Badge variant="success" dot size="sm">
                          {t('tenants.statusActive')}
                        </Badge>
                      ) : (
                        <Badge variant="neutral" dot size="sm">
                          {t('tenants.statusDisabled')}
                        </Badge>
                      )}
                      <span className="tenant-meta-text">
                        {t('tenants.membersCount', { n: item.member_count })}
                      </span>
                      <span className="tenant-meta-text">
                        {t('tenants.groupsCount', { n: item.group_count })}
                      </span>
                      <span className="tenant-meta-text">
                        {item.internal_visibility === 'shared'
                          ? t('tenants.visibilityShared')
                          : t('tenants.visibilityIsolated')}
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
                      label={t('tenants.editAria', { name: item.name || item.id })}
                      disabled={!canEditSettings}
                      onClick={(event) => {
                        event.stopPropagation();
                        setEditTarget(item);
                        setEditorOpen(true);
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
            {t('tenants.showing', { n: filtered.length })}
            {filtersActive ? ` · ${t('tenants.filteredHint')}` : ''}
          </span>
          <span>{t('tenants.rowHint')}</span>
        </div>
      </Card>

      {selectedTenant ? (
        <TenantDetail
          key={selectedTenant.id}
          tenant={selectedTenant}
          tenants={tenants}
          isAdmin={isAdmin}
          canQuota={canQuota}
          onClose={() => onSelect('')}
          onOpenUsers={() => onOpenUsers(selectedTenant.id)}
          onEdit={() => {
            const target = selectedTenant;
            onSelect('');
            setEditTarget(target);
            setEditorOpen(true);
          }}
          onChanged={invalidate}
          onRequestDelete={() => {
            setDeleteTarget(selectedTenant);
            onSelect('');
          }}
        />
      ) : null}

      <QuotaApprovalDialog
        open={approvalOpen}
        onClose={() => setApprovalOpen(false)}
      />

      <TenantEditor
        open={editorOpen}
        tenant={editTarget}
        isAdmin={isAdmin}
        onClose={closeEditor}
        onDone={() => {
          closeEditor();
          invalidate();
        }}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onCancel={() => setDeleteTarget(null)}
        onConfirm={async () => {
          if (!deleteTarget) return;
          setBusy(true);
          try {
            await tenantsApi.remove(deleteTarget.id);
            toast.success(t('tenants.deletedToast', { name: deleteTarget.name || deleteTarget.id }));
            setDeleteTarget(null);
            onSelect('');
            invalidate();
          } catch (err) {
            toast.error(t('tenants.deleteFailed'), errorMessage(err));
          } finally {
            setBusy(false);
          }
        }}
        title={t('tenants.deleteTitle')}
        message={t('tenants.deleteBody', {
          name: deleteTarget?.name || deleteTarget?.id || '',
        })}
        confirmText={t('tenants.deleteConfirm')}
        requireText={deleteTarget?.id}
        danger
        loading={busy}
      />
    </>
  );
}

/* ---------------------------------------------------------------------------
   详情
   --------------------------------------------------------------------------- */

function TenantDetail({
  tenant,
  tenants,
  isAdmin,
  canQuota,
  onClose,
  onOpenUsers,
  onEdit,
  onChanged,
  onRequestDelete,
}: {
  tenant: TenantOut;
  tenants: TenantOut[];
  isAdmin: boolean;
  canQuota: boolean;
  onClose: () => void;
  onOpenUsers: () => void;
  onEdit: () => void;
  onChanged: () => void;
  onRequestDelete: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const { hasPermission } = useAuth();
  const canEditSettings = hasPermission('tenant.settings.manage');
  const [moveOpen, setMoveOpen] = useState(false);
  const [moveOutTarget, setMoveOutTarget] = useState<UserOut | null>(null);
  const [disableOpen, setDisableOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  /* 展开区只显示一个分区：成员是主视图，额度与设置各占一个页签，
     避免 21 个额度字段常驻把整页拉长。 */
  const [tab, setTab] = useState<
    'members' | 'quota' | 'requests' | 'usage' | 'settings'
  >('members');
  const [quotaDraft, setQuotaDraft] = useState<QuotaLimits | null>(null);
  const [quotaValid, setQuotaValid] = useState(true);
  const [quotaTouched, setQuotaTouched] = useState(false);
  const [quotaError, setQuotaError] = useState('');
  /* 保存成功的绿点只亮一小会儿，随后回落到「没有未保存的修改」 */
  const [quotaSaved, setQuotaSaved] = useState(false);
  const quotaSavedTimer = useRef<number | null>(null);
  const quotaInitRef = useRef('');

  const membersQuery = useQuery({
    queryKey: ['users', tenant.id],
    queryFn: () => usersApi.list({ tenant_id: tenant.id }),
    staleTime: 20_000,
  });
  const members = useMemo(() => membersQuery.data ?? [], [membersQuery.data]);

  /* 角色列显示中文名：内置角色走 i18n，自定义角色用 /roles 里的名字 */
  const roleLabel = useRoleLabel();

  const quotaQuery = useQuery({
    queryKey: ['tenant-quota', tenant.id],
    queryFn: () => tenantsApi.getQuota(tenant.id),
    enabled: canQuota,
    staleTime: 30_000,
    retry: false,
  });

  /* 与工作台、租户列表共用同一份待审批查询：任一处处理完都会一起刷新 */
  const requestsQuery = useQuotaApprovals(Boolean(canQuota));
  const pendingRequests = useMemo(
    () =>
      (requestsQuery.data?.items ?? []).filter(
        (item) => item.tenant_id === tenant.id,
      ),
    [requestsQuery.data, tenant.id],
  );

  const settingsQuery = useQuery({
    queryKey: ['tenant-settings', tenant.id],
    queryFn: () => tenantsApi.getSettings(tenant.id),
    enabled: canEditSettings,
    staleTime: 30_000,
    retry: false,
  });

  const saveFlag = async (
    patch: { ai_enabled?: boolean; notify_tenant_admins?: boolean },
  ) => {
    setBusy(true);
    try {
      await tenantsApi.saveSettings(tenant.id, patch);
      await queryClient.invalidateQueries({
        queryKey: ['tenant-settings', tenant.id],
      });
      toast.success(t('tenants.settingsSaved'));
    } catch (err) {
      toast.error(t('tenants.settingsSaveFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (!quotaQuery.data) return;
    if (quotaInitRef.current === tenant.id) return;
    quotaInitRef.current = tenant.id;
    setQuotaDraft(quotaQuery.data.configured ? quotaQuery.data.quota : null);
    setQuotaTouched(false);
    setQuotaError('');
    setQuotaSaved(false);
  }, [quotaQuery.data, tenant.id]);

  useEffect(
    () => () => {
      if (quotaSavedTimer.current) window.clearTimeout(quotaSavedTimer.current);
    },
    [],
  );

  const isDefault = tenant.id === 'default';
  const deleteBlocked = (tenant.member_count || 0) > 0;

  const refreshMembers = () => {
    void queryClient.invalidateQueries({ queryKey: ['users'] });
    void queryClient.invalidateQueries({ queryKey: ['tenants'] });
    invalidateQuota(queryClient);
    onChanged();
  };

  const saveQuota = async () => {
    setBusy(true);
    setQuotaError('');
    setQuotaSaved(false);
    if (quotaSavedTimer.current) {
      window.clearTimeout(quotaSavedTimer.current);
      quotaSavedTimer.current = null;
    }
    try {
      await tenantsApi.saveQuota(tenant.id, quotaDraft);
      toast.success(t('tenants.quotaSaved'));
      setQuotaTouched(false);
      setQuotaSaved(true);
      quotaSavedTimer.current = window.setTimeout(() => setQuotaSaved(false), 2600);
      void queryClient.invalidateQueries({ queryKey: ['tenant-quota', tenant.id] });
      void queryClient.invalidateQueries({ queryKey: ['quota', 'overview'] });
      invalidateQuota(queryClient);
      onChanged();
    } catch (err) {
      const message = errorMessage(err);
      setQuotaError(message || t('tenants.quotaStatusError'));
      toast.error(t('tenants.quotaSaveFailed'), message);
    } finally {
      setBusy(false);
    }
  };

  /* 保存栏与组额度、申请弹窗同一套状态语义：保存中 / 输入不合法 / 保存失败 /
     有未保存的修改 / 刚保存成功 / 无改动 */
  const quotaState = busy
    ? 'saving'
    : !quotaValid
      ? 'invalid'
      : quotaError
        ? 'error'
        : quotaTouched
          ? 'dirty'
          : quotaSaved
            ? 'saved'
            : 'clean';
  const quotaStatus =
    quotaState === 'saving'
      ? t('tenants.quotaStatusSaving')
      : quotaState === 'invalid'
        ? t('tenants.quotaStatusInvalid')
        : quotaState === 'error'
          ? t('tenants.quotaStatusError')
          : quotaState === 'dirty'
            ? t('tenants.quotaUnsaved')
            : quotaState === 'saved'
              ? t('tenants.quotaStatusSaved')
              : t('tenants.quotaSavedHint');

  return (
    <Modal
      open
      onClose={onClose}
      size="xl"
      /* 与用户组详情同一套：页签吸顶时正文上内边距交给页签，避免滚动内容从
         页签上方的缝隙里透出来 */
      className="modal-detail-tabs"
      closeOnEsc={!disableOpen && !moveOpen && !moveOutTarget}
      title={
        <span className="tenant-modal-title">
          {tenant.name || tenant.id}
          {tenant.status === 'active' ? (
            <Badge variant="success" dot size="sm">
              {t('tenants.statusActive')}
            </Badge>
          ) : (
            <Badge variant="neutral" dot size="sm">
              {t('tenants.statusDisabled')}
            </Badge>
          )}
          {isDefault ? (
            <Badge variant="neutral" size="sm">
              {t('tenants.defaultBadge')}
            </Badge>
          ) : null}
          {tenant.internal_visibility === 'shared' ? (
            <Badge variant="accent" size="sm">
              {t('tenants.visibilityShared')}
            </Badge>
          ) : null}
        </span>
      }
      description={
        <span className="tenant-modal-desc">
          <span className="mono">{tenant.id}</span>
          <span aria-hidden="true">·</span>
          <span>{t('tenants.membersCount', { n: tenant.member_count })}</span>
          <span aria-hidden="true">·</span>
          <span>{t('tenants.groupsCount', { n: tenant.group_count })}</span>
          <span aria-hidden="true">·</span>
          <span>
            {tenant.internal_visibility === 'shared'
              ? t('tenants.visibilityShared')
              : t('tenants.visibilityIsolated')}
          </span>
        </span>
      }
      footer={
        <div className="tenant-modal-foot">
          <Button variant="ghost" size="sm" onClick={onOpenUsers}>
            {t('tenants.openUsers')}
          </Button>
          <div className="tenant-modal-foot-actions">
            <Button variant="secondary" size="sm" onClick={onClose}>
              {t('common.close')}
            </Button>
            <Button
              variant="primary"
              size="sm"
              icon={<IconEdit size={14} />}
              onClick={onEdit}
            >
              {t('tenants.editTitle')}
            </Button>
          </div>
        </div>
      }
    >
      {tenant.description ? (
        <p className="tenant-modal-note">{tenant.description}</p>
      ) : null}

      <div className="tenant-detail-bar">
        <SegmentedControl
          value={tab}
          onChange={setTab}
          ariaLabel={t('tenants.detailTabsAria')}
          options={[
            {
              value: 'members',
              label: t('tenants.tabMembers', { n: tenant.member_count }),
            },
            { value: 'quota', label: t('tenants.tabQuota') },
            {
              value: 'requests',
              label: pendingRequests.length
                ? `${t('tenants.tabRequests')} · ${pendingRequests.length}`
                : t('tenants.tabRequests'),
            },
            { value: 'usage', label: t('tenants.tabUsage') },
            { value: 'settings', label: t('tenants.tabSettings') },
          ]}
        />
        <div className="tenant-detail-actions">
          {tab === 'members' && isAdmin ? (
            <Button
              variant="secondary"
              size="sm"
              icon={<IconPlus size={14} />}
              onClick={() => setMoveOpen(true)}
            >
              {t('tenants.addMember')}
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
            title={t('tenants.membersEmpty')}
            description={t('tenants.membersEmptyDesc')}
          />
        ) : (
          <div className="table-container tenant-member-scroll">
            <table className="table table-dense">
              <thead>
                <tr>
                  <th>{t('users.colUsername')}</th>
                  <th>{t('users.colRole')}</th>
                  <th>{t('tenants.memberJoined')}</th>
                  {isAdmin ? <th style={{ width: 56 }} /> : null}
                </tr>
              </thead>
              <tbody>
                {members.map((member) => (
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
                      <Badge
                        variant={roleMeta(member.role, t).variant}
                        dot
                        size="sm"
                        title={`${roleLabel(member.role)} · ${member.role}`}
                      >
                        {roleLabel(member.role)}
                      </Badge>
                    </td>
                    <td className="fs-sm text-muted">
                      {member.created ? formatDateTime(member.created) : '—'}
                    </td>
                    {isAdmin ? (
                      <td className="ta-right">
                        <IconButton
                          label={t('tenants.moveOutAria', { name: member.username })}
                          onClick={() => setMoveOutTarget(member)}
                        >
                          <IconLogout size={14} />
                        </IconButton>
                      </td>
                    ) : null}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      ) : tab === 'requests' ? (
        canQuota ? (
          <>
            <p className="tenant-panel-sub">{t('tenants.requestsHint')}</p>
            {requestsQuery.isLoading ? (
              <div className="tenant-loading" role="status" aria-label={t('common.loading')}>
                {[0, 1].map((i) => (
                  <div key={i} className="skeleton skeleton-text tenant-loading-row" />
                ))}
              </div>
            ) : pendingRequests.length === 0 ? (
              <div className="fs-sm text-muted">{t('tenants.requestsEmpty')}</div>
            ) : (
              <QuotaApprovalList items={pendingRequests} />
            )}
          </>
        ) : (
          <div className="fs-sm text-muted">{t('tenants.quotaNoPermission')}</div>
        )
      ) : tab === 'quota' ? (
        canQuota ? (
          <>
            <p className="tenant-panel-sub">{t('tenants.quotaHint')}</p>
            {quotaQuery.isLoading ? (
              <div className="tenant-loading" role="status" aria-label={t('common.loading')}>
                {[0, 1, 2].map((i) => (
                  <div key={i} className="skeleton skeleton-text tenant-loading-row" />
                ))}
              </div>
            ) : quotaQuery.isError ? (
              <Notice tone="warning" title={t('tenants.quotaLoadFailed')}>
                {errorMessage(quotaQuery.error)}
              </Notice>
            ) : (
              <>
                {quotaQuery.data?.configured ? (
                  <div className="fs-xs text-muted tenant-quota-meta">
                    {t('tenants.quotaConfiguredMeta', {
                      who: quotaQuery.data.updated_by || '—',
                      at: quotaQuery.data.updated
                        ? formatDateTime(quotaQuery.data.updated)
                        : '—',
                    })}
                  </div>
                ) : null}
                <QuotaEditor
                  value={quotaDraft}
                  onChange={(next) => {
                    setQuotaDraft(next);
                    setQuotaTouched(true);
                    setQuotaError('');
                    setQuotaSaved(false);
                  }}
                  onValidityChange={setQuotaValid}
                  inherited={null}
                  inheritHint={t('tenants.quotaInheritHint')}
                  disabled={busy}
                />
                <div className={`quota-savebar is-${quotaState}`}>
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
                    disabled={!quotaTouched || busy || !quotaValid}
                    loading={busy}
                    icon={
                      quotaState === 'saved' ? <IconCheck size={15} /> : undefined
                    }
                    onClick={() => void saveQuota()}
                  >
                    {t('tenants.quotaSave')}
                  </Button>
                </div>
              </>
            )}
          </>
        ) : (
          <div className="fs-sm text-muted">{t('tenants.quotaNoPermission')}</div>
        )
      ) : tab === 'usage' ? (
        <TenantUsagePanel tenantId={tenant.id} canManage={canEditSettings} />
      ) : (
        <>
          {isDefault ? (
            <Notice tone="info">{t('tenants.defaultNotice')}</Notice>
          ) : null}
          {tenant.status === 'disabled' ? (
            <Notice tone="warning">{t('tenants.disabledNotice')}</Notice>
          ) : null}
          <div className="tenant-settings">
            <div className="tenant-setting">
              <div className="tenant-setting-main">
                <div className="tenant-setting-title">{t('tenants.aiEnabled')}</div>
                <div className="tenant-setting-hint">{t('tenants.aiEnabledHint')}</div>
              </div>
              <Switch
                checked={Boolean(settingsQuery.data?.ai_enabled ?? true)}
                ariaLabel={t('tenants.aiEnabled')}
                disabled={!canEditSettings || busy || settingsQuery.isLoading}
                onChange={(next) => void saveFlag({ ai_enabled: next })}
              />
            </div>
            <div className="tenant-setting">
              <div className="tenant-setting-main">
                <div className="tenant-setting-title">{t('tenants.notifyAdmins')}</div>
                <div className="tenant-setting-hint">{t('tenants.notifyAdminsHint')}</div>
              </div>
              <Switch
                checked={Boolean(settingsQuery.data?.notify_tenant_admins ?? false)}
                ariaLabel={t('tenants.notifyAdmins')}
                disabled={!canEditSettings || busy || settingsQuery.isLoading}
                onChange={(next) =>
                  void saveFlag({ notify_tenant_admins: next })
                }
              />
            </div>
            <div className="tenant-setting">
              <div className="tenant-setting-main">
                <div className="tenant-setting-title">{t('tenants.statusActive')}</div>
                <div className="tenant-setting-hint">{t('tenants.statusHint')}</div>
              </div>
              <Switch
                checked={tenant.status === 'active'}
                ariaLabel={t('tenants.statusToggleAria')}
                disabled={!isAdmin || isDefault || busy}
                onChange={(next) => {
                  if (next) {
                    void tenantsApi
                      .update(tenant.id, { status: 'active' })
                      .then(() => {
                        toast.success(t('tenants.enabledToast'));
                        refreshMembers();
                      })
                      .catch((err) => toast.error(t('tenants.failed'), errorMessage(err)));
                  } else {
                    setDisableOpen(true);
                  }
                }}
              />
            </div>
            <div className="tenant-setting is-danger">
              <div className="tenant-setting-main">
                <div className="tenant-setting-title">{t('tenants.delete')}</div>
                <div className="tenant-setting-hint">
                  {deleteBlocked
                    ? t('tenants.deleteBlocked', { n: tenant.member_count })
                    : t('tenants.deleteHint')}
                </div>
              </div>
              <Button
                variant="danger"
                size="sm"
                icon={<IconTrash size={14} />}
                disabled={!isAdmin || isDefault || deleteBlocked || busy}
                title={deleteBlocked ? t('tenants.deleteBlocked', { n: tenant.member_count }) : undefined}
                onClick={onRequestDelete}
              >
                {t('tenants.delete')}
              </Button>
            </div>
          </div>
          <div className="tenant-settings-meta fs-xs text-muted">
            {t('tenants.createdAtBy', {
              at: tenant.created ? formatDateTime(tenant.created) : '—',
              who: tenant.created_by || '—',
            })}
          </div>
        </>
      )}

      <ConfirmDialog
        open={disableOpen}
        onCancel={() => setDisableOpen(false)}
        onConfirm={async () => {
          setBusy(true);
          try {
            await tenantsApi.update(tenant.id, { status: 'disabled' });
            toast.success(t('tenants.disabledToast'));
            setDisableOpen(false);
            refreshMembers();
          } catch (err) {
            toast.error(t('tenants.failed'), errorMessage(err));
          } finally {
            setBusy(false);
          }
        }}
        title={t('tenants.disableTitle')}
        message={t('tenants.disableBody')}
        confirmText={t('tenants.disableConfirm')}
        danger
        loading={busy}
      />

      <MoveMemberDialog
        open={moveOpen}
        tenant={tenant}
        onClose={() => setMoveOpen(false)}
        onDone={() => {
          setMoveOpen(false);
          refreshMembers();
          onChanged();
        }}
      />

      <MoveOutDialog
        open={Boolean(moveOutTarget)}
        username={moveOutTarget?.username ?? ''}
        from={tenant}
        tenants={tenants}
        onClose={() => setMoveOutTarget(null)}
        onDone={() => {
          setMoveOutTarget(null);
          refreshMembers();
          onChanged();
        }}
      />
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   迁入成员
   --------------------------------------------------------------------------- */

function MoveMemberDialog({
  open,
  tenant,
  onClose,
  onDone,
}: {
  open: boolean;
  tenant: TenantOut;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [busy, setBusy] = useState(false);

  const usersQuery = useQuery({
    queryKey: ['users', ''],
    queryFn: () => usersApi.list(),
    enabled: open,
    staleTime: 20_000,
    retry: false,
  });
  const candidates = useMemo(
    () =>
      (usersQuery.data ?? []).filter(
        (item) => (item.tenant_id || 'default') !== tenant.id,
      ),
    [usersQuery.data, tenant.id],
  );

  const submit = async (usernames: string[]) => {
    if (usernames.length === 0) return;
    setBusy(true);
    const results = await Promise.allSettled(
      usernames.map((username) =>
        usersApi.update(username, {
          tenant_id: tenant.id,
          set_tenant: true,
        }),
      ),
    );
    setBusy(false);
    const ok = results.filter((item) => item.status === 'fulfilled').length;
    const failed = results.length - ok;
    if (failed === 0) {
      toast.success(t('tenants.membersMovedToast', { n: ok }));
    } else if (ok === 0) {
      toast.error(t('tenants.memberMoveFailed'));
    } else {
      toast.warning(t('tenants.membersMovedPartial', { ok, failed }));
    }
    onDone();
  };

  return (
    <UserPickerDialog
      open={open}
      onClose={onClose}
      title={t('tenants.addMemberTitle')}
      description={t('tenants.addMemberHint')}
      users={candidates}
      loading={usersQuery.isLoading}
      busy={busy}
      warning={t('tenants.addMemberWarning')}
      emptyText={t('tenants.addMemberEmpty')}
      noMatchText={t('userPicker.noMatch')}
      searchPlaceholder={t('tenants.addMemberSearch')}
      selectAllLabel={t('userPicker.selectAll')}
      submitText={(n) =>
        n > 0 ? t('tenants.addMembersAction', { n }) : t('tenants.addMember')
      }
      meta={(item) =>
        `${item.email ? `${item.email} · ` : ''}${item.tenant_id || 'default'}`
      }
      onSubmit={(usernames) => void submit(usernames)}
    />
  );
}

/* ---------------------------------------------------------------------------
   迁出成员
   --------------------------------------------------------------------------- */

function MoveOutDialog({
  open,
  username,
  from,
  tenants,
  onClose,
  onDone,
}: {
  open: boolean;
  username: string;
  from: TenantOut;
  tenants: TenantOut[];
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const initRef = useRef('');

  /* 停用的租户不作为目标：迁进去等于把人直接锁在门外，多半不是本意。 */
  const options = tenants.filter(
    (item) => item.id !== from.id && item.status === 'active',
  );

  useEffect(() => {
    if (!open) {
      initRef.current = '';
      return;
    }
    const key = `${username}@${from.id}`;
    // 租户列表刷新会换掉数组引用，不能用它当「重新初始化」的信号，
    // 否则管理员正在选目标时会被打回默认值
    if (initRef.current === key) return;
    initRef.current = key;
    const preferred = options.find((item) => item.id === 'default') ?? options[0];
    setTarget(preferred?.id ?? '');
    // options 每次渲染都是新数组，依赖只取会影响默认值的原始数据
  }, [open, username, from.id, tenants]);

  const submit = async () => {
    if (!target) return;
    setBusy(true);
    try {
      await usersApi.update(username, { tenant_id: target, set_tenant: true });
      toast.success(t('tenants.moveOutToast', { name: username }));
      onDone();
    } catch (err) {
      toast.error(t('tenants.moveOutFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t('tenants.moveOutTitle', { name: username })}
      description={t('tenants.moveOutHint')}
      size="md"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={() => void submit()}
            disabled={!target}
            loading={busy}
          >
            {t('tenants.moveOutAction')}
          </Button>
        </>
      }
    >
      <div className="dyn-list">
        <Field label={t('tenants.moveOutPick')} required>
          <Select
            value={target}
            onChange={(event) => setTarget(event.target.value)}
            options={[
              { label: t('tenants.moveOutPick'), value: '' },
              ...options.map((item) => ({
                label: item.name || item.id,
                value: item.id,
              })),
            ]}
          />
        </Field>
        {options.length === 0 ? (
          <Notice tone="info">{t('tenants.moveOutEmpty')}</Notice>
        ) : (
          <Notice tone="warning">{t('tenants.moveOutWarning')}</Notice>
        )}
      </div>
    </Modal>
  );
}

/* ---------------------------------------------------------------------------
   新建 / 编辑
   --------------------------------------------------------------------------- */

function TenantEditor({
  open,
  tenant,
  isAdmin,
  onClose,
  onDone,
}: {
  open: boolean;
  tenant: TenantOut | null;
  isAdmin: boolean;
  onClose: () => void;
  onDone: () => void;
}) {
  const t = useT();
  const toast = useToast();
  const isEdit = Boolean(tenant);
  const isDefault = tenant?.id === 'default';
  const [id, setId] = useState('');
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [visibility, setVisibility] = useState<'isolated' | 'shared'>('isolated');
  const [status, setStatus] = useState<'active' | 'disabled'>('active');
  const [busy, setBusy] = useState(false);
  const [idError, setIdError] = useState('');

  useEffect(() => {
    if (!open) return;
    setId(tenant?.id ?? '');
    setName(tenant?.name ?? '');
    setDescription(tenant?.description ?? '');
    setVisibility(tenant?.internal_visibility ?? 'isolated');
    setStatus(tenant?.status ?? 'active');
    setIdError('');
  }, [open, tenant]);

  const submit = async () => {
    if (!isEdit) {
      const clean = id.trim().toLowerCase();
      if (!clean) {
        setIdError(t('tenants.validation.idRequired'));
        return;
      }
      if (!/^[a-z0-9][a-z0-9_.-]*$/.test(clean) || clean.length > 32) {
        setIdError(t('tenants.validation.idFormat'));
        return;
      }
    }
    if (!name.trim()) {
      toast.error(t('tenants.validation.nameRequired'));
      return;
    }
    setBusy(true);
    try {
      if (isEdit && tenant) {
        await tenantsApi.update(tenant.id, {
          name: name.trim(),
          description: description.trim(),
          ...(isAdmin && !isDefault
            ? { status, internal_visibility: visibility }
            : {}),
        });
        toast.success(t('tenants.updatedToast'));
      } else {
        await tenantsApi.create({
          id: id.trim().toLowerCase(),
          name: name.trim(),
          description: description.trim(),
          status,
          internal_visibility: visibility,
        });
        toast.success(t('tenants.createdToast'));
      }
      onDone();
    } catch (err) {
      toast.error(isEdit ? t('tenants.updateFailed') : t('tenants.createFailed'), errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={isEdit ? t('tenants.editTitle') : t('tenants.newTitle')}
      size="lg"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button variant="primary" onClick={() => void submit()} loading={busy}>
            {isEdit ? t('common.save') : t('tenants.create')}
          </Button>
        </>
      }
    >
      <div className="tenant-form">
        <section className="tenant-form-section">
          <h4 className="tenant-form-title">{t('tenants.formBasic')}</h4>
          <Field
            label={t('tenants.fieldId')}
            required={!isEdit}
            error={idError}
            hint={t('tenants.fieldIdHint')}
          >
            <Input
              value={id}
              onChange={(event) => setId(event.target.value)}
              disabled={isEdit}
              placeholder="acme"
              autoComplete="off"
            />
          </Field>
          <Field label={t('tenants.fieldName')} required>
            <Input value={name} onChange={(event) => setName(event.target.value)} />
          </Field>
          <Field label={t('tenants.fieldDescription')}>
            <Textarea
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              rows={2}
              maxLength={255}
            />
          </Field>
        </section>

        <section className="tenant-form-section">
          <h4 className="tenant-form-title">{t('tenants.formPolicy')}</h4>
          <div className="field-row">
            <Field
              label={t('tenants.fieldVisibility')}
              hint={t('tenants.fieldVisibilityHint')}
            >
              <Select
                value={visibility}
                onChange={(event) =>
                  setVisibility(event.target.value as 'isolated' | 'shared')
                }
                disabled={!isAdmin || isDefault}
                options={[
                  { label: t('tenants.visibilityIsolated'), value: 'isolated' },
                  { label: t('tenants.visibilityShared'), value: 'shared' },
                ]}
              />
            </Field>
            {isEdit && isAdmin && !isDefault ? (
              <Field label={t('tenants.fieldStatus')} hint={t('tenants.fieldStatusHint')}>
                <Select
                  value={status}
                  onChange={(event) =>
                    setStatus(event.target.value as 'active' | 'disabled')
                  }
                  options={[
                    { label: t('tenants.statusActive'), value: 'active' },
                    { label: t('tenants.statusDisabled'), value: 'disabled' },
                  ]}
                />
              </Field>
            ) : null}
          </div>
        </section>

        {isDefault ? <Notice tone="info">{t('tenants.defaultLocked')}</Notice> : null}
      </div>
    </Modal>
  );
}
