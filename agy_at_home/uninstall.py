"""Uninstall AGY at Home (`agy-at-home uninstall [--yes] [--keep-config]`).

Stdlib only. Never removes foreign services, foreign Funnel mappings, Chrome processes,
custom browser profiles outside ~/.config/agy-at-home, or anything inside a git checkout.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from agy_at_home import config, services, system

SYSTEM_INSTALL_PATHS = (
    Path("/usr/local/lib/agy-at-home"),
    Path("/usr/local/bin/agy-at-home"),
    Path("/usr/local/bin/agy-at-home-inbox"),
)


@dataclasses.dataclass
class UninstallPlan:
    units: list[str]
    unit_files: list[Path]
    funnel_ports_disable: list[int]
    funnel_ports_manual: list[tuple[int, str]]
    cloudflared_config: Path | None
    cloudflared_tunnel_name: str | None
    user_dirs_remove: list[Path]
    install_paths_plain: list[Path]
    install_paths_sudo: list[Path]
    kept_config_dir: Path | None
    kept_browser_profile: Path | None
    cdp_running_port: str | None
    repo_dir: Path | None
    current_user: str
    skipped_dirs: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    skill_file: Path | None = None

    @property
    def has_removals(self) -> bool:
        return bool(
            self.units
            or self.unit_files
            or self.funnel_ports_disable
            or self.cloudflared_config
            or self.user_dirs_remove
            or self.install_paths_plain
            or self.install_paths_sudo
            or self.skill_file
        )


def _as_int(val: object) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()


def _state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state").expanduser()


def _config_dir() -> Path:
    return _config_home() / "agy-at-home"


def _cache_dir() -> Path:
    return Path(os.environ.get("AGY_AT_HOME_CACHE") or Path.home() / ".cache/agy-at-home").expanduser()


def _systemd_user_dir() -> Path:
    """Folder of our unit files: ~/.config/systemd/user, or ~/Library/LaunchAgents on macOS."""
    return services.unit_dir()


def _user_install_paths() -> tuple[Path, ...]:
    local = Path.home() / ".local"
    return (
        local / "lib/agy-at-home",
        local / "bin/agy-at-home",
        local / "bin/agy-at-home-inbox",
    )


def _path_exists(p: Path) -> bool:
    return p.exists() or p.is_symlink()


def _inside_git_checkout(path: Path) -> bool:
    """True if path (or an ancestor below $HOME / /) contains a .git entry."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    home = Path.home().resolve()
    if resolved == home:
        return False
    cur = resolved if resolved.is_dir() else resolved.parent
    while True:
        if cur == home or cur == cur.parent:
            return False
        if (cur / ".git").exists():
            return True
        cur = cur.parent


def _is_safe_removal_dir(path: Path) -> bool:
    """False for relative paths, /, $HOME, any ancestor of $HOME, or standard XDG root dirs."""
    if not path.is_absolute():
        return False
    try:
        resolved = path.resolve()
        home = Path.home().resolve()
    except OSError:
        return False
    if resolved == resolved.parent or resolved == home:
        return False
    if _is_relative_to(home, resolved):
        return False
    protected: set[Path] = set()
    for p in (
        _config_home(),
        _state_home(),
        Path.home() / ".cache",
        Path.home() / ".local",
    ):
        try:
            protected.add(p.resolve())
        except OSError:
            pass
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        try:
            protected.add(Path(xdg_cache).expanduser().resolve())
        except OSError:
            pass
    return resolved not in protected


def _needs_sudo(path: Path) -> bool:
    parent_writable = os.access(path.parent, os.W_OK)
    if not parent_writable:
        return True
    if not path.is_symlink() and not os.access(path, os.W_OK):
        return True
    return False


def _unit_loaded(unit: str) -> bool:
    if not services.manager_installed():
        return False
    if services.BACKEND == "launchd":
        return services.is_active(unit) not in ("inactive", "unknown")
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    return props.get("LoadState") == "loaded" or props.get("ActiveState") not in ("", "inactive", None)


def _tailscale_cmd() -> str | None:
    """`tailscale` when it is on PATH, else the macOS app's CLI (system.tailscale_binary())."""
    return "tailscale" if shutil.which("tailscale") else system.tailscale_binary()


def _tailscale_dns() -> str:
    ts = _tailscale_cmd()
    if not ts:
        return ""
    try:
        r = subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return ""
        data = json.loads(r.stdout)
        return str((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _cdp_running(port: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _cloudflared_tunnel_name(yml_path: Path) -> str:
    try:
        for line in yml_path.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("tunnel:"):
                val = line.split(":", 1)[1].strip().strip("'\"")
                if val:
                    return val
    except OSError:
        pass
    return "agy-at-home"


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except (OSError, ValueError):
        return False


SKILL_MARK = "agy-at-home skill: installed by"


def _skill_file() -> Path | None:
    """~/.agents/skills/agy-at-home/SKILL.md, only if install.sh wrote it (marker line, no symlink)."""
    skills_dir = Path(os.environ.get("AGY_AT_HOME_SKILLS_DIR") or (Path.home() / ".agents" / "skills")).expanduser()
    folder = skills_dir / "agy-at-home"
    f = folder / "SKILL.md"
    if folder.is_symlink() or f.is_symlink() or not f.is_file():
        return None
    try:
        return f if SKILL_MARK in f.read_text(errors="replace") else None
    except OSError:
        return None


def build_plan(*, keep_config: bool = False) -> UninstallPlan:
    conf_dir = _config_dir()
    setup_file = conf_dir / "setup.json"
    server_env_file = conf_dir / "server.env"
    config_file = conf_dir / "config"

    setup_answers: dict = {}
    if setup_file.exists():
        try:
            setup_answers = (json.loads(setup_file.read_text()) or {}).get("answers") or {}
        except (OSError, ValueError):
            setup_answers = {}

    server_env = config.read_env_file(server_env_file) if server_env_file.exists() else {}
    user_conf = config.read_env_file(config_file) if config_file.exists() else {}

    # 1. Literal unit names only (never AGY_AT_HOME_SERVER_UNIT): systemd user units, or the
    #    launchd agents of the same names on macOS
    units: list[str] = []
    unit_files: list[Path] = []
    for unit in (system.SERVER_UNIT, system.TUNNEL_UNIT, system.DISPLAY_UNIT):
        uf = services.unit_file(unit)
        exists = _path_exists(uf)
        if exists:
            unit_files.append(uf)
        if exists or _unit_loaded(unit):
            units.append(unit)

    # 2. Tailscale Funnel (only when setup.json or server.env exists to prove our port)
    funnel_disable: list[int] = []
    funnel_manual: list[tuple[int, str]] = []
    our_port: int | None = None
    env_port = _as_int(server_env.get("PORT"))
    setup_port = _as_int(setup_answers.get("port"))
    env_url = server_env.get("PUBLIC_URL", "").rstrip("/")
    setup_url = str(setup_answers.get("public_url") or "").rstrip("/")
    if setup_file.exists() or server_env_file.exists():
        our_port = env_port if env_port is not None else setup_port
    if our_port is not None:
        dns = _tailscale_dns()
        raw = system.tailscale_serve_status() if dns else ""
        if dns and raw:
            matches = system.find_our_funnel_ports(raw, dns, our_port)
            port_disagrees = env_port is not None and setup_port is not None and env_port != setup_port
            url_disagrees = bool(env_url) and bool(setup_url) and env_url != setup_url
            config_disagrees = port_disagrees or url_disagrees
            for hp, shared in matches:
                setup_proves = (
                    not config_disagrees
                    and setup_answers.get("tunnel_type") == "tailscale"
                    and _as_int(setup_answers.get("funnel_https_port")) == hp
                )
                env_proves = bool(env_url) and env_url == system.funnel_url(dns, hp)
                if not shared and (env_proves or setup_proves):
                    funnel_disable.append(hp)
                else:
                    reason = "shared with other handlers" if shared else "ownership not confirmed in config"
                    funnel_manual.append((hp, reason))

    # 3. Cloudflare named tunnel config written by setup
    cf_yml = Path.home() / ".cloudflared/agy-at-home.yml"
    cloudflared_config = cf_yml if _path_exists(cf_yml) else None
    cloudflared_tunnel_name = _cloudflared_tunnel_name(cf_yml) if cloudflared_config else None

    # 4. Cache, state, and config directories
    skipped_dirs: list[tuple[str, str]] = []
    raw_state = server_env.get("STATE_DIR")
    state_dir: Path | None = None
    if raw_state:
        cand_state = Path(raw_state).expanduser()
        if not cand_state.is_absolute():
            srv_dir = (
                user_conf.get("AGY_AT_HOME_SERVER_DIR")
                or os.environ.get("AGY_AT_HOME_SERVER_DIR")
                or setup_answers.get("server_dir")
            )
            if srv_dir:
                state_dir = Path(srv_dir).expanduser() / cand_state
            else:
                skipped_dirs.append((raw_state, "relative STATE_DIR with unknown server folder"))
        else:
            state_dir = cand_state
    else:
        state_dir = _state_home() / "agy-at-home"

    cache_dir = _cache_dir()
    user_dirs: list[Path] = []
    log_dir = services.log_dir() if services.BACKEND == "launchd" else None   # launchd agents' logs
    for d in (cache_dir, state_dir, log_dir):
        if d is None or not _path_exists(d) or _inside_git_checkout(d):
            continue
        if not _is_safe_removal_dir(d):
            skipped_dirs.append((str(d), "refusing to remove shared or root directory"))
            continue
        if d not in user_dirs:
            user_dirs.append(d)

    kept_config_dir: Path | None = None
    if keep_config:
        if _path_exists(conf_dir):
            kept_config_dir = conf_dir
    elif _path_exists(conf_dir) and not _inside_git_checkout(conf_dir):
        if not _is_safe_removal_dir(conf_dir):
            skipped_dirs.append((str(conf_dir), "refusing to remove shared or root directory"))
        elif conf_dir not in user_dirs:
            user_dirs.append(conf_dir)

    # Custom browser profile outside ~/.config/agy-at-home is never deleted
    raw_profile = user_conf.get("AGY_AT_HOME_BROWSER_PROFILE") or os.environ.get("AGY_AT_HOME_BROWSER_PROFILE")
    kept_browser_profile: Path | None = None
    if raw_profile:
        prof_path = Path(raw_profile).expanduser()
        if not _is_relative_to(prof_path, conf_dir):
            kept_browser_profile = prof_path

    # Check if the bridge browser is running when we would remove the default profile
    cdp_port = user_conf.get("AGY_AT_HOME_CDP_PORT") or os.environ.get("AGY_AT_HOME_CDP_PORT") or "9226"
    cdp_running_port: str | None = None
    profile_in_conf = (Path(raw_profile).expanduser() if raw_profile else conf_dir / "browser-profile")
    if (not keep_config and _is_relative_to(profile_in_conf, conf_dir) and _path_exists(profile_in_conf)
            and _cdp_running(cdp_port)):
        cdp_running_port = cdp_port

    # 5. Installed program files (removed last)
    install_plain: list[Path] = []
    install_sudo: list[Path] = []
    for p in (*SYSTEM_INSTALL_PATHS, *_user_install_paths()):
        if not _path_exists(p) or _inside_git_checkout(p):
            continue
        if _needs_sudo(p):
            install_sudo.append(p)
        else:
            install_plain.append(p)

    # Known cloned repo folder (for manual cleanup note only)
    repo_dir: Path | None = None
    srv_dir_str = (
        user_conf.get("AGY_AT_HOME_SERVER_DIR")
        or os.environ.get("AGY_AT_HOME_SERVER_DIR")
        or setup_answers.get("server_dir")
    )
    if srv_dir_str:
        sp = Path(srv_dir_str).expanduser()
        repo_dir = sp.parent if sp.name == "server" else sp

    return UninstallPlan(
        units=units,
        unit_files=unit_files,
        funnel_ports_disable=funnel_disable,
        funnel_ports_manual=funnel_manual,
        cloudflared_config=cloudflared_config,
        cloudflared_tunnel_name=cloudflared_tunnel_name,
        user_dirs_remove=user_dirs,
        install_paths_plain=install_plain,
        install_paths_sudo=install_sudo,
        kept_config_dir=kept_config_dir,
        kept_browser_profile=kept_browser_profile,
        cdp_running_port=cdp_running_port,
        repo_dir=repo_dir,
        current_user=system.current_user(),
        skipped_dirs=skipped_dirs,
        skill_file=_skill_file(),
    )


def print_plan(plan: UninstallPlan) -> None:
    print("AGY at Home uninstall plan:")
    if not plan.has_removals:
        print("  (nothing installed to remove)")
    else:
        if plan.units or plan.unit_files:
            names = ", ".join(plan.units or [p.name for p in plan.unit_files])
            kind = "launchd agents" if services.BACKEND == "launchd" else "systemd user units"
            print(f"  - Stop, disable and remove {kind}: {names}")
        for hp in plan.funnel_ports_disable:
            print(f"  - Turn off Tailscale Funnel on HTTPS port {hp} (`tailscale funnel --https={hp} off`)")
        if plan.cloudflared_config:
            print(f"  - Remove Cloudflare tunnel config: {plan.cloudflared_config}")
        for d in plan.user_dirs_remove:
            print(f"  - Remove folder: {d}")
        if plan.skill_file:
            print(f"  - Remove agent skill: {plan.skill_file}")
        for p in plan.install_paths_plain:
            print(f"  - Remove installed file: {p}")
        if plan.install_paths_sudo:
            joined = " ".join(str(p) for p in plan.install_paths_sudo)
            print(f"  - Remove installed files (via sudo): {joined}")

    if plan.kept_config_dir:
        print(f"  - Keep config folder (--keep-config): {plan.kept_config_dir}")
    if plan.kept_browser_profile:
        print(f"  - Keep custom browser profile (not deleted): {plan.kept_browser_profile}")
    for hp, reason in plan.funnel_ports_manual:
        print(f"  - Leave Tailscale Funnel port {hp} untouched ({reason}); turn off manually:")
        print(f"      tailscale funnel --https={hp} off")
    for path_str, reason in plan.skipped_dirs:
        print(f"  - Warning: skipping folder {path_str} ({reason}); clean up manually if needed")
    if plan.cdp_running_port:
        print(
            f"\nWarning: the bridge browser is running on CDP port {plan.cdp_running_port}. "
            "Close it before removing the browser profile (uninstall does not kill Chrome processes)."
        )


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def execute_plan(plan: UninstallPlan) -> int:
    errors = 0

    # 1. Stop, disable, reset-failed, remove unit files, daemon-reload
    if plan.units and services.manager_installed():
        services.remove(plan.units)
    for uf in plan.unit_files:
        try:
            _remove_path(uf)
        except OSError as e:
            print(f"warning: could not remove {uf}: {e}", file=sys.stderr)
            errors += 1
    if (plan.units or plan.unit_files) and services.manager_installed():
        services.daemon_reload()

    # 2. Tailscale Funnel (non-shared, proven ports only; never funnel reset)
    for hp in plan.funnel_ports_disable:
        cmd = [_tailscale_cmd() or "tailscale", "funnel", f"--https={hp}", "off"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            out = (r.stdout or "") + (r.stderr or "")
            if r.returncode != 0 and "access denied" in out.lower():
                rc = system.run_sudo(cmd, reason=f"turn off Tailscale Funnel on HTTPS port {hp}")
                if rc != 0:
                    print(f"warning: failed to turn off Tailscale Funnel on port {hp}", file=sys.stderr)
                    errors += 1
            elif r.returncode != 0:
                print(f"warning: `{' '.join(cmd)}` failed: {out.strip()}", file=sys.stderr)
                errors += 1
        except (OSError, subprocess.SubprocessError) as e:
            print(f"warning: could not run `{' '.join(cmd)}`: {e}", file=sys.stderr)
            errors += 1

    # 3. Cloudflare named tunnel config file written by setup
    if plan.cloudflared_config:
        try:
            _remove_path(plan.cloudflared_config)
        except OSError as e:
            print(f"warning: could not remove {plan.cloudflared_config}: {e}", file=sys.stderr)
            errors += 1

    # 4. Cache, state, and config folders
    for d in plan.user_dirs_remove:
        try:
            _remove_path(d)
        except OSError as e:
            print(f"warning: could not remove {d}: {e}", file=sys.stderr)
            errors += 1

    # 4b. Agent skill (only ours; the folder goes too if nothing else is in it)
    if plan.skill_file:
        try:
            plan.skill_file.unlink(missing_ok=True)
            try:
                plan.skill_file.parent.rmdir()
            except OSError:
                pass
        except OSError as e:
            print(f"warning: could not remove {plan.skill_file}: {e}", file=sys.stderr)
            errors += 1

    # 5. Installed program files last
    for p in plan.install_paths_plain:
        try:
            _remove_path(p)
        except OSError as e:
            print(f"warning: could not remove {p}: {e}", file=sys.stderr)
            errors += 1
    if plan.install_paths_sudo:
        rc = system.run_sudo(
            ["rm", "-rf", *[str(p) for p in plan.install_paths_sudo]],
            reason="remove installed AGY at Home files",
        )
        if rc != 0:
            print("warning: could not remove installed files under /usr/local", file=sys.stderr)
            errors += 1

    return 1 if errors else 0


def print_manual_steps(plan: UninstallPlan) -> None:
    print("\nLeft to do by hand:")
    print('  - Gemini web app: Connectors -> Custom apps -> "AGY at Home" -> remove')
    print("  - ACP client: remove the agy-at-home entry from your editor settings (T3 Code or Zed)")
    if plan.repo_dir:
        print(f"  - Cloned repo: delete {plan.repo_dir} if you no longer need it")
    else:
        print("  - Cloned repo: delete your cloned agy-at-home folder if you no longer need it")
    if plan.cloudflared_tunnel_name:
        print(f"  - Cloudflare tunnel: cloudflared tunnel delete {plan.cloudflared_tunnel_name}")
    for hp, _ in plan.funnel_ports_manual:
        print(f"  - Tailscale Funnel: tailscale funnel --https={hp} off")
    for path_str, reason in plan.skipped_dirs:
        print(f"  - Skipped folder ({reason}): {path_str}")
    if plan.kept_browser_profile:
        print(f"  - Custom browser profile (kept): {plan.kept_browser_profile}")
    if plan.kept_config_dir:
        print(f"  - Config folder (kept): {plan.kept_config_dir}")
    if services.BACKEND == "systemd":
        print(f"  - Linger (only if no other user services need it): sudo loginctl disable-linger {plan.current_user}")


def run_uninstall(*, yes: bool = False, keep_config: bool = False) -> int:
    root_rc = system.refuse_root("agy-at-home uninstall")
    if root_rc is not None:
        return root_rc

    plan = build_plan(keep_config=keep_config)
    print_plan(plan)

    if not plan.has_removals:
        print_manual_steps(plan)
        return 0

    if not yes:
        if not sys.stdin.isatty():
            print("\nNot a terminal; re-run with --yes to remove these items.", file=sys.stderr)
            return 2
        try:
            ans = input("\nRemove all of this? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 0

    rc = execute_plan(plan)
    if rc == 0:
        print("\nAGY at Home removed.")
    else:
        print("\nAGY at Home removed with warnings (see above).")
    print_manual_steps(plan)
    return rc


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="agy-at-home uninstall",
        description="Remove AGY at Home services, data, and installed files.",
    )
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--keep-config", action="store_true", help="keep ~/.config/agy-at-home (config, server.env, profile)")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    return run_uninstall(yes=args.yes, keep_config=args.keep_config)
