/* ==========================================================================
   pvecenter — Cloud-Init 模板最佳实践弹窗

   从「系统模板」页抽出的独立弹窗，聚焦「清晰、可扫读、好操作」：
   · 顶部页签条：两个主入口（最佳实践 / 官方镜像地址）始终显眼、不随正文滚动；
   · 左栏：当前页的快捷定位（分面跳转）+ 提示；
   · 右栏：独立滚动，最佳实践按 3 个阶段分组，官方镜像按系统家族分组；
   · 页脚：内容概览 + 关闭 / 前往镜像地址，固定在底部；
   · 窄屏：左栏折叠为顶部横向快捷条，页脚按钮易点，正文整段滚动。
   · 打开 / 关闭沿用 Modal 的渐入 / 渐出；权限判断与「填入下载 → 创建模板向导」回调不变。
   ========================================================================== */

import { useEffect, useRef, useState } from 'react';
import { Modal } from './ui/Modal';
import { Button } from './ui/Button';
import { CloudImageLinks } from './CloudImageLinks';
import {
  IconCloud,
  IconInfo as InfoIcon,
  IconShieldCheck,
  IconSparkle,
} from './Icons';
import { useT, type MessageKey } from '../i18n';
import {
  CLOUD_IMAGES,
  type CloudImageEntry,
  type CloudImageSource,
} from '../utils/cloudImages';

export type CloudGuideTab = 'practice' | 'images';

/** 分组元数据：图标 + 文案键，渲染时按当前语言取文案 */
interface CloudGuideGroupMeta {
  key: string;
  icon: typeof IconShieldCheck;
  title: MessageKey;
  desc: MessageKey;
  items: Array<{ title: MessageKey; body: MessageKey }>;
}

/** 最佳实践要点：按「镜像与硬件 / Cloud-Init 与登录 / 资源、清理与标识」三组按顺序呈现 */
const CLOUD_GUIDE_GROUPS: CloudGuideGroupMeta[] = [
  {
    key: 'image',
    icon: IconShieldCheck,
    title: 'templates.guideGroupImage',
    desc: 'templates.guideGroupImageDesc',
    items: [
      { title: 'templates.bpImage', body: 'templates.bpImageBody' },
      { title: 'templates.bpBus', body: 'templates.bpBusBody' },
      { title: 'templates.bpFirmware', body: 'templates.bpFirmwareBody' },
    ],
  },
  {
    key: 'ci',
    icon: IconSparkle,
    title: 'templates.guideGroupCi',
    desc: 'templates.guideGroupCiDesc',
    items: [
      { title: 'templates.bpCiDriver', body: 'templates.bpCiDriverBody' },
      { title: 'templates.bpDefaultUser', body: 'templates.bpDefaultUserBody' },
      { title: 'templates.bpNetwork', body: 'templates.bpNetworkBody' },
    ],
  },
  {
    key: 'finish',
    icon: IconCloud,
    title: 'templates.guideGroupFinish',
    desc: 'templates.guideGroupFinishDesc',
    items: [
      { title: 'templates.bpMemory', body: 'templates.bpMemoryBody' },
      { title: 'templates.bpCleanup', body: 'templates.bpCleanupBody' },
      { title: 'templates.bpTags', body: 'templates.bpTagsBody' },
    ],
  },
];

const CLOUD_GUIDE_TIP_COUNT = CLOUD_GUIDE_GROUPS.reduce(
  (sum, group) => sum + group.items.length,
  0,
);

export interface CloudGuideModalProps {
  open: boolean;
  onClose: () => void;
  /** 能否从镜像列表「填入下载」（需要 template.manage + storage.manage） */
  canUseDownload: boolean;
  onUseDownload: (entry: CloudImageEntry, source: CloudImageSource) => void;
}

export function CloudGuideModal({
  open,
  onClose,
  canUseDownload,
  onUseDownload,
}: CloudGuideModalProps) {
  const t = useT();
  const [tab, setTab] = useState<CloudGuideTab>('practice');
  const [activeGroup, setActiveGroup] = useState(CLOUD_GUIDE_GROUPS[0].key);
  const contentRef = useRef<HTMLElement>(null);
  const groupRefs = useRef<Record<string, HTMLDivElement | null>>({});

  /* 每次重新打开都回到「最佳实践」首页，避免上次停在镜像页或滚动中途的状态干扰 */
  useEffect(() => {
    if (!open) return;
    setTab('practice');
    setActiveGroup(CLOUD_GUIDE_GROUPS[0].key);
    if (contentRef.current) contentRef.current.scrollTop = 0;
  }, [open]);

  /* 切换页签回到内容顶部：两个页签滚动高度不同，保留旧位置会看到半截内容 */
  const switchTab = (next: CloudGuideTab) => {
    setTab(next);
    if (contentRef.current) contentRef.current.scrollTop = 0;
  };

  /* 分组相对内容区顶部的偏移：offsetTop 依赖定位祖先，这里用 rect 差值算，滚动容器怎么套都正确 */
  const groupTop = (root: HTMLElement, node: HTMLElement) =>
    node.getBoundingClientRect().top - root.getBoundingClientRect().top + root.scrollTop;

  /* 点击分组快捷项：切到最佳实践，并把对应分组滚到内容区顶部 */
  const jumpToGroup = (key: string) => {
    if (tab !== 'practice') switchTab('practice');
    const root = contentRef.current;
    const target = groupRefs.current[key];
    if (!root || !target) return;
    setActiveGroup(key);
    const first = key === CLOUD_GUIDE_GROUPS[0].key;
    const top = first ? 0 : groupTop(root, target) - 8;
    root.scrollTo({ top: Math.max(top, 0), behavior: 'smooth' });
  };

  /* 正文滚动时更新当前分组高亮：左侧快捷定位能始终反映「读到哪里」。
     滚到底时强制高亮最后一组：末组可能顶不到容器上方，否则点了最后一项却
     显示上一项高亮，看起来像没生效。 */
  const syncActiveGroup = () => {
    const root = contentRef.current;
    if (!root || tab !== 'practice') return;
    const groups = CLOUD_GUIDE_GROUPS;
    const atBottom =
      root.scrollTop + root.clientHeight >= root.scrollHeight - 4;
    let current: string;
    if (atBottom) {
      current = groups[groups.length - 1].key;
    } else {
      current = groups[0].key;
      for (const group of groups) {
        const node = groupRefs.current[group.key];
        if (node && groupTop(root, node) - root.scrollTop <= 24) current = group.key;
      }
    }
    setActiveGroup((prev) => (prev === current ? prev : current));
  };

  const backToTop = () => {
    contentRef.current?.scrollTo({ top: 0, behavior: 'smooth' });
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={
        <span className="cg-title">
          <span className="cg-title-mark" aria-hidden="true">
            <IconSparkle size={17} />
          </span>
          {t('templates.bestPractice')}
        </span>
      }
      description={t('templates.guideDesc')}
      size="xl"
      className="cg-modal"
      footer={
        <div className="cg-foot">
          <span className="cg-foot-summary">
            <InfoIcon size={13} aria-hidden="true" />
            {t('templates.guideFootSummary', {
              tips: CLOUD_GUIDE_TIP_COUNT,
              images: CLOUD_IMAGES.length,
            })}
          </span>
          <div className="cg-foot-actions">
            <Button variant="secondary" onClick={onClose}>
              {t('common.close')}
            </Button>
            {tab === 'practice' ? (
              <Button
                variant="primary"
                icon={<IconCloud size={14} />}
                onClick={() => switchTab('images')}
              >
                {t('templates.guideGoImages')}
              </Button>
            ) : null}
          </div>
        </div>
      }
    >
      <div className="cg-layout">
        {/* 顶部页签条：两个主入口始终显眼，不随正文滚动；支持 ←/→ 与 Home/End 切换 */}
        <div
          className="cg-tabs"
          role="tablist"
          aria-label={t('templates.guideTabsAria')}
          onKeyDown={(e) => {
            if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
              e.preventDefault();
              const next: CloudGuideTab = tab === 'practice' ? 'images' : 'practice';
              switchTab(next);
              document.getElementById(`cg-tab-${next}`)?.focus();
            } else if (e.key === 'Home' || e.key === 'End') {
              e.preventDefault();
              const next: CloudGuideTab = e.key === 'Home' ? 'practice' : 'images';
              switchTab(next);
              document.getElementById(`cg-tab-${next}`)?.focus();
            }
          }}
        >
          <button
            type="button"
            role="tab"
            id="cg-tab-practice"
            aria-selected={tab === 'practice'}
            aria-controls="cg-panel-practice"
            tabIndex={tab === 'practice' ? 0 : -1}
            className={`cg-tab${tab === 'practice' ? ' is-active' : ''}`}
            onClick={() => switchTab('practice')}
          >
            <span className="cg-tab-icon" aria-hidden="true">
              <IconShieldCheck size={16} />
            </span>
            <span className="cg-tab-text">
              <span className="cg-tab-title">{t('templates.guideTabPractice')}</span>
              <span className="cg-tab-desc">
                {t('templates.guideTabPracticeDesc', { count: CLOUD_GUIDE_TIP_COUNT })}
              </span>
            </span>
          </button>
          <button
            type="button"
            role="tab"
            id="cg-tab-images"
            aria-selected={tab === 'images'}
            aria-controls="cg-panel-images"
            tabIndex={tab === 'images' ? 0 : -1}
            className={`cg-tab${tab === 'images' ? ' is-active' : ''}`}
            onClick={() => switchTab('images')}
          >
            <span className="cg-tab-icon" aria-hidden="true">
              <IconCloud size={16} />
            </span>
            <span className="cg-tab-text">
              <span className="cg-tab-title">{t('templates.guideTabImages')}</span>
              <span className="cg-tab-desc">
                {t('templates.guideTabImagesDesc', { count: CLOUD_IMAGES.length })}
              </span>
            </span>
          </button>
        </div>

        <div className={`cg-body${tab === 'images' ? ' is-solo' : ''}`}>
          {/* 左栏：当前页的分组快捷定位 + 提示。镜像页不需要，内容占满整行；窄屏折叠为横向快捷条 */}
          {tab === 'practice' ? (
            <nav className="cg-nav" aria-label={t('templates.guideNavAria')}>
              <div className="cg-nav-groups">
                <div className="cg-nav-section-label">{t('templates.guideNavJump')}</div>
                <ul className="cg-nav-group-list">
                  {CLOUD_GUIDE_GROUPS.map((group, index) => {
                    const GroupIcon = group.icon;
                    return (
                      <li key={group.key}>
                        <button
                          type="button"
                          className={`cg-nav-group${
                            activeGroup === group.key ? ' is-active' : ''
                          }`}
                          aria-current={activeGroup === group.key ? 'true' : undefined}
                          onClick={() => jumpToGroup(group.key)}
                        >
                          <span className="cg-nav-group-index" aria-hidden="true">
                            {String(index + 1).padStart(2, '0')}
                          </span>
                          <span className="cg-nav-group-icon" aria-hidden="true">
                            <GroupIcon size={14} />
                          </span>
                          <span className="cg-nav-group-label">{t(group.title)}</span>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              </div>

              <p className="cg-nav-hint">
                <InfoIcon size={13} aria-hidden="true" />
                <span>{t('templates.guideNavHint')}</span>
              </p>
            </nav>
          ) : null}

          {/* 右栏：独立滚动 */}
          <section
            className="cg-content"
            ref={contentRef}
            onScroll={syncActiveGroup}
          >
            {tab === 'practice' ? (
              <div
                className="cg-practice"
                role="tabpanel"
                id="cg-panel-practice"
                aria-labelledby="cg-tab-practice"
              >
                <div className="cg-practice-head">
                  <h3 className="cg-practice-title">{t('templates.guideTipsTitle')}</h3>
                  <p className="cg-practice-lead">{t('templates.guidePracticeLead')}</p>
                </div>
                {CLOUD_GUIDE_GROUPS.map((group, index) => {
                  const GroupIcon = group.icon;
                  return (
                    <div
                      key={group.key}
                      className="cg-group"
                      ref={(node) => {
                        groupRefs.current[group.key] = node;
                      }}
                    >
                      <div className="cg-group-head">
                        <span className="cg-group-badge" aria-hidden="true">
                          {String(index + 1).padStart(2, '0')}
                        </span>
                        <div className="cg-group-text">
                          <h4 className="cg-group-title">
                            <GroupIcon size={15} aria-hidden="true" />
                            {t(group.title)}
                          </h4>
                          <p className="cg-group-desc">{t(group.desc)}</p>
                        </div>
                        <span className="cg-group-count">
                          {t('templates.guideTipsUnit', { count: group.items.length })}
                        </span>
                      </div>
                      <ul className="cg-cards">
                        {group.items.map((item) => (
                          <li key={item.title} className="cg-card">
                            <span className="cg-card-title">{t(item.title)}</span>
                            <p className="cg-card-text">{t(item.body)}</p>
                          </li>
                        ))}
                      </ul>
                    </div>
                  );
                })}
                <div className="cg-practice-foot">
                  <Button variant="ghost" size="sm" onClick={backToTop}>
                    {t('templates.guideBackTop')}
                  </Button>
                </div>
              </div>
            ) : (
              <div
                className="cg-images"
                role="tabpanel"
                id="cg-panel-images"
                aria-labelledby="cg-tab-images"
              >
                <CloudImageLinks
                  canUseDownload={canUseDownload}
                  onUseDownload={onUseDownload}
                />
              </div>
            )}
          </section>
        </div>
      </div>
    </Modal>
  );
}
