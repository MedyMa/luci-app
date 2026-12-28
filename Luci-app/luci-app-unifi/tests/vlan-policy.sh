#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Pure fixtures. No system network, firewall, UCI or daemon changes.
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed '/^exec 9>/,$d' "$1/vlan-bridge" >"$tmp/functions"
. "$tmp/functions"
. "$1/vlan-bridge-common.sh"
netdir="$tmp"
br=br-clients
gw=192.168.30.1
mark=0x50005731
prefix6=2001:db8:7::/64
nft() { printf '%s\n' "$fixture"; }
ip() { printf '%s\n' "$neighbor"; }
reject() {
	if "$@"; then echo "bad policy accepted by $1" >&2; exit 1; fi
}
for suffix in '' 6; do
	printf '  0: 00000000:041D 00000000:0000 0A\n' >"$tmp/tcp$suffix"
	printf '  1: 00000000:041D 00000000:0000 07\n' >"$tmp/udp$suffix"
done
tcp='iifname "br-clients" tcp dport 53 counter redirect to :1053'
udp='iifname "br-clients" udp dport 53 counter redirect to :1053'
fixture="$tcp
$udp"
live_chain PSW_DNS dns 4 ''
live_chain PSW_DNS dns 6 ''
fixture="$tcp
iifname \"br-lan\" udp dport 53 counter redirect to :1053"
reject live_chain PSW_DNS dns 4 ''
fixture="$udp
tcp dport 53 counter redirect to :1053"
reject live_chain PSW_DNS dns 4 ''
fixture="$tcp
$udp"
: >"$tmp/udp6"
reject live_chain PSW_DNS dns 6 ''
live_chain PSW_DNS dns 4 ''
jump='meta nfproto ipv6 counter jump PSW_MANGLE_V6'
action='meta l4proto 6 counter meta mark 0x50005731 tproxy ip6 to :1053'
fixture="meta l4proto tcp counter jump PSW_RULE
$action"
live_chain PSW_MANGLE_V6 proxy 6 "$jump"
reject live_chain PSW_MANGLE_V6 proxy 6 'meta l4proto udp counter jump PSW_MANGLE_V6'
reject live_chain PSW_MANGLE_V6 proxy 6 'counter comment "jump PSW_MANGLE_V6"'
reject live_chain PSW_MANGLE_V6 proxy 6 'meta nfproto ipv4 counter jump PSW_MANGLE_V6'
mark=0x1
reject live_chain PSW_MANGLE_V6 proxy 6 "$jump"
mark=0x50005731
: >"$tmp/tcp6"
reject live_chain PSW_MANGLE_V6 proxy 6 "$jump"
fixture='ip protocol tcp counter redirect to :1053'
live_chain PSW_NAT nat 4 'ip protocol 6 counter jump PSW_NAT'
reject live_chain PSW_NAT nat 4 'iifname "br-lan" ip protocol 6 counter jump PSW_NAT'
fixture='ip protocol tcp counter redirect to :0'
reject live_chain PSW_NAT nat 4 'ip protocol tcp counter jump PSW_NAT'
neighbor="$gw lladdr 02:11:22:33:44:55 REACHABLE"
[ "$(gateway_mac)" = 02:11:22:33:44:55 ]
neighbor="$neighbor
$gw lladdr 02:11:22:33:44:66 STALE"
[ -z "$(gateway_mac)" ]
neighbor="$gw lladdr 02:11:22:33:44:55 FAILED"
[ -z "$(gateway_mac)" ]
reject valid_mac 01:11:22:33:44:55
fixture='elements = { "br-clients" }'
member forward
fixture='elements = { "br-clients", "br-lan" }'
reject member forward
fixture='chain deliver { counter return }'
snapshot=$(rules_snapshot)
prefix6=2001:db8:8::/64
[ "$snapshot" != "$(rules_snapshot)" ]
prefix6=2001:db8:7::/64
fixture='chain deliver { }'
[ "$snapshot" != "$(rules_snapshot)" ]

# Simulate one watcher tick. The controller dispatcher and lock are never
# sourced. Only the test double below receives a probe/reconcile request.
cat >"$tmp/dispatch" <<'SH'
#!/bin/sh
printf '%s\n' "$1" >>"$events"
[ "$1" != probe ] || [ "$healthy" = 1 ]
SH
chmod 700 "$tmp/dispatch"
events="$tmp/events"
export events
tick() {
	: >"$events"
	healthy=$1 sh -eu -c '
		. "$1/functions"
		state="$1/state"
		n=0
		sleep() { n=$((n+1)); [ "$n" = 1 ]; }
		nft() { return 0; }
		watch_policy
	' "$tmp/dispatch" "$tmp"
	[ "$(cat "$events")" = "$2" ]
}
tick 0 ''
echo 'guests br-clients 407 9 192.168.30.1' >"$tmp/state.target"
tick 0 'probe
reconcile'
tick 1 'probe'
echo 'invalid 1' >"$tmp/state.changing"
tick 0 reconcile
: >"$tmp/state.stopped"
tick 0 ''
