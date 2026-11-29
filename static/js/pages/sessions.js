// Sessions: each named line of work, with whether it is busy right now.

import { api, createRenderer, h, icon, parseTs, sessionUrl, shortPath, timeAgo, toast } from '../lib.js';
import { onTick, refresh } from '../shell.js';
import { openComposer } from '../composer.js';
import { agentChip, deleteSession, emptyState, mountView, signal, skeletonList } from '../components.js';

const view = document.getElementById('view');

export function sessionState(session) {
  if (session.running > 0) return { state: 'running', label: 'Busy' };
  if (session.pending > 0) return { state: 'pending', label: 'Queued' };
  return { state: 'registered', label: 'Idle' };
}

function sessionRow(session) {
  const { state, label } = sessionState(session);
  const queueNext = () => openComposer({ session_id: session.session_id, working_dir: session.working_dir, agent: session.agent });
  return h('div', { class: 'row session-row', dataset: { state } },
    signal(state),
    h('div', { class: 'row-main' },
      h('a', { class: 'row-title row-link mono', href: sessionUrl(session.session_id) }, session.session_id),
      h('span', { class: 'row-sub' },
        `${label} · ${session.task_count} task${session.task_count === 1 ? '' : 's'}`,
        session.working_dir ? ` · ${shortPath(session.working_dir, 40)}` : '')),
    h('div', { class: 'row-meta' }, agentChip(session.agent)),
    h('span', { class: 'row-time' }, timeAgo(parseTs(session.latest))),
    h('div', { class: 'row-actions' },
      h('button', { class: 'icon-btn', type: 'button', title: 'Queue a task in this session', 'aria-label': `Queue a task in session ${session.session_id}`, onclick: queueNext }, icon('plus')),
      h('button', {
        class: 'icon-btn icon-btn-danger', type: 'button', title: 'Delete session', 'aria-label': `Delete session ${session.session_id}`,
        onclick: async () => {
          if (await deleteSession(session)) {
            toast(`Session ${session.session_id} deleted`);
            refresh();
          }
        },
      }, icon('trash'))));
}

const render = createRenderer(({ sessions }) => {
  if (sessions.length === 0) {
    view.replaceChildren(emptyState({
      iconName: 'sessions',
      title: 'No sessions yet',
      body: 'A session groups related tasks — a project, a refactor, one conversation with an agent. Add a session id when you queue a task, or register a running one with /register in Telegram.',
      actions: [h('button', { class: 'btn btn-primary', type: 'button', onclick: () => openComposer({ session_id: 'my-project' }) }, icon('plus'), 'Start a session')],
    }));
    return;
  }
  const busy = sessions.filter((s) => s.running > 0).length;
  view.replaceChildren(
    h('p', { class: 'view-lede' },
      `${sessions.length} session${sessions.length === 1 ? '' : 's'}`,
      busy ? ` · ${busy} busy right now` : ' · none busy',
      h('span', { class: 'faint' }, ' — check a session is idle before handing it more work.')),
    h('div', { class: 'list' }, sessions.map(sessionRow)));
});

onTick(mountView({
  view,
  what: 'sessions',
  skeleton: h('div', { class: 'section' }, skeletonList(4)),
  load: () => api('/api/sessions'),
  render,
}));
