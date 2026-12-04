#!/bin/sh
# Local-only repeated tone. No capture device or network is used.
umask 077
child=
stop_output() {
    # Do not acknowledge shutdown until the output child has been reaped.
    # The fallback has no fade-out contract; SIGKILL also handles a stuck aplay.
    trap '' TERM INT
    if [ -n "$child" ]; then
        kill -KILL "$child" 2>/dev/null || :
        wait "$child" 2>/dev/null || :
        child=
    fi
    exit 0
}
trap stop_output TERM INT
while :; do
    aplay -q -D default /data/mipod/alarm/fallback.wav &
    child=$!
    wait "$child"
    child=
    sleep 1 &
    child=$!
    wait "$child"
done
