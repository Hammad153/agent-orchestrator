"""Telegram transport tests: who gets in, duplicate deliveries, and message plumbing."""

import asyncio
from types import SimpleNamespace
from unittest import mock

from support import IsolatedDbTestCase

import bot
import chat_store
import db
from conversation import Button, Conversation, Reply
from intents import RuleResolver

OWNER = "1001"


class FakeBot:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.next_id = 500

    async def send_message(self, chat_id, text, **kwargs):
        self.next_id += 1
        self.sent.append(SimpleNamespace(chat_id=str(chat_id), text=text, kwargs=kwargs))
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(SimpleNamespace(text=text, kwargs=kwargs))

    async def send_chat_action(self, chat_id, action):
        return None


def message_update(update_id, chat_id, text, fake_bot, chat_type="private"):
    replies = []

    async def reply_text(body, **kwargs):
        replies.append(body)

    message = SimpleNamespace(text=text, reply_text=reply_text)
    update = SimpleNamespace(update_id=update_id, effective_chat=SimpleNamespace(id=int(chat_id), type=chat_type),
                             message=message, effective_message=message, callback_query=None)
    return update, SimpleNamespace(bot=fake_bot, args=[]), replies


class BotTestCase(IsolatedDbTestCase):
    def setUp(self):
        super().setUp()
        db.set_config(bot.OWNER_KEY, OWNER)
        self.fake = FakeBot()
        self.original = bot.conversation
        bot.conversation = Conversation(None, RuleResolver(bot.AGENTS), bot.AGENTS)

    def tearDown(self):
        bot.conversation = self.original
        super().tearDown()

    def run_async(self, coroutine):
        return asyncio.run(coroutine)


class AccessTests(BotTestCase):
    def test_owner_message_is_answered(self):
        update, context, _ = message_update(1, OWNER, "what's running?", self.fake)
        self.run_async(bot.on_text(update, context))
        self.assertEqual(len(self.fake.sent), 1)
        self.assertIn("Nothing is running", self.fake.sent[0].text)

    def test_stranger_cannot_queue_work_or_read_anything(self):
        update, context, replies = message_update(2, "6666", "ask shell to rm -rf ~", self.fake)
        self.run_async(bot.on_text(update, context))
        self.assertEqual(replies, ["This bot is private."])
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(db.get_tasks(10), [])

    def test_stranger_cannot_use_slash_commands_either(self):
        update, context, replies = message_update(3, "6666", "/task shell id", self.fake)
        context.args = ["shell", "id"]
        self.run_async(bot.task_cmd(update, context))
        self.assertEqual(replies, ["This bot is private."])
        self.assertEqual(db.get_tasks(10), [])

    def test_start_cannot_take_over_a_bot_that_already_has_an_owner(self):
        update, context, replies = message_update(4, "6666", "/start", self.fake)
        self.run_async(bot.start(update, context))
        self.assertEqual(replies, ["This bot is private."])
        self.assertEqual(db.get_config(bot.OWNER_KEY), OWNER)

    def test_first_start_claims_an_unowned_bot(self):
        # When TELEGRAM_ALLOWED_CHAT_IDS is not set and no owner is configured,
        # the bot rejects all private chats (fail-closed by default).
        with db.transaction() as conn:
            conn.execute("DELETE FROM config WHERE key=?", (bot.OWNER_KEY,))
        update, context, replies = message_update(5, "7777", "/start", self.fake)
        self.run_async(bot.start(update, context))
        self.assertEqual(replies, ["This bot is private."])
        self.assertIsNone(db.get_config(bot.OWNER_KEY))

    def test_a_group_chat_is_refused_even_if_its_id_is_the_owner(self):
        update, context, replies = message_update(6, OWNER, "what's running?", self.fake, chat_type="group")
        self.run_async(bot.on_text(update, context))
        self.assertEqual(replies, ["This bot is private."])
        self.assertEqual(self.fake.sent, [])

    def test_a_group_cannot_claim_an_unowned_bot(self):
        with db.transaction() as conn:
            conn.execute("DELETE FROM config WHERE key=?", (bot.OWNER_KEY,))
        update, context, replies = message_update(7, "-5005", "/start", self.fake, chat_type="group")
        self.run_async(bot.start(update, context))
        self.assertIsNone(db.get_config(bot.OWNER_KEY))
        self.assertEqual(replies, ["This bot is private."])

    def test_only_the_first_claim_wins(self):
        with db.transaction() as conn:
            conn.execute("DELETE FROM config WHERE key=?", (bot.OWNER_KEY,))
        self.assertTrue(chat_store.claim_owner(bot.OWNER_KEY, "1"))
        self.assertFalse(chat_store.claim_owner(bot.OWNER_KEY, "2"))
        self.assertEqual(db.get_config(bot.OWNER_KEY), "1")

    def test_extra_chats_can_be_allowed_from_the_environment(self):
        with mock.patch.dict("os.environ", {"TELEGRAM_ALLOWED_CHAT_IDS": "2002, 3003"}):
            self.assertTrue(bot._is_allowed("3003"))
            self.assertFalse(bot._is_allowed("4004"))


class DeliveryTests(BotTestCase):
    def test_a_redelivered_update_is_handled_once(self):
        for _ in range(2):   # Telegram retries the same update_id
            update, context, _ = message_update(10, OWNER, "/task shell echo hi", self.fake)
            context.args = ["shell", "echo", "hi"]
            self.run_async(bot.task_cmd(update, context))
        self.assertEqual(len(db.get_tasks(10)), 1)
        self.assertEqual(len(self.fake.sent), 1)

    def test_plain_language_shell_request_asks_before_running(self):
        update, context, _ = message_update(14, OWNER, "ask shell to echo hi", self.fake)
        self.run_async(bot.on_text(update, context))
        self.assertEqual(db.get_tasks(10), [])
        self.assertIn("Run this with Shell", self.fake.sent[0].text)

    def test_task_flags_are_accepted_in_either_order(self):
        self.assertEqual(bot._parse_task("claude --dir /srv/app --session alpha fix it"), ("claude", "fix it", "alpha", "/srv/app"))
        self.assertEqual(bot._parse_task("claude --session alpha --dir /srv/app fix it"), ("claude", "fix it", "alpha", "/srv/app"))
        self.assertEqual(bot._parse_task("ls -la"), ("shell", "ls -la", None, None))

    def test_done_refuses_a_running_or_missing_task(self):
        task_id = db.add_task("sleep 9", agent="shell")
        db.get_pending_task()
        for args, expected in ((["999"], "doesn’t exist"), ([str(task_id)], "still running")):
            update, context, replies = message_update(20 + len(args[0]), OWNER, "/done", self.fake)
            context.args = args
            self.run_async(bot.done_cmd(update, context))
            self.assertIn(expected, replies[0])
        self.assertEqual(db.get_task_by_id(task_id)["status"], "running")

    def test_explicit_task_command_still_works_and_links_its_message(self):
        update, context, _ = message_update(11, OWNER, "/task shell echo hi", self.fake)
        context.args = ["shell", "echo", "hi"]
        self.run_async(bot.task_cmd(update, context))
        [task] = db.get_tasks(10)
        self.assertEqual((task["agent"], task["command"]), ("shell", "echo hi"))
        watch = chat_store.get_watch(task["id"])
        self.assertEqual((watch["chat_id"], watch["message_id"]), (OWNER, self.fake.next_id))

    def test_button_press_reaches_the_conversation(self):
        ref = chat_store.put_ref(OWNER, {"do": "status"})
        answered = []

        async def answer(*args, **kwargs):
            answered.append(True)

        update = SimpleNamespace(update_id=12, effective_chat=SimpleNamespace(id=int(OWNER), type="private"),
                                 message=None, effective_message=None,
                                 callback_query=SimpleNamespace(data=f"r:{ref}", answer=answer))
        self.run_async(bot.on_button(update, SimpleNamespace(bot=self.fake, args=[])))
        self.assertEqual(answered, [True])
        self.assertIn("Nothing is running", self.fake.sent[0].text)

    def test_broken_markup_falls_back_to_plain_text(self):
        calls = []

        async def flaky(chat_id, text, **kwargs):
            calls.append(kwargs.get("parse_mode"))
            if kwargs.get("parse_mode"):
                raise bot.BadRequest("can't parse entities")
            return SimpleNamespace(message_id=1)

        self.fake.send_message = flaky
        self.run_async(bot._send(self.fake, OWNER, Reply("<b>hello</b> &amp; bye", [[Button("x", "r:1")]])))
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[1])
        self.assertEqual(bot._plain("<b>hello</b> &amp; bye"), "hello & bye")

    def test_link_buttons_are_sent_as_links_and_dropped_if_telegram_rejects_them(self):
        keyboard = [[Button("Stop", "r:1"), Button("Open in dashboard ↗", url="http://100.64.0.1:5000/task/3")]]
        markup = bot._markup(keyboard)
        self.assertEqual(markup.inline_keyboard[0][1].url, "http://100.64.0.1:5000/task/3")
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "r:1")
        self.assertEqual([[b.label for b in row] for row in bot._without_links(keyboard)], [["Stop"]])

    def test_a_rate_limit_is_waited_out_and_the_message_still_arrives(self):
        attempts = []

        async def limited(chat_id, text, **kwargs):
            attempts.append(text)
            if len(attempts) == 1:
                raise bot.RetryAfter(0)
            return SimpleNamespace(message_id=9)

        self.fake.send_message = limited
        self.run_async(bot._send(self.fake, OWNER, Reply("hello")))
        self.assertEqual(attempts, ["hello", "hello"])

    def test_slash_commands_map_to_the_same_intents(self):
        update, context, _ = message_update(13, OWNER, "/stop 5", self.fake)
        context.args = ["#5"]
        self.run_async(bot.stop_cmd(update, context))
        self.assertIn("can’t find task #5", self.fake.sent[0].text)

    def test_application_registers_every_command_and_the_text_handler(self):
        with mock.patch.object(bot, "TELEGRAM_TOKEN", "123456:TEST-TOKEN-not-real"):
            application = bot.build_application()
        with mock.patch.object(bot, "TELEGRAM_TOKEN", None), self.assertRaises(RuntimeError):
            bot.build_application()
        handlers = application.handlers[0]
        commands = {c for h in handlers if hasattr(h, "commands") for c in h.commands}
        self.assertTrue({"start", "task", "sessions", "status", "processes", "register", "check", "done", "agents", "stop", "help"} <= commands)
        self.assertEqual(len(handlers), len(commands) + 3)   # + buttons + free text + images
        self.assertIn(bot.on_images, [h.callback for h in handlers])
