/* ==========================================================================
   pvecenter — 虚拟机 / 容器名称（主机名）校验

   PVE 把虚拟机的 `name` 与容器的 `hostname` 都按 DNS 名称校验。前端先按
   同一套规则挡住，并把非法输入收拾成一个能直接用的示例（`codebuddy cli`
   → `codebuddy-cli`），避免用户只看到后端回传的技术性报错。

   规则与后端 app/guestname.py 保持一致：
   · 只允许字母、数字、连字符（-）与点号（.）；
   · 每一段以字母或数字开头结尾，不能以连字符开头 / 结尾；
   · 总长不超过 63 个字符。
   ========================================================================== */

const MAX_LENGTH = 63;

/** 单段（点号分隔）的合法形态：字母数字开头结尾，中间可带连字符。 */
const LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/;

export function isValidGuestName(value: string): boolean {
  const text = (value ?? '').trim();
  if (!text || text.length > MAX_LENGTH) return false;
  if (text.startsWith('.') || text.endsWith('.') || text.includes('..')) return false;
  return text.split('.').every((label) => LABEL_RE.test(label));
}

/**
 * 把输入尽量收拾成合法的 DNS 名称，供提示里举例或直接回填。
 * 全部字符都非法时回落到 `fallback`（通常是 `vm-<vmid>` / `ct-<vmid>`）。
 */
export function suggestGuestName(value: string, fallback = 'vm-100'): string {
  let text = (value ?? '').trim();
  text = text.replace(/[^A-Za-z0-9.-]+/g, '-');
  text = text.replace(/-{2,}/g, '-');
  text = text.replace(/-*\.-*/g, '.');
  text = text.replace(/\.{2,}/g, '.');
  text = text.slice(0, MAX_LENGTH);

  const labels = text
    .split('.')
    .map((label) => label.replace(/^-+|-+$/g, ''))
    .filter(Boolean);
  text = labels.join('.').replace(/^[-.]+|[-.]+$/g, '').slice(0, MAX_LENGTH);

  return text || fallback;
}
