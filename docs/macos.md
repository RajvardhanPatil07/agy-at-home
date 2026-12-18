# AGY at Home on macOS

AGY at Home runs on macOS with the same commands as on Linux. The CLI, the ACP agent and the bridge work the same way. The server has three differences:

- It runs as a **launchd agent** instead of a systemd user unit.
- The model's commands run under **Seatbelt** (`sandbox-exec`) instead of bubblewrap.
- It needs a few macOS-specific steps, which this page lists.

Tested on macOS 27 on Apple Silicon with Homebrew, Brave and Tailscale Funnel. Intel Macs should work the same (Homebrew lives in `/usr/local` there), but they haven't been tested.

## Requirements

| What | How to get it |
|---|---|
| Python 3.10+ for the CLI | `brew install python`, or the installer from [python.org](https://www.python.org/downloads/macos/). macOS's own `/usr/bin/python3` is 3.9, which is too old. |
| [Homebrew](https://brew.sh) | Recommended: setup uses it to install Node.js, `uv`, Chrome and Tailscale. |
| Node.js 18+ and `agent-browser` | `brew install node`, then `npm install -g agent-browser` (setup offers both). |
| `uv` | `brew install uv` (setup offers it). |
| A Chromium-based browser in `/Applications` | Google Chrome, Chromium, Brave, Edge or Vivaldi. Safari doesn't work because it has no CDP. |
| A public HTTPS URL | The [Tailscale app](https://tailscale.com/download/mac) (`brew install --cask tailscale-app`) for Funnel, or `cloudflared`, or `ngrok`. |

`launchctl` and `/usr/bin/sandbox-exec` ship with macOS. You don't need systemd, bubblewrap or Xvfb.

## Install

Clone the repo **outside** Desktop, Documents, Downloads and iCloud Drive. macOS privacy protection (TCC) keeps background services out of those folders without asking, so a server installed from there can't start. `./install.sh` refuses such a folder and tells you where to move it.

```bash
git clone https://github.com/Wizhill05/agy-at-home.git ~/agy-at-home
cd ~/agy-at-home
./install.sh          # never with sudo; it asks for your password to install into /usr/local
```

`./install.sh` picks the first Python 3.10+ it finds, in this order: python.org's, Homebrew's, then `python3` on your `PATH`. It writes that Python into the `#!` line of `agy-at-home` and `agy-at-home-inbox`, and installs both into `/usr/local/bin`, owned by `root:wheel`. To use a different Python, set `AGY_AT_HOME_PYTHON=/path/to/python3 ./install.sh`.

Then run `agy-at-home setup` (install.sh offers it). The steps are the same as on Linux ([docs/setup.md](setup.md#guided-setup-recommended)), with these differences:

- **Requirements:** checks launchd and `sandbox-exec`, and installs what's missing with `brew` (no sudo).
- **Tailscale:** installs the Tailscale app with `brew install --cask tailscale-app` if needed, and opens it. The first time, macOS asks you to allow Tailscale's VPN configuration, and you sign in to Tailscale in the app. There is no `tailscaled` to start and no operator to set.
- **Server:** `server/install.sh` writes `~/Library/LaunchAgents/agy-at-home-server.plist` (and `agy-at-home-tunnel.plist` for a Cloudflare or ngrok tunnel) and loads it with `launchctl`. There is no linger step.
- **Sign-in and connector:** the bridge starts your browser from `/Applications`, and the connector URL is copied with `pbcopy`.

## Where things live

| What | Linux | macOS |
|---|---|---|
| Server service | `~/.config/systemd/user/agy-at-home-server.service` | `~/Library/LaunchAgents/agy-at-home-server.plist` |
| Server logs | `journalctl --user -u agy-at-home-server` | `~/Library/Logs/agy-at-home/agy-at-home-server.log` (the previous run's log is kept as `.log.1`) |
| Background commands (`start_background`) | systemd units `agy-at-home-bg-<name>` | Detached processes, logging to `~/Library/Logs/agy-at-home-background/agy-at-home-bg-<name>.log` |
| Settings, state, cache | `~/.config/agy-at-home`, `~/.local/state/agy-at-home`, `~/.cache/agy-at-home` | Same |

`agy-at-home server status|start|stop|restart|logs` and `agy-at-home logs server [-f]` work on both. On macOS they call `launchctl` and `tail`.

## Keeping it reachable

launchd starts the agents when you log in and keeps them running while you are logged in. A locked screen is fine. There is no equivalent of systemd's linger, so the server doesn't run before you log in.

The Mac also has to stay awake for Gemini to reach it. Turn on "Prevent automatic sleeping when the display is off" in System Settings > Energy (or Battery > Options on a laptop). You can also keep a terminal running `caffeinate -s`.

## Desktop, Documents and Downloads

Privacy protection also applies to the model's commands and file tools, because they run inside the server. Until you allow it, the model gets "Operation not permitted" in Desktop, Documents, Downloads and iCloud Drive. You can do either of these:

- Keep the projects you want the model to work on elsewhere, for example `~/src`.
- Give the server's Python Full Disk Access. `server/install.sh` prints its exact path. Add it in System Settings > Privacy & Security > Full Disk Access, then run `agy-at-home server restart`. This covers every protected folder, so only do it on a Mac set aside for this.

## How the sandbox differs

`server/seatbelt.py` builds the Seatbelt profiles. Seatbelt checks the path the kernel resolved, so symlinks, hard links and other spellings of a protected path (`~/.CONFIG`, a decomposed `é`) can't get around the rules.

**Full mode** protects the same paths as on Linux, plus these macOS ones:

- Hidden: `~/Library/Logs/agy-at-home` and Docker Desktop's socket.
- Read-only:
  - `~/Library/LaunchAgents`
  - every folder on the server's `PATH` that you can write to
  - Homebrew's folders (`/opt/homebrew`, or the Homebrew folders in `/usr/local`), because the `agy-at-home` launchers, `node` and `agent-browser` run from there outside the sandbox. This also means the model can't run `brew install`. Give folders back with `AGY_AT_HOME_WRITABLE` in `server.env` if you accept the risk.
- Blocked programs: `sudo`, `su`, `launchctl`, `osascript` (Apple Events), `open` (LaunchServices), `automator` and `shortcuts`. Blocking `osascript` and `open` keeps the model from handing a command to a process outside the sandbox.
- Signals: commands can't signal processes outside their sandbox (the server, the browser, your apps), which takes the place of Linux's PID namespace.

**Sandboxed mode** denies everything by default. Commands can read system folders (`/usr`, `/System`, Homebrew, Xcode's command line tools) and can read and write only the project folder, a private home and a private `TMPDIR`. There is no network unless `ALLOW_NETWORK=1`, and even then commands get IP networking only, with no Unix sockets such as `docker.sock`. macOS can't mount the folder at `/workspace`, so the model sees and uses the folder's real path.

Limits compared with bubblewrap:

- Commands can list other processes with `ps`, though they can't signal them.
- Commands can read file metadata (`stat`) outside the sandbox, but not contents or folder listings.
- A program that talks to launchd's XPC interface directly, without the `launchctl` binary, could still start a job outside the sandbox.
- Tools that create their own Seatbelt sandbox, such as SwiftPM building package manifests, fail inside it. For SwiftPM, use `swift build --disable-sandbox`.

The [localhost caveat in docs/server.md](server.md#what-it-does-not-do) applies on macOS too.

`sandbox-exec` is marked deprecated in its man page. It still works on current macOS, and Apple's own tools and Chromium use the same Seatbelt engine.

## Troubleshooting

| Symptom | Check |
|---|---|
| `doctor` says the agent isn't running | `launchctl print gui/$(id -u)/agy-at-home-server` (look at `state` and `last exit code`), then `agy-at-home server logs` |
| The log shows `Operation not permitted` on `serve.sh` | The clone is in a protected folder. Move it (see [Install](#install)) and rerun `./install.sh` and `agy-at-home setup --from server`. |
| The model gets `Operation not permitted` in `~/Documents` | See [Desktop, Documents and Downloads](#desktop-documents-and-downloads). |
| `tailscale` isn't found | Setup uses the app's CLI at `/Applications/Tailscale.app/Contents/MacOS/Tailscale`. To have `tailscale` on your `PATH` as well, turn on the CLI in the Tailscale app's settings. |
| The browser isn't found | `agy-at-home config set AGY_AT_HOME_BROWSER "Google Chrome"` (an app name, or the path to the `.app`). |
| Gemini can't reach the server after a while | The Mac went to sleep. See [Keeping it reachable](#keeping-it-reachable). |

## Tests

The unit tests run on macOS too (`python3 -m unittest discover -s tests`). `tests/test_seatbelt.py` runs real `sandbox-exec` checks there. The end-to-end server test in [docs/server.md](server.md#tests) passes in both modes against a server started on a Mac.
