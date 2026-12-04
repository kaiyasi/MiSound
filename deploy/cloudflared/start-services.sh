#!/bin/sh
# Register services with the speaker's existing procd. No token contents in arguments.
set -e
BASE=/data/mipod
. /usr/share/libubox/jshn.sh
register() {
    service_name=$1
    shift
    json_init
    json_add_string name "$service_name"
    json_add_object instances
    json_add_object main
    json_add_array command
    for arg in "$@"; do json_add_string '' "$arg"; done
    json_close_array
    json_add_array respawn
    json_add_string '' 3600
    json_add_string '' 5
    json_add_string '' 0
    json_close_array
    json_add_boolean stdout 1
    json_add_boolean stderr 1
    json_close_object
    json_close_object
    ubus call service set "$(json_dump)"
}
[ -r "$BASE/cloudflared/tunnel.token" ]
[ -r "$BASE/portal-start.txt" ]
[ -s "$BASE/ssh/host_rsa" ]
# The root filesystem is read-only; restore the runtime key-file mount if needed.
if ! grep -q ' /etc/dropbear/authorized_keys ' /proc/mounts; then
    mount --bind "$BASE/ssh/authorized_keys" /etc/dropbear/authorized_keys
fi
register mipod-ssh /usr/sbin/dropbear -F -E -s -g -p 127.0.0.1:22 \
    -r "$BASE/ssh/host_rsa" -P /tmp/mipod-ssh.pid -K 30
# Optional: register a captive-portal helper here if your network needs one.
register mipod-cloudflared "$BASE/cloudflared/cloudflared" tunnel --no-autoupdate \
    --protocol http2 --edge-ip-version 4 --metrics 127.0.0.1:20241 \
    --logfile /tmp/mipod-cloudflared.log \
    run --token-file "$BASE/cloudflared/tunnel.token"

# The recovery worker must start before voice boot waits for network readiness.
if [ -x "$BASE/wifi-guard/mipod-wifi-guard" ]; then
    "$BASE/wifi-guard/mipod-wifi-guard" start || logger -t mipod-wifi-guard 'service start failed'
fi
