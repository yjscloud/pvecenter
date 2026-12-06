/* ==========================================================================
   pvecenter — SearchMultiSelect（可搜索的多选添加器）

   用于「节点对谁开放」这类要从长名单里挑多个对象的场景：输入即过滤，
   点条目或回车即加入，已选项以 chip 形式留在框里，点 × 移除。

   与 UserSelect / MultiSelect 同一套交互语言：菜单**内联展开**（Modal 的
   .modal-body 是 overflow-y:auto，浮层会被裁掉），展开时输入框保持高亮。

   为什么不用带勾选框的列表：账号一多就要在一屏几十个名字里找，勾选还得反复
   滚动；搜索框把「找」和「选」合并成一步，且已经选中的对象不占列表位置。
   ========================================================================== */

import { useEffect, useId, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { useT } from '../../i18n';

export interface SearchMultiOption {
  value: string;
  label: string;
  /** 次级说明（例如租户 id），跟在标签后淡显 */
  hint?: string;
}

export interface SearchMultiSelectProps {
  /** 已选中的值（受控） */
  values: string[];
  onChange: (values: string[]) => void;
  options: SearchMultiOption[];
  /** 输入框的可访问名称（也用作整组的名片） */
  ariaLabel: string;
  placeholder?: string;
  /** 候选清单为空时的说明；不给则用通用文案 */
  emptyText?: string;
  disabled?: boolean;
  id?: string;
}

export function SearchMultiSelect({
  values,
  onChange,
  options,
  ariaLabel,
  placeholder,
  emptyText,
  disabled = false,
  id,
}: SearchMultiSelectProps) {
  const t = useT();
  const autoId = useId();
  const inputId = id ?? autoId;
  const listId = `${inputId}-list`;
  const [keyword, setKeyword] = useState('');
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const selected = useMemo(() => new Set(values), [values]);
  const filtered = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    return options.filter((item) => {
      if (selected.has(item.value)) return false;
      if (!kw) return true;
      return `${item.label} ${item.value} ${item.hint ?? ''}`
        .toLowerCase()
        .includes(kw);
    });
  }, [options, selected, keyword]);

  const activeIndex = filtered.length
    ? Math.min(active, filtered.length - 1)
    : -1;

  const add = (value: string) => {
    if (!value || selected.has(value)) return;
    onChange([...values, value]);
    setKeyword('');
    setActive(0);
    setOpen(true);
    inputRef.current?.focus();
  };

  const remove = (value: string) => {
    onChange(values.filter((item) => item !== value));
    inputRef.current?.focus();
  };

  /* 回车时把逗号 / 空格分隔的一串名字一次加完：粘贴「alice, bob」是最自然的
     批量操作，逐个点选反而更慢。只认同名选项，拼写错误不会被悄悄加进去。 */
  const commitTyped = (raw: string) => {
    const tokens = raw
      .split(/[,，\s]+/)
      .map((item) => item.trim().toLowerCase())
      .filter(Boolean);
    const matched = tokens
      .map((token) =>
        options.find(
          (item) =>
            item.value.toLowerCase() === token ||
            item.label.toLowerCase() === token,
        ),
      )
      .filter((item): item is SearchMultiOption => Boolean(item));
    const next = [...values];
    for (const item of matched) {
      if (!next.includes(item.value)) next.push(item.value);
    }
    if (next.length === values.length) return false;
    onChange(next);
    setKeyword('');
    setActive(0);
    return true;
  };

  const close = () => {
    setOpen(false);
    setKeyword('');
  };

  /* 点到组件外面就收起；选中项与菜单都在组件内，不会误关 */
  useEffect(() => {
    if (!open) return;
    const handler = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) {
        setOpen(false);
        setKeyword('');
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  useEffect(() => {
    if (disabled) setOpen(false);
  }, [disabled]);

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (!open) {
        setOpen(true);
        return;
      }
      if (!filtered.length) return;
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      setActive((prev) => (prev + delta + filtered.length) % filtered.length);
      return;
    }
    if (event.key === 'Enter') {
      if (keyword.trim()) {
        event.preventDefault();
        if (commitTyped(keyword)) return;
        const item = filtered[activeIndex];
        if (item) add(item.value);
        return;
      }
      if (open && filtered[activeIndex]) {
        event.preventDefault();
        add(filtered[activeIndex].value);
      }
      return;
    }
    if (event.key === 'Backspace' && !keyword && values.length > 0) {
      event.preventDefault();
      remove(values[values.length - 1]);
      return;
    }
    if (event.key === 'Escape') {
      close();
      inputRef.current?.blur();
    }
  };

  return (
    <div
      ref={rootRef}
      className={`search-multi${open ? ' is-open' : ''}${
        disabled ? ' is-disabled' : ''
      }`}
    >
      <div className="search-multi-box">
        {values.map((value) => {
          const option = options.find((item) => item.value === value);
          const label = option?.label ?? value;
          return (
            <span key={value} className="search-multi-chip">
              <span className="search-multi-chip-label">
                {label}
                {option?.hint && option.hint !== label ? (
                  <em>{option.hint}</em>
                ) : null}
              </span>
              <button
                type="button"
                className="search-multi-remove"
                aria-label={t('searchMulti.remove', { name: label })}
                disabled={disabled}
                onClick={() => remove(value)}
              >
                <span aria-hidden="true">×</span>
              </button>
            </span>
          );
        })}
        <input
          ref={inputRef}
          id={inputId}
          className="search-multi-input"
          role="combobox"
          aria-label={ariaLabel}
          aria-expanded={open}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={
            open && activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined
          }
          autoComplete="off"
          disabled={disabled}
          value={keyword}
          placeholder={values.length === 0 ? placeholder : undefined}
          onFocus={() => setOpen(true)}
          /* 菜单关闭时焦点仍可能停在输入框上（Esc / 点过选项之后）：只靠
             focus 事件，再点一次就不会重新展开。click 显式补上这个入口。 */
          onClick={() => setOpen(true)}
          onChange={(event) => {
            setKeyword(event.target.value);
            setOpen(true);
            setActive(0);
          }}
          onKeyDown={onKeyDown}
        />
      </div>

      {open && !disabled ? (
        <div
          className="search-multi-menu"
          role="listbox"
          id={listId}
          aria-label={t('searchMulti.listAria')}
        >
          {filtered.length === 0 ? (
            <div className="search-multi-empty">
              {options.length === 0
                ? (emptyText ?? t('searchMulti.noOptions'))
                : t('searchMulti.noMatch')}
            </div>
          ) : (
            filtered.map((item, index) => (
              <div
                key={item.value}
                id={`${listId}-${index}`}
                role="option"
                aria-selected={false}
                className={`search-multi-option${
                  index === activeIndex ? ' is-active' : ''
                }`}
                /* mousedown 而不是 click：click 之前输入框会先失焦，
                   列表会闪一下，批量添加时体验很差 */
                onMouseDown={(event) => {
                  event.preventDefault();
                  add(item.value);
                }}
                onMouseEnter={() => setActive(index)}
              >
                <span className="search-multi-name">{item.label}</span>
                {item.hint ? (
                  <span className="search-multi-hint">{item.hint}</span>
                ) : null}
              </div>
            ))
          )}
        </div>
      ) : null}
    </div>
  );
}
