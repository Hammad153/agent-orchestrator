// The task composer: one dialog for new tasks, follow-ups and re-runs.

import { api, attachmentUrl, boot, formatBytes, h, icon, taskUrl, toast } from './lib.js';

const PLACEHOLDERS = {
  shell: 'ls -la',
  python: 'python:my_module:my_function',
  default: 'Describe what the agent should do…',
};
const LAST_AGENT_KEY = 'orch-last-agent';

const limits = boot.images;

const els = {};
let parentTaskId = null;
/** Images going with the task: {name, size, src, file?} until uploaded, then also {id}. */
let attached = [];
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

const acceptsImages = () => Boolean(boot.agents.find((a) => a.name === selectedAgent())?.accepts_images);

function updateAgentHint() {
  const agent = boot.agents.find((a) => a.name === selectedAgent());
  if (!agent) return;
  els.attach.hidden = !agent.accepts_images; // shell and python run their text literally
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

function setAttachHint(problem = '') {
  els.attachHint.dataset.tone = problem ? 'warn' : '';
  els.attachHint.textContent = problem || `Paste, drop or pick up to ${limits.max_count} images.`;
}

const releasePreview = (item) => { if (item.src.startsWith('blob:')) URL.revokeObjectURL(item.src); };

function renderAttached() {
  els.attachList.replaceChildren(...attached.map((item) =>
    h('li', { class: 'attach-item' },
      h('img', { src: item.src, alt: '' }),
      h('span', { class: 'attach-meta' },
        h('span', { class: 'attach-name', title: item.name }, item.name),
        h('span', { class: 'attach-size' }, formatBytes(item.size))),
      h('button', {
        class: 'icon-btn', type: 'button', 'aria-label': `Remove ${item.name}`,
        onclick: () => {
          releasePreview(item);
          attached = attached.filter((other) => other !== item);
          renderAttached();
          setAttachHint();
          els.attachAdd.focus();
        },
      }, icon('x')))));
}

function setAttached(items) {
  attached.forEach(releasePreview);
  attached = items;
  renderAttached();
  setAttachHint();
}

/** Add picked, pasted or dropped files, saying plainly which ones were left out and why. */
function addFiles(files) {
  const skipped = [];
  let next = attached;
  for (const file of files) {
    const name = file.name || 'pasted image';
    if (!limits.types.includes(file.type)) skipped.push(`${name} isn’t a PNG, JPEG, GIF or WebP image`);
    else if (file.size > limits.max_bytes) skipped.push(`${name} is larger than ${formatBytes(limits.max_bytes)}`);
    else if (next.length >= limits.max_count) {
      skipped.push(`a task takes at most ${limits.max_count} images`);
      break;
    } else next = [...next, { name, size: file.size, src: URL.createObjectURL(file), file }];
  }
  attached = next;
  renderAttached();
  setAttachHint(skipped.length ? `Left out: ${skipped.join('; ')}.` : '');
}

/** Upload the images not sent yet and return every attached image's id, in order. */
async function uploadAttached() {
  const fresh = attached.filter((item) => !item.id);
  if (fresh.length) {
    const form = new FormData();
    for (const item of fresh) form.append('files', item.file, item.name);
    const { attachments } = await api('/api/attachments', { method: 'POST', form });
    const ids = new Map(fresh.map((item, index) => [item, attachments[index].id]));
    // Remembered, so a failed queue attempt does not upload them a second time.
    attached = attached.map((item) => (ids.has(item) ? { ...item, id: ids.get(item) } : item));
    renderAttached();
  }
  return attached.map((item) => item.id);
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
  if (els.priority.value !== 'normal') body.priority = els.priority.value;
  if (parentTaskId != null) body.parent_task_id = parentTaskId;

  setError('');
  els.submit.disabled = true;
  try {
    if (attached.length && acceptsImages()) {
      els.submit.textContent = 'Uploading…';
      body.attachment_ids = await uploadAttached();
    }
    els.submit.textContent = 'Queueing…';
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
 *          env?: Record<string, string>, parent_task_id?: number, title?: string,
 *          attachments?: {id: string, name: string, size: number}[]}} [preset]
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
  setAttached((p.attachments || []).map((a) => ({ id: a.id, name: a.name, size: a.size, src: attachmentUrl(a.id) })));

  const agent = agentNames().includes(p.agent) ? p.agent : rememberedAgent();
  for (const input of els.agents.querySelectorAll('input')) input.checked = input.value === agent;
  updateAgentHint();

  els.session.value = p.session_id || '';
  els.dir.value = p.working_dir || '';
  els.priority.value = p.priority || 'normal';
  els.env.replaceChildren();
  for (const [key, value] of Object.entries(p.env || {})) addEnvRow(key, value);
  els.context.open = Boolean(p.session_id || p.working_dir || els.env.children.length);
  updateDirHint();
  updateContextHint();

  loadSessions();
  if (!els.dialog.open) els.dialog.showModal();
  els.command.focus();
}

function initAttachments() {
  els.files.accept = limits.types.join(',');
  els.attachAdd.addEventListener('click', () => els.files.click());
  els.files.addEventListener('change', () => {
    addFiles([...els.files.files]);
    els.files.value = ''; // so the same file can be picked again after removing it
  });
  els.command.addEventListener('paste', (event) => {
    const files = [...(event.clipboardData?.files || [])];
    if (!files.length || !acceptsImages()) return; // plain text pastes as usual
    event.preventDefault();
    addFiles(files);
  });
  const carriesFiles = (event) => [...(event.dataTransfer?.types || [])].includes('Files');
  els.dialog.addEventListener('dragover', (event) => {
    if (!carriesFiles(event) || !acceptsImages()) return;
    event.preventDefault();
    els.dialog.classList.add('dropping');
  });
  els.dialog.addEventListener('dragleave', (event) => {
    if (!els.dialog.contains(event.relatedTarget)) els.dialog.classList.remove('dropping');
  });
  els.dialog.addEventListener('drop', (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault(); // never let the browser navigate to a dropped file
    els.dialog.classList.remove('dropping');
    if (acceptsImages()) addFiles([...event.dataTransfer.files]);
  });
}

export function initComposer(options = {}) {
  onQueued = options.onQueued || onQueued;
  const $ = (id) => document.getElementById(id);
  Object.assign(els, {
    dialog: $('composer'), form: $('composer-form'), title: $('composer-title'), parent: $('composer-parent'),
    command: $('c-command'), commandError: $('c-command-error'), agents: $('c-agents'), agentHint: $('c-agent-hint'),
    context: $('c-context'), contextHint: $('c-context-hint'), session: $('c-session'), sessionList: $('c-session-list'),
    dir: $('c-dir'), dirHint: $('c-dir-hint'), env: $('c-env'), error: $('c-error'), submit: $('c-submit'),
    attach: $('c-attach'), attachAdd: $('c-attach-add'), attachHint: $('c-attach-hint'),
    attachList: $('c-attach-list'), files: $('c-files'),
    priority: $('c-priority'),
  });
  renderAgents();
  initAttachments();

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
