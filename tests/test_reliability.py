"""Reliability, capability and feature tests for the Orchestrator enhancement.

Covers retry/backoff, priorities, templates, schedules, dependencies, bulk
operations, health/metrics, audit trail and duplicate-worker protection.
"""

from unittest import mock

from support import IsolatedDbTestCase

import agents
import db
import service


class RetryTests(IsolatedDbTestCase):
    """Automatic retry: transient failures back off, permanent ones do not."""

    def run_shell(self, command, **kwargs):
        task_id = db.add_task(command, agent="shell", **kwargs)
        service.run_next_task()
        return db.get_task_by_id(task_id)

    def test_permanent_failure_is_not_retried(self):
        task = self.run_shell("echo boom >&2; exit 3", max_retries=5)
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["error"], "Exited with code 3")
        self.assertEqual(task["retry_count"], 0)

    def test_timeout_is_permanent_not_retried(self):
        shell = agents.ADAPTERS["shell"]
        task_id = db.add_task("sleep 10", agent="shell", max_retries=5)
        with mock.patch.object(shell, "timeout", 1):
            service.run_next_task()
        task = db.get_task_by_id(task_id)
        # A timeout means the task needed more time: a genuine failure, not retried.
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["error"], "Timed out")
        self.assertEqual(task["retry_count"], 0)

    def test_worker_error_is_retried_with_backoff(self):
        task_id = db.add_task("x", agent="shell", max_retries=1)
        # An adapter bug raises -> "Worker error" -> transient -> retried.
        with mock.patch.object(agents, "run_task_command", side_effect=RuntimeError("adapter boom")):
            service.run_next_task()
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["retry_count"], 1)
        self.assertIsNotNone(task["next_retry_at"])
        # Force the retry now: still raises, so budget is then exhausted.
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET next_retry_at=NULL WHERE id=?", (task_id,))
        with mock.patch.object(agents, "run_task_command", side_effect=RuntimeError("adapter boom")):
            service.run_next_task()
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("Worker error", task["error"])
        self.assertEqual(task["retry_count"], 1)

    def test_cancelled_task_is_not_retried(self):
        task_id = db.add_task("sleep 30", agent="shell")
        db.get_pending_task()
        service.stop_task(task_id)
        task = db.get_task_by_id(task_id)
        self.assertEqual(service.task_state(task), "cancelled")
        self.assertIsNone(db.get_pending_task())  # nothing requeued

    def test_completed_task_is_not_retried(self):
        task = self.run_shell("echo ok", max_retries=5)
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["retry_count"], 0)


class PriorityTests(IsolatedDbTestCase):
    """Higher priority first, FIFO within equal priority, locks preserved."""

    def test_high_priority_runs_before_normal(self):
        normal = db.add_task("echo normal", agent="shell", priority="normal")
        high = db.add_task("echo high", agent="shell", priority="high")
        low = db.add_task("echo low", agent="shell", priority="low")
        self.assertEqual(db.get_pending_task()["id"], high)
        self.assertEqual(db.get_pending_task()["id"], normal)
        self.assertEqual(db.get_pending_task()["id"], low)

    def test_fifo_within_equal_priority(self):
        a = db.add_task("a", agent="shell", priority="high")
        b = db.add_task("b", agent="shell", priority="high")
        db.add_task("c", agent="shell", priority="normal")
        self.assertEqual(db.get_pending_task()["id"], a)
        self.assertEqual(db.get_pending_task()["id"], b)

    def test_priority_never_bypasses_session_lock(self):
        db.add_task("a", agent="shell", session_id="s", priority="low")
        db.add_task("b", agent="shell", session_id="s", priority="high")
        # High priority wins even though it was inserted second.
        first = db.get_pending_task()
        self.assertEqual(first["id"], 2)
        self.assertIsNone(db.get_pending_task())  # session s is now locked
        db.finish_task(first["id"], output="ok")
        self.assertEqual(db.get_pending_task()["id"], 1)

    def test_default_priority_is_normal(self):
        task_id = db.add_task("echo x", agent="shell")
        self.assertEqual(db.get_task_by_id(task_id)["priority"], "normal")


class TemplateTests(IsolatedDbTestCase):
    """Task templates: CRUD, execution with overrides, secret redaction."""

    def test_template_crud_and_execution(self):
        tid = db.add_template("nightly tests", "pytest", agent="shell",
                              working_dir="/tmp", env_vars={"API_KEY": "secret"})
        self.assertIsInstance(tid, int)
        template = db.get_template(tid)
        self.assertEqual(template["name"], "nightly tests")
        self.assertEqual(template["command"], "pytest")
        # Listing redacts the secret value.
        listed = db.list_templates()[0]
        self.assertIn("API_KEY", listed["env_vars"])
        self.assertEqual(listed["env_vars"]["API_KEY"], "••••••••")
        # Execution creates a task with the stored command (env applied server-side).
        task_id = db.execute_template(tid, {})
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["command"], "pytest")
        self.assertEqual(db.get_task_by_id(task_id)["env_vars"], '{"API_KEY": "secret"}')

    def test_execution_overrides_command_and_agent(self):
        tid = db.add_template("tpl", "echo one", agent="shell")
        task_id = db.execute_template(tid, {"command": "echo two", "agent": "python"})
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["command"], "echo two")
        self.assertEqual(task["agent"], "python")

    def test_update_and_delete_template(self):
        tid = db.add_template("tpl", "echo one", agent="shell")
        self.assertTrue(db.update_template(tid, name="renamed", priority="high"))
        self.assertEqual(db.get_template(tid)["name"], "renamed")
        self.assertEqual(db.get_template(tid)["priority"], "high")
        self.assertTrue(db.delete_template(tid))
        self.assertIsNone(db.get_template(tid))


class ScheduleTests(IsolatedDbTestCase):
    """Persistent cron schedules: validation, next run, no duplicate dispatch."""

    def test_cron_validation(self):
        self.assertTrue(db.validate_cron("0 23 * * *"))
        self.assertTrue(db.validate_cron("*/15 * * * *"))
        self.assertFalse(db.validate_cron("not a cron"))
        self.assertFalse(db.validate_cron(""))

    def test_schedule_computes_next_run(self):
        sid = db.add_schedule("nightly", "0 0 * * *", "echo hi", agent="shell")
        schedule = db.get_schedule(sid)
        self.assertIsNotNone(schedule["next_run_at"])
        self.assertTrue(schedule["enabled"])

    def test_due_schedule_dispatched_once(self):
        sid = db.add_schedule("due now", "* * * * *", "echo sched", agent="shell")
        with db.transaction() as conn:
            conn.execute("UPDATE task_schedules SET next_run_at=datetime('now') WHERE id=?", (sid,))
        created = db.dispatch_due_schedules()
        self.assertEqual(len(created), 1)
        # Second dispatch: next_run advanced, nothing due.
        self.assertEqual(db.dispatch_due_schedules(), [])
        task = db.get_task_by_id(created[0])
        self.assertEqual(task["command"], "echo sched")

    def test_disabled_schedule_not_dispatched(self):
        sid = db.add_schedule("off", "* * * * *", "echo x", agent="shell", enabled=False)
        with db.transaction() as conn:
            conn.execute("UPDATE task_schedules SET next_run_at=datetime('now') WHERE id=?", (sid,))
        self.assertEqual(db.dispatch_due_schedules(), [])


class DependencyTests(IsolatedDbTestCase):
    """Conditional execution: always / on_success / on_failure, no cycles."""

    def test_on_success_runs_only_when_parent_completed(self):
        parent = db.add_task("parent", agent="shell")
        child = db.add_task("child", agent="shell", depends_on_task_id=parent,
                            dependency_condition="on_success")
        # Parent itself is claimable; the dependent child is blocked.
        self.assertEqual(db.get_pending_task()["id"], parent)
        self.assertIsNone(db.get_pending_task())
        db.finish_task(parent, output="ok")
        self.assertEqual(db.get_pending_task()["id"], child)

    def test_on_failure_runs_only_when_parent_failed(self):
        parent = db.add_task("parent", agent="shell")
        child = db.add_task("child", agent="shell", depends_on_task_id=parent,
                            dependency_condition="on_failure")
        self.assertEqual(db.get_pending_task()["id"], parent)
        self.assertIsNone(db.get_pending_task())
        db.finish_task(parent, output="ok")
        self.assertIsNone(db.get_pending_task())
        # A failed parent unblocks the dependent.
        db.complete_task(parent, error="boom")
        self.assertEqual(db.get_pending_task()["id"], child)

    def test_always_runs_once_parent_reaches_any_final_state(self):
        parent = db.add_task("parent", agent="shell")
        child = db.add_task("child", agent="shell", depends_on_task_id=parent,
                            dependency_condition="always")
        self.assertEqual(db.get_pending_task()["id"], parent)
        self.assertIsNone(db.get_pending_task())
        db.finish_task(parent, error="boom")
        self.assertEqual(db.get_pending_task()["id"], child)

    def test_cycle_prevention(self):
        a = db.add_task("a", agent="shell")
        b = db.add_task("b", agent="shell", depends_on_task_id=a)
        # b -> a, so a -> b would cycle.
        self.assertFalse(db.set_task_dependency(a, b, "always"))
        self.assertIsNone(db.get_task_by_id(a)["depends_on_task_id"])

    def test_self_dependency_rejected(self):
        a = db.add_task("a", agent="shell")
        self.assertFalse(db.set_task_dependency(a, a, "always"))

    def test_deleted_parent_does_not_block_forever(self):
        parent = db.add_task("parent", agent="shell")
        child = db.add_task("child", agent="shell", depends_on_task_id=parent,
                            dependency_condition="on_success")
        db.delete_task(parent)
        self.assertEqual(db.get_pending_task()["id"], child)


class BulkTests(IsolatedDbTestCase):
    """Bulk operations: running tasks stopped before delete, manual retry."""

    def test_cancel_dequeues_and_retry_requeues(self):
        queued = db.add_task("sleep 100", agent="shell")
        self.assertEqual(service.stop_task(queued), "dequeued")
        self.assertEqual(service.task_state(db.get_task_by_id(queued)), "cancelled")
        failed = db.add_task("exit 3", agent="shell")
        service.run_next_task()
        self.assertTrue(db.reset_task_for_retry(failed))
        self.assertEqual(db.get_task_by_id(failed)["status"], "pending")

    def test_delete_stops_running_first(self):
        running = db.add_task("sleep 100", agent="shell")
        db.get_pending_task()
        self.assertEqual(service.task_state(db.get_task_by_id(running)), "running")
        service.stop_task(running)  # bulk delete stops before deleting
        self.assertTrue(db.delete_task(running))
        self.assertIsNone(db.get_task_by_id(running))


class ObservabilityTests(IsolatedDbTestCase):
    """Health endpoint accuracy, metrics correctness, audit integrity."""

    def test_health_shape(self):
        health = db.get_health()
        for key in ("status", "dashboard_available", "worker_operational", "queue_lease_owner",
                    "workers", "queue_depth", "running_tasks", "failed_tasks",
                    "registered_agents", "scheduler"):
            self.assertIn(key, health)
        self.assertTrue(health["dashboard_available"])
        self.assertIsInstance(health["queue_depth"], int)

    def test_metrics_shape(self):
        metrics = db.get_metrics()
        for key in ("tasks_by_status", "total_tasks", "pending", "running", "failed",
                    "completed", "cancelled", "total_retries", "agents", "workers",
                    "scheduler"):
            self.assertIn(key, metrics)
        self.assertIsInstance(metrics["scheduler"]["schedules"], int)

    def test_audit_events_recorded(self):
        before = len(db.get_audit_log(1000))
        tid = db.add_task("audited", agent="shell", actor="web")
        db.get_pending_task()
        service.stop_task(tid)
        events = db.get_audit_log(1000)
        self.assertGreater(len(events), before)
        actions = {e["action"] for e in events}
        self.assertIn("task_created", actions)
        self.assertIn("task_cancelled", actions)

    def test_worker_lease_single_owner(self):
        self.assertTrue(db.claim_queue_lease("worker-1"))
        self.assertFalse(db.claim_queue_lease("worker-2"))  # worker-1 holds it
        self.assertEqual(db.queue_lease_owner(), "worker-1")
        db.release_queue_lease("worker-1")
        self.assertTrue(db.claim_queue_lease("worker-2"))  # free now
        self.assertEqual(db.queue_lease_owner(), "worker-2")
