"""Image attachment tests: what is accepted, where it is kept, and how it reaches an agent.

Covers storage, the worker, the agent command lines, the dashboard API and both
Telegram paths (a single photo and an album).
"""

import asyncio
import io
import os
import subprocess
import tempfile
from types import SimpleNamespace
from unittest import mock
from werkzeug.security import generate_password_hash

from support import TMP_DIR, IsolatedDbTestCase

import app as background

background.start_background_worker = lambda: None  # never run queued commands

import agents
import attachments
import bot
import chat_store
import dashboard
import db
import service
from conversation import Conversation
from intents import Intent, RuleResolver

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
CHAT = "1001"
PASSWORD = "test-password"
PASSWORD_HASH = generate_password_hash(PASSWORD, method="scrypt")
AUTH = {}
UPLOAD = {**AUTH, "X-Requested-With": "orchestrator"}


class TakesImages(agents.AgentAdapter):
    """Stands in for an agent CLI that accepts images."""

    name = "painter"
    accepts_images = True

    def __init__(self):
        self.calls = []            # (command, images)

    def run(self, command, working_dir=None, env=None, on_start=None, session=None, images=None):
        self.calls.append((command, images))
        return "done", "done", 0


class AttachmentTestCase(IsolatedDbTestCase):
    def setUp(self):
        super().setUp()
        self.painter = TakesImages()
        agents.register(self.painter)
        self.addCleanup(lambda: agents.ADAPTERS.pop("painter", None))

    def store(self, data=PNG, name="shot.png"):
        return attachments.save_image(data, name)["id"]

    def path_of(self, attachment_id):
        return db.get_attachment(attachment_id)["path"]


class ValidationTests(AttachmentTestCase):
    def test_png_jpeg_gif_and_webp_are_recognised_from_their_bytes(self):
        kinds = [attachments.check_image(data)[1] for data in (PNG, JPEG, GIF, WEBP)]
        self.assertEqual(kinds, ["image/png", "image/jpeg", "image/gif", "image/webp"])

    def test_a_file_that_only_claims_to_be_an_image_is_refused(self):
        self.store()                                               # so the folder exists to be compared
        before = sorted(os.listdir(attachments.ATTACHMENTS_DIR))
        with self.assertRaisesRegex(attachments.AttachmentError, "not a PNG"):
            attachments.save_image(b"#!/bin/sh\nrm -rf ~\n", "innocent.png")
        self.assertEqual(sorted(os.listdir(attachments.ATTACHMENTS_DIR)), before)    # nothing was written

    def test_empty_and_oversized_files_are_refused(self):
        with self.assertRaisesRegex(attachments.AttachmentError, "empty"):
            attachments.check_image(b"")
        with mock.patch.object(attachments, "MAX_IMAGE_BYTES", 16), self.assertRaisesRegex(attachments.AttachmentError, "larger than"):
            attachments.check_image(PNG)

    def test_the_stored_file_never_takes_its_name_from_the_upload(self):
        attachment_id = self.store(name="../../etc/passwd\x00.png")
        row = db.get_attachment(attachment_id)
        self.assertEqual(os.path.dirname(row["path"]), attachments.ATTACHMENTS_DIR)
        self.assertEqual(os.path.basename(row["path"]), f"{attachment_id}.png")
        self.assertEqual(row["name"], "passwd.png")


class StorageTests(AttachmentTestCase):
    def test_a_task_keeps_its_images_in_the_order_they_were_attached(self):
        first, second = self.store(name="a.png"), self.store(JPEG, "b.jpg")
        task_id = db.add_task("look", agent="painter", attachment_ids=[first, second])
        self.assertEqual([a["name"] for a in db.get_task_attachments(task_id)], ["a.png", "b.jpg"])
        self.assertEqual(db.get_task_by_id(task_id)["attachment_count"], 2)

    def test_an_unknown_image_queues_nothing(self):
        with self.assertRaises(db.UnknownAttachmentError):
            db.add_task("look", agent="painter", attachment_ids=[self.store(), "missing"])
        self.assertEqual(db.get_tasks(10), [])

    def test_a_rerun_shares_the_file_and_deleting_one_task_keeps_it_for_the_other(self):
        image = self.store()
        path = self.path_of(image)
        original = db.add_task("look", agent="painter", attachment_ids=[image])
        rerun = db.add_task("look", agent="painter", attachment_ids=[image])
        self.assertEqual(len(db.get_task_attachments(original)), 1)
        self.assertEqual(db.get_task_attachments(rerun)[0]["path"], path)

        db.delete_task(original)
        self.assertTrue(os.path.isfile(path))
        db.delete_task(rerun)
        self.assertFalse(os.path.exists(path))

    def test_deleting_a_session_removes_its_images_from_disk(self):
        image = self.store()
        path = self.path_of(image)
        db.add_task("look", agent="painter", session_id="alpha", attachment_ids=[image])
        db.delete_session("alpha")
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(db.get_attachment(image))

    def test_images_never_queued_are_cleaned_up_but_recent_ones_are_kept(self):
        stale, recent, used = self.store(), self.store(), self.store()
        db.add_task("look", agent="painter", attachment_ids=[used])
        with db.transaction() as conn:
            conn.execute("UPDATE attachments SET created_at = created_at - 100000 WHERE id IN (?, ?)", (stale, used))
        stale_path = self.path_of(stale)
        self.assertEqual(db.prune_orphan_attachments(attachments.ORPHAN_TTL_SECONDS), 1)
        self.assertFalse(os.path.exists(stale_path))
        self.assertTrue(os.path.isfile(self.path_of(recent)))
        self.assertTrue(os.path.isfile(self.path_of(used)))


class ExecutionTests(AttachmentTestCase):
    def run_task(self, command, agent, images):
        task_id = db.add_task(command, agent=agent, attachment_ids=images)
        service.run_next_task()
        return db.get_task_by_id(task_id)

    def test_the_agent_gets_the_files_and_is_told_where_they_are(self):
        first, second = self.store(), self.store(JPEG, "b.jpg")
        task = self.run_task("what is wrong with this screen?", "painter", [first, second])
        command, images = self.painter.calls[-1]
        self.assertEqual(images, [self.path_of(first), self.path_of(second)])
        self.assertTrue(command.startswith("what is wrong with this screen?"))
        self.assertIn("attached 2 images", command)
        self.assertIn(self.path_of(second), command)
        self.assertEqual(task["command"], "what is wrong with this screen?")     # the stored request stays as written

    def test_a_task_without_images_is_passed_through_untouched(self):
        self.run_task("just text", "painter", [])
        self.assertEqual(self.painter.calls[-1], ("just text", []))

    def test_an_image_deleted_from_disk_is_left_out_instead_of_failing_the_task(self):
        kept, gone = self.store(), self.store()
        os.remove(self.path_of(gone))
        task = self.run_task("look", "painter", [kept, gone])
        self.assertEqual(self.painter.calls[-1][1], [self.path_of(kept)])
        self.assertEqual(task["status"], "completed")

    def test_a_shell_command_is_never_altered_by_images(self):
        image = self.store()
        task = self.run_task("echo hi", "shell", [image])
        self.assertEqual(task["output"].strip(), "hi")


class CommandLineTests(AttachmentTestCase):
    def command_for(self, adapter, images):
        ran = []

        def fake_run(cmd, **kwargs):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        with mock.patch.object(agents, "_run_process", fake_run), mock.patch.object(agents.shutil, "which", return_value="/bin/x"):
            adapter.run("describe it", images=images)
        return ran[0]

    def test_codex_gets_each_image_as_an_attachment_before_the_prompt(self):
        cmd = self.command_for(agents.CodexAgent("codex", "codex", ["exec"]), ["/a.png", "/b.png"])
        self.assertEqual(cmd, ["codex", "exec", "--image", "/a.png", "--image", "/b.png", "--", "describe it"])

    def test_opencode_gets_each_image_as_a_file(self):
        cmd = self.command_for(agents.OpencodeAgent(args=["--auto"]), ["/a.png", "/b.png"])
        self.assertEqual(cmd, ["opencode", "run", "--auto", "--file", "/a.png", "--file", "/b.png", "--", "describe it"])

    def test_claude_has_no_image_option_so_its_command_line_is_unchanged(self):
        cmd = self.command_for(agents.ClaudeAgent("claude", "claude", ["-p"]), ["/a.png"])
        self.assertEqual(cmd, ["claude", "-p", "--", "describe it"])

    def test_only_agents_that_run_a_prompt_accept_images(self):
        self.assertTrue(agents.accepts_images("opencode"))
        self.assertFalse(agents.accepts_images("shell"))
        self.assertFalse(agents.accepts_images("python"))
        self.assertFalse(agents.accepts_images("no-such-agent"))


class DashboardTests(AttachmentTestCase):
    def setUp(self):
        super().setUp()
        dashboard.DASHBOARD_PASSWORD = PASSWORD
        dashboard.DASHBOARD_USERNAME = "admin"
        dashboard._CONFIGURED_PASSWORD_HASH = PASSWORD_HASH
        dashboard._LOGIN_ATTEMPTS.clear()
        self.client = dashboard.app.test_client()
        import re
        page = self.client.get("/login").data
        token = re.search(rb'name="csrf_token" value="([^"]+)', page).group(1).decode()
        self.client.post("/login", data={"username": "admin", "password": PASSWORD, "csrf_token": token})
        page = self.client.get("/").data.decode()
        AUTH.clear()
        AUTH.update({"X-CSRF-Token": page.split('name="csrf-token" content="')[1].split('"')[0]})
        UPLOAD.clear()
        UPLOAD.update({**AUTH, "X-Requested-With": "orchestrator"})

    def upload(self, *files, headers=UPLOAD):
        data = {"files": [(io.BytesIO(content), name) for content, name in files]}
        return self.client.post("/api/attachments", data=data, headers=headers, content_type="multipart/form-data")

    def queue(self, **payload):
        return self.client.post("/api/task", json=payload, headers=AUTH)

    def test_uploaded_images_go_with_the_task_and_show_on_its_page(self):
        response = self.upload((PNG, "one.png"), (JPEG, "two.jpg"))
        self.assertEqual(response.status_code, 200)
        ids = [a["id"] for a in response.get_json()["attachments"]]
        task_id = self.queue(command="compare these", agent="painter", attachment_ids=ids).get_json()["task_id"]

        shown = self.client.get(f"/api/task/{task_id}", headers=AUTH).get_json()["attachments"]
        self.assertEqual([(a["id"], a["name"]) for a in shown], [(ids[0], "one.png"), (ids[1], "two.jpg")])
        self.assertNotIn("path", shown[0])                         # where files live is never sent to the browser

    def test_an_image_can_be_viewed_only_with_the_password(self):
        image = self.store()
        csrf = AUTH["X-CSRF-Token"]
        self.client.post("/logout", data={"csrf_token": csrf})
        self.assertEqual(self.client.get(f"/api/attachments/{image}").status_code, 401)
        token = self.client.get("/login").data
        import re
        token = re.search(rb'name="csrf_token" value="([^"]+)', token).group(1).decode()
        self.client.post("/login", data={"username": "admin", "password": PASSWORD, "csrf_token": token})
        AUTH["X-CSRF-Token"] = self.client.get("/").data.decode().split('name="csrf-token" content="')[1].split('"')[0]
        response = self.client.get(f"/api/attachments/{image}", headers=AUTH)
        self.assertEqual((response.status_code, response.mimetype, response.data), (200, "image/png", PNG))
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        response.close()
        self.assertEqual(self.client.get("/api/attachments/..%2F..%2Forchestrator.db", headers=AUTH).status_code, 404)

    def test_uploading_needs_the_password_and_the_dashboard_header(self):
        self.assertEqual(self.upload((PNG, "a.png"), headers={"X-Requested-With": "orchestrator"}).status_code, 400)
        self.assertEqual(self.upload((PNG, "a.png"), headers=AUTH).status_code, 400)

    def test_one_bad_file_refuses_the_whole_upload(self):
        response = self.upload((PNG, "ok.png"), (b"<svg onload=alert(1)>", "bad.svg"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("bad.svg", response.get_json()["error"])
        with db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)

    def test_too_many_images_are_refused(self):
        files = [(PNG, f"{i}.png") for i in range(attachments.MAX_IMAGES_PER_TASK + 1)]
        self.assertEqual(self.upload(*files).status_code, 400)
        ids = [self.store() for _ in range(attachments.MAX_IMAGES_PER_TASK + 1)]
        self.assertEqual(self.queue(command="x", agent="painter", attachment_ids=ids).status_code, 400)

    def test_images_are_refused_for_an_agent_that_runs_text_literally(self):
        response = self.queue(command="ls", agent="shell", attachment_ids=[self.store()])
        self.assertEqual(response.status_code, 400)
        self.assertIn("can’t take images", response.get_json()["error"])
        self.assertEqual(db.get_tasks(10), [])

    def test_bad_or_unknown_attachment_ids_queue_nothing(self):
        self.assertEqual(self.queue(command="x", agent="painter", attachment_ids="abc").status_code, 400)
        self.assertEqual(self.queue(command="x", agent="painter", attachment_ids=["nope"]).status_code, 400)
        self.assertEqual(db.get_tasks(10), [])

    def test_pages_tell_the_composer_which_agents_take_images(self):
        described = {a["name"]: a["accepts_images"] for a in dashboard.describe_agents()}
        self.assertFalse(described["shell"])
        self.assertTrue(described["opencode"])


class ConversationTests(AttachmentTestCase):
    def setUp(self):
        super().setUp()
        self.zerp = tempfile.mkdtemp(prefix="zerp-", dir=TMP_DIR)
        chat_store.save_project("Zerp", self.zerp)

    def scripted(self, *intents):
        script = list(intents)
        resolver = SimpleNamespace(resolve=lambda text, snapshot: script.pop(0) if script else None)
        return Conversation(resolver, None, ["painter", "shell"])

    def test_images_with_a_caption_are_queued_with_that_request(self):
        conv = self.scripted(Intent("delegate", agent="painter", project="zerp", prompt="match this design"))
        ids = [self.store(), self.store()]
        [reply] = conv.handle_images(CHAT, ids, "make the page match this design")
        [task] = db.get_tasks(10)
        self.assertEqual([a["id"] for a in db.get_task_attachments(task["id"])], ids)
        self.assertIn("📎 2 images attached", reply.text)

    def test_images_sent_alone_wait_for_the_next_request(self):
        conv = self.scripted(Intent("delegate", agent="painter", project="zerp", prompt="what is this?"),
                             Intent("delegate", agent="painter", project="zerp", prompt="and now?"))
        image = self.store()
        [held] = conv.handle_images(CHAT, [image])
        self.assertIn("1 image ready", held.text)
        self.assertEqual(db.get_tasks(10), [])

        conv.handle_text(CHAT, "what is this?")
        conv.handle_text(CHAT, "and now?")
        later, first = db.get_tasks(10)
        self.assertEqual(len(db.get_task_attachments(first["id"])), 1)
        self.assertEqual(db.get_task_attachments(later["id"]), [])       # used once, not on every later task

    def test_discarding_drops_the_held_images(self):
        conv = self.scripted(Intent("delegate", agent="painter", project="zerp", prompt="what is this?"))
        [held] = conv.handle_images(CHAT, [self.store()])
        conv.handle_callback(CHAT, held.buttons[0][0].data[2:])
        conv.handle_text(CHAT, "what is this?")
        [task] = db.get_tasks(10)
        self.assertEqual(db.get_task_attachments(task["id"]), [])

    def test_more_images_than_a_task_takes_are_left_out_and_said_so(self):
        conv = self.scripted()
        ids = [self.store() for _ in range(attachments.MAX_IMAGES_PER_TASK + 2)]
        note, held = conv.handle_images(CHAT, ids)
        self.assertIn("left out the last 2", note.text)
        self.assertIn(f"{attachments.MAX_IMAGES_PER_TASK} images ready", held.text)

    def test_a_shell_command_does_not_swallow_held_images(self):
        conv = self.scripted()
        image = self.store()
        conv.hold_images(CHAT, [image])
        [reply] = conv.queue_explicit(CHAT, "shell", "ls", None, None)
        self.assertIn("can’t take images", reply.text)
        self.assertIsNone(db.get_attachment(image)["task_id"])
        [painted] = conv.queue_explicit(CHAT, "painter", "describe", None, self.zerp)
        self.assertIn("1 image attached", painted.text)

    def test_retrying_a_task_keeps_its_images(self):
        conv = self.scripted()
        conv.hold_images(CHAT, [self.store()])
        conv.queue_explicit(CHAT, "painter", "describe", None, self.zerp)
        [task] = db.get_tasks(10)
        service.stop_task(task["id"])
        conv._retry(CHAT, {}, task["id"])
        retried = db.get_tasks(10)[0]
        self.assertNotEqual(retried["id"], task["id"])
        self.assertEqual(len(db.get_task_attachments(retried["id"])), 1)
        self.assertEqual(len(db.get_task_attachments(task["id"])), 1)


class FakeTelegram:
    def __init__(self, files):
        self.files = files          # file_id -> bytes
        self.sent = []
        self.next_id = 900

    async def get_file(self, file_id):
        data = self.files[file_id]

        async def download_as_bytearray():
            return bytearray(data)

        return SimpleNamespace(download_as_bytearray=download_as_bytearray)

    async def send_message(self, chat_id, text, **kwargs):
        self.next_id += 1
        self.sent.append(text)
        return SimpleNamespace(message_id=self.next_id)

    async def send_chat_action(self, chat_id, action):
        return None


class TelegramTests(AttachmentTestCase):
    def setUp(self):
        super().setUp()
        db.set_config(bot.OWNER_KEY, CHAT)
        self.zerp = tempfile.mkdtemp(prefix="zerp-", dir=TMP_DIR)
        self.telegram = FakeTelegram({"f1": PNG, "f2": JPEG, "f3": PNG, "bad": b"not an image"})
        self.replies = []
        names = [*bot.AGENTS, "painter"]
        patches = [mock.patch.object(bot, "conversation", Conversation(None, RuleResolver(names), names)),
                   mock.patch.object(bot, "AGENTS", names), mock.patch.object(bot, "ALBUM_SETTLE_SECONDS", 0.01)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        bot._albums.clear()

    def update(self, update_id, file_id, caption=None, group=None, as_file=False, chat_id=CHAT):
        async def reply_text(body, **kwargs):
            self.replies.append(body)

        source = SimpleNamespace(file_id=file_id, file_size=len(self.telegram.files[file_id]), file_name="shot.png" if as_file else None)
        message = SimpleNamespace(photo=[] if as_file else [SimpleNamespace(file_id="small", file_size=1), source],
                                  document=source if as_file else None, caption=caption, media_group_id=group, reply_text=reply_text)
        update = SimpleNamespace(update_id=update_id, effective_chat=SimpleNamespace(id=int(chat_id), type="private"),
                                 message=message, effective_message=message, callback_query=None)
        return update, SimpleNamespace(bot=self.telegram, args=[])

    def deliver(self, *updates):
        async def scenario():
            for update, context in updates:
                await bot.on_images(update, context)
            for album in list(bot._albums.values()):
                await album["flush"]

        asyncio.run(scenario())

    def test_a_photo_with_a_task_caption_is_queued_with_the_image(self):
        self.deliver(self.update(1, "f1", caption=f"/task painter --dir {self.zerp} what is wrong here?"))
        [task] = db.get_tasks(10)
        self.assertEqual((task["agent"], task["command"], task["working_dir"]), ("painter", "what is wrong here?", self.zerp))
        [image] = db.get_task_attachments(task["id"])
        with open(image["path"], "rb") as handle:
            self.assertEqual(handle.read(), PNG)                   # the largest photo size, not the thumbnail
        self.assertIn("1 image attached", self.telegram.sent[0])

    def test_an_album_becomes_one_task_with_every_image(self):
        caption = f"/task painter --dir {self.zerp} compare these screens"
        self.deliver(self.update(1, "f1", caption=caption, group="g1"), self.update(2, "f2", group="g1"),
                     self.update(3, "f3", group="g1", as_file=True))
        [task] = db.get_tasks(10)
        self.assertEqual([a["mime"] for a in db.get_task_attachments(task["id"])], ["image/png", "image/jpeg", "image/png"])
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(bot._albums, {})

    def test_a_photo_without_a_caption_is_held_and_nothing_is_queued(self):
        self.deliver(self.update(1, "f1"))
        self.assertEqual(db.get_tasks(10), [])
        self.assertIn("1 image ready", self.telegram.sent[0])

    def test_a_file_that_is_not_an_image_is_refused_politely(self):
        self.deliver(self.update(1, "bad", caption="/task painter look", as_file=True))
        self.assertEqual(db.get_tasks(10), [])
        self.assertIn("I can’t use that image", self.replies[0])

    def test_a_stranger_cannot_send_images(self):
        self.deliver(self.update(1, "f1", caption="/task painter look", chat_id="6666"))
        self.assertEqual(self.replies, ["This bot is private."])
        with db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)
