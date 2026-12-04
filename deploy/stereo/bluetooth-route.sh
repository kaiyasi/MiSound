#!/bin/sh
set -e
base=/data/mipod/stereo
ram=/tmp/mipod-stereo
mode=${1:-apply}
case "$mode" in apply|restore) ;; *) exit 2;; esac
# Update only btplayer's procd instance. Keep mibt and mesh services running.
. /usr/share/libubox/jshn.sh
json_init
json_add_string name bluetooth
json_add_object instances
json_add_object instance1
json_add_array command
json_add_string '' /usr/bin/btplayer
json_add_string '' -S
json_close_array
json_add_array respawn
json_add_string '' 3600
json_add_string '' 5
json_add_string '' 5
json_close_array
json_add_object env
if [ "$mode" = apply ]; then
    mkdir -p "$ram"
    cat > "$ram/bluetooth-alsa.conf" <<'ALSA'
defaults.pcm.rate_converter "speexrate_medium"
pcm.null { type null }
pcm.!default {
 type plug
 slave { pcm mipod_bt_sink format S16_LE rate 44100 channels 2 }
}
pcm.mipod_bt_sink {
 type file
 slave.pcm "null"
 file "|/data/mipod/stereo/bt-audio.sh"
 format "raw"
}
ALSA
    json_add_string ALSA_CONFIG_PATH "$ram/bluetooth-alsa.conf"
fi
json_close_object
json_close_object
json_close_object
ubus call service add "$(json_dump)" >/dev/null
