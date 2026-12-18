"""Unit tests for `agy-at-home setup` (all external tools and browser calls mocked).

Run: python3 -m unittest tests.test_setup -v
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

# Never pick up this machine's own MCP server (a sandboxed one changes the paths the model sees).
os.environ["AGY_AT_HOME_SERVER_UNIT"] = "agyh-test-no-such-unit"
os.environ["AGY_AT_HOME_SERVER_ENV"] = "/nonexistent/agy-at-home-test/server.env"
from unittest import mock

import agy_at_home
from agy_at_home import bridge, config, setup, system

CLI = Path(__file__).resolve().parent.parent / "bin" / "agy-at-home"
# Run the launcher with the interpreter running the tests: its #!/usr/bin/python3 line is
# rewritten at install time, and macOS ships Python 3.9 there.
RUN_CLI = [sys.executable, "-I", str(CLI)]


_LINUX_PINS = []


def setUpModule():
    # Most of these tests fake Linux tools (systemctl, apt, tailscaled). Take the Linux code paths
    # on any machine; MacRequirementsTest switches to macOS itself.
    _LINUX_PINS.extend([mock.patch.object(setup.hostos, "IS_MACOS", False),
                        mock.patch.object(setup.services, "BACKEND", "systemd")])
    for p in _LINUX_PINS:
        p.start()


def tearDownModule():
    for p in _LINUX_PINS:
        p.stop()


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-setup-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.xdg_config = self.home / ".config"
        self.xdg_state = self.home / ".local" / "state"
        self.state_dir = self.xdg_state / "agy-at-home"
        self.config_dir = self.xdg_config / "agy-at-home"
        self.state_dir.mkdir(parents=True)
        self.config_dir.mkdir(parents=True)
        self.state_path = self.config_dir / "setup.json"
        self.config_path = self.config_dir / "config"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.xdg_config),
                "XDG_STATE_HOME": str(self.xdg_state),
                "AGY_AT_HOME_CONFIG": str(self.config_path),
                "AGY_AT_HOME_CONNECTOR": "",
                "AGY_AT_HOME_ACCOUNT": "",
                "AGY_AT_HOME_BROWSER_PROFILE": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_seven_steps_and_aliases(self):
        self.assertEqual(
            [s.name for s in setup.STEPS],
            ["requirements", "access_url", "server", "sign_in", "plan", "connector", "live_test"],
        )
        self.assertEqual(setup._resolve_step_index("1"), 0)
        self.assertEqual(setup._resolve_step_index("7"), 6)
        self.assertIsNone(setup._resolve_step_index("8"))
        self.assertEqual(setup._resolve_step_index("access"), 1)
        self.assertEqual(setup._resolve_step_index("public_url"), 1)
        self.assertEqual(setup._resolve_step_index("access_url"), 1)

    def test_load_state_migrates_04_files(self):
        # Both access + public_url done -> access_url
        self.state_path.write_text(json.dumps({
            "version": 1,
            "done": ["requirements", "access", "public_url", "server"],
            "answers": {"access_mode": "full", "public_url": "https://a.ts.net"},
            "completed": False,
        }))
        st = setup.load_state(self.state_path)
        self.assertEqual(st["done"], ["requirements", "access_url", "server"])
        self.assertEqual(st["answers"]["public_url"], "https://a.ts.net")

        # Only access done -> dropped, answers kept
        self.state_path.write_text(json.dumps({
            "version": 1,
            "done": ["requirements", "access"],
            "answers": {"access_mode": "sandbox", "workspace": "/tmp"},
            "completed": False,
        }))
        st2 = setup.load_state(self.state_path)
        self.assertEqual(st2["done"], ["requirements"])
        self.assertEqual(st2["answers"]["workspace"], "/tmp")

    def test_root_refusal_runs_before_status_and_tty(self):
        err = io.StringIO()
        with mock.patch("os.geteuid", return_value=0), \
             mock.patch.dict(os.environ, {"SUDO_USER": "aryan"}), \
             redirect_stderr(err):
            rc = setup.run_setup(
                status_only=True,
                state_path=self.state_path,
                config_path=self.config_path,
                is_tty=False,
            )
        self.assertEqual(rc, 2)
        self.assertIn("aryan", err.getvalue())

    def test_tailscale_status_url_derivation(self):
        sample = json.dumps({
            "BackendState": "Running",
            "Self": {"DNSName": "devbox.tail12345.ts.net."},
        })
        ok, dns, url = setup.parse_tailscale_status(sample)
        self.assertTrue(ok)
        self.assertEqual(dns, "devbox.tail12345.ts.net")
        self.assertEqual(url, "https://devbox.tail12345.ts.net")

        stopped = json.dumps({"BackendState": "Stopped", "Self": {"DNSName": "devbox.ts.net."}})
        ok2, dns2, _ = setup.parse_tailscale_status(stopped)
        self.assertFalse(ok2)
        self.assertEqual(dns2, "")

    def test_non_tty_exits_2_and_prints_steps(self):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            rc = setup.run_setup(
                state_path=self.state_path,
                config_path=self.config_path,
                is_tty=False,
            )
        self.assertEqual(rc, 2)
        self.assertIn("Requirements", buf_out.getvalue())
        self.assertIn("Connect Gemini (your part)", buf_out.getvalue())
        self.assertIn("interactive terminal", buf_err.getvalue())

    def test_cli_setup_non_tty_exits_2(self):
        env = dict(
            os.environ,
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.xdg_config),
            XDG_STATE_HOME=str(self.xdg_state),
            AGY_AT_HOME_CONFIG=str(self.config_path),
            NO_COLOR="1",
        )
        r = subprocess.run(
            [*RUN_CLI, "setup"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("interactive terminal", r.stderr)

    def test_resume_after_keyboard_interrupt_continues_at_same_step(self):
        calls: list[str] = []
        interrupted_once = False

        def make_step(name: str, title: str):
            def check(ctx):
                return (name in ctx.state["done"], "ok")

            def run(ctx):
                nonlocal interrupted_once
                calls.append(name)
                if name == "server" and not interrupted_once:
                    interrupted_once = True
                    raise KeyboardInterrupt
                ctx.answers[name] = "done"

            return setup.Step(name, title, check, run)

        fake_steps = [
            make_step("requirements", "Requirements"),
            make_step("access_url", "Access & public URL"),
            make_step("server", "MCP server"),
            make_step("sign_in", "Google sign-in"),
        ]

        with mock.patch.object(setup, "STEPS", fake_steps):
            out1 = io.StringIO()
            with redirect_stdout(out1):
                rc1 = setup.run_setup(
                    state_path=self.state_path,
                    config_path=self.config_path,
                    is_tty=True,
                )
            self.assertEqual(rc1, 130)
            self.assertIn("about 5 minutes", out1.getvalue())
            self.assertIn("Setup paused at step 3 (MCP server)", out1.getvalue())
            self.assertEqual(calls, ["requirements", "access_url", "server"])
            self.assertEqual(oct(self.state_path.stat().st_mode & 0o777), "0o600")

            saved = setup.load_state(self.state_path)
            self.assertEqual(saved["done"], ["requirements", "access_url"])
            self.assertFalse(saved["completed"])

            # Second run should skip steps 1-2 and resume at step 3.
            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = setup.run_setup(
                    state_path=self.state_path,
                    config_path=self.config_path,
                    is_tty=True,
                )
            self.assertEqual(rc2, 0)
            self.assertIn("Resuming setup (steps 1-2 done)", out2.getvalue())
            self.assertEqual(calls, ["requirements", "access_url", "server", "server", "sign_in"])
            final_state = setup.load_state(self.state_path)
            self.assertTrue(final_state["completed"])
            self.assertEqual(final_state["done"], ["requirements", "access_url", "server", "sign_in"])

    def test_a_redone_step_redoes_the_steps_after_it(self):
        calls: list[str] = []
        broken = {"access_url"}

        def make_step(name: str):
            return setup.Step(name, name.title(), lambda ctx: (name not in broken, "x"),
                              lambda ctx: calls.append(name))

        steps = [make_step(n) for n in ("requirements", "access_url", "server", "sign_in")]
        setup.save_state({"version": 1, "done": ["requirements", "access_url", "server", "sign_in"],
                          "answers": {}, "completed": True}, self.state_path)
        with mock.patch.object(setup, "STEPS", steps), redirect_stdout(io.StringIO()):
            rc = setup.run_setup(state_path=self.state_path, config_path=self.config_path, is_tty=True)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["access_url", "server", "sign_in"])

    def test_restart_and_from_flags(self):
        calls: list[str] = []

        def make_step(name: str, title: str):
            def check(ctx):
                return (name in ctx.state["done"], "ok")

            def run(ctx):
                calls.append(name)
                ctx.answers[name] = f"val-{name}"

            return setup.Step(name, title, check, run)

        fake_steps = [
            make_step("requirements", "Requirements"),
            make_step("access_url", "Access & public URL"),
            make_step("server", "MCP server"),
        ]

        with mock.patch.object(setup, "STEPS", fake_steps):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(setup.run_setup(state_path=self.state_path, config_path=self.config_path, is_tty=True), 0)
            self.assertEqual(calls, ["requirements", "access_url", "server"])

            # --from access (alias of access_url) should skip requirements and redo access_url + server
            calls.clear()
            with redirect_stdout(io.StringIO()):
                rc = setup.run_setup(
                    from_step="access",
                    state_path=self.state_path,
                    config_path=self.config_path,
                    is_tty=True,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["access_url", "server"])

            # --restart should clear answers and redo all steps
            calls.clear()
            with redirect_stdout(io.StringIO()):
                rc = setup.run_setup(
                    restart=True,
                    state_path=self.state_path,
                    config_path=self.config_path,
                    is_tty=True,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["requirements", "access_url", "server"])

            # --status prints done/pending without needing a tty
            out_status = io.StringIO()
            with redirect_stdout(out_status):
                rc = setup.run_setup(
                    status_only=True,
                    state_path=self.state_path,
                    config_path=self.config_path,
                    is_tty=False,
                )
            self.assertEqual(rc, 0)
            self.assertIn("Requirements", out_status.getvalue())
            self.assertIn("done", out_status.getvalue())

    def test_requirements_single_batch_install_and_auto_recheck(self):
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda _p: "",   # press Enter to accept default Y
        )
        checks = [
            [
                ("python", True, "python 3.12", True, ""),
                ("systemd", True, "systemd user session active", True, ""),
                ("node", True, "node v22", False, ""),
                ("agent-browser", True, "agent-browser 1.0", False, ""),
                ("uv", False, "uv not found", False, ""),
                ("bubblewrap", False, "bwrap not found", False, ""),
                ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
            ],
            [
                ("python", True, "python 3.12", True, ""),
                ("systemd", True, "systemd user session active", True, ""),
                ("node", True, "node v22", False, ""),
                ("agent-browser", True, "agent-browser 1.0", False, ""),
                ("uv", True, "uv 0.5", False, ""),
                ("bubblewrap", True, "bwrap (/usr/bin/bwrap)", False, ""),
                ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
            ],
        ]
        sudo_calls = []

        def fake_sudo(cmd, *, reason, confirm_fn=None):
            sudo_calls.append(cmd)
            self.assertIsNone(confirm_fn)
            return 0

        buf = io.StringIO()
        with mock.patch.object(setup, "_collect_requirements", side_effect=checks), \
             mock.patch.object(setup, "_detect_pkg_manager", return_value="pacman"), \
             mock.patch.object(setup.doctor, "_browser_binary", return_value="/usr/bin/google-chrome"), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/curl" if x == "curl" else None), \
             mock.patch.object(system, "run_sudo", side_effect=fake_sudo), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as sub_run, \
             redirect_stdout(buf):
            setup.run_requirements(ctx)

        self.assertEqual(sudo_calls, [["pacman", "-S", "--needed", "--noconfirm", "bubblewrap"]])
        self.assertEqual(sub_run.call_count, 2)
        self.assertEqual(sub_run.call_args_list[0][0][0][:3], ["curl", "-LsSf", "https://astral.sh/uv/install.sh"])
        self.assertEqual(sub_run.call_args_list[1][0][0][0], "sh")
        self.assertIn(str(self.home / ".local" / "bin"), os.environ.get("PATH", ""))

    def test_requirements_snap_chromium_saves_browser_profile(self):
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        all_ok = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", True, "uv 0.5", False, ""),
            ("bubblewrap", True, "bwrap", False, ""),
            ("browser", True, "browser (/snap/bin/chromium)", False, ""),
        ]
        with mock.patch.object(setup, "_collect_requirements", return_value=all_ok), \
             mock.patch.object(setup.doctor, "_browser_binary", return_value="/snap/bin/chromium"), \
             redirect_stdout(io.StringIO()):
            setup.run_requirements(ctx)
        self.assertEqual(
            config.read_env_file(self.config_path).get("AGY_AT_HOME_BROWSER_PROFILE"),
            str(self.home / "agy-at-home-browser"),
        )
        self.assertEqual(bridge.profile_dir(), self.home / "agy-at-home-browser")

    def test_access_url_recommended_enter_picks_port_and_tailscale(self):
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda _p: "",
        )
        buf = io.StringIO()
        with mock.patch.object(system, "pick_port", return_value=system.PortChoice(8792, True, "vm-mcp (pid 42)", False)), \
             mock.patch.object(setup, "_setup_tailscale", return_value="https://box.tail.ts.net") as ts_mock, \
             redirect_stdout(buf):
            setup.run_access_url(ctx)

        self.assertIn("Port 8791 is in use by vm-mcp (pid 42); using 8792 instead.", buf.getvalue())
        self.assertIn("Recommended: full access", buf.getvalue())
        ts_mock.assert_called_once_with(ctx, 8792)
        self.assertEqual(ctx.answers["port"], 8792)
        self.assertEqual(ctx.answers["access_mode"], "full")
        self.assertEqual(ctx.answers["tunnel_type"], "tailscale")
        self.assertEqual(ctx.answers["public_url"], "https://box.tail.ts.net")

    def test_tailscale_batch_sudo_and_funnel_reuse(self):
        state = {"version": 1, "done": [], "answers": {"port": 8791}, "completed": False}
        prompts: list[str] = []
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda p: (prompts.append(p), "")[1],
        )
        serve_json = json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
            "AllowFunnel": {"box.tail.ts.net:443": True},
        })
        sudo_cmds = []
        with mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/tailscale" if x == "tailscale" else "/usr/bin/systemctl"), \
             mock.patch.object(setup, "_tailscaled_active", return_value=False), \
             mock.patch.object(setup, "_tailscale_operator", return_value=""), \
             mock.patch.object(system, "run_sudo", side_effect=lambda cmd, **kw: (sudo_cmds.append(cmd), 0)[1]), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=serve_json), \
             redirect_stdout(io.StringIO()):
            url = setup._setup_tailscale(ctx, 8791)

        self.assertEqual(url, "https://box.tail.ts.net")
        self.assertEqual(ctx.answers["funnel_https_port"], 443)
        self.assertEqual(len(prompts), 1)
        self.assertIn("start tailscaled", prompts[0])
        self.assertIn("let alice manage Tailscale without sudo", prompts[0])
        self.assertEqual(sudo_cmds, [
            ["systemctl", "enable", "--now", "tailscaled"],
            ["/usr/bin/tailscale", "set", "--operator=alice"],
        ])

    def test_sign_in_detects_account_and_probes_once(self):
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        fake_bridge = types.ModuleType("agy_at_home.bridge")
        fake_bridge.ensure_browser = mock.Mock()
        fake_bridge.detect_signed_in_account = mock.Mock(return_value="alice@gmail.com")
        fake_bridge.probe_account = mock.Mock(return_value={
            "account": "alice@gmail.com",
            "modes": {"auto": True, "fast": True, "deep": True, "code": True},
            "task_mode": True,
            "connector": False,
            "url_prefix": "https://gemini.google.com/u/0",
        })
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda _p: "",   # press Enter to accept detected account
        )
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(setup, "_is_headless", return_value=False), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True), \
             redirect_stdout(io.StringIO()):
            setup.run_sign_in(ctx)

        fake_bridge.detect_signed_in_account.assert_called_once()
        fake_bridge.probe_account.assert_called_once_with("alice@gmail.com", "AGY at Home")
        self.assertEqual(ctx.answers["account"], "alice@gmail.com")
        self.assertEqual(config.read_env_file(self.config_path).get("AGY_AT_HOME_ACCOUNT"), "alice@gmail.com")

    def test_plan_check_saves_auto_when_deep_unavailable(self):
        state = {
            "version": 1,
            "done": [],
            "answers": {
                "account": "user@example.com",
                "probe": {
                    "account": "user@example.com",
                    "modes": {"auto": True, "fast": False, "deep": False, "code": False},
                    "task_mode": False,
                    "connector": False,
                    "url_prefix": "https://gemini.google.com/u/0",
                },
            },
            "completed": False,
        }
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path,
                                 ran_steps={"sign_in"})
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(bridge, "ACCOUNT_CACHE", self.tmp / "accounts.json"):
            setup.run_plan(ctx)
            self.assertEqual(bridge.known_plan("user@example.com"), "free")
        self.assertEqual(ctx.answers["model"], "best")
        saved = config.read_env_file(self.config_path)
        self.assertEqual(saved.get("AGY_AT_HOME_MODEL"), "best")
        self.assertIn("will use Auto", buf.getvalue())

    def test_plan_check_saves_deep_when_deep_available(self):
        state = {
            "version": 1,
            "done": [],
            "answers": {
                "account": "pro@example.com",
                "probe": {
                    "account": "pro@example.com",
                    "modes": {"auto": True, "fast": True, "deep": True, "code": True},
                    "task_mode": True,
                    "connector": True,
                    "url_prefix": "https://gemini.google.com/u/0",
                },
            },
            "completed": False,
        }
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path,
                                 ran_steps={"sign_in"})
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(bridge, "ACCOUNT_CACHE", self.tmp / "accounts.json"):
            setup.run_plan(ctx)
            self.assertEqual(bridge.known_plan("pro@example.com"), "paid")
        self.assertEqual(ctx.answers["model"], "best")
        saved = config.read_env_file(self.config_path)
        self.assertEqual(saved.get("AGY_AT_HOME_MODEL"), "best")
        self.assertIn("will use Neon", buf.getvalue())

    def test_migrate_model_default_turns_setup_choice_into_best_once(self):
        for saved_by_setup in ("deep", "auto"):
            setup.save_state({"done": [], "answers": {"model": saved_by_setup}, "completed": True}, self.state_path)
            config.set_config_value("AGY_AT_HOME_MODEL", saved_by_setup, path=self.config_path, update_env=False)
            self.assertTrue(setup.migrate_model_default(self.config_path, self.state_path))
            self.assertEqual(config.read_env_file(self.config_path)["AGY_AT_HOME_MODEL"], "best")
            self.assertEqual(setup.load_state(self.state_path)["answers"]["model"], "best")
            # A model the user picks afterwards is left alone
            config.set_config_value("AGY_AT_HOME_MODEL", saved_by_setup, path=self.config_path, update_env=False)
            self.assertFalse(setup.migrate_model_default(self.config_path, self.state_path))
            self.assertEqual(config.read_env_file(self.config_path)["AGY_AT_HOME_MODEL"], saved_by_setup)

        # A user who changed the model away from setup's choice keeps it
        setup.save_state({"done": [], "answers": {"model": "deep"}, "completed": True}, self.state_path)
        config.set_config_value("AGY_AT_HOME_MODEL", "fast", path=self.config_path, update_env=False)
        self.assertFalse(setup.migrate_model_default(self.config_path, self.state_path))
        self.assertEqual(config.read_env_file(self.config_path)["AGY_AT_HOME_MODEL"], "fast")

    def test_renewed_token_for_an_existing_client_is_not_a_new_connection(self):
        oauth_file = self.state_dir / "oauth.json"
        oauth_file.write_text(json.dumps({"refresh": {"r0": {"client_id": "claude"}}}))
        _, before = setup._read_oauth_ids(oauth_file)
        oauth_file.write_text(json.dumps({"refresh": {"r9": {"client_id": "claude"}}}))
        tokens, after = setup._read_oauth_ids(oauth_file)
        self.assertEqual(tokens, {"r9"})
        self.assertFalse(after - before)
        oauth_file.write_text(json.dumps({"refresh": {"r9": {"client_id": "claude"}, "r1": {"client_id": "gemini"}}}))
        _, after = setup._read_oauth_ids(oauth_file)
        self.assertEqual(after - before, {"gemini"})

    def test_connector_confirmation_fires_on_new_refresh_token(self):
        (self.state_dir / "passphrase").write_text("secret-pass-42\n")
        oauth_file = self.state_dir / "oauth.json"
        oauth_file.write_text(json.dumps({"clients": {}, "access": {}, "refresh": {}}))

        state = {
            "version": 1,
            "done": [],
            "answers": {
                "account": "user@example.com",
                "public_url": "https://devbox.tail12345.ts.net",
                "connector": "AGY at Home",
                "probe": {"url_prefix": "https://gemini.google.com/u/1"},
            },
            "completed": False,
        }

        events: list[str] = []
        fake_bridge = types.ModuleType("agy_at_home.bridge")

        def fake_probe(acct, conn):
            events.append("probe")
            return {
                "account": "user@example.com",
                "modes": {"auto": True, "fast": True, "deep": True, "code": True},
                "task_mode": True,
                "connector": True,
                "url_prefix": "https://gemini.google.com/u/1",
            }

        fake_bridge.probe_account = mock.Mock(side_effect=fake_probe)

        def write_token_soon():
            time.sleep(0.08)
            oauth_file.write_text(json.dumps({
                "clients": {"c1": {"client_id": "c1"}},
                "access": {"a1": {}},
                "refresh": {"r1": {"client_id": "c1"}},
            }))

        t = threading.Thread(target=write_token_soon, daemon=True)
        t.start()

        def fake_input(prompt: str) -> str:
            events.append(f"input:{prompt[:20]}")
            return ""

        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            poll_interval=0.02,
            input_fn=fake_input,
        )
        buf = io.StringIO()
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(config, "server_state_dir", return_value=self.state_dir), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True) as open_mock, \
             mock.patch.object(setup, "_copy_to_clipboard", return_value=True) as clip_mock, \
             redirect_stdout(buf):
            setup.run_connector(ctx)
        t.join(timeout=2)

        output = buf.getvalue()
        open_mock.assert_called_once_with("https://gemini.google.com/u/1/customize/connectors")
        clip_mock.assert_called_once_with("https://devbox.tail12345.ts.net/mcp")
        self.assertIn("copied to the clipboard", output)
        self.assertIn("https://devbox.tail12345.ts.net/mcp", output)
        self.assertIn("secret-pass-42", output)
        self.assertIn("Gemini authorized your server", output)
        self.assertIn('"AGY at Home" is connected in Gemini', output)
        fake_bridge.probe_account.assert_called_once_with("user@example.com", "AGY at Home")
        # Must wait for Enter after step 6 BEFORE calling probe_account
        self.assertLess(events.index("input:Finish step 6 (name "), events.index("probe"))

    def test_connector_existing_oauth_not_in_gemini_continues_full_flow(self):
        (self.state_dir / "passphrase").write_text("secret-pass\n")
        oauth_file = self.state_dir / "oauth.json"
        oauth_file.write_text(json.dumps({"clients": {"c1": {}}, "access": {}, "refresh": {"r1": {"client_id": "c1"}}}))

        state = {
            "version": 1,
            "done": [],
            "answers": {
                "account": "user@example.com",
                "public_url": "https://devbox.tail12345.ts.net",
                "connector": "AGY at Home",
                "probe": {"url_prefix": "https://gemini.google.com/u/0"},
            },
            "completed": False,
        }

        fake_bridge = types.ModuleType("agy_at_home.bridge")
        fake_bridge.probe_account = mock.Mock(side_effect=[
            {"account": "user@example.com", "connector": False, "url_prefix": "https://gemini.google.com/u/0"},
            {"account": "user@example.com", "connector": False, "url_prefix": "https://gemini.google.com/u/0"},
            {"account": "user@example.com", "connector": True, "url_prefix": "https://gemini.google.com/u/0"},
        ])

        def write_new_client():
            time.sleep(0.08)
            oauth_file.write_text(json.dumps({
                "clients": {"c1": {}, "c2": {}},
                "access": {},
                "refresh": {"r1": {"client_id": "c1"}, "r2": {"client_id": "c2"}},
            }))

        t = threading.Thread(target=write_new_client, daemon=True)
        t.start()

        # 1: Keep existing? -> y; 2: Finish step 6 Enter -> ""; 3: Custom name -> "My Custom Box"; 4: Permissions Enter -> ""
        answers = iter(["y", "", "My Custom Box", ""])
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            poll_interval=0.02,
            input_fn=lambda _prompt: next(answers),
        )
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(config, "server_state_dir", return_value=self.state_dir), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True), \
             mock.patch.object(setup, "_copy_to_clipboard", return_value=False), \
             redirect_stdout(io.StringIO()):
            setup.run_connector(ctx)
        t.join(timeout=2)

        self.assertEqual(ctx.answers["connector"], "My Custom Box")
        self.assertEqual(config.read_env_file(self.config_path).get("AGY_AT_HOME_CONNECTOR"), "My Custom Box")

    def test_bridge_detect_signed_in_account_and_empty_string_default(self):
        fake_br = mock.Mock()
        fake_br.eval.return_value = "Google Account: Jane Doe (jane@gmail.com)"
        with mock.patch.object(bridge, "Browser", return_value=fake_br) as br_cls:
            self.assertEqual(bridge.detect_signed_in_account(), "jane@gmail.com")
        br_cls.assert_called_once_with(session="agyh-setup")

        # probe_account("", ...) must not fall back to bridge.ACCOUNT
        fake_br2 = mock.Mock()
        fake_br2.run.side_effect = lambda *a, **kw: "https://gemini.google.com/u/0/app" if a[:2] == ("get", "url") else ""
        fake_br2.try_ref.return_value = None
        fake_br2.eval.return_value = "Google Account: Default (default@gmail.com)"
        with mock.patch.object(bridge, "ACCOUNT", "other@gmail.com"), \
             mock.patch.object(bridge, "ensure_browser"), \
             mock.patch.object(bridge, "ACCOUNT_CACHE", self.tmp / "accounts.json"), \
             mock.patch("time.sleep"), \
             mock.patch.object(bridge, "Browser", return_value=fake_br2):
            res = bridge.probe_account("", "AGY at Home")
        self.assertEqual(res["account"], "default@gmail.com")
        fake_br2.run.assert_any_call("tab", "new", "https://gemini.google.com/app")

    def test_server_rechecks_port_rewrites_cloudflare_and_enables_linger(self):
        server_dir = self.tmp / "server"
        server_dir.mkdir()
        (server_dir / "install.sh").write_text("#!/bin/sh\nexit 0\n")
        cf_cfg = self.tmp / "agy-at-home.yml"
        cf_cfg.write_text("tunnel: tid\ningress:\n  - hostname: mcp.ex.com\n    service: http://127.0.0.1:8791\n")

        state = {
            "version": 1,
            "done": [],
            "answers": {
                "server_dir": str(server_dir),
                "port": 8791,
                "access_mode": "full",
                "tunnel_type": "cloudflare",
                "tunnel_config": str(cf_cfg),
                "public_url": "https://mcp.ex.com",
            },
            "completed": False,
        }
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            poll_interval=0.01,
            health_timeout=2.0,
            input_fn=lambda _p: "",
        )
        run_envs = []

        def fake_streamed(cmd, *, env=None):
            run_envs.append(env or {})
            return 0, "service: active\n"

        def fake_subproc(cmd, **kw):
            if cmd[0] == "loginctl":
                return mock.Mock(returncode=0, stdout="Linger=no\n", stderr="")
            return mock.Mock(returncode=0, stdout="active\n", stderr="")

        with mock.patch.object(system, "pick_port", return_value=system.PortChoice(8792, True, "vm-mcp (pid 1)", False)), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch.object(system, "run_sudo", return_value=0) as sudo_mock, \
             mock.patch.object(system, "run_streamed", side_effect=fake_streamed), \
             mock.patch("shutil.which", return_value="/usr/bin/loginctl"), \
             mock.patch("subprocess.run", side_effect=fake_subproc), \
             mock.patch.object(setup, "_unit_active", return_value=True), \
             mock.patch.object(setup, "_wait_health", return_value=(True, 200, "ok")), \
             redirect_stdout(io.StringIO()):
            setup.run_server(ctx)

        self.assertIn("service: http://127.0.0.1:8792", cf_cfg.read_text())
        self.assertEqual(run_envs[0].get("PORT"), "8792")
        self.assertEqual(run_envs[0].get("AGY_AT_HOME_SETUP"), "1")
        sudo_mock.assert_called_once()
        self.assertEqual(sudo_mock.call_args[0][0], ["loginctl", "enable-linger", "alice"])

    def test_live_test_prints_t3_snippet_when_settings_exist(self):
        t3_settings = self.home / ".t3" / "userdata" / "settings.json"
        t3_settings.parent.mkdir(parents=True)
        t3_settings.write_text("{}\n")
        state = {
            "version": 1,
            "done": [],
            "answers": {
                "public_url": "https://box.tail.ts.net",
                "access_mode": "full",
                "account": "alice@gmail.com",
                "model": "deep",
                "connector": "AGY at Home",
            },
            "completed": False,
        }
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        buf = io.StringIO()
        with mock.patch.object(setup.doctor, "live_test", return_value=None), \
             redirect_stdout(buf):
            setup.run_live_test(ctx)
        out = buf.getvalue()
        self.assertIn("Setup complete!", out)
        self.assertIn("acpRegistry", out)

    def test_fresh_install_occupied_8791_does_not_hijack_foreign_funnel(self):
        # rev1 #1 / rev3 #1: foreign service holds 8791 + Funnel :443 -> 127.0.0.1:8791.
        # Fresh install must pick 8792 and create Funnel on :8443, never replacing :443.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda _p: "",
        )
        serve_json = json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
            "AllowFunnel": {"box.tail.ts.net:443": True},
        })
        streamed_cmds = []
        with mock.patch.object(system, "pick_port", return_value=system.PortChoice(8792, True, "vm-mcp.service (pid 1372)", False)), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_operator", return_value="alice"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=serve_json), \
             mock.patch.object(system, "run_streamed", side_effect=lambda cmd, **kw: (streamed_cmds.append(cmd), (0, ""))[1]), \
             redirect_stdout(io.StringIO()):
            setup.run_access_url(ctx)

        self.assertNotIn("prev_port", ctx.answers)
        self.assertEqual(ctx.answers["port"], 8792)
        self.assertEqual(ctx.answers["funnel_https_port"], 8443)
        self.assertEqual(ctx.answers["public_url"], "https://box.tail.ts.net:8443")
        self.assertEqual(streamed_cmds, [["/usr/bin/tailscale", "funnel", "--bg", "--https=8443", "8792"]])

    def test_requirements_uv_curl_download_failure_stops_under_yes(self):
        # rev1 #3: curl failure must not be masked by sh and must not infinite-loop under --yes.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        prompts: list[str] = []
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            yes=True,
            input_fn=lambda p: (prompts.append(p), "n")[1],
        )
        missing_uv = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", False, "uv not found", False, ""),
            ("bubblewrap", True, "bwrap", False, ""),
            ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
        ]
        with mock.patch.object(setup, "_collect_requirements", return_value=missing_uv), \
             mock.patch.object(setup, "_detect_pkg_manager", return_value="pacman"), \
             mock.patch.object(setup.doctor, "_browser_binary", return_value="/usr/bin/google-chrome"), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/curl" if x == "curl" else None), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=6)) as sub_run, \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                setup.run_requirements(ctx)

        self.assertIn("uv", str(cm.exception))
        # curl failed (exit 6), so sh must never have been invoked
        sub_run.assert_called_once()
        self.assertEqual(sub_run.call_args[0][0][0], "curl")
        self.assertTrue(any("Check again?" in p for p in prompts))

    def test_requirements_chrome_deb_sets_readable_permissions(self):
        # rev1 #11: chmod 0755 on temp dir and 0644 on .deb so _apt doesn't warn.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        observed_modes: list[tuple[int, int]] = []

        def fake_dl(cmd, **kw):
            deb_path = Path(cmd[-1])
            deb_path.write_bytes(b"fake-deb")
            return mock.Mock(returncode=0)

        def fake_sudo(cmd, **kw):
            if cmd[:3] == ["apt-get", "install", "-y"] and cmd[-1].endswith(".deb"):
                deb = Path(cmd[-1])
                observed_modes.append((deb.parent.stat().st_mode & 0o777, deb.stat().st_mode & 0o777))
            return 0

        with mock.patch("platform.machine", return_value="x86_64"), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/curl" if x == "curl" else None), \
             mock.patch("subprocess.run", side_effect=fake_dl), \
             mock.patch.object(system, "run_sudo", side_effect=fake_sudo):
            actions, _ = setup._build_install_actions(ctx, {"browser"}, "apt")
            for act in actions:
                self.assertEqual(act.run(), 0)

        self.assertEqual(observed_modes, [(0o755, 0o644)])

    def test_tailscale_install_curl_failure_and_missing_curl(self):
        # rev1 #3: missing curl raises clear error; curl failure raises download error without running sh.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path, yes=True)
        with mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", return_value=None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=False), \
             mock.patch.object(setup, "_detect_pkg_manager", return_value="apt"), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                setup._setup_tailscale(ctx, 8791)
        self.assertIn("curl is not installed", str(cm.exception))

        with mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/curl" if x == "curl" else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=False), \
             mock.patch.object(setup, "_detect_pkg_manager", return_value="apt"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=22)) as sub_run, \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm2:
                setup._setup_tailscale(ctx, 8791)
        self.assertIn("Tailscale download failed", str(cm2.exception))
        sub_run.assert_called_once()
        self.assertEqual(sub_run.call_args[0][0][0], "curl")

    def test_tailscale_operator_checked_after_start_and_sudo_v_before_streamed(self):
        # rev1 #4 & #5 / rev3 #8: tailscaled starts first, then operator 'bob' is detected and preserved when declined,
        # and sudo -v is run before run_streamed([sudo, ...]).
        state = {"version": 1, "done": [], "answers": {"port": 8791, "tunnel_type": "tailscale", "funnel_https_port": 8443}, "completed": False}
        prompts: list[str] = []
        answers = iter(["y", "n"])  # approve root_steps, decline replacing 'bob'
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda p: (prompts.append(p), next(answers))[1],
        )
        serve_json = json.dumps({
            "TCP": {"8443": {"HTTPS": True}},
            "Web": {"box.tail.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
            "AllowFunnel": {"box.tail.ts.net:8443": True},
        })
        sudo_cmds = []
        streamed_cmds = []
        with mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl", "sudo") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=False), \
             mock.patch.object(setup, "_tailscale_operator", return_value="bob"), \
             mock.patch.object(system, "run_sudo", side_effect=lambda cmd, **kw: (sudo_cmds.append(cmd), 0)[1]), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=serve_json), \
             mock.patch.object(system, "run_streamed", side_effect=lambda cmd, **kw: (streamed_cmds.append(cmd), (0, ""))[1]), \
             redirect_stdout(io.StringIO()):
            url = setup._setup_tailscale(ctx, 8792)

        self.assertEqual(url, "https://box.tail.ts.net:8443")
        # Must NOT have overwritten bob with tailscale set --operator=alice
        self.assertNotIn(["/usr/bin/tailscale", "set", "--operator=alice"], sudo_cmds)
        # Must have started tailscaled and run sudo -v before streaming funnel
        self.assertEqual(sudo_cmds[0], ["systemctl", "enable", "--now", "tailscaled"])
        self.assertIn(["-v"], sudo_cmds)
        self.assertEqual(streamed_cmds, [["/usr/bin/sudo", "/usr/bin/tailscale", "funnel", "--bg", "--https=8443", "8792"]])
        self.assertTrue(any("bob" in p for p in prompts))

    def test_tailscale_serve_status_empty_fails_instead_of_assuming_free(self):
        # rev1 #6: empty serve status must raise instead of treating :443 as free.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        with mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_operator", return_value="alice"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=""), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                setup._setup_tailscale(ctx, 8791)
        self.assertIn("tailscale serve status --json", str(cm.exception))

    def test_reapply_tunnel_for_port_calls_choose_tunnel_when_tailscale_returns_none(self):
        # rev1 #7: returning None from _setup_tailscale (user chose 'c') must invoke _choose_tunnel.
        state = {"version": 1, "done": [], "answers": {"tunnel_type": "tailscale", "public_url": "https://old.ts.net"}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        with mock.patch.object(setup, "_setup_tailscale", return_value=None), \
             mock.patch.object(setup, "_choose_tunnel") as choose_mock:
            setup._reapply_tunnel_for_port(ctx, 8792)
        choose_mock.assert_called_once_with(ctx, 8792)

    def test_server_saves_port_when_unchanged_and_retries_on_install_sh_port_conflict(self):
        # rev1 #10, #14 & rev3 #3: port saved unconditionally; "is used by another program" triggers port switch;
        # _get_server_journal receives since=... so stale journal lines don't false-trigger.
        server_dir = self.tmp / "server"
        server_dir.mkdir()
        (server_dir / "install.sh").write_text("#!/bin/sh\nexit 0\n")

        state = {
            "version": 1,
            "done": [],
            "answers": {
                "server_dir": str(server_dir),
                "access_mode": "full",
                "tunnel_type": "custom",
                "public_url": "https://mcp.ex.com",
            },
            "completed": False,
        }
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            poll_interval=0.01,
            health_timeout=2.0,
            input_fn=lambda _p: "",
        )
        attempts = [
            (1, "error: port 8791 is used by another program; pick another: PORT=8792 ./install.sh\n"),
            (0, "service: active\n"),
        ]
        seen_ports = []
        journal_sinces = []

        def fake_streamed(cmd, *, env=None):
            seen_ports.append((env or {}).get("PORT"))
            return attempts.pop(0)

        def fake_journal(lines=30, since=None):
            journal_sinces.append(since)
            return ""

        with mock.patch.object(system, "pick_port", side_effect=[
                system.PortChoice(8791, False, "", False),
                system.PortChoice(8792, False, "", False),
             ]), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch.object(system, "run_streamed", side_effect=fake_streamed), \
             mock.patch.object(setup, "_get_server_journal", side_effect=fake_journal), \
             mock.patch.object(setup, "_unit_active", return_value=True), \
             mock.patch.object(setup, "_wait_health", return_value=(True, 200, "ok")), \
             mock.patch("shutil.which", return_value=None), \
             redirect_stdout(io.StringIO()):
            setup.run_server(ctx)

        self.assertEqual(seen_ports, ["8791", "8792"])
        self.assertEqual(ctx.answers["port"], 8792)
        self.assertEqual(len(journal_sinces), 1)
        self.assertIsNotNone(journal_sinces[0])

    def test_sign_in_yes_waits_for_human_and_ignores_declined_account(self):
        # rev1 #8 & rev3 #2: --yes still waits for Enter during human sign-in; declining alice@gmail.com
        # does not silently re-accept alice@gmail.com if detect_signed_in_account returns it again.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        fake_bridge = types.ModuleType("agy_at_home.bridge")
        fake_bridge.ensure_browser = mock.Mock()
        fake_bridge.detect_signed_in_account = mock.Mock(side_effect=[None, "bob@gmail.com"])
        fake_bridge.probe_account = mock.Mock(return_value={
            "account": "bob@gmail.com",
            "modes": {"auto": True, "fast": True, "deep": True, "code": True},
            "task_mode": True,
            "connector": False,
            "url_prefix": "https://gemini.google.com/u/0",
        })
        prompts: list[str] = []
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            yes=True,
            input_fn=lambda p: (prompts.append(p), "")[1],
        )
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(setup, "_is_headless", return_value=False), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True), \
             redirect_stdout(io.StringIO()):
            setup.run_sign_in(ctx)

        self.assertTrue(any("Press Enter once you have signed in" in p for p in prompts))
        self.assertEqual(ctx.answers["account"], "bob@gmail.com")

        # Part 2: user declines alice@gmail.com, detect_signed_in_account still returns alice@gmail.com -> must prompt for email.
        state2 = {"version": 1, "done": [], "answers": {}, "completed": False}
        fake_bridge2 = types.ModuleType("agy_at_home.bridge")
        fake_bridge2.ensure_browser = mock.Mock()
        fake_bridge2.detect_signed_in_account = mock.Mock(side_effect=["alice@gmail.com", "alice@gmail.com"])
        fake_bridge2.probe_account = mock.Mock(return_value={
            "account": "carol@gmail.com",
            "modes": {"auto": True},
            "task_mode": False,
            "connector": False,
            "url_prefix": "https://gemini.google.com/u/1",
        })
        answers2 = iter(["n", "", "carol@gmail.com"])
        ctx2 = setup.SetupContext(
            state=state2,
            state_path=self.state_path,
            config_path=self.config_path,
            input_fn=lambda _p: next(answers2),
        )
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge2}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge2, create=True), \
             mock.patch.object(setup, "_is_headless", return_value=False), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True), \
             redirect_stdout(io.StringIO()):
            setup.run_sign_in(ctx2)
        self.assertEqual(ctx2.answers["account"], "carol@gmail.com")

    def test_headless_display_unit_created_reused_and_fallback_to_100(self):
        # rev1 #2 / headless display unit: creates Xvfb systemd unit, enables --now after reset-failed,
        # saves AGY_AT_HOME_DISPLAY, falls back to :100 if :99 is stale, and reuses :99 if working.
        state = {"version": 1, "done": [], "answers": {}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)

        # Case 1: :99 is free -> write unit, daemon-reload, reset-failed, enable --now, save :99
        sub_cmds = []
        ans_calls = [False, True]  # not running initially, answers after systemctl enable --now
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_DISPLAY": ""}, clear=False), \
             mock.patch.object(setup, "_x_display_answers", side_effect=ans_calls), \
             mock.patch.object(setup, "_x_display_socket", return_value=self.tmp / "no-sock"), \
             mock.patch.object(setup, "_x_display_lock", return_value=self.tmp / "no-lock"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("Xvfb", "systemctl") else None), \
             mock.patch("subprocess.run", side_effect=lambda cmd, **kw: (sub_cmds.append(cmd), mock.Mock(returncode=0, stdout="", stderr=""))[1]):
            disp = setup._ensure_headless_display(ctx, timeout_s=1.0)
            self.assertEqual(os.environ.get("AGY_AT_HOME_DISPLAY"), ":99")

        self.assertEqual(disp, ":99")
        self.assertEqual(config.read_env_file(self.config_path).get("AGY_AT_HOME_DISPLAY"), ":99")
        unit_file = self.xdg_config / "systemd" / "user" / system.DISPLAY_UNIT
        self.assertTrue(unit_file.is_file())
        unit_txt = unit_file.read_text()
        self.assertIn("/usr/bin/Xvfb :99 -screen 0 1280x800x24 -nolisten tcp", unit_txt)
        self.assertIn("Restart=on-failure", unit_txt)
        self.assertIn("WantedBy=default.target", unit_txt)
        self.assertEqual(sub_cmds, [
            ["/usr/bin/systemctl", "--user", "daemon-reload"],
            ["/usr/bin/systemctl", "--user", "reset-failed", system.DISPLAY_UNIT],
            ["/usr/bin/systemctl", "--user", "enable", system.DISPLAY_UNIT],
            ["/usr/bin/systemctl", "--user", "restart", system.DISPLAY_UNIT],
        ])

        # Case 2: :99 has stale lock (not answering) -> picks :100
        stale_lock = self.tmp / "X99-lock"
        stale_lock.write_text("99999\n")
        ans_calls2 = [False, True]
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_DISPLAY": ""}, clear=False), \
             mock.patch.object(setup, "_x_display_answers", side_effect=ans_calls2), \
             mock.patch.object(setup, "_x_display_socket", return_value=self.tmp / "no-sock"), \
             mock.patch.object(setup, "_x_display_lock", side_effect=lambda n: stale_lock if n == 99 else self.tmp / f"no-lock-{n}"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("Xvfb", "systemctl") else None), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            disp2 = setup._ensure_headless_display(ctx, timeout_s=1.0)
        self.assertEqual(disp2, ":100")
        self.assertIn("/usr/bin/Xvfb :100 -screen 0 1280x800x24 -nolisten tcp", unit_file.read_text())
        self.assertEqual(config.read_env_file(self.config_path).get("AGY_AT_HOME_DISPLAY"), ":100")

        # Case 3: :99 already answers as a working X display -> reuse :99 without running systemctl
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_DISPLAY": ""}, clear=False), \
             mock.patch.object(setup, "_x_display_answers", return_value=True), \
             mock.patch("subprocess.run") as sub_run3:
            disp3 = setup._ensure_headless_display(ctx, timeout_s=1.0)
        self.assertEqual(disp3, ":99")
        sub_run3.assert_not_called()

    def test_open_url_uses_pin_tab_and_detect_short_circuits_on_accounts_google(self):
        # rev3 #4: _open_url_in_bridge_browser passes --pin-tab; detect_signed_in_account returns None immediately on accounts.google.com.
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as sub_run:
            ok = setup._open_url_in_bridge_browser("https://gemini.google.com")
        self.assertTrue(ok)
        self.assertIn("--pin-tab", sub_run.call_args[0][0])

        fake_br = mock.Mock()
        fake_br.eval.return_value = "__SIGNIN__"
        with mock.patch.object(bridge, "Browser", return_value=fake_br), \
             mock.patch("time.sleep") as sleep_mock:
            self.assertIsNone(bridge.detect_signed_in_account())
        fake_br.eval.assert_called_once()
        sleep_mock.assert_not_called()

    def test_connector_box_fits_80_columns(self):
        # rev3 #7: box lines must not exceed 80 columns even with clipboard note.
        box = setup.format_connector_box(
            "alice@gmail.com",
            "https://gemini.google.com/u/0",
            "https://terminalzero.tail7f4677.ts.net/mcp",
            "secret-pass-42",
            "AGY at Home",
            opened_in_browser=True,
            copied_to_clipboard=True,
        )
        for line in box.splitlines():
            self.assertLessEqual(len(line), 80, f"Line exceeds 80 cols ({len(line)}): {line}")



class SmallFixesTest(unittest.TestCase):
    def test_saved_display_dead(self):
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_DISPLAY": ":123"}, clear=False):
            os.environ.pop("DISPLAY", None)
            os.environ.pop("WAYLAND_DISPLAY", None)
            with mock.patch.object(setup, "_x_display_answers", return_value=False):
                self.assertTrue(setup._saved_display_dead())
            with mock.patch.object(setup, "_x_display_answers", return_value=True):
                self.assertFalse(setup._saved_display_dead())
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_DISPLAY": ":123", "DISPLAY": ":0"}, clear=False):
            self.assertFalse(setup._saved_display_dead())

    def test_curl_run_without_curl(self):
        with mock.patch("shutil.which", return_value=None), mock.patch("subprocess.run") as run, \
                redirect_stdout(io.StringIO()):
            r = setup._curl_run(["curl", "-fsSL", "https://example.invalid", "-o", "/dev/null"])
        self.assertEqual(r.returncode, 127)
        run.assert_not_called()


class TailscaleAndAgentModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-ts-agent-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.xdg_config = self.home / ".config"
        self.xdg_state = self.home / ".local" / "state"
        self.xdg_cache = self.home / ".cache"
        self.state_dir = self.xdg_state / "agy-at-home"
        self.config_dir = self.xdg_config / "agy-at-home"
        self.cache_dir = self.xdg_cache / "agy-at-home"
        self.state_dir.mkdir(parents=True)
        self.config_dir.mkdir(parents=True)
        self.cache_dir.mkdir(parents=True)
        self.state_path = self.config_dir / "setup.json"
        self.config_path = self.config_dir / "config"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.xdg_config),
                "XDG_STATE_HOME": str(self.xdg_state),
                "XDG_CACHE_HOME": str(self.xdg_cache),
                "AGY_AT_HOME_CONFIG": str(self.config_path),
                "AGY_AT_HOME_CACHE": str(self.cache_dir),
                "AGY_AT_HOME_CONNECTOR": "",
                "AGY_AT_HOME_ACCOUNT": "",
                "AGY_AT_HOME_AGENT": "",
                "NO_COLOR": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    # --- Part 1: Tailscale bug fixes ---

    def test_tailscale_starting_to_running_after_up(self):
        state = {"version": 1, "done": [], "answers": {"port": 8791}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        serve_json = json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
            "AllowFunnel": {"box.tail.ts.net:443": True},
        })
        statuses = iter([
            ("Stopped", ""),
            ("Starting", ""),
            ("Starting", ""),
            ("Running", "box.tail.ts.net"),
        ])
        streamed = []
        with mock.patch.object(setup, "TAILSCALE_UP_POLL", 0.001), \
             mock.patch.object(setup, "TAILSCALE_UP_TIMEOUT", 2.0), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_operator", return_value="alice"), \
             mock.patch.object(setup, "_tailscale_raw_status", side_effect=lambda _ts: next(statuses)), \
             mock.patch.object(system, "run_streamed", side_effect=lambda cmd, **kw: (streamed.append(cmd), (0, ""))[1]), \
             mock.patch.object(system, "tailscale_serve_status", return_value=serve_json), \
             redirect_stdout(io.StringIO()):
            url = setup._setup_tailscale(ctx, 8791)

        self.assertEqual(url, "https://box.tail.ts.net")
        self.assertEqual(streamed, [["/usr/bin/tailscale", "up"]])

    def test_tailscale_stopped_on_resume_fails_check_and_reruns_up(self):
        state = {
            "version": 1,
            "done": ["access_url"],
            "answers": {
                "access_mode": "full",
                "tunnel_type": "tailscale",
                "public_url": "https://box.tail.ts.net",
                "port": 8791,
                "funnel_https_port": 443,
            },
            "completed": False,
        }
        setup.save_state(state, self.state_path)
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)

        # Stopped -> check_access_url must fail
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Stopped", "box.tail.ts.net")):
            ok, msg = setup.check_access_url(ctx)
        self.assertFalse(ok)
        self.assertIn("Stopped", msg)

        # Running, but Funnel mapping missing -> check_access_url must fail
        empty_serve = json.dumps({"TCP": {}, "Web": {}, "AllowFunnel": {}})
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=empty_serve):
            ok_missing, msg_missing = setup.check_access_url(ctx)
        self.assertFalse(ok_missing)
        self.assertIn("Funnel", msg_missing)

        # Running, serve status unreadable ("can't tell") -> passes because Tailscale is Running
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Running", "box.tail.ts.net")), \
             mock.patch.object(system, "tailscale_serve_status", return_value=""):
            ok_cant_tell, _ = setup.check_access_url(ctx)
        self.assertTrue(ok_cant_tell)

        # Full resumed run_setup with Stopped -> reruns access_url and calls `tailscale up`
        serve_json = json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8791"}}}},
            "AllowFunnel": {"box.tail.ts.net:443": True},
        })
        statuses = iter([
            ("Stopped", "box.tail.ts.net"),   # check_access_url
            ("Stopped", "box.tail.ts.net"),   # ensure_tailscale_running initial
            ("Running", "box.tail.ts.net"),   # poll after tailscale up
        ])
        streamed = []
        only_access = [setup.Step("access_url", "Access & public URL", setup.check_access_url, setup.run_access_url)]
        with mock.patch.object(setup, "STEPS", only_access), \
             mock.patch.object(setup, "TAILSCALE_UP_POLL", 0.001), \
             mock.patch.object(system, "pick_port", return_value=system.PortChoice(8791, False, "", False)), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_operator", return_value="alice"), \
             mock.patch.object(setup, "_tailscale_raw_status", side_effect=lambda _ts: next(statuses)), \
             mock.patch.object(system, "run_streamed", side_effect=lambda cmd, **kw: (streamed.append(cmd), (0, ""))[1]), \
             mock.patch.object(system, "tailscale_serve_status", return_value=serve_json), \
             redirect_stdout(io.StringIO()):
            rc = setup.run_setup(state_path=self.state_path, config_path=self.config_path, yes=True, is_tty=True)
        self.assertEqual(rc, 0)
        self.assertEqual(streamed, [["/usr/bin/tailscale", "up"]])

    def test_tailscale_needs_login_shows_auth_url(self):
        state = {"version": 1, "done": [], "answers": {"port": 8791}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        auth_url = "https://login.tailscale.com/a/abc123def"
        buf = io.StringIO()
        with mock.patch.object(setup, "TAILSCALE_UP_POLL", 0.001), \
             mock.patch.object(setup, "TAILSCALE_UP_TIMEOUT", 0.01), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("NeedsLogin", "")), \
             mock.patch.object(setup, "_tailscale_auth_url", return_value=auth_url), \
             mock.patch.object(system, "run_streamed", return_value=(0, "")) as streamed, \
             redirect_stdout(buf):
            with self.assertRaises(RuntimeError) as cm:
                setup.ensure_tailscale_running("/usr/bin/tailscale", ctx=ctx)

        # Interactive: `tailscale up` runs (it shows the link and waits for the login itself).
        streamed.assert_called_once_with(["/usr/bin/tailscale", "up"])
        self.assertIn(auth_url, buf.getvalue())
        self.assertIn(auth_url, str(cm.exception))

    def test_tailscale_needs_login_interactive_runs_up_and_continues(self):
        state = {"version": 1, "done": [], "answers": {"port": 8791}, "completed": False}
        ctx = setup.SetupContext(state=state, state_path=self.state_path, config_path=self.config_path)
        statuses = iter([("NeedsLogin", ""), ("Running", "box.tail.ts.net")])
        with mock.patch.object(setup, "TAILSCALE_UP_POLL", 0.001), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_raw_status", side_effect=lambda ts: next(statuses)), \
             mock.patch.object(system, "run_streamed", return_value=(0, "")) as streamed, \
             redirect_stdout(io.StringIO()):
            backend, dns = setup.ensure_tailscale_running("/usr/bin/tailscale", ctx=ctx)
        streamed.assert_called_once_with(["/usr/bin/tailscale", "up"])
        self.assertEqual((backend, dns), ("Running", "box.tail.ts.net"))

    def test_server_public_health_retries_after_bringing_tailscale_up(self):
        server_dir = self.tmp / "server"
        server_dir.mkdir()
        (server_dir / "install.sh").write_text("#!/bin/sh\nexit 0\n")
        state = {
            "version": 1,
            "done": [],
            "answers": {
                "server_dir": str(server_dir),
                "port": 8791,
                "access_mode": "full",
                "tunnel_type": "tailscale",
                "public_url": "https://box.tail.ts.net",
            },
            "completed": False,
        }
        ctx = setup.SetupContext(
            state=state,
            state_path=self.state_path,
            config_path=self.config_path,
            poll_interval=0.01,
            health_timeout=2.0,
        )
        health_calls = [
            (True, 200, "ok"),          # local health
            (False, 0, "timeout"),      # first public health fails
            (True, 200, "ok"),          # retry public health passes
        ]
        ensure_calls = []

        def fake_ensure(ts, **kw):
            ensure_calls.append(ts)
            return ("Running", "box.tail.ts.net")

        with mock.patch.object(system, "pick_port", return_value=system.PortChoice(8791, False, "", False)), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch.object(system, "run_streamed", return_value=(0, "service: active\n")), \
             mock.patch.object(setup, "_unit_active", return_value=True), \
             mock.patch.object(setup, "_wait_health", side_effect=health_calls), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("Stopped", "box.tail.ts.net")), \
             mock.patch.object(setup, "ensure_tailscale_running", side_effect=fake_ensure), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/tailscale" if x == "tailscale" else None), \
             redirect_stdout(io.StringIO()):
            setup.run_server(ctx)

        # Called once before public health check, and once again to recover on failure
        self.assertEqual(len(ensure_calls), 2)

    def test_doctor_reports_tailscale_backend_state_and_fix(self):
        from agy_at_home import doctor as doc_mod

        r = doc_mod.Report()
        stopped_json = json.dumps({"BackendState": "Stopped", "Self": {"DNSName": "box.tail.ts.net."}})
        buf = io.StringIO()
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=stopped_json, stderr="")), \
             redirect_stdout(buf):
            doc_mod._check_tailscale_tunnel(r, "https://box.tail.ts.net")

        out = buf.getvalue()
        self.assertEqual(r.fails, 1)
        self.assertIn("Stopped", out)
        self.assertIn("tailscale up", out)
        self.assertIn("agy-at-home setup", out)

        r2 = doc_mod.Report()
        running_json = json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.tail.ts.net."}})
        buf2 = io.StringIO()
        with mock.patch("shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=running_json, stderr="")), \
             redirect_stdout(buf2):
            doc_mod._check_tailscale_tunnel(r2, "https://box.tail.ts.net")
        self.assertEqual(r2.fails, 0)
        self.assertIn("Running", buf2.getvalue())

    # --- Part 2: Agent mode & --status --json ---

    def test_agent_mode_never_calls_input_and_exits_10_on_sudo_n_failure(self):
        def boom(_prompt=""):
            raise AssertionError("input() must never be called in agent mode")

        missing_pkgs = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", True, "uv 0.5", False, ""),
            ("bubblewrap", False, "bwrap not found", False, ""),
            ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
        ]
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"AGY_AT_HOME_AGENT": "1"}, clear=False), \
             mock.patch.object(setup, "_collect_requirements", return_value=missing_pkgs), \
             mock.patch.object(setup, "_detect_pkg_manager", return_value="apt"), \
             mock.patch.object(setup.doctor, "_browser_binary", return_value="/usr/bin/google-chrome"), \
             mock.patch.object(system, "can_sudo_noninteractive", return_value=False), \
             mock.patch("shutil.which", side_effect=lambda x: "/usr/bin/curl" if x == "curl" else None), \
             redirect_stdout(buf):
            rc = setup.run_setup(
                state_path=self.state_path,
                config_path=self.config_path,
                input_fn=boom,
                is_tty=False,
            )

        out = buf.getvalue()
        self.assertEqual(rc, 10)
        self.assertIn("AGY-AT-HOME SETUP: NEEDS SUDO", out)
        self.assertIn("sudo apt-get update && sudo apt-get install -y bubblewrap", out)
        self.assertIn("agy-at-home setup --agent", out)

    def test_agent_mode_exits_11_with_tailscale_auth_url(self):
        auth_url = "https://login.tailscale.com/a/agent999"
        all_ok = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", True, "uv 0.5", False, ""),
            ("bubblewrap", True, "bwrap", False, ""),
            ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
        ]
        buf = io.StringIO()
        with mock.patch.object(setup, "_collect_requirements", return_value=all_ok), \
             mock.patch.object(setup.doctor, "_browser_binary", return_value="/usr/bin/google-chrome"), \
             mock.patch.object(system, "pick_port", return_value=system.PortChoice(8791, False, "", False)), \
             mock.patch.object(system, "current_user", return_value="alice"), \
             mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("tailscale", "systemctl") else None), \
             mock.patch.object(setup, "_tailscaled_active", return_value=True), \
             mock.patch.object(setup, "_tailscale_operator", return_value="alice"), \
             mock.patch.object(setup, "_tailscale_raw_status", return_value=("NeedsLogin", "")), \
             mock.patch.object(setup, "_tailscale_auth_url", return_value=auth_url), \
             redirect_stdout(buf):
            rc = setup.run_setup(
                agent=True,
                state_path=self.state_path,
                config_path=self.config_path,
                input_fn=lambda _p="": (_ for _ in ()).throw(AssertionError("input called")),
                is_tty=False,
            )

        out = buf.getvalue()
        self.assertEqual(rc, 11)
        self.assertIn("AGY-AT-HOME SETUP: WAITING FOR YOU", out)
        self.assertIn("Step 2/7 access_url: sign in to Tailscale", out)
        self.assertIn(f"Tell the user: open {auth_url} and sign in.", out)
        self.assertIn("Then run again: agy-at-home setup --agent", out)

    def test_agent_mode_connector_hides_passphrase_and_rerun_continues(self):
        secret = "super-secret-passphrase-98765"
        (self.state_dir / "passphrase").write_text(secret + "\n")
        oauth_file = self.state_dir / "oauth.json"
        oauth_file.write_text(json.dumps({"clients": {}, "access": {}, "refresh": {}}))

        state = {
            "version": 1,
            "done": ["requirements", "access_url", "server", "sign_in", "plan"],
            "answers": {
                "access_mode": "full",
                "tunnel_type": "custom",
                "public_url": "https://mcp.example.com",
                "account": "alice@gmail.com",
                "model": "deep",
                "connector": "AGY at Home",
                "probe": {"url_prefix": "https://gemini.google.com/u/0", "modes": {"deep": True}},
            },
            "completed": False,
        }
        setup.save_state(state, self.state_path)
        config.set_config_value("AGY_AT_HOME_ACCOUNT", "alice@gmail.com", path=self.config_path)

        fake_bridge = types.ModuleType("agy_at_home.bridge")
        fake_bridge.probe_account = mock.Mock(return_value={
            "account": "alice@gmail.com",
            "modes": {"deep": True, "auto": True},
            "task_mode": True,
            "connector": True,
            "url_prefix": "https://gemini.google.com/u/0",
        })

        all_ok_reqs = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", True, "uv 0.5", False, ""),
            ("bubblewrap", True, "bwrap", False, ""),
            ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
        ]

        # Run 1: stops at connector with exit 11, NEVER prints passphrase
        buf1 = io.StringIO()
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(config, "server_state_dir", return_value=self.state_dir), \
             mock.patch.object(setup, "_collect_requirements", return_value=all_ok_reqs), \
             mock.patch.object(setup, "_unit_active", return_value=True), \
             mock.patch.object(setup.doctor, "_get", return_value=(200, "ok")), \
             mock.patch.object(setup, "_open_url_in_bridge_browser", return_value=True), \
             mock.patch.object(setup, "_copy_to_clipboard", return_value=True), \
             redirect_stdout(buf1):
            rc1 = setup.run_setup(
                agent=True,
                state_path=self.state_path,
                config_path=self.config_path,
                input_fn=lambda _p="": (_ for _ in ()).throw(AssertionError("input called")),
                is_tty=False,
            )

        out1 = buf1.getvalue()
        self.assertEqual(rc1, 11)
        self.assertNotIn(secret, out1)
        self.assertIn("agy-at-home server passphrase", out1)
        self.assertIn("https://mcp.example.com/mcp", out1)
        self.assertIn("AGY at Home", out1)
        self.assertIn("AGY-AT-HOME SETUP: WAITING FOR YOU", out1)

        # User completes OAuth in browser -> new client appears in oauth.json
        oauth_file.write_text(json.dumps({
            "clients": {"c1": {"client_id": "c1"}},
            "access": {"a1": {}},
            "refresh": {"r1": {"client_id": "c1"}},
        }))

        # Run 2: verifies connector, runs live_test, finishes with exit 0
        buf2 = io.StringIO()
        with mock.patch.dict("sys.modules", {"agy_at_home.bridge": fake_bridge}), \
             mock.patch.object(agy_at_home, "bridge", fake_bridge, create=True), \
             mock.patch.object(config, "server_state_dir", return_value=self.state_dir), \
             mock.patch.object(setup, "_collect_requirements", return_value=all_ok_reqs), \
             mock.patch.object(setup, "_unit_active", return_value=True), \
             mock.patch.object(setup.doctor, "_get", return_value=(200, "ok")), \
             mock.patch.object(setup.doctor, "live_test", return_value=None), \
             redirect_stdout(buf2):
            rc2 = setup.run_setup(
                agent=True,
                state_path=self.state_path,
                config_path=self.config_path,
                input_fn=lambda _p="": (_ for _ in ()).throw(AssertionError("input called")),
                is_tty=False,
            )

        out2 = buf2.getvalue()
        self.assertEqual(rc2, 0)
        self.assertNotIn(secret, out2)
        self.assertIn("AGY-AT-HOME SETUP: DONE", out2)
        self.assertTrue(setup.load_state(self.state_path)["completed"])

    def test_status_json_shape_and_help_exit_codes(self):
        state = {
            "version": 1,
            "done": ["requirements"],
            "answers": {"access_mode": "full"},
            "completed": False,
        }
        setup.save_state(state, self.state_path)
        all_ok_reqs = [
            ("python", True, "python 3.12", True, ""),
            ("systemd", True, "systemd user session active", True, ""),
            ("node", True, "node v22", False, ""),
            ("agent-browser", True, "agent-browser 1.0", False, ""),
            ("uv", True, "uv 0.5", False, ""),
            ("bubblewrap", True, "bwrap", False, ""),
            ("browser", True, "browser (/usr/bin/google-chrome)", False, ""),
        ]
        buf = io.StringIO()
        with mock.patch.object(setup, "_collect_requirements", return_value=all_ok_reqs), \
             mock.patch.object(setup, "_unit_active", return_value=False), \
             mock.patch.object(config, "server_state_dir", return_value=self.state_dir), \
             mock.patch.object(system, "can_sudo_noninteractive", return_value=False), \
             redirect_stdout(buf):
            rc = setup.run_setup(
                status_only=True,
                status_json=True,
                state_path=self.state_path,
                config_path=self.config_path,
                is_tty=False,
            )

        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["version"], agy_at_home.VERSION)
        self.assertFalse(data["completed"])
        self.assertEqual(data["next_step"], "access_url")
        self.assertTrue(data["needs_human"])
        self.assertEqual(len(data["steps"]), 7)
        self.assertTrue(data["steps"][0]["done"])
        self.assertEqual(data["steps"][0]["name"], "requirements")
        self.assertFalse(data["steps"][1]["done"])
        self.assertIn("message", data["steps"][1])
        self.assertIn("needs_human", data["steps"][1])

        # Verify --help documents exit codes
        help_buf = io.StringIO()
        with redirect_stdout(help_buf):
            h_rc = setup.main(["--help"])
        self.assertEqual(h_rc, 0)
        help_txt = help_buf.getvalue()
        for code in ("10", "11", "12"):
            self.assertIn(code, help_txt)


class AgentReviewFixesTest(unittest.TestCase):
    """Fixes from the 0.6 review: passphrase hidden, detached tailscale reused, curl in sudo line."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-review-fix-test-"))

    def tearDown(self):
        import shutil as _sh
        _sh.rmtree(self.tmp, ignore_errors=True)

    def test_redactor_hides_passphrase_lines(self):
        state_dir = self.tmp / "state"
        state_dir.mkdir()
        (state_dir / "passphrase").write_text("correct-horse-battery\n")
        with mock.patch.object(config, "server_state_dir", return_value=state_dir):
            redact = setup._agent_redactor()
            out1 = redact("Passphrase (asked once when you connect the app): correct-horse-battery\n")
            out2 = redact("something correct-horse-battery something\n")
            out3 = redact("MCP URL: https://x/mcp\n")
        self.assertNotIn("correct-horse-battery", out1 + out2)
        self.assertIn("agy-at-home server passphrase", out1)
        self.assertEqual(out3, "MCP URL: https://x/mcp\n")

    def test_run_streamed_applies_redact(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc, out = system.run_streamed(
                ["sh", "-c", "echo keep; echo 'Passphrase: s3cret'"],
                redact=lambda line: "HIDDEN\n" if "s3cret" in line else line,
            )
        self.assertEqual(rc, 0)
        self.assertNotIn("s3cret", buf.getvalue() + out)
        self.assertIn("keep", buf.getvalue())

    def test_server_install_hides_passphrase_in_agent_mode(self):
        text = (Path(__file__).resolve().parent.parent / "server" / "install.sh").read_text()
        i = text.index('if [ "${AGY_AT_HOME_AGENT:-}" = "1" ]; then')
        self.assertLess(i, text.index('echo "Passphrase (asked once'))

    def test_detached_reused_while_running(self):
        log_path = self.tmp / "tailscale-up.log"
        with mock.patch.object(config, "write_private", side_effect=lambda p, t: Path(p).write_text(t)), \
             mock.patch.object(setup, "_detached_alive", return_value=True):
            fake = mock.Mock(pid=4242)
            with mock.patch.object(subprocess, "Popen", return_value=fake) as popen:
                first = setup._start_detached_logged(["tailscale", "up"], log_path)
                second = setup._start_detached_logged(["tailscale", "up"], log_path)
        self.assertEqual(popen.call_count, 1)
        self.assertFalse(first.reused)
        self.assertTrue(second.reused)
        self.assertEqual(second.pid, 4242)

    def test_detached_restarted_when_previous_gone(self):
        log_path = self.tmp / "tailscale-up.log"
        log_path.with_suffix(".pid").write_text("999999\n")
        with mock.patch.object(config, "write_private", side_effect=lambda p, t: Path(p).write_text(t)), \
             mock.patch.object(setup, "_detached_alive", return_value=False), \
             mock.patch.object(subprocess, "Popen", return_value=mock.Mock(pid=7)) as popen:
            d = setup._start_detached_logged(["tailscale", "up"], log_path)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(log_path.with_suffix(".pid").read_text().strip(), "7")
        self.assertFalse(d.reused)

    def test_detached_stop_removes_pid_file(self):
        log_path = self.tmp / "tailscale-funnel.log"
        pid_path = log_path.with_suffix(".pid")
        pid_path.write_text("7\n")
        proc = mock.Mock()
        setup._Detached(7, log_path, proc).stop()
        proc.terminate.assert_called_once()
        self.assertFalse(pid_path.exists())


class MacRequirementsTest(unittest.TestCase):
    """macOS: launchd and sandbox-exec instead of systemd and bubblewrap; Homebrew installs the rest."""

    def test_requirement_ids_on_macos(self):
        with mock.patch.object(setup.hostos, "IS_MACOS", True), \
             mock.patch.object(setup.services, "available", return_value=(True, "launchd gui/501")), \
             mock.patch.object(setup, "_check_node", return_value=(True, "node")), \
             mock.patch.object(setup, "_check_agent_browser", return_value=(True, "ab")), \
             mock.patch.object(setup, "_check_uv", return_value=(True, "uv")), \
             mock.patch.object(setup, "_check_browser", return_value=(True, "browser")), \
             mock.patch.object(setup, "_check_bwrap", side_effect=AssertionError("no bwrap on macOS")):
            ids = [item[0] for item in setup._collect_requirements()]
        self.assertEqual(ids, ["python", "launchd", "node", "agent-browser", "uv", "sandbox-exec", "browser"])

    def test_homebrew_installs_without_sudo(self):
        with mock.patch.object(setup.hostos, "IS_MACOS", True), \
             mock.patch.object(setup, "_npm_prefix_writable", return_value=True):
            actions, manual = setup._build_install_actions(None, {"node", "uv", "browser"}, "brew")
        self.assertEqual([a.display for a in actions], ["brew install node uv", "brew install --cask google-chrome"])
        self.assertFalse(any(a.uses_sudo for a in actions))
        self.assertEqual(manual, [])

    def test_without_homebrew_points_to_brew_sh(self):
        with mock.patch.object(setup.hostos, "IS_MACOS", True):
            actions, manual = setup._build_install_actions(None, {"node", "browser"}, "other")
        self.assertEqual(actions, [])
        self.assertIn("https://brew.sh", manual[0])



class MacTailscaleTest(unittest.TestCase):
    """macOS: the Tailscale app is the daemon; no sudo, no tailscaled unit, no operator."""

    def setUp(self):
        for p in (mock.patch.object(setup.hostos, "IS_MACOS", True),
                  mock.patch.object(setup.system, "can_sudo_noninteractive",
                                    side_effect=AssertionError("no sudo on macOS"))):
            p.start()
            self.addCleanup(p.stop)
        self.ctx = setup.SetupContext(state={"done": [], "answers": {}}, state_path=Path("/nonexistent"),
                                      config_path=Path("/nonexistent"), agent=True)

    def test_missing_app_asks_the_user_to_install_it(self):
        with mock.patch.object(setup.system, "tailscale_binary", return_value=None):
            with self.assertRaises(setup._AgentPause) as cm:
                setup._prepare_tailscale_macos(self.ctx)
        self.assertEqual(cm.exception.exit_code, setup.EXIT_NEEDS_HUMAN)
        self.assertIn("brew install --cask tailscale-app", cm.exception.tell_user[0])

    def test_app_not_running_is_opened_then_waited_for(self):
        cli = setup.system.MAC_TAILSCALE_APP_CLI
        answers = iter([False, False, True])
        with mock.patch.object(setup.system, "tailscale_binary", return_value=cli), \
             mock.patch.object(setup, "_tailscaled_active", side_effect=lambda: next(answers)), \
             mock.patch.object(setup.time, "sleep"), \
             mock.patch.object(setup.subprocess, "run") as run:
            self.assertEqual(setup._prepare_tailscale_macos(self.ctx), cli)
        run.assert_called_once_with(["open", "-g", "-a", "Tailscale"], capture_output=True)

    def test_app_that_never_answers_pauses_for_the_user(self):
        with mock.patch.object(setup.system, "tailscale_binary", return_value="/x/Tailscale"), \
             mock.patch.object(setup, "_tailscaled_active", return_value=False), \
             mock.patch.object(setup.subprocess, "run"):
            with self.assertRaises(setup._AgentPause) as cm:
                setup._start_tailscale_app(self.ctx, "/x/Tailscale", timeout_s=0)
        self.assertIn("allow its VPN configuration", cm.exception.tell_user[0])

    def test_setup_tailscale_skips_the_linux_steps(self):
        with mock.patch.object(setup, "_prepare_tailscale_macos", return_value="/x/Tailscale"), \
             mock.patch.object(setup, "_prepare_tailscale_linux", side_effect=AssertionError("linux path")), \
             mock.patch.object(setup, "ensure_tailscale_running", side_effect=RuntimeError("stop here")) as ens:
            with self.assertRaises(RuntimeError):
                setup._setup_tailscale(self.ctx, 8791)
        self.assertEqual(ens.call_args.kwargs["use_sudo"], False)



class MacServerStepTest(unittest.TestCase):
    def test_clipboard_uses_pbcopy(self):
        with mock.patch.object(setup.hostos, "IS_MACOS", True), \
             mock.patch.object(setup.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n == "pbcopy" else None), \
             mock.patch.object(setup.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(setup._copy_to_clipboard("https://x/mcp"))
        self.assertEqual(run.call_args.args[0], ["pbcopy"])
        self.assertEqual(run.call_args.kwargs["input"], b"https://x/mcp")

    def test_server_logs_come_from_services(self):
        with mock.patch.object(setup.services, "read_logs", return_value="address already in use") as rl:
            self.assertEqual(setup._get_server_journal(30, since="2026-01-01 00:00:00"), "address already in use")
        rl.assert_called_once_with(["agy-at-home-server", "agy-at-home-tunnel"], 30, since="2026-01-01 00:00:00")


if __name__ == "__main__":
    unittest.main()
