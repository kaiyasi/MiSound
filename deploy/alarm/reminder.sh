#!/bin/sh
# Short reminder; it does not create, delete, or restart an alarm occurrence.
[ -x /data/open-xiaoai/speak.sh ] || exit 0
/data/open-xiaoai/speak.sh '鬧鐘提醒。說關掉就可以停止這次響鈴。' >/dev/null 2>&1
