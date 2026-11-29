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
                mock.patch("agents.subprocess.run", return_value=_completed()) as run:
            output, response, code = agent.run("--help me refactor")
        self.assertEqual(run.call_args.args[0], ["claude", "-p", "--allowedTools", "Bash,Edit", "--", "--help me refactor"])
        self.assertEqual((output, response, code), ("done", "done", 0))

    def test_opencode_passes_its_permission_args(self):
        agent = agents.OpencodeAgent(args=["--auto"])
        with mock.patch("agents.shutil.which", return_value="/usr/bin/opencode"), \
                mock.patch("agents.subprocess.run", return_value=_completed()) as run:
            agent.run("fix the tests")
        self.assertEqual(run.call_args.args[0], ["opencode", "run", "--auto", "--", "fix the tests"])

    def test_timeout_is_reported_instead_of_returning_nothing(self):
        agent = agents.CliAgent("claude", "claude", ["-p"], timeout=5)
        with mock.patch("agents.shutil.which", return_value="/usr/bin/claude"), \
                mock.patch("agents.subprocess.run", side_effect=subprocess.TimeoutExpired("claude", 5)):
            output, response, code = agent.run("long task")
        self.assertEqual((output, code), ("", 124))
        self.assertIn("Timed out", response)
        self.assertIn("CLAUDE_TIMEOUT", response)


if __name__ == "__main__":
    unittest.main()
