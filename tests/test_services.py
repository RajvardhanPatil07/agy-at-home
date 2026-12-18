"""Tests for agy_at_home.services (systemd user units and launchd agents), offline and mocked."""

import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_at_home import services  # noqa: E402

PRINT_RUNNING = """gui/501/agy-at-home-server = {
\tactive count = 1
\tpath = /Users/u/Library/LaunchAgents/agy-at-home-server.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /bin/bash
\tworking directory = /Users/u/agy-at-home/server
\tpid = 4242
\tlast exit code = (never exited)

\tresource coalition = {
\t\tstate = active
\t}
}
"""


def done(stdout: str = "", rc: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout, "")


class LaunchdStateTest(unittest.TestCase):
    def test_states(self) -> None:
        self.assertEqual(services._launchd_state(None), "inactive")
        self.assertEqual(services._launchd_state({"state": "running"}), "active")
        self.assertEqual(services._launchd_state({"state": "spawn scheduled"}), "activating")
        self.assertEqual(services._launchd_state({"state": "not running", "last exit code": "0"}), "inactive")
        self.assertEqual(services._launchd_state({"state": "not running", "last exit code": "1"}), "failed")
        self.assertEqual(services._launchd_state({"state": "not running",
                                                  "last exit code": "(never exited)"}), "inactive")


class LaunchdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp())
        patches = [
            mock.patch.object(services, "BACKEND", "launchd"),
            mock.patch.object(services.Path, "home", return_value=self.home),
            mock.patch.object(services, "_DOMAIN", ["gui/501"]),
            mock.patch.object(services.shutil, "which", return_value="/bin/launchctl"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True)

    def _write_plist(self, unit: str = "agy-at-home-server") -> Path:
        path = services.unit_file(unit)
        with open(path, "wb") as f:
            plistlib.dump({
                "Label": unit,
                "ProgramArguments": ["/bin/bash", "/srv/serve.sh"],
                "WorkingDirectory": "/srv",
                "EnvironmentVariables": {"AGY_AT_HOME_ENV_FILE": "/cfg/server.env", "LANG": "en_US.UTF-8"},
                "StandardOutPath": str(self.home / "Library/Logs/agy-at-home/server.log"),
            }, f)
        return path

    def test_paths(self) -> None:
        self.assertEqual(services.unit_file("agy-at-home-server.service"),
                         self.home / "Library/LaunchAgents/agy-at-home-server.plist")
        self.assertEqual(services.log_file("agy-at-home-tunnel"),
                         self.home / "Library/Logs/agy-at-home/agy-at-home-tunnel.log")

    def test_show_reads_plist_and_launchctl(self) -> None:
        self._write_plist()
        with mock.patch.object(services, "_run", return_value=done(PRINT_RUNNING)) as run:
            props = services.show("agy-at-home-server.service")
        run.assert_called_with(["launchctl", "print", "gui/501/agy-at-home-server"], timeout=5)
        self.assertEqual(props["LoadState"], "loaded")
        self.assertEqual(props["ActiveState"], "active")
        self.assertEqual(props["MainPID"], "4242")
        self.assertEqual(props["WorkingDirectory"], "/srv")
        self.assertEqual(props["EnvironmentFiles"], "/cfg/server.env")
        self.assertEqual(props["Environment"], "LANG=en_US.UTF-8")
        self.assertEqual(services.log_file("agy-at-home-server"),
                         self.home / "Library/Logs/agy-at-home/server.log")

    def test_missing_unit(self) -> None:
        with mock.patch.object(services, "_run", return_value=done("", 113)):
            self.assertFalse(services.exists("agy-at-home-server"))
            self.assertEqual(services.show("agy-at-home-server"), {"LoadState": "not-found"})
            self.assertEqual(services.is_active("agy-at-home-server"), "inactive")

    def test_start_bootstraps_then_kickstarts(self) -> None:
        path = self._write_plist()
        calls = []

        def fake(cmd, timeout=15):
            calls.append(cmd)
            if cmd[:2] == ["launchctl", "print"]:
                return done("", 113)
            return done()

        with mock.patch.object(services, "_run", side_effect=fake):
            self.assertEqual(services.start(["agy-at-home-server.service"]), 0)
        self.assertIn(["launchctl", "enable", "gui/501/agy-at-home-server"], calls)
        self.assertIn(["launchctl", "bootstrap", "gui/501", str(path)], calls)
        self.assertEqual(calls[-1], ["launchctl", "kickstart", "gui/501/agy-at-home-server"])

    def test_restart_loaded_agent_kicks_it(self) -> None:
        self._write_plist()
        calls = []

        def fake(cmd, timeout=15):
            calls.append(cmd)
            return done(PRINT_RUNNING) if cmd[:2] == ["launchctl", "print"] else done()

        with mock.patch.object(services, "_run", side_effect=fake):
            self.assertEqual(services.restart(["agy-at-home-server"]), 0)
        self.assertEqual(calls[-1], ["launchctl", "kickstart", "-k", "gui/501/agy-at-home-server"])

    def test_stop_boots_out_and_disables(self) -> None:
        self._write_plist()
        calls = []

        def fake(cmd, timeout=15):
            calls.append(cmd)
            return done(PRINT_RUNNING) if cmd[:2] == ["launchctl", "print"] else done()

        with mock.patch.object(services, "_run", side_effect=fake):
            self.assertEqual(services.stop(["agy-at-home-server"]), 0)
        self.assertIn(["launchctl", "bootout", "gui/501/agy-at-home-server"], calls)
        self.assertEqual(calls[-1], ["launchctl", "disable", "gui/501/agy-at-home-server"])

    def test_logs(self) -> None:
        self._write_plist()
        log = self.home / "Library/Logs/agy-at-home/server.log"
        log.parent.mkdir(parents=True)
        log.write_text("".join(f"line {i}\n" for i in range(50)))
        self.assertEqual(services.read_logs(["agy-at-home-server"], 3), "line 47\nline 48\nline 49")
        self.assertEqual(services.logs_argv(["agy-at-home-server"], 10, follow=True),
                         ["tail", "-n", "10", "-F", str(log)])
        self.assertIn("kickstart -k", services.try_restart_hint("agy-at-home-server.service"))

    def test_owns_pid_walks_up_to_the_main_process(self) -> None:
        self._write_plist()

        def fake(cmd, timeout=15):
            if cmd[:2] == ["launchctl", "print"]:
                return done(PRINT_RUNNING)
            if cmd[:3] == ["ps", "-o", "ppid="]:
                return done({"5000": "4242\n", "6000": "1\n"}.get(cmd[-1], ""))
            return done()

        with mock.patch.object(services, "_run", side_effect=fake):
            self.assertTrue(services.owns_pid("agy-at-home-server", 4242))
            self.assertTrue(services.owns_pid("agy-at-home-server", 5000))
            self.assertFalse(services.owns_pid("agy-at-home-server", 6000))
            self.assertFalse(services.owns_pid("agy-at-home-server", None))


class SystemdTest(unittest.TestCase):
    def setUp(self) -> None:
        p = mock.patch.object(services, "BACKEND", "systemd")
        p.start()
        self.addCleanup(p.stop)

    def test_unit_file_uses_xdg_config_home(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/cfg"}):
            self.assertEqual(services.unit_file("agy-at-home-server"),
                             Path("/cfg/systemd/user/agy-at-home-server.service"))
        self.assertIsNone(services.log_file("agy-at-home-server"))

    def test_is_active_and_show(self) -> None:
        with mock.patch.object(services, "_run", return_value=done("active\n")):
            self.assertEqual(services.is_active("agy-at-home-server"), "active")
        out = "LoadState=loaded\nActiveState=active\nMainPID=7\nWorkingDirectory=/srv\n"
        with mock.patch.object(services, "_run", return_value=done(out)):
            self.assertEqual(services.show("agy-at-home-server")["MainPID"], "7")

    def test_control_commands(self) -> None:
        with mock.patch.object(services, "_run", return_value=done()), \
                mock.patch.object(services.subprocess, "run", return_value=done()) as run:
            services.start(["a.service", "b.service"])
            services.stop(["a.service"])
            services.restart(["a.service"])
        self.assertEqual(run.call_args_list[0].args[0],
                         ["systemctl", "--user", "enable", "--now", "a.service", "b.service"])
        self.assertEqual(run.call_args_list[1].args[0], ["systemctl", "--user", "disable", "--now", "a.service"])
        self.assertEqual(run.call_args_list[2].args[0], ["systemctl", "--user", "restart", "a.service"])

    def test_logs_argv(self) -> None:
        self.assertEqual(services.logs_argv(["a", "b"], 20),
                         ["journalctl", "--user", "-u", "a", "-u", "b", "-n", "20", "--no-pager"])
        self.assertEqual(services.logs_argv(["a"], 5, follow=True),
                         ["journalctl", "--user", "-u", "a", "-n", "5", "-f"])


if __name__ == "__main__":
    unittest.main()
