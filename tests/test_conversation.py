"""Conversation engine tests: context, clarification, buttons, safety.

The resolver is scripted, so these test what the engine *does* with an intent —
deterministically, without a language model.
"""

import os
import tempfile
import time

from support import IsolatedDbTestCase, TMP_DIR

import chat_store
import conversation as conv_module
import db
import service
from conversation import Conversation
from intents import Intent, RuleResolver, validate
from task_watcher import TaskWatcher

CHAT = "1001"
AGENTS = ["claude", "codex", "opencode", "python", "shell"]


class Scripted:
    """Returns queued intents in order; None once the script runs out."""

    def __init__(self, *intents):
        self.intents = list(intents)
        self.snapshots = []

    def resolve(self, text, snapshot):
        self.snapshots.append(snapshot)
        return self.intents.pop(0) if self.intents else None


class ConversationTestCase(IsolatedDbTestCase):
    def setUp(self):
        super().setUp()
        self.zerp = tempfile.mkdtemp(prefix="zerp-", dir=TMP_DIR)
        self.lms = tempfile.mkdtemp(prefix="ingestlms-", dir=TMP_DIR)
        chat_store.save_project("Zerp", self.zerp)
        chat_store.save_project("IngestLMS", self.lms)

    def talk(self, *intents, text="…"):
        self.conv = Conversation(Scripted(*intents), None, AGENTS)
        replies = []
        for _ in intents:
            replies = self.say(text)
        return replies

    def say(self, text, confirm=True):
        """Send a message; literal (shell/python) commands ask first, so approve them unless told not to."""
        replies = self.conv.handle_text(CHAT, text)
        if confirm and replies and "▶ Run it" in self.labels(replies[0]):
            replies = self.press(replies[0], "Run it")
        return replies

    def press(self, reply, label_part):
        button = next(b for row in reply.buttons for b in row if label_part.lower() in b.label.lower())
        return self.conv.handle_callback(CHAT, button.data[2:])

    def labels(self, reply):
        return [b.label for row in reply.buttons for b in row]

    def tasks(self):
        return [t for t in db.get_tasks(50) if t["status"] != "registered"]


class DelegateTests(ConversationTestCase):
    def test_named_agent_and_project_queue_one_task_in_the_right_folder(self):
        [reply] = self.talk(Intent("delegate", agent="opencode", project="zerp", prompt="fix the failing tests"))
        [task] = self.tasks()
        self.assertEqual((task["agent"], task["working_dir"], task["command"]), ("opencode", self.zerp, "fix the failing tests"))
        self.assertEqual(task["session_id"], "zerp")
        self.assertEqual(reply.track_task, task["id"])
        self.assertIn("Queued for OpenCode", reply.text)
        self.assertIn("Zerp", reply.text)
        self.assertIn("Cancel", self.labels(reply))

    def test_follow_up_message_stays_in_the_same_session_and_agent(self):
        self.talk(Intent("delegate", agent="opencode", project="zerp", prompt="refactor auth"))
        first = self.tasks()[0]
        db.get_pending_task()
        db.finish_task(first["id"], response="Refactored the middleware.")
        self.conv.resolver.intents.append(Intent("delegate", prompt="also fix the failing tests", continues=True))
        [reply] = self.conv.handle_text(CHAT, "also fix the failing tests")
        second = self.tasks()[0]
        self.assertEqual((second["agent"], second["session_id"], second["working_dir"]), ("opencode", "zerp", self.zerp))
        self.assertEqual(second["parent_task_id"], first["id"])
        self.assertEqual(second["command"], "also fix the failing tests")   # stored exactly as asked
        self.assertEqual(second["continues"], 1)
        # No native conversation is on record, so the bot must not promise a resume.
        self.assertIn("fresh OpenCode run", reply.text)
        self.assertNotIn("resume its own", reply.text)

    def test_bare_continue_uses_the_default_prompt(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="start"),
                  Intent("delegate", continues=True))
        self.assertTrue(self.tasks()[0]["command"].startswith(conv_module.DEFAULT_CONTINUE_PROMPT))

    def test_unnamed_project_with_no_context_asks_instead_of_guessing(self):
        [reply] = self.talk(Intent("delegate", agent="claude", prompt="review the API"))
        self.assertEqual(self.tasks(), [])
        self.assertIn("Which project", reply.text)
        self.assertIn("Zerp", self.labels(reply))
        self.assertIn("IngestLMS", self.labels(reply))
        [queued] = self.press(reply, "IngestLMS")
        [task] = self.tasks()
        self.assertEqual((task["working_dir"], task["command"], task["agent"]), (self.lms, "review the API", "claude"))
        self.assertIn("Queued for Claude", queued.text)

    def test_stale_context_is_not_applied_silently(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="one"))
        ctx = chat_store.load_context(CHAT)
        ctx["touched"] = time.time() - conv_module.CONTEXT_FRESH_SECONDS - 60
        chat_store.save_context(CHAT, ctx)
        # handle_text re-stamps `touched` only after resolving, so the stale check sees the old value
        self.conv.resolver.intents.append(Intent("delegate", agent="claude", prompt="two"))
        [reply] = self.conv.handle_text(CHAT, "two")
        self.assertEqual(len(self.tasks()), 1)
        self.assertIn("Which project", reply.text)

    def test_missing_agent_is_asked_for_never_assumed(self):
        [reply] = self.talk(Intent("delegate", project="IngestLMS", prompt="add pagination"))
        self.assertEqual(self.tasks(), [])
        self.assertIn("Which agent", reply.text)
        self.press(reply, "Codex")
        self.assertEqual(self.tasks()[0]["agent"], "codex")

    def test_agent_is_not_switched_unless_the_user_names_one(self):
        self.talk(Intent("delegate", agent="opencode", project="zerp", prompt="one"),
                  Intent("delegate", project="zerp", prompt="two"),
                  Intent("delegate", agent="claude", project="zerp", prompt="three"))
        self.assertEqual([t["agent"] for t in reversed(self.tasks())], ["opencode", "opencode", "claude"])

    def test_ambiguous_project_name_asks_which(self):
        other = tempfile.mkdtemp(prefix="zerp-admin-", dir=TMP_DIR)
        chat_store.save_project("Zerp Admin", other)
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="x"))
        self.assertEqual(self.tasks()[0]["working_dir"], self.zerp)   # an exact name always wins
        [reply] = self.talk(Intent("delegate", agent="claude", project="zer", prompt="y"))
        self.assertIn("Did you mean", reply.text)
        self.assertEqual(self.labels(reply)[0], "Zerp")
        self.assertEqual(len(self.tasks()), 1)

    def test_unknown_project_asks_for_its_folder_then_remembers_it(self):
        new_dir = tempfile.mkdtemp(prefix="newproj-", dir=TMP_DIR)
        [reply] = self.talk(Intent("delegate", agent="claude", project="Atlas", prompt="set up linting"))
        self.assertIn("don’t have a project called “Atlas”", reply.text)
        [bad] = self.conv.handle_text(CHAT, "/definitely/not/here")
        self.assertIn("not found", bad.text)
        self.assertEqual(self.tasks(), [])
        self.conv.handle_text(CHAT, new_dir)
        [task] = self.tasks()
        self.assertEqual((task["working_dir"], task["command"]), (new_dir, "set up linting"))
        self.assertEqual([p["name"] for p in chat_store.find_projects("atlas")], ["Atlas"])

    def test_missing_prompt_is_asked_for_and_the_answer_becomes_the_task(self):
        [reply] = self.talk(Intent("delegate", agent="claude", project="zerp"))
        self.assertIn("What should Claude do in Zerp", reply.text)
        self.conv.resolver.intents.append(Intent("delegate", prompt="write the changelog"))
        self.conv.handle_text(CHAT, "write the changelog")
        self.assertEqual(self.tasks()[0]["command"], "write the changelog")

    def test_changing_the_subject_drops_the_pending_question(self):
        self.talk(Intent("delegate", agent="claude", project="zerp"), Intent("list_agents"))
        self.assertNotIn("pending", chat_store.load_context(CHAT))
        self.assertEqual(self.tasks(), [])

    def test_shell_command_needs_no_project(self):
        self.talk(Intent("delegate", agent="shell", prompt="uptime"))
        [task] = self.tasks()
        self.assertEqual((task["agent"], task["working_dir"], task["command"]), ("shell", None, "uptime"))

    def test_folder_that_disappeared_is_refused_and_nothing_is_queued(self):
        gone = tempfile.mkdtemp(prefix="gone-", dir=TMP_DIR)
        db.add_task("old", agent="claude", session_id="legacy", working_dir=gone)
        os.rmdir(gone)
        [reply] = self.talk(Intent("delegate", agent="claude", session="legacy", prompt="continue", continues=True))
        self.assertEqual(len(self.tasks()), 1)
        self.assertIn("no folder on record", reply.text)

    def test_model_unavailable_falls_back_to_rules_then_to_a_menu(self):
        self.conv = Conversation(Scripted(), RuleResolver(AGENTS), AGENTS)
        [status] = self.conv.handle_text(CHAT, "what's running?")
        self.assertIn("Nothing is running", status.text)
        [menu] = self.conv.handle_text(CHAT, "hmm maybe do the thing from before with the stuff")
        self.assertIn("didn’t catch that", menu.text)
        self.assertEqual(self.tasks(), [])


class QuickPathTests(ConversationTestCase):
    def test_short_read_only_requests_skip_the_model(self):
        model = Scripted()
        self.conv = Conversation(model, RuleResolver(AGENTS), AGENTS)
        [reply] = self.conv.handle_text(CHAT, "What's running?")
        self.assertIn("Nothing is running", reply.text)
        self.assertEqual(model.snapshots, [])                 # the model was never called

    def test_anything_that_could_start_or_stop_work_goes_to_the_model(self):
        rules = RuleResolver(AGENTS)
        for text in ("stop", "continue", "ask claude to deploy", "run status checks on prod and fix them"):
            with self.subTest(text=text):
                self.assertIsNone(rules.quick(text))

    def test_an_open_question_is_always_interpreted_in_full(self):
        model = Scripted(Intent("delegate", agent="claude", project="zerp"), Intent("delegate", prompt="sessions"))
        self.conv = Conversation(model, RuleResolver(AGENTS), AGENTS)
        self.conv.handle_text(CHAT, "ask claude to do something in zerp")
        self.conv.handle_text(CHAT, "sessions")               # an answer to "what should Claude do?", not a command
        self.assertEqual(self.tasks()[0]["command"], "sessions")


class LiteralAgentTests(ConversationTestCase):
    def test_a_model_written_shell_command_is_shown_and_needs_a_yes(self):
        self.conv = Conversation(Scripted(Intent("delegate", agent="shell", project="zerp", prompt="rm -rf build")), None, AGENTS)
        [ask] = self.say("use the shell to clean the build artifacts in zerp", confirm=False)
        self.assertEqual(self.tasks(), [])                     # nothing runs until confirmed
        self.assertIn("<pre>rm -rf build</pre>", ask.text)
        self.assertIn(self.zerp, ask.text)
        [done] = self.press(ask, "Run it")
        self.assertEqual(self.tasks()[0]["command"], "rm -rf build")
        [again] = self.press(ask, "Run it")                    # the approval cannot be replayed
        self.assertEqual(len(self.tasks()), 1)

    def test_a_command_typed_verbatim_needs_no_second_confirmation(self):
        self.conv = Conversation(Scripted(Intent("delegate", agent="shell", prompt="git status")), None, AGENTS)
        self.conv.handle_text(CHAT, "git status")
        self.assertEqual(self.tasks()[0]["command"], "git status")

    def test_shell_is_never_inherited_from_the_session(self):
        db.add_task("ls", agent="shell", session_id="zerp", working_dir=self.zerp)
        [reply] = self.talk(Intent("delegate", project="zerp", prompt="fix the login bug"))
        self.assertIn("Which agent", reply.text)                # not: run the sentence in /bin/sh
        self.assertNotIn("Shell", self.labels(reply))
        self.assertEqual(len(self.tasks()), 1)

    def test_never_mind_discards_the_command(self):
        self.conv = Conversation(Scripted(Intent("delegate", agent="shell", prompt="reboot")), None, AGENTS)
        [ask] = self.say("restart the machine", confirm=False)
        self.press(ask, "Never mind")
        self.assertEqual(self.tasks(), [])
        [late] = self.press(ask, "Run it")
        self.assertIn("no longer open", late.text)
        self.assertEqual(self.tasks(), [])


class RoutingSafetyTests(ConversationTestCase):
    def test_a_lookalike_session_name_is_offered_never_assumed(self):
        db.add_task("a", agent="claude", session_id="zerp", working_dir=self.zerp)
        [reply] = self.talk(Intent("delegate", agent="claude", session="zerp-fix", prompt="patch it"))
        self.assertEqual(len(self.tasks()), 1)
        self.assertIn("Did you mean", reply.text)
        self.assertEqual(self.labels(reply)[:2], ["zerp", "New session “zerp-fix”"])

    def test_short_names_do_not_swallow_longer_references(self):
        self.assertEqual(chat_store.match_names("mongodb", ["db"]), [])
        self.assertEqual(chat_store.match_names("zerp", ["er"]), [])
        self.assertIsNone(chat_store.exact_name("zerp1", ["zerp2"]))
        self.assertEqual(chat_store.exact_name("The-Zerp", ["zerp", "thezerp"]), "thezerp")

    def test_a_new_request_does_not_inherit_an_abandoned_draft(self):
        self.talk(Intent("delegate", project="zerp", prompt="refactor billing"))          # stops at "which agent?"
        [reply] = self.talk(Intent("delegate", agent="codex", prompt="write docs"))       # different request, no project
        self.assertEqual(self.tasks(), [])
        self.assertIn("Which project", reply.text)

    def test_naming_a_project_overrides_the_session_in_an_open_draft(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir=self.zerp)
        self.talk(Intent("delegate", session="alpha"), Intent("delegate", project="IngestLMS", prompt="add export"))
        self.assertEqual(self.tasks()[0]["working_dir"], self.lms)

    def test_an_old_button_cannot_answer_a_newer_question(self):
        [first] = self.talk(Intent("delegate", agent="claude", prompt="review the API"))  # "which project?"
        [second] = self.talk(Intent("delegate", agent="codex", prompt="something else entirely"))
        [reply] = self.press(first, "IngestLMS")
        self.assertIn("no longer open", reply.text)
        self.assertEqual(self.tasks(), [])

    def test_the_second_one_never_means_a_task_when_the_list_was_sessions(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir=self.zerp)
        self.talk(Intent("delegate", agent="shell", prompt="sleep 1"), Intent("list_sessions"))
        [reply] = self.talk(Intent("stop", list_index=2))
        self.assertIn("not sure which task", reply.text)

    def test_an_old_list_is_no_longer_what_the_second_one_refers_to(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir=self.zerp)
        self.talk(Intent("list_sessions"))
        ctx = chat_store.load_context(CHAT)
        ctx["listing"]["at"] = time.time() - conv_module.LISTING_FRESH_SECONDS - 5
        chat_store.save_context(CHAT, ctx)
        self.conv.resolver.intents.append(Intent("delegate", list_index=1, continues=True))
        [reply] = self.conv.handle_text(CHAT, "continue the first one")
        self.assertIn("not sure which one", reply.text)


class ContextControlTests(ConversationTestCase):
    def test_switching_project_changes_where_the_next_task_goes(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="one"))
        [reply] = self.talk(Intent("switch", project="ingestlms"))
        self.assertIn("IngestLMS", reply.text)
        self.talk(Intent("delegate", prompt="two"))
        newest = self.tasks()[0]
        self.assertEqual((newest["working_dir"], newest["agent"], newest["command"]), (self.lms, "claude", "two"))

    def test_switching_agent_is_explicit_and_sticks(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="one"))
        [said] = self.talk(Intent("switch", agent="codex"))
        self.assertIn("Codex", said.text)
        self.talk(Intent("delegate", prompt="two", continues=True))
        self.assertEqual(self.tasks()[0]["agent"], "codex")        # what the bot said is what it does
        self.talk(Intent("delegate", agent="claude", prompt="three"))
        self.talk(Intent("delegate", prompt="four"))
        self.assertEqual([t["agent"] for t in self.tasks()[:2]], ["claude", "claude"])   # naming another agent ends it

    def test_shell_cannot_become_the_standing_agent(self):
        [reply] = self.talk(Intent("switch", agent="shell"))
        self.assertIn("name it each time", reply.text)
        self.assertNotIn("agent_pinned", chat_store.load_context(CHAT))

    def test_correcting_to_the_shell_still_shows_the_command_first(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="delete the old build output"))
        self.conv.resolver.intents.append(Intent("correct", agent="shell"))
        [ask] = self.say("no, use the shell", confirm=False)
        self.assertIn("Run this with Shell", ask.text)
        self.assertEqual([t["agent"] for t in self.tasks() if service.is_active(t)], [])   # nothing runs unconfirmed

    def test_moving_a_shell_command_to_another_folder_is_confirmed_with_that_folder(self):
        self.conv = Conversation(Scripted(Intent("delegate", agent="shell", project="zerp", prompt="git clean -fdx"),
                                          Intent("correct", project="IngestLMS")), None, AGENTS)
        self.say("clean zerp")
        [ask] = self.say("no, I meant IngestLMS", confirm=False)
        self.assertIn("Run this with Shell", ask.text)
        self.assertIn(self.lms, ask.text)
        self.assertEqual([t for t in self.tasks() if service.is_active(t)], [])

    def test_a_shell_follow_up_is_never_a_continuation(self):
        self.conv = Conversation(Scripted(Intent("delegate", agent="shell", project="zerp", prompt="ls"),
                                          Intent("delegate", agent="shell", prompt="pwd", continues=True)), None, AGENTS)
        self.say("ls"); self.say("pwd")
        self.assertEqual([t["continues"] for t in self.tasks()], [0, 0])

    def test_correcting_the_project_moves_a_task_that_has_not_started(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="review the API"))
        wrong = self.tasks()[0]
        [reply] = self.talk(Intent("correct", project="IngestLMS"))
        self.assertEqual(service.task_state(db.get_task_by_id(wrong["id"])), "cancelled")
        moved = self.tasks()[0]
        self.assertEqual((moved["working_dir"], moved["command"], moved["agent"]), (self.lms, "review the API", "claude"))
        self.assertIn(f"took #{wrong['id']} out of the queue", reply.text)

    def test_correcting_a_running_task_asks_before_stopping_it(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="review the API"))
        running = db.get_pending_task()
        [ask] = self.talk(Intent("correct", agent="codex"))
        self.assertIn("already running", ask.text)
        self.assertEqual(db.get_task_by_id(running["id"])["status"], "running")
        self.assertEqual(len(self.tasks()), 1)
        self.press(ask, "Leave it")
        newest = self.tasks()[0]
        self.assertEqual((newest["agent"], newest["working_dir"], newest["command"]), ("codex", self.zerp, "review the API"))
        self.assertEqual(db.get_task_by_id(running["id"])["status"], "running")

    def test_context_never_leaks_between_chats(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="private work"))
        other = Conversation(Scripted(Intent("delegate", prompt="continue", continues=True)), None, AGENTS)
        [reply] = other.handle_text("2002", "continue")
        self.assertIn("Which project", reply.text)                 # the other chat knows nothing of ours
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual(chat_store.load_context("2002").get("session"), None)

    def test_two_active_sessions_are_kept_apart(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="zerp work"),
                  Intent("delegate", agent="opencode", project="IngestLMS", prompt="lms work"),
                  Intent("delegate", prompt="more lms", continues=True),
                  Intent("delegate", project="zerp", prompt="more zerp", continues=True))
        by_command = {t["command"]: (t["agent"], t["working_dir"], t["session_id"]) for t in self.tasks()}
        self.assertEqual(by_command["more lms"], ("opencode", self.lms, "ingestlms"))
        self.assertEqual(by_command["more zerp"], ("claude", self.zerp, "zerp"))


class ListingTests(ConversationTestCase):
    def seed_sessions(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir=self.zerp)
        with db.transaction() as c:
            c.execute("UPDATE tasks SET created_at=datetime('now','-1 hour')")
        db.add_task("b", agent="opencode", session_id="beta", working_dir=self.lms)
        for task in self.tasks():
            db.complete_task(task["id"], response="done")

    def test_continue_the_second_one_resolves_from_the_list_shown(self):
        self.seed_sessions()
        [listing] = self.talk(Intent("list_sessions"))
        self.assertIn("1. ", listing.text)
        self.assertEqual(chat_store.load_context(CHAT)["listing"]["items"], ["beta", "alpha"])
        self.conv.resolver.intents.append(Intent("delegate", list_index=2, continues=True))
        self.conv.handle_text(CHAT, "continue the second one")
        newest = self.tasks()[0]
        self.assertEqual((newest["session_id"], newest["agent"], newest["working_dir"]), ("alpha", "claude", self.zerp))

    def test_session_buttons_open_a_card_and_continue_asks_what_to_do(self):
        self.seed_sessions()
        [listing] = self.talk(Intent("list_sessions"))
        [card] = self.press(listing, "beta")
        self.assertIn("beta", card.text)
        self.assertIn("idle", card.text)
        [ask] = self.press(card, "Continue")
        self.assertIn("What should OpenCode do next", ask.text)
        self.press(ask, "Continue where it stopped")
        newest = self.tasks()[0]
        self.assertEqual((newest["session_id"], newest["agent"]), ("beta", "opencode"))
        self.assertTrue(newest["command"].startswith(conv_module.DEFAULT_CONTINUE_PROMPT))

    def test_running_scope_only_lists_sessions_with_work_in_progress(self):
        self.seed_sessions()
        [none] = self.talk(Intent("list_sessions", scope="running"))
        self.assertIn("No session has anything running", none.text)

    def test_resolver_is_told_about_real_entities_and_the_last_list(self):
        self.seed_sessions()
        self.talk(Intent("list_sessions"), Intent("help"))
        snapshot = self.conv.resolver.snapshots[-1]
        self.assertEqual(snapshot["listing"]["labels"], ["beta", "alpha"])
        self.assertEqual(sorted(snapshot["projects"]), ["IngestLMS", "Zerp"])
        self.assertEqual({s["name"] for s in snapshot["sessions"]}, {"alpha", "beta"})


class StatusAndStopTests(ConversationTestCase):
    def test_status_reports_only_recorded_states(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo one"))
        [queued] = self.talk(Intent("status"))
        self.assertIn("Nothing is running", queued.text)
        self.assertIn("Queued (1)", queued.text)
        service.run_next_task()
        [done] = self.talk(Intent("status"))
        self.assertIn("Recently finished", done.text)
        self.assertNotIn("Queued", done.text)

    def test_result_is_never_claimed_before_the_task_finishes(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo hi"))
        [reply] = self.talk(Intent("task_result"))
        self.assertIn("No result yet", reply.text)

    def test_stop_requires_confirmation_and_the_button_works_once(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo hi"))
        task = self.tasks()[0]
        [confirm] = self.talk(Intent("stop"))
        self.assertIn("Remove", confirm.text)
        self.assertEqual(db.get_task_by_id(task["id"])["status"], "pending")   # nothing happened yet
        [stopped] = self.press(confirm, "Yes")
        self.assertIn("Removed", stopped.text)
        self.assertEqual(service.task_state(db.get_task_by_id(task["id"])), "cancelled")
        [again] = self.press(confirm, "Yes")                                     # double tap / retry
        self.assertIn("already been used", again.text)

    def test_keep_running_changes_nothing(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo hi"))
        [confirm] = self.talk(Intent("stop"))
        self.press(confirm, "Keep")
        self.assertEqual(self.tasks()[0]["status"], "pending")

    def test_stop_with_several_active_tasks_asks_which(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo one"), Intent("delegate", agent="shell", prompt="echo two"))
        [reply] = self.talk(Intent("stop"))
        self.assertIn("Which one should I stop", reply.text)
        self.assertEqual(len(reply.buttons), 2)

    def test_stop_the_one_working_on_a_project_picks_that_projects_task(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="zerp work"),
                  Intent("delegate", agent="claude", project="IngestLMS", prompt="lms work"))
        zerp_task = next(t for t in self.tasks() if t["working_dir"] == self.zerp)
        [confirm] = self.talk(Intent("stop", project="Zerp"))
        self.assertIn(f"#{zerp_task['id']}", confirm.text)
        self.press(confirm, "Yes")
        states = {t["command"]: service.task_state(t) for t in self.tasks()}
        self.assertEqual(states, {"zerp work": "cancelled", "lms work": "queued"})

    def test_status_can_be_limited_to_one_project(self):
        self.talk(Intent("delegate", agent="claude", project="zerp", prompt="zerp work"),
                  Intent("delegate", agent="claude", project="IngestLMS", prompt="lms work"))
        [reply] = self.talk(Intent("status", project="ingestlms"))
        self.assertIn("lms work", reply.text)
        self.assertNotIn("zerp work", reply.text)
        [unknown] = self.talk(Intent("status", project="nope"))
        self.assertIn("don’t have a project called", unknown.text)

    def test_a_failed_task_offers_retry_once_and_explains_what_to_do(self):
        task_id = db.add_task("exit 4", agent="shell", session_id="zerp", working_dir=self.zerp)
        service.run_next_task()
        self.talk(Intent("help"))
        watcher = TaskWatcher(self.conv, lambda: CHAT)
        notice_text = __import__("bot_views").finished_notice(db.get_task_by_id(task_id), "Zerp")
        self.assertIn("exited with an error", notice_text)
        buttons = self.conv.finished_buttons(CHAT, db.get_task_by_id(task_id))
        labels = [b.label for row in buttons for b in row]
        self.assertEqual(labels, ["🔁 Retry", "Full output", "▶ Continue"])
        retry = buttons[0][0]
        [again] = self.conv.handle_callback(CHAT, retry.data[2:])
        self.assertIn(f"Retrying #{task_id}", again.text)
        self.assertEqual(len(self.tasks()), 2)
        [twice] = self.conv.handle_callback(CHAT, retry.data[2:])
        self.assertIn("already been used", twice.text)
        self.assertEqual(len(self.tasks()), 2)

    def test_long_results_are_read_in_parts_within_telegrams_limit(self):
        task_id = db.add_task("big", agent="shell")
        db.get_pending_task()
        db.finish_task(task_id, response="\n".join(f"line {i} <tag> & more" for i in range(900)))
        self.talk(Intent("help"))
        [first] = self.conv.handle_callback(CHAT, self.conv._btn(CHAT, "x", do="result", task=task_id).data[2:])
        import html, re
        visible = html.unescape(re.sub(r"<[^>]+>", "", first.text))   # Telegram counts the text after parsing markup
        self.assertLess(len(visible.encode("utf-16-le")) // 2, 4096)
        self.assertIn("Part 1 of", first.text)
        self.assertIn("line 0 &lt;tag&gt;", first.text)
        [second] = self.press(first, "Next part")
        self.assertIn("Part 2 of", second.text)
        self.assertNotIn("line 0 &lt;", second.text)

    def test_dashboard_link_appears_only_when_configured(self):
        from unittest import mock
        [plain] = self.talk(Intent("delegate", agent="claude", project="zerp", prompt="one"))
        self.assertFalse(any(b.url for row in plain.buttons for b in row))
        with mock.patch.dict(os.environ, {"DASHBOARD_URL": "http://100.64.0.1:5000/"}):
            [linked] = self.talk(Intent("delegate", agent="claude", project="zerp", prompt="two"))
        urls = [b.url for row in linked.buttons for b in row if b.url]
        self.assertEqual(urls, [f"http://100.64.0.1:5000/task/{linked.track_task}"])

    def test_stop_with_nothing_active_says_so(self):
        [reply] = self.talk(Intent("stop"))
        self.assertIn("nothing to stop", reply.text)

    def test_buttons_from_another_chat_are_rejected(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo hi"))
        [confirm] = self.talk(Intent("stop"))
        button = confirm.buttons[0][0]
        [reply] = self.conv.handle_callback("9999", button.data[2:])
        self.assertIn("expired", reply.text)
        self.assertEqual(self.tasks()[0]["status"], "pending")


class RegistrationTests(ConversationTestCase):
    def test_register_session_with_name_and_folder(self):
        [reply] = self.talk(Intent("register_session", name="Zerp accounting refactor", agent="opencode", path=self.zerp))
        self.assertIn("Registered session", reply.text)
        [session] = db.get_session_summaries()
        self.assertEqual((session["session_id"], session["agent"], session["working_dir"]), ("Zerp accounting refactor", "opencode", self.zerp))
        self.conv.resolver.intents.append(Intent("delegate", continues=True, prompt="carry on"))
        self.conv.handle_text(CHAT, "carry on")
        task = self.tasks()[0]
        self.assertEqual((task["session_id"], task["working_dir"], task["agent"]), ("Zerp accounting refactor", self.zerp, "opencode"))

    def test_register_does_not_overwrite_an_existing_session(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir=self.zerp)
        [reply] = self.talk(Intent("register_session", name="alpha"))
        self.assertIn("already exists", reply.text)
        self.assertEqual(db.get_session_summaries()[0]["task_count"], 1)

    def test_register_project_rejects_a_missing_folder(self):
        [reply] = self.talk(Intent("register_project", name="Ghost", path="/no/such/folder"))
        self.assertIn("not found", reply.text)
        self.assertEqual(chat_store.find_projects("Ghost"), [])


class WatcherTests(ConversationTestCase):
    def setUp(self):
        super().setUp()
        self.talk(Intent("help"))
        self.watcher = TaskWatcher(self.conv, lambda: CHAT)
        self.watcher.poll()   # first run: adopt the present, announce nothing

    def poll(self, deliver=True):
        """Poll and (by default) confirm delivery, as the bot does after sending."""
        outgoing = self.watcher.poll()
        for item in outgoing:
            if deliver and item.delivered:
                item.delivered()
        return outgoing

    def test_telegram_task_message_is_edited_live_and_finish_is_announced_once(self):
        self.conv.resolver.intents.append(Intent("delegate", agent="shell", prompt="echo done"))
        [ack] = self.say("run echo")
        chat_store.link_message(ack.track_task, CHAT, 555)
        self.assertEqual(self.poll(), [])                      # still queued: nothing new to say
        claimed = db.get_pending_task()
        [edit] = self.poll()
        self.assertEqual(edit.edit_message_id, 555)
        self.assertIn("Shell is working", edit.text)
        db.finish_task(claimed["id"], output="done\n", response="done\n")
        edit, notice = self.poll()
        self.assertEqual(edit.edit_message_id, 555)
        self.assertIsNone(notice.edit_message_id)
        self.assertIn("Shell finished", notice.text)
        self.assertIn("done", notice.text)
        self.assertEqual(self.poll(), [])                      # never announced twice

    def test_a_notice_that_could_not_be_sent_is_retried(self):
        task_id = db.add_task("echo hi", agent="shell")
        self.poll()
        service.run_next_task()
        [first] = self.poll(deliver=False)                    # Telegram was unreachable
        [again] = self.poll()
        self.assertEqual(first.text, again.text)
        self.assertEqual(self.poll(), [])

    def test_one_broken_row_does_not_silence_other_tasks(self):
        good = db.add_task("echo fine", agent="shell")
        self.poll()
        service.run_next_task()
        chat_store.set_watch(987654, "running")              # a watch whose check will blow up
        original = self.watcher._check
        self.watcher._check = lambda w: (_ for _ in ()).throw(RuntimeError("boom")) if w["task_id"] == 987654 else original(w)
        with self.assertLogs("task_watcher", level="ERROR"):
            [notice] = self.poll()
        self.assertIn("Shell finished", notice.text)

    def test_failure_is_announced_as_failure_with_the_end_of_the_output(self):
        task_id = db.add_task("exit 2", agent="shell")                 # queued from the dashboard
        self.poll()
        service.run_next_task()
        [notice] = self.poll()
        self.assertIn("Shell failed", notice.text)
        self.assertIn("Exited with code 2", notice.text)
        self.assertEqual(notice.chat_id, CHAT)

    def test_history_is_not_announced_on_first_start(self):
        fresh = TaskWatcher(self.conv, lambda: CHAT)
        db.set_config("bot_last_seen_task_id", "0")
        with db.transaction() as c:
            c.execute("DELETE FROM config WHERE key='bot_last_seen_task_id'")
        done = db.add_task("echo old", agent="shell")
        service.run_next_task()
        self.assertEqual(fresh.poll(), [])
        self.assertEqual(fresh.poll(), [])

    def test_cancelled_task_updates_its_message_without_a_finish_notice(self):
        self.conv.resolver.intents.append(Intent("delegate", agent="shell", prompt="echo x"))
        [ack] = self.say("x")
        chat_store.link_message(ack.track_task, CHAT, 777)
        service.stop_task(ack.track_task)
        [edit] = self.poll()
        self.assertEqual(edit.edit_message_id, 777)
        self.assertIn("Stopped", edit.text)


class SafetyTests(ConversationTestCase):
    def test_duplicate_telegram_update_is_claimed_only_once(self):
        self.assertTrue(chat_store.claim_update("u:42"))
        self.assertFalse(chat_store.claim_update("u:42"))

    def test_model_output_is_validated_before_use(self):
        self.assertIsNone(validate({"action": "rm_rf"}, AGENTS))
        self.assertIsNone(validate("delegate", AGENTS))
        intent = validate({"action": "delegate", "agent": "GPT-9", "prompt": "  hi  ", "task_id": -4,
                           "list_index": True, "scope": "everything", "continues": "yes"}, AGENTS)
        self.assertEqual((intent.agent, intent.prompt, intent.task_id, intent.list_index, intent.scope, intent.continues),
                         (None, "hi", None, None, None, False))

    def test_agent_and_user_text_is_escaped_in_messages(self):
        self.talk(Intent("delegate", agent="shell", prompt="echo '<b>x</b> & <script>'"))
        [reply] = self.talk(Intent("status"))
        self.assertNotIn("<script>", reply.text)
        self.assertIn("&lt;script&gt;", reply.text)

    def test_explicit_task_command_infers_nothing(self):
        self.conv = Conversation(Scripted(), None, AGENTS)
        [reply] = self.conv.queue_explicit(CHAT, "shell", "ls -la", None, None)
        [task] = self.tasks()
        self.assertEqual((task["agent"], task["command"], task["session_id"], task["working_dir"]), ("shell", "ls -la", None, None))
        [bad] = self.conv.queue_explicit(CHAT, "shell", "ls", None, "relative/path")
        self.assertIn("Nothing was queued", bad.text)
        self.assertEqual(len(self.tasks()), 1)
