// Tasks: every task, filterable by state, agent and free text. Filters live in the URL.

import { api, boot, createRenderer, dayLabel, h, icon, isActive, parseTs, stateLabel, taskState } from '../lib.js';
import { onTick } from '../shell.js';
import { openComposer } from '../composer.js';
import { emptyState, mountView, signal, skeletonList, taskRow } from '../components.js';

const FETCH_LIMIT = 300;
const FILTERS = ['all', 'active', 'completed', 'failed', 'cancelled'];
const FILTER_LABELS = { all: 'All', active: 'Active', completed: 'Completed', failed: 'Failed', cancelled: 'Cancelled' };
// Deep links from the overview use raw states; map them onto a filter tab.
const STATE_TO_FILTER = { running: 'active', pending: 'active' };

const view = document.getElementById('view');
const params = new URLSearchParams(location.search);
const requested = params.get('status') || 'all';
const filters = {
  status: FILTERS.includes(requested) ? requested : STATE_TO_FILTER[requested] || 'all',
  agent: boot.agents.some((a) => a.name === params.get('agent')) ? params.get('agent') : '',
  q: params.get('q') || '',
};
const selected = new Set();
let latest = null;

const tabs = h('div', { class: 'tabs', role: 'group', 'aria-label': 'Filter by state' });
const search = h('input', {
  class: 'input search-input', type: 'search', placeholder: 'Search tasks…',
  'aria-label': 'Search tasks', value: filters.q, 'data-search': true, autocomplete: 'off',
  oninput: () => { filters.q = search.value; apply(); },
});
const agentSelect = h('select', {
  class: 'input mono agent-filter', 'aria-label': 'Filter by agent',
  onchange: () => { filters.agent = agentSelect.value; apply(); },
}, h('option', { value: '' }, 'All agents'), boot.agents.map((a) => h('option', { value: a.name }, a.name)));
agentSelect.value = filters.agent;

const bulkBar = h('div', { class: 'bulk-bar', hidden: true },
  h('span', { class: 'bulk-count' }, '0 selected'),
  h('select', { class: 'input mono bulk-action', 'aria-label': 'Bulk action' },
    h('option', { value: '' }, 'Choose an action'),
    h('option', { value: 'cancel' }, 'Cancel selected'),
    h('option', { value: 'retry' }, 'Retry selected'),
    h('option', { value: 'done' }, 'Mark selected done'),
    h('option', { value: 'delete' }, 'Delete selected')),
  h('button', { class: 'btn btn-primary bulk-apply', type: 'button', disabled: true }, 'Apply'),
  h('button', { class: 'btn bulk-clear', type: 'button' }, 'Clear selection'));

const toolbar = h('div', { class: 'toolbar' },
  tabs,
  h('div', { class: 'toolbar-right' },
    h('label', { class: 'search' }, icon('search'), search, h('kbd', {}, '/')),
    agentSelect));
const results = h('div', { class: 'results' });

bulkBar.querySelector('.bulk-action').addEventListener('change', (event) => {
  bulkBar.querySelector('.bulk-apply').disabled = !event.target.value;
});
bulkBar.querySelector('.bulk-apply').addEventListener('click', () => {
  const action = bulkBar.querySelector('.bulk-action').value;
  if (action) bulkAction(action);
});
bulkBar.querySelector('.bulk-clear').addEventListener('click', () => {
  selected.clear();
  bulkBar.hidden = true;
  apply();
});

function syncUrl() {
  const next = new URLSearchParams();
  if (filters.status !== 'all') next.set('status', filters.status);
  if (filters.agent) next.set('agent', filters.agent);
  if (filters.q.trim()) next.set('q', filters.q.trim());
  const query = next.toString();
  history.replaceState(null, '', query ? `?${query}` : location.pathname);
}

function matchesStatus(task, status) {
  if (status === 'all') return true;
  if (status === 'active') return isActive(task);
  return taskState(task) === status;
}

function matches(task) {
  if (!matchesStatus(task, filters.status)) return false;
  if (filters.agent && task.agent !== filters.agent) return false;
  const q = filters.q.trim().toLowerCase();
  if (!q) return true;
  return [`#${task.id}`, task.command, task.session_id, task.working_dir, task.agent]
    .some((field) => field && String(field).toLowerCase().includes(q));
}

// Built once and updated in place, so polling never steals keyboard focus.
const tabButtons = new Map(FILTERS.map((key) => {
  const dot = signal('running');
  const count = h('span', { class: 'tab-count num' }, '0');
  const button = h('button', { class: 'tab-btn', type: 'button', onclick: () => { filters.status = key; apply(); } },
    key === 'active' && dot, FILTER_LABELS[key], count);
  return [key, { button, count, dot }];
}));
tabs.append(...[...tabButtons.values()].map((t) => t.button));

function renderTabs(counts) {
  const totals = {
    all: Object.values(counts).reduce((sum, n) => sum + n, 0),
    active: (counts.running || 0) + (counts.pending || 0),
    completed: counts.completed || 0,
    failed: counts.failed || 0,
    cancelled: counts.cancelled || 0,
  };
  for (const [key, { button, count, dot }] of tabButtons) {
    button.setAttribute('aria-pressed', String(filters.status === key));
    count.textContent = String(totals[key]);
    if (key === 'active') dot.hidden = totals.active === 0;
  }
}

function groupByDay(tasks) {
  const groups = [];
  for (const task of tasks) {
    const label = dayLabel(parseTs(task.created_at));
    const last = groups[groups.length - 1];
    if (last && last.label === label) last.tasks.push(task);
    else groups.push({ label, tasks: [task] });
  }
  return groups;
}

function clearFilters() {
  filters.status = 'all';
  filters.agent = '';
  filters.q = '';
  search.value = '';
  agentSelect.value = '';
  apply();
}

function toggleSelection(id) {
  if (selected.has(id)) selected.delete(id);
  else selected.add(id);
  bulkBar.hidden = selected.size === 0;
  bulkBar.querySelector('.bulk-count').textContent = `${selected.size} selected`;
  bulkBar.querySelector('.bulk-apply').disabled = selected.size === 0;
  apply();
}

async function bulkAction(action) {
  const ids = [...selected];
  const destructive = action === 'delete' || action === 'done';
  if (destructive) {
    const ok = await confirmDialog({
      title: `${action.charAt(0).toUpperCase() + action.slice(1)} ${ids.length} task${ids.length === 1 ? '' : 's'}?`,
      body: action === 'delete'
        ? 'Running tasks will be stopped first. This cannot be undone.'
        : 'Only non-running tasks will be marked completed.',
      confirmLabel: action === 'delete' ? 'Delete selected' : 'Mark done',
      cancelLabel: 'Keep them',
      tone: 'danger',
    });
    if (!ok) return;
  }
  try {
    const data = await api('/api/tasks/bulk', {
      method: 'POST', body: { task_ids: ids, action, confirm: destructive },
    });
    if (data.ok) toast(`Bulk ${action}: ${ids.length} task${ids.length === 1 ? '' : 's'}.`);
    else toast(`Bulk ${action} had partial failures.`, { tone: 'error' });
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
  selected.clear();
  bulkBar.hidden = true;
  apply();
}

const renderResults = createRenderer(({ tasks, total }) => {
  const filtered = tasks.filter(matches);
  const isFiltered = filters.status !== 'all' || filters.agent || filters.q.trim();

  if (total === 0) {
    results.replaceChildren(emptyState({
      iconName: 'terminal',
      title: 'No tasks yet',
      body: 'Queue a prompt or command and it will show up here with its status and result.',
      actions: [h('button', { class: 'btn btn-primary', type: 'button', onclick: () => openComposer({}) }, icon('plus'), 'New task')],
    }));
    return;
  }
  if (filtered.length === 0) {
    const what = filters.status === 'all' ? 'tasks' : `${stateLabel(filters.status).toLowerCase()} tasks`;
    results.replaceChildren(emptyState({
      iconName: 'search',
      title: filters.q.trim() ? `No ${what} match “${filters.q.trim()}”` : `No ${FILTER_LABELS[filters.status].toLowerCase()} tasks`,
      body: tasks.length < total
        ? `Only the latest ${tasks.length} of ${total} tasks are searched here.`
        : 'Try a different state, agent or search term.',
      actions: isFiltered ? [h('button', { class: 'btn', type: 'button', onclick: clearFilters }, 'Clear filters')] : [],
    }));
    return;
  }

  const groups = groupByDay(filtered).map((group) =>
    h('section', { class: 'section' },
      h('div', { class: 'section-head' },
        h('h2', { class: 'section-title' }, group.label),
        h('span', { class: 'section-count' }, String(group.tasks.length))),
      h('div', { class: 'list' }, group.tasks.map((t) => taskRow(t, {
        selectable: true, selected, onToggle: toggleSelection,
      })))));

  const note = tasks.length < total
    && h('p', { class: 'list-note' }, `Showing the latest ${tasks.length} of ${total} tasks.`);
  results.replaceChildren(...groups, ...(note ? [note] : []));
});

function apply() {
  syncUrl();
  if (!latest) return;
  renderTabs(latest.counts);
  // Filters are part of the signature so changing one always re-renders.
  renderResults({ tasks: latest.tasks, total: latest.total, filters: { ...filters } });
}

onTick(mountView({
  view,
  what: 'tasks',
  skeleton: h('div', { class: 'section' }, skeletonList(8)),
  load: () => api(`/api/tasks?limit=${FETCH_LIMIT}&compact=1`),
  render: (data) => {
    latest = data;
    // Selection only makes sense for the currently rendered tasks.
    const ids = new Set(data.tasks.map((t) => t.id));
    for (const id of selected) if (!ids.has(id)) selected.delete(id);
    bulkBar.hidden = selected.size === 0;
    if (!toolbar.isConnected) view.replaceChildren(toolbar, bulkBar, results);
    apply();
  },
}));
