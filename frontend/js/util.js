// 通用工具：接口请求、时间（固定按北京时间显示）、数字格式
const TZ = 8 * 3600;
let token = sessionStorage.getItem('vtqs_token') || '';
let onUnauthorized = () => {};

export const auth = {
  get token() { return token; },
  set(t) { token = t || ''; t ? sessionStorage.setItem('vtqs_token', t) : sessionStorage.removeItem('vtqs_token'); },
  onExpire(fn) { onUnauthorized = fn; },
};

export async function api(path, { method = 'GET', query, body, form } = {}) {
  let url = '/api' + path;
  if (query) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) if (v !== null && v !== undefined && v !== '') q.set(k, v);
    const s = q.toString();
    if (s) url += '?' + s;
  }
  const headers = {};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch(url, { method, headers, body: form || (body ? JSON.stringify(body) : undefined) });
  } catch {
    throw new Error('无法连接服务，请确认后端已启动');
  }
  if (res.status === 401 && path !== '/auth/login') onUnauthorized();
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const d = data.detail;
    throw new Error(typeof d === 'string' ? d : Array.isArray(d) ? '参数有误：' + d.map(x => x.msg).join('；') : `请求失败（${res.status}）`);
  }
  return data;
}

const p2 = n => String(n).padStart(2, '0');
function parts(ts) {
  const d = new Date((ts + TZ) * 1000);
  return { Y: d.getUTCFullYear(), M: p2(d.getUTCMonth() + 1), D: p2(d.getUTCDate()), h: p2(d.getUTCHours()), m: p2(d.getUTCMinutes()), s: p2(d.getUTCSeconds()) };
}
export function fmt(ts, pattern = 'MM-DD HH:mm') {
  if (ts === null || ts === undefined) return '—';
  const p = parts(Number(ts));
  return pattern.replace('YYYY', p.Y).replace('MM', p.M).replace('DD', p.D).replace('HH', p.h).replace('mm', p.m).replace('ss', p.s);
}
export const toInput = ts => fmt(ts, 'YYYY-MM-DDTHH:mm');
export const fromInput = s => (s ? Math.floor(Date.parse(s + ':00+08:00') / 1000) : null);
export const dayStart = ts => Math.floor((ts + TZ) / 86400) * 86400 - TZ;

export function num(n, digits = 0) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  return Number(n).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
export function compact(n) {
  if (n === null || n === undefined) return '—';
  n = Number(n);
  if (n >= 1e8) return (n / 1e8).toFixed(2) + ' 亿';
  if (n >= 1e4) return (n / 1e4).toFixed(n >= 1e6 ? 0 : 1) + ' 万';
  return num(n);
}
export function duration(sec) {
  if (sec === null || sec === undefined) return '—';
  const h = sec / 3600;
  if (h < 1) return Math.round(sec / 60) + ' 分钟';
  if (h < 48) return h.toFixed(1) + ' 小时';
  return (h / 24).toFixed(1) + ' 天';
}
export function dms(v, isLat) {
  const a = Math.abs(v), d = Math.floor(a), m = (a - d) * 60;
  return `${d}°${m.toFixed(2).padStart(5, '0')}′${isLat ? (v >= 0 ? 'N' : 'S') : (v >= 0 ? 'E' : 'W')}`;
}
export const debounce = (fn, ms = 250) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
