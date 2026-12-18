"""Background services (the MCP server and its tunnel): systemd user units on Linux, launchd
LaunchAgents on macOS.

Callers name a service the way systemd does ("agy-at-home-server" or "agy-at-home-server.service").
On macOS that name without ".service" is the launchd label, and the agent lives in
~/Library/LaunchAgents/<label>.plist. launchd keeps no journal, so each agent writes its output to
~/Library/Logs/agy-at-home/<label>.log, and server/install.sh rotates that file on every install.

Every function returns a result instead of raising when systemctl/launchctl is missing or fails.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable

from agy_at_home import hostos

BACKEND = "launchd" if hostos.IS_MACOS else "systemd"


def label(unit: str) -> str:
    """The unit name without ".service" (the launchd label on macOS)."""
    return unit.removesuffix(".service")


def systemd_name(unit: str) -> str:
    return unit if unit.endswith(".service") else f"{unit}.service"


def display_name(unit: str) -> str:
    """How to name the unit to the user: agy-at-home-server.service, or the agy-at-home-server agent."""
    if BACKEND == "launchd":
        return f"launchd agent {label(unit)}"
    return systemd_name(unit)


def _run(cmd: list[str], timeout: float = 15) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


# ---------------------------------------------------------------- paths


def unit_dir() -> Path:
    """Where unit files live: ~/.config/systemd/user, or ~/Library/LaunchAgents."""
    if BACKEND == "launchd":
        return Path.home() / "Library" / "LaunchAgents"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg).expanduser() if xdg else Path.home() / ".config") / "systemd" / "user"


def unit_file(unit: str) -> Path:
    if BACKEND == "launchd":
        return unit_dir() / f"{label(unit)}.plist"
    return unit_dir() / systemd_name(unit)


def log_dir() -> Path:
    """launchd agents' log folder (systemd services log to the journal instead)."""
    return Path.home() / "Library" / "Logs" / "agy-at-home"


def log_file(unit: str) -> Path | None:
    """The file a launchd agent writes its output to; None on systemd (use the journal)."""
    if BACKEND != "launchd":
        return None
    path = _plist(unit).get("StandardOutPath")
    return Path(path) if path else log_dir() / f"{label(unit)}.log"


# ---------------------------------------------------------------- launchd helpers


_DOMAIN: list[str] = []


def _domain() -> str:
    """gui/<uid> in a desktop login (where LaunchAgents load); user/<uid> otherwise (SSH only)."""
    if not _DOMAIN:
        uid = os.getuid()
        gui = _run(["launchctl", "print", f"gui/{uid}"], timeout=5).returncode == 0
        _DOMAIN.append(f"gui/{uid}" if gui else f"user/{uid}")
    return _DOMAIN[0]


def _target(unit: str) -> str:
    return f"{_domain()}/{label(unit)}"


def _plist(unit: str) -> dict:
    try:
        with open(unit_file(unit), "rb") as f:
            data = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _launchd_print(unit: str) -> dict[str, str] | None:
    """Top-level `key = value` fields of `launchctl print`, or None if the agent isn't loaded."""
    r = _run(["launchctl", "print", _target(unit)], timeout=5)
    if r.returncode != 0:
        return None
    fields: dict[str, str] = {}
    for line in r.stdout.splitlines():
        m = re.match(r"^\t([a-z][a-z ]*?) = (.*)$", line)   # one tab: the service itself, not a sub-block
        if m and m.group(1) not in fields:
            fields[m.group(1)] = m.group(2).strip()
    return fields


def _launchd_state(fields: dict[str, str] | None) -> str:
    if fields is None:
        return "inactive"
    state = fields.get("state", "")
    if state == "running":
        return "active"
    if state in ("spawn scheduled", "xpcproxy"):
        return "activating"
    last = fields.get("last exit code", "")
    if last and last not in ("0", "(never exited)"):
        return "failed"
    return "inactive"


# ---------------------------------------------------------------- queries


def manager_installed() -> bool:
    """Whether systemctl (Linux) or launchctl (macOS) is on PATH. available() also checks that
    it works for this user."""
    return bool(shutil.which("launchctl" if BACKEND == "launchd" else "systemctl"))


def available() -> tuple[bool, str]:
    """Whether this machine can run our services, with a one-line reason."""
    if BACKEND == "launchd":
        if not shutil.which("launchctl"):
            return False, "launchctl not found"
        domain = _domain()
        if domain.startswith("user/"):
            return True, (f"launchd {domain} (no desktop login: services run while this session lasts; "
                          "log in on the Mac to keep them running)")
        return True, f"launchd {domain}"
    sc = shutil.which("systemctl")
    if not sc:
        return False, "systemctl not found (Linux with systemd is required)"
    r = _run([sc, "--user", "show-environment"], timeout=10)
    if r.returncode != 0:
        text = (r.stderr or r.stdout).strip()
        detail = text.splitlines()[0] if text else "unavailable"
        return False, f"systemd user session not active ({detail})"
    return True, "systemd user session active"


def exists(unit: str) -> bool:
    """Whether the unit is installed."""
    if BACKEND == "launchd":
        return unit_file(unit).is_file()
    return _run(["systemctl", "--user", "cat", unit], timeout=5).returncode == 0


def is_active(unit: str) -> str:
    """systemd's words: active, inactive, failed, activating, or unknown."""
    if BACKEND == "launchd":
        if not shutil.which("launchctl"):
            return "unknown"
        return _launchd_state(_launchd_print(unit))
    r = _run(["systemctl", "--user", "is-active", unit], timeout=5)
    if r.returncode == 127:
        return "unknown"
    return r.stdout.strip() or "inactive"


def show(unit: str) -> dict[str, str]:
    """systemd-style properties: LoadState, ActiveState, MainPID, WorkingDirectory,
    EnvironmentFiles, Environment (and ControlGroup on systemd). {} if unknown."""
    if BACKEND == "launchd":
        data = _plist(unit)
        if not data:
            return {"LoadState": "not-found"}
        fields = _launchd_print(unit)
        env = data.get("EnvironmentVariables") or {}
        env = env if isinstance(env, dict) else {}
        props = {
            "LoadState": "loaded",
            "ActiveState": _launchd_state(fields),
            "MainPID": (fields or {}).get("pid", "0"),
            "WorkingDirectory": str(data.get("WorkingDirectory") or ""),
            "EnvironmentFiles": str(env.get("AGY_AT_HOME_ENV_FILE") or ""),
            "Environment": " ".join(shlex.quote(f"{k}={v}") for k, v in env.items()
                                    if k != "AGY_AT_HOME_ENV_FILE"),
        }
        return props
    r = _run(["systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "MainPID",
              "-p", "ControlGroup", "-p", "WorkingDirectory", "-p", "EnvironmentFiles", "-p", "Environment"],
             timeout=5)
    if r.returncode != 0:
        return {}
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def main_pid(unit: str) -> int:
    try:
        return int(show(unit).get("MainPID") or "0")
    except ValueError:
        return 0


def owns_pid(unit: str, pid: int | None) -> bool:
    """True if the unit is active and pid is its main process or one of its children."""
    if pid is None or pid <= 0:
        return False
    props = show(unit)
    if props.get("ActiveState") != "active":
        return False
    try:
        main = int(props.get("MainPID") or "0")
    except ValueError:
        main = 0
    if main > 0 and pid == main:
        return True
    if BACKEND == "launchd":
        # No cgroups: walk up from pid. launchd kills an agent's whole process group, so a child
        # that is still ours has the main process as an ancestor.
        seen = 0
        cur = pid
        while main > 0 and cur > 1 and seen < 64:
            out = _run(["ps", "-o", "ppid=", "-p", str(cur)], timeout=5).stdout.strip()
            if not out.isdigit():
                return False
            cur = int(out)
            if cur == main:
                return True
            seen += 1
        return False
    cgroup = (props.get("ControlGroup") or "").strip()
    if not cgroup:
        return False
    try:
        proc_cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return False
    prefix = cgroup.rstrip("/") + "/"
    for line in proc_cg.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and (parts[2].strip() == cgroup or parts[2].strip().startswith(prefix)):
            return True
    return False


def unit_of_pid(pid: int) -> str:
    """The service unit a process belongs to, for messages like "port 8791 is used by X"; '' if
    unknown. launchd only tells root which job a pid belongs to, so macOS always returns ''."""
    if BACKEND == "launchd":
        return ""
    try:
        proc_cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return ""
    for line in proc_cg.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        for seg in reversed(parts[2].strip().split("/")):
            if seg.endswith(".service") and not re.fullmatch(r"user@\d+\.service", seg):
                return seg
    return ""


# ---------------------------------------------------------------- control


def _launchd_load(unit: str) -> int:
    """enable + bootstrap (if not loaded yet). Returns launchctl's exit code."""
    target = _target(unit)
    _run(["launchctl", "enable", target])
    if _launchd_print(unit) is not None:
        return 0
    path = unit_file(unit)
    if not path.is_file():
        print(f"{label(unit)}: {path} is missing", file=sys.stderr)
        return 1
    r = _run(["launchctl", "bootstrap", _domain(), str(path)])
    if r.returncode != 0:
        print(f"launchctl bootstrap {label(unit)}: {(r.stderr or r.stdout).strip()}", file=sys.stderr)
    return r.returncode


def start(units: Iterable[str]) -> int:
    """Start now and at every login (systemctl --user enable --now)."""
    units = list(units)
    if BACKEND == "launchd":
        rc = 0
        for u in units:
            rc = _launchd_load(u) or rc
            if rc == 0:
                _run(["launchctl", "kickstart", _target(u)])
        return rc
    reset_failed(units)
    return subprocess.run(["systemctl", "--user", "enable", "--now", *units]).returncode


def stop(units: Iterable[str]) -> int:
    """Stop now and don't start at login (systemctl --user disable --now)."""
    units = list(units)
    if BACKEND == "launchd":
        rc = 0
        for u in units:
            target = _target(u)
            if _launchd_print(u) is not None:
                r = _run(["launchctl", "bootout", target])
                if r.returncode not in (0, 3, 113):    # 3/113: not loaded
                    print(f"launchctl bootout {label(u)}: {(r.stderr or r.stdout).strip()}", file=sys.stderr)
                    rc = r.returncode
            _run(["launchctl", "disable", target])
        return rc
    return subprocess.run(["systemctl", "--user", "disable", "--now", *units]).returncode


def restart(units: Iterable[str]) -> int:
    units = list(units)
    if BACKEND == "launchd":
        rc = 0
        for u in units:
            if _launchd_print(u) is None:
                rc = start([u]) or rc
                continue
            r = _run(["launchctl", "kickstart", "-k", _target(u)])
            if r.returncode != 0:
                print(f"launchctl kickstart {label(u)}: {(r.stderr or r.stdout).strip()}", file=sys.stderr)
                rc = r.returncode
        return rc
    reset_failed(units)
    return subprocess.run(["systemctl", "--user", "restart", *units]).returncode


def restart_quiet(unit: str, timeout: float = 30) -> subprocess.CompletedProcess:
    """Restart one unit with output captured (for update, which reports errors itself)."""
    if BACKEND == "launchd":
        if _launchd_print(unit) is None:
            code = _launchd_load(unit)
            if code:
                return subprocess.CompletedProcess([], code, "", f"could not load {label(unit)}")
            return _run(["launchctl", "kickstart", _target(unit)], timeout=timeout)
        return _run(["launchctl", "kickstart", "-k", _target(unit)], timeout=timeout)
    return _run(["systemctl", "--user", "restart", unit], timeout=timeout)


def reset_failed(units: Iterable[str]) -> None:
    if BACKEND == "systemd":
        _run(["systemctl", "--user", "reset-failed", *units])


def daemon_reload() -> None:
    """Pick up changed unit files. launchd reads a plist on bootstrap, so there is nothing to do."""
    if BACKEND == "systemd":
        _run(["systemctl", "--user", "daemon-reload"])


def remove(units: Iterable[str]) -> None:
    """Stop, disable and forget units whose files the caller deletes."""
    units = list(units)
    if BACKEND == "launchd":
        for u in units:
            if _launchd_print(u) is not None:
                _run(["launchctl", "bootout", _target(u)])
            _run(["launchctl", "enable", _target(u)])   # drop the disabled override as well
        return
    _run(["systemctl", "--user", "disable", "--now", *units])
    _run(["systemctl", "--user", "reset-failed", *units])


def status(units: Iterable[str], extra: Iterable[str] = ()) -> int:
    """Print a status block per unit; exit code 0 when all are active (like systemctl status)."""
    units = list(units)
    if BACKEND == "systemd":
        return subprocess.run(["systemctl", "--user", "status", "--no-pager", *units, *extra]).returncode
    rc = 0
    for u in units:
        fields = _launchd_print(u)
        state = _launchd_state(fields)
        if state != "active":
            rc = 3
        print(f"{'●' if state == 'active' else '○'} {label(u)} - launchd agent ({_domain()})")
        print(f"     Loaded: {unit_file(u)}{'' if unit_file(u).is_file() else ' (missing)'}")
        print(f"     Active: {state}" + (f" (pid {fields['pid']})" if fields and fields.get('pid') else ""))
        if fields and fields.get("last exit code") not in (None, "(never exited)"):
            print(f"  Last exit: {fields['last exit code']}")
        lf = log_file(u)
        if lf:
            print(f"        Log: {lf}")
    return rc


def _log_files(units: Iterable[str]) -> list[str]:
    files = []
    for u in units:
        lf = log_file(u)
        if lf and lf.exists():
            files.append(str(lf))
    return files


def logs_argv(units: Iterable[str], lines: int = 60, follow: bool = False,
              extra: Iterable[str] = ()) -> list[str]:
    """The command that shows the units' recent output: journalctl, or tail of the log files."""
    units = list(units)
    if BACKEND == "launchd":
        files = (_log_files(units) or [str(log_file(units[0]))]) if units else []
        return ["tail", "-n", str(lines), *(["-F"] if follow else []), *files]
    args = [a for u in units for a in ("-u", u)]
    return ["journalctl", "--user", *args, "-n", str(lines), "-f" if follow else "--no-pager", *extra]


def read_logs(units: Iterable[str], lines: int = 30, since: str | None = None) -> str:
    """The units' last output lines as text ('' if none). `since` ("YYYY-mm-dd HH:MM:SS") is only
    honoured by the journal; launchd logs start fresh at each install instead."""
    units = list(units)
    if BACKEND == "launchd":
        out: list[str] = []
        for path in _log_files(units):
            try:
                text = Path(path).read_text(errors="replace")
            except OSError:
                continue
            out.extend(text.splitlines()[-lines:])
        return "\n".join(out[-lines:]).strip()
    cmd = ["journalctl", "--user", *[a for u in units for a in ("-u", u)], "-n", str(lines), "--no-pager"]
    if since:
        cmd += ["--since", since]
    r = _run(cmd, timeout=10)
    return (r.stdout or r.stderr).strip()


def try_restart_hint(unit: str) -> str:
    """Shell command a user can run to restart the unit if it is running."""
    if BACKEND == "launchd":
        return f"launchctl kickstart -k gui/$(id -u)/{label(unit)}"
    return f"systemctl --user try-restart {shlex.quote(unit)}"
