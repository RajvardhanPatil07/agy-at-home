#!/usr/bin/env bash
# Set up the AGY at Home MCP server as systemd user services (Linux) or launchd agents (macOS).
#
#   ./install.sh <public-url> [full|<folder>] [--tunnel <cloudflared-config.yml> | --ngrok <domain> | --no-tunnel]
#
#   <public-url>  the https URL your tunnel serves, e.g. https://mcp.example.com (no trailing path)
#   full          whole-machine access (default). A folder path gives sandboxed access to that folder.
#   --tunnel      also run `cloudflared tunnel --config <file> run` as a service
#   --ngrok       also run `ngrok http --url=<domain> <port>` as a service
#   --no-tunnel   stop and remove any previously installed agy-at-home-tunnel.service
#
# Re-running it is idempotent: it updates the config (preserving existing PORT) and restarts the service.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$PWD"

usage() {
  sed -n '2,12p' "./$(basename "$0")" | sed 's/^# \{0,1\}//'
}

ORIG_ARGS=("$@")
if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

URL="${1:-}"
[ -n "$URL" ] && [[ "$URL" == https://* ]] || { usage; exit 1; }
URL="${URL%/}"; URL="${URL%/mcp}"
shift

MODE="full"
TUNNEL=""
NGROK_DOMAIN=""
NO_TUNNEL=0

if [ "$#" -gt 0 ] && [[ "$1" != --* ]]; then
  MODE="$1"
  shift
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --tunnel)
      TUNNEL="${2:?--tunnel needs a cloudflared config file}"
      shift 2
      ;;
    --ngrok)
      NGROK_DOMAIN="${2:?--ngrok needs a static domain}"
      shift 2
      ;;
    --no-tunnel)
      NO_TUNNEL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ "$(id -u)" -eq 0 ]; then
  if [ -n "${SUDO_USER:-}" ]; then
    echo "error: don't run server/install.sh with sudo. Run it as $SUDO_USER." >&2
  else
    echo "error: don't run server/install.sh as root. Log in as a normal user and run it." >&2
  fi
  exit 2
fi

if [ "$MODE" != "full" ] && [ ! -d "$MODE" ]; then
  echo "error: sandbox folder does not exist: $MODE" >&2
  exit 1
fi

# macOS privacy protection (TCC) blocks background services from folders such as ~/Documents
# and ~/Desktop without asking, so a server installed from one can't even start.
tcc_protected() {
  [ "$(uname -s)" = Darwin ] || return 1
  local p lower_p lower_h d
  p="$(cd "$1" 2>/dev/null && pwd -P || printf '%s' "$1")"
  lower_p="$(printf '%s/' "$p" | tr '[:upper:]' '[:lower:]')"
  lower_h="$(cd "$HOME" && pwd -P | tr '[:upper:]' '[:lower:]')"
  for d in Desktop Documents Downloads Pictures Movies Music "Library/Mobile Documents" Library/CloudStorage; do
    case "$lower_p" in
      "$lower_h/$(printf '%s' "$d" | tr '[:upper:]' '[:lower:]')/"*) return 0 ;;
    esac
  done
  case "$lower_p" in /volumes/*) return 0 ;; esac
  return 1
}
if tcc_protected "$DIR"; then
  echo "error: $DIR is in a folder macOS keeps from background services (Desktop, Documents, Downloads," >&2
  echo "iCloud Drive, ...), so the server could not start from there. Move the clone, for example:" >&2
  echo "  mv \"$(dirname "$DIR")\" ~/agy-at-home && ~/agy-at-home/install.sh" >&2
  exit 1
fi


OS="$(uname -s)"
command -v uv >/dev/null || { echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/"; exit 1; }
if [ "$OS" = Darwin ]; then
  [ -x /usr/bin/sandbox-exec ] || { echo "/usr/bin/sandbox-exec is missing (it ships with macOS)"; exit 1; }
  command -v launchctl >/dev/null || { echo "launchctl is required"; exit 1; }
else
  command -v bwrap >/dev/null || { echo "bubblewrap is required: sudo apt install bubblewrap (or your distro's package)"; exit 1; }
  command -v systemctl >/dev/null || { echo "systemd is required for this installer; see docs/server.md for running server.py by hand"; exit 1; }
fi

if [ -n "$TUNNEL" ]; then
  command -v cloudflared >/dev/null || { echo "cloudflared is required for --tunnel"; exit 1; }
  [ -f "$TUNNEL" ] || { echo "error: tunnel config not found: $TUNNEL" >&2; exit 1; }
fi
if [ -n "$NGROK_DOMAIN" ]; then
  command -v ngrok >/dev/null || { echo "ngrok is required for --ngrok"; exit 1; }
fi

uv sync

if [ "$OS" = Darwin ]; then
  PY_REAL="$(realpath .venv/bin/python 2>/dev/null || echo "$DIR/.venv/bin/python")"
  if [ "$MODE" = full ]; then
    echo "Note: macOS keeps the server (and the model's commands) out of Desktop, Documents, Downloads and"
    echo "iCloud Drive. To let the model work there: System Settings > Privacy & Security > Full Disk Access,"
    echo "add $PY_REAL, then: agy-at-home server restart"
  elif tcc_protected "$MODE"; then
    echo "warning: macOS keeps background services out of $MODE until you allow it:" >&2
    echo "  System Settings > Privacy & Security > Full Disk Access: add $PY_REAL" >&2
  fi
fi

CONF="${XDG_CONFIG_HOME:-$HOME/.config}/agy-at-home"
if [ "$OS" = Darwin ]; then
  UNITS="$HOME/Library/LaunchAgents"
  LOGS="$HOME/Library/Logs/agy-at-home"
  DOMAIN="gui/$(id -u)"
  launchctl print "$DOMAIN" >/dev/null 2>&1 || DOMAIN="user/$(id -u)"
else
  UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
fi
OLD_ENV="${XDG_CONFIG_HOME:-$HOME/.config}/fatypc/env"
if [ ! -f "$CONF/server.env" ] && [ -f "$OLD_ENV" ]; then
  echo "Note: old settings found at $OLD_ENV; move any custom values into $CONF/server.env and remove the old folder when ready."
fi

# Respect existing PORT and STATE_DIR in server.env when not explicitly overridden in the environment.
existing_conf() {
  [ -f "$CONF/server.env" ] || return 0
  grep -m1 "^$1=" "$CONF/server.env" 2>/dev/null | cut -d= -f2- || true
}
EXISTING_PORT="$(existing_conf PORT)"
EXISTING_PORT="${EXISTING_PORT#\"}"
EXISTING_PORT="${EXISTING_PORT%\"}"
EXISTING_PORT="${EXISTING_PORT#\'}"
EXISTING_PORT="${EXISTING_PORT%\'}"
EXISTING_STATE="$(existing_conf STATE_DIR)"
PORT_VAL="${PORT:-${EXISTING_PORT:-8791}}"
PORT_VAL="${PORT_VAL#\"}"
PORT_VAL="${PORT_VAL%\"}"
PORT_VAL="${PORT_VAL#\'}"
PORT_VAL="${PORT_VAL%\'}"
if ! [[ "$PORT_VAL" =~ ^[0-9]+$ ]] || [ "$PORT_VAL" -lt 1 ] || [ "$PORT_VAL" -gt 65535 ]; then
  echo "error: invalid PORT value: $PORT_VAL (must be an integer between 1 and 65535)" >&2
  exit 1
fi
STATE_DIR="${STATE_DIR:-${EXISTING_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/agy-at-home}}"
STATE_DIR="${STATE_DIR/#\~/$HOME}"

# Refuse to start into a crash loop if another program already holds PORT_VAL.
if command -v python3 >/dev/null; then
  PORT_CHECK_OUT=""
  if ! PORT_CHECK_OUT="$(python3 - "$PORT_VAL" "${EXISTING_PORT:-}" <<'PYEOF'
import os, re, socket, subprocess, sys

port = int(sys.argv[1])
existing_port = sys.argv[2]


def bindable(p: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", p))
        return True
    except OSError:
        return False
    finally:
        s.close()


if bindable(port):
    sys.exit(0)

# Port is in use; check if our own unit holds it.
def ours_launchd() -> bool:
    """macOS: the agy-at-home-server agent's pid is the one listening (lsof)."""
    for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):
        r = subprocess.run(["launchctl", "print", f"{domain}/agy-at-home-server"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            break
    else:
        return False
    m = re.search(r"^\tpid = (\d+)$", r.stdout, re.M)
    if not m:
        return False
    ls = subprocess.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
                        capture_output=True, text=True, timeout=5)
    pids = {int(x) for x in re.findall(r"^p(\d+)$", ls.stdout, re.M)}
    if pids:
        return int(m.group(1)) in pids
    return bool(existing_port) and existing_port == str(port)


def ours_systemd() -> bool:
    r = subprocess.run(
        ["systemctl", "--user", "show", "agy-at-home-server.service",
         "-p", "ActiveState", "-p", "MainPID", "-p", "ControlGroup"],
        capture_output=True, text=True, timeout=5,
    )
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    if props.get("ActiveState") != "active":
        return False
    main_pid = int(props.get("MainPID") or 0)
    cgroup = props.get("ControlGroup", "").strip()
    pid = None
    try:
        ss = subprocess.run(["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True, timeout=5)
        m = re.search(r"pid=(\d+)", ss.stdout)
        if m:
            pid = int(m.group(1))
    except OSError:
        pass
    if pid is None:
        return bool(existing_port) and existing_port == str(port)
    if main_pid and pid == main_pid:
        return True
    if not cgroup:
        return False
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            proc_cg = f.read()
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


try:
    ours = ours_launchd() if sys.platform == "darwin" else ours_systemd()
except (OSError, subprocess.SubprocessError, ValueError):
    ours = False

if ours:
    sys.exit(0)

suggested = port + 1
for cand in range(max(port + 1, 8792), 8892):
    if bindable(cand):
        suggested = cand
        break
print(suggested)
sys.exit(1)
PYEOF
  )"; then
    SUGGESTED="${PORT_CHECK_OUT:-$((PORT_VAL + 1))}"
    printf 'error: port %s is used by another program; pick another: PORT=%s ./install.sh' "$PORT_VAL" "$SUGGESTED" >&2
    for arg in "${ORIG_ARGS[@]}"; do
      printf ' %q' "$arg" >&2
    done
    printf '\n' >&2
    exit 1
  fi
fi

mkdir -p "$CONF" "$UNITS" "$STATE_DIR"
chmod 700 "$CONF" "$STATE_DIR"

SERVER_PATH="$PATH"
case ":$SERVER_PATH:" in
  *:/usr/local/bin:*) ;;
  *) SERVER_PATH="/usr/local/bin:$SERVER_PATH" ;;
esac

ENV_TMP="$CONF/.server.env.new.$$"
UNIT_TMP="$UNITS/.agy-at-home-server.service.new.$$"
TUNNEL_TMP="$UNITS/.agy-at-home-tunnel.service.new.$$"
trap 'rm -f "$ENV_TMP" "$UNIT_TMP" "$TUNNEL_TMP"' EXIT

(
  umask 077
  {
    echo "PUBLIC_URL=$URL"
    echo "PORT=$PORT_VAL"
    echo "STATE_DIR=$STATE_DIR"
    if [ "$MODE" = full ]; then
      echo "ACCESS=full"
    else
      echo "WORKSPACE=$(realpath "$MODE")"
      echo "#ALLOW_NETWORK=1"
    fi
    echo "#AGY_AT_HOME_HIDDEN=~/.config/some-secret:~/.password-store"
    echo "#AGY_AT_HOME_READONLY=~/.npmrc"
    echo "#AGY_AT_HOME_WRITABLE=~/.cargo/bin"
    # Commands run by the model use this PATH (systemd's default one is minimal).
    echo "PATH=$SERVER_PATH"
    # Keep settings you added yourself (AGY_AT_HOME_HIDDEN, ALLOW_NETWORK, ...) when re-run.
    if [ -f "$CONF/server.env" ]; then
      grep -Ev '^[[:space:]]*(#|$)|^(PUBLIC_URL|PORT|STATE_DIR|ACCESS|WORKSPACE|PATH)=' "$CONF/server.env" || true
    fi
  } > "$ENV_TMP"
)
chmod 600 "$ENV_TMP"
mv -f "$ENV_TMP" "$CONF/server.env"

if [ "$OS" = Darwin ]; then
  # launchd agents: ~/Library/LaunchAgents/<label>.plist, output in ~/Library/Logs/agy-at-home/<label>.log.
  # launchd has no EnvironmentFile=, so the server reads server.env itself (AGY_AT_HOME_ENV_FILE).
  mkdir -p "$LOGS"
  chmod 700 "$LOGS"
  PLIST_TMP=""
  trap 'rm -f "$ENV_TMP" "$UNIT_TMP" "$TUNNEL_TMP" "$PLIST_TMP"' EXIT
  xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
  # write_agent <label> <env-file or ""> <program> [args...]
  write_agent() {
    local label="$1" envfile="$2" arg
    shift 2
    PLIST_TMP="$UNITS/.$label.plist.new.$$"
    {
      echo '<?xml version="1.0" encoding="UTF-8"?>'
      echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
      echo '<plist version="1.0">'
      echo '<dict>'
      echo "  <key>Label</key><string>$(xml "$label")</string>"
      echo '  <key>ProgramArguments</key>'
      echo '  <array>'
      for arg in "$@"; do
        echo "    <string>$(xml "$arg")</string>"
      done
      echo '  </array>'
      echo "  <key>WorkingDirectory</key><string>$(xml "$DIR")</string>"
      if [ -n "$envfile" ]; then
        echo "  <key>EnvironmentVariables</key><dict><key>AGY_AT_HOME_ENV_FILE</key><string>$(xml "$envfile")</string></dict>"
      fi
      echo '  <key>RunAtLoad</key><true/>'
      echo '  <key>KeepAlive</key><true/>'
      echo '  <key>ThrottleInterval</key><integer>5</integer>'
      echo '  <key>ProcessType</key><string>Interactive</string>'
      echo "  <key>StandardOutPath</key><string>$(xml "$LOGS/$label.log")</string>"
      echo "  <key>StandardErrorPath</key><string>$(xml "$LOGS/$label.log")</string>"
      echo '</dict>'
      echo '</plist>'
    } > "$PLIST_TMP"
    plutil -lint -s "$PLIST_TMP" >/dev/null
    mv -f "$PLIST_TMP" "$UNITS/$label.plist"
    PLIST_TMP=""
  }
  unload_agent() {
    launchctl bootout "$DOMAIN/$1" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
      launchctl print "$DOMAIN/$1" >/dev/null 2>&1 || return 0
      sleep 0.25
    done
  }
  # (Re)load an agent so launchd reads the new plist. The old log is kept as <label>.log.1, so
  # `agy-at-home setup` only sees what this start printed.
  load_agent() {
    unload_agent "$1"
    [ -f "$LOGS/$1.log" ] && mv -f "$LOGS/$1.log" "$LOGS/$1.log.1"
    launchctl enable "$DOMAIN/$1"
    launchctl bootstrap "$DOMAIN" "$UNITS/$1.plist"
  }

  write_agent agy-at-home-server "$CONF/server.env" /bin/bash "$DIR/serve.sh"
  AGENTS=(agy-at-home-server)
  if [ -n "$TUNNEL" ]; then
    write_agent agy-at-home-tunnel "" "$(command -v cloudflared)" --no-autoupdate tunnel --config "$(realpath "$TUNNEL")" run
    AGENTS+=(agy-at-home-tunnel)
  elif [ -n "$NGROK_DOMAIN" ]; then
    write_agent agy-at-home-tunnel "" "$(command -v ngrok)" http "--url=$NGROK_DOMAIN" "$PORT_VAL"
    AGENTS+=(agy-at-home-tunnel)
  elif [ "$NO_TUNNEL" -eq 1 ] && [ -f "$UNITS/agy-at-home-tunnel.plist" ]; then
    unload_agent agy-at-home-tunnel
    rm -f "$UNITS/agy-at-home-tunnel.plist"
  fi
  for a in "${AGENTS[@]}"; do
    load_agent "$a"
  done
else
  cat > "$UNIT_TMP" <<UNIT
[Unit]
Description=AGY at Home MCP server
After=network-online.target

[Service]
WorkingDirectory=$DIR
EnvironmentFile=$CONF/server.env
ExecStart=$DIR/serve.sh
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
  mv -f "$UNIT_TMP" "$UNITS/agy-at-home-server.service"

  ENABLE=(agy-at-home-server.service)
  if [ -n "$TUNNEL" ]; then
    cat > "$TUNNEL_TMP" <<UNIT
[Unit]
Description=cloudflared tunnel for AGY at Home
After=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$(command -v cloudflared) --no-autoupdate tunnel --config "$(realpath "$TUNNEL")" run
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
    mv -f "$TUNNEL_TMP" "$UNITS/agy-at-home-tunnel.service"
    ENABLE+=(agy-at-home-tunnel.service)
  elif [ -n "$NGROK_DOMAIN" ]; then
    cat > "$TUNNEL_TMP" <<UNIT
[Unit]
Description=ngrok tunnel for AGY at Home
After=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$(command -v ngrok) http --url=$NGROK_DOMAIN $PORT_VAL
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
    mv -f "$TUNNEL_TMP" "$UNITS/agy-at-home-tunnel.service"
    ENABLE+=(agy-at-home-tunnel.service)
  elif [ "$NO_TUNNEL" -eq 1 ] && [ -f "$UNITS/agy-at-home-tunnel.service" ]; then
    systemctl --user disable --now agy-at-home-tunnel.service 2>/dev/null || true
    rm -f "$UNITS/agy-at-home-tunnel.service"
  fi

  systemctl --user daemon-reload
  systemctl --user reset-failed "${ENABLE[@]}" 2>/dev/null || true
  systemctl --user enable --now "${ENABLE[@]}"
  systemctl --user restart "${ENABLE[@]}"
fi

for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ -s "$STATE_DIR/passphrase" ] && break
  sleep 1
done

echo
if [ "$OS" = Darwin ]; then
  for _ in 1 2 3 4 5 6 7 8 9 10; do   # bootstrap returns before the process has started
    launchctl print "$DOMAIN/agy-at-home-server" 2>/dev/null | grep -q '^	state = running$' && break
    sleep 1
  done
  if launchctl print "$DOMAIN/agy-at-home-server" 2>/dev/null | grep -q '^	state = running$'; then
    echo "service: active (launchd agent agy-at-home-server, log $LOGS/agy-at-home-server.log)"
  else
    echo "service: inactive (see $LOGS/agy-at-home-server.log)"
  fi
else
  echo "service: $(systemctl --user is-active agy-at-home-server.service || true)"
fi
echo "MCP URL: $URL/mcp"
if [ "${AGY_AT_HOME_AGENT:-}" = "1" ]; then
  echo "Passphrase: hidden (run 'agy-at-home server passphrase' in your own terminal to see it)"
elif [ -s "$STATE_DIR/passphrase" ]; then
  echo "Passphrase (asked once when you connect the app): $(cat "$STATE_DIR/passphrase")"
else
  echo "Passphrase: (not generated yet — check 'agy-at-home server logs')"
fi
echo "Config:  $CONF/server.env   (edit, then ./run.sh restart)"
if [ "$OS" = Darwin ]; then
  [ "${AGY_AT_HOME_SETUP:-}" = "1" ] || \
    echo "Tip: launchd runs the server while you are logged in. Keep the Mac awake (System Settings > Energy) to keep it reachable."
elif [ "${AGY_AT_HOME_SETUP:-}" != "1" ]; then
  CUR_USER="${USER:-$(id -un)}"
  loginctl show-user "$CUR_USER" -p Linger 2>/dev/null | grep -q yes || \
    echo "Tip: run 'sudo loginctl enable-linger $CUR_USER' so the services start at boot without a login."
fi
