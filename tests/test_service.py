"""Engine tests: real processes are started, stopped and judged."""

import os
import subprocess
import threading
import time
from unittest import mock

from support import IsolatedDbTestCase

import agents
import db
import service


def age(task_id, seconds):
    """Pretend no worker has vouched for this task for `seconds`."""
    with db.transaction() as conn:
        conn.execute("UPDATE tasks SET heartbeat_at=datetime('now', ?) WHERE id=?", (f"-{seconds} seconds", task_id))


class ExecuteTests(IsolatedDbTestCase):
    def run_shell(self, command):
        task_id = db.add_task(command, agent="shell")
        self.assertTrue(service.run_next_task())
        return db.get_task_by_id(task_id)

    def test_success_is_recorded_as_completed_with_a_start_time(self):
        task = self.run_shell("echo hello")
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["response"].strip(), "hello")
        self.assertIsNotNone(task["started_at"])
        self.assertIsNotNone(task["pid"])

    def test_non_zero_exit_is_recorded_as_failed_with_stderr(self):
        task = self.run_shell("echo partial; echo boom >&2; exit 3")
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["error"], "Exited with code 3")
        self.assertIn("partial", task["response"])
        self.assertIn("boom", task["response"])
        self.assertEqual(service.task_state(task), "failed")

    def test_unknown_agent_fails_instead_of_looking_successful(self):
        task_id = db.add_task("x", agent="nope")
        service.run_next_task()
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("Unknown agent", task["response"])

    def test_empty_queue_reports_nothing_to_do_and_beats(self):
        self.assertFalse(service.run_next_task())
        self.assertTrue(service.worker_seems_alive())

    def test_a_task_is_claimed_by_only_one_worker(self):
        db.add_task("echo once", agent="shell")
        claimed = [db.get_pending_task(), db.get_pending_task()]
        self.assertEqual(sum(1 for c in claimed if c), 1)


class StopTests(IsolatedDbTestCase):
    def start_long_task(self):
        task_id = db.add_task("sleep 30", agent="shell")
        worker = threading.Thread(target=service.run_next_task, daemon=True)
        worker.start()
        deadline = time.time() + 5
        while time.time() < deadline and not (db.get_task_by_id(task_id) or {}).get("pid"):
            time.sleep(0.05)
        return task_id, worker

    def test_stop_terminates_the_running_process_and_keeps_it_cancelled(self):
        task_id, worker = self.start_long_task()
        pid = db.get_task_by_id(task_id)["pid"]
        self.assertTrue(service.is_process_alive(pid))
        self.assertEqual(service.stop_task(task_id), "stopped")
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(service.is_process_alive(pid))
        task = db.get_task_by_id(task_id)
        # The worker's late result must not overwrite the user's cancellation.
        self.assertEqual(service.task_state(task), "cancelled")

    def test_stop_dequeues_a_task_that_has_not_started(self):
        task_id = db.add_task("echo never", agent="shell")
        self.assertEqual(service.stop_task(task_id), "dequeued")
        self.assertFalse(service.run_next_task())
        self.assertEqual(service.task_state(db.get_task_by_id(task_id)), "cancelled")

    def test_stop_reports_finished_and_missing_tasks(self):
        task_id = db.add_task("echo hi", agent="shell")
        service.run_next_task()
        self.assertEqual(service.stop_task(task_id), "not_active")
        self.assertEqual(service.stop_task(9999), "not_found")

    def test_mark_done_during_a_run_is_not_overwritten(self):
        task_id, worker = self.start_long_task()
        db.complete_task(task_id, output="Marked done by user")
        service._terminate_group(db.get_task_by_id(task_id)["pid"])
        worker.join(timeout=5)
        task = db.get_task_by_id(task_id)
        self.assertEqual((task["status"], task["output"]), ("completed", "Marked done by user"))


class ProcessIdentityTests(IsolatedDbTestCase):
    def test_a_recycled_pid_is_never_signalled(self):
        """A stale row whose pid now belongs to another process must not get that process killed."""
        task_id = db.add_task("x", agent="shell")
        db.get_pending_task()
        db.set_task_pid(task_id, os.getpid(), "not-this-process")   # our own pid, wrong start time
        task = db.get_task_by_id(task_id)
        self.assertFalse(service.task_process_alive(task))
        with mock.patch.object(service, "_terminate_group") as terminate:
            self.assertEqual(service.stop_task(task_id), "marked")
        terminate.assert_not_called()

    def test_the_real_process_is_recognised(self):
        task_id = db.add_task("x", agent="shell")
        db.get_pending_task()
        db.set_task_pid(task_id, os.getpid(), service.process_token(os.getpid()))
        self.assertTrue(service.task_process_alive(db.get_task_by_id(task_id)))

    def test_a_task_cancelled_before_its_process_starts_is_killed_on_start(self):
        task_id = db.add_task("sleep 30", agent="shell")
        claimed = db.get_pending_task()
        self.assertEqual(service.stop_task(task_id), "marked")       # claimed, no process yet
        started = time.time()
        service.execute_task(claimed)                               # the worker carries on regardless
        self.assertLess(time.time() - started, 5)                    # …but the process dies at once
        self.assertEqual(service.task_state(db.get_task_by_id(task_id)), "cancelled")

    def test_stop_never_overwrites_a_task_that_just_finished(self):
        task_id = db.add_task("echo hi", agent="shell")
        service.run_next_task()
        self.assertEqual(service.stop_task(task_id), "not_active")
        task = db.get_task_by_id(task_id)
        self.assertEqual((task["status"], task["response"].strip()), ("completed", "hi"))


class SerialisationTests(IsolatedDbTestCase):
    def test_two_tasks_in_one_session_or_folder_never_run_together(self):
        db.add_task("a", agent="claude", session_id="alpha", working_dir="/srv/app")
        db.add_task("b", agent="claude", session_id="alpha", working_dir="/srv/app")
        db.add_task("c", agent="codex", session_id="other", working_dir="/srv/app")   # same folder
        free = db.add_task("d", agent="claude", session_id="beta", working_dir="/srv/else")
        first = db.get_pending_task()
        second = db.get_pending_task()                                # a second worker
        self.assertEqual(first["command"], "a")
        self.assertEqual(second["id"], free)                          # skips b and c, runs elsewhere
        self.assertIsNone(db.get_pending_task())
        db.finish_task(first["id"], output="ok")
        self.assertEqual(db.get_pending_task()["command"], "b")


class FakeResumable(agents.AgentAdapter):
    """Stands in for an agent CLI that keeps its own conversations."""

    name = "fake"
    supports_resume = True

    def __init__(self):
        self.calls = []            # (command, plan)
        self.alive = set()         # native ids that still exist
        self.fail_resume = False
        self.counter = 0

    def new_session_plan(self, title):
        self.counter += 1
        return agents.SessionPlan(new_id=f"native-{self.counter}", title=title)

    def can_resume(self, native_id, working_dir):
        return native_id in self.alive

    def resume_failed(self, response, returncode):
        return returncode != 0 and "gone" in response

    def session_id_after_run(self, plan, working_dir):
        return plan.resume_id or plan.new_id

    def run(self, command, working_dir=None, env=None, on_start=None, session=None, images=None):
        self.calls.append((command, session))
        if session and session.resume_id and self.fail_resume:
            return "", "conversation gone", 1
        if session and session.new_id:
            self.alive.add(session.new_id)
        return "done", "did the work", 0


class ContinuationTests(IsolatedDbTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeResumable()
        agents.register(self.fake)
        self.addCleanup(lambda: agents.ADAPTERS.pop("fake", None))

    def run_task(self, command, continues=False, agent="fake", session="alpha", working_dir="/srv/app"):
        task_id = db.add_task(command, agent=agent, session_id=session, working_dir=working_dir, continues=continues)
        with mock.patch.object(agents, "_validate_working_dir", return_value=(True, None)):
            service.run_next_task()
        return db.get_task_by_id(task_id)

    def test_continue_resumes_the_agents_own_conversation(self):
        first = self.run_task("build the feature")
        self.assertIsNone(first["continuation"])
        self.assertEqual(db.get_agent_session("alpha", "fake")["native_id"], "native-1")
        second = self.run_task("now add tests", continues=True)
        command, plan = self.fake.calls[-1]
        self.assertEqual(plan.resume_id, "native-1")
        self.assertEqual(command, "now add tests")                 # the agent already remembers: nothing is pasted in
        self.assertEqual(second["continuation"], service.NATIVE)

    def test_when_the_conversation_is_gone_it_starts_fresh_and_says_so(self):
        self.run_task("build the feature")
        self.fake.alive.clear()                                    # e.g. the CLI's history was cleared
        second = self.run_task("now add tests", continues=True)
        command, plan = self.fake.calls[-1]
        self.assertIsNone(plan.resume_id)
        self.assertIn("build the feature", command)                # previous request attached instead
        self.assertIn("did the work", command)
        self.assertEqual(second["continuation"], service.CONTEXT)  # never reported as a resume

    def test_a_resume_that_fails_midway_falls_back_and_is_recorded_truthfully(self):
        self.run_task("build the feature")
        self.fake.fail_resume = True
        second = self.run_task("now add tests", continues=True)
        self.assertEqual(len(self.fake.calls), 3)                  # first task, failed resume, fresh retry
        self.assertIsNone(self.fake.calls[-1][1].resume_id)
        self.assertIn("build the feature", self.fake.calls[-1][0])
        self.assertEqual((second["status"], second["continuation"]), ("completed", service.CONTEXT))
        self.assertEqual(db.get_agent_session("alpha", "fake")["native_id"], "native-2")

    def test_a_conversation_is_never_carried_into_another_folder_or_agent(self):
        self.run_task("build the feature")
        self.assertIsNone(service.resumable_session("alpha", "fake", "/srv/other"))
        self.assertIsNone(service.resumable_session("alpha", "shell", "/srv/app"))
        self.assertIsNone(service.resumable_session("beta", "fake", "/srv/app"))
        self.assertEqual(service.resumable_session("alpha", "fake", "/srv/app"), "native-1")

    def test_a_new_unrelated_task_starts_a_new_conversation(self):
        self.run_task("build the feature")
        self.run_task("something unrelated")
        self.assertIsNone(self.fake.calls[-1][1].resume_id)
        self.assertEqual(db.get_agent_session("alpha", "fake")["native_id"], "native-2")

    def test_agents_without_resume_get_the_previous_result_as_context(self):
        self.fake.supports_resume = False
        self.run_task("build the feature")
        second = self.run_task("now add tests", continues=True)
        self.assertIn("build the feature", self.fake.calls[-1][0])
        self.assertIsNone(self.fake.calls[-1][1])
        self.assertEqual(second["continuation"], service.CONTEXT)

    def test_nothing_is_ever_appended_to_a_shell_command(self):
        """The confirmed command is exactly what runs — earlier output must never reach /bin/sh."""
        db.add_task("echo '$(touch /tmp/should-never-exist)'", agent="shell", session_id="s")
        service.run_next_task()
        with mock.patch.object(agents.ADAPTERS["shell"], "run", return_value=("", "ok", 0)) as run:
            follow = db.add_task("echo second", agent="shell", session_id="s", continues=True)
            service.run_next_task()
        self.assertEqual(run.call_args.args[0], "echo second")
        self.assertIsNone(db.get_task_by_id(follow)["continuation"])

    def test_a_failed_run_does_not_leave_a_conversation_to_resume(self):
        with mock.patch.object(self.fake, "run", return_value=("", "CLI not found: fake", 1)):
            self.run_task("build the feature")
        self.assertIsNone(db.get_agent_session("alpha", "fake"))
        self.assertIsNone(service.resumable_session("alpha", "fake", "/srv/app"))

    def test_a_timed_out_run_can_still_be_resumed(self):
        original = self.fake.run
        self.fake.run = lambda *a, **k: (original(*a, **k), ("", "Timed out", 124))[1]
        self.run_task("build the feature")
        self.assertEqual(db.get_agent_session("alpha", "fake")["native_id"], "native-1")

    def test_a_cancelled_task_is_not_rerun_after_a_failed_resume(self):
        self.run_task("build the feature")
        self.fake.fail_resume = True
        task_id = db.add_task("more", agent="fake", session_id="alpha", working_dir="/srv/app", continues=True)
        claimed = db.get_pending_task()
        original = self.fake.run

        def cancel_midway(*args, **kwargs):
            service.stop_task(task_id)
            return original(*args, **kwargs)

        self.fake.run = cancel_midway
        with mock.patch.object(agents, "_validate_working_dir", return_value=(True, None)):
            service.execute_task(claimed)
        self.assertEqual(len(self.fake.calls), 2)                 # the first task and the one resume attempt — no fresh re-run
        self.assertEqual(service.task_state(db.get_task_by_id(task_id)), "cancelled")

    def test_deleting_a_session_forgets_its_conversations(self):
        self.run_task("build the feature")
        db.delete_session("alpha")
        self.assertIsNone(db.get_agent_session("alpha", "fake"))


class ProcessTreeTests(IsolatedDbTestCase):
    def test_stop_also_kills_what_the_agent_spawned(self):
        marker = f"orch-child-{os.getpid()}-{int(time.time())}"
        task_id = db.add_task(f"sh -c 'exec -a {marker} sleep 300' & sleep 300", agent="shell")
        worker = threading.Thread(target=service.run_next_task, daemon=True)
        worker.start()
        deadline = time.time() + 5

        def find():
            return subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()

        while time.time() < deadline and not find():
            time.sleep(0.1)
        self.assertTrue(find())
        self.assertEqual(service.stop_task(task_id), "stopped")
        worker.join(timeout=6)
        time.sleep(0.3)
        self.assertEqual(find(), [])                               # the child did not outlive its task

    def test_timeout_kills_the_process_and_fails_the_task(self):
        shell = agents.ADAPTERS["shell"]
        task_id = db.add_task("sleep 30", agent="shell")
        with mock.patch.object(shell, "timeout", 1):
            service.run_next_task()
        task = db.get_task_by_id(task_id)
        self.assertEqual((task["status"], task["error"]), ("failed", "Timed out"))
        self.assertIn("TASK_TIMEOUT", task["response"])
        self.assertFalse(service.task_process_alive(task))

    def test_a_restarted_worker_clears_a_task_whose_process_is_gone(self):
        task_id = db.add_task("x", agent="shell")
        db.get_pending_task()
        db.set_task_pid(task_id, 2 ** 22 + 4321, "old")            # left "running" by a worker that died
        age(task_id, service.STALE_TASK_SECONDS + 5)
        self.assertFalse(service.run_next_task())                    # an idle worker loop reconciles
        self.assertIn("Interrupted", db.get_task_by_id(task_id)["error"])


class ReconcileTests(IsolatedDbTestCase):
    def test_running_task_whose_process_vanished_becomes_failed(self):
        task_id = db.add_task("x", agent="shell")
        db.get_pending_task()
        db.set_task_pid(task_id, 2 ** 22 + 12345)   # a pid that does not exist
        self.assertEqual(service.reconcile_interrupted(), [])       # a worker vouched for it moments ago: wait
        age(task_id, service.STALE_TASK_SECONDS + 5)
        self.assertEqual(service.reconcile_interrupted(), [task_id])
        task = db.get_task_by_id(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertIn("Interrupted", task["error"])

    def test_running_task_without_a_tracked_process_is_left_alone(self):
        db.add_task("x", agent="python")
        db.get_pending_task()
        self.assertEqual(service.reconcile_interrupted(), [])

    def test_an_orphaned_in_process_task_is_eventually_cleared_so_its_folder_is_not_blocked(self):
        task_id = db.add_task("x", agent="python", session_id="s", working_dir="/srv/app")
        waiting = db.add_task("y", agent="claude", session_id="s", working_dir="/srv/app")
        db.get_pending_task()                                     # the worker dies right after claiming
        self.assertIsNone(db.get_pending_task())                  # …and the session is blocked
        age(task_id, service.STALE_TASK_SECONDS + 5)
        self.assertEqual(service.reconcile_interrupted(), [task_id])
        self.assertEqual(db.get_pending_task()["id"], waiting)

    def test_a_stale_heartbeat_never_fails_a_task_whose_process_is_alive(self):
        task_id = db.add_task("x", agent="shell")
        db.get_pending_task()
        db.set_task_pid(task_id, os.getpid(), service.process_token(os.getpid()))
        age(task_id, 10_000)
        self.assertEqual(service.reconcile_interrupted(), [])

    def test_a_worker_vouches_for_the_task_it_is_running(self):
        task_id = db.add_task("sleep 1.3", agent="shell")
        with mock.patch.object(service, "TASK_HEARTBEAT_SECONDS", 0.2):
            worker = threading.Thread(target=service.run_next_task, daemon=True)
            worker.start()
            time.sleep(0.3)
            age(task_id, 500)                                       # make it look abandoned…
            time.sleep(0.6)
            self.assertEqual(db.get_stale_running_tasks(60), [])   # …the worker refreshed it
            worker.join(timeout=5)
        self.assertEqual(db.get_task_by_id(task_id)["status"], "completed")
