// Application shell: theme, live status polling, keyboard shortcuts.
// Pages subscribe with onTick() and are refreshed on one shared cadence.

import { api, showFlashedToast } from './lib.js';
import { initComposer, openComposer } from './composer.js';

const FAST_MS = 2500; // something is queued or running
const SLOW_MS = 8000; // idle

const listeners = new Set();
let timer = null;
let inFlight = false;
let rerunRequested = false;
let lastSync = null;

const liveEl = document.getElementById('live');
const liveLabel = document.getElementById('live-label');

function setLive(state, detail) {
  liveEl.dataset.state = state;
  liveLabel.textContent = { ok: 'Live', syncing: 'Syncing', error: 'Reconnecting' }[state];
  liveEl.title = detail || (lastSync ? `Last synced ${lastSync.toLocaleTimeString()}` : 'Connecting…');
}

function renderStatus(status) {
  const counts = status.counts || {};
  const running = counts.running || 0;
  const queued = counts.pending || 0;

  const badge = document.getElementById('nav-active');
  badge.hidden = running + queued === 0;
  badge.textContent = String(running + queued);
  badge.title = `${running} running, ${queued} queued`;

  const worker = document.getElementById('worker');
  worker.dataset.state = status.worker_running ? 'online' : 'offline';
  document.getElementById('worker-title').textContent = status.worker_running ? 'Worker online' : 'Worker offline';
  let sub = 'Queued tasks will wait';
  if (status.worker_running) {
    sub = running ? `Running ${running} task${running === 1 ? '' : 's'}` : queued ? `${queued} queued` : 'Idle';
  }
  document.getElementById('worker-sub').textContent = sub;
}

async function tick() {
  if (inFlight) {
    rerunRequested = true; // data changed mid-poll: go again as soon as this one lands
    return;
  }
  inFlight = true;
  clearTimeout(timer);
  let delay = SLOW_MS;
  try {
    const status = await api('/api/status');
    renderStatus(status);
    const results = await Promise.allSettled([...listeners].map((fn) => fn(status)));
    const failed = results.find((r) => r.status === 'rejected');
    if (failed) throw failed.reason;
    lastSync = new Date();
    setLive('ok');
    if ((status.counts.running || 0) + (status.counts.pending || 0) > 0) delay = FAST_MS;
  } catch (error) {
    setLive('error', error.message);
  } finally {
    inFlight = false;
    if (rerunRequested) {
      rerunRequested = false;
      delay = 0;
    }
    if (!document.hidden) timer = setTimeout(tick, delay);
  }
}

/** Subscribe a page loader. It receives the latest /api/status payload. */
export function onTick(fn) {
  listeners.add(fn);
}

/** Refetch everything now — call after any action that changes data. */
export function refresh() {
  return tick();
}

function initTheme() {
  const toggle = () => {
    const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem('orch-theme', next);
    } catch {
      /* private mode: theme just won't persist */
    }
  };
  document.querySelectorAll('#theme-toggle, [data-theme-toggle]').forEach((btn) => btn.addEventListener('click', toggle));
}

function initShortcuts() {
  document.addEventListener('keydown', (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const target = event.target;
    const typing = target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));
    if (typing || document.querySelector('dialog[open]')) return;
    if (event.key === 'c') {
      event.preventDefault();
      openComposer();
    } else if (event.key === '/') {
      const search = document.querySelector('[data-search]');
      if (search) {
        event.preventDefault();
        search.focus();
      }
    }
  });
}

function init() {
  initTheme();
  initShortcuts();
  showFlashedToast();
  initComposer({ onQueued: refresh });
  document.querySelectorAll('[data-new-task]').forEach((btn) =>
    btn.addEventListener('click', () => openComposer()));
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) tick();
  });

  // Deep link: /?new=1&agent=claude&session=foo opens the composer prefilled.
  const params = new URLSearchParams(location.search);
  if (params.has('new')) {
    openComposer({ agent: params.get('agent'), session_id: params.get('session'), working_dir: params.get('dir'), command: params.get('command') });
  }
  // Start after the page module has registered its onTick listener.
  setTimeout(tick, 0);
}

init();
