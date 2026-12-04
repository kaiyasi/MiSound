#!/bin/sh
set -e
rm -f /data/open-xiaoai/enabled
exec /data/open-xiaoai/start-agent.sh stop
