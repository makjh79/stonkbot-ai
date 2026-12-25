#!/bin/sh
# Run the supplied command only if today is a US equity trading day.
# Used by cron so weekday-scheduled jobs skip holidays like Christmas.
# Handles leading KEY=VALUE environment assignments (e.g. PYTHONDONTWRITEBYTECODE=1)
# before the actual command.
cd /opt/stonk-ai || exit 1
if ! python3 -c "import sys, market_calendar; sys.exit(0 if market_calendar.is_trading_day() else 1)"; then
    echo "$(date -Iseconds) Holiday skip: $*" >&2
    exit 0
fi
# Export any leading KEY=VALUE assignments, then exec the real command.
while [ $# -gt 0 ]; do
    case "$1" in
        *=*)
            key="${1%%=*}"
            val="${1#*=}"
            export "$key=$val"
            shift
            ;;
        *)
            break
            ;;
    esac
done
exec "$@"
