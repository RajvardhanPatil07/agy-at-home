#!/usr/bin/env bash
# Started by the systemd unit or launchd agent (see install.sh). Needs PUBLIC_URL, the https URL
# your tunnel serves. Under launchd it is in the file AGY_AT_HOME_ENV_FILE names, which server.py reads.
cd "$(dirname "$0")"
[ -n "${AGY_AT_HOME_ENV_FILE:-}" ] || : "${PUBLIC_URL:?set PUBLIC_URL, for example https://mcp.example.com}"
exec "$PWD/.venv/bin/python" server.py
