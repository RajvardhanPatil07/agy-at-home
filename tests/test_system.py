"""Unit tests for `agy_at_home.system` (all subprocess, sudo, tailscale, systemctl, and socket calls mocked).

Run: python3 -m unittest tests.test_system -v
"""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agy_at_home import system


class SystemUserAndRootTest(unittest.TestCase):
    def test_current_user_uses_pwd_not_env(self):
        fake_pw = mock.Mock(pw_name="alice")
        with mock.patch("os.getuid", return_value=1000), \
             mock.patch("pwd.getpwuid", return_value=fake_pw), \
             mock.patch.dict(os.environ, {"USER": "spoofed"}):
            self.assertEqual(system.current_user(), "alice")

    def test_refuse_root_returns_none_for_normal_user(self):
        with mock.patch("os.geteuid", return_value=1000):
            self.assertIsNone(system.refuse_root("agy-at-home setup"))

    def test_refuse_root_names_sudo_user_and_returns_2(self):
        err = io.StringIO()
        with mock.patch("os.geteuid", return_value=0), \
             mock.patch.dict(os.environ, {"SUDO_USER": "aryan"}, clear=False), \
             redirect_stderr(err):
            rc = system.refuse_root("agy-at-home setup")
        self.assertEqual(rc, 2)
        out = err.getvalue()
        self.assertIn("aryan", out)
        self.assertIn("agy-at-home setup", out)
        self.assertIn("sudo", out.lower())
        self.assertIn("It asks for your password itself", out)
        self.assertNotIn("Setup asks", out)

    def test_refuse_root_without_sudo_user(self):
        err = io.StringIO()
        env = dict(os.environ)
        env.pop("SUDO_USER", None)
        with mock.patch("os.geteuid", return_value=0), \
             mock.patch.dict(os.environ, env, clear=True), \
             redirect_stderr(err):
            rc = system.refuse_root("agy-at-home uninstall")
        self.assertEqual(rc, 2)
        out = err.getvalue()
        self.assertIn("normal user", out)
        self.assertIn("agy-at-home uninstall", out)
        self.assertIn("It asks for your password itself", out)
        self.assertNotIn("Setup asks", out)


class RunSudoAndStreamedTest(unittest.TestCase):
    def test_run_sudo_declined_returns_minus_1(self):
        buf = io.StringIO()
        with mock.patch("subprocess.run") as run_mock, redirect_stdout(buf):
            rc = system.run_sudo(["systemctl", "enable", "tailscaled"], reason="start tailscaled",
                                 confirm_fn=lambda _p: False)
        self.assertEqual(rc, -1)
        run_mock.assert_not_called()
        self.assertIn("start tailscaled", buf.getvalue())
        self.assertIn("sudo systemctl enable tailscaled", buf.getvalue())

    def test_run_sudo_missing_sudo_returns_127(self):
        buf = io.StringIO()
        with mock.patch("shutil.which", return_value=None), \
             mock.patch("subprocess.run") as run_mock, \
             redirect_stdout(buf):
            rc = system.run_sudo(["loginctl", "enable-linger", "alice"], reason="enable linger")
        self.assertEqual(rc, 127)
        run_mock.assert_not_called()
        self.assertIn("loginctl enable-linger alice", buf.getvalue())

    def test_run_sudo_executes_attached(self):
        buf = io.StringIO()
        with mock.patch("shutil.which", return_value="/usr/bin/sudo"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as run_mock, \
             redirect_stdout(buf):
            rc = system.run_sudo(["apt-get", "update"], reason="refresh apt", confirm_fn=lambda _p: True)
        self.assertEqual(rc, 0)
        run_mock.assert_called_once_with(["/usr/bin/sudo", "apt-get", "update"])

    def test_run_streamed_echoes_lines_and_returns_output(self):
        fake_proc = mock.Mock()
        fake_proc.stdout = io.StringIO("line 1\nhttps://login.tailscale.com/a/123\n")
        fake_proc.wait.return_value = 0
        buf = io.StringIO()
        with mock.patch("subprocess.Popen", return_value=fake_proc) as popen_mock, redirect_stdout(buf):
            rc, out = system.run_streamed(["tailscale", "up"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, "line 1\nhttps://login.tailscale.com/a/123\n")
        self.assertEqual(buf.getvalue(), out)
        popen_mock.assert_called_once()


class PortHelpersTest(unittest.TestCase):
    def setUp(self):
        # These fake systemctl and ss output, so take the Linux code path on any machine.
        for p in (mock.patch.object(system.services, "BACKEND", "systemd"),
                  mock.patch.object(system.hostos, "IS_MACOS", False)):
            p.start()
            self.addCleanup(p.stop)

    def test_port_bindable_true_and_false(self):
        sock = mock.MagicMock()
        with mock.patch("socket.socket", return_value=sock):
            self.assertTrue(system.port_bindable(8791))
        sock.bind.assert_called_once_with(("127.0.0.1", 8791))
        sock.close.assert_called_once()

        sock_busy = mock.MagicMock()
        sock_busy.bind.side_effect = OSError("address already in use")
        with mock.patch("socket.socket", return_value=sock_busy):
            self.assertFalse(system.port_bindable(8791))
        sock_busy.close.assert_called_once()

    def test_listener_info_parses_ss_output(self):
        ss_out = 'LISTEN 0 2048 127.0.0.1:8791 0.0.0.0:* users:(("vm-mcp",pid=4123,fd=7))\n'
        with mock.patch("shutil.which", return_value="/usr/bin/ss"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=ss_out)):
            self.assertEqual(system.listener_info(8791), ("vm-mcp", 4123))

    def test_listener_info_unknown_when_no_users_or_no_ss(self):
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(system.listener_info(8791), ("", None))
        with mock.patch("shutil.which", return_value="/usr/bin/ss"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="LISTEN 0 128 127.0.0.1:8791 0.0.0.0:*\n")):
            self.assertEqual(system.listener_info(8791), ("", None))

    def test_is_our_server_pid_main_pid_and_cgroup(self):
        show_out = "ActiveState=active\nMainPID=500\nControlGroup=/user.slice/agy-at-home-server.service\n"
        with mock.patch("shutil.which", return_value="/usr/bin/systemctl"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=show_out)):
            self.assertTrue(system.is_our_server_pid(500))
            with mock.patch.object(Path, "read_text", return_value="0::/user.slice/agy-at-home-server.service\n"):
                self.assertTrue(system.is_our_server_pid(501))
            with mock.patch.object(Path, "read_text", return_value="0::/user.slice/other.service\n"):
                self.assertFalse(system.is_our_server_pid(999))

    def test_port_is_ours_falls_back_only_when_ss_unavailable_not_foreign_listener(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "server.env"
            env_file.write_text("PORT=8792\n")
            show_out = "ActiveState=active\nMainPID=500\nControlGroup=/user.slice/agy\n"
            # When ss is unavailable/fails -> fallback to ActiveState + server.env PORT
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SERVER_ENV": str(env_file)}), \
                 mock.patch.object(system, "port_bindable", return_value=False), \
                 mock.patch.object(system, "_ss_listener_info", return_value=(False, "", None)), \
                 mock.patch("shutil.which", return_value="/usr/bin/systemctl"), \
                 mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=show_out)):
                self.assertTrue(system.port_is_ours(8792))
                self.assertFalse(system.port_is_ours(8791))

            # When ss ran cleanly with no visible PID (foreign/root listener) -> must return False
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SERVER_ENV": str(env_file)}), \
                 mock.patch.object(system, "port_bindable", return_value=False), \
                 mock.patch.object(system, "_ss_listener_info", return_value=(True, "", None)), \
                 mock.patch("shutil.which", return_value="/usr/bin/systemctl"), \
                 mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=show_out)):
                self.assertFalse(system.port_is_ours(8792))

    def test_pick_port_free_own_and_occupied(self):
        with mock.patch.object(system, "port_bindable", return_value=True):
            c = system.pick_port(8791)
            self.assertEqual(c, system.PortChoice(port=8791, changed=False, occupied_by="", reused_own=False))

        with mock.patch.object(system, "port_bindable", return_value=False), \
             mock.patch.object(system, "port_is_ours", return_value=True):
            c = system.pick_port(8791)
            self.assertEqual(c, system.PortChoice(port=8791, changed=False, occupied_by="", reused_own=True))

        with mock.patch.object(system, "port_bindable", side_effect=lambda p: p == 8793), \
             mock.patch.object(system, "port_is_ours", return_value=False), \
             mock.patch.object(system, "listener_info", return_value=("vm-mcp", 4123)), \
             mock.patch.object(system, "_pid_systemd_unit", return_value=""):
            c = system.pick_port(8791)
            self.assertEqual(c, system.PortChoice(port=8793, changed=True, occupied_by="vm-mcp (pid 4123)", reused_own=False))

        with mock.patch.object(system, "port_bindable", return_value=False), \
             mock.patch.object(system, "port_is_ours", return_value=False), \
             mock.patch.object(system, "listener_info", return_value=("", None)):
            with self.assertRaises(RuntimeError):
                system.pick_port(8791, max_port=8793)

    def test_pick_port_names_systemd_unit_from_cgroup(self):
        cg_service = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/vm-mcp.service\n"
        with mock.patch.object(system, "port_bindable", side_effect=lambda p: p == 8792), \
             mock.patch.object(system, "port_is_ours", return_value=False), \
             mock.patch.object(system, "listener_info", return_value=("python", 1372)), \
             mock.patch.object(Path, "read_text", return_value=cg_service):
            c = system.pick_port(8791)
        self.assertEqual(c, system.PortChoice(port=8792, changed=True, occupied_by="vm-mcp.service (pid 1372)", reused_own=False))

        # Ignore user@<uid>.service wrapper and fall back to process name
        cg_user_only = "0::/user.slice/user-1000.slice/user@1000.service/init.scope\n"
        with mock.patch.object(system, "port_bindable", side_effect=lambda p: p == 8792), \
             mock.patch.object(system, "port_is_ours", return_value=False), \
             mock.patch.object(system, "listener_info", return_value=("python", 1372)), \
             mock.patch.object(Path, "read_text", return_value=cg_user_only):
            c2 = system.pick_port(8791)
        self.assertEqual(c2.occupied_by, "python (pid 1372)")

    def test_tailscale_serve_status_use_sudo(self):
        with mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="{}")) as run_mock:
            self.assertEqual(system.tailscale_serve_status(use_sudo=True), "{}")
        run_mock.assert_called_once_with(
            ["/usr/bin/sudo", "-n", "/usr/bin/tailscale", "serve", "status", "--json"],
            capture_output=True, text=True, timeout=10,
        )


class TailscaleBinaryTest(unittest.TestCase):
    def test_path_first_then_the_macos_app(self):
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"):
            self.assertEqual(system.tailscale_binary(), "/usr/bin/tailscale")
        with mock.patch("shutil.which", return_value=None), \
             mock.patch.object(system.hostos, "IS_MACOS", True), \
             mock.patch.object(system.os, "access", return_value=True):
            self.assertEqual(system.tailscale_binary(), "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        with mock.patch("shutil.which", return_value=None), \
             mock.patch.object(system.hostos, "IS_MACOS", False):
            self.assertIsNone(system.tailscale_binary())


class FunnelHelpersTest(unittest.TestCase):
    SAMPLE_JSON = json.dumps({
        "TCP": {"443": {"HTTPS": True}, "8443": {"HTTPS": True}, "10000": {"TCPForward": "127.0.0.1:5432"}},
        "Web": {
            "host.tail.ts.net:443": {
                "Handlers": {
                    "/": {"Proxy": "http://127.0.0.1:8765"},
                    "/teaser.mp4": {"Path": "/tmp/t.mp4"},
                }
            },
            "host.tail.ts.net:8443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}
            },
        },
        "AllowFunnel": {"host.tail.ts.net:443": True, "host.tail.ts.net:8443": True},
    })

    def test_proxy_target_port_variants(self):
        self.assertEqual(system.proxy_target_port({"Proxy": "http://127.0.0.1:8791"}), 8791)
        self.assertEqual(system.proxy_target_port({"Proxy": "http://127.0.0.1:8791/"}), 8791)
        self.assertEqual(system.proxy_target_port({"Proxy": "http://localhost:8792"}), 8792)
        self.assertEqual(system.proxy_target_port({"Proxy": "http://[::1]:8793/"}), 8793)
        self.assertIsNone(system.proxy_target_port({"Proxy": "https://127.0.0.1:8791"}))
        self.assertIsNone(system.proxy_target_port({"Proxy": "http://10.0.0.1:8791"}))
        self.assertIsNone(system.proxy_target_port({"Path": "/var/www"}))

    def test_parse_funnel_config_and_bad_json(self):
        empty = system.parse_funnel_config("", "host.tail.ts.net")
        self.assertEqual(set(empty.keys()), {443, 8443, 10000})
        self.assertFalse(empty[443].allow_funnel)
        self.assertEqual(empty[443].handlers, {})

        parsed = system.parse_funnel_config(self.SAMPLE_JSON, "host.tail.ts.net.")
        self.assertTrue(parsed[443].allow_funnel)
        self.assertEqual(len(parsed[443].handlers), 2)
        self.assertFalse(parsed[443].tcp_non_https)
        self.assertTrue(parsed[8443].allow_funnel)
        self.assertTrue(parsed[10000].tcp_non_https)

    def test_choose_funnel_https_port_precedence(self):
        # Reuse existing 8443 when 443 is shared and 10000 is TCPForward
        parsed = system.parse_funnel_config(self.SAMPLE_JSON, "host.tail.ts.net")
        self.assertEqual(system.choose_funnel_https_port(parsed, 8791, {8791}), (8443, "reuse"))

        # Replace stale owned port on 8443 when target moves to 8792 (prefer prev_https_port)
        self.assertEqual(system.choose_funnel_https_port(parsed, 8792, {8791}, prev_https_port=8443), (8443, "replace_stale"))

        # All three occupied by foreign things -> (None, "none")
        self.assertEqual(system.choose_funnel_https_port(parsed, 8792, set()), (None, "none"))

        # Free config -> create on 443
        free = system.parse_funnel_config("{}", "host.tail.ts.net")
        self.assertEqual(system.choose_funnel_https_port(free, 8791, set()), (443, "create"))

        # Existing "/" -> target without AllowFunnel -> create on that port
        serve_only = json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"host.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
        })
        p_serve = system.parse_funnel_config(serve_only, "host.tail.ts.net")
        self.assertEqual(system.choose_funnel_https_port(p_serve, 8791, set()), (443, "create"))

    def test_find_our_funnel_ports_marks_shared(self):
        self.assertEqual(system.find_our_funnel_ports(self.SAMPLE_JSON, "host.tail.ts.net", 8765), [(443, True)])
        self.assertEqual(system.find_our_funnel_ports(self.SAMPLE_JSON, "host.tail.ts.net", 8791), [(8443, False)])
        self.assertEqual(system.find_our_funnel_ports(self.SAMPLE_JSON, "host.tail.ts.net", 9999), [])

    def test_funnel_url(self):
        self.assertEqual(system.funnel_url("host.tail.ts.net.", 443), "https://host.tail.ts.net")
        self.assertEqual(system.funnel_url("host.tail.ts.net", 8443), "https://host.tail.ts.net:8443")
        self.assertEqual(system.funnel_url("host.tail.ts.net", 10000), "https://host.tail.ts.net:10000")


if __name__ == "__main__":
    unittest.main()
