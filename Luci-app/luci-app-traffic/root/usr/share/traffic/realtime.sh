#!/bin/sh
# A separate procd instance keeps sampling independent of DNS work. OpenWrt
# defaults to BusyBox FLOAT_DURATION=n: fractional sleep fails instead of
# waiting. Use integer seconds and let live.sh measure the actual interval.
SELF_DIR=${SELF_DIR:-/usr/share/traffic}
STATE_DIR=${STATE_DIR:-/tmp/traffic}
export TRAFFIC_LIVE_WAN_ONLY=1

while :; do
	if [ -r "$SELF_DIR/live-watch.sh" ] && . "$SELF_DIR/live-watch.sh" && live_watched; then
		/bin/sh "$SELF_DIR/live.sh"
		# No catch-up burst: the next measurement uses its actual elapsed time.
		sleep 1 || exit 1
	else
		# Do not parse live.sh, spawn awk or write history with no viewer.
		sleep 2 || exit 1
	fi
done
