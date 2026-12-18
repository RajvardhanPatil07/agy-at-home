"""Machine helpers shared by setup and uninstall: root checks, sudo, ports, Tailscale Funnel.

Stdlib only. Nothing here prompts by itself except through the confirm function a caller passes in.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from agy_at_home import config, hostos

SERVER_UNIT = "agy-at-home-server.service"   # always the literal unit server/install.sh writes,
TUNNEL_UNIT = "agy-at-home-tunnel.service"   # never AGY_AT_HOME_SERVER_UNIT (that may name a foreign server)
DISPLAY_UNIT = "agy-at-home-display.service"  # virtual display (Xvfb) setup starts on headless machines
DISPLAY_NUM = ":99"
DEFAULT_PORT = 8791
MAX_PORT = 8891
FUNNEL_HTTPS_PORTS = (443, 8443, 10000)


@dataclasses.dataclass(frozen=True)
class PortChoice:
    port: int            # the port to use
    changed: bool        # True if `preferred` was taken by something else and we moved
    occupied_by: str     # who holds `preferred` when changed: "vm-mcp (pid 4123)", "another program", or ""
    reused_own: bool     # True if `preferred` is held by our own running server (keep using it)


@dataclasses.dataclass(frozen=True)
class FunnelPort:
    https_port: int                    # 443, 8443 or 10000
    allow_funnel: bool                 # AllowFunnel["<dns>:<port>"] is true
    handlers: dict[str, dict[str, Any]]  # Web["<dns>:<port>"]["Handlers"], {} if none
    tcp_non_https: bool                # TCP[port] exists without HTTPS (a raw TCP forward)


def current_user() -> str:
    """Login name of the real uid (pwd), not $USER."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER") or str(os.getuid())


def refuse_root(command: str) -> int | None:
    """If running as root (euid 0): print why not and what to run instead, naming $SUDO_USER when set,
    and return 2. Otherwise return None. `command` is e.g. "agy-at-home setup"."""
    if os.geteuid() != 0:
        return None
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    if sudo_user and sudo_user != "root":
        print(
            f"error: don't run `{command}` with sudo.\n"
            f"Run it as {sudo_user}:  {command}\n"
            f"(It asks for your password itself when a step needs root.)",
            file=sys.stderr,
        )
    else:
        print(
            f"error: don't run `{command}` with sudo or as root.\n"
            f"Run it as your normal user:  {command}\n"
            f"(It asks for your password itself when a step needs root.)",
            file=sys.stderr,
        )
    return 2


def can_sudo_noninteractive() -> bool:
    """True if `sudo -n true` succeeds without asking for a password."""
    sudo = shutil.which("sudo")
    if not sudo:
        return False
    try:
        r = subprocess.run([sudo, "-n", "true"], capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_sudo(
    cmd: list[str],
    *,
    reason: str,
    confirm_fn: Callable[[str], bool] | None = None,
    noninteractive: bool = False,
) -> int:
    """Run `sudo <cmd>` with the terminal attached (so sudo can ask for the password).

    Prints the reason and the exact command first. If confirm_fn is given it is called with a prompt
    and the command only runs if it returns True. When noninteractive is True, passes `-n` so sudo
    never prompts. Returns the exit code; -1 if declined; 127 if sudo isn't installed (then it prints
    the command to run as root by hand)."""
    full_str = shlex.join(["sudo", *cmd])
    if reason:
        print(f"  Needs sudo ({reason}):")
    print(f"    {full_str}")
    if confirm_fn is not None:
        prompt = f"Run with sudo to {reason}?" if reason else "Run this command with sudo?"
        if not confirm_fn(prompt):
            return -1
    sudo = shutil.which("sudo")
    if not sudo:
        print("  sudo is not installed. Run this as root by hand:")
        print(f"    {shlex.join(cmd)}")
        return 127
    argv = [sudo, "-n", *cmd] if noninteractive else [sudo, *cmd]
    r = subprocess.run(argv)
    return r.returncode


def run_streamed(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    redact: Callable[[str], str] | None = None,
) -> tuple[int, str]:
    """Run cmd, echoing every output line (stdout+stderr) to our stdout as it arrives, and return
    (exit code, all output). Used for `tailscale up` / `tailscale funnel`, which may print a URL the
    user must open and then wait. `redact`, if given, rewrites each line before it is echoed and
    stored (used to keep secrets out of agent-mode output)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    chunks: list[str] = []
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if redact is not None:
                line = redact(line)
            chunks.append(line)
            sys.stdout.write(line)
            sys.stdout.flush()
    except BaseException:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    rc = proc.wait()
    return rc, "".join(chunks)


def port_bindable(port: int) -> bool:
    """True if 127.0.0.1:<port> can be bound right now (SO_REUSEADDR, like uvicorn)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _ss_listener_info(port: int) -> tuple[bool, str, int | None]:
    """Who listens on <port>: (lookup_ran_ok, process_name, pid). `ss` on Linux, `lsof` on macOS."""
    return hostos.listener(port)


def listener_info(port: int) -> tuple[str, int | None]:
    """(process name, pid) listening on TCP <port>; ("", None) if unknown (no ss/lsof, or the
    process belongs to another user)."""
    _, proc, pid = _ss_listener_info(port)
    return proc, pid


def _pid_systemd_unit(pid: int) -> str:
    """Return the systemd .service unit name for <pid> from /proc/<pid>/cgroup, or '' if none."""
    try:
        proc_cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return ""
    for line in proc_cg.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        cg_path = parts[2].strip()
        for seg in reversed(cg_path.split("/")):
            if seg.endswith(".service") and not re.fullmatch(r"user@\d+\.service", seg):
                return seg
    return ""


def _unit_show(unit: str) -> dict[str, str]:
    sc = shutil.which("systemctl")
    if not sc:
        return {}
    try:
        r = subprocess.run(
            [sc, "--user", "show", unit, "-p", "ActiveState", "-p", "MainPID", "-p", "ControlGroup"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def _server_env_path() -> Path:
    override = os.environ.get("AGY_AT_HOME_SERVER_ENV")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "agy-at-home" / "server.env"


def is_our_server_pid(pid: int | None, unit: str = SERVER_UNIT) -> bool:
    """True if the user unit is active and pid is its MainPID or lives in its cgroup
    (`systemctl --user show <unit> -p ActiveState -p MainPID -p ControlGroup`, /proc/<pid>/cgroup)."""
    if pid is None or pid <= 0:
        return False
    props = _unit_show(unit)
    if props.get("ActiveState") != "active":
        return False
    try:
        main_pid = int(props.get("MainPID") or "0")
    except ValueError:
        main_pid = 0
    if main_pid > 0 and pid == main_pid:
        return True
    cgroup = (props.get("ControlGroup") or "").strip()
    if not cgroup:
        return False
    try:
        proc_cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return False
    cg_prefix = cgroup.rstrip("/") + "/"
    for line in proc_cg.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3:
            cg_path = parts[2].strip()
            if cg_path == cgroup or cg_path.startswith(cg_prefix):
                return True
    return False


def port_is_ours(port: int, unit: str = SERVER_UNIT) -> bool:
    """True if something listens on <port> and it is our server unit. If `ss` is unavailable or
    fails, fall back to: unit active AND its server.env PORT equals <port>. When `ss` ran cleanly
    without showing a PID, the listener belongs to another user (not our user unit)."""
    if port_bindable(port):
        return False
    ss_ok, _, pid = _ss_listener_info(port)
    if pid is not None:
        return is_our_server_pid(pid, unit=unit)
    if ss_ok:
        return False
    props = _unit_show(unit)
    if props.get("ActiveState") != "active":
        return False
    env = config.read_env_file(_server_env_path())
    raw_port = env.get("PORT", str(DEFAULT_PORT)).strip()
    try:
        return int(raw_port) == port
    except ValueError:
        return False


def pick_port(preferred: int = DEFAULT_PORT, *, max_port: int = MAX_PORT, unit: str = SERVER_UNIT) -> PortChoice:
    """Keep `preferred` if it is free or held by our own server; otherwise the first bindable port
    above it (at least 8792) up to max_port. Raises RuntimeError if none is free."""
    if port_bindable(preferred):
        return PortChoice(port=preferred, changed=False, occupied_by="", reused_own=False)
    if port_is_ours(preferred, unit=unit):
        return PortChoice(port=preferred, changed=False, occupied_by="", reused_own=True)
    proc, pid = listener_info(preferred)
    unit_name = _pid_systemd_unit(pid) if pid is not None else ""
    label = unit_name or proc
    if label and pid is not None:
        occupied_by = f"{label} (pid {pid})"
    elif label:
        occupied_by = label
    else:
        occupied_by = "another program"
    start = max(preferred + 1, DEFAULT_PORT + 1)
    for cand in range(start, max_port + 1):
        if port_bindable(cand):
            return PortChoice(port=cand, changed=True, occupied_by=occupied_by, reused_own=False)
    raise RuntimeError(f"no free port between {start} and {max_port}")


def tailscale_serve_status(*, use_sudo: bool = False) -> str:
    """Raw `tailscale serve status --json` output, or "" if tailscale is missing/fails."""
    ts = shutil.which("tailscale")
    if not ts:
        return ""
    cmd = [ts, "serve", "status", "--json"]
    if use_sudo:
        sudo = shutil.which("sudo")
        if not sudo:
            return ""
        cmd = [sudo, "-n", *cmd]   # never prompt with output captured; callers authenticate first
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0:
        return ""
    return r.stdout


def _lookup_host_port(mapping: dict[str, Any], dns_lower: str, https_port: int) -> Any:
    target = f"{dns_lower}:{https_port}"
    for k, v in mapping.items():
        if not isinstance(k, str):
            continue
        host, sep, port_str = k.rpartition(":")
        if sep and port_str == str(https_port) and host.rstrip(".").lower() == dns_lower:
            return v
        if k.lower() == target:
            return v
    return None


def parse_funnel_config(raw_json: str, dns: str) -> dict[int, FunnelPort]:
    """Parse serve/funnel status JSON for the three Funnel ports of host <dns> (no trailing dot).
    Always returns all three keys of FUNNEL_HTTPS_PORTS. Bad/empty JSON = everything free."""
    empty = {p: FunnelPort(p, False, {}, False) for p in FUNNEL_HTTPS_PORTS}
    if not raw_json or not raw_json.strip():
        return empty
    try:
        data = json.loads(raw_json)
    except ValueError:
        return empty
    if not isinstance(data, dict):
        return empty

    dns_lower = dns.rstrip(".").lower()
    tcp = data.get("TCP") if isinstance(data.get("TCP"), dict) else {}
    web = data.get("Web") if isinstance(data.get("Web"), dict) else {}
    allow_map = data.get("AllowFunnel") if isinstance(data.get("AllowFunnel"), dict) else {}

    out: dict[int, FunnelPort] = {}
    for p in FUNNEL_HTTPS_PORTS:
        allow_val = _lookup_host_port(allow_map, dns_lower, p)
        allow_funnel = bool(allow_val)

        web_entry = _lookup_host_port(web, dns_lower, p)
        handlers: dict[str, dict[str, Any]] = {}
        if isinstance(web_entry, dict) and isinstance(web_entry.get("Handlers"), dict):
            handlers = {
                k: v for k, v in web_entry["Handlers"].items()
                if isinstance(k, str) and isinstance(v, dict)
            }

        tcp_entry = tcp.get(str(p))
        tcp_non_https = isinstance(tcp_entry, dict) and bool(tcp_entry) and not bool(tcp_entry.get("HTTPS"))
        out[p] = FunnelPort(
            https_port=p,
            allow_funnel=allow_funnel,
            handlers=handlers,
            tcp_non_https=tcp_non_https,
        )
    return out


def proxy_target_port(handler: dict[str, Any]) -> int | None:
    """Local port of a handler like {"Proxy": "http://127.0.0.1:8791"} (also localhost, [::1],
    trailing slash); None if it isn't a local http proxy."""
    if not isinstance(handler, dict):
        return None
    proxy = handler.get("Proxy")
    if not isinstance(proxy, str) or not proxy:
        return None
    try:
        parsed = urllib.parse.urlsplit(proxy)
    except ValueError:
        return None
    if parsed.scheme != "http":
        return None
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    if parsed.path not in ("", "/"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return port


def choose_funnel_https_port(parsed: dict[int, FunnelPort], target_port: int, owned_ports: set[int],
                             prev_https_port: int | None = None) -> tuple[int | None, str]:
    """Pick the Funnel HTTPS port for local <target_port>. Returns (https_port, action), action one of
    "reuse" (only "/" -> target, AllowFunnel on: nothing to do), "replace_stale" (only "/" -> one of our
    old ports in owned_ports), "create" (free, or only "/" -> target without Funnel yet), or (None, "none")
    when all three are used by something else. Preference: reuse > replace_stale (prev_https_port first)
    > create, ports in FUNNEL_HTTPS_PORTS order. Extra paths, other targets or TCP forwards = occupied."""
    reuse: list[int] = []
    replace_stale: list[int] = []
    create: list[int] = []

    for hp in FUNNEL_HTTPS_PORTS:
        fp = parsed.get(hp, FunnelPort(hp, False, {}, False))
        if fp.tcp_non_https:
            continue
        if not fp.handlers:
            create.append(hp)
            continue
        if set(fp.handlers.keys()) == {"/"}:
            p = proxy_target_port(fp.handlers["/"])
            if p == target_port:
                if fp.allow_funnel:
                    reuse.append(hp)
                else:
                    create.append(hp)
            elif p is not None and p in owned_ports:
                replace_stale.append(hp)

    if reuse:
        return reuse[0], "reuse"
    if replace_stale:
        if prev_https_port in replace_stale:
            return prev_https_port, "replace_stale"
        return replace_stale[0], "replace_stale"
    if create:
        return create[0], "create"
    return None, "none"


def find_our_funnel_ports(raw_json: str, dns: str, target_port: int) -> list[tuple[int, bool]]:
    """Funnel HTTPS ports (with AllowFunnel on) whose "/" proxies to local <target_port>, as
    (https_port, shared) where shared means the same host:port also has other handlers. The caller
    decides ownership of target_port; uninstall turns off only non-shared entries."""
    parsed = parse_funnel_config(raw_json, dns)
    out: list[tuple[int, bool]] = []
    for hp in FUNNEL_HTTPS_PORTS:
        fp = parsed[hp]
        if not fp.allow_funnel:
            continue
        root_handler = fp.handlers.get("/")
        if root_handler is None:
            continue
        if proxy_target_port(root_handler) == target_port:
            shared = len(fp.handlers) > 1 or fp.tcp_non_https
            out.append((hp, shared))
    return out


def funnel_url(dns: str, https_port: int) -> str:
    """https://<dns> for 443, else https://<dns>:<port>."""
    host = dns.rstrip(".")
    return f"https://{host}" if https_port == 443 else f"https://{host}:{https_port}"
