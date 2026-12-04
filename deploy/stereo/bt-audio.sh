#!/bin/sh
set -eu
base=/data/mipod/stereo
[ -f "$base/enabled" ]
if [ "$(cat "$base/role")" = leader ]; then
    address=$(ip -4 addr show dev wlan0 | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -1)
else
    address=$(cat "$base/server-address")
fi
exec "$base/audio-router" send B "$address"
