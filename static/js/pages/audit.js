// Audit log: who did what and when, for the most recent operations.

import { api, boot, createRenderer, h, icon, mountView, parseTs, relativeTime } from '../lib.js';
import { onTick } from '../shell.js';
import { emptyState, section, skeletonList } from '../components.js';

const view = document.getElementById('view');
let latest = null;

const ACTION_LABEL = {
  task_created: 'Task created', task_cancelled: 'Task cancelled', task_retried: 'Task retried',
  task_priority_changed: 'Priority changed', task_dependency_changed: 'Dependency changed',
  task_deleted: 'Task deleted', task_marked_done: 'Marked done',
  template_created: 'Template created', template_updated: 'Template updated',
  template_deleted: 'Template deleted', template_executed: 'Template run',
  schedule_created: 'Schedule created', schedule_updated: 'Schedule updated',
  schedule_deleted: 'Schedule deleted', schedule_dispatched: 'Schedule dispatched',
  schedule_executed: 'Schedule ran', schedule_manually_run: 'Schedule run manually',
};

function metadataSummary(meta) {
  if (!meta) return '';
  const parts = [];
  if (meta.attempt) parts.push(`attempt #${meta.attempt}`);
  if (meta.delay_seconds != null) parts.push(`in ${Math.round(meta.delay_seconds)}s`);
  if (meta.priority) parts.push(`priority ${meta.priority}`);
  if (meta.outcome) parts.push(meta.outcome);
  if (meta.succeeded !== undefined) parts.push(meta.succeeded ? 'succeeded' : 'failed');
  return parts.length ? `(${parts.join(' · ')})` : '';
}

function apply() {
  if (!latest) return;
  render({ events: latest.events || [] });
}

const render = createRenderer(({ events }) => {
  if (!events.length) {
    view.replaceChildren(emptyState({
      iconName: 'inbox',
      title: 'No audit events yet',
      body: 'Important operations (task creation, cancellation, retries, templates, schedules, bulk actions) are recorded here.',
    }));
    return;
  }
  const rows = events.map((e) => {
    const actor = e.actor ? h('span', { class: 'faint' }, e.actor) : h('span', { class: 'faint' }, 'system');
    const when = relativeTime(parseTs(e.created_at));
    return h('div', { class: 'row' },
      h('span', { class: 'row-id', 'aria-hidden': 'true' }, `#${e.id}`),
      h('div', { class: 'row-main' },
        h('span', { class: 'row-title' }, ACTION_LABEL[e.action] || e.action),
        h('span', { class: 'row-sub' }, `${e.resource_type} #${e.resource_id} ${metadataSummary(e.metadata)}`)),
      h('div', { class: 'row-meta' }, actor, h('span', { class: 'chip', title: e.created_at }, when)));
  });
  view.replaceChildren(
    section('Audit log', { count: events.length }),
    h('div', { class: 'list' }, ...rows));
});

onTick(mountView({
  view,
  what: 'audit log',
  skeleton: h('div', { class: 'section' }, skeletonList(5)),
  load: () => api('/api/audit?limit=200'),
  render: (data) => {
    latest = data;
    apply();
  },
}));
