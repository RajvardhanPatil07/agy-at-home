"""Unit tests for the reworked CLI help system and everyday commands (offline, mocked)."""

from __future__ import annotations

import contextlib

import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

# Never touch this machine's own MCP server.
os.environ["AGY_AT_HOME_SERVER_UNIT"] = "agyh-test-no-such-unit"
os.environ["AGY_AT_HOME_SERVER_ENV"] = "/nonexistent/agy-at-home-test/server.env"

from agy_at_home import VERSION, bridge, cli, commands, config, doctor, setup, system  # noqa: E402
import agy_at_home  # noqa: E402


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class HelpAndRegistryTest(unittest.TestCase):
    def _fake_update_module(self) -> types.ModuleType:
        mod = types.ModuleType("agy_at_home.update")
        mod.HELP = "Usage:\n  agy-at-home update [--check]\n\nMocked update help.\n"
        mod.main = mock.Mock(return_value=0)
        return mod

    def test_overview_has_all_groups_and_commands(self) -> None:
        rc, out, err = _run_main(["--help"])
        self.assertEqual(rc, 0, err)
        for group in ("Get started:", "Use:", "Change settings:", "Server & tunnel:", "Maintenance:"):
            self.assertIn(group, out)
        for cmd in cli.COMMANDS:
            self.assertIn(f"agy-at-home {cmd}", out)
        self.assertIn("Examples:", out)
        self.assertIn("docs/cli.md", out)

        rc2, out2, _ = _run_main(["help"])
        self.assertEqual(rc2, 0)
        self.assertEqual(out2, out)

    def test_every_command_has_help_both_ways(self) -> None:
        fake_update = self._fake_update_module()
        with mock.patch.dict(sys.modules, {"agy_at_home.update": fake_update}), \
             mock.patch.object(agy_at_home, "update", fake_update, create=True):
            for name in cli.COMMANDS:
                rc1, out1, err1 = _run_main(["help", name])
                self.assertEqual(rc1, 0, f"help {name}: {err1}")
                self.assertIn("Usage:", out1, name)

                rc2, out2, err2 = _run_main([name, "--help"])
                self.assertEqual(rc2, 0, f"{name} --help: {err2}")
                self.assertEqual(out2, out1, name)

                rc3, out3, err3 = _run_main([name, "-h"])
                self.assertEqual(rc3, 0, f"{name} -h: {err3}")
                self.assertEqual(out3, out1, name)

    def test_bridge_help_keeps_doctor_markers(self) -> None:
        rc, out, _ = _run_main(["bridge", "--help"])
        self.assertEqual(rc, 0)
        self.assertIn("--task", out)
        self.assertIn("--window", out)

    def test_update_lazy_dispatch_and_help(self) -> None:
        fake_update = self._fake_update_module()
        fake_update.main = mock.Mock(return_value=7)
        with mock.patch.dict(sys.modules, {"agy_at_home.update": fake_update}), \
             mock.patch.object(agy_at_home, "update", fake_update, create=True):
            rc, out, _ = _run_main(["help", "update"])
            self.assertEqual(rc, 0)
            self.assertIn("Mocked update help.", out)

            rc2, _, _ = _run_main(["update", "--check"])
            self.assertEqual(rc2, 7)
            fake_update.main.assert_called_once_with(["--check"])

    def test_unknown_command_suggests_close_match(self) -> None:
        rc, out, err = _run_main(["statu"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("unknown command 'statu'", err)
        self.assertIn("Did you mean:", err)
        self.assertIn("status", err)

        rc2, _, err2 = _run_main(["help", "brower"])
        self.assertEqual(rc2, 2)
        self.assertIn("unknown command 'brower'", err2)
        self.assertIn("browser", err2)


class StatusCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.conf = self.tmp / "config"
        self.conf.write_text("AGY_AT_HOME_MODEL=fast\nAGY_AT_HOME_ACCOUNT=user@example.com\nAGY_AT_HOME_CONNECTOR=My Home\n")

    def test_status_human_and_json(self) -> None:
        fake_state = {
            "done": ["requirements", "access_url", "server"],
            "completed": False,
            "answers": {"tunnel_type": "tailscale", "public_url": "https://box.tail.ts.net", "port": 8791},
        }
        fake_srv = {
            "unit": "agy-at-home-server",
            "unit_found": True,
            "dir": "/opt/server",
            "env_file": "/tmp/server.env",
            "env": {"PORT": "8791", "PUBLIC_URL": "https://box.tail.ts.net"},
        }
        fake_browser = {
            "running": True,
            "attached": False,
            "source": "auto-detected",
            "configured": None,
            "binary": "/usr/bin/google-chrome",
            "cdp_browser": "Chrome/130",
            "cdp_port": "9226",
            "profile": "/home/u/.config/agy-at-home/browser-profile",
            "pids": [1234],
        }
        fake_tunnel = {
            "type": "tailscale",
            "public_url": "https://box.tail.ts.net",
            "port": 8791,
            "state": "Running",
            "funnel_present": True,
            "funnel_ports": [443],
            "tunnel_unit": None,
        }
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(setup, "load_state", return_value=fake_state),
            mock.patch.object(config, "server_install", return_value=fake_srv),
            mock.patch.object(commands, "_systemd_is_active", return_value="active"),
            mock.patch.object(doctor, "_get", return_value=(200, "ok")),
            mock.patch.object(commands, "_tunnel_info", return_value=fake_tunnel),
            mock.patch.object(commands, "_browser_info", return_value=fake_browser),
        ):
            for k in ("AGY_AT_HOME_MODEL", "AGY_AT_HOME_ACCOUNT", "AGY_AT_HOME_CONNECTOR"):
                os.environ.pop(k, None)
            rc, out, err = _run_main(["status"])
            self.assertEqual(rc, 0, err)
            self.assertIn(f"agy-at-home {VERSION}", out)
            self.assertIn("3/7 steps done (next: sign_in)", out)
            self.assertIn("agy-at-home-server (active), local health ok", out)
            self.assertIn("https://box.tail.ts.net (tailscale: Running, funnel ok)", out)
            self.assertIn("/usr/bin/google-chrome", out)
            self.assertIn("user@example.com", out)
            self.assertIn("fast", out)
            self.assertIn("My Home", out)

            rc2, out2, err2 = _run_main(["status", "--json"])
            self.assertEqual(rc2, 0, err2)
            payload = json.loads(out2)
            self.assertEqual(payload["version"], VERSION)
            self.assertEqual(payload["setup"]["done"], 3)
            self.assertEqual(payload["setup"]["total"], 7)
            self.assertEqual(payload["setup"]["next_step"], "sign_in")
            self.assertEqual(payload["server"]["local_health"], "ok")
            self.assertEqual(payload["tunnel"]["state"], "Running")
            self.assertTrue(payload["browser"]["running"])
            self.assertEqual(payload["account"], "user@example.com")
            self.assertEqual(payload["model"], "fast")
            self.assertEqual(payload["connector"], "My Home")

            # No model in the file: status shows the same default as `model` (best), not deep.
            self.conf.write_text("AGY_AT_HOME_ACCOUNT=user@example.com\n")
            rc3, out3, err3 = _run_main(["status", "--json"])
            self.assertEqual(rc3, 0, err3)
            self.assertEqual(json.loads(out3)["model"], "best")


class FindBrowserPidsTest(unittest.TestCase):
    """Chromium browsers rewrite /proc/<pid>/cmdline into one space-joined string, and macOS `ps`
    only gives the joined line."""

    def _find(self, entries: dict[int, list[str]], prof: str) -> list[int]:
        with mock.patch.object(commands.hostos, "list_pids", return_value=sorted(entries)), \
                mock.patch.object(commands.hostos, "process_args", side_effect=lambda pid: entries.get(pid)):
            return commands._find_bridge_browser_pids(Path(prof), "9226")

    def test_matches_nul_separated_and_rewritten_cmdlines(self) -> None:
        prof = "/home/u/.config/agy-at-home/browser-profile"
        entries = {
            # NUL-separated arguments (as launched)
            101: ["/usr/bin/brave", f"--user-data-dir={prof}", "--remote-debugging-port=9226"],
            # Chrome's rewritten title: one string with spaces
            102: [f"/opt/google/chrome/chrome --user-data-dir={prof} --profile-directory=Default "
                  f"--remote-debugging-port=9226 --headless=new"],
            # same profile, other port: someone else's browser
            103: [f"/opt/google/chrome/chrome --user-data-dir={prof} --remote-debugging-port=9333"],
            # a profile that only starts with ours
            104: [f"/opt/google/chrome/chrome --user-data-dir={prof}-2 --remote-debugging-port=9226"],
            # renderer child: has the profile but not the port flag
            105: [f"/opt/google/chrome/chrome --type=renderer --user-data-dir={prof}"],
        }
        self.assertEqual(self._find(entries, prof), [101, 102])

    def test_matches_macos_ps_lines(self) -> None:
        prof = "/Users/u/.config/agy-at-home/browser-profile"
        exe = "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
        entries = {
            201: [f"{exe} --remote-debugging-port=9226 --user-data-dir={prof} --no-first-run"],
            202: [f"{exe} Helper (Renderer).app --type=renderer --user-data-dir={prof}"],
            203: None,   # exited while we looked
        }
        self.assertEqual(self._find(entries, prof), [201])


class SameBrowserTest(unittest.TestCase):
    """Commands on PATH are often launcher scripts for the real browser binary."""

    def test_launcher_scripts_count_as_the_browser_they_start(self) -> None:
        root = Path(tempfile.mkdtemp())
        (root / "opt" / "brave").mkdir(parents=True)
        (root / "lib" / "chromium").mkdir(parents=True)
        (root / "bin").mkdir()
        brave = root / "opt" / "brave" / "brave"
        brave.write_bytes(b"\x7fELF binary")
        launcher = root / "opt" / "brave" / "brave-browser"
        launcher.write_text('#!/bin/bash\nHERE="${0%/*}"\nexec "$HERE/brave" "$@"\n')
        (root / "bin" / "brave-browser").symlink_to(launcher)
        chromium = root / "lib" / "chromium" / "chromium"
        chromium.write_bytes(b"\x7fELF binary")
        deb = root / "bin" / "chromium"
        deb.write_text(f"#!/bin/sh\nLIBDIR={root}/lib/chromium\nexec $LIBDIR/chromium \"$@\"\n")
        other = root / "bin" / "other"
        other.write_bytes(b"\x7fELF other")

        same = commands._same_browser
        self.assertTrue(same(str(brave), str(brave)))
        self.assertTrue(same(str(root / "bin" / "brave-browser"), str(brave)))   # symlink -> script, same folder
        self.assertTrue(same(str(deb), str(chromium)))                            # script naming the folder
        self.assertFalse(same(str(other), str(brave)))                            # another binary
        self.assertFalse(same(str(deb), str(brave)))                              # script for another browser
        self.assertFalse(same(None, str(brave)))
        self.assertFalse(same(str(brave), None))


class BrowserCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.conf = self.tmp / "config"

    def test_browser_show_attached(self) -> None:
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.object(commands, "_cdp_info", return_value=(True, "Chrome/131")),
            mock.patch.object(commands, "_find_bridge_browser_pids", return_value=[]),
            mock.patch.object(bridge, "browser_binary", return_value="/usr/bin/google-chrome"),
            mock.patch.object(bridge, "profile_dir", return_value=self.tmp / "prof"),
        ):
            rc, out, err = _run_main(["browser"])
            self.assertEqual(rc, 0, err)
            self.assertIn("attached on port", out)
            self.assertIn("running", out)

    def test_browser_list_marks_active(self) -> None:
        with (
            mock.patch.object(bridge, "installed_browsers", return_value=["/usr/bin/google-chrome", "/usr/bin/brave-browser"]),
            mock.patch.object(bridge, "browser_binary", return_value="/usr/bin/brave-browser"),
        ):
            rc, out, err = _run_main(["browser", "list"])
            self.assertEqual(rc, 0, err)
            self.assertIn("  /usr/bin/google-chrome", out)
            self.assertIn("* /usr/bin/brave-browser  (in use)", out)

    def _browser_env(self, *, running=True, pids=(4242,), exe="/usr/lib/chromium/chromium", chats=0):
        return [
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/brave-browser"
                       if x in ("brave-browser", "/usr/bin/brave-browser") else None),
            mock.patch.object(commands, "_cdp_info", return_value=(running, "Chrome")),
            mock.patch.object(commands, "_find_bridge_browser_pids", return_value=list(pids)),
            mock.patch.object(commands, "_running_browser_exe", return_value=exe if pids else None),
            mock.patch.object(commands, "_chats_running", return_value=chats),
            mock.patch.object(commands, "_stop_bridge_browser", return_value=0),
            mock.patch.object(bridge, "ensure_browser"),
            mock.patch("os.path.realpath", side_effect=lambda x: x),
        ]

    def _with(self, patches):
        stack = contextlib.ExitStack()
        mocks = [stack.enter_context(p) for p in patches]
        os.environ.pop("AGY_AT_HOME_BROWSER", None)
        return stack, mocks

    def test_browser_use_restarts_our_running_browser(self) -> None:
        stack, mocks = self._with(self._browser_env())
        with stack:
            rc, out, err = _run_main(["browser", "use", "brave-browser"])
            self.assertEqual(rc, 0, err)
            self.assertIn("Set AGY_AT_HOME_BROWSER=brave-browser", out)
            self.assertIn("Restarted the bridge browser with /usr/bin/brave-browser", out)
            self.assertIn("sign in again", out)
            mocks[7].assert_called_once()      # _stop_bridge_browser
            mocks[8].assert_called_once()      # ensure_browser
            self.assertEqual(config.read_env_file(self.conf).get("AGY_AT_HOME_BROWSER"), "brave-browser")

            rc_bad, _, err_bad = _run_main(["browser", "use", "nonexistent-browser"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("not found", err_bad)

            rc_rst, out_rst, _ = _run_main(["browser", "reset"])
            self.assertEqual(rc_rst, 0)
            self.assertIn("Cleared AGY_AT_HOME_BROWSER", out_rst)
            self.assertNotIn("AGY_AT_HOME_BROWSER", config.read_env_file(self.conf))

    def test_browser_use_waits_for_running_chats(self) -> None:
        stack, mocks = self._with(self._browser_env(chats=1))
        with stack:
            rc, _, err = _run_main(["browser", "use", "brave-browser"])
            self.assertEqual(rc, 0)
            self.assertIn("browser restart", err)
            mocks[7].assert_not_called()

    def test_browser_use_no_restart_and_not_running_and_attached(self) -> None:
        stack, mocks = self._with(self._browser_env())
        with stack:
            rc, out, _ = _run_main(["browser", "use", "brave-browser", "--no-restart"])
            self.assertEqual(rc, 0)
            self.assertIn("until you run: agy-at-home browser restart", out)
            mocks[7].assert_not_called()
        stack, mocks = self._with(self._browser_env(running=False, pids=()))
        with stack:
            rc, out, _ = _run_main(["browser", "use", "brave-browser"])
            self.assertIn("next chat starts it", out)
            mocks[8].assert_not_called()
        stack, mocks = self._with(self._browser_env(pids=()))
        with stack:
            rc, _, err = _run_main(["browser", "use", "brave-browser"])
            self.assertEqual(rc, 0)
            self.assertIn("didn't start", err)
            mocks[7].assert_not_called()

    def test_browser_show_reports_the_running_binary_not_the_configured_one(self) -> None:
        stack, _ = self._with(self._browser_env())
        with stack:
            config.set_config_value("AGY_AT_HOME_BROWSER", "brave-browser")
            rc, out, _ = _run_main(["browser"])
            self.assertEqual(rc, 0)
            self.assertIn("Browser:  /usr/lib/chromium/chromium (running)", out)
            self.assertIn("browser restart", out)

    def test_browser_open_starts_browser_and_opens_new_tab(self) -> None:
        with (
            mock.patch.object(bridge, "ensure_browser") as mock_ensure,
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run,
        ):
            rc, out, err = _run_main(["browser", "open"])
            self.assertEqual(rc, 0, err)
            mock_ensure.assert_called_once()
            cmd = mock_run.call_args.args[0]
            self.assertIn("tab", cmd)
            self.assertIn("new", cmd)
            self.assertIn("https://gemini.google.com", cmd)
            self.assertIn("Opened https://gemini.google.com", out)

    def test_browser_stop_refuses_to_kill_attached_browser(self) -> None:
        with (
            mock.patch.object(commands, "_cdp_info", return_value=(True, "Chrome/131")),
            mock.patch.object(commands, "_find_bridge_browser_pids", return_value=[]),
            mock.patch("os.kill") as mock_kill,
        ):
            rc, _, err = _run_main(["browser", "stop"])
            self.assertEqual(rc, 1)
            self.assertIn("Refusing to stop", err)
            mock_kill.assert_not_called()

            rc2, _, err2 = _run_main(["browser", "restart"])
            self.assertEqual(rc2, 1)
            self.assertIn("Refusing to stop", err2)
            mock_kill.assert_not_called()

    def test_browser_stop_and_restart_kills_own_pids(self) -> None:
        cdp_states = iter([(True, "Chrome"), (False, "")])
        pid_states = iter([[4242], []])
        with (
            mock.patch.object(commands, "_cdp_info", side_effect=lambda *a, **k: next(cdp_states)),
            mock.patch.object(commands, "_find_bridge_browser_pids", side_effect=lambda *a, **k: next(pid_states)),
            mock.patch("os.kill") as mock_kill,
        ):
            rc, out, err = _run_main(["browser", "stop"])
            self.assertEqual(rc, 0, err)
            mock_kill.assert_called_once_with(4242, mock.ANY)
            self.assertIn("Stopped bridge browser", out)


class AccountModelConnectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.conf = self.tmp / "config"

    def test_account_show_use_and_reset(self) -> None:
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(commands, "_cdp_info", return_value=(True, "Chrome")),
            mock.patch.object(bridge, "detect_signed_in_account", return_value="me@gmail.com"),
            mock.patch.object(bridge, "probe_account", return_value={"account": "me@gmail.com"}) as mock_probe,
        ):
            os.environ.pop("AGY_AT_HOME_ACCOUNT", None)
            rc, out, _ = _run_main(["account"])
            self.assertEqual(rc, 0)
            self.assertIn("browser default", out)
            self.assertIn("me@gmail.com", out)

            rc2, out2, _ = _run_main(["account", "use", "me@gmail.com"])
            self.assertEqual(rc2, 0)
            mock_probe.assert_called_once_with(account="me@gmail.com")
            self.assertIn("verified", out2)
            self.assertEqual(config.read_env_file(self.conf).get("AGY_AT_HOME_ACCOUNT"), "me@gmail.com")

            rc3, out3, _ = _run_main(["account", "reset"])
            self.assertEqual(rc3, 0)
            self.assertNotIn("AGY_AT_HOME_ACCOUNT", config.read_env_file(self.conf))

    def test_account_use_fails_if_probe_fails(self) -> None:
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(commands, "_cdp_info", return_value=(True, "Chrome")),
            mock.patch.object(bridge, "probe_account", side_effect=RuntimeError("wrong account")),
        ):
            rc, _, err = _run_main(["account", "use", "other@gmail.com"])
            self.assertEqual(rc, 1)
            self.assertIn("wrong account", err)
            self.assertNotIn("AGY_AT_HOME_ACCOUNT", config.read_env_file(self.conf))

    def test_model_show_and_set(self) -> None:
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("AGY_AT_HOME_MODEL", None)
            rc, out, _ = _run_main(["model"])
            self.assertEqual(rc, 0)
            for m in config.VALID_MODELS:
                self.assertIn(m, out)

            rc2, out2, _ = _run_main(["model", "fast"])
            self.assertEqual(rc2, 0)
            self.assertIn("AGY_AT_HOME_MODEL=fast", out2)
            self.assertEqual(config.read_env_file(self.conf).get("AGY_AT_HOME_MODEL"), "fast")

            rc3, _, err3 = _run_main(["model", "nonexistent"])
            self.assertEqual(rc3, 2)
            self.assertIn("unknown model", err3)

    def test_connector_never_prints_passphrase_and_can_rename(self) -> None:
        state_dir = self.tmp / "state"
        state_dir.mkdir()
        (state_dir / "passphrase").write_text("SUPER-SECRET-PASSPHRASE\n")
        fake_srv = {
            "unit": "agy-at-home-server",
            "unit_found": True,
            "dir": "/opt/server",
            "env_file": "/tmp/server.env",
            "env": {"PUBLIC_URL": "https://box.tail.ts.net", "STATE_DIR": str(state_dir)},
        }
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(config, "server_install", return_value=fake_srv),
            mock.patch.object(setup, "load_state", return_value={"answers": {}}),
        ):
            os.environ.pop("AGY_AT_HOME_CONNECTOR", None)
            rc, out, err = _run_main(["connector"])
            self.assertEqual(rc, 0, err)
            self.assertIn("AGY at Home", out)
            self.assertIn("https://box.tail.ts.net/mcp", out)
            self.assertIn("agy-at-home server passphrase", out)
            self.assertNotIn("SUPER-SECRET-PASSPHRASE", out)

            rc2, out2, _ = _run_main(["connector", "name", "Work", "Machine"])
            self.assertEqual(rc2, 0)
            self.assertEqual(config.read_env_file(self.conf).get("AGY_AT_HOME_CONNECTOR"), "Work Machine")
            self.assertIn("rename the custom app", out2)


class TunnelConfigLogsCompletionVersionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.conf = self.tmp / "config"

    def test_tunnel_status_url_and_up_tailscale(self) -> None:
        fake_srv = {"unit": "agy-at-home-server", "env": {"PUBLIC_URL": "https://box.tail.ts.net", "PORT": "8791"}}
        serve_json = json.dumps({
            "AllowFunnel": {"box.tail.ts.net:443": True},
            "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
        })
        with (
            mock.patch.object(config, "server_install", return_value=fake_srv),
            mock.patch.object(setup, "load_state", return_value={"answers": {"tunnel_type": "tailscale"}}),
            mock.patch.object(commands, "_systemd_unit_exists", return_value=False),
            mock.patch("shutil.which", return_value="/usr/bin/tailscale"),
            mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")),
            mock.patch.object(system, "tailscale_serve_status", return_value=serve_json),
            mock.patch.object(setup, "_tailscaled_active", return_value=True),
            mock.patch.object(setup, "ensure_tailscale_running", return_value=("Running", "box.tail.ts.net")) as mock_up,
        ):
            rc, out, _ = _run_main(["tunnel"])
            self.assertEqual(rc, 0)
            self.assertIn("Tunnel type: tailscale", out)
            self.assertIn("State:       Running", out)
            self.assertIn("Funnel:      present", out)

            rc_u, out_u, _ = _run_main(["tunnel", "url"])
            self.assertEqual(rc_u, 0)
            self.assertEqual(out_u.strip(), "https://box.tail.ts.net")

            rc_up, out_up, _ = _run_main(["tunnel", "up"])
            self.assertEqual(rc_up, 0)
            mock_up.assert_not_called()   # already Running: nothing to do
            self.assertIn("Tailscale is Running", out_up)

    def test_tunnel_up_never_asks_for_sudo_without_terminal(self) -> None:
        denied = subprocess.CompletedProcess(["tailscale", "up"], 1, stdout="", stderr="access denied")
        with (
            mock.patch.object(setup, "_tailscale_raw_status", return_value=("Stopped", "")),
            mock.patch.object(system, "current_user", return_value="alice"),
            mock.patch.object(system, "run_sudo") as m_sudo,
            mock.patch.object(commands.sys.stdin, "isatty", return_value=False),
            mock.patch.object(commands.subprocess, "run", return_value=denied),
            redirect_stderr(io.StringIO()) as err,
            redirect_stdout(io.StringIO()),
        ):
            rc = commands._tailscale_up("/usr/bin/tailscale", "https://box.tail.ts.net")
        self.assertEqual(rc, 1)
        m_sudo.assert_not_called()
        self.assertIn("sudo tailscale set --operator=alice", err.getvalue())

    def test_tunnel_up_needs_login_without_terminal_does_not_block(self) -> None:
        with (
            mock.patch.object(setup, "_tailscale_raw_status", return_value=("NeedsLogin", "")),
            mock.patch.object(setup, "_tailscale_auth_url", return_value="https://login.tailscale.com/a/xyz"),
            mock.patch.object(commands.sys.stdin, "isatty", return_value=False),
            mock.patch.object(commands.subprocess, "run") as m_run,
            mock.patch.object(system, "run_streamed") as m_stream,
            redirect_stderr(io.StringIO()) as err,
        ):
            rc = commands._tailscale_up("/usr/bin/tailscale", "")
        self.assertEqual(rc, 1)
        m_run.assert_not_called()
        m_stream.assert_not_called()
        self.assertIn("https://login.tailscale.com/a/xyz", err.getvalue())

    def test_tunnel_up_cloudflare_restarts_unit(self) -> None:
        fake_srv = {"unit": "agy-at-home-server", "env": {"PUBLIC_URL": "https://mcp.example.com"}}
        calls: list[list[str]] = []

        def fake_run(cmd, *a, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "active\n", "")

        with (
            mock.patch.object(config, "server_install", return_value=fake_srv),
            mock.patch.object(setup, "load_state", return_value={"answers": {"tunnel_type": "cloudflare"}}),
            mock.patch.object(commands, "_systemd_unit_exists", return_value=True),
            mock.patch.object(commands.services, "BACKEND", "systemd"),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            rc, _, _ = _run_main(["tunnel", "up"])
            self.assertEqual(rc, 0)
            self.assertIn(["systemctl", "--user", "restart", "agy-at-home-tunnel"], calls)

    def test_config_unset_path_edit(self) -> None:
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            mock.patch.dict(os.environ, {"EDITOR": "true"}, clear=False),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as mock_run,
        ):
            self.conf.write_text("AGY_AT_HOME_WINDOW=10\n")
            rc_p, out_p, _ = _run_main(["config", "path"])
            self.assertEqual(rc_p, 0)
            self.assertEqual(out_p.strip(), str(self.conf))

            rc_u, out_u, _ = _run_main(["config", "unset", "AGY_AT_HOME_WINDOW"])
            self.assertEqual(rc_u, 0)
            self.assertIn("Unset AGY_AT_HOME_WINDOW", out_u)
            self.assertNotIn("AGY_AT_HOME_WINDOW", config.read_env_file(self.conf))

            rc_e, _, _ = _run_main(["config", "edit"])
            self.assertEqual(rc_e, 0)
            mock_run.assert_called_once_with(["true", str(self.conf)])

    def test_logs_server_on_macos_tails_the_agent_log(self) -> None:
        home = Path(tempfile.mkdtemp())
        log = home / "Library" / "Logs" / "agy-at-home" / "agy-at-home-server.log"
        log.parent.mkdir(parents=True)
        log.write_text("started\n")
        with (
            mock.patch.object(commands.services, "BACKEND", "launchd"),
            mock.patch.object(commands.services.Path, "home", return_value=home),
            mock.patch.object(config, "server_install", return_value={"unit": "agy-at-home-server"}),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run,
        ):
            rc, _, _ = _run_main(["logs", "server", "-n", "25", "-f"])
        self.assertEqual(rc, 0)
        self.assertEqual(mock_run.call_args.args[0], ["tail", "-n", "25", "-F", str(log)])

    def test_logs_server_browser_setup(self) -> None:
        with (
            mock.patch.object(commands.services, "BACKEND", "systemd"),
            mock.patch.object(config, "server_install", return_value={"unit": "agy-at-home-server"}),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run,
        ):
            rc, _, _ = _run_main(["logs", "server", "-n", "25"])
            self.assertEqual(rc, 0)
            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[:3], ["journalctl", "--user", "-u"])
            self.assertIn("25", cmd)
            self.assertIn("--no-pager", cmd)

        br_log = self.tmp / "browser.log"
        br_log.write_text("line1\nline2\nline3\n")
        with mock.patch.object(bridge, "BROWSER_LOG", br_log):
            rc_b, out_b, _ = _run_main(["logs", "browser", "-n", "2"])
            self.assertEqual(rc_b, 0)
            self.assertEqual(out_b.splitlines(), ["line2", "line3"])

        ts_log = self.tmp / "tailscale-up.log"
        ts_log.write_text("ts1\nts2\n")
        with mock.patch.object(config, "CACHE_DIR", self.tmp):
            rc_s, out_s, _ = _run_main(["logs", "setup", "-n", "1"])
            self.assertEqual(rc_s, 0)
            self.assertEqual(out_s.splitlines(), ["ts2"])

    def test_completion_shells(self) -> None:
        for shell, marker in (("bash", "complete -F"), ("zsh", "#compdef agy-at-home"), ("fish", "complete -c agy-at-home")):
            rc, out, err = _run_main(["completion", shell])
            self.assertEqual(rc, 0, err)
            self.assertIn(marker, out)
            self.assertIn("browser", out)
            self.assertIn("tunnel", out)
            self.assertIn("update", out)

        rc_bad, _, _ = _run_main(["completion", "powershell"])
        self.assertEqual(rc_bad, 2)

    def test_version_and_check(self) -> None:
        rc, out, _ = _run_main(["version"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), f"agy-at-home {VERSION}")

        fake_update = types.ModuleType("agy_at_home.update")
        fake_update.main = mock.Mock(return_value=0)
        with mock.patch.dict(sys.modules, {"agy_at_home.update": fake_update}), \
             mock.patch.object(agy_at_home, "update", fake_update, create=True):
            rc2, _, _ = _run_main(["version", "--check"])
            self.assertEqual(rc2, 0)
            fake_update.main.assert_called_once_with(["--check"])


if __name__ == "__main__":
    unittest.main()
