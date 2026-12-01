// Task detail: what was asked, what happened, and where it sits in a chain.

import {
  api, attachmentUrl, boot, copyText, createRenderer, elapsed, flashToast, formatBytes, formatClock, formatDuration, h, icon, isActive, parseTs,
  sessionUrl, stateLabel, taskResult, taskState, taskTitle, taskUrl,
} from '../lib.js';
import { onTick } from '../shell.js';
import { setDefaultPreset } from '../composer.js';
import { agentChip, badge, cancelTask, deleteTask, followUp, markDone, mountView, runAgain, sessionChip, signal, skeletonList } from '../components.js';

const MAX_ANCESTORS = 8;
const COLLAPSE_LINES = 14;
const COLLAPSE_CHARS = 1400;

const view = document.getElementById('view');
const ancestorCache = new Map();
const ui = { promptOpen: false, wrap: true };
let latest = null;

function parseEnv(task) {
  if (!task.env_vars) return {};
  try {
    const env = JSON.parse(task.env_vars);
    return env && typeof env === 'object' ? env : {};
  } catch {
    return {};
  }
}

async function loadAncestors(task) {
  const chain = [];
  let parentId = task.parent_task_id;
  while (parentId != null && chain.length < MAX_ANCESTORS) {
    let parent = ancestorCache.get(parentId);
    if (!parent) {
      try {
        parent = (await api(`/api/task/${parentId}`)).task;
      } catch {
        break; // parent was deleted — show the chain we have
      }
      // Finished tasks can't change; active ones are refetched each tick.
      if (!isActive(parent)) ancestorCache.set(parentId, parent);
    }
    chain.unshift(parent);
    parentId = parent.parent_task_id;
  }
  return chain;
}

const lineCount = (text) => text.split('\n').length;

/** A titled block of machine text. Toggles mutate in place to keep focus and scroll. */
function codeBlock({ label, text, tone, collapsible = false }) {
  const long = collapsible && (lineCount(text) > COLLAPSE_LINES || text.length > COLLAPSE_CHARS);
  const pre = h('pre', { class: 'code', tabindex: '0' }, text);
  pre.classList.toggle('collapsed', long && !ui.promptOpen);
  pre.classList.toggle('nowrap', !collapsible && !ui.wrap);

  const wrapButton = !collapsible && h('button', {
    class: 'btn btn-ghost btn-sm', type: 'button', 'aria-pressed': String(ui.wrap),
    onclick: () => {
      ui.wrap = !ui.wrap;
      pre.classList.toggle('nowrap', !ui.wrap);
      wrapButton.setAttribute('aria-pressed', String(ui.wrap));
      wrapButton.textContent = ui.wrap ? 'Wrap on' : 'Wrap off';
    },
  }, ui.wrap ? 'Wrap on' : 'Wrap off');

  const moreLabel = () => (ui.promptOpen ? 'Collapse' : `Show all ${lineCount(text)} lines`);
  const moreButton = long && h('button', {
    class: 'btn btn-ghost btn-sm block-more', type: 'button', 'aria-expanded': String(ui.promptOpen),
    onclick: () => {
      ui.promptOpen = !ui.promptOpen;
      pre.classList.toggle('collapsed', !ui.promptOpen);
      moreButton.setAttribute('aria-expanded', String(ui.promptOpen));
      moreButton.textContent = moreLabel();
    },
  }, moreLabel());

  return h('section', { class: 'block', dataset: tone ? { tone } : {} },
    h('div', { class: 'block-head' },
      h('h2', { class: 'section-title' }, label),
      h('span', { class: 'section-count' }, `${text.length.toLocaleString()} chars`),
      h('div', { class: 'block-tools' },
        wrapButton,
        h('button', { class: 'btn btn-ghost btn-sm', type: 'button', onclick: () => copyText(text, `${label} copied`) }, icon('copy'), 'Copy'))),
    pre,
    moreButton);
}

/** The images that went to the agent with the prompt. Each opens full size. */
function imagesBlock(attachments) {
  return h('section', { class: 'block' },
    h('div', { class: 'block-head' },
      h('h2', { class: 'section-title' }, 'Images'),
      h('span', { class: 'section-count' }, `${attachments.length} attached`)),
    h('ul', { class: 'thumbs' }, attachments.map((a) =>
      h('li', {},
        h('a', { class: 'thumb', href: attachmentUrl(a.id), target: '_blank', rel: 'noopener', title: `${a.name} · ${formatBytes(a.size)}` },
          h('img', { src: attachmentUrl(a.id), alt: a.name, loading: 'lazy', decoding: 'async' }),
          h('span', { class: 'thumb-name' }, a.name))))));
}

function stateBanner(task, state, workerRunning) {
  if (state === 'running') {
    return h('div', { class: 'progress-banner', dataset: { state } },
      h('div', { class: 'progress-line', 'aria-hidden': 'true' }),
      h('p', {}, h('strong', {}, `${task.agent} is working on this. `),
        'Output isn’t streamed — the full result appears here when the agent finishes. This page updates on its own.'));
  }
  if (state === 'pending') {
    return workerRunning
      ? h('div', { class: 'notice', dataset: { state } }, signal(state), h('p', {}, 'Queued. The worker runs one task at a time and will pick this up next in line.'))
      : h('div', { class: 'notice', dataset: { tone: 'danger' } }, icon('alert'), h('p', {}, 'Queued, but the worker is offline — this won’t start until the worker is running again.'));
  }
  return null;
}

function details(task) {
  const created = parseTs(task.created_at);
  const done = parseTs(task.completed_at);
  const took = elapsed(task);
  const env = Object.keys(parseEnv(task));
  const item = (label, value, title) => value != null && value !== false
    && h('div', { class: 'kv' }, h('dt', {}, label), h('dd', title ? { title } : {}, value));
  return h('dl', { class: 'kvs' },
    item('Agent', agentChip(task.agent)),
    item('Session', task.session_id ? sessionChip(task.session_id) : h('span', { class: 'faint' }, 'None')),
    item('Directory', task.working_dir
      ? h('button', { class: 'path', type: 'button', title: 'Copy path', onclick: () => copyText(task.working_dir, 'Path copied') }, task.working_dir)
      : h('span', { class: 'faint' }, 'Orchestrator default')),
    item('Queued', formatClock(created), created && created.toLocaleString()),
    done && item('Finished', formatClock(done), done.toLocaleString()),
    took != null && item('Ran for', formatDuration(took), task.started_at ? 'From start to finish' : 'From queued to finished (no start time was recorded for this task)'),
    isActive(task) && created && item('Waiting', h('span', { dataset: { since: created.getTime() } }, formatDuration(Date.now() - created)), 'Time since this task was queued'),
    task.continuation === 'native' && item('Continued', 'Resumed the agent’s own conversation', 'The agent picked up its earlier session, with its full memory of it'),
    task.continuation === 'context' && item('Continued', 'Fresh run with context', 'A new agent session; the previous task’s request and the end of its output were attached to the prompt'),
    env.length > 0 && item('Environment', h('span', { class: 'env-keys' }, env.map((key) => h('span', { class: 'chip' }, h('span', {}, key)))), 'Values are hidden'));
}

function railItem(task, { current = false, child = false } = {}) {
  const state = taskState(task);
  const body = [
    h('span', { class: 'rail-id mono' }, `#${task.id}`),
    h('span', { class: 'rail-title' }, taskTitle(task)),
  ];
  return h('li', { class: `rail-item${current ? ' current' : ''}${child ? ' child' : ''}`, dataset: { state } },
    signal(state),
    current
      ? h('span', { class: 'rail-link', 'aria-current': 'true' }, body)
      : h('a', { class: 'rail-link', href: taskUrl(task.id), title: `${stateLabel(state)} · ${task.agent}` }, body));
}

function lineage(task, ancestors, children) {
  const ordered = [...children].reverse(); // API returns newest first
  return h('section', { class: 'section' },
    h('div', { class: 'section-head' },
      h('h2', { class: 'section-title' }, 'Chain'),
      ordered.length > 0 && h('span', { class: 'section-count' }, `${ordered.length} follow-up${ordered.length === 1 ? '' : 's'}`)),
    h('ol', { class: 'rail' },
      ancestors.map((a) => railItem(a)),
      railItem(task, { current: true }),
      ordered.map((c) => railItem(c, { child: true }))),
    ancestors.length + ordered.length === 0
      && h('p', { class: 'aside-note' }, 'No follow-ups yet. Follow up to continue this work with the same session and directory.'));
}

async function removeTask(task, followUps) {
  let remaining = 0;
  if (task.session_id) {
    try {
      const { tasks } = await api(`/api/tasks?limit=2&compact=1&session=${encodeURIComponent(task.session_id)}`);
      remaining = tasks.filter((t) => t.id !== task.id).length;
    } catch {
      remaining = 1; // can't tell: don't claim the session will disappear
    }
  }
  const lastInSession = Boolean(task.session_id) && remaining === 0;
  if (!(await deleteTask(task, { followUps, lastInSession }))) return;
  flashToast(`Task #${task.id} deleted`);
  location.assign(task.session_id && !lastInSession ? sessionUrl(task.session_id) : '/tasks');
}

const render = createRenderer(({ task, children, ancestors, attachments, workerRunning }) => {
  const state = taskState(task);
  const result = taskResult(task);
  const showError = task.error && state !== 'cancelled';
  const finishedEmpty = !isActive(task) && !result && !showError && state !== 'registered';

  const head = h('header', { class: 'task-head' },
    h('div', { class: 'task-head-meta' },
      badge(state),
      task.parent_task_id != null && h('a', { class: 'chip chip-link', href: taskUrl(task.parent_task_id) }, icon('follow'), h('span', {}, `follows #${task.parent_task_id}`))),
    h('h2', { class: 'task-title' }, taskTitle(task)),
    h('div', { class: 'task-actions' },
      h('button', { class: 'btn btn-primary', type: 'button', onclick: () => followUp(task) }, icon('follow'), 'Follow up'),
      h('button', { class: 'btn', type: 'button', onclick: () => runAgain(task, parseEnv(task), attachments) }, icon('rerun'), 'Run again'),
      state !== 'completed' && h('button', { class: 'btn', type: 'button', onclick: () => markDone(task) }, icon('check'), 'Mark done'),
      isActive(task) && h('button', { class: 'btn btn-danger', type: 'button', onclick: () => cancelTask(task) }, icon('stop'), 'Cancel'),
      state !== 'running' && h('button', { class: 'btn btn-danger task-delete', type: 'button', onclick: () => removeTask(task, children.length) }, icon('trash'), 'Delete')));

  const main = h('div', { class: 'task-main' },
    stateBanner(task, state, workerRunning),
    showError && codeBlock({ label: 'Error', text: task.error, tone: 'danger' }),
    result && state !== 'registered' && codeBlock({ label: 'Result', text: result }),
    finishedEmpty && h('div', { class: 'notice' }, icon('inbox'),
      h('p', {}, state === 'cancelled' ? 'Cancelled before a result was recorded.' : 'The agent finished without producing any output.')),
    state === 'registered' && h('div', { class: 'notice' }, icon('sessions'),
      h('p', {}, 'This is a placeholder created by /register in Telegram so an existing session can be tracked. It has no result of its own.')),
    codeBlock({ label: task.agent === 'shell' ? 'Command' : 'Prompt', text: task.command, collapsible: true }),
    attachments.length > 0 && imagesBlock(attachments));

  view.replaceChildren(head, h('div', { class: 'task-grid' },
    main,
    h('aside', { class: 'task-side' },
      h('section', { class: 'section' }, h('div', { class: 'section-head' }, h('h2', { class: 'section-title' }, 'Details')), details(task)),
      lineage(task, ancestors, children))));
});

// "New task" on this page continues in the same session and directory.
setDefaultPreset(() => (latest ? { session_id: latest.task.session_id, working_dir: latest.task.working_dir, agent: latest.task.agent } : {}));

onTick(mountView({
  view,
  what: `task #${boot.task_id}`,
  skeleton: h('div', { class: 'section' }, skeletonList(4)),
  load: async (status) => {
    const { task, children, attachments = [] } = await api(`/api/task/${boot.task_id}`);
    const ancestors = await loadAncestors(task);
    latest = { task, children, ancestors, attachments, workerRunning: status.worker_running };
    return latest;
  },
  render,
}));
