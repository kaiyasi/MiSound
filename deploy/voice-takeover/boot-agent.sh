#!/bin/sh
# Called after the existing SSH/network services have been registered.
if [ -f /data/open-xiaoai/enabled ] && [ -x /data/open-xiaoai/start-agent.sh ]; then
    /data/open-xiaoai/start-agent.sh start >>/tmp/xiaoai-agent-launcher.log 2>&1 &
fi
