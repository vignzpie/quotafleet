#!/bin/sh
# usage-poller container entrypoint.
#   run (default)   poll every $POLL_INTERVAL seconds in the background (0 = never) and serve on $LISTEN
#   <anything else> passed to usage-poller, e.g. `docker compose run --rm usage-poller export --format csv`
set -eu

CONFIG="${USAGE_POLLER_CONFIG:-/config/config.toml}"
INTERVAL="${POLL_INTERVAL:-300}"

if [ ! -f "$CONFIG" ]; then
  echo "usage-poller: no config at $CONFIG. Mount one (see compose.yaml and docs/deploy.md)." >&2
  exit 2
fi

if [ "${1:-run}" != "run" ]; then
  exec usage-poller --config "$CONFIG" "$@"
fi

case "$INTERVAL" in
  ''|*[!0-9]*) echo "usage-poller: POLL_INTERVAL must be a number of seconds" >&2; exit 2 ;;
esac

if [ "$INTERVAL" -gt 0 ]; then
  (
    while :; do
      usage-poller --config "$CONFIG" poll || echo "usage-poller: poll failed (exit $?)" >&2
      sleep "$INTERVAL"
    done
  ) &
fi

exec usage-poller --config "$CONFIG" serve --listen "${LISTEN:-0.0.0.0:8787}"
