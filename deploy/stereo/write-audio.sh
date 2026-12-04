#!/bin/sh
set -eu
[ -f /data/mipod/stereo/enabled ]
[ "$(cat /data/mipod/stereo/role)" = leader ]
[ -p /tmp/mipod-stereo/audio.fifo ]
if [ -f /data/mipod/stereo/bluetooth-enabled ]; then
    address=$(ip -4 addr show dev wlan0 | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -1)
    exec /data/mipod/stereo/audio-router send S "$address"
fi
exec cat > /tmp/mipod-stereo/audio.fifo
