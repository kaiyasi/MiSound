#!/bin/sh
set -eu
umask 077
base=/data/mipod/stereo
ram=/tmp/mipod-stereo
mkdir -p "$ram"
mkdir "$ram/lock" 2>/dev/null || exit 0
server_pid= client_pid= router_pid=
cleanup() {
    [ ! -f "$base/bluetooth-enabled" ] || "$base/bluetooth-route.sh" restore >/dev/null 2>&1 || :
    [ -z "$router_pid" ] || kill "$router_pid" 2>/dev/null || :
    [ -z "$client_pid" ] || kill "$client_pid" 2>/dev/null || :
    [ -z "$server_pid" ] || kill "$server_pid" 2>/dev/null || :
    wait 2>/dev/null || :
    rmdir "$ram/lock" 2>/dev/null || :
}
trap cleanup EXIT
trap 'exit 0' INT TERM HUP
[ -f "$base/enabled" ] || exit 0
role=$(cat "$base/role")
case "$role" in leader|follower) ;; *) exit 2;; esac
channel=$(cat "$base/channel")
case "$channel" in 0|1) ;; *) exit 2;; esac
cat > "$ram/alsa.conf" <<ALSA
</usr/share/alsa/alsa.conf>
pcm.mipod_stereo {
 type route
 slave.pcm "default"
 slave.channels 2
 ttable.$channel.0 1
 ttable.$channel.1 1
 hint { show on description "MiPod stereo channel" }
}
ALSA
if [ "$role" = leader ]; then
    [ -p "$ram/audio.fifo" ] || mkfifo "$ram/audio.fifo"
    while :; do
        address=$(ip -4 addr show dev wlan0 | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -1)
        [ -z "$address" ] || break
        sleep 5
    done
    mkdir -p "$ram/state"
    cat > "$ram/server.conf" <<CONF
[server]
datadir=$ram/state
threads=1
[http]
enabled=false
[tcp-control]
bind_to_address=127.0.0.1
[tcp-streaming]
bind_to_address=$address
[stream]
source=pipe://$ram/audio.fifo?name=MiPod&mode=read
sampleformat=44100:16:2
codec=pcm
buffer=500
plugin_dir=$base
sandbox_dir=/bin
CONF
    "$base/snapserver" -c "$ram/server.conf" > "$ram/server.log" 2>&1 &
    server_pid=$!
    sleep 2
    kill -0 "$server_pid"
    if [ -f "$base/bluetooth-enabled" ]; then
        "$base/audio-router" serve "$address" "$ram/audio.fifo" "$ram/active-source" > "$ram/router.log" 2>&1 &
        router_pid=$!
    fi
else
    address=$(cat "$base/server-address")
fi
if [ -f "$base/bluetooth-enabled" ]; then
    "$base/bluetooth-route.sh" apply
fi
last_source=
case "$address" in ''|*[!0-9.]*) exit 2;; esac
ALSA_CONFIG_PATH="$ram/alsa.conf" "$base/snapclient" --hostID "mipod-$role" --mixer software --soundcard mipod_stereo "tcp://$address:1704" > "$ram/client.log" 2>&1 &
client_pid=$!
while kill -0 "$client_pid" 2>/dev/null; do
    if [ "$role" = leader ]; then
        kill -0 "$server_pid" 2>/dev/null || exit 1
        current=$(ip -4 addr show dev wlan0 | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -1)
        [ "$current" = "$address" ] || exit 1
    fi
    if [ -n "$router_pid" ]; then
        kill -0 "$router_pid" 2>/dev/null || exit 1
        source=$(cat "$ram/active-source" 2>/dev/null || :)
        if [ "$source" = B ] && [ "$last_source" != B ]; then
            curl -s --max-time 3 -H 'Content-Type: application/json' -d '{"action":"pause"}' http://127.0.0.1:12010/control >/dev/null 2>&1 || :
        fi
        last_source=$source
    fi
    sleep 1
done
exit 1
