#!/usr/bin/env bash
# Start the relay locally on 127.0.0.1:$PORT under `wrangler dev`, in the
# foreground. Prints READY on stdout once /v1/health answers.
#
# Env: PORT (required), RELAY_ADMIN_TOKEN, RELAY_DATA_DIR (required; all state
# lives here), RELAY_TTL_SECONDS (default 604800), RELAY_RENAME_GRACE_SECONDS
# (default 604800: how long a renamed fleet's old name stays an alias).
# Stop it by killing the whole process group.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

: "${PORT:?PORT is required}"
: "${RELAY_DATA_DIR:?RELAY_DATA_DIR is required}"
RELAY_TTL_SECONDS="${RELAY_TTL_SECONDS:-604800}"
RELAY_RENAME_GRACE_SECONDS="${RELAY_RENAME_GRACE_SECONDS:-604800}"
RELAY_ADMIN_TOKEN="${RELAY_ADMIN_TOKEN:-}"

mkdir -p "$RELAY_DATA_DIR"
DATA_DIR="$(cd "$RELAY_DATA_DIR" && pwd)"

if [ ! -x "$ROOT/node_modules/.bin/wrangler" ]; then
  npm ci --no-audit --no-fund >&2
fi

case "$RELAY_TTL_SECONDS" in
  ''|*[!0-9]*) echo "RELAY_TTL_SECONDS must be a positive integer" >&2; exit 2;;
esac
case "$RELAY_RENAME_GRACE_SECONDS" in
  ''|*[!0-9]*) echo "RELAY_RENAME_GRACE_SECONDS must be a non-negative integer" >&2; exit 2;;
esac

# The Worker only needs the admin token's SHA-256. Hash it from stdin (never
# argv) and hand the hex digest over in a 0600 env file inside the data dir, so
# the raw token is neither on disk nor subject to .env quoting rules.
ADMIN_SHA=""
if [ -n "$RELAY_ADMIN_TOKEN" ]; then
  ADMIN_SHA="$(printf '%s' "$RELAY_ADMIN_TOKEN" | node -e '
    const c = []; process.stdin.on("data", d => c.push(d)).on("end", () =>
      process.stdout.write(require("crypto").createHash("sha256").update(Buffer.concat(c)).digest("hex")));')"
fi
ENV_FILE="$DATA_DIR/relay-dev.env"
umask 077
: > "$ENV_FILE"
chmod 600 "$ENV_FILE"
printf 'RELAY_ADMIN_TOKEN_SHA256=%s\nRELAY_TTL_SECONDS=%s\nRELAY_RENAME_GRACE_SECONDS=%s\n' \
  "$ADMIN_SHA" "$RELAY_TTL_SECONDS" "$RELAY_RENAME_GRACE_SECONDS" > "$ENV_FILE"

# Local dev never touches a Cloudflare account: drop any account credentials the caller exported.
unset CLOUDFLARE_API_TOKEN CLOUDFLARE_API_KEY CLOUDFLARE_EMAIL CLOUDFLARE_ACCOUNT_ID
export WRANGLER_SEND_METRICS=false
export WRANGLER_LOG_PATH="$DATA_DIR/wrangler-logs"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-$DATA_DIR/xdg-config}"

# wrangler's own output goes to stderr so stdout carries only READY.
"$ROOT/node_modules/.bin/wrangler" dev \
  --config "$ROOT/relay/wrangler.toml" \
  --ip 127.0.0.1 \
  --port "$PORT" \
  --local \
  --persist-to "$DATA_DIR" \
  --env-file "$ENV_FILE" \
  --show-interactive-dev-session=false \
  --log-level warn \
  </dev/null 1>&2 &
WRANGLER_PID=$!

cleanup() {
  kill "$WRANGLER_PID" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 143' TERM INT HUP

for _ in $(seq 1 600); do
  if ! kill -0 "$WRANGLER_PID" 2>/dev/null; then
    echo "wrangler dev exited before becoming ready" >&2
    exit 1
  fi
  if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/v1/health" 2>/dev/null; then
    echo READY
    wait "$WRANGLER_PID"
    exit $?
  fi
  sleep 0.2
done
echo "relay did not become ready in time" >&2
exit 1
