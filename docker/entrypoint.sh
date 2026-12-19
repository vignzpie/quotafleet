#!/bin/sh
# quotafleet container entrypoint.
#   run (default)   poll every $POLL_INTERVAL seconds in the background (0 = never) and serve on $LISTEN
#   <anything else> passed to quotafleet, e.g. `docker compose run --rm quotafleet export --format csv`
set -eu

CONFIG="${QUOTAFLEET_CONFIG:-/config/config.toml}"
INTERVAL="${POLL_INTERVAL:-300}"

if [ ! -f "$CONFIG" ]; then
  echo "quotafleet: no config at $CONFIG. Mount one (see compose.yaml and docs/deploy.md)." >&2
  exit 2
fi

if [ "${1:-run}" != "run" ]; then
  exec quotafleet --config "$CONFIG" "$@"
fi

case "$INTERVAL" in
  ''|*[!0-9]*) echo "quotafleet: POLL_INTERVAL must be a number of seconds" >&2; exit 2 ;;
esac

if [ "$INTERVAL" -gt 0 ]; then
  (
    while :; do
      quotafleet --config "$CONFIG" poll || echo "quotafleet: poll failed (exit $?)" >&2
      sleep "$INTERVAL"
    done
  ) &
fi

exec quotafleet --config "$CONFIG" serve --listen "${LISTEN:-0.0.0.0:8787}"
