// Recurring schedules: cron-driven tasks that enter the normal queue.

import { api, boot, createRenderer, confirmDialog, h, icon, mountView, toast } from '../lib.js';
import { onTick } from '../shell.js';
import { emptyState, section, skeletonList } from '../components.js';
import { openComposer } from '../composer.js';

const view = document.getElementById('view');
let latest = null;

const CRON_EXAMPLES = [
  '0 23 * * *   every night at 23:00',
  '*/15 * * * *  every 15 minutes',
  '0 0 * * 0    every Sunday at midnight',
  '0 0 1 * *    on the first of every month',
];

function nextRunLabel(value) {
  if (!value) return '—';
  return new Date(`${value}Z`).toLocaleString();
}

function rowActions(s) {
  const enabled = s.enabled;
  return [
    h('button', { class: 'icon-btn', type: 'button', title: 'Run now', 'aria-label': `Run schedule ${s.name}`,
      onclick: () => runSchedule(s) }, icon('rerun'), 'Run'),
    enabled
      ? h('button', { class: 'icon-btn', type: 'button', title: 'Disable schedule', 'aria-label': `Disable schedule ${s.name}`,
          onclick: () => toggleSchedule(s, false) }, icon('stop'), 'Disable')
      : h('button', { class: 'icon-btn', type: 'button', title: 'Enable schedule', 'aria-label': `Enable schedule ${s.name}`,
          onclick: () => toggleSchedule(s, true) }, icon('play'), 'Enable'),
    h('button', { class: 'icon-btn', type: 'button', title: 'Edit schedule', 'aria-label': `Edit schedule ${s.name}`,
      onclick: () => editSchedule(s) }, icon('edit'), 'Edit'),
    h('button', { class: 'icon-btn icon-btn-danger', type: 'button', title: 'Delete schedule', 'aria-label': `Delete schedule ${s.name}`,
      onclick: () => deleteSchedule(s) }, icon('trash'), 'Delete'),
  ];
}

async function runSchedule(s) {
  try {
    const data = await api(`/api/schedules/${s.id}/run`, { method: 'POST' });
    toast(`Schedule “${s.name}” → task #${data.task_id} queued`);
    apply();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function toggleSchedule(s, enabled) {
  try {
    await api(`/api/schedules/${s.id}`, { method: 'PATCH', body: { enabled } });
    toast(`Schedule “${s.name}” ${enabled ? 'enabled' : 'disabled'}`);
    apply();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function deleteSchedule(s) {
  const ok = await confirmDialog({
    title: `Delete schedule “${s.name}”?`,
    body: 'Future runs will no longer be queued. Already-queued tasks are unaffected.',
    confirmLabel: 'Delete schedule', cancelLabel: 'Keep it', tone: 'danger',
  });
  if (!ok) return;
  try {
    await api(`/api/schedules/${s.id}`, { method: 'DELETE' });
    toast(`Schedule “${s.name}” deleted`);
    apply();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function editSchedule(s) {
  const name = prompt(`Rename schedule “${s.name}” (leave blank to keep):`, s.name);
  if (name === null) return;
  const cron = prompt(`Cron expression for “${name || s.name}”:\n(e.g. ${CRON_EXAMPLES[0]}):`, s.cron_expr);
  if (cron === null) return;
  try {
    const fields = {};
    if (name.trim()) fields.name = name.trim();
    if (cron.trim()) fields.cron_expr = cron.trim();
    if (Object.keys(fields).length === 0) return;
    await api(`/api/schedules/${s.id}`, { method: 'PATCH', body: fields });
    toast(`Schedule “${s.name}” updated`);
    apply();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function createSchedule() {
  const name = prompt('Schedule name (e.g. “Nightly health check”):');
  if (name === null || !name.trim()) return;
  const cron = prompt(`Cron expression (e.g. “0 23 * * *” for every night at 23:00):`);
  if (cron === null || !cron.trim()) return;
  const command = prompt('Command to run:');
  if (command === null || !command.trim()) return;
  const agent = prompt('Agent (shell, python, claude, codex, opencode):', 'shell');
  if (agent === null) return;
  try {
    await api('/api/schedules', {
      method: 'POST', body: {
        name: name.trim(), cron_expr: cron.trim(), command: command.trim(),
        agent: agent.trim() || 'shell',
      },
    });
    toast(`Schedule “${name.trim()}” created`);
    apply();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

function apply() {
  if (!latest) return;
  render({ schedules: latest.schedules || [] });
}

const render = createRenderer(({ schedules }) => {
  if (!schedules.length) {
    view.replaceChildren(emptyState({
      iconName: 'terminal',
      title: 'No schedules yet',
      body: 'Schedules run tasks automatically on a cron expression, for example nightly tests or a weekly report.',
      actions: [h('button', { class: 'btn btn-primary', type: 'button', onclick: createSchedule }, icon('plus'), 'Create schedule')],
    }));
    return;
  }
  const rows = schedules.map((s) => {
    const enabledChip = h('span', { class: `chip chip-state ${s.enabled ? 'chip-state-on' : 'chip-state-off'}`,
      title: s.enabled ? 'Enabled' : 'Disabled' }, s.enabled ? icon('play') : icon('stop'),
      h('span', {}, s.enabled ? 'Enabled' : 'Disabled'));
    return h('div', { class: 'row', dataset: { state: s.enabled ? 'enabled' : 'disabled' } },
      h('span', { class: 'row-id' }, `#${s.id}`),
      h('div', { class: 'row-main' },
        h('h3', { class: 'row-title' }, s.name),
        h('span', { class: 'row-sub' }, `${s.cron_expr} · ${s.agent} · ${s.command}`)),
      h('div', { class: 'row-meta' },
        enabledChip,
        h('span', { class: 'chip', title: 'Next run' }, icon('clock'), h('span', {}, nextRunLabel(s.next_run_at))),
        s.last_run_at && h('span', { class: 'chip', title: 'Last run' }, icon('rerun'), h('span', {}, nextRunLabel(s.last_run_at)))),
      h('div', { class: 'row-actions' }, rowActions(s)));
  });
  view.replaceChildren(
    section('Schedules', { count: schedules.length },
      h('div', { class: 'toolbar' },
        h('button', { class: 'btn btn-primary', type: 'button', onclick: createSchedule }, icon('plus'), 'Create schedule'))),
    h('div', { class: 'list' }, ...rows));
});

onTick(mountView({
  view,
  what: 'schedules',
  skeleton: h('div', { class: 'section' }, skeletonList(5)),
  load: () => api('/api/schedules'),
  render: (data) => {
    latest = data;
    apply();
  },
}));
