# AGY at Home MCP server

A remote [MCP](https://modelcontextprotocol.io) server (`server/`) that lets a web chat app (the Gemini web app, or any other app that supports custom MCP connectors) read and write files and run shell commands on your machine, behind OAuth 2.1 and a passphrase.

You can run this server as part of the full AGY at Home setup (see [docs/setup.md](setup.md)) or on its own with any compatible chat app.

> [!WARNING]
> In full mode, whoever connects (the chat app, plus any text the model reads that can steer it) can do anything your user account can do. Read [Security](#security) before you run this, and prefer a VM or a dedicated user account over your daily machine.

## Tools

| Tool | What it does |
|---|---|
| `list_files` | List a folder as a tree |
| `read_file` | Read a file, with offset and limit |
| `search` | Regex search across files |
| `write_file` | Create or overwrite a file |
| `edit_file` | Replace text in a file |
| `run_command` | Run a bash command (max 600 s), with network |
| `start_background` | Start a long-running process (dev server, tunnel, watcher) as a systemd user unit (`agy-at-home-bg-<name>`), or on macOS a detached process logging to `~/Library/Logs/agy-at-home-background/`, full mode only |
| `stop_background` | Stop a background process, full mode only |

The server writes every tool call to `<STATE_DIR>/activity.jsonl` (mode 600, rotated to `activity.jsonl.1` above 5 MB).

## Modes

- **Full** (`ACCESS=full`): whole-filesystem access, a normal shell with network access, and background processes. No sudo. The server's own folder (`server/`), `STATE_DIR`, `~/.config/agy-at-home` and other sensitive paths are protected (see [Security](#security)).
- **Sandboxed** (`WORKSPACE=/some/folder`): the model sees one folder only, mounted at `/workspace`. Commands run in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox with read-only `/usr` and `/etc`, a private `/tmp` and home, and no network unless `ALLOW_NETWORK=1`. Use sandboxed mode if one folder is enough. On macOS the sandbox is a deny-by-default Seatbelt profile and the model sees the folder under its real path ([docs/macos.md](macos.md#how-the-sandbox-differs)).

## Requirements

- Linux with systemd user services, or macOS with launchd (for `install.sh`; you can run `server.py` by hand without either)
- [uv](https://docs.astral.sh/uv/) (manages Python 3.12+ and dependencies `mcp` and `uvicorn`)
- `bubblewrap` on Linux (`sudo apt install bubblewrap`); macOS uses its built-in `/usr/bin/sandbox-exec`
- A stable public **HTTPS** URL that reaches `127.0.0.1:8791`. Chat apps connect from their own cloud, so `localhost` is not enough. See [Getting a public URL](#getting-a-public-url).

## Quick start

From the repo root (installs both the agent and the server):

```bash
./install.sh --server https://mcp.example.com             # full access
./install.sh --server https://mcp.example.com ~/projects  # sandboxed to one folder
```

Or install only the server from `server/`:

```bash
cd server
./install.sh https://mcp.example.com                      # full access
./install.sh https://mcp.example.com ~/projects           # sandboxed to one folder
```

`server/install.sh` must be run as your normal user (never with `sudo`). It runs `uv sync`, checks that `PORT` is free (or already held by `agy-at-home-server.service`) so it does not start into a crash loop, writes `~/.config/agy-at-home/server.env` (preserving any existing `PORT` and `STATE_DIR`), clears any failed state with `systemctl --user reset-failed`, installs and starts `agy-at-home-server.service` (and `agy-at-home-tunnel.service` if `--tunnel` or `--ngrok` is given; `--no-tunnel` removes an old tunnel unit), and prints the MCP URL and your passphrase.

If port `8791` is already used by another program, pass a free port with `PORT=8792 ./install.sh …` (or run `agy-at-home setup --from server`, which picks a free port and updates your tunnel automatically).

Control the service with `agy-at-home server` (or `server/run.sh` when running the server standalone). Both `agy-at-home server start` and `restart` run `systemctl --user reset-failed` first, clearing systemd's `start-limit-hit` state if the service previously failed:

```bash
agy-at-home server status            # or: server/run.sh status
agy-at-home server logs              # or: server/run.sh logs
agy-at-home server passphrase        # show passphrase; add <new> to change it
agy-at-home server restart           # after editing ~/.config/agy-at-home/server.env
agy-at-home server stop              # stop and disable the service (and tunnel)
```

Run `sudo loginctl enable-linger $USER` once if the service should start at boot without you logged in.

On macOS, `server/install.sh` writes `~/Library/LaunchAgents/agy-at-home-server.plist` (and `agy-at-home-tunnel.plist`) instead, loads it with `launchctl bootstrap`, and logs to `~/Library/Logs/agy-at-home/`. The agent passes the settings file in `AGY_AT_HOME_ENV_FILE`, and `server.py` reads it. launchd runs the server while you are logged in; see [docs/macos.md](macos.md#keeping-it-reachable).

Running without systemd:

```bash
cd server
uv sync
PUBLIC_URL=https://mcp.example.com ACCESS=full .venv/bin/python server.py
```

## Getting a public URL

Any tunnel or proxy that gives you a stable HTTPS URL pointing at `127.0.0.1:8791` works.

**Tailscale Funnel** (recommended — free, permanent URL `https://<machine>.<tailnet>.ts.net`):

```bash
tailscale funnel --bg 8791
# if Tailscale asks for operator rights:
# sudo tailscale set --operator=$USER && tailscale funnel --bg 8791
```

**Cloudflare named tunnel** (needs a domain on Cloudflare):

```bash
cloudflared tunnel login
cloudflared tunnel create agy-at-home
cloudflared tunnel route dns agy-at-home mcp.example.com
cat > ~/.cloudflared/agy-at-home.yml <<'EOF'
tunnel: <the tunnel id printed by create>
credentials-file: /home/<you>/.cloudflared/<the tunnel id>.json
ingress:
  - hostname: mcp.example.com
    service: http://127.0.0.1:8791
  - service: http_status:404
EOF
./install.sh --server https://mcp.example.com full --tunnel ~/.cloudflared/agy-at-home.yml
```

The server hides `~/.cloudflared` from the model so tunnel credentials stay out of reach.

Other options:

- **ngrok static domain** (less tested): `ngrok config add-authtoken <token>`, then `./install.sh --server https://<domain> full --ngrok <domain>` (runs `ngrok http --url=<domain> 8791` as `agy-at-home-tunnel.service`)
- **Reverse proxy**: nginx, Caddy or similar on a server you own
- **Quick tunnel** (`trycloudflare.com`): testing only — gets a new URL on every restart and requires reconnecting the chat app each time.

## Connect a chat app

This server works with any chat app that supports custom remote MCP connectors with OAuth 2.1:

1. In your chat app, add a custom MCP connector with the URL `https://mcp.example.com/mcp`.
2. The app opens a login page ("Authorize AGY at Home") served by your machine. Enter the passphrase.
3. Give the connector a name. If you also use the AGY at Home bridge, name it **AGY at Home** (the bridge types `@AGY` by default; override with `AGY_AT_HOME_CONNECTOR`).

**Gemini web app:** `agy-at-home setup` shows each screen. By hand: open `gemini.google.com/u/<n>/customize/connectors`, click **+** (Create custom app), enter the MCP URL, accept, link the account, enter the passphrase on the "Authorize AGY at Home" page, and name the app. For unattended runs, open the app under **Custom apps** and set **Available actions** ("Read only" and "Write / delete") to **Allow**.

## Configuration

Set in `~/.config/agy-at-home/server.env` (or in the environment when running `server.py` by hand). After editing `server.env`, run `agy-at-home server restart` (or `server/run.sh restart`).

| Variable | Default | Meaning |
|---|---|---|
| `PUBLIC_URL` | Required | The HTTPS URL your tunnel serves, without `/mcp` |
| `PORT` | `8791` | Local port to listen on (`127.0.0.1`) |
| `ACCESS` | | Set to `full` for whole-machine access |
| `WORKSPACE` | | Folder for sandboxed mode (used when `ACCESS` is not `full`) |
| `ALLOW_NETWORK` | off | Set to `1` to give sandboxed commands network access |
| `STATE_DIR` | `~/.local/state/agy-at-home` | Passphrase, OAuth tokens (`oauth.json`) and `activity.jsonl` (mode 600) |
| `AGY_AT_HOME_HIDDEN` | | Extra paths, colon-separated, to hide from the model |
| `AGY_AT_HOME_READONLY` | | Extra paths, colon-separated, the model may read but not write |
| `AGY_AT_HOME_WRITABLE` | | Default read-only paths to give back, colon-separated (for example `~/.cargo/bin`). Each one is a place the model can plant a program you later run |
| `PATH` | Your shell's `PATH` at install | `PATH` for commands the model runs (must include `agy-at-home-inbox` when using the bridge) |

## Security

### What it does

- **OAuth 2.1 with dynamic client registration and PKCE.** Logging in requires the passphrase in `<STATE_DIR>/passphrase`. Wrong guesses are rate-limited (5 per attempt, 10 per 15 minutes overall, then locked). Access tokens last 7 days, refresh tokens 30 days.
- **Process isolation in full mode.** Commands run under `bwrap` with `no_new_privs` (no sudo or setuid escalation), in their own PID namespace (they cannot see or signal the server), and without nested user namespaces (they cannot undo the mounts).
- **Hidden paths.** Hidden from both file tools and shell commands: `server/` (the server code), `STATE_DIR` (passphrase, OAuth tokens and activity log), the entire `~/.config/agy-at-home` folder (agent config, `server.env` and the browser profile with Google cookies), `~/.cloudflared`, `/run/user/<uid>` (systemd and D-Bus sockets), and Docker and LXD sockets.
- **Read-only paths.** Mounted read-only so the model cannot plant code that runs later outside the sandbox: `~/.config/systemd`, `~/.config/environment.d`, `~/.config/autostart`, `~/.ssh`, `~/.gitconfig`, `~/.config/git`, shell startup files (bash, zsh, fish), X session files, `~/.local/bin`, `~/bin`, and every folder inside your home on the server's `PATH` (`~/.cargo/bin`, `~/.bun/bin`, and similar). Tools like `pip install --user`, `uv tool install` and `cargo install` cannot write there unless you opt in with `AGY_AT_HOME_WRITABLE`. Parent directories above protected paths are mount points inside the sandbox so they cannot be renamed away.
- **Trusted system binaries.** The server invokes `bwrap`, `systemd-run`, `systemctl` and `journalctl` (on macOS `sandbox-exec`, `bash`, `ps` and `getconf`) from root-owned system folders only, never from its `PATH`.
- **macOS.** The same protections are written as a Seatbelt profile. It also blocks `sudo`, `launchctl`, `osascript` and `open`, and signals to processes outside the sandbox. File tools compare protected paths case- and normalization-insensitively, as APFS does. [docs/macos.md](macos.md#how-the-sandbox-differs) lists the extra protected paths and the limits.
- **Symlink and device protection.** File tools do not follow symlinks to files and verify the opened file descriptor, blocking symlink swaps to hidden or read-only paths (or outside `WORKSPACE` in sandboxed mode). `/proc`, `/sys` and `/dev` are blocked in file tools.
- **Consent page.** Shows the requesting client and host, and cannot be framed. Because dynamic registration is open, anyone can send you a link to your consent page: only enter the passphrase when you started the connection yourself.

### What it does not do

- **Localhost network sharing.** Commands with network access (full mode, or `ALLOW_NETWORK=1`) share the machine's network, **including `127.0.0.1`**. Every local service is reachable. If the AGY at Home bridge runs on the same machine, that includes the browser's CDP port (`AGY_AT_HOME_CDP_PORT`, default `9226`) and `agent-browser`'s daemon, which give full control over the bridge browser and its signed-in Google account. Isolating localhost requires a separate network namespace with user-mode networking (such as `pasta` from `passt`), which the server does not set up yet. Until then, run the bridge browser on a separate machine from the server (a second user account on the same host still shares localhost), or accept that the model can reach it.
- **User-level data exposure in full mode.** The model can read anything else your user account can read (other browser profiles, API keys, git credentials, other projects) and send it to the chat provider. It can also modify or delete anything your user can. Untrusted files or web pages can steer the model (prompt injection).

Recommendations:

- Run on a VM, a spare machine or a dedicated user account without secrets you care about.
- Add secret paths to `AGY_AT_HOME_HIDDEN`.
- Set a long random passphrase (`agy-at-home server passphrase <new>`) and keep the URL private.
- Use sandboxed mode when one folder is enough.
- Revoke access at any time by deleting `~/.local/state/agy-at-home/oauth.json` and restarting the server.

## Tests

`tests/e2e_server.py` runs the OAuth flow and tests the tools and sandbox protections against a running server. Run it against a throwaway instance:

```bash
STATE_DIR=/tmp/agy-server-test PUBLIC_URL=http://127.0.0.1:8793 PORT=8793 ACCESS=full \
  server/.venv/bin/python server/server.py &
SERVER_PID=$!
sleep 2
uv run --no-project --with httpx python tests/e2e_server.py \
  http://127.0.0.1:8793 "$(cat /tmp/agy-server-test/passphrase)" full "$PWD/server"
kill "$SERVER_PID"
```

Use mode `sandbox` (starting the server with `WORKSPACE=/some/folder` instead of `ACCESS=full`) to test sandboxed mode. The same commands work on macOS, where the test checks the launchd and Seatbelt protections instead of the systemd ones.

## License

MIT, see [LICENSE](../LICENSE).
