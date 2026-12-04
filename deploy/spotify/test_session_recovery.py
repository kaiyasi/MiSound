"""Exercise the recovery policy without credentials, network, or real services."""
import subprocess,os,tempfile
from pathlib import Path
script=Path(__file__).with_name('recover-session.sh').resolve()
harness=r'''
set -- --library-only
. "$RECOVERY_SOURCE"
FIRST_BAD="$TEST_DIR/first"
LAST_RESTART="$TEST_DIR/last"
LOG="$TEST_DIR/log"
calls=0
paired() { return 0; }
player_running() { return "$running"; }
spotify_status() { printf '%s' "$fixture"; }
spotify_online() { return "$online"; }
restart_player() { calls=$((calls+1)); }
running=0; online=0; fixture='{"playing":false,"paused":true}'
recovery_step 100; [ "$calls" = 0 ] || exit 11
fixture='{"error":"Spotify 連線中斷，請稍後再試"}'
recovery_step 200; recovery_step 229; [ "$calls" = 0 ] || exit 12
recovery_step 230; [ "$calls" = 1 ] || exit 13
recovery_step 500; [ "$calls" = 1 ] || exit 14
online=1; recovery_step 1200; [ "$calls" = 1 ] || exit 15
online=0; recovery_step 1201; [ "$calls" = 2 ] || exit 16
fixture='{"error":"Spotify 尚未登入"}'; recovery_step 2400
[ "$calls" = 2 ] && [ ! -f "$FIRST_BAD" ] || exit 17
fixture='{"playing":false,"error":"Spotify track unavailable"}'; recovery_step 2500
[ "$calls" = 2 ] || exit 18
fixture='{"error":"Spotify 連線中斷，請稍後再試"}'; recovery_step 2600
fixture='{"playing":true}'; recovery_step 2610
[ ! -f "$FIRST_BAD" ] && [ "$calls" = 2 ] || exit 19
running=1; recovery_step 4000; recovery_step 4030
[ "$calls" = 3 ] || exit 20
grep -q "reason=missing_player_after_network" "$LOG" || exit 21
echo 'PASS missing-player recovery and invalid-session confirmation, restart cooldown, network check, login/track error protection and recovery reset'
'''
with tempfile.TemporaryDirectory() as d:
 r=subprocess.run(['sh'],input=harness,text=True,capture_output=True,env={**os.environ,'RECOVERY_SOURCE':str(script),'TEST_DIR':d})
 print(r.stdout,end='');print(r.stderr,end='')
 if r.returncode:raise SystemExit(f'Recovery test failed: {r.returncode}')
