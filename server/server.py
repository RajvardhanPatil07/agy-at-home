"""AGY at Home server: full access to your PC over MCP, for web chat apps (Gemini, ChatGPT, Claude.ai, ...).

ACCESS=full: whole filesystem, shell with network, background processes via systemd-run (Linux) or
detached sessions (macOS); the server's own files and startup files are protected.
Otherwise (sandboxed folder mode):
- File tools only touch paths inside WORKSPACE (realpath-checked, symlink escapes rejected).
- run_command executes inside a sandbox that can see only WORKSPACE (read-write), read-only system
  dirs, a private /tmp, and a private home. No network by default. Linux uses bubblewrap; macOS
  uses Seatbelt (sandbox-exec, see seatbelt.py).
- OAuth 2.1 with Dynamic Client Registration; the consent page asks for a passphrase.
"""

from __future__ import annotations

import asyncio
import fcntl
import functools
import html
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path

from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import ToolAnnotations


def _load_env_file() -> None:
    """Read the settings file named by AGY_AT_HOME_ENV_FILE into the environment.

    systemd reads server.env itself (EnvironmentFile=). launchd has no such option, so the macOS
    agent only passes the file's path and the server reads it here, before any setting is used.
    Same format: KEY=VALUE lines, '#' comments, optional matching quotes. The file wins over the
    inherited environment, as it does under systemd (launchd's default PATH is minimal)."""
    path = os.environ.get("AGY_AT_HOME_ENV_FILE")
    if not path:
        return
    try:
        lines = Path(path).expanduser().read_text().splitlines()
    except OSError as e:
        raise SystemExit(f"agy-at-home-server: can't read settings file {path}: {e}")
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (x.strip() for x in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            os.environ[key] = value


_load_env_file()

IS_MACOS = sys.platform == "darwin"   # commands run under sandbox-exec instead of bubblewrap
HERE = Path(__file__).resolve().parent
FULL = os.environ.get("ACCESS") == "full"  # full: whole filesystem, unsandboxed shell, network
HOME = os.path.expanduser("~")
ROOT = "/" if FULL else os.path.realpath(os.environ.get("WORKSPACE", str(HERE.parent / "workspace")))
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
PORT = int(os.environ.get("PORT", "8791"))
STATE_HOME = os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state")
STATE_DIR = Path(os.environ.get("STATE_DIR") or os.path.join(STATE_HOME, "agy-at-home")).expanduser()
ALLOW_NETWORK = FULL or os.environ.get("ALLOW_NETWORK") == "1"
# Where the model sees the folder. bubblewrap mounts it at /workspace; macOS has no mount
# namespaces, so there the model works with the folder's real path.
SANDBOX_PATH = ROOT if IS_MACOS and not FULL else "/workspace"
SCOPE = "workspace"
ACCESS_TTL = 7 * 24 * 3600
REFRESH_TTL = 30 * 24 * 3600
MAX_OUTPUT = 30_000
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".next", "dist", "build"}

STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
STATE_DIR.chmod(0o700)
SANDBOX_HOME = STATE_DIR / "sandbox-home"
SANDBOX_HOME.mkdir(exist_ok=True)
SANDBOX_TMP = STATE_DIR / "sandbox-tmp"   # macOS: the folder-mode sandbox's private TMPDIR
if IS_MACOS:
    SANDBOX_TMP.mkdir(exist_ok=True)
os.makedirs(ROOT, exist_ok=True)

PASSPHRASE_FILE = STATE_DIR / "passphrase"
if not PASSPHRASE_FILE.exists():
    PASSPHRASE_FILE.write_text(secrets.token_urlsafe(18))
    PASSPHRASE_FILE.chmod(0o600)
PASSPHRASE = PASSPHRASE_FILE.read_text().strip()


# ------------------------------------------------ protection of the server itself (full mode)
# The model must not be able to change its own server, credentials or anything that later runs
# outside the sandbox. HIDDEN: invisible to commands and file tools. READONLY: visible, not writable.
def _path_key(path: str) -> str:
    """How the file system compares names. macOS volumes are case- and normalization-insensitive
    by default, so ~/.CONFIG/agy-at-home names the same folder as ~/.config/agy-at-home; compare
    such paths folded, or a protected folder could be reached under another spelling."""
    if IS_MACOS:
        return unicodedata.normalize("NFC", path).casefold()
    return path


def _under(path: str, roots: list[str]) -> bool:
    p = _path_key(path)
    return any(p == (r := _path_key(root)) or p.startswith(r.rstrip("/") + "/") for root in roots)


UID = os.getuid()
CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
CACHE_HOME = os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache")
AGENT_CONFIG = os.path.join(CONFIG_HOME, "agy-at-home")
AGENT_CACHE = os.path.join(CACHE_HOME, "agy-at-home")


def _agent_setting(name: str) -> str:
    """A setting from the agent's config file (KEY=value lines), so a custom browser profile is hidden too."""
    try:
        with open(os.path.join(AGENT_CONFIG, "config")) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and key.strip().removeprefix("export ").strip() == name:
                    return os.path.expanduser(value.strip().strip("'\""))
    except OSError:
        pass
    return ""


# STATE_DIR (passphrase, tokens, activity log), ~/.config/agy-at-home (agent config, server settings and
# the browser profile with its Google cookies) and ~/.cache/agy-at-home (sessions and logs the agent
# writes outside the sandbox) can live outside HERE.
HIDDEN = [str(HERE), str(STATE_DIR), AGENT_CONFIG, AGENT_CACHE, os.path.join(HOME, ".cloudflared"),
          os.path.join(CONFIG_HOME, "ngrok"), os.path.join(HOME, ".ngrok2"),   # tunnel credentials
          f"/run/user/{UID}", "/run/docker.sock", "/var/lib/lxd/unix.socket", "/var/snap/lxd/common/lxd/unix.socket"]
HIDDEN += [p for p in (_agent_setting("AGY_AT_HOME_BROWSER_PROFILE"), _agent_setting("AGY_AT_HOME_CACHE")) if p]
# Extra protected paths, colon-separated (for example your tunnel credentials or a password store).
HIDDEN += [os.path.expanduser(p) for p in os.environ.get("AGY_AT_HOME_HIDDEN", "").split(":") if p]
if IS_MACOS:   # the launchd agents' logs (auth attempts, tool calls) and Docker Desktop's socket
    HIDDEN += [os.path.join(HOME, "Library/Logs/agy-at-home"), os.path.join(HOME, ".docker/run"),
               "/var/run/docker.sock"]
# Places whose contents later run outside the sandbox: login and shell startup files, the session's
# autostart and environment, git's global config (hooks, aliases, pager), and folders on PATH.
READONLY = [os.path.join(HOME, p) for p in (
    ".config/systemd", ".config/environment.d", ".config/autostart", ".config/plasma-workspace/env",
    ".config/fish", ".config/git", ".gitconfig", ".ssh", ".pam_environment", ".local/bin", "bin",
    ".bashrc", ".profile", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases",
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout",
    ".xprofile", ".xinitrc", ".xsession", ".xsessionrc")]
# Folders on the service's PATH inside home (~/.local/bin, ~/.cargo/bin, ...): a program planted there
# runs unsandboxed the next time you or your coding agent runs a command by that name.
READONLY += [d for d in os.environ.get("PATH", "").split(":") if d and _under(os.path.realpath(d), [HOME])]
if IS_MACOS:
    # launchd loads every plist in ~/Library/LaunchAgents at login. Homebrew's folders belong to
    # the user, and the agy-at-home launchers, agent-browser and node run from them.
    READONLY.append(os.path.join(HOME, "Library/LaunchAgents"))
    READONLY += [d for d in os.environ.get("PATH", "").split(":") if d and os.access(d, os.W_OK)]
    READONLY += [d for d in ("/opt/homebrew", "/usr/local/Homebrew", "/usr/local/Cellar", "/usr/local/opt",
                             "/usr/local/bin", "/usr/local/lib", "/usr/local/Caskroom")
                 if os.path.isdir(d) and os.access(d, os.W_OK)]
    # Output of start_background commands: readable, but only the server writes there.
    BG_LOGS = os.path.join(HOME, "Library/Logs/agy-at-home-background")
    if FULL:
        os.makedirs(BG_LOGS, mode=0o755, exist_ok=True)
    READONLY.append(BG_LOGS)
READONLY += [os.path.expanduser(p) for p in os.environ.get("AGY_AT_HOME_READONLY", "").split(":") if p]
# Default read-only paths you choose to give back (e.g. ~/.cargo/bin for `cargo install`), colon-separated.
WRITABLE = [os.path.realpath(os.path.expanduser(p)) for p in os.environ.get("AGY_AT_HOME_WRITABLE", "").split(":") if p]
READONLY = [p for p in READONLY if os.path.realpath(p) not in WRITABLE]
NO_FILE_TOOLS = ["/proc", "/sys", "/dev"]  # pseudo-filesystems (e.g. /proc/self/mem) are off limits
if FULL:  # a missing folder can't be hidden, so the model could create it (or a symlink in its place)
    for p in (AGENT_CONFIG, AGENT_CACHE):
        os.makedirs(p, mode=0o700, exist_ok=True)
HIDDEN = [os.path.realpath(p) for p in HIDDEN]
HIDDEN = sorted({p for p in HIDDEN if not any(q != p and _under(p, [q]) for q in HIDDEN)})
READONLY = list(dict.fromkeys(p for p in map(os.path.realpath, READONLY) if not _under(p, HIDDEN)))
if FULL and not IS_MACOS:  # a missing folder can't be mounted read-only, so the model could create it
    for p in (".config/systemd/user", ".config/autostart", ".config/environment.d"):
        os.makedirs(os.path.join(HOME, p), mode=0o700, exist_ok=True)


def _guarded_ancestors(paths: list[str]) -> list[str]:
    """Folders above protected paths that the model could rename to move a protection out of the way
    (mv ~/.config ~/x, then recreate ~/.config/systemd/user/...). A mount point can't be renamed,
    so the sandbox binds each of them onto itself."""
    out: set[str] = set()
    for p in paths:
        if not os.path.lexists(p):
            continue
        a = os.path.dirname(p)
        while a != "/" and os.access(os.path.dirname(a), os.W_OK):
            out.add(a)
            a = os.path.dirname(a)
    return sorted(out, key=lambda a: a.count("/"))


# ------------------------------------------------ programs the server itself runs, outside the sandbox
# Never looked up on the service's PATH: it usually starts with folders the model can write
# (~/.local/bin), and a planted `bwrap` or `sandbox-exec` there would run unsandboxed on the next command.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def system_binary(name: str) -> str:
    """First `name` in SYSTEM_PATH that, with every folder above it, is root-owned and not
    group/world-writable."""
    for d in SYSTEM_PATH.split(":"):
        found = shutil.which(name, path=d)
        if not found:
            continue
        real = os.path.realpath(found)
        if all(os.stat(p).st_uid == 0 and not os.stat(p).st_mode & 0o022
               for p in (real, *map(str, Path(real).parents))):
            return real
    raise SystemExit(f"agy-at-home-server: no root-owned '{name}' found in {SYSTEM_PATH}")


if IS_MACOS:
    import seatbelt   # server/seatbelt.py

    SANDBOX_EXEC = system_binary("sandbox-exec")
    BASH = system_binary("bash")


    def _user_temp_dir() -> str | None:
        """macOS's per-user temp folder (/var/folders/.../T), resolved; None if unknown."""
        try:
            out = subprocess.run([system_binary("getconf"), "DARWIN_USER_TEMP_DIR"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return os.path.realpath(out) if out else None


    USER_TEMP_DIR = _user_temp_dir()
else:
    BWRAP = system_binary("bwrap")
    if FULL:
        SYSTEMCTL, SYSTEMD_RUN, JOURNALCTL = map(system_binary, ("systemctl", "systemd-run", "journalctl"))


FAIL_WINDOW, FAIL_LIMIT = 900, 10  # global lockout: 10 wrong passphrases in 15 min locks login
FAILED_AT: list[float] = []
MAX_CLIENTS, MAX_PENDING = 100, 100  # anyone can register clients and start logins; keep both bounded


# ---------------------------------------------------------------- OAuth provider


class Provider:
    """Minimal persistent OAuth authorization server. One user: whoever knows the passphrase."""

    def __init__(self, path: Path):
        self.path = path
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self.failures: dict[str, int] = {}
        if path.exists():
            data = json.loads(path.read_text())
            self.clients = {k: OAuthClientInformationFull.model_validate(v) for k, v in data["clients"].items()}
            self.access = {k: AccessToken.model_validate(v) for k, v in data["access"].items()}
            self.refresh = {k: RefreshToken.model_validate(v) for k, v in data["refresh"].items()}

    def _save(self) -> None:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if not v.expires_at or v.expires_at > now}
        self.refresh = {k: v for k, v in self.refresh.items() if not v.expires_at or v.expires_at > now}
        data = {
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "access": {k: v.model_dump(mode="json") for k, v in self.access.items()},
            "refresh": {k: v.model_dump(mode="json") for k, v in self.refresh.items()},
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    async def get_client(self, client_id: str):
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Registration is open to anyone, so cap it: drop the oldest clients that hold no tokens.
        if len(self.clients) >= MAX_CLIENTS:
            live = {t.client_id for t in (*self.access.values(), *self.refresh.values())}
            idle = sorted((c for c in self.clients if c not in live),
                          key=lambda c: self.clients[c].client_id_issued_at or 0)
            for cid in idle[:len(self.clients) - MAX_CLIENTS + 1]:
                del self.clients[cid]
        self.clients[client_info.client_id] = client_info
        self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        for k in [k for k, v in self.pending.items() if v[2] < now]:
            self.pending.pop(k)
            self.failures.pop(k, None)
        while len(self.pending) >= MAX_PENDING:
            k = next(iter(self.pending))
            self.pending.pop(k)
            self.failures.pop(k, None)
        req = secrets.token_urlsafe(24)
        self.pending[req] = (client.client_id, params, now + 600)
        return f"{PUBLIC_URL}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        code = self.codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[at] = AccessToken(token=at, client_id=client_id, scopes=scopes,
                                      expires_at=now + ACCESS_TTL, resource=resource, subject="owner")
        self.refresh[rt] = RefreshToken(token=rt, client_id=client_id, scopes=scopes,
                                        expires_at=now + REFRESH_TTL, resource=resource, subject="owner")
        self._save()
        return OAuthToken(access_token=at, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=rt)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str):
        rt = self.refresh.get(refresh_token)
        if rt and rt.client_id == client.client_id and (not rt.expires_at or rt.expires_at > time.time()):
            return rt
        return None

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        self.refresh.pop(refresh_token.token, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        at = self.access.get(token)
        if at and (not at.expires_at or at.expires_at > time.time()):
            return at
        return None

    async def revoke_token(self, token) -> None:
        self.access.pop(token.token, None)
        self.refresh.pop(token.token, None)
        self._save()


provider = Provider(STATE_DIR / "oauth.json")

mcp = MCPServer(
    name="agy-at-home",
    instructions=(
        f"You have full access to this {'Mac' if IS_MACOS else 'Linux machine'} as user "
        f"{os.environ.get('USER', 'the owner')}. "
        f"Relative paths resolve against the home folder {HOME}. run_command runs bash with "
        "network access; use its cwd argument. "
        + ("sudo, launchctl, osascript and open are unavailable" if IS_MACOS
           else "sudo, docker and systemctl are unavailable")
        + ", and the server's own folder and config are protected. Commands are killed at their timeout, so use "
        "start_background for servers, tunnels and other long-running processes, and stop_background "
        "to stop them. Prefer edit_file for small changes and read a file before editing it."
    ) if FULL else (
        f"You can read, create and edit files in one project folder, shown as {SANDBOX_PATH}. "
        "Paths may be relative to it. Nothing outside it is accessible. run_command runs bash "
        f"in a sandbox whose working directory is {SANDBOX_PATH}"
        + ("." if ALLOW_NETWORK else " and has no network access.")
        + " Prefer edit_file for small changes and read a file before editing it."
    ),
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=f"{PUBLIC_URL}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
    ),
)


SCOPE_NOTE = (
    "This grants whoever you authorize full access to this computer as the user running the server: "
    "every file that user can read or write, and a shell with network access."
    if FULL else "This grants file and sandboxed shell access to one folder on this computer."
)

LOGIN_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Authorize AGY at Home</title>
<style>body{{font:16px system-ui;background:#111;color:#eee;max-width:28rem;margin:4rem auto;padding:0 1rem}}
input,button{{font:inherit;padding:.6rem;width:100%;box-sizing:border-box;margin:.4rem 0;border-radius:6px;border:1px solid #444;background:#1b1b1b;color:#eee}}
button{{background:#eee;color:#111;cursor:pointer}}.err{{color:#f77}}</style>
<h2>Authorize AGY at Home</h2>
<p>{scope}</p>
<p>Client <b>{client}</b> asked for this, and the access is sent to <b>{host}</b>.
Only continue if you just added or reconnected this server in your chat app yourself.</p>
{error}
<form method=post><input type=hidden name=req value="{req}">
<input type=password name=passphrase placeholder="Passphrase" autofocus required>
<button>Authorize</button></form>"""


# The page takes a passphrase that grants machine access: no framing, caching or referrer leaks.
PAGE_HEADERS = {"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}


def login_page(req: str, error: str = "", status: int = 200) -> HTMLResponse:
    # Anyone can register a client and send you a link to this page, so show who gets the access.
    client_id, params, _ = provider.pending[req]
    client = provider.clients.get(client_id)
    name = (client.client_name if client else None) or client_id
    host = urllib.parse.urlsplit(str(params.redirect_uri)).hostname or str(params.redirect_uri)
    body = LOGIN_PAGE.format(req=html.escape(req), error=error, scope=SCOPE_NOTE,
                             client=html.escape(name[:100]), host=html.escape(host))
    return HTMLResponse(body, status, headers=PAGE_HEADERS)


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    if request.method == "GET":
        req = request.query_params.get("req", "")
        if req not in provider.pending:
            return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
        return login_page(req)

    form = await request.form()
    req = str(form.get("req", ""))
    entry = provider.pending.get(req)
    if not entry or entry[2] < time.time():
        provider.pending.pop(req, None)
        return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
    client_id, params, _ = entry
    now = time.time()
    FAILED_AT[:] = [t for t in FAILED_AT if t > now - FAIL_WINDOW]
    if len(FAILED_AT) >= FAIL_LIMIT:
        wait = int((FAILED_AT[0] + FAIL_WINDOW - now) / 60) + 1
        return HTMLResponse(f"Too many failed attempts. Login is locked for about {wait} more minutes.", 429)
    if not secrets.compare_digest(str(form.get("passphrase", "")), PASSPHRASE):
        FAILED_AT.append(now)
        provider.failures[req] = provider.failures.get(req, 0) + 1
        if provider.failures[req] >= 5:
            provider.pending.pop(req, None)
            return HTMLResponse("Too many attempts. Start again from your chat app.", 403)
        await asyncio.sleep(1)
        if req not in provider.pending:  # pruned while we slept
            return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
        return login_page(req, '<p class=err>Wrong passphrase.</p>', 401)

    provider.pending.pop(req, None)
    provider.failures.pop(req, None)
    provider.codes = {k: v for k, v in provider.codes.items() if v.expires_at > now}
    code = secrets.token_urlsafe(32)
    provider.codes[code] = AuthorizationCode(
        code=code,
        scopes=params.scopes or [SCOPE],
        expires_at=time.time() + 300,
        client_id=client_id,
        code_challenge=params.code_challenge,
        redirect_uri=params.redirect_uri,
        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        resource=params.resource,
        subject="owner",
    )
    return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> Response:
    return JSONResponse({"ok": True, "workspace": ROOT, "network": ALLOW_NETWORK})


# ---------------------------------------------------------------- path confinement


def check(full: str, path: str, write: bool = False) -> str:
    """Raise unless the model may use this real (symlink-free) path."""
    if FULL:
        if _under(full, HIDDEN + NO_FILE_TOOLS):
            raise ValueError(f"'{path}' is protected and not accessible")
        if write and _under(full, READONLY):
            raise ValueError(f"'{path}' is protected and read-only")
    elif not _under(full, [ROOT]):
        raise ValueError(f"'{path}' is outside the workspace")
    return full


def allowed(full: str, write: bool = False) -> bool:
    try:
        check(full, full, write)
        return True
    except ValueError:
        return False


def resolve(path: str, write: bool = False) -> str:
    """Map a model-supplied path to a real path the model may use, or raise. Open the result with
    open_checked(): the model can change what the path points to after this check."""
    if FULL:
        full = os.path.realpath(os.path.join(HOME, os.path.expanduser((path or ".").strip())))
        return check(full, path, write)
    p = (path or ".").strip()
    if p == SANDBOX_PATH or p.startswith(SANDBOX_PATH + "/"):
        p = p[len(SANDBOX_PATH):].lstrip("/") or "."
    elif os.path.isabs(p):
        if IS_MACOS:   # the model sees the real folder; another spelling of it (/var vs /private/var) is fine
            return check(os.path.realpath(p), path, write)
        raise ValueError(f"Absolute paths must be under {SANDBOX_PATH}")
    full = os.path.realpath(os.path.join(ROOT, p))  # follows symlinks, including dangling ones
    return check(full, path, write)


def _fd_path(fd: int) -> str:
    """The path of what fd actually opened (symlinks resolved): /proc/self/fd on Linux, F_GETPATH on macOS."""
    if IS_MACOS:
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    return os.readlink(f"/proc/self/fd/{fd}")


def open_checked(full: str, flags: int) -> int:
    """Open a regular file at a path from resolve(), without trusting that the path still means what
    it did: the model can swap a folder on it for a symlink in between (a loop in run_command or
    start_background). The folder is opened first and checked by what was actually opened; the file
    is then opened inside that folder without following a symlink."""
    parent, name = os.path.split(full)
    dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if _path_key(_fd_path(dfd)) != _path_key(parent):
            raise ValueError(f"'{shown(full)}' changed while it was being opened; try again")
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o666, dir_fd=dfd)
    finally:
        os.close(dfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # also keeps a FIFO from hanging the server
        os.close(fd)
        raise ValueError(f"{shown(full)} is not a regular file")
    os.set_blocking(fd, True)
    return fd


def shown(full: str) -> str:
    if FULL:
        return full
    rel = os.path.relpath(full, ROOT)
    return SANDBOX_PATH if rel == "." else f"{SANDBOX_PATH}/{rel}"


# ---------------------------------------------------------------- tools

def safe(fn):
    """Turn expected failures into ToolError so the model sees the reason, with host paths hidden."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        print(f"[tool] {fn.__name__} {str(kwargs)[:120]}", flush=True)
        call_id = secrets.token_hex(6)
        activity(id=call_id, tool=fn.__name__, phase="start", args=_short_args(kwargs))
        try:
            result = fn(*args, **kwargs)
        except (ValueError, OSError, re.error) as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if not FULL:
                msg = msg.replace(ROOT, SANDBOX_PATH)
            activity(id=call_id, tool=fn.__name__, phase="end", ok=False, preview=msg[:2000])
            raise ToolError(msg) from exc
        except Exception as exc:
            activity(id=call_id, tool=fn.__name__, phase="end", ok=False, preview=repr(exc)[:2000])
            raise
        activity(id=call_id, tool=fn.__name__, phase="end", ok=True, preview=str(result)[:2000])
        return result
    return wrapper


# Activity log: one JSON line per tool call start/end, read by the agy-at-home runner
# to show the model's tool calls live. Lives in STATE_DIR, which the model can't see.

ACTIVITY_LOG = STATE_DIR / "activity.jsonl"
ACTIVITY_MAX = 5 * 1024 * 1024
_activity_lock = threading.Lock()


def _short_args(kwargs: dict) -> dict:
    return {k: (v[:4000] if isinstance(v, str) else v) for k, v in kwargs.items()}


def activity(**rec) -> None:
    rec["ts"] = time.time()
    try:
        with _activity_lock:
            if ACTIVITY_LOG.exists() and ACTIVITY_LOG.stat().st_size > ACTIVITY_MAX:
                ACTIVITY_LOG.replace(ACTIVITY_LOG.with_suffix(".jsonl.1"))
            # 0600: it holds the content of every file written and every command run
            with open(os.open(ACTIVITY_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
                f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


@mcp.tool(annotations=READ)
@safe
def list_files(path: str = ".", depth: int = 3) -> str:
    """List files and folders under a workspace path (default the root), up to `depth` levels."""
    base = resolve(path)
    if not os.path.isdir(base):
        raise ValueError(f"{shown(base)} is not a directory")
    out: list[str] = []
    base_depth = base.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not _under(os.path.join(dirpath, d), HIDDEN + NO_FILE_TOOLS))
        level = dirpath.count(os.sep) - base_depth
        if level >= depth:
            dirnames[:] = []
        for d in dirnames:
            out.append(os.path.relpath(os.path.join(dirpath, d), base) + "/")
        for f in sorted(filenames):
            out.append(os.path.relpath(os.path.join(dirpath, f), base))
        if len(out) > 1000:
            out.append("... (truncated)")
            break
    return "\n".join(sorted(out)) or "(empty)"


@mcp.tool(annotations=READ)
@safe
def read_file(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file with line numbers. `offset` is the 1-based first line."""
    full = resolve(path)
    with open(open_checked(full, os.O_RDONLY), encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    start = max(offset, 1) - 1
    chunk = lines[start:start + limit]
    body = "".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start + 1))
    more = f"\n... {len(lines) - start - len(chunk)} more lines" if start + len(chunk) < len(lines) else ""
    return (body or "(empty file)") + more


@mcp.tool(annotations=WRITE)
@safe
def write_file(path: str, content: str) -> str:
    """Create a file, or overwrite it completely. Parent folders are created as needed."""
    full = resolve(path, write=True)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    existed = os.path.exists(full)
    fd = open_checked(full, os.O_WRONLY | os.O_CREAT)
    os.ftruncate(fd, 0)
    with open(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return f"{'Overwrote' if existed else 'Created'} {shown(full)} ({len(content)} chars)"


@mcp.tool(annotations=WRITE)
@safe
def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """Replace exact text in a file. old_string must match exactly once unless replace_all is true."""
    full = resolve(path, write=True)
    with open(open_checked(full, os.O_RDWR), "r+", encoding="utf-8") as f:
        text = f.read()
        count = text.count(old_string)
        if not old_string or count == 0:
            raise ValueError("old_string not found in file")
        if count > 1 and not replace_all:
            raise ValueError(f"old_string matches {count} times; add context or set replace_all")
        text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
        f.seek(0)
        f.truncate()
        f.write(text)
    return f"Edited {shown(full)} ({count if replace_all else 1} replacement{'s' if replace_all and count > 1 else ''})"


@mcp.tool(annotations=READ)
@safe
def search(pattern: str, path: str = ".", file_glob: str = "*", max_results: int = 200) -> str:
    """Search file contents with a Python regular expression. Returns path:line: text."""
    base = resolve(path)
    rx = re.compile(pattern)
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS
                       and not _under(os.path.join(dirpath, d), HIDDEN + NO_FILE_TOOLS)]
        for name in filenames:
            if not Path(name).match(file_glob):
                continue
            fp = os.path.join(dirpath, name)
            try:
                # Never follow a symlink, and check the file actually opened: a symlink the model
                # made (ln -s ~/.ssh/id_ed25519 x) would otherwise be read here, outside its sandbox.
                fd = os.open(fp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with open(fd, encoding="utf-8") as f:
                    st = os.fstat(fd)
                    real = _fd_path(fd)
                    if (not stat.S_ISREG(st.st_mode) or st.st_size > 2_000_000
                            or not _under(real, [base]) or not allowed(real)):
                        continue
                    for n, line in enumerate(f, 1):
                        if rx.search(line):
                            hits.append(f"{fp if FULL else os.path.relpath(fp, ROOT)}:{n}: {line.rstrip()[:300]}")
                            if len(hits) >= max_results:
                                return "\n".join(hits) + "\n... (max_results reached)"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(hits) or "No matches"


def full_sandbox_argv(command: str, cwd: str) -> list[str]:
    """Full mode: whole filesystem and network, but no privilege escalation (no_new_privs, so no
    sudo/setuid), protected paths hidden or read-only, no systemd/docker sockets, own PID namespace
    (cannot see or signal the server), no nested user namespaces (cannot undo the mounts)."""
    argv = [BWRAP, "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--new-session"]
    for a in _guarded_ancestors(HIDDEN + READONLY):
        argv += ["--bind", a, a]
    for p in HIDDEN:
        if os.path.isdir(p):
            argv += ["--tmpfs", p]
        elif os.path.lexists(p):
            argv += ["--ro-bind", "/dev/null", p]
    for p in READONLY:
        if os.path.exists(p):
            argv += ["--ro-bind", p, p]
    return argv + ["--chdir", cwd, "--", "/bin/bash", "-lc", command]


def macos_full_argv(command: str) -> list[str]:
    """Full mode on macOS: the same protections as full_sandbox_argv, as a Seatbelt profile.
    The profile is built per command: protected folders created since the last call are covered."""
    profile = seatbelt.full_profile(HIDDEN, READONLY, _guarded_ancestors(HIDDEN + READONLY))
    return [SANDBOX_EXEC, "-p", profile, BASH, "-lc", command]


def macos_folder_argv(command: str) -> tuple[list[str], dict[str, str]]:
    """Sandboxed mode on macOS: deny-by-default Seatbelt profile and a clean environment
    (bubblewrap's --clearenv). Returns (argv, env)."""
    profile = seatbelt.folder_profile(ROOT, str(SANDBOX_HOME.resolve()), str(SANDBOX_TMP.resolve()),
                                      USER_TEMP_DIR, ALLOW_NETWORK)
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(SANDBOX_HOME),
           "TMPDIR": f"{SANDBOX_TMP}/", "LANG": "en_US.UTF-8", "TERM": "dumb"}
    return [SANDBOX_EXEC, "-p", profile, BASH, "-lc", command], env


def sandbox_argv(command: str) -> list[str]:
    argv = [
        BWRAP,
        "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/etc", "/etc",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--bind", str(SANDBOX_HOME), "/home/sandbox",
        "--bind", ROOT, SANDBOX_PATH,
        "--chdir", SANDBOX_PATH,
        "--clearenv",
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "HOME", "/home/sandbox",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "TERM", "dumb",
    ]
    if ALLOW_NETWORK:
        argv += ["--share-net", "--ro-bind", "/run/systemd/resolve", "/run/systemd/resolve"]
    return argv + ["--", "/bin/bash", "-lc", command]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=ALLOW_NETWORK))
@safe
def run_command(command: str, timeout_seconds: int = 120, cwd: str = ".") -> str:
    """Run a bash command. Returns exit code and combined stdout/stderr. Max timeout 600s.
    Sandboxed mode: cwd is ignored and the command runs in the project folder."""
    timeout_seconds = max(1, min(timeout_seconds, 600))
    env = None
    if IS_MACOS and FULL:
        argv, workdir = macos_full_argv(command), resolve(cwd)
    elif IS_MACOS:
        (argv, env), workdir = macos_folder_argv(command), ROOT
    elif FULL:
        argv, workdir = full_sandbox_argv(command, resolve(cwd)), None
    else:
        argv, workdir = sandbox_argv(command), None
    if workdir is not None and not os.path.isdir(workdir):
        raise ValueError(f"cwd {shown(workdir)} is not a directory")
    proc = subprocess.Popen(argv, cwd=workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout_seconds)
        status = f"exit code {proc.returncode}"
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        status = f"killed after {timeout_seconds}s timeout"
    text = out.decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT // 2] + f"\n... ({len(text) - MAX_OUTPUT} chars cut) ...\n" + text[-MAX_OUTPUT // 2:]
    return f"[{status}]\n{text}"


if FULL:
    def _unit(name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name):
            raise ValueError("name may only contain letters, digits, '_', '.', '-'")
        return f"agy-at-home-bg-{name}"


if FULL and IS_MACOS:
    # No systemd-run: a background command is a child in its own session (so launchd doesn't stop
    # it with the server), under the same Seatbelt profile as run_command. Its PID and start time
    # are kept in STATE_DIR, which the model can't see; its output goes to BG_LOGS, which the model
    # can read but not change (no symlink there can redirect what the server writes).
    BG_STATE = STATE_DIR / "background"
    BG_STATE.mkdir(mode=0o700, exist_ok=True)
    BG_PROCS: dict[str, subprocess.Popen] = {}

    def _start_time(pid: int) -> str:
        try:
            return subprocess.run([system_binary("ps"), "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def _bg_pid(name: str) -> int | None:
        """PID of the background command `name` if it is still the process we started."""
        proc = BG_PROCS.get(name)
        if proc is not None and proc.poll() is not None:
            BG_PROCS.pop(name, None)
        try:
            pid_s, started = (BG_STATE / f"{name}.pid").read_text().split("\n", 1)
            pid = int(pid_s)
        except (OSError, ValueError):
            return None
        if pid > 1 and started.strip() and _start_time(pid) == started.strip():
            return pid
        return None

    def _bg_stop(name: str) -> bool:
        pid = _bg_pid(name)
        if pid is None:
            return False
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        for _ in range(20):
            time.sleep(0.25)
            if _bg_pid(name) is None:
                break
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        (BG_STATE / f"{name}.pid").unlink(missing_ok=True)
        return True

    def _bg_log(name: str) -> str:
        return os.path.join(BG_LOGS, f"{_unit(name)}.log")

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    @safe
    def start_background(name: str, command: str, cwd: str = ".") -> str:
        """Start a long-running process (dev server, tunnel, watcher) that keeps running after this call.
        Starting an existing name replaces it. Its output goes to
        ~/Library/Logs/agy-at-home-background/agy-at-home-bg-<name>.log (read it with tail)."""
        unit = _unit(name)
        workdir = resolve(cwd)
        if not os.path.isdir(workdir):
            raise ValueError(f"cwd {workdir} is not a directory")
        _bg_stop(name)
        dfd = os.open(BG_LOGS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            try:
                os.unlink(f"{unit}.log", dir_fd=dfd)
            except FileNotFoundError:
                pass
            log_fd = os.open(f"{unit}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o644, dir_fd=dfd)
        finally:
            os.close(dfd)
        try:
            proc = subprocess.Popen(macos_full_argv(command), cwd=workdir, stdout=log_fd, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            os.close(log_fd)
        BG_PROCS[name] = proc
        (BG_STATE / f"{name}.pid").write_text(f"{proc.pid}\n{_start_time(proc.pid)}\n")
        time.sleep(3)
        state = "active" if _bg_pid(name) is not None else f"exited ({proc.poll()})"
        try:
            with open(_bg_log(name), "rb") as f:
                log = f.read()[-MAX_OUTPUT:].decode("utf-8", errors="replace")
        except OSError:
            log = ""
        return f"{unit}: {state}\nlog: {_bg_log(name)}\n--- first output ---\n{log}"

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
    @safe
    def stop_background(name: str) -> str:
        """Stop a process started with start_background."""
        unit = _unit(name)
        return f"Stopped {unit}" if _bg_stop(name) else f"{unit} is not running"

elif FULL:
    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    @safe
    def start_background(name: str, command: str, cwd: str = ".") -> str:
        """Start a long-running process (dev server, tunnel, watcher) that keeps running after this call.
        It runs as systemd user unit agy-at-home-bg-<name>. Starting an existing name replaces it.
        Read output with: journalctl --user -u agy-at-home-bg-<name> -n 50 --no-pager"""
        unit = _unit(name)
        subprocess.run([SYSTEMCTL, "--user", "stop", unit], capture_output=True)
        subprocess.run([SYSTEMCTL, "--user", "reset-failed", unit], capture_output=True)
        r = subprocess.run([SYSTEMD_RUN, "--user", f"--unit={unit}", "--collect",
                            f"--setenv=PATH={os.environ.get('PATH', '')}",
                            *full_sandbox_argv(command, resolve(cwd))], capture_output=True, text=True)
        if r.returncode:
            raise ValueError(r.stderr.strip() or "systemd-run failed")
        time.sleep(3)
        log = subprocess.run([JOURNALCTL, "--user", "-u", unit, "-n", "30", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True).stdout
        state = subprocess.run([SYSTEMCTL, "--user", "is-active", unit], capture_output=True, text=True).stdout.strip()
        return f"{unit}: {state}\n--- first output ---\n{log[-MAX_OUTPUT:]}"

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
    @safe
    def stop_background(name: str) -> str:
        """Stop a process started with start_background."""
        unit = _unit(name)
        r = subprocess.run([SYSTEMCTL, "--user", "stop", unit], capture_output=True, text=True)
        return f"Stopped {unit}" if r.returncode == 0 else r.stderr.strip()


if __name__ == "__main__":
    import uvicorn

    host = PUBLIC_URL.split("://", 1)[1].split("/", 1)[0]
    # Gemini caches MCP session IDs. When one has expired it gets a 404, reconnects without its
    # token, gets a 401 and treats the app as unavailable for that turn. Keep sessions alive for
    # days so that only happens after a server restart. (It needs sessions: stateless mode breaks it.)
    app = mcp.streamable_http_app(
        session_idle_timeout=3 * 24 * 3600,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host, "127.0.0.1:*", "localhost:*"],
            allowed_origins=[PUBLIC_URL, "https://gemini.google.com", "http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    inner = app

    async def logged(scope, receive, send):
        # Log what a rejected /mcp request carried, to diagnose clients that drop or reuse tokens.
        if scope["type"] != "http" or scope["path"] != "/mcp":
            return await inner(scope, receive, send)
        h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}

        async def send_logged(msg):
            if msg["type"] == "http.response.start" and msg["status"] in (401, 403, 404):
                auth = h.get("authorization", "")
                tok = auth.split(" ", 1)[-1] if auth else ""
                known = tok in provider.access
                print(f"[auth] {scope['method']} /mcp -> {msg['status']}: authorization="
                      f"{'none' if not auth else tok[:6] + '...'} known={known} "
                      f"session={h.get('mcp-session-id', '-')[:8]} ua={h.get('user-agent', '-')[:40]}", flush=True)
            await send(msg)
        return await inner(scope, receive, send_logged)

    uvicorn.run(logged, host="127.0.0.1", port=PORT, log_level="info", proxy_headers=True)
