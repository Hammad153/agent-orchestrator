// Shared presentational pieces and the task actions they trigger.

import {
  api, confirmDialog, elapsed, formatDuration, h, icon, isActive, parseTs, sessionUrl,
  stateLabel, taskResult, taskState, taskTitle, taskUrl, timeAgo, toast,
} from './lib.js';
import { openComposer } from './composer.js';
import { refresh } from './shell.js';

export const signal = (state) => h('span', { class: 'signal', dataset: { state }, 'aria-hidden': 'true' });

export const badge = (state) =>
  h('span', { class: 'badge', dataset: { state } }, h('span', { class: 'signal', 'aria-hidden': 'true' }), stateLabel(state));

export const agentChip = (agent) => h('span', { class: 'chip chip-agent' }, h('span', {}, agent));

export const sessionChip = (sessionId) =>
  h('a', { class: 'chip chip-link', href: sessionUrl(sessionId), title: `Session ${sessionId}` },
    icon('sessions'), h('span', {}, sessionId));

const PRIORITY_LABEL = { high: 'High', normal: 'Normal', low: 'Low' };
const PRIORITY_ICON = { high: 'i-flame', normal: 'i-dot', low: 'i-slow' };

export const priorityLabel = (task) => PRIORITY_LABEL[task.priority] || 'Normal';

export const priorityIcon = (task) => PRIORITY_ICON[task.priority] || PRIORITY_ICON.normal;

export const priorityChip = (task) => {
  const p = task.priority || 'normal';
  if (p === 'normal') return null; // the default: no extra visual noise
  return h('span', { class: `chip chip-priority chip-priority-${p}`, title: `Priority: ${PRIORITY_LABEL[p]}` },
    icon(PRIORITY_ICON[p]), h('span', {}, PRIORITY_LABEL[p]));
};

// -------------------------------------------------------------- actions

export function followUp(task) {
  openComposer({
    parent_task_id: task.id,
    agent: task.agent,
    session_id: task.session_id,
    working_dir: task.working_dir,
    priority: task.priority,
  });
}

export function runAgain(task, env, attachments = []) {
  openComposer({
    title: `Run #${task.id} again`,
    command: task.command,
    agent: task.agent,
    session_id: task.session_id,
    working_dir: task.working_dir,
    env,
    attachments,
    priority: task.priority,
  });
}

async function act(path, successMessage) {
  try {
    await api(path, { method: 'POST' });
    toast(successMessage);
    refresh();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

export async function cancelTask(task) {
  const running = task.status === 'running';
  const ok = await confirmDialog({
    title: `Cancel task #${task.id}?`,
    body: running
      ? 'This stops the agent process and marks the task cancelled. Changes it already made on disk stay as they are.'
      : 'It will be removed from the queue and never run.',
    confirmLabel: 'Cancel task',
    cancelLabel: 'Keep it',
    tone: 'danger',
  });
  if (ok) await act(`/api/task/${task.id}/cancel`, `Task #${task.id} cancelled`);
}

export async function markDone(task) {
  const state = taskState(task);
  const replaces = state === 'failed' || state === 'cancelled';
  const ok = await confirmDialog({
    title: `Mark task #${task.id} as done?`,
    body: replaces
      ? 'The task will show as completed and its recorded error is replaced with “Marked done via dashboard”.'
      : isActive(task)
        ? 'The task will show as completed without waiting for the agent. Any result it produces afterwards replaces this.'
        : 'The task will show as completed.',
    confirmLabel: 'Mark done',
  });
  if (ok) await act(`/api/task/${task.id}/done`, `Task #${task.id} marked done`);
}

/**
 * Delete one task after confirmation. Its session and other tasks are kept.
 * @param {{id: number, status: string, session_id?: string}} task
 * @param {{followUps?: number, lastInSession?: boolean}} [context]
 * @returns {Promise<boolean>} true when the task was deleted
 */
export async function deleteTask(task, { followUps = 0, lastInSession = false } = {}) {
  if (task.status === 'running') {
    toast('This task is still running. Wait for it to finish, or cancel it, then delete.', { tone: 'error' });
    return false;
  }
  const notes = ['Its prompt and result are permanently removed.'];
  if (task.status === 'pending') notes.push('It is still queued, so it will never run.');
  if (followUps > 0) notes.push(`Its ${followUps} follow-up${followUps === 1 ? ' is' : 's are'} kept.`);
  if (lastInSession) notes.push(`It is the only task in session “${task.session_id}”, so that session will disappear with it.`);
  else if (task.session_id) notes.push(`Session “${task.session_id}” and its other tasks are kept.`);
  const ok = await confirmDialog({
    title: `Delete task #${task.id}?`,
    body: `${notes.join(' ')} This can’t be undone.`,
    confirmLabel: 'Delete task',
    cancelLabel: 'Keep it',
    tone: 'danger',
  });
  if (!ok) return false;
  try {
    await api(`/api/task/${task.id}`, { method: 'DELETE' });
    return true;
  } catch (error) {
    toast(error.message, { tone: 'error' });
    return false;
  }
}

/**
 * Delete a session and all of its tasks, after confirmation.
 * @param {{session_id: string, task_count: number, running: number, pending: number}} session
 * @returns {Promise<boolean>} true when the session was deleted
 */
export async function deleteSession(session) {
  if (session.running > 0) {
    toast('A task in this session is still running. Wait for it to finish, or cancel it, then delete.', { tone: 'error' });
    return false;
  }
  const tasks = `${session.task_count} task${session.task_count === 1 ? '' : 's'}`;
  const queued = session.pending > 0 ? ` ${session.pending} queued task${session.pending === 1 ? '' : 's'} will never run.` : '';
  const ok = await confirmDialog({
    title: `Delete session “${session.session_id}”?`,
    body: `This permanently deletes its ${tasks}, including their prompts and results.${queued} Files the agents changed on disk are not touched. This can’t be undone.`,
    confirmLabel: 'Delete session',
    cancelLabel: 'Keep it',
    tone: 'danger',
  });
  if (!ok) return false;
  try {
    await api(`/api/sessions/${encodeURIComponent(session.session_id)}`, { method: 'DELETE' });
    return true;
  } catch (error) {
    toast(error.message, { tone: 'error' });
    return false;
  }
}

// ----------------------------------------------------------------- rows

function rowTime(task, state) {
  const created = parseTs(task.created_at);
  if (state === 'running' && created) {
    return h('span', { class: 'row-time', title: 'Time since this task was queued' },
      h('span', { dataset: { since: created.getTime() } }, formatDuration(Date.now() - created)));
  }
  return h('span', { class: 'row-time' }, timeAgo(parseTs(task.completed_at) || created));
}

function rowSub(task, state) {
  if (state === 'running') return 'Agent is working — the result appears when it finishes';
  if (state === 'pending') return 'Waiting for the worker';
  if (state === 'cancelled') return 'Cancelled before a result was recorded';
  if (state === 'failed') return task.error || 'Failed';
  if (state === 'registered') return 'Session registered from Telegram';
  const result = taskResult(task).trim().split('\n').find((l) => l.trim());
  const took = elapsed(task);
  const duration = took != null ? `${formatDuration(took)} · ` : '';
  return `${duration}${result || 'No output'}`;
}

/** One task as a scannable row. `hide` drops chips the page already implies. */
export function taskRow(task, { hide = [], lastInSession = false, selectable = false,
                                selected = new Set(), onToggle } = {}) {
  const state = taskState(task);
  const actions = [
    h('button', { class: 'icon-btn', type: 'button', title: 'Follow up', 'aria-label': `Follow up on task ${task.id}`, onclick: () => followUp(task) }, icon('follow')),
    isActive(task) && h('button', { class: 'icon-btn', type: 'button', title: 'Cancel', 'aria-label': `Cancel task ${task.id}`, onclick: () => cancelTask(task) }, icon('stop')),
    task.status !== 'running' && h('button', {
      class: 'icon-btn icon-btn-danger', type: 'button', title: 'Delete task', 'aria-label': `Delete task ${task.id}`,
      onclick: async () => {
        if (await deleteTask(task, { lastInSession })) {
          toast(`Task #${task.id} deleted`);
          refresh();
        }
      },
    }, icon('trash')),
  ];
  return h('div', { class: `row${selected.has(task.id) ? ' bulk-selected' : ''}`, dataset: { state } },
    selectable && h('input', { type: 'checkbox', class: 'bulk-select', value: String(task.id),
      checked: selected.has(task.id), 'aria-label': `Select task #${task.id}`,
      onchange: () => onToggle && onToggle(task.id) }),
    signal(state),
    h('span', { class: 'row-id' }, `#${task.id}`),
    h('div', { class: 'row-main' },
      h('a', { class: 'row-title row-link', href: taskUrl(task.id) },
        h('span', { class: 'sr-only' }, `${stateLabel(state)}: `), taskTitle(task)),
      h('span', { class: 'row-sub' }, rowSub(task, state))),
    h('div', { class: 'row-meta' },
      task.parent_task_id != null && h('span', { class: 'chip', title: `Follow-up to #${task.parent_task_id}` }, icon('follow'), h('span', {}, `#${task.parent_task_id}`)),
      !hide.includes('agent') && agentChip(task.agent),
      priorityChip(task),
      !hide.includes('session') && task.session_id && sessionChip(task.session_id)),
    rowTime(task, state),
    h('div', { class: 'row-actions' }, actions));
}

export const taskList = (tasks, options) => h('div', { class: 'list' }, tasks.map((t) => taskRow(t, options)));

// --------------------------------------------------------------- states

export function emptyState({ iconName = 'inbox', title, body, actions = [], tone, compact = false }) {
  return h('div', { class: `empty${compact ? ' compact' : ''}`, dataset: tone ? { tone } : {} },
    icon(iconName, 'empty-icon'),
    h('h2', {}, title),
    body && h('p', {}, body),
    actions.length > 0 && h('div', { class: 'empty-actions' }, actions));
}

export function errorState(error, what = 'this page') {
  return emptyState({
    iconName: 'alert',
    tone: 'error',
    title: `Couldn’t load ${what}`,
    body: `${error.message} Retrying automatically.`,
    actions: [h('button', { class: 'btn', type: 'button', onclick: refresh }, icon('rerun'), 'Retry now')],
  });
}

export function skeletonList(rows = 5) {
  const widths = ['46%', '62%', '38%', '55%', '70%', '42%'];
  return h('div', { class: 'list skeleton', 'aria-hidden': 'true' },
    Array.from({ length: rows }, (_, i) =>
      h('div', { class: 'skeleton-row' },
        h('span', { class: 'bone', style: 'width:8px;height:8px;border-radius:50%' }),
        h('span', { class: 'bone', style: `width:${widths[i % widths.length]}` }),
        h('span', { class: 'bone', style: 'width:48px;margin-left:auto' }))));
}

export function section(title, { count, link } = {}, ...body) {
  return h('section', { class: 'section' },
    h('div', { class: 'section-head' },
      h('h2', { class: 'section-title' }, title),
      count != null && h('span', { class: 'section-count' }, String(count)),
      link && h('a', { class: 'section-link', href: link.href }, link.label)),
    body);
}

/**
 * Wire a page: show a skeleton, then render `load()` results on every tick.
 * A failed first load shows an error state; later failures keep the stale view
 * (the topbar indicator reports the outage).
 */
export function mountView({ view, skeleton, load, render, what }) {
  let hasData = false;
  view.replaceChildren(skeleton);
  return async (status) => {
    try {
      const data = await load(status);
      hasData = true;
      view.removeAttribute('aria-busy');
      render(data);
    } catch (error) {
      if (!hasData) view.replaceChildren(errorState(error, what));
      throw error;
    }
  };
}
