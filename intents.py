"""Turn a chat message into one validated, structured intent.

The language model only *interprets*: it runs with every tool disabled and its
output is checked against a fixed list of actions and the entities that really
exist. Nothing it returns is executed directly — conversation.py decides what
happens, deterministically.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

ACTIONS = (
    "delegate",          # give an agent work (new task, or continuing earlier work)
    "list_sessions",
    "session_details",
    "status",            # what is running / queued / recently finished
    "task_result",       # show what a task produced
    "history",           # recent tasks
    "list_processes",    # agent CLIs running on the machine
    "stop",              # stop or cancel a task
    "switch",            # change the project / session / agent later messages refer to
    "correct",           # "no, I meant X": redo the last request with one thing changed
    "register_session",
    "register_project",
    "list_agents",
    "list_projects",
    "templates",         # list saved task templates
    "schedules",         # list recurring schedules
    "retry",             # retry failed tasks
    "help",
    "chat",              # greeting / thanks / something the orchestrator cannot do
    "clarify",           # the request is too unclear to act on
)
SCOPES = ("all", "running", "failed")

MAX_PROMPT_CHARS = 8000
MAX_NAME_CHARS = 120
MAX_REPLY_CHARS = 600


@dataclass(frozen=True)
class Intent:
    action: str
    agent: str | None = None
    project: str | None = None
    session: str | None = None
    list_index: int | None = None
    task_id: int | None = None
    prompt: str | None = None
    continues: bool = False
    path: str | None = None
    name: str | None = None
    scope: str | None = None
    reply: str | None = None


INTENT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action"],
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "agent": {"type": ["string", "null"]},
        "project": {"type": ["string", "null"]},
        "session": {"type": ["string", "null"]},
        "list_index": {"type": ["integer", "null"]},
        "task_id": {"type": ["integer", "null"]},
        "prompt": {"type": ["string", "null"]},
        "continues": {"type": ["boolean", "null"]},
        "path": {"type": ["string", "null"]},
        "name": {"type": ["string", "null"]},
        "scope": {"type": ["string", "null"], "enum": [*SCOPES, None]},
        "reply": {"type": ["string", "null"]},
    },
}


def _text(value, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def _integer(value, minimum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def validate(raw: object, known_agents: list[str]) -> Intent | None:
    """Build an Intent from untrusted model output, or None if it is unusable."""
    if not isinstance(raw, dict) or raw.get("action") not in ACTIONS:
        return None
    agent = _text(raw.get("agent"), MAX_NAME_CHARS)
    if agent:
        agent = agent.lower()
        if agent not in known_agents:
            agent = None  # never pass through an agent that is not installed
    scope = raw.get("scope") if raw.get("scope") in SCOPES else None
    return Intent(
        action=raw["action"],
        agent=agent,
        project=_text(raw.get("project"), MAX_NAME_CHARS),
        session=_text(raw.get("session"), MAX_NAME_CHARS),
        list_index=_integer(raw.get("list_index"), 1),
        task_id=_integer(raw.get("task_id"), 1),
        prompt=_text(raw.get("prompt"), MAX_PROMPT_CHARS),
        continues=raw.get("continues") is True,
        path=_text(raw.get("path"), 1024),
        name=_text(raw.get("name"), MAX_NAME_CHARS),
        scope=scope,
        reply=_text(raw.get("reply"), MAX_REPLY_CHARS),
    )


# ------------------------------------------------------------ the prompt


def build_system_prompt(snapshot: dict) -> str:
    """Instructions plus the live facts the model needs to resolve references."""
    lines = [
        "You are the intent resolver for a personal agent orchestrator controlled over Telegram.",
        "Read the user's message and return exactly one structured action. You never run anything yourself.",
        "",
        "Actions:",
        "- delegate: the user wants an agent to do work. Put the work in `prompt`, in the user's own words:",
        "  keep their wording and details, drop only the routing phrases (\"ask Claude to\", \"in Zerp\").",
        "  Never invent steps, requirements or detail the user did not give.",
        "  Set `agent` only if the user named one. Set `project` or `session` only if the user named or clearly",
        "  pointed at one. Set `continues` to true when the message builds on earlier work: \"continue\", \"also …\",",
        "  \"finish the rest\", \"the remaining work\", \"keep going\", \"fix whatever is failing\" right after a task about",
        "  it, or any follow-up to the current task. Set it to false for a new, unrelated piece of work (\"start",
        "  another task …\", a different topic). For a bare \"continue where we stopped\" leave `prompt` null.",
        "  If they ask to start work but do not say what the work is (\"start another task in IngestLMS\"), still",
        "  return delegate with what they did give and `prompt` null — the orchestrator asks for the rest.",
        "  When the agent is shell, `prompt` must be the exact command line to run and nothing else",
        "  (\"use the shell to list files with ls -la\" → prompt \"ls -la\").",
        "- list_sessions: wants to see sessions. scope=running for \"which are still running / active\".",
        "- session_details: asks about one specific session.",
        "- status: asks what is happening, what is running, progress, whether an agent is still working, or",
        "  whether anything failed (scope=failed). Set `project` if they ask about one project.",
        "- task_result: wants the outcome or output of a task (\"what did it say\", \"did it finish\", \"show the result\").",
        "- history: wants recent or past tasks.",
        "- list_processes: wants the agent programs running on the machine.",
        "- stop: wants to stop, cancel or kill a task. If they point at it by project (\"stop the one working on",
        "  Zerp\") set `project`; by session set `session`; by number set `task_id`.",
        "- switch: wants later messages to refer to a different project, session or agent, without giving work",
        "  yet (\"switch to IngestLMS\", \"let's work on preserve\", \"use Codex from now on\").",
        "- correct: says the assistant's last action was wrong and names the right project, session or agent",
        "  (\"no, I meant IngestLMS\", \"wrong project — preserve\", \"not Claude, use OpenCode\"). Set only what",
        "  they corrected. Use delegate, not correct, when they give new work.",
        "- register_session: wants to add/save/register an existing agent session. Set `name` if they gave one,",
        "  `agent` if they named one (\"register this OpenCode session\" → agent opencode), `path` if given.",
        "- register_project: wants to add a project folder. `name` and `path` if given.",
        "- list_agents / list_projects / help: asks for those.",
        "- templates: wants to see saved reusable task templates.",
        "- schedules: wants to see recurring scheduled tasks (active or all).",
        "- retry: wants to retry tasks that have failed. scope=failed for \"retry the failed tasks\".",
        "- chat: greeting, thanks, or a question the orchestrator cannot answer. Put a short friendly `reply`.",
        "- clarify: you cannot tell what they want. Put one short question in `reply`.",
        "",
        "Resolving references:",
        "- \"the second one\", \"number 3\", \"the first\" refer to the numbered list last shown: set `list_index`.",
        "- \"#12\" or \"task 12\" is a task id: set `task_id`.",
        "- Use names exactly as listed below when the user clearly means one of them; otherwise copy what they said.",
        "- Do not fill `project`, `session` or `agent` from the context below just because they are current —",
        "  only when the user's message refers to them. The orchestrator applies context itself.",
        "- If a pending question is shown and the message answers it, return the action that completes it.",
        "",
        f"Agents available: {', '.join(snapshot.get('agents', [])) or 'none'}",
    ]
    projects = snapshot.get("projects") or []
    lines.append("Projects: " + (", ".join(projects) if projects else "none registered yet"))
    sessions = snapshot.get("sessions") or []
    if sessions:
        lines.append("Sessions:")
        lines += [f"- {s['name']} (agent {s['agent']}, {'busy' if s['busy'] else 'idle'})" for s in sessions]
    else:
        lines.append("Sessions: none yet")
    context = snapshot.get("context") or {}
    if context:
        lines.append("Current conversation context: " + json.dumps(context, ensure_ascii=False))
    listing = snapshot.get("listing")
    if listing:
        lines.append(f"Numbered list last shown ({listing['kind']}):")
        lines += [f"{i}. {label}" for i, label in enumerate(listing["labels"], start=1)]
    pending = snapshot.get("pending")
    if pending:
        lines.append(f"Pending question the assistant just asked: {pending}")
    return "\n".join(lines)


# -------------------------------------------------------------- resolvers


class ClaudeCliResolver:
    """Interpret messages with the local `claude` CLI: no tools, schema-checked output."""

    def __init__(self, known_agents: list[str], model: str | None = None, timeout: int | None = None):
        self.known_agents = known_agents
        self.model: str = model or os.getenv("INTENT_MODEL") or "sonnet"
        self.effort: str = os.getenv("INTENT_EFFORT") or "low"
        self.timeout = timeout or int(os.getenv("INTENT_TIMEOUT", "30"))

    @staticmethod
    def available() -> bool:
        return shutil.which("claude") is not None

    def resolve(self, text: str, snapshot: dict) -> Intent | None:
        cmd = [
            "claude", "-p",
            "--model", self.model,
            "--effort", self.effort,
            "--output-format", "json",
            "--json-schema", json.dumps(INTENT_SCHEMA),
            "--tools", "",                  # interpretation only: nothing can be executed
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
            "--system-prompt", build_system_prompt(snapshot),
            "--", text,
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, cwd=os.path.expanduser("~"))
            envelope = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if not isinstance(envelope, dict) or envelope.get("is_error"):
            return None
        return validate(envelope.get("structured_output"), self.known_agents)


class RuleResolver:
    """Deterministic fallback for when the language model is unavailable.

    Deliberately narrow: it recognises only unmistakable requests and returns
    None for everything else, so the bot offers buttons instead of guessing.
    """

    _SIMPLE = (
        (r"\b(sessions?)\b", "list_sessions"),
        (r"\b(what'?s|what is|anything)\b.*\b(running|happening|going on)\b|\b(status|progress)\b", "status"),
        (r"\bprocess(es)?\b", "list_processes"),
        (r"\bagents?\b\??$", "list_agents"),
        (r"\bprojects?\b\??$", "list_projects"),
        (r"^\s*(help|\?)\s*$", "help"),
        (r"\b(history|recent tasks)\b", "history"),
    )

    QUICK_MAX_WORDS = 4

    def __init__(self, known_agents: list[str]):
        self.known_agents = known_agents

    def quick(self, text: str) -> Intent | None:
        """Instant answer for very short, read-only requests ("sessions", "what's running?").

        Skips the multi-second model call where a wrong guess costs nothing: these
        intents only display information. Anything that could start, stop or
        change work always goes through full interpretation.
        """
        lowered = text.lower().strip()
        if len(lowered.split()) > self.QUICK_MAX_WORDS:
            return None
        for pattern, action in self._SIMPLE:
            if re.search(pattern, lowered):
                return Intent(action, scope="running" if action == "list_sessions" and "running" in lowered else None)
        return None

    def resolve(self, text: str, snapshot: dict) -> Intent | None:
        lowered = text.lower().strip()
        stop = re.match(r"^(stop|cancel|kill)\b(?:.*?#?(\d+))?", lowered)
        if stop:
            return Intent("stop", task_id=int(stop.group(2)) if stop.group(2) else None)
        delegate = re.match(r"^(?:ask|tell|let|use|have)\s+(\w+)\s+(?:to\s+)?(.+)$", text.strip(), re.I | re.S)
        if delegate and delegate.group(1).lower() in self.known_agents:
            return Intent("delegate", agent=delegate.group(1).lower(), prompt=delegate.group(2).strip())
        if re.match(r"^(continue|keep going|carry on)\b", lowered):
            return Intent("delegate", continues=True)
        if len(lowered.split()) <= 8:
            for pattern, action in self._SIMPLE:
                if re.search(pattern, lowered):
                    scope = "running" if action == "list_sessions" and "running" in lowered else None
                    return Intent(action, scope=scope)
        return None
