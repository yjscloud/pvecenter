/* ==========================================================================
   pvecenter — 批量选择账号（用户组加人 / 租户迁入共用）
   --------------------------------------------------------------------------
   两个入口原来都是一次只加一个人，账号一多就得反复点开、翻下拉。
   这里统一成一个可搜索、可多选的列表：搜索框过滤当前候选，
   顶部全选只作用于「当前搜索结果」，底部按钮带上已选人数。
   ========================================================================== */

import { useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import type { UserOut } from '../../api/types';
import { useT } from '../../i18n';
import { Button } from '../../components/ui/Button';
import { Checkbox, Input } from '../../components/ui/Input';
import { Modal } from '../../components/ui/Modal';
import { EmptyState, Notice } from '../../components/ui/EmptyState';
import { IconSearch, IconUsers } from '../../components/Icons';

export interface UserPickerDialogProps {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  description?: ReactNode;
  /** 已经过滤好的候选账号（不含已在组 / 已在租户内的人） */
  users: UserOut[];
  loading?: boolean;
  busy?: boolean;
  warning?: ReactNode;
  emptyText: string;
  noMatchText: string;
  searchPlaceholder: string;
  selectAllLabel: string;
  submitText: (count: number) => string;
  /** 每行用户名下方的附加信息，例如邮箱 / 当前租户 */
  meta?: (user: UserOut) => ReactNode;
  onSubmit: (usernames: string[]) => void;
}

export function UserPickerDialog({
  open,
  onClose,
  title,
  description,
  users,
  loading = false,
  busy = false,
  warning,
  emptyText,
  noMatchText,
  searchPlaceholder,
  selectAllLabel,
  submitText,
  meta,
  onSubmit,
}: UserPickerDialogProps) {
  const t = useT();
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (!open) return;
    setQuery('');
    setSelected(new Set());
  }, [open]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return users;
    return users.filter((item) => {
      return (
        item.username.toLowerCase().includes(q) ||
        (item.email ?? '').toLowerCase().includes(q) ||
        (item.tenant_id ?? '').toLowerCase().includes(q)
      );
    });
  }, [users, query]);

  const allSelected =
    filtered.length > 0 && filtered.every((item) => selected.has(item.username));
  const someSelected = filtered.some((item) => selected.has(item.username));

  const toggle = (username: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(username)) next.delete(username);
      else next.add(username);
      return next;
    });
  };

  const toggleAll = () => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (allSelected) {
        filtered.forEach((item) => next.delete(item.username));
      } else {
        filtered.forEach((item) => next.add(item.username));
      }
      return next;
    });
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={title}
      description={description}
      size="lg"
      footer={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button
            variant="primary"
            onClick={() => onSubmit([...selected])}
            disabled={selected.size === 0 || busy}
            loading={busy}
          >
            {submitText(selected.size)}
          </Button>
        </>
      }
    >
      <div className="user-picker">
        {warning ? <Notice tone="warning">{warning}</Notice> : null}

        <Input
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={searchPlaceholder}
          prefix={<IconSearch size={15} />}
          aria-label={searchPlaceholder}
          autoFocus
        />

        <div className="user-picker-toolbar">
          <Checkbox
            checked={allSelected}
            indeterminate={someSelected && !allSelected}
            onChange={toggleAll}
            disabled={filtered.length === 0}
            label={selectAllLabel}
          />
          <span className="fs-xs text-muted">
            {t('userPicker.selected', { n: selected.size })}
          </span>
        </div>

        {loading ? (
          <div className="user-picker-list" role="status" aria-label={t('common.loading')}>
            {[0, 1, 2, 3].map((i) => (
              <div key={i} className="user-picker-skeleton">
                <div className="skeleton skeleton-text" style={{ width: '36%' }} />
              </div>
            ))}
          </div>
        ) : filtered.length === 0 ? (
          <EmptyState
            compact
            icon={<IconUsers size={24} />}
            title={users.length === 0 ? emptyText : noMatchText}
          />
        ) : (
          <div className="user-picker-list" role="group" aria-label={t('userPicker.listAria')}>
            {filtered.map((item) => (
              <Checkbox
                key={item.username}
                className="user-picker-row"
                checked={selected.has(item.username)}
                onChange={() => toggle(item.username)}
                label={
                  <span className="user-picker-main">
                    <span className="user-avatar user-picker-avatar" aria-hidden="true">
                      {item.username.slice(0, 1).toUpperCase()}
                    </span>
                    <span className="user-picker-text">
                      <span className="user-picker-name">{item.username}</span>
                      {meta ? (
                        <span className="user-picker-meta">{meta(item)}</span>
                      ) : item.email ? (
                        <span className="user-picker-meta">{item.email}</span>
                      ) : null}
                    </span>
                  </span>
                }
              />
            ))}
          </div>
        )}
      </div>
    </Modal>
  );
}
