#!/usr/bin/env bash
# AGY at Home server control. Usage: ./run.sh status|start|restart|stop|logs|passphrase [new]
# Config (access mode, folder, network) lives in ~/.config/agy-at-home/server.env
cd "$(dirname "$0")"
ENVF="${XDG_CONFIG_HOME:-$HOME/.config}/agy-at-home/server.env"
conf() { grep -m1 "^$1=" "$ENVF" 2>/dev/null | cut -d= -f2-; }
STATE_DIR="$(conf STATE_DIR)"
STATE_DIR="${STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/agy-at-home}"
STATE_DIR="${STATE_DIR/#\~/$HOME}"

if [ "$(uname -s)" = Darwin ]; then
  # launchd agents (see install.sh): ~/Library/LaunchAgents/<label>.plist, logs in ~/Library/Logs/agy-at-home
  AGENTS_DIR="$HOME/Library/LaunchAgents"
  LOGS="$HOME/Library/Logs/agy-at-home"
  DOMAIN="gui/$(id -u)"
  launchctl print "$DOMAIN" >/dev/null 2>&1 || DOMAIN="user/$(id -u)"
  UNITS=(agy-at-home-server)
  [ -f "$AGENTS_DIR/agy-at-home-tunnel.plist" ] && UNITS+=(agy-at-home-tunnel)
  loaded() { launchctl print "$DOMAIN/$1" >/dev/null 2>&1; }
  svc_start() {
    for u in "$@"; do
      launchctl enable "$DOMAIN/$u"
      loaded "$u" || launchctl bootstrap "$DOMAIN" "$AGENTS_DIR/$u.plist"
      launchctl kickstart "$DOMAIN/$u"
    done
  }
  svc_restart() {
    for u in "$@"; do
      if loaded "$u"; then launchctl kickstart -k "$DOMAIN/$u"; else svc_start "$u"; fi
    done
  }
  svc_stop() {
    for u in "$@"; do
      launchctl bootout "$DOMAIN/$u" 2>/dev/null
      launchctl disable "$DOMAIN/$u"
    done
  }
  svc_logs() { for u in "${UNITS[@]}"; do tail -n 60 "$LOGS/$u.log"; done; }
  svc_state() {
    if launchctl print "$DOMAIN/$1" 2>/dev/null | grep -q '^	state = running$'; then echo active; else echo inactive; fi
  }
else
  UNITS=(agy-at-home-server.service)
  systemctl --user cat agy-at-home-tunnel.service >/dev/null 2>&1 && UNITS+=(agy-at-home-tunnel.service)
  svc_start() { systemctl --user enable --now "$@"; }
  svc_restart() { systemctl --user daemon-reload; systemctl --user restart "$@"; }
  svc_stop() { systemctl --user disable --now "$@"; }
  svc_logs() { journalctl --user $(printf -- '-u %s ' "${UNITS[@]}") -n 60 --no-pager; }
  svc_state() { systemctl --user is-active "$1"; }
fi

case "${1:-status}" in
  start) svc_start "${UNITS[@]}" ;;
  restart) svc_restart "${UNITS[@]}" ;;
  stop) svc_stop "${UNITS[@]}" ;;
  logs) svc_logs; exit ;;
  passphrase)
    if [ -n "${2:-}" ]; then
      mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
      tmp="$STATE_DIR/.passphrase.new.$$"
      ( umask 077; printf '%s' "$2" > "$tmp" )
      chmod 600 "$tmp"
      mv -f "$tmp" "$STATE_DIR/passphrase"
      svc_restart "${UNITS[0]}"
    else
      cat "$STATE_DIR/passphrase"; echo; exit
    fi ;;
esac
sleep 2
for u in "${UNITS[@]}"; do echo "$u: $(svc_state "$u")"; done
echo "MCP URL: $(conf PUBLIC_URL)/mcp"
PORT_VAL="$(conf PORT)"
curl -s --noproxy '*' --max-time 3 "http://127.0.0.1:${PORT_VAL:-8791}/health"; echo
