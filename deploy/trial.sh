#!/usr/bin/env bash
# Try the web app with colleagues from your own PC: starts it and opens a temporary
# public HTTPS address (a Cloudflare "quick tunnel", no account needed). Ctrl+C stops both.
set -euo pipefail
cd "$(dirname "$0")/.."
conf="${XDG_CONFIG_HOME:-$HOME/.config}/pdftranslate/web.env"
port=8000
command -v cloudflared >/dev/null || { echo "Install cloudflared first: https://github.com/cloudflare/cloudflared/releases"; exit 1; }
if [ ! -e "$conf" ]; then
    mkdir -p "$(dirname "$conf")"
    (umask 077; printf 'PDFTRANSLATE_PASSWORD=%s\n# With a key, Gemini translates. Without one, the model running on this PC does.\nGEMINI_API_KEY=\n' \
        "$(.venv/bin/python -c 'import secrets; print("-".join(secrets.token_hex(2) for _ in range(5)))')" > "$conf")
fi
set -a; . "$conf"; set +a
if [ -z "${GEMINI_API_KEY:-}" ] && [ -z "${PDFTRANSLATE_PROVIDER:-}" ]; then
    export PDFTRANSLATE_PROVIDER=local PDFTRANSLATE_SERVER="${PDFTRANSLATE_SERVER:-http://127.0.0.1:8080}"
    curl -sf -m 3 "$PDFTRANSLATE_SERVER/v1/models" >/dev/null ||
        echo "Note: no model is running at $PDFTRANSLATE_SERVER. Start it (dofit run ...), or put a Gemini key in $conf."
fi
export PDFTRANSLATE_HTTPS=1
if curl -s -m 2 -o /dev/null "http://127.0.0.1:$port/"; then echo "Port $port is already in use."; exit 1; fi
log=$(mktemp)
trap 'trap - EXIT INT TERM; kill $(jobs -p) 2>/dev/null || true; wait 2>/dev/null || true; rm -f "$log"; echo; echo "Stopped. The address no longer works."' EXIT
trap 'exit 0' INT TERM
.venv/bin/pdftranslate web --port $port &
app=$!
until curl -sf -m 2 "http://127.0.0.1:$port/health" >/dev/null; do kill -0 $app 2>/dev/null || exit 1; sleep 0.5; done
# the tunnel gets neither the password nor the key
env -u PDFTRANSLATE_PASSWORD -u GEMINI_API_KEY -u OPENROUTER_API_KEY \
    cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:$port" > "$log" 2>&1 &
tunnel=$!
for _ in $(seq 60); do
    url=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" | grep -v '//api\.' | head -1 || true)
    [ -n "$url" ] && break
    kill -0 $tunnel 2>/dev/null || break
    sleep 1
done
[ -n "${url:-}" ] || { echo "The tunnel did not start:"; tail -5 "$log"; exit 1; }
echo "Waiting for the address to work ..."
# Ask public DNS first: opening the address too early makes this network remember "not found".
for _ in $(seq 45); do
    curl -s -m 5 -H 'accept: application/dns-json' "https://cloudflare-dns.com/dns-query?name=${url#https://}&type=A" |
        grep -qE '"data":"[0-9]+(\.[0-9]+){3}"' && break
    sleep 2
done
echo
echo "Address for your colleagues:  $url"
echo "The team password is in:      $conf"
echo "Keep this window open and the PC awake. Ctrl+C stops the sharing."
wait -n $app $tunnel || true
