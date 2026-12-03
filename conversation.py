"""The conversation engine behind the Telegram bot.

Transport-free: text or a button press goes in, a list of replies comes out.
It resolves what the user means (via intents.py), fills the gaps from context,
asks when it cannot be sure, and hands real work to db/service. It never runs
an agent itself and never reports a state it did not read from the database.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone

import agents as agent_registry
import attachments
import bot_views as views
import chat_store
import db
import service
from bot_views import esc
from intents import Intent

CONTEXT_FRESH_SECONDS = 6 * 3600      # after this, context is no longer applied silently
PENDING_TTL_SECONDS = 15 * 60
DEFAULT_CONTINUE_PROMPT = "Continue where you left off and finish the remaining work."
LIST_LIMIT = 8
# Literal agents run the text as-is. They are never picked from context, and a
# request made in plain language is confirmed first.
LITERAL_AGENTS = service.LITERAL_AGENTS
LISTING_FRESH_SECONDS = 30 * 60
DEFAULT_REGISTER_AGENT = "opencode"
IMAGES_TTL_SECONDS = PENDING_TTL_SECONDS   # images sent without a task are held this long for the next one


@dataclass
class Button:
    label: str
    data: str = ""
    url: str | None = None      # a link button (opens the dashboard) instead of a callback


@dataclass
class Reply:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    track_task: int | None = None   # link the sent message to this task for live updates


class Conversation:
    def __init__(self, resolver, fallback=None, agent_names: list[str] | None = None):
        self.resolver = resolver
        self.fallback = fallback
        self.agents = agent_names if agent_names is not None else agent_registry.list_adapters()

    # ------------------------------------------------------------ entry

    def handle_text(self, chat_id: str, text: str) -> list[Reply]:
        text = (text or "").strip()
        if not text:
            return []
        ctx = chat_store.load_context(chat_id)
        pending = self._pending(ctx)
        try:
            if pending and pending.get("need") == "path" and _looks_like_path(text):
                return self._answer_path(chat_id, ctx, pending, text)
            intent = self._resolve(text, ctx, pending)
            if intent is None:
                if pending and pending["kind"] == "delegate" and pending.get("need") == "prompt":
                    # The model is unavailable, but we explicitly asked for the task text.
                    return self._advance_delegate(chat_id, ctx, {**pending["draft"], "prompt": text})
                return self._menu(chat_id, "I didn’t catch that. What would you like to do?")
            return self._dispatch(chat_id, ctx, intent, pending, text)
        finally:
            ctx["touched"] = time.time()
            chat_store.save_context(chat_id, ctx)

    def handle_callback(self, chat_id: str, ref_id: str) -> list[Reply]:
        payload = chat_store.take_ref(chat_id, ref_id)
        if payload is None:
            return [Reply("That button has already been used or has expired. Ask me again and I’ll bring it back.")]
        ctx = chat_store.load_context(chat_id)
        try:
            return self._press(chat_id, ctx, payload)
        finally:
            ctx["touched"] = time.time()
            chat_store.save_context(chat_id, ctx)

    def handle_images(self, chat_id: str, attachment_ids: list[str], caption: str = "") -> list[Reply]:
        """Images arrived. With a caption they go with that request; without one they wait for the next task."""
        dropped = self.hold_images(chat_id, attachment_ids)
        notes = [Reply(f"A task takes at most {attachments.MAX_IMAGES_PER_TASK} images, so I left out the last {dropped}.")] if dropped else []
        if caption.strip():
            return [*notes, *self.handle_text(chat_id, caption)]
        held = len(self._held_images(chat_store.load_context(chat_id)))
        text = (f"📎 {views.image_count(held)} ready. Tell me what the agent should do with "
                f"{'it' if held == 1 else 'them'} — {'it goes' if held == 1 else 'they go'} with your next task.")
        return [*notes, Reply(text, [[self._btn(chat_id, "Discard", do="forget")]])]

    def hold_images(self, chat_id: str, attachment_ids: list[str]) -> int:
        """Keep stored images for this chat's next task. Returns how many did not fit."""
        ctx = chat_store.load_context(chat_id)
        held = [*self._held_images(ctx), *attachment_ids]
        ctx["images"] = {"ids": held[:attachments.MAX_IMAGES_PER_TASK], "at": time.time()}
        chat_store.save_context(chat_id, ctx)
        return max(0, len(held) - attachments.MAX_IMAGES_PER_TASK)

    @staticmethod
    def _held_images(ctx: dict) -> list[str]:
        held = ctx.get("images")
        if held and time.time() - held.get("at", 0) < IMAGES_TTL_SECONDS:
            return list(held.get("ids") or [])
        ctx.pop("images", None)
        return []

    def queue_explicit(self, chat_id: str, agent: str, command: str, session_id: str | None, working_dir: str | None) -> list[Reply]:
        """The /task command: everything is spelled out, so nothing is inferred."""
        ctx = chat_store.load_context(chat_id)
        try:
            return self._queue(chat_id, ctx, agent=agent, prompt=command, session_name=session_id,
                               working_dir=working_dir, previous=None)
        finally:
            ctx["touched"] = time.time()
            chat_store.save_context(chat_id, ctx)

    def run_intent(self, chat_id: str, intent: Intent) -> list[Reply]:
        """Run an already-structured intent (slash commands use this — no interpretation needed)."""
        ctx = chat_store.load_context(chat_id)
        try:
            return self._dispatch(chat_id, ctx, intent, self._pending(ctx), "")
        finally:
            ctx["touched"] = time.time()
            chat_store.save_context(chat_id, ctx)

    # -------------------------------------------------------- resolving

    def _resolve(self, text: str, ctx: dict, pending: dict | None) -> Intent | None:
        quick = getattr(self.fallback, "quick", None)
        if quick and not pending:
            intent = quick(text)
            if intent is not None:
                return intent
        snapshot = self._snapshot(ctx, pending)
        intent = None
        if self.resolver is not None:
            intent = self.resolver.resolve(text, snapshot)
        if intent is None and self.fallback is not None:
            intent = self.fallback.resolve(text, snapshot)
        return intent

    def _snapshot(self, ctx: dict, pending: dict | None) -> dict:
        context = {}
        if _fresh(ctx):
            for key in ("session", "agent", "project"):
                if ctx.get(key):
                    context[key] = ctx[key]
            last = db.get_task_by_id(ctx["last_task_id"]) if ctx.get("last_task_id") else None
            if last:
                context["last_task"] = {"id": last["id"], "title": views.title(last, 80), "state": service.task_state(last)}
        listing = _listing(ctx) or None
        return {
            "agents": self.agents,
            "projects": [p["name"] for p in chat_store.list_projects()],
            "sessions": [{"name": s["session_id"], "agent": s["agent"], "busy": bool(s["running"])}
                         for s in db.get_session_summaries()[:20]],
            "context": context,
            "listing": {"kind": listing["kind"], "labels": listing["labels"]} if listing else None,
            "pending": pending.get("question") if pending else None,
        }

    @staticmethod
    def _pending(ctx: dict) -> dict | None:
        pending = ctx.get("pending")
        if pending and time.time() - pending.get("at", 0) < PENDING_TTL_SECONDS:
            return pending
        ctx.pop("pending", None)
        return None

    def _dispatch(self, chat_id: str, ctx: dict, intent: Intent, pending: dict | None, text: str) -> list[Reply]:
        if intent.action == "delegate":
            awaiting = pending.get("need") if pending and pending["kind"] == "delegate" else None
            draft = dict(pending["draft"]) if pending and pending["kind"] == "delegate" else {}
            if intent.prompt and draft.get("prompt") and awaiting != "prompt":
                draft = {}                      # a new request, not an answer to the open question
            if intent.project or intent.list_index:
                draft.pop("session", None)      # a newly named target replaces the old one
                draft.pop("new_session", None)
            if intent.session:
                draft.pop("project", None)
                draft.pop("new_session", None)
            draft.pop("confirmed", None)
            for key in ("agent", "project", "session", "prompt", "list_index"):
                if getattr(intent, key) is not None:
                    draft[key] = getattr(intent, key)
            if intent.continues:
                draft["continues"] = True
            if awaiting == "prompt" and not draft.get("prompt") and not draft.get("continues"):
                draft["prompt"] = text
            return self._advance_delegate(chat_id, ctx, draft, user_text=text)

        if intent.action in ("register_session", "register_project") and pending and pending["kind"] == "register":
            pass  # keep the pending registration: the handler merges it
        else:
            ctx.pop("pending", None)  # the user moved on to something else

        handlers = {
            "list_sessions": lambda: self._list_sessions(chat_id, ctx, intent.scope),
            "session_details": lambda: self._session_details(chat_id, ctx, intent),
            "status": lambda: self._status(chat_id, ctx, intent.scope, intent.project),
            "switch": lambda: self._switch(chat_id, ctx, intent),
            "correct": lambda: self._correct(chat_id, ctx, intent),
            "task_result": lambda: self._task_result(chat_id, ctx, intent),
            "history": lambda: self._history(chat_id, ctx, intent),
            "list_processes": lambda: self._processes(chat_id, ctx),
            "stop": lambda: self._stop_ask(chat_id, ctx, intent),
            "register_session": lambda: self._register(chat_id, ctx, intent, pending),
            "register_project": lambda: self._register_project(chat_id, ctx, intent),
            "list_agents": lambda: self._list_agents(chat_id),
            "list_projects": lambda: self._list_projects(chat_id, ctx),
            "templates": lambda: self._templates(chat_id, ctx),
            "schedules": lambda: self._schedules(chat_id, ctx),
            "retry": lambda: self._retry_failed(chat_id, ctx),
            "help": lambda: [Reply(views.HELP_TEXT)],
            "chat": lambda: [Reply(esc(intent.reply or "I’m here. Tell me what you’d like an agent to do, or ask what’s running."))],
            "clarify": lambda: self._menu(chat_id, esc(intent.reply or "Could you say a bit more about what you need?")),
        }
        return handlers[intent.action]()

    # ---------------------------------------------------------- buttons

    def _btn(self, chat_id: str, label: str, **payload) -> Button:
        return Button(label, "r:" + chat_store.put_ref(chat_id, payload))

    def _menu(self, chat_id: str, text: str) -> list[Reply]:
        return [Reply(text, [
            [self._btn(chat_id, "What’s running", do="status"), self._btn(chat_id, "Sessions", do="sessions")],
            [self._btn(chat_id, "Projects", do="projects"), self._btn(chat_id, "How to talk to me", do="help")],
        ])]

    def _press(self, chat_id: str, ctx: dict, payload: dict) -> list[Reply]:
        do = payload.get("do")
        if do == "fill":
            pending = self._pending(ctx)
            if not pending or pending["kind"] != "delegate" or pending.get("nonce") != payload.get("nonce"):
                return [Reply("That question is no longer open. Tell me again what you’d like done.")]
            draft = {**pending["draft"], payload["field"]: payload["value"]}
            return self._advance_delegate(chat_id, ctx, draft)
        if do == "session":
            return self._session_card(chat_id, ctx, payload["name"])
        if do == "continue":
            return self._continue_prompt(chat_id, ctx, payload["session"])
        if do == "result":
            return self._show_result(chat_id, ctx, payload["task"], payload.get("page", 1))
        if do == "retry":
            return self._retry(chat_id, ctx, payload["task"])
        if do == "redo":
            return self._redo(chat_id, ctx, payload)
        if do == "retry":
            task_id = payload["task"]
            task = db.get_task_by_id(task_id)
            if not task or service.task_state(task) not in ("failed", "cancelled"):
                return [Reply(f"Task #{task_id} can’t be retried right now.")]
            if not db.reset_task_for_retry(task_id):
                return [Reply(f"Task #{task_id} couldn’t be retried.")]
            chat_store.set_watch(task_id, "queued", chat_id=chat_id)
            return [Reply(f"🔁 Retrying #{task_id}.")]
        if do == "task":
            return self._task_card(chat_id, ctx, payload["task"])
        if do == "stop_ask":
            return self._confirm_stop(chat_id, payload["task"])
        if do == "stop":
            return self._stop(chat_id, ctx, payload["task"])
        if do == "keep":
            return [Reply("OK — left it running.")]
        if do == "status":
            return self._status(chat_id, ctx, None, None)
        if do == "sessions":
            return self._list_sessions(chat_id, ctx, None)
        if do == "projects":
            return self._list_projects(chat_id, ctx)
        if do == "help":
            return [Reply(views.HELP_TEXT)]
        if do == "history":
            return self._history(chat_id, ctx, Intent("history", session=payload.get("session")))
        if do == "regproc":
            ctx["pending"] = {"kind": "register", "agent": payload["agent"], "path": payload.get("cwd"),
                              "question": "What should this session be called?", "at": time.time()}
            suggestion = os.path.basename(payload.get("cwd") or "") or None
            buttons = [[self._btn(chat_id, f"Call it “{suggestion}”", do="regname", name=suggestion,
                                  agent=payload["agent"], cwd=payload.get("cwd"))]] if suggestion else []
            return [Reply("What should I call this session? Send a name" + (", or use the folder name." if suggestion else "."), buttons)]
        if do == "regname":
            return self._register(chat_id, ctx, Intent("register_session", name=payload["name"],
                                                       agent=payload.get("agent"), path=payload.get("cwd")), None)
        if do == "forget":
            ctx.pop("pending", None)
            ctx.pop("images", None)
            return [Reply("No problem — dropped it.")]
        if do == "template":
            return self._run_template_by_name(chat_id, payload["name"])
        if do == "schedule":
            return self._toggle_schedule(chat_id, payload["name"])
        return [Reply("I don’t know that button any more. Ask me again.")]

    # --------------------------------------------------------- delegate

    def _ask(self, chat_id: str, ctx: dict, draft: dict, need: str, question: str,
             buttons: list[list[tuple[str, dict]]], html: bool = False) -> list[Reply]:
        """Ask one question about the task being put together.

        Buttons are (label, {field, value}) pairs bound to this exact question,
        so an old button can never answer a newer one.
        """
        nonce = secrets.token_hex(4)
        ctx["pending"] = {"kind": "delegate", "draft": draft, "need": need, "question": views_plain(question) if html else question,
                          "at": time.time(), "nonce": nonce}
        rows = [[self._btn(chat_id, label, do="fill", nonce=nonce, once=payload.get("field") == "confirmed", **payload)
                 for label, payload in row] for row in buttons]
        return [Reply(question if html else esc(question), [*rows, [self._btn(chat_id, "Never mind", do="forget")]])]

    @staticmethod
    def _choices(field_name: str, values: list[str], labels: list[str] | None = None) -> list[list[tuple[str, dict]]]:
        labels = labels or values
        buttons = [(label, {"field": field_name, "value": value}) for value, label in zip(values, labels, strict=True)]
        return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]

    def _advance_delegate(self, chat_id: str, ctx: dict, draft: dict, user_text: str = "") -> list[Reply]:
        """Fill in agent, project, session and prompt; ask for whatever is missing; queue when complete."""
        draft = {k: v for k, v in draft.items() if v is not None}
        sessions = db.get_session_summaries()
        session = None
        working_dir = None
        project = None
        new_session_name = None

        # "the second one" → an item of the list we last showed
        if draft.get("list_index") and not draft.get("session") and not draft.get("project"):
            listing = _listing(ctx)
            index = draft.pop("list_index") - 1
            if listing.get("kind") in ("sessions", "projects") and 0 <= index < len(listing["items"]):
                draft["session" if listing["kind"] == "sessions" else "project"] = listing["items"][index]
            else:
                return self._ask(chat_id, ctx, draft, "project", "I’m not sure which one you mean. Which project is this for?",
                                 self._project_buttons())
        draft.pop("list_index", None)

        if draft.get("session"):
            all_names = [s["session_id"] for s in sessions]
            exact = chat_store.exact_name(draft["session"], all_names)
            lookalikes = chat_store.match_names(draft["session"], all_names)
            if exact:
                session = next(s for s in sessions if s["session_id"] == exact)
            elif not draft.get("project") and chat_store.exact_name(draft["session"], [p["name"] for p in chat_store.list_projects()]):
                draft["project"] = draft.pop("session")       # they named a project, not a session
            elif lookalikes:
                said = draft.pop("session")
                # Work is never routed to a name that only resembles what was said.
                return self._ask(chat_id, ctx, draft, "session", f"I don’t have a session called “{said}”. Did you mean one of these?",
                                 [*self._choices("session", lookalikes),
                                  [(f"New session “{chat_store.slugify(said)[:24]}”", {"field": "new_session", "value": said})]])
            else:
                new_session_name = chat_store.slugify(draft["session"])
        if draft.get("new_session") and not session:
            new_session_name = chat_store.slugify(draft["new_session"])

        if session:
            if chat_store.is_usable_dir(session.get("working_dir")):
                working_dir = os.path.normpath(session["working_dir"])
                project = chat_store.project_for_dir(working_dir)

        if draft.get("project") and not working_dir:
            projects = chat_store.list_projects()
            exact = chat_store.exact_name(draft["project"], [p["name"] for p in projects])
            lookalikes = chat_store.match_names(draft["project"], [p["name"] for p in projects])
            if exact:
                project = next(p for p in projects if p["name"] == exact)
                working_dir = os.path.normpath(project["working_dir"])
            elif lookalikes:
                said = draft.pop("project")
                return self._ask(chat_id, ctx, draft, "project", f"I don’t have a project called “{said}”. Did you mean one of these?",
                                 self._choices("project", lookalikes))
            else:
                name = draft["project"]
                return self._ask(chat_id, ctx, draft, "path",
                                 f"I don’t have a project called “{name}” yet. Send me its folder path (for example /home/you/{chat_store.slugify(name)}) and I’ll remember it.", [])

        if not session and not working_dir:
            # Nothing was named: fall back to what we are working on, if that is recent.
            if not draft.get("_context_applied") and _fresh(ctx) and (ctx.get("session") or ctx.get("project")):
                key = "session" if ctx.get("session") and not new_session_name else "project"
                if ctx.get(key):
                    return self._advance_delegate(chat_id, ctx, {**draft, key: ctx[key], "_context_applied": True})
            if draft.get("agent") not in LITERAL_AGENTS:      # a coding agent must be told where to work
                if not chat_store.list_projects():
                    return self._ask(chat_id, ctx, draft, "path",
                                     "Which folder should the agent work in? Send me the project’s path and I’ll remember it.", [])
                return self._ask(chat_id, ctx, draft, "project", "Which project is this for?", self._project_buttons())

        if session and not working_dir and (draft.get("agent") or session.get("agent")) not in LITERAL_AGENTS:
            return self._ask(chat_id, ctx, draft, "project",
                             f"Session “{session['session_id']}” has no folder on record. Which project does it belong to?",
                             self._project_buttons())

        session_name = session["session_id"] if session else new_session_name
        if not session_name and working_dir:
            in_project = [s for s in sessions if s.get("working_dir") and os.path.normpath(s["working_dir"]) == working_dir]
            if in_project:
                session = in_project[0]                       # most recent session in that project
                session_name = session["session_id"]
            elif project:
                session_name = chat_store.slugify(project["name"])

        agent = draft.get("agent")
        inheritable = [a for a in self.agents if a not in LITERAL_AGENTS]
        if not agent and _fresh(ctx) and ctx.get("agent_pinned") in inheritable:
            agent = ctx["agent_pinned"]      # "use Codex from now on" outranks a session's usual agent
        if not agent and session and session.get("agent") in inheritable:
            agent = session["agent"]
        if not agent and project and project.get("default_agent") in inheritable:
            agent = project["default_agent"]
        if not agent and _fresh(ctx) and ctx.get("agent") in inheritable:
            agent = ctx["agent"]
        if not agent:
            names = inheritable or list(self.agents)
            return self._ask(chat_id, ctx, draft, "agent", "Which agent should do this?",
                             self._choices("agent", names, [views.agent_name(a) for a in names]))
        if agent not in self.agents:
            return [Reply(f"{esc(views.agent_name(agent))} isn’t available on this machine. Available: {esc(', '.join(self.agents))}.")]

        prompt = draft.get("prompt") or (DEFAULT_CONTINUE_PROMPT if draft.get("continues") else None)
        if not prompt:
            where = f" in {project['name']}" if project else ""
            return self._ask(chat_id, ctx, {**draft, "agent": agent}, "prompt",
                             f"What should {views.agent_name(agent)} do{where}?",
                             [[("Continue where it stopped", {"field": "continues", "value": True})]] if session and agent not in LITERAL_AGENTS else [])

        if agent in LITERAL_AGENTS and not draft.get("confirmed") and prompt.strip() != user_text.strip():
            # This text will be executed exactly as written. Show it and wait for a yes.
            place = f"in <code>{esc(working_dir)}</code>" if working_dir else "in the orchestrator’s own folder"
            question = f"Run this with {esc(views.agent_name(agent))} {place}?\n\n<pre>{esc(prompt)}</pre>"
            return self._ask(chat_id, ctx, {**draft, "agent": agent, "prompt": prompt}, "confirm", question,
                             [[("▶ Run it", {"field": "confirmed", "value": True})]], html=True)

        continues = bool(draft.get("continues")) and agent not in LITERAL_AGENTS   # a command line has nothing to "continue"
        previous = self._latest_task(session_name) if continues and session_name else None
        return self._queue(chat_id, ctx, agent=agent, prompt=prompt, session_name=session_name,
                           working_dir=working_dir, previous=previous, project=project,
                           continues=continues and previous is not None, attachment_ids=draft.get("images"))

    def _project_buttons(self) -> list[list[tuple[str, dict]]]:
        return self._choices("project", [p["name"] for p in chat_store.list_projects()][:LIST_LIMIT])

    @staticmethod
    def _latest_task(session_name: str | None) -> dict | None:
        if not session_name:
            return None
        return next((t for t in db.get_tasks(30, session_id=session_name) if t["status"] != "registered"), None)

    def _queue(self, chat_id: str, ctx: dict, *, agent: str, prompt: str, session_name: str | None,
               working_dir: str | None, previous: dict | None, project: dict | None = None,
               continues: bool = False, lead: str | None = None,
               attachment_ids: list[str] | None = None) -> list[Reply]:
        """Queue the task. attachment_ids=None means "whatever images this chat is holding"."""
        ok, error = agent_registry._validate_working_dir(working_dir)
        if not ok:
            return [Reply(f"I can’t run that: {esc(error)}. Nothing was queued.")]

        from_chat = attachment_ids is None
        images = self._held_images(ctx) if attachment_ids is None else attachment_ids
        if images and not agent_registry.accepts_images(agent):
            # Never dropped silently: they stay held for a task that can use them.
            lead = "\n\n".join(filter(None, [lead, f"📎 {esc(views.agent_name(agent))} can’t take images, so "
                                               f"{'I kept yours' if from_chat else 'they were left out'}."]))
            images = []
        ahead = len(db.get_tasks(200, active_only=True))
        try:
            task_id = db.add_task(prompt, agent=agent, session_id=session_name, working_dir=working_dir,
                                  parent_task_id=previous["id"] if previous else None, continues=continues,
                                  attachment_ids=images)
        except db.UnknownAttachmentError:
            ctx.pop("images", None)
            return [Reply("Those images are no longer available — send them again with your request. Nothing was queued.")]
        if images and from_chat:
            ctx.pop("images", None)
        task = db.get_task_by_id(task_id)

        if project is None:
            project = chat_store.project_for_dir(working_dir)
        ctx.pop("pending", None)
        if ctx.get("agent_pinned") and ctx["agent_pinned"] != agent:
            ctx.pop("agent_pinned")          # the user named a different agent since
        ctx.update({"agent": agent, "last_task_id": task_id})
        ctx["session"] = session_name
        ctx["project"] = project["name"] if project else None

        plan_note = None
        if continues and previous is not None:
            # A forecast, worded as one. The card states what really happened once it runs.
            who = views.agent_name(agent)
            if service.resumable_session(session_name, agent, working_dir):
                plan_note = f"↩️ {who} will try to resume its own earlier conversation in this session; I’ll confirm when it runs."
            else:
                plan_note = (f"🆕 This will be a fresh {who} run, with the request and result of "
                             f"#{previous['id']} attached as context.")
            if service.is_active(previous):
                plan_note += f" It waits for #{previous['id']} to finish first."

        chat_store.set_watch(task_id, "queued", chat_id=chat_id)
        text = views.task_card(task, project["name"] if project else None, ahead=ahead,
                               worker_alive=service.worker_seems_alive(), plan_note=plan_note)
        if lead:
            text = f"{lead}\n\n{text}"
        row = [self._btn(chat_id, "Cancel", do="stop_ask", task=task_id)]
        link = self._dashboard_button(f"/task/{task_id}")
        if link:
            row.append(link)
        return [Reply(text, [row], track_task=task_id)]

    @staticmethod
    def _dashboard_button(path: str) -> Button | None:
        """A link to the dashboard, when DASHBOARD_URL says where it can be reached from the phone."""
        base = os.getenv("DASHBOARD_URL", "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            return None
        return Button("Open in dashboard ↗", url=base + path)

    def _answer_path(self, chat_id: str, ctx: dict, pending: dict, text: str) -> list[Reply]:
        path = os.path.normpath(os.path.expanduser(text.strip()))
        ok, error = agent_registry._validate_working_dir(path)
        if not ok:
            pending["at"] = time.time()
            return [Reply(f"{esc(error)}. Check the path and send it again.", [[self._btn(chat_id, "Never mind", do="forget")]])]
        if pending["kind"] == "register_project":
            name = pending["name"]
            chat_store.save_project(name, path)
            ctx.pop("pending", None)
            ctx["project"] = name
            return [Reply(f"📁 Saved project <b>{esc(name)}</b>\n<code>{esc(path)}</code>\n\nTell me what you’d like done there.")]
        draft = dict(pending["draft"])
        name = draft.get("project") or os.path.basename(path)
        chat_store.save_project(name, path, draft.get("agent"))
        draft["project"] = name
        return self._advance_delegate(chat_id, ctx, draft)

    # ----------------------------------------------------------- views

    def _list_sessions(self, chat_id: str, ctx: dict, scope: str | None) -> list[Reply]:
        sessions = db.get_session_summaries()
        if scope == "running":
            sessions = [s for s in sessions if s["running"] or s["pending"]]
            if not sessions:
                return [Reply("No session has anything running or queued right now.", [[self._btn(chat_id, "Show all sessions", do="sessions")]])]
        if not sessions:
            return [Reply("You don’t have any sessions yet. Ask an agent to do something in a project and I’ll start one.")]
        shown = sessions[:LIST_LIMIT]
        ctx["listing"] = {"at": time.time(), "kind": "sessions", "items": [s["session_id"] for s in shown],
                          "labels": [s["session_id"] for s in shown]}
        lines = ["<b>Sessions</b>" + (" with work in progress" if scope == "running" else ""), ""]
        lines += [views.session_line(s, i) for i, s in enumerate(shown, start=1)]
        if len(sessions) > len(shown):
            lines += ["", f"<i>Showing the {len(shown)} most recent of {len(sessions)}.</i>"]
        lines += ["", "Tap one, or say e.g. “continue the second one”."]
        buttons = [self._btn(chat_id, f"{i}. {s['session_id'][:24]}", do="session", name=s["session_id"]) for i, s in enumerate(shown, start=1)]
        return [Reply("\n".join(lines), [buttons[i:i + 2] for i in range(0, len(buttons), 2)])]

    def _find_session(self, ctx: dict, intent: Intent) -> tuple[dict | None, list[str]]:
        sessions = db.get_session_summaries()
        reference = intent.session
        listing = _listing(ctx)
        if not reference and intent.list_index and listing.get("kind") == "sessions" and intent.list_index <= len(listing["items"]):
            reference = listing["items"][intent.list_index - 1]
        if not reference and _fresh(ctx):
            reference = ctx.get("session")
        if not reference:
            return None, []
        names = chat_store.match_names(reference, [s["session_id"] for s in sessions])
        if len(names) == 1:
            return next(s for s in sessions if s["session_id"] == names[0]), names
        return None, names

    def _session_details(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        session, names = self._find_session(ctx, intent)
        if session:
            return self._session_card(chat_id, ctx, session["session_id"])
        if names:
            buttons = [self._btn(chat_id, n[:28], do="session", name=n) for n in names]
            return [Reply("Which session do you mean?", [buttons[i:i + 2] for i in range(0, len(buttons), 2)])]
        return self._list_sessions(chat_id, ctx, None)

    def _session_card(self, chat_id: str, ctx: dict, name: str) -> list[Reply]:
        session = next((s for s in db.get_session_summaries() if s["session_id"] == name), None)
        if not session:
            return [Reply(f"Session “{esc(name)}” no longer exists.")]
        latest = self._latest_task(name)
        project = chat_store.project_for_dir(session.get("working_dir"))
        ctx["session"] = name
        ctx["project"] = project["name"] if project else None
        if session.get("agent") in self.agents:
            ctx["agent"] = session["agent"]
        rows = [[self._btn(chat_id, "▶ Continue", do="continue", session=name),
                 self._btn(chat_id, "Recent tasks", do="history", session=name)]]
        if latest:
            second = [self._btn(chat_id, "Latest result", do="result", task=latest["id"])]
            active = next((t for t in db.get_tasks(30, session_id=name) if service.is_active(t)), None)
            if active:
                second.append(self._btn(chat_id, "⏹ Stop", do="stop_ask", task=active["id"]))
            rows.append(second)
        link = self._dashboard_button("/sessions/" + urllib.parse.quote(name, safe=""))
        if link:
            rows.append([link])
        return [Reply(views.session_card(session, latest, project["name"] if project else None), rows)]

    def _continue_prompt(self, chat_id: str, ctx: dict, name: str) -> list[Reply]:
        session = next((s for s in db.get_session_summaries() if s["session_id"] == name), None)
        if not session:
            return [Reply(f"Session “{esc(name)}” no longer exists.")]
        ctx["session"] = name
        draft = {"session": name, "continues": True}
        agent = views.agent_name(session.get("agent"))
        busy = " It’s busy right now, so this will run after the current task." if session["running"] else ""
        question = f"What should {agent} do next in “{name}”?{busy} Send it as a message, or tap below."
        return self._ask(chat_id, ctx, draft, "prompt", question,
                         [[("Continue where it stopped", {"field": "prompt", "value": DEFAULT_CONTINUE_PROMPT})]])

    def _project_dir(self, reference: str | None) -> tuple[dict | None, list[Reply] | None]:
        """Resolve a named project for filtering. Returns (project, reply-if-unknown)."""
        if not reference:
            return None, None
        projects = chat_store.list_projects()
        exact = chat_store.exact_name(reference, [p["name"] for p in projects])
        if exact:
            return next(p for p in projects if p["name"] == exact), None
        known = ", ".join(p["name"] for p in projects) or "none yet"
        return None, [Reply(f"I don’t have a project called “{esc(reference)}”. Known projects: {esc(known)}.")]

    def _status(self, chat_id: str, ctx: dict, scope: str | None, project_ref: str | None = None) -> list[Reply]:
        project, unknown = self._project_dir(project_ref)
        if unknown:
            return unknown
        in_scope = (lambda t: True) if not project else (
            lambda t: t.get("working_dir") and os.path.normpath(t["working_dir"]) == os.path.normpath(project["working_dir"]))
        active = [t for t in reversed(db.get_tasks(50, active_only=True)) if in_scope(t)]   # oldest first = run order
        running = [t for t in active if t["status"] == "running"]
        queued = [t for t in active if t["status"] == "pending"]
        recent = [t for t in db.get_tasks(60) if in_scope(t) and not service.is_active(t) and t["status"] != "registered"]
        lines: list[str] = [f"<b>{esc(project['name'])}</b>", ""] if project else []
        rows: list[list[Button]] = []

        if scope == "failed":
            failed = [t for t in recent if service.task_state(t) == "failed"][:5]
            if not failed:
                return [Reply("Nothing has failed among the recent tasks. ✅")]
            ctx["listing"] = {"at": time.time(), "kind": "tasks", "items": [t["id"] for t in failed], "labels": [f"#{t['id']} {views.title(t, 50)}" for t in failed]}
            lines = ["<b>Recent failures</b>", "", *[views.task_line(t, i) + f"\n     {esc(t.get('error') or '')}" for i, t in enumerate(failed, start=1)]]
            rows = [[self._btn(chat_id, f"#{t['id']} result", do="result", task=t["id"]) for t in failed[:3]]]
            return [Reply("\n".join(lines), rows)]

        if running:
            lines.append("<b>Running now</b>")
            for task in running[:LIST_LIMIT]:
                took = views.run_time(task)
                alive = service.task_process_alive(task) if task.get("pid") else None
                note = "" if alive is not False else " — ⚠️ its process is no longer there"
                lines.append(f"⚡ <b>#{task['id']}</b> {esc(views.title(task, 70))}\n     {esc(views.agent_name(task['agent']))}"
                             + (f" · {esc(task['session_id'])}" if task.get("session_id") else "")
                             + (f" · running {took}" if took else "") + note)
                rows.append([self._btn(chat_id, f"⏹ Stop #{task['id']}", do="stop_ask", task=task["id"]),
                             self._btn(chat_id, f"Details #{task['id']}", do="task", task=task["id"])])
        else:
            lines.append("Nothing is running right now." if not project else "Nothing is running in this project right now.")
        if queued:
            lines += ["", f"<b>Queued ({len(queued)})</b>"]
            lines += [f"📥 <b>#{t['id']}</b> {esc(views.title(t, 70))} — {esc(views.agent_name(t['agent']))}" for t in queued[:5]]
            if not service.worker_seems_alive():
                lines.append("⚠️ No worker seems to be running on the machine, so queued tasks are waiting.")
        if recent:
            lines += ["", "<b>Recently finished</b>"]
            lines += [views.task_line(t) for t in recent[:3]]
            rows.append([self._btn(chat_id, f"#{t['id']} result", do="result", task=t["id"]) for t in recent[:3]])
        shown = [*running, *queued[:5], *recent[:3]]
        if shown:
            ctx["listing"] = {"at": time.time(), "kind": "tasks", "items": [t["id"] for t in shown], "labels": [f"#{t['id']} {views.title(t, 50)}" for t in shown]}
        return [Reply("\n".join(lines), rows)]

    def _target_task(self, ctx: dict, intent: Intent) -> dict | None:
        if intent.task_id:
            return db.get_task_by_id(intent.task_id)
        if intent.list_index:
            listing = _listing(ctx)
            if listing.get("kind") == "tasks" and intent.list_index <= len(listing["items"]):
                return db.get_task_by_id(listing["items"][intent.list_index - 1])
            return None      # "the second one" of a list that isn't tasks: never fall back to a guess
        if intent.session:
            session, _ = self._find_session(ctx, intent)
            return self._latest_task(session["session_id"]) if session else None
        if _fresh(ctx) and ctx.get("last_task_id"):
            task = db.get_task_by_id(ctx["last_task_id"])
            if task:
                return task
        if _fresh(ctx) and ctx.get("session"):
            return self._latest_task(ctx["session"])
        return None

    def _task_result(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        task = self._target_task(ctx, intent)
        if not task:
            if intent.task_id:
                return [Reply(f"I can’t find task #{intent.task_id}.")]
            return self._history(chat_id, ctx, Intent("history"), lead="Which task do you mean?")
        return self._show_result(chat_id, ctx, task["id"])

    def _show_result(self, chat_id: str, ctx: dict, task_id: int, page: int = 1) -> list[Reply]:
        task = db.get_task_by_id(task_id)
        if not task:
            return [Reply(f"Task #{task_id} no longer exists.")]
        ctx["last_task_id"] = task_id
        pages = views.result_pages(task)
        page = min(max(int(page), 1), pages)
        rows = []
        if page < pages:
            rows.append([self._btn(chat_id, f"Next part ({page + 1}/{pages}) ▸", do="result", task=task_id, page=page + 1)])
        rows += self._task_buttons(chat_id, task, viewing_result=True)
        return [Reply(views.result_message(task, page), rows)]

    def _task_card(self, chat_id: str, ctx: dict, task_id: int) -> list[Reply]:
        task = db.get_task_by_id(task_id)
        if not task:
            return [Reply(f"Task #{task_id} no longer exists.")]
        ctx["last_task_id"] = task_id
        project = chat_store.project_for_dir(task.get("working_dir"))
        return [Reply(views.task_card(task, project["name"] if project else None, worker_alive=service.worker_seems_alive()),
                      self._task_buttons(chat_id, task))]

    def _task_buttons(self, chat_id: str, task: dict, viewing_result: bool = False) -> list[list[Button]]:
        """The two or three actions that make sense for the task's current state — no more."""
        state = service.task_state(task)
        row = []
        if service.is_active(task):
            row.append(self._btn(chat_id, "⏹ Stop" if state == "running" else "Cancel", do="stop_ask", task=task["id"]))
        else:
            if state in ("failed", "cancelled"):
                row.append(self._btn(chat_id, "🔁 Retry", do="retry", task=task["id"], once=True))
            if not viewing_result and state in ("completed", "failed"):
                row.append(self._btn(chat_id, "Full result" if state == "completed" else "Full output", do="result", task=task["id"]))
            if task.get("session_id"):
                row.append(self._btn(chat_id, "▶ Continue", do="continue", session=task["session_id"]))
        link = self._dashboard_button(f"/task/{task['id']}")
        rows = [row] if row else []
        return [*rows, [link]] if link else rows

    def _retry(self, chat_id: str, ctx: dict, task_id: int) -> list[Reply]:
        task = db.get_task_by_id(task_id)
        if not task:
            return [Reply(f"Task #{task_id} no longer exists.")]
        if service.is_active(task):
            return [Reply(f"Task #{task_id} is active again already.")]
        previous = db.get_task_by_id(task["parent_task_id"]) if task.get("parent_task_id") else None
        return self._queue(chat_id, ctx, agent=task["agent"], prompt=task["command"], session_name=task.get("session_id"),
                           working_dir=task.get("working_dir"), previous=previous,
                           continues=bool(task.get("continues")) and previous is not None, lead=f"🔁 Retrying #{task_id}.",
                           attachment_ids=[a["id"] for a in db.get_task_attachments(task_id)])

    def finished_buttons(self, chat_id: str, task: dict) -> list[list[Button]]:
        """Buttons under a completion notice (used by the task watcher)."""
        return self._task_buttons(chat_id, task)

    def _history(self, chat_id: str, ctx: dict, intent: Intent, lead: str | None = None) -> list[Reply]:
        session_name = None
        if intent.session:
            session, _ = self._find_session(ctx, intent)
            session_name = session["session_id"] if session else None
            if not session_name:
                return [Reply(f"I don’t know a session called “{esc(intent.session)}”.", [[self._btn(chat_id, "Show sessions", do="sessions")]])]
        tasks = [t for t in db.get_tasks(40, session_id=session_name) if t["status"] != "registered"][:LIST_LIMIT]
        if not tasks:
            return [Reply("No tasks yet." if not session_name else f"No tasks in “{esc(session_name)}” yet.")]
        ctx["listing"] = {"at": time.time(), "kind": "tasks", "items": [t["id"] for t in tasks], "labels": [f"#{t['id']} {views.title(t, 50)}" for t in tasks]}
        head = lead or ("<b>Recent tasks</b>" + (f" in {esc(session_name)}" if session_name else ""))
        lines = [head, "", *[views.task_line(t, i) for i, t in enumerate(tasks, start=1)]]
        buttons = [self._btn(chat_id, f"{i}. #{t['id']}", do="task", task=t["id"]) for i, t in enumerate(tasks, start=1)]
        return [Reply("\n".join(lines), [buttons[i:i + 4] for i in range(0, len(buttons), 4)])]

    def _processes(self, chat_id: str, ctx: dict) -> list[Reply]:
        processes = service.scan_agent_processes()
        if not processes:
            return [Reply("No agent programs (claude, codex, opencode) are running on the machine right now.")]
        tracked = {t["pid"] for t in db.get_tasks(50, active_only=True) if t.get("pid")}
        lines = ["<b>Agent programs running on the machine</b>", ""]
        rows = []
        for proc in processes[:LIST_LIMIT]:
            mine = " — started by Orchestrator" if proc["pid"] in tracked else ""
            lines.append(f"• <b>{esc(views.agent_name(proc['agent']))}</b> (pid {proc['pid']}){mine}\n     <code>{esc(proc['cwd'] or 'unknown folder')}</code>")
            if not mine and proc["cwd"]:
                rows.append([self._btn(chat_id, f"Register {proc['agent']} · {os.path.basename(proc['cwd'])[:18]}",
                                       do="regproc", agent=proc["agent"], cwd=proc["cwd"])])
        return [Reply("\n".join(lines), rows)]

    def _list_agents(self, chat_id: str) -> list[Reply]:
        lines = ["<b>Agents on this machine</b>", "", *[f"• {esc(views.agent_name(a))}" for a in self.agents]]
        return [Reply("\n".join(lines))]

    def _list_projects(self, chat_id: str, ctx: dict) -> list[Reply]:
        projects = chat_store.list_projects()
        if not projects:
            return [Reply("No projects yet. Say something like “add a project called Zerp at /home/you/zerp”.")]
        shown = projects[:LIST_LIMIT]
        ctx["listing"] = {"at": time.time(), "kind": "projects", "items": [p["name"] for p in shown], "labels": [p["name"] for p in shown]}
        lines = ["<b>Projects</b>", "", *[f"{i}. <b>{esc(p['name'])}</b>\n     <code>{esc(p['working_dir'])}</code>" for i, p in enumerate(shown, start=1)]]
        lines += ["", "Say e.g. “ask Claude to review the API in the first one”."]
        return [Reply("\n".join(lines))]

    def _templates(self, chat_id: str, ctx: dict) -> list[Reply]:
        templates = db.list_templates()
        if not templates:
            return [Reply("No saved templates yet. Create one from the dashboard or ask me to “create a template for …”.")]
        shown = templates[:LIST_LIMIT]
        lines = ["<b>Saved templates</b>", ""]
        for i, t in enumerate(shown, start=1):
            env = ""
            if t.get("env_vars"):
                try:
                    keys = list(json.loads(t["env_vars"]).keys())
                    env = f" · {len(keys)} env var{len(keys) == 1 and '' or 's'}"
                except ValueError:
                    pass
            lines.append(f"{i}. <b>{esc(t['name'])}</b> [{esc(t['agent'])}{env}]\n     {esc(t['command'][:80])}{'…' if len(t['command']) > 80 else ''}")
        lines += ["", "Say e.g. “run the nightly tests template”."]
        buttons = [self._btn(chat_id, f"{i}. {t['name'][:24]}", do="template", name=t["name"]) for i, t in enumerate(shown, start=1)]
        link = self._dashboard_button("/templates")
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if link:
            rows.append([link])
        return [Reply("\n".join(lines), rows)]

    def _schedules(self, chat_id: str, ctx: dict) -> list[Reply]:
        schedules = db.list_schedules(enabled_only=True)
        if not schedules:
            return [Reply("No schedules are active right now. Create one from the dashboard’s Schedules page.")]
        lines = ["<b>Active schedules</b>", ""]
        for i, s in enumerate(schedules[:LIST_LIMIT], start=1):
            nxt = next_run_label(s.get("next_run_at"))
            lines.append(f"{i}. <b>{esc(s['name'])}</b> [{esc(s['agent'])}] {esc(s['cron_expr'])} — next {nxt}")
        lines += ["", "Say e.g. “disable the nightly health check.”"]
        buttons = [self._btn(chat_id, f"{i}. {s['name'][:24]}", do="schedule", name=s["name"]) for i, s in enumerate(schedules[:LIST_LIMIT], start=1)]
        link = self._dashboard_button("/schedules")
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if link:
            rows.append([link])
        return [Reply("\n".join(lines), rows)]

    def _retry_failed(self, chat_id: str, ctx: dict) -> list[Reply]:
        failed = [t for t in db.get_tasks(50) if service.task_state(t) == "failed"]
        if not failed:
            return [Reply("Nothing has failed recently. ✅")]
        lines = ["<b>Retry failed tasks</b>", ""]
        for t in failed[:LIST_LIMIT]:
            lines.append(f"• #{t['id']} {esc(views.title(t, 60))} — {esc(t.get('error') or 'failed')}")
        lines += ["", "Tap one to retry it, or retry them from the dashboard’s Tasks page."]
        buttons = [self._btn(chat_id, f"#{t['id']} retry", do="retry", task=t["id"]) for t in failed[:LIST_LIMIT]]
        return [Reply("\n".join(lines), [buttons[i:i + 2] for i in range(0, len(buttons), 2)])]

    def _run_template_by_name(self, chat_id: str, name: str) -> list[Reply]:
        template = next((t for t in db.list_templates() if t["name"] == name), None)
        if not template:
            return [Reply(f"I don’t have a template called “{esc(name)}”.")]
        env: dict[str, str] = {}
        if template.get("env_vars"):
            try:
                env = json.loads(template["env_vars"]) or {}
            except ValueError:
                pass
        try:
            task_id = db.execute_template(template["id"], {"env_vars": env} if env else None)
        except db.UnknownAttachmentError:
            return [Reply("That template needs an image that’s no longer available. Edit it from the dashboard.")]
        except ValueError:
            return [Reply("Invalid input format. Please check your request and try again.")]
        chat_store.set_watch(task_id, "queued", chat_id=chat_id)
        ctx = chat_store.load_context(chat_id)
        ctx["last_task_id"] = task_id
        chat_store.save_context(chat_id, ctx)
        return [Reply(
            f"🔁 Ran template “{esc(template['name'])}” → queued as #{task_id}.",
            [[self._btn(chat_id, "Cancel", do="stop_ask", task=task_id)]],
        )]

    def _toggle_schedule(self, chat_id: str, name: str) -> list[Reply]:
        schedule = next((s for s in db.list_schedules() if s["name"] == name), None)
        if not schedule:
            return [Reply(f"I don’t have a schedule called “{esc(name)}”.")]
        db.update_schedule(schedule["id"], enabled=not schedule["enabled"])
        word = "enabled" if not schedule["enabled"] else "disabled"
        return [Reply(f"Schedule “{esc(name)}” {word}.")]

    # ------------------------------------------------------------ stop

    def _stop_ask(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        task = None
        if intent.task_id or intent.list_index:
            task = self._target_task(ctx, intent)
            if not task and intent.task_id:
                return [Reply(f"I can’t find task #{intent.task_id}.")]
            if not task:
                return self._history(chat_id, ctx, Intent("history"), lead="I’m not sure which task you mean. Here are the recent ones:")
            if not service.is_active(task):
                return [Reply(f"Task #{task['id']} isn’t running — it is already {views.STATE_WORDS.get(service.task_state(task), 'finished')}.")]
        else:
            active = db.get_tasks(50, active_only=True)
            project, unknown = self._project_dir(intent.project)
            if unknown:
                return unknown
            if project:
                wanted = os.path.normpath(project["working_dir"])
                active = [t for t in active if t.get("working_dir") and os.path.normpath(t["working_dir"]) == wanted]
                if not active:
                    return [Reply(f"Nothing is running or queued in {esc(project['name'])}.")]
            if intent.session:
                session, _ = self._find_session(ctx, intent)
                active = [t for t in active if session and t.get("session_id") == session["session_id"]]
            running = [t for t in active if t["status"] == "running"]
            candidates = running or active
            if not candidates:
                return [Reply("Nothing is running or queued, so there’s nothing to stop.")]
            if len(candidates) > 1:
                rows = [[self._btn(chat_id, f"#{t['id']} {views.title(t, 28)}", do="stop_ask", task=t["id"])] for t in candidates[:LIST_LIMIT]]
                return [Reply("More than one task is active. Which one should I stop?", rows)]
            task = candidates[0]
        return self._confirm_stop(chat_id, task["id"])

    def _confirm_stop(self, chat_id: str, task_id: int) -> list[Reply]:
        task = db.get_task_by_id(task_id)
        if not task or not service.is_active(task):
            return [Reply(f"Task #{task_id} isn’t active any more.")]
        if task["status"] == "running":
            took = views.run_time(task)
            text = (f"Stop <b>#{task_id}</b>? {esc(views.agent_name(task['agent']))} is working on “{esc(views.title(task, 80))}”"
                    + (f" and has been running for {took}" if took else "")
                    + ".\n\nThe agent is terminated immediately. Anything it already changed on disk stays as it is.")
            yes, no = "⏹ Yes, stop it", "Keep running"
        else:
            text = f"Remove <b>#{task_id}</b> from the queue? “{esc(views.title(task, 80))}” hasn’t started and will never run."
            yes, no = "Yes, remove it", "Keep it"
        return [Reply(text, [[self._btn(chat_id, yes, do="stop", task=task_id, once=True), self._btn(chat_id, no, do="keep")]])]

    def _stop(self, chat_id: str, ctx: dict, task_id: int) -> list[Reply]:
        outcome = service.stop_task(task_id)
        messages = {
            "stopped": f"⏹ Stopped #{task_id}. The agent process was terminated.",
            "dequeued": f"⏹ Removed #{task_id} from the queue. It will not run.",
            "marked": f"⏹ Marked #{task_id} as cancelled, but I couldn’t find its process to terminate — it may still be running on the machine.",
            "not_active": f"Task #{task_id} had already finished, so there was nothing to stop.",
            "not_found": f"Task #{task_id} no longer exists.",
        }
        return [Reply(messages[outcome])]

    # ------------------------------------------------- switch / correct

    def _switch(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        """"Switch to IngestLMS", "use Codex from now on": change what later messages refer to."""
        changed = []
        if intent.session:
            names = [s["session_id"] for s in db.get_session_summaries()]
            exact = chat_store.exact_name(intent.session, names)
            if not exact:
                return self._list_sessions(chat_id, ctx, None) if names else [Reply("There are no sessions yet.")]
            return self._session_card(chat_id, ctx, exact)
        if intent.project:
            project, unknown = self._project_dir(intent.project)
            if unknown or project is None:
                return unknown or []
            ctx["project"] = project["name"]
            ctx["session"] = None      # the old session belonged to the old project
            ctx.pop("agent_pinned", None)
            changed.append(f"project <b>{esc(project['name'])}</b>")
        if intent.agent in LITERAL_AGENTS:
            return [Reply(f"{esc(views.agent_name(intent.agent))} runs exact commands, so I don’t keep it as the default — "
                          "name it each time, e.g. “use the shell to run git status in Zerp”.")]
        if intent.agent:
            ctx["agent"] = ctx["agent_pinned"] = intent.agent
            changed.append(f"agent <b>{esc(views.agent_name(intent.agent))}</b> for what you ask next, until you name another")
        if not changed:
            return [Reply("Switch to what? Name a project, a session or an agent.", [[self._btn(chat_id, "Projects", do="projects"), self._btn(chat_id, "Sessions", do="sessions")]])]
        return [Reply("OK — now using " + " and ".join(changed) + ". What should be done?")]

    def _correct(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        """"No, I meant IngestLMS" / "use Codex instead": redo the last request with one thing changed."""
        task = db.get_task_by_id(ctx["last_task_id"]) if _fresh(ctx) and ctx.get("last_task_id") else None
        if not task or not (intent.project or intent.session or intent.agent):
            return self._switch(chat_id, ctx, intent)     # nothing to redo: just change the context
        draft = {"prompt": task["command"], "agent": intent.agent or task["agent"],
                 "images": [a["id"] for a in db.get_task_attachments(task["id"])]}
        if intent.project:
            draft["project"] = intent.project
        elif intent.session:
            draft["session"] = intent.session
        elif task.get("session_id"):
            draft["session"] = task["session_id"]
        state = service.task_state(task)
        what = f"“{esc(views.title(task, 70))}”"
        if state == "queued":
            # Take the misplaced task out first — it must not start where it shouldn't — then
            # rebuild it. user_text is empty so a shell command is always shown again with its new folder.
            service.stop_task(task["id"])
            replies = self._advance_delegate(chat_id, ctx, draft)
            replies[0].text = f"Got it — I took #{task['id']} out of the queue before it started.\n\n" + replies[0].text
            return replies
        if state == "running":
            text = (f"#{task['id']} {what} is already running with {esc(views.agent_name(task['agent']))}. "
                    "Should I stop it and run it the corrected way instead?")
            return [Reply(text, [[self._btn(chat_id, f"⏹ Stop #{task['id']} and redo", do="redo", draft=draft, stop=task["id"], once=True),
                                  self._btn(chat_id, "Leave it, run both", do="redo", draft=draft, once=True)],
                                 [self._btn(chat_id, "Never mind", do="forget")]])]
        text = f"#{task['id']} {what} has already {views.STATE_WORDS.get(state, 'finished')}. Run it again the corrected way?"
        return [Reply(text, [[self._btn(chat_id, "▶ Run it", do="redo", draft=draft, once=True), self._btn(chat_id, "Never mind", do="forget")]])]

    def _redo(self, chat_id: str, ctx: dict, payload: dict) -> list[Reply]:
        lead = ""
        if payload.get("stop"):
            outcome = service.stop_task(payload["stop"])
            lead = {"stopped": f"⏹ Stopped #{payload['stop']}.", "dequeued": f"⏹ Removed #{payload['stop']} from the queue.",
                    "marked": f"⏹ Marked #{payload['stop']} cancelled, but couldn’t find its process to terminate."}.get(
                        outcome, f"#{payload['stop']} had already finished.") + "\n\n"
        replies = self._advance_delegate(chat_id, ctx, payload["draft"])   # literal agents still get their own confirmation
        replies[0].text = lead + replies[0].text
        return replies

    # -------------------------------------------------------- register

    def _register(self, chat_id: str, ctx: dict, intent: Intent, pending: dict | None) -> list[Reply]:
        held = pending if pending and pending["kind"] == "register" else {}
        name = intent.name or intent.session
        agent = intent.agent or held.get("agent")
        path = intent.path or held.get("path")
        if not name:
            processes = [p for p in service.scan_agent_processes() if p["cwd"]]
            if agent:
                processes = [p for p in processes if p["agent"] == agent] or processes
            if processes:
                rows = [[self._btn(chat_id, f"{views.agent_name(p['agent'])} · {os.path.basename(p['cwd'])[:22]}",
                                   do="regproc", agent=p["agent"], cwd=p["cwd"])] for p in processes[:LIST_LIMIT]]
                return [Reply("These agent programs are running on the machine. Which one should I register?", rows)]
            ctx["pending"] = {"kind": "register", "agent": agent, "path": path,
                              "question": "What should this session be called?", "at": time.time()}
            return [Reply("I don’t see an agent program running to pick from. What should I call the session? Send a name.")]
        name = name.strip()
        agent = agent if agent in self.agents else DEFAULT_REGISTER_AGENT
        if path:
            path = os.path.normpath(os.path.expanduser(path))
            if not chat_store.is_usable_dir(path):
                return [Reply(f"I can’t register that: the folder <code>{esc(path)}</code> doesn’t exist on the machine.")]
        if any(s["session_id"] == name for s in db.get_session_summaries()):
            ctx.pop("pending", None)
            ctx["session"] = name
            return [Reply(f"A session called “{esc(name)}” already exists, so I left it as it is.",
                          [[self._btn(chat_id, "Open it", do="session", name=name)]])]
        db.register_session(name, agent=agent, note="Registered from Telegram")
        if path:
            with db.transaction() as conn:   # remember where the session lives
                conn.execute("UPDATE tasks SET working_dir=? WHERE session_id=? AND status='registered'", (path, name))
            if not chat_store.project_for_dir(path):
                chat_store.save_project(os.path.basename(path) or name, path, agent)
        ctx.pop("pending", None)
        ctx.update({"session": name, "agent": agent})
        text = f"📌 Registered session <b>{esc(name)}</b> for {esc(views.agent_name(agent))}."
        if path:
            text += f"\n<code>{esc(path)}</code>"
        return [Reply(text + "\n\nTell me what to do in it whenever you’re ready.",
                      [[self._btn(chat_id, "▶ Continue", do="continue", session=name)]])]

    def _register_project(self, chat_id: str, ctx: dict, intent: Intent) -> list[Reply]:
        name = (intent.name or intent.project or "").strip()
        path = intent.path
        if not name and path:
            name = os.path.basename(os.path.normpath(os.path.expanduser(path)))
        if not name:
            return [Reply("What’s the project called, and where is its folder? For example: “add a project called Zerp at /home/you/zerp”.")]
        if not path:
            ctx["pending"] = {"kind": "register_project", "name": name, "need": "path",
                              "question": f"Where is the folder for {name}?", "at": time.time()}
            return [Reply(f"Where is the folder for <b>{esc(name)}</b>? Send me its path.", [[self._btn(chat_id, "Never mind", do="forget")]])]
        return self._answer_path(chat_id, ctx, {"kind": "register_project", "name": name}, path)


# ------------------------------------------------------------------ helpers


def _fresh(ctx: dict) -> bool:
    return time.time() - ctx.get("touched", 0) < CONTEXT_FRESH_SECONDS


def views_plain(text: str) -> str:
    """A question's wording without markup, for the resolver's context."""
    return re.sub(r"<[^>]+>", "", text)


def next_run_label(value: str | None) -> str:
    if not value:
        return "—"
    try:
        stamp = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        seconds = (datetime.now(timezone.utc) - stamp).total_seconds()
        if seconds > 0:
            return f"{int(seconds // 60)}m ago"
        return stamp.strftime("%b %d, %H:%M")
    except ValueError:
        return value


def _listing(ctx: dict) -> dict:
    """The numbered list last shown — only while it is recent enough for "the second one" to mean it."""
    listing = ctx.get("listing") or {}
    return listing if time.time() - listing.get("at", 0) < LISTING_FRESH_SECONDS else {}


def _looks_like_path(text: str) -> bool:
    text = text.strip()
    return "\n" not in text and len(text) < 400 and (text.startswith("/") or text.startswith("~"))
