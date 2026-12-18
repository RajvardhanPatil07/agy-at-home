"""Tests for browser selection, doctor/setup browser messages, and `agy-at-home config set/get/list`."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

# Never pick up this machine's own MCP server.
os.environ["AGY_AT_HOME_SERVER_UNIT"] = "agyh-test-no-such-unit"
os.environ["AGY_AT_HOME_SERVER_ENV"] = "/nonexistent/agy-at-home-test/server.env"

from agy_at_home import bridge, cli, config, doctor, setup  # noqa: E402


EXPECTED_ORDER = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "brave",
    "microsoft-edge",
    "microsoft-edge-stable",
    "vivaldi",
    "vivaldi-stable",
)


class BrowserBinaryTest(unittest.TestCase):
    def setUp(self) -> None:
        # Linux search (commands on PATH); macOS app bundles are tested in MacBrowserTest.
        p = mock.patch.object(bridge, "IS_MACOS", False)
        p.start()
        self.addCleanup(p.stop)

    def test_default_search_order_exact(self) -> None:
        self.assertEqual(bridge.BROWSER_CANDIDATES, EXPECTED_ORDER)
        seen: list[str] = []

        def fake_which(name: str) -> str | None:
            seen.append(name)
            return None

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch("shutil.which", side_effect=fake_which),
        ):
            os.environ.pop("AGY_AT_HOME_BROWSER", None)
            self.assertIsNone(bridge.browser_binary())

        self.assertEqual(seen, list(EXPECTED_ORDER))

    def test_default_picks_first_available_in_order(self) -> None:
        available = {
            "brave-browser": "/usr/bin/brave-browser",
            "vivaldi": "/usr/bin/vivaldi",
        }
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            os.environ.pop("AGY_AT_HOME_BROWSER", None)
            self.assertEqual(bridge.browser_binary(), "/usr/bin/brave-browser")
            self.assertEqual(
                bridge.installed_browsers(),
                ["/usr/bin/brave-browser", "/usr/bin/vivaldi"],
            )

    def test_configured_name_wins_over_default(self) -> None:
        available = {
            "google-chrome": "/usr/bin/google-chrome",
            "vivaldi-stable": "/usr/bin/vivaldi-stable",
        }
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": "vivaldi-stable"}),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            self.assertEqual(bridge.browser_binary(), "/usr/bin/vivaldi-stable")

    def test_configured_absolute_path(self) -> None:
        custom = "/opt/custom-browser/bin/my-chromium"
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": custom}),
            mock.patch("shutil.which", side_effect=lambda n: custom if n == custom else None),
        ):
            self.assertEqual(bridge.browser_binary(), custom)

    def test_configured_but_missing_returns_none_without_fallback(self) -> None:
        available = {"google-chrome": "/usr/bin/google-chrome"}
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": "no-such-browser"}),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            self.assertIsNone(bridge.browser_binary())


class MacBrowserTest(unittest.TestCase):
    """macOS: browsers are app bundles in /Applications or ~/Applications."""

    def setUp(self) -> None:
        self.apps = Path(tempfile.mkdtemp())
        for p in (mock.patch.object(bridge, "IS_MACOS", True),
                  mock.patch.object(bridge, "_mac_app_dirs", return_value=[self.apps]),
                  mock.patch("shutil.which", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def _app(self, name: str, executable: str | None = None) -> str:
        macos = self.apps / f"{name}.app" / "Contents" / "MacOS"
        macos.mkdir(parents=True)
        exe = macos / (executable or name)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        if executable:
            import plistlib
            with open(macos.parent / "Info.plist", "wb") as f:
                plistlib.dump({"CFBundleExecutable": executable}, f)
        return str(exe)

    def test_default_order_and_installed_list(self) -> None:
        brave = self._app("Brave Browser")
        edge = self._app("Microsoft Edge")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_AT_HOME_BROWSER", None)
            self.assertEqual(bridge.browser_binary(), brave)
            self.assertEqual(bridge.installed_browsers(), [brave, edge])

    def test_configured_by_app_name_linux_name_or_bundle(self) -> None:
        brave = self._app("Brave Browser")
        chrome = self._app("Google Chrome", executable="Google Chrome Canary Shim")
        for value, want in (("Brave Browser", brave), ("brave-browser", brave), ("google-chrome", chrome),
                            (str(self.apps / "Google Chrome.app"), chrome), ("vivaldi", None)):
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": value}):
                self.assertEqual(bridge.browser_binary(), want, value)


class SetupAndDoctorBrowserTest(unittest.TestCase):
    def setUp(self) -> None:
        # Linux search (commands on PATH); macOS app bundles are tested in MacBrowserTest.
        p = mock.patch.object(bridge, "IS_MACOS", False)
        p.start()
        self.addCleanup(p.stop)

    def test_setup_check_browser_single_installed(self) -> None:
        available = {"brave-browser": "/usr/bin/brave-browser"}
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(doctor, "_get", return_value=(0, "refused")),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            os.environ.pop("AGY_AT_HOME_BROWSER", None)
            ok, msg = setup._check_browser()
        self.assertTrue(ok)
        self.assertEqual(msg, "Browser: /usr/bin/brave-browser")

    def test_setup_check_browser_multiple_installed_prints_hint(self) -> None:
        available = {
            "google-chrome": "/usr/bin/google-chrome",
            "brave-browser": "/usr/bin/brave-browser",
        }
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(doctor, "_get", return_value=(0, "refused")),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            os.environ.pop("AGY_AT_HOME_BROWSER", None)
            ok, msg = setup._check_browser()
        self.assertTrue(ok)
        self.assertIn("Browser: /usr/bin/google-chrome", msg)
        self.assertIn("agy-at-home config set AGY_AT_HOME_BROWSER <name>", msg)

    def test_setup_check_browser_configured_but_missing(self) -> None:
        available = {"google-chrome": "/usr/bin/google-chrome"}
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": "/opt/missing/browser"}),
            mock.patch.object(doctor, "_get", return_value=(0, "refused")),
            mock.patch("shutil.which", side_effect=lambda n: available.get(n)),
        ):
            ok, msg = setup._check_browser()
        self.assertFalse(ok)
        self.assertIn("configured browser", msg)
        self.assertIn("/opt/missing/browser", msg)

    def test_doctor_attached_and_configured_missing_messages(self) -> None:
        def fake_get_attached(url: str, **kwargs):
            if "/json/version" in url:
                return 200, '{"Browser": "Chrome/132.0"}'
            return 0, "refused"

        buf = io.StringIO()
        with (
            mock.patch.object(doctor, "_get", side_effect=fake_get_attached),
            mock.patch.object(config, "server_install", return_value={"unit": "u", "unit_found": False, "dir": None, "env_file": "/nonexistent", "env": {}}),
            mock.patch("shutil.which", return_value=None),
            redirect_stdout(buf),
        ):
            doctor.doctor(live=False)
        self.assertIn(f"attached to a browser already listening on port {config.CDP_PORT}", buf.getvalue())

        buf2 = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"AGY_AT_HOME_BROWSER": "missing-browser"}),
            mock.patch.object(doctor, "_get", return_value=(0, "refused")),
            mock.patch.object(config, "server_install", return_value={"unit": "u", "unit_found": False, "dir": None, "env_file": "/nonexistent", "env": {}}),
            mock.patch("shutil.which", return_value=None),
            redirect_stdout(buf2),
        ):
            doctor.doctor(live=False)
        self.assertIn("configured browser 'missing-browser' (AGY_AT_HOME_BROWSER) was not found", buf2.getvalue())


class ConfigCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.conf = self.tmp / "config"

    def _run_config(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(config, "CONFIG", self.conf),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = cli._cmd_config(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_valid_config_key(self) -> None:
        for good in ("AGY_AT_HOME_BROWSER", "AGY_AT_HOME_CDP_PORT", "AGY_AT_HOME_MODEL", "AGY_AT_HOME_A1"):
            self.assertTrue(config.valid_config_key(good), good)
        for bad in (
            "",
            "PATH",
            "FOO",
            "AGY_AT_HOME_",
            "agy_at_home_browser",
            "AGY_AT_HOME_1BAD",
            "AGY_AT_HOME_FOO-BAR",
            "AGY_AT_HOME_FOO=BAR",
            "AGY_AT_HOME_FOO\nBAR",
        ):
            self.assertFalse(config.valid_config_key(bad), bad)

    def test_set_get_list_round_trip(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for k, _ in config.DOCUMENTED_KEYS:
                os.environ.pop(k, None)

            rc, out, err = self._run_config("list")
            self.assertEqual(rc, 0, err)
            self.assertIn("AGY_AT_HOME_MODEL=best  (default)", out)
            self.assertIn("AGY_AT_HOME_CDP_PORT=9226  (default)", out)

            rc, out, err = self._run_config("get", "AGY_AT_HOME_BROWSER")
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")

            rc, out, err = self._run_config("set", "AGY_AT_HOME_BROWSER", "brave-browser")
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), "AGY_AT_HOME_BROWSER=brave-browser")

            rc, out, err = self._run_config("set", "AGY_AT_HOME_CDP_PORT", "9333")
            self.assertEqual(rc, 0, err)

            rc, out, err = self._run_config("get", "AGY_AT_HOME_BROWSER")
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), "brave-browser")

            # Overwrite existing value
            rc, out, err = self._run_config("set", "AGY_AT_HOME_BROWSER", "/usr/bin/vivaldi")
            self.assertEqual(rc, 0, err)
            rc, out, err = self._run_config("get", "AGY_AT_HOME_BROWSER")
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), "/usr/bin/vivaldi")

            # Non-AGY_AT_HOME_* keys in the file are ignored by `config list`
            self.conf.write_text(self.conf.read_text() + "UNRELATED_KEY=ignore\n")
            rc, out, err = self._run_config("list")
            self.assertEqual(rc, 0, err)
            self.assertIn("AGY_AT_HOME_BROWSER=/usr/bin/vivaldi  (config)", out)
            self.assertIn("AGY_AT_HOME_CDP_PORT=9333  (config)", out)
            self.assertIn("AGY_AT_HOME_MODEL=best  (default)", out)
            self.assertNotIn("UNRELATED_KEY", out)

    def test_invalid_keys_and_values_rejected(self) -> None:
        rc, _, err = self._run_config("set", "PATH", "/tmp")
        self.assertEqual(rc, 2)
        self.assertIn("invalid key", err)

        rc, _, err = self._run_config("set", "AGY_AT_HOME_bad", "x")
        self.assertEqual(rc, 2)
        self.assertIn("invalid key", err)

        rc, _, err = self._run_config("set", "AGY_AT_HOME_BROWSER", "chrome\nAGY_AT_HOME_MODEL=fast")
        self.assertEqual(rc, 2)
        self.assertIn("newlines", err)

        rc, _, err = self._run_config("get", "NOT_ALLOWED")
        self.assertEqual(rc, 2)
        self.assertIn("invalid key", err)

        rc, _, _ = self._run_config("set", "AGY_AT_HOME_BROWSER")
        self.assertEqual(rc, 2)

        rc, _, _ = self._run_config("get")
        self.assertEqual(rc, 2)

        rc, _, _ = self._run_config("list", "extra")
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()


class SetConfigDuplicatesTest(unittest.TestCase):
    def test_set_drops_later_duplicates(self):
        import tempfile
        from pathlib import Path
        from agy_at_home import config as cfg
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config"
            p.write_text("# c\nAGY_AT_HOME_MODEL=deep\nOTHER=1\nexport AGY_AT_HOME_MODEL=fast\n")
            cfg.set_config_value("AGY_AT_HOME_MODEL", "auto", path=p, update_env=False)
            self.assertEqual(p.read_text(), "# c\nAGY_AT_HOME_MODEL=auto\nOTHER=1\n")
            self.assertEqual(cfg.read_env_file(p)["AGY_AT_HOME_MODEL"], "auto")


class ChildEnvTest(unittest.TestCase):
    """A long-running ACP agent must hand settings changed after it started to each bridge run."""

    def test_config_changes_reach_child_env_but_real_env_wins(self):
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / "config"
            conf.write_text("AGY_AT_HOME_BROWSER=chromium\nAGY_AT_HOME_MODEL=deep\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGY_AT_HOME_")}
            env["AGY_AT_HOME_CONNECTOR"] = "From Env"       # set by the user's shell: always wins
            with mock.patch.object(config, "CONFIG", conf), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(config, "_FROM_FILE", {}):
                # what the agent loaded at startup
                for k, v in config.read_env_file(conf).items():
                    os.environ[k] = v
                    config._FROM_FILE[k] = v
                # later, from another terminal: `agy-at-home browser use brave-browser`, `model best`
                conf.write_text("AGY_AT_HOME_BROWSER=brave-browser\nAGY_AT_HOME_MODEL=best\n"
                                "AGY_AT_HOME_CONNECTOR=From File\n")
                child = config.child_env()
                self.assertEqual(child["AGY_AT_HOME_BROWSER"], "brave-browser")
                self.assertEqual(child["AGY_AT_HOME_CONNECTOR"], "From Env")
                self.assertEqual(config.current_default_model(), "best")
                # `browser reset` removes the line: the child goes back to auto-detect
                conf.write_text("AGY_AT_HOME_MODEL=bogus\n")
                self.assertNotIn("AGY_AT_HOME_BROWSER", config.child_env())
                self.assertEqual(config.current_default_model(), "best")
