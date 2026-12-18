"""Tests for agy_at_home.hostos (process and port lookups on Linux and macOS)."""

import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_at_home import hostos  # noqa: E402


class LiveLookupTest(unittest.TestCase):
    """Lookups against this test process, on whichever system runs the tests."""

    def test_own_process_is_found(self) -> None:
        pid = os.getpid()
        self.assertIn(pid, hostos.list_pids())
        self.assertTrue(hostos.process_alive(pid))
        args = hostos.process_args(pid)
        self.assertTrue(args)
        self.assertIn("test", " ".join(args))
        exe = hostos.process_exe(pid)
        self.assertEqual(exe, os.path.realpath(exe))
        self.assertTrue(os.path.isfile(exe))

    def test_missing_process(self) -> None:
        self.assertFalse(hostos.process_alive(0))
        self.assertFalse(hostos.process_alive(2 ** 22 + 12345))
        self.assertIsNone(hostos.process_args(2 ** 22 + 12345))
        self.assertIsNone(hostos.process_exe(2 ** 22 + 12345))

    def test_listener_names_our_socket(self) -> None:
        tool = "lsof" if hostos.IS_MACOS else "ss"
        if not (os.path.exists("/usr/sbin/lsof") if hostos.IS_MACOS else hostos.shutil.which(tool)):
            self.skipTest(f"{tool} is not installed")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        try:
            ok, _, pid = hostos.listener(s.getsockname()[1])
        finally:
            s.close()
        self.assertTrue(ok)
        self.assertEqual(pid, os.getpid())


class LsofParseTest(unittest.TestCase):
    def _fake(self, stdout: str, rc: int = 0):
        return subprocess.CompletedProcess(["lsof"], rc, stdout=stdout, stderr="")

    def test_first_process_and_its_command(self) -> None:
        out = "p4123\ncuvicorn\nf7\np5000\ncother\n"
        with mock.patch.object(hostos.shutil, "which", return_value="/usr/sbin/lsof"), \
                mock.patch.object(hostos.subprocess, "run", return_value=self._fake(out)):
            self.assertEqual(hostos._lsof_listener(8791), (True, "uvicorn", 4123))

    def test_nothing_listening(self) -> None:
        with mock.patch.object(hostos.shutil, "which", return_value="/usr/sbin/lsof"), \
                mock.patch.object(hostos.subprocess, "run", return_value=self._fake("", rc=1)):
            self.assertEqual(hostos._lsof_listener(8791), (True, "", None))

    def test_lsof_error(self) -> None:
        with mock.patch.object(hostos.shutil, "which", return_value="/usr/sbin/lsof"), \
                mock.patch.object(hostos.subprocess, "run", return_value=self._fake("", rc=2)):
            self.assertEqual(hostos._lsof_listener(8791), (False, "", None))


class SsParseTest(unittest.TestCase):
    def test_users_field(self) -> None:
        line = 'LISTEN 0 2048 127.0.0.1:8791 0.0.0.0:* users:(("python",pid=777,fd=6))\n'
        with mock.patch.object(hostos.shutil, "which", return_value="/usr/bin/ss"), \
                mock.patch.object(hostos, "_run", return_value=line):
            self.assertEqual(hostos._ss_listener(8791), (True, "python", 777))

    def test_other_users_listener_has_no_pid(self) -> None:
        line = "LISTEN 0 2048 127.0.0.1:8791 0.0.0.0:*\n"
        with mock.patch.object(hostos.shutil, "which", return_value="/usr/bin/ss"), \
                mock.patch.object(hostos, "_run", return_value=line):
            self.assertEqual(hostos._ss_listener(8791), (True, "", None))


if __name__ == "__main__":
    unittest.main()
