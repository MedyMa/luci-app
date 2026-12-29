#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Read-back and legacy save-only adapter. Timed changes use vlan_apply.py.
. /lib/functions.sh
. /usr/share/libubox/jshn.sh
umask 077

failure() {
	json_init
	json_add_string error "$1"
	[ -z "$2" ] || json_add_string detail "$2"
	json_dump
	exit 0
}

revision() {
	# A new DHCP or firewall reference also invalidates a pending removal.
	sha256sum /etc/config/network /etc/config/vlan_bridge /etc/config/wireless \
		/etc/config/dhcp /etc/config/firewall 2>/dev/null | sha256sum | cut -d ' ' -f 1
}

# Existing manually created 802.1Q bridges are suggestions only. Never
# auto-select a management network, and never choose between two matches.
find_device() {
	local name kind ports
	config_get kind "$1" type
	config_get name "$1" name
	config_get ports "$1" ports
	[ "$kind" = bridge ] && [ "$ports" = "br-wan.$vid" ] || return 0
	case "$name" in ''|br-wan|br-lan|*[!a-zA-Z0-9_-]*) return 0 ;; esac
	found=$((found + 1))
	candidate=$name
}

find_network() {
	local device proto
	config_get device "$1" device
	config_get proto "$1" proto
	[ "$device" = "$candidate" ] && [ "$proto" = none ] || return 0
	case "$1" in lan|wan|wan6|loopback|*[!a-zA-Z0-9_]*) return 0 ;; esac
	matches=$((matches + 1))
	logical=$1
}

# The generator saves without reloading. A previous policy can therefore
# still be running on the very same ifindex and VID.
policy_matches() {
	local net br id index mode gw peer mark ipv6 prefix
	read -r net br id index mode gw peer mark ipv6 prefix || return 1
	[ "$net $br $id $index" = "$network $bridge $vid $current" ] || return 1
	case "$policy:$filtering:$proxy" in
		0:0:0) [ "$mode" = direct ] && [ -z "$peer$mark$ipv6$prefix" ] && { [ -z "$gw" ] || [ "$gw" = "$gateway" ]; } ;;
		0:1:0) [ "$mode" = bridge ] && [ -z "$gw$peer$mark$ipv6$prefix" ] ;;
		1:1:0|1:1:1)
			case "$ipv6:$prefix" in 0:-|1:[23]*:*/64) ;; *) return 1 ;; esac
			[ "$gw" = "$gateway" ] && [ "$ipv6" = "$proxy" ] &&
			[ -n "$peer" ] && [ -n "$mark" ] &&
			[ "$mode" = "$(cat "/sys/class/net/$bridge/address" 2>/dev/null)" ] ;;
		*) return 1 ;;
	esac
}

status() {
	local network bridge vid gateway passwall enabled found=0 candidate matches=0 logical
	local live tag idx policy proxy filtering current iface associations=0 ready=0 opted=0 fallback=0
	local stamp
	stamp=$(revision)
	config_load vlan_bridge || failure unavailable
	config_get network policy network vlan_ap
	config_get bridge policy bridge br-vlan30
	config_get vid policy vid 30
	config_get gateway policy gateway 192.168.30.1
	config_get_bool passwall policy passwall 0
	config_get_bool enabled policy enabled 0
	if [ "$enabled" = 0 ]; then
		config_load network || failure unavailable
		config_foreach find_device device
		if [ "$found" = 1 ]; then
			config_foreach find_network interface
			if [ "$matches" -le 1 ]; then
				bridge=$candidate
				[ "$matches" = 0 ] || network=$logical
			fi
		fi
	fi
	case "$bridge" in ''|*[!a-zA-Z0-9_-]*) failure invalid ;; esac
	case "$vid" in ''|*[!0-9]*) failure invalid ;; esac
	current=$(cat "/sys/class/net/$bridge/ifindex" 2>/dev/null)
	if [ -n "$current" ] && [ "$enabled" = 1 ]; then
		for iface in ra0 rai0 rax0; do
			[ ! -d "/sys/class/net/$bridge/brif/$iface" ] || associations=$((associations + 1))
		done
		if [ ! -e /var/run/vlan-bridge.changing ] && [ ! -e /var/run/vlan-bridge.stopped ] &&
			[ -f /var/run/vlan-bridge ] && read -r live tag idx policy proxy filtering < /var/run/vlan-bridge &&
			[ -f /var/run/vlan-bridge.policy ] && policy_matches < /var/run/vlan-bridge.policy &&
			[ "$live $tag $idx" = "$bridge $vid $current" ] &&
			[ -d "/sys/class/net/$bridge/brif/br-wan.$vid" ]; then
			[ "$policy" != "$passwall" ] || ready=1
			if [ "$passwall" = 1 ] && [ "$policy" = 0 ]; then
				fallback=1
			fi
			if [ "$ready" = 1 ]; then
				/usr/libexec/vlan-bridge check "$network $bridge $vid $current $policy $proxy $filtering $gateway" >/dev/null 2>&1 || ready=0
			fi
		fi
		if [ "$ready" = 1 ] && [ "$filtering" = 1 ] &&
			[ "$(cat "/sys/class/net/$bridge/ifalias" 2>/dev/null)" = "vlan-bridge:$vid" ]; then
			opted=1
		fi
	fi
	[ "$stamp" = "$(revision)" ] || failure conflict
	json_init
	json_add_string revision "$stamp"
	json_add_boolean auto_apply 1
	json_add_boolean can_restore "$enabled"
	json_add_string network "$network"
	json_add_string bridge "$bridge"
	json_add_string vid "$vid"
	json_add_string gateway "$gateway"
	json_add_boolean passwall "$passwall"
	json_add_boolean enabled "$enabled"
	json_add_boolean ready "$ready"
	json_add_boolean fallback "$fallback"
	json_add_boolean offload_enabled "$opted"
	json_add_int ap_ports "$associations"
	if [ "$ready" = 1 ] && [ "$passwall" = 1 ]; then
		json_add_boolean proxy6 "$proxy"
	fi
	json_dump
}

case "$1" in
	vlan_status) status ;;
	vlan_prepare)
		IFS= read -r request || [ -n "$request" ] || failure invalid
		json_load "$request" || failure invalid
		for field in revision network bridge vid gateway passwall; do
			json_get_type kind "$field"
			[ "$kind" = string ] || failure invalid
		done
		json_get_var previous revision
		json_get_vars network bridge vid gateway passwall
		[ -n "$previous" ] || failure invalid
		[ -x /usr/libexec/vlan-bridge-prepare ] || failure unavailable
		exec 9>/var/lock/vlan-bridge-rpc.lock || failure unavailable
		flock -n 9 || failure busy
		[ "$previous" = "$(revision)" ] || failure conflict
		if ! outcome=$(/usr/libexec/vlan-bridge-prepare "$network" "$bridge" "$vid" "$gateway" "$passwall" 2>&1); then
			detail=$(printf '%s\n' "$outcome" | tail -n 1 | cut -c 1-180)
			failure rejected "$detail"
		fi
		status ;;
	*) exit 1 ;;
esac
