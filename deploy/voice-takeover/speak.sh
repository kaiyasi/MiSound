#!/bin/sh
# Quote model text as JSON and preserve errors (stock tts_play.sh masks them).
set -e
. /usr/share/libubox/jshn.sh
text=${1:-}
[ -n "$text" ] || exit 0
audio=
previous=$(/usr/bin/mphelper mute_stat 2>/dev/null || true)
cleanup() {
    result=$?
    trap - EXIT INT TERM
    ubus -t 2 call pnshelper event_notify '{"src":3,"event":15}' >/dev/null 2>&1 || true
    case "$audio" in /tmp/tts/*) rm -f "$audio" ;; esac
    if [ "$previous" = 1 ]; then /usr/bin/mphelper play >/dev/null 2>&1 || true; fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
/usr/bin/mphelper pause >/dev/null 2>&1 || true
ubus -t 2 call pnshelper event_notify '{"src":3,"event":14}' >/dev/null
json_init
json_add_string text "$text"
json_add_int save 1
json_add_int play 0
payload=$(json_dump)
reply=$(ubus -t 25 call mibrain text_to_speech "$payload")
json_load "$reply"
json_get_var code code
[ "$code" = 0 ] || { echo 'TTS synthesis failed' >&2; exit 1; }
json_get_var info info
json_load "$info"
json_get_var audio path
case "$audio" in /tmp/tts/*) ;; *) echo 'Unexpected TTS audio path' >&2; exit 1 ;; esac
[ -s "$audio" ] || { echo 'TTS audio file missing' >&2; exit 1; }
/usr/bin/miplayer -f "$audio"
