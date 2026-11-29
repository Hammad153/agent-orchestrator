// The task composer: one dialog for new tasks, follow-ups and re-runs.

import { api, boot, h, icon, taskUrl, toast } from './lib.js';

const PLACEHOLDERS = {
  shell: 'ls -la',
  python: 'python:my_module:my_function',
  default: 'Describe what the agent should do…',
};
const LAST_AGENT_KEY = 'orch-last-agent';

const els = {};
let parentTaskId = null;
let sessionDirs = new Map();
let onQueued = () => {};
let defaultPreset = () => ({});

const agentNames = () => boot.agents.map((a) => a.name);
const selectedAgent = () => els.agents.querySelector('input:checked')?.value;

function rememberedAgent() {
  try {
    const saved = localStorage.getItem(LAST_AGENT_KEY);
    if (agentNames().includes(saved)) return saved;
  } catch {
    /* storage unavailable */
  }
  return agentNames().includes('shell') ? 'shell' : agentNames()[0];
}

function updateAgentHint() {
  const agent = boot.agents.find((a) => a.name === selectedAgent());
  if (!agent) return;
  els.command.placeholder = PLACEHOLDERS[agent.name] || PLACEHOLDERS.default;
  els.agentHint.dataset.tone = agent.available ? '' : 'warn';
  els.agentHint.textContent = agent.available
    ? `${agent.summary} Runs as ${agent.invocation}.`
    : `The ${agent.binary} CLI isn’t on this machine’s PATH — tasks for this agent will fail until it’s installed.`;
}

function renderAgents() {
  els.agents.replaceChildren(...boot.agents.map((agent) =>
    h('label', {},
      h('input', { type: 'radio', name: 'agent', value: agent.name, onchange: updateAgentHint }),
      h('span', {}, agent.name))));
}

function addEnvRow(key = '', value = '') {
  const row = h('div', { class: 'env-row' },
    h('input', { class: 'input mono', placeholder: 'KEY', 'aria-label': 'Variable name', value: key, spellcheck: 'false', autocomplete: 'off' }),
    h('input', { class: 'input mono', placeholder: 'value', 'aria-label': 'Variable value', value, spellcheck: 'false', autocomplete: 'off' }),
    h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Remove variable', onclick: () => { row.remove(); updateContextHint(); } }, icon('x')));
  els.env.append(row);
  return row;
}

function readEnv() {
  const env = {};
  for (const row of els.env.children) {
    const [key, value] = [...row.querySelectorAll('input')].map((i) => i.value);
    if (key.trim()) env[key.trim()] = value;
  }
  return env;
}

function updateDirHint() {
  const dir = els.dir.value.trim();
  const relative = dir && !dir.startsWith('/') && !dir.startsWith('~');
  els.dirHint.dataset.tone = relative ? 'warn' : '';
  els.dirHint.textContent = relative
    ? 'This isn’t an absolute path, so it resolves relative to where the orchestrator runs. Did you mean to start with “/”?'
    : 'Where the agent runs. Must exist and be writable.';
}

function updateContextHint() {
  const parts = [];
  if (els.session.value.trim()) parts.push(`session ${els.session.value.trim()}`);
  if (els.dir.value.trim()) parts.push(els.dir.value.trim());
  const envCount = Object.keys(readEnv()).length;
  if (envCount) parts.push(`${envCount} env var${envCount === 1 ? '' : 's'}`);
  els.contextHint.textContent = parts.length ? parts.join(' · ') : 'session, working directory, environment';
}

async function loadSessions() {
  try {
    const { sessions } = await api('/api/sessions');
    sessionDirs = new Map(sessions.map((s) => [s.session_id, s.working_dir]));
    els.sessionList.replaceChildren(...sessions.map((s) => h('option', { value: s.session_id })));
  } catch {
    /* suggestions are a nicety; the field still works without them */
  }
}

function setError(message) {
  els.error.hidden = !message;
  els.error.textContent = message || '';
}

async function submit(event) {
  event.preventDefault();
  const command = els.command.value.trim();
  const missing = !command;
  els.command.setAttribute('aria-invalid', String(missing));
  els.commandError.hidden = !missing;
  if (missing) {
    els.command.focus();
    return;
  }
  const agent = selectedAgent();
  const env = readEnv();
  const body = {
    command,
    agent,
    session_id: els.session.value.trim(),
    working_dir: els.dir.value.trim(),
  };
  if (Object.keys(env).length) body.env_vars = env;
  if (parentTaskId != null) body.parent_task_id = parentTaskId;

  setError('');
  els.submit.disabled = true;
  els.submit.textContent = 'Queueing…';
  try {
    const data = await api('/api/task', { method: 'POST', body });
    try {
      localStorage.setItem(LAST_AGENT_KEY, agent);
    } catch {
      /* storage unavailable */
    }
    els.dialog.close();
    toast(`Task #${data.task_id} queued on ${agent}`, { action: { label: 'View', href: taskUrl(data.task_id) } });
    onQueued(data);
  } catch (error) {
    setError(error.message);
  } finally {
    els.submit.disabled = false;
    els.submit.textContent = 'Queue task';
  }
}

/** Pages can supply context-aware defaults (e.g. the session being viewed). */
export function setDefaultPreset(fn) {
  defaultPreset = fn;
}

/**
 * Open the composer.
 * @param {{command?: string, agent?: string, session_id?: string, working_dir?: string,
 *          env?: Record<string, string>, parent_task_id?: number, title?: string}} [preset]
 */
export function openComposer(preset) {
  const p = preset || defaultPreset() || {};
  parentTaskId = p.parent_task_id ?? null;

  els.title.textContent = p.title || (parentTaskId != null ? 'Follow-up task' : 'New task');
  els.parent.hidden = parentTaskId == null;
  if (parentTaskId != null) {
    els.parent.href = taskUrl(parentTaskId);
    els.parent.replaceChildren(icon('follow'), h('span', {}, `follows #${parentTaskId}`));
  }

  els.command.value = p.command || '';
  els.command.setAttribute('aria-invalid', 'false');
  els.commandError.hidden = true;
  setError('');

  const agent = agentNames().includes(p.agent) ? p.agent : rememberedAgent();
  for (const input of els.agents.querySelectorAll('input')) input.checked = input.value === agent;
  updateAgentHint();

  els.session.value = p.session_id || '';
  els.dir.value = p.working_dir || '';
  els.env.replaceChildren();
  for (const [key, value] of Object.entries(p.env || {})) addEnvRow(key, value);
  els.context.open = Boolean(p.session_id || p.working_dir || els.env.children.length);
  updateDirHint();
  updateContextHint();

  loadSessions();
  if (!els.dialog.open) els.dialog.showModal();
  els.command.focus();
}

export function initComposer(options = {}) {
  onQueued = options.onQueued || onQueued;
  const $ = (id) => document.getElementById(id);
  Object.assign(els, {
    dialog: $('composer'), form: $('composer-form'), title: $('composer-title'), parent: $('composer-parent'),
    command: $('c-command'), commandError: $('c-command-error'), agents: $('c-agents'), agentHint: $('c-agent-hint'),
    context: $('c-context'), contextHint: $('c-context-hint'), session: $('c-session'), sessionList: $('c-session-list'),
    dir: $('c-dir'), dirHint: $('c-dir-hint'), env: $('c-env'), error: $('c-error'), submit: $('c-submit'),
  });
  renderAgents();

  els.form.addEventListener('submit', submit);
  els.dialog.querySelectorAll('[data-close]').forEach((btn) => btn.addEventListener('click', () => els.dialog.close()));
  // Close on a backdrop click — but not when a text selection drag ends there.
  let pressedOnBackdrop = false;
  els.dialog.addEventListener('mousedown', (event) => { pressedOnBackdrop = event.target === els.dialog; });
  els.dialog.addEventListener('click', (event) => {
    if (pressedOnBackdrop && event.target === els.dialog) els.dialog.close();
  });
  els.command.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) els.form.requestSubmit();
  });
  els.command.addEventListener('input', () => {
    if (els.command.value.trim()) {
      els.command.setAttribute('aria-invalid', 'false');
      els.commandError.hidden = true;
    }
  });
  els.session.addEventListener('change', () => {
    // Picking a known session offers the directory it last ran in.
    const known = sessionDirs.get(els.session.value.trim());
    if (known && !els.dir.value.trim()) els.dir.value = known;
    updateDirHint();
    updateContextHint();
  });
  els.dir.addEventListener('input', () => { updateDirHint(); updateContextHint(); });
  els.env.addEventListener('input', updateContextHint);
  $('c-env-add').addEventListener('click', () => {
    addEnvRow().querySelector('input').focus();
  });
}
