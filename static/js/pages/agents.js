// Agents: the backends registered on this machine and how each is invoked.

import { api, createRenderer, h, icon, parseTs, timeAgo } from '../lib.js';
import { onTick } from '../shell.js';
import { openComposer } from '../composer.js';
import { mountView, signal, skeletonList } from '../components.js';

const view = document.getElementById('view');

const INSTALL_HINTS = {
  claude: 'Install the claude CLI, then restart the dashboard.',
  codex: 'Install the codex CLI, then restart the dashboard.',
};

function fact(label, value) {
  return h('div', { class: 'kv' }, h('dt', {}, label), h('dd', {}, value));
}

function agentCard(agent) {
  const stats = agent.stats;
  const active = stats ? stats.running + stats.pending : 0;
  const state = !agent.available ? 'failed' : active ? 'running' : 'completed';
  const status = !agent.available ? `${agent.binary} not found on PATH` : active ? `${active} active` : 'Ready';
  return h('article', { class: 'agent', dataset: { state } },
    h('header', { class: 'agent-head' },
      h('h2', { class: 'agent-name mono' }, agent.name),
      h('span', { class: 'agent-status' }, signal(state), status),
      h('button', { class: 'btn btn-sm', type: 'button', onclick: () => openComposer({ agent: agent.name }) }, icon('plus'), 'New task')),
    h('p', { class: 'agent-summary' }, agent.summary),
    h('code', { class: 'agent-invocation mono' }, agent.invocation),
    h('dl', { class: 'kvs kvs-inline' },
      fact('Tasks', h('a', { class: 'link num', href: `/tasks?agent=${encodeURIComponent(agent.name)}` }, String(stats ? stats.total : 0))),
      fact('Failed', h('span', { class: 'num' }, String(stats ? stats.failed : 0))),
      fact('Last used', stats ? timeAgo(parseTs(stats.last_used)) : 'Never'),
      fact('Timeout', agent.timeout ? `${agent.timeout}s` : 'None')));
}

const render = createRenderer(({ agents, not_installed: missing }) => {
  view.replaceChildren(
    h('p', { class: 'view-lede' },
      `${agents.length} agent${agents.length === 1 ? '' : 's'} registered on this machine.`,
      h('span', { class: 'faint' }, ' Agents are detected when the dashboard starts.')),
    h('div', { class: 'agents' }, agents.map(agentCard)),
    ...(missing.length ? [h('section', { class: 'section' },
      h('div', { class: 'section-head' }, h('h2', { class: 'section-title' }, 'Not installed')),
      h('div', { class: 'list' }, missing.map((name) =>
        h('div', { class: 'row missing-row', dataset: { state: 'registered' } },
          signal('registered'),
          h('div', { class: 'row-main' },
            h('span', { class: 'row-title mono' }, name),
            h('span', { class: 'row-sub' }, INSTALL_HINTS[name] || 'Install its CLI, then restart the dashboard.'))))))] : []));
});

onTick(mountView({
  view,
  what: 'agents',
  skeleton: h('div', { class: 'section' }, skeletonList(3)),
  load: () => api('/api/agents'),
  render,
}));
