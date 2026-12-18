#!/bin/sh
# Install AGY at Home (package, CLI, inbox) and optionally set up the MCP server.
#
#   ./install.sh
#       Installs root-owned into /usr/local/lib/agy-at-home and /usr/local/bin (uses sudo),
#       then offers to run guided setup (`agy-at-home setup`). Linux and macOS.
#   ./install.sh --yes    (or AGY_AT_HOME_YES=1 ./install.sh)
#       Non-interactive install: skips "Run setup now? [Y/n]" and does not start interactive setup.
#       With no TTY and no passwordless sudo, prints one command for the user and exits 10.
#   AGY_AT_HOME_NO_SKILL=1 ./install.sh
#       Don't install the agent skill in ~/.agents/skills/agy-at-home (installed by default).
#   PREFIX=~/.local ./install.sh
#       Installs into ~/.local/lib/agy-at-home and ~/.local/bin without sudo.
#   ./install.sh --server <public-url> [full|<folder>] [--tunnel <cloudflared.yml>]
#       Also runs server/install.sh with the given arguments.
#   AGY_AT_HOME_PYTHON=/path/to/python3 ./install.sh
#       Python 3.10+ for the CLI (default: /usr/bin/python3, or on macOS the first 3.10+ of
#       python.org's, Homebrew's and PATH's python3).
#
# Safe to interrupt (Ctrl+C) and re-run: files are staged next to the target and swapped in place.
set -e
cd "$(dirname "$0")"
REPO_DIR="$(pwd)"

usage() {
  sed -n '2,20p' "./$(basename "$0")" | sed 's/^# \{0,1\}//'
}

RUN_SERVER=0
YES="${AGY_AT_HOME_YES:-0}"
while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    -y|--yes)
      YES=1
      shift
      ;;
    --server)
      RUN_SERVER=1
      shift
      if [ "$#" -lt 1 ]; then
        echo "error: --server requires <public-url> [full|<folder>] [--tunnel <cloudflared.yml>]" >&2
        usage >&2
        exit 1
      fi
      break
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
    echo "error: don't run ./install.sh with sudo. Run it as $SUDO_USER: ./install.sh (it asks for your password itself)." >&2
  else
    echo "error: don't run ./install.sh as root. Log in as a normal user and run ./install.sh (it asks for your password itself)." >&2
  fi
  exit 2
fi

py_ok() { [ -x "$1" ] && "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; }
OS="$(uname -s)"
if [ -n "${AGY_AT_HOME_PYTHON:-}" ]; then
  PY="$AGY_AT_HOME_PYTHON"
elif [ "$OS" = Darwin ] && ! py_ok /usr/bin/python3; then
  # macOS ships Python 3.9 as /usr/bin/python3. Take a newer one: python.org's (root-owned) first,
  # then Homebrew's, then whatever python3 is on PATH. The launchers' #! line names it.
  PY=""
  for cand in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
              /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    if [ -n "$cand" ] && py_ok "$cand"; then
      PY="$cand"
      break
    fi
  done
  if [ -z "$PY" ]; then
    echo "AGY at Home needs Python 3.10 or newer; macOS's /usr/bin/python3 is $(/usr/bin/python3 --version 2>&1 | cut -d' ' -f2)." >&2
    echo "Install one (brew install python, or https://www.python.org/downloads/macos/), then run ./install.sh again." >&2
    exit 1
  fi
else
  PY=/usr/bin/python3
fi
if ! py_ok "$PY"; then
  echo "AGY at Home needs $PY version 3.10 or newer (found: $("$PY" --version 2>&1 || echo none))." >&2
  exit 1
fi
case "$PY" in
  *" "*) echo "error: the Python path can't contain spaces (it goes on the launchers' #! line): $PY" >&2; exit 1 ;;
esac

if [ "$OS" = Darwin ]; then
  # macOS privacy protection (TCC) keeps the background server out of these folders.
  lower_repo="$(printf '%s/' "$REPO_DIR" | tr '[:upper:]' '[:lower:]')"
  lower_home="$(cd "$HOME" && pwd -P | tr '[:upper:]' '[:lower:]')"
  for d in desktop documents downloads pictures movies music "library/mobile documents" library/cloudstorage; do
    case "$lower_repo" in
      "$lower_home/$d/"*)
        echo "error: $REPO_DIR is in a folder macOS keeps background services out of (Desktop, Documents," >&2
        echo "Downloads, iCloud Drive, ...), so the AGY at Home server could not run from it. Move the clone first:" >&2
        echo "  mv \"$REPO_DIR\" ~/agy-at-home && cd ~/agy-at-home && ./install.sh" >&2
        exit 1 ;;
    esac
  done
fi

if [ -z "${PREFIX:-}" ]; then
  PREFIX="/usr/local"
  USE_SUDO=1
else
  USE_SUDO=0
fi

LIB="$PREFIX/lib/agy-at-home"
BIN="$PREFIX/bin"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/agy-at-home"

SUDO=""
OWN=""
if [ "$USE_SUDO" -eq 1 ]; then
  # No terminal, or a coding agent (its shell may have a pseudo-terminal nobody types into):
  # never ask for a password; hand the user one command instead.
  if [ ! -t 0 ] || [ "${AGY_AT_HOME_AGENT:-}" = "1" ]; then
    if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
      SUDO="sudo -n"
    else
      QUOTED_DIR="'$(printf '%s' "$REPO_DIR" | sed "s/'/'\\\\''/g")'"
      echo "AGY-AT-HOME INSTALL: NEEDS SUDO"
      echo "Tell the user: run this command in your own terminal:"
      echo "cd $QUOTED_DIR && ./install.sh --yes"
      echo "Then continue with: agy-at-home setup --agent"
      exit 10
    fi
  else
    SUDO="sudo"
  fi
  OWN="-o root -g $(id -gn root)"   # group root on Linux, wheel on macOS
else
  echo "note: installing without sudo into $PREFIX."
  echo "      Root-owned install (the default) is safer: in full mode the model has no sudo"
  echo "      and cannot replace files under /usr/local that your editor and shell run."
fi

STAGE_PKG="$LIB/agy_at_home.new.$$"
OLD_PKG="$LIB/agy_at_home.old.$$"
STAGE_BIN_SUFFIX=".new.$$"
CONF_TMP=""

cleanup() {
  if [ -n "${STAGE_PKG:-}" ] && [ -e "$STAGE_PKG" ]; then
    $SUDO rm -rf "$STAGE_PKG" 2>/dev/null || true
  fi
  if [ -n "${OLD_PKG:-}" ] && [ -d "$OLD_PKG" ] && [ ! -d "$LIB/agy_at_home" ]; then
    $SUDO mv "$OLD_PKG" "$LIB/agy_at_home" 2>/dev/null || true
  fi
  for b in agy-at-home agy-at-home-inbox; do
    if [ -e "$BIN/$b$STAGE_BIN_SUFFIX" ]; then
      $SUDO rm -f "$BIN/$b$STAGE_BIN_SUFFIX" 2>/dev/null || true
    fi
  done
  if [ -n "${CONF_TMP:-}" ] && [ -e "$CONF_TMP" ]; then
    rm -f "$CONF_TMP" 2>/dev/null || true
  fi
  if [ -n "${LAUNCHER_TMP:-}" ] && [ -e "$LAUNCHER_TMP" ]; then
    rm -f "$LAUNCHER_TMP" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

$SUDO install -d $OWN -m 755 "$LIB" "$BIN"
$SUDO rm -rf "$STAGE_PKG"
$SUDO install -d $OWN -m 755 "$STAGE_PKG"

for f in agy_at_home/*.py; do
  $SUDO install $OWN -m 644 "$f" "$STAGE_PKG/$(basename "$f")"
done

if [ -d "$LIB/agy_at_home" ]; then
  $SUDO mv "$LIB/agy_at_home" "$OLD_PKG"
fi
$SUDO mv "$STAGE_PKG" "$LIB/agy_at_home"
if [ -d "$OLD_PKG" ]; then
  $SUDO rm -rf "$OLD_PKG"
fi

LAUNCHER_TMP=""
for f in bin/agy-at-home bin/agy-at-home-inbox; do
  base="$(basename "$f")"
  src="$f"
  if [ "$PY" != /usr/bin/python3 ]; then
    # Point the #! line at the Python found above (the files say #!/usr/bin/python3 -I).
    LAUNCHER_TMP="$(mktemp)"
    sed "1s|^#!/usr/bin/python3 -I\$|#!$PY -I|" "$f" > "$LAUNCHER_TMP"
    src="$LAUNCHER_TMP"
  fi
  $SUDO install $OWN -m 755 "$src" "$BIN/$base$STAGE_BIN_SUFFIX"
  $SUDO mv -f "$BIN/$base$STAGE_BIN_SUFFIX" "$BIN/$base"
  if [ -n "$LAUNCHER_TMP" ]; then
    rm -f "$LAUNCHER_TMP"
    LAUNCHER_TMP=""
  fi
done

echo "installed package in $LIB/agy_at_home"
echo "installed commands in $BIN (Python: $PY)"
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "note: $BIN is not on your PATH; use the full path or add it to PATH." ;;
esac

mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"
if [ ! -e "$CONF_DIR/config" ]; then
  CONF_TMP="$CONF_DIR/.config.new.$$"
  install -m 600 config.example "$CONF_TMP"
  mv -f "$CONF_TMP" "$CONF_DIR/config"
  CONF_TMP=""
  echo "created $CONF_DIR/config (every line is optional)"
fi

SERVER_DIR="$REPO_DIR/server"
if [ -d "$SERVER_DIR" ] && ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?AGY_AT_HOME_SERVER_DIR=' "$CONF_DIR/config" 2>/dev/null; then
  CONF_TMP="$CONF_DIR/.config.new.$$"
  (
    umask 077
    cat "$CONF_DIR/config" > "$CONF_TMP"
    printf '\nAGY_AT_HOME_SERVER_DIR=%s\n' "$SERVER_DIR" >> "$CONF_TMP"
  )
  chmod 600 "$CONF_TMP"
  mv -f "$CONF_TMP" "$CONF_DIR/config"
  CONF_TMP=""
fi

# Agent skill: ~/.agents/skills/agy-at-home/SKILL.md tells coding agents (opencode, Codex, ...)
# how to use and set up agy-at-home. Written as the user; a file we didn't write is left alone.
SKILL_SRC="$REPO_DIR/skills/agy-at-home/SKILL.md"
SKILLS_DIR="${AGY_AT_HOME_SKILLS_DIR:-$HOME/.agents/skills}"
SKILL_DST="$SKILLS_DIR/agy-at-home/SKILL.md"
SKILL_MARK="agy-at-home skill: installed by"
if [ -f "$SKILL_SRC" ] && [ "${AGY_AT_HOME_NO_SKILL:-}" != "1" ]; then
  if [ -L "$SKILLS_DIR/agy-at-home" ] || [ -L "$SKILL_DST" ]; then
    echo "note: $SKILL_DST is a symlink; left it alone."
  elif [ -e "$SKILL_DST" ] && ! grep -q "$SKILL_MARK" "$SKILL_DST" 2>/dev/null; then
    echo "note: $SKILL_DST was not written by AGY at Home; left it alone."
  elif mkdir -p "$SKILLS_DIR/agy-at-home" && install -m 644 "$SKILL_SRC" "$SKILL_DST"; then
    echo "installed agent skill in $SKILL_DST"
  else
    echo "note: could not install the agent skill in $SKILL_DST"
  fi
fi

if [ "$RUN_SERVER" -eq 1 ]; then
  echo
  ./server/install.sh "$@"
  echo
  if [ -x "$BIN/agy-at-home" ]; then
    "$BIN/agy-at-home" doctor || true
  fi
  echo
  echo "Register with an ACP client:  $BIN/agy-at-home config"
  exit 0
fi

SETUP_COMPLETE=0
if [ -f "$CONF_DIR/setup.json" ]; then
  if "$PY" - "$CONF_DIR/setup.json" <<'PYEOF'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
    done = set(data.get("done") or [])
    ok = bool(data.get("completed")) or "live_test" in done
except Exception:
    ok = False
sys.exit(0 if ok else 1)
PYEOF
  then
    SETUP_COMPLETE=1
  fi
fi

echo
if [ "$SETUP_COMPLETE" -eq 1 ]; then
  if [ -x "$BIN/agy-at-home" ]; then
    "$BIN/agy-at-home" doctor || true
  fi
  echo
  echo "Register with an ACP client:  $BIN/agy-at-home config"
elif [ "$YES" = "1" ]; then
  echo "Next: agy-at-home setup --agent"
elif [ -t 0 ] && [ -t 1 ] && [ -x "$BIN/agy-at-home" ]; then
  printf 'Run setup now? [Y/n] '
  if read -r ans; then
    case "$ans" in
      ""|y|Y|yes|YES|Yes)
        trap - EXIT INT TERM
        exec "$BIN/agy-at-home" setup
        ;;
    esac
  fi
  echo "Next: agy-at-home setup"
else
  echo "Next: agy-at-home setup"
fi
