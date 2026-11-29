// One session: its state, and every task that ran in it as a timeline.

import { api, boot, copyText, createRenderer, dayLabel, flashToast, h, icon, parseTs } from '../lib.js';
import { onTick } from '../shell.js';
import { openComposer, setDefaultPreset } from '../composer.js';
import { agentChip, deleteSession, emptyState, mountView, skeletonList, taskRow } from '../components.js';

const FETCH_LIMIT = 300;
const view = document.getElementById('view');
let preset = { session_id: boot.session_id };

setDefaultPreset(() => preset);

const render = createRenderer(({ tasks }) => {
  if (tasks.length === 0) {
    view.replaceChildren(emptyState({
      iconName: 'sessions',
      title: 'This session has no tasks left',
      body: 'A session exists only while it has tasks. Queue one to bring it back.',
      actions: [
        h('button', { class: 'btn btn-primary', type: 'button', onclick: () => openComposer(preset) }, icon('plus'), 'Queue task in this session'),
        h('a', { class: 'btn', href: '/sessions' }, 'All sessions'),
      ],
    }));
    return;
  }
  const newest = tasks[0];
  const running = tasks.filter((t) => t.status === 'running').length;
  const queued = tasks.filter((t) => t.status === 'pending').length;
  const state = running ? 'running' : queued ? 'pending' : 'registered';
  const dirs = [...new Set(tasks.map((t) => t.working_dir).filter(Boolean))];
  const agents = [...new Set(tasks.map((t) => t.agent))];
  const lastDir = tasks.find((t) => t.working_dir)?.working_dir;
  preset = { session_id: boot.session_id, working_dir: lastDir, agent: newest.agent };

  const head = h('header', { class: 'task-head' },
    h('div', { class: 'task-head-meta' },
      h('span', { class: 'badge', dataset: { state } }, h('span', { class: 'signal' }), running ? 'Busy' : queued ? 'Queued' : 'Idle'),
      agents.map(agentChip)),
    h('h2', { class: 'task-title mono' }, boot.session_id),
    h('p', { class: 'view-lede' },
      running
        ? `${running} task${running === 1 ? ' is' : 's are'} running here${queued ? `, ${queued} more queued` : ''}. New work will wait its turn.`
        : queued ? `${queued} queued and waiting for the worker.` : 'Nothing is running here — it’s free for the next task.'),
    h('div', { class: 'task-actions' },
      h('button', { class: 'btn btn-primary', type: 'button', onclick: () => openComposer(preset) }, icon('plus'), 'Queue task in this session'),
      h('button', {
        class: 'btn btn-danger', type: 'button',
        onclick: async () => {
          const deleted = await deleteSession({ session_id: boot.session_id, task_count: tasks.length, running, pending: queued });
          if (deleted) {
            flashToast(`Session ${boot.session_id} deleted`);
            location.assign('/sessions');
          }
        },
      }, icon('trash'), 'Delete session')));

  const dirNotice = dirs.length > 1 && h('div', { class: 'notice', dataset: { tone: 'warn' } }, icon('alert'),
    h('div', {},
      h('p', {}, `Tasks in this session ran in ${dirs.length} different directories — check for a mistyped path.`),
      h('div', { class: 'dir-list' }, dirs.map((d) =>
        h('button', { class: 'path', type: 'button', title: 'Copy path', onclick: () => copyText(d, 'Path copied') }, d)))));

  const groups = [];
  for (const task of tasks) {
    const label = dayLabel(parseTs(task.created_at));
    const last = groups[groups.length - 1];
    if (last && last.label === label) last.tasks.push(task);
    else groups.push({ label, tasks: [task] });
  }

  view.replaceChildren(head, ...(dirNotice ? [dirNotice] : []),
    ...groups.map((group) =>
      h('section', { class: 'section' },
        h('div', { class: 'section-head' },
          h('h2', { class: 'section-title' }, group.label),
          h('span', { class: 'section-count' }, String(group.tasks.length))),
        h('div', { class: 'list' }, group.tasks.map((t) => taskRow(t, { hide: ['session', agents.length === 1 ? 'agent' : ''], lastInSession: tasks.length === 1 }))))),
    ...(tasks.length >= FETCH_LIMIT ? [h('p', { class: 'list-note' }, `Showing the latest ${FETCH_LIMIT} tasks in this session.`)] : []));
});

onTick(mountView({
  view,
  what: 'this session',
  skeleton: h('div', { class: 'section' }, skeletonList(5)),
  load: () => api(`/api/tasks?limit=${FETCH_LIMIT}&compact=1&session=${encodeURIComponent(boot.session_id)}`),
  render,
}));
