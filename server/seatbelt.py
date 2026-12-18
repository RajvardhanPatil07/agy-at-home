"""Seatbelt (sandbox-exec) profiles for the model's commands on macOS.

Linux runs commands under bubblewrap, which builds a private mount namespace. macOS has no mount
namespaces; its kernel sandbox (Seatbelt, the engine behind sandbox-exec and App Sandbox) instead
checks every file, process, IPC and network operation against rules written in SBPL. Rules match the
path the kernel resolved, so symlinks, hard links and other spellings of a path (case, Unicode
normalization) can't get around them.

Two profiles, matching the server's two modes:

- full_profile(): everything is allowed except the HIDDEN paths (no read or write), the READONLY
  paths (no write), renaming the folders above them, privilege escalation (sudo, su), signalling
  processes outside the sandbox (the server, the browser), and the ways out of the sandbox a
  process normally has on a Mac: launchctl, Apple Events (osascript) and LaunchServices (open).
- folder_profile(): nothing is allowed except reading system folders, reading and writing the
  project folder plus a private home and temp folder, and (if allowed) IP networking.

Limits compared with bubblewrap: there is no PID namespace (a command can list other processes
with ps, though it can only signal its own), and a program that talks to launchd's XPC interface
directly, without the launchctl binary, could still submit a job that runs outside the sandbox.

sandbox-exec is marked deprecated in its man page, but macOS itself, Chromium, and common
developer tools still build on the same Seatbelt engine.
"""

from __future__ import annotations

import os
from typing import Iterable

# Programs no command may run: privilege escalation, and handing work to a process outside the
# sandbox (launchd jobs, Apple Events to other apps, opening apps through LaunchServices).
# file-read-data is denied too, so they can't be copied and run under another name (a copied
# Apple binary also fails its code signature check and is killed).
BLOCKED_PROGRAMS = (
    "/usr/bin/sudo", "/usr/bin/su", "/usr/bin/login", "/usr/bin/sudoedit",
    "/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/automator",
    "/usr/bin/shortcuts",
)
# Mach services a command could use to reach other apps or the user's secrets: LaunchServices
# (what `open` talks to) in both modes; the clipboard and the keychain too in folder mode.
BLOCKED_SERVICES_FULL = ("com.apple.coreservices.launchservicesd",)
BLOCKED_SERVICES_FOLDER = BLOCKED_SERVICES_FULL + (
    "com.apple.pasteboard.1",       # clipboard
    "com.apple.SecurityServer",     # keychain
    "com.apple.securityd.xpc",
)
# Read-only system folders a sandboxed command needs: binaries, libraries, the dyld cache,
# Homebrew, Xcode's command line tools (git, cc and python3 in /usr/bin are xcrun shims).
SYSTEM_READ = (
    "/usr", "/bin", "/sbin", "/System", "/opt/homebrew",
    "/Library/Apple", "/Library/Frameworks", "/Library/Developer",
    "/private/etc", "/private/var/select", "/private/var/db/timezone", "/private/var/db/dyld",
    "/dev",
)
DEV_WRITE = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/stdout", "/dev/stderr", "/dev/dtracehelper")


def quote(text: str) -> str:
    """An SBPL string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def regex_quote(text: str) -> str:
    """text with POSIX extended regex metacharacters escaped, for an SBPL #"..." regex."""
    out = []
    for ch in text:
        if ch in ".^$*+?()[]{}|\\":
            out.append("\\" + ch)
        elif ch == '"':
            out.append('\\"')
        else:
            out.append(ch)
    return "".join(out)


def _filter(path: str) -> str:
    """(subpath ...) for a folder or a path that doesn't exist yet, (literal ...) for a file."""
    if os.path.lexists(path) and not os.path.isdir(path):
        return f"(literal {quote(path)})"
    return f"(subpath {quote(path)})"


def _rule(action: str, operations: str, filters: Iterable[str]) -> str:
    filters = list(filters)
    if not filters:
        return ""
    body = "\n  ".join(filters)
    return f"({action} {operations}\n  {body})\n"


def _blocked_programs() -> str:
    return _rule("deny", "process-exec file-read-data", (f"(literal {quote(p)})" for p in BLOCKED_PROGRAMS))


def _blocked_services(names: Iterable[str]) -> str:
    return _rule("deny", "mach-lookup", (f"(global-name {quote(n)})" for n in names))


def full_profile(hidden: Iterable[str], readonly: Iterable[str], guarded: Iterable[str]) -> str:
    """Full mode: allow everything but the protected paths. `guarded` are folders above protected
    paths; denying writes to the folder itself (not its contents) stops a rename that would move a
    protection out of the way, as bubblewrap's self-binds do on Linux."""
    return (
        "(version 1)\n"
        "(allow default)\n"
        + _rule("deny", "file-read* file-write*", map(_filter, hidden))
        + _rule("deny", "file-write*", map(_filter, readonly))
        + _rule("deny", "file-write*", (f"(literal {quote(a)})" for a in guarded))
        + _blocked_programs()
        + "(deny appleevent-send)\n"
        + _blocked_services(BLOCKED_SERVICES_FULL)
        # bubblewrap's PID namespace: no killing the server, the browser or the user's other programs
        + "(deny signal)\n(allow signal (target same-sandbox))\n"
    )


def folder_profile(root: str, home: str, tmp: str, user_temp_dir: str | None, network: bool) -> str:
    """Sandboxed folder mode: deny by default. Commands read system folders, read and write `root`
    (the project), `home` and `tmp` (private to the sandbox), and nothing else.

    `user_temp_dir` is macOS's per-user temp folder (getconf DARWIN_USER_TEMP_DIR). mktemp(1) and
    the xcrun shims ignore TMPDIR and always create files there, so files named like theirs
    (tmp.*, xcrun_db*) may be created and used; nothing else in that folder can be listed or read."""
    rw = [f"(subpath {quote(p)})" for p in (root, home, tmp)]
    rw += [f"(literal {quote(p)})" for p in DEV_WRITE]
    rw += ['(regex #"^/dev/fd/[0-9]+$")', '(regex #"^/dev/ttys[0-9]+$")']
    if user_temp_dir:
        rw.append(f'(regex #"^{regex_quote(user_temp_dir.rstrip("/"))}/(tmp\\.|xcrun_db)[^/]*$")')
    read = ['(literal "/")', *(f"(subpath {quote(p)})" for p in SYSTEM_READ),
            r'(regex #"^/Applications/Xcode[^/]*\.app/")']
    if network:
        read.append('(literal "/private/var/run/resolv.conf")')
        net = (
            "(allow system-socket)\n"
            "(allow network-outbound (remote ip))\n"
            '(allow network-outbound (literal "/private/var/run/mDNSResponder"))\n'
            "(allow network-bind network-inbound (local ip))\n"
        )
    else:
        net = ""
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(allow process-exec process-fork)\n"
        "(allow signal (target same-sandbox))\n"
        "(allow process-info* (target same-sandbox))\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup)\n"
        + _blocked_services(BLOCKED_SERVICES_FOLDER)
        + "(deny appleevent-send)\n"
        "(allow ipc-posix-shm ipc-posix-sem)\n"
        "(allow pseudo-tty)\n"
        "(allow file-read-metadata)\n"
        "(allow file-ioctl (literal \"/dev/null\") (literal \"/dev/tty\") (regex #\"^/dev/ttys[0-9]+$\"))\n"
        + _rule("allow", "file-read*", read)
        + _rule("allow", "file-read* file-write*", rw)
        + net
        + _blocked_programs()
    )
