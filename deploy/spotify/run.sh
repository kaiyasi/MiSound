#!/bin/sh
set -eu
umask 077
base=/data/mipod/spotify
mkdir -p "$base/state"
# Audio cache/downloads remain in RAM; only reusable login state is persistent.
mkdir -p /tmp/mipod-spotify
export TMPDIR=/tmp/mipod-spotify
exec >>/tmp/mipod-spotify-auth.log 2>&1
exec "$base/librespot" \
    --name MiPod \
    --backend subprocess \
    --device 'aplay -q -D default -t raw -f S16_LE -r 44100 -c 2' \
    --format S16 --bitrate 160 --volume-ctrl linear --initial-volume 30 \
    --system-cache "$base/state" \
    --disable-audio-cache --disable-discovery --enable-device-auth
