// Task templates: reusable tasks you can run (and edit) from the dashboard.

import { api, createRenderer, confirmDialog, h, icon, taskUrl, toast } from '../lib.js';
import { onTick, refresh } from '../shell.js';
import { emptyState, mountView, priorityChip, section, skeletonList } from '../components.js';
import { openComposer } from '../composer.js';

const view = document.getElementById('view');
let latest = null;

/** The API lists env var names only; values are masked and stay on the server. */
const envNames = (t) => Object.keys(t.env_vars && typeof t.env_vars === 'object' ? t.env_vars : {});

function rowActions(t) {
  return [
    h('button', { class: 'icon-btn', type: 'button', title: 'Run template', 'aria-label': `Run template ${t.name}`,
      onclick: () => runTemplate(t) }, icon('rerun')),
    h('button', { class: 'icon-btn', type: 'button', title: 'Edit template', 'aria-label': `Edit template ${t.name}`,
      onclick: () => editTemplate(t) }, icon('edit')),
    h('button', { class: 'icon-btn icon-btn-danger', type: 'button', title: 'Delete template', 'aria-label': `Delete template ${t.name}`,
      onclick: () => deleteTemplate(t) }, icon('trash')),
  ];
}

async function runTemplate(t) {
  if (envNames(t).length > 0) {
    // Env values never reach the browser, so the server queues this one as saved.
    try {
      const data = await api(`/api/templates/${t.id}/execute`, { method: 'POST', body: {} });
      toast(`Template “${t.name}” → task #${data.task_id} queued`,
        { action: { label: 'View', href: taskUrl(data.task_id) } });
      refresh();
    } catch (error) {
      toast(error.message, { tone: 'error' });
    }
    return;
  }
  openComposer({
    title: `Run template “${t.name}”`,
    command: t.command,
    agent: t.agent,
    session_id: t.session_id,
    working_dir: t.working_dir,
    priority: t.priority,
  });
}

async function deleteTemplate(t) {
  const ok = await confirmDialog({
    title: `Delete template “${t.name}”?`,
    body: 'This cannot be undone. Tasks already created from it are unaffected.',
    confirmLabel: 'Delete template', cancelLabel: 'Keep it', tone: 'danger',
  });
  if (!ok) return;
  try {
    await api(`/api/templates/${t.id}`, { method: 'DELETE' });
    toast(`Template “${t.name}” deleted`);
    refresh();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function editTemplate(t) {
  const name = prompt(`Rename template “${t.name}” (leave blank to keep):`, t.name);
  if (name === null) return;
  const command = prompt(`Command for “${name || t.name}”:`, t.command);
  if (command === null) return;
  try {
    const fields = {};
    if (name.trim()) fields.name = name.trim();
    if (command.trim()) fields.command = command.trim();
    if (Object.keys(fields).length === 0) return;
    await api(`/api/templates/${t.id}`, { method: 'PATCH', body: fields });
    toast(`Template “${t.name}” updated`);
    refresh();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

async function createTemplate() {
  const name = prompt('Template name (e.g. “Nightly tests”):');
  if (name === null || !name.trim()) return;
  const command = prompt(`Command for “${name.trim()}”:`);
  if (command === null || !command.trim()) return;
  const agent = prompt('Agent (shell, python, claude, codex, opencode):', 'shell');
  if (agent === null) return;
  try {
    await api('/api/templates', {
      method: 'POST', body: { name: name.trim(), command: command.trim(), agent: agent.trim() || 'shell' },
    });
    toast(`Template “${name.trim()}” created`);
    refresh();
  } catch (error) {
    toast(error.message, { tone: 'error' });
  }
}

function apply() {
  if (!latest) return;
  render({ templates: latest.templates || [] });
}

const render = createRenderer(({ templates }) => {
  if (!templates.length) {
    view.replaceChildren(emptyState({
      iconName: 'terminal',
      title: 'No templates yet',
      body: 'Templates let you save a command, agent, directory and environment and run them again later.',
      actions: [h('button', { class: 'btn btn-primary', type: 'button', onclick: createTemplate }, icon('plus'), 'Create template')],
    }));
    return;
  }
  const rows = templates.map((t) => {
    const envCount = envNames(t).length;
    const meta = [
      h('span', { class: 'chip chip-agent' }, t.agent),
    ];
    if (t.working_dir) {
      const parts = t.working_dir.split('/').filter(Boolean);
      const short = parts.length > 2 ? `…/${parts.slice(-2).join('/')}` : t.working_dir;
      meta.push(h('span', { class: 'chip', title: t.working_dir }, icon('folder'), h('span', {}, short)));
    }
    if (envCount) meta.push(h('span', { class: 'chip', title: 'Environment variables set (values hidden)' }, `${envCount} env`));
    meta.push(priorityChip(t));
    return h('div', { class: 'row' },
      h('span', { class: 'row-id' }, `#${t.id}`),
      h('div', { class: 'row-main' },
        h('h3', { class: 'row-title' }, t.name),
        h('span', { class: 'row-sub' }, t.command)),
      h('div', { class: 'row-meta' }, ...meta),
      h('div', { class: 'row-actions' }, rowActions(t)));
  });
  view.replaceChildren(
    section('Templates', { count: templates.length },
      h('div', { class: 'toolbar' },
        h('button', { class: 'btn btn-primary', type: 'button', onclick: createTemplate }, icon('plus'), 'Create template'))),
    h('div', { class: 'list' }, ...rows));
});

onTick(mountView({
  view,
  what: 'templates',
  skeleton: h('div', { class: 'section' }, skeletonList(5)),
  load: () => api('/api/templates'),
  render: (data) => {
    latest = data;
    apply();
  },
}));
