#!/bin/sh
set -e
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ASSETS="$HERE/../client-patch/assets"
exec ssh -F /dev/null \
    -i "$ASSETS/ssh/mipod_rsa" \
    -o "ProxyCommand=\"$ASSETS/bin/cloudflared\" access ssh --hostname %h" \
    -o HostKeyAlias=mipod-speaker-2 \
    -o "UserKnownHostsFile=$ASSETS/ssh/known_hosts-speaker-2" \
    -o StrictHostKeyChecking=yes \
    -o HostKeyAlgorithms=+ssh-rsa \
    -o PubkeyAcceptedAlgorithms=+ssh-rsa \
    -o IdentitiesOnly=yes \
    -o ServerAliveInterval=30 \
    -o ConnectTimeout=15 \
    root@"${MISOUND_POD2_HOST:-pod-2.example.com}" "$@"
