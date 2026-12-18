"""Unit tests for `agy_at_home.uninstall` and `agy_at_home.doctor` (0.5.0 changes).

Every subprocess, sudo, tailscale, systemctl, socket/HTTP, and system.* call is mocked;
all filesystem operations happen strictly inside temporary directories.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agy_at_home import config, doctor, system, uninstall


class UninstallTest(unittest.TestCase):
    def setUp(self):
        backend = mock.patch.object(uninstall.services, "BACKEND", "systemd")   # these fake systemctl
        backend.start()
        self.addCleanup(backend.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.conf_dir = self.home / ".config" / "agy-at-home"
        self.unit_dir = self.home / ".config" / "systemd" / "user"
        self.cache_dir = self.home / ".cache" / "agy-at-home"
        self.state_dir = self.home / ".local" / "state" / "agy-at-home"
        self.local_lib = self.home / ".local" / "lib" / "agy-at-home"
        self.local_bin = self.home / ".local" / "bin"
        self.cf_dir = self.home / ".cloudflared"

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_STATE_HOME": str(self.home / ".local" / "state"),
                "AGY_AT_HOME_CACHE": str(self.cache_dir),
                "AGY_AT_HOME_SERVER_UNIT": "foreign-server-unit",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.addCleanup(self._tmp.cleanup)

        # Point SYSTEM_INSTALL_PATHS at non-existent temp paths by default so real /usr/local is never inspected.
        self.sys_root = Path(self._tmp.name) / "usr_local"
        self.sys_paths = (
            self.sys_root / "lib" / "agy-at-home",
            self.sys_root / "bin" / "agy-at-home",
            self.sys_root / "bin" / "agy-at-home-inbox",
        )
        self.sys_patch = mock.patch.object(uninstall, "SYSTEM_INSTALL_PATHS", self.sys_paths)
        self.sys_patch.start()
        self.addCleanup(self.sys_patch.stop)

        # Default mocks for system.* stubs and network/subprocess probes.
        self.p_refuse = mock.patch.object(system, "refuse_root", return_value=None)
        self.p_user = mock.patch.object(system, "current_user", return_value="alice")
        self.p_run_sudo = mock.patch.object(system, "run_sudo", return_value=0)
        self.p_ts_status = mock.patch.object(system, "tailscale_serve_status", return_value="")
        self.p_find_funnel = mock.patch.object(system, "find_our_funnel_ports", return_value=[])
        self.p_funnel_url = mock.patch.object(
            system,
            "funnel_url",
            side_effect=lambda dns, hp: f"https://{dns}" if hp == 443 else f"https://{dns}:{hp}",
        )
        self.p_cdp = mock.patch.object(uninstall, "_cdp_running", return_value=False)

        for p in (
            self.p_refuse,
            self.p_user,
            self.p_run_sudo,
            self.p_ts_status,
            self.p_find_funnel,
            self.p_funnel_url,
            self.p_cdp,
        ):
            p.start()
            self.addCleanup(p.stop)

    def _populate_standard_install(self):
        self.conf_dir.mkdir(parents=True)
        (self.conf_dir / "browser-profile").mkdir(exist_ok=True)
        (self.conf_dir / "config").write_text(
            f"AGY_AT_HOME_SERVER_DIR={self.home}/src/agy-at-home/server\n"
        )
        (self.conf_dir / "server.env").write_text(
            f"PUBLIC_URL=https://box.tail.ts.net\nPORT=8792\nSTATE_DIR={self.state_dir}\n"
        )
        (self.conf_dir / "setup.json").write_text(
            json.dumps(
                {
                    "done": ["requirements", "access_url", "server"],
                    "answers": {
                        "port": 8792,
                        "tunnel_type": "tailscale",
                        "funnel_https_port": 443,
                    },
                }
            )
        )
        self.unit_dir.mkdir(parents=True)
        (self.unit_dir / system.SERVER_UNIT).write_text("[Unit]\n")
        (self.unit_dir / system.TUNNEL_UNIT).write_text("[Unit]\n")
        (self.unit_dir / "foreign-server-unit.service").write_text("[Unit]\n")
        self.cache_dir.mkdir(parents=True)
        (self.cache_dir / "agent.log").write_text("log\n")
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "oauth.json").write_text("{}\n")
        self.local_lib.mkdir(parents=True)
        (self.local_lib / "cli.py").write_text("#\n")
        self.local_bin.mkdir(parents=True)
        (self.local_bin / "agy-at-home").write_text("#!/bin/sh\n")
        (self.local_bin / "agy-at-home-inbox").write_text("#!/bin/sh\n")

    def test_refuses_root_and_returns_2(self):
        self._populate_standard_install()
        with mock.patch.object(system, "refuse_root", return_value=2) as m_refuse:
            rc = uninstall.run_uninstall(yes=True)
        self.assertEqual(rc, 2)
        m_refuse.assert_called_once_with("agy-at-home uninstall")
        self.assertTrue(self.conf_dir.exists())

    def test_macos_removes_launchd_agents_and_their_logs(self):
        self._populate_standard_install()
        agents = self.home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        plist = agents / "agy-at-home-server.plist"
        plist.write_text("<plist/>\n")
        (agents / "foreign-server-unit.plist").write_text("<plist/>\n")
        logs = self.home / "Library" / "Logs" / "agy-at-home"
        logs.mkdir(parents=True)
        (logs / "agy-at-home-server.log").write_text("started\n")
        out = io.StringIO()
        with (
            mock.patch.object(uninstall.services, "BACKEND", "launchd"),
            mock.patch.object(uninstall.services, "manager_installed", return_value=True),
            mock.patch.object(uninstall.services, "is_active", return_value="inactive"),
            mock.patch.object(uninstall.services, "remove") as m_remove,
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            redirect_stdout(out),
        ):
            rc = uninstall.run_uninstall(yes=True)
        self.assertEqual(rc, 0, out.getvalue())
        m_remove.assert_called_once_with([system.SERVER_UNIT])
        self.assertFalse(plist.exists())
        self.assertTrue((agents / "foreign-server-unit.plist").exists())
        self.assertFalse(logs.exists())
        self.assertIn("Stop, disable and remove launchd agents", out.getvalue())
        self.assertNotIn("loginctl", out.getvalue())

    def test_non_tty_without_yes_prints_plan_and_exits_2(self):
        self._populate_standard_install()
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=False),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = uninstall.run_uninstall(yes=False)
        self.assertEqual(rc, 2)
        self.assertIn("AGY at Home uninstall plan:", out.getvalue())
        self.assertIn("--yes", err.getvalue())
        self.assertTrue(self.conf_dir.exists())
        self.assertTrue((self.unit_dir / system.SERVER_UNIT).exists())

    def test_interactive_default_no_cancels(self):
        self._populate_standard_install()
        out = io.StringIO()
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value=""),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            redirect_stdout(out),
        ):
            rc = uninstall.run_uninstall(yes=False)
        self.assertEqual(rc, 0)
        self.assertIn("Cancelled.", out.getvalue())
        self.assertTrue(self.conf_dir.exists())

    def test_full_uninstall_removes_units_funnel_files_and_sudo_last(self):
        self._populate_standard_install()
        # Also create fake /usr/local files and cloudflared config
        for p in self.sys_paths:
            if p.name == "agy-at-home" and p.parent.name == "lib":
                p.mkdir(parents=True)
                (p / "cli.py").write_text("#\n")
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("#!/bin/sh\n")
        self.cf_dir.mkdir(parents=True)
        (self.cf_dir / "agy-at-home.yml").write_text("tunnel: my-tunnel-id\n")
        (self.cf_dir / "other.yml").write_text("tunnel: keep-me\n")

        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["tailscale", "status", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Self": {"DNSName": "box.tail.ts.net."}}), ""
                )
            if cmd[:3] == ["tailscale", "funnel", "--https=443"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:4] == ["systemctl", "--user", "show", system.DISPLAY_UNIT]:
                return subprocess.CompletedProcess(cmd, 0, "LoadState=not-found\nActiveState=inactive\n", "")
            return subprocess.CompletedProcess(cmd, 0, "LoadState=loaded\nActiveState=active\n", "")

        out = io.StringIO()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch.object(system, "tailscale_serve_status", return_value='{"AllowFunnel":{}}'),
            mock.patch.object(system, "find_our_funnel_ports", return_value=[(443, False)]),
            mock.patch.object(
                uninstall, "_needs_sudo", side_effect=lambda p: str(p).startswith(str(self.sys_root))
            ),
            mock.patch.object(system, "run_sudo", return_value=0) as m_sudo,
            redirect_stdout(out),
        ):
            rc = uninstall.run_uninstall(yes=True)

        self.assertEqual(rc, 0)
        # Literal units disabled, reset-failed, removed, daemon-reload; foreign unit untouched
        self.assertIn(
            ["systemctl", "--user", "disable", "--now", system.SERVER_UNIT, system.TUNNEL_UNIT],
            calls,
        )
        self.assertIn(
            ["systemctl", "--user", "reset-failed", system.SERVER_UNIT, system.TUNNEL_UNIT],
            calls,
        )
        self.assertIn(["systemctl", "--user", "daemon-reload"], calls)
        self.assertFalse((self.unit_dir / system.SERVER_UNIT).exists())
        self.assertFalse((self.unit_dir / system.TUNNEL_UNIT).exists())
        self.assertTrue((self.unit_dir / "foreign-server-unit.service").exists())

        # Tailscale Funnel turned off for port 443 only; never funnel reset
        self.assertIn(["tailscale", "funnel", "--https=443", "off"], calls)
        for c in calls:
            self.assertNotIn("reset", c)

        # Cloudflare config removed, other.yml kept, delete command printed (not run)
        self.assertFalse((self.cf_dir / "agy-at-home.yml").exists())
        self.assertTrue((self.cf_dir / "other.yml").exists())
        self.assertIn("cloudflared tunnel delete my-tunnel-id", out.getvalue())

        # Cache, state, config, ~/.local removed
        self.assertFalse(self.cache_dir.exists())
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.conf_dir.exists())
        self.assertFalse(self.local_lib.exists())
        self.assertFalse((self.local_bin / "agy-at-home").exists())

        # Single sudo rm -rf for /usr/local paths
        m_sudo.assert_called_once()
        sudo_cmd = m_sudo.call_args[0][0]
        self.assertEqual(sudo_cmd[:2], ["rm", "-rf"])
        self.assertEqual(sudo_cmd[2:], [str(p) for p in self.sys_paths])

        # Manual steps printed
        text = out.getvalue()
        self.assertIn("AGY at Home", text)
        self.assertIn(f"{self.home}/src/agy-at-home", text)
        self.assertIn("sudo loginctl disable-linger alice", text)

    def test_funnel_access_denied_retries_with_sudo(self):
        self._populate_standard_install()

        def fake_run(cmd, *args, **kwargs):
            if cmd[:3] == ["tailscale", "status", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Self": {"DNSName": "box.tail.ts.net."}}), ""
                )
            if cmd[:3] == ["tailscale", "funnel", "--https=443"]:
                return subprocess.CompletedProcess(cmd, 1, "", "Access denied: serve config denied")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch.object(system, "tailscale_serve_status", return_value="{}"),
            mock.patch.object(system, "find_our_funnel_ports", return_value=[(443, False)]),
            mock.patch.object(system, "run_sudo", return_value=0) as m_sudo,
            redirect_stdout(io.StringIO()),
        ):
            rc = uninstall.run_uninstall(yes=True)

        self.assertEqual(rc, 0)
        m_sudo.assert_called_once_with(
            ["tailscale", "funnel", "--https=443", "off"],
            reason="turn off Tailscale Funnel on HTTPS port 443",
        )

    def test_funnel_shared_or_unproven_is_not_turned_off(self):
        self._populate_standard_install()
        # server.env & setup.json only prove port 443, not 8443; 443 is shared.
        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["tailscale", "status", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Self": {"DNSName": "box.tail.ts.net."}}), ""
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out = io.StringIO()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch.object(system, "tailscale_serve_status", return_value="{}"),
            mock.patch.object(system, "find_our_funnel_ports", return_value=[(443, True), (8443, False)]),
            redirect_stdout(out),
        ):
            rc = uninstall.run_uninstall(yes=True)

        self.assertEqual(rc, 0)
        for c in calls:
            self.assertFalse(c[:2] == ["tailscale", "funnel"])
        text = out.getvalue()
        self.assertIn("tailscale funnel --https=443 off", text)
        self.assertIn("tailscale funnel --https=8443 off", text)

    def test_keep_config_and_custom_profile_and_cdp_warning(self):
        self._populate_standard_install()
        custom_prof = self.home / "agy-at-home-browser"
        custom_prof.mkdir()
        (self.conf_dir / "config").write_text(f"AGY_AT_HOME_BROWSER_PROFILE={custom_prof}\n")

        out = io.StringIO()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            redirect_stdout(out),
        ):
            rc = uninstall.run_uninstall(yes=True, keep_config=True)

        self.assertEqual(rc, 0)
        self.assertTrue(self.conf_dir.exists())
        self.assertTrue(custom_prof.exists())
        self.assertFalse(self.cache_dir.exists())
        self.assertFalse(self.state_dir.exists())
        self.assertIn(str(custom_prof), out.getvalue())

        # Now without --keep-config and with CDP running: custom profile still untouched, CDP warning shown
        out2 = io.StringIO()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            mock.patch.object(uninstall, "_cdp_running", return_value=True),
            redirect_stdout(out2),
        ):
            rc2 = uninstall.run_uninstall(yes=True, keep_config=False)

        self.assertEqual(rc2, 0)
        self.assertFalse(self.conf_dir.exists())
        self.assertTrue(custom_prof.exists())
        # The profile kept outside the config folder isn't being removed, so no browser warning
        self.assertNotIn("CDP port 9226", out2.getvalue())

    def test_cdp_warning_only_when_default_profile_is_removed(self):
        self._populate_standard_install()
        (self.conf_dir / "browser-profile").mkdir(exist_ok=True)
        out = io.StringIO()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
            mock.patch.object(uninstall, "_cdp_running", return_value=True),
            redirect_stdout(out),
        ):
            uninstall.print_plan(uninstall.build_plan(keep_config=False))
        self.assertIn("CDP port 9226", out.getvalue())

    def test_never_deletes_inside_git_checkout(self):
        repo = self.home / "my-repo"
        (repo / ".git").mkdir(parents=True)
        inside_cache = repo / "cache"
        inside_cache.mkdir()
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_CACHE": str(inside_cache)}):
            plan = uninstall.build_plan()
        self.assertNotIn(inside_cache, plan.user_dirs_remove)

    def test_dotfiles_home_git_does_not_block_uninstall(self):
        self._populate_standard_install()
        (self.home / ".git").mkdir()
        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")),
        ):
            plan = uninstall.build_plan()
        self.assertIn(self.cache_dir, plan.user_dirs_remove)
        self.assertIn(self.state_dir, plan.user_dirs_remove)
        self.assertIn(self.conf_dir, plan.user_dirs_remove)
        self.assertIn(self.local_lib, plan.install_paths_plain)
        self.assertIn(self.local_bin / "agy-at-home", plan.install_paths_plain)

    def test_relative_state_dir_with_unknown_server_dir_is_skipped(self):
        self.conf_dir.mkdir(parents=True)
        (self.conf_dir / "server.env").write_text("PORT=8791\nSTATE_DIR=state\n")
        cwd_dir = Path(self._tmp.name) / "some_cwd"
        cwd_state = cwd_dir / "state"
        cwd_state.mkdir(parents=True)
        (cwd_state / "keep.txt").write_text("do not delete\n")
        old_cwd = os.getcwd()
        try:
            os.chdir(cwd_dir)
            with (
                mock.patch.dict(os.environ, {"AGY_AT_HOME_SERVER_DIR": ""}, clear=False),
                mock.patch("shutil.which", return_value=None),
            ):
                plan = uninstall.build_plan()
        finally:
            os.chdir(old_cwd)
        self.assertNotIn(Path("state"), plan.user_dirs_remove)
        self.assertNotIn(cwd_state, plan.user_dirs_remove)
        self.assertTrue(any(p == "state" for p, _ in plan.skipped_dirs))
        self.assertTrue((cwd_state / "keep.txt").exists())

    def test_unsafe_broad_removal_dirs_are_rejected(self):
        self.conf_dir.mkdir(parents=True)
        for bad in (
            Path("/"),
            self.home,
            self.home.parent,
            self.home / ".config",
            self.home / ".local" / "state",
            self.home / ".cache",
            self.home / ".local",
        ):
            self.assertFalse(uninstall._is_safe_removal_dir(bad), f"expected unsafe: {bad}")

        # Misconfigured AGY_AT_HOME_CACHE=$HOME and STATE_DIR=~/.config must be skipped with warning
        (self.home / ".config").mkdir(parents=True, exist_ok=True)
        (self.conf_dir / "server.env").write_text(f"STATE_DIR={self.home / '.config'}\n")
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_CACHE": str(self.home)}),
            mock.patch("shutil.which", return_value=None),
        ):
            plan = uninstall.build_plan()
        self.assertNotIn(self.home, plan.user_dirs_remove)
        self.assertNotIn(self.home / ".config", plan.user_dirs_remove)
        skipped_paths = {p for p, _ in plan.skipped_dirs}
        self.assertIn(str(self.home), skipped_paths)
        self.assertIn(str(self.home / ".config"), skipped_paths)

    def test_server_env_port_precedence_over_stale_setup_json(self):
        self._populate_standard_install()
        # server.env moved to 8795 + :8443; setup.json still has stale 8792 + :443
        (self.conf_dir / "server.env").write_text(
            f"PUBLIC_URL=https://box.tail.ts.net:8443\nPORT=8795\nSTATE_DIR={self.state_dir}\n"
        )
        seen_ports: list[int] = []

        def fake_find(raw, dns, port):
            seen_ports.append(port)
            return [(8443, False)] if port == 8795 else [(443, False)]

        def fake_run(cmd, *args, **kwargs):
            if cmd[:3] == ["tailscale", "status", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Self": {"DNSName": "box.tail.ts.net."}}), ""
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch.object(system, "tailscale_serve_status", return_value="{}"),
            mock.patch.object(system, "find_our_funnel_ports", side_effect=fake_find),
        ):
            plan = uninstall.build_plan()

        self.assertEqual(seen_ports, [8795])
        self.assertEqual(plan.funnel_ports_disable, [8443])
        self.assertEqual(plan.funnel_ports_manual, [])

    def test_disagreeing_server_env_and_setup_json_requires_env_proves(self):
        self._populate_standard_install()
        # server.env switched to a non-Tailscale URL on port 8795; stale setup.json still says tailscale:443
        (self.conf_dir / "server.env").write_text(
            f"PUBLIC_URL=https://mcp.example.com\nPORT=8795\nSTATE_DIR={self.state_dir}\n"
        )

        def fake_run(cmd, *args, **kwargs):
            if cmd[:3] == ["tailscale", "status", "--json"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Self": {"DNSName": "box.tail.ts.net."}}), ""
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch.object(system, "tailscale_serve_status", return_value="{}"),
            mock.patch.object(system, "find_our_funnel_ports", return_value=[(443, False)]),
        ):
            plan = uninstall.build_plan()

        self.assertEqual(plan.funnel_ports_disable, [])
        self.assertEqual(len(plan.funnel_ports_manual), 1)
        self.assertEqual(plan.funnel_ports_manual[0][0], 443)

    def test_uninstall_removes_display_unit(self):
        self._populate_standard_install()
        (self.unit_dir / system.DISPLAY_UNIT).write_text("[Unit]\n")
        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "LoadState=loaded\nActiveState=active\n", "")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/fake"),
            mock.patch("subprocess.run", side_effect=fake_run),
            redirect_stdout(io.StringIO()),
        ):
            rc = uninstall.run_uninstall(yes=True)

        self.assertEqual(rc, 0)
        self.assertIn(
            ["systemctl", "--user", "disable", "--now", system.SERVER_UNIT, system.TUNNEL_UNIT, system.DISPLAY_UNIT],
            calls,
        )
        self.assertIn(
            ["systemctl", "--user", "reset-failed", system.SERVER_UNIT, system.TUNNEL_UNIT, system.DISPLAY_UNIT],
            calls,
        )
        self.assertFalse((self.unit_dir / system.DISPLAY_UNIT).exists())


class DoctorChangesTest(unittest.TestCase):
    def _run_doctor(
        self,
        *,
        euid: int,
        health_code: int,
        port_is_ours: bool,
        unit_found: bool = True,
        unit: str = "agy-at-home-server",
    ):
        out = io.StringIO()
        fake_info = {
            "unit": unit,
            "unit_found": unit_found,
            "dir": "/tmp/server",
            "env_file": "/tmp/server.env",
            "env": {"PORT": "8791", "PATH": "/usr/local/bin:/usr/bin"},
        }

        def fake_get(url, proxy=False, timeout=5):
            if "/health" in url:
                return (health_code, '{"ok": true}' if health_code == 200 else "refused")
            return (0, "refused")

        def fake_subproc(cmd, *args, **kwargs):
            if "is-active" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "active\n", "")
            return subprocess.CompletedProcess(cmd, 0, "--task --window\n", "")

        with (
            mock.patch.object(doctor.services, "BACKEND", "systemd"),
            mock.patch("os.geteuid", return_value=euid),
            mock.patch.object(config, "server_install", return_value=fake_info),
            mock.patch.object(doctor, "_get", side_effect=fake_get),
            mock.patch.object(system, "port_is_ours", return_value=port_is_ours) as m_ours,
            mock.patch("subprocess.run", side_effect=fake_subproc),
            mock.patch("shutil.which", return_value="/usr/local/bin/agy-at-home-inbox"),
            mock.patch.object(doctor, "_browser_binary", return_value="/usr/bin/chromium"),
            mock.patch.object(doctor, "_browser_profile", return_value=Path("/tmp/no-profile")),
            # A real install's setup.json (say, a Tailscale tunnel) must not change the result.
            mock.patch.dict(os.environ, {"NO_COLOR": "1", "DISPLAY": ":0",
                                         "XDG_CONFIG_HOME": tempfile.mkdtemp()}, clear=False),
            redirect_stdout(out),
        ):
            rc = doctor.doctor(live=False)
        return rc, out.getvalue(), m_ours

    def test_doctor_warns_when_run_as_root(self):
        _, text, _ = self._run_doctor(euid=0, health_code=200, port_is_ours=True)
        self.assertIn("running as root", text)
        self.assertIn("without sudo", text)

    def test_doctor_fails_when_foreign_program_answers_health(self):
        rc, text, m_ours = self._run_doctor(euid=1000, health_code=200, port_is_ours=False)
        self.assertEqual(rc, 1)
        m_ours.assert_called_once_with(8791, unit="agy-at-home-server.service")
        self.assertIn("another program answers on http://127.0.0.1:8791/health", text)
        self.assertIn("agy-at-home setup --from server", text)
        self.assertNotIn("[  ok  ] answers on http://127.0.0.1:8791/health", text)

    def test_doctor_ok_when_our_unit_answers_health(self):
        _, text, m_ours = self._run_doctor(euid=1000, health_code=200, port_is_ours=True)
        m_ours.assert_called_once_with(8791, unit="agy-at-home-server.service")
        self.assertIn("answers on http://127.0.0.1:8791/health", text)
        self.assertNotIn("another program answers", text)

    def test_doctor_without_systemd_warns_instead_of_failing(self):
        rc, text, m_ours = self._run_doctor(euid=1000, health_code=200, port_is_ours=False, unit_found=False)
        self.assertEqual(rc, 0)
        m_ours.assert_not_called()
        self.assertIn("could not verify unit ownership without its service", text)
        self.assertNotIn("another program answers", text)

    def test_doctor_no_double_service_suffix(self):
        rc, text, m_ours = self._run_doctor(
            euid=1000, health_code=200, port_is_ours=True, unit_found=True, unit="vm-mcp.service"
        )
        self.assertEqual(rc, 0)
        m_ours.assert_called_once_with(8791, unit="vm-mcp.service")
        self.assertIn("vm-mcp.service is running", text)
        self.assertNotIn(".service.service", text)

    def test_doctor_browser_profile_reads_env_dynamically(self):
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER_PROFILE": "/tmp/custom-prof-test"}):
            self.assertEqual(doctor._browser_profile(), Path("/tmp/custom-prof-test"))


class InstallerScriptTest(unittest.TestCase):
    REPO = Path(__file__).resolve().parent.parent

    def test_help_via_relative_path_with_directory(self):
        r1 = subprocess.run(
            ["./server/install.sh", "--help"],
            cwd=self.REPO,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("Set up the AGY at Home MCP server", r1.stdout)
        self.assertNotIn("No such file", r1.stderr)

        r2 = subprocess.run(
            [f"./{self.REPO.name}/install.sh", "--help"],
            cwd=self.REPO.parent,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("Install AGY at Home", r2.stdout)
        self.assertNotIn("No such file", r2.stderr)

    def test_server_install_rejects_invalid_port(self):
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            for tool in ("uv", "bwrap", "systemctl"):
                p = fake_bin / tool
                p.write_text("#!/bin/sh\nexit 0\n")
                p.chmod(0o755)
            env = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                XDG_CONFIG_HOME=str(Path(td) / "conf"),
                XDG_STATE_HOME=str(Path(td) / "state"),
                PORT="notaport",
            )
            # A copy, so where this checkout lives doesn't matter (macOS refuses ~/Documents).
            server = Path(td) / "server"
            server.mkdir()
            shutil.copy2(self.REPO / "server" / "install.sh", server / "install.sh")
            r = subprocess.run(
                ["./server/install.sh", "https://example.ts.net", "full"],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("invalid PORT value", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("is used by another program", r.stderr)


if __name__ == "__main__":
    unittest.main()


class SkillInstallTest(unittest.TestCase):
    """install.sh writes ~/.agents/skills/agy-at-home/SKILL.md; uninstall removes only ours."""

    REPO = Path(__file__).resolve().parent.parent

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.skill = self.home / ".agents" / "skills" / "agy-at-home" / "SKILL.md"

    def _skill_block(self) -> str:
        text = (self.REPO / "install.sh").read_text()
        start = text.index('SKILL_SRC="$REPO_DIR/skills/agy-at-home/SKILL.md"')
        end = text.index('if [ "$RUN_SERVER" -eq 1 ]; then')
        return text[start:end]

    def _run_block(self) -> subprocess.CompletedProcess:
        script = f'REPO_DIR={shlex.quote(str(self.REPO))}\n' + self._skill_block()
        env = dict(os.environ, HOME=str(self.home))
        env.pop("AGY_AT_HOME_SKILLS_DIR", None)
        env.pop("AGY_AT_HOME_NO_SKILL", None)
        return subprocess.run(["sh", "-ec", script], capture_output=True, text=True, env=env)

    def test_shipped_skill_has_frontmatter_and_marker(self):
        text = (self.REPO / "skills" / "agy-at-home" / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\nname: agy-at-home\ndescription: "))
        self.assertIn(uninstall.SKILL_MARK, text)

    def test_install_writes_skill_and_refreshes_ours(self):
        r = self._run_block()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.skill.is_file())
        self.skill.write_text("old " + uninstall.SKILL_MARK)
        self._run_block()
        self.assertEqual(self.skill.read_text(), (self.REPO / "skills" / "agy-at-home" / "SKILL.md").read_text())

    def test_install_leaves_foreign_skill_alone(self):
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("someone else's skill")
        r = self._run_block()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.skill.read_text(), "someone else's skill")
        self.assertIn("left it alone", r.stdout)

    def test_uninstall_removes_only_our_skill(self):
        self.skill.parent.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            self.skill.write_text("someone else's skill")
            self.assertIsNone(uninstall._skill_file())
            self.skill.write_text("x " + uninstall.SKILL_MARK)
            self.assertEqual(uninstall._skill_file(), self.skill)
