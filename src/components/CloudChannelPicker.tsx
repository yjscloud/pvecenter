/* ==========================================================================
   pvecenter — 镜像行内下载通道选择器

   原来行内通道切换直接用原生 <select>：宽度被 min-width 撑到 104px，短标签
   （清华镜像 / 官方源）右边空出一大截；展开的系统菜单还是默认的蓝底白字，
   跟设计系统不一致。这里改成自绘的紧凑「徽标触发器 + 浮层菜单」：
   · 触发器贴合文字宽度，与单通道「国内 / 官方」徽标同高同配色；
   · 菜单按最长选项自适应宽度（max-content），不再拉齐整个触发器宽度；
   · 浮层挂到 body 并 fixed 定位，不被弹窗的滚动容器裁掉，下方放不下时翻到上方；
   · 键盘 ↑↓ / Home / End / Enter / Esc 与点击外部关闭；Esc 在 window 捕获阶段
     拦下，避免连带关闭外层弹窗。
   ========================================================================== */

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { IconCheck, IconChevronDown } from './Icons';
import { useT } from '../i18n';
import type { CloudImageEntry, CloudImageSource } from '../utils/cloudImages';

export interface CloudChannelPickerProps {
  entry: CloudImageEntry;
  /** 当前生效的下载源（决定触发器文案、配色与菜单选中项） */
  source: CloudImageSource;
  /** 用户选中了某个来源标签 */
  onPick: (label: string) => void;
}

interface MenuBox {
  left: number;
  top?: number;
  bottom?: number;
  minWidth: number;
}

/** 菜单与触发器的间距 / 菜单与视口边缘的最小留白 */
const MENU_GAP = 4;
const VIEW_EDGE = 8;

export function CloudChannelPicker({
  entry,
  source,
  onPick,
}: CloudChannelPickerProps) {
  const t = useT();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const listId = useId();

  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [box, setBox] = useState<MenuBox | null>(null);

  const selectedIndex = Math.max(
    0,
    entry.sources.findIndex((s) => s.label === source.label),
  );
  const isOfficial = source.channel === 'official';

  const close = useCallback((restoreFocus = false) => {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  const openMenu = () => {
    setActive(selectedIndex);
    setOpen(true);
  };

  /* 菜单 fixed 定位：贴着触发器下方，底下空间不够且上方更宽裕时翻到上方；
     水平方向夹回视口内。菜单挂 body，不会被 .cg-content 的滚动区裁掉。
     返回 false 表示触发器已滚出可视距离，调用方据此收起菜单。 */
  const place = useCallback(() => {
    const trigger = triggerRef.current;
    const menu = menuRef.current;
    if (!trigger || !menu) return true;
    const rect = trigger.getBoundingClientRect();
    if (rect.bottom <= 0 || rect.top >= window.innerHeight) return false;
    const menuW = menu.offsetWidth;
    const menuH = menu.offsetHeight;
    const below = window.innerHeight - rect.bottom;
    const above = rect.top;
    const up = below < menuH + MENU_GAP && above > below;
    const left = Math.min(
      Math.max(VIEW_EDGE, rect.left),
      Math.max(VIEW_EDGE, window.innerWidth - menuW - VIEW_EDGE),
    );
    setBox(
      up
        ? {
            left,
            bottom: window.innerHeight - rect.top + MENU_GAP,
            minWidth: rect.width,
          }
        : { left, top: rect.bottom + MENU_GAP, minWidth: rect.width },
    );
    return true;
  }, []);

  /* layout 阶段量好位置再画，避免菜单先在屏幕左上角闪一帧 */
  useLayoutEffect(() => {
    if (!open) {
      setBox(null);
      return;
    }
    place();
  }, [open, place]);

  /* 点外部关闭；列表滚动时跟随触发器重算位置（点击浏览器有时会顺手滚一下，
     一滚就关会表现为「点了没反应」），触发器滚出视口才收起 */
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (triggerRef.current?.contains(target)) return;
      if (menuRef.current?.contains(target)) return;
      close();
    };
    const onScroll = () => {
      if (!place()) close();
    };
    const onResize = () => {
      if (!place()) close();
    };
    document.addEventListener('mousedown', onPointerDown);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', onResize);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', onResize);
    };
  }, [open, close, place]);

  /* Esc 在 window 捕获阶段拦下：Modal 在 document 捕获阶段就会按 Esc 关闭整个
     弹窗，先拦下来才能做到「第一下 Esc 只收菜单，第二下才关弹窗」 */
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      close(true);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [open, close]);

  const choose = (label: string) => {
    setOpen(false);
    triggerRef.current?.focus();
    if (label !== source.label) onPick(label);
  };

  const onTriggerKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    const count = entry.sources.length;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!open) {
        openMenu();
        return;
      }
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      setActive((prev) => (prev + delta + count) % count);
      return;
    }
    if (event.key === 'Home' || event.key === 'End') {
      if (!open) return;
      event.preventDefault();
      setActive(event.key === 'Home' ? 0 : count - 1);
      return;
    }
    if (event.key === 'Enter' || event.key === ' ') {
      /* 关闭态交给按钮默认的 click 打开；展开态在这里确认选中项 */
      if (!open) return;
      event.preventDefault();
      const picked = entry.sources[active];
      if (picked) choose(picked.label);
      return;
    }
    if (event.key === 'Tab') {
      if (open) close();
    }
  };

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`ci-src-trigger is-${isOfficial ? 'official' : 'cn'}${
          open ? ' is-open' : ''
        }`}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-label={t('templates.ciPickSource')}
        title={`${t('templates.ciSwitchSource')} · ${source.label}`}
        onClick={() => (open ? close() : openMenu())}
        onKeyDown={onTriggerKeyDown}
      >
        <span className="ci-src-trigger-label">{source.label}</span>
        <IconChevronDown
          size={11}
          className="ci-src-trigger-caret"
          aria-hidden="true"
        />
      </button>

      {open
        ? createPortal(
            <div
              ref={menuRef}
              id={listId}
              className="ci-src-menu"
              role="listbox"
              aria-label={t('templates.ciPickSource')}
              style={{
                left: box?.left ?? 0,
                top: box?.top,
                bottom: box?.bottom,
                minWidth: box?.minWidth,
                visibility: box ? 'visible' : 'hidden',
              }}
            >
              {entry.sources.map((item, index) => {
                const selected = item.label === source.label;
                return (
                  <div
                    key={item.label}
                    role="option"
                    aria-selected={selected}
                    className={`ci-src-option${
                      index === active ? ' is-active' : ''
                    }${selected ? ' is-selected' : ''}`}
                    /* 按下不移走焦点：方向键 / Enter 仍作用在触发按钮上 */
                    onMouseDown={(event) => event.preventDefault()}
                    onMouseEnter={() => setActive(index)}
                    onClick={() => choose(item.label)}
                  >
                    <span className="ci-src-option-label">{item.label}</span>
                    {selected ? (
                      <IconCheck size={12} className="ci-src-option-check" />
                    ) : null}
                  </div>
                );
              })}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}
