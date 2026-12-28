#!/bin/sh
# Exercise the shipped deadline loop without sleeping or reading a live device.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
SELF_DIR="$here/../root/usr/share/traffic"
src=${COLLECTOR_SRC:-$SELF_DIR/collector.sh}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export TRAFFIC_PROC_UPTIME="$tmp/up"
STATE_DIR=$tmp
sed -n '/^        tick=0$/,/^        done$/p' "$src" > "$tmp/loop"
grep -q 'wait_s=' "$tmp/loop"
echo ":" >> "$tmp/loop"
awk '/1 s peak tracker/{f=1} /throughput series/{f=0} f' "$src" > "$tmp/functions"
. "$tmp/functions"
fail=0
check() {
    if [ "$2" = "$3" ]; then echo "PASS $1 $3"
    else echo "FAIL $1 expected=$2 got=$3"; fail=1; fi
}
date() { echo "$wall"; }
wall=1700000000
echo '4500000.00 0' > "$tmp/up"
PEAK_D=0; PEAK_U=0; PEAK_N=0
sample() {
    printf '{"at":%s,"monotonic_ms":%s,"ready":1,"bps_down":%s,"bps_up":13}\n' "$1" "$2" "$3" > "$tmp/live.json"
    peak_read
}
sample 1700003600 4499995001 42
check 'wall back, age 4999 ms' 1 "$PEAK_N"
sample 1699996400 4500000000 51
check 'wall forward, current sample' 2 "$PEAK_N"
sample 1700000000 4499995000 500
sample 1700000000 4500000001 700
sample 1700000000 4500000000 900
sample 1700000000 4499999999 850
check 'expiry, future, duplicate, reordered' '2 51' "$PEAK_N $PEAK_D"
echo 'bad' > "$tmp/up"
sample 1700000000 4500001000 901
check 'invalid boot clock' '2 51' "$PEAK_N $PEAK_D"
CFG_INTERVAL=1
sleep() { slept=$1; }
peak_read() { wall=$after; echo "$uptime 0" > "$tmp/up"; }
probe() {
    wall=1700000000; after=$1; uptime=$2; slept=0
    echo '100.25 0' > "$tmp/up"
    . "$tmp/loop"
    check "wall=$after uptime=$uptime" "$3" "$slept"
}
probe 1699996400 100.26 1
probe 1700003600 100.26 1
probe 1700000000 101.26 0
probe 1700000000 50.00 1
probe 1700000000 bad 1
exit "$fail"
