#!/bin/sh
# Repair the specific invalid Spotify session left behind by a long network outage.
umask 077
FIRST_BAD=/tmp/mipod-spotify-session-invalid-since
LAST_RESTART=/tmp/mipod-spotify-session-last-restart
LOG=/tmp/mipod-spotify-recovery.log
COOLDOWN=900
paired() { [ -s /data/mipod/spotify/state/credentials.json ]; }
spotify_status() { curl -s --connect-timeout 2 --max-time 4 -H 'Content-Type: application/json' -d '{"action":"status"}' http://127.0.0.1:12010/control; }
player_running() { pidof librespot >/dev/null 2>&1; }
spotify_online() {
    code=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 3 --max-time 5 'https://apresolve.spotify.com/?type=accesspoint') || return 1
    [ "$code" = 200 ]
}
restart_player() { /data/mipod/spotify/spotify-service restart; }
read_number() { value=$(cat "$1" 2>/dev/null); case "$value" in ''|*[!0-9]*) return 1 ;; *) printf '%s\n' "$value" ;; esac; }
recovery_step() {
    now=$1
    paired || return 0
    if ! player_running; then
        reason=missing_player_after_network
    else
        reason=invalid_session_after_network
        status=$(spotify_status) || return 0
    # Login-required and track errors must never generate automatic pairing prompts.
    if ! printf '%s' "$status" | grep -q 'Spotify 連線中斷'; then
        [ ! -f "$FIRST_BAD" ] || rm -f "$FIRST_BAD"
        return 0
    fi
    fi
    if first=$(read_number "$FIRST_BAD"); then
        [ "$now" -ge "$first" ] || { printf '%s\n' "$now" > "$FIRST_BAD"; return 0; }
        [ $((now - first)) -ge 30 ] || return 0
    else
        printf '%s\n' "$now" > "$FIRST_BAD"
        return 0
    fi
    if previous=$(read_number "$LAST_RESTART"); then
        [ "$now" -lt "$previous" ] || [ $((now - previous)) -ge "$COOLDOWN" ] || return 0
    fi
    spotify_online || return 0
    printf '%s\n' "$now" > "$LAST_RESTART"
    if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 32768 ]; then mv -f "$LOG" "$LOG.1"; fi
    printf '%s uptime=%s action=restart reason=%s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$now" "$reason" >> "$LOG"
    restart_player
}
case "${1:-}" in
    --library-only) : ;;
    '') read -r up rest < /proc/uptime; recovery_step "${up%%.*}" ;;
    *) exit 2 ;;
esac
