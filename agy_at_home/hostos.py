"""What this machine runs (Linux or macOS) and the process lookups that differ between them.

Linux reads /proc. macOS has no /proc, so it asks `ps`, `lsof` and libproc instead. Every lookup
returns None or an empty result when the answer is unknown (another user's process, a tool that
isn't installed), never raises.

Named hostos, not platform: bridge.py runs as a script from this folder, and a platform.py here
would shadow the standard library module for it.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


def name() -> str:
    """'macOS', 'Linux', or sys.platform for anything else."""
    if IS_MACOS:
        return "macOS"
    if IS_LINUX:
        return "Linux"
    return sys.platform


def _run(cmd: list[str], timeout: float = 5) -> str | None:
    """stdout of cmd, or None if it is missing, fails or times out."""
    if not shutil.which(cmd[0]) and not os.path.isabs(cmd[0]):
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def list_pids() -> list[int]:
    """PIDs of every process we can see."""
    if IS_LINUX or Path("/proc/self").is_dir():
        try:
            return sorted(int(e.name) for e in Path("/proc").iterdir() if e.name.isdigit())
        except OSError:
            return []
    out = _run(["ps", "-axo", "pid="])
    if out is None:
        return []
    return sorted(int(x) for x in out.split() if x.isdigit())


def process_args(pid: int) -> list[str] | None:
    """A process's command line as a list. On Linux it comes from /proc/<pid>/cmdline, split on
    NUL. macOS `ps` only gives one space-joined line, returned as a single item. Chromium browsers
    rewrite their process title on Linux too, so callers must handle both shapes."""
    proc = Path(f"/proc/{pid}/cmdline")
    if IS_LINUX or proc.parent.is_dir():
        try:
            raw = proc.read_bytes()
        except OSError:
            return None
        return [a.decode("utf-8", errors="replace") for a in raw.split(b"\x00") if a] or None
    out = _run(["ps", "-ww", "-o", "command=", "-p", str(pid)])
    if out is None or not out.strip():
        return None
    return [out.strip()]


_libproc = None


def _proc_pidpath(pid: int) -> str | None:
    """macOS: the executable path of pid from libproc's proc_pidpath()."""
    global _libproc
    try:
        if _libproc is None:
            _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(4096)   # PROC_PIDPATHINFO_MAXSIZE
        n = _libproc.proc_pidpath(ctypes.c_int(pid), buf, ctypes.c_uint32(len(buf)))
    except (OSError, AttributeError):
        return None
    if n <= 0:
        return None
    return buf.value.decode("utf-8", errors="replace")


def process_exe(pid: int) -> str | None:
    """The resolved executable a process runs, or None if unknown."""
    if IS_MACOS:
        path = _proc_pidpath(pid)
        return os.path.realpath(path) if path else None
    try:
        return os.path.realpath(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return None


def process_alive(pid: int) -> bool:
    """True if pid exists (also when it belongs to another user)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ss_listener(port: int) -> tuple[bool, str, int | None]:
    ss = shutil.which("ss")
    if not ss:
        return False, "", None
    out = _run([ss, "-ltnpH", "sport", "=", f":{port}"])
    if out is None:
        return False, "", None
    for line in out.splitlines():
        m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        if m:
            return True, m.group(1), int(m.group(2))
    return True, "", None


def _lsof_listener(port: int) -> tuple[bool, str, int | None]:
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if not lsof:
        return False, "", None
    try:
        r = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False, "", None
    # lsof exits 1 both when nothing listens and on some errors; an empty stdout means "nothing
    # of ours" either way (it only lists other users' processes when run as root).
    if r.returncode not in (0, 1):
        return False, "", None
    pid: int | None = None
    command = ""
    for line in r.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit() and pid is None:
            pid = int(line[1:])
        elif line.startswith("c") and pid is not None and not command:
            command = line[1:]
    return True, command, pid


def listener(port: int) -> tuple[bool, str, int | None]:
    """Who listens on TCP <port>: (lookup_ran_ok, process_name, pid). A clean lookup without a PID
    means the listener belongs to another user. Uses `ss` on Linux and `lsof` on macOS."""
    if IS_MACOS:
        return _lsof_listener(port)
    return _ss_listener(port)
