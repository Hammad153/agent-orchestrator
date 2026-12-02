// Small dependency-free helpers shared by every page.

const SVG_NS = 'http://www.w3.org/2000/svg';

export const boot = JSON.parse(document.getElementById('boot').textContent);

/** Create an element. Children are appended as nodes or text — never as HTML. */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key === 'dataset') Object.assign(el.dataset, value);
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, value);
  }
  el.append(...children.flat(Infinity).filter((c) => c != null && c !== false));
  return el;
}

export function icon(name, cls = '') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', `icon ${cls}`.trim());
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.append(use);
  return svg;
}

// ------------------------------------------------------------------ api

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/** `body` is sent as JSON; `form` (a FormData) is sent as a file upload instead. */
export async function api(path, { method = 'GET', body, form } = {}) {
  let res;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  try {
    res = await fetch(path, form
      ? { method, headers: { 'X-Requested-With': 'orchestrator', ...(csrf ? { 'X-CSRF-Token': csrf } : {}) }, body: form }
      : {
        method,
        headers: { ...(body ? { 'Content-Type': 'application/json' } : {}), ...(csrf ? { 'X-CSRF-Token': csrf } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      });
  } catch {
    throw new ApiError('Can’t reach the orchestrator. Check that the dashboard is still running.', 0);
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* non-JSON body (e.g. a 401 page) */
  }
  if (!res.ok || (data && data.ok === false)) {
    if (res.status === 401 && location.pathname !== '/login') {
      location.assign(`/login?next=${encodeURIComponent(location.pathname + location.search)}`);
    }
    // A bare "not found" from an /api/ path means the route itself is missing:
    // the page's scripts are newer than the server process still running.
    if (res.status === 404 && data && data.error === 'not found') {
      throw new ApiError('The dashboard server is running older code than this page. Restart the dashboard, then try again.', 404);
    }
    const fallback = res.status === 401 ? 'Your session expired. Reload to sign in again.' : `Request failed (${res.status}).`;
    throw new ApiError((data && data.error) || fallback, res.status);
  }
  return data;
}

// ----------------------------------------------------------------- time

/** SQLite CURRENT_TIMESTAMP is UTC, formatted "YYYY-MM-DD HH:MM:SS". */
export function parseTs(value) {
  if (!value) return null;
  const date = new Date(`${String(value).replace(' ', 'T')}Z`);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatDuration(ms) {
  const total = Math.max(0, Math.round(ms / 1000));
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m ${String(total % 60).padStart(2, '0')}s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${String(minutes % 60).padStart(2, '0')}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

const sameDay = (a, b) => a.toDateString() === b.toDateString();

export function relativeTime(date, now = new Date()) {
  if (!date) return '—';
  const seconds = Math.round((now - date) / 1000);
  if (seconds < 10) return 'just now';
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  if (seconds < 86400 * 7) return `${Math.floor(seconds / 86400)}d ago`;
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

export function formatClock(date) {
  if (!date) return '—';
  return date.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function dayLabel(date, now = new Date()) {
  if (!date) return 'Unknown date';
  if (sameDay(date, now)) return 'Today';
  if (sameDay(date, new Date(now.getTime() - 86400000))) return 'Yesterday';
  return date.toLocaleDateString(undefined, { weekday: 'long', month: 'short', day: 'numeric' });
}

/** Keep every [data-since] / [data-rel] element ticking without re-rendering. */
function tickClocks() {
  const now = new Date();
  for (const el of document.querySelectorAll('[data-since]')) {
    el.textContent = formatDuration(now - new Date(Number(el.dataset.since)));
  }
  for (const el of document.querySelectorAll('[data-rel]')) {
    el.textContent = relativeTime(new Date(Number(el.dataset.rel)), now);
  }
}
setInterval(tickClocks, 1000);

/** <time> that shows relative time and the exact local time on hover. */
export function timeAgo(date) {
  if (!date) return h('span', {}, '—');
  return h('time', { datetime: date.toISOString(), title: date.toLocaleString(), dataset: { rel: date.getTime() } }, relativeTime(date));
}

// ---------------------------------------------------------- task model

export const STATES = {
  running: 'Running',
  pending: 'Queued',
  completed: 'Completed',
  failed: 'Failed',
  cancelled: 'Cancelled',
  registered: 'Registered',
};

/** The API stores a cancel as failed + error "cancelled"; show it as its own state. */
export function taskState(task) {
  if (task.status === 'failed' && task.error === 'cancelled') return 'cancelled';
  return task.status in STATES ? task.status : 'unknown';
}

export const stateLabel = (state) => STATES[state] || state;
export const isActive = (task) => task.status === 'pending' || task.status === 'running';

/** Commands are often long markdown prompts — the first real line is the title. */
export function taskTitle(task) {
  const line = String(task.command || '').split('\n').find((l) => l.trim()) || '(empty command)';
  return line.replace(/^#+\s*/, '').trim();
}

export function taskResult(task) {
  return task.response || task.output || '';
}

export function shortPath(path, max = 34) {
  if (!path || path.length <= max) return path || '';
  const parts = path.split('/').filter(Boolean);
  return `…/${parts.slice(-2).join('/')}`;
}

/** Run time: start → finish. Older tasks have no start time, so they count from queueing. */
export function elapsed(task) {
  const start = parseTs(task.started_at) || parseTs(task.created_at);
  const end = parseTs(task.completed_at);
  return start && end ? end - start : null;
}

export const taskUrl = (id) => `/task/${id}`;
export const attachmentUrl = (id) => `/api/attachments/${encodeURIComponent(id)}`;

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
export const sessionUrl = (id) => `/sessions/${encodeURIComponent(id)}`;

// ------------------------------------------------------------ feedback

export function toast(message, { tone = 'ok', action } = {}) {
  const el = h('div', { class: 'toast', dataset: { tone } },
    h('span', { class: 'signal' }),
    h('span', {}, message),
    action && h('a', { href: action.href }, action.label));
  document.getElementById('toasts').append(el);
  setTimeout(() => {
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 220);
  }, action ? 6000 : 3200);
}

const FLASH_KEY = 'orch-flash';

/** Show a toast on the next page — for actions that end in a navigation. */
export function flashToast(message) {
  try {
    sessionStorage.setItem(FLASH_KEY, message);
  } catch {
    /* storage unavailable: the navigation itself is the feedback */
  }
}

export function showFlashedToast() {
  try {
    const message = sessionStorage.getItem(FLASH_KEY);
    if (!message) return;
    sessionStorage.removeItem(FLASH_KEY);
    toast(message);
  } catch {
    /* storage unavailable */
  }
}

export function confirmDialog({ title, body, confirmLabel = 'Confirm', cancelLabel = 'Never mind', tone = 'default' }) {
  const dialog = document.getElementById('confirm');
  dialog.dataset.tone = tone;
  dialog.querySelector('#confirm-title').textContent = title;
  dialog.querySelector('#confirm-body').textContent = body;
  dialog.querySelector('#confirm-ok').textContent = confirmLabel;
  dialog.querySelector('#confirm-cancel').textContent = cancelLabel;
  dialog.returnValue = 'cancel';
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'ok'), { once: true });
  });
}

export async function copyText(text, label = 'Copied') {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      // Plain-HTTP origins (LAN / Tailscale IP) have no async clipboard API.
      const area = h('textarea', { style: 'position:fixed;opacity:0' });
      area.value = text;
      document.body.append(area);
      area.select();
      const ok = document.execCommand('copy');
      area.remove();
      if (!ok) throw new Error('copy rejected');
    }
    toast(label);
  } catch {
    toast('Couldn’t copy — select the text and copy it manually.', { tone: 'error' });
  }
}

/** Run `render` only when `data` actually changed, so polling never flickers. */
export function createRenderer(render) {
  let last = null;
  return (data, force = false) => {
    const signature = JSON.stringify(data);
    if (!force && signature === last) return;
    last = signature;
    render(data);
  };
}
