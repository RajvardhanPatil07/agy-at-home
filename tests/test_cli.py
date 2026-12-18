"""CLI tests for `bin/agy-at-home` with a fake bridge (no browser, no network).

Run: python3 -m unittest tests.test_cli -v
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

# Never pick up this machine's own MCP server (a sandboxed one changes the paths the model sees).
os.environ["AGY_AT_HOME_SERVER_UNIT"] = "agyh-test-no-such-unit"
os.environ["AGY_AT_HOME_SERVER_ENV"] = "/nonexistent/agy-at-home-test/server.env"

CLI = Path(__file__).resolve().parent.parent / "bin" / "agy-at-home"
# Run the launcher with the interpreter running the tests: its #!/usr/bin/python3 line is
# rewritten at install time, and macOS ships Python 3.9 there.
RUN_CLI = [sys.executable, "-I", str(CLI)]

FAKE_BRIDGE = textwrap.dedent("""\
    #!/bin/bash
    echo "[agy-at-home] args: $*" >&2
    n=$(( $(cat "$AGY_AT_HOME_CACHE/n" 2>/dev/null || echo 0) + 1 ))
    mkdir -p "$AGY_AT_HOME_CACHE"
    echo $n > "$AGY_AT_HOME_CACHE/n"
    echo "[agy-at-home 00:00:00] q$n: opening a new chat for $PWD" >&2
    echo "[agy-at-home] chat: https://gemini.google.com/app/fakecli" >&2
    q=$(cat)
    echo "$q" > "$AGY_AT_HOME_CACHE/last-question"
    q=$(echo "$q" | tail -n 1)
    sleep 0.2
    L="$AGY_AT_HOME_ACTIVITY"
    echo "{\\"id\\":\\"t1\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"start\\",\\"args\\":{\\"path\\":\\"$PWD/app.py\\"}}" >> "$L"
    echo "{\\"id\\":\\"t1\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"end\\",\\"ok\\":true,\\"preview\\":\\"ok\\"}" >> "$L"
    echo "{\\"id\\":\\"t2\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"pytest\\",\\"cwd\\":\\"$PWD\\"}}" >> "$L"
    echo "{\\"id\\":\\"t2\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"end\\",\\"ok\\":false,\\"preview\\":\\"err\\"}" >> "$L"
    sleep 1.2
    [ "$q" = "fail" ] && { echo "[agy-at-home] error: boom" >&2; exit 3; }
    echo "final answer: $q"
""")


class CLITest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()   # macOS: /var is a symlink to /private/var
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        fake = self.tmp / "fake-bridge"
        fake.write_text(FAKE_BRIDGE)
        fake.chmod(0o755)
        browser = self.tmp / "fake-browser"
        browser.write_text("#!/bin/bash\nexit 0\n")
        browser.chmod(0o755)
        self.env = dict(
            os.environ,
            AGY_AT_HOME_BRIDGE=str(fake),
            AGY_AT_HOME_ACTIVITY=str(self.tmp / "activity.jsonl"),
            AGY_AT_HOME_CACHE=str(self.tmp / "cache"),
            AGY_AT_HOME_AGENT_BROWSER=str(browser),
            AGY_AT_HOME_CDP_PORT="1",
            AGY_AT_HOME_CONFIG=str(self.tmp / "no-config"),
        )
        self.env.pop("AGY_AT_HOME_WINDOW", None)

    def run_cli(self, *args, **kwargs):
        if "input" not in kwargs:
            kwargs["stdin"] = subprocess.DEVNULL   # like an agent harness; a test runner's pipe must not be read
        return subprocess.run(
            [*RUN_CLI, *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
            **kwargs,
        )

    def test_ask_stdout_answer_only_and_stderr_tools(self):
        r = self.run_cli("ask", "-C", str(self.proj), "hello world")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "final answer: hello world")
        self.assertIn("--task", r.stderr)
        self.assertIn(f"read  {self.proj}/app.py", r.stderr)
        self.assertIn("$ pytest", r.stderr)

    def test_ask_adds_piped_input_to_the_question(self):
        r = self.run_cli("ask", "-C", str(self.proj), "review this", input="diff --git a/x b/x\n+new line\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = (self.tmp / "cache" / "last-question").read_text()
        self.assertIn("review this", sent)
        self.assertIn("<stdin>\ndiff --git a/x b/x\n+new line\n</stdin>", sent)

    def test_ask_reads_the_question_from_stdin(self):
        r = self.run_cli("ask", "-C", str(self.proj), input="question from a pipe\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("question from a pipe", (self.tmp / "cache" / "last-question").read_text())

    def test_ask_quiet_hides_progress_and_tools(self):
        r = self.run_cli("ask", "-C", str(self.proj), "-q", "quiet test")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "final answer: quiet test")
        self.assertEqual(r.stderr, "")

    def test_ask_continue_sends_followup_note(self):
        r1 = self.run_cli("ask", "-C", str(self.proj), "first question")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self.run_cli("ask", "-C", str(self.proj), "-c", "second question")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), "final answer: second question")
        sent = (self.tmp / "cache" / "last-question").read_text()
        self.assertIn("/.agy-at-home/answers/q1.md", sent)
        self.assertNotIn("q2.md", sent)

    def test_ask_chat_mode_drops_task_flag(self):
        r = self.run_cli("ask", "-C", str(self.proj), "--chat", "chat only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("--task", r.stderr)

    def test_ask_failing_bridge_returns_exit_code(self):
        r = self.run_cli("ask", "-C", str(self.proj), "fail")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout, "")
        self.assertIn("exit 3", r.stderr)

    def test_ask_missing_folder_is_a_usage_error(self):
        r = self.run_cli("ask", "-C", str(self.tmp / "nope"), "hello")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not a folder", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_cache_writes_replace_symlinks_instead_of_following_them(self):
        cache = self.tmp / "cache"
        (cache / "cli-last").mkdir(parents=True)
        target = self.tmp / "victim"
        target.write_text("keep")
        os.symlink(target, cache / "agent.log")
        r = self.run_cli("ask", "-C", str(self.proj), "hello")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual(oct(cache.stat().st_mode & 0o777), "0o700")
        for f in (cache / "cli-last").iterdir():
            self.assertFalse(f.is_symlink())

    def test_config_t3_output(self):
        r = self.run_cli("config", "t3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"agy-at-home"', r.stdout)
        self.assertIn('"displayName": "AGY at Home"', r.stdout)
        self.assertIn(f'"commandPath": "{CLI}"', r.stdout)
        self.assertIn('"acp"', r.stdout)

    def test_version(self):
        r = self.run_cli("--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "agy-at-home 0.8.1")

    def test_help_and_uninstall_help(self):
        r = self.run_cli("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agy-at-home uninstall", r.stdout)
        r2 = self.run_cli("uninstall", "--help")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("--yes", r2.stdout)
        self.assertIn("--keep-config", r2.stdout)

    def test_server_start_and_restart_run_reset_failed_first(self):
        from unittest import mock
        from agy_at_home import cli, services

        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            rc = 1 if cmd[:3] == ["systemctl", "--user", "cat"] else 0
            return subprocess.CompletedProcess(cmd, rc, "", "")

        with (
            mock.patch.object(services, "BACKEND", "systemd"),
            mock.patch.object(cli.config, "server_install", return_value={"unit": "agy-at-home-server"}),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            self.assertEqual(cli._cmd_server(["start"]), 0)
            self.assertEqual(cli._cmd_server(["restart"]), 0)

        self.assertIn(["systemctl", "--user", "reset-failed", "agy-at-home-server"], calls)
        reset_idx = calls.index(["systemctl", "--user", "reset-failed", "agy-at-home-server"])
        enable_idx = calls.index(["systemctl", "--user", "enable", "--now", "agy-at-home-server"])
        self.assertLess(reset_idx, enable_idx)
        restart_idx = calls.index(["systemctl", "--user", "restart", "agy-at-home-server"])
        last_reset_idx = len(calls) - 1 - calls[::-1].index(["systemctl", "--user", "reset-failed", "agy-at-home-server"])
        self.assertLess(last_reset_idx, restart_idx)

    def test_ask_honours_default_model_from_config_and_env(self):
        conf = self.tmp / "model-config"
        conf.write_text("AGY_AT_HOME_MODEL=auto\n")
        env = dict(self.env, AGY_AT_HOME_CONFIG=str(conf))
        env.pop("AGY_AT_HOME_MODEL", None)
        r = subprocess.run(
            [*RUN_CLI, "ask", "-C", str(self.proj), "hello"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--model auto", r.stderr)

        # Explicit -m code overrides AGY_AT_HOME_MODEL
        r2 = subprocess.run(
            [*RUN_CLI, "ask", "-C", str(self.proj), "-m", "code", "hello"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("--model code", r2.stderr)


if __name__ == "__main__":
    unittest.main()
