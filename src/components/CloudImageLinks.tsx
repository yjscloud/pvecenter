/* ==========================================================================
   pvecenter — 官方 Cloud Images 下载列表

   模板页「最佳实践」弹窗里的参考表：按操作系统家族分组，每行给出直链、
   官方目录页，以及「复制地址 / 填入下载」两个动作。

   数据唯一来源是 src/utils/cloudImages.ts；这里不写任何 URL。每条镜像可能
   有多条下载通道（国内镜像 / 官方源），顶部可选全局偏好（自动 / 国内 / 官方），
   每一行也可单独切换；地址、复制与「填入下载」都用当前生效通道。
   只有持 template.manage + storage.manage 的账号才看得到「填入下载」——
   它会跳到创建模板向导，而下载动作需要 storage.manage（见后端
   /storages/download-url）。
   ========================================================================== */

import { useMemo, useState } from 'react';
import { Button } from './ui/Button';
import { Input, Select } from './ui/Input';
import { CloudChannelPicker } from './CloudChannelPicker';
import {
  IconCheck,
  IconClose,
  IconCopy,
  IconDownload,
  IconLink,
  IconSearch,
} from './Icons';
import { OsLogo } from './OsLogo';
import { useT } from '../i18n';
import { useToast } from '../hooks/useToast';
import { copyText } from '../utils/clipboard';
import {
  groupCloudImages,
  hasCnSource,
  pickSource,
  readChannelPref,
  writeChannelPref,
  type CloudChannelPref,
  type CloudImageEntry,
  type CloudImageSource,
} from '../utils/cloudImages';
import { familyByKey, osFamilyLabel } from '../utils/osFamily';

export interface CloudImageLinksProps {
  /** 能否把地址带进创建模板向导（需要 template.manage + storage.manage） */
  canUseDownload: boolean;
  /** 传入选中的镜像与生效通道（向导据此填 url / 标记来源） */
  onUseDownload: (entry: CloudImageEntry, source: CloudImageSource) => void;
}

export function CloudImageLinks({
  canUseDownload,
  onUseDownload,
}: CloudImageLinksProps) {
  const t = useT();
  const toast = useToast();
  const [copiedId, setCopiedId] = useState<string>('');
  const [pref, setPref] = useState<CloudChannelPref>(() => readChannelPref());
  /* 单条覆盖：entry.id -> source.label；换全局偏好时保留（用户显式选过的单条仍优先） */
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [search, setSearch] = useState('');
  const groups = useMemo(() => groupCloudImages(), []);

  const changePref = (next: CloudChannelPref) => {
    setPref(next);
    writeChannelPref(next);
  };

  const sourceFor = (entry: CloudImageEntry): CloudImageSource =>
    pickSource(entry, pref, overrides[entry.id]);

  const copyUrl = async (entry: CloudImageEntry) => {
    const source = sourceFor(entry);
    /* 走 copyText：http 内网部署下 navigator.clipboard 不存在 */
    if (await copyText(source.url)) {
      setCopiedId(entry.id);
      toast.success(t('templates.ciCopied'), source.url);
      window.setTimeout(() => {
        setCopiedId((current) => (current === entry.id ? '' : current));
      }, 2_000);
    } else {
      toast.error(t('templates.ciCopyFailed'));
    }
  };

  const query = search.trim().toLowerCase();
  const filteredGroups = useMemo(() => {
    if (!query) return groups;
    return groups
      .map((group) => ({
        ...group,
        entries: group.entries.filter(
          (entry) =>
            entry.distro.toLowerCase().includes(query) ||
            entry.release.toLowerCase().includes(query) ||
            entry.arch.toLowerCase().includes(query) ||
            entry.sources.some(
              (s) =>
                s.label.toLowerCase().includes(query) ||
                s.url.toLowerCase().includes(query),
            ),
        ),
      }))
      .filter((group) => group.entries.length > 0);
  }, [groups, query]);

  const matchedCount = useMemo(
    () => filteredGroups.reduce((sum, group) => sum + group.entries.length, 0),
    [filteredGroups],
  );

  const clearSearch = () => setSearch('');

  return (
    <div className="ci-links">
      {/* 吸顶工具条：标题、搜索、通道。列表滚动时仍能随时筛选与切换通道 */}
      <div className="ci-toolbar">
        <div className="ci-links-head">
          <div className="ci-links-title-row">
            <div className="ci-links-heading">
              <h3 className="ci-links-title">{t('templates.ciTitle')}</h3>
              <div className="ci-links-hint">{t('templates.ciHint')}</div>
            </div>
            <div className="ci-search">
              <Input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t('templates.ciSearchPlaceholder')}
                aria-label={t('templates.ciSearchAria')}
                prefix={<IconSearch size={13} />}
                suffix={
                  search ? (
                    <button
                      type="button"
                      className="ci-search-clear"
                      aria-label={t('templates.ciSearchClear')}
                      title={t('templates.ciSearchClear')}
                      onClick={clearSearch}
                    >
                      <IconClose size={12} />
                    </button>
                  ) : undefined
                }
                block={false}
              />
              {query ? (
                <span className="ci-search-count" role="status">
                  {t('templates.ciResultCount', { count: matchedCount })}
                </span>
              ) : null}
            </div>
          </div>
        </div>

        {/* 全局下载通道：一次切换，所有有国内源的镜像都跟着变 */}
        <div className="ci-channel-bar">
          <span className="ci-channel-label">{t('templates.ciChannel')}</span>
          <Select
            value={pref}
            onChange={(e) => changePref(e.target.value as CloudChannelPref)}
            aria-label={t('templates.ciChannelAria')}
            options={[
              { label: t('templates.ciChannelAuto'), value: 'auto' },
              { label: t('templates.ciChannelCn'), value: 'cn' },
              { label: t('templates.ciChannelOfficial'), value: 'official' },
            ]}
          />
          <span className="ci-channel-note">{t('templates.ciChannelHint')}</span>
        </div>
      </div>

      <div className="ci-body">
        {filteredGroups.length === 0 ? (
          <div className="ci-empty">
            <span className="ci-empty-icon" aria-hidden="true">
              <IconSearch size={22} />
            </span>
            <div className="ci-empty-title">{t('templates.ciSearchEmpty')}</div>
            <div className="ci-empty-hint">{t('templates.ciSearchEmptyHint')}</div>
            {search ? (
              <Button size="sm" variant="secondary" onClick={clearSearch}>
                {t('templates.ciSearchClear')}
              </Button>
            ) : null}
          </div>
        ) : null}

        {filteredGroups.map((group) => {
          const family = familyByKey(group.family);
          return (
            <div key={group.family} className="ci-group">
              <div className="ci-group-head">
                {family ? <OsLogo family={family} size="group" /> : null}
                <span className="ci-group-name">
                  {family ? osFamilyLabel(family, t) : group.family}
                </span>
                <span className="ci-group-count">{group.entries.length}</span>
              </div>
              <div className="ci-list">
                {group.entries.map((entry) => {
                  const source = sourceFor(entry);
                  const multi = entry.sources.length > 1;
                  const cnAvailable = hasCnSource(entry);
                  const isOfficial = source.channel === 'official';
                  const copied = copiedId === entry.id;
                  return (
                    <div
                      key={entry.id}
                      className={`ci-row${copied ? ' is-copied' : ''}`}
                    >
                      <div className="ci-row-main">
                        <div className="ci-row-title">
                          <span className="ci-name">
                            {entry.distro} {entry.release}
                          </span>
                          {entry.rolling ? (
                            <span
                              className="ci-rolling"
                              title={t('templates.ciRolling')}
                            >
                              {t('templates.ciRolling')}
                            </span>
                          ) : null}
                          {multi ? (
                            /* 多通道：紧凑徽标按钮展开自绘菜单，不再用拉长的原生 select */
                            <CloudChannelPicker
                              entry={entry}
                              source={source}
                              onPick={(label) => {
                                setOverrides((prev) => ({ ...prev, [entry.id]: label }));
                                const picked = entry.sources.find((s) => s.label === label);
                                if (picked) {
                                  toast.success(
                                    t('templates.ciSourceUpdated'),
                                    t('templates.ciSourceUpdatedDesc', {
                                      name: `${entry.distro} ${entry.release}`,
                                      label: picked.label,
                                    }),
                                  );
                                }
                              }}
                            />
                          ) : (
                            <span
                              className={`ci-src-badge is-${isOfficial ? 'official' : 'cn'}`}
                              title={source.label}
                            >
                              {isOfficial
                                ? t('templates.ciChannelOfficialBadge')
                                : t('templates.ciChannelCnBadge')}
                              <span className="ci-src-badge-label">{source.label}</span>
                            </span>
                          )}
                          {!cnAvailable && pref !== 'official' ? (
                            <span
                              className="ci-src-nocn"
                              title={t('templates.ciChannelEmptyCn')}
                            >
                              {t('templates.ciNoCn')}
                            </span>
                          ) : null}
                        </div>
                        <div className="ci-row-meta">
                          <span className="ci-meta mono">
                            {entry.arch} · .{entry.format}
                          </span>
                          <span className="ci-url mono" title={source.url}>
                            {source.url}
                          </span>
                        </div>
                      </div>
                      <div className="ci-actions">
                        <Button
                          size="xs"
                          variant="secondary"
                          className={copied ? 'is-copied' : undefined}
                          icon={copied ? <IconCheck size={12} /> : <IconCopy size={12} />}
                          onClick={() => void copyUrl(entry)}
                        >
                          {copied
                            ? t('templates.ciCopied')
                            : t('templates.ciCopy')}
                        </Button>
                        <a
                          className="btn btn-ghost btn-xs"
                          href={source.indexUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          <span className="btn-icon">
                            <IconLink size={12} />
                          </span>
                          <span className="btn-label">{t('templates.ciOpenIndex')}</span>
                        </a>
                        {canUseDownload ? (
                          <Button
                            size="xs"
                            variant="secondary"
                            className="ci-use-btn"
                            icon={<IconDownload size={12} />}
                            title={t('templates.ciUseDownloadHint')}
                            onClick={() => onUseDownload(entry, source)}
                          >
                            {t('templates.ciUseDownload')}
                          </Button>
                        ) : null}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
