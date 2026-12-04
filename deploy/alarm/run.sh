#!/bin/sh
umask 077
exec >> /tmp/mipod-alarm.log 2>&1
exec /data/mipod/alarm/mipod-alarm /data/mipod/alarm/state.json
