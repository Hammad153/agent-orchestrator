"""Dashboard route and query tests.

Run with: make test   (or: .venv/bin/python -m unittest discover -s tests)

The background worker is disabled and the database is a throwaway file, so no
queued command is ever executed by these tests.
"""

import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402

# Point at a throwaway database before anything calls init_db().
_TMP_DIR = tempfile.mkdtemp(prefix="orchestrator-test-")
db.DB_PATH = os.path.join(_TMP_DIR, "bootstrap.db")

import app as background  # noqa: E402

background.start_background_worker = lambda: None  # never run queued commands

import dashboard  # noqa: E402

PASSWORD = "test-password"
AUTH = {"Authorization": "Basic " + base64.b64encode(f"user:{PASSWORD}".encode()).decode()}


class DashboardTestCase(unittest.TestCase):
    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".db", dir=_TMP_DIR)
        os.close(handle)
        db.DB_PATH = self.db_path
        db.init_db()
        dashboard.DASHBOARD_PASSWORD = PASSWORD
        self.client = dashboard.app.test_client()

    def tearDown(self):
        os.remove(self.db_path)

    def get(self, path):
        return self.client.get(path, headers=AUTH)

    def post(self, path, payload=None):
        return self.client.post(path, json=payload, headers=AUTH)


class AuthTests(DashboardTestCase):
    def test_pages_and_api_require_the_dashboard_password(self):
        for path in ("/", "/tasks", "/sessions", "/agents", "/api/status", "/api/tasks"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)

    def test_wrong_password_is_rejected(self):
        bad = {"Authorization": "Basic " + base64.b64encode(b"user:nope").decode()}
        self.assertEqual(self.client.get("/api/status", headers=bad).status_code, 401)


class PageTests(DashboardTestCase):
    def test_every_page_renders(self):
        task_id = db.add_task("echo hi", session_id="alpha")
        for path in ("/", "/tasks", f"/task/{task_id}", "/sessions", "/sessions/alpha", "/agents"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'id="boot"', response.data)

    def test_unknown_task_and_session_return_a_styled_404(self):
        for path in ("/task/999", "/sessions/missing"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertIn(b"Nothing lives at this address", response.data)

    def test_unknown_paths_reveal_nothing_without_the_password(self):
        for path in ("/nope", "/api/nope"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertNotIn(b"invocation", response.data)

    def test_unknown_api_route_returns_json_404(self):
        response = self.get("/api/nope")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"ok": False, "error": "not found"})

    def test_task_text_is_escaped_in_the_page_bootstrap(self):
        db.add_task("x", session_id="</script><script>alert(1)</script>")
        response = self.get("/sessions/%3C/script%3E%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"<script>alert(1)</script>", response.data)


class TaskApiTests(DashboardTestCase):
    def test_add_task_stores_every_field(self):
        response = self.post("/api/task", {
            "command": "  ls -la  ", "agent": "shell", "session_id": "alpha",
            "working_dir": "/tmp", "env_vars": {"KEY": "value"},
        })
        body = response.get_json()
        self.assertTrue(body["ok"])
        task = db.get_task_by_id(body["task_id"])
        self.assertEqual(task["command"], "ls -la")
        self.assertEqual(task["session_id"], "alpha")
        self.assertEqual(task["working_dir"], "/tmp")
        self.assertEqual(task["env_vars"], '{"KEY": "value"}')
        self.assertEqual(task["status"], "pending")

    def test_add_task_requires_a_command(self):
        response = self.post("/api/task", {"command": "   "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "command required")

    def test_follow_up_is_linked_to_its_parent(self):
        parent_id = db.add_task("first")
        child_id = self.post("/api/task", {"command": "second", "parent_task_id": parent_id}).get_json()["task_id"]
        self.assertEqual(db.get_task_by_id(child_id)["parent_task_id"], parent_id)
        children = self.get(f"/api/task/{parent_id}").get_json()["children"]
        self.assertEqual([c["id"] for c in children], [child_id])

    def test_follow_up_rejects_a_missing_or_malformed_parent(self):
        self.assertEqual(self.post("/api/task", {"command": "x", "parent_task_id": 999}).status_code, 404)
        self.assertEqual(self.post("/api/task", {"command": "x", "parent_task_id": "7"}).status_code, 400)
        self.assertEqual(self.post("/api/task", {"command": "x", "env_vars": ["A=1"]}).status_code, 400)

    def test_add_task_rejects_malformed_bodies_with_json_errors(self):
        for payload in ([1], {"command": "x", "agent": ["shell"]}, {"command": "x", "agent": None}):
            with self.subTest(payload=payload):
                response = self.post("/api/task", payload)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.get_json()["ok"])

    def test_active_filter_returns_only_queued_and_running_tasks(self):
        done = db.add_task("done")
        db.complete_task(done, output="ok")
        queued = db.add_task("queued")
        active = self.get("/api/tasks?status=active").get_json()["tasks"]
        self.assertEqual([t["id"] for t in active], [queued])

    def test_cancel_and_done_change_state(self):
        task_id = db.add_task("sleep 100")
        self.assertTrue(self.post(f"/api/task/{task_id}/cancel").get_json()["ok"])
        cancelled = db.get_task_by_id(task_id)
        self.assertEqual((cancelled["status"], cancelled["error"]), ("failed", "cancelled"))
        self.assertTrue(self.post(f"/api/task/{task_id}/done").get_json()["ok"])
        self.assertEqual(db.get_task_by_id(task_id)["status"], "completed")

    def test_task_list_keeps_its_original_shape_by_default(self):
        db.add_task("echo hi", env_vars={"SECRET": "s3cr3t"})
        body = self.get("/api/tasks").get_json()
        self.assertEqual(set(body) >= {"tasks", "agents"}, True)
        self.assertEqual(body["tasks"][0]["env_vars"], '{"SECRET": "s3cr3t"}')

    def test_compact_list_trims_long_text_and_omits_env_values(self):
        task_id = db.add_task("c" * 5000, env_vars={"SECRET": "s3cr3t"})
        db.complete_task(task_id, output="o" * 5000, response="r" * 5000)
        task = self.get("/api/tasks?compact=1").get_json()["tasks"][0]
        self.assertLessEqual(len(task["response"]), dashboard.PREVIEW_CHARS + 1)
        self.assertLessEqual(len(task["command"]), dashboard.COMMAND_PREVIEW_CHARS + 1)
        self.assertNotIn("env_vars", task)
        self.assertTrue(task["has_env"])
        self.assertNotIn("s3cr3t", str(task))

    def test_list_limit_is_clamped_and_filters_by_session(self):
        for index in range(5):
            db.add_task(f"task {index}", session_id="alpha" if index % 2 else "beta")
        self.assertEqual(len(self.get("/api/tasks?limit=2").get_json()["tasks"]), 2)
        self.assertEqual(len(self.get("/api/tasks?limit=0").get_json()["tasks"]), 5)
        self.assertEqual(len(self.get("/api/tasks?limit=abc").get_json()["tasks"]), 5)
        alpha = self.get("/api/tasks?session=alpha").get_json()["tasks"]
        self.assertEqual({t["session_id"] for t in alpha}, {"alpha"})


class StatusAndSummaryTests(DashboardTestCase):
    def test_status_counts_split_cancelled_from_failed(self):
        done, failed, cancelled = (db.add_task(name) for name in ("done", "failed", "cancelled"))
        db.add_task("queued")
        db.complete_task(done, output="ok")
        db.complete_task(failed, error="boom")
        db.complete_task(cancelled, error=db.CANCELLED_ERROR)
        body = self.get("/api/status").get_json()
        self.assertEqual(body["counts"], {"completed": 1, "failed": 1, "cancelled": 1, "pending": 1})
        self.assertEqual(body["total"], 4)
        self.assertIs(body["worker_running"], False)

    def test_worker_status_reflects_the_live_thread(self):
        original = background.worker_running
        background.worker_running = lambda: True
        try:
            self.assertIs(self.get("/api/status").get_json()["worker_running"], True)
        finally:
            background.worker_running = original

    def test_sessions_report_activity_and_latest_directory(self):
        db.add_task("old", session_id="alpha", working_dir="/old")
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET created_at=datetime('now', '-1 hour')")
        db.add_task("new", session_id="alpha", working_dir="/new")
        db.get_pending_task()  # marks the oldest pending task as running
        db.add_task("unrelated")
        sessions = self.get("/api/sessions").get_json()["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "alpha")
        self.assertEqual(sessions[0]["task_count"], 2)
        self.assertEqual((sessions[0]["running"], sessions[0]["pending"]), (1, 1))
        self.assertEqual(sessions[0]["working_dir"], "/new")

    def test_agents_describe_real_adapters_with_usage(self):
        failed = db.add_task("false", agent="shell")
        db.complete_task(failed, error="boom")
        db.register_session("alpha", agent="shell")  # placeholders are not usage
        body = self.get("/api/agents").get_json()
        shell = next(a for a in body["agents"] if a["name"] == "shell")
        self.assertTrue(shell["available"])
        self.assertEqual(shell["invocation"], "sh -c <command>")
        self.assertEqual((shell["stats"]["total"], shell["stats"]["failed"]), (1, 1))
        python = next(a for a in body["agents"] if a["name"] == "python")
        self.assertIsNone(python["stats"])
        self.assertEqual(set(body["not_installed"]) & set(dashboard.AGENTS), set())


class DeleteSessionTests(DashboardTestCase):
    def delete(self, session_id):
        return self.client.delete(f"/api/sessions/{session_id}", headers=AUTH)

    def test_delete_removes_only_that_sessions_tasks(self):
        db.add_task("a1", session_id="alpha")
        db.add_task("a2", session_id="alpha")
        keep = db.add_task("b1", session_id="beta")
        loose = db.add_task("no session")
        response = self.delete("alpha")
        self.assertEqual(response.get_json(), {"ok": True, "deleted": 2})
        self.assertEqual({t["id"] for t in db.get_tasks(50)}, {keep, loose})
        self.assertEqual(self.get("/sessions/alpha").status_code, 404)

    def test_delete_is_refused_while_a_task_is_running(self):
        db.add_task("long job", session_id="alpha")
        db.get_pending_task()  # now running
        response = self.delete("alpha")
        self.assertEqual(response.status_code, 409)
        self.assertIn("still running", response.get_json()["error"])
        self.assertEqual(len(db.get_tasks(50, session_id="alpha")), 1)

    def test_delete_unlinks_follow_ups_that_live_in_other_sessions(self):
        parent = db.add_task("parent", session_id="alpha")
        outside = db.add_task("child elsewhere", session_id="beta", parent_task_id=parent)
        loose = db.add_task("child without session", parent_task_id=parent)
        self.assertEqual(self.delete("alpha").status_code, 200)
        self.assertIsNone(db.get_task_by_id(outside)["parent_task_id"])
        self.assertIsNone(db.get_task_by_id(loose)["parent_task_id"])

    def test_delete_unknown_session_is_a_404_and_requires_auth(self):
        self.assertEqual(self.delete("missing").status_code, 404)
        db.add_task("a1", session_id="alpha")
        self.assertEqual(self.client.delete("/api/sessions/alpha").status_code, 401)
        self.assertEqual(len(db.get_tasks(50, session_id="alpha")), 1)

    def test_delete_handles_session_ids_with_special_characters(self):
        db.add_task("x", session_id="team a/b?c")
        response = self.client.delete("/api/sessions/team%20a%2Fb%3Fc", headers=AUTH)
        self.assertEqual(response.get_json(), {"ok": True, "deleted": 1})


class DeleteTaskTests(DashboardTestCase):
    def delete(self, task_id, headers=AUTH):
        return self.client.delete(f"/api/task/{task_id}", headers=headers)

    def test_delete_removes_one_task_and_keeps_its_session(self):
        gone = db.add_task("a1", session_id="alpha")
        kept = db.add_task("a2", session_id="alpha")
        self.assertEqual(self.delete(gone).get_json(), {"ok": True})
        self.assertIsNone(db.get_task_by_id(gone))
        self.assertEqual([t["id"] for t in db.get_tasks(50, session_id="alpha")], [kept])
        sessions = self.get("/api/sessions").get_json()["sessions"]
        self.assertEqual([(s["session_id"], s["task_count"]) for s in sessions], [("alpha", 1)])

    def test_delete_is_refused_while_the_task_is_running(self):
        task_id = db.add_task("long job")
        db.get_pending_task()
        response = self.delete(task_id)
        self.assertEqual(response.status_code, 409)
        self.assertIn("still running", response.get_json()["error"])
        self.assertIsNotNone(db.get_task_by_id(task_id))

    def test_deleting_a_queued_task_means_it_never_runs(self):
        task_id = db.add_task("queued")
        self.assertEqual(self.delete(task_id).status_code, 200)
        self.assertIsNone(db.get_pending_task())

    def test_follow_ups_are_reattached_to_the_deleted_tasks_parent(self):
        root = db.add_task("root")
        middle = db.add_task("middle", parent_task_id=root)
        leaf = db.add_task("leaf", parent_task_id=middle)
        self.assertEqual(self.delete(middle).status_code, 200)
        self.assertEqual(db.get_task_by_id(leaf)["parent_task_id"], root)
        self.assertEqual(self.delete(root).status_code, 200)
        self.assertIsNone(db.get_task_by_id(leaf)["parent_task_id"])

    def test_delete_unknown_task_is_a_404_and_requires_auth(self):
        self.assertEqual(self.delete(999).status_code, 404)
        self.assertEqual(self.delete(999).get_json()["error"], "task not found")
        task_id = db.add_task("x")
        self.assertEqual(self.delete(task_id, headers={}).status_code, 401)
        self.assertIsNotNone(db.get_task_by_id(task_id))


if __name__ == "__main__":
    unittest.main()
