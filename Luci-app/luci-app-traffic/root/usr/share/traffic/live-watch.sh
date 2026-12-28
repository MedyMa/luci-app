# SPDX-License-Identifier: Apache-2.0
# Shared by getLive, realtime, the WAN sampler and collect_npu. All ages
# use milliseconds since boot. Never interpret a legacy epoch as uptime.
live_clock() {
	local raw rest sec frac
	read -r raw rest < "${TRAFFIC_PROC_UPTIME:-/proc/uptime}" || return 1
	case "$raw" in ''|*[!0-9.]*|.*|*.|*.*.*) return 1 ;; esac
	sec=${raw%%.*}
	case "$sec" in 0[0-9]*) return 1 ;; esac
	[ "${#sec}" -le 12 ] || return 1
	frac=000
	[ "$raw" = "$sec" ] || frac=${raw#*.}000
	frac=${frac%"${frac#???}"}
	live_ms=$((sec * 1000 + 1$frac - 1000))
}

live_boot() {
	read -r live_id < "${TRAFFIC_BOOT_ID:-/proc/sys/kernel/random/boot_id}" || return 1
	case "$live_id" in *[!a-f0-9-]*) return 1 ;; esac
	[ "${#live_id}" = 36 ]
}

live_touch() {
	local tmp="$STATE_DIR/live.watch.$$"
	live_clock && live_boot || return 1
	printf 'v2 %s %s\n' "$live_id" "$live_ms" > "$tmp" &&
		mv -f "$tmp" "$STATE_DIR/live.watch" || { rm -f "$tmp"; return 1; }
}

live_watched() {
	local version id seen extra ttl="${LIVE_WATCH_AGE:-60}"
	[ -r "$STATE_DIR/live.watch" ] &&
		read -r version id seen extra < "$STATE_DIR/live.watch" || return 1
	[ "$version" = v2 ] && [ -z "$extra" ] || return 1
	case "$seen" in ''|*[!0-9]*|0[0-9]*) return 1 ;; esac
	case "$ttl" in ''|*[!0-9]*|0[0-9]*) return 1 ;; esac
	[ "${#seen}" -le 15 ] && [ "${#ttl}" -le 6 ] &&
		live_boot && [ "$id" = "$live_id" ] && live_clock &&
		[ "$live_ms" -ge "$seen" ] && [ $((live_ms - seen)) -le $((ttl * 1000)) ]
}
