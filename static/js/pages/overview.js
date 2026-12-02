// Overview: what is happening right now, and the fastest way to start more.

import {
  api, boot, createRenderer, h, icon, isActive, sessionUrl, stateLabel, taskState, taskTitle, taskUrl, timeAgo, parseTs, toast,
} from '../lib.js';
import { onTick, refresh } from '../shell.js';
import { openComposer } from '../composer.js';
import { emptyState, mountView, section, signal, skeletonList, taskList } from '../components.js';

const PULSE_SIZE = 48;
const RECENT_SIZE = 8;
const ACTIVE_SIZE = 50;
const SESSIONS_SIZE = 6;

const view = document.getElementById('view');
// The quick-launch bar is built once so polling never clobbers what you type.
// It sits between two slots that re-render around it, so it also keeps focus.
const heroSlot = h('div', { class: 'slot' });
const bodySlot = h('div', { class: 'slot' });
const launch = buildLaunch();

function paint(hero, ...body) {
  if (!heroSlot.isConnected) view.replaceChildren(heroSlot, launch, bodySlot);
  heroSlot.replaceChildren(hero);
  bodySlot.replaceChildren(...body.filter(Boolean));
}

function buildLaunch() {
  const input = h('input', {
    class: 'input mono launch-input', placeholder: 'Queue a task — a prompt or a shell command', 'aria-label': 'Command or prompt',
    autocomplete: 'off', spellcheck: 'false', 'data-search': true,
  });
  const select = h('select', { class: 'input mono launch-agent', 'aria-label': 'Agent' },
    boot.agents.map((a) => h('option', { value: a.name }, a.name)));
  const button = h('button', { class: 'btn btn-primary', type: 'submit' }, 'Queue');
  const options = h('button', {
    class: 'btn btn-ghost', type: 'button', title: 'Set session, directory and environment',
    onclick: () => openComposer({ command: input.value, agent: select.value }),
  }, 'Options');

  const form = h('form', {
    class: 'launch',
    onsubmit: async (event) => {
      event.preventDefault();
      const command = input.value.trim();
      if (!command) {
        input.focus();
        return;
      }
      button.disabled = true;
      try {
        const data = await api('/api/task', { method: 'POST', body: { command, agent: select.value } });
        input.value = '';
        toast(`Task #${data.task_id} queued on ${select.value}`, { action: { label: 'View', href: taskUrl(data.task_id) } });
        refresh();
      } catch (error) {
        toast(error.message, { tone: 'error' });
      } finally {
        button.disabled = false;
      }
    },
  }, icon('terminal', 'launch-icon'), input, select, options, button);
  return form;
}

function headline(status) {
  const running = status.counts.running || 0;
  const queued = status.counts.pending || 0;
  if (!status.worker_running) {
    return { state: 'failed', text: queued ? `${queued} queued, but the worker is offline` : 'Worker is offline — new tasks will wait' };
  }
  if (running && queued) return { state: 'running', text: `${running} running, ${queued} queued behind it` };
  if (running) return { state: 'running', text: running === 1 ? 'One task is running' : `${running} tasks are running` };
  if (queued) return { state: 'pending', text: `${queued} queued, starting shortly` };
  return { state: 'completed', text: 'All clear — nothing in flight' };
}

function stat(state, value) {
  const href = `/tasks?status=${state}`;
  return h('a', { class: `stat${value === 0 ? ' zero' : ''}`, href, dataset: { state } },
    h('span', { class: 'stat-value num' }, String(value)),
    h('span', { class: 'stat-label' }, signal(state), stateLabel(state)));
}

function pulse(tasks) {
  const recent = tasks.filter((t) => t.status !== 'registered').slice(0, PULSE_SIZE).reverse();
  if (recent.length < 2) return null;
  return h('div', { class: 'pulse' },
    h('ol', { class: 'pulse-track', 'aria-label': `Last ${recent.length} tasks, oldest first` },
      recent.map((t) => {
        const state = taskState(t);
        return h('li', { class: 'pulse-tick', dataset: { state } },
          h('a', {
            href: taskUrl(t.id),
            title: `#${t.id} · ${stateLabel(state)} · ${taskTitle(t).slice(0, 80)}`,
            'aria-label': `Task ${t.id}, ${stateLabel(state)}`,
          }));
      })),
    h('p', { class: 'pulse-legend' }, `Last ${recent.length} tasks · oldest → newest`));
}

function sessionRow(session) {
  const busy = session.running > 0;
  const state = busy ? 'running' : session.pending > 0 ? 'pending' : 'registered';
  return h('a', { class: 'mini-row', href: sessionUrl(session.session_id), dataset: { state } },
    signal(state),
    h('span', { class: 'mini-title mono' }, session.session_id),
    h('span', { class: 'mini-meta' }, busy ? 'busy' : timeAgo(parseTs(session.latest))));
}

function firstRun() {
  const example = (label, preset) =>
    h('button', { class: 'btn', type: 'button', onclick: () => openComposer(preset) }, label);
  return emptyState({
    iconName: 'terminal',
    title: 'Queue your first task',
    body: 'Hand a prompt or command to an agent on this machine. It runs in the background and the result shows up here.',
    actions: [
      h('button', { class: 'btn btn-primary', type: 'button', onclick: () => openComposer({}) }, icon('plus'), 'New task'),
      example('Try a shell command', { agent: 'shell', command: 'ls -la' }),
    ],
  });
}

const render = createRenderer(({ status, tasks, activeTasks, sessions, health }) => {
  const head = headline(status);
  const counts = status.counts;
  const active = [...activeTasks].reverse(); // oldest first = execution order
  const activeTotal = (counts.running || 0) + (counts.pending || 0);
  const recent = tasks.filter((t) => !isActive(t) && t.status !== 'registered').slice(0, RECENT_SIZE);

  const hero = h('header', { class: 'hero' },
    h('div', { class: 'hero-status', dataset: { state: head.state } }, signal(head.state), h('p', { class: 'hero-text' }, head.text)),
    health && h('div', { class: 'hero-note' },
      health.worker_operational
        ? h('span', { class: 'chip chip-state chip-state-on', title: 'Worker is operational' }, icon('play'), 'Worker online')
        : h('span', { class: 'chip chip-state chip-state-off', title: 'No worker detected' }, icon('stop'), 'Worker offline')),
    h('div', { class: 'stats' },
      stat('running', counts.running || 0),
      stat('pending', counts.pending || 0),
      stat('completed', counts.completed || 0),
      stat('failed', counts.failed || 0)));

  if (status.total === 0) {
    paint(hero, firstRun());
    return;
  }

  const activeSection = section('In flight', { count: activeTotal || null },
    active.length
      ? [taskList(active), activeTotal > active.length
        && h('p', { class: 'list-note' }, h('a', { class: 'link', href: '/tasks?status=active' }, `Showing ${active.length} of ${activeTotal} — see all`))]
      : emptyState({ compact: true, iconName: 'check', title: 'Nothing queued or running', body: 'New tasks appear here the moment they’re queued.' }));

  const recentSection = section('Recently finished', { link: { href: '/tasks', label: 'All tasks →' } },
    recent.length
      ? taskList(recent)
      : emptyState({ compact: true, title: 'No finished tasks yet', body: 'Results land here as agents complete their work.' }));

  const sessionSection = section('Sessions', { link: sessions.length ? { href: '/sessions', label: 'All →' } : null },
    sessions.length
      ? h('div', { class: 'list' }, sessions.slice(0, SESSIONS_SIZE).map(sessionRow))
      : h('p', { class: 'aside-note' }, 'Give tasks a session id to group one line of work.'));

  paint(
    hero,
    pulse(tasks),
    h('div', { class: 'overview-grid' },
      h('div', { class: 'overview-main' }, activeSection, recentSection),
      h('aside', { class: 'overview-side' }, sessionSection)));
});

onTick(mountView({
  view,
  what: 'the overview',
  skeleton: h('div', { class: 'section' }, skeletonList(6)),
  load: async (status) => {
    const [{ tasks }, { tasks: activeTasks }, { sessions }, health] = await Promise.all([
      api('/api/tasks?limit=60&compact=1'),
      api(`/api/tasks?limit=${ACTIVE_SIZE}&compact=1&status=active`),
      api('/api/sessions'),
      api('/api/health').catch(() => ({ worker_operational: false })),
    ]);
    return { status: { counts: status.counts, total: status.total, worker_running: status.worker_running }, tasks, activeTasks, sessions, health };
  },
  render,
}));
