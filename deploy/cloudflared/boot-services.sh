#!/bin/sh
# Invoked by the stock S65debug_hq_skwifi hook. Keep secrets in separate files.
umask 077
chmod 700 /data/debug_skwifi_hq.sh
BASE=/data/mipod
# A cold boot can reset the clock and break TLS before network time is available.
if [ -r "$BASE/clock-floor" ]; then
    floor=$(cat "$BASE/clock-floor")
    case "$floor" in ''|*[!0-9]*) exit 1 ;; esac
    now=$(date +%s)
    if [ "$now" -lt "$floor" ]; then
        date -u -s "@$floor" >/dev/null || exit 1
    fi
fi
if "$BASE/start-services.sh" > /tmp/mipod-startup.log 2>&1; then
    touch /tmp/mipod-startup.ok
else
    exit 1
fi
