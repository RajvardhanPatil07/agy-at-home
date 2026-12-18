"""Tests for server/seatbelt.py: profile text everywhere, real sandbox-exec runs on macOS."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import seatbelt  # noqa: E402

ON_MAC = sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec")


class ProfileTextTest(unittest.TestCase):
    def test_quoting(self) -> None:
        self.assertEqual(seatbelt.quote('/a "b"\\c'), '"/a \\"b\\"\\\\c"')
        self.assertEqual(seatbelt.regex_quote("/var/x.y+(1)"), "/var/x\\.y\\+\\(1\\)")

    def test_full_profile_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "file")
            Path(f).write_text("x")
            text = seatbelt.full_profile([td, f, td + "/missing"], [td + "/ro"], [td])
        self.assertTrue(text.startswith("(version 1)\n(allow default)\n"))
        self.assertIn(f"(subpath {seatbelt.quote(td)})", text)
        self.assertIn(f"(literal {seatbelt.quote(f)})", text)           # a file is matched exactly
        self.assertIn(f"(subpath {seatbelt.quote(td + '/missing')})", text)  # missing: can't be created
        self.assertIn('(literal "/usr/bin/sudo")', text)
        self.assertIn("(deny appleevent-send)", text)

    def test_folder_profile_network_switch(self) -> None:
        off = seatbelt.folder_profile("/w", "/h", "/t", "/var/folders/x/T/", network=False)
        on = seatbelt.folder_profile("/w", "/h", "/t", None, network=True)
        self.assertIn("(deny default)", off)
        self.assertNotIn("network-outbound", off)
        self.assertIn('"^/var/folders/x/T/(tmp\\.|xcrun_db)[^/]*$"', off)
        self.assertIn("(allow network-outbound (remote ip))", on)
        self.assertNotIn("(allow network*)", on)   # no unix sockets (docker.sock) even with network


@unittest.skipUnless(ON_MAC, "needs macOS sandbox-exec")
class SandboxExecTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.secret_dir = self.tmp / "home" / ".config" / "agy-at-home"
        self.secret_dir.mkdir(parents=True)
        (self.secret_dir / "token").write_text("TOPSECRET\n")
        self.ro = self.tmp / "home" / ".zshrc"
        self.ro.write_text("# startup\n")
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.state = self.tmp / "state"
        (self.state / "sandbox-home").mkdir(parents=True)
        (self.state / "sandbox-tmp").mkdir()
        (self.state / "passphrase").write_text("PASS\n")

    def run_in(self, profile: str, command: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-c", command],
                              capture_output=True, text=True, timeout=60, cwd=self.ws, env=env)

    def full(self) -> str:
        home = str(self.tmp / "home")
        return seatbelt.full_profile([str(self.secret_dir), str(self.state)], [str(self.ro)],
                                     [home, home + "/.config"])

    def test_full_mode_hides_and_protects(self) -> None:
        prof = self.full()
        tok = self.secret_dir / "token"
        upper = str(tok).replace("/.config/agy-at-home/", "/.CONFIG/AGY-AT-HOME/")
        self.assertNotEqual(self.run_in(prof, f"cat '{tok}'").returncode, 0)
        self.assertNotEqual(self.run_in(prof, f"cat '{upper}'").returncode, 0)
        self.assertNotEqual(self.run_in(prof, f"ln '{tok}' h").returncode, 0)
        r = self.run_in(prof, f"ln -s '{tok}' s; cat s")
        self.assertNotIn("TOPSECRET", r.stdout)
        self.assertNotEqual(self.run_in(prof, f"mv '{self.tmp}/home/.config' '{self.tmp}/home/x'").returncode, 0)
        self.assertNotEqual(self.run_in(prof, f"echo evil >> '{self.ro}'").returncode, 0)
        self.assertEqual(self.ro.read_text(), "# startup\n")
        self.assertNotEqual(self.run_in(prof, "sudo -n true").returncode, 0)
        self.assertNotEqual(self.run_in(prof, "launchctl list").returncode, 0)
        self.assertNotEqual(self.run_in(prof, "cp /bin/launchctl ./lc").returncode, 0)
        outside = subprocess.Popen(["/bin/sleep", "30"])
        try:
            r = self.run_in(prof, f"kill {outside.pid}; sleep 20 & kill $! && echo own-child-ok")
            self.assertIsNone(outside.poll())                 # can't signal a process outside
            self.assertIn("own-child-ok", r.stdout, r.stderr)
        finally:
            outside.kill()
            outside.wait()
        # Ordinary work still runs, also next to protected files
        r = self.run_in(prof, f"echo ok > f && cat f && echo hi > '{self.tmp}/home/.config/other' && echo wrote")
        self.assertEqual(r.stdout.split(), ["ok", "wrote"], r.stderr)

    def test_folder_mode_confines_to_the_project(self) -> None:
        user_tmp = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip()
        prof = seatbelt.folder_profile(str(self.ws), str(self.state / "sandbox-home"), str(self.state / "sandbox-tmp"),
                                       os.path.realpath(user_tmp) if user_tmp else None, network=False)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.state / "sandbox-home"),
               "TMPDIR": str(self.state / "sandbox-tmp") + "/", "LANG": "en_US.UTF-8"}
        r = self.run_in(prof, "echo ok > f.txt && cat f.txt && echo h > ~/h && cat ~/h && sh -c 'echo sh'", env)
        self.assertEqual(r.stdout.split(), ["ok", "h", "sh"], r.stderr)
        self.assertNotEqual(self.run_in(prof, f"cat '{self.state}/passphrase'", env).returncode, 0)
        self.assertNotEqual(self.run_in(prof, f"ls '{self.tmp}'", env).returncode, 0)
        self.assertNotEqual(self.run_in(prof, f"ln -s '{self.state}/passphrase' p && cat p", env).returncode, 0)
        self.assertNotEqual(self.run_in(prof, "echo x > /tmp/agy-at-home-seatbelt-test", env).returncode, 0)
        r = self.run_in(prof, "f=$(mktemp) && echo made && rm \"$f\"", env)
        self.assertEqual(r.stdout.strip(), "made", r.stderr)


if __name__ == "__main__":
    unittest.main()
