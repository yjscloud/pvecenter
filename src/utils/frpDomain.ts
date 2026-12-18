/* frp HTTP / HTTPS 域名相关的前端校验与规整（与后端 frpguard 同口径）。
   仅做形状判断：域名权限（普通用户只能用子域名）与唯一性由后端最终判定。 */

const LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const DOMAIN_BAD_RE = /[\s/:*?[\]@\\]/;
const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/;

export function isValidSubdomain(value: string): boolean {
  const text = (value || '').trim().toLowerCase();
  return Boolean(text) && LABEL_RE.test(text);
}

export function normaliseSubdomain(value: string): string {
  const text = (value || '').trim().toLowerCase().replace(/^\.+|\.+$/g, '');
  return text && LABEL_RE.test(text) ? text : '';
}

export function isValidDomain(value: string): boolean {
  let text = (value || '').trim().toLowerCase();
  if (!text) return false;
  text = text.replace(/^\.+|\.+$/g, '');
  if (!text || text.length > 253) return false;
  if (DOMAIN_BAD_RE.test(text)) return false;
  if (IPV4_RE.test(text)) return false;
  return text.split('.').every((label) => LABEL_RE.test(label));
}

export function normaliseDomain(value: string): string {
  const text = (value || '').trim().toLowerCase().replace(/^\.+|\.+$/g, '');
  return isValidDomain(text) ? text : '';
}

/** 把逗号 / 空白分隔的多个自定义域名拆成数组（去重、保留顺序；非法项原样保留供校验报错）。 */
export function parseDomainList(value: string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const token of (value || '').split(/[\s,，;；]+/)) {
    const text = token.trim();
    if (!text) continue;
    const key = text.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(text);
  }
  return out;
}

/** 域名在 `subdomain_host` 下且前缀是单个标签时返回该前缀，否则 null。 */
export function splitSubdomain(domain: string, host: string): string | null {
  const d = normaliseDomain(domain);
  const h = normaliseDomain(host);
  if (!d || !h || !d.endsWith(`.${h}`)) return null;
  const prefix = d.slice(0, d.length - h.length - 1);
  return prefix && !prefix.includes('.') && LABEL_RE.test(prefix) ? prefix : null;
}

export const DOMAIN_TAKEOVER_TYPES = ['tcp', 'http', 'https'];
