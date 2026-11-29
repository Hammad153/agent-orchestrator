"""Agent adapter tests: unattended permission arguments and timeouts."""

import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agents  # noqa: E402


def _completed(stdout="done"):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


class DefaultPermissionTests(unittest.TestCase):
    def test_claude_can_edit_and_run_commands_without_prompting(self):
        args = agents.DEFAULT_CLAUDE_ARGS
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
        allowed = args[args.index("--allowedTools") + 1].split(",")
        for tool in ("Bash", "Edit", "Write"):
            self.assertIn(tool, allowed)

    def test_claude_is_denied_secrets_and_never_bypasses_permissions(self):
        args = agents.DEFAULT_CLAUDE_ARGS
        denied = args[args.index("--disallowedTools") + 1].split(",")
        for rule in ("Read(**/.env)", "Edit(**/.env)", "Read(~/.ssh/**)", "Bash(sudo *)"):
            self.assertIn(rule, denied)
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertNotIn("bypassPermissions", args)

    def test_codex_writes_only_inside_its_workspace(self):
        args = agents.DEFAULT_CODEX_ARGS
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)

    def test_opencode_auto_approves(self):
        self.assertIn("--auto", agents.DEFAULT_OPENCODE_ARGS)


class EnvOverrideTests(unittest.TestCase):
    def test_env_value_replaces_the_defaults(self):
        with mock.patch.dict(os.environ, {"CLAUDE_ARGS": '-p --allowedTools "Read,Grep"'}):
            self.assertEqual(agents._args_from_env("CLAUDE_ARGS", ["x"]), ["-p", "--allowedTools", "Read,Grep"])

    def test_blank_or_missing_env_keeps_the_defaults(self):
        with mock.patch.dict(os.environ, {"CLAUDE_ARGS": "  "}):
            self.assertEqual(agents._args_from_env("CLAUDE_ARGS", ["x"]), ["x"])
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(agents._args_from_env("CLAUDE_ARGS", ["x"]), ["x"])


class InvocationTests(unittest.TestCase):
    def test_cli_agent_separates_the_prompt_from_its_flags(self):
        agent = agents.CliAgent("claude", "claude", ["-p", "--allowedTools", "Bash,Edit"])
        with mock.patch("agents.shutil.which", return_value="/usr/bin/claude"), \
                mock.patch("agents._run_process", return_value=_completed()) as run:
            output, response, code = agent.run("--help me refactor")
        self.assertEqual(run.call_args.args[0], ["claude", "-p", "--allowedTools", "Bash,Edit", "--", "--help me refactor"])
        self.assertEqual((output, response, code), ("done", "done", 0))

    def test_opencode_passes_its_permission_args(self):
        agent = agents.OpencodeAgent(args=["--auto"])
        with mock.patch("agents.shutil.which", return_value="/usr/bin/opencode"), \
                mock.patch("agents._run_process", return_value=_completed()) as run:
            agent.run("fix the tests")
        self.assertEqual(run.call_args.args[0], ["opencode", "run", "--auto", "--", "fix the tests"])

    def test_timeout_is_reported_instead_of_returning_nothing(self):
        agent = agents.CliAgent("claude", "claude", ["-p"], timeout=5)
        with mock.patch("agents.shutil.which", return_value="/usr/bin/claude"), \
                mock.patch("agents._run_process", side_effect=subprocess.TimeoutExpired("claude", 5)):
            output, response, code = agent.run("long task")
        self.assertEqual((output, code), ("", 124))
        self.assertIn("Timed out", response)
        self.assertIn("CLAUDE_TIMEOUT", response)


class NativeSessionTests(unittest.TestCase):
    def run_claude(self, plan):
        agent = agents.ClaudeAgent("claude", "claude", ["-p"])
        with mock.patch("agents.shutil.which", return_value="/usr/bin/claude"), \
                mock.patch("agents._run_process", return_value=_completed()) as run:
            agent.run("do it", session=plan)
        return run.call_args.args[0]

    def test_claude_starts_a_named_conversation_then_resumes_it(self):
        agent = agents.ClaudeAgent("claude", "claude", ["-p"])
        plan = agent.new_session_plan("title")
        self.assertEqual(self.run_claude(plan), ["claude", "-p", "--session-id", plan.new_id, "--", "do it"])
        self.assertEqual(agent.session_id_after_run(plan, None), plan.new_id)
        resume = agents.SessionPlan(resume_id=plan.new_id)
        self.assertEqual(self.run_claude(resume), ["claude", "-p", "--resume", plan.new_id, "--", "do it"])
        self.assertEqual(self.run_claude(None), ["claude", "-p", "--", "do it"])

    def test_claude_recognises_a_missing_conversation(self):
        agent = agents.ClaudeAgent("claude", "claude", ["-p"])
        self.assertTrue(agent.resume_failed("No conversation found with session ID: abc", 1))
        self.assertFalse(agent.resume_failed("No conversation found with session ID: abc", 0))
        self.assertFalse(agent.resume_failed("tests failed", 1))
        # a run that did real work and merely mentions the phrase must not be repeated
        self.assertFalse(agent.resume_failed("Edited 4 files.\nNo conversation found in the logs I checked.", 1))

    def test_opencode_finds_its_session_by_title_and_folder_and_never_guesses(self):
        agent = agents.OpencodeAgent(args=["--auto"])
        rows = [{"id": "ses_a", "title": "fix · orchestrator #7", "directory": "/srv/app"},
                {"id": "ses_b", "title": "fix · orchestrator #7", "directory": "/srv/other"},
                {"id": "ses_c", "title": "something else", "directory": "/srv/app"}]
        plan = agent.new_session_plan("fix · orchestrator #7")
        with mock.patch.object(agent, "_sessions", return_value=rows):
            self.assertEqual(agent.session_id_after_run(plan, "/srv/app"), "ses_a")
            self.assertTrue(agent.can_resume("ses_c", "/srv/app"))
            self.assertFalse(agent.can_resume("ses_gone", "/srv/app"))   # a missing id would hang the CLI
        with mock.patch.object(agent, "_sessions", return_value=rows + [dict(rows[0], id="ses_dup")]):
            self.assertIsNone(agent.session_id_after_run(plan, "/srv/app"))

    def test_opencode_passes_title_or_session(self):
        agent = agents.OpencodeAgent(args=["--auto"])
        with mock.patch("agents.shutil.which", return_value="/usr/bin/opencode"), \
                mock.patch("agents._run_process", return_value=_completed()) as run:
            agent.run("go", session=agents.SessionPlan(title="t"))
            agent.run("go", session=agents.SessionPlan(resume_id="ses_a"))
        self.assertEqual(run.call_args_list[0].args[0], ["opencode", "run", "--auto", "--title", "t", "--", "go"])
        self.assertEqual(run.call_args_list[1].args[0], ["opencode", "run", "--auto", "--session", "ses_a", "--", "go"])


if __name__ == "__main__":
    unittest.main()
