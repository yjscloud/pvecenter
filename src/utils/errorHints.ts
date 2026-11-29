/* ==========================================================================
   pvecenter — 错误 → 下一步动作

   为什么单独一层：`errorMessage()` 负责「发生了什么」，页面上的红条还需要回答
   「我现在能做什么」。把所有状态码的处置建议写在一处，页面只负责渲染，避免
   每个页面各写一份（最后必然出现 403 提示「联系管理员」、404 却提示「重试」）。

   返回的是词条键而不是字符串：文案要跟着语言走，调用方再 `t()` 一次。
   ========================================================================== */

import { ApiError } from '../api/client';
import type { MessageKey } from '../i18n';

export function errorHintKey(err: unknown): MessageKey | null {
  if (!(err instanceof ApiError)) return null;

  // 熔断是面板自己产生的状态：错误正文已经说了「稍后自动重试」，
  // 这里再补一句大概多久，避免用户反复点刷新。
  if (err.code === 'pve_breaker_open') return 'errorHint.breaker';

  if (err.status === 401) return 'errorHint.session';
  if (err.status === 403) return 'errorHint.forbidden';
  if (err.status === 404) return 'errorHint.notFound';
  if (err.status === 409) return 'errorHint.conflict';
  if (err.status === 413) return 'errorHint.tooLarge';
  if (err.status === 428) return 'errorHint.notConfigured';
  if (err.status === 429) return 'errorHint.rateLimited';
  if (err.status === 408 || err.status === 504) return 'errorHint.timeout';
  if (err.status >= 502) return 'errorHint.upstream';
  if (err.status >= 500) return 'errorHint.server';
  return null;
}
