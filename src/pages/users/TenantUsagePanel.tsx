/* ==========================================================================
   pvecenter — 租户用量（总量 → 组 → 人）与周期报表订阅

   数字全部来自后端 tenantusage（与额度页同一份读数）；这里只负责展示与
   订阅的增删改。报表走既有邮件通道，因此这里不提供「测试 SMTP」入口 ——
   那在「设置 → 邮件通知」里。
   ========================================================================== */

import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { tenantsApi } from '../../api/endpoints';
import { errorMessage } from '../../api/client';
import { useT } from '../../i18n';
import { useToast } from '../../hooks/useToast';
import { Badge } from '../../components/ui/Badge';
import { Button, IconButton } from '../../components/ui/Button';
import { Field, Input, Select, Switch } from '../../components/ui/Input';
import { Notice } from '../../components/ui/EmptyState';
import { formatDateTime } from '../../utils/format';
import {
  IconVm,
  IconCpu,
  IconMemory,
  IconStorage,
  IconNetwork,
} from '../../components/Icons';
import { StatCell, StatStrip } from '../../components/ui/Card';
import type { TenantUsageBucket, UsageReport } from '../../api/types';

function memoryLabel(mb: number): string {
  const value = Math.max(0, Math.round(mb));
  return value >= 1024 ? `${(value / 1024).toFixed(1)} GB` : `${value} MB`;
}

function BucketCells({ usage }: { usage: TenantUsageBucket }) {
  return (
    <>
      <td>{usage.guests}</td>
      <td>{usage.cores}</td>
      <td>{memoryLabel(usage.memory_mb)}</td>
      <td>{usage.disk_gb} GB</td>
      <td>{usage.ip}</td>
    </>
  );
}

export function TenantUsagePanel({
  tenantId,
  canManage,
}: {
  tenantId: string;
  canManage: boolean;
}) {
  const t = useT();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [groupId, setGroupId] = useState('');
  const [busy, setBusy] = useState('');
  /* 新建订阅的表单。范围默认整个租户；周期默认每周。 */
  const [draftGroup, setDraftGroup] = useState('');
  const [draftPeriod, setDraftPeriod] = useState<'weekly' | 'monthly'>('weekly');
  const [draftRecipients, setDraftRecipients] = useState('');
  const [draftEnabled, setDraftEnabled] = useState(true);

  const usageQuery = useQuery({
    queryKey: ['tenant-usage', tenantId, groupId],
    queryFn: () => tenantsApi.usage(tenantId, groupId || undefined),
    staleTime: 30_000,
    retry: false,
  });

  const reportsQuery = useQuery({
    queryKey: ['tenant-usage-reports', tenantId],
    queryFn: () => tenantsApi.usageReports(tenantId),
    enabled: canManage,
    staleTime: 20_000,
    retry: false,
  });

  const data = usageQuery.data;
  const reports = reportsQuery.data ?? [];
  const groupOptions = useMemo(
    () => [
      { label: t('tenants.usageAllMembers'), value: '' },
      ...(data?.groups ?? []).map((item) => ({
        label: item.name || item.id,
        value: item.id,
      })),
    ],
    [data?.groups, t],
  );

  const refreshReports = () =>
    queryClient.invalidateQueries({ queryKey: ['tenant-usage-reports', tenantId] });

  const saveReport = async () => {
    setBusy('save');
    try {
      await tenantsApi.saveUsageReport(tenantId, {
        group_id: draftGroup,
        period: draftPeriod,
        recipients: draftRecipients,
        enabled: draftEnabled,
      });
      setDraftRecipients('');
      await refreshReports();
      toast.success(t('tenants.usageReportSaved'));
    } catch (err) {
      toast.error(t('tenants.usageReportSaveFailed'), errorMessage(err));
    } finally {
      setBusy('');
    }
  };

  const toggleReport = async (report: UsageReport, enabled: boolean) => {
    setBusy(`toggle:${report.id}`);
    try {
      await tenantsApi.saveUsageReport(tenantId, {
        id: report.id,
        group_id: report.group_id,
        period: report.period,
        recipients: report.recipients.join(','),
        enabled,
      });
      await refreshReports();
    } catch (err) {
      toast.error(t('tenants.usageReportSaveFailed'), errorMessage(err));
    } finally {
      setBusy('');
    }
  };

  const deleteReport = async (report: UsageReport) => {
    setBusy(`delete:${report.id}`);
    try {
      await tenantsApi.deleteUsageReport(tenantId, report.id);
      await refreshReports();
      toast.success(t('tenants.usageReportDeleted'));
    } catch (err) {
      toast.error(t('tenants.failed'), errorMessage(err));
    } finally {
      setBusy('');
    }
  };

  const testReport = async (report: UsageReport) => {
    setBusy(`test:${report.id}`);
    try {
      const result = await tenantsApi.runUsageReport(tenantId, report.id, true);
      toast.success(
        t('tenants.usageReportTestDry', { detail: result.detail || result.subject }),
      );
    } catch (err) {
      toast.error(t('tenants.failed'), errorMessage(err));
    } finally {
      setBusy('');
    }
  };

  if (usageQuery.isLoading) {
    return (
      <div className="tenant-loading" role="status" aria-label={t('common.loading')}>
        {[0, 1, 2].map((i) => (
          <div key={i} className="skeleton skeleton-text tenant-loading-row" />
        ))}
      </div>
    );
  }
  if (usageQuery.isError || !data) {
    return (
      <Notice tone="warning" title={t('tenants.usageLoadFailed')}>
        {usageQuery.isError ? errorMessage(usageQuery.error) : ''}
      </Notice>
    );
  }

  const totals = data.totals;
  const groupName = (id: string) =>
    data.groups.find((item) => item.id === id)?.name || id;

  return (
    <div className="tenant-usage-panel">
      <div className="tenant-usage-head">
        <Field label={t('tenants.usageScope')}>
          <Select
            value={groupId}
            onChange={(e) => setGroupId(e.target.value)}
            options={groupOptions}
            style={{ minWidth: 180 }}
          />
        </Field>
        <span className="fs-xs text-muted tenant-usage-hint">
          {t('tenants.usageHint')}
        </span>
      </div>

      <p className="tenant-panel-sub">{t('tenants.usageHint2')}</p>

      {data.error ? (
        <Notice tone="warning" title={t('tenants.usageErrorTitle')}>
          {t('tenants.usageError', { msg: data.error })}
        </Notice>
      ) : null}

      <StatStrip columns={5} size="sm" variant="flush">
        <StatCell
          label={t('tenants.usageTotalGuests')}
          value={
            <>
              {totals.guests}
              <span className="fs-xs text-muted">
                （{totals.vms} / {totals.cts}）
              </span>
            </>
          }
          icon={<IconVm size={16} />}
          tone="accent"
        />
        <StatCell
          label={t('tenants.usageTotalCores')}
          value={totals.cores}
          icon={<IconCpu size={16} />}
          tone="neutral"
        />
        <StatCell
          label={t('tenants.usageTotalMemory')}
          value={memoryLabel(totals.memory_mb)}
          icon={<IconMemory size={16} />}
          tone="neutral"
        />
        <StatCell
          label={t('tenants.usageTotalDisk')}
          value={`${totals.disk_gb} GB`}
          icon={<IconStorage size={16} />}
          tone="neutral"
        />
        <StatCell
          label={t('tenants.usageTotalIp')}
          value={totals.ip}
          icon={<IconNetwork size={16} />}
          tone="neutral"
        />
      </StatStrip>

      <h4 className="tenant-usage-subtitle">{t('tenants.usageGroupsTitle')}</h4>
      {data.groups.length === 0 ? (
        <p className="fs-sm text-muted">{t('tenants.usageGroupsEmpty')}</p>
      ) : (
        <div className="table-container tenant-member-scroll">
          <table className="table table-dense">
            <thead>
              <tr>
                <th>{t('tenants.usageColName')}</th>
                <th>{t('tenants.usageColMembers')}</th>
                <th>{t('tenants.usageColGuests')}</th>
                <th>{t('tenants.usageColCores')}</th>
                <th>{t('tenants.usageColMemory')}</th>
                <th>{t('tenants.usageColDisk')}</th>
                <th>{t('tenants.usageColIp')}</th>
              </tr>
            </thead>
            <tbody>
              {data.groups.map((item) => (
                <tr key={item.id}>
                  <td className="fw-500">{item.name || item.id}</td>
                  <td>{item.member_count}</td>
                  <BucketCells usage={item.usage} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h4 className="tenant-usage-subtitle">{t('tenants.usageUsersTitle')}</h4>
      {data.users.length === 0 ? (
        <p className="fs-sm text-muted">{t('tenants.usageEmpty')}</p>
      ) : (
        <div className="table-container tenant-member-scroll">
          <table className="table table-dense">
            <thead>
              <tr>
                <th>{t('users.colUsername')}</th>
                <th>{t('tenants.usageColGroups')}</th>
                <th>{t('tenants.usageColGuests')}</th>
                <th>{t('tenants.usageColCores')}</th>
                <th>{t('tenants.usageColMemory')}</th>
                <th>{t('tenants.usageColDisk')}</th>
                <th>{t('tenants.usageColIp')}</th>
              </tr>
            </thead>
            <tbody>
              {data.users.map((item) => (
                <tr key={item.username}>
                  <td className="fw-500">{item.username}</td>
                  <td>
                    {item.group_names.length === 0 ? (
                      <span className="text-muted">—</span>
                    ) : (
                      item.group_names.map((name) => (
                        <Badge key={name} variant="neutral" size="sm">
                          {name}
                        </Badge>
                      ))
                    )}
                  </td>
                  <BucketCells usage={item.usage} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {canManage ? (
        <>
          <h4 className="tenant-usage-subtitle">{t('tenants.usageReportsTitle')}</h4>
          <p className="tenant-panel-sub">{t('tenants.usageReportsHint')}</p>

          {reports.length === 0 ? (
            <p className="fs-sm text-muted">{t('tenants.usageReportEmpty')}</p>
          ) : (
            <div className="table-container tenant-member-scroll">
              <table className="table table-dense">
                <thead>
                  <tr>
                    <th>{t('tenants.usageReportScope')}</th>
                    <th>{t('tenants.usageReportPeriod')}</th>
                    <th>{t('tenants.usageReportRecipients')}</th>
                    <th>{t('tenants.usageReportNextDue')}</th>
                    <th>{t('tenants.usageReportEnabled')}</th>
                    <th style={{ width: 96 }} />
                  </tr>
                </thead>
                <tbody>
                  {reports.map((report) => (
                    <tr key={report.id}>
                      <td>
                        {report.group_id
                          ? groupName(report.group_id)
                          : t('tenants.usageReportTenantWide')}
                      </td>
                      <td>
                        {report.period === 'monthly'
                          ? t('tenants.usageReportMonthly')
                          : t('tenants.usageReportWeekly')}
                      </td>
                      <td className="fs-sm">{report.recipients.join('，')}</td>
                      <td className="fs-sm text-muted">
                        {report.enabled
                          ? formatDateTime(report.next_due * 1000)
                          : '—'}
                      </td>
                      <td>
                        <Switch
                          checked={report.enabled}
                          ariaLabel={t('tenants.usageReportEnabled')}
                          disabled={busy === `toggle:${report.id}`}
                          onChange={(next) => void toggleReport(report, next)}
                        />
                      </td>
                      <td className="ta-right">
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={busy === `test:${report.id}`}
                          onClick={() => void testReport(report)}
                        >
                          {t('tenants.usageReportTest')}
                        </Button>
                        <IconButton
                          label={t('tenants.usageReportDelete')}
                          disabled={busy === `delete:${report.id}`}
                          onClick={() => void deleteReport(report)}
                        >
                          ×
                        </IconButton>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <div className="tenant-usage-report-form">
            <Field label={t('tenants.usageReportScope')}>
              <Select
                value={draftGroup}
                onChange={(e) => setDraftGroup(e.target.value)}
                options={[
                  { label: t('tenants.usageReportTenantWide'), value: '' },
                  ...(data.groups ?? []).map((item) => ({
                    label: item.name || item.id,
                    value: item.id,
                  })),
                ]}
              />
            </Field>
            <Field label={t('tenants.usageReportPeriod')}>
              <Select
                value={draftPeriod}
                onChange={(e) =>
                  setDraftPeriod(e.target.value === 'monthly' ? 'monthly' : 'weekly')
                }
                options={[
                  { label: t('tenants.usageReportWeekly'), value: 'weekly' },
                  { label: t('tenants.usageReportMonthly'), value: 'monthly' },
                ]}
              />
            </Field>
            <Field label={t('tenants.usageReportRecipients')}>
              <Input
                value={draftRecipients}
                onChange={(e) => setDraftRecipients(e.target.value)}
                placeholder={t('tenants.usageReportRecipientsPlaceholder')}
              />
            </Field>
            <Field label={t('tenants.usageReportEnabled')}>
              <Switch
                checked={draftEnabled}
                ariaLabel={t('tenants.usageReportEnabled')}
                onChange={setDraftEnabled}
              />
            </Field>
            <Button
              variant="primary"
              size="sm"
              loading={busy === 'save'}
              onClick={() => void saveReport()}
            >
              {t('tenants.usageReportAdd')}
            </Button>
          </div>
        </>
      ) : null}
    </div>
  );
}
